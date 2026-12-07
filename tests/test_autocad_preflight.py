"""Tests for upfront AutoCAD availability checks before Auto-Stream and other AutoCAD workflows."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

import acad_builder
import test_gui_smoke as smoke

gui = smoke.gui


class _FakeComUnavailable(Exception):
    def __init__(self) -> None:
        super().__init__(-2147221021, "Операция недоступна", None, None)
        self.hresult = -2147221021


class _FakeComBusy(Exception):
    def __init__(self) -> None:
        super().__init__(-2147418111, "Вызов был отклонён.", None, None)
        self.hresult = -2147418111


def _stub_pythoncom(monkeypatch):
    pythoncom = types.SimpleNamespace(
        CoInitialize=lambda: None,
        CoUninitialize=lambda: None,
        PumpWaitingMessages=lambda: None,
    )
    monkeypatch.setitem(sys.modules, "pythoncom", pythoncom)


def _install_win32_autocad(monkeypatch, gui_mod, get_active_object):
    """Enable the real preflight check in GUI and stub win32com.client.GetActiveObject."""
    _stub_pythoncom(monkeypatch)
    monkeypatch.setattr(acad_builder.sys, "platform", "win32")
    monkeypatch.setattr(gui_mod.sys, "platform", "win32")
    monkeypatch.setattr(gui_mod, "check_autocad_available", gui_mod._real_check_autocad_available)
    client = types.SimpleNamespace(GetActiveObject=get_active_object)
    win32com = types.SimpleNamespace(client=client)
    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", client)


# ---------------------------------------------------------------------------
# Unit tests for acad_builder.check_autocad_available
# ---------------------------------------------------------------------------


def test_check_autocad_available_rejects_non_windows(monkeypatch):
    monkeypatch.setattr(acad_builder.sys, "platform", "linux")
    with pytest.raises(acad_builder.AcadConnectionError, match="только в Windows"):
        acad_builder.check_autocad_available(require_drawing=False)


def test_check_autocad_available_balances_com_init_on_success_and_failure(monkeypatch):
    monkeypatch.setattr(acad_builder.sys, "platform", "win32")
    events: list[str] = []
    monkeypatch.setattr(acad_builder, "_co_initialize", lambda: events.append("init") or True)
    monkeypatch.setattr(acad_builder, "_co_uninitialize", lambda: events.append("uninit"))

    # Closed AutoCAD -> raises AcadConnectionError and uninitializes COM.
    client_closed = types.SimpleNamespace(
        GetActiveObject=lambda _progid: (_ for _ in ()).throw(_FakeComUnavailable()),
    )
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=client_closed))
    monkeypatch.setitem(sys.modules, "win32com.client", client_closed)
    with pytest.raises(acad_builder.AcadConnectionError, match="-2147221021"):
        acad_builder.check_autocad_available(require_drawing=False)
    assert events == ["init", "uninit"]

    # Open AutoCAD on Start screen (ActiveDocument is None):
    # - require_drawing=False succeeds;
    # - require_drawing=True fails immediately without sleeping, and uninitializes COM.
    events.clear()
    start_screen_app = types.SimpleNamespace(ActiveDocument=None)
    client_start = types.SimpleNamespace(GetActiveObject=lambda _progid: start_screen_app)
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=client_start))
    monkeypatch.setitem(sys.modules, "win32com.client", client_start)

    acad_builder.check_autocad_available(require_drawing=False)
    assert events == ["init", "uninit"]

    events.clear()
    with pytest.raises(acad_builder.AcadConnectionError, match="активный документ недоступен"):
        acad_builder.check_autocad_available(require_drawing=True, active_document_wait=5.0)
    assert events == ["init", "uninit"]


def test_check_autocad_available_treats_busy_com_as_running_for_app_only(monkeypatch):
    _stub_pythoncom(monkeypatch)
    monkeypatch.setattr(acad_builder.sys, "platform", "win32")
    client_busy = types.SimpleNamespace(
        GetActiveObject=lambda _progid: (_ for _ in ()).throw(_FakeComBusy()),
    )
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=client_busy))
    monkeypatch.setitem(sys.modules, "win32com.client", client_busy)

    # require_drawing=False: AutoCAD IS running (just busy in a dialog/command).
    acad_builder.check_autocad_available(require_drawing=False)

    # require_drawing=True: cannot access active document while modal dialog stays open.
    class _BusyDocApp:
        @property
        def ActiveDocument(self):
            raise _FakeComBusy()

    client_doc_busy = types.SimpleNamespace(GetActiveObject=lambda _progid: _BusyDocApp())
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=client_doc_busy))
    monkeypatch.setitem(sys.modules, "win32com.client", client_doc_busy)
    with pytest.raises(acad_builder.AcadConnectionError, match="занят диалоговым окном"):
        acad_builder.check_autocad_available(
            require_drawing=True, active_document_wait=0.0, sleep=lambda _s: None,
        )


# ---------------------------------------------------------------------------
# GUI workflow tests: skipping downstream steps when AutoCAD is closed
# ---------------------------------------------------------------------------


def test_step0_auto_skips_all_downstream_steps_when_autocad_closed(gui, monkeypatch):
    _install_win32_autocad(
        monkeypatch, gui,
        lambda _progid: (_ for _ in ()).throw(_FakeComUnavailable()),
    )
    app = gui.SurveyApp()
    app.step0_address_var.set("336 LEFFERTS AVENUE, BROOKLYN")

    portal_calls: list[str] = []
    intake_calls: list[str] = []
    monkeypatch.setattr(app, "_start_step0_portal_lookup", lambda: portal_calls.append("portal"))
    monkeypatch.setattr(app, "_start_step0_intake", lambda **_kw: intake_calls.append("intake"))

    app._start_step0_auto()

    assert portal_calls == []
    assert intake_calls == []
    assert app._step0_auto_stage is None
    assert app._step0_portal_running is False
    assert app._step0_running is False
    assert "AutoCAD недоступен или не отвечает" in app._step0_auto_last_error
    assert "Автопоток пропущен" in app.status_var.get()
    step0_log_text = "\n".join(line for _lvl, line in app._step0_lines)
    assert "дальнейшие шаги пропущены" in step0_log_text


def test_step0_auto_allows_autocad_on_start_screen_without_open_dwg(gui, monkeypatch):
    start_screen_app = types.SimpleNamespace(ActiveDocument=None)
    _install_win32_autocad(monkeypatch, gui, lambda _progid: start_screen_app)
    app = gui.SurveyApp()
    app.step0_address_var.set("336 LEFFERTS AVENUE, BROOKLYN")

    portal_calls: list[str] = []

    def _fake_portal():
        portal_calls.append("portal")
        app._step0_portal_running = True

    monkeypatch.setattr(app, "_start_step0_portal_lookup", _fake_portal)

    app._start_step0_auto()

    assert portal_calls == ["portal"]
    assert app._step0_auto_stage == "portal"


def test_step0_auto_stops_mid_stream_if_autocad_closed_during_portal_lookup(gui, monkeypatch):
    state = {"running": True}

    def _get_app(_progid):
        if not state["running"]:
            raise _FakeComUnavailable()
        return types.SimpleNamespace(ActiveDocument=None)

    _install_win32_autocad(monkeypatch, gui, _get_app)
    app = gui.SurveyApp()
    app.step0_address_var.set("74 ALVINE AVENUE")

    def _fake_portal():
        app._step0_lookup_address = "74 ALVINE AVENUE"
        app._step0_portal_running = True

    intake_calls: list[str] = []
    monkeypatch.setattr(app, "_start_step0_portal_lookup", _fake_portal)
    monkeypatch.setattr(app, "_start_step0_intake", lambda **_kw: intake_calls.append("intake"))

    app._start_step0_auto()
    assert app._step0_auto_stage == "portal"

    # User closes AutoCAD while NYC Portal lookup is running.
    state["running"] = False
    lookup = gui.nyc_portal.ParcelLookup(
        block="6323", lot="32", borough="Staten Island",
        left_neighbour="30", right_neighbour=None,
        confidence="high", notes="", map_image=Path("map.png"), usage=None,
    )
    app._finish_step0_portal_lookup("ok", lookup)

    assert intake_calls == []
    assert app._step0_auto_stage is None
    assert "AutoCAD недоступен или не отвечает" in app._step0_auto_last_error


def test_job_queue_skips_start_and_mid_queue_tasks_when_autocad_closed(gui, monkeypatch, tmp_path):
    state = {"running": False}

    def _get_app(_progid):
        if not state["running"]:
            raise _FakeComUnavailable()
        return types.SimpleNamespace(ActiveDocument=None)

    _install_win32_autocad(monkeypatch, gui, _get_app)
    app = gui.SurveyApp()
    f1 = tmp_path / "1001#10 FIRST ST"
    f2 = tmp_path / "1002#20 SECOND ST"
    f3 = tmp_path / "1003#30 THIRD ST"
    for folder in (f1, f2, f3):
        folder.mkdir()
    app._data_add_folders([f1, f2, f3])

    auto_runs: list[str] = []
    monkeypatch.setattr(
        app, "_start_step0_auto",
        lambda: auto_runs.append(app.step0_address_var.get()),
    )

    # 1) AutoCAD closed before clicking "Запустить очередь" -> queue does not start at all.
    app._start_job_queue()
    assert auto_runs == []
    assert app._job_runner_active is False
    assert "Очередь пропущена" in app.data_status_var.get()
    assert not (f1 / "data").exists()

    # 2) AutoCAD open for task #1, then closed before task #2 -> task #2 & #3 skipped immediately.
    state["running"] = True

    def _run_first_then_close_acad():
        auto_runs.append(app.step0_address_var.get())
        app._step0_auto_stage = "portal"
        state["running"] = False

    monkeypatch.setattr(app, "_start_step0_auto", _run_first_then_close_acad)
    app._start_job_queue()
    assert auto_runs == ["10 FIRST ST"]
    app._step0_auto_stage = None
    app._job_succeed_task("DWG: lot_1.dwg")
    # Trigger advancing to task #2 while AutoCAD is now closed:
    app._job_advance()

    statuses = {task["path"].name: task["status"] for task in app._job_tasks}
    assert statuses["1001#10 FIRST ST"] == "готово"
    assert statuses["1002#20 SECOND ST"] == "пропущено"
    assert statuses["1003#30 THIRD ST"] == "пропущено"
    assert auto_runs == ["10 FIRST ST"]
    assert app._job_runner_active is False


def test_neighbor_batch_draw_requires_open_dwg_before_llm_but_parse_only_works_offline(
    gui, monkeypatch, tmp_path,
):
    # AutoCAD on Start screen (no open DWG) -> draw=True skipped BEFORE worker/LLM;
    # draw=False (offline parse without AutoCAD) still runs!
    start_screen_app = types.SimpleNamespace(ActiveDocument=None)
    _install_win32_autocad(monkeypatch, gui, lambda _progid: start_screen_app)

    app = gui.SurveyApp()
    neighbor_file = tmp_path / "neighbor.txt"
    neighbor_file.write_text("BEGINNING...", encoding="utf-8")

    started_workers: list[str] = []
    monkeypatch.setattr(
        app, "_start_background",
        lambda target, **_kw: started_workers.append(target.__name__),
    )

    app._start_neighbor_batch([neighbor_file], draw=True)
    assert started_workers == []
    assert neighbor_file not in app._pending_neighbor_files
    assert "Пакетная отрисовка пропущена" in app.status_var.get()

    # Pure parse without AutoCAD (draw=False) does NOT require AutoCAD!
    app._start_neighbor_batch([neighbor_file], draw=False)
    assert started_workers == ["_verify_neighbors_only_worker"]


def test_step2_and_step4_skip_immediately_when_autocad_closed(gui, monkeypatch):
    _install_win32_autocad(
        monkeypatch, gui,
        lambda _progid: (_ for _ in ()).throw(_FakeComUnavailable()),
    )
    app = gui.SurveyApp()
    started_workers: list[str] = []
    monkeypatch.setattr(
        app, "_start_background",
        lambda target, **_kw: started_workers.append(target.__name__),
    )

    app._start_feature_labeling("pick")
    assert started_workers == []
    assert app._busy is False
    step2_report = app.step2_report_box.get("1.0", "end")
    assert step2_report.startswith("ШАГ 2 НЕ ВЫПОЛНЕН")
    assert "Перейдите в AutoCAD" not in step2_report
    assert "Дальнейшие шаги пропущены" in step2_report
    assert "Шаг 2 не выполнен" in app.status_var.get()

    app._start_offsets()
    assert started_workers == []
    assert app._busy is False
    step4_report = app.step4_report_box.get("1.0", "end")
    assert step4_report.startswith("ШАГ 4 НЕ ВЫПОЛНЕН")
    assert "Дальнейшие шаги пропущены" in step4_report
    assert "Шаг 4 не выполнен" in app.status_var.get()


def test_direct_worker_parse_and_draw_skips_llm_when_autocad_closed_but_parse_only_proceeds(
    gui, monkeypatch,
):
    _install_win32_autocad(
        monkeypatch, gui,
        lambda _progid: (_ for _ in ()).throw(_FakeComUnavailable()),
    )
    app = gui.SurveyApp()
    llm_calls: list[str] = []

    def _boom_parse(*_a, **_kw):
        llm_calls.append("called")
        raise gui.LLMParseError("sentinel")

    monkeypatch.setattr(gui, "parse_legal_description_full", _boom_parse)
    cfg = gui.load_config()

    # parse_only=False -> must abort on AutoCAD preflight BEFORE calling LLM parser!
    app._worker(
        "BEGINNING...", None, [], None, 0, False, False,
        cfg, "hydra", "gemini-2.5-pro", "key", "", True, 16.0,
        parse_only=False,
    )
    assert llm_calls == []

    # parse_only=True -> does NOT require AutoCAD, reaches parser normally!
    app._worker(
        "BEGINNING...", None, [], None, 0, False, False,
        cfg, "hydra", "gemini-2.5-pro", "key", "", True, 16.0,
        parse_only=True,
    )
    assert llm_calls == ["called"]


def test_check_autocad_available_probe_timeout_never_freezes_main_thread(monkeypatch):
    import threading
    import time

    release = threading.Event()

    def _hung_get_active_object(_progid):
        release.wait(timeout=3.0)
        return types.SimpleNamespace(ActiveDocument=None)

    _stub_pythoncom(monkeypatch)
    fake_win32 = types.ModuleType("win32com")
    fake_client = types.ModuleType("win32com.client")
    fake_client.GetActiveObject = _hung_get_active_object
    fake_win32.client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    monkeypatch.setattr(acad_builder.sys, "platform", "win32")

    try:
        t0 = time.monotonic()
        with pytest.raises(acad_builder.AcadConnectionError, match="не удалось подтвердить|Не удалось подтвердить"):
            acad_builder.check_autocad_available(require_drawing=False, probe_timeout=0.1)
        assert time.monotonic() - t0 < 1.0

        t1 = time.monotonic()
        with pytest.raises(acad_builder.AcadConnectionError, match="Предыдущая проверка"):
            acad_builder.check_autocad_available(
                require_drawing=True, active_document_wait=0.05, probe_timeout=0.1,
            )
        assert time.monotonic() - t1 < 1.0
    finally:
        release.set()
        acad_builder._AUTOCAD_PROBE_THREAD.join(timeout=2)




def _use_async_preflight(gui, monkeypatch):
    monkeypatch.setattr(gui.SurveyApp, "_preflight_autocad_async", gui._real_preflight_autocad_async)


def _pump_preflight(app, timeout=2):
    import queue
    import time

    deadline = time.monotonic() + timeout
    while getattr(app, "_acad_preflight_pending", None):
        remaining = deadline - time.monotonic()
        assert remaining > 0, "preflight did not complete"
        try:
            generation, kind, payload = app._events.get(timeout=remaining)
        except queue.Empty:
            pytest.fail("preflight event was not posted")
        if generation == app._generation:
            app._handle_event(kind, payload)


def test_async_preflight_does_not_block_and_cancel_discards_late_success(gui, monkeypatch):
    import threading
    import time

    _use_async_preflight(gui, monkeypatch)
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    def probe(**_kw):
        entered.set()
        release.wait(2)
        completed.set()
    monkeypatch.setattr(gui, "check_autocad_available", probe)
    app = gui.SurveyApp()
    app.step0_address_var.set("74 ALVINE AVENUE")
    calls = []
    monkeypatch.setattr(app, "_start_step0_portal_lookup", lambda: calls.append(threading.current_thread()))
    try:
        start = time.monotonic()
        app._start_step0_auto()
        assert time.monotonic() - start < 0.5
        assert entered.wait(1)
        app._start_step0_auto()  # repeated click cannot start another probe
        assert not calls
        app._stop_step0_intake()
        assert app._acad_preflight_pending is None
        release.set()
        assert completed.wait(1)
        generation, kind, payload = app._events.get(timeout=1)
        assert generation == app._generation
        app._handle_event(kind, payload)
        assert not calls
        assert app._step0_auto_stage is None
    finally:
        release.set()


def test_async_preflight_continues_on_gui_thread_and_rejects_changed_address(gui, monkeypatch):
    import threading

    _use_async_preflight(gui, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    def probe(**_kw):
        assert threading.current_thread() is not threading.main_thread()
        entered.set()
        release.wait(2)
    monkeypatch.setattr(gui, "check_autocad_available", probe)
    app = gui.SurveyApp()
    app.step0_address_var.set("74 ALVINE AVENUE")
    calls = []
    monkeypatch.setattr(app, "_start_step0_portal_lookup", lambda: calls.append(threading.current_thread()))
    app._start_step0_auto()
    assert entered.wait(1)
    app.step0_address_var.set("different address")
    release.set()
    _pump_preflight(app)
    assert not calls
    assert "адрес изменился" in app.status_var.get()

    app.step0_address_var.set("74 ALVINE AVENUE")
    def portal():
        calls.append(threading.current_thread())
        app._step0_portal_running = True
    monkeypatch.setattr(app, "_start_step0_portal_lookup", portal)
    app._start_step0_auto()
    _pump_preflight(app)
    assert calls == [threading.main_thread()]
    assert app._step0_auto_stage == "portal"


def test_async_early_portal_defers_final_result_until_probe(gui, monkeypatch):
    import threading

    _use_async_preflight(gui, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    def probe(**_kw):
        entered.set()
        release.wait(2)
    monkeypatch.setattr(gui, "check_autocad_available", probe)
    app = gui.SurveyApp()
    address = "74 ALVINE AVENUE"
    app.step0_address_var.set(address)
    app._step0_auto_address = address
    app._step0_lookup_address = address
    app._step0_auto_stage = "portal"
    app._step0_portal_running = True
    calls = []
    def intake(**kwargs):
        calls.append(kwargs)
        app._step0_running = True
    monkeypatch.setattr(app, "_start_step0_intake", intake)
    result = gui.nyc_portal.ParcelLookup(
        block="6323", lot="32", borough="Staten Island", left_neighbour="30",
        right_neighbour=None, confidence="high", notes="", map_image=Path("map.png"), usage=None,
    )
    app._handle_step0_portal_identified((address, "Staten Island", "6323", "32", "ocr", "map.png"))
    assert entered.wait(1)
    app._finish_step0_portal_lookup("ok", result)
    assert app._step0_portal_running and not calls
    release.set()
    _pump_preflight(app)
    assert len(calls) == 1 and calls[0]["early"] is True
    assert app._step0_neighbour_lots == [30]
    assert not app._step0_portal_running


def test_reset_discards_pending_preflight(gui, monkeypatch):
    import threading

    _use_async_preflight(gui, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    def probe(**_kw):
        entered.set()
        release.wait(2)
    monkeypatch.setattr(gui, "check_autocad_available", probe)
    app = gui.SurveyApp()
    app.step0_address_var.set("74 ALVINE AVENUE")
    calls = []
    monkeypatch.setattr(app, "_start_step0_portal_lookup", lambda: calls.append(True))
    app._start_step0_auto()
    assert entered.wait(1)
    app._reset_session()
    release.set()
    assert app._acad_preflight_pending is None
    assert not calls


def test_async_queue_stop_during_preflight_never_starts_task(gui, monkeypatch, tmp_path):
    import threading

    _use_async_preflight(gui, monkeypatch)
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    def probe(**_kw):
        entered.set()
        release.wait(2)
        completed.set()
    monkeypatch.setattr(gui, "check_autocad_available", probe)
    app = gui.SurveyApp()
    folder = tmp_path / "1001#10 FIRST ST"
    folder.mkdir()
    app._data_add_folders([folder])
    calls = []
    monkeypatch.setattr(app, "_job_start_task", lambda task: calls.append(task))
    try:
        app._start_job_queue()
        assert entered.wait(1)
        app._stop_job_queue()
        release.set()
        assert completed.wait(1)
        generation, kind, payload = app._events.get(timeout=1)
        if generation == app._generation:
            app._handle_event(kind, payload)
        assert not app._job_runner_active and not calls
        assert not (folder / "data").exists()
    finally:
        release.set()


def test_stop_after_portal_result_while_preflight_pending(gui, monkeypatch):
    import threading

    _use_async_preflight(gui, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    def probe(**_kw):
        entered.set()
        release.wait(2)
    monkeypatch.setattr(gui, "check_autocad_available", probe)
    app = gui.SurveyApp()
    address = "74 ALVINE AVENUE"
    app.step0_address_var.set(address)
    app._step0_auto_address = app._step0_lookup_address = address
    app._step0_auto_stage = "portal"
    app._step0_portal_running = True
    calls = []
    monkeypatch.setattr(app, "_start_step0_intake", lambda **kw: calls.append(kw))
    result = gui.nyc_portal.ParcelLookup(
        block="6323", lot="32", borough="Staten Island", left_neighbour=None,
        right_neighbour=None, confidence="high", notes="", map_image=Path("map.png"), usage=None,
    )
    try:
        app._finish_step0_portal_lookup("ok", result)
        assert entered.wait(1)
        assert not app._step0_portal_running
        app._stop_step0_intake()
        assert app._step0_auto_stage is None
        release.set()
        generation, kind, payload = app._events.get(timeout=1)
        if generation == app._generation:
            app._handle_event(kind, payload)
        assert not calls
    finally:
        release.set()


def test_async_queue_runs_successive_checks_without_losing_task(gui, monkeypatch, tmp_path):
    _use_async_preflight(gui, monkeypatch)
    monkeypatch.setattr(gui, "check_autocad_available", lambda **kw: None)
    app = gui.SurveyApp()
    folder = tmp_path / "1001#10 FIRST ST"
    folder.mkdir()
    app._data_add_folders([folder])
    calls = []
    def portal():
        calls.append(app.step0_address_var.get())
        app._step0_portal_running = True
    monkeypatch.setattr(app, "_start_step0_portal_lookup", portal)
    app._start_job_queue()
    _pump_preflight(app)
    assert calls == ["10 FIRST ST"]
    assert app._job_runner_active
    assert app._job_phase == "autoflow"
    assert app._step0_auto_stage == "portal"


def test_worker_preflight_times_out_and_does_not_accumulate_probes(monkeypatch):
    import threading
    import time

    monkeypatch.setattr(acad_builder.sys, "platform", "win32")
    entered, release = threading.Event(), threading.Event()
    calls = []
    def hung(**_kwargs):
        calls.append(1)
        entered.set()
        release.wait(2)
    monkeypatch.setattr(acad_builder, "_check_autocad_available_inner", hung)
    errors = []
    def check():
        try:
            acad_builder.check_autocad_available(probe_timeout=0.05)
        except acad_builder.AcadConnectionError as exc:
            errors.append(str(exc))
    try:
        worker = threading.Thread(target=check)
        worker.start()
        assert entered.wait(1)
        worker.join(1)
        assert not worker.is_alive() and "Не удалось подтвердить" in errors[0]
        for _ in range(10):
            check()
        assert len(calls) == 1
        assert all("Предыдущая проверка" in error for error in errors[1:])
    finally:
        release.set()
        acad_builder._AUTOCAD_PROBE_THREAD.join(timeout=1)
    check()
    assert len(calls) == 2
