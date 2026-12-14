"""Браузерный резерв ACRIS: форма BBL → список → клик IMG → читалка.

Свежий документ, которого ещё нет в NYC Open Data (живой случай 3876:
CRFN 2026000329272), открывается как у человека: кликом IMG в результатах.
Экран — фейковый браузер с состояниями; сети и настоящего окна нет.
"""
from __future__ import annotations

import itertools

import pytest

import acris_browser
import acris_viewer
import browser_save

CRFN = "2026000329272"


def _row(text, box):
    return acris_viewer.ScreenText(text, box)


FORM = [
    _row("Select Borough/County:", (100, 100, 320, 120)),
    _row("Enter Block:", (400, 100, 520, 120)),
    _row("Enter Lot:", (700, 100, 800, 120)),
    _row("Search", (100, 300, 180, 326)),
]
RESULTS = [
    _row("Search Results By Parcel Identifier", (30, 60, 500, 90)),
    _row(CRFN, (150, 200, 320, 222)),
    _row("MORTGAGE", (700, 200, 800, 222)),
]
VIEWER = [
    _row("DOCUMENT ID: 2026111700598001", (100, 100, 400, 124)),
    _row("1 of 11", (60, 150, 140, 172)),
]
DETAILS = [_row("Detailed Document Information", (30, 60, 500, 90))]


class FakeBrowser:
    def __init__(self, crfn_on_results: bool = True, first_click_misses: bool = False):
        self.state = "blank"
        self.clicks: list[tuple[int, int]] = []
        self.keys: list[int] = []
        self.typed: list[str] = []
        self.crfn_on_results = crfn_on_results
        self.first_click_misses = first_click_misses
        self._img_clicks = 0

    # -- примитивы, подставляемые в open_document_image --
    def open_form(self, _handle):
        self.state = "form"

    def capture(self, _handle):
        if self.state == "form":
            return list(FORM)
        if self.state == "results":
            return list(RESULTS if self.crfn_on_results else [RESULTS[0], RESULTS[2]])
        if self.state == "viewer":
            return list(VIEWER)
        if self.state == "details":
            return list(DETAILS)
        return []

    def click(self, _handle, x, y):
        self.clicks.append((x, y))
        if self.state == "form" and (x, y) == FORM[3].center:
            self.state = "results"
        elif self.state == "results" and y == RESULTS[1].center[1]:
            self._img_clicks += 1
            missed = self.first_click_misses and self._img_clicks == 1
            self.state = "details" if missed else "viewer"
        return True

    def key(self, vk):
        self.keys.append(vk)
        return True

    def back(self):
        if self.state == "details":
            self.state = "results"
        return True

    def type_text(self, text):
        self.typed.append(text)
        if text == acris_browser.FORM_URL:
            self.state = "form"
        return True


def _run(fake: FakeBrowser, monkeypatch, **overrides):
    window = browser_save.BrowserWindow(
        handle=7, title="ACRIS - Chrome", executable="chrome.exe",
        image_path=r"C:\Chrome\chrome.exe")
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    ticks = itertools.count(0, 10)
    options = dict(
        capture_rows_fn=fake.capture, click_fn=fake.click, focus_fn=lambda _h: True,
        key_fn=fake.key, ctrl_a_fn=lambda: True, type_fn=fake.type_text,
        open_form_fn=fake.open_form, back_fn=fake.back, sleep=lambda _s: None,
        monotonic=lambda: next(ticks),
    )
    options.update(overrides)
    return acris_browser.open_document_image(CRFN, 3, 6643, 62, **options)


def test_browser_fallback_opens_viewer_by_img_click(monkeypatch):
    fake = FakeBrowser()
    _run(fake, monkeypatch)
    assert fake.state == "viewer"
    assert fake.typed == ["6643", "62"]
    # Район выбран клавишами: HOME + 2×Down (Brooklyn — код 3) + Enter.
    assert fake.keys.count(browser_save.VK_DOWN) == 2
    assert browser_save.VK_RETURN in fake.keys
    assert fake.keys[-1] == browser_save.VK_TAB


