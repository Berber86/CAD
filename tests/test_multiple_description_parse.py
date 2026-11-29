"""Network-free tests for the experimental stage 3 parsing policy."""
import json
import math

import pytest

import multiple_description_parse as md

ON = {"multiple_description_search": {"enabled": True}}


def pages(n):
    return [md.PageImage(i, f"data:image/png;base64,ZmFrZQ{i}") for i in range(1, n + 1)]


def item(lot="1", *, complete=True, delta=0):
    def seg(ns, degrees, ew, distance):
        return dict(ns=ns, degrees=degrees, minutes=0, seconds=0, ew=ew, distance_ft=distance)
    return {"complete": complete, "data": {"main_street": "Main St", "lot_number": lot,
        "segments": [seg('N', 0, 'E', 10), seg('N', 90, 'E', 10),
                     seg('S', 0, 'E', 10), seg('S', 90, 'W', 10 + delta)]}}


def answer(items, complete=True):
    return json.dumps({"descriptions": items, "complete": complete})


def call(send, n=2, **kwargs):
    params = dict(image_limit=50, filename_lot="6", portal_lot="7", search_complete=True, send=send)
    params.update(kwargs)
    return md.parse_pages(ON, pages(n), **params)


def test_disabled_without_side_effects():
    with pytest.raises(md.ParseDisabled):
        md.parse_pages({}, [], image_limit=10, filename_lot=None, portal_lot=None,
                       search_complete=True, send=lambda *a: pytest.fail('sent'))


def test_full_multiple_descriptions_and_duplicate_preserved():
    seen = []
    def send(imgs, context):
        seen.append(([p.number for p in imgs], dict(context)))
        return answer([item('5'), item('6'), item('6')])
    result = call(send)
    assert seen == [([1, 2], {'filename_lot': '6', 'portal_lot': '7'})]
    assert [i.data.lot_number for i in result.items] == ['5', '6', '6']
    assert result.complete and result.pages == (1, 2) and result.unparsed_pages == ()
    assert result.selected_attempt == 0 and result.error is None


def test_limiting_page_order_and_incomplete_search():
    result = call(lambda *a: answer([item()]), n=55, image_limit=10)
    assert result.pages == tuple(range(1, 11))
    assert result.unparsed_pages == tuple(range(11, 56))
    assert not result.complete
    result = call(lambda *a: answer([item()]), search_complete=False)
    assert not result.complete


def test_maximum_fifty_even_with_larger_provider_limit():
    result = call(lambda *a: answer([]), n=51, image_limit=99)
    assert len(result.pages) == 50 and result.unparsed_pages == (51,)
    assert not result.complete


def test_bad_images_and_duplicate_or_disordered_pages_are_rejected():
    for values in ([md.PageImage(2, 'data:image/png;base64,WA'), md.PageImage(1, 'data:image/png;base64,WA')],
                   [md.PageImage(1, 'data:image/png;base64,WA')] * 2,
                   [md.PageImage(1, 'https://example.com/private')]):
        with pytest.raises(ValueError):
            md.parse_pages(ON, values, image_limit=10, filename_lot=None, portal_lot=None,
                           search_complete=True, send=lambda *a: pytest.fail('sent'))


def test_two_retries_same_images_and_no_secret_in_attempt():
    calls = []
    def send(imgs, context):
        calls.append(tuple(p.number for p in imgs))
        raise RuntimeError('secret provider response')
    result = call(send, n=3)
    assert calls == [(1, 2, 3)] * 3
    assert not result.items and result.error == 'request_failed'
    assert result.unparsed_pages == (1, 2, 3)
    assert 'secret' not in repr(result)


def test_size_rejection_reduces_once_and_shares_budget():
    calls = []
    def send(imgs, ctx):
        calls.append(tuple(p.number for p in imgs))
        if len(calls) == 1:
            raise md.ImageSizeRejected()
        if len(calls) < 4:
            raise TimeoutError()
        return answer([item()])
    result = call(send, n=10)
    assert calls == [tuple(range(1, 11)), tuple(range(1, 8)), tuple(range(1, 8)), tuple(range(1, 8))]
    assert result.pages == tuple(range(1, 8)) and result.unparsed_pages == (8, 9, 10)
    assert not result.complete


def test_size_rejection_known_limit_and_repeated_size_failure():
    calls = []
    def send(imgs, ctx):
        calls.append(len(imgs))
        raise md.ImageSizeRejected(3)
    result = call(send, n=10)
    assert calls == [10, 3] and result.error == 'size_rejected'
    assert not result.items


