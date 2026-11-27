import base64
import gc
import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.environ.get("T2P_REQUIRE_QT"):
    from PySide6 import QtCore, QtGui, QtWidgets
else:
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    QtCore = pytest.importorskip("PySide6.QtCore")
    QtGui = pytest.importorskip("PySide6.QtGui")

from t2p import panel as panel_module  # noqa: E402
from t2p.panel import CURRENT, NO_PART, PLAIN, Panel  # noqa: E402

SPEC = {"family": "plate", "body": {"length": 60, "width": 40, "height": 5}}
STEP = b"ISO-10303-21;\nHEADER;"
QUESTION = {"id": "m6_fit", "text": "<b>Which</b> fit?<img src=x>", "options": ["Fine", "Medium", "Coarse"]}


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture(autouse=True)
def tidy(app):
    yield
    for widget in QtWidgets.QApplication.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete.value)
    app.processEvents()
    gc.collect()
    assert QtWidgets.QApplication.topLevelWidgets() == []


class Document:
    def __init__(self):
        self.inserted, self.threads, self.poke = [], [], None

    def watch(self, poke):
        self.poke = poke

    def change(self, *parts):
        self.inserted = list(parts)
        self.poke()

    def current(self):
        if not self.inserted:
            return None
        part = self.inserted[-1]
        return {"spec": part["spec"], "revision": part["revision"], "program": part["program"]}

    def folder(self):
        return Path("C:/parts")

    def insert(self, part):
        self.inserted.append(part)
        self.threads.append(threading.current_thread() is threading.main_thread())
        return True, None


class Settings:
    def __init__(self, name="space"):
        self.name = name

    def server(self):
        return self.name

    def set_server(self, name):
        self.name = name


class Server:
    def __init__(self, *answers, hold=None):
        self.answers, self.calls, self.threads, self.hold = list(answers), [], [], hold

    def __call__(self, address, endpoint, payload):
        self.calls.append((address, endpoint, payload))
        self.threads.append(threading.current_thread() is threading.main_thread())
        if self.hold is not None:
            self.hold.wait(10)
        return self.answers.pop(0)(payload)


def confirm(**extra):
    return lambda payload: {
        "request_id": payload["request_id"],
        "phase": "confirm",
        "spec_status": "VALID",
        "spec": SPEC,
        **extra,
    }


def verified(payload):
    result = {
        "outcome": "VERIFIED",
        "spec": SPEC,
        "revision": 1,
        "program": "import cadquery as cq\n",
        "step_base64": base64.b64encode(STEP).decode(),
    }
    return {"request_id": payload["request_id"], "phase": "done", "result": result}