def test_browser_fallback_retries_img_click_wider_after_det(monkeypatch):
    fake = FakeBrowser(first_click_misses=True)
    _run(fake, monkeypatch)
    assert fake.state == "viewer"
    result_clicks = [c for c in fake.clicks if c[1] == RESULTS[1].center[1]]
    assert len(result_clicks) == 2 and result_clicks[1][0] > result_clicks[0][0]


def test_browser_fallback_reports_missing_crfn_row(monkeypatch, tmp_path):
    fake = FakeBrowser(crfn_on_results=False)
    with pytest.raises(acris_browser.AcrisBrowserError, match="не появилась"):
        _run(fake, monkeypatch, fail_dir=tmp_path)


def _run_new_tab(fake: FakeBrowser, monkeypatch, *, titles, focus_ok: bool = True):
    """Путь без open_form_fn: фокус окна → Ctrl+T → проверка заголовка вкладки."""
    window = browser_save.BrowserWindow(
        handle=7, title="ACRIS - Chrome", executable="chrome.exe",
        image_path=r"C:\Chrome\chrome.exe")
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    events: list[str] = []
    remaining = list(titles)

    def title():
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    monkeypatch.setattr(browser_save, "press_ctrl_t", lambda: events.append("ctrl_t") or True)
    monkeypatch.setattr(browser_save, "press_ctrl_l", lambda: events.append("ctrl_l") or True)
    monkeypatch.setattr(browser_save, "active_window_title", title)
    ticks = itertools.count(0.0, 0.5)
    acris_browser.open_document_image(
        CRFN, 3, 6643, 62,
        capture_rows_fn=fake.capture, click_fn=fake.click,
        focus_fn=lambda _h: events.append("focus") or focus_ok,
        key_fn=fake.key, ctrl_a_fn=lambda: True, type_fn=fake.type_text,
        back_fn=fake.back, sleep=lambda _s: None, monotonic=lambda: next(ticks),
    )
    return events


def test_new_tab_opens_only_after_focusing_browser_window(monkeypatch):
    # Ночной сбой 24–25.11.2026 (3876, LOT 62): Ctrl+T ушёл в переднее окно
    # программы, вкладка в Браузере не открылась, а проверка заголовка четыре
    # секунды читало чужое окно. Фокус окна браузера обязан идти первым.
    fake = FakeBrowser()
    events = _run_new_tab(fake, monkeypatch, titles=["Новая вкладка — Яндекс Браузер"])
    assert fake.state == "viewer"
    assert events.index("focus") < events.index("ctrl_t")
    assert fake.typed == [acris_browser.FORM_URL, "6643", "62"]
    # Перед Enter — Delete: автодополнение из истории не должно уводить
    # навигацию на последнюю страницу ACRIS вместо напечатанной формы.
    assert fake.keys[0] == browser_save.VK_DELETE
    assert fake.keys[1] == browser_save.VK_RETURN


def test_new_tab_waits_for_title_and_refocuses(monkeypatch):
    fake = FakeBrowser()
    events = _run_new_tab(
        fake, monkeypatch,
        titles=["Переписка — почта", "Переписка — почта", "Новая вкладка"])
    assert fake.state == "viewer"
    # До признания вкладки новой фокус возвращался окну браузера.
    assert events.count("focus") >= 2


def test_new_tab_foreign_title_types_nothing(monkeypatch):
    # Защита прежняя: чужая вкладка останавливает резерв, текст не печатается.
    fake = FakeBrowser()
    with pytest.raises(acris_browser.AcrisBrowserError, match="не новая вкладка"):
        _run_new_tab(fake, monkeypatch, titles=["Переписка — почта"])
    assert fake.typed == [] and fake.state == "blank"


def test_new_tab_without_focus_sends_no_keys(monkeypatch):
    fake = FakeBrowser()
    with pytest.raises(acris_browser.AcrisBrowserError, match="активировать окно браузера"):
        _run_new_tab(fake, monkeypatch, titles=["Новая вкладка"], focus_ok=False)
    assert fake.typed == [] and fake.state == "blank"


