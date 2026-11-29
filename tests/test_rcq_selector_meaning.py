import random
import re

import cadquery as cq
import pytest
from cadquery.selectors import StringSyntaxSelector

from text2part.rcq.compiler import compile_source
from text2part.rcq.executor import Limits, run_program
from text2part.rcq.grammar import MAX_SELECTOR, MAX_STRING, parse_selector

ATOMS = [f"{sign}{axis}" for sign in ("", ">", "<", "+", "-", "|", "#") for axis in "XYZ"]
SOLID = cq.Workplane("XY").box(10, 12, 14).faces(">Z").workplane().hole(4)
KINDS = ("faces", "edges")


def key(item: object) -> tuple:
    return (item.geomType(), *(round(value, 6) for value in item.Center().toTuple()))


def chosen(kind: str, selector: str) -> frozenset:
    return frozenset(key(item) for item in getattr(SOLID, kind)(selector).vals())


EVERYTHING = {kind: frozenset(key(item) for item in getattr(SOLID, kind)().vals()) for kind in KINDS}
SINGLE = {kind: {atom: chosen(kind, atom) for atom in ATOMS} for kind in KINDS}


def meaning(text: str, kind: str) -> frozenset:
    tokens = re.findall(r"\(|\)|and|or|not|[<>+\-|#]?[XYZ]", text)
    assert "".join(tokens) == text.replace(" ", "")
    position = 0

    def take() -> str:
        nonlocal position
        position += 1
        return tokens[position - 1]

    def peek() -> str | None:
        return tokens[position] if position < len(tokens) else None

    def factor() -> frozenset:
        token = take()
        if token == "not":
            return EVERYTHING[kind] - factor()
        if token == "(":
            inner = union()
            assert take() == ")"
            return inner
        return SINGLE[kind][token]

    def intersection() -> frozenset:
        found = factor()
        while peek() == "and":
            take()
            found &= factor()
        return found

    def union() -> frozenset:
        found = intersection()
        while peek() == "or":
            take()
            found |= intersection()
        return found

    result = union()
    assert position == len(tokens)
    return result


def written(randomness: random.Random, depth: int) -> tuple:
    roll = randomness.random()
    if depth == 0 or roll < 0.3:
        return ("atom", randomness.choice(ATOMS))
    if roll < 0.5:
        return ("not", written(randomness, depth - 1))
    kind = randomness.choice(("and", "or"))
    return (kind, written(randomness, depth - 1), written(randomness, depth - 1))


def text_of(randomness: random.Random, node: tuple) -> str:
    kind = node[0]
    if kind == "atom":
        text = node[1]
    elif kind == "not":
        inner = node[1]
        body = text_of(randomness, inner)
        text = "not " + (f"({body})" if inner[0] in ("and", "or") else body)
    else:
        parts = []
        for child in node[1:]:
            body = text_of(randomness, child)
            parts.append(f"({body})" if kind == "and" and child[0] == "or" else body)
        text = f" {kind} ".join(parts)
    return f"({text})" if randomness.random() < 0.15 else text


def samples(count: int) -> list:
    randomness = random.Random(2768)
    found = set()
    while len(found) < count:
        text = text_of(randomness, written(randomness, 3))
        if len(text) <= MAX_STRING:
            found.add(text)
    return sorted(found)


@pytest.mark.parametrize(
    ("text", "faces"),
    [
        ("#Z and not +X or -Y", {"+Y", "-X", "-Y"}),
        ("not +X or -Y", {"+Y", "+Z", "-X", "-Y", "-Z", "hole"}),
        ("not (+X or -Y)", {"+Y", "+Z", "-X", "-Z", "hole"}),
        ("+Z or +X and #Z", {"+Z", "+X"}),
        ("(+Z or +X) and #Z", {"+X"}),
    ],
)
def test_known_selectors_pick_the_faces_their_text_means(text, faces):
    names = {(0.0, 0.0, 7.0): "+Z", (0.0, 0.0, -7.0): "-Z", (5.0, 0.0, 0.0): "+X", (-5.0, 0.0, 0.0): "-X"}
    names |= {(0.0, 6.0, 0.0): "+Y", (0.0, -6.0, 0.0): "-Y"}
    picked = {
        names.get(tuple(round(v, 6) for v in face.Center().toTuple()), "hole")
        for face in SOLID.faces(parse_selector(text)).vals()
    }
    assert picked == faces


@pytest.mark.parametrize("text", samples(300))
def test_cadquery_applies_the_meaning_the_compiler_intends(text):
    canonical = parse_selector(text)
    StringSyntaxSelector(canonical)
    for kind in KINDS:
        assert chosen(kind, canonical) == meaning(text, kind), kind
    assert parse_selector(canonical) == canonical and len(canonical) <= MAX_SELECTOR


def test_the_samples_cover_not_inside_and_and_or():
    texts = samples(300)
    assert sum(1 for text in texts if re.search(r"(and|or) not", text)) > 30
    assert sum(1 for text in texts if re.search(r"not \S+ (and|or)", text)) > 30
    assert all(meaning(text, "faces") != EVERYTHING["faces"] or "not" in text or "or" in text for text in texts)


def test_the_longest_nesting_still_fits_after_brackets_are_added():
    text = "not " * 7 + ">Z"
    canonical = parse_selector(text[:MAX_STRING])
    assert len(text[:MAX_STRING]) <= MAX_STRING and len(canonical) <= MAX_SELECTOR
    assert chosen("faces", canonical) == meaning(text[:MAX_STRING], "faces")


def test_a_selector_with_not_inside_and_runs_in_the_worker():
    source = (
        "import cadquery as cq\n"
        'result = cq.Workplane("XY").box(10, 12, 14).faces("#Z and not +X and not |Y").workplane().hole(2)\n'
    )
    execution = run_program(compile_source(source), Limits(wall_seconds=120.0, cpu_seconds=60))
    assert execution.ok, execution.error
    assert execution.valid and abs(execution.volume - (10 * 12 * 14 - 3.141592653589793 * 10)) < 1e-6
