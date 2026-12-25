import pytest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from ms_flow.library import create_library, edit_library, library_home
from ms_components.ms_libraries import LibrariesWidget


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "molsuite"))
    monkeypatch.delenv("MOLSUITE_LIBRARY_HOME", raising=False)


def names(widget):
    return [widget.items.item(row, 0).text() for row in range(widget.items.rowCount())]


def test_lists_filters_renames_and_deletes_libraries(monkeypatch):
    widget = LibrariesWidget()
    widget.refresh()
    assert names(widget) == [] and "No libraries yet" in widget.location.text()
    create_library("first", app_id="appA", type_id="appA.things")
    create_library("second", app_id="appB", type_id="appB.other")
    widget.refresh()
    assert sorted(names(widget)) == ["first", "second"]
    assert str(library_home()) in widget.location.text()

    widget.app_filter.setCurrentIndex(widget.app_filter.findData("appA"))  # an app's own libraries
    assert names(widget) == ["first"]
    assert [widget.items.item(0, col).text() for col in (1, 2, 3)] == ["appA", "appA.things", "0"]

    widget.items.selectRow(0)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("renamed", True))
    widget.rename_selected()
    assert names(widget) == ["renamed"]

    errors = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    widget.items.selectRow(0)
    with edit_library(library_home() / "first"):  # not while someone edits it
        widget.delete_selected()
    assert errors and names(widget) == ["renamed"]
    widget.items.selectRow(0)
    widget.delete_selected()
    assert names(widget) == ["second"]  # appA has none left: back to all apps


def test_an_app_picks_among_its_own_libraries_of_some_types():
    create_library("mine", app_id="appA", type_id="appA.things")
    create_library("other type", app_id="appA", type_id="appA.other")
    create_library("theirs", app_id="appB", type_id="appA.things")
    widget = LibrariesWidget(app_id="appA", type_ids=("appA.things",), manage=False)
    widget.refresh()
    assert names(widget) == ["mine"]
    assert widget.app_filter.isHidden() and widget.delete_button.isHidden()
    chosen = []
    widget.library_chosen.connect(chosen.append)
    widget.items.selectRow(0)
    assert widget.selected_path() == str(library_home() / "mine")
    widget.items.itemDoubleClicked.emit(widget.items.item(0, 0))
    assert chosen == [str(library_home() / "mine")]


def test_types_given_with_titles_show_the_title():
    create_library("mine", app_id="appA", type_id="appA.things")
    widget = LibrariesWidget(app_id="appA", type_ids={"appA.things": "Things"}, manage=False)
    widget.refresh()
    assert widget.items.item(0, 2).text() == "Things"


def test_details_show_the_card_to_edit_and_the_log(monkeypatch):
    from ms_flow.library import library_card
    from ms_components.ms_libraries.widget import LibraryDetails

    create_library("mine", app_id="appA", type_id="appA.things", description="Some things")
    with edit_library(library_home() / "mine", note={"action": "export", "n": 4}):
        pass
    widget = LibrariesWidget()
    widget.refresh()
    assert not widget.details_button.isEnabled()
    widget.items.selectRow(0)
    shown = []
    monkeypatch.setattr(LibraryDetails, "exec", lambda self: shown.append(self) or LibraryDetails.Accepted)
    widget.details_button.click()
    details, = shown
    assert details.fields["description"].toPlainText() == "Some things"
    assert "export" in details.log.item(0).text() and "4" in details.log.item(0).text()
    details.fields["license"].setText("CC0")
    details.save()
    assert library_card(library_home() / "mine")["license"] == "CC0"

    picker = LibrariesWidget(manage=False)  # a picker reads the card, it does not write it
    picker.refresh()
    picker.items.selectRow(0)
    picker.details_button.click()
    assert shown[-1].fields["license"].isReadOnly() and shown[-1].save_button.isHidden()
