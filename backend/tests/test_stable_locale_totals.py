from datetime import datetime, timezone
from decimal import Decimal

from datetime import date

from app.services.paper_closing_overrides import (
    align_automatic_lettura,
    get_paper_override,
    realign_automatic_paper_closings,
    upsert_paper_closing,
)
from app.services.pos_receipts_service import (
    fill_payment_split,
    receipt_rome_datetime,
    rome_day_end_utc,
    rome_day_start_utc,
)


def test_receipt_hour_and_day_follow_rome_not_utc():
    # 20 dicembre 2026, 08:30 a Roma = 07:30 UTC.
    when = datetime(2026, 12, 20, 7, 30, tzinfo=timezone.utc)
    local = receipt_rome_datetime(when)
    assert local is not None
    assert local.hour == 8
    assert local.date().isoformat() == "2026-12-20"
    start = rome_day_start_utc(local.date())
    end = rome_day_end_utc(local.date())
    assert start == datetime(2026, 12, 19, 23, 0, tzinfo=timezone.utc)
    assert end.date().isoformat() == "2026-12-20"


def test_card_split_short_of_receipt_total_is_filled():
    cash, card = fill_payment_split(
        "card",
        Decimal("18.50"),
        Decimal("0.00"),
        Decimal("18.35"),
    )
    assert cash == Decimal("0.00")
    assert card == Decimal("18.50")


def test_automatic_zero_nc_takes_receipt_quotes():
    aligned = align_automatic_lettura(
        contanti=Decimal("10.00"),
        pos=Decimal("20.00"),
        nc=Decimal("0.00"),
        fatture=Decimal("0.00"),
        receipt_hit={
            "movimenti": 4,
            "cash_eur": Decimal("759.84"),
            "card_eur": Decimal("2800.62"),
            "quote_eur": Decimal("1651.23"),
            "quote_receipts": 151,
            "invoice_eur": Decimal("12.00"),
            "invoice_receipts": 1,
        },
    )
    assert aligned["contanti"] == Decimal("759.84")
    assert aligned["pos"] == Decimal("2800.62")
    assert aligned["nc"] == Decimal("1651.23")
    assert aligned["fatture"] == Decimal("12.00")


def test_automatic_nonzero_nc_is_kept_when_quotes_differ():
    aligned = align_automatic_lettura(
        contanti=Decimal("999.35"),
        pos=Decimal("1887.99"),
        nc=Decimal("521.17"),
        fatture=Decimal("0.00"),
        receipt_hit={
            "movimenti": 226,
            "cash_eur": Decimal("999.35"),
            "card_eur": Decimal("1887.99"),
            "quote_eur": Decimal("8838.41"),
            "quote_receipts": 101,
            "invoice_eur": Decimal("0.00"),
            "invoice_receipts": 0,
        },
    )
    assert aligned["nc"] == Decimal("521.17")
    assert aligned["contanti"] == Decimal("999.35")
    assert aligned["pos"] == Decimal("1887.99")


def test_realign_rewrites_abba_zero_nc_from_receipts(tmp_path, monkeypatch):
    path = tmp_path / "paper_closings.json"
    monkeypatch.setenv("PAPER_CLOSINGS_PATH", str(path))
    day = date(2026, 11, 30)
    upsert_paper_closing(
        "via_abba",
        day,
        contanti=Decimal("566.25"),
        pos=Decimal("2553.26"),
        nc=Decimal("0.00"),
        fatture=Decimal("0.00"),
    )

    def fake_load(*_args, **_kwargs):
        return {
            day: {
                "movimenti": 180,
                "cash_eur": Decimal("566.25"),
                "card_eur": Decimal("2553.26"),
                "quote_eur": Decimal("2026.48"),
                "quote_receipts": 210,
                "invoice_eur": Decimal("0.00"),
                "invoice_receipts": 0,
            }
        }

    monkeypatch.setattr(
        "app.services.pos_receipts_service.load_pos_daily_incasso",
        fake_load,
    )
    out = realign_automatic_paper_closings(object(), activity="via_abba", model_id="model-2")
    assert out["updated"] == 1
    assert get_paper_override("via_abba", day)["nc"] == Decimal("2026.48")


def test_realign_leaves_manual_zero_nc(tmp_path, monkeypatch):
    path = tmp_path / "paper_closings.json"
    monkeypatch.setenv("PAPER_CLOSINGS_PATH", str(path))
    day = date(2026, 11, 30)
    upsert_paper_closing(
        "via_abba",
        day,
        contanti=Decimal("566.25"),
        pos=Decimal("2553.26"),
        nc=Decimal("0.00"),
        operator=True,
    )

    def fake_load(*_args, **_kwargs):
        raise AssertionError("la lettura manuale non va riletta dagli scontrini")

    monkeypatch.setattr(
        "app.services.pos_receipts_service.load_pos_daily_incasso",
        fake_load,
    )
    out = realign_automatic_paper_closings(object(), activity="via_abba", model_id="model-2")
    assert out["updated"] == 0
    assert get_paper_override("via_abba", day)["nc"] == Decimal("0.00")

