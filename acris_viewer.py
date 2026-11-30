"""
Шаг 0 (ACRIS): скачивание документа через читалку Acordex VTU — как человек.

По словам и скриншоту пользователя (2026-11-23): «буквально тыкаем на дискету
и сразу на OK». В читалке (``DocumentImageView?doc_id=...``, внутри —
DocumentImageVtu) диалог Save открывается с уже выбранным **All**, поэтому
весь ручной сценарий — два клика:

1. дискета (Save) в тулбаре читалки;
2. OK в диалоге Save — браузер качает весь документ PDF в «Загрузки».

Отсюда сценарии сходятся с Ричмондом в одно русло: свежий PDF забирается из
«Загрузок» и дальше обрабатывается общим проходом Шага 0
(``deed_intake.adopt_downloads`` / ``_collect_one``).

Как находятся клики (снимок окна + локальный OCR, как у NYC Portal):

* готовность читалки — по тексту «DOCUMENT ID» и «of N» на снимке;
* дискета — картинка 15×15, OCR её не видит. Тулбар VTU имеет фиксированную
  вёрстку, поэтому клик считается от текстового якоря той же строки:
  центр дискеты = правый край текста «73%» + 134 px (замерено шаблонным
  поиском по настоящему скриншоту пользователя: «73%» кончается на x=291,
  центр дискеты — x=425, y совпадает со строкой тулбара);
* OK — обычный текст диалога. На первом документе кликается по центру его
  OCR-рамки, а смещение от дискеты запоминается. На следующих документах
  после дискеты выдерживается секунда и OK нажимается по запомненной точке
  без промежуточного снимка; если PDF не пошёл, диалог один раз проверяется
  снимком и точка перекалибровывается.

Каждая ступень, кроме откалиброванного быстрого OK, проверяется снимком
после действия; если что-то не нашлось — ``rcclerk.ManualStepNeeded`` со
ссылкой и подсказкой, а не слепой второй клик.
Сеть и Windows здесь подменяются параметрами, поэтому сценарий проверяется
тестами без браузера и без интернета.

Живой прогон 2026-11-23: читалка по прямой ссылке открылась, но вместо
страницы документа показала «HTTP 405 Method Not Allowed» — у браузера не
было серверной сессии поиска (список мы забираем прямым запросом из кода).
Поэтому: страница проверяется на такую ошибку до клика по дискете; при ней
сессия прогревается поиском по участку в браузере (``warmup_url``) и
документ открывается ещё раз, а во время ожидания PDF кадр поглядывается —
та же ошибка при сборке PDF прекращает ожидание досрочно.
"""

from __future__ import annotations

import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import acris
import browser_save
import ocr_pages
import rcclerk

#: Центр дискеты правее правого края текста «73%» на столько пикселей
#: (замер по скриншоту пользователя 2026-11-23, см. docstring модуля).
SAVE_DX_FROM_ZOOM_RIGHT = 134
#: Запасной якорь: центр дискеты правее левого края «of» на столько пикселей.
SAVE_DX_FROM_OF_LEFT = 303
#: После первого успешно найденного диалога Save его OK нажимается без
#: промежуточного снимка: дискета → пауза → клик по запомненному смещению.
FAST_OK_DELAY_SEC = 1.0
#: Если после быстрого OK PDF так и не пошёл, один снимок спасает ситуацию:
#: диалог ещё открыт — OK нажимается уже по свежему OCR.
FAST_OK_GRACE_SEC = 8.0
#: Интервал между проверками экрана во время ожидания скачивания PDF.
PDF_PROBE_INTERVAL_SEC = 8.0
#: Пауза охлаждения при ответе сервера «HTTP 429 Too Many Requests».
DEFAULT_RATE_LIMIT_COOLDOWN_SEC = 30.0
#: Смещение центра OK относительно точки дискеты по размеру окна браузера.
_OK_POINT_CACHE: dict[tuple[str, int, int], tuple[int, int]] = {}
#: Общая пауза охлаждения между живыми документами ACRIS после HTTP 429.
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_UNTIL: float = 0.0
_RATE_LIMIT_STREAK: int = 0

Progress = Callable[[str], None]
StopCheck = Callable[[], bool]


class _ViewerUnavailable(RuntimeError):
    """Снимок/OCR окна недоступны — автоматика дальше небезопасна."""


@dataclass(frozen=True)
class ScreenText:
    """Строка OCR со снимка окна: текст и рамка в координатах снимка."""

    text: str
    box: tuple[int, int, int, int]
    confidence: float = 0.0

    @property
    def center(self) -> tuple[int, int]:
        x0, y0, x1, y1 = self.box
        return (x0 + x1) // 2, (y0 + y1) // 2


def _normalise(text: str) -> str:
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def looks_like_viewer(rows: Sequence[ScreenText]) -> bool:
    """Открылась именно читалка документа: «DOCUMENT ID»/перевод или «of N» + масштаб."""
    joined = " ".join(row.text for row in rows)
    norm = _normalise(joined)
    if "documentid" in norm or "идентификатордокумента" in norm:
        return True
    return bool(re.search(r"\b(?:of|из)\s+\d+", joined, re.IGNORECASE)) and "%" in joined


def _zoom_anchor(rows: Sequence[ScreenText]) -> Optional[ScreenText]:
    """Текст масштаба тулбара («73%») — ближайший текстовый сосед дискеты."""
    candidates = [row for row in rows if re.fullmatch(r"\d{1,3}\s*%", row.text.strip())]
    return min(candidates, key=lambda row: row.box[1]) if candidates else None


def _of_anchor(rows: Sequence[ScreenText]) -> Optional[ScreenText]:
    """Текст «of 13» тулбара — запасной якорь, если масштаб не прочитался."""
    for row in rows:
        if re.search(r"\bof\s+\d+", row.text, re.IGNORECASE):
            return row
    return None


