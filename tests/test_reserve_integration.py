"""No paid requests: fallback, actual provenance and drawing-label integration."""
import copy
import threading

import acad_builder as ab
import llm_parser as lp
import multiple_description_parse as md
import multiple_description_runtime as runtime
from test_multiple_description_parse import answer, item
from test_multiple_description_runtime import config


def test_auto_races_only_valid_results_and_tags_actual_reserve(monkeypatch):
    target = runtime.ResolvedTarget('hydra', 'primary', 'https://example.test', 'key')
    backup = runtime.ResolvedTarget('routerai', 'backup', 'https://example.test', 'key')
    calls = []
    def primary(*args):
        calls.append('primary')
        return '{bad json'
    def reserve(*args):
        calls.append('backup')
        return answer([item('8')])
    monkeypatch.setattr(runtime.transport, 'make_sender', lambda *a, **kw: reserve)
    send = runtime._reserve_callbacks(target, config(), primary, backup, object())
    pages = [md.PageImage(1, 'data:image/png;base64,AA==')]
    result = md.parse_pages({'multiple_description_search': {'enabled': True}}, pages,
                            image_limit=1, filename_lot=None, portal_lot=None,
                            search_complete=True, send=send)
    assert result.items[0].data._extraction_sources == (('routerai', 'backup'),)
    assert result.attempts[0].provider == 'routerai'
    assert calls.count('primary') == 2 and calls.count('backup') == 1


def test_step1_each_pass_replaces_only_failed_model(monkeypatch):
    cfg = config()
    cfg['api']['reserves'] = {'step1': {'enabled': True, 'provider': 'routerai', 'model': 'backup'}}
    desc = md.read_response(answer([item('8')]), [1]).items[0].data
    lock = threading.Lock()
    calls = []
    def extract(text, cfg, *, provider, model, **kwargs):
        with lock:
            calls.append((provider, model))
        if model == 'broken':
            raise ValueError('bad response')
        usage = lp.TokenUsage(provider=provider, provider_label=provider, model=model)
        return desc.model_copy(deep=True), 'json_schema', usage
    monkeypatch.setattr(lp, '_extract_with_llm', extract)
    result = lp.run_multipass_consensus(cfg=cfg, prepared_input=('', ['data:image/png;base64,AA=='], []),
        targets=[lp.PassTarget(1, 'hydra', 'broken', None), lp.PassTarget(2, 'hydra', 'good', None)])
    assert result.agreed
    assert result.pass_outcomes[0].model == 'backup'
    assert result.pass_outcomes[1].model == 'good'
    assert result.selected_outcome.data._extraction_sources == (('routerai', 'backup'), ('hydra', 'good'))
    assert calls.count(('hydra', 'broken')) == 2
    assert calls.count(('hydra', 'good')) == 1


def test_source_lines_are_horizontal_below_scene_and_do_not_mutate_plans():
    desc = md.read_response(answer([item('8')]), [1]).items[0].data
    desc._extraction_sources = (('routerai', 'backup'), ('hydra', 'other'))
    builder = ab.AcadBuilder(lp.load_config())
    first = builder.plan(desc)
    other_desc = desc.model_copy(deep=True)
    other_desc._extraction_sources = ()
    other_desc._extraction_method = 'локальный разбор'
    second = builder.plan(other_desc, is_neighbor=True)
    labelled = ab.with_extraction_labels([first, second])
    assert not any(t.kind == 'extraction-source' for t in first.items)
    labels = [next(t for t in plan.items if t.kind == 'extraction-source') for plan in labelled]
    assert all(t.rotation == 0 for t in labels)
    assert labels[0].point[1] > labels[1].point[1]
    assert 'routerai / backup, hydra / other' in labels[0].text
    assert 'локальный разбор' in labels[1].text
