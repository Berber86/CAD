"""Тесты ИИ-доктора браузера (ui_doctor) и его интеграции в автопоток Шага 0."""
from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.error

from PIL import Image
import pytest

import acris
import acris_browser
import acris_viewer
import browser_save
import deed_intake
import llm_parser
import nyc_portal
import ocr_pages
import rcclerk
import ui_doctor
from test_gui_smoke import gui  # noqa: F401


def _browser_win(handle: int = 11, title: str = "NYC Portal - Chrome",
                 exe: str = "chrome.exe") -> browser_save.BrowserWindow:
    return browser_save.BrowserWindow(
        handle=handle,
        title=title,
        executable=exe,
        image_path=f"C:/Chrome/{exe}",
    )


def _write_png(path: Path, size: tuple[int, int] = (1200, 800)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "white").save(path, format="PNG")
    return path


def _make_doctor_env(tmp_path: Path, *, active: int = 11, title: str = "Document - Chrome"):
    win = _browser_win(active, title=title)
    clicked: list[tuple[int, int, int]] = []
    double_clicked: list[tuple[int, int, int]] = []
    typed: list[str] = []
    keys: list[str] = []
    slept: list[float] = []
    shots: list[Path] = []
    state = {"active": active, "focus_ok": True, "windows": [win]}

    def grab(hwnd: int, dest: Path) -> Path:
        shots.append(dest)
        return _write_png(dest)

    env = {
        "hwnd": active,
        "windows_fn": lambda: list(state["windows"]),
        "active_handle_fn": lambda: state["active"],
        "bounds_fn": lambda _h: (100, 50, 1100, 850),  # 1000 x 800
        "focus_fn": lambda _h: bool(state["focus_ok"]),
        "grab_fn": grab,
        "click_fn": lambda h, x, y: clicked.append((h, x, y)) or True,
        "double_click_fn": lambda h, x, y: double_clicked.append((h, x, y)) or True,
        "type_fn": lambda text: typed.append(text) or True,
        "key_fn": lambda key: keys.append(key) or True,
        "sleep_fn": lambda sec: slept.append(sec),
    }
    return env, state, clicked, double_clicked, typed, keys, slept, shots


# ---------------------------------------------------------------------------
# 1. Валидация плана и ограничения безопасности
# ---------------------------------------------------------------------------


def test_parse_doctor_response_enforces_4_actions_safety_corner_and_whitelist():
    plan = ui_doctor.parse_doctor_response({
        "status": "act",
        "diagnosis": "Висит баннер cookie",
        "plan_idea": "Автоматически нажимать кнопку Close",
        "actions": [
            {"cmd": "click", "x": 960, "y": 20, "note": "крестик окна (должен быть отброшен!)"},
            {"cmd": "key", "key": "Ctrl+W", "note": "запрещённое закрытие вкладки"},
            {"cmd": "click", "x": 500, "y": 400, "pause": 0.9, "note": "закрыть баннер"},
            {"cmd": "type", "text": "123 Main St", "clear_first": True, "press_enter": True, "pause": 1.0},
            {"cmd": "key", "key": "f5", "pause": 99.0},
            {"cmd": "wait", "pause": 15.0},
            {"cmd": "click", "x": 100, "y": 100, "note": "5-я лишняя команда сверх лимита"},
        ],
    })
    assert plan.status == "act"
    assert len(plan.actions) == 4  # максимум 4 команды; запрещённые не прошли
    assert plan.actions[0].cmd == "click" and (plan.actions[0].x, plan.actions[0].y) == (500, 400)
    assert plan.actions[1].cmd == "type" and plan.actions[1].text == "123 Main St"
    assert plan.actions[2].cmd == "key" and plan.actions[2].key == "F5"
    assert plan.actions[2].pause == ui_doctor.MAX_PAUSE_SEC
    assert plan.actions[3].cmd == "wait" and plan.actions[3].pause == ui_doctor.MAX_WAIT_PAUSE_SEC


def test_parse_doctor_response_give_up_clears_all_actions():
    plan = ui_doctor.parse_doctor_response({
        "status": "give_up",
        "diagnosis": "Проверка Cloudflare",
        "plan_idea": "Не трогать капчу",
        "give_up_reason": "cloudflare_captcha",
        "actions": [{"cmd": "click", "x": 300, "y": 300}],
    })
    assert plan.status == "give_up"
    assert plan.give_up_reason == "cloudflare_captcha"
    assert plan.actions == ()


# ---------------------------------------------------------------------------
# 2. Полный цикл run_ui_doctor (раунды, координаты, модель, логи, страховки)
# ---------------------------------------------------------------------------


