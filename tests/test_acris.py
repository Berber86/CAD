"""ACRIS (Шаг 0): построение запроса и разбор настоящих страниц.

Сеть не используется: разбор проверяется на странице результатов, которую
пользователь сохранил из своего браузера (Manhattan, block 731, lot 53).
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

import acris
import rcclerk

DATA = Path(__file__).resolve().parent / "data"


@pytest.fixture(scope="module")
def results_html() -> str:
    return (DATA / "acris_results_manhattan_731_53.html").read_text(encoding="utf-8")


def test_borough_codes_and_names():
    assert acris.borough_code(1) == 1
    assert acris.borough_code("Manhattan") == 1
    assert acris.borough_code("BRONX") == 2
    assert acris.borough_code("Brooklyn") == 3
    assert acris.borough_code("Kings County") == 3
    assert acris.borough_code("Queens") == 4
    with pytest.raises(ValueError):
        acris.borough_code("Staten Island")  # это rcclerk, не ACRIS
    with pytest.raises(ValueError):
        acris.borough_code("Richmond County")
    with pytest.raises(ValueError):
        acris.borough_code("Westchester")


def test_search_post_data_asks_for_99_rows_at_once():
    data = acris.search_post_data("Brooklyn", 731, 53)
    assert data["hid_borough"] == "3"
    assert data["hid_borough_name"] == "BROOKLYN / KINGS"
    assert data["hid_block"] == "731"
    assert data["hid_lot"] == "53"
    # Главное против ручного клика: все строки сразу, максимум списка — 99.
    assert data["hid_max_rows"] == "99"
    assert data["hid_page"] == "1"
    assert data["hid_SearchType"] == "BBL"
    assert acris.search_post_data(4, 100, 5, page=2)["hid_page"] == "2"


def test_parse_real_results_page(results_html):
    page = acris.parse_result_page(results_html)
    assert page.borough_name == "MANHATTAN / NEW YORK"
    assert page.block == 731
    assert page.lot == 53
    assert (page.records_first, page.records_last) == (1, 6)
    assert page.has_next is False
    assert len(page.rows) == 6

    first = page.rows[0]
    assert first.crfn == "2026000324679"
    assert first.doc_type == "MORTGAGE"
    assert first.kind == rcclerk.KIND_MORTGAGE
    assert first.pages == 31
    assert first.doc_date == date(2026, 11, 5)
    assert first.recorded == datetime(2026, 11, 17, 10, 22, 4)
    assert first.party1 == "THE CHURCH OF SAINT MICHAEL"
    assert first.party2 == "MADISON INVESTOR I, LLC"
    assert first.amount == "58,538,870"
    kinds = [row.kind for row in page.rows]
    assert rcclerk.KIND_MORTGAGE in kinds


def test_search_form_fixture_has_expected_fields():
    form = (DATA / "acris_search_form.html").read_text(encoding="utf-8")
    for field_name in ("borough", "edt_block", "edt_lot", "edt_unit", "cmb_date", "Submit2"):
        assert f'name="{field_name}"' in form
    for code in ("1", "2", "3", "4", "5"):
        assert f'<option value="{code}">' in form


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.headers = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_content_charset(self):
        return "utf-8"

    def read(self):
        return self._payload


def test_fetch_blocked_page_raises_acris_blocked():
    blocked = b"<html><title>ACRIS Bandwidth Notice</title>Further access to ACRIS is denied"
    with pytest.raises(acris.AcrisBlocked):
        acris.fetch_results_html("Queens", 100, 5, opener=lambda req, timeout: _FakeResponse(blocked))


def test_fetch_with_fake_opener_returns_html(results_html):
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        seen["body"] = request.data.decode("utf-8")
        return _FakeResponse(results_html.encode("utf-8"))

    html = acris.fetch_results_html("Manhattan", 731, 53, opener=opener)
    assert "hid_max_rows=99" in seen["body"]
    assert "hid_borough=1" in seen["body"]
    assert acris.parse_result_rows(html)[0].crfn == "2026000324679"


_MASTER_JSON = b'[{"crfn": "2024000265906", "document_id": "2024101000085001"}]'


def test_search_form_url_is_browser_warmup_deep_link():
    # Ссылка прогрева сессии для читалки: поиск по BBL прямо в браузере.
    assert acris.search_form_url(1, 731, 53) == (
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL?borough=1&block=731&lot=53"
    )
    assert acris.search_form_url("Queens", "3123", "40").endswith(
        "BBL?borough=4&block=3123&lot=40")
    with pytest.raises(ValueError):
        acris.search_form_url("Staten Island", 100, 1)


def test_document_image_url():
    assert acris.document_image_url("2024101000085001") == (
        "https://a836-acris.nyc.gov/DS/DocumentSearch/DocumentImageView"
        "?doc_id=2024101000085001"
    )


def test_fetch_document_id_via_open_data():
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        return _FakeResponse(_MASTER_JSON)

    assert acris.fetch_document_id("2024000265906", opener=opener) == "2024101000085001"
    assert "crfn" in seen["url"]


def test_attach_document_ids_to_real_rows(results_html):
    rows = acris.parse_result_rows(results_html)

    def opener(request, timeout):
        return _FakeResponse(_MASTER_JSON)

    acris.attach_document_ids(rows, opener=opener)
    deed = [r for r in rows if r.crfn == "2024000265906"]
    assert len(deed) == 1
    assert deed[0].document_id == "2024101000085001"
    assert deed[0].image_url.endswith("doc_id=2024101000085001")
    # Остальных CRFN в фейковом Master нет — честно остаются без id.
    assert all(r.document_id == "" for r in rows if r.crfn != "2024000265906")


def test_image_view_fixture_points_to_vtu_with_doc_id():
    page = (DATA / "acris_document_image_view.html").read_text(encoding="utf-8")
    assert "2024101000085001" in page  # doc_id в адресе обёртки документа
    assert 'iframe name="mainframe"' in page  # внутри — читалка Acordex VTU


def test_live_header_spelling_still_gives_dates(results_html):
    """Живой POST может писать заголовки иначе («Recorded/Filed», «DocDate»)."""
    variant = results_html.replace("Recorded / Filed", "Recorded/Filed").replace(
        "Doc Date", "DocDate")
    page = acris.parse_result_page(variant)
    assert len(page.rows) == 6
    assert page.rows[0].doc_date == date(2026, 11, 5)
    assert page.rows[0].recorded == datetime(2026, 11, 17, 10, 22, 4)
    assert page.rows[0].raw.startswith("DET IMG") or page.rows[0].raw


def test_parse_date_formats():
    assert acris._parse_date("11/5/2026") == date(2026, 11, 5)
    assert acris._parse_date("2026-11-05") == date(2026, 11, 5)
    assert acris._parse_date("05.11.2026") == date(2026, 11, 5)
    assert acris._parse_date("Nov 5, 2026") == date(2026, 11, 5)
    assert acris._parse_date("5 November 2026") == date(2026, 11, 5)
    assert acris._parse_date("без даты") is None


def test_open_data_retries_with_certifi_on_cert_failure(monkeypatch):
    import ssl
    import urllib.error
    import urllib.request

    attempts = {"n": 0}

    def flaky(request, timeout=None, context=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise urllib.error.URLError(ssl.SSLCertVerificationError(
                "certificate verify failed: unable to get local issuer certificate"))
        assert context is not None  # повтор — уже с certifi CA
        return _FakeResponse(_MASTER_JSON)

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    assert acris.fetch_document_id("2024000265906") == "2024101000085001"
    assert attempts["n"] == 2


def test_sort_widget_without_tbody_keeps_doc_date():
    """Виджет сортировки в заголовке может быть и без <tbody> — даты целы."""
    html = (
        "<html><body>Records 1 - 1 <table><tr>"
        "<td>CRFN</td><td>Lot</td><td>Partial</td>"
        '<td><table><tr><td><font>Doc Date</font></td>'
        '<td><img src="s.png"></td></tr></table></td>'
        "<td>Recorded/Filed</td><td>Document Type</td><td>Pages</td></tr>"
        "<tr><td>2024000000001</td><td>53</td><td>ENTIRE LOT</td><td>9/11/2024</td>"
        "<td>10/10/2024 3:00:18 PM</td><td>DEED</td><td>8</td></tr>"
        "</table></body></html>"
    )
    page = acris.parse_result_page(html)
    assert len(page.rows) == 1
    assert page.rows[0].doc_date == date(2024, 9, 11)
    assert page.rows[0].recorded == datetime(2024, 10, 10, 15, 0, 18)


def test_parse_datetime_iso_format():
    assert acris._parse_datetime("2024-10-10T15:00:18.000") == datetime(2024, 10, 10, 15, 0, 18)
    assert acris._parse_datetime("2024-10-10") == datetime(2024, 10, 10, 0, 0)


def test_fetch_results_httpx_follows_307_on_post_with_cookies(results_html):
    import httpx

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get("cookie", ""), request.content.decode("utf-8", errors="ignore")))
        if request.method == "GET" and request.url.path == "/DS/DocumentSearch/BBL":
            return httpx.Response(200, text="<html><title>ACRIS Search By Parcel Identifier</title></html>", headers={"set-cookie": "ASP.NET_SessionId=s1; Path=/"})
        if request.method == "POST" and request.url.path == "/DS/DocumentSearch/BBLResult":
            return httpx.Response(307, headers={"location": "/DS/DocumentSearch/BBLResult2", "set-cookie": "waf=ok; Path=/"})
        if request.method == "POST" and request.url.path == "/DS/DocumentSearch/BBLResult2":
            return httpx.Response(200, text=results_html)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    payload, _charset = acris._fetch_results_httpx(
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBLResult",
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
        b"hid_borough=3&hid_block=1330&hid_lot=8",
        {
            "User-Agent": "Mozilla/5.0",
            "Accept": "text/html",
            "Accept-Language": "en-US",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://a836-acris.nyc.gov",
            "Referer": "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
        },
        transport=transport,
    )
    assert seen[0][0] == "GET"
    assert seen[1][0] == "POST" and "ASP.NET_SessionId=s1" in seen[1][2]
    assert seen[2][0] == "POST" and "waf=ok" in seen[2][2] and "hid_borough=3" in seen[2][3]
    assert acris.parse_result_rows(payload.decode("utf-8"))[0].crfn == "2026000324679"


def test_fetch_results_httpx_redirect_to_form_or_loop_raises_acris_blocked():
    import httpx

    def loop_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html>form</html>")
        return httpx.Response(307, headers={"location": "/DS/DocumentSearch/BBLResult"})

    with pytest.raises(acris.AcrisBlocked) as exc_info:
        acris._fetch_results_httpx(
            "https://a836-acris.nyc.gov/DS/DocumentSearch/BBLResult",
            "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
            b"hid_borough=3",
            {
                "User-Agent": "Mozilla/5.0",
                "Accept": "text/html",
                "Accept-Language": "en-US",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            transport=httpx.MockTransport(loop_handler),
        )
    assert "307" in str(exc_info.value)

    def back_to_form(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html><title>ACRIS Search By Parcel Identifier</title></html>")
        return httpx.Response(307, headers={"location": "/DS/DocumentSearch/BBL"})

    with pytest.raises(acris.AcrisBlocked):
        acris._fetch_results_httpx(
            "https://a836-acris.nyc.gov/DS/DocumentSearch/BBLResult",
            "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
            b"hid_borough=3",
            {
                "User-Agent": "Mozilla/5.0",
                "Accept": "text/html",
                "Accept-Language": "en-US",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            transport=httpx.MockTransport(back_to_form),
        )


def test_fetch_open_data_rows_queries_legals_and_master_and_sorts():
    import json

    seen = []

    def opener(request, timeout):
        url = request.full_url
        seen.append(url)
        if "8h5j-fqxa.json" in url:
            assert "borough=3" in url and "block=1330" in url and "lot=8" in url
            return _FakeResponse(json.dumps([
                {"document_id": "FT_3100000826110"},
                {"document_id": "2024101000085001"},
                {"document_id": "FT_3100000826110"},
            ]).encode("utf-8"))
        return _FakeResponse(json.dumps([
            {
                "document_id": "FT_3100000826110",
                "crfn": "",
                "doc_type": "DEED",
                "document_date": "1998-06-14T00:00:00.000",
                "recorded_datetime": "1998-06-20T00:00:00.000",
            },
            {
                "document_id": "2024101000085001",
                "crfn": "2024000265906",
                "doc_type": "DEEDO",
                "document_date": "2024-09-11T00:00:00.000",
                "recorded_datetime": "2024-10-10T15:00:18.000",
            },
        ]).encode("utf-8"))

    rows = acris.fetch_open_data_rows("Brooklyn", 1330, 8, opener=opener)
    assert len(seen) == 2
    assert [r.document_id for r in rows] == ["2024101000085001", "FT_3100000826110"]
    assert rows[0].kind == rcclerk.KIND_DEED
    assert rows[0].recorded == datetime(2024, 10, 10, 15, 0, 18)
    assert rows[1].image_url.endswith("doc_id=FT_3100000826110")


def test_open_data_retries_once_on_transient_503(monkeypatch):
    import json
    import urllib.error

    monkeypatch.setattr("time.sleep", lambda _sec: None)
    calls = {"n": 0}

    def opener(request, timeout=0):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, None)
        if "8h5j-fqxa" in request.full_url:
            return _FakeResponse(json.dumps([{"document_id": "2020022600961001"}]).encode("utf-8"))
        return _FakeResponse(json.dumps([{
            "document_id": "2020022600961001",
            "crfn": "2020000099999",
            "doc_type": "DEED",
            "document_date": "2020-02-26T00:00:00.000",
            "recorded_datetime": "2020-03-01T10:00:00.000",
        }]).encode("utf-8"))

    rows = acris.fetch_open_data_rows("Brooklyn", 8799, 130, opener=opener)
    assert calls["n"] == 3
    assert [r.document_id for r in rows] == ["2020022600961001"]


def test_open_data_retries_transient_500_before_succeeding(monkeypatch):
    import json
    import urllib.error

    monkeypatch.setattr("time.sleep", lambda _sec: None)
    calls = {"n": 0}

    def opener(request, timeout=0):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(request.full_url, 500, "Internal Server Error", {}, None)
        if "8h5j-fqxa" in request.full_url:
            return _FakeResponse(json.dumps([{"document_id": "2020022600961001"}]).encode("utf-8"))
        return _FakeResponse(json.dumps([{
            "document_id": "2020022600961001",
            "crfn": "2020000099999",
            "doc_type": "DEED",
            "document_date": "2020-02-26T00:00:00.000",
            "recorded_datetime": "2020-03-01T10:00:00.000",
        }]).encode("utf-8"))

    rows = acris.fetch_open_data_rows("Brooklyn", 8799, 130, opener=opener)
    assert calls["n"] == 3
    assert [r.document_id for r in rows] == ["2020022600961001"]


def test_open_data_retries_twice_on_transient_503_before_succeeding(monkeypatch):
    import json
    import urllib.error

    monkeypatch.setattr("time.sleep", lambda _sec: None)
    calls = {"n": 0}

    def opener(request, timeout=0):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", {}, None)
        if "8h5j-fqxa" in request.full_url:
            return _FakeResponse(json.dumps([{"document_id": "2020022600961001"}]).encode("utf-8"))
        return _FakeResponse(json.dumps([{
            "document_id": "2020022600961001",
            "crfn": "2020000099999",
            "doc_type": "DEED",
            "document_date": "2020-02-26T00:00:00.000",
            "recorded_datetime": "2020-03-01T10:00:00.000",
        }]).encode("utf-8"))

    rows = acris.fetch_open_data_rows("Brooklyn", 8799, 130, opener=opener)
    assert calls["n"] == 4
    assert [r.document_id for r in rows] == ["2020022600961001"]


def test_fetch_results_httpx_retries_transient_405_with_sticky_cookie_and_fresh_session(results_html):
    import httpx

    base_headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html",
        "Accept-Language": "en-US",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": "https://a836-acris.nyc.gov",
        "Referer": "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
    }

    # Сценарий 1: первый POST -> 307 на /BBL -> IIS отвечает 405, но выдаёт sticky-cookie;
    # повтор №1 с паузой 1.5 с в том же клиенте успешно получает таблицу результатов.
    delays_1: list[float] = []
    posts_1 = {"n": 0}

    def sticky_405_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/DS/DocumentSearch/BBL":
            return httpx.Response(200, text="<html>form</html>", headers={"set-cookie": "ASP.NET_SessionId=s1; Path=/"})
        if request.method == "POST" and request.url.path == "/DS/DocumentSearch/BBLResult":
            posts_1["n"] += 1
            if posts_1["n"] == 1:
                return httpx.Response(
                    307,
                    headers={"location": "/DS/DocumentSearch/BBL", "set-cookie": "BIGipServer=node2; Path=/"},
                )
            assert "BIGipServer=node2" in request.headers.get("cookie", "")
            return httpx.Response(200, text=results_html)
        if request.method == "POST" and request.url.path == "/DS/DocumentSearch/BBL":
            return httpx.Response(405, text="Method Not Allowed")
        return httpx.Response(404)

    payload_1, _ = acris._fetch_results_httpx(
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBLResult",
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
        b"hid_borough=4&hid_block=4728&hid_lot=33",
        base_headers,
        transport=httpx.MockTransport(sticky_405_handler),
        sleep=delays_1.append,
    )
    assert posts_1["n"] == 2
    assert delays_1 == [1.5]
    assert acris.parse_result_rows(payload_1.decode("utf-8"))[0].crfn == "2026000324679"

    # Сценарий 2: первые две попытки в первой сессии дают 405, а третья в свежем клиенте
    # (Connection: close, после паузы 3.0 с) проходит успешно.
    delays_2: list[float] = []
    posts_2 = {"n": 0}

    def fresh_client_405_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html>form</html>")
        posts_2["n"] += 1
        if posts_2["n"] <= 2:
            return httpx.Response(405, text="Method Not Allowed")
        assert request.headers.get("connection") == "close"
        return httpx.Response(200, text=results_html)

    payload_2, _ = acris._fetch_results_httpx(
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBLResult",
        "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
        b"hid_borough=4&hid_block=4728&hid_lot=33",
        base_headers,
        transport=httpx.MockTransport(fresh_client_405_handler),
        sleep=delays_2.append,
    )
    assert posts_2["n"] == 3
    assert delays_2 == [1.5, 3.0]
    assert acris.parse_result_rows(payload_2.decode("utf-8"))[0].crfn == "2026000324679"

    # Сценарий 3: на 429 (лимит частоты) повторов НЕ делаем — сразу AcrisBlocked.
    delays_429: list[float] = []
    posts_429 = {"n": 0}

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html>form</html>")
        posts_429["n"] += 1
        return httpx.Response(429, text="Too Many Requests")

    with pytest.raises(acris.AcrisBlocked, match="429"):
        acris._fetch_results_httpx(
            "https://a836-acris.nyc.gov/DS/DocumentSearch/BBLResult",
            "https://a836-acris.nyc.gov/DS/DocumentSearch/BBL",
            b"hid_borough=4&hid_block=4728&hid_lot=33",
            base_headers,
            transport=httpx.MockTransport(rate_limit_handler),
            sleep=delays_429.append,
        )
    assert posts_429["n"] == 1
    assert delays_429 == []
