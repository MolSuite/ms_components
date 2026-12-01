"""
table_model.py
──────────────
QAbstractTableModel exposing the dicts returned by QueryBuilder to Qt.

Responsibilities:
  - Feed data to QTableView (data / headerData / flags).
  - Support inline editing when the column is editable.
  - Emit signals when data is refreshed.
  - It never runs queries directly → it delegates to QueryBuilder.
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, Qt, Signal
)
from PySide6.QtGui import QColor, QFont

from .table_config import AlignHint, ColumnDef, TableConfig, TableLoadMode


# Custom roles
RAW_OBJECT_ROLE  = Qt.UserRole + 1     # Original SQLModel object
COLUMN_DEF_ROLE  = Qt.UserRole + 2     # ColumnDef of the column


# Precomputed as ints: data()/flags() run per cell and role on every paint, and OR-ing Qt flag
# enums in Python costs more than the rest of the call.
_DEFAULT_ALIGN = int(Qt.AlignVCenter | Qt.AlignLeft)
_ALIGN_MAP = {
    AlignHint.LEFT:   _DEFAULT_ALIGN,
    AlignHint.CENTER: int(Qt.AlignVCenter | Qt.AlignHCenter),
    AlignHint.RIGHT:  int(Qt.AlignVCenter | Qt.AlignRight),
}
_BASE_FLAGS = Qt.ItemIsEnabled | Qt.ItemIsSelectable
_EDITABLE_FLAGS = _BASE_FLAGS | Qt.ItemIsEditable
# The roles data() answers; Qt asks for ~10 per cell, the rest return None before any work.
_DATA_ROLES = frozenset(int(r) for r in (
    Qt.DisplayRole, Qt.EditRole, Qt.TextAlignmentRole, Qt.ToolTipRole, Qt.BackgroundRole,
    RAW_OBJECT_ROLE, COLUMN_DEF_ROLE,
))
_QT_INT32_MAX = 2_147_483_647


class SmartTableModel(QAbstractTableModel):
    """Qt model for SmartTableView.

    Signals:
        data_loaded(int, int):  (total_items, current_page) after a refresh.
        edit_requested(object, str, object):
            (raw_obj, field_name, new_value) when the user edits a cell.
    """

    data_loaded     = Signal(object, int)
    edit_requested  = Signal(object, str, object)

    def __init__(self, config: TableConfig, parent=None):
        super().__init__(parent)
        self._config:  TableConfig   = config
        self._rows:    list[dict]    = []
        self._total:   int           = 0
        self._total_is_exact: bool   = True
        self._window_start: int      = 0
        self._page:    int           = 1
        self._visible_cols: list[ColumnDef] = config.visible_columns()

    # ──────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────

    def load_data(
        self,
        rows: list[dict],
        total: int,
        page: int,
        *,
        window_start: int = 0,
        total_is_exact: bool = True,
    ) -> None:
        """Load one page of data. Called by SmartTableView."""
        self.beginResetModel()
        self._rows  = rows
        self._total = total
        self._total_is_exact = bool(total_is_exact)
        self._window_start = max(0, int(window_start))
        self._page  = page
        self._visible_cols = self._config.visible_columns()
        self.endResetModel()
        self.data_loaded.emit(total, page)

    def set_total(self, total: int) -> None:
        """Update only the total (counters/pagination), leaving loaded rows alone."""
        new_total = max(0, int(total))
        old_total = self.rowCount()
        if self._config.load_mode == TableLoadMode.INFINITE and new_total != old_total:
            if max(new_total, old_total) > _QT_INT32_MAX:
                self.beginResetModel()
                self._total = new_total
                self.endResetModel()
            elif new_total > old_total:
                self.beginInsertRows(QModelIndex(), old_total, new_total - 1)
                self._total = new_total
                self.endInsertRows()
            else:
                self.beginRemoveRows(QModelIndex(), new_total, old_total - 1)
                self._total = new_total
                self.endRemoveRows()
        else:
            self._total = new_total
        self._total_is_exact = True
        self.data_loaded.emit(self._total, self._page)

    def clear_data(self) -> None:
        self.load_data([], 0, 1)

    def patch_loaded_row(self, row: int, values: dict[str, Any]) -> bool:
        """Change displayed values in one loaded row without resetting selection or scroll."""
        row_data = self.get_row_data(row)
        if row_data is None:
            return False
        changed_columns: list[int] = []
        offset = 1 if self._config.show_row_numbers else 0
        for column, col_def in enumerate(self._visible_cols, start=offset):
            key = col_def.display_key
            if key in values and row_data.get(key) != values[key]:
                row_data[key] = values[key]
                changed_columns.append(column)
        if not changed_columns:
            return False
        self.dataChanged.emit(
            self.index(row, min(changed_columns)),
            self.index(row, max(changed_columns)),
            [Qt.DisplayRole],
        )
        return True

    def set_column_visible(self, field: str, visible: bool) -> None:
        col_def = self._config.column_by_field(field)
        if col_def and col_def.visible != visible:
            self.beginResetModel()
            col_def.visible = visible
            self._visible_cols = self._config.visible_columns()
            self.endResetModel()

    def get_raw_object(self, row: int) -> Optional[Any]:
        data = self.get_row_data(row)
        return data.get("__raw__") if data is not None else None

    def get_row_data(self, row: int) -> Optional[dict]:
        local = int(row) - self._window_start
        return self._rows[local] if 0 <= local < len(self._rows) else None

    def is_row_loaded(self, row: int) -> bool:
        return self._window_start <= int(row) < self._window_start + len(self._rows)

    @property
    def loaded_count(self) -> int:
        return len(self._rows)

    @property
    def window_start(self) -> int:
        return self._window_start

    @property
    def window_end(self) -> int:
        return self._window_start + len(self._rows)

    @property
    def loaded_rows(self) -> range:
        return range(self._window_start, self.window_end)

    @property
    def total_is_exact(self) -> bool:
        return self._total_is_exact

    @property
    def total_items(self) -> int:
        return self._total

    # ──────────────────────────────────────────
    # QAbstractTableModel overrides
    # ──────────────────────────────────────────

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return self._total if self._config.load_mode == TableLoadMode.INFINITE else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        extra = 1 if self._config.show_row_numbers else 0
        return len(self._visible_cols) + extra

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.DisplayRole
    ) -> Any:
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                if self._config.show_row_numbers:
                    if section == 0:
                        return "#"
                    section -= 1
                if 0 <= section < len(self._visible_cols):
                    return self._visible_cols[section].label
            if role == Qt.ToolTipRole:
                if self._config.show_row_numbers:
                    section -= 1
                if 0 <= section < len(self._visible_cols):
                    return self._visible_cols[section].header_tooltip
            if role == Qt.TextAlignmentRole:
                return Qt.AlignCenter
            if role == Qt.FontRole:
                f = QFont()
                f.setBold(True)
                return f

        if orientation == Qt.Vertical and role == Qt.DisplayRole:
            # Global row number
            offset = 0 if self._config.load_mode == TableLoadMode.INFINITE else (self._page - 1) * self._config.page_size
            return str(offset + section + 1)

        return None

    def _data_for(self, row_idx: int, col_idx: int, role: int = Qt.DisplayRole) -> Any:
        if int(role) not in _DATA_ROLES:
            return None

        # Row-number column
        if self._config.show_row_numbers:
            if col_idx == 0:
                if role == Qt.DisplayRole:
                    offset = 0 if self._config.load_mode == TableLoadMode.INFINITE else (self._page - 1) * self._config.page_size
                    return str(offset + row_idx + 1)
                return None
            col_idx -= 1

        if not (0 <= row_idx < self.rowCount()):
            return None
        if not (0 <= col_idx < len(self._visible_cols)):
            return None

        row_data = self.get_row_data(row_idx)
        if row_data is None:
            return None
        col_def  = self._visible_cols[col_idx]
        value    = row_data.get(col_def.display_key)

        match role:
            case Qt.DisplayRole | Qt.EditRole:
                if value is None:
                    return "—"
                return str(value)

            case Qt.TextAlignmentRole:
                return _ALIGN_MAP.get(col_def.align, _DEFAULT_ALIGN)

            case Qt.ToolTipRole:
                if col_def.tooltip is None:
                    return None
                if callable(col_def.tooltip):
                    try:
                        return str(col_def.tooltip(row_data))
                    except Exception:
                        return None
                return str(col_def.tooltip)

            case Qt.BackgroundRole:
                if self._config.row_background is not None:
                    try:
                        tint = self._config.row_background(row_data)
                    except Exception:
                        tint = None
                    if tint is not None:
                        return tint
                if self._config.alternating_rows and row_idx % 2 == 1:
                    # Subtle colour for alternating rows; the view may override it via QSS
                    return QColor(0, 0, 0, 12)   # semi-transparent
                return None

            case _ if role == RAW_OBJECT_ROLE:
                return row_data.get("__raw__")

            case _ if role == COLUMN_DEF_ROLE:
                return col_def

            case _:
                return None

    def data(
        self,
        index: QModelIndex,
        role: int = Qt.DisplayRole
    ) -> Any:
        if not index.isValid():
            return None
        return self._data_for(index.row(), index.column(), role)

    def _flags_for(self, row_idx: int, col_idx: int) -> Qt.ItemFlag:
        if self.get_row_data(row_idx) is None:
            return Qt.NoItemFlags

        if self._config.show_row_numbers:
            if col_idx == 0:
                return _BASE_FLAGS
            col_idx -= 1

        if 0 <= col_idx < len(self._visible_cols) and self._visible_cols[col_idx].editable:
            return _EDITABLE_FLAGS
        return _BASE_FLAGS

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.NoItemFlags
        return self._flags_for(index.row(), index.column())

    def _set_data_for(
        self,
        row_idx: int,
        col_idx: int,
        value: Any,
        role: int = Qt.EditRole,
        *,
        emit_index: Optional[QModelIndex] = None,
    ) -> bool:
        if role != Qt.EditRole:
            return False

        visible_col = col_idx - (1 if self._config.show_row_numbers else 0)
        if not (0 <= visible_col < len(self._visible_cols)):
            return False

        col_def  = self._visible_cols[visible_col]
        raw_obj  = self.get_raw_object(row_idx)

        if raw_obj is None or not col_def.editable:
            return False

        # Update the local cache
        local = row_idx - self._window_start
        self._rows[local][col_def.display_key] = value
        if emit_index is not None:
            self.dataChanged.emit(emit_index, emit_index, [Qt.DisplayRole])
        elif row_idx <= _QT_INT32_MAX:
            idx = self.index(row_idx, col_idx)
            self.dataChanged.emit(idx, idx, [Qt.DisplayRole])

        # Notify the layer above so it can persist to the DB
        self.edit_requested.emit(raw_obj, col_def.field, value)
        return True

    def setData(
        self,
        index: QModelIndex,
        value: Any,
        role: int = Qt.EditRole
    ) -> bool:
        if not index.isValid():
            return False
        return self._set_data_for(index.row(), index.column(), value, role, emit_index=index)


class _VirtualViewportModel(QAbstractTableModel):
    """Viewport-sized window over a SmartTableModel for virtual infinite scrolling.

    QHeaderView stores total pixel length in a 32-bit signed int, so giving QTableView
    30M+ rows at 84 px overflows INT_MAX and freezes painting. Keeping QTableView's
    model capped to the visible viewport rows eliminates that ceiling at any row count
    and row height while SmartTableModel keeps global row coordinates for callers.
    """

    def __init__(self, source: SmartTableModel, parent=None):
        super().__init__(parent)
        self._source = source
        self._top_row = 0
        self._viewport_rows = 50
        self._row_count = self._target_row_count()

        source.modelAboutToBeReset.connect(self._on_source_about_to_reset)
        source.modelReset.connect(self._on_source_reset)
        source.rowsInserted.connect(self._sync_row_count)
        source.rowsRemoved.connect(self._sync_row_count)
        source.dataChanged.connect(self._on_source_data_changed)
        source.headerDataChanged.connect(self._on_source_header_changed)

    @property
    def source_model(self) -> SmartTableModel:
        return self._source

    @property
    def top_row(self) -> int:
        return self._top_row

    @property
    def total_items(self) -> int:
        return self._source.total_items

    def to_global_row(self, local_row: int) -> int:
        return self._top_row + int(local_row)

    def to_local_row(self, global_row: int) -> int:
        return int(global_row) - self._top_row

    def _target_row_count(self) -> int:
        remaining = max(0, self._source.rowCount() - self._top_row)
        return min(self._viewport_rows, remaining)

    def _sync_row_count(self, *_args) -> None:
        new_count = self._target_row_count()
        old_count = self._row_count
        if new_count > old_count:
            self.beginInsertRows(QModelIndex(), old_count, new_count - 1)
            self._row_count = new_count
            self.endInsertRows()
        elif new_count < old_count:
            self.beginRemoveRows(QModelIndex(), new_count, old_count - 1)
            self._row_count = new_count
            self.endRemoveRows()

    def set_viewport(self, top_row: int, viewport_rows: int) -> bool:
        """Move or resize the visible window. Returns True when top_row changed."""
        new_top = max(0, int(top_row))
        new_cap = max(1, int(viewport_rows))
        old_top = self._top_row
        old_count = self._row_count

        self._top_row = new_top
        self._viewport_rows = new_cap
        new_count = self._target_row_count()

        if new_top == old_top and new_count == old_count:
            return False

        if new_count > old_count:
            self.beginInsertRows(QModelIndex(), old_count, new_count - 1)
            self._row_count = new_count
            self.endInsertRows()
        elif new_count < old_count:
            self.beginRemoveRows(QModelIndex(), new_count, old_count - 1)
            self._row_count = new_count
            self.endRemoveRows()

        if new_top != old_top and self._row_count > 0:
            cols = self.columnCount()
            if cols > 0:
                self.dataChanged.emit(
                    self.index(0, 0),
                    self.index(self._row_count - 1, cols - 1),
                )
            self.headerDataChanged.emit(Qt.Vertical, 0, self._row_count - 1)
        return new_top != old_top

    def _on_source_about_to_reset(self) -> None:
        self.beginResetModel()

    def _on_source_reset(self) -> None:
        self._row_count = self._target_row_count()
        self.endResetModel()

    def _on_source_data_changed(
        self,
        top_left: QModelIndex,
        bottom_right: QModelIndex,
        roles=None,
    ) -> None:
        if self._row_count <= 0 or not top_left.isValid() or not bottom_right.isValid():
            return
        start = max(top_left.row(), self._top_row)
        end = min(bottom_right.row(), self._top_row + self._row_count - 1)
        if start > end:
            return
        local_tl = self.index(start - self._top_row, top_left.column())
        local_br = self.index(end - self._top_row, bottom_right.column())
        self.dataChanged.emit(local_tl, local_br, list(roles) if roles else [])

    def _on_source_header_changed(self, orientation: Qt.Orientation, first: int, last: int) -> None:
        if orientation == Qt.Horizontal:
            self.headerDataChanged.emit(orientation, first, last)
            return
        if self._row_count <= 0:
            return
        start = max(first, self._top_row)
        end = min(last, self._top_row + self._row_count - 1)
        if start <= end:
            self.headerDataChanged.emit(Qt.Vertical, start - self._top_row, end - self._top_row)

    def get_row_data(self, row: int) -> Optional[dict]:
        return self._source.get_row_data(self._top_row + int(row))

    def get_raw_object(self, row: int) -> Optional[Any]:
        return self._source.get_raw_object(self._top_row + int(row))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return self._row_count

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return self._source.columnCount(parent)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.DisplayRole,
    ) -> Any:
        if orientation == Qt.Vertical:
            return self._source.headerData(self._top_row + section, orientation, role)
        return self._source.headerData(section, orientation, role)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None
        return self._source._data_for(self._top_row + index.row(), index.column(), role)

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.NoItemFlags
        return self._source._flags_for(self._top_row + index.row(), index.column())

    def setData(self, index: QModelIndex, value: Any, role: int = Qt.EditRole) -> bool:
        if not index.isValid():
            return False
        ok = self._source._set_data_for(self._top_row + index.row(), index.column(), value, role)
        if ok:
            self.dataChanged.emit(index, index, [Qt.DisplayRole])
        return ok
