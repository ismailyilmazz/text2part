import json

SPEC_RULES = """You turn a description of a mechanical part into a JSON specification.
Answer with one JSON object only, with the keys "spec", "questions" and "unsupported".
Rules:
- Units are millimetres. X is the length, Y the width, Z the height. The body is centred in X and Y and sits on z = 0.
- Families: "plate" or "block". Body: length, width, height. Optional corner_radius for the vertical body edges.
- Holes enter from the top face. depth is a number or "through". Placement kinds: explicit centers,
  corners with an inset, or a grid with nx, ny, pitch_x, pitch_y and an optional center.
- Pockets enter from the top face: center, length, width, depth and an optional corner_radius.
- Never invent a value the user did not give. Ask a question instead. Each question has an id, a text and up to six
  options. When an option sets a value, add effects: {"option": index, "path": "holes.0.diameter", "value": 6.6}.
- Features outside these rules go to "unsupported" with one of: thread, counterbore, countersink, chamfer, slot,
  side_hole, hole_in_pocket, through_pocket, boss, edge_fillet, non_rectangular_outline, inch_units, text, assembly,
  other."""

CODE_RULES = """You write a CadQuery program for the specification below in a restricted language.
Answer with one Python code block only.
Rules:
- The first line is exactly: import cadquery as cq
- Only assignments. No loops, functions, conditionals, comprehensions, printing or exporting.
- Allowed methods: box, rect, circle, moveTo, lineTo, threePointArc, close, extrude, cutBlind, cutThruAll, hole,
  faces, edges, workplane, pushPoints, fillet, cut, union, translate, center, rotate, polyline, transformed, add.
- The final part must be one solid assigned to the variable result.
- Frame: X is the length, Y the width, Z the height; the body is centred in X and Y with its base on z = 0;
  holes and pockets enter from the top face."""


def dump(value: object) -> str:
    return json.dumps(value, indent=1, sort_keys=True)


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
