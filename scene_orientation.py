"""Сценная ориентация кардинальных участков и разнесение разных перекрёстков.

Модуль работает только поверх уже построенных ``DrawPlan`` (и не изменяет
исходные сегменты в ``plan.description``, сохраняя исходные подписи сторон без
вымышленных градусных румбов и инварианты валидации ``handoff``):

1. Чисто кардинальные/интеркардинальные участки без румбов (все стороны
   ``has_bearing=False`` и лежат в одной прямоугольной сетке номинальных сторон
   света — либо ``0°/90°`` ``northerly/easterly/southerly/westerly``, либо
   ``45°/135°`` ``northeasterly/southeasterly/southwesterly/northwesterly``)
   поворачиваются вокруг собственного перекрёстка ``(0, 0)`` на угол улицы:
   * приоритетно — по эталонному участку сцены на той же ``main_street``, у
     которого есть реальные градусные румбы;
   * иначе (или если эталона нет) — по ``front_street_angle_deg`` из
     ``TAX_MAP_*_angles.json`` рядом с исходными PDF/изображениями.
2. Участки с разными перекрёстками (другая ``cross_street`` при той же или иной
   ``main_street``) не сводятся в одну точку ``(0, 0)`` и не пристыковываются
   вплотную к основному участку — они выносятся отдельной группой с зазором и
   понятным предупреждением.
"""

from __future__ import annotations

from dataclasses import replace as dc_replace
import math
from pathlib import Path
import re
from typing import Any, Iterable, Sequence

import front_street
import map_angle_cache
import street_names
from acad_builder import (
    DrawPlan,
    rotate_plan,
    rotate_plan_in_place,
    translate_plan,
    translate_plan_in_place,
)

_ROTATION_WARN_PREFIX = "участок без градусных румбов (по сторонам света) повёрнут"
_CROSS_WARN_MARKER = "привязан к другому перекрёстку"

_FRONT_SIDE_DEGREES: dict[str, float] = {
    "N": 0.0,
    "NE": 45.0,
    "E": 90.0,
    "SE": 135.0,
    "S": 180.0,
    "SW": 225.0,
    "W": 270.0,
    "NW": 315.0,
}

_CARDINAL_WORD_DEGREES: dict[str, float] = {
    "north": 0.0,
    "northerly": 0.0,
    "northward": 0.0,
    "northwardly": 0.0,
    "northeast": 45.0,
    "northeasterly": 45.0,
    "east": 90.0,
    "easterly": 90.0,
    "eastward": 90.0,
    "eastwardly": 90.0,
    "southeast": 135.0,
    "southeasterly": 135.0,
    "south": 180.0,
    "southerly": 180.0,
    "southward": 180.0,
    "southwardly": 180.0,
    "southwest": 225.0,
    "southwesterly": 225.0,
    "west": 270.0,
    "westerly": 270.0,
    "westward": 270.0,
    "westwardly": 270.0,
    "northwest": 315.0,
    "northwesterly": 315.0,
}


def _nominal_grid_offset_deg(description: Any) -> float | None:
    """Возвращает 0.0 для сетки N/E/S/W или 45.0 для сетки NE/SE/SW/NW (иначе None)."""
    segments = getattr(description, "segments", None) or ()
    if len(segments) < 3:
        return None
    all_ortho = True
    all_intercardinal = True
    has_nonempty = False
    for seg in segments:
        if getattr(seg, "has_bearing", True) or getattr(seg, "bearing_solved", False):
            return None
        ia = str(getattr(seg, "interior_angle", "") or "").strip()
        if ia:
            m_ia = re.match(
                r"^\s*(\d+(?:\.\d+)?)\s*(?:°|deg)?\s*(?:0+(?:\.0+)?\s*['\"]\s*)*$",
                ia,
                re.IGNORECASE,
            )
            if not m_ia or abs(float(m_ia.group(1)) - 90.0) > 1e-4:
                return None
        vx, vy = seg.vector
        length = math.hypot(vx, vy)
        if length <= 1e-6:
            continue
        has_nonempty = True
        az = math.degrees(math.atan2(vx, vy)) % 360.0
        # Не трогаем описания с заданным/решённым косым углом (например 3°33'29.5"),
        # но разрешаем как номинальную сетку 0°/90° (N/E/S/W), так и 45°/135° (NE/SE/SW/NW).
        rem0 = az % 90.0
        if min(rem0, 90.0 - rem0) > 1e-2:
            all_ortho = False
        rem45 = (az - 45.0) % 90.0
        if min(rem45, 90.0 - rem45) > 1e-2:
            all_intercardinal = False
        if not all_ortho and not all_intercardinal:
            return None
    if not has_nonempty:
        return None
    return 0.0 if all_ortho else 45.0


