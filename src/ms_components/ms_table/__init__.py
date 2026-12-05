"""
smart_table
───────────
Advanced table component for PySide6 + SQLModel.

Exports:
    SmartTableView     → Main widget.
    TableConfig        → Declarative configuration.
    ColumnDef          → Column definition.
    FilterSpec         → Filter specification.
    FilterOperator     → Comparison operators.
    SortSpec           → Sort specification.
    AlignHint          → Column alignment.
    QueryBuilder       → Direct access to the builder (tests / advanced use).
    SmartTableModel    → Qt model (advanced use / subclassing).
    PaginationControl  → Standalone pagination control.

Imports are lazy: ``table_config`` and ``query_builder`` stay Qt-free for headless callers,
and the widgets load on first use.
"""

from importlib import import_module

_SOURCES = {
    "ActionHeader": "action_header",
    "ColumnConfigDialog": "column_panel",
    "FilterPanel": "filter_panel",
    "MetricFilterBar": "metric_filter_bar",
    "SortPanel": "sort_panel",
    "PaginationControl": "pagination_control",
    "QueryBuilder": "query_builder",
    "SessionProvider": "session_provider",
    "SmartTableView": "smart_table_view",
    "SmartTableModel": "table_model",
    "TableInteraction": "table_interaction",
    **dict.fromkeys((
        "AlignHint", "ColumnDef", "ColumnKind", "FilterOperator", "FilterSpec", "SortSpec", "TableLoadMode",
        "TableConfig", "ToolbarAction", "choices_from_class", "DEFAULT_PAGE_SIZE", "DEFAULT_PAGE_SIZES",
    ), "table_config"),
}

__all__ = list(_SOURCES)


def __getattr__(name):
    if name not in _SOURCES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{_SOURCES[name]}", __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_SOURCES))