def test_yandex_new_tab_accepts_tablo_ocr_with_unchanged_title(monkeypatch):
    fake = FakeBrowser()
    window = browser_save.BrowserWindow(
        7, "viewer — Яндекс\xa0Браузер", "browser.exe",
        image_path=r"C:\Yandex\YandexBrowser\Application\browser.exe",
    )
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    monkeypatch.setattr(browser_save, "press_ctrl_t", lambda: True)
    monkeypatch.setattr(browser_save, "press_ctrl_l", lambda: True)
    monkeypatch.setattr(browser_save, "active_window_title", lambda: "viewer — Яндекс\xa0Браузер")
    monkeypatch.setattr(browser_save, "grab_window_image", lambda _h: None)

    def capture(_h):
        if fake.state == "blank":
            return [_row("Введите запрос или адрес", (220, 56, 480, 74))]
        return fake.capture(_h)

    ticks = itertools.count(0.0, 0.5)
    acris_browser.open_document_image(
        CRFN, 3, 6643, 62,
        capture_rows_fn=capture, click_fn=fake.click,
        focus_fn=lambda _h: True,
        key_fn=fake.key, ctrl_a_fn=lambda: True, type_fn=fake.type_text,
        back_fn=fake.back, sleep=lambda _s: None, monotonic=lambda: next(ticks),
    )
    assert fake.state == "viewer"
    assert fake.typed == [acris_browser.FORM_URL, "6643", "62"]


def test_yandex_new_tab_fails_closed_when_url_stays_in_omnibox(monkeypatch):
    fake = FakeBrowser()
    window = browser_save.BrowserWindow(
        7, "viewer — Яндекс\xa0Браузер", "browser.exe",
        image_path=r"C:\Yandex\YandexBrowser\Application\browser.exe",
    )
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    monkeypatch.setattr(browser_save, "press_ctrl_t", lambda: True)
    monkeypatch.setattr(browser_save, "active_window_title", lambda: "viewer — Яндекс\xa0Браузер")
    monkeypatch.setattr(browser_save, "grab_window_image", lambda _h: None)
    ticks = itertools.count(0.0, 0.5)
    with pytest.raises(acris_browser.AcrisBrowserError, match="не новая вкладка"):
        acris_browser.open_document_image(
            CRFN, 3, 6643, 62,
            capture_rows_fn=lambda _h: [_row("https://richmondcountyclerk.com/viewer", (220, 56, 560, 74))],
            click_fn=fake.click, focus_fn=lambda _h: True,
            key_fn=fake.key, ctrl_a_fn=lambda: True, type_fn=fake.type_text,
            back_fn=fake.back, sleep=lambda _s: None, monotonic=lambda: next(ticks),
        )
    assert fake.typed == [] and fake.state == "blank"


