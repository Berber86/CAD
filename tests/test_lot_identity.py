"""Lot identities survive parsing, corrections, plotting and both advisor prompts."""
from dataclasses import replace

import pytest

import lot_identity as li
import llm_parser as lp
from acad_builder import AcadBuilder
from conflict_resolver import (LotInput, _Scene, Change, apply_changes, advisor_cache_key,
                               build_advisor_request, build_join_request)


@pytest.mark.parametrize("filename,expected", [
    ("LOT 30 NEW.pdf", "30"), ("lot30.pdf", "30"), ("LOT_12_P3.PDF", "12"),
    ("OUR 32 NEW_p4-6.pdf", "32"), ("LOT 30 OLD_p2-2.pdf", "30"),
    ("folder/56th Street LOT 12A.pdf", "12A"), (r"C:\\files\\лот-99.jpg", "99"),
    ("30.pdf", None), ("deed_LOT_20_p1.pdf", "20"), ("lot0012A_p2_5.pdf", "0012A"),
    ("main_2025_p1.pdf", None), ("bruklin250_p2_5.pdf", None),
    ("address 5th Street.pdf", None), ("LOT 30-32.pdf", None),
    ("LOT 30 LOT 31.pdf", None), ("neighbor.pdf", None),
])
def test_extract_only_unambiguous_lot_identifiers(filename, expected):
    assert li.lot_from_filename(filename) == expected


def sample():
    desc, _ = lp.parse_with_regex(lp.ASPENWALL_SAMPLES["Aspenwall St — 365' (Сосед слева)"])
    return desc


def test_filename_label_does_not_override_document_metadata_or_geometry():
    source = sample()
    assert source.lot_number == "26"
    desc = li.bind_filename(source, "LOT 30 NEW_p2.pdf")
    assert source._source_lot_number is None and desc.lot_number == "26"
    assert desc._source_lot_number == "30"
    assert "_source_lot_number" not in desc.model_dump()
    builder = AcadBuilder(lp.load_config())
    old = builder.plan(source, is_neighbor=True)
    plan = builder.plan(desc, is_neighbor=True)
    assert plan.items[0].text == "LOT 30"
    assert plan.boundary_lines == old.boundary_lines
    assert any("не совпадает" in w and "30" in w and "26" in w for w in plan.warnings)
    assert li.effective_number(desc.model_copy(deep=True)) == "30"


def test_unknown_and_document_fallback():
    builder = AcadBuilder(lp.load_config())
    assert builder.plan(sample(), is_neighbor=True).items[0].text == "LOT 26"
    missing = sample().model_copy(update={"lot_number": None})
    plan = builder.plan(li.bind_filename(missing, "neighbor.pdf"), is_neighbor=True)
    assert plan.items[0].text == "LOT ?"
    assert any("номер лота" in w for w in plan.warnings)
    assert li.canonical("00030") == li.canonical("30")
    assert not li.conflict(li.bind_filename(sample(), "LOT 026.pdf"))


def test_applied_fixes_keep_filename_identifier():
    desc = li.bind_filename(sample(), "LOT 26 NEW.pdf")
    change = Change(target="side", index=0, field="distance", old_label="100.00'",
                    new_label="101.00'", distance_ft=101.0)
    changed = apply_changes(desc, (change,))
    assert changed._source_lot_number == "26" and changed._source_lot_filename == "LOT 26 NEW.pdf"
    assert AcadBuilder(lp.load_config()).plan(changed, is_neighbor=True).items[0].text == "LOT 26"


def test_both_advisor_requests_explicitly_identify_each_lot_and_source():
    desc = sample().model_copy(update={"lot_number": None})
    main = LotInput("main", "OUR 32 NEW.pdf", True, desc)
    neighbor = LotInput("nb", "LOT 30 NEW.pdf", False, desc.model_copy(update={"lot_number": "31"}))
    scene = _Scene(AcadBuilder(lp.load_config()), [main, neighbor], 16)
    advice, _, labels = build_advisor_request(scene, [], ["overlap"], None)
    join = build_join_request(scene, [], ["overlap"], labels)
    for request in (advice, join):
        assert "lot identifier from filename: 32; lot from parser result: unknown" in request
        assert "lot identifier from filename: 30; lot from parser result: 31" in request
        assert "DISAGREEMENT" in request and "not proof" in request.lower()
    assert labels["L1"] is main and labels["L2"] is neighbor
    assert advisor_cache_key([main, neighbor]) != advisor_cache_key([main, replace(neighbor, name="LOT 31.pdf")])


