"""End-to-end orchestration with synthetic PDFs and mock transports only."""
import json

import pymupdf
import pytest

import multiple_description_pipeline as pipeline
from multiple_description_parse import ImageSizeRejected, ParseDisabled
from test_multiple_description_parse import ON, answer, item
from test_legal_page_search import make_pdf, response


def searcher(base, key, model, state, assets, qs):
    return response(qs, {1: .9, 2: .8}, 'two')


def test_disabled_before_open_render_or_network(tmp_path):
    def no(*args, **kwargs):
        pytest.fail('unexpected side effect')
    with pytest.raises(ParseDisabled):
        pipeline.parse_pdf(tmp_path / 'missing.pdf', {}, search_api_key='x', provider='hydra',
                           model='grok-4.7', image_limit=10, portal_lot=None, send=no,
                           search_send=no, render=no)
    assert not list(tmp_path.iterdir())


def test_search_parse_and_cache_reuse_with_changed_portal(tmp_path):
    pdf = tmp_path / 'OUR 6 NEW.pdf'
    make_pdf(pdf, 2)
    calls = []
    def send(images, context):
        calls.append(([p.number for p in images], dict(context)))
        return answer([item('5'), item('6')])
    args = dict(search_api_key='key', provider='hydra', model='grok-4.7', image_limit=10,
                send=send, search_send=searcher)
    result = pipeline.parse_pdf(pdf, ON, portal_lot='8', **args)
    assert result.status == 'parsed' and not result.cached and result.parse.complete
    assert [i.data.lot_number for i in result.parse.items] == ['5', '6']
    assert calls == [([1, 2], {'filename_lot': '6', 'portal_lot': '8'})]
    result2 = pipeline.parse_pdf(pdf, ON, portal_lot='9', **args)
    assert result2.cached and result2.original_portal_lot == '8' and result2.current_portal_lot == '9'
    assert len(calls) == 1
    history = json.loads((tmp_path / 'OUR 6 NEW.pdf.multi-parse.json').read_text())
    assert [entry['lot'] for entry in history['portal_observations']] == ['8', '9']
    for name in ('OUR 6 NEW.pdf.multi-parse.json', 'OUR 6 NEW.pdf.page-search.json'):
        text = (tmp_path / name).read_text(encoding='utf8')
        assert 'data:image' not in text and 'key' not in text


def test_failed_fresh_parse_reuses_earlier_complete_parse(tmp_path):
    # LOT 21 из живого прогона 25.11.2026: PDF уже разобран целиком, а
    # финальный проход другой моделью трижды лёг по тайм-ауту. Описание не
    # должно выпадать из чертежа — берётся сохранённый полный разбор.
    pdf = tmp_path / 'OUR 6 NEW.pdf'
    make_pdf(pdf, 2)
    first = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                               image_limit=10, portal_lot='8',
                               send=lambda images, context: answer([item('5')]), search_send=searcher)
    assert first.status == 'parsed' and not first.cached
    def timed_out(images, context):
        raise TimeoutError('provider down')
    messages = []
    second = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='other-model',
                                image_limit=10, portal_lot='8', send=timed_out,
                                search_send=searcher, progress=messages.append)
    assert second.status == 'parsed' and second.cached
    assert [i.data.lot_number for i in second.parse.items] == ['5']
    assert any('ранее сохранённое' in m for m in messages)
    # Явный повторный разбор сохранённым результатом не подменяется.
    third = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='other-model',
                               image_limit=10, portal_lot='8', send=timed_out,
                               search_send=searcher, force_parse=True)
    assert third.status == 'parse_failed' and not third.cached


def test_missing_rerender_is_incomplete_and_does_not_hide_other_candidates(tmp_path):
    pdf = tmp_path / 'OUR 6 NEW.pdf'
    make_pdf(pdf, 2)
    def render(path, **kwargs):
        if kwargs['pages'] == [1]:
            raise ValueError('unreadable')
        return ['data:image/png;base64,ZmFrZQ==']
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=10, portal_lot=None, search_send=searcher, render=render,
                                send=lambda imgs, ctx: answer([item('6')]))
    assert result.render_errors == (1,) and result.parse.pages == (2,)
    assert result.parse.unparsed_pages == (1,) and not result.parse.complete
    again = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                               image_limit=10, portal_lot=None, search_send=searcher, render=render,
                               send=lambda *a: pytest.fail('expected cache'))
    assert again.cached and again.parse.unparsed_pages == (1,)


