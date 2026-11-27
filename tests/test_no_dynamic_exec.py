import ast
import builtins
import json
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PACKAGE = ROOT / "text2part"
ADDON = ROOT / "freecad_addon"
DEPLOY = ROOT / "deploy"
FORBIDDEN_NAMES = {
    "exec",
    "eval",
    "compile",
    "__import__",
    "globals",
    "locals",
    "vars",
    "breakpoint",
    "input",
    "doCommand",
    "doCommandGui",
    "doCommandSkip",
    "runCommand",
    "runMacro",
    "loadFile",
    "QProcess",
    "openUrl",
    "startDetached",
    "openDocument",
}
FORBIDDEN_MODULES = {
    "importlib",
    "pickle",
    "marshal",
    "shelve",
    "runpy",
    "code",
    "codeop",
    "ctypes",
    "pty",
    "socket",
    "builtins",
    "operator",
    "types",
    "webbrowser",
}
SYS_ATTRIBUTES = {"argv", "executable", "exit", "path", "platform", "stderr", "stdin", "stdout"}
ALLOWED_MODULES = {"importlib.metadata"}
ALLOWED_DUNDERS = {"__init__", "__name__", "__version__", "__file__"}
REFLECTION = {"getattr", "setattr", "delattr", "hasattr"}
ADDON_FILES = sorted(path for path in ADDON.rglob("*") if path.is_file() and path.suffix != ".pyc")
ADDON_SUFFIXES = {".py", ".FCMacro", ".xml", ".svg", ".png", ".md"}
ADDON_MODULES = {"subprocess", "os", "shutil", "multiprocessing", "pty", "signal"}
FILES = (
    sorted(PACKAGE.rglob("*.py"))
    + [path for path in ADDON_FILES if path.suffix in (".py", ".FCMacro")]
    + sorted(DEPLOY.rglob("*.py"))
)
GRAPH_FILE = "agent/graph.py"


def forbidden_module(name):
    return name.split(".")[0] in FORBIDDEN_MODULES and name not in ALLOWED_MODULES


def dunder(name):
    return name.startswith("__") and name.endswith("__") and name not in ALLOWED_DUNDERS


def graph_build(node):
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "compile"
        and isinstance(node.value, ast.Name)
        and node.value.id == "builder"
    )


def problems(tree, graph_file=False):
    found = []
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in REFLECTION and id(node) not in called:
            found.append((node.lineno, f"{node.id} used as a value"))
        if isinstance(node, ast.Name) and (node.id in FORBIDDEN_NAMES or dunder(node.id)):
            found.append((node.lineno, node.id))
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES and not (graph_file and graph_build(node)):
            found.append((node.lineno, node.attr))
        if isinstance(node, ast.Attribute) and node.attr.startswith("__") and node.attr not in ALLOWED_DUNDERS:
            found.append((node.lineno, node.attr))
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            if not (isinstance(node.value, ast.Name) and node.value.id == "self"):
                found.append((node.lineno, f"assignment to {node.attr} outside self"))
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "sys"
            and node.attr not in SYS_ATTRIBUTES
        ):
            found.append((node.lineno, f"sys.{node.attr}"))
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.extend(
                (node.lineno, f"import of {item.name}")
                for item in node.names
                if any(part in FORBIDDEN_NAMES for part in item.name.split("."))
            )
        if isinstance(node, ast.Import):
            found.extend((node.lineno, item.name) for item in node.names if forbidden_module(item.name))
        if isinstance(node, ast.ImportFrom) and forbidden_module(node.module or ""):
            found.append((node.lineno, node.module))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in REFLECTION:
            name = node.args[1] if len(node.args) > 1 else None
            if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                found.append((node.lineno, f"{node.func.id} with a name that is not a constant"))
            elif name.value in FORBIDDEN_NAMES or name.value.startswith("__"):
                found.append((node.lineno, f"{node.func.id} with {name.value}"))
        if isinstance(node, ast.keyword) and node.arg == "shell":
            found.append((node.value.lineno, "shell argument"))
    return found


def test_the_package_has_files_to_scan():
    names = {path.relative_to(ROOT).as_posix() for path in FILES}
    assert {f"text2part/rcq/{name}.py" for name in ("compiler", "executor", "worker", "grammar", "ir")} <= names
    assert {f"freecad_addon/text2part/t2p/{name}.py" for name in ("client", "session", "texts")} <= names


def test_the_addon_holds_only_known_kinds_of_files():
    assert {path.suffix for path in ADDON_FILES} <= ADDON_SUFFIXES