def viewer_page_count(rows: Sequence[ScreenText]) -> Optional[int]:
    """Число страниц документа из тулбара читалки («of 145» / «из 145»)."""
    for row in rows:
        match = re.search(r"\b(?:of|из)\s+(\d{1,5})\b", row.text or "", re.IGNORECASE)
        if match:
            count = int(match.group(1))
            if count > 0:
                return count
    joined = " ".join(row.text for row in rows)
    match = re.search(r"\b(?:of|из)\s+(\d{1,5})\b", joined, re.IGNORECASE)
    if match:
        count = int(match.group(1))
        if count > 0:
            return count
    return None


def save_button_point(rows: Sequence[ScreenText]) -> Optional[tuple[int, int]]:
    """Точка клика по дискете (Save) в координатах снимка окна."""
    zoom = _zoom_anchor(rows)
    if zoom is not None:
        return zoom.box[2] + SAVE_DX_FROM_ZOOM_RIGHT, zoom.center[1]
    anchor = _of_anchor(rows)
    if anchor is not None:
        return anchor.box[0] + SAVE_DX_FROM_OF_LEFT, anchor.center[1]
    return None


def looks_like_save_dialog(rows: Sequence[ScreenText]) -> bool:
    """Диалог Save на экране: есть OK и хотя бы одно из Save/Cancel/All."""
    texts = {_normalise(row.text) for row in rows}
    joined = " ".join(row.text for row in rows)
    has_ok = "ok" in texts
    has_marks = (
        "save" in texts or "cancel" in texts
        or bool(re.search(r"\ball\b", joined, re.IGNORECASE))
    )
    return has_ok and has_marks


def ok_button(rows: Sequence[ScreenText]) -> Optional[ScreenText]:
    """Рамка кнопки OK диалога Save (точный текст, не подстрока)."""
    if not looks_like_save_dialog(rows):
        return None
    return next((row for row in rows if _normalise(row.text) == "ok"), None)


def _ok_cache_key(window: Optional[browser_save.BrowserWindow],
                  bounds: Optional[tuple[int, int, int, int]]) -> Optional[tuple[str, int, int]]:
    if window is None or bounds is None:
        return None
    width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
    if width <= 0 or height <= 0:
        return None
    return (str(getattr(window, "executable", "") or "").lower(), width, height)


def _cached_ok_point(window: Optional[browser_save.BrowserWindow],
                     bounds: Optional[tuple[int, int, int, int]],
                     save_point: tuple[int, int]) -> Optional[tuple[int, int]]:
    """Точка OK, вычисленная из смещения, запомненного на первом диалоге."""
    key = _ok_cache_key(window, bounds)
    if key is None:
        return None
    delta = _OK_POINT_CACHE.get(key)
    if delta is None:
        return None
    point = (save_point[0] + delta[0], save_point[1] + delta[1])
    width, height = key[1], key[2]
    return point if 0 <= point[0] < width and 0 <= point[1] < height else None


def _remember_ok_point(window: Optional[browser_save.BrowserWindow],
                       bounds: Optional[tuple[int, int, int, int]],
                       save_point: tuple[int, int], ok_point: tuple[int, int]) -> None:
    key = _ok_cache_key(window, bounds)
    if key is not None:
        _OK_POINT_CACHE[key] = (ok_point[0] - save_point[0], ok_point[1] - save_point[1])


_HTTP_ERROR_RE = re.compile(
    r"http\s*(?:error\s*)?(?:40[0-9]|429|50[0-9])"
    r"|429\s*too\s*many(?:\s*requests?)?"
    r"|too\s*many\s*requests?"
    r"|\b(?:403|404|405|429|500|502|503|504)\s+"
    r"(?:forbidden|not\s+found|method\s+not\s+allowed|too\s+many|"
    r"internal\s+server|bad\s+gateway|service\s+unavailable|gateway\s+timeout)"
    r"|method\s*not\s*allowed"
    r"|service\s*unavailable"
    r"|bad\s*gateway"
    r"|gateway\s*timeout",
    re.IGNORECASE,
)


def _is_rate_limit_error(error: Optional[str]) -> bool:
    low = str(error or "").lower()
    return "429" in low or "too many request" in low


def _set_rate_limit_cooldown(seconds: float) -> None:
    until = time.monotonic() + max(0.0, float(seconds))
    with _RATE_LIMIT_LOCK:
        global _RATE_LIMIT_UNTIL
        if until > _RATE_LIMIT_UNTIL:
            _RATE_LIMIT_UNTIL = until


def _bump_rate_limit_streak() -> int:
    with _RATE_LIMIT_LOCK:
        global _RATE_LIMIT_STREAK
        _RATE_LIMIT_STREAK += 1
        return _RATE_LIMIT_STREAK


def _clear_rate_limit_streak() -> None:
    with _RATE_LIMIT_LOCK:
        global _RATE_LIMIT_STREAK
        _RATE_LIMIT_STREAK = 0


def _current_rate_limit_streak() -> int:
    with _RATE_LIMIT_LOCK:
        return _RATE_LIMIT_STREAK


def _rate_limit_remaining() -> float:
    with _RATE_LIMIT_LOCK:
        return max(0.0, _RATE_LIMIT_UNTIL - time.monotonic())


def reset_rate_limit_cooldown() -> None:
    with _RATE_LIMIT_LOCK:
        global _RATE_LIMIT_UNTIL, _RATE_LIMIT_STREAK
        _RATE_LIMIT_UNTIL = 0.0
        _RATE_LIMIT_STREAK = 0