def test_run_ui_doctor_uses_hydra_luna_medium_resolves_in_round_1_and_logs(tmp_path):
    env, _state, clicked, _dbl, _typed, keys, _slept, shots = _make_doctor_env(tmp_path)
    seen_calls: list[dict] = []
    verified = {"ok": False}
    usages_reported: list[llm_parser.TokenUsage] = []
    progress_lines: list[str] = []

    def fake_ask(*, image_path, user_text, cfg, api_key, key_secret, on_usage):
        seen_calls.append({"image_path": image_path, "user_text": user_text, "cfg": cfg})
        usage = llm_parser.TokenUsage(120, 45, 165, "hydra", "Hydra", "gpt-6-luna", available=True)
        if on_usage:
            on_usage(usage)
        verified["ok"] = True  # действие помогло
        return ({
            "status": "act",
            "diagnosis": "Открыт баннер поверх кнопки Save",
            "plan_idea": "Нажимать Escape перед кликом по дискете",
            "actions": [
                {"cmd": "click", "x": 500, "y": 250, "pause": 0.4, "note": "закрыть баннер"},
                {"cmd": "key", "key": "Ctrl+S", "pause": 0.5},
            ],
        }, usage)

    res = ui_doctor.run_ui_doctor(
        stage="rcclerk",
        goal="Сохранить PDF документа",
        symptom="За 45 с PDF не появился",
        folder=tmp_path,
        item_id="2640217",
        cfg={"api": {"providers": {"hydra": {"api_key": "hydra-secret-key"}}}},
        verify_fn=lambda: Path("saved.pdf") if verified["ok"] else None,
        ask_fn=fake_ask,
        progress=progress_lines.append,
        on_usage=usages_reported.append,
        **env,
    )

    assert res.resolved is True
    assert res.acted is True
    assert res.rounds_used == 1
    assert res.verify_result == Path("saved.pdf")
    # Координаты (500, 250) в окне (100, 50, 1100, 850) -> (100 + 500, 50 + 200) = (600, 250)
    assert clicked == [(11, 600, 250)]
    assert keys == ["Ctrl+S"]
    # Проверяем проброс gpt-6-luna + reasoning_effort=medium
    req_cfg = seen_calls[0]["cfg"]
    assert req_cfg["api"]["providers"]["hydra"]["reasoning_by_model"]["gpt-6-luna"] == "medium"
    assert len(usages_reported) == 1 and usages_reported[0].model == "gpt-6-luna"
    # Проверяем снимки до/после и UI_DOCTOR_LOG.jsonl
    assert len(shots) == 2
    assert res.log_path is not None and res.log_path.is_file()
    records = [json.loads(line) for line in res.log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["model"] == "hydra:gpt-6-luna(medium)"
    assert records[0]["rounds"][0]["diagnosis"] == "Открыт баннер поверх кнопки Save"
    assert records[0]["rounds"][0]["plan_idea"] == "Нажимать Escape перед кликом по дискете"
    assert records[0]["resolved"] is True
    assert any("идея для автоматизации" in line for line in progress_lines)


def test_run_ui_doctor_stops_at_max_2_rounds_and_passes_round1_history(tmp_path):
    env, _state, clicked, *_ = _make_doctor_env(tmp_path)
    prompts: list[str] = []

    def fake_ask(*, image_path, user_text, cfg, api_key, key_secret, on_usage):
        prompts.append(user_text)
        return ({
            "status": "act",
            "diagnosis": f"Попытка {len(prompts)}",
            "plan_idea": "Добавить повторный поиск",
            "actions": [{"cmd": "click", "x": 200 * len(prompts), "y": 300, "pause": 0.2}],
        }, None)

    res = ui_doctor.run_ui_doctor(
        stage="nyc_portal",
        goal="Найти карточку",
        symptom="Не найдено поле Address",
        folder=tmp_path,
        cfg={"api": {}},
        verify_fn=lambda: False,
        ask_fn=fake_ask,
        max_rounds=5,  # даже если запросили больше, MAX_ROUNDS=2 жёсткий предел
        **env,
    )

    assert res.resolved is False
    assert res.rounds_used == 2
    assert len(prompts) == 2
    assert "Round: 1 of 2" in prompts[0]
    assert "Round: 2 of 2" in prompts[1]
    assert "Previous rounds tried on this same incident:" in prompts[1]
    assert len(clicked) == 2


def test_run_ui_doctor_never_calls_ai_on_cloudflare_title(tmp_path):
    env, _state, clicked, *_ = _make_doctor_env(tmp_path, title="Just a moment... - Chrome")
    asked = []
    res = ui_doctor.run_ui_doctor(
        stage="rcclerk",
        goal="Скачать PDF",
        symptom="Тайм-аут",
        folder=tmp_path,
        cfg={"api": {"providers": {"hydra": {"api_key": "k"}}}},
        ask_fn=lambda **kw: asked.append(kw),
        **env,
    )
    assert asked == []
    assert clicked == []
    assert res.gave_up is True
    assert res.give_up_reason == "cloudflare_captcha"


def test_run_ui_doctor_refuses_action_when_focus_is_on_unrelated_window(tmp_path):
    env, state, clicked, _dbl, typed, keys, *_ = _make_doctor_env(tmp_path)
    state["active"] = 999  # фокус перехвачен другим окном (например, AutoCAD)

    res = ui_doctor.run_ui_doctor(
        stage="acris_viewer",
        goal="Нажать Save",
        symptom="Нет диалога",
        folder=tmp_path,
        cfg={"api": {}},
        verify_fn=lambda: False,
        ask_fn=lambda **kw: ({
            "status": "act",
            "diagnosis": "Нужен клик",
            "plan_idea": "Фокус",
            "actions": [
                {"cmd": "click", "x": 300, "y": 300, "pause": 0.2},
                {"cmd": "type", "text": "abc", "pause": 0.2},
            ],
        }, None),
        max_rounds=1,
        **env,
    )

    assert clicked == []
    assert typed == []
    assert keys == []
    assert res.acted is False
    assert "focus_lost" in str(res.rounds[0].executed_actions)


def test_run_ui_doctor_skips_gracefully_without_hydra_key(tmp_path):
    env, *_ = _make_doctor_env(tmp_path)
    lines: list[str] = []
    res = ui_doctor.run_ui_doctor(
        stage="rcclerk",
        goal="Скачать PDF",
        symptom="Нет PDF",
        folder=tmp_path,
        cfg={"api": {"providers": {"hydra": {"api_key": ""}}}},
        progress=lines.append,
        **env,
    )
    assert res.resolved is False
    assert res.skipped_reason == "missing_hydra_key"
    assert any("нет открытого ключа Hydra" in line for line in lines)


def test_ui_doctor_session_enforces_incident_cap_and_tracks_usage(tmp_path):
    env, *_ = _make_doctor_env(tmp_path)
    seen_usages = []
    session = ui_doctor.UiDoctorSession(
        cfg={"api": {}},
        folder=tmp_path,
        on_usage=seen_usages.append,
        max_incidents=2,
        ask_fn=lambda **kw: (
            {"status": "resolved", "diagnosis": "Готово", "plan_idea": "Ок"},
            llm_parser.TokenUsage(10, 5, 15, "hydra", "Hydra", "gpt-6-luna", available=True),
        ),
    )
    r1 = session(stage="rcclerk", goal="g1", symptom="s1", verify_fn=lambda: True, **env)
    r2 = session(stage="rcclerk", goal="g2", symptom="s2", verify_fn=lambda: True, **env)
    r3 = session(stage="rcclerk", goal="g3", symptom="s3", verify_fn=lambda: True, **env)
    assert r1.resolved is True
    assert r2.resolved is True
    assert r3.resolved is False and r3.skipped_reason == "session_incident_cap"


# ---------------------------------------------------------------------------
# 3. browser_save + rcclerk + deed_intake + nyc_portal + acris интеграции
# ---------------------------------------------------------------------------


def test_auto_save_hook_exposes_window_handle_and_reset_retry(tmp_path, monkeypatch):
    state = {"title": "New Tab - Google Chrome"}
    downloads = tmp_path / "dl"
    downloads.mkdir()
    now = {"t": 100.0}
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "last_save_note", lambda: "")
    monkeypatch.setattr(browser_save, "confirm_open_save_dialog", lambda *a, **kw: "none")
    monkeypatch.setattr(browser_save, "save_pdf_if_possible", lambda *a, **kw: None)

    hook = browser_save.auto_save_hook(
        downloads,
        ready_delay=0.0,
        blind_after=1.0,
        stable_for=0.0,
        windows_fn=lambda: [_browser_win(42, title=state["title"])],
        active_handle_fn=lambda: 42,
        monotonic=lambda: now["t"],
        preferred="chrome",
        dismiss_fn=lambda: 0,
    )
    hook.before_open("123")
    state["title"] = "Document - Google Chrome"
    now["t"] = 102.0
    hook("123")
    now["t"] = 103.5
    hook("123")
    assert hook.window_handle("123") == 42
    assert "Ctrl+S отправлен" in hook.state("123")

    # Повторный вызов до reset_retry не стреляет
    called = []
    monkeypatch.setattr(browser_save, "save_pdf_if_possible", lambda *a, **kw: called.append(a) or None)
    hook("123")
    assert called == []

    # После reset_retry разрешается повторный Ctrl+S во второй волне после ИИ-доктора
    hook.reset_retry("123")
    now["t"] = 106.0
    hook("123")  # фиксирует ready_since на текущем заголовке
    now["t"] = 106.5
    hook("123")  # отправляет повторный Ctrl+S
    assert len(called) == 1


