"""
Шаг 0: ACRIS в настоящем браузере — основа запасного пути (поиск → список → клик IMG).

Зачем:
1) Свежие документы: ``document_id`` программа получает по CRFN из NYC Open Data,
   а тот отстаёт на недели — прямой ссылки без Open Data нет.
2) Отказы прямой читалки (HTTP 405 Method Not Allowed, пустая читалка или
   сбой холодной сессии без поиска): при открытии через общий список ACRIS
   у браузера уже есть живая серверная ASP.NET-сессия поиска.

Модуль работает только через экран, локальный OCR и самопроверки:
форма поиска по BBL → выбор района/Block/Lot → Search → при необходимости
переключение «Max Rows → 99», прокрутка Page Down и переход «next» →
поиск строки документа (по CRFN, по Reel/Pg/File или по дате и типу для
старых документов без CRFN) → клик ``IMG`` в найденной строке.
Дальше PDF скачивает существующая автоматика читалки (``acris_viewer`` с
``already_open=True``).

Каждый сбой оставляет снимок «чёрного ящика» ``PORTAL_FAIL_*.png`` в папку
задания (если её передали), а при ``HTTP 429 Too Many Requests`` модуль сразу
останавливается, не накручивая повторные запросы.
"""

from __future__ import annotations

import os
import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import acris
import acris_viewer
import browser_save
import rcclerk

#: Форма поиска по BBL — та же, что открывает человек.
FORM_URL = f"{acris.BASE_URL}/DS/DocumentSearch/BBL"

VK_PRIOR = getattr(browser_save, "VK_PRIOR", 0x21)
VK_NEXT = getattr(browser_save, "VK_NEXT", 0x22)
VK_END = getattr(browser_save, "VK_END", 0x23)
VK_HOME = getattr(browser_save, "VK_HOME", 0x24)
VK_MENU = getattr(browser_save, "VK_MENU", 0x12)  # Alt
VK_LEFT = getattr(browser_save, "VK_LEFT", 0x25)

#: Заголовки пустой новой вкладки (как у портала: печатаем только в пустую).
NEW_TAB_TITLE_MARKS = browser_save.NEW_TAB_TITLE_MARKS

#: Порядок пунктов в реальном ``<select name="borough">`` на форме ACRIS BBL:
#: Select Borough (0) → BRONX (1) → BROOKLYN (2) → MANHATTAN (3) → QUEENS (4) → STATEN ISLAND (5).
_BOROUGH_DROPDOWN_INDEX: dict[int, int] = {
    1: 3,  # MANHATTAN / NEW YORK
    2: 1,  # BRONX
    3: 2,  # BROOKLYN / KINGS
    4: 4,  # QUEENS
    5: 5,  # STATEN ISLAND / RICHMOND
}

_BOROUGH_CRITERIA_MARKS: dict[int, tuple[str, ...]] = {
    1: ("manhattan", "new york"),
    2: ("bronx",),
    3: ("brooklyn", "kings"),
    4: ("queens",),
    5: ("staten", "richmond"),
}


def borough_dropdown_steps(borough_code: int) -> int:
    """Количество нажатий ``Down`` от верхнего пункта ``Select Borough`` на форме ACRIS."""
    code = int(borough_code)
    return _BOROUGH_DROPDOWN_INDEX.get(code, max(0, code - 1))

Progress = Callable[[str], None]
StopCheck = Callable[[], bool]
Rows = Sequence[acris_viewer.ScreenText]

_RECORDS_RE = re.compile(r"(?:records|запис\w*)\s+(\d+)\s*[-–—]\s*(\d+)", re.IGNORECASE)
_Y_BAND_TOLERANCE_PX = 16


class AcrisBrowserError(RuntimeError):
    """Браузерный резерв ACRIS не смог открыть документ."""

    def __init__(self, message: str, *, rate_limited: bool = False):
        super().__init__(message)
        self.rate_limited = bool(rate_limited)


def _norm(text: object) -> str:
    return "".join(char for char in str(text or "").lower() if char.isalnum())


def _digits(text: object) -> str:
    return "".join(char for char in str(text or "") if char.isdigit())


def _find(rows: Rows, needle: str) -> Optional[acris_viewer.ScreenText]:
    target = _norm(needle)
    return next((row for row in rows if target in _norm(row.text)), None)


def _find_exact(rows: Rows, text: str) -> Optional[acris_viewer.ScreenText]:
    target = _norm(text)
    return next((row for row in rows if _norm(row.text) == target), None)


def _row_with_crfn(rows: Rows, crfn: str) -> Optional[acris_viewer.ScreenText]:
    target = _digits(crfn)
    if not target:
        return None
    for row in rows:
        if _digits(row.text) == target:
            return row
    if len(target) >= 10:
        for row in rows:
            if target in _digits(row.text):
                return row
    return None


def _coerce_date(value: date | datetime | str | None) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return acris._parse_date(str(value))  # noqa: SLF001 - общий парсер дат ACRIS


def _group_visual_rows(rows: Rows, *, y_tolerance: int = _Y_BAND_TOLERANCE_PX) -> list[list[acris_viewer.ScreenText]]:
    """Группирует OCR-блоки в горизонтальные строки таблицы (слева направо)."""
    ordered = sorted(rows, key=lambda item: (item.center[1], item.box[0]))
    bands: list[list[acris_viewer.ScreenText]] = []
    band_ys: list[int] = []
    for item in ordered:
        cy = item.center[1]
        if not bands or abs(cy - band_ys[-1]) > y_tolerance:
            bands.append([item])
            band_ys.append(cy)
        else:
            bands[-1].append(item)
    for band in bands:
        band.sort(key=lambda item: item.box[0])
    return bands


def _table_header_y(bands: Sequence[Sequence[acris_viewer.ScreenText]]) -> Optional[int]:
    """Нижняя граница шапки таблицы результатов ACRIS (если шапка попала в кадр)."""
    for band in bands:
        joined = " ".join(item.text for item in band).lower()
        norm = _norm(joined)
        has_doc_type = "documenttype" in norm or "doctype" in norm or "типдокумента" in norm
        has_other_col = any(
            mark in norm for mark in ("crfn", "docdate", "reelpg", "recorded", "pages")
        )
        if has_doc_type and has_other_col:
            return max(item.box[3] for item in band)
    return None


def _is_chrome_or_criteria_band(band: Sequence[acris_viewer.ScreenText]) -> bool:
    """Отсекает шапку сайта, панель критериев поиска и строку Records/Max Rows."""
    joined = " ".join(item.text for item in band).lower()
    if any(
        mark in joined
        for mark in (
            "current search criteria",
            "search results by",
            "office of the city register",
            "department of finance",
            "borough:",
            "date range:",
            "document class:",
            "max rows",
            "new bbl search",
            "view tax map",
            "print index",
            "search options",
        )
    ):
        return True
    if _RECORDS_RE.search(joined):
        return True
    norm = _norm(joined)
    if "documenttype" in norm and any(k in norm for k in ("crfn", "docdate", "recorded", "pages")):
        return True
    return False


def _extract_dates_from_band(band: Sequence[acris_viewer.ScreenText]) -> list[date]:
    dates: list[date] = []
    for item in band:
        parsed = acris._parse_date(item.text)  # noqa: SLF001
        if parsed is not None and parsed not in dates:
            dates.append(parsed)
    return dates


def _band_matches_doc_type(band: Sequence[acris_viewer.ScreenText], doc_type: str) -> bool:
    raw_type = str(doc_type or "").strip()
    if not raw_type:
        return False
    norm_target = _norm(raw_type)
    target_kind = rcclerk.classify_document(raw_type)
    for item in band:
        norm_item = _norm(item.text)
        if norm_target and norm_target in norm_item:
            return True
        if norm_target == "deedo" and "deed" in norm_item:
            return True
        if target_kind in (rcclerk.KIND_DEED, rcclerk.KIND_MORTGAGE):
            if rcclerk.classify_document(item.text) == target_kind:
                return True
    joined = " ".join(item.text for item in band)
    if target_kind in (rcclerk.KIND_DEED, rcclerk.KIND_MORTGAGE):
        return rcclerk.classify_document(joined) == target_kind
    return bool(norm_target and norm_target in _norm(joined))