def test_single_page_size_failure_cannot_reduce():
    calls = []
    def send(imgs, ctx):
        calls.append(1)
        raise md.ImageSizeRejected()
    assert call(send, n=1).error == 'size_rejected'
    assert len(calls) == 1


def test_invalid_items_preserved_individually_after_retries():
    calls = []
    def send(imgs, ctx):
        calls.append(1)
        return answer([item('5'), {'complete': True, 'data': {}}, item('6')])
    result = call(send)
    assert len(calls) == 3
    assert [x.data.lot_number for x in result.items] == ['5', '6']
    assert not result.complete and result.error == 'invalid_item'
    assert result.selection == 'closure_fallback_uncertain'


def test_recover_only_unambiguous_top_level_prefix():
    first = json.dumps(item('5'))
    text = '{"descriptions": [' + first + ', {"complete": true, "data": '
    attempt = md.read_response(text, [2, 3])
    assert [i.data.lot_number for i in attempt.items] == ['5']
    assert attempt.issue == 'invalid_json'
    assert not md.read_response('{"other":[], "descriptions": [' + first + ', ', [1]).items
    assert not md.read_response('{"descriptions": [' + first, [1]).items
    # Embedded braces inside strings cannot be mistaken for standalone items.
    assert not md.read_response('{"descriptions": ["' + first + '", ', [1]).items


def test_partial_answer_with_incomplete_item_is_usable_but_incomplete():
    result = call(lambda *a: answer([item(complete=False)], complete=False))
    assert len(result.items) == 1 and not result.items[0].complete and not result.complete
    assert len(result.attempts) == 1


def test_empty_incomplete_answer_is_not_a_no_descriptions_result():
    result = call(lambda *a: answer([], complete=False))
    assert len(result.attempts) == 3 and not result.items
    assert result.error == 'no_usable_result'


def test_empty_complete_answer_is_valid_but_not_a_geometry():
    result = call(lambda *a: answer([]))
    assert result.complete and not result.items and result.error is None


def test_choose_most_items_without_merging_attempts():
    responses = iter([answer([item('A'), {}]), answer([item('B'), item('C'), {}]),
                      answer([item('D'), {}])])
    result = call(lambda *a: next(responses))
    assert [i.data.lot_number for i in result.items] == ['B', 'C']
    assert result.selected_attempt == 1 and result.selection == 'most_items'


def test_tie_comparison_and_geometric_fallback():
    values = [answer([item('bad', delta=2), {}]), answer([item('best', delta=.01), {}]),
              answer([item('mid', delta=.5), {}])]
    seen = []
    def choose(imgs, attempts):
        seen.append(([p.number for p in imgs], [a.items[0].data.lot_number for a in attempts]))
        return 2
    result = call(lambda *a: values.pop(0), choose=choose)
    assert result.items[0].data.lot_number == 'mid' and result.selection == 'comparison'
    assert seen == [([1, 2], ['bad', 'best', 'mid'])]
    values = [answer([item('bad', delta=2), {}]), answer([item('best', delta=.01), {}]),
              answer([item('mid', delta=.5), {}])]
    def failed(*a):
        raise TimeoutError()
    result = call(lambda *a: values.pop(0), choose=failed)
    assert result.items[0].data.lot_number == 'best' and result.selection == 'closure_fallback'


def test_geometric_tie_prefers_measurable_then_first():
    values = [answer([item('partial', complete=False), {}], False),
              answer([item('complete', delta=3), {}]),
              answer([item('complete2', delta=3), {}])]
    result = call(lambda *a: values.pop(0))
    assert result.items[0].data.lot_number == 'complete' and result.selected_attempt == 1
    assert result.selection == 'closure_fallback_uncertain'


def test_damaged_item_preserves_only_continuous_valid_prefix_of_sides():
    damaged = item('5')
    damaged['data']['segments'][2]['distance_ft'] = 'unreadable'
    calls = []
    def send(*args):
        calls.append(1)
        return answer([damaged, item('6')])
    result = call(send)
    assert len(calls) == 3
    assert [i.data.lot_number for i in result.items] == ['5', '6']
    assert len(result.items[0].data.segments) == 2
    assert not result.items[0].complete and not result.complete