@pytest.mark.parametrize("filename,deed,expected,warning", [
    ("OUR 32 NEW.pdf", None, "LOT 32", None),
    ("OUR 32 NEW.pdf", "32", "LOT 32", None),
    ("OUR 32 NEW.pdf", "26", "LOT 32", "не совпадает"),
    ("plain.pdf", "26", "LOT 26", None),
    ("plain.pdf", None, "LOT ?", "не найден"),
])
def test_our_lot_label_main_but_not_print_draft(filename, deed, expected, warning):
    from acad_builder import make_print_draft, point_in_polygon

    desc = li.bind_filename(sample().model_copy(update={"lot_number": deed}), filename)
    builder = AcadBuilder(lp.load_config())
    plan = builder.plan(desc)
    draft = make_print_draft(plan, {}, builder_cfg=lp.load_config())
    label = next(item for item in plan.items if item.kind == "main-lot-label")
    assert label.text == expected
    assert not any(item.kind == "main-lot-label" for item in draft.items)
    assert not any(item.text == expected for item in draft.items)
    assert point_in_polygon(label.point, plan.vertices)
    assert desc.lot_number == deed
    if warning:
        assert any(warning in w for w in plan.warnings)
    else:
        assert not any("номер лота" in w for w in plan.warnings)
    assert [s.distance_ft for s in plan.description.segments] == [s.distance_ft for s in desc.segments]


@pytest.mark.parametrize('path,expected', [
    ('OUR 6 NEW.pdf', True), ('our 06.pdf', True), ('Our_6_p2.pdf', True),
    ('OUR6.pdf', True), ('OUR.pdf', True), ('OUR(1).PDF', True),
    ('C:\\OUR files\\LOT 5.pdf', False), ('not OUR 6.pdf', False),
    ('ours.pdf', False), ('ourhouse.pdf', False), ('OURАллея.pdf', False),
    ('LOT 6.pdf', False), ('', False),
])
def test_our_role_prefix_is_on_the_basename_only(path, expected):
    assert li.has_our_prefix(path) is expected


def test_our_old_tag_produces_old_lot_label_in_acad_plan():
    desc_old = li.bind_filename(sample(), "OUR LOT 76 OLD.pdf")
    desc_new = li.bind_filename(sample(), "OUR LOT 76 NEW.pdf")
    desc_nb = li.bind_filename(sample(), "LOT 76 OLD.pdf")
    assert li.is_old_tag("OUR LOT 76 OLD.pdf") is True
    assert li.is_old_tag("OUR LOT 76 NEW.pdf") is False
    assert li.is_old_tag("LOT 76 OLD.pdf") is False
    assert li.lot_label(desc_old) == "OLD 76"
    assert li.lot_label(desc_new) == "LOT 76"
    assert li.lot_label(desc_nb) == "LOT 76"
    plan = AcadBuilder(lp.load_config()).plan(desc_old, is_neighbor=False)
    label = next(item for item in plan.items if item.kind == "main-lot-label")
    assert label.text == "OLD 76"


def test_sanitize_lot_number_blocks_house_number_and_preserves_explicit_tax_lot():
    # Живой сбой 11 Mosel Loop / LOT 53: на странице есть "PREMISES: 15 MOSEL LOOP",
    # но нет явного "Lot 15" — номер дома "15" не должен становиться lot_number.
    premises_only = (
        "ALL that certain plot, piece or parcel of land...\n"
        "situate, lying and being in the Borough of Staten Island, Block 2901\n"
        "PREMISES: 15 MOSEL LOOP\n"
    )
    assert lp.sanitize_lot_number_against_address(
        "15", premises_only, "Mosel Loop", "Mosel Avenue"
    ) is None

    # Когда в том же тексте номер действительно указан как Lot (Block 2901, Lot 15),
    # он сохраняется, даже если дом тоже №15.
    explicit_lot = (
        "Tax Map Block 2901, Lot 15.\n"
        "PREMISES: 15 MOSEL LOOP, STATEN ISLAND, NY\n"
    )
    assert lp.sanitize_lot_number_against_address(
        "15", explicit_lot, "Mosel Loop", "Mosel Avenue"
    ) == "15"

    # Настоящий лот без совпадения с номером дома также не трогается.
    assert lp.sanitize_lot_number_against_address(
        "53", premises_only, "Mosel Loop", "Mosel Avenue"
    ) == "53"
    assert lp.sanitize_lot_number_against_address(
        "11", "PREMISES: 11 MOSEL LOOP", "Mosel Loop", "Steuben Street"
    ) is None

    # Инструкция промптов прямо запрещает подмену номера лота номером дома.
    from multiple_description_parse import INSTRUCTION
    assert "house number" in lp.SYSTEM_PROMPT.lower()
    assert "house number" in INSTRUCTION.lower()