def test_browser_matches_legacy_row_by_doc_date_and_type_and_clicks_img(monkeypatch):
    from datetime import date

    header = [
        _row("Search Results By Parcel Identifier", (30, 50, 520, 76)),
        _row("Current Search Criteria: Borough: BROOKLYN Block: 8799 Lot: 130", (30, 82, 740, 102)),
        _row("Date Range: To Current Date Document Class: DEED", (30, 106, 680, 126)),
        _row("View", (24, 150, 96, 172)),
        _row("Reel/Pg/File", (120, 150, 240, 172)),
        _row("CRFN", (260, 150, 340, 172)),
        _row("Doc Date", (440, 150, 540, 172)),
        _row("Document Type", (700, 150, 840, 172)),
    ]
    rows_screen = header + [
        _row("DET", (32, 200, 62, 222)),
        _row("IMG", (70, 200, 102, 222)),
        _row("2024000265906", (260, 200, 390, 222)),
        _row("9/11/2024", (445, 200, 545, 222)),
        _row("DEEDO", (705, 200, 775, 222)),
        _row("DET", (32, 250, 62, 272)),
        _row("IMG", (70, 250, 102, 272)),
        _row("1652 / 2258", (125, 250, 230, 272)),
        _row("6/14/1998", (445, 250, 540, 272)),
        _row("DEED", (705, 250, 760, 272)),
    ]
    fake = FakeBrowser()
    fake.capture = lambda _h: (
        list(FORM) if fake.state == "form"
        else list(VIEWER) if fake.state == "viewer"
        else list(rows_screen) if fake.state == "results"
        else []
    )

    def fake_click(_h, x, y):
        fake.clicks.append((x, y))
        if fake.state == "form" and (x, y) == FORM[3].center:
            fake.state = "results"
        elif fake.state == "results" and 245 <= y <= 275 and 55 <= x <= 140:
            fake.state = "viewer"
        return True

    fake.click = fake_click
    window = browser_save.BrowserWindow(
        handle=7, title="ACRIS - Chrome", executable="chrome.exe",
        image_path=r"C:\Chrome\chrome.exe",
    )
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    ticks = itertools.count(0, 10)
    acris_browser.open_document_image(
        "", 3, 8799, 130,
        doc_type="DEED",
        doc_date=date(1998, 6, 14),
        document_id="FT_3100000826110",
        capture_rows_fn=fake.capture,
        click_fn=fake.click,
        focus_fn=lambda _h: True,
        key_fn=fake.key,
        ctrl_a_fn=lambda: True,
        type_fn=fake.type_text,
        open_form_fn=fake.open_form,
        back_fn=fake.back,
        sleep=lambda _s: None,
        monotonic=lambda: next(ticks),
    )
    assert fake.state == "viewer"
    assert any(245 <= y <= 275 and 55 <= x <= 140 for x, y in fake.clicks)


def test_browser_matches_row_by_reel_pg_file():
    rows = [
        _row("View", (24, 150, 96, 172)),
        _row("Reel/Pg/File", (120, 150, 240, 172)),
        _row("1652/2258", (125, 250, 225, 272)),
        _row("DEED", (705, 250, 760, 272)),
    ]
    band = acris_browser.find_document_band(rows, reel_pg_file="1652 / 2258")
    assert band is not None
    assert any("1652/2258" in item.text for item in band[1])


def test_browser_switches_max_rows_to_99_scrolls_and_paginates_next(monkeypatch):
    fake = FakeBrowser()
    stage = {"max_rows": "10", "page": 1, "scrolled": False}

    def capture(_h):
        if fake.state == "form":
            return list(FORM)
        if fake.state == "viewer":
            return list(VIEWER)
        if fake.state != "results":
            return []
        base = [
            _row("Search Results By Parcel Identifier", (30, 50, 520, 76)),
            _row("Records 1 - 120", (30, 90, 200, 110)),
            _row("previous", (220, 90, 290, 110)),
            _row("next", (310, 90, 355, 110)),
            _row("Max Rows", (880, 90, 960, 110)),
            _row(stage["max_rows"], (975, 90, 1020, 110)),
            _row("View", (24, 150, 96, 172)),
            _row("CRFN", (260, 150, 340, 172)),
            _row("Document Type", (700, 150, 840, 172)),
        ]
        if stage["page"] == 1:
            return base + [
                _row("1999000000001", (260, 210, 390, 232)),
                _row("MORTGAGE", (705, 210, 810, 232)),
            ]
        if not stage["scrolled"]:
            return base + [
                _row("2010000000002", (260, 210, 390, 232)),
                _row("DEED", (705, 210, 770, 232)),
            ]
        return base + [
            _row("DET", (32, 300, 62, 322)),
            _row("IMG", (70, 300, 102, 322)),
            _row(CRFN, (260, 300, 390, 322)),
            _row("DEED", (705, 300, 770, 322)),
        ]

    def click(_h, x, y):
        fake.clicks.append((x, y))
        if fake.state == "form" and (x, y) == FORM[3].center:
            fake.state = "results"
        elif fake.state == "results" and 970 <= x <= 1030 and 85 <= y <= 115:
            stage["max_rows"] = "open"
        elif fake.state == "results" and 305 <= x <= 360 and 85 <= y <= 115:
            stage["page"] = 2
            stage["scrolled"] = False
        elif fake.state == "results" and 295 <= y <= 325:
            fake.state = "viewer"
        return True

    def key(vk):
        fake.keys.append(vk)
        if stage["max_rows"] == "open" and vk == browser_save.VK_RETURN:
            stage["max_rows"] = "99"
        elif fake.state == "results" and stage["page"] == 2 and vk == browser_save.VK_NEXT:
            stage["scrolled"] = True
        return True

    fake.capture = capture
    fake.click = click
    fake.key = key
    _run(fake, monkeypatch)
    assert fake.state == "viewer"
    assert stage["max_rows"] == "99"
    assert stage["page"] == 2
    assert browser_save.VK_NEXT in fake.keys


