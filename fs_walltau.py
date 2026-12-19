"""Wall shear stress from the velocity next to the wall (2026-12-08).

The lines on the body, the «Separation» field and the friction part of
«Face drag, Pa» come from the field wallShearStress. A case can lack it on
some body parts or on all of them. Cases of a script wrote it only for the
wing (the function object had `patches (body_wing)`), and the other parts
had `uniform (0 0 0)`. The program then drew lines only on the wing and
counted no friction on the other parts.

This module gives the stress of such a part from the velocity of the cell
next to each wall face. OpenFOAM computes wallShearStress on a wall the same
way (nuEff times snGrad(U)):

    tau = -(nu + nut_w) * (U_P - U_w)_t / d

U_P is the velocity of the owner cell of the face, U_w the velocity of the
wall (not zero on a rotating wall), (.)_t the part along the face, d the
distance from the face to the centre of the cell, nut_w the nut of the face
(the wall function). tau has the sign of OpenFOAM: it points against the air
next to the wall.

Measured on such a case (0.59 M cells, kOmegaSST, nutkWallFunction): on
the wing, where OpenFOAM wrote tau, the direction agrees with cos 0.9997
(median over the area), and the size with a ratio of 1.000 (median). The
friction drag of each of the 7 parts agrees with the viscous force of the
forces function object of OpenFOAM in 3.3 % or better, the sum in 0.2 %.

Only incompressible cases: a kinematic nu in constant/transportProperties
or constant/physicalProperties. A compressible case needs mu(T): there the
part stays without friction, and the window says so.
"""

from __future__ import annotations

import logging
import os
import re

import numpy as np

import fs_fast
import fs_rsmesh

log = logging.getLogger(__name__)

RE_NUM = r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)"


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def viscosity(case_dir) -> float | None:
    """The kinematic viscosity of an incompressible case, else None."""
    for name in ("transportProperties", "physicalProperties"):
        path = os.path.join(str(case_dir), "constant", name)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = _strip_comments(fh.read())
        except OSError:
            continue
        m = re.search(r"\bnu\s+(?:\[[^\]]*\]\s+)?" + RE_NUM + r"\s*;", text)
        if m and float(m.group(1)) > 0:
            return float(m.group(1))
    return None