def wait(app, condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the panel")
        app.processEvents()
        time.sleep(0.01)


def make(app, *answers, settings=None, hold=None):
    server, document = Server(*answers, hold=hold), Document()
    widget = Panel(document, settings or Settings(), call=server)
    return widget, server, document


def test_a_part_is_built_from_the_panel_without_blocking_it(app):
    widget, server, document = make(app, confirm(), verified)
    assert "Describe a part in English" in widget.log.toPlainText()
    widget.message.setPlainText("a 60 x 40 x 5 plate")
    widget.send_button.click()
    assert widget.message.toPlainText() == "" and widget.status.text().startswith("Working...")
    wait(app, lambda: widget.status.text() == "Ready.")
    assert '"length": 60' in widget.spec_box.toPlainText() and widget.spec_status.text().startswith("Valid.")
    widget.approve_button.click()
    wait(app, lambda: document.inserted)
    assert "The part is verified and added as revision 1." in widget.log.toPlainText()
    assert server.threads == [False, False] and document.threads == [True]


def test_buttons_pressed_while_waiting_explain_why_nothing_happens(app):
    hold = threading.Event()
    widget, server, _ = make(app, confirm(), hold=hold)
    widget.message.setPlainText("a plate")
    widget.send_button.click()
    widget.approve_button.click()
    widget.message.setPlainText("another")
    widget.send_button.click()
    assert widget.log.toPlainText().count("Still working on the previous request.") == 2
    assert widget.message.toPlainText() == "another"
    hold.set()
    wait(app, lambda: widget.status.text() == "Ready.")
    assert len(server.calls) == 1


def test_questions_are_shown_as_plain_text_and_answered(app):
    widget, server, _ = make(app, confirm(spec_status="NEEDS_ANSWER", questions=[QUESTION]), confirm())
    widget.message.setPlainText("a plate with M6 holes")
    widget.send_button.click()
    assert widget.question.isHidden() and widget.options.isHidden() and widget.free_answer.isHidden()
    wait(app, lambda: widget.options.count() == 3)
    assert widget.question.textFormat() == PLAIN and widget.question.text() == QUESTION["text"]
    assert not widget.question.isHidden() and not widget.options.isHidden() and widget.free_answer.isHidden()
    widget.options.setCurrentIndex(1)
    widget.answer_button.click()
    wait(app, lambda: len(server.calls) == 2)
    assert server.calls[1][2]["option"] == 1 and server.calls[1][2]["question_id"] == "m6_fit"
    wait(app, lambda: widget.status.text() == "Ready.")
    assert widget.question.text() == "No open question." and widget.options.count() == 0
    assert widget.question.isHidden() and widget.options.isHidden() and widget.free_answer.isHidden()


def test_a_question_without_options_shows_the_free_answer_field(app):
    open_question = {"id": "depth", "text": "How deep?"}
    widget, _, _ = make(app, confirm(spec_status="NEEDS_ANSWER", questions=[open_question]))
    widget.message.setPlainText("a plate with blind holes")
    widget.send_button.click()
    wait(app, lambda: not widget.question.isHidden())
    assert widget.options.isHidden() and not widget.free_answer.isHidden()


def test_broken_edits_are_explained(app):
    widget, server, _ = make(app, confirm())
    widget.message.setPlainText("a plate")
    widget.send_button.click()
    wait(app, lambda: widget.status.text() == "Ready.")
    widget.spec_box.setPlainText('{"family": ')
    widget.edit_button.click()
    assert "The edited specification is not valid JSON" in widget.log.toPlainText() and len(server.calls) == 1


def test_the_server_choice_is_saved(app):
    settings = Settings("local")
    widget, server, _ = make(app, confirm(), settings=settings)
    assert widget.server_box.currentIndex() == 1
    widget.server_box.setCurrentIndex(0)
    assert settings.name == "space" and "Server: the Hugging Face Space." in widget.log.toPlainText()


def test_code_and_step_after_a_part(app, tmp_path, monkeypatch):
    widget, _, _ = make(app, confirm(), verified)
    widget.message.setPlainText("a plate")
    widget.send_button.click()
    wait(app, lambda: widget.status.text() == "Ready.")
    widget.approve_button.click()
    wait(app, lambda: "revision 1" in widget.log.toPlainText())
    widget.code_button.click()
    [dialog] = [item for item in widget.findChildren(QtWidgets.QDialog) if item.isVisible()]
    [viewer] = dialog.findChildren(QtWidgets.QPlainTextEdit)
    assert viewer.toPlainText() == "import cadquery as cq\n" and viewer.isReadOnly()
    dialog.close()
    target = tmp_path / "out.step"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))
    widget.save_button.click()
    assert target.read_bytes() == STEP and "Saved out.step." in widget.log.toPlainText()


