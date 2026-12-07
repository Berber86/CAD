"""Browser list discovery is an offline fake; no network or real clicks."""
from datetime import date

import pytest

import acris
import acris_browser as browser
import acris_viewer
import browser_save
import deed_intake


def row(text, x, y, width=100):
    return acris_viewer.ScreenText(text, (x, y, x + width, y + 20))


def top_screen(lot=72, borough='BROOKLYN', count=3):
    return [row('Search Results', 10, 10),
            row(f'Current Search Criteria: Borough: {borough} Block: 6252 Lot: {lot}', 10, 40, 700),
            row(f'Records 1 - {count}', 10, 80), row('Max Rows 99', 850, 80),
            row('View', 10, 130), row('CRFN', 200, 130), row('Doc Date', 400, 130),
            row('Recorded', 520, 130), row('Document Type', 700, 130), row('Pages', 850, 130),
            *document('2023000000001', '01/01/2023', 'DEED', 200),
            *document('2022000000002', '01/01/2022', 'MORTGAGE', 250)]


def document(crfn, when, kind, y):
    return [row('IMG', 20, y), row(crfn, 200, y, 150), row(when, 400, y), row(kind, 710, y)]


def fake_collect(monkeypatch, screens, **kwargs):
    window = browser_save.BrowserWindow(handle=7, title='ACRIS', executable='chrome.exe', image_path='')
    monkeypatch.setattr(browser_save, 'list_windows', lambda: [window])
    monkeypatch.setattr(browser_save, 'active_window_handle', lambda: 7)
    monkeypatch.setattr(browser_save, 'window_bounds', lambda _: (0, 0, 1600, 900))
    state = {'screen': 0}
    def capture(_): return screens[state['screen']]
    def key(vk):
        if vk == browser.VK_NEXT: state['screen'] = min(state['screen'] + 1, len(screens) - 1)
        if vk == browser.VK_HOME: state['screen'] = 0
        return True
    return browser.collect_bbl_documents(3, 6252, 72, open_results_fn=lambda *a, **k: screens[0],
                                         capture_rows_fn=capture, focus_fn=lambda _: True, key_fn=key,
                                         sleep=lambda _: None, **kwargs)


def test_browser_list_reads_all_scrolled_rows_before_selecting(monkeypatch):
    screens = [top_screen(), document('2001000000003', '02/01/2001', 'DEED', 200)]
    result = fake_collect(monkeypatch, screens)
    assert [(r.crfn, r.doc_type, r.doc_date) for r in result] == [
        ('2023000000001', 'DEED', date(2023, 1, 1)),
        ('2022000000002', 'MORTGAGE', date(2022, 1, 1)),
        ('2001000000003', 'DEED', date(2001, 2, 1)),
    ]


def test_browser_list_rejects_wrong_bbl_and_incomplete_ocr(monkeypatch):
    with pytest.raises(browser.AcrisBrowserError, match='Borough, Block'):
        fake_collect(monkeypatch, [top_screen(lot=73)])
    with pytest.raises(browser.AcrisBrowserError, match='не полностью'):
        fake_collect(monkeypatch, [top_screen()], max_scrolls=1)


def test_browser_legacy_reel_does_not_use_dates_as_identifier():
    result = browser._browser_screen_documents(
        [row('1652/2258', 200, 200), row('06/14/1998', 400, 200), row('DEED', 710, 200)],
        type_column=(680, 850))
    assert len(result) == 1 and result[0].reel_pg_file == '1652/2258'
    assert result[0].doc_date == date(1998, 6, 14)


@pytest.mark.parametrize('mode', ['auto', 'list_img'])
def test_unavailable_sources_use_browser_list_and_img(tmp_path, monkeypatch, mode):
    records = [acris.AcrisRow(crfn='2023000000001', doc_type='DEED', doc_date=date(2023, 1, 1)),
               acris.AcrisRow(reel_pg_file='1652/2258', doc_type='DEED', doc_date=date(1998, 6, 14))]
    steps = []
    def browser_list(code, block, lot, **kw):
        steps.append(('list', code, block, lot))
        return records
    monkeypatch.setattr(browser, 'collect_bbl_documents', browser_list)
    monkeypatch.setattr(browser, 'open_document_image', lambda crfn, *a, **kw: steps.append(('img', crfn, kw.get('reel_pg_file'), kw.get('reuse_existing'))))
    def save(_url, destination, **kw):
        assert kw['already_open'] is True
        destination.write_bytes(b'%PDF-1.4 test')
        return destination, 'browser'
    monkeypatch.setattr(acris_viewer, 'download_pdf_via_viewer', save)
    def direct(*_):
        steps.append(('direct',))
        raise acris.AcrisBlocked('403')
    def open_data(*_):
        steps.append(('open_data',))
        raise acris.AcrisError('503')
    result = deed_intake.collect_deeds(block=6252, lot=72, borough='Brooklyn', folder=tmp_path,
        acris_fetch_page=direct, acris_open_data_fetcher=open_data, acris_open_mode=mode,
        acris_id_fetcher=lambda _: pytest.fail('browser records do not require Open Data'), search_pages=False)
    assert result.ok and len(result.records) == 2
    assert ('img', '2023000000001', '', True) in steps
    assert ('img', '', '1652/2258', True) in steps
    assert steps[0][0] == ('direct' if mode == 'auto' else 'list')
    if mode == 'list_img':
        assert not any(step[0] == 'direct' for step in steps)
