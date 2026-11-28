from text2part.core.spec import check_proposal

PLACES = 6


def rounded(value: object) -> object:
    return round(value, PLACES) if isinstance(value, float) else value


def shape_of(spec: dict) -> dict | None:
    report = check_proposal({"spec": spec})
    if report.spec is None or report.status != "VALID":
        return None
    parsed = report.spec
    return {
        "body": tuple(rounded(float(value)) for value in (parsed.body.length, parsed.body.width, parsed.body.height)),
        "corner_radius": rounded(parsed.corner_radius),
        "tolerance": parsed.manufacturing_tolerance,
        "holes": sorted(tuple(rounded(value) for value in (h.x, h.y, h.diameter, h.depth)) for h in report.holes),
        "threads": sorted(group.thread for group in parsed.holes if group.thread),
        "pockets": sorted(
            tuple(rounded(float(value)) for value in (*p.center, p.length, p.width, p.depth, p.corner_radius))
            for p in parsed.pockets
        ),
    }


def compare(produced: dict | None, gold: dict) -> dict:
    expected = shape_of(gold)
    if expected is None:
        raise ValueError("the gold specification is not valid")
    found = shape_of(produced) if isinstance(produced, dict) else None
    if found is None:
        return {"valid": False, "exact": False, **{key: False for key in expected}}
    parts = {key: found[key] == expected[key] for key in expected}
    return {"valid": True, "exact": all(parts.values()), **parts}
