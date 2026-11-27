import importlib
import runpy
import sys
import types
from pathlib import Path

import pytest

ADDON = Path(__file__).parent.parent / "freecad_addon" / "text2part"


class Workbench:
    def __init__(self):
        self.toolbars, self.menus = [], []

    def appendToolbar(self, name, commands):
        self.toolbars.append((name, commands))

    def appendMenu(self, name, commands):
        self.menus.append((name, commands))


@pytest.fixture
def freecad(monkeypatch):
    gui = types.SimpleNamespace(Workbench=Workbench, commands={}, workbenches=[])
    gui.addCommand = lambda name, command: gui.commands.update({name: command})
    gui.addWorkbench = gui.workbenches.append
    shown = []
    monkeypatch.setitem(sys.modules, "FreeCADGui", gui)
    monkeypatch.setitem(sys.modules, "t2p.panel", types.SimpleNamespace(show_panel=lambda: shown.append(1)))
    monkeypatch.delitem(sys.modules, "t2p.workbench", raising=False)
    workbench = importlib.import_module("t2p.workbench")
    yield gui, shown, workbench
    sys.modules.pop("t2p.workbench", None)


def test_init_gui_registers_the_workbench(freecad):
    gui, _, workbench = freecad
    runpy.run_path(str(ADDON / "InitGui.py"))
    [bench] = gui.workbenches
    assert isinstance(bench, workbench.Text2PartWorkbench) and bench.GetClassName() == "Gui::PythonWorkbench"
    assert Path(bench.Icon).is_file() and Path(bench.Icon).name == "text2part.svg"


def test_the_workbench_adds_a_command_that_opens_the_panel(freecad):
    gui, shown, workbench = freecad
    bench = workbench.Text2PartWorkbench()
    bench.Initialize()
    command = gui.commands[workbench.COMMAND]
    assert bench.toolbars == [("text2part", [workbench.COMMAND])] and bench.menus == bench.toolbars
    assert command.IsActive() and Path(command.GetResources()["Pixmap"]).is_file()
    bench.Activated()
    command.Activated()
    assert shown == [1, 1] and bench.Deactivated() is None