def test_rcclerk_browser_doctor_targets_pinned_handle(tmp_path, monkeypatch):
    w_other = _browser_win(10, title="Почта - Chrome")
    w_pinned = _browser_win(77, title="Richmond Clerk - Chrome")
    captured_handles: list[int] = []

    import nyc_portal as _np

    monkeypatch.setattr(_np, "_save_window_capture", lambda h, p: captured_handles.append(h) or _write_png(p))
    monkeypatch.setattr(_np, "_screen_ocr_region", lambda _p, _r: [])

    lines = rcclerk.browser_doctor(
        "999",
        folder=tmp_path,
        windows_fn=lambda: [w_other, w_pinned],
        target_handle=77,
    )
    assert captured_handles == [77]
    assert any("снимок окна браузера" in line for line in lines)


def test_rcclerk_download_with_fallback_rescued_by_ui_doctor(tmp_path, monkeypatch):
    dl = tmp_path / "dl"
    dl.mkdir()
    dst = tmp_path / "out.pdf"
    doctor_calls = []

    class FakeHook:
        def before_open(self, _eid): pass
        def cleanup(self, _eid): pass
        def state(self, _eid): return "окно ждёт"
        def window_handle(self, _eid): return 55
        def reset_retry(self, _eid): doctor_calls.append("reset")
        def __call__(self, _eid): return None

    def fake_opener(req, **_kw):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    def fake_ui_doctor(*, stage, item_id, hwnd, folder, goal, symptom, verify_fn, **_kw):
        doctor_calls.append((stage, item_id, hwnd))
        pdf = dl / "RCC-12345.pdf"
        pdf.write_bytes(b"%PDF-1.4 rescued")
        found = verify_fn()
        return ui_doctor.DoctorOutcome(resolved=bool(found), acted=True, verify_result=found)

    saved, rung = rcclerk.download_with_fallback(
        "12345",
        dst,
        opener=fake_opener,
        open_browser=lambda _url: None,
        downloads_dir=dl,
        watch_timeout=0.05,
        poll=0.01,
        auto_save=FakeHook(),
        fail_dir=tmp_path,
        ui_doctor=fake_ui_doctor,
    )
    assert rung == "browser"
    assert saved.read_bytes().startswith(b"%PDF-1.4 rescued")
    assert doctor_calls[0] == ("rcclerk", "12345", 55)


def test_rcclerk_second_wave_resets_auto_save_after_doctor_acted(tmp_path):
    dl = tmp_path / "dl"
    dl.mkdir()
    dst = tmp_path / "out2.pdf"
    state = {"reset": False, "wave": 0}

    class FakeHook:
        def before_open(self, _eid): pass
        def cleanup(self, _eid): pass
        def state(self, _eid): return "Ctrl+S отправлен"
        def window_handle(self, _eid): return 56
        def reset_retry(self, _eid): state["reset"] = True
        def __call__(self, _eid):
            state["wave"] += 1
            if state["reset"]:
                saved = dl / "saved_wave2.pdf"
                saved.write_bytes(b"%PDF-1.4 wave2")
                return saved
            return None

    def fake_opener(req, **_kw):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    def fake_ui_doctor(**_kw):
        # Доктор кликнул в браузере (например, переключил вкладку), PDF пойдёт на 2-й волне
        return ui_doctor.DoctorOutcome(resolved=False, acted=True)

    saved, rung = rcclerk.download_with_fallback(
        "98765",
        dst,
        opener=fake_opener,
        open_browser=lambda _url: None,
        downloads_dir=dl,
        watch_timeout=0.05,
        poll=0.01,
        auto_save=FakeHook(),
        fail_dir=tmp_path,
        ui_doctor=fake_ui_doctor,
    )
    assert rung == "browser"
    assert state["reset"] is True
    assert saved.read_bytes().startswith(b"%PDF-1.4 wave2")


