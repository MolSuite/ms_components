"""Table configs and the SQL query builder import without Qt: headless apps describe tables too."""
import subprocess
import sys


def test_table_config_and_query_builder_load_no_qt():
    code = ("import sys, ms_components.ms_table.table_config, ms_components.ms_table.query_builder; "
            "from ms_components.ms_table import FilterSpec, TableConfig; "
            "assert 'PySide6' not in sys.modules")
    subprocess.run([sys.executable, "-c", code], check=True)


def test_the_package_still_exports_its_widgets():
    import ms_components.ms_table as ms_table

    assert all(getattr(ms_table, name) for name in ms_table.__all__)
