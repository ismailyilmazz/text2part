import json
from pathlib import Path

import pytest
from t2p.document import DRAFT_COLORS, DRAFT_TRANSPARENCY, Document

SPEC = {"family": "plate", "body": {"length": 60, "width": 40, "height": 5}}
STEP = b"ISO-10303-21;\nHEADER;"


class View:
    def __init__(self):
        self.Visibility = True
        self.Transparency = 0
        self.ShapeColor = (0.8, 0.8, 0.8)


class Item:
    def __init__(self, name):
        self.Name, self.Label, self.PropertiesList, self.modes = name, name, ["Label", "Shape"], {}
        self.Visibility = True
        self.ViewObject = View()

    def addProperty(self, kind, name, group, tip):
        assert group == "text2part" and tip
        self.PropertiesList.append(name)
        setattr(self, name, {"App::PropertyInteger": 0, "App::PropertyBool": False}.get(kind, ""))

    def setEditorMode(self, name, mode):
        self.modes[name] = mode


class Doc:
    def __init__(self, fail=False):
        self.Objects, self.log, self.fail = [], [], fail

    def addObject(self, kind, name):
        assert kind == "Part::Feature"
        if self.fail:
            raise RuntimeError("no")
        item = Item(f"{name}{len(self.Objects)}")
        self.Objects.append(item)
        return item

    def openTransaction(self, name):
        self.log.append(("open", name))

    def commitTransaction(self):
        self.log.append(("commit",))
        self.committed = [item.Visibility for item in self.Objects]

    def abortTransaction(self):
        self.log.append(("abort",))

    def recompute(self):
        self.log.append(("recompute",))


class App:
    def __init__(self, doc=None):
        self.ActiveDocument, self.created = doc, []

    def newDocument(self, name):
        self.ActiveDocument = Doc()
        self.created.append(name)
        return self.ActiveDocument


class Gui:
    def __init__(self, fail=False):
        self.messages, self.fail = [], fail

    def SendMsgToActiveView(self, message):
        if self.fail:
            raise RuntimeError("no view")
        self.messages.append(message)


class Shape:
    def __init__(self, path, empty):
        self.path, self.empty = path, empty

    def isNull(self):
        return self.empty


class Part:
    def __init__(self, fail=False, empty=False):
        self.read_paths, self.fail, self.empty = [], fail, empty

    def read(self, path):
        self.read_paths.append(path)
        assert Path(path).read_bytes() == STEP
        if self.fail:
            raise ValueError("bad step")
        return Shape(path, self.empty)


def drawn(revision=1, draft=False, status="VERIFIED", label=None, spec=SPEC):
    return {
        "step": STEP,
        "spec": spec,
        "program": "import cadquery as cq\n",
        "revision": revision,
        "status": status,
        "draft": draft,
        "label": label or f"text2part r{revision}",
        "session_id": "s1",
    }


def test_a_verified_part_becomes_a_tagged_object_in_one_undo_step():
    app, gui, part = App(Doc()), Gui(), Part()
    document = Document(app, gui, part)
    assert document.insert(drawn()) == (True, None)
    [item] = app.ActiveDocument.Objects
    assert item.Label == "text2part r1" and isinstance(item.Shape, Shape)
    assert json.loads(item.Text2PartSpec) == SPEC and item.Text2PartRevision == 1 and not item.Text2PartDraft
    assert list(json.loads(item.Text2PartSpec)) == list(SPEC)
    assert item.Text2PartStatus == "VERIFIED" and item.Text2PartSession == "s1" and item.Text2PartProgram
    assert set(item.modes.values()) == {1} and len(item.modes) == 6
    assert app.ActiveDocument.log == [("open", "text2part r1"), ("recompute",), ("commit",)]
    assert gui.messages == ["ViewFit"] and not Path(part.read_paths[0]).exists()
    assert not Path(part.read_paths[0]).parent.exists()


def test_a_new_revision_hides_older_parts_and_drafts():
    document = Document(App(Doc()), Gui(), Part())
    document.insert(drawn(1))
    document.insert(drawn(None, True, "FAIL", "text2part failed draft"))
    document.insert(drawn(2))
    first, draft, second = document.app.ActiveDocument.Objects
    assert (first.Visibility, draft.Visibility, second.Visibility) == (False, False, True)
    assert document.app.ActiveDocument.committed == [False, False, True]


def test_a_draft_is_see_through_and_coloured_and_keeps_the_current_part_visible():
    document = Document(App(Doc()), Gui(), Part())
    document.insert(drawn(1))
    document.insert(drawn(None, True, "UNVERIFIED", "text2part unverified draft"))
    document.insert(drawn(None, True, "FAIL", "text2part failed draft"))
    current, old_draft, draft = document.app.ActiveDocument.Objects
    assert current.Visibility and not old_draft.Visibility and draft.Visibility
    assert draft.ViewObject.Transparency == DRAFT_TRANSPARENCY and draft.ViewObject.ShapeColor == DRAFT_COLORS["FAIL"]
    assert old_draft.ViewObject.ShapeColor == DRAFT_COLORS["UNVERIFIED"] and draft.Text2PartRevision == 0


