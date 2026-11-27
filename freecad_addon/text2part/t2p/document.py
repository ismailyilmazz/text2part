import json
import tempfile
from pathlib import Path

from t2p import client

GROUP = "text2part"
PROPERTIES = (
    ("App::PropertyString", "Text2PartSpec", "The specification of this part as JSON"),
    ("App::PropertyInteger", "Text2PartRevision", "Revision number; 0 for drafts"),
    ("App::PropertyString", "Text2PartProgram", "The program that built this part"),
    ("App::PropertyString", "Text2PartStatus", "VERIFIED, UNVERIFIED or FAIL"),
    ("App::PropertyBool", "Text2PartDraft", "True when the part is only a draft"),
    ("App::PropertyString", "Text2PartSession", "The panel session that made this part"),
)
DRAFT_COLORS = {"UNVERIFIED": (1.0, 0.6, 0.0), "FAIL": (0.85, 0.15, 0.15)}
DRAFT_TRANSPARENCY = 60


def is_part(item: object) -> bool:
    return "Text2PartRevision" in getattr(item, "PropertiesList", ())


class Watcher:
    def __init__(self, poke: object):
        self.poke = poke

    def slotUndoDocument(self, doc: object) -> None:
        self.poke()

    def slotRedoDocument(self, doc: object) -> None:
        self.poke()

    def slotActivateDocument(self, doc: object) -> None:
        self.poke()

    def slotDeletedDocument(self, doc: object) -> None:
        self.poke()

    def slotDeletedObject(self, item: object) -> None:
        self.poke()


class Document:
    def __init__(self, app: object, gui: object, part: object):
        self.app = app
        self.gui = gui
        self.part = part
        self.watcher = None

    def watch(self, poke: object) -> None:
        self.watcher = Watcher(poke)
        self.app.addDocumentObserver(self.watcher)

    def parts(self, doc: object) -> list:
        return [item for item in doc.Objects if is_part(item)]

    def current(self) -> dict | None:
        doc = self.app.ActiveDocument
        if doc is None:
            return None
        for item in reversed(self.parts(doc)):
            if item.Text2PartDraft or item.Text2PartRevision < 1:
                continue
            try:
                spec = client.strict_json(item.Text2PartSpec)
            except (ValueError, RecursionError):
                continue
            if isinstance(spec, dict):
                return {"spec": spec, "revision": item.Text2PartRevision, "program": item.Text2PartProgram or None}
        return None

    def read_step(self, step: bytes) -> object:
        folder = Path(tempfile.mkdtemp(prefix="text2part-"))
        path = folder / "part.step"
        try:
            path.write_bytes(step)
            shape = self.part.read(str(path))
            if shape.isNull():
                return "FreeCAD read an empty shape from the STEP file."
            return shape
        except Exception as error:
            return f"FreeCAD could not read the STEP file ({type(error).__name__})."
        finally:
            try:
                path.unlink(missing_ok=True)
                folder.rmdir()
            except OSError:
                pass

    def insert(self, part: dict) -> tuple:
        shape = self.read_step(part["step"])
        if isinstance(shape, str):
            return False, shape
        try:
            doc = self.app.ActiveDocument or self.app.newDocument("text2part")
            doc.openTransaction(part["label"])
        except Exception as error:
            return False, f"FreeCAD could not open a document for the part ({type(error).__name__})."
        try:
            self.hide_older(doc, part)
            item = self.add(doc, part, shape)
            doc.recompute()
            doc.commitTransaction()
        except Exception as error:
            try:
                doc.abortTransaction()
            except Exception:
                pass
            return False, f"FreeCAD could not add the part ({type(error).__name__})."
        return True, self.arrange(doc, item, part)

    def add(self, doc: object, part: dict, shape: object) -> object:
        item = doc.addObject("Part::Feature", "Text2Part")
        setattr(item, "Shape", shape)
        setattr(item, "Label", part["label"])
        for kind, name, tip in PROPERTIES:
            item.addProperty(kind, name, GROUP, tip)
            item.setEditorMode(name, 1)
        setattr(item, "Text2PartSpec", json.dumps(part["spec"], sort_keys=True) if part["spec"] is not None else "")
        setattr(item, "Text2PartRevision", part["revision"] or 0)
        setattr(item, "Text2PartProgram", part["program"] or "")
        setattr(item, "Text2PartStatus", part["status"])
        setattr(item, "Text2PartDraft", bool(part["draft"]))
        setattr(item, "Text2PartSession", part["session_id"])
        return item

    def hide_older(self, doc: object, part: dict) -> None:
        for other in self.parts(doc):
            if other.Text2PartDraft or not part["draft"]:
                setattr(other, "Visibility", False)

    def folder(self) -> Path:
        doc = self.app.ActiveDocument
        name = getattr(doc, "FileName", "") if doc is not None else ""
        if isinstance(name, str) and name:
            return Path(name).parent
        return Path.home()

    def arrange(self, doc: object, item: object, part: dict) -> str | None:
        problems = []
        if part["draft"]:
            try:
                setattr(item.ViewObject, "Transparency", DRAFT_TRANSPARENCY)
                setattr(item.ViewObject, "ShapeColor", DRAFT_COLORS.get(part["status"], DRAFT_COLORS["FAIL"]))
            except Exception as error:
                problems.append(f"the draft colors could not be set ({type(error).__name__})")
        try:
            self.gui.SendMsgToActiveView("ViewFit")
        except Exception as error:
            problems.append(f"the view could not be fitted ({type(error).__name__})")
        if problems:
            return "The part was added, but " + " and ".join(problems) + "."
        return None
