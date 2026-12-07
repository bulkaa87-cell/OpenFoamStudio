"""Edit zones in the 3D view (T54).

The person grabs a face of the domain (the wind tunnel) or of a refinement
box and drags it along its normal. The face snaps to a grid (CAD snap, not
the snap of snappyHexMesh); the step of the grid is the background cell by
default, or a step that the person sets.

The module has two parts:

* the geometry (no Qt): the faces, a camera model, the pick of a face under
  the cursor, the drag of a face, the snap. The tests use it without a
  window;
* `ZoneEditor`, an event filter on the widget of the 3D view. The same
  filter works for both paths of the «3D» tab: foamview (fs_view3d.Plotter,
  GpuWidget) and the VTK fallback (pyvistaqt QtInteractor). Both widgets are
  Qt widgets, and both plotters give the same camera values (position,
  focal point, up, view angle, parallel projection). Thus no change in the
  Rust part of foamview is necessary.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass

import numpy as np

import fs_case as fc
from fs_i18n import tr

# Limits of the multiples of the body length: the same as the fields of the
# «Domain» tab (fs_panels.DomainPanel).
DOMAIN_RANGE = {"upstream": (0.5, 50.0), "downstream": (1.0, 80.0),
                "side": (0.5, 50.0), "side_ymax": (0.5, 50.0),
                "above": (0.5, 50.0), "below": (0.5, 50.0)}
GROUND_RANGE = (-100.0, 100.0)
# The field of each wall of the domain.
WALL_FIELD = {"xmin": "upstream", "xmax": "downstream", "ymin": "side",
              "ymax": "side_ymax", "zmin": "below", "zmax": "above"}


def wall_mult(d: fc.DomainCfg, wall: str) -> float:
    """The distance of a wall from the body, in body lengths."""
    return d.side_plus if wall == "ymax" else getattr(d, WALL_FIELD[wall])


def wall_label(wall: str, ground: bool = False):
    """The name of a wall that the person sees."""
    if wall == "zmin" and ground:
        return tr("ground", ctx="wall")
    return {"xmin": tr("inlet", ctx="wall"), "xmax": tr("outlet", ctx="wall"),
            "ymin": tr("side Y-", ctx="wall"), "ymax": tr("side Y+", ctx="wall"),
            "zmin": tr("bottom", ctx="wall"),
            "zmax": tr("top", ctx="wall")}[wall]


@dataclass
class Face:
    """A face that can be dragged: of the domain (`box` = -1) or of the
    refinement box number `box`."""
    box: int
    wall: str
    quad: np.ndarray            # (4, 3)

    @property
    def axis(self) -> int:
        return fc._WALL_AXIS[self.wall][0]

    @property
    def side(self) -> int:
        return fc._WALL_AXIS[self.wall][1]

    @property
    def centre(self) -> np.ndarray:
        return self.quad.mean(axis=0)

    @property
    def key(self) -> tuple:
        return (self.box, self.wall)


def _box_corners(lo, hi) -> list:
    return [tuple(hi[a] if s > 0 else lo[a] for a, s in enumerate(sides))
            for sides in fc._HEX_SIDES]


def domain_faces(cfg: fc.CaseCfg) -> list[Face]:
    v = np.asarray(cfg.domain_vertices, float)
    return [Face(-1, w, v[list(f)]) for w, f in fc.HEX_FACES.items()]


def box_faces(cfg: fc.CaseCfg) -> list[Face]:
    out = []
    for i, b in enumerate(cfg.mesh.boxes):
        v = np.asarray(_box_corners(b.min, b.max), float)
        out += [Face(i, w, v[list(f)]) for w, f in fc.HEX_FACES.items()]
    return out


def find_face(cfg: fc.CaseCfg, key) -> Face | None:
    box, wall = key
    faces = domain_faces(cfg) if box < 0 else [
        f for f in box_faces(cfg) if f.box == box]
    return next((f for f in faces if f.wall == wall), None)


# --------------------------------------------------------------------------
# Camera model: world <-> widget pixels (logical, y down)
# --------------------------------------------------------------------------

def _unit(v) -> np.ndarray:
    v = np.asarray(v, float)
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-300 else v


class CameraModel:
    """The camera of a plotter as numbers. The same model as VTK: the view
    angle is vertical, parallel_scale is the half height of the view."""

    def __init__(self, position, focal_point, up, view_angle: float,
                 parallel: bool, scale: float, size: tuple[int, int]):
        self.pos = np.asarray(position, float)
        f = _unit(np.asarray(focal_point, float) - self.pos)
        r = _unit(np.cross(f, np.asarray(up, float)))
        self.f, self.r, self.u = f, r, np.cross(r, f)
        self.tan = math.tan(math.radians(float(view_angle)) / 2.0)
        self.parallel = bool(parallel)
        self.scale = float(scale)
        self.w, self.h = max(int(size[0]), 1), max(int(size[1]), 1)
        self.aspect = self.w / self.h

    @classmethod
    def of(cls, plotter, size) -> "CameraModel":
        c = plotter.camera
        return cls(c.position, c.focal_point, c.up, c.view_angle,
                   c.parallel_projection, c.parallel_scale, size)

    def to_screen(self, p) -> np.ndarray:
        d = np.asarray(p, float) - self.pos
        if self.parallel:
            x = (d @ self.r) / (self.scale * self.aspect)
            y = (d @ self.u) / self.scale
        else:
            z = max(float(d @ self.f), 1e-12)
            x = (d @ self.r) / (z * self.tan * self.aspect)
            y = (d @ self.u) / (z * self.tan)
        return np.array([(x + 1.0) * 0.5 * self.w, (1.0 - y) * 0.5 * self.h])

    def ray(self, xy) -> tuple[np.ndarray, np.ndarray]:
        x = 2.0 * float(xy[0]) / self.w - 1.0
        y = 1.0 - 2.0 * float(xy[1]) / self.h
        if self.parallel:
            o = (self.pos + self.r * x * self.scale * self.aspect
                 + self.u * y * self.scale)
            return o, self.f.copy()
        d = self.f + self.r * x * self.tan * self.aspect + self.u * y * self.tan
        return self.pos.copy(), _unit(d)


# --------------------------------------------------------------------------
# Pick
# --------------------------------------------------------------------------

def _ray_tri(o, d, a, b, c) -> float | None:
    """Möller-Trumbore: the distance along the ray, or None."""
    e1, e2 = b - a, c - a
    p = np.cross(d, e2)
    det = float(e1 @ p)
    if abs(det) < 1e-18:
        return None
    inv = 1.0 / det
    s = o - a
    u = float(s @ p) * inv
    if u < -1e-9 or u > 1 + 1e-9:
        return None
    q = np.cross(s, e1)
    v = float(d @ q) * inv
    if v < -1e-9 or u + v > 1 + 1e-9:
        return None
    t = float(e2 @ q) * inv
    return t if t > 0 else None


def ray_quad(o, d, quad) -> float | None:
    hits = [t for t in (_ray_tri(o, d, quad[0], quad[1], quad[2]),
                        _ray_tri(o, d, quad[0], quad[2], quad[3]))
            if t is not None]
    return min(hits) if hits else None


def pick(faces: list[Face], o, d) -> Face | None:
    """The face under the ray. A refinement box wins over the domain: the
    domain is around everything, and its near face would always hide the
    boxes. Within a group, the nearest hit wins (the camera outside a box:
    its front face; inside: the face that the ray goes out through)."""
    for group in ([f for f in faces if f.box >= 0],
                  [f for f in faces if f.box < 0]):
        best, best_t = None, math.inf
        for f in group:
            t = ray_quad(o, d, f.quad)
            if t is not None and t < best_t:
                best, best_t = f, t
        if best is not None:
            return best
    return None


def axis_param(anchor, axis: int, o, d) -> float | None:
    """The parameter t of the point on the line anchor + t*e(axis) nearest
    to the ray (o, d). None: the line is parallel to the ray."""
    e = np.zeros(3)
    e[axis] = 1.0
    w0 = np.asarray(anchor, float) - o
    b = float(e @ d)
    c = float(d @ d)
    denom = c - b * b
    if abs(denom) < 1e-6 * c:
        return None
    return (b * float(d @ w0) - c * float(e @ w0)) / denom


def snap(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(value / step) * step


# --------------------------------------------------------------------------
# Change the configuration
# --------------------------------------------------------------------------

def wall_coord(cfg: fc.CaseCfg, face_key) -> float:
    """The position of the face along its axis (the wall before the tilt)."""
    box, wall = face_key
    a, s = fc._WALL_AXIS[wall]
    if box < 0:
        return cfg.bounds[2 * a + (1 if s > 0 else 0)]
    b = cfg.mesh.boxes[box]
    return (b.max if s > 0 else b.min)[a]


def set_wall(cfg: fc.CaseCfg, face_key, coord: float, min_size: float) -> float:
    """Put the face at `coord` (clamped). Returns the position it got."""
    box, wall = face_key
    a, s = fc._WALL_AXIS[wall]
    if box >= 0:
        b = cfg.mesh.boxes[box]
        lo, hi = list(b.min), list(b.max)
        env = cfg.domain_envelope
        if s > 0:
            coord = min(max(coord, lo[a] + min_size), env[2 * a + 1])
            hi[a] = coord
        else:
            coord = max(min(coord, hi[a] - min_size), env[2 * a])
            lo[a] = coord
        b.min, b.max = tuple(lo), tuple(hi)
        # A box that the person moved is theirs: a rebuild of the boxes
        # must not put it back (fs_case.sync_zone_boxes, MeshPanel.sync_box).
        if b.name != "nearBody":
            b.source = "manual"
            b.moved_by_hand = True
        return coord
    d = cfg.domain
    L = max(cfg.body_length, 1e-12)
    lo, hi = cfg.bbox_min, cfg.bbox_max
    if wall == "zmin" and d.ground:
        top = min(GROUND_RANGE[1], lo[2])
        d.ground_offset = min(max(coord, GROUND_RANGE[0]), top)
        return d.ground_offset
    name = WALL_FIELD[wall]
    if s > 0:
        mult = (coord - hi[a]) / L
    else:
        mult = (lo[a] - coord) / L
    r0, r1 = DOMAIN_RANGE[name]
    mult = min(max(mult, r0), r1)
    if wall == "ymin" and d.side_ymax is None:
        d.side_ymax = d.side            # each side moves alone (T54)
    setattr(d, name, mult)
    return hi[a] + mult * L if s > 0 else lo[a] - mult * L


def snapshot(cfg: fc.CaseCfg) -> dict:
    """What a drag can change: to cancel it (Esc) or to undo it."""
    m = cfg.mesh
    return {"domain": copy.deepcopy(cfg.domain),
            "boxes": copy.deepcopy(m.boxes),
            "box_manual": m.box_manual, "box_min": m.box_min,
            "box_max": m.box_max}


def restore(cfg: fc.CaseCfg, snap_: dict) -> None:
    # Into the SAME objects: the panels keep references to cfg.domain.
    d = cfg.domain
    for k, v in vars(snap_["domain"]).items():
        setattr(d, k, v)
    m = cfg.mesh
    m.boxes = copy.deepcopy(snap_["boxes"])
    m.box_manual = snap_["box_manual"]
    m.box_min, m.box_max = snap_["box_min"], snap_["box_max"]


def undo_record(before: dict, cfg: fc.CaseCfg) -> dict:
    """Only what a drag changed. A later undo must not take back the edits
    that the person made in the panels after the drag."""
    d_now = vars(cfg.domain)
    dom = {k: v for k, v in vars(before["domain"]).items()
           if d_now.get(k) != v}
    old = {b.name: b for b in before["boxes"]}
    boxes = {}
    for b in cfg.mesh.boxes:
        o = old.get(b.name)
        if o is None:
            continue
        was = (tuple(o.min), tuple(o.max), o.source, o.moved_by_hand)
        if was != (tuple(b.min), tuple(b.max), b.source, b.moved_by_hand):
            boxes[b.name] = was
    near = ((before["box_manual"], before["box_min"], before["box_max"])
            if "nearBody" in boxes else None)
    return {"domain": dom, "boxes": boxes, "near": near}


def apply_undo(cfg: fc.CaseCfg, rec: dict) -> None:
    for k, v in rec["domain"].items():
        setattr(cfg.domain, k, v)
    for b in cfg.mesh.boxes:
        if b.name in rec["boxes"]:
            b.min, b.max, b.source, b.moved_by_hand = rec["boxes"][b.name]
    if rec["near"] is not None:
        m = cfg.mesh
        m.box_manual, m.box_min, m.box_max = rec["near"]


def face_text(cfg: fc.CaseCfg, face_key):
    """The face and its value, for the line under the view."""
    box, wall = face_key
    coord = wall_coord(cfg, face_key)
    axis = "XYZ"[fc._WALL_AXIS[wall][0]]
    if box >= 0:
        b = cfg.mesh.boxes[box]
        return tr("Box “{name}”, face {side}{axis}: {axis} = {value:.4g} m",
                  name=b.name, side="+" if fc._WALL_AXIS[wall][1] > 0 else "−",
                  axis=axis, value=coord)
    d = cfg.domain
    if wall == "zmin" and d.ground:
        return tr("Domain, {wall}: Z = {value:.4g} m",
                  wall=wall_label(wall, True), value=coord)
    mult = wall_mult(d, wall)
    return tr("Domain, {wall}: {mult:.3g} L, {axis} = {value:.4g} m",
              wall=wall_label(wall), mult=mult, axis=axis, value=coord)


# --------------------------------------------------------------------------
# The event filter
# --------------------------------------------------------------------------

try:
    from PySide6 import QtCore
except ImportError:                     # the geometry works without Qt
    QtCore = None


if QtCore is not None:

    class ZoneEditor(QtCore.QObject):
        """Hover and drag of the faces on the widget of the 3D view.

        host: the window side, with these calls:
            host.zone_cfg() -> CaseCfg
            host.zone_layer(key) -> bool     (the layer "domain"/"box" shows)
            host.zone_locked() -> bool       (the mesh of the project is locked)
            host.zone_allowed() -> bool      (asks to release the lock)
            host.zone_live(face_key)         (the cfg changed in a drag)
            host.zone_commit(face_key, changed)  (the drag ended)
            host.zone_hover(face_key | None) (the face under the cursor)
            host.zone_snap() -> (on, step_m) (step 0: background cell)
        """

        def __init__(self, widget, plotter, host, parent=None):
            super().__init__(parent)
            self.widget = widget
            self.plotter = plotter
            self.host = host
            self.enabled = False
            self.hover = None           # face key
            self.drag = None            # dict while a face is dragged
            self.undo: list[dict] = []

        # --- on / off --------------------------------------------------------
        def set_enabled(self, on: bool) -> None:
            on = bool(on)
            if on == self.enabled:
                return
            self.enabled = on
            if on:
                self._tracking = self.widget.hasMouseTracking()
                self.widget.setMouseTracking(True)
                self.widget.installEventFilter(self)
            else:
                self.cancel()
                self.widget.removeEventFilter(self)
                self.widget.setMouseTracking(getattr(self, "_tracking", False))
                self._set_hover(None)

        # --- geometry under the cursor --------------------------------------
        def camera(self) -> CameraModel:
            return CameraModel.of(self.plotter, (self.widget.width(),
                                                 self.widget.height()))

        def faces(self) -> list[Face]:
            cfg = self.host.zone_cfg()
            out = []
            if self.host.zone_layer("box"):
                out += box_faces(cfg)
            if self.host.zone_layer("domain"):
                out += domain_faces(cfg)
            return out

        def face_at(self, xy) -> Face | None:
            o, d = self.camera().ray(xy)
            return pick(self.faces(), o, d)

        def _set_hover(self, key) -> None:
            if key != self.hover:
                self.hover = key
                if key is None:
                    self.widget.unsetCursor()
                else:
                    self.widget.setCursor(QtCore.Qt.SizeAllCursor)
                self.host.zone_hover(key)

        # --- drag -----------------------------------------------------------
        def press(self, xy) -> bool:
            f = self.face_at(xy)
            if f is None:
                return False
            if self.host.zone_locked():
                # The question is a modal dialog: the mouse button is
                # released over it. Thus no drag now; after a «yes» the
                # person drags again. And no rotation of the camera either.
                self.host.zone_allowed()
                return True
            cfg = self.host.zone_cfg()
            # The face can be another one after the question of the lock.
            f = find_face(cfg, f.key) or f
            on, step = self.host.zone_snap()
            if step <= 0:
                step = cfg.base_cell
            o, d = self.camera().ray(xy)
            anchor = f.centre
            t0 = axis_param(anchor, f.axis, o, d)
            self.drag = {"key": f.key, "anchor": anchor, "axis": f.axis,
                         "t0": t0 or 0.0, "coord0": wall_coord(cfg, f.key),
                         "step": step, "before": snapshot(cfg),
                         "moved": False}
            self._set_hover(f.key)
            return True

        def move(self, xy, free: bool = False) -> None:
            g = self.drag
            if g is None:
                return
            o, d = self.camera().ray(xy)
            t = axis_param(g["anchor"], g["axis"], o, d)
            if t is None:
                return
            cfg = self.host.zone_cfg()
            coord = g["coord0"] + (t - g["t0"])
            on, _ = self.host.zone_snap()
            if on and not free:
                coord = snap(coord, g["step"])
            min_size = g["step"] if on else 0.05 * g["step"]
            got = set_wall(cfg, g["key"], coord, min_size)
            g["moved"] = g["moved"] or abs(got - g["coord0"]) > 1e-12
            self.host.zone_live(g["key"])

        def release(self) -> None:
            g, self.drag = self.drag, None
            if g is None:
                return
            if g["moved"]:
                self.undo.append(undo_record(g["before"],
                                             self.host.zone_cfg()))
                del self.undo[:-50]
            self.host.zone_commit(g["key"], g["moved"])

        def cancel(self) -> None:
            """Esc: the face goes back to where it was at the press."""
            g, self.drag = self.drag, None
            if g is None:
                return
            restore(self.host.zone_cfg(), g["before"])
            self.host.zone_live(g["key"])
            self.host.zone_commit(g["key"], g["moved"])

        def undo_last(self) -> bool:
            if self.drag is not None or not self.undo:
                return False
            if self.host.zone_locked() and not self.host.zone_allowed():
                return False
            apply_undo(self.host.zone_cfg(), self.undo.pop())
            self.host.zone_live(None)
            self.host.zone_commit(None, True)
            return True

        # --- Qt events ----------------------------------------------------------
        def eventFilter(self, obj, event):          # noqa: N802 (Qt name)
            if not self.enabled or obj is not self.widget:
                return False
            t = event.type()
            E = QtCore.QEvent
            Qt = QtCore.Qt
            if t == E.MouseButtonPress:
                if (event.button() == Qt.LeftButton and not (
                        event.modifiers() & (Qt.ShiftModifier
                                             | Qt.ControlModifier))):
                    pos = event.position()
                    if self.press((pos.x(), pos.y())):
                        self.widget.setFocus()
                        return True
                return False
            if t == E.MouseMove:
                pos = event.position()
                if self.drag is not None:
                    if not event.buttons() & Qt.LeftButton:
                        self.release()      # the release went elsewhere
                        return True
                    self.move((pos.x(), pos.y()), free=bool(
                        event.modifiers() & Qt.ShiftModifier))
                    return True
                if not event.buttons():
                    f = self.face_at((pos.x(), pos.y()))
                    self._set_hover(f.key if f is not None else None)
                return False
            if t == E.MouseButtonRelease:
                if self.drag is not None:
                    self.release()
                    return True
                return False
            if t == E.KeyPress:
                if event.key() == Qt.Key_Escape and self.drag is not None:
                    self.cancel()
                    return True
                if (event.key() == Qt.Key_Z
                        and event.modifiers() & Qt.ControlModifier
                        and self.drag is None):
                    return self.undo_last()
                return False
            if t == E.Leave and self.drag is None:
                self._set_hover(None)
            return False
