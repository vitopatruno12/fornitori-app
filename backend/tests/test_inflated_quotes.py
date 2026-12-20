"""I preventivi gonfiati escono dai totali e non rientrano al sync successivo."""

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.pos_receipt import PosReceipt
from app.services.pos_receipts_service import (
    inflated_quote_receipt_ids,
    payment_summary,
    repair_inflated_quote_receipts,
)


def _db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[PosReceipt.__table__])
    return sessionmaker(bind=engine)()


def _add(db, *, ext, when, amount, payment_type, model_id="model-4", payment_raw=None):
    row = PosReceipt(
        source="easyretail",
        store_key=model_id,
        model_id=model_id,
        model_label=model_id,
        external_id=ext,
        receipt_at=when,
        amount_eur=Decimal(amount),
        payment_type=payment_type,
        payment_raw=payment_raw,
        is_void=0,
    )
    db.add(row)
    db.flush()
    return row


def test_preventivo_da_migliaia_non_gonfia_zanardelli():
    db = _db()
    # 12 ottobre 2026, 08:10 e 10:00 a Roma.
    spike = _add(
        db,
        ext="z-spike",
        when=datetime(2026, 10, 12, 6, 10, tzinfo=timezone.utc),
        amount="6351.50",
        payment_type="quote",
        payment_raw="PREVENTIVO",
    )
    _add(
        db,
        ext="z-q1",
        when=datetime(2026, 10, 12, 8, 0, tzinfo=timezone.utc),
        amount="8.00",
        payment_type="quote",
        payment_raw="PREVENTIVO",
    )
    _add(
        db,
        ext="z-q2",
        when=datetime(2026, 10, 12, 8, 5, tzinfo=timezone.utc),
        amount="9.50",
        payment_type="quote",
        payment_raw="PREVENTIVO",
    )
    _add(
        db,
        ext="z-q3",
        when=datetime(2026, 10, 12, 8, 10, tzinfo=timezone.utc),
        amount="11.00",
        payment_type="quote",
        payment_raw="PREVENTIVO",
    )
    _add(
        db,
        ext="z-cash",
        when=datetime(2026, 10, 12, 8, 20, tzinfo=timezone.utc),
        amount="20.00",
        payment_type="cash",
    )
    db.commit()

    assert spike.id in inflated_quote_receipt_ids(db.query(PosReceipt).all())
    summary = payment_summary(
        db,
        date_from=datetime(2026, 10, 12).date(),
        date_to=datetime(2026, 10, 12).date(),
        model_id="model-4",
    )
    assert summary["totals"]["quote_eur"] == 28.50
    assert summary["totals"]["quote_receipts"] == 3
    assert summary["totals"]["amount_eur"] == 20.00

    repaired = repair_inflated_quote_receipts(db)
    assert repaired["voided"] == 1
    db.refresh(spike)
    assert spike.is_void == 1
    kept = payment_summary(
        db,
        date_from=datetime(2026, 10, 12).date(),
        date_to=datetime(2026, 10, 12).date(),
        model_id="model-4",
    )
    assert kept["totals"]["quote_eur"] == 28.50


def test_preventivo_di_gruppo_resta_nel_totale():
    db = _db()
    group = _add(
        db,
        ext="a-group",
        when=datetime(2026, 12, 4, 12, 10, tzinfo=timezone.utc),
        amount="86.00",
        payment_type="quote",
        model_id="model-2",
        payment_raw="PREVENTIVO",
    )
    for idx, amount in enumerate(("9.00", "11.50", "8.00", "10.00", "12.00")):
        _add(
            db,
            ext=f"a-q{idx}",
            when=datetime(2026, 12, 4, 12, 20 + idx, tzinfo=timezone.utc),
            amount=amount,
            payment_type="quote",
            model_id="model-2",
            payment_raw="PREVENTIVO",
        )
    db.commit()
    assert group.id not in inflated_quote_receipt_ids(db.query(PosReceipt).all())
    summary = payment_summary(
        db,
        date_from=datetime(2026, 12, 4).date(),
        date_to=datetime(2026, 12, 4).date(),
        model_id="model-2",
    )
    assert summary["totals"]["quote_eur"] == 136.50


def test_preventivi_lattea_fuori_orario_non_gonfiano_il_giorno():
    db = _db()
    _add(
        db,
        ext="l-fiscal",
        when=datetime(2026, 10, 16, 10, 0, tzinfo=timezone.utc),
        amount="40.00",
        payment_type="card",
        model_id="model-3",
    )
    _add(
        db,
        ext="l-q1",
        when=datetime(2026, 10, 16, 10, 5, tzinfo=timezone.utc),
        amount="10.00",
        payment_type="quote",
        model_id="model-3",
        payment_raw="PREVENTIVO",
    )
    _add(
        db,
        ext="l-q2",
        when=datetime(2026, 10, 16, 10, 10, tzinfo=timezone.utc),
        amount="12.00",
        payment_type="quote",
        model_id="model-3",
        payment_raw="PREVENTIVO",
    )
    night_a = _add(
        db,
        ext="l-night-a",
        when=datetime(2026, 10, 15, 22, 30, tzinfo=timezone.utc),
        amount="700.00",
        payment_type="quote",
        model_id="model-3",
        payment_raw="PREVENTIVO",
    )
    night_b = _add(
        db,
        ext="l-night-b",
        when=datetime(2026, 10, 15, 22, 40, tzinfo=timezone.utc),
        amount="744.80",
        payment_type="quote",
        model_id="model-3",
        payment_raw="PREVENTIVO",
    )
    db.commit()
    inflated = inflated_quote_receipt_ids(db.query(PosReceipt).all())
    assert night_a.id in inflated
    assert night_b.id in inflated
    summary = payment_summary(
        db,
        date_from=datetime(2026, 10, 16).date(),
        date_to=datetime(2026, 10, 16).date(),
        model_id="model-3",
    )
    assert summary["totals"]["quote_eur"] == 22.00
    assert summary["totals"]["amount_eur"] == 40.00


def test_preventivo_tardo_resta_se_anche_lo_scontrino_e_tardi():
    db = _db()
    late_quote = _add(
        db,
        ext="a-late-q",
        when=datetime(2026, 10, 25, 22, 10, tzinfo=timezone.utc),
        amount="18.00",
        payment_type="quote",
        model_id="model-2",
        payment_raw="PREVENTIVO",
    )
    _add(
        db,
        ext="a-late-cash",
        when=datetime(2026, 10, 25, 22, 12, tzinfo=timezone.utc),
        amount="15.00",
        payment_type="cash",
        model_id="model-2",
    )
    _add(
        db,
        ext="a-day-q",
        when=datetime(2026, 10, 25, 11, 0, tzinfo=timezone.utc),
        amount="9.00",
        payment_type="quote",
        model_id="model-2",
        payment_raw="PREVENTIVO",
    )
    db.commit()
    assert late_quote.id not in inflated_quote_receipt_ids(db.query(PosReceipt).all())
    summary = payment_summary(
        db,
        date_from=datetime(2026, 10, 25).date(),
        date_to=datetime(2026, 10, 25).date(),
        model_id="model-2",
    )
    assert summary["totals"]["quote_eur"] == 27.00