def test_no_side_before_damage_means_no_contour_or_number():
    damaged = item('5')
    damaged['data']['segments'][0]['distance_ft'] = 'unreadable'
    result = call(lambda *args: answer([damaged, item('6')]))
    assert [i.data.lot_number for i in result.items] == ['6']


def test_empty_side_is_not_silently_dropped_and_later_sides_not_joined():
    broken = item('5')
    broken['data']['segments'].insert(1, None)
    result = call(lambda *args: answer([broken]))
    assert len(result.items) == 1 and not result.items[0].complete
    assert len(result.items[0].data.segments) == 1
    assert result.error == 'invalid_item'


def test_explicit_partial_description_may_contain_only_one_side():
    incomplete = item('5', complete=False)
    incomplete['data']['segments'] = incomplete['data']['segments'][:1]
    result = call(lambda *args: answer([incomplete], complete=False))
    assert len(result.items) == 1 and len(result.items[0].data.segments) == 1
    assert not result.complete and result.error is None


def test_selector_gets_longest_successfully_returned_page_set():
    calls = []
    truncated = '{"descriptions": [' + json.dumps(item('A')) + ', '
    def send(imgs, ctx):
        calls.append([p.number for p in imgs])
        if len(calls) == 1:
            return truncated
        if len(calls) == 2:
            raise md.ImageSizeRejected(1)
        return '{"descriptions": [' + json.dumps(item('B')) + ', '
    seen = []
    def selector(imgs, attempts):
        seen.append(([p.number for p in imgs], [a.pages for a in attempts]))
        return 1
    result = call(send, choose=selector)
    assert seen == [([1, 2], [(1, 2), (1,), (1,)])]
    assert result.pages == (1,) and result.unparsed_pages == (2,)
    assert result.items[0].data.lot_number == 'B'
    assert calls == [[1, 2], [1, 2], [1], [1]]


def test_short_complete_item_keeps_known_sides_as_incomplete_after_retries():
    short = item('5')
    short['data']['segments'] = short['data']['segments'][:2]
    result = call(lambda *a: answer([short]))
    assert len(result.items) == 1 and len(result.items[0].data.segments) == 2
    assert not result.items[0].complete and not result.complete


def test_nonfinite_side_never_produces_nonfinite_geometry():
    value = item('5')
    value['data']['segments'][1]['distance_ft'] = float('inf')
    result = call(lambda *a: answer([value]))
    assert len(result.items) == 1 and not result.items[0].complete
    assert len(result.items[0].data.segments) == 1
    assert all(math.isfinite(x) for x in result.items[0].data.segments[0].vector)


def test_legacy_inferred_tie_is_not_passed_off_as_explicit_model_output():
    value = item('5')
    value['data']['distance_to_corner_ft'] = 55.42
    value['data']['cross_street'] = 'Cross Street'
    result = call(lambda *a: answer([value]))
    assert result.items[0].data.distance_to_corner_ft == pytest.approx(55.42)
    assert result.items[0].data.corner_to_pob_bearing is None


def test_explicit_tie_from_model_is_preserved():
    value = item('5')
    value['data']['distance_to_corner_ft'] = 55.42
    value['data']['cross_street'] = 'Cross Street'
    value['data']['corner_to_pob_bearing'] = dict(ns='N', degrees=90, minutes=0, seconds=0,
                                                  ew='E', distance_ft=55.42)
    result = call(lambda *a: answer([value]))
    assert result.items[0].data.corner_to_pob_bearing is not None
    assert result.items[0].data.corner_to_pob_bearing.distance_ft == pytest.approx(55.42)


def test_nominal_or_closure_solved_bearing_does_not_fabricate_measurable_zero():
    unknown = item('unknown')
    unknown['data']['segments'][0]['has_bearing'] = False
    solved = item('solved')
    solved['data']['segments'][0]['bearing_solved'] = True
    actual = item('actual', delta=3)
    values = [answer([unknown, {}]), answer([solved, {}]), answer([actual, {}])]
    result = call(lambda *a: values.pop(0))
    assert result.items[0].data.lot_number == 'actual'
    assert result.selection == 'closure_fallback'


def test_all_unknown_closures_choose_first_and_record_uncertainty():
    def unknown(lot):
        data = item(lot)
        data['data']['segments'][0]['has_bearing'] = False
        return answer([data, {}])
    values = [unknown('first'), unknown('second'), unknown('third')]
    result = call(lambda *a: values.pop(0))
    assert result.items[0].data.lot_number == 'first'
    assert result.selection == 'closure_fallback_uncertain'


