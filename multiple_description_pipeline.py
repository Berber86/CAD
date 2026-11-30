"""Experimental per-PDF search + parse coordinator.

All provider calls are explicitly injected; the disabled-by-default runtime
resolves the provider. This module does not run requests on import.
"""
from __future__ import annotations

from dataclasses import dataclass, replace as dc_replace
import math
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence

import file_metadata
import legal_page_search
import llm_parser as lp
import lot_identity
import street_names
from multiple_description_cancel import check
from multiple_description_progress import emit, page_list
import multiple_description_cache as cache
from llm_parser import render_pdf_pages_base64
from multiple_description_parse import DescriptionItem, MAX_IMAGES, Attempt, PageImage, ParseDisabled, ParseResult, parse_pages


class VisionUnavailable(RuntimeError):
    """The selected model cannot accept images and no reserve is configured."""


@dataclass(frozen=True)
class VisionTarget:
    provider: str
    model: str
    image_limit: int


def configured_vision_fallback(config: Mapping[str, Any] | None) -> VisionTarget | None:
    """Read the explicit reserve without accessing credentials or the network."""
    section = config.get('multiple_description_search') if isinstance(config, Mapping) else None
    data = section.get('vision_fallback') if isinstance(section, Mapping) else None
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise ValueError('Invalid vision reserve configuration')
    provider, model, limit = data.get('provider'), data.get('model'), data.get('image_limit')
    if (not isinstance(provider, str) or not provider.strip()
            or not isinstance(model, str) or not model.strip()
            or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_IMAGES):
        raise ValueError('Invalid vision reserve configuration')
    return VisionTarget(provider.strip(), model.strip(), limit)


def choose_vision_target(selected: VisionTarget, support: str, fallback: VisionTarget | None) -> VisionTarget:
    """Unknown capability is tried; only confirmed absence uses the reserve.

    This is policy only: resolving keys, configuring the Hydra reserve and
    determining trustworthy provider capability remain the caller's work.
    """
    if support not in ("yes", "no", "unknown"):
        raise ValueError('Unknown vision support state')
    if support != 'no':
        return selected
    if fallback is None:
        raise VisionUnavailable('The selected model has no image support and no vision reserve is configured.')
    return fallback


@dataclass(frozen=True)
class PipelineResult:
    search: dict[str, Any]
    parse: ParseResult | None
    status: str
    cached: bool
    original_portal_lot: str | None
    current_portal_lot: str | None
    render_errors: tuple[int, ...]


def candidate_pages_pdf_name(source: Path, pages: Sequence[int]) -> str:
    """Имя копии только релевантных страниц: ``LOT 30 NEW_p2,4.pdf``."""
    return f"{source.stem}_p{','.join(str(int(n)) for n in pages)}.pdf"


def write_candidate_pages_pdf(source: Path, pages: Sequence[int]) -> Path | None:
    """Копия исходника только из релевантных страниц рядом с ним.

    Чтобы пользователю не листать весь документ в поисках описания при
    проверке. Вызывать только с финальным списком кандидатов: страницы
    оцениваются партиями, и вердикт полон лишь после проверки всех партий.
    Любой сбой возвращает None — отсутствие копии не должно губить разбор.
    """
    numbers = sorted({int(n) for n in pages if int(n) > 0})
    if not numbers:
        return None
    try:
        import pymupdf

        source = Path(source)
        target = source.with_name(candidate_pages_pdf_name(source, numbers))
        if target.resolve() == source.resolve():
            return None
        with pymupdf.open(source) as doc:
            if doc.needs_pass or any(not 1 <= n <= len(doc) for n in numbers):
                return None
            with pymupdf.open() as trimmed:
                for n in numbers:
                    trimmed.insert_pdf(doc, from_page=n - 1, to_page=n - 1)
                trimmed.save(target)
        return target
    except Exception:  # noqa: BLE001 - копия для проверки необязательна
        return None


def _candidate_windows(candidates: Sequence[int], limit: int, *, max_windows: int = 3) -> list[list[int]]:
    """Split >limit candidate pages into overlapping windows (stride limit-1, max 3 windows)."""
    items = list(candidates)
    if len(items) <= limit:
        return [items]
    stride = max(1, limit - 1)
    windows: list[list[int]] = []
    start = 0
    while start < len(items) and len(windows) < max_windows:
        win = items[start:start + limit]
        windows.append(win)
        if start + limit >= len(items):
            break
        start += stride
    return windows