def test_show_panel_docks_one_panel_on_the_right(app, monkeypatch):
    main = QtWidgets.QMainWindow()
    params = {}

    class Params:
        def GetString(self, name, default):
            return params.get(name, default)

        def SetString(self, name, value):
            params[name] = value

    observers = []
    fake_app = types.SimpleNamespace(
        ParamGet=lambda path: Params(), ActiveDocument=None, addDocumentObserver=observers.append
    )
    monkeypatch.setitem(sys.modules, "FreeCAD", fake_app)
    monkeypatch.setitem(sys.modules, "FreeCADGui", types.SimpleNamespace(getMainWindow=lambda: main))
    monkeypatch.setitem(sys.modules, "Part", types.SimpleNamespace(read=None))
    monkeypatch.setattr(panel_module, "PANELS", {})
    panel_module.show_panel()
    panel_module.show_panel()
    docks = main.findChildren(QtWidgets.QDockWidget)
    assert len(docks) == 1 and main.dockWidgetArea(docks[0]) == QtCore.Qt.DockWidgetArea.RightDockWidgetArea
    assert isinstance(docks[0].widget(), QtWidgets.QScrollArea) and isinstance(docks[0].widget().widget(), Panel)
    assert len(observers) == 1


def test_the_card_shows_the_current_part_and_sends_its_edits(app):
    widget, server, document = make(app, confirm(), verified, confirm())
    assert widget.spec_status.text() == NO_PART and widget.spec_box.toPlainText() == ""
    widget.message.setPlainText("a plate")
    widget.send_button.click()
    wait(app, lambda: widget.status.text() == "Ready.")
    widget.approve_button.click()
    wait(app, lambda: document.inserted)
    assert widget.spec_status.text() == CURRENT and json.loads(widget.spec_box.toPlainText()) == SPEC
    widget.spec_box.setPlainText(json.dumps({**SPEC, "body": {**SPEC["body"], "height": 9}}))
    widget.edit_button.click()
    wait(app, lambda: len(server.calls) == 3)
    endpoint, payload = server.calls[2][1:]
    assert endpoint == "message" and payload["edited_spec"]["body"]["height"] == 9 and payload["base_revision"] == 1


def test_the_log_always_shows_the_newest_message(app):
    widget, _, _ = make(app)
    widget.resize(360, 700)
    widget.show()
    for _ in range(30):
        widget.approve_button.click()
    app.processEvents()
    bar = widget.log.verticalScrollBar()
    bar.setValue(0)
    widget.approve_button.click()
    app.processEvents()
    assert bar.maximum() > 0 and bar.value() == bar.maximum()
    widget.close()


def test_the_card_buttons_sit_in_two_rows(app):
    widget, _, _ = make(app)
    card = widget.approve_button.parentWidget().layout()
    [grid] = [card.itemAt(index).layout() for index in range(card.count()) if card.itemAt(index).layout()]
    positions = [
        grid.getItemPosition(grid.indexOf(button))[:2]
        for button in (widget.approve_button, widget.edit_button, widget.answer_button, widget.cancel_button)
    ]
    assert positions == [(0, 0), (0, 1), (1, 0), (1, 1)]


def test_save_step_starts_in_the_documents_folder(app, monkeypatch):
    widget, _, _ = make(app, confirm(), verified)
    widget.message.setPlainText("a plate")
    widget.send_button.click()
    wait(app, lambda: widget.status.text() == "Ready.")
    widget.approve_button.click()
    wait(app, lambda: "revision 1" in widget.log.toPlainText())
    asked = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *args: asked.append(args[2]) or ("", ""))
    widget.save_button.click()
    assert asked == [str(Path("C:/parts") / "text2part_r1.step")]


def part(revision, height):
    return {"spec": {**SPEC, "body": {**SPEC["body"], "height": height}}, "revision": revision, "program": None}


def card(widget):
    return json.loads(widget.spec_box.toPlainText())["body"]["height"]


