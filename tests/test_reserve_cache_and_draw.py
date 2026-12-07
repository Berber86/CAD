"""Regression coverage for fallback provenance across cache and drawing."""
import json

import acad_builder as ab
import multiple_description_runtime as runtime
from test_legal_page_search import make_pdf
from test_multiple_description_parse import answer
from test_multiple_description_runtime import config, described, searcher


def test_actual_reserve_model_survives_pipeline_and_offline_restore(tmp_path, monkeypatch):
    path = tmp_path / 'OUR 8.pdf'
    make_pdf(path, 2)
    primary = runtime.ResolvedTarget('hydra', 'primary', 'https://example.test', 'key')
    backup = runtime.ResolvedTarget('routerai', 'backup', 'https://example.test', 'key')
    monkeypatch.setattr(runtime.transport, 'make_sender',
                        lambda *a, **kw: lambda *_: answer([described('8', 55)]))
    send = runtime._reserve_callbacks(primary, config(), lambda *_: 'invalid', backup, object())
    batch = runtime.run_batch([runtime.FileJob(path, True)], config(), target=primary,
                              search_api_key='test', send=send, choose=None, search_send=searcher)
    assert batch.scene.plans[0].plan.description._extraction_sources == (('routerai', 'backup'),)
    stored = json.loads(path.with_name(path.name + '.multi-parse.json').read_text())
    assert stored['runs'][-1]['item_sources'] == [[['routerai', 'backup']]]
    restored = runtime.restore_cached_batch(runtime.FileJob(path, True), config())
    desc = restored.scene.plans[0].plan.description
    assert desc._extraction_sources == (('routerai', 'backup'),)
    label = ab.with_extraction_labels([restored.scene.plans[0].plan])[0].items[-1]
    assert 'routerai / backup' in label.text and 'hydra / primary' not in label.text
