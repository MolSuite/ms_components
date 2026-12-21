"""The libraries registered in MolSuite (`ms_flow.library`): a manager, or an app's picker."""
from __future__ import annotations

from collections.abc import Mapping

from pathlib import Path

from ms_flow import library
from PySide6.QtCore import QLocale, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QListWidget, QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

COLUMNS = ("Name", "App", "Type", "Revision", "Size", "Updated", "Folder")


def _run_now(function, on_success, on_error=None):
    try:
        result = function()
    except Exception as exc:  # noqa: BLE001 - shown to the user
        if on_error is None:
            raise
        on_error(str(exc))
    else:
        on_success(result)


def _list(app_id=None):
    found = []
    for row in library.list_libraries(app_id=app_id):
        try:
            info = library.library_info(row.path)
        except (OSError, ValueError):  # the folder is gone or is no library any more
            info = None
        found.append((row, info))
    return found


class LibrariesWidget(QWidget):
    """The libraries, filtered by app. ``run(function, on_success, on_error=None)`` runs
    ``function`` off the GUI thread (default: right away). An app picking one of its own passes
    ``app_id`` (no app filter), the ``type_ids`` it reads (a mapping: id -> the title shown) and
    ``manage=False`` (no rename or
    delete); a double click emits ``library_chosen`` with the library folder. An app that edits
    its libraries passes ``editable=True``: Edit… emits ``edit_requested`` with the folder."""

    library_chosen = Signal(str)
    edit_requested = Signal(str)

    def __init__(self, *, run=None, app_id: str | None = None, type_ids=None, manage: bool = True,
                 editable: bool = False, parent=None):
        super().__init__(parent)
        self._run = run or _run_now
        self._app_id = app_id
        self._type_ids = None if type_ids is None else set(type_ids)
        self._type_titles = dict(type_ids) if isinstance(type_ids, Mapping) else {}
        self._found = []
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        self.location = QLabel(self)
        self.location.setWordWrap(True)
        self.location.setTextInteractionFlags(Qt.TextSelectableByMouse)
        heading.addWidget(self.location, 1)
        self.app_filter = QComboBox(self)
        self.app_filter.currentIndexChanged.connect(self._show)
        self.app_filter.setVisible(app_id is None)
        heading.addWidget(self.app_filter)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        heading.addWidget(self.refresh_button)
        layout.addLayout(heading)
        self.items = QTableWidget(0, len(COLUMNS), self)
        self.items.setHorizontalHeaderLabels(COLUMNS)
        self.items.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.items.setSelectionMode(QAbstractItemView.SingleSelection)
        self.items.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.items.verticalHeader().hide()
        self.items.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.items.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.items.itemSelectionChanged.connect(self._update_actions)
        self.items.itemDoubleClicked.connect(lambda item: self.library_chosen.emit(item.data(Qt.UserRole)[1]))
        layout.addWidget(self.items, 1)
        actions = QHBoxLayout()
        self.details_button = QPushButton("Details…")
        self.edit_button = QPushButton("Edit…")
        self.rename_button = QPushButton("Rename…")
        self.delete_button = QPushButton("Delete…")
        self.folder_button = QPushButton("Open folder")
        for button, callback in ((self.details_button, self.show_details), (self.edit_button, lambda: self.edit_requested.emit(self.selected_path())),
                                 (self.rename_button, self.rename_selected), (self.delete_button, self.delete_selected),
                                 (self.folder_button, self.open_folder)):
            button.clicked.connect(callback)
            actions.addWidget(button)
        self.edit_button.setVisible(editable)
        self._manage = manage
        self.rename_button.setVisible(manage)
        self.delete_button.setVisible(manage)
        actions.addStretch()
        layout.addLayout(actions)
        self._update_actions()

    def selected(self):
        item = self.items.item(self.items.currentRow(), 0)
        return item.data(Qt.UserRole) if item and item.isSelected() else None

    def selected_path(self) -> str | None:
        return chosen[1] if (chosen := self.selected()) else None

    def _update_actions(self):
        chosen = self.selected() is not None
        for button in (self.details_button, self.edit_button, self.rename_button, self.delete_button, self.folder_button):
            button.setEnabled(chosen)

    def _error(self, message):
        QMessageBox.critical(self, "Library", str(message))  # run_async gives the exception

    def refresh(self):
        self._run(lambda: _list(self._app_id), self._listed, self._error)

    def _listed(self, found):
        self._found = found = [(row, info) for row, info in found
                               if self._type_ids is None or row.type_id in self._type_ids]
        size = QLocale().formattedDataSize(sum(info["n_bytes"] for _, info in found if info))
        self.location.setText(f"{len(found)} libraries · {size} · new ones go to {library.library_home()}"
                              if found else f"No libraries yet. New ones go to {library.library_home()}.")
        chosen = self.app_filter.currentData()
        self.app_filter.blockSignals(True)
        self.app_filter.clear()
        self.app_filter.addItem("All apps", None)
        for app in sorted({row.app_id for row, _ in found}):
            self.app_filter.addItem(app, app)
        self.app_filter.setCurrentIndex(max(0, self.app_filter.findData(chosen)))
        self.app_filter.blockSignals(False)
        self._show()

    def _show(self):
        app = self.app_filter.currentData()
        shown = [(row, info) for row, info in self._found if app is None or row.app_id == app]
        selected = self.selected()
        self.items.setRowCount(len(shown))
        for n, (row, info) in enumerate(shown):
            values = (row.name, row.app_id, self._type_titles.get(row.type_id, row.type_id), str(info["revision"]) if info else "",
                      QLocale().formattedDataSize(info["n_bytes"]) if info else "missing",
                      row.updated_at.strftime("%Y-%m-%d %H:%M"), row.path)
            for col, text in enumerate(values):
                cell = QTableWidgetItem(text)
                cell.setData(Qt.UserRole, (str(row.id), row.path))
                cell.setToolTip(f"{row.id}\n{row.description}".strip())
                self.items.setItem(n, col, cell)
            if selected and selected[0] == str(row.id):
                self.items.selectRow(n)
        self._update_actions()

    def rename_selected(self):
        if (chosen := self.selected()) is None:
            return
        current = self.items.item(self.items.currentRow(), 0).text()
        name, ok = QInputDialog.getText(self, "Rename library", "Name:", text=current)
        if ok and name.strip() and name.strip() != current:
            self._run(lambda: library.rename_library(chosen[0], name.strip()), lambda _: self.refresh(), self._error)

    def delete_selected(self):
        if (chosen := self.selected()) is None:
            return
        name = self.items.item(self.items.currentRow(), 0).text()
        answer = QMessageBox.question(
            self, "Delete library",
            f"Delete the library '{name}' and its folder? This cannot be undone.\n\n"
            "Projects that copied from it keep their copy; projects that reference it lose that data.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self._run(lambda: library.delete_library(chosen[0]), lambda _: self.refresh(), self._error)

    def show_details(self):
        if (path := self.selected_path()) is None:
            return
        name = self.items.item(self.items.currentRow(), 0).text()
        self._run(lambda: (library.library_card(path), library.library_log(path)),
                  lambda found: LibraryDetails(path, name, *found, editable=self._manage, parent=self).exec(),
                  self._error)

    def open_folder(self):
        if (chosen := self.selected()) is not None and Path(chosen[1]).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(chosen[1]))