def is_cardinal_only_description(description: Any) -> bool:
    """True, если в описании нет градусных румбов и все стороны в сетке 0°/90° или 45°/135°."""
    return _nominal_grid_offset_deg(description) is not None


def _signed_angle_diff_deg(target_deg: float, source_deg: float) -> float:
    """Кратчайший поворот по часовой стрелке от ``source_deg`` к ``target_deg`` в (-180, 180]."""
    diff = (float(target_deg) - float(source_deg) + 180.0) % 360.0 - 180.0
    if diff <= -180.0:
        diff += 360.0
    return diff


def _axis_angle_diff_deg(a_deg: float, b_deg: float) -> float:
    """Угловое расстояние между неориентированными осями [0, 180) в [0, 90]."""
    diff = abs((float(a_deg) - float(b_deg)) % 180.0)
    return min(diff, 180.0 - diff)


def _circular_mean_180(angles_deg: Sequence[float]) -> float:
    """Круговое среднее углов осей с периодом 180° -> [0, 180)."""
    sx = sum(math.cos(2.0 * math.radians(a)) for a in angles_deg)
    sy = sum(math.sin(2.0 * math.radians(a)) for a in angles_deg)
    if math.hypot(sx, sy) < 1e-9:
        return float(angles_deg[0]) % 180.0
    return (0.5 * math.degrees(math.atan2(sy, sx))) % 180.0


def _consensus_tax_map_angle(angles_map: dict[str, Any]) -> float | None:
    """Выбирает согласованный угол фронтальной улицы [0, 180) из _angles.json."""
    by_key: dict[str, float] = {}
    for key in map_angle_cache.ANGLE_KEYS:
        raw = angles_map.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
            by_key[key] = float(raw) % 180.0
    if not by_key:
        return None
    if len(by_key) == 1:
        return next(iter(by_key.values()))
    vals = list(by_key.values())
    py_vals = [
        by_key[k]
        for k in ("python_hough_lines", "python_structure_tensor")
        if k in by_key
    ]
    if "llm" in by_key and py_vals:
        llm_ang = by_key["llm"]
        py_agree = (
            len(py_vals) == 1
            or front_street.angle_difference(py_vals[0], py_vals[1]) <= 12.0
        )
        if py_agree:
            py_mean = _circular_mean_180(py_vals)
            if front_street.angle_difference(llm_ang, py_mean) <= 15.0:
                return _circular_mean_180([llm_ang, *py_vals])
            # Обе python-оценки опираются на один _parcel_anchor: если он выбрал
            # поперечное семейство меж (+90°), а Vision прочитал название улицы на
            # карте, переносим субградусную точность сетки на ось самой улицы.
            py_perp = (py_mean + 90.0) % 180.0
            if front_street.angle_difference(llm_ang, py_perp) <= 15.0:
                return py_perp
    if len(vals) >= 3:
        pairs = (
            (vals[0], vals[1]),
            (vals[0], vals[2]),
            (vals[1], vals[2]),
        )
        max_spread = max(front_street.angle_difference(a, b) for a, b in pairs)
        if max_spread <= 15.0:
            return _circular_mean_180(vals)
        best_pair = min(pairs, key=lambda pair: front_street.angle_difference(pair[0], pair[1]))
        if front_street.angle_difference(best_pair[0], best_pair[1]) <= 12.0:
            return _circular_mean_180(best_pair)
    if len(vals) == 2 and front_street.angle_difference(vals[0], vals[1]) <= 12.0:
        return _circular_mean_180(vals)
    if "llm" in by_key:
        return by_key["llm"]
    return vals[0]


