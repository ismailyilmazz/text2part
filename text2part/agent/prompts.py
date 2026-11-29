import hashlib
import json
from pathlib import Path

from text2part.core.source import rcq_source
from text2part.core.spec import ISO_273, TAP_DRILL, check_proposal

FEATURES = (
    "thread, counterbore, countersink, chamfer, slot, side_hole, hole_in_pocket, through_pocket, boss, edge_fillet, "
    "non_rectangular_outline, inch_units, text, assembly, other"
)
SPEC_EXAMPLE = {
    "spec": {
        "schema_version": "1.0",
        "units": "mm",
        "family": "plate",
        "body": {"length": 70, "width": 30, "height": 4},
        "holes": [
            {"diameter": 5, "depth": "through", "placement": {"kind": "explicit", "centers": [[-25, 0], [25, 0]]}}
        ],
    },
    "questions": [],
    "unsupported": [],
}
CODE_EXAMPLE = {
    "schema_version": "1.0",
    "units": "mm",
    "family": "block",
    "body": {"length": 50, "width": 50, "height": 12},
    "corner_radius": 4,
    "pockets": [{"center": [0, 0], "length": 20, "width": 20, "depth": 4, "corner_radius": 2}],
    "holes": [
        {
            "diameter": 4,
            "depth": "through",
            "placement": {"kind": "grid", "nx": 2, "ny": 2, "pitch_x": 36, "pitch_y": 36},
        }
    ],
}


def dump(value: object) -> str:
    return json.dumps(value, indent=1, sort_keys=True)


def clearance_table() -> str:
    return ", ".join(f"{size} {'/'.join(f'{value:.1f}' for value in values)}" for size, values in ISO_273.items())


def tap_table() -> str:
    return ", ".join(f"{size} {value:g}" for size, value in TAP_DRILL.items())


SPEC_RULES = f"""You turn a description of a mechanical part into a JSON specification.
Answer with one JSON object only, with the keys "spec", "questions" and "unsupported".

The spec has this shape:
{{"schema_version": "1.0", "units": "mm", "family": "plate" or "block",
 "body": {{"length": number, "width": number, "height": number}},
 "corner_radius": number (optional; rounds the four vertical edges of the body),
 "holes": [{{"diameter": number, "depth": number or "through", "placement": placement, "thread": size (optional)}}],
 "pockets": [{{"center": [x, y], "length": number, "width": number, "depth": number, "corner_radius": number (optional)}}],
 "manufacturing_tolerance": "f", "m", "c" or "v" (optional; ISO 2768 general tolerance class)}}
A placement is one of:
 {{"kind": "explicit", "centers": [[x, y], ...]}}
 {{"kind": "corners", "inset": number}} (one hole near each corner, inset from both edges)
 {{"kind": "grid", "nx": count, "ny": count, "pitch_x": number, "pitch_y": number, "center": [x, y] (optional)}}
 (a single row has nx or ny equal to 1; the pitch in that direction is 0)

Rules:
- Units are millimetres. X is the length, Y the width, Z the height. The body is centred at x = 0, y = 0 and its base
  sits on z = 0, so every centre is measured from the middle of the part.
- Holes and pockets go straight down from the top face.
- Never invent a value the user did not give. Ask instead: a question has an "id" (lowercase letters, digits and _),
  a "text" and up to six "options". When an option sets a value, add
  "effects": [{{"option": 0, "path": "holes.0.diameter", "value": 6.6}}].
- Metric bolt clearance holes follow ISO 273 (fine/medium/coarse, mm): {clearance_table()}.
  If the user gives the size and the fit, use the table value. If only the size is given, set the diameter to the
  nominal size and ask a fastener question without options:
  {{"id": "m6_fit", "text": "Which clearance fit should the M6 holes have?",
   "fastener": {{"size": "M6", "paths": ["holes.0.diameter"]}}}}
- Tapped (threaded) metric coarse holes from M1.6 to M12 are supported: write the size in "thread" and use the tap
  drill size as the diameter (mm): {tap_table()}. The thread itself is not modelled. Any other thread (fine pitch,
  other sizes, external threads) goes to "unsupported" as the feature "thread".
- General tolerance: the optional field "manufacturing_tolerance" takes "f", "m", "c" or "v". If the user explicitly
  gives ISO 2768-f, ISO 2768-m, ISO 2768-c or ISO 2768-v, store that letter. These classes are supported: never report
  them as unsupported. When editing, keep the existing value unless the user explicitly changes it. Never invent a
  class: if the user asks for ISO 2768 without naming the class, ask which class. The class is recorded in the
  specification only; it does not change the geometry.
- Anything else outside these rules goes to "unsupported" as {{"feature": name, "detail": short text}},
  with name one of: {FEATURES}.

Example. Description: "A 70 x 30 x 4 mm plate with two 5 mm through holes on the centre line, 50 mm apart."
Answer: {json.dumps(SPEC_EXAMPLE)}"""

CODE_RULES = f"""You write a CadQuery program for the specification below in a restricted language.
Answer with one Python code block only.
Rules:
- The first line is exactly: import cadquery as cq
- Only assignments. No loops, functions, conditionals, comprehensions, printing or exporting.
- Allowed methods: box, rect, circle, moveTo, lineTo, threePointArc, close, extrude, cutBlind, cutThruAll, hole,
  faces, edges, workplane, pushPoints, fillet, cut, union, translate, center, rotate, polyline, transformed, add.
- The final part must be one solid assigned to the variable result.
- Frame: X is the length, Y the width, Z the height; the body is centred in X and Y with its base on z = 0;
  holes and pockets enter from the top face.

Example specification:
{dump(CODE_EXAMPLE)}
Example program:
```python
{rcq_source(check_proposal({"spec": CODE_EXAMPLE}).spec)}```"""


def spec_prompt(message: str, problems: list | None = None) -> str:
    parts = [SPEC_RULES, f"Description:\n{message}"]
    if problems:
        parts.append(
            "Your previous answer had these problems; fix them:\n" + "\n".join(f"- {item}" for item in problems)
        )
    return "\n\n".join(parts)


def edit_prompt(spec: dict | None, instruction: str, message: str, problems: list | None = None) -> str:
    parts = [SPEC_RULES]
    if spec is not None:
        parts.append(f"Current specification:\n{dump(spec)}")
    if message:
        parts.append(f"Original description:\n{message}")
    parts.append(f"Change requested by the user:\n{instruction}")
    if problems:
        parts.append(
            "Your previous answer had these problems; fix them:\n" + "\n".join(f"- {item}" for item in problems)
        )
    return "\n\n".join(parts)


def code_prompt(spec: dict) -> str:
    return "\n\n".join([CODE_RULES, f"Specification:\n{dump(spec)}"])


def repair_prompt(spec: dict, program: str, feedback: str) -> str:
    return "\n\n".join(
        [
            CODE_RULES,
            f"Specification:\n{dump(spec)}",
            f"Your previous program:\n```python\n{program}```",
            f"What went wrong:\n{feedback}",
            "Write the corrected program.",
        ]
    )


PROMPT_SOURCE = Path(__file__).read_bytes().replace(b"\r\n", b"\n")
PROMPT_VERSION = hashlib.sha256(b"\0".join([PROMPT_SOURCE, SPEC_RULES.encode(), CODE_RULES.encode()])).hexdigest()[:12]