def test_limit_does_not_render_excess_pages_but_marks_them_unparsed(tmp_path):
    pdf = tmp_path / 'test.pdf'
    make_pdf(pdf, 2)
    rendered = []
    def render(path, **kwargs):
        rendered.extend(kwargs['pages'])
        return ['data:image/png;base64,ZmFrZQ==']
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=1, portal_lot=None, search_send=searcher, render=render,
                                send=lambda *a: answer([item()]))
    assert rendered == [1] and result.parse.unparsed_pages == (2,) and not result.parse.complete


def test_candidate_pages_pdf_written_next_to_source(tmp_path):
    pdf = tmp_path / 'LOT 30 NEW.pdf'
    make_pdf(pdf, 4)
    messages = []
    def finder(base, key, model, state, assets, qs):
        return response(qs, {2: .9, 4: .8}, 'two')
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=10, portal_lot=None, search_send=finder,
                                send=lambda imgs, ctx: answer([item('30')]),
                                progress=messages.append)
    assert result.status == 'parsed'
    extracted = tmp_path / 'LOT 30 NEW_p2,4.pdf'
    assert extracted.is_file()
    with pymupdf.open(extracted) as doc:
        assert [page.get_text().strip() for page in doc] == ['Page 2', 'Page 4']
    assert any('LOT 30 NEW_p2,4.pdf' in message for message in messages)


def test_candidate_pages_pdf_uses_final_verdict_across_batches(tmp_path):
    # Страницы проверяются партиями по 8: релевантные есть и в первой, и во
    # второй партии. Копия делается по финальному списку после всех партий.
    pdf = tmp_path / 'LOT 30 NEW.pdf'
    make_pdf(pdf, 10)
    def finder(base, key, model, state, assets, qs):
        return response(qs, {3: .9, 9: .85}, 'two')
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=10, portal_lot=None, search_send=finder,
                                send=lambda imgs, ctx: answer([item('30')]))
    assert result.status == 'parsed'
    extracted = tmp_path / 'LOT 30 NEW_p3,9.pdf'
    assert extracted.is_file()
    with pymupdf.open(extracted) as doc:
        assert [page.get_text().strip() for page in doc] == ['Page 3', 'Page 9']


def test_no_candidate_pages_pdf_when_nothing_relevant(tmp_path):
    pdf = tmp_path / 'test.pdf'
    make_pdf(pdf, 2)
    def no_candidates(base, key, model, state, assets, qs):
        return response(qs, {}, 'zero')
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=10, portal_lot=None, search_send=no_candidates,
                                send=lambda *a: pytest.fail('must not parse'))
    assert result.status == 'no_candidates'
    assert not list(tmp_path.glob('*_p*.pdf'))


def test_candidate_pages_pdf_failure_does_not_break_parse(tmp_path, monkeypatch):
    pdf = tmp_path / 'LOT 30 NEW.pdf'
    make_pdf(pdf, 2)
    monkeypatch.setattr(pipeline, 'write_candidate_pages_pdf', lambda *a, **k: None)
    messages = []
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=10, portal_lot=None, search_send=searcher,
                                send=lambda imgs, ctx: answer([item('30')]),
                                progress=messages.append)
    assert result.status == 'parsed'
    assert any('не удалось' in message for message in messages)


def test_no_pages_is_not_sent_to_parsing_model(tmp_path):
    pdf = tmp_path / 'test.pdf'
    make_pdf(pdf, 2)
    def no_candidates(base, key, model, state, assets, qs):
        return response(qs, {}, 'zero')
    result = pipeline.parse_pdf(pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
                                image_limit=10, portal_lot=None, search_send=no_candidates,
                                send=lambda *a: pytest.fail('must not parse'))
    assert result.status == 'no_candidates' and result.parse is None


