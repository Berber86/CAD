"""Шаг 0 по ACRIS: диспетчер районов и проход на настоящей странице.

Staten Island остаётся за Клерком Ричмонда; Manhattan/Bronx/Brooklyn/Queens
идёт в ACRIS: список сразу по 99 строк, выбор Deed/Mortgage тем же правилом,
document_id по CRFN, документ — фейковым загрузчиком (читалка проверяется
отдельно в tests/test_acris_viewer.py). Сети нет.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

import deed_intake
import deed_pages
import rcclerk

DATA = Path(__file__).resolve().parent / "data"
RESULTS_HTML = (DATA / "acris_results_manhattan_731_53.html").read_text(encoding="utf-8")
DOC_ID = "2024101000085001"


def _downloader(row, destination):
    destination.write_bytes(b"%PDF-1.4 fake deed")
    return destination, "browser"


def _empty_pages(_pdf):
    return deed_pages.DescriptionPages()


def test_source_name_by_borough():
    assert deed_intake.step0_source_name("Staten Island") == "Richmond County Clerk"
    assert deed_intake.step0_source_name("Richmond County") == "Richmond County Clerk"
    assert deed_intake.step0_source_name("Manhattan") == "ACRIS"
    assert deed_intake.step0_source_name("Queens") == "ACRIS"
    assert deed_intake.step0_source_name("Westchester") == ""
    assert deed_intake.step0_source_name("") == ""


def test_acris_log_label_distinguishes_crfn_from_document_id():
    import acris

    row = acris.AcrisRow(
        crfn="2025000198123",
        document_id="2025072100945001",
        doc_type="MTGE",
        doc_date=datetime(2025, 7, 8).date(),
    )
    label = deed_intake._acris_row_label(row)
    assert "CRFN 2025000198123" in label
    assert "document_id 2025072100945001" in label
    assert "2025-07-08" in label


def test_unknown_borough_is_rejected_before_any_site(tmp_path):
    with pytest.raises(ValueError, match="ACRIS"):
        deed_intake.collect_deeds(block=1, lot=1, borough="Westchester", folder=tmp_path)
    with pytest.raises(ValueError):
        deed_intake.collect_deeds(block=1, lot=1, borough="", folder=tmp_path)


def test_acris_collect_on_real_page(tmp_path):
    calls: list[tuple[int, int, int]] = []

    def fetch_page(code, block, lot, page):
        calls.append((code, block, page))
        return RESULTS_HTML

    outcome = deed_intake.collect_deeds(
        block=731, lot=53, borough="Manhattan",
        neighbours=[54], folder=tmp_path,
        acris_fetch_page=fetch_page,
        acris_id_fetcher=lambda crfn: DOC_ID,
        acris_downloader=_downloader,
        page_finder=_empty_pages,
    )
    assert outcome.ok
    by_file = {record.file: record for record in outcome.records}
    # На странице один Deed (2024) и свежая Mortgage (2026): свежий Deed — NEW,
    # старого второго Deed нет. Сосед получает только NEW.
    assert set(by_file) == {"OUR LOT 53 NEW.pdf", "LOT 54 NEW.pdf"}
    ours = by_file["OUR LOT 53 NEW.pdf"]
    assert ours.doc_type == "DEED"
    assert ours.endorsement_id == DOC_ID
    assert ours.source_url.endswith(f"doc_id={DOC_ID}")
    assert any("CRFN 2024000265906" in note for note in ours.notes)
    # Район — кодом 1 (Manhattan), список читается один раз на лот (страниц нет дальше).
    assert calls == [(1, 731, 1), (1, 731, 1)]
    assert (tmp_path / "_manifest.json").is_file()


def test_failed_document_is_skipped_and_intake_continues_to_documents_and_neighbour_lot(tmp_path):
    import acris

    rows_by_lot = {
        8: [
            acris.AcrisRow(
                crfn="2023000000001", document_id="2023010100000001",
                doc_type="DEED", doc_date=datetime(2023, 1, 1).date(),
            ),
            acris.AcrisRow(
                crfn="1998000000001", document_id="1998061400000001",
                doc_type="DEED", doc_date=datetime(1998, 6, 14).date(),
            ),
        ],
        9: [
            acris.AcrisRow(
                crfn="2021000000001", document_id="2021010100000001",
                doc_type="DEED", doc_date=datetime(2021, 1, 1).date(),
            ),
        ],
    }
    attempted: list[str] = []
    progress: list[str] = []

    def download(row, destination):
        attempted.append(row.endorsement_id)
        if len(attempted) == 1:
            raise rcclerk.ManualStepNeeded("ACRIS browser validation failed")
        Path(destination).write_bytes(b"%PDF-1.4 fallback deed")
        return Path(destination), "browser"

    outcome = deed_intake.collect_deeds(
        block=1330,
        lot=8,
        borough="Brooklyn",
        neighbours=[9],
        folder=tmp_path,
        acris_fetch_page=lambda *_args: (_ for _ in ()).throw(
            acris.AcrisBlocked("ACRIS ответил 403")
        ),
        acris_open_data_fetcher=lambda _code, _block, lot: rows_by_lot[lot],
        acris_downloader=download,
        page_finder=_empty_pages,
        progress=progress.append,
    )

    assert attempted == [
        "2023010100000001", "1998061400000001", "2021010100000001",
    ]
    assert outcome.ok
    assert {record.file for record in outcome.records} == {
        "OUR LOT 8 OLD.pdf", "LOT 9 NEW.pdf",
    }
    assert any("OUR LOT 8 NEW: нужен ручной шаг" in item for item in outcome.missing)
    assert any("пропускаю только этот документ и продолжаю сбор остальных" in line for line in progress)


def test_acris_blocked_list_is_reported_not_faked(tmp_path):
    import acris

    def fetch_page(code, block, lot, page):
        raise acris.AcrisBlocked("ACRIS показал страницу отказа")

    outcome = deed_intake.collect_deeds(
        block=731, lot=53, borough="Brooklyn", folder=tmp_path,
        acris_fetch_page=fetch_page,
        acris_id_fetcher=lambda crfn: DOC_ID,
        acris_downloader=_downloader,
        page_finder=_empty_pages,
    )
    assert not outcome.ok
    assert any("страницей отказа ACRIS" in item for item in outcome.missing)


def test_acris_empty_page_reports_text_snippet(tmp_path):
    # Страница пришла, но строк не распозналось: в причине — образец текста
    # страницы, чтобы отличить «документов нет» от «страница устроена иначе»
    # (живой случай 3870: сбор дал 0 документов без видимой причины).
    def fetch_page(code, block, lot, page):
        return "<html><body><p>Search Results No records found for this BBL</p></body></html>"

    outcome = deed_intake.collect_deeds(
        block=1492, lot=42, borough="Manhattan", folder=tmp_path,
        acris_fetch_page=fetch_page,
        acris_id_fetcher=lambda crfn: DOC_ID,
        acris_downloader=_downloader,
        page_finder=_empty_pages,
    )
    assert not outcome.ok
    assert any("нет строк документов" in item and "No records found" in item
               for item in outcome.missing)


def test_acris_fresh_document_falls_back_to_browser_click(tmp_path, monkeypatch):
    # Живой случай 3876: свежий CRFN NYC Open Data ещё не знает — документ
    # не пропускается, а открывается браузерным резервом (клик IMG), и PDF
    # качает та же читалка в режиме already_open.
    import acris_browser
    import acris_viewer

    opened = []
    downloaded = []

    def fake_open(crfn, code, block, lot, **kwargs):
        opened.append((crfn, code, block, lot))

    def fake_viewer(url, destination, **kwargs):
        downloaded.append((url, kwargs.get("already_open")))
        destination.write_bytes(b"%PDF-1.4 fresh deed")
        return destination, "browser"

    monkeypatch.setattr(acris_browser, "open_document_image", fake_open)
    monkeypatch.setattr(acris_viewer, "download_pdf_via_viewer", fake_viewer)

    def no_id(_crfn):
        raise RuntimeError("NYC Open Data не знает CRFN")

    outcome = deed_intake.collect_deeds(
        block=731, lot=53, borough="Manhattan",
        neighbours=[54], folder=tmp_path,
        acris_fetch_page=lambda code, block, lot, page: RESULTS_HTML,
        acris_id_fetcher=no_id,
        page_finder=_empty_pages,
    )
    assert outcome.ok
    assert {record.file for record in outcome.records} == {"OUR LOT 53 NEW.pdf", "LOT 54 NEW.pdf"}
    assert opened and all(code == 1 and block == 731 for _crfn, code, block, _lot in opened)
    assert downloaded and all(already for _url, already in downloaded)
    assert any("клик IMG" in note or "кликом IMG" in note for note in outcome.notes)


def _page_html(crfn: str, *, has_next: bool) -> str:
    nxt = '<a href="?page=2">next</a>' if has_next else ""
    return (
        "<html><body>Records 1 - 1 " + nxt + "<table>"
        "<tr><td>CRFN</td><td>Lot</td><td>Partial</td><td>Doc Date</td>"
        "<td>Recorded / Filed</td><td>Document Type</td><td>Pages</td></tr>"
        f"<tr><td>{crfn}</td><td>53</td><td>ENTIRE LOT</td><td>9/11/2024</td>"
        "<td>10/10/2024 3:00:18 PM</td><td>DEED</td><td>8</td></tr>"
        "</table></body></html>"
    )


def test_acris_rows_follow_next_pages():
    seen_pages: list[int] = []
    pages = {1: _page_html("2024000000001", has_next=True),
             2: _page_html("2024000000002", has_next=False)}

    def fetch_page(code, block, lot, page):
        seen_pages.append(page)
        return pages[page]

    rows = deed_intake._fetch_acris_rows(1, 731, 53, fetch_page)
    assert [row.crfn for row in rows] == ["2024000000001", "2024000000002"]
    assert seen_pages == [1, 2]


def test_make_acris_downloader_opens_viewer_url(tmp_path):
    seen = {}

    def viewer(url, destination, **kwargs):
        seen["url"] = url
        seen["downloads_dir"] = kwargs.get("downloads_dir")
        return Path(destination), "browser"

    download = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path / "dl", viewer_download=viewer,
    )
    row = rcclerk.DeedRow(endorsement_id=DOC_ID, doc_type="DEED")
    saved, rung = download(row, tmp_path / "x.pdf")
    assert rung == "browser"
    assert seen["url"].endswith(f"DocumentImageView?doc_id={DOC_ID}")
    assert seen["downloads_dir"] == tmp_path / "dl"


def test_make_acris_downloader_passes_warmup_url(tmp_path):
    seen = {}

    def viewer(url, destination, **kwargs):
        seen.update(kwargs)
        return Path(destination), "browser"

    warm = "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL?borough=1&block=731&lot=53"
    download = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path / "dl", viewer_download=viewer, warmup_url=warm,
    )
    row = rcclerk.DeedRow(endorsement_id=DOC_ID, doc_type="DEED")
    download(row, tmp_path / "x.pdf")
    assert seen["warmup_url"] == warm


def test_make_acris_downloader_passes_long_captcha_wait(tmp_path):
    seen = {}

    def viewer(url, destination, **kwargs):
        seen.update(kwargs)
        return Path(destination), "browser"

    download = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path / "dl", viewer_download=viewer,
        download_wait_sec=deed_intake.PDF_WAIT_LONG_SEC,
    )
    row = rcclerk.DeedRow(endorsement_id=DOC_ID, doc_type="DEED")
    download(row, tmp_path / "x.pdf")
    assert seen["download_wait_sec"] == 300.0


def test_acris_falls_back_to_open_data_when_direct_post_returns_307(tmp_path):
    from datetime import date, datetime
    import acris

    def blocked_fetch(code, block, lot, page):
        raise acris.AcrisBlocked("ACRIS ответил 307 (→ /DS/DocumentSearch/BBL) вместо результатов")

    def open_data_fetch(code, block, lot):
        if lot == 8:
            return [
                acris.AcrisRow(
                    crfn="2024000265906",
                    doc_type="DEEDO",
                    doc_date=date(2024, 9, 11),
                    recorded=datetime(2024, 10, 10, 15, 0, 18),
                    document_id=DOC_ID,
                ),
                acris.AcrisRow(
                    crfn="",
                    doc_type="DEED",
                    doc_date=date(1998, 6, 14),
                    document_id="FT_3100000826110",
                ),
            ]
        return [
            acris.AcrisRow(
                crfn=f"202300000000{lot}",
                doc_type="DEED",
                doc_date=date(2023, 5, 1),
                document_id=f"202305010000000{lot}",
            )
        ]

    seen_urls = []

    def viewer(url, destination, **kwargs):
        seen_urls.append((url, destination.name))
        Path(destination).write_bytes(b"%PDF-1.4 ok")
        return Path(destination), "browser"

    outcome = deed_intake.collect_deeds(
        block=1330, lot=8, borough="Brooklyn",
        neighbours=[7, 9], folder=tmp_path,
        acris_fetch_page=blocked_fetch,
        acris_open_data_fetcher=open_data_fetch,
        acris_downloader=deed_intake.make_acris_downloader(
            downloads_dir=tmp_path / "dl", viewer_download=viewer,
        ),
        page_finder=_empty_pages,
    )
    assert outcome.ok
    assert {r.file for r in outcome.records} == {
        "OUR LOT 8 NEW.pdf", "OUR LOT 8 OLD.pdf", "LOT 7 NEW.pdf", "LOT 9 NEW.pdf",
    }
    assert any("doc_id=FT_3100000826110" in url for url, _ in seen_urls)
    assert any("резерв NYC Open Data" in note for note in outcome.notes)


def test_acris_blocked_with_empty_open_data_reports_both(tmp_path):
    import acris

    outcome = deed_intake.collect_deeds(
        block=1330, lot=8, borough="Brooklyn", folder=tmp_path,
        acris_fetch_page=lambda c, b, l, pg: (_ for _ in ()).throw(acris.AcrisBlocked("ACRIS ответил 307")),
        acris_open_data_fetcher=lambda c, b, l: [],
        acris_downloader=_downloader,
        page_finder=_empty_pages,
    )
    assert not outcome.ok
    assert any("страницей отказа ACRIS" in item and "NYC Open Data" in item for item in outcome.missing)


def test_acris_live_browser_pacing_between_documents(tmp_path, monkeypatch):
    import acris_viewer
    import browser_save
    import time

    sleeps: list[float] = []
    monkeypatch.setattr(browser_save, "available", lambda: True)
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    def fake_viewer(url, destination, **_kwargs):
        Path(destination).write_bytes(b"%PDF-1.4 ok")
        return Path(destination), "browser"

    monkeypatch.setattr(acris_viewer, "download_pdf_via_viewer", fake_viewer)

    html = (
        "<html><body>Records 1 - 2<table>"
        "<tr><td>CRFN</td><td>Lot</td><td>Partial</td><td>Doc Date</td>"
        "<td>Recorded / Filed</td><td>Document Type</td><td>Pages</td></tr>"
        "<tr><td>2023000000008</td><td>8</td><td>ENTIRE LOT</td><td>12/8/2023</td>"
        "<td>12/15/2023 1:00:00 PM</td><td>DEED</td><td>10</td></tr>"
        "<tr><td>1998000000008</td><td>8</td><td>ENTIRE LOT</td><td>6/14/1998</td>"
        "<td>7/1/1998 1:00:00 PM</td><td>DEED</td><td>4</td></tr>"
        "</table></body></html>"
    )

    outcome = deed_intake.collect_deeds(
        block=1330, lot=8, borough="Brooklyn", folder=tmp_path,
        acris_fetch_page=lambda _c, _b, _l, _pg: html,
        acris_id_fetcher=lambda crfn: f"2023120800{crfn[-6:]}",
        page_finder=_empty_pages,
        downloads_dir=tmp_path / "dl",
    )
    assert outcome.ok
    assert len(outcome.records) == 2
    assert round(sum(sleeps), 2) == 2.5


def test_acris_open_mode_from_config():
    assert deed_intake.normalize_acris_open_mode(None) == "auto"
    assert deed_intake.normalize_acris_open_mode("LIST_IMG") == "list_img"
    assert deed_intake.normalize_acris_open_mode("direct") == "direct"
    assert deed_intake.acris_open_mode_from_config({"deed_intake": {"acris_open_mode": "list_img"}}) == "list_img"
    assert deed_intake.acris_open_mode_from_config({}) == "auto"


def test_make_acris_downloader_falls_back_to_browser_list_img_on_non_429(tmp_path):
    import acris
    from datetime import date

    seen = []

    def failing_viewer(url, destination, **_kw):
        seen.append(("direct", url))
        raise rcclerk.ManualStepNeeded("HTTP 405 Method Not Allowed", url, reason="http_error")

    def fake_row_opener(clerk_row, acris_row, destination, options):
        seen.append(("list_img", clerk_row.endorsement_id, acris_row.doc_type if acris_row else ""))
        assert "warmup_url" not in options
        Path(destination).write_bytes(b"%PDF-1.4 fallback")
        return Path(destination), "browser"

    meta = acris.AcrisRow(
        crfn="", doc_type="DEED", doc_date=date(1998, 6, 14), recorded=None,
        reel_pg_file="1652/2258", document_id="FT_3100000826110",
    )
    dl = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path,
        warmup_url="https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
        viewer_download=failing_viewer,
        row_opener=fake_row_opener,
        row_meta={"FT_3100000826110": meta},
    )
    row = rcclerk.DeedRow("FT_3100000826110", "DEED", date(1998, 6, 14), "", "")
    saved, rung = dl(row, tmp_path / "out.pdf")
    assert rung == "browser"
    assert saved.read_bytes() == b"%PDF-1.4 fallback"
    assert seen == [
        ("direct", acris.document_image_url("FT_3100000826110")),
        ("list_img", "FT_3100000826110", "DEED"),
    ]


def test_make_acris_downloader_falls_back_to_list_img_on_429(tmp_path):
    seen = []

    def rate_limited_viewer(url, destination, **_kw):
        seen.append(("direct", url))
        raise rcclerk.ManualStepNeeded("HTTP 429 Too Many Requests", url, reason="rate_limit")

    def rescue_row_opener(clerk_row, acris_row, destination, options):
        seen.append(("list_img", clerk_row.endorsement_id))
        Path(destination).write_bytes(b"%PDF-1.4 rescued via list_img")
        return Path(destination), "browser"

    logs = []
    dl_429_ok = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path,
        progress=logs.append,
        viewer_download=rate_limited_viewer,
        row_opener=rescue_row_opener,
    )
    row = rcclerk.DeedRow("2024101000085001", "DEED", None, "", "")
    saved, rung = dl_429_ok(row, tmp_path / "x.pdf")
    assert rung == "browser"
    assert saved.read_bytes() == b"%PDF-1.4 rescued via list_img"
    assert [step for step, _ in seen] == ["direct", "list_img"]
    assert any("HTTP 429" in line and "2-й путь" in line for line in logs)

    # Если оба пути упёрлись в 429 — возвращается ManualStepNeeded с reason='rate_limit'.
    def both_429(*_a):
        raise rcclerk.ManualStepNeeded("HTTP 429 на списке", reason="rate_limit")

    dl_429_fail = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path,
        viewer_download=rate_limited_viewer,
        row_opener=both_429,
    )
    with pytest.raises(rcclerk.ManualStepNeeded) as exc_info:
        dl_429_fail(row, tmp_path / "x2.pdf")
    assert exc_info.value.reason == "rate_limit"


def test_make_acris_downloader_skips_fallback_in_direct_mode_or_disabled(tmp_path):
    called = []

    dl_direct = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path,
        open_mode="direct",
        viewer_download=lambda u, d, **k: (_ for _ in ()).throw(
            rcclerk.ManualStepNeeded("HTTP 405", u, reason="http_error")
        ),
        row_opener=lambda *a: called.append(a),
    )
    row = rcclerk.DeedRow("2024101000085001", "DEED", None, "", "")
    with pytest.raises(rcclerk.ManualStepNeeded):
        dl_direct(row, tmp_path / "y.pdf")
    assert called == []

    dl_off = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path,
        browser_fallback=False,
        viewer_download=lambda u, d, **k: (_ for _ in ()).throw(
            rcclerk.ManualStepNeeded("HTTP 429", u, reason="rate_limit")
        ),
        row_opener=lambda *a: called.append(a),
    )
    with pytest.raises(rcclerk.ManualStepNeeded) as exc_info:
        dl_off(row, tmp_path / "z.pdf")
    assert exc_info.value.reason == "rate_limit"
    assert called == []


def test_make_acris_downloader_list_img_mode_prefers_browser_list(tmp_path):
    seen = []

    dl = deed_intake.make_acris_downloader(
        downloads_dir=tmp_path,
        open_mode="list_img",
        viewer_download=lambda *a, **k: seen.append("direct") or (tmp_path / "a.pdf", "browser"),
        row_opener=lambda r, m, dest, opt: (
            seen.append("list_img") or Path(dest).write_bytes(b"%PDF-1.4 list"),
            (Path(dest), "browser"),
        )[1],
    )
    row = rcclerk.DeedRow("2024101000085001", "DEED", None, "", "")
    saved, _ = dl(row, tmp_path / "z.pdf")
    assert saved.read_bytes() == b"%PDF-1.4 list"
    assert seen == ["list_img"]


def test_collect_deeds_acris_falls_back_for_legacy_old_deed_without_crfn(tmp_path, monkeypatch):
    import acris_browser
    import acris_viewer

    opened = []
    monkeypatch.setattr(
        acris_browser,
        "open_document_image",
        lambda crfn, code, block, lot, **kw: opened.append((crfn, code, block, lot, kw)),
    )

    def fake_viewer(url, destination, **kwargs):
        if not kwargs.get("already_open"):
            raise rcclerk.ManualStepNeeded("HTTP 405 Method Not Allowed", url, reason="http_error")
        Path(destination).write_bytes(b"%PDF-1.4 legacy")
        return Path(destination), "browser"

    monkeypatch.setattr(acris_viewer, "download_pdf_via_viewer", fake_viewer)

    import acris
    outcome = deed_intake.collect_deeds(
        block=1330, lot=8, borough="Brooklyn", folder=tmp_path,
        acris_fetch_page=lambda c, b, l, pg: (_ for _ in ()).throw(acris.AcrisBlocked("403")),
        acris_open_data_fetcher=lambda c, b, l: [
            acris.AcrisRow(
                crfn="", doc_type="DEED",
                doc_date=datetime(1998, 6, 14).date(),
                recorded=datetime(1998, 6, 20),
                reel_pg_file="1652/2258",
                document_id="FT_3100000826110",
            )
        ],
        page_finder=_empty_pages,
        downloads_dir=tmp_path / "dl",
    )
    assert outcome.ok
    assert [r.file for r in outcome.records] == ["OUR LOT 8 NEW.pdf"]
    assert len(opened) == 1
    assert opened[0][0] == ""
    assert opened[0][4]["doc_type"] == "DEED"
    assert opened[0][4]["doc_date"] == datetime(1998, 6, 14).date()
    assert opened[0][4]["reel_pg_file"] == "1652/2258"
    assert opened[0][4]["document_id"] == "FT_3100000826110"


def test_collect_deeds_acris_sets_reuse_existing_on_second_doc_of_same_lot(tmp_path, monkeypatch):
    import acris
    import acris_browser
    import acris_viewer

    seen_reuse = []
    monkeypatch.setattr(
        acris_browser,
        "open_document_image",
        lambda crfn, code, block, lot, **kw: seen_reuse.append((crfn, lot, kw.get("reuse_existing"))),
    )

    def fake_viewer(url, destination, **kwargs):
        if not kwargs.get("already_open"):
            raise rcclerk.ManualStepNeeded("HTTP 405 Method Not Allowed", url, reason="http_error")
        Path(destination).write_bytes(b"%PDF-1.4 ok")
        return Path(destination), "browser"

    monkeypatch.setattr(acris_viewer, "download_pdf_via_viewer", fake_viewer)

    outcome = deed_intake.collect_deeds(
        block=1330, lot=8, borough="Brooklyn", neighbours=[9], folder=tmp_path,
        acris_fetch_page=lambda c, b, l, pg: (_ for _ in ()).throw(acris.AcrisBlocked("403")),
        acris_open_data_fetcher=lambda c, b, l: (
            [
                acris.AcrisRow(
                    crfn="2024000265906", doc_type="DEEDO",
                    doc_date=datetime(2024, 9, 11).date(),
                    recorded=datetime(2024, 10, 10),
                    document_id="2024101000085001",
                ),
                acris.AcrisRow(
                    crfn="", doc_type="DEED",
                    doc_date=datetime(1998, 6, 14).date(),
                    recorded=datetime(1998, 6, 20),
                    document_id="FT_3100000826110",
                ),
            ]
            if l == 8
            else [
                acris.AcrisRow(
                    crfn="2023000000009", doc_type="DEED",
                    doc_date=datetime(2023, 5, 1).date(),
                    document_id="2023050100000009",
                )
            ]
        ),
        page_finder=_empty_pages,
        downloads_dir=tmp_path / "dl",
    )
    assert outcome.ok
    assert seen_reuse == [
        ("2024000265906", 8, False),
        ("", 8, True),
        ("2023000000009", 9, False),
    ]




