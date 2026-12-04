"""Тесты автоопределения папки загрузок браузеров (Chrome/Edge/Yandex/Firefox/KnownFolder)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import acris_viewer
import deed_intake
import downloads_locator
import rcclerk
from tests.test_acris_viewer import DIALOG_ROWS, DOC_URL, READY_ROWS, _Clock, _window


def _write_prefs(profile_dir: Path, payload: dict) -> Path:
    profile_dir.mkdir(parents=True, exist_ok=True)
    pref = profile_dir / "Preferences"
    pref.write_text(json.dumps(payload), encoding="utf-8")
    return pref


def test_chrome_default_directory_overrides_home_downloads(tmp_path):
    # Живой кейс Николая/Ксюши: пользователь перенёс каталог автосохранения
    # Chrome в C:\Downloads, а домашняя Downloads осталась пустой.
    home = tmp_path / "Users" / "Admin"
    home_dl = home / "Downloads"
    home_dl.mkdir(parents=True)
    c_dl = tmp_path / "C_Downloads"
    c_dl.mkdir()
    local_app = tmp_path / "LocalAppData"
    chrome_ud = local_app / "Google" / "Chrome" / "User Data"
    _write_prefs(
        chrome_ud / "Default",
        {"download": {"default_directory": str(c_dl)}},
    )

    primary, candidates = downloads_locator.discover_downloads_dirs(
        configured_dir="",
        home=home,
        local_appdata=local_app,
        appdata=tmp_path / "Roaming",
        priority_browsers=["chrome"],
        is_windows=False,
    )
    assert primary == c_dl
    assert candidates == (c_dl, home_dl)


def test_chromium_respects_local_state_last_used_profile(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    dl_default = tmp_path / "dl_default"
    dl_work = tmp_path / "dl_work"
    dl_default.mkdir()
    dl_work.mkdir()
    local_app = tmp_path / "LocalAppData"
    chrome_ud = local_app / "Google" / "Chrome" / "User Data"
    chrome_ud.mkdir(parents=True)
    (chrome_ud / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Profile 1"}}),
        encoding="utf-8",
    )
    _write_prefs(chrome_ud / "Default", {"download": {"default_directory": str(dl_default)}})
    _write_prefs(chrome_ud / "Profile 1", {"download": {"default_directory": str(dl_work)}})

    primary, candidates = downloads_locator.discover_downloads_dirs(
        configured_dir="",
        home=home,
        local_appdata=local_app,
        appdata=tmp_path / "Roaming",
        priority_browsers=["chrome"],
        is_windows=False,
    )
    assert primary == dl_work
    assert dl_default in candidates


def test_savefile_desktop_does_not_steal_primary_from_known_downloads(tmp_path):
    # Если пользователь однажды нажал «Сохранить как» на Рабочий стол (savefile),
    # но download.default_directory не менял, основной папкой остаётся KnownFolder/Downloads.
    home = tmp_path / "home"
    known_dl = home / "Downloads"
    known_dl.mkdir(parents=True)
    desktop = home / "Desktop"
    desktop.mkdir()
    local_app = tmp_path / "LocalAppData"
    _write_prefs(
        local_app / "Google" / "Chrome" / "User Data" / "Default",
        {"savefile": {"default_directory": str(desktop)}},
    )

    primary, candidates = downloads_locator.discover_downloads_dirs(
        configured_dir="",
        home=home,
        local_appdata=local_app,
        appdata=tmp_path / "Roaming",
        known_folder_fn=lambda: known_dl,
        priority_browsers=["chrome"],
        is_windows=False,
    )
    assert primary == known_dl
    assert candidates == (known_dl, desktop)


def test_edge_yandex_opera_and_firefox_profiles(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    local_app = tmp_path / "Local"
    roaming = tmp_path / "Roaming"

    edge_dl = tmp_path / "edge_dl"
    yandex_dl = tmp_path / "yandex_dl"
    opera_dl = tmp_path / "opera_dl"
    ff_dl = tmp_path / "ff_dl"
    for p in (edge_dl, yandex_dl, opera_dl, ff_dl):
        p.mkdir()

    _write_prefs(local_app / "Microsoft" / "Edge" / "User Data" / "Default",
                 {"download": {"default_directory": str(edge_dl)}})
    _write_prefs(local_app / "Yandex" / "YandexBrowser" / "User Data" / "Default",
                 {"download": {"default_directory": str(yandex_dl)}})
    _write_prefs(roaming / "Opera Software" / "Opera Stable",
                 {"download": {"default_directory": str(opera_dl)}})

    ff_root = roaming / "Mozilla" / "Firefox"
    ff_prof = ff_root / "Profiles" / "abcd.default-release"
    ff_prof.mkdir(parents=True)
    (ff_root / "profiles.ini").write_text(
        "[Profile0]\nName=default\nIsRelative=1\nPath=Profiles/abcd.default-release\nDefault=1\n",
        encoding="utf-8",
    )
    (ff_prof / "prefs.js").write_text(
        'user_pref("browser.download.folderList", 2);\n'
        f'user_pref("browser.download.dir", {json.dumps(str(ff_dl))});\n',
        encoding="utf-8",
    )

    for b_key, expected in (
        ("edge", edge_dl),
        ("yandex", yandex_dl),
        ("opera", opera_dl),
        ("firefox", ff_dl),
    ):
        primary, all_dirs = downloads_locator.discover_downloads_dirs(
            configured_dir="",
            home=home,
            local_appdata=local_app,
            appdata=roaming,
            priority_browsers=[b_key],
            is_windows=False,
        )
        assert primary == expected
        assert {edge_dl, yandex_dl, opera_dl, ff_dl}.issubset(set(all_dirs))


def test_configured_downloads_dir_wins_over_browser_prefs(tmp_path):
    cfg_dl = tmp_path / "explicit_dl"
    chrome_dl = tmp_path / "chrome_dl"
    cfg_dl.mkdir()
    chrome_dl.mkdir()
    local_app = tmp_path / "Local"
    _write_prefs(local_app / "Google" / "Chrome" / "User Data" / "Default",
                 {"download": {"default_directory": str(chrome_dl)}})

    cfg = {"deed_intake": {"downloads_dir": str(cfg_dl)}}
    primary, candidates = downloads_locator.discover_downloads_dirs(
        configured_dir=downloads_locator.downloads_dir_from_config(cfg),
        home=tmp_path / "home",
        local_appdata=local_app,
        appdata=tmp_path / "Roaming",
        priority_browsers=["chrome"],
        is_windows=False,
    )
    assert primary == cfg_dl
    assert candidates == (cfg_dl, chrome_dl)


def test_find_new_pdf_and_has_active_download_across_multiple_dirs(tmp_path):
    d1 = tmp_path / "Users_Admin_Downloads"
    d2 = tmp_path / "C_Downloads"
    d1.mkdir()
    d2.mkdir()

    # Старые файлы в обеих папках должны игнорироваться по снимку.
    old1 = d1 / "old1.pdf"
    old2 = d2 / "Form_3C_Final.pdf"
    old1.write_bytes(b"%PDF-1.4 old1")
    old2.write_bytes(b"%PDF-1.4 old2")
    snap = rcclerk._pdf_snapshot((d1, d2))
    since = time.time() - 5.0
    assert rcclerk.find_new_pdf((d1, d2), since=since, ignore_snapshot=snap) is None

    # Идёт докачка во второй папке (.crdownload).
    part = d2 / "2023061400761001&page.pdf.crdownload"
    part.write_bytes(b"loading")
    assert rcclerk.has_active_download((d1, d2), since=since) is True
    part.unlink()

    # Появился готовый PDF во второй папке — сразу находится!
    fresh = d2 / "2023061400761001&page.pdf"
    fresh.write_bytes(b"%PDF-1.4 fresh-acris")
    assert rcclerk.find_new_pdf((d1, d2), since=since, ignore_snapshot=snap) == fresh


def test_acris_viewer_finds_pdf_in_secondary_candidate_dir_and_skips_old(tmp_path, monkeypatch):
    primary_dl = tmp_path / "Users_Admin_Downloads"
    chrome_dl = tmp_path / "C_Downloads"
    primary_dl.mkdir()
    chrome_dl.mkdir()
    # Старый файл, уже лежащий в C:\Downloads до запуска.
    (chrome_dl / "Form_3C_Final.pdf").write_bytes(b"%PDF-1.4 old")

    monkeypatch.setattr(
        rcclerk,
        "candidate_downloads_dirs",
        lambda given=None: (primary_dl, chrome_dl) if given is None or given == primary_dl else (Path(given),),
    )
    monkeypatch.setattr(downloads_locator, "primary_downloads_dir", lambda: primary_dl)

    target = tmp_path / "out" / "OUR LOT 129 NEW.pdf"
    clock = _Clock()
    state = {"dialog": False}
    doctor_calls: list[dict] = []

    def capture(_handle):
        return DIALOG_ROWS if state["dialog"] else READY_ROWS

    def click(_handle, _x, _y):
        if not state["dialog"]:
            state["dialog"] = True
        else:
            # Chrome сохранил документ во вторую папку (C:\Downloads).
            (chrome_dl / "2023061400761001&page.pdf").write_bytes(b"%PDF-1.4 acris-ok")
        return True

    saved, rung = acris_viewer.download_pdf_via_viewer(
        DOC_URL, target,
        downloads_dir=primary_dl,
        open_browser=lambda _u: None,
        windows_fn=lambda: [_window()],
        active_fn=lambda: 7,
        bounds_fn=lambda _h: (0, 0, 1600, 900),
        capture_rows_fn=capture,
        click_fn=click,
        focus_fn=lambda _h: True,
        sleep=clock.sleep, monotonic=clock.monotonic,
        viewer_wait_sec=5, dialog_wait_sec=5, download_wait_sec=5, poll_sec=0.1,
        ui_doctor=lambda **kw: doctor_calls.append(kw),
    )
    assert (saved, rung) == (target, "browser")
    assert target.read_bytes() == b"%PDF-1.4 acris-ok"
    assert doctor_calls == []


def test_adopt_downloads_picks_latest_pdf_from_candidate_dirs(tmp_path, monkeypatch):
    primary_dl = tmp_path / "AdminDownloads"
    c_dl = tmp_path / "C_Downloads"
    primary_dl.mkdir()
    c_dl.mkdir()

    older = primary_dl / "older.pdf"
    older.write_bytes(b"%PDF-1.4 older")
    os.utime(older, (time.time() - 60, time.time() - 60))

    newer = c_dl / "2023061400761001&page.pdf"
    newer.write_bytes(b"%PDF-1.4 newest-in-c-downloads")

    monkeypatch.setattr(rcclerk, "candidate_downloads_dirs", lambda given=None: (primary_dl, c_dl))

    out_dir = tmp_path / "01_описания"
    rec = deed_intake.adopt_downloads(
        out_dir, role="our", lot=129, tag="NEW", block=8799, borough="Brooklyn",
    )
    assert rec is not None
    assert (out_dir / rec.file).read_bytes() == b"%PDF-1.4 newest-in-c-downloads"


def test_explicit_or_monkeypatched_downloads_dir_remains_isolated(tmp_path, monkeypatch):
    custom = tmp_path / "isolated_dl"
    custom.mkdir()
    assert rcclerk.candidate_downloads_dirs(custom) == (custom,)

    monkeypatch.setattr(rcclerk, "_default_downloads_dir", lambda: custom)
    assert rcclerk.candidate_downloads_dirs() == (custom,)
    assert rcclerk.candidate_downloads_dirs(custom) == (custom,)