def _norm_street(value: Any) -> str:
    return ' '.join(str(value or '').upper().split())


def _streets_compatible(first: str | None, second: str | None, *, require_nonempty: bool) -> bool:
    a, b = _norm_street(first), _norm_street(second)
    if not a or not b:
        return not require_nonempty
    return a == b or street_names.scene_street_match(a, b)


def _segments_match(a: DescriptionItem, b: DescriptionItem, *, same_lot: bool) -> bool:
    segs_a = getattr(a.data, 'segments', None) or ()
    segs_b = getattr(b.data, 'segments', None) or ()
    if not segs_a or not segs_b:
        return False
    if len(segs_a) != len(segs_b):
        shorter, longer = (a, b) if len(segs_a) < len(segs_b) else (b, a)
        shorter_segs = getattr(shorter.data, 'segments', None) or ()
        longer_segs = getattr(longer.data, 'segments', None) or ()
        min_prefix = 1 if same_lot else 2
        if shorter.complete or len(shorter_segs) < min_prefix:
            return False
        segs_a, segs_b = shorter_segs, longer_segs[:len(shorter_segs)]
    return all(
        math.hypot(float(sa.vector[0]) - float(sb.vector[0]), float(sa.vector[1]) - float(sb.vector[1])) <= 0.05
        and abs(float(sa.distance_ft) - float(sb.distance_ft)) <= 0.05
        for sa, sb in zip(segs_a, segs_b)
    )


def _same_description_in_pdf(a: DescriptionItem, b: DescriptionItem) -> bool:
    """True when two descriptions in the same PDF represent the same parcel."""
    lot_a = lot_identity.canonical(getattr(a.data, 'lot_number', '') or '')
    lot_b = lot_identity.canonical(getattr(b.data, 'lot_number', '') or '')
    if lot_a and lot_b and lot_a != lot_b:
        return False
    same_lot = bool(lot_a and lot_a == lot_b)
    if not _segments_match(a, b, same_lot=same_lot):
        return False
    min_segs = min(len(getattr(a.data, 'segments', None) or ()),
                   len(getattr(b.data, 'segments', None) or ()))
    if not _streets_compatible(getattr(a.data, 'main_street', None),
                               getattr(b.data, 'main_street', None),
                               require_nonempty=not (same_lot or min_segs >= 3)):
        return False
    cross_a = _norm_street(getattr(a.data, 'cross_street', None))
    cross_b = _norm_street(getattr(b.data, 'cross_street', None))
    if (cross_a and cross_b and not same_lot and cross_a != cross_b
            and not street_names.scene_street_match(cross_a, cross_b)):
        return False
    dist_a = float(getattr(a.data, 'distance_to_corner_ft', 0.0) or 0.0)
    dist_b = float(getattr(b.data, 'distance_to_corner_ft', 0.0) or 0.0)
    if abs(dist_a - dist_b) <= 0.05:
        return True
    return same_lot and min(dist_a, dist_b) <= 1e-6


def _closure_gap(item: DescriptionItem) -> float:
    segs = getattr(item.data, 'segments', None) or ()
    dx = sum(float(s.vector[0]) for s in segs)
    dy = sum(float(s.vector[1]) for s in segs)
    return math.hypot(dx, dy)


def _item_richness(item: DescriptionItem) -> tuple[Any, ...]:
    d = item.data
    return (
        1 if item.complete else 0,
        len(getattr(d, 'segments', None) or ()),
        1 if getattr(d, 'corner_to_pob_bearing', None) is not None else 0,
        1 if getattr(d, 'lot_number', None) else 0,
        1 if getattr(d, 'cross_street', None) else 0,
        1 if getattr(d, 'main_street', None) else 0,
        1 if getattr(d, 'main_street_note', None) else 0,
        1 if getattr(d, 'front_segment_index', None) is not None else 0,
        1 if float(getattr(d, 'distance_to_corner_ft', 0.0) or 0.0) > 1e-6 else 0,
        -_closure_gap(item),
    )