def test_size_failure_and_reuse_incomplete_result(tmp_path):
    pdf = tmp_path / 'test.pdf'
    make_pdf(pdf, 2)
    calls = []
    def send(imgs, ctx):
        calls.append(len(imgs))
        if len(imgs) == 2:
            raise ImageSizeRejected(1)
        return answer([item()])
    kwargs = dict(search_api_key='key', provider='hydra', model='grok-4.7', image_limit=10,
                  portal_lot=None, search_send=searcher, send=send)
    result = pipeline.parse_pdf(pdf, ON, **kwargs)
    assert calls == [2, 1] and not result.parse.complete
    assert result.parse.unparsed_pages == (2,)
    assert pipeline.parse_pdf(pdf, ON, **kwargs).cached
    assert calls == [2, 1]


def test_all_images_unavailable_records_non_cacheable_failure(tmp_path):
    pdf = tmp_path / 'test.pdf'
    make_pdf(pdf, 2)
    def broken(*args, **kwargs):
        raise ValueError('private image details')
    args = dict(search_api_key='key', provider='hydra', model='grok-4.7', image_limit=10,
                portal_lot=None, search_send=searcher, render=broken,
                send=lambda *a: pytest.fail('no available images'))
    result = pipeline.parse_pdf(pdf, ON, **args)
    assert result.status == 'images_unavailable' and result.render_errors == (1, 2)
    text = (tmp_path / 'test.pdf.multi-parse.json').read_text()
    run = json.loads(text)['runs'][-1]
    assert run['error'] == 'images_unavailable' and run['unparsed_pages'] == [1, 2]
    assert not run['cacheable'] and 'private image details' not in text


def test_vision_fallback_only_on_confirmed_absence():
    selected = pipeline.VisionTarget('hydra', 'configured-model', 50)
    fallback = pipeline.VisionTarget('hydra', 'grok-4.7', 10)
    assert pipeline.choose_vision_target(selected, 'yes', fallback) == selected
    assert pipeline.choose_vision_target(selected, 'unknown', fallback) == selected
    assert pipeline.choose_vision_target(selected, 'no', fallback) == fallback
    with pytest.raises(pipeline.VisionUnavailable):
        pipeline.choose_vision_target(selected, 'no', None)
    with pytest.raises(ValueError):
        pipeline.choose_vision_target(selected, 'timeout', fallback)


def test_grok_vision_reserve_is_configured_but_switch_remains_off():
    import llm_parser
    for cfg in (llm_parser.DEFAULT_CONFIG, json.loads(__import__('pathlib').Path('config.json').read_text())):
        assert cfg['multiple_description_search']['enabled'] is False
        reserve = pipeline.configured_vision_fallback(cfg)
        assert reserve == pipeline.VisionTarget('hydra', 'grok-4.7', 10)
        current = pipeline.VisionTarget('hydra', 'glm-5.2', 50)
        assert pipeline.choose_vision_target(current, 'unknown', reserve) == current
        assert pipeline.choose_vision_target(current, 'no', reserve) == reserve


def test_invalid_reserve_cannot_implicitly_enable_or_guess_limit():
    with pytest.raises(ValueError):
        pipeline.configured_vision_fallback({'multiple_description_search': {'vision_fallback':
                                             {'provider': 'hydra', 'model': 'grok-4.7', 'image_limit': True}}})
    assert pipeline.configured_vision_fallback({}) is None


def test_explicit_force_reparses_with_current_portal_without_repeating_search(tmp_path):
    pdf = tmp_path / 'OUR 6.pdf'
    make_pdf(pdf, 2)
    calls, searches = [], []
    def send(imgs, ctx):
        calls.append(dict(ctx))
        return answer([item('5')])
    def search(base, key, model, state, assets, qs):
        searches.append(1)
        return searcher(base, key, model, state, assets, qs)
    args = dict(search_api_key='key', provider='hydra', model='grok-4.7', image_limit=10,
                search_send=search, send=send)
    pipeline.parse_pdf(pdf, ON, portal_lot='7', **args)
    pipeline.parse_pdf(pdf, ON, portal_lot='8', force_parse=True, **args)
    assert [x['portal_lot'] for x in calls] == ['7', '8']
    assert len(searches) == 1