def read_scene_tax_map_street_angle(
    source_paths: Sequence[Path | str | None],
    *,
    block: str | None = None,
    lot: str | None = None,
) -> tuple[float, str] | None:
    """Читает согласованный ``front_street_angle_deg`` из ``TAX_MAP_*_angles.json``."""
    dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for raw in source_paths:
        if not raw:
            continue
        try:
            p = Path(raw)
        except TypeError:
            continue
        parent = p if p.is_dir() else p.parent
        try:
            resolved = parent.resolve()
        except OSError:
            resolved = parent
        if resolved not in seen_dirs and resolved.is_dir():
            seen_dirs.add(resolved)
            dirs.append(resolved)

    if not dirs:
        return None

    target_block = re.sub(r"\D", "", str(block or ""))
    target_lot = re.sub(r"^0+(?=\d)", "", str(lot or "").strip().upper())

    candidates: list[tuple[tuple[int, int, str], float, str]] = []
    for directory in dirs:
        for json_path in sorted(directory.glob("TAX_MAP_*_angles.json")):
            img_stub = json_path.with_name(json_path.stem.removesuffix("_angles") + ".jpg")
            data = map_angle_cache.read_angles(img_stub)
            if not data:
                continue
            angles_dict = data.get("front_street_angle_deg")
            if not isinstance(angles_dict, dict):
                continue
            angle = _consensus_tax_map_angle(angles_dict)
            if angle is None:
                continue
            c_block = re.sub(r"\D", "", str(data.get("block") or ""))
            c_lot = re.sub(r"^0+(?=\d)", "", str(data.get("lot") or "").strip().upper())
            if target_block and c_block and c_block != target_block:
                continue
            block_match = 1 if (target_block and c_block == target_block) else 0
            lot_match = 1 if (target_lot and c_lot == target_lot) else 0
            candidates.append(((block_match, lot_match, json_path.name), angle, json_path.name))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_angle, best_name = candidates[0]
    return round(best_angle, 2), best_name


def _street_candidates(description: Any, field: str) -> list[str]:
    """Все допустимые имена основной/поперечной улицы участка (с исправлениями и алиасами)."""
    if field == "main":
        raw_vals = (
            getattr(description, "main_street", None),
            getattr(description, "main_street_corrected", None),
            getattr(description, "main_street_former", None),
        )
    else:
        raw_vals = (
            getattr(description, "cross_street", None),
            getattr(description, "cross_street_corrected", None),
            getattr(description, "cross_street_former", None),
        )
    out: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        text = " ".join(str(value or "").strip().split())
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)

    for v in raw_vals:
        add(v)

    aliases = getattr(description, "street_aliases", None) or ()
    for item in aliases:
        left, sep, right = str(item).partition(" = ")
        if not sep:
            continue
        if any(street_names.scene_street_match(existing, left) for existing in list(out)):
            add(right)
        if any(street_names.scene_street_match(existing, right) for existing in list(out)):
            add(left)
    return out


def _street_lists_match(left: Sequence[str], right: Sequence[str]) -> bool:
    for a in left:
        for b in right:
            if street_names.scene_street_match(a, b):
                return True
    return False


def _edge_outward_az_deg(plan: DrawPlan, seg_index: int) -> float | None:
    lines = plan.boundary_lines
    if not (0 <= seg_index < len(lines)):
        return None
    edge = lines[seg_index]
    dx = edge.end[0] - edge.start[0]
    dy = edge.end[1] - edge.start[1]
    length = math.hypot(dx, dy)
    if length <= 1e-6:
        return None
    nx, ny = (dy, -dx) if plan.ccw else (-dy, dx)
    return math.degrees(math.atan2(nx, ny)) % 360.0


