"""Hide selected route branches without changing their electrical connections."""

from dataclasses import replace
from math import hypot

from circuitlab.layout.board_layers import (
    _partition, layer_wires, remap_wire_layers, set_wire_layer, wire_subset,
)
from circuitlab.layout.checks import mark_crossings, segments_intersect
from circuitlab.layout.wire_edit import merge_strokes


def visible_wires(drawing):
    """Return the visible subset while retaining legacy whole-view visibility."""
    if not drawing.wires_visible:
        return {}
    if not drawing.hidden_wires:
        return drawing.wires
    result = {}
    for net, edges in drawing.wires.items():
        hidden = drawing.hidden_wires.get(net, ())
        if not hidden:
            result[net] = edges
            continue
        shown, _ = _partition(edges, hidden)
        if shown:
            result[net] = shown
    return result


def _rays(edges, at):
    rays = set()
    for edge in edges:
        if not segments_intersect((at, at), edge):
            continue
        for end in edge:
            dx, dy = end[0] - at[0], end[1] - at[1]
            length = hypot(dx, dy)
            if length > 1e-8:
                rays.add((round(dx / length, 8), round(dy / length, 8)))
    return rays


def visible_wire_layout(drawing):
    """Build paint/hit geometry without stale crossing gaps or junction dots."""
    if not drawing.hidden_wires:
        return drawing
    wires = visible_wires(drawing)
    back = {}
    for net, edges in wires.items():
        _, selected = _partition(edges, drawing.underside_wires.get(net, ()))
        if selected:
            back[net] = selected
    result = replace(drawing, wires=wires, underside_wires=back, hidden_wires={},
                     crossings={}, junctions={}, labels=dict(drawing.labels))
    mark_crossings(result)
    faces = [layer_wires(result), layer_wires(result, underside=True)]
    for net, points in drawing.junctions.items():
        retained = result.junctions.setdefault(net, [])
        for at in points:
            if at not in retained and any(len(_rays(face.get(net, ()), at)) >= 3 for face in faces):
                retained.append(at)
        if not retained:
            result.junctions.pop(net, None)
    return result


def _branch(drawing, net, edge, pin, point):
    if edge is None and pin is None:
        return list(drawing.wires.get(net, ()))
    wires = drawing.wires
    connectors = list(drawing.connectors)
    if edge is not None:
        for at in {point for run in drawing.hidden_wires.get(net, ()) for point in run}:
            connectors.append((net, at, "_visibility_boundary", True, False))
    if edge is not None and drawing.underside_wires:
        # A face crossing is not a junction. Restrict a wire click to the face
        # actually containing it, anchoring real attachments to the other face.
        back = wire_subset((edge,), drawing.underside_wires.get(net, ()))
        wires = layer_wires(drawing, underside=back)
        opposite = layer_wires(drawing, underside=not back).get(net, ())
        contacts = {at for run in [*wires.get(net, ()), *opposite] for at in run}
        for at in contacts:
            if (any(segments_intersect((at, at), run) for run in wires.get(net, ()))
                    and any(segments_intersect((at, at), run) for run in opposite)):
                connectors.append((net, at, "_visibility_attachment", True, False))
    temporary = replace(drawing, wires=wires, underside_wires={}, connectors=connectors)
    selected = set_wire_layer(temporary, net, edge=edge, pin=pin, point=point, underside=True)
    return selected.underside_wires.get(net, ())


def set_wire_visible(drawing, net, *, edge=None, pin=None, point=None, visible=False):
    """Hide or restore one clicked branch up to its first junction or terminal.

    With no edge or pin, apply the change to the entire named net.
    Other nets, source geometry, and front/back classifications stay unchanged.
    """
    selected = _branch(drawing, net, edge, pin, point)
    if not selected:
        return drawing
    old = drawing.hidden_wires.get(net, ())
    if visible:
        updated, removed = _partition(old, selected)
        if not removed:
            return drawing
    else:
        if wire_subset(selected, old):
            return drawing
        updated = sorted(merge_strokes([*old, *selected]))
    hidden = dict(drawing.hidden_wires)
    if updated:
        hidden[net] = updated
    else:
        hidden.pop(net, None)
    return replace(drawing, hidden_wires=hidden)


def restore_hidden_wires(drawing, net=None):
    """Restore hidden branches on one net, or on every net when omitted."""
    if not drawing.hidden_wires or net is not None and net not in drawing.hidden_wires:
        return drawing
    hidden = dict(drawing.hidden_wires) if net is not None else {}
    if net is not None:
        hidden.pop(net, None)
    return replace(drawing, hidden_wires=hidden)


def remap_hidden_wires(original, drawing):
    """Retain hidden geometry and source-pin intent after placement or routing."""
    if not original.hidden_wires and not drawing.hidden_wires:
        return drawing
    # Layer classification already handles subsegment coverage, explicit edits,
    # matching source pin identities, and branch limits after a global reroute.
    # Use it as a temporary visibility classification; keep real faces intact.
    previous = replace(original, underside_wires=original.hidden_wires)
    classification = drawing.hidden_wires
    changed = any(getattr(original, name) != getattr(drawing, name)
                  for name in ("symbols", "rotations", "wires", "boundary", "connectors", "grounds"))
    if not classification and original.hidden_wires and changed:
        classification = original.hidden_wires
    current = replace(drawing, underside_wires=classification)
    remapped = remap_wire_layers(previous, current)
    return drawing if remapped.underside_wires == drawing.hidden_wires else replace(
        drawing, hidden_wires=remapped.underside_wires)