def test_jpeg_and_auto_format_cache_isolation(tmp_path):
    pdf = tmp_path / 'OUR 6 NEW.pdf'
    make_pdf(pdf, 2)
    formats_seen = []

    def fake_render(path, **kwargs):
        fmt = kwargs['output_format']
        formats_seen.append((fmt, kwargs['enhance_scan']))
        if fmt == 'jpeg':
            return ['data:image/jpeg;base64,/9j/4AAQ']
        return ['data:image/png;base64,ZmFrZQ==']

    calls = []
    def send(imgs, ctx):
        calls.append([p.data_url.split(',', 1)[0] for p in imgs])
        return answer([item('6')])

    r_png = pipeline.parse_pdf(
        pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
        image_limit=10, portal_lot=None, search_send=searcher, send=send,
        render=fake_render, output_format='png', enhance_scan=False,
    )
    r_jpeg = pipeline.parse_pdf(
        pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
        image_limit=10, portal_lot=None, search_send=searcher, send=send,
        render=fake_render, output_format='jpeg', enhance_scan=True,
    )
    assert not r_png.cached and not r_jpeg.cached
    assert len(calls) == 2
    assert calls[0] == ['data:image/png;base64', 'data:image/png;base64']
    assert calls[1] == ['data:image/jpeg;base64', 'data:image/jpeg;base64']
    assert formats_seen == [('png', False), ('png', False), ('jpeg', True), ('jpeg', True)]


def test_excess_candidate_pages_overlap_windowing_and_dedup(tmp_path):
    pdf = tmp_path / 'MANY.pdf'
    make_pdf(pdf, 13)
    def many_finder(base, key, model, state, assets, qs):
        return response(qs, {p: 0.9 for p in state['assets_pages']} if 'assets_pages' in state
                        else {int(k.split('_')[1]): 0.9 for k in qs if k.startswith('page_')}, 'four_plus')

    windows_sent = []
    def send(imgs, ctx):
        nums = [p.number for p in imgs]
        windows_sent.append(nums)
        if nums[0] == 1:
            return answer([item('1'), item('10')])
        return answer([item('10'), item('13')])

    res = pipeline.parse_pdf(
        pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
        image_limit=10, portal_lot=None, search_send=many_finder, send=send,
        window_excess=True,
    )
    assert windows_sent == [list(range(1, 11)), [10, 11, 12, 13]]
    assert res.status == 'parsed'
    assert res.parse.unparsed_pages == ()
    assert [i.data.lot_number for i in res.parse.items] == ['1', '10', '13']