def test_rcclerk_waits_for_loading_viewer_grace_before_calling_ui_doctor(tmp_path):
    """Если по истечении watch_timeout просмотрщик ещё догружается (URL vscms_public/viewer),
    rcclerk даёт бесплатную волну догрузки и НЕ тратит вызов платного UI Doctor."""
    dl = tmp_path / "dl"
    dl.mkdir()
    dst = tmp_path / "LOT 45 NEW.pdf"
    doctor_calls = []
    steps: list[str] = []
    calls = {"n": 0}

    class LoadingHook:
        def before_open(self, _eid): pass
        def cleanup(self, _eid): pass
        def window_handle(self, _eid): return 77
        def state(self, _eid):
            return (
                "в закреплённом окне ещё загружается просмотрщик PDF: [browser.exe] "
                "заголовок 'iapps.courts.state.ny.us/vscms_public/viewer?token=v2.abc'"
            )
        def __call__(self, _eid):
            calls["n"] += 1
            if any("ещё догружается" in s for s in steps):  # догрузился уже в grace-волне!
                saved = dl / "viewer_grace.pdf"
                saved.write_bytes(b"%PDF-1.4 grace loaded")
                return saved
            return None

    def fake_opener(req, **_kw):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    saved, rung = rcclerk.download_with_fallback(
        "2538672",
        dst,
        opener=fake_opener,
        open_browser=lambda _url: None,
        downloads_dir=dl,
        watch_timeout=0.12,
        poll=0.05,
        auto_save=LoadingHook(),
        on_step=steps.append,
        fail_dir=tmp_path,
        ui_doctor=lambda **kw: doctor_calls.append(kw),
    )
    assert rung == "browser"
    assert saved.read_bytes() == b"%PDF-1.4 grace loaded"
    assert any("ещё догружается" in s for s in steps)
    assert doctor_calls == []



def test_nyc_portal_drive_portal_recovers_via_ui_doctor_card_and_skips_captcha(tmp_path, monkeypatch):
    win = _browser_win(33, title="NYC Portal")
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(ocr_pages, "available", lambda: True)
    monkeypatch.setattr(nyc_portal, "_portal_window", lambda: win)
    monkeypatch.setattr(nyc_portal, "_focus", lambda _h: None)
    monkeypatch.setattr(nyc_portal, "_zoom_out_map_pane", lambda _h, *_a: None)
    monkeypatch.setattr(nyc_portal, "_save_window_capture", lambda _h, p: _write_png(p, (1400, 900)))
    monkeypatch.setattr(nyc_portal, "_screen_ocr", lambda _p: [
        nyc_portal.ScreenText("Find Another Property", (20, 40, 200, 60)),
        nyc_portal.ScreenText("Borough: STATEN ISLAND", (20, 100, 260, 120)),
        nyc_portal.ScreenText("Block: 6323", (20, 140, 160, 160)),
        nyc_portal.ScreenText("Lot: 32", (20, 180, 160, 200)),
    ])

    def broken_rest(*_a, **_kw):
        raise nyc_portal._ScreenNotFound("не найдена кнопка Select")

    monkeypatch.setattr(nyc_portal, "_drive_portal_rest", broken_rest)

    doctor_calls = []

    def fake_doc(*, stage, item_id, hwnd, folder, goal, symptom, verify_fn, **_kw):
        doctor_calls.append((stage, item_id, hwnd))
        v = verify_fn()
        return ui_doctor.DoctorOutcome(resolved=True, acted=True, verify_result=v)

    cap = nyc_portal._drive_portal(
        "100 MAIN ST", tmp_path / "map.jpg", ui_doctor=fake_doc,
    )
    assert cap.block == "6323" and cap.lot == "32" and cap.borough == "Staten Island"
    assert doctor_calls == [("nyc_portal", "100 MAIN ST", 33)]

    # При CAPTCHA (skip_failure_shot=True) ИИ-доктор не вызывается!
    doctor_calls.clear()

    def captcha_rest(*_a, **_kw):
        err = nyc_portal.PortalLookupError("Обнаружена проверка CAPTCHA")
        err.skip_failure_shot = True
        raise err

    monkeypatch.setattr(nyc_portal, "_drive_portal_rest", captcha_rest)
    with pytest.raises(nyc_portal.PortalLookupError, match="CAPTCHA"):
        nyc_portal._drive_portal("100 MAIN ST", tmp_path / "map2.jpg", ui_doctor=fake_doc)
    assert doctor_calls == []


def test_acris_viewer_rescues_missing_dialog_via_ui_doctor(tmp_path):
    downloads = tmp_path / "dl"
    downloads.mkdir()
    win = _browser_win(7, title="ACRIS VTU")
    now = {"t": 0.0}

    class _Clock:
        def monotonic(self): return now["t"]
        def sleep(self, sec): now["t"] += sec

    clock = _Clock()
    rows_viewer = [
        acris_viewer.ScreenText("DOCUMENT ID: 2024", (20, 20, 220, 40)),
        acris_viewer.ScreenText("75%", (140, 60, 180, 80)),
    ]

    doc_seen = []

    def fake_doc(*, stage, item_id, hwnd, folder, goal, symptom, verify_fn, **_kw):
        doc_seen.append((stage, hwnd, folder))
        pdf = downloads / "acris_saved.pdf"
        pdf.write_bytes(b"%PDF-1.4 acris rescued")
        res = verify_fn()
        return ui_doctor.DoctorOutcome(resolved=True, acted=True, verify_result=res)

    target = tmp_path / "out" / "OUR.pdf"
    saved, rung = acris_viewer.download_pdf_via_viewer(
        "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id=2024101000085001",
        target,
        downloads_dir=downloads,
        open_browser=lambda _u: None,
        windows_fn=lambda: [win],
        active_fn=lambda: 7,
        bounds_fn=lambda _h: (0, 0, 1200, 800),
        capture_rows_fn=lambda _h: rows_viewer,  # OK диалога нет -> сработает доктор!
        click_fn=lambda _h, _x, _y: True,
        focus_fn=lambda _h: True,
        dialog_wait_sec=0.2,
        poll_sec=0.1,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        fail_dir=tmp_path / "job_dir",
        ui_doctor=fake_doc,
    )
    assert rung == "browser"
    assert saved.read_bytes().startswith(b"%PDF-1.4 acris rescued")
    assert doc_seen == [("acris_viewer", 7, tmp_path / "job_dir")]