def test_browser_raises_rate_limited_on_http_429(monkeypatch, tmp_path):
    fake = FakeBrowser()
    doctor_calls = []

    def capture(_h):
        if fake.state == "form":
            return list(FORM)
        if fake.state == "viewer":
            return [_row("HTTP 429 Too Many Requests", (100, 120, 480, 150))]
        if fake.state == "results":
            return list(RESULTS)
        return []

    fake.capture = capture
    with pytest.raises(acris_browser.AcrisBrowserError) as exc_info:
        _run(
            fake,
            monkeypatch,
            fail_dir=tmp_path,
            ui_doctor=lambda **kw: doctor_calls.append(kw),
        )
    assert exc_info.value.rate_limited is True
    assert doctor_calls == []


def test_borough_dropdown_matches_real_acris_form_order(monkeypatch):
    # Порядок в реальной форме ACRIS: Select(0), BRONX(1), BROOKLYN(2), MANHATTAN(3), QUEENS(4), STATEN ISLAND(5).
    assert acris_browser.borough_dropdown_steps(1) == 3  # Manhattan
    assert acris_browser.borough_dropdown_steps(2) == 1  # Bronx
    assert acris_browser.borough_dropdown_steps(3) == 2  # Brooklyn
    assert acris_browser.borough_dropdown_steps(4) == 4  # Queens
    assert acris_browser.borough_dropdown_steps(5) == 5  # Staten Island

    fake = FakeBrowser()
    window = browser_save.BrowserWindow(
        handle=7, title="ACRIS - Chrome", executable="chrome.exe",
        image_path=r"C:\Chrome\chrome.exe",
    )
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    ticks = itertools.count(0, 10)
    acris_browser.open_document_image(
        CRFN, 1, 731, 53,
        capture_rows_fn=fake.capture,
        click_fn=fake.click,
        focus_fn=lambda _h: True,
        key_fn=fake.key,
        ctrl_a_fn=lambda: True,
        type_fn=fake.type_text,
        open_form_fn=fake.open_form,
        back_fn=fake.back,
        sleep=lambda _s: None,
        monotonic=lambda: next(ticks),
    )
    assert fake.state == "viewer"
    assert fake.keys.count(browser_save.VK_DOWN) == 3