def find_document_band(
    rows: Rows,
    *,
    crfn: str = "",
    reel_pg_file: str = "",
    doc_type: str = "",
    doc_date: date | datetime | str | None = None,
    recorded_date: date | datetime | str | None = None,
) -> Optional[tuple[acris_viewer.ScreenText, list[acris_viewer.ScreenText]]]:
    """
    Находит строку нужного документа на снимке результатов ACRIS.

    Приоритет:
    1. Точный CRFN (2003+ документы).
    2. Reel/Pg/File (старые документы до 2003 года, у которых CRFN пуст).
    3. Дата + тип документа (для старых FT_-документов из NYC Open Data,
       где известен ``doc_type`` и ``doc_date`` / ``recorded``, но нет CRFN).
    """
    bands = _group_visual_rows(rows)
    header_y = _table_header_y(bands)
    data_bands = [
        band for band in bands
        if not _is_chrome_or_criteria_band(band)
        and (header_y is None or band[0].center[1] > header_y)
    ]

    target_crfn = _digits(crfn)
    if target_crfn:
        for band in data_bands:
            for item in band:
                if _digits(item.text) == target_crfn:
                    return item, band
        if len(target_crfn) >= 10:
            for band in data_bands:
                for item in band:
                    if target_crfn in _digits(item.text):
                        return item, band

    reel_tokens = re.findall(r"\d+", str(reel_pg_file or ""))
    reel_joined = "".join(reel_tokens)
    usable_reel = bool(
        reel_tokens
        and sum(len(tok) for tok in reel_tokens) >= 4
        and (len(reel_tokens) >= 2 or len(reel_joined) >= 6)
    )
    if usable_reel:
        for band in data_bands:
            band_text = " ".join(item.text for item in band)
            band_tokens = re.findall(r"\d+", band_text)
            if all(tok in band_tokens for tok in reel_tokens):
                return band[0], band
            if len(reel_joined) >= 6 and reel_joined in "".join(band_tokens):
                return band[0], band

    target_date = _coerce_date(doc_date)
    target_rec = _coerce_date(recorded_date)
    wanted_dates = [d for d in (target_date, target_rec) if d is not None]
    if not target_crfn and not usable_reel and wanted_dates and str(doc_type or "").strip():
        norm_type = _norm(doc_type)
        scored: list[tuple[tuple[int, int], acris_viewer.ScreenText, list[acris_viewer.ScreenText]]] = []
        for band in data_bands:
            band_dates = _extract_dates_from_band(band)
            if not any(d in band_dates for d in wanted_dates) or not _band_matches_doc_type(band, doc_type):
                continue
            date_score = (
                2
                if (target_date is not None and target_rec is not None and target_date in band_dates and target_rec in band_dates)
                else 1
            )
            exact_type_score = 1 if any(_norm(item.text) == norm_type for item in band) else 0
            scored.append(((date_score, exact_type_score), band[0], band))
        if scored:
            scored.sort(key=lambda entry: entry[0], reverse=True)
            return scored[0][1], scored[0][2]

    return None