def _reference_front_index(plan: DrawPlan) -> int | None:
    if plan.street_boundary_indices:
        idx = int(plan.street_boundary_indices[0])
        if 0 <= idx < len(plan.boundary_lines):
            return idx
    front_idx = getattr(plan.description, "front_segment_index", None)
    if front_idx is not None and 0 <= int(front_idx) < len(plan.boundary_lines):
        return int(front_idx)
    return None


def _cardinal_outward_az_deg(plan: DrawPlan) -> float | None:
    """Азимут внешней нормали фасада кардинального участка (0/90/180/270°)."""
    idx = _reference_front_index(plan)
    if idx is not None:
        az = _edge_outward_az_deg(plan, idx)
        if az is not None:
            return az
    front_side = str(getattr(plan.description, "front_side", "") or "").strip().upper()
    if front_side in _FRONT_SIDE_DEGREES:
        return _FRONT_SIDE_DEGREES[front_side]
    tie = getattr(plan.description, "corner_to_pob_bearing", None)
    tie_az: float | None = None
    if tie is not None:
        vx, vy = tie.vector
        if math.hypot(vx, vy) > 1e-6:
            tie_az = math.degrees(math.atan2(vx, vy)) % 180.0
    if tie_az is None:
        pob_dir = str(getattr(plan.description, "pob_direction", "") or "").strip().lower()
        pob_dir_clean = re.sub(r"[^a-z]", "", pob_dir)
        if pob_dir_clean in _CARDINAL_WORD_DEGREES:
            tie_az = _CARDINAL_WORD_DEGREES[pob_dir_clean] % 180.0
    if tie_az is not None and plan.boundary_lines:
        # Ищем сторону вдоль направления привязки, самую близкую к POB/начальной точке.
        best: tuple[float, float] | None = None
        for i, ln in enumerate(plan.boundary_lines):
            dx, dy = ln.end[0] - ln.start[0], ln.end[1] - ln.start[1]
            if math.hypot(dx, dy) <= 1e-6:
                continue
            edge_az180 = math.degrees(math.atan2(dx, dy)) % 180.0
            if _axis_angle_diff_deg(edge_az180, tie_az) <= 5.0:
                out_az = _edge_outward_az_deg(plan, i)
                if out_az is not None:
                    d_pob = min(math.dist(ln.start, plan.pob), math.dist(ln.end, plan.pob))
                    if best is None or d_pob < best[0]:
                        best = (d_pob, out_az)
        if best is not None:
            return best[1]
    return None


