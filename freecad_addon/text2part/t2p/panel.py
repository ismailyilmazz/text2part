import json
import threading
import time

try:
    from PySide6 import QtCore, QtGui, QtWidgets
except ImportError:
    from PySide2 import QtCore, QtGui, QtWidgets

from t2p.controller import Controller
from t2p.session import Session

PLAIN = QtCore.Qt.TextFormat.PlainText
SERVER_ORDER = ("space", "local")
SERVER_LABELS = {"space": "Hugging Face Space", "local": "This computer (127.0.0.1:7860)"}
NO_QUESTION = "No open question."
CURRENT = "This is the current part. Edit it and press 'Send edits' for a new revision, or describe a change below."
NO_PART = "No part yet. Describe one below, or paste a specification and press 'Send edits'."
SPEC_LINES = 8
LOG_LINES = 4
PANELS = {}


class Bridge(QtCore.QObject):
    done = QtCore.Signal(object, object)

    def __init__(self):
        super().__init__()
        self.done.connect(self.deliver)

    @QtCore.Slot(object, object)
    def deliver(self, callback: object, result: object) -> None:
        callback(result)

    def run(self, work: object, callback: object) -> None:
        threading.Thread(target=lambda: self.done.emit(callback, work()), daemon=True).start()


class Settings:
    def __init__(self, app: object):
        self.params = app.ParamGet("User parameter:BaseApp/Preferences/Mod/text2part")

    def server(self) -> str:
        return self.params.GetString("Server", "space")

    def set_server(self, name: str) -> None:
        self.params.SetString("Server", name)


def plain_label(text: str = "") -> QtWidgets.QLabel:
    label = QtWidgets.QLabel(text)
    label.setTextFormat(PLAIN)
    label.setWordWrap(True)
    return label


def fixed_font() -> QtGui.QFont:
    return QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)


def lines_high(box: QtWidgets.QPlainTextEdit, lines: int) -> int:
    margin = int(box.document().documentMargin() * 2) + box.frameWidth() * 2
    return box.fontMetrics().lineSpacing() * lines + margin


class TextBox(QtWidgets.QPlainTextEdit):
    def __init__(self, lines: int):
        super().__init__()
        self.lines = lines

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(super().sizeHint().width(), lines_high(self, self.lines))