def test_form_clicks_below_labels_and_combined_ocr_labels(monkeypatch):
    # Реальная вёрстка ACRIS: <input> и <select> стоят ПОД подписями (<br>), а не справа;
    # причём у "Enter Lot: (Entry of 0000...)" поле <input> начинается у левого края подписи.
    form_rows = [
        _row("Select Borough/County:", (80, 100, 260, 118)),
        _row("Select Borough", (80, 126, 220, 146)),
        _row("Enter Block:", (340, 100, 440, 118)),
        _row("Enter Lot: (Entry of 0000 and no unit number indicates all lots)", (520, 100, 960, 118)),
        _row("Search Clear", (80, 290, 210, 316)),
    ]
    fake = FakeBrowser()
    fake.capture = lambda _h: (
        list(form_rows) if fake.state == "form"
        else list(RESULTS) if fake.state == "results"
        else list(VIEWER) if fake.state == "viewer"
        else []
    )

    def click(_h, x, y):
        fake.clicks.append((x, y))
        if fake.state == "form" and 80 <= x <= 145 and 290 <= y <= 316:
            fake.state = "results"
        elif fake.state == "results" and y == RESULTS[1].center[1]:
            fake.state = "viewer"
        return True

    fake.click = click
    _run(fake, monkeypatch)
    assert fake.state == "viewer"
    # Borough попал прямо в <select> ниже подписи
    assert fake.clicks[0] == (150, 136)
    # Block попал под "Enter Block:" (y > 118, x внутри столбца Block 340..440).
    assert 340 <= fake.clicks[1][0] <= 440 and fake.clicks[1][1] > 118
    # Lot больше не адресуется OCR-координатами: из Block переходим Tab.
    assert browser_save.VK_TAB in fake.keys
    assert fake.typed[-2:] == ["6643", "62"]
    # Следующий клик — Search в левой половине склейки "Search Clear".
    assert 80 <= fake.clicks[2][0] <= 145 and 290 <= fake.clicks[2][1] <= 316

    max_rows = _row("Max Rows 10", (880, 90, 1020, 110))
    pt = acris_browser._max_rows_dropdown_point([max_rows], max_rows)
    assert 980 <= pt[0] <= 1020 and pt[1] == 100


def test_missing_lot_alert_is_dismissed_then_form_retries_with_tab_focus(monkeypatch):
    """A missed Lot click must not silently overwrite Block or wait 45 seconds."""
    fake = FakeBrowser()
    form_rows = [
        _row("Select Borough/County:", (80, 100, 260, 118)),
        _row("Select Borough", (80, 126, 220, 146)),
        _row("Enter Block:", (340, 100, 440, 118)),
        _row("Enter Lot: (Entry of 0000 and no unit number indicates all lots)", (520, 100, 960, 118)),
        _row("Search Clear", (80, 290, 210, 316)),
    ]
    form_state = {"focus": "", "block": "", "lot": "", "tab_count": 0, "searches": 0}

    def capture(_handle):
        if fake.state == "validation":
            return [
                *form_rows,
                _row("Please enter Lot.", (610, 70, 820, 92)),
                _row("OK", (890, 140, 930, 162)),
            ]
        if fake.state == "form":
            return list(form_rows)
        if fake.state == "results":
            return list(RESULTS)
        if fake.state == "viewer":
            return list(VIEWER)
        return []

    def click(_handle, x, y):
        fake.clicks.append((x, y))
        if fake.state == "form" and 340 <= x <= 440 and 118 < y < 160:
            form_state["focus"] = "block"
        elif fake.state == "form" and 80 <= x <= 145 and 290 <= y <= 316:
            form_state["searches"] += 1
            fake.state = "results" if form_state["lot"] else "validation"
        elif fake.state == "results" and y == RESULTS[1].center[1]:
            fake.state = "viewer"
        return True

    def key(vk):
        fake.keys.append(vk)
        if fake.state == "validation" and vk == browser_save.VK_RETURN:
            fake.state = "form"
        elif fake.state == "form" and vk == browser_save.VK_TAB and form_state["focus"] == "block":
            form_state["tab_count"] += 1
            # Simulate the first Tab being lost by a flaky remote desktop session.
            if form_state["tab_count"] >= 2:
                form_state["focus"] = "lot"
        return True

    def type_text(text):
        fake.typed.append(text)
        if fake.state == "form" and form_state["focus"] in {"block", "lot"}:
            form_state[form_state["focus"]] = text
        return True

    fake.capture = capture
    fake.click = click
    fake.key = key
    fake.type_text = type_text
    logs: list[str] = []
    _run(fake, monkeypatch, progress=logs.append)

    assert fake.state == "viewer"
    assert form_state["searches"] == 2
    assert form_state["block"] == "6643"
    assert form_state["lot"] == "62"
    assert browser_save.VK_RETURN in fake.keys  # closed native "Please enter Lot" alert
    assert any("один раз повторяю ввод Lot через Tab" in line for line in logs)


