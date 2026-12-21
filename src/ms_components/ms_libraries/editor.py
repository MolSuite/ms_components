"""Edit what a library holds: delete entries and keep sets of them. The app reads and writes."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .widget import _run_now


class LibraryEditor(QWidget):
    """A page of a library's entries at a time, searched by text, and its sets.

    ``contents`` is the app's and knows nothing of Qt: ``columns`` (the headers), ``entries(*,
    text, group, offset, limit)`` -> ``(total, [(id, *values), ...])``, ``delete(ids)``,
    ``groups()`` -> ``[(id, name, n_members), ...]`` or None when the library keeps no sets, and
    ``create_group(name, ids)``, ``delete_group(group)``, ``add(group, ids)``, ``remove(group, ids)``.
    ``run(function, on_success, on_error=None)`` runs each call off the GUI thread (default: right away).
    """

    def __init__(self, contents, *, run=None, page_size: int = 200, parent=None):
        super().__init__(parent)
        self.contents = contents
        self._run = run or _run_now
        self._page_size = int(page_size)
        self._offset = self._total = 0
        layout = QHBoxLayout(self)

        self.group_panel = QWidget(self)
        side = QVBoxLayout(self.group_panel)
        side.setContentsMargins(0, 0, 0, 0)
        self.groups = QListWidget(self.group_panel)
        self.groups.currentRowChanged.connect(lambda _row: self._first_page())
        side.addWidget(self.groups, 1)
        self.new_group_button = QPushButton("New set from selection…")
        self.new_group_button.clicked.connect(self.new_group)
        self.delete_group_button = QPushButton("Delete set…")
        self.delete_group_button.clicked.connect(self.delete_group)
        side.addWidget(self.new_group_button)
        side.addWidget(self.delete_group_button)
        layout.addWidget(self.group_panel)

        main = QVBoxLayout()
        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Search…")
        self.search.setClearButtonEnabled(True)
        self.search.editingFinished.connect(self._first_page)
        main.addWidget(self.search)
        self.items = QTableWidget(0, len(contents.columns), self)
        self.items.setHorizontalHeaderLabels(list(contents.columns))
        self.items.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.items.setSelectionMode(QAbstractItemView.MultiSelection)
        self.items.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.items.verticalHeader().hide()
        self.items.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.items.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.items.itemSelectionChanged.connect(self._update_actions)
        main.addWidget(self.items, 1)
        pages = QHBoxLayout()
        self.previous_button = QPushButton("◀")
        self.previous_button.clicked.connect(lambda: self._page(self._offset - self._page_size))
        self.page_label = QLabel(self)
        self.next_button = QPushButton("▶")
        self.next_button.clicked.connect(lambda: self._page(self._offset + self._page_size))
        pages.addWidget(self.previous_button)
        pages.addWidget(self.page_label, 1, Qt.AlignCenter)
        pages.addWidget(self.next_button)
        main.addLayout(pages)
        actions = QHBoxLayout()
        self.delete_button = QPushButton("Delete…")
        self.delete_button.clicked.connect(self.delete_selected)
        self.add_to = QComboBox(self)
        self.add_button = QPushButton("Add to set")
        self.add_button.clicked.connect(self.add_selected)
        self.remove_button = QPushButton("Remove from set")
        self.remove_button.clicked.connect(self.remove_selected)
        for widget in (self.delete_button, self.add_to, self.add_button, self.remove_button):
            actions.addWidget(widget)
        actions.addStretch()
        main.addLayout(actions)
        layout.addLayout(main, 1)
        self.reload()

    # -- reading ---------------------------------------------------------------

    def group(self):
        item = self.groups.currentItem()
        return item.data(Qt.UserRole) if item else None

    def selected_ids(self) -> list:
        return [self.items.item(index.row(), 0).data(Qt.UserRole) for index in self.items.selectionModel().selectedRows()]

    def reload(self):
        """The sets again, then the page shown."""
        self._run(self.contents.groups, self._grouped, self._error)

    def _grouped(self, groups):
        has_groups = groups is not None
        self.group_panel.setVisible(has_groups)
        for widget in (self.add_to, self.add_button, self.remove_button):
            widget.setVisible(has_groups)
        chosen = self.group()
        self.groups.blockSignals(True)
        self.groups.clear()
        self.add_to.clear()
        entry = QListWidgetItem("All entries")
        entry.setData(Qt.UserRole, None)
        self.groups.addItem(entry)
        for key, name, n in groups or ():
            entry = QListWidgetItem(f"{name} ({n})")
            entry.setData(Qt.UserRole, key)
            self.groups.addItem(entry)
            self.add_to.addItem(name, key)
        rows = [self.groups.item(n).data(Qt.UserRole) for n in range(self.groups.count())]
        self.groups.setCurrentRow(rows.index(chosen) if chosen in rows else 0)
        self.groups.blockSignals(False)
        self._page(self._offset)

    def _first_page(self):
        self._page(0)

    def _page(self, offset):
        offset = max(0, offset)
        text, group, limit = self.search.text().strip(), self.group(), self._page_size
        self._run(lambda: self.contents.entries(text=text, group=group, offset=offset, limit=limit),
                  lambda found: self._show(offset, *found), self._error)

    def _show(self, offset, total, rows):
        if rows == [] and offset and total:  # the last page emptied: show the one before
            self._page((total - 1) // self._page_size * self._page_size)
            return
        self._offset, self._total = offset, total
        self.items.clearSelection()
        self.items.setRowCount(len(rows))
        for n, (key, *values) in enumerate(rows):
            for col, value in enumerate(values):
                cell = QTableWidgetItem("" if value is None else str(value))
                cell.setData(Qt.UserRole, key)
                self.items.setItem(n, col, cell)
        self.page_label.setText(f"{offset + 1}–{offset + len(rows)} of {total}" if rows else "Nothing here")
        self.previous_button.setEnabled(offset > 0)
        self.next_button.setEnabled(offset + len(rows) < total)
        self._update_actions()

    def _update_actions(self):
        chosen, in_group = bool(self.items.selectionModel().hasSelection()), self.group() is not None
        self.delete_button.setEnabled(chosen)
        self.new_group_button.setEnabled(chosen)
        self.add_button.setEnabled(chosen and self.add_to.count() > 0)
        self.remove_button.setEnabled(chosen and in_group)
        self.delete_group_button.setEnabled(in_group)

    def _error(self, message):
        QMessageBox.critical(self, "Library", str(message))  # run_async gives the exception

    # -- writing ---------------------------------------------------------------

    def _write(self, function):
        self._run(function, lambda _: self.reload(), self._error)

    def _sure(self, title, text) -> bool:
        return QMessageBox.question(self, title, text, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) == QMessageBox.Yes

    def delete_selected(self):
        ids = self.selected_ids()
        if ids and self._sure("Delete entries", f"Delete {len(ids)} entries from the library? This cannot be undone."):
            self._write(lambda: self.contents.delete(ids))

    def new_group(self):
        ids = self.selected_ids()
        name, ok = QInputDialog.getText(self, "New set", "Name:")
        if ids and ok and name.strip():
            self._write(lambda: self.contents.create_group(name.strip(), ids))

    def delete_group(self):
        group = self.group()
        if group is not None and self._sure("Delete set", f"Delete the set '{self.add_to.itemText(self.add_to.findData(group))}'? "
                                                          "Its entries stay in the library."):
            self._write(lambda: self.contents.delete_group(group))

    def add_selected(self):
        ids, group = self.selected_ids(), self.add_to.currentData()
        if ids and group is not None:
            self._write(lambda: self.contents.add(group, ids))

    def remove_selected(self):
        ids, group = self.selected_ids(), self.group()
        if ids and group is not None:
            self._write(lambda: self.contents.remove(group, ids))