def _stamp(folder: str) -> tuple:
    out = []
    for f in ("owner", "neighbour", "boundary"):
        try:
            st = os.stat(os.path.join(folder, f))
            out.append((f, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return tuple(out)


class Owners:
    """The owner cells of the faces of a patch. Reads owner and boundary
    (fs_fast) once for each mesh folder: the latest one with faces up to
    the time, as the readers of the results (fs_rsmesh.instances)."""

    def __init__(self):
        self._key = None
        self._owner: np.ndarray | None = None
        self._patches: dict = {}
        self.n_cells = 0

    def _load(self, case_dir: str, time_name: str) -> None:
        faces_dir, _points = fs_rsmesh.instances(case_dir, time_name)
        key = (faces_dir, _stamp(faces_dir))
        if key == self._key:
            return
        self._owner, self._patches, self.n_cells = None, {}, 0
        self._key = key
        # fs_fast reads the polyMesh of a time folder, or of constant.
        folder = ("" if faces_dir == os.path.join(case_dir, "constant", "polyMesh")
                  else os.path.basename(os.path.dirname(faces_dir)))
        try:
            owner = fs_fast.read_labels(os.path.join(faces_dir, "owner"))
            n_cells = fs_fast.n_cells(case_dir, folder)
            if not n_cells and len(owner):
                # No note in the header: nCells as OpenFOAM counts it, the
                # largest cell number of owner AND neighbour plus one (the
                # last cell can own no face).
                nb = fs_fast.read_labels(os.path.join(faces_dir, "neighbour"))
                n_cells = 1 + max(int(owner.max()),
                                  int(nb.max()) if len(nb) else -1)
            self._patches = fs_fast.boundary(case_dir, folder)
            self._owner, self.n_cells = owner, n_cells
        except (OSError, ValueError) as exc:
            log.warning("fs_walltau: cannot read %s: %s", faces_dir, exc)

    def cells(self, case_dir: str, time_name: str, patch: str) -> np.ndarray | None:
        self._load(str(case_dir), time_name)
        if self._owner is None or patch not in self._patches:
            return None
        start, n = self._patches[patch]
        if start + n > len(self._owner):
            return None
        return self._owner[start:start + n]


def tau_from_cells(mesh, u_cell, centres, nu: float, nut_w=None,
                   u_wall=None) -> np.ndarray | None:
    """tau of each face of the patch `mesh` (kinematic, the sign of
    OpenFOAM) from the velocity `u_cell` (n, 3) and the centre `centres`
    (n, 3) of the cell next to each face. None: the counts do not agree."""
    n = mesh.n_cells
    u_cell = np.asarray(u_cell, dtype=float)
    centres = np.asarray(centres, dtype=float)
    if u_cell.shape != (n, 3) or centres.shape != (n, 3) or not n:
        return None
    got = mesh.compute_normals(cell_normals=True, point_normals=False,
                               consistent_normals=False,
                               auto_orient_normals=False,
                               split_vertices=False)
    nrm = np.asarray(got.cell_data["Normals"], dtype=float)
    fc = np.asarray(mesh.cell_centers().points, dtype=float)
    dist = np.einsum("ij,ij->i", centres - fc, nrm)
    # The cell is on the air side of its face: that side gives the normal.
    nrm = nrm * np.where(dist < 0, -1.0, 1.0)[:, None]
    dist = np.abs(dist)
    du = u_cell if u_wall is None else u_cell - np.asarray(u_wall, dtype=float)
    ut = du - np.einsum("ij,ij->i", du, nrm)[:, None] * nrm
    nu_eff = np.full(n, float(nu))
    if nut_w is not None:
        nu_eff = nu_eff + np.asarray(nut_w, dtype=float).reshape(n)
    tau = np.zeros((n, 3))
    ok = (dist > 0) & np.isfinite(dist) & np.isfinite(ut).all(axis=1)
    tau[ok] = -nu_eff[ok, None] * ut[ok] / dist[ok, None]
    return tau


class Source:
    """`near_wall` of fs_views.part_loads: (patch name, patch mesh) -> tau
    or None. The volume of the time and the owner list are read at the first
    call only, so a case that has tau on all its parts reads nothing more."""

    def __init__(self, results, time: float, owners: Owners | None = None):
        self.results = results
        self.time = float(time)
        self.owners = owners if owners is not None else Owners()
        self._ready: bool | None = None
        self.nu = 0.0
        self.time_name = ""
        self.volume = None

    def _prepare(self) -> bool:
        if self._ready is not None:
            return self._ready
        self._ready = False
        case = str(getattr(self.results, "case_dir", "") or "")
        nu = viscosity(case) if case else None
        name = fs_rsmesh.nearest_time(case, self.time) if nu else None
        if name is None:
            return False
        vol = self.results.internal(self.time)
        if vol is None or "U" not in vol.cell_data:
            return False
        self.nu, self.time_name, self.volume = nu, name, vol
        self._ready = True
        return True

    def __call__(self, name: str, mesh) -> np.ndarray | None:
        try:
            if not self._prepare():
                return None
            ids = self.owners.cells(self.results.case_dir, self.time_name, name)
            vol = self.volume
            # The cell order of the volume must be the order of OpenFOAM: a
            # reader that splits polyhedra adds cells, and then the owner
            # numbers point to other cells.
            if (ids is None or len(ids) != mesh.n_cells or not len(ids)
                    or (self.owners.n_cells and vol.n_cells != self.owners.n_cells)
                    or int(ids.max()) >= vol.n_cells):
                return None
            u = np.asarray(vol.cell_data["U"], dtype=float)[ids]
            uniq, inv = np.unique(ids, return_inverse=True)
            centres = np.asarray(vol.extract_cells(uniq).cell_centers().points,
                                 dtype=float)[inv]
            nut = mesh.cell_data["nut"] if "nut" in mesh.cell_data else None
            u_wall = mesh.cell_data["U"] if "U" in mesh.cell_data else None
            return tau_from_cells(mesh, u, centres, self.nu, nut, u_wall)
        except Exception as exc:            # noqa: BLE001 - no tau then
            log.warning("fs_walltau: %s of %s: %s: %s", name,
                        getattr(self.results, "case_dir", "?"),
                        type(exc).__name__, exc)
            return None