def test_intra_pdf_dedup_collapses_same_lot_even_across_pages_and_cache(tmp_path):
    """Point 2: Повторы одного и того же описания в одном PDF схлопываются в самый полный вариант."""
    pdf = tmp_path / 'OUR 49.pdf'
    make_pdf(pdf, 12)
    # Two pages inside the same PDF (e.g. Exhibit A + Mortgage) describe the exact same lot:
    # first is partial / missing lot_number & tie; second is complete and richer.
    copy_a = item(lot=None)
    copy_a['complete'] = False
    copy_a['data']['segments'] = copy_a['data']['segments'][:3]
    copy_a['data']['corner_to_pob_bearing'] = None
    copy_a['data']['main_street'] = 'Hylan Blvd'

    copy_b = item(lot='49')
    copy_b['data']['main_street'] = 'Hylan Boulevard'
    copy_b['data']['distance_to_corner_ft'] = 55.0
    copy_b['data']['corner_to_pob_bearing'] = {
        'ns': 'N', 'degrees': 55, 'minutes': 4, 'seconds': 10.0, 'ew': 'E', 'distance_ft': 55.0,
    }
    copy_a['data']['distance_to_corner_ft'] = 55.0

    # Pre-seed an older non-deduped cache entry to also verify cache hits get deduplicated.
    res_uncached = pipeline.parse_pdf(
        pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
        image_limit=12, portal_lot=None, search_send=searcher,
        send=lambda *a: answer([copy_a, copy_b], complete=True),
    )
    assert not res_uncached.cached
    assert len(res_uncached.parse.items) == 1
    kept = res_uncached.parse.items[0]
    assert kept.complete is True
    assert kept.data.lot_number == '49'
    assert kept.data.corner_to_pob_bearing is not None

    # Force a stale un-deduped payload in sidecar cache and verify cached hit also deduplicates cleanly.
    import json
    sidecar = pdf.parent / f'{pdf.name}.multi-parse.json'
    cached_data = json.loads(sidecar.read_text(encoding='utf-8'))
    cached_data['runs'][-1]['items'] = [
        {'complete': False, 'data': kept.data.model_copy(update={'segments': kept.data.segments[:3], 'corner_to_pob_bearing': None, 'lot_number': None}).model_dump(mode='json')},
        {'complete': True, 'data': kept.data.model_dump(mode='json')},
    ]
    sidecar.write_text(json.dumps(cached_data), encoding='utf-8')
    res_cached = pipeline.parse_pdf(
        pdf, ON, search_api_key='key', provider='hydra', model='grok-4.7',
        image_limit=12, portal_lot=None, search_send=searcher,
        send=lambda *a: pytest.fail('should hit cache'),
    )
    assert res_cached.cached
    assert len(res_cached.parse.items) == 1
    assert res_cached.parse.items[0].data.lot_number == '49'


def test_intra_pdf_dedup_keeps_distinct_parcels_and_distinct_corner_distances():
    """Point 2: Разные участки одного PDF (разные дистанции/лоты/длины) не сливаются."""
    import multiple_description_parse as parse

    def with_dist(lot, dist):
        entry = item(lot=lot)
        entry['data']['distance_to_corner_ft'] = dist
        return entry

    lot_a = with_dist(None, 55.42)
    lot_b = with_dist(None, 100.11)
    lot_c = with_dist('6', 55.42)
    lot_d = with_dist('5', 55.42)
    parsed = parse.read_response(answer([lot_a, lot_b, lot_c, lot_d]), [2, 3])
    deduped = pipeline.deduplicate_items(parsed.items)
    # lot_a (None, 55.42) shares distance & segments with lot_c ('6', 55.42) -> merges into lot_c ('6', 55.42);
    # lot_b (None, 100.11) has distinct corner distance and lot_d ('5', 55.42) has distinct lot_number -> both kept!
    lots_and_dists = [(i.data.lot_number, i.data.distance_to_corner_ft) for i in deduped]
    assert (None, 100.11) in lots_and_dists
    assert ('6', 55.42) in lots_and_dists
    assert ('5', 55.42) in lots_and_dists
    assert len(deduped) == 3