def http_error_text(rows: Sequence[ScreenText]) -> Optional[str]:
    """
    Текст серверной ошибки вместо страницы документа («HTTP 405 Method Not
    Allowed», «HTTP 429 Too Many Requests»): тулбар читалки есть, а VTU
    страницу или PDF не отдал. Ищем и по строкам, и по склейке — OCR может
    разрезать или обрезать начало фразы. Голая цифра вроде «405» или «429»
    в тексте самого документа ошибкой не считается.
    """
    for row in rows:
        if _HTTP_ERROR_RE.search(row.text or ""):
            return str(row.text).strip()[:80]
    match = _HTTP_ERROR_RE.search(" ".join(row.text for row in rows))
    return match.group(0)[:80] if match else None


# ---------------------------------------------------------------------------
# Настоящий экран (только Windows): снимок окна + локальный OCR
# ---------------------------------------------------------------------------


def _screen_ocr(image_path: str | Path) -> list[ScreenText]:
    """OCR снимка тем же локальным движком, что и NYC Portal."""
    engine = ocr_pages._engine_or_raise()  # noqa: SLF001 - общий движок проекта
    result = ocr_pages.run_engine(engine, str(image_path))
    if isinstance(result, tuple):
        result = result[0]
    rows: list[ScreenText] = []
    for item in result or []:
        try:
            points, text = item[0], str(item[1]).strip()
            confidence = float(item[2]) if len(item) > 2 else 0.0
            xs = [int(float(point[0])) for point in points]
            ys = [int(float(point[1])) for point in points]
            if text and xs and ys:
                rows.append(ScreenText(text, (min(xs), min(ys), max(xs), max(ys)), confidence))
        except (TypeError, ValueError, IndexError):
            continue
    return rows


def _capture_rows(handle: int) -> list[ScreenText]:
    """Снимок только окна браузера + OCR; окно должно быть передним планом."""
    import tempfile

    from PIL import ImageGrab

    bounds = browser_save.window_bounds(handle)
    if bounds is None:
        raise _ViewerUnavailable("не удалось получить размер окна браузера")
    try:
        with tempfile.TemporaryDirectory(prefix="tsai_acris_view_") as directory:
            path = Path(directory) / "screen.png"
            image = ImageGrab.grab(bbox=bounds, all_screens=True)
            if image.width < 400 or image.height < 300:
                raise _ViewerUnavailable("окно браузера свёрнуто или слишком мало")
            image.save(path, format="PNG")
            return _screen_ocr(path)
    except _ViewerUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - OCR/снимок недоступны: дальше человек
        raise _ViewerUnavailable(f"не удалось прочитать экран браузера: {exc}") from exc


def _focus(handle: int) -> bool:
    return bool(browser_save.foreground(handle))


def _click(handle: int, x: int, y: int) -> bool:
    """Клик внутри переднего окна браузера (browser_save страхует фокус)."""
    if not browser_save.foreground_is_acceptable(handle):
        if not browser_save.foreground(handle):
            return False
    return bool(browser_save.click_browser_window(handle, x, y))


def _pick_window(windows_fn, active_fn) -> Optional[browser_save.BrowserWindow]:
    """Окно поддерживаемого браузера с учётом выбранного приоритетного браузера."""
    try:
        windows = list(windows_fn())
    except Exception:  # noqa: BLE001
        return None
    if not windows:
        return None
    try:
        active = int(active_fn())
    except Exception:  # noqa: BLE001
        active = 0
    return browser_save.pick_browser_window(
        windows, active, remember=(windows_fn is browser_save.list_windows),
    )


_MANUAL_HINT = (
    "Откройте ссылку, дождитесь документа, нажмите дискету (Save) вверху "
    "читалки и сразу OK — «All» уже выбрано, PDF упадёт в «Загрузки»: {url}"
)


def _default_timeout_shot(handle: int, folder: Path) -> str:
    """Аварийный снимок окна читалки при тайм-ауте PDF — «чёрный ящик».

    Как ``CLERK_FAIL_*`` у Клерка: без снимка не видно, что было на экране
    вместо скачивания. Любой сбой снимка — пустой хвост.
    """
    try:
        from nyc_portal import _save_failure_shot

        return _save_failure_shot(handle, folder, prefix="ACRIS_FAIL")
    except Exception:  # noqa: BLE001 - диагностика не ломает остановку
        return ""