def test_missing_street_name_does_not_discard_a_valid_partial_traverse():
    value = item('5', complete=False)
    value['data'].pop('main_street')
    value['data']['segments'] = value['data']['segments'][:2]
    result = call(lambda *args: answer([value], complete=False))
    assert len(result.items) == 1 and len(result.items[0].data.segments) == 2
    assert result.items[0].data.main_street == '' and not result.complete


@pytest.mark.parametrize('choice,status', [
    (lambda *a: 1, 'selected'),
    (lambda *a: None, 'invalid_selection'),
    (lambda *a: (_ for _ in ()).throw(ValueError('secret')), 'invalid_selection'),
    (lambda *a: (_ for _ in ()).throw(md.ImageSizeRejected()), 'size_rejected'),
    (lambda *a: (_ for _ in ()).throw(TimeoutError('secret')), 'request_failed'),
    (None, 'unavailable'),
])
def test_comparison_diagnostics_are_sanitized_and_describe_attempts(choice, status):
    values = [answer([item('a'), {}]), answer([item('b'), {}]), answer([item('c'), {}])]
    result = call(lambda *a: values.pop(0), choose=choice)
    assert result.comparison.status == status
    assert result.comparison.attempt_indices == (0, 1, 2)
    assert result.comparison.pages == (() if choice is None else (1, 2))
    assert 'secret' not in repr(result.comparison)


def test_failure_diagnostics_include_safe_status_and_elapsed_without_provider_message():
    class ProviderError(Exception):
        status_code = 429
    messages = []
    def send(*a):
        raise ProviderError('SECRET TOKEN AND DOCUMENT')
    result = call(send, progress=messages.append)
    assert len(result.attempts) == 3
    assert all(a.issue == 'request_failed' and a.failure_kind == 'http_429' and
               isinstance(a.elapsed_seconds, float) and a.elapsed_seconds >= 0 for a in result.attempts)
    assert 'HTTP 429' in ' '.join(messages)
    assert 'SECRET' not in repr(result) + ' '.join(messages)


def test_size_rejection_does_not_invent_http_status():
    result = call(lambda *a: (_ for _ in ()).throw(md.ImageSizeRejected()), n=2)
    assert all(a.failure_kind == 'size_rejected' for a in result.attempts)


@pytest.mark.parametrize('wrapper', [
    lambda s: '```json\n' + s + '\n```',
    lambda s: '<think>planning {"ignore": true}</think>\n```json\n' + s + '\n```\nDone.',
    lambda s: 'Unclosed thoughts</think>\nHere is the JSON:\n' + s + '\nThanks!',
])
def test_read_response_accepts_fenced_think_and_prose_wrapped_json(wrapper):
    payload = answer([item('5'), item('6')])
    attempt = md.read_response(wrapper(payload), [1, 2])
    assert attempt.valid_response and attempt.complete
    assert [i.data.lot_number for i in attempt.items] == ['5', '6']


def test_read_response_recovers_truncated_prefix_inside_unclosed_fence_or_preamble():
    first = json.dumps(item('5'))
    truncated = 'Here is the JSON:\n```json\n{"descriptions": [' + first + ', {"complete": true, "data": '
    attempt = md.read_response(truncated, [2, 3])
    assert [i.data.lot_number for i in attempt.items] == ['5']
    assert attempt.issue == 'invalid_json'
    bad = 'Here:\n```json\n{"other":[], "descriptions": [' + first + ', '
    assert not md.read_response(bad, [1]).items


@pytest.mark.parametrize('status', [401, 403])
def test_parse_pages_stops_retrying_on_auth_error(status):
    class AuthError(Exception):
        status_code = status

    calls = []
    def send(*a):
        calls.append(1)
        raise AuthError('SECRET KEY')

    result = call(send)
    assert len(calls) == 1
    assert len(result.attempts) == 1
    assert result.attempts[0].failure_kind == f'http_{status}'


