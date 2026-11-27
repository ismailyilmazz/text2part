from pathlib import Path

import FreeCADGui

ICON = str(Path(__file__).resolve().parent.parent / "resources" / "text2part.svg")
COMMAND = "Text2Part_ShowPanel"


class ShowPanel:
    def GetResources(self) -> dict:
        return {"MenuText": "text2part panel", "ToolTip": "Show the text2part chat panel", "Pixmap": ICON}

    def Activated(self) -> None:
        from t2p.panel import show_panel

        show_panel()

    def IsActive(self) -> bool:
        return True


class Text2PartWorkbench(FreeCADGui.Workbench):
    MenuText = "text2part"
    ToolTip = "Describe a part in English and get a verified CAD part"
    Icon = ICON

    def Initialize(self) -> None:
        FreeCADGui.addCommand(COMMAND, ShowPanel())
        self.appendToolbar("text2part", [COMMAND])
        self.appendMenu("text2part", [COMMAND])

    def Activated(self) -> None:
        from t2p.panel import show_panel

        show_panel()

    def Deactivated(self) -> None:
        return None

    def GetClassName(self) -> str:
        return "Gui::PythonWorkbench"