def test_acris_browser_recovers_via_ui_doctor(tmp_path, monkeypatch):
    win = _browser_win(12, title="ACRIS Search")
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "list_windows", lambda: [win])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 12)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1200, 800))

    state = {"viewer": False}
    now = {"t": 0.0}

    def rows(_h):
        if state["viewer"]:
            return [acris_viewer.ScreenText("DOCUMENT ID: 2024", (20, 20, 220, 40))]
        return []  # форма не загрузилась -> сбой!

    doc_seen = []

    def fake_doc(*, stage, item_id, hwnd, folder, goal, symptom, verify_fn, **_kw):
        doc_seen.append((stage, item_id, hwnd))
        state["viewer"] = True
        return ui_doctor.DoctorOutcome(resolved=True, acted=True, verify_result=verify_fn())

    acris_browser.open_document_image(
        "2024000123456", 5, 6323, 32,
        fail_dir=tmp_path,
        capture_rows_fn=rows,
        click_fn=lambda _h, _x, _y: True,
        focus_fn=lambda _h: True,
        open_form_fn=lambda _h: None,
        sleep=lambda s: now.__setitem__("t", now["t"] + s),
        monotonic=lambda: now["t"],
        form_wait_sec=0.2,
        poll_sec=0.1,
        ui_doctor=fake_doc,
    )
    assert doc_seen == [("acris_browser", "2024000123456", 12)]


def test_nyc_portal_drive_portal_retries_rest_when_doctor_acted(tmp_path, monkeypatch):
    win = _browser_win(34, title="NYC Portal")
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(ocr_pages, "available", lambda: True)
    monkeypatch.setattr(nyc_portal, "_portal_window", lambda: win)

    attempts = {"n": 0}

    def flakey_rest(address, map_path, progress, **_kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise nyc_portal._ScreenNotFound("не найдена подсказка из-за баннера")
        _write_png(map_path)
        return nyc_portal.PortalCapture("6323", "32", "Staten Island", map_path, "ocr")

    monkeypatch.setattr(nyc_portal, "_drive_portal_rest", flakey_rest)
    cap = nyc_portal._drive_portal(
        "100 MAIN ST", tmp_path / "map.jpg",
        ui_doctor=lambda **_kw: ui_doctor.DoctorOutcome(resolved=False, acted=True),
    )
    assert attempts["n"] == 2
    assert cap.block == "6323" and cap.lot == "32"


def test_acris_viewer_rescues_download_timeout_via_ui_doctor(tmp_path):
    downloads = tmp_path / "dl"
    downloads.mkdir()
    win = _browser_win(9, title="ACRIS VTU")
    now = {"t": 0.0}

    class _Clock:
        def monotonic(self): return now["t"]
        def sleep(self, sec): now["t"] += sec

    clock = _Clock()
    state = {"dialog": False}
    rows_viewer = [
        acris_viewer.ScreenText("DOCUMENT ID: 2024", (20, 20, 220, 40)),
        acris_viewer.ScreenText("75%", (140, 60, 180, 80)),
    ]
    rows_dialog = [
        *rows_viewer,
        acris_viewer.ScreenText("All", (300, 300, 340, 320)),
        acris_viewer.ScreenText("OK", (400, 350, 440, 370)),
    ]

    def cap_rows(_h):
        return rows_dialog if state["dialog"] else rows_viewer

    def fake_click(_h, _x, _y):
        if not state["dialog"]:
            state["dialog"] = True  # открыли диалог, потом нажали OK — но PDF не упал!
        else:
            state["dialog"] = False
        return True

    def fake_doc(*, stage, item_id, hwnd, folder, goal, symptom, verify_fn, **_kw):
        assert "PDF не появился" in symptom
        pdf = downloads / "late_rescue.pdf"
        pdf.write_bytes(b"%PDF-1.4 rescued late")
        return ui_doctor.DoctorOutcome(resolved=True, acted=True, verify_result=verify_fn())

    target = tmp_path / "out" / "OUT.pdf"
    saved, rung = acris_viewer.download_pdf_via_viewer(
        "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id=2024101000085001",
        target,
        downloads_dir=downloads,
        open_browser=lambda _u: None,
        windows_fn=lambda: [win],
        active_fn=lambda: 9,
        bounds_fn=lambda _h: (0, 0, 1200, 800),
        capture_rows_fn=cap_rows,
        click_fn=fake_click,
        focus_fn=lambda _h: True,
        download_wait_sec=0.2,
        poll_sec=0.1,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        fail_dir=tmp_path,
        ui_doctor=fake_doc,
    )
    assert rung == "browser"
    assert saved.read_bytes().startswith(b"%PDF-1.4 rescued late")


def test_run_ui_doctor_logs_partial_round_when_stopped_by_user(tmp_path):
    env, *_ = _make_doctor_env(tmp_path)
    stop_flag = {"set": False}

    def fake_ask(**_kw):
        return ({
            "status": "act",
            "diagnosis": "Долгая загрузка",
            "plan_idea": "Подождать дольше",
            "actions": [{"cmd": "wait", "pause": 2.0}],
        }, None)

    def stop_during_sleep(_sec):
        stop_flag["set"] = True

    env["sleep_fn"] = stop_during_sleep
    with pytest.raises(ui_doctor.DoctorStopped):
        ui_doctor.run_ui_doctor(
            stage="rcclerk",
            goal="Ждать PDF",
            symptom="Тайм-аут",
            folder=tmp_path,
            cfg={"api": {}},
            should_stop=lambda: stop_flag["set"],
            ask_fn=fake_ask,
            **env,
        )
    log_path = tmp_path / ui_doctor.LOG_FILE_NAME
    assert log_path.is_file()
    data = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    assert data["rounds"][0]["error"] == "stopped_by_user"


def test_deed_intake_forwards_ui_doctor_to_rcclerk_and_acris(tmp_path, monkeypatch):
    seen_rc = []

    def fake_rc_download(eid, dst, **opts):
        seen_rc.append(opts.get("ui_doctor"))
        Path(dst).write_bytes(b"%PDF-1.4")
        return Path(dst), "direct"

    monkeypatch.setattr(rcclerk, "download_with_fallback", fake_rc_download)
    doc_marker = object()
    dl_rc = deed_intake.make_downloader(fail_dir=tmp_path, ui_doctor=doc_marker)
    dl_rc(rcclerk.DeedRow(endorsement_id="101", doc_type="DEED"), tmp_path / "a.pdf")
    assert seen_rc == [doc_marker]

    seen_acris = []

    def fake_viewer(url, dst, **opts):
        seen_acris.append((opts.get("fail_dir"), opts.get("ui_doctor")))
        return Path(dst), "browser"

    dl_ac = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path, viewer_download=fake_viewer,
        fail_dir=tmp_path, ui_doctor=doc_marker,
    )
    dl_ac(rcclerk.DeedRow(endorsement_id="2024101000085001", doc_type="DEED"), tmp_path / "b.pdf")
    assert seen_acris == [(tmp_path, doc_marker)]