def test_read_response_normalizes_direct_description_extra_notes_and_bare_items():
    direct = item('7')['data']
    att_direct = md.read_response(json.dumps(direct), [1])
    assert att_direct.valid_response and att_direct.complete
    assert [i.data.lot_number for i in att_direct.items] == ['7']

    with_notes = json.dumps({'descriptions': [item('8')], 'complete': True, 'note': 'Schedule A', 'reason': 'ok'})
    att_notes = md.read_response(with_notes, [2])
    assert att_notes.valid_response and att_notes.complete
    assert [i.data.lot_number for i in att_notes.items] == ['8']

    bare_in_list = json.dumps({'descriptions': [{**item('9')['data'], 'note': 'extra'}]})
    att_bare = md.read_response(bare_in_list, [3])
    assert att_bare.valid_response and att_bare.complete
    assert [i.data.lot_number for i in att_bare.items] == ['9']

    raw_list = json.dumps([item('10')])
    att_list = md.read_response(raw_list, [4])
    assert att_list.valid_response and [i.data.lot_number for i in att_list.items] == ['10']

    empty_with_reason = json.dumps({'descriptions': [], 'complete': False, 'reason': 'No description on page'})
    att_empty = md.read_response(empty_with_reason, [1])
    assert not att_empty.valid_response and att_empty.issue == 'no_usable_result'

    empty_confirmed = json.dumps({'descriptions': [], 'complete': True, 'note': 'short form only'})
    att_confirmed = md.read_response(empty_confirmed, [1])
    assert att_confirmed.valid_response and att_confirmed.complete and not att_confirmed.items


def test_read_response_invalid_envelope_records_safe_keys_only():
    att = md.read_response(json.dumps({'foo': 'SECRET_TEXT', 'bar_baz': 123}), [1])
    assert not att.valid_response and att.issue == 'invalid_envelope'
    assert att.issue_detail == 'тип dict, ключи: foo, bar_baz'
    assert 'SECRET_TEXT' not in att.issue_detail


def test_degenerate_line_or_bowtie_retries_and_loses_to_valid_contour():
    # Regression for 383 Ridgewood LOT 98: if Vision drops 80° to 0° and collapses a
    # parcel into a vertical line (area=0.0, closure=0.04 ft), read_response must flag
    # degenerate_geometry so parse_pages retries and _closure_score prefers the real lot.
    def seg(ns, d, m, s, ew, dist):
        return dict(ns=ns, degrees=d, minutes=m, seconds=s, ew=ew, distance_ft=dist)

    collapsed_line = {
        'complete': True,
        'data': {
            'lot_number': '98',
            'main_street': 'Cortelyou Avenue',
            'segments': [
                seg('S', 0, 0, 0, 'W', 113.05),
                seg('N', 0, 0, 0, 'W', 35.00),
                seg('N', 0, 0, 0, 'E', 113.09),
                seg('S', 0, 0, 0, 'E', 35.00),
            ],
        },
    }
    bowtie_lot = {
        'complete': True,
        'data': {
            'lot_number': '98',
            'main_street': 'Cortelyou Avenue',
            'segments': [
                seg('N', 90, 0, 0, 'E', 100.0),
                seg('N', 68, 11, 55, 'W', 107.7033),
                seg('N', 90, 0, 0, 'E', 80.0),
                seg('S', 63, 26, 6, 'W', 89.4427),
            ],
        },
    }
    valid_lot98 = {
        'complete': True,
        'data': {
            'lot_number': '98',
            'main_street': 'Cortelyou Avenue',
            'distance_to_corner_ft': 317.74,
            'pob_direction': 'northerly',
            'corner_to_pob_bearing': None,
            'segments': [
                seg('S', 80, 23, 13, 'W', 113.05),
                seg('N', 9, 36, 31, 'W', 35.00),
                seg('N', 80, 23, 13, 'E', 113.09),
                seg('S', 9, 36, 47, 'E', 35.00),
            ],
        },
    }
    bad_attempt = md.read_response(answer([collapsed_line]), [1])
    assert not bad_attempt.valid_response and bad_attempt.issue == 'degenerate_geometry'
    assert len(bad_attempt.items) == 1

    bowtie_attempt = md.read_response(answer([bowtie_lot]), [1])
    assert not bowtie_attempt.valid_response and bowtie_attempt.issue == 'degenerate_geometry'

    responses = iter([answer([collapsed_line]), answer([valid_lot98])])
    calls = []
    def send(imgs, ctx):
        calls.append(1)
        return next(responses)

    res = call(send, n=1)
    assert len(calls) == 2
    assert res.items[0].data.segments[0].degrees == 80
    assert res.items[0].data.pob_direction == 'northerly'
    assert res.items[0].data.corner_to_pob_bearing is None
    assert md._closure_score(md.read_response(answer([valid_lot98]), [1])) > md._closure_score(bad_attempt)