def deduplicate_items(items: Sequence[DescriptionItem]) -> tuple[DescriptionItem, ...]:
    """Collapse repeated descriptions of the same parcel within a single PDF."""
    deduped: list[DescriptionItem] = []
    for item in items:
        match_idx = next(
            (idx for idx, existing in enumerate(deduped) if _same_description_in_pdf(existing, item)),
            None,
        )
        if match_idx is None:
            deduped.append(item)
        elif _item_richness(item) > _item_richness(deduped[match_idx]):
            deduped[match_idx] = item
    return tuple(deduped)


def deduplicate_parse_result(result: ParseResult) -> ParseResult:
    if len(result.items) <= 1:
        return result
    deduped = deduplicate_items(result.items)
    if len(deduped) == len(result.items) and all(a is b for a, b in zip(deduped, result.items)):
        return result
    return dc_replace(result, items=deduped)


_POB_BLOCK_RE = re.compile(r'(?i)(?=\b(?:BEGINNING|COMMENCING)\s+(?:at|on)\b)')


def _safe_local_pdf_text(path: str | Path, pages: Sequence[int] | None = None, *, max_chars: int = 120_000) -> str:
    """Best-effort local text layer read for post-parse tie/width hints; never sent to any LLM."""
    try:
        import pymupdf

        target = Path(path)
        if not target.is_file():
            return ''
        parts: list[str] = []
        total = 0
        with pymupdf.open(target) as doc:
            if doc.needs_pass:
                return ''
            indices = [p - 1 for p in pages if isinstance(p, int) and 1 <= p <= len(doc)] if pages else list(range(len(doc)))
            for idx in indices:
                txt = str(doc[idx].get_text('text') or '')
                if txt.strip():
                    parts.append(txt)
                    total += len(txt)
                    if total >= max_chars:
                        break
        return '\n'.join(parts)[:max_chars]
    except Exception:  # noqa: BLE001
        return ''


def matching_lot_pob_hint(desc: Any, source_text: str) -> tuple[str | None, Any]:
    """Safely match local PDF text for one parcel's corner->POB direction / explicit tie."""
    dist = float(getattr(desc, 'distance_to_corner_ft', 0.0) or 0.0)
    if dist <= 1e-6 or not source_text or not source_text.strip():
        return None, None
    try:
        blocks = [b.strip() for b in _POB_BLOCK_RE.split(source_text) if b and b.strip()]
        if not blocks:
            blocks = [source_text]
        street_tokens = [
            tok for tok in re.findall(r'[A-Z0-9]+', str(getattr(desc, 'main_street', '') or '').upper())
            if len(tok) >= 3 and tok not in {'AVE', 'AVENUE', 'ST', 'STREET', 'RD', 'ROAD', 'BLVD', 'LN', 'LANE', 'DR', 'DRIVE', 'PL', 'PLACE', 'CT', 'COURT'}
        ]
        dist_tol = max(0.5, 0.02 * dist)
        found: list[tuple[str | None, Any]] = []
        for block in blocks:
            if street_tokens and not any(tok in block.upper() for tok in street_tokens):
                continue
            preamble, lot_body = lp._split_preamble_and_body(block)
            nums = [
                float((m1 or m2).replace(',', ''))
                for m1, m2 in re.findall(
                    r'(?:\b(\d[\d,]*(?:\.\d+)?)\s*(?:feet|ft|\')|\bdistance\s+of\s+(\d[\d,]*(?:\.\d+)?)\b)',
                    f'{preamble} {lot_body[:500]}',
                    re.IGNORECASE,
                )
            ]
            if len(blocks) > 1 and not any(abs(val - dist) <= dist_tol for val in nums):
                continue
            pob_dir, explicit_tie = lp._extract_pob_tie_hint(
                preamble=preamble, lot_body=lot_body, distance_to_corner=dist,
            )
            if pob_dir is not None or explicit_tie is not None:
                found.append((pob_dir, explicit_tie))
        if not found:
            return None, None
        dirs = {d for d, _ in found if d is not None}
        ties = [t for _, t in found if t is not None]
        if len(dirs) > 1:
            return None, None
        chosen_dir = next(iter(dirs), None)
        chosen_tie = ties[0] if len(ties) == 1 else None
        return chosen_dir, chosen_tie
    except Exception:  # noqa: BLE001
        return None, None


