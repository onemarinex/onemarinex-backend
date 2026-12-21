from datetime import date

import httpx
import pytest

from app.services import supplies_fx as fx


@pytest.mark.parametrize("change", [
    {"quote": "EUR"}, {"base": "INR"}, {"date": "2026-01-12"}, {"date": "2026-01-03"},
    {"rate": None}, {"rate": -1}, {"rate": 0}, {"rate": True}, {"rate": "85"},
    {"rate": 100001}, {"date": "not-a-date"},
])
def test_invalid_frankfurter_response(monkeypatch, change):
    row = dict(base="USD", quote="INR", date="2026-01-09", rate=90.1234)
    row.update(change)
    monkeypatch.setattr(fx.httpx, "get", lambda *a, **kw: httpx.Response(
        200, json=[row], request=httpx.Request("GET", fx.ENDPOINT)))
    with pytest.raises(ValueError):
        fx.fetch_rate(date(2026, 1, 11))


def test_weekend_uses_previous_business_day(monkeypatch):
    def get(url, params, timeout):
        assert url == "https://api.frankfurter.dev/v2/rates"
        assert params == {"base": "USD", "quotes": "INR"}
        assert 0 < timeout <= 10
        return httpx.Response(200, request=httpx.Request("GET", url), json=[
            dict(base="USD", quote="INR", date="2026-01-09", rate=90.1234)])
    monkeypatch.setattr(fx.httpx, "get", get)
    assert fx.fetch_rate(date(2026, 1, 11)) == (90.1234, "2026-01-09")