def compute_cardinal_rotation_deg(
    cardinal_plan: DrawPlan,
    reference_plans: Sequence[DrawPlan],
    *,
    tax_map_angle_deg: float | None = None,
    tax_map_name: str | None = None,
) -> tuple[float, str] | None:
    """Вычисляет доворот (град по часовой) для чисто кардинального участка.

    Сначала ищет некардинальный участок в ``reference_plans`` на той же
    ``main_street`` с реальными градусными румбами; при отсутствии такого
    эталона использует ``tax_map_angle_deg`` (ось фронтальной улицы в [0, 180)).
    """
    desc = cardinal_plan.description
    grid_offset = _nominal_grid_offset_deg(desc)
    if grid_offset is None:
        return None

    card_out_az = _cardinal_outward_az_deg(cardinal_plan)
    card_mains = _street_candidates(desc, "main")

    # 1. Приоритет: эталонный участок сцены с градусными румбами на той же main_street.
    ref_candidates: list[tuple[int, str, float]] = []
    for ref in reference_plans:
        if ref is cardinal_plan:
            continue
        if is_cardinal_only_description(ref.description):
            continue
        ref_mains = _street_candidates(ref.description, "main")
        if not (card_mains and ref_mains and _street_lists_match(card_mains, ref_mains)):
            continue
        ref_idx = _reference_front_index(ref)
        if ref_idx is None:
            continue
        ref_out_az = _edge_outward_az_deg(ref, ref_idx)
        if ref_out_az is None:
            continue
        priority = 0 if not ref.is_neighbor else 1
        street_label = str(
            getattr(ref.description, "main_street_corrected", None)
            or getattr(ref.description, "main_street", None)
            or (card_mains[0] if card_mains else "")
        )
        ref_candidates.append((priority, street_label, ref_out_az))

    if ref_candidates:
        ref_candidates.sort(key=lambda item: item[0])
        _, street_label, ref_out_az = ref_candidates[0]
        ref_street_az180 = (ref_out_az - 90.0) % 180.0
        rem_ref = (ref_street_az180 - grid_offset) % 90.0
        if card_out_az is None:
            if min(rem_ref, 90.0 - rem_ref) <= 0.5:
                return None
            delta = ((ref_street_az180 - grid_offset + 45.0) % 90.0) - 45.0
        else:
            perp1 = ref_out_az
            perp2 = (ref_out_az + 180.0) % 360.0
            d1 = abs(_signed_angle_diff_deg(perp1, card_out_az))
            d2 = abs(_signed_angle_diff_deg(perp2, card_out_az))
            chosen = perp1 if (d1 <= d2 + 1.0) else perp2
            delta = _signed_angle_diff_deg(chosen, card_out_az)
        if abs(delta) <= 0.5:
            return None
        return round(delta, 4), f"по углу улицы «{street_label}» (эталон сцены)"

    # 2. Фоллбэк: угол фронтальной улицы из TAX_MAP_*_angles.json.
    if tax_map_angle_deg is not None and math.isfinite(tax_map_angle_deg):
        street_az180 = float(tax_map_angle_deg) % 180.0
        rem_tax = (street_az180 - grid_offset) % 90.0
        if card_out_az is None:
            if min(rem_tax, 90.0 - rem_tax) <= 1.0:
                return None
            delta = ((street_az180 - grid_offset + 45.0) % 90.0) - 45.0
        else:
            perp1 = (street_az180 + 90.0) % 360.0
            perp2 = (street_az180 - 90.0) % 360.0
            d1 = abs(_signed_angle_diff_deg(perp1, card_out_az))
            d2 = abs(_signed_angle_diff_deg(perp2, card_out_az))
            chosen = perp1 if d1 <= d2 else perp2
            delta = _signed_angle_diff_deg(chosen, card_out_az)
            if abs(delta) <= 1.0:
                return None
        if abs(delta) <= 0.5:
            return None
        label = tax_map_name or "TAX_MAP"
        return round(delta, 4), f"по углу улицы из карты {label} ({street_az180:.1f}°)"

    return None


def cross_street_groups_match(plan_a: DrawPlan, plan_b: DrawPlan) -> bool:
    """True, если планы относятся к одному перекрёстку (или у одного не задан cross_street)."""
    desc_a, desc_b = plan_a.description, plan_b.description
    mains_a, mains_b = _street_candidates(desc_a, "main"), _street_candidates(desc_b, "main")
    if mains_a and mains_b and not _street_lists_match(mains_a, mains_b):
        return False
    cross_a, cross_b = _street_candidates(desc_a, "cross"), _street_candidates(desc_b, "cross")
    if cross_a and cross_b:
        return _street_lists_match(cross_a, cross_b)
    return True


def _intersection_label(desc: Any) -> str:
    cross = str(
        getattr(desc, "cross_street_corrected", None)
        or getattr(desc, "cross_street", None)
        or ""
    ).strip()
    main = str(
        getattr(desc, "main_street_corrected", None)
        or getattr(desc, "main_street", None)
        or ""
    ).strip()
    if cross:
        return cross
    return main