def test_the_card_follows_undo_and_redo_but_keeps_unsent_edits(app):
    widget, _, document = make(app)
    document.change(part(1, 5), part(2, 7))
    wait(app, lambda: widget.spec_status.text() == CURRENT)
    assert card(widget) == 7 and widget.controller.session.part["revision"] == 2
    widget.spec_box.setPlainText(json.dumps({**SPEC, "body": {**SPEC["body"], "height": 9}}))
    document.change(part(1, 5), part(2, 7))
    app.processEvents()
    assert card(widget) == 9
    document.change(part(1, 5))
    wait(app, lambda: card(widget) == 5)
    assert widget.controller.session.part["revision"] == 1 and widget.spec_status.text() == CURRENT
    document.change(part(1, 5), part(2, 7))
    wait(app, lambda: card(widget) == 7)
    document.change()
    wait(app, lambda: widget.spec_status.text() == NO_PART)
    assert widget.spec_box.toPlainText() == "" and widget.controller.session.part is None


def test_a_specification_waiting_for_approval_is_not_replaced_by_undo(app):
    widget, _, document = make(app, confirm())
    widget.message.setPlainText("a plate")
    widget.send_button.click()
    wait(app, lambda: widget.status.text() == "Ready.")
    document.change(part(1, 7))
    app.processEvents()
    assert json.loads(widget.spec_box.toPlainText()) == SPEC and widget.spec_status.text() != CURRENT


def test_many_document_events_refresh_the_card_once(app, monkeypatch):
    widget, _, document = make(app)
    calls = []
    monkeypatch.setattr(widget.controller, "sync", lambda: calls.append(1))
    for _ in range(5):
        document.poke()
    app.processEvents()
    assert calls == [1]


def test_the_specification_box_has_room_in_a_short_panel(app):
    widget, _, _ = make(app)
    scroll = panel_module.docked(widget)
    scroll.show()
    for height in (600, 300):
        scroll.resize(360, height)
        app.processEvents()
        lines = widget.spec_box.viewport().height() / widget.spec_box.fontMetrics().lineSpacing()
        assert lines >= panel_module.SPEC_LINES
    scroll.close()


def test_a_short_dock_scrolls_instead_of_squeezing_the_card(app):
    widget, _, document = make(app)
    document.change(part(1, 5))
    wait(app, lambda: widget.spec_status.text() == CURRENT)
    scroll = panel_module.docked(widget)
    width = max(360, widget.minimumSizeHint().width())
    scroll.resize(width, 400)
    scroll.show()
    app.processEvents()
    box = widget.spec_box.geometry()
    box_bottom = widget.spec_box.parentWidget().mapTo(widget, box.bottomLeft()).y()
    button_top = widget.approve_button.parentWidget().mapTo(widget, widget.approve_button.geometry().topLeft()).y()
    assert box_bottom < button_top and scroll.verticalScrollBar().maximum() > 0
    assert isinstance(scroll, QtWidgets.QScrollArea) and scroll.widgetResizable()
    for text in (widget.log, widget.spec_box, widget.message):
        assert text.sizeHint().height() == text.minimumSizeHint().height()
    scroll.resize(width, widget.heightForWidth(width - scroll.verticalScrollBar().sizeHint().width()))
    app.processEvents()
    assert scroll.verticalScrollBar().maximum() == 0
    scroll.close()


def test_the_boxes_follow_a_font_that_arrives_after_the_panel_is_built(app):
    widget, _, _ = make(app)
    scroll = panel_module.docked(widget)
    scroll.resize(360, 400)
    scroll.show()
    app.processEvents()
    font = widget.font()
    font.setPixelSize(2 * QtGui.QFontInfo(font).pixelSize())
    for box in (widget.log, widget.spec_box, widget.message):
        box.setFont(font)
    app.processEvents()
    app.processEvents()
    for box, lines in ((widget.log, panel_module.LOG_LINES), (widget.spec_box, panel_module.SPEC_LINES)):
        assert box.viewport().height() / box.fontMetrics().lineSpacing() >= lines
    assert widget.message.height() == panel_module.lines_high(widget.message, panel_module.MESSAGE_LINES)
    scroll.resize(360, 1200)
    app.processEvents()
    assert widget.message.height() == panel_module.lines_high(widget.message, panel_module.MESSAGE_LINES)
    scroll.close()