def estimate_img_column_x(rows: Rows) -> Optional[tuple[int, int]]:
    """
    Оценивает X-координаты кнопки ``IMG`` (основную и чуть правее) по видимым
    строкам или заголовку ``View`` до прокрутки вниз.
    """
    img_xs = [
        item.center[0]
        for item in rows
        if _norm(item.text) == "img"
        or (re.search(r"\bimg\b", item.text, re.IGNORECASE) and "det" not in _norm(item.text))
    ]
    if img_xs:
        img_xs.sort()
        mid = img_xs[len(img_xs) // 2]
        return mid, mid + 10

    det_img = [
        item for item in rows
        if re.search(r"\bdet\b.*\bimg\b", item.text, re.IGNORECASE)
    ]
    if det_img:
        item = det_img[0]
        width = max(20, item.box[2] - item.box[0])
        return item.box[0] + int(width * 0.78), item.box[0] + int(width * 0.90)

    det_xs = [item.box[2] for item in rows if _norm(item.text) == "det"]
    if det_xs:
        det_xs.sort()
        mid = det_xs[len(det_xs) // 2]
        return mid + 18, mid + 32

    view_hdr = next((item for item in rows if _norm(item.text) == "view"), None)
    if view_hdr is not None:
        return view_hdr.center[0] + 14, view_hdr.box[2] + 6

    return None


def img_click_points(
    rows: Rows,
    target_item: acris_viewer.ScreenText,
    band: Sequence[acris_viewer.ScreenText],
    *,
    fallback_img_xs: Optional[tuple[int, int]] = None,
) -> list[tuple[int, int]]:
    """
    Координаты клика по кнопке IMG найденной строки (в координатах окна).

    Порядок определения:
    1) явный токен ``IMG`` / ``DET IMG`` / ``DET`` в этой же строке;
    2) X-координата колонки ``IMG`` / ``DET`` / заголовка ``View`` из других
       строк этой же таблицы + Y найденной строки (критично для старых строк,
       где пустая ячейка CRFN сдвинула бы ``box[0]`` далеко вправо);
    3) запомненная X-координата ``fallback_img_xs`` с верхнего экрана (если
       после ``Page Down`` шапка ``View`` уехала за экран и кнопки не прочитались);
    4) классический сдвиг влево от левого края найденной строки.
    """
    row_y = target_item.center[1]
    for item in band:
        norm = _norm(item.text)
        if norm == "img" or (re.search(r"\bimg\b", item.text, re.IGNORECASE) and "det" not in norm):
            return [item.center, (item.center[0] + 10, row_y)]
    for item in band:
        if re.search(r"\bdet\b.*\bimg\b", item.text, re.IGNORECASE):
            width = max(20, item.box[2] - item.box[0])
            return [
                (item.box[0] + int(width * 0.78), item.center[1]),
                (item.box[0] + int(width * 0.90), item.center[1]),
            ]
    for item in band:
        if _norm(item.text) == "det":
            return [(item.box[2] + 18, item.center[1]), (item.box[2] + 32, item.center[1])]

    col_xs = estimate_img_column_x(rows) or fallback_img_xs
    if col_xs is not None:
        return [(col_xs[0], row_y), (col_xs[1], row_y)]

    left_item = band[0] if band else target_item
    return [(left_item.box[0] - 30, row_y), (left_item.box[0] - 8, row_y)]


def _is_acris_blocked_screen(rows: Rows) -> bool:
    joined = " ".join(row.text for row in rows).lower()
    return any(mark in joined for mark in acris.BLOCKED_MARKS)


def _records_range(rows: Rows) -> Optional[tuple[int, int]]:
    joined = " ".join(row.text for row in rows)
    match = _RECORDS_RE.search(joined)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _results_screen_ready(rows: Rows) -> bool:
    if acris_viewer.http_error_text(rows) or _is_acris_blocked_screen(rows):
        return True
    if _find(rows, "No Records") is not None:
        return True
    if _records_range(rows) is not None:
        return True
    if _find(rows, "Search Results") is not None or _find(rows, "Max Rows") is not None:
        return True
    bands = _group_visual_rows(rows)
    if _table_header_y(bands) is not None:
        return True
    return False


def _screen_signature(rows: Rows) -> tuple[tuple[str, tuple[int, int, int, int]], ...]:
    return tuple((row.text, row.box) for row in rows)


def _max_rows_dropdown_point(rows: Rows, max_rows_label: acris_viewer.ScreenText) -> tuple[int, int]:
    """Точка клика по выпадающему списку ``Max Rows`` справа от его подписи."""
    y = max_rows_label.center[1]
    if re.search(r"(?:10|25|50|99)\s*$", max_rows_label.text or ""):
        return max(max_rows_label.box[0] + 10, max_rows_label.box[2] - 14), y
    same_band = [
        item for item in rows
        if abs(item.center[1] - y) <= _Y_BAND_TOLERANCE_PX
        and item.box[0] > max_rows_label.box[2] - 4
        and _digits(item.text) in {"10", "25", "50", "99"}
    ]
    if same_band:
        nearest = min(same_band, key=lambda item: item.box[0])
        return nearest.center
    return max_rows_label.box[2] + 28, y


def _max_rows_already_99(rows: Rows, max_rows_label: acris_viewer.ScreenText) -> bool:
    if re.search(r"\b99\s*$", max_rows_label.text or ""):
        return True
    y = max_rows_label.center[1]
    return any(
        abs(item.center[1] - y) <= _Y_BAND_TOLERANCE_PX
        and item.box[0] > max_rows_label.box[2] - 4
        and _digits(item.text) == "99"
        for item in rows
    )


def _borough_select_point(rows: Rows, label: acris_viewer.ScreenText) -> tuple[int, int]:
    """Точка клика по выпадающему списку ``<select name="borough">`` под подписью."""
    below = [
        item for item in rows
        if item is not label
        and 8 <= (item.center[1] - label.center[1]) <= 50
        and item.box[0] < label.box[2] + 60
        and item.box[2] > label.box[0] - 20
        and any(
            mark in item.text.lower()
            for mark in ("select borough", "bronx", "brooklyn", "manhattan", "queens", "staten")
        )
    ]
    if below:
        nearest = min(below, key=lambda item: item.center[1])
        return nearest.center
    width = max(40, label.box[2] - label.box[0])
    height = max(14, label.box[3] - label.box[1])
    return label.box[0] + min(80, max(30, width // 2)), label.box[3] + max(12, round(height * 0.75))


def _input_below_label_point(
    label: acris_viewer.ScreenText,
    *,
    max_x_offset: int = 50,
) -> tuple[int, int]:
    """Точка клика в ``<input>``, расположенный под подписью (реальная вёрстка ACRIS BBL)."""
    width = max(40, label.box[2] - label.box[0])
    height = max(14, label.box[3] - label.box[1])
    x = label.box[0] + min(max_x_offset, max(24, width // 2))
    y = label.box[3] + max(12, round(height * 0.75))
    return x, y


def _search_button_point(rows: Rows) -> Optional[tuple[int, int]]:
    """Находит кнопку ``Search`` (включая склейку OCR вроде ``Search Clear``)."""
    exact = _find_exact(rows, "Search")
    if exact is not None:
        return exact.center
    for item in rows:
        low = str(item.text or "").strip().lower()
        if re.fullmatch(r"search\s+clear", low) or low.startswith("search ") and "clear" in low:
            width = max(30, item.box[2] - item.box[0])
            return item.box[0] + max(18, width // 4), item.center[1]
    return None


def _bbl_form_validation_prompt(rows: Rows) -> str:
    """Recognize native JavaScript validation alerts on the ACRIS BBL form."""
    joined = _norm(" ".join(str(row.text or "") for row in rows))
    for marker, message in (
        ("pleaseenterlot", "Please enter Lot."),
        ("pleaseenterblock", "Please enter Block."),
        ("pleaseselectborough", "Please select Borough."),
        ("pleaseenterborough", "Please enter Borough."),
        ("pleaseenterunit", "Please enter Unit."),
    ):
        if marker in joined:
            return message
    return ""


def _has_explicit_search_criteria(rows: Rows) -> bool:
    """Whether the OCR screen contains ACRIS's current-search-criteria heading."""
    return _find(rows, "Current Search Criteria") is not None


def results_match_bbl(rows: Rows, borough_code: int, block: int, lot: int) -> bool:
    """
    Проверяет, что на экране уже открыта страница результатов ACRIS именно
    для указанных ``(borough_code, block, lot)``.
    """
    if not rows or not _results_screen_ready(rows):
        return False
    if acris_viewer.http_error_text(rows) or _is_acris_blocked_screen(rows):
        return False
    joined = " ".join(item.text for item in rows)
    low = joined.lower()
    if "search results" not in low and "current search criteria" not in low and _records_range(rows) is None:
        return False
    block_pat = re.compile(rf"\bblock\s*:?\s*0*{int(block)}\b", re.IGNORECASE)
    lot_pat = re.compile(rf"\blot\s*:?\s*0*{int(lot)}\b", re.IGNORECASE)
    if not block_pat.search(joined) or not lot_pat.search(joined):
        return False
    borough_match = re.search(r"\bborough\s*:?\s*([a-z /]+)", low)
    if borough_match:
        expected_marks = _BOROUGH_CRITERIA_MARKS.get(int(borough_code), ())
        if expected_marks:
            tail = borough_match.group(1)[:40]
            if not any(mark in tail for mark in expected_marks):
                return False
    return True


def _find_next_link(rows: Rows) -> Optional[acris_viewer.ScreenText]:
    """Ссылка ``next`` в верхней панели пагинации результатов."""
    prev_item = _find_exact(rows, "previous")
    if prev_item is not None:
        candidates = [
            item for item in rows
            if _norm(item.text) == "next"
            and abs(item.center[1] - prev_item.center[1]) <= _Y_BAND_TOLERANCE_PX
            and item.box[0] > prev_item.box[0]
        ]
        if candidates:
            return min(candidates, key=lambda item: item.box[0])
    for band in _group_visual_rows(rows):
        joined = " ".join(item.text for item in band)
        if _RECORDS_RE.search(joined) or "max rows" in joined.lower():
            nxt = next((item for item in band if _norm(item.text) == "next"), None)
            if nxt is not None:
                return nxt
    return None


def _raise_if_browser_error(rows: Rows) -> None:
    err = acris_viewer.http_error_text(rows)
    if err:
        if acris_viewer._is_rate_limit_error(err):  # noqa: SLF001
            raise AcrisBrowserError(
                f"сервер ACRIS ограничил запросы ({err})",
                rate_limited=True,
            )
        raise AcrisBrowserError(f"ACRIS в браузере показал ошибку ({err}).")
    validation_prompt = _bbl_form_validation_prompt(rows)
    if validation_prompt:
        raise AcrisBrowserError(
            f"форма поиска ACRIS отклонила введённые поля: {validation_prompt}"
        )
    if _is_acris_blocked_screen(rows):
        raise AcrisBrowserError(
            "ACRIS в браузере показал страницу отказа для автоматических запросов."
        )


def _wait_rate_limit_cooldown(
    say: Callable[[str], None],
    check_stop: Callable[[], None],
    *,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
    respect_cooldown: Optional[bool] = None,
) -> None:
    """Если недавно сработал HTTP 429 в ACRIS, выдерживает оставшуюся паузу охлаждения."""
    use_cooldown = (
        (sleep_fn is time.sleep and monotonic_fn is time.monotonic)
        if respect_cooldown is None
        else bool(respect_cooldown)
    )
    if not use_cooldown:
        return
    rem = acris_viewer._rate_limit_remaining()  # noqa: SLF001
    if rem <= 0.5:
        return
    say(f"выдерживаю паузу охлаждения ACRIS ({int(round(rem))} с) перед открытием списка…")
    deadline = monotonic_fn() + rem
    while True:
        check_stop()
        left = deadline - monotonic_fn()
        if left <= 0.0:
            break
        sleep_fn(min(left, 0.25))


def open_bbl_results(
    borough_code: int,
    block: int,
    lot: int,
    *,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    fail_dir: str | Path | None = None,
    capture_rows_fn: Optional[Callable[[int], list]] = None,
    click_fn: Optional[Callable[[int, int, int], bool]] = None,
    focus_fn: Optional[Callable[[int], bool]] = None,
    key_fn: Optional[Callable[[int], bool]] = None,
    ctrl_a_fn: Optional[Callable[[], bool]] = None,
    type_fn: Optional[Callable[[str], bool]] = None,
    open_form_fn: Optional[Callable[[int], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    form_wait_sec: float = 40.0,
    results_wait_sec: float = 45.0,
    poll_sec: float = 1.0,
    max_rows_99: bool = True,
) -> list[acris_viewer.ScreenText]:
    """
    Открывает форму ACRIS по BBL, запускает Search и возвращает OCR-строки
    открывшейся страницы результатов (при возможности — уже с ``Max Rows = 99``).
    """
    capture_rows = capture_rows_fn or acris_viewer._capture_rows  # noqa: SLF001
    click = click_fn or acris_viewer._click  # noqa: SLF001
    focus = focus_fn or acris_viewer._focus  # noqa: SLF001
    press_key = key_fn or browser_save.press_key
    press_ctrl_a = ctrl_a_fn or browser_save.press_ctrl_a
    type_text = type_fn or browser_save.type_text

    def say(message: str) -> None:
        if progress is not None:
            progress(message)

    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise AcrisBrowserError("остановлено пользователем")

    window = acris_viewer._pick_window(  # noqa: SLF001
        browser_save.list_windows, browser_save.active_window_handle)
    handle = window.handle if window is not None else 0

    def fail(message: str, *, rate_limited: bool = False) -> AcrisBrowserError:
        shot = ""
        if fail_dir is not None and handle and not rate_limited:
            try:
                from nyc_portal import _save_failure_shot

                shot = _save_failure_shot(handle, fail_dir)
            except Exception:  # noqa: BLE001
                shot = ""
        return AcrisBrowserError(f"{message}{shot}", rate_limited=rate_limited)

    if window is None:
        raise fail("Не найдено видимое окно поддерживаемого браузера для ACRIS.")
    if not browser_save.available():
        raise fail("Автоматизация окна доступна только в Windows.")
    _wait_rate_limit_cooldown(
        say, check_stop, sleep_fn=sleep, monotonic_fn=monotonic,
    )

    def rows_now() -> list:
        check_stop()
        if not focus(handle):
            return []
        try:
            return capture_rows(handle)
        except Exception:  # noqa: BLE001
            return []

    def wait_rows(predicate, timeout: float):
        deadline = monotonic() + max(0.0, float(timeout))
        while True:
            rows = rows_now()
            _raise_if_browser_error(rows)
            if predicate(rows):
                return rows
            if monotonic() >= deadline:
                return None
            sleep(max(0.05, float(poll_sec)))

    def click_row(row, dx: int = 0, dy: int = 0) -> None:
        bounds = browser_save.window_bounds(handle)
        if bounds is None:
            raise fail("Окно браузера изменилось, координаты клика недоступны.")
        cx, cy = row.center
        if not click(handle, bounds[0] + cx + dx, bounds[1] + cy + dy):
            raise fail("Не удалось нажать элемент в окне ACRIS.")

    say("открываю форму поиска ACRIS в новой вкладке…")
    if open_form_fn is not None:
        open_form_fn(handle)
    else:
        if not focus(handle):
            raise fail("Не удалось активировать окно браузера; форму ACRIS не открываю.")
        browser_id = browser_save.browser_key(window.executable, window.image_path)
        before_tab_image = browser_save.grab_window_image(handle) if browser_id == "yandex" else None
        if not browser_save.press_ctrl_t():
            raise fail("Не удалось открыть новую вкладку в браузере.")
        deadline = monotonic() + 4.0
        while True:
            active_title = browser_save.active_window_title() or ""
            if browser_save.title_looks_like_new_tab(
                active_title, browser=browser_id, extra_marks=NEW_TAB_TITLE_MARKS,
            ):
                break
            if browser_id == "yandex":
                active_handle = browser_save.active_window_handle()
                same_window = (
                    (not active_handle or int(active_handle) == int(handle))
                    and (os.name != "nt" or int(active_handle or 0) == int(handle))
                )
                if same_window:
                    after_tab_image = browser_save.grab_window_image(handle)
                    tab_rows = (
                        rows_now()
                        if (capture_rows_fn is not None or after_tab_image is not None)
                        else []
                    )
                    if browser_save.looks_like_yandex_new_tab_screen(
                        after_tab_image,
                        before_image=before_tab_image,
                        ocr_rows=tab_rows,
                    ):
                        break
            if monotonic() >= deadline:
                raise fail("После Ctrl+T активна не новая вкладка; в чужую страницу ничего не печатаю.")
            focus(handle)
            sleep(0.4)
        if not browser_save.press_ctrl_l() or not press_ctrl_a() or not type_text(FORM_URL):
            raise fail("Не удалось ввести адрес формы ACRIS в новой вкладке.")
        press_key(browser_save.VK_DELETE)
        if not press_key(browser_save.VK_RETURN):
            raise fail("Не удалось открыть форму ACRIS.")

    rows = wait_rows(
        lambda r: _find(r, "Enter Block") is not None or _find(r, "Select Borough") is not None,
        form_wait_sec,
    )
    if rows is None:
        raise fail("Форма поиска ACRIS не загрузилась в браузере.")

    label = _find(rows, "Select Borough")
    if label is not None:
        bounds = browser_save.window_bounds(handle)
        if bounds is None:
            raise fail("Окно браузера изменилось, координаты списка районов недоступны.")
        bx, by = _borough_select_point(rows, label)
        if not click(handle, bounds[0] + bx, bounds[1] + by):
            raise fail("Не удалось открыть список районов на форме ACRIS.")
        sleep(0.4)
        press_key(VK_HOME)
        for _ in range(borough_dropdown_steps(borough_code)):
            press_key(browser_save.VK_DOWN)
            sleep(0.1)
        press_key(browser_save.VK_RETURN)
        sleep(0.4)
        rows = rows_now()

    block_label = _find(rows, "Enter Block")
    lot_label = _find(rows, "Enter Lot")
    if block_label is None or lot_label is None:
        missing = "Block" if block_label is None else "Lot"
        raise fail(f"На форме ACRIS не нашёл подпись поля {missing}.")
    bounds = browser_save.window_bounds(handle)
    if bounds is None:
        raise fail("Окно браузера изменилось, координаты поля Block недоступны.")
    fx, fy = _input_below_label_point(block_label, max_x_offset=45)
    if not click(handle, bounds[0] + fx, bounds[1] + fy):
        raise fail("Не удалось поставить курсор в поле Block на форме ACRIS.")
    if not press_ctrl_a() or not type_text(str(int(block))):
        raise fail("Не удалось ввести Block в форму ACRIS.")
    # В HTML ACRIS поля идут последовательно: Borough → Block → Lot → Unit.
    # Tab из Block надёжнее второй координатной цели: OCR иногда склеивает
    # длинную подпись Lot с пояснением, а пропущенный клик оставлял фокус в
    # Block и затирал его номером Lot (живой сбой: блок стал «73», Lot пуст).
    sleep(0.1)
    if not press_key(browser_save.VK_TAB):
        raise fail("Не удалось перейти из поля Block в поле Lot клавишей Tab.")
    sleep(0.1)
    if not press_ctrl_a() or not type_text(str(int(lot))):
        raise fail("Не удалось ввести Lot в форму ACRIS.")
    search_pt = _search_button_point(rows)
    if search_pt is None:
        raise fail("На форме ACRIS не нашёл кнопку Search.")
    bounds = browser_save.window_bounds(handle)
    if bounds is None or not click(handle, bounds[0] + search_pt[0], bounds[1] + search_pt[1]):
        raise fail("Не удалось нажать кнопку Search на форме ACRIS.")
    say(f"ищу в ACRIS блок {block}, лот {lot}…")

    rows = wait_rows(_results_screen_ready, results_wait_sec)
    if rows is None:
        raise fail(f"Результаты ACRIS по блоку {block}, лоту {lot} не открылись.")
    if _find(rows, "No Records") is not None:
        raise fail(f"ACRIS в браузере не нашёл документов по блоку {block}, лоту {lot}.")

    if max_rows_99:
        max_rows_label = _find(rows, "Max Rows")
        rec_range = _records_range(rows)
        needs_expand = (
            max_rows_label is not None
            and not _max_rows_already_99(rows, max_rows_label)
            and (rec_range is None or (rec_range[1] - rec_range[0] + 1) >= 10)
        )
        if needs_expand and max_rows_label is not None:
            bounds = browser_save.window_bounds(handle)
            if bounds is not None:
                px, py = _max_rows_dropdown_point(rows, max_rows_label)
                if click(handle, bounds[0] + px, bounds[1] + py):
                    sleep(0.3)
                    press_key(VK_END)
                    sleep(0.15)
                    press_key(browser_save.VK_RETURN)
                    sleep(0.8)
                    say("переключаю список ACRIS на 99 строк…")
                    updated = wait_rows(
                        lambda r: (
                            _records_range(r) != rec_range
                            or (
                                (lbl := _find(r, "Max Rows")) is not None
                                and _max_rows_already_99(r, lbl)
                            )
                        ),
                        min(results_wait_sec, 12.0),
                    )
                    if updated is not None:
                        rows = updated
    return rows


def _browser_table_columns(rows: Rows) -> tuple[int, int]:
    """Locate the document-type column before scrolling its header away."""
    for band in _group_visual_rows(rows):
        joined = _norm(" ".join(item.text for item in band))
        if "documenttype" not in joined and "doctype" not in joined:
            continue
        if not any(mark in joined for mark in ("crfn", "docdate", "reelpg", "recorded")):
            continue
        type_items = [item for item in band if any(token in _norm(item.text)
                      for token in ("documenttype", "doctype", "document", "type"))]
        if not type_items:
            break
        left = min(item.box[0] for item in type_items) - 20
        next_columns = [item.box[0] for item in band if item.box[0] > left + 30
                        and any(token in _norm(item.text) for token in ("pages", "party", "amount"))]
        return left, min(next_columns) if next_columns else left + 260
    raise AcrisBrowserError("Не распознаны заголовки таблицы ACRIS; список не принимаю.")


def _browser_screen_documents(rows: Rows, *, type_column: tuple[int, int]) -> list[acris.AcrisRow]:
    """Extract only identifiable, dated rows; never invent unreadable metadata."""
    result: list[acris.AcrisRow] = []
    bands = _group_visual_rows(rows)
    header_y = _table_header_y(bands)
    for band in bands:
        if _is_chrome_or_criteria_band(band) or (header_y is not None and band[0].center[1] <= header_y):
            continue
        text = " ".join(item.text for item in band)
        crfns = re.findall(r"(?<!\d)\d{13}(?!\d)", text)
        reels = [value for value in re.findall(r"(?<!\d)\d{2,6}\s*/\s*\d{2,6}(?:\s*/\s*\d{1,6})?(?!\d)", text)
                 if acris._parse_date(value) is None]  # noqa: SLF001
        if len(set(crfns)) > 1 or (not crfns and len(set(reels)) > 1):
            raise AcrisBrowserError("Неоднозначный номер строки в браузерном списке ACRIS.")
        if not crfns and not reels:
            continue
        left, right = type_column
        doc_type = " ".join(item.text for item in band if left <= item.center[0] < right).strip()
        if not doc_type or not re.search(r"[A-Za-zА-Яа-я]", doc_type):
            raise AcrisBrowserError("Не распознан тип документа в браузерном списке ACRIS.")
        dates = _extract_dates_from_band(band)
        kind = rcclerk.classify_document(doc_type)
        if kind in (rcclerk.KIND_DEED, rcclerk.KIND_MORTGAGE) and not dates:
            raise AcrisBrowserError("Не распознана дата Deed/Mortgage в браузерном списке ACRIS.")
        result.append(acris.AcrisRow(crfn=crfns[0] if crfns else "",
                                     reel_pg_file=reels[0] if not crfns and reels else "",
                                     doc_type=doc_type, doc_date=dates[0] if dates else None,
                                     raw=text))
    return result


def collect_bbl_documents(borough_code: int, block: int, lot: int, *,
                          progress: Progress | None = None, should_stop: StopCheck | None = None,
                          fail_dir: str | Path | None = None, max_pages: int = 25,
                          max_scrolls: int = 40, sleep: Callable[[float], None] = time.sleep,
                          open_results_fn: Optional[Callable[..., list]] = None,
                          capture_rows_fn: Optional[Callable[[int], list]] = None,
                          focus_fn: Optional[Callable[[int], bool]] = None,
                          key_fn: Optional[Callable[[int], bool]] = None,
                          click_fn: Optional[Callable[[int, int, int], bool]] = None) -> list[acris.AcrisRow]:
    """Read every result page in the browser; fail closed on incomplete OCR."""
    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise AcrisBrowserError("остановлено пользователем")

    opener = open_results_fn or open_bbl_results
    rows = opener(borough_code, block, lot, progress=progress, should_stop=should_stop, fail_dir=fail_dir)
    check_stop()
    joined = " ".join(item.text for item in rows).lower()
    borough = re.search(r"\bborough\s*:?\s*([a-z /]+)", joined)
    if (not results_match_bbl(rows, borough_code, block, lot) or not borough
            or not any(mark in borough.group(1)[:40] for mark in _BOROUGH_CRITERIA_MARKS.get(int(borough_code), ()))):
        raise AcrisBrowserError("Не удалось подтвердить Borough, Block и Lot в браузерных результатах ACRIS.")
    type_column = _browser_table_columns(rows)
    window = acris_viewer._pick_window(browser_save.list_windows, browser_save.active_window_handle)  # noqa: SLF001
    if window is None:
        raise AcrisBrowserError("Не найдено окно браузера ACRIS.")
    handle = window.handle
    capture = capture_rows_fn or acris_viewer._capture_rows  # noqa: SLF001
    focus = focus_fn or acris_viewer._focus  # noqa: SLF001
    key = key_fn or browser_save.press_key
    click = click_fn or acris_viewer._click  # noqa: SLF001
    collected: list[acris.AcrisRow] = []
    seen: set[str] = set()
    previous_end = 0
    for page in range(max_pages):
        check_stop()
        _raise_if_browser_error(rows)
        record_range = _records_range(rows)
        if not record_range or record_range[0] != previous_end + 1 or record_range[1] < record_range[0]:
            raise AcrisBrowserError("Не распознан последовательный диапазон записей ACRIS.")
        expected = record_range[1] - record_range[0] + 1
        page_rows: dict[str, acris.AcrisRow] = {}
        for scroll in range(max_scrolls + 1):
            check_stop()
            for row in _browser_screen_documents(rows, type_column=type_column):
                identity = row.crfn or row.reel_pg_file.replace(" ", "")
                old = page_rows.get(identity)
                if old is not None and (old.doc_type != row.doc_type or old.doc_date != row.doc_date):
                    raise AcrisBrowserError("OCR противоречиво прочитал одну строку ACRIS.")
                page_rows[identity] = row
            if len(page_rows) == expected:
                break
            if len(page_rows) > expected or scroll == max_scrolls or not focus(handle) or not key(VK_NEXT):
                raise AcrisBrowserError(f"Список ACRIS прочитан не полностью: {len(page_rows)} из {expected} строк.")
            sleep(0.55)
            rows = capture(handle)
            _raise_if_browser_error(rows)
        if seen.intersection(page_rows):
            raise AcrisBrowserError("Повторяющиеся записи на разных страницах ACRIS.")
        seen.update(page_rows)
        collected.extend(page_rows.values())
        previous_end = record_range[1]
        if progress:
            progress(f"Браузерный список ACRIS: прочитано строк {len(collected)}.")
        # The selector defaults to 10; only a confirmed 99 allows a short page
        # to establish that no further results exist.
        if not focus(handle) or not key(VK_HOME):
            raise AcrisBrowserError("Не удалось вернуться к заголовку списка ACRIS.")
        sleep(0.4)
        top = capture(handle)
        _raise_if_browser_error(top)
        label = _find(top, "Max Rows")
        page_size = 99 if label is not None and _max_rows_already_99(top, label) else 10
        if expected < page_size:
            return collected
        nxt = _find_next_link(top)
        bounds = browser_save.window_bounds(handle)
        if nxt is None or bounds is None or not click(handle, bounds[0] + nxt.center[0], bounds[1] + nxt.center[1]):
            raise AcrisBrowserError("Не удалось проверить следующую страницу списка ACRIS.")
        next_range = None
        for _ in range(15):
            check_stop()
            sleep(1.0)
            rows = capture(handle)
            _raise_if_browser_error(rows)
            next_range = _records_range(rows)
            if next_range is not None and next_range != record_range:
                break
        if next_range is None or next_range == record_range:
            raise AcrisBrowserError("Не удалось установить, есть ли следующая страница ACRIS.")
    raise AcrisBrowserError("Превышен предел страниц ACRIS; список не принят как полный.")


def open_document_image(
    crfn: str,
    borough_code: int,
    block: int,
    lot: int,
    *,
    doc_type: str = "",
    doc_date: date | datetime | str | None = None,
    recorded_date: date | datetime | str | None = None,
    reel_pg_file: str = "",
    document_id: str = "",
    max_rows_99: bool = True,
    max_scrolls: int = 6,
    max_pages: int = 3,
    reuse_existing: bool = True,
    respect_cooldown: Optional[bool] = None,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    fail_dir: str | Path | None = None,
    capture_rows_fn: Optional[Callable[[int], list]] = None,
    click_fn: Optional[Callable[[int, int, int], bool]] = None,
    focus_fn: Optional[Callable[[int], bool]] = None,
    key_fn: Optional[Callable[[int], bool]] = None,
    ctrl_a_fn: Optional[Callable[[], bool]] = None,
    type_fn: Optional[Callable[[str], bool]] = None,
    open_form_fn: Optional[Callable[[int], None]] = None,
    back_fn: Optional[Callable[[], bool]] = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    form_wait_sec: float = 40.0,
    results_wait_sec: float = 45.0,
    viewer_wait_sec: float = 45.0,
    poll_sec: float = 1.0,
    ui_doctor: Optional[Callable[..., Any]] = None,
) -> None:
    """
    Открывает читалку документа кликом IMG в настоящем браузере.

    Документ ищется в таблице результатов ACRIS по ``crfn``, ``reel_pg_file``
    или паре ``doc_date`` + ``doc_type`` (для старых записей без CRFN).
    Если строка не поместилась на первый экран — автоматически переключает
    ``Max Rows → 99``, прокручивает страницу вниз (``Page Down``) и при
    необходимости листает ``next``.
    Успех — открытая читалка (``acris_viewer.looks_like_viewer`` без HTTP-ошибок);
    PDF дальше скачивает ``acris_viewer.download_pdf_via_viewer(already_open=True)``.
    """
    capture_rows = capture_rows_fn or acris_viewer._capture_rows  # noqa: SLF001
    click = click_fn or acris_viewer._click  # noqa: SLF001
    focus = focus_fn or acris_viewer._focus  # noqa: SLF001
    press_key = key_fn or browser_save.press_key
    press_ctrl_a = ctrl_a_fn or browser_save.press_ctrl_a
    type_text = type_fn or browser_save.type_text

    doc_label = (
        f"CRFN {crfn}"
        if str(crfn or "").strip()
        else (
            f"{doc_type or 'документ'} ({reel_pg_file or doc_date or document_id or '?'})"
        )
    )

    def say(message: str) -> None:
        if progress is not None:
            progress(message)

    class _StepFailed(Exception):
        def __init__(
            self,
            message: str,
            *,
            rate_limited: bool = False,
            form_validation: str = "",
            bbl_mismatch: bool = False,
        ):
            super().__init__(message)
            self.rate_limited = bool(rate_limited)
            self.form_validation = str(form_validation or "")
            self.bbl_mismatch = bool(bbl_mismatch)

    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise AcrisBrowserError("остановлено пользователем")

    window = acris_viewer._pick_window(  # noqa: SLF001
        browser_save.list_windows, browser_save.active_window_handle)
    handle = window.handle if window is not None else 0

    def fail(message: str, *, rate_limited: bool = False) -> AcrisBrowserError:
        shot = ""
        if fail_dir is not None and handle and not rate_limited:
            try:
                from nyc_portal import _save_failure_shot

                shot = _save_failure_shot(handle, fail_dir)
            except Exception:  # noqa: BLE001 - диагностика не ломает остановку
                shot = ""
        return AcrisBrowserError(f"{message}{shot}", rate_limited=rate_limited)

    if window is None:
        raise fail("Не найдено видимое окно поддерживаемого браузера для ACRIS.")
    if not browser_save.available():
        raise fail("Автоматизация окна доступна только в Windows.")
    _wait_rate_limit_cooldown(
        say, check_stop, sleep_fn=sleep, monotonic_fn=monotonic,
        respect_cooldown=respect_cooldown,
    )

    def rows_now() -> list:
        check_stop()
        if not focus(handle):
            return []
        try:
            return capture_rows(handle)
        except Exception:  # noqa: BLE001 - снимок мог не удаться на полпути
            return []

    def check_rows_errors(rows: Rows) -> None:
        err = acris_viewer.http_error_text(rows)
        if err:
            if acris_viewer._is_rate_limit_error(err):  # noqa: SLF001
                raise _StepFailed(
                    f"сервер ACRIS ограничил запросы ({err})",
                    rate_limited=True,
                )
            raise _StepFailed(f"ACRIS в браузере показал ошибку ({err}).")
        validation_prompt = _bbl_form_validation_prompt(rows)
        if validation_prompt:
            raise _StepFailed(
                f"форма поиска ACRIS отклонила введённые поля: {validation_prompt}",
                form_validation=validation_prompt,
            )
        if _is_acris_blocked_screen(rows):
            raise _StepFailed("ACRIS в браузере показал страницу отказа для автоматических запросов.")

    def wait_rows(predicate, timeout: float):
        deadline = monotonic() + max(0.0, float(timeout))
        while True:
            rows = rows_now()
            check_rows_errors(rows)
            if predicate(rows):
                return rows
            if monotonic() >= deadline:
                return None
            sleep(max(0.05, float(poll_sec)))

    def match_in(rows: Rows):
        return find_document_band(
            rows,
            crfn=crfn,
            reel_pg_file=reel_pg_file,
            doc_type=doc_type,
            doc_date=doc_date,
            recorded_date=recorded_date,
        )

    def click_row(row, dx: int = 0, dy: int = 0) -> None:
        bounds = browser_save.window_bounds(handle)
        if bounds is None:
            raise _StepFailed("Окно браузера изменилось, координаты клика недоступны.")
        cx, cy = row.center
        if not click(handle, bounds[0] + cx + dx, bounds[1] + cy + dy):
            raise _StepFailed("Не удалось нажать элемент в окне ACRIS.")

    def go_back() -> bool:
        """Шаг назад в браузере (после промаха в DET вместо IMG)."""
        if back_fn is not None:
            return bool(back_fn())
        try:
            if browser_save.press_named_key("alt+left"):
                return True
            browser_save._key(VK_MENU)  # noqa: SLF001 - Alt вниз
            pressed = browser_save.press_key(VK_LEFT)
            browser_save._key(VK_MENU, up=True)  # noqa: SLF001
            return bool(pressed)
        except Exception:  # noqa: BLE001
            return False

    def click_img_band(
        rows_snapshot: Rows,
        target_row: acris_viewer.ScreenText,
        band: Sequence[acris_viewer.ScreenText],
        *,
        fallback_img_xs: Optional[tuple[int, int]] = None,
    ) -> bool:
        candidates = img_click_points(
            rows_snapshot, target_row, band, fallback_img_xs=fallback_img_xs,
        )
        for attempt, (px, py) in enumerate(candidates[:2]):
            bounds = browser_save.window_bounds(handle)
            if bounds is None:
                raise _StepFailed("Окно браузера изменилось перед кликом IMG.")
            if not click(handle, bounds[0] + px, bounds[1] + py):
                raise _StepFailed("Не удалось нажать IMG в результатах ACRIS.")
            opened = wait_rows(
                lambda r: acris_viewer.looks_like_viewer(r),
                viewer_wait_sec if attempt == 0 else 20.0,
            )
            if opened is not None:
                check_rows_errors(opened)
                say("читалка документа открыта кликом IMG из результатов ACRIS")
                return True
            if attempt == 0 and len(candidates) > 1:
                say("клик не открыл читалку (возможно, попал в DET) — возвращаюсь к результатам и нажимаю правее…")
                if not go_back():
                    break
                rows_after = wait_rows(lambda r: match_in(r) is not None, results_wait_sec)
                if rows_after is None:
                    break
                matched_after = match_in(rows_after)
                if matched_after is not None:
                    rows_snapshot = rows_after
                    target_row, band = matched_after
                    updated_candidates = img_click_points(
                        rows_snapshot, target_row, band, fallback_img_xs=fallback_img_xs,
                    )
                    if len(updated_candidates) > 1:
                        candidates = [candidates[0], updated_candidates[1]]
        return False

    def switch_max_rows_to_99(rows: list) -> list:
        max_rows_label = _find(rows, "Max Rows")
        if max_rows_label is None or _max_rows_already_99(rows, max_rows_label):
            return rows
        rec_range = _records_range(rows)
        if rec_range is not None and (rec_range[1] - rec_range[0] + 1) < 10:
            return rows
        bounds = browser_save.window_bounds(handle)
        if bounds is None:
            return rows
        px, py = _max_rows_dropdown_point(rows, max_rows_label)
        if not click(handle, bounds[0] + px, bounds[1] + py):
            return rows
        sleep(0.3)
        press_key(VK_END)
        sleep(0.15)
        press_key(browser_save.VK_RETURN)
        sleep(0.8)
        say("переключаю список ACRIS на 99 строк…")
        updated = wait_rows(
            lambda r: (
                match_in(r) is not None
                or _records_range(r) != rec_range
                or (
                    (lbl := _find(r, "Max Rows")) is not None
                    and _max_rows_already_99(r, lbl)
                )
            ),
            min(results_wait_sec, 12.0),
        )
        return updated if updated is not None else rows

    cached_img_xs: list[Optional[tuple[int, int]]] = [None]

    def find_target_across_results(initial_rows: list) -> tuple[list, acris_viewer.ScreenText, list[acris_viewer.ScreenText]]:
        rows = initial_rows
        switched_99 = False
        pages_seen = 0
        scrolls_done = 0
        for page_idx in range(max(1, int(max_pages))):
            pages_seen = page_idx + 1
            col_xs = estimate_img_column_x(rows)
            if col_xs is not None:
                cached_img_xs[0] = col_xs
            matched = match_in(rows)
            if matched is not None:
                return rows, matched[0], matched[1]
            if max_rows_99 and not switched_99:
                switched_99 = True
                rows = switch_max_rows_to_99(rows)
                col_xs = estimate_img_column_x(rows)
                if col_xs is not None:
                    cached_img_xs[0] = col_xs
                matched = match_in(rows)
                if matched is not None:
                    return rows, matched[0], matched[1]
            top_rec_range = _records_range(rows)
            prev_sig = _screen_signature(rows)
            for _ in range(max(0, int(max_scrolls))):
                if not focus(handle) or not press_key(VK_NEXT):
                    break
                scrolls_done += 1
                sleep(0.55)
                rows = rows_now()
                check_rows_errors(rows)
                col_xs = estimate_img_column_x(rows)
                if col_xs is not None:
                    cached_img_xs[0] = col_xs
                matched = match_in(rows)
                if matched is not None:
                    return rows, matched[0], matched[1]
                cur_sig = _screen_signature(rows)
                if not cur_sig or cur_sig == prev_sig:
                    break
                prev_sig = cur_sig
            if page_idx + 1 >= max(1, int(max_pages)):
                break
            can_have_next = top_rec_range is None or (top_rec_range[1] - top_rec_range[0] + 1) >= 10
            if not can_have_next:
                break
            # Возвращаемся наверх к шапке таблицы, где находится ссылка next.
            if focus(handle):
                press_key(VK_HOME)
                sleep(0.4)
                top_rows = rows_now()
                check_rows_errors(top_rows)
            else:
                top_rows = rows
            nxt = _find_next_link(top_rows)
            if nxt is None:
                break
            bounds = browser_save.window_bounds(handle)
            if bounds is None or not click(handle, bounds[0] + nxt.center[0], bounds[1] + nxt.center[1]):
                break
            before_next_fp = _screen_signature(top_rows)
            sleep(0.5)
            next_rows = wait_rows(
                lambda r: (
                    match_in(r) is not None
                    or (_records_range(r) is not None and _records_range(r) != top_rec_range)
                    or (_screen_signature(r) != before_next_fp and _results_screen_ready(r))
                ),
                min(results_wait_sec, 15.0),
            )
            if next_rows is None:
                break
            new_rec_range = _records_range(next_rows)
            if new_rec_range is not None and new_rec_range == top_rec_range and match_in(next_rows) is None and _screen_signature(next_rows) == before_next_fp:
                break
            say(f"перелистываю результаты ACRIS на страницу {page_idx + 2}…")
            rows = next_rows
        view_mark = "да" if cached_img_xs[0] is not None else "нет"
        raise _StepFailed(
            f"Строка документа {doc_label} не появилась в результатах ACRIS "
            f"(страниц: {pages_seen}, прокруток: {scrolls_done}, колонка IMG: {view_mark})."
        )

    def try_reuse_current_results() -> Optional[list]:
        if not reuse_existing or open_form_fn is not None:
            return None
        cur = rows_now()
        if not cur:
            return None
        if results_match_bbl(cur, borough_code, block, lot):
            say("использую уже открытые результаты ACRIS для этого участка…")
            if match_in(cur) is None and focus(handle):
                press_key(VK_HOME)
                sleep(0.3)
                cur_top = rows_now()
                if cur_top:
                    return cur_top
            return cur
        if acris_viewer.looks_like_viewer(cur):
            if go_back():
                reused = wait_rows(
                    lambda r: results_match_bbl(r, borough_code, block, lot),
                    min(results_wait_sec, 3.0),
                )
                if reused is not None:
                    say("вернулся в список результатов ACRIS этого участка (без повторного Search)…")
                    if match_in(reused) is None and focus(handle):
                        press_key(VK_HOME)
                        sleep(0.3)
                        reused_top = rows_now()
                        if reused_top:
                            return reused_top
                    return reused
        return None

    def run_steps(*, open_new_tab: bool = True, retry_form: bool = False) -> None:
        reused_rows = try_reuse_current_results() if open_new_tab else None
        if reused_rows is not None:
            check_rows_errors(reused_rows)
            found_rows, target_row, band = find_target_across_results(reused_rows)
            if not click_img_band(found_rows, target_row, band, fallback_img_xs=cached_img_xs[0]):
                raise _StepFailed(f"Клик IMG по строке {doc_label} не открыл читалку документа.")
            return
        if open_new_tab:
            say("открываю форму поиска ACRIS в новой вкладке…")
            if open_form_fn is not None:
                open_form_fn(handle)
            else:
                # Сначала фокус: Ctrl+T уходит в переднее окно ОС.
                if not focus(handle):
                    raise _StepFailed("Не удалось активировать окно браузера; форму ACRIS не открываю.")
                browser_id = browser_save.browser_key(window.executable, window.image_path)
                before_tab_image = browser_save.grab_window_image(handle) if browser_id == "yandex" else None
                if not browser_save.press_ctrl_t():
                    raise _StepFailed("Не удалось открыть новую вкладку в браузере.")
                deadline = monotonic() + 4.0
                while True:
                    active_title = browser_save.active_window_title() or ""
                    if browser_save.title_looks_like_new_tab(
                        active_title, browser=browser_id, extra_marks=NEW_TAB_TITLE_MARKS,
                    ):
                        break
                    if browser_id == "yandex":
                        active_handle = browser_save.active_window_handle()
                        same_window = (
                            (not active_handle or int(active_handle) == int(handle))
                            and (os.name != "nt" or int(active_handle or 0) == int(handle))
                        )
                        if same_window:
                            after_tab_image = browser_save.grab_window_image(handle)
                            tab_rows = (
                                rows_now()
                                if (capture_rows_fn is not None or after_tab_image is not None)
                                else []
                            )
                            if browser_save.looks_like_yandex_new_tab_screen(
                                after_tab_image,
                                before_image=before_tab_image,
                                ocr_rows=tab_rows,
                            ):
                                break
                    if monotonic() >= deadline:
                        raise _StepFailed("После Ctrl+T активна не новая вкладка; в чужую страницу ничего не печатаю.")
                    focus(handle)
                    sleep(0.4)
                if not browser_save.press_ctrl_l() or not press_ctrl_a() or not type_text(FORM_URL):
                    raise _StepFailed("Не удалось ввести адрес формы ACRIS в новой вкладке.")
                press_key(browser_save.VK_DELETE)
                if not press_key(browser_save.VK_RETURN):
                    raise _StepFailed("Не удалось открыть форму ACRIS.")
        rows = wait_rows(
            lambda r: _find(r, "Enter Block") is not None or _find(r, "Select Borough") is not None,
            form_wait_sec,
        )
        if rows is None:
            raise _StepFailed("Форма поиска ACRIS не загрузилась в браузере.")

        label = _find(rows, "Select Borough")
        if label is not None:
            bounds = browser_save.window_bounds(handle)
            if bounds is None:
                raise _StepFailed("Окно браузера изменилось, координаты списка районов недоступны.")
            bx, by = _borough_select_point(rows, label)
            if not click(handle, bounds[0] + bx, bounds[1] + by):
                raise _StepFailed("Не удалось открыть список районов на форме ACRIS.")
            sleep(0.4)
            press_key(VK_HOME)
            for _ in range(borough_dropdown_steps(borough_code)):
                press_key(browser_save.VK_DOWN)
                sleep(0.1)
            press_key(browser_save.VK_RETURN)
            sleep(0.4)
            rows = rows_now()

        block_label = _find(rows, "Enter Block")
        lot_label = _find(rows, "Enter Lot")
        if block_label is None or lot_label is None:
            missing = "Block" if block_label is None else "Lot"
            raise _StepFailed(f"На форме ACRIS не нашёл подпись поля {missing}.")
        bounds = browser_save.window_bounds(handle)
        if bounds is None:
            raise _StepFailed("Окно браузера изменилось, координаты поля Block недоступны.")
        fx, fy = _input_below_label_point(block_label, max_x_offset=45)
        if not click(handle, bounds[0] + fx, bounds[1] + fy):
            raise _StepFailed("Не удалось поставить курсор в поле Block на форме ACRIS.")
        if not press_ctrl_a() or not type_text(str(int(block))):
            raise _StepFailed("Не удалось ввести Block в форму ACRIS.")
        # ACRIS fields follow the DOM order Borough → Block → Lot → Unit.
        # Tab is safer than a second OCR-derived click: if a long OCR label
        # makes the Lot coordinate miss, the previous code kept focus in Block
        # and replaced its number with Lot (live failure: Block became 73,
        # while the form raised "Please enter Lot.").
        sleep(0.1)
        if not press_key(browser_save.VK_TAB):
            raise _StepFailed("Не удалось перейти из поля Block в поле Lot клавишей Tab.")
        sleep(0.1)
        if not press_ctrl_a() or not type_text(str(int(lot))):
            raise _StepFailed("Не удалось ввести Lot в форму ACRIS.")
        search_pt = _search_button_point(rows)
        if search_pt is None:
            raise _StepFailed("На форме ACRIS не нашёл кнопку Search.")
        bounds = browser_save.window_bounds(handle)
        if bounds is None or not click(handle, bounds[0] + search_pt[0], bounds[1] + search_pt[1]):
            raise _StepFailed("Не удалось нажать кнопку Search на форме ACRIS.")
        say(f"ищу в ACRIS блок {block}, лот {lot} и {doc_label}…")
        try:
            rows = wait_rows(
                lambda r: match_in(r) is not None or _results_screen_ready(r),
                results_wait_sec,
            )
        except _StepFailed as wait_exc:
            if not wait_exc.form_validation or retry_form:
                raise
            say(
                f"ACRIS отклонил BBL-форму ({wait_exc.form_validation}); "
                "закрываю сообщение и один раз повторяю ввод Lot через Tab из Block…"
            )
            if not press_key(browser_save.VK_RETURN):
                raise _StepFailed(
                    f"Не удалось закрыть сообщение ACRIS после ошибки формы: {wait_exc.form_validation}",
                    form_validation=wait_exc.form_validation,
                ) from wait_exc
            sleep(0.2)
            form_rows = wait_rows(
                lambda r: _find(r, "Enter Block") is not None and _find(r, "Enter Lot") is not None,
                min(float(form_wait_sec), 8.0),
            )
            if form_rows is None:
                raise _StepFailed(
                    f"После сообщения «{wait_exc.form_validation}» форма ACRIS не вернулась для повтора.",
                    form_validation=wait_exc.form_validation,
                ) from wait_exc
            return run_steps(open_new_tab=False, retry_form=True)
        if rows is None:
            raise _StepFailed(f"Строка документа {doc_label} не появилась в результатах ACRIS.")
        if _has_explicit_search_criteria(rows) and not results_match_bbl(
            rows, borough_code, block, lot,
        ):
            criteria_text = " ".join(str(item.text or "") for item in rows if "criteria" in str(item.text or "").lower())
            message = (
                f"ACRIS показал результаты не для запрошенного BBL "
                f"(ожидалось borough={borough_code}, block={block}, lot={lot}; "
                f"экран: {criteria_text or 'текущие параметры не распознаны'})."
            )
            if not retry_form:
                say("параметры результатов ACRIS не совпали с заданием; повторяю BBL-поиск в новой вкладке один раз…")
                return run_steps(open_new_tab=True, retry_form=True)
            raise _StepFailed(message, bbl_mismatch=True)
        if _find(rows, "No Records") is not None and match_in(rows) is None:
            raise _StepFailed(f"ACRIS в браузере не нашёл документов по блоку {block}, лоту {lot}.")
        found_rows, target_row, band = find_target_across_results(rows)
        if not click_img_band(found_rows, target_row, band, fallback_img_xs=cached_img_xs[0]):
            raise _StepFailed(f"Клик IMG по строке {doc_label} не открыл читалку документа.")

    try:
        run_steps(open_new_tab=True)
        return
    except _StepFailed as step_exc:
        if step_exc.rate_limited:
            raise fail(str(step_exc), rate_limited=True) from step_exc
        # These are explicit form-integrity failures, not ambiguous UI misses.
        # Do not let the AI doctor click through a wrong BBL or repeat a native
        # JavaScript alert after the one guarded retry above.
        if step_exc.form_validation or step_exc.bbl_mismatch:
            raise fail(str(step_exc)) from step_exc
        if ui_doctor is not None:
            def verify_acris():
                cur = rows_now()
                if acris_viewer.looks_like_viewer(cur):
                    return ("viewer", cur)
                matched = match_in(cur)
                if matched is not None:
                    return ("crfn_row", (cur, matched[0], matched[1]))
                if _find(cur, "Enter Block") is not None or _find(cur, "Select Borough") is not None:
                    return ("form", cur)
                return None

            try:
                doc_res = ui_doctor(
                    stage="acris_browser",
                    item_id=str(crfn or document_id or doc_type or "acris"),
                    hwnd=handle,
                    folder=fail_dir,
                    goal=(
                        f"На форме поиска ACRIS найти Borough={borough_code}, Block={block}, Lot={lot}, "
                        f"открыть результаты и нажать IMG на строке {doc_label}, чтобы открылась читалка документа."
                    ),
                    symptom=str(step_exc),
                    verify_fn=verify_acris,
                )
            except Exception as doc_exc:  # noqa: BLE001
                if "DoctorStopped" in type(doc_exc).__name__:
                    raise AcrisBrowserError("остановлено пользователем") from doc_exc
                doc_res = None
            if doc_res is not None:
                verified = getattr(doc_res, "verify_result", None)
                try:
                    if getattr(doc_res, "resolved", False) and isinstance(verified, tuple):
                        kind, data = verified
                        if kind == "viewer":
                            say("читалка документа открыта с помощью ИИ-доктора")
                            return
                        if kind == "crfn_row":
                            if isinstance(data, tuple) and len(data) == 3:
                                if click_img_band(data[0], data[1], data[2], fallback_img_xs=cached_img_xs[0]):
                                    return
                            elif click_img_band([data], data, [data], fallback_img_xs=cached_img_xs[0]):
                                return
                        if kind == "form":
                            run_steps(open_new_tab=False)
                            return
                    if getattr(doc_res, "acted", False):
                        cur = rows_now()
                        check_rows_errors(cur)
                        if acris_viewer.looks_like_viewer(cur):
                            say("читалка документа открыта после вмешательства ИИ-доктора")
                            return
                        matched = match_in(cur)
                        if matched is not None and click_img_band(cur, matched[0], matched[1], fallback_img_xs=cached_img_xs[0]):
                            return
                        if _find(cur, "Enter Block") is not None or _find(cur, "Select Borough") is not None:
                            run_steps(open_new_tab=False)
                            return
                except _StepFailed as retry_exc:
                    if retry_exc.rate_limited:
                        raise fail(str(retry_exc), rate_limited=True) from retry_exc
                    step_exc = retry_exc
        raise fail(str(step_exc)) from step_exc
