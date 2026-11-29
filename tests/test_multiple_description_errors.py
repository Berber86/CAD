"""Only allowlisted diagnostic codes, never exception/provider content."""
import httpx
import openai
import pytest

from multiple_description_errors import (
    ProviderResponseError, classify_exception, describe_failure, safe_exception_reason,
)


class Status(Exception):
    def __init__(self, code):
        super().__init__('SECRET provider response with document text')
        self.status_code = code


@pytest.mark.parametrize('exc,kind', [
    (Status(401), 'http_401'), (Status(429), 'http_429'), (Status(503), 'http_503'),
    (Status(True), 'other'), (Status(999), 'other'),
    (TimeoutError('SECRET'), 'timeout'), (httpx.ReadTimeout('SECRET'), 'timeout'),
    (openai.APITimeoutError(request=httpx.Request('POST', 'https://example.test')), 'timeout'),
    (httpx.ConnectError('SECRET'), 'connection_error'),
    (ProviderResponseError('empty_response'), 'empty_response'),
    (ValueError('SECRET'), 'other'),
])
def test_classify_is_explicit_and_never_reveals_raw_content(exc, kind):
    assert classify_exception(exc) == kind
    assert 'SECRET' not in describe_failure(kind)


def test_unknown_diagnostic_cannot_be_rendered_as_user_text():
    assert 'SECRET' not in describe_failure('SECRET')
    assert describe_failure('http_401') == 'HTTP 401'


def test_safe_exception_reason_never_leaks_secret_messages():
    assert safe_exception_reason(Status(502)) == 'HTTP 502'
    assert safe_exception_reason(TimeoutError('SECRET token')) == 'тайм-аут'
    assert safe_exception_reason(ValueError('SECRET key=xyz')) == 'ValueError'
    assert 'SECRET' not in safe_exception_reason(OSError('SECRET path/to/secret'))
    assert 'не найден или не разблокирован ключ провайдера' in safe_exception_reason(
        RuntimeError('provider_key_unavailable')
    )


def test_describe_parse_failure_reports_safe_reason_for_parse_and_transport_codes():
    from types import SimpleNamespace
    from multiple_description_errors import describe_parse_failure

    assert describe_parse_failure(None) == 'причину определить не удалось'
    parsed_bad = SimpleNamespace(
        error='invalid_envelope',
        attempts=(SimpleNamespace(failure_kind=None, issue_detail='тип dict, ключи: foo'),),
    )
    assert describe_parse_failure(parsed_bad) == 'неверная структура JSON-ответа: тип dict, ключи: foo'
    req_timeout = SimpleNamespace(
        error='request_failed',
        attempts=(SimpleNamespace(failure_kind='timeout', issue_detail=None),),
    )
    assert describe_parse_failure(req_timeout) == 'тайм-аут'
    assert describe_parse_failure(SimpleNamespace(error='no_usable_result', attempts=())) == (
        'пригодные описания в ответе не найдены'
    )