# ---------------------------------------------------------------------------
# 4. Настройка UI и передача ИИ-доктора только в автопотоке (main.py)
# ---------------------------------------------------------------------------


def test_gui_checkbox_persists_setting_and_attaches_doctor_only_in_autoflow(gui, tmp_path, monkeypatch):  # noqa: F811
    from test_multiple_description_gui_flow import setup_app

    app, _calls = setup_app(gui, monkeypatch, tmp_path)

    saved_cfgs = []
    monkeypatch.setattr(gui, "save_config", lambda cfg, **_kw: saved_cfgs.append(cfg))
    app.step0_ai_doctor_var.set(False)
    app._on_step0_ai_doctor_changed()
    assert saved_cfgs and saved_cfgs[-1]["deed_intake"]["ai_doctor_enabled"] is False
    app.step0_ai_doctor_var.set(True)
    app._on_step0_ai_doctor_changed()
    assert saved_cfgs[-1]["deed_intake"]["ai_doctor_enabled"] is True

    # 1) _step0_portal_worker передаёт ui_doctor только при use_ai_doctor=True
    portal_seen = []

    def fake_lookup(address, folder, **kwargs):
        portal_seen.append(kwargs.get("ui_doctor"))
        return gui.nyc_portal.ParcelLookup(
            block="6323", lot="32", borough="Staten Island",
            left_neighbour=None, right_neighbour=None,
            confidence="high", notes="", map_image=tmp_path / "m.jpg",
        )

    monkeypatch.setattr(gui.nyc_portal, "lookup_parcel", fake_lookup)
    app._step0_portal_worker(
        "123 Main St", tmp_path, {"api": {}}, "hydra", "gpt-6-luna", "key", "",
        use_ai_doctor=False,
    )
    app._step0_portal_worker(
        "123 Main St", tmp_path, {"api": {}}, "hydra", "gpt-6-luna", "key", "",
        use_ai_doctor=True,
    )
    assert portal_seen[0] is None
    assert isinstance(portal_seen[1], ui_doctor.UiDoctorSession)

    # 2) _step0_worker передаёт ui_doctor только при ai_doctor_plan != None (автопоток)
    intake_seen = []

    def fake_collect(**kwargs):
        intake_seen.append(kwargs.get("ui_doctor"))
        return gui.deed_intake.IntakeOutcome(folder=tmp_path)

    monkeypatch.setattr(gui.deed_intake, "collect_deeds", fake_collect)
    app._step0_worker(6323, 32, [], tmp_path, False, borough="Staten Island")
    app._step0_worker(
        6323, 32, [], tmp_path, False, borough="Staten Island",
        ai_doctor_plan=({"api": {}}, "hydra", "key", ""),
    )
    assert intake_seen[0] is None
    assert isinstance(intake_seen[1], ui_doctor.UiDoctorSession)