def download_pdf_via_viewer(
    url: str,
    destination: str | Path,
    *,
    already_open: bool = False,
    downloads_dir: str | Path | None = None,
    warmup_url: str | None = None,
    open_browser: Optional[Callable[[str], object]] = None,
    windows_fn: Callable[[], list] = browser_save.list_windows,
    active_fn: Callable[[], int] = browser_save.active_window_handle,
    bounds_fn: Callable[[int], Optional[tuple[int, int, int, int]]] = browser_save.window_bounds,
    capture_rows_fn: Optional[Callable[[int], list[ScreenText]]] = None,
    click_fn: Optional[Callable[[int, int, int], bool]] = None,
    focus_fn: Optional[Callable[[int], bool]] = None,
    reload_fn: Optional[Callable[[int], bool]] = None,
    find_pdf_fn: Callable[..., Optional[Path]] = rcclerk.find_new_pdf,
    viewer_wait_sec: float = 90.0,
    dialog_wait_sec: float = 20.0,
    download_wait_sec: float = 45.0,
    fast_ok_delay_sec: float = FAST_OK_DELAY_SEC,
    fast_ok_grace_sec: float = FAST_OK_GRACE_SEC,
    rate_limit_cooldown_sec: float = DEFAULT_RATE_LIMIT_COOLDOWN_SEC,
    max_rate_limit_retries: int = 1,
    poll_sec: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    shot_fn: Optional[Callable[[int, Path], str]] = None,
    fail_dir: str | Path | None = None,
    ui_doctor: Optional[Callable[..., Any]] = None,
) -> tuple[Path, str]:
    """
    Скачивает PDF одного документа читалкой: дискета → OK → «Загрузки».

    Появление PDF ждём ``download_wait_sec`` (по умолчанию 45 с; «долгая
    капча» на странице «Данные» ставит 300). При тайм-ауте в папку назначения
    падает аварийный снимок окна читалки ``ACRIS_FAIL_*.png`` для диагностики.

    ``already_open=True``: читалка уже открыта в браузере (например, кликом
    IMG из результатов поиска — резерв для свежих документов, которых ещё
    нет в NYC Open Data); URL тогда не открываем, а дожидаемся живую
    читалку и дальше работаем как обычно.

    При ``HTTP 429 Too Many Requests`` (как при открытии, так и при сборке PDF
    после OK) программа НЕ жмёт повторно Save/OK вслепую и НЕ тратит
    раунды ИИ-доктора: выдерживает паузу охлаждения и один раз перезагружает
    текущую вкладку (``F5``), а при повторном отказе запоминает паузу для
    следующих документов очереди.

    Возвращает ``(путь, "browser")`` — как ступень лестницы Клерка.
    Не вышло автоматически — ``rcclerk.ManualStepNeeded`` (ссылка + папка
    загрузок внутри): человек дожимает два клика руками, а свежий PDF потом
    забирает ``deed_intake.adopt_downloads``. Остановка — ``DownloadStopped``.
    """
    capture_rows = capture_rows_fn or _capture_rows
    click = click_fn or _click
    focus = focus_fn or _focus
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    watch_dirs = rcclerk.candidate_downloads_dirs(downloads_dir)
    folder = watch_dirs[0]
    extra_dirs_note = f" (а также: {', '.join(str(p) for p in watch_dirs[1:])})" if len(watch_dirs) > 1 else ""
    artifact_dir = Path(fail_dir) if fail_dir is not None else target.parent
    live_cooldown = sleep is time.sleep and monotonic is time.monotonic
    seen_before = rcclerk._pdf_snapshot(watch_dirs)  # noqa: SLF001 - защита от уже лежащих PDF

    def _find_pdf_any(since_ts: float) -> Optional[Path]:
        if find_pdf_fn is rcclerk.find_new_pdf:
            return rcclerk.find_new_pdf(watch_dirs, since=since_ts, ignore_snapshot=seen_before)
        for cand_dir in watch_dirs:
            found_cand = find_pdf_fn(cand_dir, since=since_ts)
            if found_cand is not None:
                return Path(found_cand)
        return None

    def say(message: str) -> None:
        if progress is not None:
            progress(message)

    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise rcclerk.DownloadStopped("остановлено пользователем")

    def sleep_checked(seconds: float) -> None:
        end = monotonic() + max(0.0, float(seconds))
        step = max(0.05, min(float(poll_sec), 0.25))
        while True:
            check_stop()
            rem = end - monotonic()
            if rem <= 0.0:
                break
            sleep(min(rem, step))

    def record_live_cooldown() -> None:
        if live_cooldown:
            streak = _bump_rate_limit_streak()
            factor = min(3, max(1, streak))
            _set_rate_limit_cooldown(max(15.0, float(rate_limit_cooldown_sec)) * factor)

    def manual(message: str, *, reason: str = "") -> rcclerk.ManualStepNeeded:
        return rcclerk.ManualStepNeeded(
            f"{message} " + _MANUAL_HINT.format(url=url),
            url, folder=folder, reason=reason,
        )

    def manual_http_error(error: str) -> rcclerk.ManualStepNeeded:
        if _is_rate_limit_error(error):
            return rcclerk.ManualStepNeeded(
                f"сервер ACRIS временно ограничил частоту запросов ({error}). "
                "Подождите 1–2 минуты или перезагрузите / смените VPN (IP-адрес — при "
                "блокировке сайт ACRIS может также показывать 0 документов в поиске по "
                "участку), обновите страницу документа в браузере (F5), нажмите дискету "
                "(Save) и сразу OK — PDF упадёт в «Загрузки», его подберёт кнопка "
                "«📂 Загрузки» в Шаге 0.",
                url, folder=folder, reason="rate_limit",
            )
        # Прямая ссылка при ошибке сессии (например 405) не поможет и человеку:
        # документ надо открывать из результатов поиска, где у сайта есть сессия.
        return rcclerk.ManualStepNeeded(
            f"сервер читалки не отдал страницу документа ({error}). "
            "Откройте ACRIS, выполните поиск по Block/Lot и откройте документ "
            "значком просмотра из результатов; дождитесь страницы документа, "
            "нажмите дискету (Save) и сразу OK — PDF упадёт в «Загрузки», "
            "его подберёт кнопка «📂 Загрузки» в Шаге 0.",
            url, folder=folder, reason="http_error",
        )

    check_stop()
    if live_cooldown:
        rem = _rate_limit_remaining()
        if rem > 0.5:
            say(f"выдерживаю паузу охлаждения ACRIS после недавнего HTTP 429 (осталось {int(round(rem))} с)…")
            sleep_checked(rem)
    since = time.time() - 1.0

    def wait_for(predicate, timeout: float):
        deadline = monotonic() + max(0.0, float(timeout))
        while True:
            check_stop()
            result = predicate()
            if result:
                return result
            if monotonic() >= deadline:
                return None
            sleep(max(0.05, float(poll_sec)))

    window: Optional[browser_save.BrowserWindow] = None
    probe_state: dict[str, object] = {
        "error_seq": 0,
        "error_hits": 0,
        "last_error": "",
        "saw_rate_limit": False,
    }

    def probe_viewer() -> Optional[list[ScreenText]]:
        """Один снимок окна: строки здоровой читалки; None — рано или битая."""
        nonlocal window
        picked = _pick_window(windows_fn, active_fn)
        if picked is None:
            return None
        window = picked
        if not focus(window.handle):
            return None
        try:
            rows = capture_rows(window.handle)
        except _ViewerUnavailable as exc:
            raise manual(f"автоматика экрана недоступна ({exc}).", reason="viewer_unavailable") from exc
        error = http_error_text(rows)
        if error:
            probe_state["error_seq"] = int(probe_state["error_seq"]) + 1
            probe_state["error_hits"] = int(probe_state["error_hits"]) + 1
            probe_state["last_error"] = error
            if _is_rate_limit_error(error):
                probe_state["saw_rate_limit"] = True
            return None
        if not looks_like_viewer(rows):
            return None
        probe_state["error_seq"] = 0
        return rows

    def wait_healthy() -> Optional[list[ScreenText]]:
        """
        Дождаться живой читалки: два здоровых снимка подряд — открылась;
        если же внутри читалки появилась серверная ошибка (HTTP 429/405/403/503),
        немедленно выходим: VTU сам без перезагрузки страницу не восстановит, а
        ждать «пока фрейм побелеет» и нажимать Save → OK на битом документе
        нельзя.
        """
        probe_state["error_seq"] = 0
        probe_state["error_hits"] = 0
        probe_state["last_error"] = ""
        healthy = 0
        announced = False
        deadline = monotonic() + max(0.0, float(viewer_wait_sec))
        while True:
            check_stop()
            rows = probe_viewer()
            if rows is not None:
                if int(probe_state["error_hits"]) > 0:
                    return None
                healthy += 1
                if healthy >= 2:
                    probe_state["error_hits"] = 0
                    probe_state["last_error"] = ""
                    return rows
            else:
                healthy = 0
                if int(probe_state["error_hits"]) >= 1:
                    if not announced:
                        announced = True
                        say("читалка открылась, но страница документа не загрузилась: "
                            f"«{probe_state['last_error']}»")
                    return None
            if monotonic() >= deadline:
                return None
            sleep(max(0.05, float(poll_sec)))

    def open_and_wait(target_url: str) -> Optional[list[ScreenText]]:
        """Открыть читалку по ссылке и дождаться живой страницы."""
        try:
            (open_browser or browser_save.open_url)(target_url)
        except Exception as exc:  # noqa: BLE001 - браузера может не быть вовсе
            raise manual(f"не удалось открыть браузер ({exc}).", reason="open_failed") from exc
        return wait_healthy()

    def reload_current_tab() -> bool:
        """Обновляет текущую вкладку читалки (F5), не плодя новых вкладок."""
        if window is None:
            return False
        if reload_fn is not None:
            return bool(reload_fn(window.handle))
        if browser_save.available() and focus(window.handle):
            return bool(browser_save.press_named_key("F5"))
        return False

    def screen_has_rows() -> bool:
        """На экране браузера хоть что-то есть — поиск в браузере выполнился."""
        nonlocal window
        picked = _pick_window(windows_fn, active_fn)
        if picked is None:
            return False
        window = picked
        if not focus(window.handle):
            return False
        try:
            return len(capture_rows(window.handle)) >= 3
        except _ViewerUnavailable:
            return False

    def call_ui_doctor(symptom: str, *, goal: str, verify_fn):
        if ui_doctor is None:
            return None
        hwnd = window.handle if window is not None else None
        if hwnd is None:
            picked = _pick_window(windows_fn, active_fn)
            if picked is not None:
                hwnd = picked.handle
        try:
            return ui_doctor(
                stage="acris_viewer",
                item_id=Path(url).name or "acris",
                hwnd=hwnd,
                folder=artifact_dir,
                goal=goal,
                symptom=symptom,
                verify_fn=verify_fn,
            )
        except rcclerk.DownloadStopped:
            raise
        except Exception as exc:  # noqa: BLE001
            if "DoctorStopped" in type(exc).__name__:
                raise rcclerk.DownloadStopped(str(exc) or "остановлено пользователем") from exc
            return None

    def pdf_or_save_dialog():
        found_pdf = _find_pdf_any(since)
        if found_pdf is not None:
            return ("pdf", Path(found_pdf))
        if window is not None and browser_save.available():
            try:
                browser_save.confirm_open_save_dialog(window.handle)
            except Exception:  # noqa: BLE001
                pass
            found_pdf = _find_pdf_any(since)
            if found_pdf is not None:
                return ("pdf", Path(found_pdf))
        if window is not None:
            try:
                current = capture_rows(window.handle)
                ok_row_now = ok_button(current)
                if ok_row_now is not None:
                    return ("ok", ok_row_now)
            except _ViewerUnavailable:
                pass
        return None

    rate_limit_retries_left = max(0, int(max_rate_limit_retries))
    tried_warmup = False
    attempt = 0

    while True:
        check_stop()
        seen_before = rcclerk._pdf_snapshot(watch_dirs)  # noqa: SLF001 - обновляем снимок на попытку
        if attempt == 0:
            if already_open:
                say("читалка уже открыта кликом из результатов — жду живую страницу документа…")
                rows = wait_healthy()
            else:
                say("открываю документ в браузере…")
                rows = open_and_wait(url)
        else:
            say("перезагружаю вкладку читалки после паузы охлаждения…")
            reloaded = reload_current_tab()
            if reloaded:
                sleep_checked(min(1.5, max(0.3, float(poll_sec))))
                rows = wait_healthy()
            elif not already_open:
                rows = open_and_wait(url)
            else:
                rows = wait_healthy()

        if rows is None and _is_rate_limit_error(str(probe_state["last_error"])):
            err_429 = str(probe_state["last_error"])
            if rate_limit_retries_left > 0:
                rate_limit_retries_left -= 1
                say(
                    f"сервер ACRIS временно ограничил запросы ({err_429}) — "
                    f"жду {int(round(rate_limit_cooldown_sec))} с и повторяю один раз"
                )
                sleep_checked(rate_limit_cooldown_sec)
                attempt += 1
                continue
            record_live_cooldown()
            raise manual_http_error(err_429)

        if rows is None and warmup_url and not already_open and not tried_warmup:
            # У браузера не было серверной сессии поиска — VTU показывает
            # HTTP 405 вместо страницы. Прогреваем сессию поиском по этому же
            # участку в браузере и открываем документ ещё раз.
            tried_warmup = True
            say("прогреваю сессию ACRIS поиском по участку в браузере и открываю документ ещё раз…")
            try:
                (open_browser or browser_save.open_url)(warmup_url)
            except Exception:  # noqa: BLE001 - не вышло: ниже честный ручной шаг
                pass
            wait_for(screen_has_rows, 25.0)
            rows = open_and_wait(url)
            if rows is None and _is_rate_limit_error(str(probe_state["last_error"])):
                err_429 = str(probe_state["last_error"])
                if rate_limit_retries_left > 0:
                    rate_limit_retries_left -= 1
                    say(
                        f"сервер ACRIS временно ограничил запросы ({err_429}) — "
                        f"жду {int(round(rate_limit_cooldown_sec))} с и повторяю один раз"
                    )
                    sleep_checked(rate_limit_cooldown_sec)
                    attempt += 1
                    continue
                record_live_cooldown()
                raise manual_http_error(err_429)

        if (not rows or window is None) and ui_doctor is not None \
                and not _is_rate_limit_error(str(probe_state["last_error"])) \
                and not bool(probe_state.get("saw_rate_limit")):
            doc_res = call_ui_doctor(
                symptom=(
                    f"читалка показала ошибку ({probe_state['last_error']})"
                    if probe_state["last_error"]
                    else "читалка ACRIS не загрузилась за отведённое время"
                ),
                goal=(
                    "Открыть живую читалку ACRIS в окне браузера (должны отображаться DOCUMENT ID, "
                    "масштаб документа и дискета Save, без баннеров или HTTP-ошибок). "
                    "Если на странице видна ошибка HTTP 429 Too Many Requests или отказ сервера, "
                    "вернуть status='give_up' с give_up_reason='http_429_rate_limit'."
                ),
                verify_fn=probe_viewer,
            )
            if doc_res is not None and getattr(doc_res, "resolved", False) and getattr(doc_res, "verify_result", None):
                rows = doc_res.verify_result
            elif doc_res is not None and getattr(doc_res, "acted", False):
                rows = wait_for(probe_viewer, 10.0) or rows
        if not rows or window is None:
            if probe_state["last_error"]:
                if _is_rate_limit_error(str(probe_state["last_error"])):
                    record_live_cooldown()
                raise manual_http_error(str(probe_state["last_error"]))
            raise manual("читалка ACRIS не открылась за отведённое время.", reason="viewer_timeout")
        say("читалка открылась — нажимаю дискету (Save)")

        bounds = bounds_fn(window.handle)
        point = save_button_point(rows)
        clicked_save = bool(
            bounds is not None and point is not None
            and click(window.handle, bounds[0] + point[0], bounds[1] + point[1])
        )
        fast_ok_deadline: Optional[float] = None
        skip_save_dialog = False
        if not clicked_save:
            if ui_doctor is not None:
                doc_res = call_ui_doctor(
                    symptom=(
                        "не нашёл на экране тулбар читалки с дискетой."
                        if (bounds is None or point is None)
                        else "не удалось нажать дискету в окне браузера."
                    ),
                    goal="Нажать кнопку дискеты (Save) в читалке ACRIS и подтвердить сохранение (OK), чтобы скачать PDF в «Загрузки».",
                    verify_fn=pdf_or_save_dialog,
                )
                verified = getattr(doc_res, "verify_result", None) if doc_res is not None else None
                if getattr(doc_res, "resolved", False) and isinstance(verified, tuple):
                    if verified[0] == "pdf":
                        shutil.copyfile(verified[1], target)
                        say(f"файл взят из загрузок (после ИИ-доктора): {Path(verified[1]).name}")
                        return target, "browser"
                    if verified[0] == "ok":
                        clicked_save = True
                        skip_save_dialog = False
                elif doc_res is not None and getattr(doc_res, "acted", False):
                    clicked_save = True
            if not clicked_save:
                if bounds is None or point is None:
                    raise manual("не нашёл на экране тулбар читалки с дискетой.", reason="save_toolbar")
                raise manual("не удалось нажать дискету в окне браузера.", reason="save_toolbar")

        def dialog_ok() -> Optional[ScreenText]:
            try:
                current = capture_rows(window.handle)  # type: ignore[union-attr]
            except _ViewerUnavailable as exc:
                raise manual(f"автоматика экрана недоступна ({exc}).", reason="viewer_unavailable") from exc
            return ok_button(current)

        # Быстрый путь после первого документа: место OK уже вычислено по первому
        # проходу. Не делаем снимок и OCR между дискетой и OK — просто выдерживаем
        # секунду, как предложил пользователь, и нажимаем запомненную точку.
        if bounds is not None and point is not None and _cached_ok_point(window, bounds, point) is not None:
            say("диалог Save уже калиброван — через секунду нажимаю OK без промежуточного снимка")
            check_stop()
            sleep(max(0.0, float(fast_ok_delay_sec)))
            check_stop()
            ok_bounds = bounds_fn(window.handle)
            fast_point = _cached_ok_point(window, ok_bounds, point)
            if ok_bounds is not None and fast_point is not None and click(
                    window.handle, ok_bounds[0] + fast_point[0], ok_bounds[1] + fast_point[1]):
                fast_ok_deadline = monotonic() + max(0.0, float(fast_ok_grace_sec))
            else:
                say("быстрое нажатие OK не подтвердилось — проверяю диалог Save по снимку")

        if fast_ok_deadline is None:
            ok_row = wait_for(dialog_ok, dialog_wait_sec)
            if ok_row is None and ui_doctor is not None:
                doc_res = call_ui_doctor(
                    symptom="диалог Save после нажатия дискеты не появился.",
                    goal="Сохранить документ из читалки ACRIS (нажать Save/дискету и подтвердить OK), чтобы PDF попал в «Загрузки».",
                    verify_fn=pdf_or_save_dialog,
                )
                verified = getattr(doc_res, "verify_result", None) if doc_res is not None else None
                if getattr(doc_res, "resolved", False) and isinstance(verified, tuple):
                    if verified[0] == "pdf":
                        shutil.copyfile(verified[1], target)
                        say(f"файл взят из загрузок (после ИИ-доктора): {Path(verified[1]).name}")
                        return target, "browser"
                    if verified[0] == "ok":
                        ok_row = verified[1]
                elif doc_res is not None and getattr(doc_res, "acted", False):
                    # Доктор уже нажал OK / запустил скачивание — пропускаем ошибку диалога и идём ждать PDF
                    skip_save_dialog = True
            if ok_row is None and not skip_save_dialog:
                raise manual("диалог Save после дискеты не появился.", reason="save_dialog")
            if ok_row is not None:
                say("диалог Save на месте — нажимаю OK (All уже выбрано)")
                ok_bounds = bounds_fn(window.handle)
                if ok_bounds is None:
                    raise manual("окно браузера изменилось перед нажатием OK.", reason="save_dialog")
                if point is not None:
                    _remember_ok_point(window, ok_bounds, point, ok_row.center)
                ocx, ocy = ok_row.center
                if not click(window.handle, ok_bounds[0] + ocx, ok_bounds[1] + ocy):
                    raise manual("не удалось нажать OK в диалоге Save.", reason="save_dialog")
        # Отсечка для «Загрузок» ставится после OK, а не до открытия читалки:
        # PDF предыдущего документа, оставшийся в папке, не должен приниматься
        # за результат этого клика. Секундный запас — на расхождение часов ФС.
        since = time.time() - 1.0
        doc_pages = viewer_page_count(rows)
        effective_download_wait = max(0.0, float(download_wait_sec))
        if doc_pages is not None and doc_pages > 25:
            scaled_wait = min(300.0, effective_download_wait + float(doc_pages - 20) * 1.5)
            if scaled_wait > effective_download_wait + 1.0:
                effective_download_wait = scaled_wait
                say(
                    f"документ большой ({doc_pages} стр.) — увеличиваю ожидание PDF до "
                    f"{int(round(effective_download_wait))} с"
                )
        say(f"жду, пока PDF упадёт в «{folder}»{extra_dirs_note}…")

        found: Optional[Path] = None
        retry_429_error = ""
        download_deadline = monotonic() + effective_download_wait
        active_grace_cap = download_deadline + 120.0
        announced_active_download = False
        next_probe = monotonic() + PDF_PROBE_INTERVAL_SEC
        seen_save_dialogs: set[int] = set()
        while found is None:
            check_stop()
            found = _find_pdf_any(since)
            if found is not None:
                break
            now = monotonic()
            if now >= download_deadline:
                if now < active_grace_cap and rcclerk.has_active_download(watch_dirs, since=since):
                    if not announced_active_download:
                        announced_active_download = True
                        say("браузер ещё докачивает PDF в «Загрузки» — жду завершения…")
                    download_deadline = min(active_grace_cap, now + 5.0)
                else:
                    break
            if window is not None and browser_save.available():
                dlg_res = browser_save.confirm_open_save_dialog(
                    window.handle, seen_dialogs=seen_save_dialogs,
                )
                if dlg_res == "confirmed":
                    say("браузер открыл «Сохранить как» — подтверждаю сохранение PDF в Загрузки")
                elif dlg_res == "webpage_cancelled":
                    raise manual(
                        browser_save.last_save_note()
                        or "браузер открыл «Сохранение» веб-страницы вместо PDF.",
                        reason="webpage_save",
                    )
            now = monotonic()
            if fast_ok_deadline is not None and now >= fast_ok_deadline:
                # Быстрый клик не дал PDF за короткий срок. Это не промежуточная
                # проверка на успешном пути, а спасение: если диалог всё ещё открыт,
                # значит запомненная точка устарела — нажимаем OK по свежему снимку
                # и заодно перекалибровываем её для следующих документов.
                fast_ok_deadline = None
                try:
                    current = capture_rows(window.handle)  # type: ignore[union-attr]
                except _ViewerUnavailable:
                    current = []
                error = http_error_text(current)
                if error:
                    if _is_rate_limit_error(error):
                        probe_state["saw_rate_limit"] = True
                    if _is_rate_limit_error(error) and rate_limit_retries_left > 0:
                        retry_429_error = error
                        break
                    if _is_rate_limit_error(error):
                        record_live_cooldown()
                    raise manual_http_error(error)
                rescue = ok_button(current)
                if rescue is not None:
                    say("PDF после быстрого OK не пошёл — диалог Save ещё открыт, нажимаю OK по снимку")
                    rescue_bounds = bounds_fn(window.handle)  # type: ignore[union-attr]
                    if rescue_bounds is None:
                        raise manual("окно браузера изменилось перед повторным нажатием OK.")
                    _remember_ok_point(window, rescue_bounds, point, rescue.center)
                    rcx, rcy = rescue.center
                    if not click(window.handle, rescue_bounds[0] + rcx, rescue_bounds[1] + rcy):  # type: ignore[union-attr]
                        raise manual("не удалось нажать OK в диалоге Save.")
                next_probe = monotonic() + PDF_PROBE_INTERVAL_SEC
            elif window is not None and now >= next_probe:
                try:
                    current = capture_rows(window.handle)
                except _ViewerUnavailable:
                    current = []
                next_probe = monotonic() + PDF_PROBE_INTERVAL_SEC
                error = http_error_text(current)
                if error:
                    if _is_rate_limit_error(error):
                        probe_state["saw_rate_limit"] = True
                    if _is_rate_limit_error(error) and rate_limit_retries_left > 0:
                        retry_429_error = error
                        break
                    if _is_rate_limit_error(error):
                        record_live_cooldown()
                    raise manual_http_error(error)
            # Папка загрузок проверяется чаще, чем экран: это дешёвая файловая
            # проверка, а снимок+OCR здесь не нужны.
            sleep(max(0.05, min(float(poll_sec), 0.25)))

        if found is None and not retry_429_error and window is not None:
            try:
                final_rows = capture_rows(window.handle)
            except _ViewerUnavailable:
                final_rows = []
            final_error = http_error_text(final_rows)
            if final_error:
                if _is_rate_limit_error(final_error):
                    probe_state["saw_rate_limit"] = True
                if _is_rate_limit_error(final_error) and rate_limit_retries_left > 0:
                    retry_429_error = final_error
                else:
                    if _is_rate_limit_error(final_error):
                        record_live_cooldown()
                    raise manual_http_error(final_error)

        if retry_429_error:
            rate_limit_retries_left -= 1
            say(
                f"сервер ACRIS ограничил выдачу PDF ({retry_429_error}) — "
                f"жду {int(round(rate_limit_cooldown_sec))} с и повторяю сохранение"
            )
            sleep_checked(rate_limit_cooldown_sec)
            attempt += 1
            continue

        if found is None and bool(probe_state.get("saw_rate_limit")):
            record_live_cooldown()
            raise manual_http_error(str(probe_state.get("last_error") or "HTTP 429 Too Many Requests"))

        if found is None and ui_doctor is not None:
            doc_res = call_ui_doctor(
                symptom=f"после нажатия OK PDF не появился в «{folder}»{extra_dirs_note} за {int(effective_download_wait)} с.",
                goal=(
                    "Довести сохранение PDF документа ACRIS до скачивания в «Загрузки» "
                    "(подтвердить диалог сохранения, нажать OK или разрешить загрузку). "
                    "ВАЖНО: если поверх документа появилась надпись «HTTP 429 Too Many Requests» "
                    "или другая HTTP-ошибка (403/405/503), НЕ нажимайте Save или OK — это "
                    "усугубляет блокировку! Верните status='give_up', give_up_reason='http_429_rate_limit'."
                ),
                verify_fn=lambda: _find_pdf_any(since),
            )
            if doc_res is not None and getattr(doc_res, "resolved", False) and getattr(doc_res, "verify_result", None):
                found = Path(doc_res.verify_result)
            elif doc_res is not None and getattr(doc_res, "acted", False):
                found = wait_for(lambda: _find_pdf_any(since), 8.0)
            if found is None:
                give_reason = str(getattr(doc_res, "give_up_reason", "") or "").lower()
                if "429" in give_reason or "rate" in give_reason:
                    record_live_cooldown()
                    raise manual_http_error("HTTP 429 Too Many Requests")
                if window is not None:
                    try:
                        post_doc_err = http_error_text(capture_rows(window.handle))
                    except _ViewerUnavailable:
                        post_doc_err = None
                    if post_doc_err:
                        if _is_rate_limit_error(post_doc_err):
                            record_live_cooldown()
                        raise manual_http_error(post_doc_err)

        if found is None:
            # Аварийный снимок окна читалки в папку задания — почему PDF нет,
            # из одного текста не понять (см. CLERK_FAIL у Клерка).
            shot = ""
            if window is not None:
                try:
                    shot = (shot_fn or _default_timeout_shot)(window.handle, artifact_dir)
                except Exception:  # noqa: BLE001 - диагностика не ломает остановку
                    shot = ""
            if windows_fn is browser_save.list_windows and browser_save.available():
                try:
                    browser_save.dismiss_stale_save_dialogs()
                except Exception:  # noqa: BLE001
                    pass
            raise manual(
                f"PDF не появился в «{folder}»{extra_dirs_note} за {int(effective_download_wait)} с.{shot}",
                reason="download_timeout",
            )
        _clear_rate_limit_streak()
        shutil.copyfile(found, target)
        if windows_fn is browser_save.list_windows and browser_save.available():
            try:
                browser_save.dismiss_stale_save_dialogs()
            except Exception:  # noqa: BLE001
                pass
        say(f"файл взят из загрузок: {Path(found).name}")
        return target, "browser"


def download_row_pdf(
    row: acris.AcrisRow,
    destination: str | Path,
    **kwargs,
) -> tuple[Path, str]:
    """
    PDF документа по строке результатов: при необходимости сначала получает
    ``document_id`` по CRFN через NYC Open Data, затем — читалка в браузере.
    """
    if not row.document_id:
        row.document_id = acris.fetch_document_id(row.crfn)
    return download_pdf_via_viewer(row.image_url, destination, **kwargs)