def test_without_an_open_document_a_new_one_is_made():
    app = App()
    document = Document(app, Gui(), Part())
    assert document.current() is None
    document.insert(drawn())
    assert app.created == ["text2part"] and len(app.ActiveDocument.Objects) == 1


def test_an_unreadable_step_adds_nothing():
    app = App(Doc())
    added, note = Document(app, Gui(), Part(fail=True)).insert(drawn())
    assert (added, note) == (False, "FreeCAD could not read the STEP file (ValueError).")
    assert app.ActiveDocument.Objects == [] and app.ActiveDocument.log == []


def test_an_empty_shape_adds_nothing():
    app = App(Doc())
    added, note = Document(app, Gui(), Part(empty=True)).insert(drawn())
    assert (added, note) == (
        False,
        "FreeCAD read an empty shape from the STEP file.",
    ) and app.ActiveDocument.Objects == []


def test_a_failure_while_adding_is_undone():
    app = App(Doc(fail=True))
    assert Document(app, Gui(), Part()).insert(drawn()) == (False, "FreeCAD could not add the part (RuntimeError).")
    assert app.ActiveDocument.log == [("open", "text2part r1"), ("abort",)]


def test_cosmetic_problems_are_reported_but_the_part_stays():
    class Stubborn(View):
        def __setattr__(self, name, value):
            if name == "ShapeColor" and hasattr(self, "ShapeColor"):
                raise AttributeError(name)
            super().__setattr__(name, value)

    app = App(Doc())
    document = Document(app, Gui(fail=True), Part())
    document.insert(drawn(1))
    app.ActiveDocument.Objects[0].ViewObject = Stubborn()
    added, note = document.insert(drawn(None, True, "FAIL", "text2part failed draft"))
    assert added and len(app.ActiveDocument.Objects) == 2
    assert note == "The part was added, but the view could not be fitted (RuntimeError)."
    app.ActiveDocument.addObject = lambda kind, name: _stubborn_item(app.ActiveDocument, Stubborn)
    added, note = document.insert(drawn(None, True, "FAIL", "text2part failed draft"))
    assert added and "the draft colors could not be set (AttributeError)" in note


def _stubborn_item(doc, view):
    item = Item("x")
    item.ViewObject = view()
    doc.Objects.append(item)
    return item


@pytest.mark.parametrize(
    "objects, expected",
    [
        ([], None),
        ([("plain", None)], None),
        ([(1, SPEC), (2, SPEC)], 2),
        ([(1, SPEC), (2, SPEC), ("draft", SPEC)], 2),
        ([(1, SPEC), (2, "not json")], 1),
        ([(1, SPEC), (2, "[1]")], 1),
        ([(1, SPEC), (2, '{"a": NaN}')], 1),
    ],
)
def test_the_current_part_is_the_latest_verified_one(objects, expected):
    doc = Doc()
    for revision, spec in objects:
        item = Item("x")
        if revision != "plain":
            for name, value in (
                ("Text2PartRevision", 0 if revision == "draft" else revision),
                ("Text2PartDraft", revision == "draft"),
                ("Text2PartSpec", spec if isinstance(spec, str) else json.dumps(spec)),
                ("Text2PartProgram", ""),
            ):
                item.PropertiesList.append(name)
                setattr(item, name, value)
        doc.Objects.append(item)
    found = Document(App(doc), Gui(), Part()).current()
    assert (found or {}).get("revision") == expected
    if found:
        assert found["spec"] == SPEC and found["program"] is None


def test_the_save_folder_is_the_documents_folder_or_home(tmp_path):
    app = App()
    document = Document(app, Gui(), Part())
    assert document.folder() == Path.home()
    app.ActiveDocument = Doc()
    app.ActiveDocument.FileName = ""
    assert document.folder() == Path.home()
    app.ActiveDocument.FileName = str(tmp_path / "parts" / "plate.FCStd")
    assert document.folder() == tmp_path / "parts"


def test_undo_redo_and_document_changes_poke_the_panel():
    observers, pokes = [], []
    app = type("App", (), {"addDocumentObserver": staticmethod(observers.append)})()
    Document(app, None, None).watch(lambda: pokes.append(1))
    watcher = observers[0]
    watcher.slotUndoDocument(None)
    watcher.slotRedoDocument(None)
    watcher.slotActivateDocument(None)
    watcher.slotDeletedDocument(None)
    watcher.slotDeletedObject(None)
    assert len(observers) == 1 and len(pokes) == 5