def test_nyc_portal_form_failure_invokes_real_ui_doctor_instead_of_preempting_on_form(tmp_path, monkeypatch):
    """Регрессия бага: при сбое на форме verify_portal не должен возвращать ('form', ...)
    до первого снимка — иначе run_ui_doctor выходит за 0 раундов, не вызывая модель."""
    win = _browser_win(35, title="Property Information Portal — Яндекс Браузер")
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(ocr_pages, "available", lambda: True)
    monkeypatch.setattr(ocr_pages, "_engine_or_raise", lambda: object())
    monkeypatch.setattr(nyc_portal, "_portal_window", lambda: win)
    monkeypatch.setattr(nyc_portal, "_focus", lambda _h: None)
    monkeypatch.setattr(browser_save, "maximize_browser_window", lambda _h: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    monkeypatch.setattr(nyc_portal, "_zoom_out_map_pane", lambda _h, *_a: None)
    monkeypatch.setattr(nyc_portal.time, "sleep", lambda _s: None)
    monkeypatch.setattr(browser_save, "press_ctrl_l", lambda: False)
    monkeypatch.setattr(browser_save, "press_named_key", lambda _k: False)
    monkeypatch.setattr(nyc_portal, "_save_window_capture", lambda _h, p: _write_png(p, (1600, 900)))

    stuck_form = [
        nyc_portal.ScreenText("Select", (40, 200, 120, 230)),
        nyc_portal.ScreenText("Address (Enter an Address, Intersection or Common Place Name)", (40, 250, 420, 268)),
    ]
    card_screen = [
        nyc_portal.ScreenText("Find Another Property", (20, 40, 200, 60)),
        nyc_portal.ScreenText("Borough: STATEN ISLAND", (20, 100, 260, 120)),
        nyc_portal.ScreenText("Block: 6323", (20, 140, 160, 160)),
        nyc_portal.ScreenText("Lot: 32", (20, 180, 160, 200)),
    ]
    doctor_fixed = {"ok": False}

    def ocr_screen(_path):
        return card_screen if doctor_fixed["ok"] else stuck_form

    monkeypatch.setattr(nyc_portal, "_screen_ocr_top_left_quarter", ocr_screen)
    monkeypatch.setattr(nyc_portal, "_screen_ocr_region", ocr_screen)
    monkeypatch.setattr(nyc_portal, "_screen_ocr", ocr_screen)
    monkeypatch.setattr(
        nyc_portal, "_type_into_address",
        lambda *_a: (_ for _ in ()).throw(nyc_portal.PortalLookupError("Не удалось ввести адрес")),
    )

    ask_calls = []

    def fake_ask(*, image_path, user_text, cfg, api_key, key_secret, on_usage):
        ask_calls.append(user_text)
        doctor_fixed["ok"] = True
        return {
            "status": "act",
            "diagnosis": "Карта не прогрузилась, поле адреса не смонтировано.",
            "plan_idea": "Обновить зависшую страницу F5.",
            "actions": [{"cmd": "key", "key": "F5", "pause": 0.2, "note": "обновить"}],
        }, None

    def real_doctor_adapter(*, stage, item_id, hwnd, folder, goal, symptom, verify_fn, **_kw):
        return ui_doctor.run_ui_doctor(
            stage=stage,
            item_id=item_id,
            hwnd=hwnd,
            folder=folder,
            goal=goal,
            symptom=symptom,
            cfg={"api": {}},
            explicit_provider="hydra",
            explicit_api_key="test-key",
            verify_fn=verify_fn,
            progress=logs.append,
            ask_fn=fake_ask,
            windows_fn=lambda: [win],
            active_handle_fn=lambda: 35,
            bounds_fn=lambda _h: (0, 0, 1600, 900),
            focus_fn=lambda _h: True,
            grab_fn=lambda _h, p: _write_png(p, (1600, 900)),
            key_fn=lambda _k: True,
            sleep_fn=lambda _s: None,
        )

    logs = []
    cap = nyc_portal._drive_portal(
        "18 Princewood Avenue, Staten Island",
        tmp_path / "map.jpg",
        progress=logs.append,
        ui_doctor=real_doctor_adapter,
    )
    assert len(ask_calls) == 1
    assert "F5" in ask_calls[0] and "clear_first=false" in ask_calls[0]
    assert cap.block == "6323" and cap.lot == "32" and cap.borough == "Staten Island"
    assert any("подключаюсь к сбою" in line for line in logs)
    assert any("сбой успешно устранён" in line for line in logs)


def test_nyc_portal_does_not_repeat_rest_or_lie_when_doctor_did_not_act(tmp_path, monkeypatch):
    win = _browser_win(36, title="Property Information Portal — Chrome")
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(ocr_pages, "available", lambda: True)
    monkeypatch.setattr(nyc_portal, "_portal_window", lambda: win)
    monkeypatch.setattr(nyc_portal, "_save_window_capture", lambda _h, p: _write_png(p, (1200, 800)))

    attempts = {"n": 0}

    def always_fail(*_a, **_kw):
        attempts["n"] += 1
        raise nyc_portal.PortalLookupError("Не удалось ввести адрес")

    monkeypatch.setattr(nyc_portal, "_drive_portal_rest", always_fail)
    logs = []
    with pytest.raises(nyc_portal.PortalLookupError, match="Не удалось ввести адрес"):
        nyc_portal._drive_portal(
            "18 Princewood Avenue", tmp_path / "map.jpg",
            progress=logs.append,
            ui_doctor=lambda **_kw: ui_doctor.DoctorOutcome(resolved=False, acted=False, gave_up=True),
        )
    assert attempts["n"] == 1
    assert not any("поправил" in line for line in logs)


def test_doctor_prompt_forbids_429_spam_and_viewer_handles_429_give_up(tmp_path):
    assert "HTTP 429 Too Many Requests" in ui_doctor.DOCTOR_SYSTEM_PROMPT
    assert "http_429_rate_limit" in ui_doctor.DOCTOR_SYSTEM_PROMPT

    downloads = tmp_path / "dl"
    downloads.mkdir()
    win = _browser_win(19, title="ACRIS VTU")
    now = {"t": 0.0}

    class _Clock:
        def monotonic(self): return now["t"]
        def sleep(self, sec): now["t"] += sec

    clock = _Clock()
    state = {"dialog": False}
    rows_viewer = [
        acris_viewer.ScreenText("DOCUMENT ID: 2024", (20, 20, 220, 40)),
        acris_viewer.ScreenText("75%", (140, 60, 180, 80)),
    ]
    rows_dialog = [*rows_viewer, acris_viewer.ScreenText("OK", (400, 350, 440, 370)),
                   acris_viewer.ScreenText("Save", (120, 120, 170, 140))]

    def cap_rows(_h):
        return rows_dialog if state["dialog"] else rows_viewer

    def fake_click(_h, _x, _y):
        state["dialog"] = not state["dialog"]
        return True

    with pytest.raises(rcclerk.ManualStepNeeded) as caught:
        acris_viewer.download_pdf_via_viewer(
            "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView?doc_id=2024101000085001",
            tmp_path / "OUT.pdf",
            downloads_dir=downloads,
            open_browser=lambda _u: None,
            windows_fn=lambda: [win],
            active_fn=lambda: 19,
            bounds_fn=lambda _h: (0, 0, 1200, 800),
            capture_rows_fn=cap_rows,
            click_fn=fake_click,
            focus_fn=lambda _h: True,
            download_wait_sec=0.2,
            poll_sec=0.1,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            ui_doctor=lambda **_kw: ui_doctor.DoctorOutcome(
                resolved=False, acted=False, gave_up=True, give_up_reason="http_429_rate_limit",
            ),
        )
    assert "429" in str(caught.value)


def test_run_ui_doctor_rebinds_browser_window_after_closing_save_dialog(tmp_path):
    """Регрессия 3890#: клик 'Отмена' закрывает окно 'Сохранение', доктор переподхватывает Edge и доводит URL."""
    save_dlg = _browser_win(20, title="Сохранение", exe="msedge.exe")
    edge_main = _browser_win(10, title="New Tab - Microsoft Edge", exe="msedge.exe")
    state = {"windows": [save_dlg, edge_main], "active": 20, "url_sent": False}
    clicked: list[tuple[int, int, int]] = []
    typed: list[str] = []
    keys: list[str] = []

    def fake_focus(h: int) -> bool:
        if any(w.handle == h for w in state["windows"]):
            state["active"] = h
            return True
        return False

    def fake_click(h: int, x: int, y: int) -> bool:
        clicked.append((h, x, y))
        # Клик закрывает диалог Сохранение (handle=20); фокус возвращается на главное окно Edge (10)
        state["windows"] = [edge_main]
        state["active"] = 10
        return True

    def fake_type(text: str) -> bool:
        typed.append(text)
        if "propertyinformationportal" in text:
            state["url_sent"] = True
        return True

    res = ui_doctor.run_ui_doctor(
        stage="nyc_portal",
        goal="Отменить Сохранение и открыть портал",
        symptom="Открыто окно Сохранение",
        hwnd=20,
        folder=tmp_path,
        cfg={"api": {}},
        verify_fn=lambda: ("form", []) if state["url_sent"] else None,
        ask_fn=lambda **kw: ({
            "status": "act",
            "diagnosis": "Диалог Сохранение перекрывает Edge",
            "plan_idea": "Нажать Отмена и открыть портал",
            "actions": [
                {"cmd": "click", "x": 964, "y": 970, "pause": 0.1},
                {"cmd": "key", "key": "Ctrl+L", "pause": 0.1},
                {"cmd": "type", "text": "https://propertyinformationportal.nyc.gov/", "press_enter": True, "pause": 0.1},
                {"cmd": "wait", "pause": 0.2},
            ],
        }, None),
        windows_fn=lambda: list(state["windows"]),
        active_handle_fn=lambda: state["active"],
        bounds_fn=lambda h: (0, 0, 1920, 1080) if any(w.handle == h for w in state["windows"]) else None,
        focus_fn=fake_focus,
        grab_fn=lambda _h, dest: _write_png(dest, (1920, 1080)),
        click_fn=fake_click,
        double_click_fn=lambda h, x, y: True,
        type_fn=fake_type,
        key_fn=lambda k: keys.append(k) or True,
        sleep_fn=lambda _s: None,
    )

    assert res.resolved is True
    assert res.acted is True
    assert res.rounds_used == 1
    assert len(clicked) == 1 and clicked[0][0] == 20
    assert keys == ["Ctrl+L", "Ctrl+A", "Enter"]
    assert typed == ["https://propertyinformationportal.nyc.gov/"]


def test_run_ui_doctor_targets_blocking_modal_save_dialog_and_returns_to_browser(tmp_path):
    """Если главное окно Edge (10) не принимает фокус из-за открытого модального Сохранение (20), доктор жмёт Отмена в 20 и возвращается в 10."""
    save_dlg = _browser_win(20, title="Сохранение", exe="msedge.exe")
    edge_main = _browser_win(10, title="Property Information Portal - Microsoft Edge", exe="msedge.exe")
    state = {"windows": [save_dlg, edge_main], "active": 20, "reloaded": False}
    clicked: list[tuple[int, int, int]] = []
    keys: list[str] = []

    def fake_focus(h: int) -> bool:
        # Windows не даёт переключить фокус на родительский Edge (10), пока открыт модальный Save As (20).
        if h == 10 and any(w.handle == 20 for w in state["windows"]):
            return False
        if any(w.handle == h for w in state["windows"]):
            state["active"] = h
            return True
        return False

    def fake_click(h: int, x: int, y: int) -> bool:
        clicked.append((h, x, y))
        if h == 20:
            state["windows"] = [edge_main]
            state["active"] = 10
        return True

    def fake_key(k: str) -> bool:
        keys.append(k)
        if k == "F5" and state["active"] == 10:
            state["reloaded"] = True
        return True

    res = ui_doctor.run_ui_doctor(
        stage="nyc_portal",
        goal="Закрыть Сохранение и обновить портал",
        symptom="Не удалось активировать окно портала",
        hwnd=10,
        folder=tmp_path,
        cfg={"api": {}},
        verify_fn=lambda: ("form", []) if state["reloaded"] else None,
        ask_fn=lambda **kw: ({
            "status": "act",
            "diagnosis": "Модальное Сохранение блокирует Edge",
            "plan_idea": "Отменить и обновить",
            "actions": [
                {"cmd": "click", "x": 964, "y": 970, "pause": 0.1},
                {"cmd": "key", "key": "F5", "pause": 0.2},
            ],
        }, None),
        windows_fn=lambda: list(state["windows"]),
        active_handle_fn=lambda: state["active"],
        bounds_fn=lambda h: (200, 100, 1200, 900) if h == 20 else (0, 0, 1920, 1080),
        focus_fn=fake_focus,
        grab_fn=lambda _h, dest: _write_png(dest, (1000, 800)),
        click_fn=fake_click,
        double_click_fn=lambda h, x, y: True,
        type_fn=lambda _t: True,
        key_fn=fake_key,
        sleep_fn=lambda _s: None,
    )

    assert res.resolved is True
    assert clicked[0][0] == 20
    assert keys == ["F5"]
    assert state["reloaded"] is True


def test_nyc_portal_drive_portal_refreshes_stale_window_after_doctor_acted(tmp_path, monkeypatch):
    """После действий ui_doctor повтор _drive_portal_rest получает свежее _portal_window, а не мёртвый HWND."""
    stale_win = _browser_win(20, title="Сохранение", exe="msedge.exe")
    fresh_win = _browser_win(10, title="NYC Portal - Microsoft Edge", exe="msedge.exe")
    windows_iter = iter((stale_win, fresh_win))
    seen_handles: list[int] = []

    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(ocr_pages, "available", lambda: True)
    monkeypatch.setattr(nyc_portal, "_portal_window", lambda: next(windows_iter))

    def rest(address, map_path, progress, *, window, **_kw):
        seen_handles.append(window.handle)
        if window.handle == 20:
            raise nyc_portal.PortalLookupError("Не найден Select")
        _write_png(map_path)
        return nyc_portal.PortalCapture("5712", "25", "Brooklyn", map_path, "ocr")

    monkeypatch.setattr(nyc_portal, "_drive_portal_rest", rest)
    cap = nyc_portal._drive_portal(
        "922 83rd Street, Brooklyn", tmp_path / "map.jpg",
        ui_doctor=lambda **_kw: ui_doctor.DoctorOutcome(resolved=False, acted=True),
    )
    assert seen_handles == [20, 10]
    assert cap.block == "5712"