def _cross_warning_text(plan: DrawPlan, anchor_plan: DrawPlan) -> str:
    desc, anchor_desc = plan.description, anchor_plan.description
    mains_p = _street_candidates(desc, "main")
    mains_a = _street_candidates(anchor_desc, "main")
    same_main = (not mains_p or not mains_a or _street_lists_match(mains_p, mains_a))
    if same_main:
        p_label = _intersection_label(desc) or "другая улица"
        a_label = _intersection_label(anchor_desc) or "основной перекрёсток"
    else:
        p_main = str(getattr(desc, "main_street_corrected", None) or getattr(desc, "main_street", None) or "").strip()
        p_cross = str(getattr(desc, "cross_street_corrected", None) or getattr(desc, "cross_street", None) or "").strip()
        a_main = str(getattr(anchor_desc, "main_street_corrected", None) or getattr(anchor_desc, "main_street", None) or "").strip()
        a_cross = str(getattr(anchor_desc, "cross_street_corrected", None) or getattr(anchor_desc, "cross_street", None) or "").strip()
        p_label = f"{p_main} × {p_cross}" if (p_main and p_cross) else (p_main or p_cross or "другой перекрёсток")
        a_label = f"{a_main} × {a_cross}" if (a_main and a_cross) else (a_main or a_cross or "основной перекрёсток")
    prefix = "соседний участок" if plan.is_neighbor else "участок"
    return (
        f"{prefix} привязан к другому перекрёстку («{p_label}» вместо «{a_label}») — "
        "контур вынесен отдельно, проверьте взаимное расположение вручную"
    )


