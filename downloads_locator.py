"""Определение реальной папки «Загрузок» браузеров и Windows.

На Windows пользователь может сменить каталог скачивания прямо в браузере
(например, указать ``C:\\Downloads`` в настройках Chrome вместо стандартной
``C:\\Users\\<User>\\Downloads``) или перенести системную папку «Загрузки».

Модуль собирает все фактические каталоги скачивания из:
  1. явной настройки проекта (``deed_intake.downloads_dir`` в ``config.json``);
  2. профилей установленных браузеров:
     - Chrome / Edge / Yandex Browser / Brave / Vivaldi / Opera (``Local State`` +
       ``Preferences``: ``download.default_directory`` и ``savefile.default_directory``);
     - Firefox (``profiles.ini`` + ``prefs.js``: ``browser.download.dir``);
     - групповых политик Windows для Chrome и Edge (``DownloadDirectory``);
  3. системной известной папки Windows ``FOLDERID_Downloads`` (``SHGetKnownFolderPath``
     и реестр ``User Shell Folders``);
  4. запасных путей ``Path.home() / "Downloads"`` и корневой ``<SystemDrive>\\Downloads``,
     если она существует на диске.

Главная папка выбирается с приоритетом активного/приоритетного/системного
браузера, а при ожидании PDF можно следить сразу за всеми найденными папками.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

_DOWNLOADS_GUID = "{374DE290-123F-4565-9164-39C4925E467B}"

_CONFIG_LOCK = threading.Lock()
_CONFIGURED_DOWNLOADS_DIR: str = ""

_FIREFOX_PREF_RE = re.compile(
    r'user_pref\(\s*"([^"]+)"\s*,\s*(.*?)\s*\)\s*;',
    re.DOTALL,
)


def set_configured_downloads_dir(path: object) -> str:
    """Сохраняет явный путь «Загрузок» из ``config.json`` (или ``""`` для авто)."""
    cleaned = str(path or "").strip()
    with _CONFIG_LOCK:
        global _CONFIGURED_DOWNLOADS_DIR
        _CONFIGURED_DOWNLOADS_DIR = cleaned
    return cleaned


def get_configured_downloads_dir() -> str:
    with _CONFIG_LOCK:
        return _CONFIGURED_DOWNLOADS_DIR


def downloads_dir_from_config(cfg: object) -> str:
    """Читает явный путь ``deed_intake.downloads_dir`` (или ``browser.downloads_dir``) из конфига."""
    if not isinstance(cfg, Mapping):
        return ""
    deed = cfg.get("deed_intake")
    if isinstance(deed, Mapping) and deed.get("downloads_dir") is not None:
        return str(deed.get("downloads_dir") or "").strip()
    browser_sec = cfg.get("browser")
    if isinstance(browser_sec, Mapping) and browser_sec.get("downloads_dir") is not None:
        return str(browser_sec.get("downloads_dir") or "").strip()
    return ""


def format_dirs_note(dirs: Sequence[Path]) -> str:
    """Короткое описание дополнительных папок для журнала (пустая строка при 0–1 папке)."""
    if len(dirs) <= 1:
        return ""
    return ", ".join(str(p) for p in dirs[1:])


def _expand_path(raw: object, *, env: Mapping[str, str] | None = None) -> Optional[Path]:
    text = str(raw or "").strip().strip('"')
    if not text:
        return None
    mapping = os.environ if env is None else env
    # os.path.expandvars использует os.environ; для детерминированных тестов
    # подставляем %VAR% из переданного env вручную, если он задан.
    if env is not None:
        text = re.sub(
            r"%([^%]+)%",
            lambda m: mapping.get(m.group(1), m.group(0)),
            text,
        )
    else:
        text = os.path.expandvars(text)
    if text.startswith("~"):
        text = os.path.expanduser(text)
    # Нормализуем Windows-разделители и двойные слэши, сохраняя UNC (\\server\share).
    if "\\" in text and os.name != "nt":
        return Path(text.replace("\\", "/"))
    return Path(text)


def _norm_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return os.path.normcase(str(resolved))


def _dedup_paths(paths: Sequence[Path], *, only_existing: bool = False) -> tuple[Path, ...]:
    seen: set[str] = set()
    out: list[Path] = []
    for item in paths:
        if item is None:
            continue
        if only_existing:
            try:
                if not item.is_dir():
                    continue
            except OSError:
                continue
        key = _norm_key(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return tuple(out)


def _read_json_dict(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _chromium_profile_dirs(user_data_dir: Path) -> list[Path]:
    """Профили Chromium (``Local State`` -> ``last_used`` первым, затем по свежести)."""
    try:
        if not user_data_dir.is_dir():
            return []
    except OSError:
        return []

    # Opera Stable хранит ``Preferences`` прямо в корне User Data.
    if (user_data_dir / "Preferences").is_file() and not (user_data_dir / "Default").is_dir():
        return [user_data_dir]

    local_state = _read_json_dict(user_data_dir / "Local State")
    profile_sec = local_state.get("profile")
    last_used = ""
    info_names: list[str] = []
    if isinstance(profile_sec, dict):
        last_used = str(profile_sec.get("last_used") or "").strip()
        info_cache = profile_sec.get("info_cache")
        if isinstance(info_cache, dict):
            info_names = [str(k).strip() for k in info_cache.keys() if str(k).strip()]

    candidates: list[Path] = []
    seen: set[str] = set()

    def add_candidate(folder: Path) -> None:
        pref = folder / "Preferences"
        try:
            if not pref.is_file():
                return
        except OSError:
            return
        k = _norm_key(folder)
        if k not in seen:
            seen.add(k)
            candidates.append(folder)

    if last_used:
        add_candidate(user_data_dir / last_used)
    for name in info_names:
        add_candidate(user_data_dir / name)
    add_candidate(user_data_dir / "Default")
    try:
        for entry in sorted(user_data_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir() and (entry / "Preferences").is_file():
                add_candidate(entry)
    except OSError:
        pass

    if not candidates:
        return []
    first = candidates[0] if (last_used and candidates[0].name == last_used) else None
    rest = candidates[1:] if first is not None else candidates

    def _pref_mtime(folder: Path) -> float:
        try:
            return -(folder / "Preferences").stat().st_mtime
        except OSError:
            return 0.0

    rest_sorted = sorted(rest, key=_pref_mtime)
    return ([first] + rest_sorted) if first is not None else rest_sorted


def parse_chromium_downloads_dirs(
    user_data_dir: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> list[tuple[Path, float, bool]]:
    """
    Читает настроенные папки загрузок из профилей Chromium.

    Возвращает список ``(path, pref_mtime, is_explicit_download_dir)`` от самого
    актуального профиля к старым. ``is_explicit_download_dir=True`` означает,
    что в ``Preferences`` прямо задано ``download.default_directory``.
    """
    results: list[tuple[Path, float, bool]] = []
    for prof in _chromium_profile_dirs(user_data_dir):
        pref_file = prof / "Preferences"
        try:
            mtime = pref_file.stat().st_mtime
        except OSError:
            mtime = 0.0
        data = _read_json_dict(pref_file)
        if not data:
            continue
        dl_sec = data.get("download")
        if isinstance(dl_sec, dict) and dl_sec.get("default_directory"):
            expanded = _expand_path(dl_sec.get("default_directory"), env=env)
            if expanded is not None:
                results.append((expanded, mtime, True))
        sf_sec = data.get("savefile")
        if isinstance(sf_sec, dict) and sf_sec.get("default_directory"):
            expanded = _expand_path(sf_sec.get("default_directory"), env=env)
            if expanded is not None:
                results.append((expanded, mtime, False))
    return results


def _decode_js_string(raw_expr: str) -> Optional[str]:
    text = str(raw_expr or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            return str(decoded) if isinstance(decoded, str) else None
        except (json.JSONDecodeError, ValueError):
            return text[1:-1].replace("\\\\", "\\")
    return None


def _firefox_profile_dirs(firefox_root: Path) -> list[Path]:
    try:
        if not firefox_root.is_dir():
            return []
    except OSError:
        return []
    ini_path = firefox_root / "profiles.ini"
    default_paths: list[Path] = []
    other_paths: list[Path] = []
    if ini_path.is_file():
        try:
            lines = ini_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        current: dict[str, str] = {}

        def flush() -> None:
            rel = current.get("path", "").strip()
            if not rel:
                return
            is_rel = current.get("isrelative", "1").strip() != "0"
            prof_path = (firefox_root / rel) if is_rel else Path(rel)
            if current.get("default", "").strip() == "1":
                default_paths.append(prof_path)
            else:
                other_paths.append(prof_path)

        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            if line.startswith("[") and line.endswith("]"):
                flush()
                current = {}
            elif "=" in line:
                k, v = line.split("=", 1)
                current[k.strip().lower()] = v.strip()
        flush()

    profiles_sub = firefox_root / "Profiles"
    try:
        if profiles_sub.is_dir():
            for entry in sorted(profiles_sub.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir():
                    other_paths.append(entry)
    except OSError:
        pass
    return list(_dedup_paths(default_paths + other_paths, only_existing=True))


def parse_firefox_downloads_dirs(
    firefox_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> list[tuple[Path, float, bool]]:
    """Читает ``prefs.js`` всех профилей Firefox (``browser.download.dir``)."""
    results: list[tuple[Path, float, bool]] = []
    for prof in _firefox_profile_dirs(firefox_root):
        prefs_file = prof / "prefs.js"
        try:
            if not prefs_file.is_file():
                continue
            mtime = prefs_file.stat().st_mtime
            content = prefs_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        prefs: dict[str, str] = {}
        for match in _FIREFOX_PREF_RE.finditer(content):
            prefs[match.group(1)] = match.group(2).strip()
        folder_list = prefs.get("browser.download.folderList", "1")
        dl_dir = _decode_js_string(prefs.get("browser.download.dir", ""))
        if folder_list == "2" and dl_dir:
            expanded = _expand_path(dl_dir, env=env)
            if expanded is not None:
                results.append((expanded, mtime, True))
        last_dir = _decode_js_string(prefs.get("browser.download.lastDir", ""))
        if last_dir:
            expanded = _expand_path(last_dir, env=env)
            if expanded is not None:
                results.append((expanded, mtime, False))
    return results


def _windows_known_downloads_dir(
    *,
    env: Mapping[str, str] | None = None,
) -> Optional[Path]:
    """Системная известная папка «Загрузки» в Windows (Known Folder / реестр)."""
    if os.name != "nt":
        return None
    # 1. SHGetKnownFolderPath(FOLDERID_Downloads)
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        folder_id = _GUID(
            0x374DE290, 0x123F, 0x4565,
            (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
        )
        ptr = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0, None, ctypes.byref(ptr),
        )
        try:
            if hr == 0 and ptr.value:
                return Path(ptr.value)
        finally:
            if ptr.value:
                ctypes.windll.ole32.CoTaskMemFree(ptr)
    except Exception:  # noqa: BLE001
        pass

    # 2. Реестр User Shell Folders / Shell Folders
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return None
    for reg_path in (
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                value, _ = winreg.QueryValueEx(key, _DOWNLOADS_GUID)
        except OSError:
            continue
        expanded = _expand_path(value, env=env)
        if expanded is not None:
            return expanded
    return None


def _windows_policy_downloads_dirs(
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Path]:
    """Групповые политики Chrome / Edge (``DownloadDirectory``)."""
    out: dict[str, Path] = {}
    if os.name != "nt":
        return out
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return out
    targets = (
        ("chrome", r"Software\Policies\Google\Chrome"),
        ("edge", r"Software\Policies\Microsoft\Edge"),
        ("yandex", r"Software\Policies\Yandex\YandexBrowser"),
    )
    for key_name, reg_path in targets:
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, reg_path) as reg_key:
                    value, _ = winreg.QueryValueEx(reg_key, "DownloadDirectory")
            except OSError:
                continue
            expanded = _expand_path(value, env=env)
            if expanded is not None:
                out.setdefault(key_name, expanded)
    return out


def _browser_user_data_roots(
    *,
    local_appdata: Path | None = None,
    appdata: Path | None = None,
) -> list[tuple[str, str, Path]]:
    """Список корней пользовательских данных браузеров: ``(browser_key, engine, path)``."""
    roots: list[tuple[str, str, Path]] = []
    if local_appdata is not None:
        roots.extend([
            ("chrome", "chromium", local_appdata / "Google" / "Chrome" / "User Data"),
            ("edge", "chromium", local_appdata / "Microsoft" / "Edge" / "User Data"),
            ("yandex", "chromium", local_appdata / "Yandex" / "YandexBrowser" / "User Data"),
            ("brave", "chromium", local_appdata / "BraveSoftware" / "Brave-Browser" / "User Data"),
            ("vivaldi", "chromium", local_appdata / "Vivaldi" / "User Data"),
        ])
    if appdata is not None:
        roots.extend([
            ("opera", "chromium", appdata / "Opera Software" / "Opera Stable"),
            ("opera", "chromium", appdata / "Opera Software" / "Opera GX Stable"),
            ("firefox", "firefox", appdata / "Mozilla" / "Firefox"),
        ])
    return roots


def _active_open_browser_keys() -> list[str]:
    """Какие браузеры сейчас реально открыты на экране (активное окно первым)."""
    try:
        import browser_save

        if not browser_save.available():
            return []
        windows = browser_save.list_windows()
        active_hwnd = browser_save.active_window_handle()
    except Exception:  # noqa: BLE001
        return []
    keys: list[str] = []
    # Сначала активное окно, если это браузер
    ordered = sorted(
        windows,
        key=lambda w: (0 if int(w.handle) == int(active_hwnd) else 1),
    )
    for win in ordered:
        key = browser_save.browser_key(win.executable, win.image_path)
        if key and key not in keys:
            keys.append(key)
    return keys


def discover_downloads_dirs(
    *,
    configured_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    local_appdata: Path | None = None,
    appdata: Path | None = None,
    system_drive: str | None = None,
    known_folder_fn: Callable[[], Optional[Path]] | None = None,
    policy_fn: Callable[[], dict[str, Path]] | None = None,
    priority_browsers: Sequence[str] | None = None,
    is_windows: bool | None = None,
) -> tuple[Path, tuple[Path, ...]]:
    """
    Возвращает ``(primary_dir, all_candidate_dirs)``.

    * ``primary_dir`` — наиболее вероятная текущая папка загрузок браузера;
    * ``all_candidate_dirs`` — все существующие уникальные папки загрузок
      (первым элементом всегда идёт ``primary_dir``).
    """
    running_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
    env_map = os.environ if env is None else env
    home_dir = home if home is not None else Path.home()
    fallback_home_dl = home_dir / "Downloads"

    local_app = local_appdata
    if local_app is None:
        raw_local = str(env_map.get("LOCALAPPDATA") or "").strip()
        if raw_local:
            local_app = _expand_path(raw_local, env=env_map)
        elif running_windows:
            local_app = home_dir / "AppData" / "Local"
    roaming_app = appdata
    if roaming_app is None:
        raw_roaming = str(env_map.get("APPDATA") or "").strip()
        if raw_roaming:
            roaming_app = _expand_path(raw_roaming, env=env_map)
        elif running_windows:
            roaming_app = home_dir / "AppData" / "Roaming"

    # 0. Явная пользовательская настройка (config.json -> deed_intake.downloads_dir).
    raw_cfg = configured_dir if configured_dir is not None else get_configured_downloads_dir()
    cfg_path = _expand_path(raw_cfg, env=env_map) if str(raw_cfg or "").strip() else None

    # 1. Системная папка Windows Known Folder Downloads.
    known_fn = known_folder_fn or (lambda: _windows_known_downloads_dir(env=env_map))
    known_dir = known_fn() if running_windows or known_folder_fn is not None else None

    # 2. Политики Chrome / Edge / Yandex.
    pol_fn = policy_fn or (lambda: _windows_policy_downloads_dirs(env=env_map))
    policies = pol_fn() if running_windows or policy_fn is not None else {}

    # 3. Профили браузеров.
    browser_entries: dict[str, list[tuple[Path, float, bool]]] = {}
    for b_key, b_path in policies.items():
        browser_entries.setdefault(b_key, []).append((b_path, 1e18, True))

    if running_windows or local_appdata is not None or appdata is not None:
        for b_key, engine, root_dir in _browser_user_data_roots(
            local_appdata=local_app, appdata=roaming_app,
        ):
            parsed = (
                parse_chromium_downloads_dirs(root_dir, env=env_map)
                if engine == "chromium"
                else parse_firefox_downloads_dirs(root_dir, env=env_map)
            )
            if parsed:
                browser_entries.setdefault(b_key, []).extend(parsed)

    # Приоритет браузеров:
    # preferred -> auto_pin -> открытые окна -> default browser -> самые свежие по mtime.
    if priority_browsers is not None:
        ordered_browsers = list(priority_browsers)
    else:
        ordered_browsers = []
        try:
            import browser_save

            pref = browser_save.get_preferred_browser()
            if pref and pref != "auto":
                ordered_browsers.append(pref)
            pin = browser_save.get_auto_browser_pin()
            if pin and pin not in ordered_browsers:
                ordered_browsers.append(pin)
            for open_key in _active_open_browser_keys():
                if open_key not in ordered_browsers:
                    ordered_browsers.append(open_key)
            default_b = browser_save.default_browser_key()
            if default_b and default_b not in ordered_browsers:
                ordered_browsers.append(default_b)
        except Exception:  # noqa: BLE001
            pass

    # Добираем оставшиеся браузеры, отсортированные по свежести конфига.
    remaining = sorted(
        (b for b in browser_entries if b not in ordered_browsers),
        key=lambda b: max((item[1] for item in browser_entries[b]), default=0.0),
        reverse=True,
    )
    ordered_browsers.extend(remaining)

    def _existing_dir(p: Optional[Path]) -> bool:
        if p is None:
            return False
        try:
            return p.is_dir()
        except OSError:
            return False

    # Выбор главной папки:
    primary: Optional[Path] = None
    if cfg_path is not None and (_existing_dir(cfg_path) or cfg_path.parent.is_dir()):
        primary = cfg_path

    # Среди браузеров приоритетного/открытого/по умолчанию — ищем явный download.default_directory.
    if primary is None:
        for b_key in ordered_browsers:
            for p, _mtime, is_explicit in browser_entries.get(b_key, ()):
                if is_explicit and _existing_dir(p):
                    primary = p
                    break
            if primary is not None:
                break

    if primary is None and known_dir is not None and _existing_dir(known_dir):
        primary = known_dir

    if primary is None:
        primary = fallback_home_dl

    # Собираем ВСЕ уникальные существующие кандидатные папки (primary первой!).
    raw_candidates: list[Path] = [primary]
    if cfg_path is not None:
        raw_candidates.append(cfg_path)
    for b_key in ordered_browsers:
        for p, _mtime, _is_explicit in browser_entries.get(b_key, ()):
            raw_candidates.append(p)
    if known_dir is not None:
        raw_candidates.append(known_dir)
    raw_candidates.append(fallback_home_dl)

    # Корневая папка <SystemDrive>\Downloads (частая замена в Chrome/Windows: C:\Downloads).
    if running_windows or system_drive is not None:
        drive = str(system_drive or env_map.get("SystemDrive") or "C:").strip().rstrip("\\/")
        if drive:
            drive_dl = _expand_path(f"{drive}\\Downloads", env=env_map)
            if drive_dl is not None:
                raw_candidates.append(drive_dl)

    existing_rest = _dedup_paths(raw_candidates[1:], only_existing=True)
    # primary всегда в начале (даже если пока не создана — как Path.home()/Downloads).
    primary_norm = _norm_key(primary)
    all_dirs = (primary,) + tuple(p for p in existing_rest if _norm_key(p) != primary_norm)
    return primary, all_dirs


def primary_downloads_dir() -> Path:
    primary, _ = discover_downloads_dirs()
    return primary


def candidate_downloads_dirs(primary: str | Path | None = None) -> tuple[Path, ...]:
    if primary is None:
        _, all_dirs = discover_downloads_dirs()
        return all_dirs
    p = Path(primary)
    _, all_dirs = discover_downloads_dirs()
    p_norm = _norm_key(p)
    return (p,) + tuple(d for d in all_dirs if _norm_key(d) != p_norm)