def test_safe_post_parse_repairs_180_flip_clear_lookalike_and_local_hints(tmp_path):
    """2.2: 180° разворот, однозначная похожая цифра OCR (3↔8) и ширина/POB из текста PDF без отправки текста в ИИ."""
    import acad_builder as ab
    import llm_parser as lp
    import multiple_description_drawing as drawing
    import multiple_description_handoff as handoff
    import multiple_description_runtime as runtime

    # 1) Real PDF containing selectable deed text with width + easterly tie (NEVER sent to LLM).
    pdf = tmp_path / 'OUR 28.pdf'
    deed_text = (
        "BEGINNING at a point on the southerly side of Aspenwall Street (40 feet wide), "
        "distant 420.00 feet easterly from the corner formed by the intersection of the "
        "southerly side of Aspenwall Street with the easterly side of 149th Street;\n"
        "RUNNING THENCE S 14°39'40\" E, 100.00 feet;\n"
        "THENCE N 75°20'20\" E, 55.00 feet;\n"
        "THENCE N 14°39'40\" W, 100.00 feet;\n"
        "THENCE S 75°20'20\" W, 55.00 feet to BEGINNING."
    )
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 72), deed_text)
    doc.save(pdf)
    doc.close()

    def seg(ns, d, m, s, ew, dist):
        return dict(ns=ns, degrees=d, minutes=m, seconds=s, ew=ew, distance_ft=dist)

    # Flipped side #3 (S 14°39'40" E instead of N 14°39'40" W -> 200 ft closure gap!),
    # plus corner_to_pob_bearing=None and empty main_street_note.
    flipped_lot = {
        'complete': True,
        'data': {
            'lot_number': '28',
            'main_street': 'Aspenwall Street',
            'main_street_note': '',
            'cross_street': '149th Street',
            'distance_to_corner_ft': 420.0,
            'front_segment_index': 3,
            'corner_to_pob_bearing': None,
            'segments': [
                seg('S', 14, 39, 40, 'E', 100.0),
                seg('N', 75, 20, 20, 'E', 55.0),
                seg('S', 14, 39, 40, 'E', 100.0),  # 180° backwards!
                seg('S', 75, 20, 20, 'W', 55.0),
            ],
        },
    }
    sent_payloads = []
    def send(imgs, context):
        sent_payloads.append(dict(context))
        assert 'Aspenwall' not in json.dumps(context)  # PDF text NEVER sent to LLM!
        return answer([flipped_lot])

    target = runtime.ResolvedTarget('hydra', 'grok-4.7', 'https://example.test', 'key', 10)
    batch = runtime.run_batch(
        [runtime.FileJob(pdf, True)], ON, target=target, search_api_key='skey',
        send=send, choose=None, search_send=lambda b, k, m, st, a, qs: response(qs, {1: 0.99}, 'one'),
    )
    assert len(sent_payloads) == 1
    view = handoff.build_handoff(batch)
    repaired_item = batch.files[0].result.parse.items[0]
    assert repaired_item.data.segments[2].ns == 'N' and repaired_item.data.segments[2].ew == 'W'
    assert "40' WIDE" in (repaired_item.data.main_street_note or '').upper()
    assert repaired_item.data.corner_to_pob_bearing is None  # anchor invariant kept!
    planned = view.drawable[0].plan
    assert planned.closure.distance <= 0.02
    assert planned.description.corner_to_pob_bearing is not None
    # Corner->POB goes easterly (~N 75°20'20" E) matching the local deed text hint.
    assert 60.0 < planned.description.corner_to_pob_bearing.azimuth_deg < 90.0

    # 2) Clear single lookalike digit on non-symmetric polygon (Doty Ave: N 81°46'56" W -> N 31°46'56" W)
    #    repairs automatically and tags red; ambiguous non-lookalike digit (54.00' vs 56.00', 4↔6) stays
    #    UNCHANGED and surfaces as suspicion!
    pdf2 = tmp_path / 'OUR 99.pdf'
    make_pdf(pdf2, 1)
    lookalike_lot = {
        'complete': True,
        'data': {
            'main_street': 'Doty Avenue',
            'lot_number': '99',
            'segments': [
                seg('N', 81, 46, 56, 'W', 25.0),  # single clear lookalike 8↔3 (true: N 31°46'56" W)
                seg('S', 56, 48, 40, 'W', 115.15),
                seg('S', 42, 3, 54, 'E', 25.41),
                seg('N', 56, 57, 43, 'E', 110.68),
            ],
        },
    }
    non_lookalike_lot = {
        'complete': True,
        'data': {
            'main_street': 'Main St',
            'lot_number': '100',
            'front_segment_index': 1,
            'segments': [
                seg('N', 0, 0, 0, 'E', 100.0),
                seg('N', 90, 0, 0, 'E', 56.0),
                seg('S', 0, 0, 0, 'E', 100.0),
                seg('S', 90, 0, 0, 'W', 54.0),  # 4↔6 is NOT lookalike -> NEVER auto-fixed!
            ],
        },
    }
    batch2 = runtime.run_batch(
        [runtime.FileJob(pdf2, True)], ON, target=target, search_api_key='skey',
        send=lambda *a: answer([lookalike_lot, non_lookalike_lot]),
        choose=None, search_send=lambda b, k, m, st, a, qs: response(qs, {1: 0.99}, 'one'),
    )
    view2 = handoff.build_handoff(batch2)
    fixed_desc, untouched_desc = [d.outcome.data for d in view2.descriptions]
    assert fixed_desc.segments[0].degrees == 31
    assert len(fixed_desc.segments[0]._auto_corrections) == 1
    assert untouched_desc.segments[3].distance_ft == pytest.approx(54.0)
    assert view2.descriptions[1].outcome.typo_suspicions
    assert view2.descriptions[1].outcome.typo_suspicions[0].is_lookalike is False


