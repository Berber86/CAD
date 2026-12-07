"""Pagination and per-lot failure isolation for browser-first ACRIS discovery."""
from datetime import date

import pytest

import acris
import acris_browser as browser
import acris_viewer
import browser_save
import deed_intake
from test_acris_browser_list_fallback import document, row, top_screen


def test_browser_collects_next_page_before_choosing_new_or_old(monkeypatch):
    first = top_screen(count=10)
    first.append(row('next', 350, 80))
    for i in range(3, 11):
        first.extend(document(f'{2000000000000 + i}', f'01/{i:02d}/2000', 'DEED', 250 + i * 40))
    # Force a ten-row page: the selector may fail to switch to 99.
    first = [r for r in first if r.text != 'Max Rows 99'] + [row('Max Rows 10', 850, 80)]
    second = [row('Search Results', 10, 10), row('Records 11 - 12', 10, 80),
              row('Max Rows 10', 850, 80),
              *document('1999000000011', '01/01/1999', 'DEED', 200),
              *document('1998000000012', '01/01/1998', 'DEED', 250)]
    state = {'page': 0}
    window = browser_save.BrowserWindow(handle=7, title='ACRIS', executable='chrome.exe', image_path='')
    monkeypatch.setattr(browser_save, 'list_windows', lambda: [window])
    monkeypatch.setattr(browser_save, 'active_window_handle', lambda: 7)
    monkeypatch.setattr(browser_save, 'window_bounds', lambda _: (0, 0, 1600, 900))
    def capture(_): return first if state['page'] == 0 else second
    def click(_h, _x, _y): state['page'] = 1; return True
    items = browser.collect_bbl_documents(3, 6252, 72, open_results_fn=lambda *a, **k: first,
        capture_rows_fn=capture, focus_fn=lambda _: True, key_fn=lambda _: True,
        click_fn=click, sleep=lambda _: None)
    assert len(items) == 12
    selected = deed_intake.rcclerk.choose_documents(
        [deed_intake._acris_as_clerk_row(r, i) for i, r in enumerate(items)], role='our')
    assert [r.endorsement_id for r, _ in selected] == ['2023000000001', '1998000000012']


def test_browser_list_failure_is_isolated_and_reported(tmp_path, monkeypatch):
    calls = []
    def browser_list(code, block, lot, **_kw):
        calls.append(lot)
        if lot == 72:
            raise browser.AcrisBrowserError('неполный список')
        return [acris.AcrisRow(crfn='2023000000001', doc_type='DEED', doc_date=date(2023, 1, 1))]
    monkeypatch.setattr(browser, 'collect_bbl_documents', browser_list)
    monkeypatch.setattr(browser, 'open_document_image', lambda *_a, **_k: None)
    def save(_url, destination, **_kwargs):
        destination.write_bytes(b'%PDF-1.4 fake')
        return destination, 'browser'
    monkeypatch.setattr(acris_viewer, 'download_pdf_via_viewer', save)
    def direct(*_): raise acris.AcrisBlocked('403')
    def data(*_): raise acris.AcrisError('503')
    result = deed_intake.collect_deeds(block=6252, lot=72, neighbours=[73, 70], borough='Brooklyn',
        folder=tmp_path, acris_fetch_page=direct, acris_open_data_fetcher=data, search_pages=False)
    assert calls == [72, 70, 73]
    assert len(result.records) == 2
    assert any('лот 72' in entry and 'неполный список' in entry for entry in result.missing)
    assert all('LOT 72' not in entry.file for entry in result.records)


def test_unverified_next_page_is_not_silently_treated_as_complete(monkeypatch):
    screen = top_screen(count=10)
    screen.append(row('next', 350, 80))
    screen = [r for r in screen if r.text != 'Max Rows 99'] + [row('Max Rows 10', 850, 80)]
    for i in range(3, 11):
        screen.extend(document(f'{2000000000000+i}', f'01/{i:02d}/2000', 'DEED', 250 + i*40))
    window = browser_save.BrowserWindow(handle=7, title='ACRIS', executable='chrome.exe', image_path='')
    monkeypatch.setattr(browser_save, 'list_windows', lambda: [window])
    monkeypatch.setattr(browser_save, 'active_window_handle', lambda: 7)
    monkeypatch.setattr(browser_save, 'window_bounds', lambda _: (0, 0, 1600, 900))
    with pytest.raises(browser.AcrisBrowserError, match='следующая страница'):
        browser.collect_bbl_documents(3, 6252, 72, open_results_fn=lambda *a, **k: screen,
            capture_rows_fn=lambda _: screen, focus_fn=lambda _: True, key_fn=lambda _: True,
            click_fn=lambda *_: True, sleep=lambda _: None)