def test_repeated_bbl_validation_fails_closed_without_ai_doctor(monkeypatch):
    fake = FakeBrowser()
    form_rows = [
        _row("Select Borough/County:", (80, 100, 260, 118)),
        _row("Select Borough", (80, 126, 220, 146)),
        _row("Enter Block:", (340, 100, 440, 118)),
        _row("Enter Lot: (Entry of 0000 and no unit number indicates all lots)", (520, 100, 960, 118)),
        _row("Search Clear", (80, 290, 210, 316)),
    ]
    state = {"focus": "", "searches": 0}

    def capture(_handle):
        if fake.state == "validation":
            return [
                *form_rows,
                _row("Please enter Lot.", (610, 70, 820, 92)),
                _row("OK", (890, 140, 930, 162)),
            ]
        if fake.state == "form":
            return list(form_rows)
        if fake.state == "results":
            return list(RESULTS)
        if fake.state == "viewer":
            return list(VIEWER)
        return []

    def click(_handle, x, y):
        fake.clicks.append((x, y))
        if fake.state == "form" and 340 <= x <= 440 and 118 < y < 160:
            state["focus"] = "block"
        elif fake.state == "form" and 80 <= x <= 145 and 290 <= y <= 316:
            state["searches"] += 1
            fake.state = "validation"
        return True

    def key(vk):
        fake.keys.append(vk)
        if fake.state == "validation" and vk == browser_save.VK_RETURN:
            fake.state = "form"
        # Simulate a broken focus transition: Lot keeps landing in Block, so
        # the second form submission also triggers the native validation alert.
        return True

    fake.capture = capture
    fake.click = click
    fake.key = key
    doctor_calls: list[object] = []
    with pytest.raises(acris_browser.AcrisBrowserError, match="Please enter Lot"):
        _run(
            fake,
            monkeypatch,
            ui_doctor=lambda **kwargs: doctor_calls.append(kwargs),
        )

    assert state["searches"] == 2  # bounded retry: no indefinite alert loop
    assert fake.state == "validation"
    assert fake._img_clicks == 0
    assert doctor_calls == []


def test_explicit_wrong_bbl_criteria_is_retried_then_fails_closed(monkeypatch):
    fake = FakeBrowser()
    wrong_results = [
        _row("Search Results By Parcel Identifier", (30, 50, 520, 76)),
        _row("Current Search Criteria: Borough: BROOKLYN Block: 73 Lot: 0", (30, 82, 740, 102)),
        _row(CRFN, (150, 200, 320, 222)),
        _row("MORTGAGE", (700, 200, 800, 222)),
    ]
    fake.capture = lambda _h: (
        list(FORM) if fake.state == "form"
        else list(wrong_results) if fake.state == "results"
        else list(VIEWER) if fake.state == "viewer"
        else []
    )
    doctor_calls: list[object] = []
    with pytest.raises(acris_browser.AcrisBrowserError, match="не для запрошенного BBL"):
        _run(fake, monkeypatch, ui_doctor=lambda **kwargs: doctor_calls.append(kwargs))
    assert doctor_calls == []  # Never ask the agent to click a row from the wrong parcel.
    assert fake._img_clicks == 0


def test_cached_img_column_survives_page_down_scroll_without_header(monkeypatch):
    # На верхнем экране есть шапка View и кнопка IMG (x=86), а после Page Down
    # шапка ушла за экран и в нижней строке OCR не прочитал IMG/DET.
    # Запомненный X=86 должен сработать точно в кнопку, а не слева от CRFN (x=260).
    fake = FakeBrowser()
    stage = {"scrolled": False}

    def capture(_h):
        if fake.state == "form":
            return list(FORM)
        if fake.state == "viewer":
            return list(VIEWER)
        if fake.state != "results":
            return []
        if not stage["scrolled"]:
            return [
                _row("Search Results By Parcel Identifier", (30, 50, 520, 76)),
                _row("Records 1 - 12", (30, 90, 200, 110)),
                _row("View", (24, 150, 108, 172)),
                _row("IMG", (70, 210, 102, 232)),
                _row("1999000000001", (260, 210, 390, 232)),
                _row("MORTGAGE", (705, 210, 810, 232)),
            ]
        return [
            _row(CRFN, (260, 300, 390, 322)),
            _row("DEED", (705, 300, 770, 322)),
        ]

    def click(_h, x, y):
        fake.clicks.append((x, y))
        if fake.state == "form" and (x, y) == FORM[3].center:
            fake.state = "results"
        elif fake.state == "results" and 80 <= x <= 102 and 300 <= y <= 322:
            fake.state = "viewer"
        return True

    def key(vk):
        fake.keys.append(vk)
        if fake.state == "results" and vk == browser_save.VK_NEXT:
            stage["scrolled"] = True
        return True

    fake.capture = capture
    fake.click = click
    fake.key = key
    _run(fake, monkeypatch)
    assert fake.state == "viewer"
    assert (86, 311) in fake.clicks