def test_ridgewood_lot98_tie_without_feet_043_closure_typo_and_east_west_bearingless():
    """Regressions for 383 Ridgewood Ave:
    1) LOT 98 phrasing without 'feet' ('distance of 317.74 from the intersection formed by ...');
    2) LOT 98 single quadrant flip repair within 0.08 ft (true closure 0.0427 ft > old 0.04 cap);
    3) Strict-schema bearingless 'easterly'/'westerly' with degrees=0 normalizes to 90°, not 0°.
    """
    import llm_parser as lp
    import multiple_description_parse as mdp

    lot98_text = (
        "BEGINNING at a point on the westerly record line of Cortelyou Avenue, "
        "said point of beginning being located a distance of 317.74 from the intersection "
        "formed by the westerly line of Cortelyou Avenue and the northerly line of Sweet Brook Road, "
        "and running thence from said point of Beginning the following courses;\n"
        "South 80 degrees 23 minutes 13 seconds West a distance of 113.05 feet to a point;\n"
        "THENCE North 9 degrees 36 minutes 31 seconds West a distance of 35.00 feet to a point;\n"
        "THENCE North 80 degrees 23 minutes 13 seconds East a distance of 113.09 feet to a point;\n"
        "THENCE South 9 degrees 36 minutes 47 seconds East along Cortelyou Avenue a distance of 35.00 feet "
        "to the point or place of BEGINNING."
    )
    parsed, _ = lp.parse_with_regex(lot98_text)
    assert parsed.main_street == 'Cortelyou Avenue'
    assert parsed.cross_street == 'Sweet Brook Road'
    assert parsed.distance_to_corner_ft == pytest.approx(317.74)

    # Single quadrant flip on LOT 98 (S 9°36'31" W instead of N 9°36'31" W) must be flagged by
    # detect_typo_suspicions (and repairable with auto_apply=True) even though the deed's honest
    # rounding closure is 0.0427 ft (> old 0.040 ft threshold).
    flipped_desc = parsed.model_copy(update={
        'segments': [
            parsed.segments[0],
            lp._mutate_segment_bearing(parsed.segments[1], ns='S'),
            parsed.segments[2],
            parsed.segments[3],
        ],
    })
    suspicions = lp.detect_typo_suspicions(flipped_desc)
    assert suspicions and suspicions[0].kind == 'quadrant_flip'
    assert suspicions[0].suggested_value == "N 9°36'31\" W"
    repaired_segs, _, notes = lp._detect_and_repair_obvious_typos(
        flipped_desc.segments,
        front_segment_index=flipped_desc.front_segment_index,
        from_vision=True,
        auto_apply=True,
    )
    assert notes and repaired_segs[1].ns == 'N'

    # Cardinal east/west under strict json_schema (ns restricted to N/S) with degrees=0
    east_seg = lp.Segment(ns='N', degrees=0, minutes=0, seconds=0, ew='E',
                          distance_ft=213.06, has_bearing=False,
                          course_note='easterly at right angles to Ridgewood Avenue')
    west_seg = lp.Segment(ns='S', degrees=0, minutes=0, seconds=0, ew='W',
                          distance_ft=213.10, has_bearing=False,
                          course_note='westerly and parallel with first course')
    assert east_seg.degrees == 90 and east_seg.ew == 'E'
    assert west_seg.degrees == 90 and west_seg.ew == 'W'