class LibraryDetails(QDialog):
    """A library's card (description, license, citation; written with ``editable``) and its log."""

    def __init__(self, path: str, name: str, card: dict, log: list[dict], *, editable: bool = True, parent=None):
        super().__init__(parent)
        self.path = path
        self.setWindowTitle(f"Library — {name}")
        self.resize(640, 520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.fields = {"description": QPlainTextEdit(card["description"], self),
                       "license": QLineEdit(card["license"], self),
                       "citation": QPlainTextEdit(card["citation"], self)}
        for key, field in self.fields.items():
            field.setReadOnly(not editable)
            form.addRow(key.capitalize(), field)
        layout.addLayout(form)
        layout.addWidget(QLabel("History", self))
        self.log = QListWidget(self)
        for line in reversed(log):  # newest first
            rest = ", ".join(f"{k}: {v}" for k, v in line.items() if k not in ("revision", "at") and v not in (None, ""))
            self.log.addItem(f"Revision {line['revision']} · {line['at'][:16].replace('T', ' ')} UTC · {rest}".rstrip(" ·"))
        layout.addWidget(self.log, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, self)
        self.save_button = buttons.addButton("Save card", QDialogButtonBox.AcceptRole)
        self.save_button.setVisible(editable)
        self.save_button.clicked.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        card = {k: f.toPlainText() if isinstance(f, QPlainTextEdit) else f.text() for k, f in self.fields.items()}
        try:
            library.set_library_card(self.path, card)
        except Exception as exc:  # noqa: BLE001 - Busy while another edits; shown to the user
            QMessageBox.critical(self, "Library", str(exc))
            return
        self.accept()
