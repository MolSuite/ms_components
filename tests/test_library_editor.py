import pytest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from ms_components.ms_libraries import LibrariesWidget, LibraryEditor


@pytest.fixture(autouse=True)
def app(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    monkeypatch.setenv("MOLSUITE_HOME", str(tmp_path / "molsuite"))
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.Yes)


class Contents:
    """What an app gives the editor: its entries and their groups, in memory here."""

    columns = ("Name", "Atoms")

    def __init__(self, n=5, groups=True):
        self.rows = {i: (f"entry {i}", i * 3) for i in range(1, n + 1)}
        self.sets = {} if groups else None
        self.next_set = 1

    def entries(self, *, text, group, offset, limit):
        ids = [i for i, (name, _) in self.rows.items()
               if text.lower() in name.lower() and (group is None or i in self.sets[group][1])]
        return len(ids), [(i, *self.rows[i]) for i in ids[offset:offset + limit]]

    def delete(self, ids):
        for i in ids:
            del self.rows[i]
            for _, members in (self.sets or {}).values():
                members.discard(i)

    def groups(self):
        if self.sets is None:
            return None
        return [(k, name, len(members)) for k, (name, members) in self.sets.items()]

    def create_group(self, name, ids):
        self.sets[self.next_set] = (name, set(ids))
        self.next_set += 1

    def delete_group(self, group):
        del self.sets[group]

    def add(self, group, ids):
        self.sets[group][1].update(ids)

    def remove(self, group, ids):
        self.sets[group][1].difference_update(ids)


def shown(editor):
    return [editor.items.item(row, 0).text() for row in range(editor.items.rowCount())]


def select(editor, *rows):
    editor.items.clearSelection()
    for row in rows:
        editor.items.selectRow(row)


def test_pages_searches_and_deletes_entries():
    contents = Contents(n=5, groups=False)
    editor = LibraryEditor(contents, page_size=2)
    assert editor.group_panel.isHidden()  # what has no groups shows none
    assert shown(editor) == ["entry 1", "entry 2"] and editor.page_label.text() == "1–2 of 5"
    assert [editor.items.horizontalHeaderItem(c).text() for c in (0, 1)] == ["Name", "Atoms"]
    editor.next_button.click()
    editor.next_button.click()
    assert shown(editor) == ["entry 5"] and not editor.next_button.isEnabled()

    editor.search.setText("3")
    editor.search.editingFinished.emit()
    assert shown(editor) == ["entry 3"] and editor.page_label.text() == "1–1 of 1"
    editor.search.setText("")
    editor.search.editingFinished.emit()
    select(editor, 0, 1)
    editor.delete_button.click()
    assert sorted(contents.rows) == [3, 4, 5] and shown(editor) == ["entry 3", "entry 4"]


def test_groups_are_made_from_the_selection_shown_filled_and_emptied(monkeypatch):
    contents = Contents(n=4)
    editor = LibraryEditor(contents)
    assert [editor.groups.item(n).text() for n in range(editor.groups.count())] == ["All entries"]
    assert not editor.add_button.isEnabled() and not editor.remove_button.isEnabled()  # no set yet

    select(editor, 0, 2)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("hits", True))
    editor.new_group_button.click()
    assert contents.sets[1] == ("hits", {1, 3})
    assert editor.groups.item(1).text() == "hits (2)"

    editor.groups.setCurrentRow(1)  # a group shows its members
    assert shown(editor) == ["entry 1", "entry 3"]
    select(editor, 1)
    editor.remove_button.click()
    assert contents.sets[1][1] == {1} and shown(editor) == ["entry 1"]

    editor.groups.setCurrentRow(0)
    select(editor, 3)
    editor.add_to.setCurrentIndex(editor.add_to.findData(1))  # the group the selection goes to
    editor.add_button.click()
    assert contents.sets[1][1] == {1, 4}

    editor.groups.setCurrentRow(1)
    editor.delete_group_button.click()
    assert contents.sets == {} and editor.groups.count() == 1 and len(shown(editor)) == 4


def test_an_error_is_shown_and_the_entries_stay(monkeypatch):
    contents = Contents(n=2, groups=False)

    def busy(ids):
        raise RuntimeError("Another editor has the library open.")

    contents.delete = busy
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(args[2]))
    editor = LibraryEditor(contents)
    select(editor, 0)
    editor.delete_button.click()
    assert errors == ["Another editor has the library open."] and len(shown(editor)) == 2


def test_the_manager_asks_the_app_to_edit_a_library():
    from ms_flow.library import create_library, library_home

    create_library("mine", app_id="appA", type_id="appA.things")
    plain = LibrariesWidget(app_id="appA")
    assert plain.edit_button.isHidden()  # only an app that edits its libraries offers it
    widget = LibrariesWidget(app_id="appA", editable=True)
    widget.refresh()
    asked = []
    widget.edit_requested.connect(asked.append)
    assert not widget.edit_button.isEnabled()
    widget.items.selectRow(0)
    widget.edit_button.click()
    assert asked == [str(library_home() / "mine")]
