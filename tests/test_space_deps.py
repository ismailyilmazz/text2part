import tomllib
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).parent.parent
SPACE_EXTRAS = ("", "mcp", "oauth")


def pins() -> dict:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lines = project["dependencies"] + project["optional-dependencies"]["server"]
    return {Requirement(line).name: Requirement(line) for line in lines}


def clashes(ours: dict, needs: list) -> list:
    found = []
    for line in needs:
        need = Requirement(line)
        if need.name not in ours:
            continue
        if need.marker is not None and not any(need.marker.evaluate({"extra": extra}) for extra in SPACE_EXTRAS):
            continue
        version = next(iter(ours[need.name].specifier)).version
        if not need.specifier.contains(version, prereleases=True):
            found.append(f"{need.name}=={version} but gradio needs {need.specifier}")
    return found


def test_the_installed_gradio_is_the_pinned_one():
    assert metadata.version("gradio") == next(iter(pins()["gradio"].specifier)).version


def test_our_pins_fit_the_gradio_extras_the_space_build_installs():
    assert clashes(pins(), metadata.requires("gradio") or []) == []


def test_a_pin_outside_an_extras_range_is_caught():
    ours = {"pydantic": Requirement("pydantic==2.14.3")}
    needs = ["pydantic<=2.12.5,>=2.11.10; extra == 'mcp'", "pydantic<=3.0,>=2.0"]
    assert clashes(ours, needs) == ["pydantic==2.14.3 but gradio needs <=2.12.5,>=2.11.10"]