def addon_problems(tree):
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(item.name for item in node.names if item.name.split(".")[0] in ADDON_MODULES)
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in ADDON_MODULES:
            found.append(node.module)
    return found


def test_the_addon_does_not_start_processes():
    found = {}
    for path in FILES:
        if ADDON in path.parents:
            issues = addon_problems(ast.parse(path.read_text(encoding="utf-8")))
            if issues:
                found[path.relative_to(ROOT).as_posix()] = issues
    assert found == {}
    for sample in ("import subprocess", "import os.path", "from os import system", "from shutil import rmtree"):
        assert addon_problems(ast.parse(sample)), sample


def test_package_source_has_no_dynamic_execution():
    found = {}
    for path in FILES:
        name = path.relative_to(ROOT).as_posix()
        issues = problems(ast.parse(path.read_text(encoding="utf-8")), graph_file=name == f"text2part/{GRAPH_FILE}")
        if issues:
            found[name] = issues
    assert found == {}


def bindings(tree):
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            found.append((node.id, node))
        elif isinstance(node, ast.arg):
            found.append((node.arg, node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append((node.name, node))
        elif isinstance(node, ast.alias):
            found.append(((node.asname or node.name).split(".")[0], node))
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            found.extend((name, node) for name in node.names)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            found.append((node.name, node))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            found.append((node.rest, node))
        elif type(node).__name__ in ("TypeVar", "ParamSpec", "TypeVarTuple"):
            found.append((node.name, node))
    return found


def graph_build_problems(tree):
    names = bindings(tree)
    builder = [node for name, node in names if name == "builder"]
    graph = [node for name, node in names if name == "StateGraph"]
    if len([node for node in ast.walk(tree) if graph_build(node)]) != 1:
        return ["there must be exactly one builder.compile"]
    if len(builder) != 1 or not isinstance(builder[0], ast.Name):
        return ["builder must be bound exactly once, by a plain assignment"]
    if len(graph) != 1 or not isinstance(graph[0], ast.alias) or graph[0].asname is not None:
        return ["StateGraph must be bound exactly once, by an import without a new name"]
    assignments = [node for node in ast.walk(tree) if isinstance(node, ast.Assign) and builder[0] in node.targets]
    value = assignments[0].value if len(assignments) == 1 and len(assignments[0].targets) == 1 else None
    if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "StateGraph"):
        return ["builder must be the result of StateGraph(...)"]
    sources = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and graph[0] in node.names]
    if len(sources) != 1 or sources[0].module != "langgraph.graph" or sources[0].level != 0:
        return ["StateGraph must come from langgraph.graph"]
    return []


GRAPH_SOURCE = (PACKAGE / GRAPH_FILE).read_text(encoding="utf-8")
IMPORT = "from langgraph.graph import END, START, StateGraph\n"
BUILD = "    return builder.compile(checkpointer=checkpointer)"
ASSIGN = "    builder = StateGraph(State)\n"


def test_only_the_langgraph_builder_may_call_compile():
    build = "builder.compile(checkpointer=saver)"
    assert problems(ast.parse(build))
    assert problems(ast.parse(build), graph_file=True) == []
    for sample in ("re.compile('a')", "compile('1', 'f', 'eval')", "self.builder.compile()", "graph.compile()"):
        assert problems(ast.parse(sample), graph_file=True), sample
    assert graph_build_problems(ast.parse(GRAPH_SOURCE)) == []


@pytest.mark.parametrize(
    "old, new",
    [
        (IMPORT, IMPORT + "\n\ndef StateGraph(state):\n    return state\n"),
        (IMPORT, IMPORT + "import builtins as builder\n"),
        (IMPORT, IMPORT + "\n\nclass builder:\n    pass\n"),
        (IMPORT, "from langgraph.graph import END, START\nfrom elsewhere import StateGraph\n"),
        (IMPORT, "from langgraph.graph import END, START\nfrom langgraph.graph import StateGraph as StateGraph\n"),
        (IMPORT, IMPORT + "try:\n    pass\nexcept Exception as StateGraph:\n    pass\n"),
        (IMPORT, IMPORT + "for builder in []:\n    pass\n"),
        (ASSIGN, "    builder = make(State)\n"),
        (ASSIGN, "    builder = other = StateGraph(State)\n"),
        (ASSIGN, ASSIGN + "    global builder\n"),
        (BUILD, "    builder.compile()\n" + BUILD),
        (BUILD, "    return other.compile(checkpointer=checkpointer)"),
        (
            "def build_graph(agent: Agent, checkpointer: object)",
            "def build_graph(agent: Agent, checkpointer: object, builder=None)",
        ),
    ],
)
def test_the_graph_exception_rejects_changed_sources(old, new):
    assert GRAPH_SOURCE.count(old) == 1
    tree = ast.parse(GRAPH_SOURCE.replace(old, new))
    assert graph_build_problems(tree) or problems(tree, graph_file=True)


