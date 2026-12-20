"""Estratto conto sulle società diverse da PG: nome, POS, SDD e spunta."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.services.banca_service import (
  _invoice_row_out,
  _movement_beneficiary,
  match_statement_payments,
  score_movement_invoice,
)


def _inv(**kwargs):
  base = dict(
    id=1,
    invoice_number="7000/Vendite",
    invoice_date=date(2026, 11, 13),
    due_date=date(2026, 12, 13),
    total=Decimal("593.67"),
    amount_paid=Decimal("0"),
    supplier_name="FRAGRANZE MEDITERRANEE SRL",
    supplier_vat="01234567890",
    payment_status="unpaid",
    payment_method=None,
    company="mediazione_a",
  )
  base.update(kwargs)
  return SimpleNamespace(**base)


def _mov(**kwargs):
  base = dict(
    id=10,
    movement_type="uscita",
    amount=Decimal("593.67"),
    movement_date=date(2026, 11, 17),
    description="Operazione POS del 13/11/2026 08:00 con carta NEXI",
    causale="PAGAMENTO POS",
    counterparty="Operazione POS del 13/11/2026 08:00 con carta NEXI",
    notes="",
    reconciliation_status="unmatched",
    matched_invoice_id=None,
  )
  base.update(kwargs)
  return SimpleNamespace(**base)


def _meta(mov):
  blob = f"{mov.description} {mov.causale} {mov.counterparty}"
  return {
    "mov": mov,
    "blob": blob,
    "beneficiary": _movement_beneficiary(mov, blob),
    "blob_digits": "",
    "out": {},
  }


def test_placeholder_enable_banking_non_e_beneficiario():
  mov = _mov(
    description="Bonifico tramite Internet Banking *ISOLP SRL SALDO 19783",
    causale="26//11",
    counterparty="id=20261216-7 Enable Banking",
    amount=Decimal("810.17"),
  )
  blob = f"{mov.description} {mov.counterparty}"
  assert _movement_beneficiary(mov, blob) != mov.counterparty
  inv = _inv(
    supplier_name="ISOLP S.R.L",
    invoice_number="19783",
    total=Decimal("810.17"),
    invoice_date=date(2026, 12, 1),
  )
  sc = score_movement_invoice(inv, mov, blob)
  assert sc["band"] == "auto"
  assert sc["breakdown"]["party"] == 30


def test_pos_importo_unico_e_data_operazione_chiude():
  inv = _inv()
  hits = match_statement_payments([inv], [_meta(_mov())])
  assert hits[1]["reason"] == "file_carta"
  assert hits[1]["meta"]["mov"].id == 10


def test_pos_stesso_importo_su_due_fatture_non_chiude():
  first = _inv(id=1, invoice_number="CM/2631", supplier_name="Eurospin Puglia", total=Decimal("5.88"), invoice_date=date(2026, 10, 12))
  second = _inv(id=2, invoice_number="CM/2847", supplier_name="Eurospin Puglia", total=Decimal("5.88"), invoice_date=date(2026, 10, 13))
  mov = _mov(
    amount=Decimal("5.88"),
    movement_date=date(2026, 10, 14),
    description="Operazione POS del 12/10/2026 12:28 con carta",
    causale="PAGAMENTO POS",
    counterparty="Operazione POS del 12/10/2026 12:28 con carta",
  )
  hits = match_statement_payments([first, second], [_meta(mov)])
  assert hits == {}


def test_bonifico_senza_nome_non_chiude_per_solo_importo():
  inv = _inv(total=Decimal("1220.00"), supplier_name="CIRCOLO TENNIS", invoice_date=date(2026, 11, 3))
  mov = _mov(
    amount=Decimal("1220.00"),
    movement_date=date(2026, 11, 10),
    description="BONIFICO DA VOI DISPOSTO",
    causale="ADDEBITO BONIFICO",
    counterparty="",
  )
  hits = match_statement_payments([inv], [_meta(mov)])
  assert hits == {}


def test_sdd_con_nome_fornitore_chiude():
  inv = _inv(
    supplier_name="Dolomiti Energia Mercato S.p.A.",
    invoice_number="82606400792",
    total=Decimal("914.11"),
    invoice_date=date(2026, 11, 20),
  )
  mov = _mov(
    amount=Decimal("914.11"),
    movement_date=date(2026, 12, 10),
    description="SDD Core - Richiesta Incasso SEPA DOLOMITI ENERGIA MERCATO",
    causale="PAGAMENTI SDD",
    counterparty="SDD Core - Richiesta Incasso",
  )
  hits = match_statement_payments([inv], [_meta(mov)])
  assert hits[1]["meta"]["mov"].id == 10


def test_fattura_pagata_da_file_senza_movimento_non_ha_spunta():
  inv = _inv(
    invoice_date=date(2026, 8, 12),
    payment_status="paid",
    amount_paid=Decimal("593.67"),
  )
  row = _invoice_row_out(
    inv,
    match_movement={"id": None, "description": "File Pagamenti", "amount": 593.67},
    reason="file_pagamenti",
  )
  assert row["aligned"] is False
  assert row["paid_ok"] is False
  assert row["lifecycle"] == "pagata"


def test_contanti_e_storico_restano_allineati():
  cash = _invoice_row_out(
    _inv(payment_status="paid", amount_paid=Decimal("593.67")),
    match_movement={"id": None, "description": "Pagata in contanti"},
    reason="file_contanti",
  )
  storico = _invoice_row_out(
    _inv(invoice_date=date(2026, 4, 2), payment_status="paid", amount_paid=Decimal("593.67")),
    match_movement={"id": None, "description": "File Pagamenti"},
    reason="file_pagamenti",
  )
  banca = _invoice_row_out(
    _inv(payment_status="paid", amount_paid=Decimal("593.67")),
    match_movement={"id": 44, "description": "Bonifico", "amount": 593.67},
    reason="matched",
  )
  assert cash["aligned"] is True
  assert storico["aligned"] is True
  assert banca["aligned"] is True


def test_suffisso_vendite_riconosce_il_numero_citato():
  from app.services.banca_service import _ref_matches_number

  assert _ref_matches_number("4952", "4952/Vendite")
  assert not _ref_matches_number("050", "050-2024-10")


def test_fattura_prima_di_giugno_non_si_chiude_dall_estratto():
  inv = _inv(invoice_date=date(2026, 5, 20))
  hits = match_statement_payments([inv], [_meta(_mov(movement_date=date(2026, 5, 22)))])
  assert hits == {}