class Panel(QtWidgets.QWidget):
    poked = QtCore.Signal()

    def __init__(self, document: object, settings: object, parent: object = None, call: object = None):
        super().__init__(parent)
        self.setMinimumWidth(320)
        self.bridge = Bridge()
        self.started = None
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.queued = False
        self.poked.connect(self.refresh, QtCore.Qt.ConnectionType.QueuedConnection)
        self.build()
        self.controller = Controller(Session(), self, document, self.bridge.run, settings, call=call)
        document.watch(self.poke)
        chosen = self.controller.server()
        self.server_box.setCurrentIndex(SERVER_ORDER.index(chosen))
        self.connect_signals()
        self.controller.start_up()
        self.show_current()

    def build(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("Server:"))
        self.server_box = QtWidgets.QComboBox()
        self.server_box.addItems([SERVER_LABELS[name] for name in SERVER_ORDER])
        row.addWidget(self.server_box, 1)
        layout.addLayout(row)

        self.log = TextBox(LOG_LINES)
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setMinimumHeight(lines_high(self.log, LOG_LINES))
        layout.addWidget(self.log, 1)
        self.status = plain_label("Ready.")
        layout.addWidget(self.status)

        group = QtWidgets.QGroupBox("Specification")
        card = QtWidgets.QVBoxLayout(group)
        self.spec_status = plain_label("No specification yet.")
        card.addWidget(self.spec_status)
        self.spec_box = TextBox(SPEC_LINES)
        self.spec_box.setFont(fixed_font())
        self.spec_box.setMinimumHeight(lines_high(self.spec_box, SPEC_LINES))
        card.addWidget(self.spec_box, 1)
        self.question = plain_label(NO_QUESTION)
        card.addWidget(self.question)
        self.options = QtWidgets.QComboBox()
        card.addWidget(self.options)
        self.free_answer = QtWidgets.QLineEdit()
        self.free_answer.setPlaceholderText("Your answer, when the question has no options")
        card.addWidget(self.free_answer)
        buttons = QtWidgets.QGridLayout()
        self.approve_button = QtWidgets.QPushButton("Approve")
        self.edit_button = QtWidgets.QPushButton("Send edits")
        self.answer_button = QtWidgets.QPushButton("Answer")
        self.cancel_button = QtWidgets.QPushButton("Cancel")
        for index, button in enumerate((self.approve_button, self.edit_button, self.answer_button, self.cancel_button)):
            buttons.addWidget(button, index // 2, index % 2)
        card.addLayout(buttons)
        layout.addWidget(group, 2)

        tools = QtWidgets.QHBoxLayout()
        self.again_button = QtWidgets.QPushButton("Try again")
        self.code_button = QtWidgets.QPushButton("Show code")
        self.save_button = QtWidgets.QPushButton("Save STEP")
        for button in (self.again_button, self.code_button, self.save_button):
            tools.addWidget(button)
        layout.addLayout(tools)

        self.message = QtWidgets.QPlainTextEdit()
        self.message.setPlaceholderText("Describe the part, or the change you want, in English.")
        self.message.setMaximumHeight(90)
        layout.addWidget(self.message)
        bottom = QtWidgets.QHBoxLayout()
        self.new_part = QtWidgets.QCheckBox("New part")
        self.send_button = QtWidgets.QPushButton("Send")
        bottom.addWidget(self.new_part)
        bottom.addStretch(1)
        bottom.addWidget(self.send_button)
        layout.addLayout(bottom)
        self.show_question(None)

    def connect_signals(self) -> None:
        self.server_box.currentIndexChanged.connect(self.server_changed)
        self.send_button.clicked.connect(self.send)
        self.approve_button.clicked.connect(self.controller.approve)
        self.edit_button.clicked.connect(self.send_edits)
        self.answer_button.clicked.connect(self.answer)
        self.cancel_button.clicked.connect(self.controller.cancel)
        self.again_button.clicked.connect(self.controller.again)
        self.code_button.clicked.connect(self.controller.show_code)
        self.save_button.clicked.connect(self.controller.save_step)

    def server_changed(self, index: int) -> None:
        if 0 <= index < len(SERVER_ORDER):
            self.controller.choose_server(SERVER_ORDER[index])

    def send(self) -> None:
        text = self.message.toPlainText()
        busy = self.controller.session.busy()
        self.controller.send(text, self.new_part.isChecked())
        if not busy and self.controller.session.busy():
            self.message.clear()
            self.new_part.setChecked(False)

    def send_edits(self) -> None:
        busy = self.controller.session.busy()
        self.controller.edit(self.spec_box.toPlainText(), self.new_part.isChecked())
        if not busy and self.controller.session.busy():
            self.new_part.setChecked(False)

    def answer(self) -> None:
        option = self.options.currentIndex() if self.options.count() else None
        self.controller.answer(option=option, text=self.free_answer.text())

    def present(self, view: object) -> None:
        for line in view.lines:
            self.log.appendPlainText(line)
        self.log.appendPlainText("")
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())
        if view.kind == "confirm":
            self.show_card(view)
        elif view.kind == "done":
            self.show_current()
            self.show_question(None)
        elif "resend" in view.actions:
            self.show_question(None)

    def poke(self) -> None:
        if not self.queued:
            self.queued = True
            self.poked.emit()

    def refresh(self) -> None:
        self.queued = False
        session = self.controller.session
        if session.busy() or session.waiting is not None:
            return
        version = session.version
        self.controller.sync()
        if session.version != version:
            self.show_current()

    def show_current(self) -> None:
        part = self.controller.session.part
        if part is None:
            self.spec_box.setPlainText("")
            self.spec_status.setText(NO_PART)
            return
        self.spec_box.setPlainText(json.dumps(part["spec"], indent=2, ensure_ascii=False))
        self.spec_status.setText(CURRENT)

    def show_card(self, view: object) -> None:
        if isinstance(view.spec, dict):
            self.spec_box.setPlainText(json.dumps(view.spec, indent=2, ensure_ascii=False))
        status = {
            "VALID": "Valid. Approve it, or edit it and press 'Send edits'.",
            "NEEDS_ANSWER": "Waiting for your answer to the question below.",
            "INVALID": "Has problems. Edit it and press 'Send edits'.",
        }
        self.spec_status.setText(status.get(view.spec_status, "Check the specification."))
        self.show_question(view.questions[0] if view.questions else None)

    def show_question(self, question: dict | None) -> None:
        self.options.clear()
        self.free_answer.clear()
        if question is None:
            self.question.setText(NO_QUESTION)
            for item in (self.question, self.options, self.free_answer):
                item.setHidden(True)
            return
        text = question.get("text")
        self.question.setText(text if isinstance(text, str) and text else "The server asked a question.")
        options = question.get("options")
        if isinstance(options, list):
            self.options.addItems([item if isinstance(item, str) else str(item) for item in options])
        self.question.setHidden(False)
        self.options.setHidden(self.options.count() == 0)
        self.free_answer.setHidden(self.options.count() > 0)

    def busy(self, state: bool) -> None:
        if state:
            self.started = time.monotonic()
            self.timer.start()
            self.tick()
            return
        self.timer.stop()
        self.started = None
        self.status.setText("Ready.")

    def tick(self) -> None:
        if self.started is not None:
            self.status.setText(f"Working... {int(time.monotonic() - self.started)} s")

    def code(self, program: str) -> None:
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("text2part program")
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QtWidgets.QVBoxLayout(dialog)
        viewer = QtWidgets.QPlainTextEdit()
        viewer.setReadOnly(True)
        viewer.setFont(fixed_font())
        viewer.setPlainText(program)
        layout.addWidget(viewer)
        close = QtWidgets.QPushButton("Close")
        close.clicked.connect(dialog.close)
        layout.addWidget(close)
        dialog.resize(640, 480)
        dialog.open()

    def ask_path(self, name: str) -> str | None:
        chosen, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save STEP", name, "STEP files (*.step *.stp)")
        return chosen or None


def docked(panel: Panel) -> QtWidgets.QScrollArea:
    scroll = QtWidgets.QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
    scroll.setWidget(panel)
    return scroll


def show_panel() -> None:
    import FreeCAD
    import FreeCADGui
    import Part

    from t2p.document import Document

    dock = PANELS.get("dock")
    if dock is None:
        main = FreeCADGui.getMainWindow()
        dock = QtWidgets.QDockWidget("text2part", main)
        dock.setObjectName("Text2PartPanel")
        dock.setWidget(docked(Panel(Document(FreeCAD, FreeCADGui, Part), Settings(FreeCAD))))
        main.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, dock)
        PANELS["dock"] = dock
    dock.show()
    dock.raise_()