def test_the_scan_detects_what_it_forbids():
    samples = [
        "exec('1')",
        "eval('1')",
        "compile('1', 'f', 'eval')",
        "__import__('os')",
        "import importlib",
        "from pickle import loads",
        "import importlib.util",
        "getattr(w, name)",
        "getattr(w, 'a' + 'b')",
        "x.__class__",
        "w.__getattribute__('box')",
        "subprocess.run('ls', shell=True)",
        "re.compile('a')",
        "__builtins__['exec']('1')",
        "import builtins",
        "from operator import attrgetter",
        "getattr(x, 'eval')",
        "getattr(x, '__dict__')",
        "setattr(builder, 'compile', f)",
        "import langgraph.graph as lg\nlg.StateGraph = f",
        "sys.modules['builtins']",
        "import types",
        "FreeCADGui.doCommand(text)",
        "Gui.runCommand('Std_Macro')",
        "FreeCAD.loadFile(path)",
        "QtCore.QProcess.startDetached(program)",
        "QtGui.QDesktopServices.openUrl(link)",
        "list(map(setattr, [o], [name], [v]))",
        "functools.partial(setattr, o, name, v)()",
        "run = getattr",
        "from PySide6.QtCore import QProcess as P\nP().start('x')",
        "from PySide6 import QtCore\nQtCore.QProcess",
        "import webbrowser\nwebbrowser.open(u)",
        "FreeCAD.openDocument(path)",
    ]
    for sample in samples:
        assert problems(ast.parse(sample)), sample
    assert problems(ast.parse("getattr(signal, 'SIGKILL', None)")) == []
    assert problems(ast.parse("import importlib.metadata")) == []


def test_method_table_entries_call_only_their_own_method():
    from text2part.rcq.grammar import SIGNATURES

    tree = ast.parse((PACKAGE / "rcq" / "worker.py").read_text(encoding="utf-8"))
    table = next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "METHOD_TABLE"
    )
    names = []
    for key, entry in zip(table.keys, table.values):
        assert isinstance(key, ast.Constant) and isinstance(entry, ast.Lambda)
        receiver, arguments = (item.arg for item in entry.args.args)
        body = entry.body
        assert isinstance(body, ast.Call) and isinstance(body.func, ast.Attribute)
        assert isinstance(body.func.value, ast.Name) and body.func.value.id == receiver
        assert body.func.attr == key.value
        calls = [node for node in ast.walk(body) if isinstance(node, ast.Call)]
        assert calls == [body]
        for node in ast.walk(body):
            if isinstance(node, ast.Name):
                assert node.id in (receiver, arguments)
            if isinstance(node, ast.Subscript):
                assert isinstance(node.value, ast.Name) and node.value.id == arguments
                assert isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)
        used = {node.slice.value for node in ast.walk(body) if isinstance(node, ast.Subscript)}
        assert used == {param.name for param in SIGNATURES[key.value]}
        names.append(key.value)
    assert sorted(names) == sorted(SIGNATURES)
    assert len(names) == len(set(names))


def test_package_code_never_calls_compile_exec_or_eval_at_runtime(monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver

    from text2part.agent import graph
    from text2part.agent.models import ScriptedModel
    from text2part.agent.service import Service

    calls = []
    package = PACKAGE.resolve()

    def spy(name, original):
        def wrapper(*args, **kwargs):
            caller = Path(sys._getframe(1).f_code.co_filename).resolve()
            if package in caller.parents:
                calls.append((name, str(caller)))
            return original(*args, **kwargs)

        return wrapper

    for name in ("compile", "exec", "eval"):
        monkeypatch.setattr(builtins, name, spy(name, getattr(builtins, name)))
    golden = PACKAGE.parent / "tests" / "golden" / "specs" / "P1.json"
    reply = json.dumps(json.loads(golden.read_text(encoding="utf-8"))["proposal"])
    compiled = graph.build_graph(graph.Agent(ScriptedModel({"SPEC": [reply]})), InMemorySaver())
    response = Service(compiled).message({"request_id": str(uuid.uuid4()), "message": "a plate"})
    assert response["phase"] == "confirm"
    assert calls == []
    assert graph.StateGraph.__module__ == "langgraph.graph.state"
    assert type(compiled).__module__ == "langgraph.graph.state"
