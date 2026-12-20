"""Supplies v2 protections exercised without any real account or network."""
from decimal import Decimal
from io import BytesIO

from fastapi import HTTPException
from openpyxl import load_workbook
import pytest

from app.api.v1.routes_supplies import revision, usd_settings
from app.services.supplies_export import workbook
from app.services.supplies_images import gallery
from app.services.supplies_orders import unit_price


@pytest.mark.parametrize("percent,fee", [(False, 0.5), (True, 50)])
def test_legacy_fees_converted_exactly_once(percent, fee):
    legacy = dict(currency="INR", rate=100, fee=50, percent=percent, emergency=125)
    settings = usd_settings(legacy)
    assert settings["fee"] == fee and settings["emergency"] == 1.25
    assert settings["currency"] == "USD"
    assert usd_settings(settings) == settings
    assert legacy["currency"] == "INR"
    assert unit_price(100, settings) == Decimal("1.00")  # rate applied once
    assert unit_price(0.01, settings) == Decimal("0.25")  # owner minimum price


def test_lateral_change_changes_cart_revision():
    old = {"products": [{"sku": "X", "base": 100, "pack": "100g"}]}
    assert revision(old) != revision({"products": [dict(old["products"][0], pack="50g")]})


@pytest.mark.parametrize("links", [[], ["invalid"], ["https://example.org/image"] * 13,
                                   [{"upload": "A"*2800001}]])
def test_gallery_limits(links):
    with pytest.raises(HTTPException) as exc:
        gallery(None, links)
    assert exc.value.status_code == 422


def test_vessel_workbook_separates_calls_and_variants_preserves_history():
    def row(number, call, customer, pack, rate):
        return dict(customerId=customer, id=str(number), customer="=Crew", createdAt="2026-12-15T10:00+00:00",
                    currency="USD", exchangeRate=Decimal(rate), total=1.25, paid=True, delivered=False,
                    items=[dict(name="Rice", sku="R01", pack=pack, qty=2, unitPrice=0.5, price=1)],
                    voyage=dict(vessel="Horizon", call=call, port="Vizag", agency="Other" if call==2 else "Agency",
                                imo="9900015"))
    rows = [row(1,1,10,"500g",100), row(2,1,20,"500g",80), row(3,1,20,"250g",80), row(4,2,10,"500g",80)]
    book = load_workbook(BytesIO(workbook(rows)))
    assert book.sheetnames == ["Vessels","Orders","Items","Procurement"]
    summary = list(book["Vessels"].values)
    assert summary[1][5:] == (3,2,6,0,3,3,0,3.75,325,0)  # last: cancelled (S02)
    assert summary[2][4:8] == ("Other",1,1,2)
    assert [r[8] for r in list(book["Procurement"].values)[1:]] == [4,2,2]
    assert book["Orders"]["G2"].data_type == "s"
    assert len(list(book["Items"].values)) == 5

    # S02: a cancelled order leaves "awaiting delivery" and carries its resolution, never silently dropped.
    rows[0]["resolution"] = dict(outcome="cancelled", reason="Crew signed off early", evidence="")
    rows[1].update(delivered=True, resolution=dict(outcome="delivered", reason="Agent confirmed", evidence="Ref 7"))
    book = load_workbook(BytesIO(workbook(rows)))
    assert list(book["Vessels"].values)[1][5:] == (3,2,6,1,1,3,0,3.75,325,1)
    orders = {r[5]: r[-3:] for r in list(book["Orders"].values)[1:]}
    assert orders["1"] == ("Cancelled", "Crew signed off early", None)
    assert orders["2"] == ("Delivered without code", "Agent confirmed", "Ref 7")
