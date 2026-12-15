"""Транзиентные отказы COM: маскированная занятость AutoCAD не теряет данные.

Живой случай 14.12.2026 (дело 180 27th Street): ленивый маппинг типов pywin32
(dynamic.py ``_LazyAddAttr_``) глотал занятость AutoCAD и выдавал
``AttributeError "<unknown>.AddText"``. Доступ к атрибуту происходил до входа в
``_com_retry``, ошибка считалась постоянной — и все 11 подписей главного
участка не долетели до чистого DWG, хотя линии и соседние планы прошли.
"""

import pytest

import acad_builder
from acad_builder import _com_has_method, _com_method, wait_document_ready
from test_print_draft import fake_autocad  # noqa: F401 - фикстура фейкового AutoCAD


class FlakyMethods:
    """Атрибуты-методы: первые попытки доступа падают как "<unknown>.Имя"."""

    def __init__(self, fail_times: int = 2, name_filter: str | None = None):
        self.attempts: dict[str, int] = {}
        self.fail_times = fail_times
        self.name_filter = name_filter

    def __getattr__(self, name: str):
        if name.startswith("__") or name.startswith("_"):
            raise AttributeError(name)
        self.attempts[name] = self.attempts.get(name, 0) + 1
        if self.name_filter in (None, name) and self.attempts[name] <= self.fail_times:
            raise AttributeError(f"<unknown>.{name}")
        return lambda *args, **kwargs: ("called", name, args)


def test_unknown_dispatch_attribute_error_is_transient():
    assert acad_builder._is_transient_com_error(AttributeError("<unknown>.AddText"))
    assert acad_builder._is_transient_com_error(AttributeError("<unknown>.AddLine"))
    # Обычная ошибка отсутствия атрибута — постоянная, повторять нельзя.
    assert not acad_builder._is_transient_com_error(
        AttributeError("'FakeMS' object has no attribute 'AddText'"))
    assert not acad_builder._is_transient_com_error(ValueError("boom"))
    # pywin32 «Property ... can not be set» — транзиентная, как и раньше.
    assert acad_builder._is_transient_com_error(
        AttributeError("Property 'AddLine.Layer' can not be set."))


def test_com_method_retries_lazy_attribute_access(monkeypatch):
    monkeypatch.setattr(acad_builder.time, "sleep", lambda _s: None)
    obj = FlakyMethods(fail_times=2)
    # Доступ к AddText падает дважды "<unknown>.AddText" — и всё же проходит.
    result = _com_method(obj, "AddText", "текст", [0, 0, 0], 1.0, delay=0)
    assert result == ("called", "AddText", ("текст", [0, 0, 0], 1.0))
    assert obj.attempts["AddText"] == 3


def test_com_method_does_not_retry_permanent_attribute_error(monkeypatch):
    monkeypatch.setattr(acad_builder.time, "sleep", lambda _s: None)
    class Broken:
        pass
    with pytest.raises(AttributeError):
        _com_method(Broken(), "AddText", "x", delay=0)


def test_com_method_retries_busy_call_itself(monkeypatch):
    monkeypatch.setattr(acad_builder.time, "sleep", lambda _s: None)
    calls = []
    def busy(*args):
        calls.append(args)
        if len(calls) < 3:
            # Текст ошибки занятости AutoCAD; pywintypes.com_error на CI нет.
            raise RuntimeError("Call was rejected by callee. (-2147418111)")
        return "ok"
    class MS:
        AddText = staticmethod(busy)
    assert _com_method(MS(), "AddText", "a", delay=0) == "ok"
    assert len(calls) == 3


def test_com_has_method_retries_transient_then_finds_method(monkeypatch):
    monkeypatch.setattr(acad_builder.time, "sleep", lambda _s: None)
    class FlakySpace(FlakyMethods):
        pass
    assert _com_has_method(FlakySpace(fail_times=2), "AddLine") is True
    assert _com_has_method(FlakySpace(fail_times=2), "AddLine") is True


def test_com_has_method_false_for_really_missing_method():
    class Empty:
        pass
    assert _com_has_method(Empty(), "AddLine") is False


class _Count:
    def __init__(self, n=1):
        self.Count = n


class _WarmupDoc:
    def __init__(self, space):
        self.ModelSpace = space
        self.Layers = _Count()
        self.TextStyles = _Count()


def test_wait_document_ready_warms_up_method_resolution(monkeypatch):
    monkeypatch.setattr(acad_builder.time, "sleep", lambda _s: None)
    slept = []
    space = FlakyMethods(fail_times=1, name_filter="AddText")
    wait_document_ready(_WarmupDoc(space), sleep=slept.append)
    # AddText разрешился со второй попытки — прогрев дошёл до конца.
    assert space.attempts.get("AddText", 0) >= 2
    assert slept, "транзиентная ошибка должна была дождаться повтора"


def test_wait_document_ready_passes_when_method_really_missing(monkeypatch):
    monkeypatch.setattr(acad_builder.time, "sleep", lambda _s: None)
    class Space:
        def __getattr__(self, name):
            raise AttributeError(f"'Space' object has no attribute '{name}'")
    # Заглушки без COM-методов не должны блокировать готовность документа.
    wait_document_ready(_WarmupDoc(Space()), sleep=lambda _s: None)


def test_draw_plan_counts_lost_texts_and_warns(fake_autocad):
    from test_print_draft import _plan

    builder, doc = fake_autocad(None)
    plan = _plan("lot72_render_e600.txt")
    assert plan.items, "тест нужен план с подписями"

    def broken(*_args, **_kwargs):
        raise RuntimeError("AutoCAD не принял AddText")

    doc.ModelSpace.AddText = broken
    result = builder.draw_plan(plan)
    assert result.text_expected == len(plan.items)
    assert result.text_count == 0
    assert any("не удалось создать текст" in w for w in result.warnings)
    assert any("часть данных не перенесена в DWG" in w for w in result.warnings)


def test_draw_result_counts_full_draw_as_complete(fake_autocad):
    from test_print_draft import _plan

    builder, doc = fake_autocad(None)
    plan = _plan("lot72_render_e600.txt")
    result = builder.draw_plan(plan)
    assert result.text_expected == len(plan.items) == result.text_count
    assert not any("часть данных не перенесена" in w for w in result.warnings)