def _plan_bbox(plan: DrawPlan, *, include_origin: bool = False) -> tuple[float, float, float, float]:
    pts: list[tuple[float, float]] = []
    if include_origin:
        ox, oy = getattr(plan, "scene_offset_ft", (0.0, 0.0)) or (0.0, 0.0)
        pts.append((float(ox), float(oy)))
    pts.extend(plan.vertices)
    for ln in (*plan.boundary_lines, *plan.lines):
        pts.append(ln.start)
        pts.append(ln.end)
    if plan.pob is not None:
        pts.append(plan.pob)
    if not pts:
        return (0.0, 0.0, 0.0, 0.0)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _union_bboxes(boxes: Iterable[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    boxes_list = list(boxes)
    return (
        min(b[0] for b in boxes_list),
        min(b[1] for b in boxes_list),
        max(b[2] for b in boxes_list),
        max(b[3] for b in boxes_list),
    )


def _strip_auto_scene_warnings(warnings: Sequence[str]) -> list[str]:
    return [
        w for w in warnings
        if not str(w).startswith(_ROTATION_WARN_PREFIX) and _CROSS_WARN_MARKER not in str(w)
    ]


def align_scene_plans(
    plans: Sequence[DrawPlan],
    *,
    source_paths: Sequence[Path | str | None] = (),
    apply_in_place: bool = False,
    gap_ft: float = 80.0,
) -> tuple[list[DrawPlan], list[str]]:
    """Поворачивает кардинальные участки и разносит разные перекрёстки в одной сцене.

    Безопасно идемпотентна: сначала откатывает прежние ``scene_offset_ft`` и
    ``scene_rotation_deg`` у переданных планов, затем вычисляет актуальные
    поворот и вынос для всей сцены. Исходные ``plan.description`` не меняются.
    """
    if not plans:
        return [], []

    working: list[DrawPlan] = list(plans)
    logs: list[str] = []

    def _replace(idx: int, new_plan: DrawPlan) -> None:
        if apply_in_place:
            if new_plan is not working[idx]:
                working[idx].__dict__.update(new_plan.__dict__)
        else:
            working[idx] = new_plan

    # Шаг 0: откат прошлых сценных трансформаций (чтобы пересборка в ручном
    # режиме была идемпотентной независимо от порядка добавления файлов).
    for idx, pl in enumerate(working):
        ox, oy = getattr(pl, "scene_offset_ft", (0.0, 0.0)) or (0.0, 0.0)
        rot = float(getattr(pl, "scene_rotation_deg", 0.0) or 0.0)
        cleaned_warnings = _strip_auto_scene_warnings(pl.warnings)
        updated = pl
        if abs(ox) > 1e-9 or abs(oy) > 1e-9:
            updated = translate_plan(updated, -ox, -oy)
            updated = dc_replace(updated, scene_offset_ft=(0.0, 0.0))
        if abs(rot) > 1e-9:
            updated = rotate_plan(updated, -rot, center=(0.0, 0.0))
            updated = dc_replace(updated, scene_rotation_deg=0.0)
        if cleaned_warnings != list(updated.warnings):
            updated = dc_replace(updated, warnings=cleaned_warnings)
        _replace(idx, updated)

    # Шаг 1: чтение TAX_MAP_*_angles.json (резерв, если нет эталона с румбами).
    main_plan = next((p for p in working if not p.is_neighbor), working[0])
    tax_map_res = read_scene_tax_map_street_angle(
        source_paths,
        block=getattr(main_plan.description, "block_number", None),
        lot=getattr(main_plan.description, "lot_number", None),
    )
    tax_angle = tax_map_res[0] if tax_map_res else None
    tax_name = tax_map_res[1] if tax_map_res else None

    # Шаг 2: поворот кардинальных участков (вокруг их собственного (0, 0)).
    ref_snapshot = list(working)
    for idx, pl in enumerate(working):
        rot_info = compute_cardinal_rotation_deg(
            pl,
            ref_snapshot,
            tax_map_angle_deg=tax_angle,
            tax_map_name=tax_name,
        )
        if rot_info is None:
            continue
        delta_deg, reason = rot_info
        if apply_in_place:
            rotate_plan_in_place(pl, delta_deg, center=(0.0, 0.0))
            updated = pl
        else:
            updated = rotate_plan(pl, delta_deg, center=(0.0, 0.0))
        warn_msg = (
            f"{_ROTATION_WARN_PREFIX} на {delta_deg:+.1f}° {reason} "
            "(подписи без градусных румбов сохранены)"
        )
        new_warnings = list(updated.warnings)
        if warn_msg not in new_warnings:
            new_warnings.append(warn_msg)
        updated = dc_replace(updated, warnings=new_warnings)
        _replace(idx, updated)
        logs.append(f"Кардинальный участок: поворот на {delta_deg:+.1f}° {reason}.")

    # Шаг 3: группировка по перекрёстку (main_street + cross_street) и разнесение.
    anchor_idx = next(
        (i for i, p in enumerate(working) if not p.is_neighbor and _street_candidates(p.description, "cross")),
        None,
    )
    if anchor_idx is None:
        anchor_idx = next((i for i, p in enumerate(working) if not p.is_neighbor), 0)
    anchor_plan = working[anchor_idx]

    groups: list[list[int]] = [[anchor_idx]]
    for idx, pl in enumerate(working):
        if idx == anchor_idx:
            continue
        placed_in_group = False
        for grp in groups:
            rep = working[grp[0]]
            if cross_street_groups_match(pl, rep):
                grp.append(idx)
                placed_in_group = True
                break
        if not placed_in_group:
            groups.append([idx])

    if len(groups) > 1:
        placed_boxes = [_plan_bbox(working[i], include_origin=True) for i in groups[0]]
        _, placed_min_y, _, _ = _union_bboxes(placed_boxes)
        for grp in groups[1:]:
            grp_box = _union_bboxes(_plan_bbox(working[i], include_origin=True) for i in grp)
            grp_max_y = grp_box[3]
            raw_dy = (placed_min_y - float(gap_ft)) - grp_max_y
            dy = round(math.floor(raw_dy / 10.0) * 10.0, 4)
            dx = 0.0
            for idx in grp:
                pl = working[idx]
                warn_msg = _cross_warning_text(pl, anchor_plan)
                if apply_in_place:
                    translate_plan_in_place(pl, dx, dy)
                    pl.scene_offset_ft = (dx, dy)
                    if warn_msg not in pl.warnings:
                        pl.warnings.append(warn_msg)
                else:
                    moved = translate_plan(pl, dx, dy)
                    new_warnings = list(moved.warnings)
                    if warn_msg not in new_warnings:
                        new_warnings.append(warn_msg)
                    working[idx] = dc_replace(
                        moved,
                        scene_offset_ft=(dx, dy),
                        warnings=new_warnings,
                    )
            placed_boxes.extend(_plan_bbox(working[i], include_origin=True) for i in grp)
            _, placed_min_y, _, _ = _union_bboxes(placed_boxes)
            logs.append(
                f"Перекрёсток вынесен отдельно ({_intersection_label(working[grp[0]].description) or 'другой'}): "
                f"смещение ({dx:+.0f}, {dy:+.0f}) ft с предупреждением."
            )

    return working, logs