def repair_description_item(item: DescriptionItem, *, source_text: str = '') -> tuple[DescriptionItem, list[str]]:
    """Apply safe, deterministic geometry & street repairs without altering printed numbers arbitrarily.

    Keeps ``corner_to_pob_bearing=None`` untouched when absent in the parse so
    downstream anchor logic never mistakes an inferred tie for a confirmed tie.
    """
    notes: list[str] = []
    model = item.data.model_copy(deep=True)
    updates: dict[str, Any] = {}

    segs = list(getattr(model, 'segments', ()) or ())
    f_idx = getattr(model, 'front_segment_index', None)
    if f_idx is not None and 0 <= f_idx < len(segs):
        c_note = str(getattr(segs[f_idx], 'course_note', '') or '').upper()
        if 'PARALLEL WITH' in c_note or 'AT RIGHT ANGLES' in c_note:
            updates['front_segment_index'] = None
            notes.append('индекс фасада указывал на относительную тыльную/боковую границу — пересчитан по геометрии')

    if (getattr(model, 'cross_street_side_index', None) is not None
            and float(getattr(model, 'distance_to_corner_ft', 0.0) or 0.0) > 0.5):
        updates['cross_street_side_index'] = None

    if model.lot_number and source_text and source_text.strip():
        checked_lot = lp.sanitize_lot_number_against_address(
            model.lot_number, source_text, model.main_street, model.cross_street,
        )
        if checked_lot != model.lot_number:
            updates['lot_number'] = checked_lot
            notes.append(
                f'сброшен ошибочный lot_number={model.lot_number!r} (номер дома в адресе, а не Tax Lot)'
            )

    eff_front = updates.get('front_segment_index', model.front_segment_index)
    eff_cross = updates.get('cross_street_side_index', model.cross_street_side_index)
    if item.complete and len(segs) >= 3:
        repaired_segs, old_to_new, typo_notes = lp._detect_and_repair_obvious_typos(
            segs,
            front_segment_index=eff_front,
            cross_street_side_index=eff_cross,
            from_vision=True,
            auto_apply=False,
            unanimous_llm_passes=0,
        )
        if typo_notes:
            updates['segments'] = repaired_segs
            if old_to_new is not None:
                if eff_front is not None and eff_front in old_to_new:
                    updates['front_segment_index'] = old_to_new[eff_front]
                if eff_cross is not None and eff_cross in old_to_new:
                    updates['cross_street_side_index'] = old_to_new[eff_cross]
            notes.extend(typo_notes)

    if updates:
        model = model.model_copy(update=updates)

    if source_text and source_text.strip():
        try:
            model = lp._ensure_street_width(model, source_text)
        except Exception:  # noqa: BLE001
            pass

    if model.corner_to_pob_bearing is not None and float(model.distance_to_corner_ft or 0.0) > 1e-6 and model.segments:
        try:
            pob_dir, explicit_tie = matching_lot_pob_hint(model, source_text)
            eff_pob_dir = pob_dir or getattr(model, 'pob_direction', None)
            expected_tie = lp.infer_corner_to_pob_bearing(
                model.segments,
                distance_to_corner_ft=model.distance_to_corner_ft,
                front_segment_index=model.front_segment_index,
                front_side=model.front_side,
                pob_direction=eff_pob_dir,
                explicit_tie_segment=explicit_tie,
            )
            if expected_tie is not None:
                cur_tie = model.corner_to_pob_bearing
                if ('segments' in updates or 'front_segment_index' in updates
                        or ((eff_pob_dir is not None or explicit_tie is not None)
                            and lp._angle_diff_deg(cur_tie.azimuth_deg, expected_tie.azimuth_deg) > 120.0)):
                    model = model.model_copy(update={'corner_to_pob_bearing': expected_tie})
                    if not ('segments' in updates or 'front_segment_index' in updates):
                        notes.append('развёрнут румб привязки corner_to_pob_bearing по направлению от угла к POB')
            model, tie_note = lp.align_corner_tie_to_street(model)
            if tie_note:
                notes.append(tie_note)
        except Exception:  # noqa: BLE001
            pass

    return DescriptionItem(model, item.complete), notes


def repair_parse_result(result: ParseResult, *, source_text: str = '') -> tuple[ParseResult, list[str]]:
    if not result.items:
        return result, []
    repaired_items: list[DescriptionItem] = []
    all_notes: list[str] = []
    for item in result.items:
        repaired_item, item_notes = repair_description_item(item, source_text=source_text)
        repaired_items.append(repaired_item)
        all_notes.extend(item_notes)
    return dc_replace(result, items=tuple(repaired_items)), all_notes


