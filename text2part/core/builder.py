import cadquery as cq

from text2part.core.source import BuildError, hole_tools, pocket_tools, require_valid
from text2part.core.spec import Spec, nominal_volume

VOLUME_RELATIVE_TOLERANCE = 1e-9
VOLUME_ABSOLUTE_TOLERANCE = 1e-6


def build_reference(spec: Spec) -> cq.Solid:
    require_valid(spec)
    body = spec.body
    part = cq.Workplane("XY").box(body.length, body.width, body.height, centered=(True, True, False))
    if spec.corner_radius > 0:
        part = part.edges("|Z").fillet(spec.corner_radius)

    for hole in hole_tools(spec):
        tool = (
            cq.Workplane("XY")
            .workplane(offset=hole.bottom)
            .pushPoints(hole.centers)
            .circle(hole.radius)
            .extrude(hole.length)
        )
        part = part.cut(tool)

    for pocket in pocket_tools(spec):
        tool = (
            cq.Workplane("XY")
            .workplane(offset=pocket.bottom)
            .center(*pocket.center)
            .rect(pocket.length, pocket.width)
            .extrude(pocket.depth)
        )
        if pocket.corner_radius > 0:
            tool = tool.edges("|Z").fillet(pocket.corner_radius)
        part = part.cut(tool)

    shape = part.findSolid()
    solids = shape.Solids()
    if len(solids) != 1 or not solids[0].isValid():
        raise BuildError(f"reference is not a single valid solid: {len(solids)} solids")
    solid = solids[0]
    expected = nominal_volume(spec)
    if abs(solid.Volume() - expected) > VOLUME_ABSOLUTE_TOLERANCE + VOLUME_RELATIVE_TOLERANCE * expected:
        raise BuildError(f"reference volume {solid.Volume():.9g} differs from nominal volume {expected:.9g}")
    return solid