def test_reuse_existing_goes_back_from_viewer_for_same_bbl_without_ctrl_t(monkeypatch):
    fake = FakeBrowser()
    fake.state = "viewer"  # На экране открыт предыдущий документ этого же участка

    same_bbl_results = [
        _row("Search Results By Parcel Identifier", (30, 50, 520, 76)),
        _row("Current Search Criteria: Borough: BROOKLYN Block: 6643 Lot: 62", (30, 82, 740, 102)),
        _row("Records 1 - 2", (30, 110, 160, 130)),
        _row("DET", (32, 200, 62, 222)),
        _row("IMG", (70, 200, 102, 222)),
        _row(CRFN, (260, 200, 390, 222)),
        _row("DEED", (705, 200, 770, 222)),
    ]
    ctrl_t_calls = []
    window = browser_save.BrowserWindow(
        handle=7, title="New York Web Public Inquiry - Chrome", executable="chrome.exe",
        image_path=r"C:\Chrome\chrome.exe",
    )
    monkeypatch.setattr(browser_save, "list_windows", lambda: [window])
    monkeypatch.setattr(browser_save, "active_window_handle", lambda: 7)
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(browser_save, "window_bounds", lambda _h: (0, 0, 1600, 900))
    monkeypatch.setattr(browser_save, "press_ctrl_t", lambda: ctrl_t_calls.append(True) or True)

    def capture(_h):
        if fake.state == "viewer":
            return list(VIEWER)
        if fake.state == "results":
            return list(same_bbl_results)
        return []

    def click(_h, x, y):
        fake.clicks.append((x, y))
        if fake.state == "results" and 70 <= x <= 102 and 200 <= y <= 222:
            fake.state = "viewer"
        return True

    def back():
        if fake.state == "viewer":
            fake.state = "results"
        return True

    ticks = itertools.count(0.0, 0.5)
    acris_browser.open_document_image(
        CRFN, 3, 6643, 62,
        reuse_existing=True,
        capture_rows_fn=capture,
        click_fn=click,
        focus_fn=lambda _h: True,
        key_fn=fake.key,
        ctrl_a_fn=lambda: True,
        type_fn=fake.type_text,
        back_fn=back,
        sleep=lambda _s: None,
        monotonic=lambda: next(ticks),
    )
    assert fake.state == "viewer"
    assert ctrl_t_calls == []
    assert (86, 211) in fake.clicks
    assert not acris_browser.results_match_bbl(same_bbl_results, 3, 6643, 999)
    assert not acris_browser.results_match_bbl(same_bbl_results, 1, 6643, 62)


def test_browser_respects_active_rate_limit_cooldown_before_opening(monkeypatch):
    fake = FakeBrowser()
    now = {"t": 100.0}
    sleeps = []
    logs = []
    monkeypatch.setattr(acris_viewer, "_rate_limit_remaining", lambda: 2.0)

    def fake_sleep(sec):
        sleeps.append(sec)
        now["t"] += sec

    _run(
        fake, monkeypatch,
        respect_cooldown=True,
        progress=logs.append,
        sleep=fake_sleep,
        monotonic=lambda: now["t"],
    )
    assert fake.state == "viewer"
    assert sum(sleeps) >= 2.0
    assert any("охлаждения" in line for line in logs)