def _merge_window_results(
    candidates: Sequence[int],
    window_results: Sequence[ParseResult],
    coverage_complete: bool,
    render_errors: Sequence[int],
) -> ParseResult:
    deduped = deduplicate_items([item for w_res in window_results for item in w_res.items])
    parsed_pages = tuple(sorted({p for r in window_results for p in r.pages}))
    unparsed_pages = tuple(n for n in candidates if n not in parsed_pages)
    attempts = tuple(a for r in window_results for a in r.attempts)
    any_selected = any(r.selected_attempt is not None for r in window_results)
    selected_attempt = 0 if any_selected else None
    all_complete = (
        coverage_complete
        and not render_errors
        and not unparsed_pages
        and bool(window_results)
        and all(r.complete for r in window_results)
    )
    errors = [r.error for r in window_results if r.error]
    return ParseResult(
        items=deduped,
        pages=parsed_pages,
        unparsed_pages=unparsed_pages,
        complete=all_complete,
        attempts=attempts,
        selected_attempt=selected_attempt,
        selection='windowed_merge' if any_selected else None,
        error=None if any_selected else (errors[0] if errors else 'parse_failed'),
        comparison=None,
    )


def parse_pdf(
    path: str | Path,
    config: Mapping[str, Any] | None,
    *,
    search_api_key: str,
    provider: str,
    model: str,
    image_limit: int,
    portal_lot: str | None,
    send: Callable[[Sequence[PageImage], Mapping[str, str | None]], str],
    choose: Callable[[Sequence[PageImage], Sequence[Attempt]], int] | None = None,
    search_send: Callable[..., Any] | None = None,
    search_base_url: str = legal_page_search.BASE_URL,
    search_image_side: int = 1568,
    hydra_api_key: str | None = None,
    hydra_base_url: str = legal_page_search.HYDRA_BASE_URL,
    hydra_model: str = legal_page_search.HYDRA_FALLBACK_MODEL,
    hydra_send: Callable[..., Any] | None = None,
    ocr_fallback: bool = False,
    ocr_dpi: int = 200,
    render_dpi: int = 220,
    render_max_side: int = 3200,
    output_format: str = 'png',
    enhance_scan: bool = False,
    window_excess: bool = False,
    render: Callable[..., list[str]] = render_pdf_pages_base64,
    force_parse: bool = False,
    current: Callable[[], bool] = lambda: True,
    progress: Callable[[str], None] | None = None,
) -> PipelineResult:
    """Search a PDF and parse its candidates using the injected callbacks.

    Returns a diagnostic-only result; the caller must not infer a complete
    document when no images can be rendered, nor use it as a drawing plan.
    """
    if not legal_page_search.enabled(config):
        raise ParseDisabled('Developer multiple-description switch is disabled.')
    check(current)
    if (not isinstance(provider, str) or not provider or not isinstance(model, str) or not model
            or isinstance(image_limit, bool) or not isinstance(image_limit, int) or image_limit < 1):
        raise ValueError('A provider, model and positive image limit are required')
    if (isinstance(render_dpi, bool) or not isinstance(render_dpi, int) or not 96 <= render_dpi <= 350
            or isinstance(render_max_side, bool) or not isinstance(render_max_side, int) or render_max_side < 1200):
        raise ValueError('Invalid rendering settings')
    fmt = str(output_format or 'png').strip().lower()
    if fmt == 'jpg':
        fmt = 'jpeg'
    if fmt not in ('png', 'auto', 'jpeg'):
        raise ValueError('Invalid output_format')
    if portal_lot is not None and not isinstance(portal_lot, str):
        raise ValueError('Invalid portal lot')
    if not isinstance(force_parse, bool):
        raise ValueError('force_parse must be a boolean')
    if not callable(send) or (choose is not None and not callable(choose)):
        raise ValueError('Transport callbacks must be callable')
    path = Path(path)
    search_kwargs: dict[str, Any] = dict(
        api_key=search_api_key,
        base_url=search_base_url,
        image_side=search_image_side,
        send=search_send,
        current=current,
        progress=progress,
    )
    if hydra_api_key or hydra_send is not None:
        search_kwargs.update(
            hydra_api_key=hydra_api_key,
            hydra_base_url=hydra_base_url,
            hydra_model=hydra_model,
            hydra_send=hydra_send,
        )
    if ocr_fallback:
        search_kwargs.update(ocr_fallback=True, ocr_dpi=ocr_dpi)
    search = legal_page_search.search_pdf(path, config, **search_kwargs)
    check(current)
    candidates = search['candidate_pages']
    emit(progress, f"Страницы для разбора: {page_list(candidates) if candidates else 'нет'}.")
    cache.record_portal_observation(path, search['pdf_sha256'], portal_lot)
    if not candidates:
        status = 'no_candidates' if search['coverage_complete'] else 'search_incomplete'
        return PipelineResult(search, None, status, False, None, portal_lot, ())
    if file_metadata._digest(path) != search['pdf_sha256']:
        raise cache.CacheError('PDF changed after page search; parse not started.')
    # Финальный вердикт о релевантных страницах вынесен (все партии проверены
    # внутри search_pdf): рядом с исходником — копия только этих страниц,
    # чтобы пользователь проверял описание, не листая весь документ.
    extracted = write_candidate_pages_pdf(path, candidates)
    if extracted is not None:
        emit(progress, f"Для проверки: копия только релевантных страниц — {extracted.name}.")
    else:
        emit(progress, "Для проверки: копию релевантных страниц сделать не удалось.")

    limit = min(MAX_IMAGES, image_limit)
    use_windows = bool(window_excess and limit >= 4 and len(candidates) > limit)
    windows = _candidate_windows(candidates, limit) if use_windows else [list(candidates[:limit])]
    target_numbers = sorted({n for w in windows for n in w})
    if use_windows:
        emit(progress, f"Кандидатов больше {limit} ({len(candidates)} стр.) — "
                       f"обрабатываю в {len(windows)} перекрывающихся окнах.")

    rendered_by_num: dict[int, PageImage] = {}
    errors: list[int] = []
    for n in target_numbers:
        check(current)
        emit(progress, f"Разбор: подготовка изображения страницы {n} ({fmt.upper()}).")
        try:
            data = render(path, dpi=render_dpi, max_pages=1, max_side_px=render_max_side,
                          pages=[n], rotation_deg=0, enhance_scan=bool(enhance_scan), output_format=fmt)
            if (len(data) != 1 or not isinstance(data[0], str)
                    or not (data[0].startswith('data:image/png;base64,')
                            or data[0].startswith('data:image/jpeg;base64,'))):
                raise ValueError('invalid page image')
            rendered_by_num[n] = PageImage(n, data[0])
        except Exception as exc:
            errors.append(n)
            emit(progress, f"Разбор: страница {n} не подготовлена ({type(exc).__name__}).")
    check(current)
    if file_metadata._digest(path) != search['pdf_sha256']:
        raise cache.CacheError('PDF changed while rendering; parse not started.')
    if not rendered_by_num:
        cache.record_failure(path, search['pdf_sha256'], reason='images_unavailable', pages=candidates)
        return PipelineResult(search, None, 'images_unavailable', False, None, portal_lot, tuple(errors))

    local_text = _safe_local_pdf_text(path, target_numbers)
    settings = {'format': fmt, 'dpi': render_dpi, 'max_side_px': render_max_side,
                'rotation_deg': 0, 'enhance_scan': bool(enhance_scan), 'render_strategy': 'one-page-v1'}

    if len(windows) == 1:
        pages = [rendered_by_num[n] for n in windows[0] if n in rendered_by_num]
        # Search and render coverage are separate from the parser's reported
        # completeness. Missing images must never become a complete document.
        complete = bool(search['coverage_complete']) and not errors
        context = cache.cache_context(pdf_sha256=search['pdf_sha256'], pages=pages,
                                      candidate_pages=candidates, image_settings=settings,
                                      provider=provider, model=model,
                                      filename_lot=lot_identity.lot_from_filename(path),
                                      search_complete=complete, image_limit=image_limit)
        saved = None if force_parse else cache.load_result(path, context)
        if saved is not None:
            emit(progress, "Разбор: использован сохранённый результат, новый запрос не отправлялся.")
            result, original_portal_lot = saved
            result = deduplicate_parse_result(result)
            result, repair_notes = repair_parse_result(result, source_text=local_text)
            for note in repair_notes:
                emit(progress, f"Разбор: {note}.")
            return PipelineResult(search, result, 'parsed', True, original_portal_lot, portal_lot, tuple(errors))
        raw_result = parse_pages(config, pages, candidate_pages=candidates, image_limit=image_limit,
                                 filename_lot=lot_identity.lot_from_filename(path), portal_lot=portal_lot,
                                 search_complete=complete, send=send, choose=choose, current_job=current, progress=progress)
        check(current)
        result = deduplicate_parse_result(raw_result)
        if len(result.items) < len(raw_result.items):
            emit(progress, f"Разбор: удалены дубликаты одного участка в PDF ({len(raw_result.items)} → {len(result.items)}).")
        result, repair_notes = repair_parse_result(result, source_text=local_text)
        for note in repair_notes:
            emit(progress, f"Разбор: {note}.")
        cache.save_result(path, context, result, portal_lot=portal_lot)
        if not result.items and not force_parse:
            fallback = cache.load_latest_complete(path)
            if fallback is not None:
                restored, original_portal_lot = fallback
                restored = deduplicate_parse_result(restored)
                restored, repair_notes = repair_parse_result(restored, source_text=local_text)
                for note in repair_notes:
                    emit(progress, f"Разбор: {note}.")
                emit(progress, "Разбор: свежий запрос не удался — использовано ранее сохранённое "
                               "полное описание этого PDF; сверьте его перед использованием.")
                return PipelineResult(search, restored, 'parsed', True, original_portal_lot,
                                      portal_lot, tuple(errors))
        return PipelineResult(search, result, 'parsed' if result.selected_attempt is not None else 'parse_failed',
                              False, portal_lot, portal_lot, tuple(errors))

    # Windowed multi-pass for >limit candidate pages (all windows stay independently cacheable).
    window_results: list[ParseResult] = []
    all_cached = True
    first_original_portal: str | None = None
    for idx, win in enumerate(windows, 1):
        check(current)
        win_pages = [rendered_by_num[n] for n in win if n in rendered_by_num]
        if not win_pages:
            continue
        win_errors = [n for n in win if n not in rendered_by_num]
        win_complete = bool(search['coverage_complete']) and not win_errors and len(win) == len(candidates)
        win_context = cache.cache_context(pdf_sha256=search['pdf_sha256'], pages=win_pages,
                                          candidate_pages=win, image_settings=settings,
                                          provider=provider, model=model,
                                          filename_lot=lot_identity.lot_from_filename(path),
                                          search_complete=win_complete, image_limit=image_limit)
        saved_win = None if force_parse else cache.load_result(path, win_context)
        if saved_win is not None:
            w_res, w_orig = saved_win
            if first_original_portal is None:
                first_original_portal = w_orig
            emit(progress, f"Разбор (окно {idx}/{len(windows)}): использован кэш.")
        else:
            all_cached = False
            emit(progress, f"Разбор (окно {idx}/{len(windows)}): страницы {page_list([p.number for p in win_pages])}.")
            w_res = parse_pages(config, win_pages, candidate_pages=win, image_limit=image_limit,
                                filename_lot=lot_identity.lot_from_filename(path), portal_lot=portal_lot,
                                search_complete=win_complete, send=send, choose=choose,
                                current_job=current, progress=progress)
            check(current)
            cache.save_result(path, win_context, w_res, portal_lot=portal_lot)
        window_results.append(w_res)
    merged = _merge_window_results(candidates, window_results, bool(search['coverage_complete']), errors)
    merged, repair_notes = repair_parse_result(merged, source_text=local_text)
    for note in repair_notes:
        emit(progress, f"Разбор: {note}.")
    if not merged.items and not force_parse:
        fallback = cache.load_latest_complete(path)
        if fallback is not None:
            restored, original_portal_lot = fallback
            restored = deduplicate_parse_result(restored)
            restored, repair_notes = repair_parse_result(restored, source_text=local_text)
            for note in repair_notes:
                emit(progress, f"Разбор: {note}.")
            emit(progress, "Разбор: свежий запрос не удался — использовано ранее сохранённое "
                           "полное описание этого PDF; сверьте его перед использованием.")
            return PipelineResult(search, restored, 'parsed', True, original_portal_lot,
                                  portal_lot, tuple(errors))
    orig_portal = first_original_portal if (all_cached and window_results) else portal_lot
    return PipelineResult(search, merged, 'parsed' if merged.selected_attempt is not None else 'parse_failed',
                          all_cached and bool(window_results), orig_portal, portal_lot, tuple(errors))
