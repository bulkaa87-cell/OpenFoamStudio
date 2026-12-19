"""Кейс з диска → те, що потрібно кадрам: обʼєм, тіла, потік, гвинти.

Кадри роблять і з кейсів, збережених цією програмою (є studio.json з усіма
налаштуваннями), і з тих, що рахувалися скриптом чи вручну. У других нічого
не загублено: усе потрібне лежить у самому кейсі — швидкість і тіла в
controlDict (блок forceCoeffs), гвинти в MRFProperties, в'язкість у
transportProperties. Звідти воно й береться, а що не знайшлося — те просять
у командному рядку.

Модуль не залежить від Qt: ним користується і `tools/render_views.py`, і
тести.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

import fs_case as fc
import fs_library as lib
import fs_post as post
import fs_views as fv
import fs_walltau as walltau
from fs_i18n import tr

# Границі, які тілом не є: їх у кадр не кладемо, навіть якщо про тіла нічого
# не відомо. Назви — ті, що дає сама програма й blockMesh за замовчуванням.
NOT_BODIES = {"inlet", "outlet", "farfield", "top", "bottom", "sides", "side",
              "ground", "front", "back", "left", "right", "symmetry",
              "frontAndBack", "internalMesh"}

RE_NUM = r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def _vector(text: str, key: str):
    m = re.search(key + r"\s*\(\s*" + RE_NUM + r"\s+" + RE_NUM + r"\s+"
                  + RE_NUM + r"\s*\)", text)
    return tuple(float(x) for x in m.groups()) if m else None


def control_facts(case_dir: str | Path) -> dict:
    """Що можна знати про потік і тіла з system/controlDict.

    Ключі (лише ті, що знайшлися): u_inf, rho, direction, a_ref, l_ref, cofr,
    application, patches, patch_words. Тіла — найдовший список
    `patches (...)` серед блоків forceCoeffs: перший блок зазвичай рахує сили
    на всьому тілі, а наступні — по частинах. `patch_words` — усі слова всіх
    тих списків (імена, групи, шаблони на кшталт "body_.*"), без повторів.
    """
    text = _strip_comments(_read(Path(case_dir) / "system" / "controlDict"))
    out: dict = {}
    m = re.search(r"magUInf\s+" + RE_NUM, text)
    if m:
        out["u_inf"] = float(m.group(1))
    m = re.search(r"rhoInf\s+" + RE_NUM, text)
    if m:
        out["rho"] = float(m.group(1))
    m = re.search(r"\bAref\s+" + RE_NUM, text)
    if m:
        out["a_ref"] = float(m.group(1))
    m = re.search(r"\blRef\s+" + RE_NUM, text)
    if m:
        out["l_ref"] = float(m.group(1))
    c = _vector(text, "CofR")
    if c:
        out["cofr"] = c
    d = _vector(text, "dragDir")
    if d and np.linalg.norm(d) > 0:
        out["direction"] = tuple(np.asarray(d) / np.linalg.norm(d))
    m = re.search(r"application\s+(\w+)", text)
    if m:
        out["application"] = m.group(1)
    lists = []
    for block in re.finditer(r"type\s+forceCoeffs\s*;(.*?)\n\s*\}", text,
                             flags=re.S):
        for m in re.finditer(r"patches\s*\(([^)]*)\)", block.group(1)):
            # Імена можуть стояти в лапках: "plane". Лапки — не частина імені.
            lists.append([w.strip("\"'") for w in m.group(1).split()])
    if lists:
        out["patches"] = max(lists, key=len)
        out["patch_words"] = list(dict.fromkeys(w for ls in lists for w in ls))
    return out


def boundary_patches(case_dir: str | Path) -> dict:
    """{patch: (type, [groups])} from constant/polyMesh/boundary, in the order
    of the file (the file is always ASCII)."""
    text = _strip_comments(_read(Path(case_dir) / "constant" / "polyMesh"
                                 / "boundary"))
    out: dict = {}
    for m in re.finditer(r"\n\s*([^\s{}()\";]+)\s*\{([^{}]*)\}", text):
        name, body = m.group(1), m.group(2)
        kind = re.search(r"\btype\s+(\w+)\s*;", body)
        if name == "FoamFile" or not kind:
            continue
        groups = re.search(r"\binGroups\s+(?:List<word>\s*)?(?:\d+\s*)?"
                           r"\(([^)]*)\)", body)
        out[name] = (kind.group(1), groups.group(1).split() if groups else [])
    return out


def _selects(word: str, name: str, groups: list) -> bool:
    """Does a word of `patches (...)` select this patch? Like OpenFOAM: the
    name, a group of the patch, or a regular expression ("body_.*")."""
    if word == name or word in groups:
        return True
    try:
        return re.fullmatch(word, name) is not None
    except re.error:
        return False


# Boundary types that are never a body.
NOT_BODY_TYPES = {"empty", "symmetry", "symmetryPlane", "wedge", "cyclic",
                  "cyclicAMI", "processor", "processorCyclic"}


def body_names(case_dir: str | Path, words=()) -> list:
    """The boundaries of the case that are bodies, in the order of the mesh.

    First the patches that the words of forceCoeffs select (`patch_words`),
    then the walls, then each boundary that is not the domain by its name or
    its type. Better too much than an empty view.
    """
    bnd = boundary_patches(case_dir)
    picked = [n for n, (_kind, groups) in bnd.items()
              if any(_selects(w, n, groups) for w in words)]
    if picked:
        return picked
    walls = [n for n, (kind, _g) in bnd.items()
             if kind == "wall" and n not in NOT_BODIES]
    if walls:
        return walls
    return [n for n, (kind, _g) in bnd.items()
            if n not in NOT_BODIES and kind not in NOT_BODY_TYPES]


def case_cfg(case_dir: str | Path, flow=None):
    """Settings to SHOW the results of a case that has no settings of this
    program (no `cfg` in studio.json: a case of a script, or made by hand).

    The flow comes from the case: speed, density, direction, Aref, lRef and
    CofR from the forceCoeffs blocks of system/controlDict, the viscosity from
    constant/transportProperties, the solver from `application`. What the case
    does not give comes from `flow` (the settings of the window). The bodies
    are `body_names`. Rotating zones, engines and disks of the window do not
    belong to this case: the settings have none.
    """
    facts = control_facts(case_dir)
    cfg = fc.CaseCfg()
    cfg.name = Path(case_dir).name
    if flow is not None:
        cfg.flow = copy.deepcopy(flow)
    f = cfg.flow
    if "u_inf" in facts:
        f.u_inf = float(facts["u_inf"])
    if "rho" in facts:
        f.rho = float(facts["rho"])
    if "a_ref" in facts:
        f.a_ref = float(facts["a_ref"])
    if "l_ref" in facts:
        f.l_ref = float(facts["l_ref"])
    if "cofr" in facts:
        f.cofr = tuple(float(x) for x in facts["cofr"])
    d = facts.get("direction")
    if d is not None:
        # FlowCfg.direction = (cos a cos b, sin b, sin a cos b).
        f.aoa_deg = math.degrees(math.atan2(float(d[2]), float(d[0])))
        f.aos_deg = math.degrees(math.asin(max(-1.0, min(1.0, float(d[1])))))
    nu = kinematic_viscosity(case_dir)
    if nu:
        f.nu = float(nu)
    app = str(facts.get("application", ""))
    if app:
        if app.startswith("rho"):
            f.regime = "supersonic" if "Central" in app else "compressible"
        else:
            f.regime = "incompressible"
        cfg.solver.steady = "simple" in app.lower()
    names = body_names(case_dir, facts.get("patch_words") or ())
    if names:
        cfg.bodies = [fc.BodyPatch(name=n, stl_file="") for n in names]
        cfg.split_patches = len(names) > 1
        cfg.patch = names[0]
    return cfg


def kinematic_viscosity(case_dir: str | Path) -> float | None:
    # One reader of nu for the program: transportProperties, then
    # physicalProperties (OpenFOAM 10 and later).
    return walltau.viscosity(case_dir)


def mrf_rotors(case_dir: str | Path, bodies: dict) -> list:
    """Гвинти з constant/MRFProperties: місце й вісь — звідти, радіус — з
    самого гвинта (найдальша точка його поверхні від осі), бо в цьому
    словнику радіуса немає. Гвинт — це патч, що називається так само, як
    обертова зона."""
    text = _strip_comments(_read(Path(case_dir) / "constant" / "MRFProperties"))
    out = []
    for m in re.finditer(r"(\w+)\s*\{([^{}]*)\}", text):
        body = m.group(2)
        zone = re.search(r"cellZone\s+(\w+)", body)
        origin, axis = _vector(body, "origin"), _vector(body, "axis")
        if not (zone and origin and axis):
            continue
        name = zone.group(1)
        a = fv._unit(axis)
        radius = 0.1
        mesh = bodies.get(name)
        if mesh is not None and mesh.n_points:
            rel = np.asarray(mesh.points) - np.asarray(origin)
            radial = rel - (rel @ a)[:, None] * a
            radius = float(np.linalg.norm(radial, axis=1).max())
        out.append(fv.Rotor(name, tuple(origin), tuple(a), radius, 0.0))
    return out


@dataclass
class LoadedCase:
    view: fv.CaseView
    rotors: list = field(default_factory=list)
    name: str = ""
    time: float = 0.0
    source: str = ""            # звідки взяті налаштування потоку
    notes: list = field(default_factory=list)   # що довелося припустити


def load_case(case_dir: str | Path, *, time: float | None = None,
              label: str = "", u_inf: float | None = None) -> LoadedCase:
    """Читає кейс для кадрів. `u_inf` — явна швидкість, якщо кейс її не каже."""
    case_dir = Path(case_dir)
    name = case_dir.name
    res = post.Results(str(case_dir), name)
    # Лише ті моменти, що відповідають сітці, — як і на вкладці «Результати».
    # Кейс, що накопичив зрізи від інших сіток, інакше дав би пустий обʼєм
    # під виглядом нормального (VTK лише пише «cells do not match» у stderr).
    good, stale = post.matching_times(str(case_dir))
    times = good or list(res.times)
    if not times:
        raise ValueError(tr("Case {name} has no time directories with results.", name=name))
    t = float(time) if time is not None else float(times[-1])
    if t not in times:
        why = (tr(" (time directories {join} are from another mesh)", join=', '.join('%g' % x for x in stale))
               if stale else "")
        raise ValueError(tr("Time {t:g} is not in case {name}; available: {join}{why}.", t=t, name=name, join=", ".join(f"{x:g}" for x in times[-5:]), why=why))
    volume = res.internal(t)
    if volume is None:
        raise ValueError(tr("Cannot read the mesh volume in case {name}.", name=name))

    notes: list = []
    if stale:
        notes.append(tr("time directories {join} are from another mesh — skipped", join=", ".join("%g" % x for x in stale)))
    manifest = lib.read_manifest(case_dir)
    cfg = lib.cfg_from_dict(manifest.get("cfg")) if manifest else None
    facts = control_facts(case_dir)
    if cfg is not None and manifest and manifest.get("cfg"):
        fs = fv.Freestream.from_flow(cfg.flow)
        wanted = [b.name for b in cfg.body_patches]
        source = "studio.json"
    else:
        speed = u_inf if u_inf is not None else facts.get("u_inf")
        if speed is None:
            raise ValueError(
                tr("Case {name} does not give the flow speed (no "
                   "studio.json, no magUInf in controlDict). Set it: "
                   "--u-inf.", name=name))
        nu = kinematic_viscosity(case_dir) or 1.47e-5
        # Густинні розвʼязувачі (rhoSimpleFoam, rhoPimpleFoam, rhoCentralFoam)
        # тримають АБСОЛЮТНИЙ тиск у паскалях, а не кінематичний. Без цього
        # p·ρ дає 1.2e5 Па замість 30, і шкала виходить у 1e5 разів не та.
        # Відлік тиску в словниках не записано — беремо стандартний.
        comp = str(facts.get("application", "")).startswith("rho")
        if comp:
            notes.append(tr("compressible solver: p∞ = 101325 Pa (assumed)"))
        fs = fv.Freestream(u_inf=float(speed),
                           direction=facts.get("direction", (1.0, 0.0, 0.0)),
                           rho=facts.get("rho", 1.225), nu=nu,
                           p_inf=101325.0 if comp else 0.0, compressible=comp)
        wanted = facts.get("patches") or []
        source = "controlDict"
    if u_inf is not None:
        fs = fv.Freestream(u_inf=float(u_inf), direction=fs.direction,
                           rho=fs.rho, p_inf=fs.p_inf, nu=fs.nu,
                           compressible=fs.compressible)
    # Назви з controlDict бувають шаблонами чи групами, яких у сітці нема, —
    # лишаємо лише ті, що справді є. Якщо не лишилось нічого (або про тіла
    # нічого не знаємо) — беремо всі границі, що тілом не є за назвою: краще
    # показати зайве, ніж мовчки намалювати порожнє.
    present = res.patch_names(t)
    unknown = [n for n in wanted if n not in present]
    wanted = [n for n in wanted if n in present]
    if unknown:
        notes.append(tr("no such boundary: {unknown}", unknown=", ".join(unknown)))
    if not wanted:
        wanted = [n for n in present if n not in NOT_BODIES]
    bodies = {n: res.patch(t, n) for n in wanted}
    bodies = {n: m for n, m in bodies.items() if m is not None}

    if cfg is not None and manifest and manifest.get("cfg") and cfg.rotating:
        rotors = [fv.Rotor.from_zone(z) for z in cfg.rotating]
    else:
        rotors = mrf_rotors(case_dir, bodies)
    # A part without wallShearStress gets it from the velocity next to the
    # wall (fs_walltau: cases that wrote it only for the wing, 2026-12-08).
    view = fv.CaseView(volume, bodies, fs, label or name,
                       near_wall=walltau.Source(res, t))
    return LoadedCase(view, rotors, name, t, source, notes)


def load_history(case_dir: str | Path, label: str = "") -> fv.HistoryCase:
    """Ряди коефіцієнтів кейса: сумарні й по частинах. Стаціонарність — з
    маніфесту, а без нього з розвʼязувача в controlDict: для нестаціонарного
    коливання — не біда, а фізика, і вирок про нього інший."""
    import fs_backend as be

    case_dir = Path(case_dir)
    series = be.read_force_coeffs(str(case_dir))
    parts = be.read_body_coeffs(str(case_dir))
    if not series and not parts:
        raise ValueError(tr("Case {name} has no postProcessing with "
                            "coefficients: it was not run, or they were "
                            "removed.", name=case_dir.name))
    manifest = lib.read_manifest(case_dir)
    if manifest and manifest.get("cfg"):
        steady = bool(lib.cfg_from_dict(manifest["cfg"]).solver.steady)
    else:
        text = _strip_comments(_read(case_dir / "system" / "controlDict"))
        app = re.search(r"application\s+(\w+)", text)
        steady = not (app and "pimple" in app.group(1).lower())
    return fv.HistoryCase(label or case_dir.name, series, parts, steady)
