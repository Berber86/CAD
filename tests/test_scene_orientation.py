"""Тесты сценной ориентации кардинальных участков (1.2) и окна листа 5000:8000 (1.3)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

import acad_builder as ab
import llm_parser as lp
import map_angle_cache
import multiple_description_drawing as drawing
import multiple_description_handoff as handoff
import multiple_description_parse as parse
import multiple_description_runtime as runtime
import scene_orientation as orient
import test_gui_smoke as smoke
from test_multiple_description_drawing import record
from test_print_draft import fake_autocad  # noqa: F401 -- shared AutoCAD fixture

gui = smoke.gui


def _mosel_lot52_desc() -> lp.LegalDescription:
    """Реальное описание OUR LOT 52 NEW (11 Mosel Loop, Block 2901, Staten Island)."""
    return lp.LegalDescription(
        main_street="Mosel Loop",
        cross_street="Steuben Street",
        distance_to_corner_ft=46.15,
        pob_direction="northerly",
        front_side="SW",
        front_segment_index=0,
        block_number="2901",
        lot_number="52",
        borough_or_city="Staten Island, NY",
        corner_to_pob_bearing=lp.Segment(
            ns="N", degrees=52, minutes=10, seconds=55.0, ew="W", distance_ft=46.15,
        ),
        segments=[
            lp.Segment(
                ns="S", degrees=52, minutes=10, seconds=55.0, ew="E",
                distance_ft=20.50, course_note="Mosel Loop",
            ),
            lp.Segment(ns="N", degrees=37, minutes=49, seconds=5.0, ew="E", distance_ft=29.83),
            lp.Segment(ns="N", degrees=52, minutes=10, seconds=55.0, ew="W", distance_ft=20.50),
            lp.Segment(ns="S", degrees=37, minutes=49, seconds=5.0, ew="W", distance_ft=29.83),
        ],
    )


def _mosel_lot51_desc() -> lp.LegalDescription:
    """Реальное описание LOT 51 NEW (сосед со стороны Steuben St на Mosel Loop)."""
    return lp.LegalDescription(
        main_street="Mosel Loop",
        cross_street="Steuben Street",
        distance_to_corner_ft=25.65,
        pob_direction="northerly",
        front_side="SW",
        front_segment_index=0,
        block_number="2901",
        lot_number="51",
        borough_or_city="Staten Island, NY",
        corner_to_pob_bearing=lp.Segment(
            ns="N", degrees=52, minutes=10, seconds=55.0, ew="W", distance_ft=25.65,
        ),
        segments=[
            lp.Segment(
                ns="S", degrees=52, minutes=10, seconds=55.0, ew="E",
                distance_ft=20.50, course_note="Mosel Loop",
            ),
            lp.Segment(ns="N", degrees=37, minutes=49, seconds=5.0, ew="E", distance_ft=29.83),
            lp.Segment(ns="N", degrees=52, minutes=10, seconds=55.0, ew="W", distance_ft=20.50),
            lp.Segment(ns="S", degrees=37, minutes=49, seconds=5.0, ew="W", distance_ft=29.83),
        ],
    )


def _mosel_lot53_cardinal_desc() -> lp.LegalDescription:
    """Реальное кардинальное описание LOT 53 NEW (без градусных румбов, другой cross_street)."""
    return lp.LegalDescription(
        main_street="Mosel Loop",
        cross_street="Mosel Avenue",
        distance_to_corner_ft=76.79,
        pob_direction="easterly",
        front_side="S",
        front_segment_index=3,
        block_number="2901",
        lot_number=None,
        borough_or_city="Staten Island, NY",
        corner_to_pob_bearing=lp.Segment(
            ns="N", degrees=90, minutes=0, seconds=0.0, ew="E",
            distance_ft=76.79, has_bearing=False,
        ),
        segments=[
            lp.Segment(ns="N", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=29.38, has_bearing=False),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="E", distance_ft=20.50, has_bearing=False),
            lp.Segment(ns="S", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=29.38, has_bearing=False),
            lp.Segment(
                ns="N", degrees=90, minutes=0, seconds=0.0, ew="W",
                distance_ft=20.50, has_bearing=False, course_note="Mosel Loop",
            ),
        ],
    )


def test_mosel_loop_cardinal_lot53_rotates_separates_cross_and_fits_5000_8000(tmp_path, fake_autocad):
    cfg = lp.load_config()
    builder, doc = fake_autocad(None)

    p52 = tmp_path / "OUR LOT 52 NEW_p5.pdf"
    p51 = tmp_path / "LOT 51 NEW_p4.pdf"
    p53 = tmp_path / "LOT 53 NEW_p2.pdf"
    for p in (p52, p51, p53):
        p.write_bytes(b"%PDF-1.4\n")

    sources = [
        record(p52, True, parse.DescriptionItem(_mosel_lot52_desc(), True), "g52", (0.0, 0.0)),
        record(p51, False, parse.DescriptionItem(_mosel_lot51_desc(), True), "g51", (0.0, 0.0)),
        record(p53, False, parse.DescriptionItem(_mosel_lot53_cardinal_desc(), True), "g53", (0.0, 0.0)),
    ]
    scene = drawing.plan_scene(builder, sources, scale=16.0)
    assert not scene.failures and len(scene.plans) == 3

    plan52 = scene.plans[0].plan
    plan53 = scene.plans[2].plan

    # 1.2a: кардинальный LOT 53 повёрнут точно по Mosel Loop (+37.818°),
    # его фасад стал строго параллелен фасаду LOT 52, а DMS румбы не выдуманы.
    assert plan53.scene_rotation_deg == pytest.approx(37.8181, abs=0.01)
    assert all(not s.has_bearing for s in plan53.description.segments)
    edge52 = plan52.boundary_lines[0]
    edge53 = plan53.boundary_lines[3]
    az52 = math.degrees(math.atan2(edge52.end[0] - edge52.start[0], edge52.end[1] - edge52.start[1])) % 180.0
    az53 = math.degrees(math.atan2(edge53.end[0] - edge53.start[0], edge53.end[1] - edge53.start[1])) % 180.0
    assert abs(az52 - az53) < 0.01
    assert drawing._shape_matches(plan53, sources[2].item)

    # 1.2b: у LOT 53 другой cross_street (Mosel Avenue vs Steuben Street) -> вынесен отдельно с предупреждением.
    assert plan53.scene_offset_ft[1] < -50.0
    assert any("другому перекрёстку" in w and "Mosel Avenue" in w for w in plan53.warnings)
    # Контуры LOT 52/51 и вынесенного LOT 53 не перекрываются и не склеены в (0, 0).
    max_y_53 = max(y for _, y in plan53.vertices)
    min_y_52 = min(y for _, y in plan52.vertices)
    assert max_y_53 <= min(0.0, min_y_52) - 80.0 + 1e-6

    # 1.3: единый перекрёсток для [черновик + 52 + 51 + 53] сдвигается внутрь [5000, 8000].
    draft = drawing.make_scene_print_drafts(scene, builder_cfg=cfg, print_cfg={}).plans[0]
    all_plans = [draft, *[entry.plan for entry in scene.plans]]
    resolved_origin = builder.prepare_sheet_origin(all_plans)
    assert resolved_origin[0] > 5000.0 and resolved_origin[1] > 5000.0

    results = [builder.draw_plan(pl) for pl in all_plans]
    for res in results:
        assert not any("окно листа" in w for w in res.warnings)
        assert res.sheet_origin == resolved_origin
    for ln in doc.ModelSpace.lines:
        assert 5000.0 <= ln.StartPoint[0] <= 8000.0 and 5000.0 <= ln.EndPoint[0] <= 8000.0
        assert 5000.0 <= ln.StartPoint[1] <= 8000.0 and 5000.0 <= ln.EndPoint[1] <= 8000.0


def test_cardinal_rotation_falls_back_to_tax_map_angles_json(tmp_path):
    img = tmp_path / "TAX_MAP_20261130_134345.jpg"
    img.write_bytes(b"fakejpg")
    map_angle_cache.write_angles(
        img,
        llm_angle=128.0,
        python_angles={"python_hough_lines": 128.3, "python_structure_tensor": 128.1},
        address="15 Mosel Loop",
        block="2901",
        lot="53",
    )
    # Иной block в той же папке должен игнорироваться.
    other_img = tmp_path / "TAX_MAP_20261130_999999.jpg"
    other_img.write_bytes(b"fakejpg")
    map_angle_cache.write_angles(
        other_img, llm_angle=12.0, python_angles={}, address="Other", block="9999", lot="1",
    )

    pdf53 = tmp_path / "LOT 53 NEW_p2.pdf"
    pdf53.write_bytes(b"%PDF-1.4\n")
    builder = ab.AcadBuilder(lp.load_config())
    plan53 = builder.plan(_mosel_lot53_cardinal_desc(), scale=16.0, is_neighbor=False)
    aligned, logs = orient.align_scene_plans([plan53], source_paths=[pdf53], apply_in_place=False)
    assert aligned[0].scene_rotation_deg == pytest.approx(38.13, abs=0.2)
    assert any("TAX_MAP_20261130_134345_angles.json" in msg for msg in logs)


def test_cardinal_rotation_chooses_correct_street_side_for_opposite_frontage():
    builder = ab.AcadBuilder(lp.load_config())
    ref = builder.plan(_mosel_lot52_desc(), scale=16.0, is_neighbor=False)
    # Кардинальный участок на противоположной (южной) стороне Mosel Loop: фасад смотрит на север (N).
    opposite = lp.LegalDescription(
        main_street="Mosel Loop",
        cross_street="Steuben Street",
        distance_to_corner_ft=46.15,
        front_side="N",
        front_segment_index=1,
        segments=[
            lp.Segment(ns="S", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=30.0, has_bearing=False),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="E", distance_ft=20.5, has_bearing=False),
            lp.Segment(ns="N", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=30.0, has_bearing=False),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="W", distance_ft=20.5, has_bearing=False),
        ],
    )
    opp_plan = builder.plan(opposite, scale=16.0, is_neighbor=True)
    aligned, _ = orient.align_scene_plans([ref, opp_plan], apply_in_place=False)
    # Должен повернуться на +37.8° (N -> ~N 37°49' E), а не развернуться на -142°!
    assert aligned[1].scene_rotation_deg == pytest.approx(37.8181, abs=0.05)


def test_non_orthogonal_no_bearing_trapezoid_is_not_treated_as_cardinal():
    # Трапеция без has_bearing (как 63-01 Borden Ave с косой стороной N 3°33'29.5" W)
    # уже имеет точный угол и не должна вращаться повторно.
    trapezoid = lp.LegalDescription(
        main_street="Queens Midtown Expressway",
        front_segment_index=3,
        segments=[
            lp.Segment(ns="N", degrees=3, minutes=33, seconds=29.5, ew="W", distance_ft=90.17, has_bearing=False),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="E", distance_ft=26.32, has_bearing=False),
            lp.Segment(ns="S", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=90.00, has_bearing=False),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="W", distance_ft=20.72, has_bearing=False),
        ],
    )
    assert orient.is_cardinal_only_description(trapezoid) is False


def test_manual_realign_scene_is_idempotent_regardless_of_add_order(tmp_path):
    img = tmp_path / "TAX_MAP_20261130_134345.jpg"
    img.write_bytes(b"jpg")
    map_angle_cache.write_angles(
        img, llm_angle=128.0, python_angles={"python_structure_tensor": 128.1},
        block="2901", lot="52",
    )
    p52 = tmp_path / "OUR LOT 52.pdf"
    p53 = tmp_path / "LOT 53.pdf"
    builder = ab.AcadBuilder(lp.load_config())

    # Сначала разобран только кардинальный LOT 53 (берёт угол с Tax Map ~38.05°).
    plan53 = builder.plan(_mosel_lot53_cardinal_desc(), scale=16.0, is_neighbor=True)
    orient.align_scene_plans([plan53], source_paths=[p53], apply_in_place=True)
    assert plan53.scene_rotation_deg == pytest.approx(38.05, abs=0.2)

    # Затем добавлен OUR LOT 52 -> откат временного угла, точный поворот 37.818° и вынос.
    plan52 = builder.plan(_mosel_lot52_desc(), scale=16.0, is_neighbor=False)
    orient.align_scene_plans([plan52, plan53], source_paths=[p52, p53], apply_in_place=True)
    assert plan53.scene_rotation_deg == pytest.approx(37.8181, abs=0.01)
    assert plan53.scene_offset_ft[1] < -50.0
    offset_once = plan53.scene_offset_ft

    # Повторный проход даёт ровно те же координаты (нет дрейфа/накопления).
    orient.align_scene_plans([plan52, plan53], source_paths=[p52, p53], apply_in_place=True)
    assert plan53.scene_rotation_deg == pytest.approx(37.8181, abs=0.01)
    assert plan53.scene_offset_ft == offset_once
    cross_warnings = [w for w in plan53.warnings if "другому перекрёстку" in w]
    assert len(cross_warnings) == 1


def test_resolve_scene_sheet_origin_behavior_inside_and_outside_window(fake_autocad):
    builder, doc = fake_autocad(None)

    # 1. План внутри [0..200] при (5000, 5000) не сдвигается.
    inside_desc = lp.LegalDescription(
        main_street="Main St",
        front_segment_index=0,
        segments=[
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="E", distance_ft=100.0),
            lp.Segment(ns="N", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=50.0),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="W", distance_ft=100.0),
            lp.Segment(ns="S", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=50.0),
        ],
    )
    inside_plan = builder.plan(inside_desc, scale=16.0)
    assert ab.resolve_scene_sheet_origin([inside_plan]) == (5000.0, 5000.0)

    # 2. План уходит вправо за 8000 (при x=[500..3200] -> ширина 2700 < 3000) -> сдвигается влево.
    east_plan = ab.translate_plan(inside_plan, 3100.0, 0.0)
    ox, oy = ab.resolve_scene_sheet_origin([east_plan])
    assert ox < 5000.0 and oy == 5000.0
    assert all(5000.0 <= x + ox <= 8000.0 for x, _ in east_plan.vertices)

    # 3. Сверхбольшой участок > 3000 ft: физически не влезает в окно -> остаётся честное предупреждение.
    giant_desc = lp.LegalDescription(
        main_street="Main St",
        front_segment_index=0,
        segments=[
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="E", distance_ft=3200.0),
            lp.Segment(ns="N", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=50.0),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="W", distance_ft=3200.0),
            lp.Segment(ns="S", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=50.0),
        ],
    )
    giant_plan = builder.plan(giant_desc, scale=16.0)
    builder.prepare_sheet_origin([giant_plan])
    res = builder.draw_plan(giant_plan)
    assert any("контур выходит за окно листа" in w for w in res.warnings)


def test_mosel_handoff_validates_after_cardinal_rotation_and_cross_separation(tmp_path):
    """Кардинальный поворот + разнесение перекрёстков полностью проходят валидацию build_handoff."""
    cfg = lp.load_config()
    builder = ab.AcadBuilder(cfg)
    jobs = []
    files = []
    sources = []
    for path_name, is_main, desc in (
        ("OUR LOT 52 NEW_p5.pdf", True, _mosel_lot52_desc()),
        ("LOT 51 NEW_p4.pdf", False, _mosel_lot51_desc()),
        ("LOT 53 NEW_p2.pdf", False, _mosel_lot53_cardinal_desc()),
    ):
        p = tmp_path / path_name
        p.write_bytes(b"%PDF-1.4\n")
        import file_metadata
        digest = file_metadata._digest(p)
        item = parse.DescriptionItem(desc, True)
        job = runtime.FileJob(p, is_main)
        jobs.append(job)
        parse_res = parse.ParseResult(
            items=(item,), pages=(1,), unparsed_pages=(), complete=True,
            attempts=(), selected_attempt=0, selection="valid_response", error=None,
        )
        pipe_res = runtime.pipeline.PipelineResult(
            search={"pdf_sha256": digest, "candidate_pages": [1]},
            parse=parse_res, status="parsed", cached=False,
            original_portal_lot=None, current_portal_lot=None, render_errors=(),
        )
        files.append(runtime.FileResult(job, pipe_res, "parsed"))
        sources.append(drawing.DescriptionSource(p, is_main, item, None))

    scene = drawing.plan_scene(builder, sources, scale=16.0)
    batch = runtime.BatchResult(tuple(files), scene, "hydra", "grok-4.7")
    view = handoff.build_handoff(batch, expected_jobs=jobs)
    assert len(view.drawable) == 3
    lot53_view = next(d for d in view.drawable if "53" in d.source.name)
    assert lot53_view.plan is not None
    assert lot53_view.plan.scene_rotation_deg == pytest.approx(37.8181, abs=0.05)
    assert any("другому перекрёстку" in w for w in lot53_view.plan.warnings)


def test_gui_draw_scene_worker_and_manual_realign_end_to_end(gui, tmp_path, monkeypatch):
    """GUI ручного режима и _draw_scene_worker согласованы по ориентации, разнесению и 5000:8000."""
    from test_auto_dwg_save import prepare_auto
    from test_print_draft import _App, _Doc

    app = prepare_auto(gui, tmp_path, monkeypatch)
    monkeypatch.setattr(ab, "_co_initialize", lambda: None)
    monkeypatch.setattr(ab, "_co_uninitialize", lambda: None)
    monkeypatch.setattr(ab, "_variant_points", lambda points: [c for p in points for c in p])
    monkeypatch.setattr(ab, "_variant_point", lambda point, z=0.0: [point[0], point[1], z])
    monkeypatch.setattr(ab, "_add_text_style_font", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(gui.sys, "platform", "win32")

    doc = _Doc()
    acad_app = _App(doc)

    def fake_builder(cfg):
        b = ab.AcadBuilder(cfg)
        b._app, b._doc = acad_app, doc
        return b

    monkeypatch.setattr(gui, "AcadBuilder", fake_builder)

    cfg = lp.load_config()
    b_local = ab.AcadBuilder(cfg)
    p52_file = tmp_path / "OUR LOT 52 NEW.pdf"
    p53_file = tmp_path / "LOT 53 NEW.pdf"
    p52_file.write_bytes(b"%PDF-1.4\n")
    p53_file.write_bytes(b"%PDF-1.4\n")

    plan53 = b_local.plan(_mosel_lot53_cardinal_desc(), scale=16.0, is_neighbor=True)
    plan52 = b_local.plan(_mosel_lot52_desc(), scale=16.0, is_neighbor=False)
    app._preview_main_plan = None
    app._preview_neighbor_plans = [plan53]
    app._neighbor_plan_sources = {p53_file: plan53}
    app._preview_main_plan = plan52
    app._manual_main_source = p52_file
    app._realign_manual_scene()

    assert plan53.scene_rotation_deg == pytest.approx(37.8181, abs=0.01)
    assert plan53.scene_offset_ft[1] < -50.0

    draft = ab.make_print_draft(plan52, {}, builder_cfg=cfg)
    draw_plans = [("Черновик", draft), ("OUR LOT 52", plan52), ("LOT 53", plan53)]
    resolved = app._resolve_and_log_scene_origin(draw_plans, cfg, neighbors_only=False)
    assert resolved[0] > 5000.0 and resolved[1] > 5000.0
    assert app._last_scene_sheet_origin == resolved

    # И _draw_scene_worker при neighbors_only=True наследует тот же сдвинутый origin.
    nb_origin = app._resolve_and_log_scene_origin([("LOT 53", plan53)], cfg, neighbors_only=True)
    assert nb_origin == resolved

    app._draw_scene_worker(draw_plans, cfg, origin_override=resolved)
    for ln in doc.ModelSpace.lines:
        assert 5000.0 <= ln.StartPoint[0] <= 8000.0 and 5000.0 <= ln.EndPoint[0] <= 8000.0
        assert 5000.0 <= ln.StartPoint[1] <= 8000.0 and 5000.0 <= ln.EndPoint[1] <= 8000.0


def _intercardinal_83rd_st_desc() -> lp.LegalDescription:
    """Участок в сетке NE/SE/SW/NW (45°/135°, has_bearing=False) без печатных градусов."""
    return lp.LegalDescription(
        main_street="83rd Street",
        cross_street="9th Avenue",
        distance_to_corner_ft=140.0,
        pob_direction="southeasterly",
        front_side="NE",
        front_segment_index=3,
        block_number="6021",
        lot_number="19",
        borough_or_city="Brooklyn, NY",
        corner_to_pob_bearing=None,
        segments=[
            lp.Segment(ns="S", degrees=45, minutes=0, seconds=0.0, ew="W", distance_ft=100.0, has_bearing=False),
            lp.Segment(ns="S", degrees=45, minutes=0, seconds=0.0, ew="E", distance_ft=25.0, has_bearing=False),
            lp.Segment(ns="N", degrees=45, minutes=0, seconds=0.0, ew="E", distance_ft=100.0, has_bearing=False),
            lp.Segment(
                ns="N", degrees=45, minutes=0, seconds=0.0, ew="W",
                distance_ft=25.0, has_bearing=False, course_note="83rd Street",
            ),
        ],
    )


def test_intercardinal_45_deg_auto_stream_lot_rotates_to_tax_map_and_print_draft_matches(tmp_path):
    """Автопоток поворачивает контур 45° (NE/SE/SW/NW) и его черновик на реальный угол Tax Map."""
    img = tmp_path / "TAX_MAP_20261130_155107.jpg"
    img.write_bytes(b"fakejpg")
    # Проверяем в том числе случай, когда старый кэш содержал перпендикулярные 38.0/38.4° у CV при llm=128°.
    map_angle_cache.write_angles(
        img,
        llm_angle=128.0,
        python_angles={"python_hough_lines": 38.0, "python_structure_tensor": 38.4},
        address="922 83rd Street, Brooklyn",
        block="6021",
        lot="19",
    )
    our_pdf = tmp_path / "OUR LOT 19 NEW.pdf"
    our_pdf.write_bytes(b"%PDF-1.4\n")

    desc = _intercardinal_83rd_st_desc()
    assert orient.is_cardinal_only_description(desc) is True

    cfg = lp.load_config()
    builder = ab.AcadBuilder(cfg)
    item = parse.DescriptionItem(desc, True)
    scene = drawing.plan_scene(builder, [drawing.DescriptionSource(our_pdf, True, item, None)], scale=16.0)
    assert not scene.failures and len(scene.plans) == 1

    main_plan = scene.plans[0].plan
    # Доворот с номинальных 135° на 128.2° составляет -6.8° (а не остаётся на 45°/135°).
    assert main_plan.scene_rotation_deg == pytest.approx(-6.8, abs=0.1)
    front_edge = main_plan.boundary_lines[3]
    front_az180 = math.degrees(
        math.atan2(front_edge.end[0] - front_edge.start[0], front_edge.end[1] - front_edge.start[1])
    ) % 180.0
    assert front_az180 == pytest.approx(128.2, abs=0.1)

    # Печатный черновик наследует ту же ориентацию 128.2°.
    drafts = drawing.make_scene_print_drafts(scene, builder_cfg=cfg, print_cfg={})
    assert len(drafts.plans) == 1
    draft_front = drafts.plans[0].boundary_lines[3]
    draft_az180 = math.degrees(
        math.atan2(draft_front.end[0] - draft_front.start[0], draft_front.end[1] - draft_front.start[1])
    ) % 180.0
    assert draft_az180 == pytest.approx(128.2, abs=0.1)


def test_intercardinal_45_deg_rotates_onto_axis_aligned_street_and_chamfer_stays_untouched(tmp_path):
    img = tmp_path / "TAX_MAP_20261130_000001.jpg"
    img.write_bytes(b"fakejpg")
    map_angle_cache.write_angles(
        img,
        llm_angle=90.0,
        python_angles={"python_hough_lines": 90.0, "python_structure_tensor": 90.0},
        block="6021",
        lot="19",
    )
    our_pdf = tmp_path / "OUR LOT 19 NEW.pdf"
    our_pdf.write_bytes(b"%PDF-1.4\n")
    builder = ab.AcadBuilder(lp.load_config())
    plan = builder.plan(_intercardinal_83rd_st_desc(), scale=16.0, is_neighbor=False)
    aligned, _ = orient.align_scene_plans([plan], source_paths=[our_pdf], apply_in_place=False)
    assert abs(aligned[0].scene_rotation_deg) == pytest.approx(45.0, abs=0.1)

    # Смешанный контур (0°/90° + скос 45°) или явный косой interior_angle не считается чисто кардинальным.
    mixed_chamfer = lp.LegalDescription(
        main_street="Main St",
        front_segment_index=0,
        segments=[
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="E", distance_ft=50.0, has_bearing=False),
            lp.Segment(ns="N", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=40.0, has_bearing=False),
            lp.Segment(ns="N", degrees=45, minutes=0, seconds=0.0, ew="W", distance_ft=14.14, has_bearing=False),
            lp.Segment(ns="N", degrees=90, minutes=0, seconds=0.0, ew="W", distance_ft=40.0, has_bearing=False),
            lp.Segment(ns="S", degrees=0, minutes=0, seconds=0.0, ew="E", distance_ft=50.0, has_bearing=False),
        ],
    )
    assert orient.is_cardinal_only_description(mixed_chamfer) is False


def test_consensus_tax_map_angle_resolves_perpendicular_cv_and_rejects_outlier():
    # Перпендикулярная пара CV (38.0/38.4°) + Vision по подписи улицы (128.0°) -> 128.2°.
    assert orient._consensus_tax_map_angle(
        {"llm": 128.0, "python_hough_lines": 38.0, "python_structure_tensor": 38.4}
    ) == pytest.approx(128.2, abs=0.05)
    # 383 Ridgewood: llm=0°, CV на поперечной оси ~81.6° -> 171.6°.
    assert orient._consensus_tax_map_angle(
        {"llm": 0.0, "python_hough_lines": 83.2, "python_structure_tensor": 80.0}
    ) == pytest.approx(171.6, abs=0.05)
    # Случайный выброс Vision (65° при 125.0/125.6°) не уводит согласованный угол.
    assert orient._consensus_tax_map_angle(
        {"llm": 65.0, "python_hough_lines": 125.0, "python_structure_tensor": 125.6}
    ) == pytest.approx(125.3, abs=0.05)


def test_intercardinal_prompt_and_segment_zero_deg_normalization():
    instr = parse.system_instruction()
    for word in ("northeasterly", "southeasterly", "southwesterly", "northwesterly"):
        assert word in instr
    seg = lp.Segment(
        ns="N", degrees=0, minutes=0, seconds=0.0, ew="E",
        distance_ft=100.0, has_bearing=False,
        course_note="thence southeasterly parallel with 83rd Street",
    )
    assert (seg.ns, seg.degrees, seg.ew) == ("S", 45, "E")


