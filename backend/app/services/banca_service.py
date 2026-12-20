from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence, Tuple
import bisect
import json
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from ..models.bank_account import BankAccount
from ..models.bank_movement import BankMovement
from ..models.cash_entry import CashEntry
from ..models.invoice import Invoice
from ..models.supplier import Supplier
from ..constants.company_banks import (
  IBAN_MEDIAZIONE_BPPB,
  IBAN_PG_BPPB,
  IBAN_RISACCA_INTESA,
  IBAN_TO_COMPANY,
  IBAN_VIA_LATTEA_BCC,
  account_matches_company,
  expected_banks_for_company,
  normalize_iban,
)
from ..constants.prima_nota import DEFAULT_PRIMA_NOTA_ACTIVITY
from .cash_service import (
  NON_FISCALE_CONTO,
  POS_CONTO,
  STACKER_SVUOTAMENTO_CONTO,
  VERSAMENTO_BANCA_CONTO,
  normalize_activity,
)
from .invoice_service import list_invoices, payment_status_label

# Società conto banca → attività Prima Nota (registro cassa)
_COMPANY_TO_PRIMA_NOTA_ACTIVITY = {
  "risacca": "risacca",
  "via_lattea": "via_lattea",
  "mediazione_a": "via_abba",
  "mediazione_z": "via_zanardelli",
  "pg": "pg",
}

# Es. «309 - TR - VERSAM. CONTANTI», «VERSAMENTO CONTANTE» (non «diversi»)
_BANK_VERSAMENTO_RE = re.compile(
  r"(?i)(?:\bVERSAM(?:ENTO)?\.?\b|\bVERS\.?\s*CONTANT|\bVERSAMENTO\b)"
)

# Accrediti carte sul conto PG (Gazza Ladra): non i versamenti contanti.
_BANK_POS_RE = re.compile(
  r"(?i)(?:\bPOS\b|\bNEXI\b|PAGO\s*BANCOMAT|BANCOMAT\s*PAY|"
  r"ACCREDITO\s+CART|INCASSI?\s+CART|CARTE\s+DI\s+CREDITO|PAGAMENTI\s+ELETTRON)"
)


def _fiscale_filter():
  return or_(CashEntry.conto.is_(None), CashEntry.conto != NON_FISCALE_CONTO)


def _banca_conto_sql():
  """Conti Prima Nota «da banca», esclusi versamento/stacker (uscite cassa, non da reimportare)."""
  c = func.lower(func.coalesce(CashEntry.conto, ""))
  return and_(
    or_(
      c.like("%banca%"),
      c.like("%bonific%"),
      c.like("%conto corrente%"),
      c.like("%cc %"),
      c.like("%iban%"),
      c.like("%intesa%"),
      c.like("%unicredit%"),
    ),
    c != VERSAMENTO_BANCA_CONTO.lower(),
    c != STACKER_SVUOTAMENTO_CONTO.lower(),
  )


def _activity_for_bank_company(company: Optional[str]) -> str:
  key = str(company or "").strip().lower()
  return normalize_activity(_COMPANY_TO_PRIMA_NOTA_ACTIVITY.get(key) or DEFAULT_PRIMA_NOTA_ACTIVITY)


def _is_bank_versamento_movement(mov: BankMovement) -> bool:
  """Entrata banca con descrizione versamento contanti (codice VERS / VERSAM.)."""
  if str(getattr(mov, "movement_type", "") or "").lower() != "entrata":
    return False
  blob = " ".join(
    [
      str(getattr(mov, "description", None) or ""),
      str(getattr(mov, "causale", None) or ""),
      str(getattr(mov, "notes", None) or ""),
    ]
  )
  return bool(_BANK_VERSAMENTO_RE.search(blob))


def link_versamenti_to_prima_nota(
  db: Session,
  *,
  account_id: Optional[int] = None,
  date_from: Optional[date] = None,
  date_to: Optional[date] = None,
  limit: int = 500,
) -> Dict[str, Any]:
  """Crea in automatico uscite Prima Nota VERSAMENTO_BANCA dai versamenti in banca.

  Legge «VERS» / «VERSAM.» nella descrizione del movimento, scrive sul registro
  della società del conto e collega matched_cash_entry_id.
  """
  q = db.query(BankMovement, BankAccount).join(
    BankAccount, BankMovement.bank_account_id == BankAccount.id
  )
  q = q.filter(
    BankMovement.matched_cash_entry_id.is_(None),
    func.lower(BankMovement.movement_type) == "entrata",
  )
  if account_id:
    q = q.filter(BankMovement.bank_account_id == account_id)
  if date_from:
    q = q.filter(BankMovement.movement_date >= date_from)
  if date_to:
    q = q.filter(BankMovement.movement_date <= date_to)
  rows = q.order_by(BankMovement.movement_date.asc(), BankMovement.id.asc()).limit(limit).all()

  created = 0
  linked = 0
  skipped = 0
  for mov, account in rows:
    if not _is_bank_versamento_movement(mov):
      skipped += 1
      continue
    amount = abs(_dec(getattr(mov, "amount", 0)))
    if amount <= 0:
      skipped += 1
      continue
    mov_date = getattr(mov, "movement_date", None)
    if mov_date is None:
      skipped += 1
      continue
    activity = _activity_for_bank_company(getattr(account, "company", None))
    day_start = datetime.combine(mov_date, datetime.min.time()).replace(tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)

    # Idempotenza: se esiste già un versamento stesso giorno/importo/attività, solo collega
    existing = (
      db.query(CashEntry)
      .filter(
        CashEntry.conto == VERSAMENTO_BANCA_CONTO,
        CashEntry.activity == activity,
        CashEntry.entry_date >= day_start,
        CashEntry.entry_date < day_end,
        CashEntry.amount == amount,
      )
      .order_by(CashEntry.id.asc())
      .first()
    )
    # Evita di riusare una riga già collegata a un altro movimento banca
    if existing is not None:
      already = (
        db.query(BankMovement.id)
        .filter(BankMovement.matched_cash_entry_id == existing.id)
        .first()
      )
      if already:
        existing = None

    if existing is not None:
      ce = existing
    else:
      desc = (str(getattr(mov, "description", None) or "").strip() or "Versamento banca")[:255]
      ce = CashEntry(
        entry_date=day_start,
        type="uscita",
        amount=amount,
        description=desc,
        note=f"Auto da movimento banca #{mov.id}",
        conto=VERSAMENTO_BANCA_CONTO,
        activity=activity,
      )
      db.add(ce)
      db.flush()
      created += 1

    mov.matched_cash_entry_id = ce.id
    if str(getattr(mov, "reconciliation_status", "") or "") == "unmatched":
      mov.reconciliation_status = "matched"
    if not (getattr(mov, "category", None) or "").strip():
      mov.category = "versamento"
    linked += 1

  if created or linked:
    db.commit()
  return {
    "ok": True,
    "created": created,
    "linked": linked,
    "scanned": len(rows),
    "skipped": skipped,
  }


def _is_bank_pos_payment(mov: BankMovement) -> bool:
  """Entrata banca che è un accredito POS/carte, non un versamento contanti."""
  if str(getattr(mov, "movement_type", "") or "").lower() != "entrata":
    return False
  if _is_bank_versamento_movement(mov):
    return False
  blob = " ".join(
    [
      str(getattr(mov, "description", None) or ""),
      str(getattr(mov, "causale", None) or ""),
      str(getattr(mov, "counterparty", None) or ""),
      str(getattr(mov, "notes", None) or ""),
    ]
  )
  return bool(_BANK_POS_RE.search(blob))


_BANK_FEE_WORD_RE = re.compile(
  r"\b(?:COMMISSION\w*|SPESE|COSTO|ONERI|BOLLO|CANONE|RECUPERO)\b",
  re.IGNORECASE,
)
_BANK_FEE_PHRASE_RE = re.compile(
  r"(?:"
  r"\bCOMMISSION\w*\b|"
  r"\bSPESE\s+(?:DI\s+|PER\s+|SU\s+)?(?:BONIFICO|OPERAZION\w*|BANCAR\w*|TENUTA|CONTO)\b|"
  r"\bCOSTO\s+(?:DI\s+|DEL\s+|PER\s+)?BONIFICO\b|"
  r"\bONERI\s+BANCAR\w*\b|"
  r"\bIMPOSTA\s+DI\s+BOLLO\b|"
  r"\bBOLLO\s+(?:SU\s+)?(?:CONTO|ESTRATTO)\b|"
  r"\bCANONE\s+(?:CONTO|MENSILE|CC)\b|"
  r"\bRECUPERO\s+SPESE\b"
  r")",
  re.IGNORECASE,
)
# Commissioni tipiche del bonifico (BPPB e le altre): 0,40 e i costi vicini.
_TYPICAL_WIRE_FEE_AMOUNTS = frozenset(
  {
    Decimal("0.40"),
    Decimal("0.50"),
    Decimal("0.80"),
    Decimal("1.00"),
    Decimal("1.50"),
    Decimal("2.00"),
    Decimal("2.50"),
    Decimal("3.50"),
    Decimal("5.00"),
  }
)
_BANK_FEE_MAX = Decimal("25.00")


def _movement_text_blob(mov: Any) -> str:
  return " ".join(
    [
      str(getattr(mov, "description", None) or ""),
      str(getattr(mov, "causale", None) or ""),
      str(getattr(mov, "counterparty", None) or ""),
      str(getattr(mov, "notes", None) or ""),
    ]
  )


def _is_bank_fee_movement(mov: Any) -> bool:
  """Uscita che è un costo della banca (0,40 o altra commissione), non un fornitore."""
  if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
    return False
  amt = abs(_dec(getattr(mov, "amount", 0))).quantize(Decimal("0.01"))
  if amt < Decimal("0.01") or amt > _BANK_FEE_MAX:
    return False
  blob = _movement_text_blob(mov)
  if amt == Decimal("0.40"):
    return True
  if _BANK_FEE_PHRASE_RE.search(blob):
    return True
  if amt in _TYPICAL_WIRE_FEE_AMOUNTS and _BANK_FEE_WORD_RE.search(blob):
    return True
  return False


def mark_bank_fee_movements(
  db: Session,
  *,
  account_id: Optional[int] = None,
  date_from: Optional[date] = None,
  date_to: Optional[date] = None,
  company: Optional[str] = None,
  limit: int = 800,
) -> int:
  """Segna riconciliate le spese di bonifico ancora aperte. Non tocca i match già fatti."""
  q = db.query(BankMovement).join(BankAccount, BankMovement.bank_account_id == BankAccount.id)
  q = q.filter(
    BankMovement.reconciliation_status == "unmatched",
    func.lower(BankMovement.movement_type) == "uscita",
    BankMovement.matched_invoice_id.is_(None),
  )
  if account_id:
    q = q.filter(BankMovement.bank_account_id == account_id)
  company_id = (company or "").strip().lower()
  if company_id:
    q = q.filter(func.lower(func.coalesce(BankAccount.company, "")) == company_id)
  if date_from:
    q = q.filter(BankMovement.movement_date >= date_from)
  if date_to:
    q = q.filter(BankMovement.movement_date <= date_to)
  rows = q.order_by(BankMovement.movement_date.desc(), BankMovement.id.desc()).limit(limit).all()
  marked = 0
  for mov in rows:
    if not _is_bank_fee_movement(mov):
      continue
    mov.reconciliation_status = "matched"
    if not (getattr(mov, "category", None) or "").strip():
      mov.category = "spese_banca"
    marked += 1
  if marked:
    db.commit()
  return marked


def link_pos_payments_to_prima_nota(
  db: Session,
  *,
  account_id: Optional[int] = None,
  date_from: Optional[date] = None,
  date_to: Optional[date] = None,
  limit: int = 500,
) -> Dict[str, Any]:
  """Scrive in Prima Nota Gazza Ladra (registro pg) gli accrediti POS del conto PG.

  Solo la società PG. Non riusa le chiusure cassa «pagamenti POS»: quelle restano
  le letture di cassa; qui entra il movimento banca.
  """
  q = db.query(BankMovement, BankAccount).join(
    BankAccount, BankMovement.bank_account_id == BankAccount.id
  )
  q = q.filter(
    BankMovement.matched_cash_entry_id.is_(None),
    func.lower(BankMovement.movement_type) == "entrata",
    func.lower(func.coalesce(BankAccount.company, "")) == "pg",
  )
  if account_id:
    q = q.filter(BankMovement.bank_account_id == account_id)
  if date_from:
    q = q.filter(BankMovement.movement_date >= date_from)
  if date_to:
    q = q.filter(BankMovement.movement_date <= date_to)
  rows = q.order_by(BankMovement.movement_date.asc(), BankMovement.id.asc()).limit(limit).all()

  created = 0
  linked = 0
  skipped = 0
  activity = _activity_for_bank_company("pg")
  for mov, _account in rows:
    if not _is_bank_pos_payment(mov):
      skipped += 1
      continue
    amount = abs(_dec(getattr(mov, "amount", 0)))
    if amount <= 0:
      skipped += 1
      continue
    mov_date = getattr(mov, "movement_date", None)
    if mov_date is None:
      skipped += 1
      continue
    day_start = datetime.combine(mov_date, datetime.min.time()).replace(tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)
    note_marker = f"Auto da movimento banca POS #{mov.id}"
    existing = (
      db.query(CashEntry)
      .filter(
        CashEntry.conto == POS_CONTO,
        CashEntry.activity == activity,
        CashEntry.entry_date >= day_start,
        CashEntry.entry_date < day_end,
        CashEntry.amount == amount,
        CashEntry.note.like("Auto da movimento banca POS #%"),
      )
      .order_by(CashEntry.id.asc())
      .first()
    )
    if existing is not None:
      already = (
        db.query(BankMovement.id)
        .filter(BankMovement.matched_cash_entry_id == existing.id)
        .first()
      )
      if already:
        existing = None

    if existing is not None:
      ce = existing
    else:
      desc = (str(getattr(mov, "description", None) or "").strip() or "Accredito POS")[:255]
      ce = CashEntry(
        entry_date=day_start,
        type="entrata",
        amount=amount,
        description=desc,
        note=note_marker,
        conto=POS_CONTO,
        activity=activity,
      )
      db.add(ce)
      db.flush()
      created += 1

    mov.matched_cash_entry_id = ce.id
    if str(getattr(mov, "reconciliation_status", "") or "") == "unmatched":
      mov.reconciliation_status = "matched"
    if not (getattr(mov, "category", None) or "").strip():
      mov.category = "pos"
    linked += 1

  if created or linked:
    db.commit()
  return {
    "ok": True,
    "created": created,
    "linked": linked,
    "scanned": len(rows),
    "skipped": skipped,
  }


def _dec(v) -> Decimal:
  return Decimal(str(v or 0)).quantize(Decimal("0.01"))


def _account_display_label(account: Optional[BankAccount]) -> Optional[str]:
  if not account:
    return None
  bank = (account.bank_name or "Banca").strip() or "Banca"
  company = (getattr(account, "company", None) or "").strip()
  name = (account.account_name or "").strip()
  iban = (account.iban or "").replace(" ", "").upper()
  company_labels = {
    "via_lattea": "Via Lattea",
    "mediazione_a": "Mediazione A",
    "mediazione_z": "Mediazione Z",
    "risacca": "Risacca",
    "pg": "PG",
  }
  bits = [bank]
  if company:
    bits.append(company_labels.get(company, company))
  elif name:
    bits.append(name)
  if iban:
    short = f"{iban[:4]}…{iban[-6:]}" if len(iban) > 8 else iban
    bits.append(short)
  return " · ".join(bits)


def _account_out(row: BankAccount) -> Dict[str, Any]:
  from .enable_banking_service import consent_monitor_for_account

  company = (getattr(row, "company", None) or "").strip() or None
  ledger_code = (getattr(row, "ledger_code", None) or "1100").strip() or "1100"
  consent = consent_monitor_for_account(row)
  return {
    "id": row.id,
    "bank_name": row.bank_name,
    "account_name": row.account_name,
    "iban": row.iban,
    "company": company,
    "ledger_code": ledger_code,
    "label": _account_display_label(row),
    "saldo_disponibile": float(_dec(row.saldo_disponibile)),
    "saldo_contabile": float(_dec(row.saldo_contabile)),
    "connection_status": row.connection_status,
    "last_sync_at": row.last_sync_at.isoformat() if row.last_sync_at else None,
    "is_active": bool(row.is_active),
    "notes": row.notes,
    "eb_session_id": getattr(row, "eb_session_id", None),
    "eb_account_uid": getattr(row, "eb_account_uid", None),
    "eb_aspsp_name": getattr(row, "eb_aspsp_name", None),
    "eb_aspsp_country": getattr(row, "eb_aspsp_country", None),
    "eb_consent_valid_until": consent.get("valid_until"),
    "eb_consent_days_left": consent.get("days_left"),
    "eb_consent_status": consent.get("status"),
    "eb_consent_message": consent.get("message"),
    "enable_banking_connected": bool(getattr(row, "eb_account_uid", None)),
  }


def _movement_out(
  row: BankMovement,
  account: Optional[BankAccount] = None,
  invoice: Optional[Invoice] = None,
  supplier_name: Optional[str] = None,
  linked_invoices: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
  out = {
    "id": row.id,
    "bank_account_id": row.bank_account_id,
    "account_label": _account_display_label(account),
    "account_company": (getattr(account, "company", None) or None) if account else None,
    "ledger_code": (
      (getattr(account, "ledger_code", None) or "1100").strip() or "1100"
    )
    if account
    else "1100",
    "movement_date": row.movement_date.isoformat() if row.movement_date else None,
    "description": row.description,
    "causale": row.causale,
    "movement_type": row.movement_type,
    "amount": float(_dec(row.amount)),
    "counterparty": row.counterparty,
    "category": row.category,
    "reconciliation_status": row.reconciliation_status,
    "matched_invoice_id": row.matched_invoice_id,
    "matched_cash_entry_id": row.matched_cash_entry_id,
    "difference_amount": float(_dec(row.difference_amount)) if row.difference_amount is not None else None,
    "source": row.source,
    "notes": row.notes,
  }
  if invoice is not None:
    out["matched_invoice"] = {
      "id": invoice.id,
      "invoice_number": invoice.invoice_number or str(invoice.id),
      "supplier_id": getattr(invoice, "supplier_id", None),
      "supplier_name": supplier_name or "",
      "total": float(_dec(invoice.total)),
      "payment_status": payment_status_label(invoice),
      "company": getattr(invoice, "company", None) or getattr(account, "company", None),
    }
  if linked_invoices is not None:
    out["linked_invoices"] = linked_invoices
  elif invoice is not None:
    out["linked_invoices"] = [out["matched_invoice"]]
  else:
    out["linked_invoices"] = []
  return _enrich_movement_out(out, row)


def ensure_default_account(db: Session) -> BankAccount:
  row = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).order_by(BankAccount.id.asc()).first()
  if row:
    return row
  row = BankAccount(
    bank_name="Conto principale",
    account_name="Conto corrente",
    iban=None,
    saldo_disponibile=Decimal("0.00"),
    saldo_contabile=Decimal("0.00"),
    connection_status="disconnected",
  )
  db.add(row)
  db.commit()
  db.refresh(row)
  return row


def list_accounts(db: Session) -> List[Dict[str, Any]]:
  ensure_default_account(db)
  ensure_canonical_bank_accounts(db)
  ensure_known_account_companies(db)
  deactivate_unlinked_duplicate_accounts(db)
  rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).order_by(BankAccount.id.asc()).all()
  return [_account_out(r) for r in rows]


def ensure_bank_accounts_eb_consent_column() -> bool:
  """Aggiunge bank_accounts.eb_consent_valid_until se manca (deploy senza migrazione)."""
  from sqlalchemy import text
  from sqlalchemy.exc import SQLAlchemyError

  from ..database import engine

  try:
    with engine.begin() as conn:
      exists = conn.execute(
        text(
          "SELECT 1 FROM information_schema.columns "
          "WHERE table_schema = 'public' AND table_name = 'bank_accounts' "
          "AND column_name = 'eb_consent_valid_until' LIMIT 1"
        )
      ).first()
      if exists:
        return True
      conn.execute(
        text(
          "ALTER TABLE bank_accounts "
          "ADD COLUMN IF NOT EXISTS eb_consent_valid_until TIMESTAMPTZ"
        )
      )
    return True
  except SQLAlchemyError:
    logger.warning("Colonna bank_accounts.eb_consent_valid_until non assicurabile", exc_info=True)
    return False


def list_accounts_payload(db: Session) -> Dict[str, Any]:
  """Elenco conti + riepilogo scadenze consenso Enable Banking."""
  from .enable_banking_service import consent_monitor_summary

  ensure_bank_accounts_eb_consent_column()
  ensure_default_account(db)
  ensure_canonical_bank_accounts(db)
  ensure_known_account_companies(db)
  deactivate_unlinked_duplicate_accounts(db)
  rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).order_by(BankAccount.id.asc()).all()
  return {
    "items": [_account_out(r) for r in rows],
    "eb_consent": consent_monitor_summary(rows),
  }


def create_account(db: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
  company = (payload.get("company") or "").strip() or None
  ledger_code = (payload.get("ledger_code") or "1100").strip() or "1100"
  iban_n = normalize_iban(payload.get("iban"))
  if iban_n:
    for existing in db.query(BankAccount).order_by(BankAccount.id.asc()).all():
      if normalize_iban(existing.iban) == iban_n:
        # Non ricreare seed già presenti (anche se disattivati come duplicati).
        return _account_out(existing)
  row = BankAccount(
    bank_name=(payload.get("bank_name") or "Banca").strip() or "Banca",
    account_name=(payload.get("account_name") or "Conto corrente").strip() or "Conto corrente",
    iban=iban_n or ((payload.get("iban") or "").strip() or None),
    company=company,
    ledger_code=ledger_code,
    saldo_disponibile=_dec(payload.get("saldo_disponibile")),
    saldo_contabile=_dec(payload.get("saldo_contabile")),
    connection_status="disconnected",
    notes=(payload.get("notes") or None),
  )
  db.add(row)
  db.commit()
  db.refresh(row)
  return _account_out(row)


def update_account(db: Session, account_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
  row = db.query(BankAccount).filter(BankAccount.id == account_id).first()
  if not row:
    raise ValueError("Conto non trovato")
  if "bank_name" in payload and payload.get("bank_name") is not None:
    row.bank_name = str(payload.get("bank_name") or "").strip() or row.bank_name
  if "account_name" in payload and payload.get("account_name") is not None:
    row.account_name = str(payload.get("account_name") or "").strip() or row.account_name
  if "iban" in payload:
    row.iban = (str(payload.get("iban") or "").strip() or None)
  if "company" in payload:
    row.company = (str(payload.get("company") or "").strip() or None)
  if "ledger_code" in payload and payload.get("ledger_code") is not None:
    row.ledger_code = str(payload.get("ledger_code") or "1100").strip() or "1100"
  if "notes" in payload:
    row.notes = (str(payload.get("notes") or "").strip() or None)
  db.commit()
  db.refresh(row)
  return _account_out(row)


def ensure_known_account_companies(db: Session) -> int:
  """Allinea company sui conti con IBAN noti (Mediazione / Via Lattea / Risacca)."""
  rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).all()
  changed = 0
  for row in rows:
    iban_n = normalize_iban(row.iban)
    target = IBAN_TO_COMPANY.get(iban_n)
    if not target:
      # Intesa senza IBAN completo ma nome chiaro → Risacca
      blob = f"{row.bank_name or ''} {row.account_name or ''} {row.notes or ''}".lower()
      if "intesa" in blob and ("risacca" in blob or "momento" in blob or "business insieme" in blob):
        target = "risacca"
      else:
        continue
    current = (getattr(row, "company", None) or "").strip().lower()
    name_l = (row.account_name or "").lower()
    need_rename = False
    if target == "via_lattea" and iban_n in {
      normalize_iban("IT25D0538516000CC1410004514"),
      normalize_iban("IT25D0538516000CC410004514"),
    }:
      if "via lattea" not in name_l:
        row.account_name = "Via Lattea · CC1410004514"
        need_rename = True
    if target == "via_lattea" and iban_n == normalize_iban("IT37M0844516000000000967252"):
      if "via lattea" not in name_l:
        row.account_name = "Via Lattea · BCC Terra d'Otranto"
        need_rename = True
    if target == "mediazione_a" and iban_n == normalize_iban("IT55B0538516000CC1410004512"):
      if "mediazione" not in name_l:
        row.account_name = "Mediazione · CC1410004512"
        need_rename = True
    if target == "mediazione_z" and iban_n == normalize_iban("IT06B0844516000000000972450"):
      if "mediazione z" not in name_l:
        row.account_name = "Mediazione Z · BCC Terra d'Otranto"
        need_rename = True
    if target == "risacca" and (not row.account_name or "intesa" in name_l):
      if "risacca" not in name_l:
        row.account_name = "Risacca · Bar Momento · Intesa"
        need_rename = True
    if target == "pg" and iban_n == normalize_iban(IBAN_PG_BPPB):
      if "pg" not in name_l and "gazza" not in name_l:
        row.account_name = "PG · Gazza Ladra · CC1410004516"
        need_rename = True
    if current == target and not need_rename:
      continue
    # Non sovrascrivere pg se qualcuno ha già taggato a mano un IBAN non in mappa
    if current == "pg" and target != "pg":
      continue
    if current != target:
      row.company = target
    changed += 1
  if changed:
    db.commit()
  return changed


# Conti canonici da creare se mancano (IBAN noti Atlas)
_CANONICAL_BANK_SEEDS: List[Dict[str, Any]] = [
  {
    "bank_name": "BPPB - Banca Popolare di Puglia e Basilicata",
    "account_name": "Via Lattea · CC1410004514",
    "iban": "IT25D0538516000CC1410004514",
    "company": "via_lattea",
    "ledger_code": "1100",
    "notes": "LA VIA LATTEA · BPPB · IBAN IT25D0538516000CC1410004514",
  },
  {
    "bank_name": "BPPB - Banca Popolare di Puglia e Basilicata",
    "account_name": "Mediazione · CC1410004512",
    "iban": "IT55B0538516000CC1410004512",
    "company": "mediazione_a",
    "ledger_code": "1100",
    "notes": "MEDIAZIONE · BPPB · IBAN IT55B0538516000CC1410004512",
  },
  {
    "bank_name": "BCC Terra d'Otranto",
    "account_name": "Via Lattea · BCC Terra d'Otranto",
    "iban": "IT37M0844516000000000967252",
    "company": "via_lattea",
    "ledger_code": "1100",
    "notes": "LA VIA LATTEA · BCC Terra d'Otranto · IBAN IT37M0844516000000000967252",
  },
  {
    "bank_name": "BCC Terra d'Otranto",
    "account_name": "Mediazione Z · BCC Terra d'Otranto",
    "iban": "IT06B0844516000000000972450",
    "company": "mediazione_z",
    "ledger_code": "1100",
    "notes": "MEDIAZIONE Z · BCC Terra d'Otranto · IBAN IT06B0844516000000000972450",
  },
  {
    "bank_name": "Intesa Sanpaolo",
    "account_name": "Risacca · Bar Momento · Intesa",
    "iban": "IT88N0306979822100000008926",
    "company": "risacca",
    "ledger_code": "1100",
    "notes": "RISACCA · Intesa Sanpaolo · IBAN IT88N0306979822100000008926",
  },
  {
    "bank_name": "BPPB - Banca Popolare di Puglia e Basilicata",
    "account_name": "PG · Gazza Ladra · CC1410004516",
    "iban": IBAN_PG_BPPB,
    "company": "pg",
    "ledger_code": "1100",
    "notes": f"PG S.R.L. · BPPB · IBAN {IBAN_PG_BPPB} · SWIFT BPDMIT3B",
  },
]


def ensure_canonical_bank_accounts(db: Session) -> int:
  """Crea i conti canonici (Via Lattea BPPB/BCC, Mediazione, Risacca, PG) se l'IBAN non esiste."""
  # Include anche is_active=False: altrimenti un seed disattivato (duplicato) verrebbe ricreato.
  rows = db.query(BankAccount).all()
  existing = {normalize_iban(r.iban) for r in rows if r.iban}
  created = 0
  for seed in _CANONICAL_BANK_SEEDS:
    iban_n = normalize_iban(seed["iban"])
    if not iban_n or iban_n in existing:
      continue
    db.add(
      BankAccount(
        bank_name=seed["bank_name"],
        account_name=seed["account_name"],
        iban=iban_n,
        company=seed.get("company"),
        ledger_code=seed.get("ledger_code") or "1100",
        notes=seed.get("notes"),
        connection_status="disconnected",
        is_active=True,
        saldo_disponibile=Decimal("0"),
        saldo_contabile=Decimal("0"),
      )
    )
    existing.add(iban_n)
    created += 1
  if created:
    db.commit()
  return created


def _bank_family_key(row: BankAccount) -> str:
  bank = f"{row.bank_name or ''} {row.account_name or ''} {row.notes or ''}".lower()
  iban = normalize_iban(row.iban)
  if (
    "bppb" in bank
    or "puglia" in bank
    or "basilicata" in bank
    or iban in {
      "IT25D0538516000CC1410004514",
      "IT55B0538516000CC1410004512",
      "IT25D0538516000CC410004514",
      IBAN_PG_BPPB,
    }
  ):
    return "bppb"
  if (
    "bcc" in bank
    or "terra d" in bank
    or "bellegra" in bank
    or iban in {"IT37M0844516000000000967252", "IT06B0844516000000000972450"}
  ):
    return "bcc"
  if "intesa" in bank or "sanpaolo" in bank or iban == "IT88N0306979822100000008926":
    return "intesa"
  if "unicredit" in bank or iban == "IT48Q0200816005000105294153":
    return "unicredit"
  return f"iban:{iban}" if iban else f"id:{row.id}"


def deactivate_unlinked_duplicate_accounts(db: Session) -> int:
  """Disattiva seed non collegati a saldo 0 se esiste già un conto collegato stessa società+banca."""
  rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).order_by(BankAccount.id.asc()).all()
  connected_keys: set[str] = set()
  connected_ibans: set[str] = set()
  for row in rows:
    connected = bool(getattr(row, "eb_account_uid", None)) or (row.connection_status or "") == "connected"
    if not connected:
      continue
    company = (row.company or "").strip().lower() or "condiviso"
    connected_keys.add(f"{company}|{_bank_family_key(row)}")
    iban = normalize_iban(row.iban)
    if iban:
      connected_ibans.add(iban)

  deactivated = 0
  for row in rows:
    connected = bool(getattr(row, "eb_account_uid", None)) or (row.connection_status or "") == "connected"
    if connected:
      continue
    saldo = abs(_dec(row.saldo_disponibile))
    if saldo > Decimal("0.009"):
      continue
    company = (row.company or "").strip().lower() or "condiviso"
    iban = normalize_iban(row.iban)
    twin = (iban and iban in connected_ibans) or (f"{company}|{_bank_family_key(row)}" in connected_keys)
    if not twin:
      continue
    row.is_active = False
    row.connection_status = "disconnected"
    deactivated += 1
  if deactivated:
    db.commit()
  return deactivated


def accounts_for_company(db: Session, company: Optional[str] = None) -> List[Dict[str, Any]]:
  """Conti per società: IBAN/tag noti — niente fallback su tutti i conti condivisi."""
  ensure_default_account(db)
  ensure_canonical_bank_accounts(db)
  ensure_known_account_companies(db)
  deactivate_unlinked_duplicate_accounts(db)
  rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).order_by(BankAccount.id.asc()).all()
  company_id = (company or "").strip()
  if not company_id:
    return [_account_out(r) for r in rows]

  matched = [
    r
    for r in rows
    if account_matches_company(
      company_id=company_id,
      account_company=getattr(r, "company", None),
      bank_name=r.bank_name,
      account_name=r.account_name,
      iban=r.iban,
      notes=getattr(r, "notes", None),
    )
  ]
  return [_account_out(r) for r in matched]


# Conto da guardare per primo in riconciliazione. Gli altri conti della società,
# poi tutti i conti restanti, si usano solo se su questo non c'è riscontro.
_PRIMARY_RECON_IBANS: Dict[str, frozenset] = {
  "mediazione_a": frozenset({normalize_iban(IBAN_MEDIAZIONE_BPPB)}),
  "mediazione_z": frozenset({normalize_iban(IBAN_MEDIAZIONE_BPPB)}),
  "mediazione": frozenset({normalize_iban(IBAN_MEDIAZIONE_BPPB)}),
  "via_lattea": frozenset({normalize_iban(IBAN_VIA_LATTEA_BCC)}),
  "risacca": frozenset({normalize_iban(IBAN_RISACCA_INTESA)}),
  "pg": frozenset({normalize_iban(IBAN_PG_BPPB)}),
}


def recon_account_tiers(
  db: Session,
  company: Optional[str] = None,
) -> Tuple[set, set, set]:
  """(conto principale, altri conti della società, tutti gli altri conti attivi)."""
  company_id = (company or "").strip().lower() or None
  if not company_id:
    rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).all()
    return {int(r.id) for r in rows}, set(), set()

  company_ids = {
    int(a["id"]) for a in accounts_for_company(db, company_id) if a.get("id") is not None
  }
  rows = db.query(BankAccount).filter(BankAccount.is_active.is_(True)).all()
  primary_ibans = _PRIMARY_RECON_IBANS.get(company_id, frozenset())
  primary: set = set()
  secondary: set = set()
  rest: set = set()
  for row in rows:
    rid = int(row.id)
    iban_n = normalize_iban(row.iban)
    if primary_ibans and iban_n in primary_ibans:
      primary.add(rid)
    elif rid in company_ids:
      secondary.add(rid)
    else:
      rest.add(rid)
  if not primary:
    return secondary, set(), rest
  return primary, secondary, rest


def set_connection(db: Session, account_id: int, connect: bool) -> Dict[str, Any]:
  row = db.query(BankAccount).filter(BankAccount.id == account_id).first()
  if not row:
    raise ValueError("Conto non trovato")
  row.connection_status = "connected" if connect else "disconnected"
  if not connect:
    row.last_sync_at = None
    row.eb_session_id = None
    row.eb_account_uid = None
    row.eb_consent_valid_until = None
  db.commit()
  db.refresh(row)
  return _account_out(row)


def unsync_account(db: Session, account_id: int) -> Dict[str, Any]:
  """Scollega Enable Banking e rimuove i movimenti importati del conto (resta in elenco)."""
  row = db.query(BankAccount).filter(BankAccount.id == account_id, BankAccount.is_active.is_(True)).first()
  if not row:
    raise ValueError("Conto non trovato")
  deleted_movements = (
    db.query(BankMovement)
    .filter(BankMovement.bank_account_id == account_id)
    .delete(synchronize_session=False)
  )
  row.connection_status = "disconnected"
  row.last_sync_at = None
  row.eb_session_id = None
  row.eb_account_uid = None
  row.eb_consent_valid_until = None
  row.saldo_disponibile = 0
  row.saldo_contabile = 0
  db.commit()
  db.refresh(row)
  label = f"{row.bank_name} · {row.account_name}".strip(" ·")
  return {
    "ok": True,
    "account": _account_out(row),
    "deleted_movements": int(deleted_movements or 0),
    "message": (
      f"Conto «{label}» scollegato: {int(deleted_movements or 0)} movimenti rimossi. "
      "Puoi ricollegarlo e reimportare."
    ),
  }


def begin_bank_login(db: Session, account_id: int) -> Dict[str, Any]:
  """Avvia login banca con credenziali .env e invia OTP."""
  from .bank_connect_otp_service import request_bank_connect_otp

  row = db.query(BankAccount).filter(BankAccount.id == account_id, BankAccount.is_active.is_(True)).first()
  if not row:
    raise ValueError("Conto non trovato")
  if row.connection_status == "connected":
    raise ValueError("Conto già collegato")
  row.connection_status = "pending"
  db.commit()
  try:
    return request_bank_connect_otp(account_id=account_id, account=_account_out(row))
  except Exception:
    row.connection_status = "disconnected"
    db.commit()
    raise


def confirm_bank_login(db: Session, account_id: int, otp: str) -> Dict[str, Any]:
  """Verifica OTP e marca il conto come collegato."""
  from .bank_connect_otp_service import get_bank_env_profile, verify_bank_connect_otp

  row = db.query(BankAccount).filter(BankAccount.id == account_id, BankAccount.is_active.is_(True)).first()
  if not row:
    raise ValueError("Conto non trovato")
  verify_bank_connect_otp(account_id=account_id, otp=otp)
  profile = get_bank_env_profile(_account_out(row))
  if profile.get("bank_name") and (not row.bank_name or row.bank_name.strip().lower() in {"banca", "conto principale"}):
    row.bank_name = str(profile["bank_name"])
  if profile.get("iban") and not row.iban:
    row.iban = str(profile["iban"])
  row.connection_status = "connected"
  row.last_sync_at = datetime.now(timezone.utc)
  db.commit()
  db.refresh(row)
  return {
    "ok": True,
    "account": _account_out(row),
    "message": "Conto collegato con login .env + OTP.",
  }


def delete_account(db: Session, account_id: int) -> Dict[str, Any]:
  """Elimina il conto da Atlas (soft-delete) e i relativi movimenti."""
  row = db.query(BankAccount).filter(BankAccount.id == account_id, BankAccount.is_active.is_(True)).first()
  if not row:
    raise ValueError("Conto non trovato")
  deleted_movements = (
    db.query(BankMovement)
    .filter(BankMovement.bank_account_id == account_id)
    .delete(synchronize_session=False)
  )
  label = f"{row.bank_name} · {row.account_name}".strip(" ·")
  row.is_active = False
  row.connection_status = "disconnected"
  row.last_sync_at = None
  db.commit()
  return {
    "ok": True,
    "id": account_id,
    "deleted_movements": int(deleted_movements or 0),
    "message": f"Conto «{label}» eliminato da Atlas ({int(deleted_movements or 0)} movimenti rimossi).",
  }


def sync_account_from_cash(db: Session, account_id: int) -> Dict[str, Any]:
  """Sincronizza movimenti da Prima Nota (conti banca) verso bank_movements."""
  account = db.query(BankAccount).filter(BankAccount.id == account_id).first()
  if not account:
    raise ValueError("Conto non trovato")

  since = datetime.now(timezone.utc) - timedelta(days=90)
  cash_rows = (
    db.query(CashEntry)
    .filter(_fiscale_filter(), _banca_conto_sql(), CashEntry.entry_date >= since)
    .order_by(CashEntry.entry_date.desc())
    .limit(500)
    .all()
  )

  existing_cash_ids = {
    m.matched_cash_entry_id
    for m in db.query(BankMovement.matched_cash_entry_id)
    .filter(
      BankMovement.bank_account_id == account_id,
      BankMovement.matched_cash_entry_id.isnot(None),
    )
    .all()
  }

  created = 0
  for ce in cash_rows:
    if ce.id in existing_cash_ids:
      continue
    mov_date = ce.entry_date.date() if isinstance(ce.entry_date, datetime) else ce.entry_date
    if mov_date is None:
      continue
    db.add(
      BankMovement(
        bank_account_id=account_id,
        movement_date=mov_date,
        description=(ce.description or "").strip() or "Movimento Prima Nota",
        causale=ce.conto,
        movement_type="entrata" if ce.type == "entrata" else "uscita",
        amount=_dec(ce.amount),
        counterparty=None,
        category=None,
        reconciliation_status="matched" if ce.invoice_id else "unmatched",
        matched_invoice_id=ce.invoice_id,
        matched_cash_entry_id=ce.id,
        source="cash",
      )
    )
    created += 1

  # Aggiorna saldi da movimenti SOLO se il conto non è collegato a Enable Banking
  # (altrimenti sovrascriverebbe il saldo reale Intesa, es. €12.000 → €934)
  if not (account.eb_account_uid or "").strip():
    ent = (
      db.query(func.coalesce(func.sum(BankMovement.amount), 0))
      .filter(BankMovement.bank_account_id == account_id, BankMovement.movement_type == "entrata")
      .scalar()
    )
    usc = (
      db.query(func.coalesce(func.sum(BankMovement.amount), 0))
      .filter(BankMovement.bank_account_id == account_id, BankMovement.movement_type == "uscita")
      .scalar()
    )
    saldo = _dec(ent) - _dec(usc)
    account.saldo_contabile = saldo
    account.saldo_disponibile = saldo
  account.connection_status = "connected"
  account.last_sync_at = datetime.now(timezone.utc)
  db.commit()
  db.refresh(account)

  if created == 0:
    msg = (
      "Nessun movimento nuovo da Prima Nota (ultimi 90 giorni). "
      "Per importare l'estratto reale usa «Importa BAN»."
    )
  else:
    msg = f"Sincronizzati {created} nuovi movimenti da Prima Nota (ultimi 90 giorni)."

  return {
    "ok": True,
    "created": created,
    "account": _account_out(account),
    "message": msg,
  }


def _signed_bank_amount(movement_type: str, amount) -> Decimal:
  amt = abs(_dec(amount))
  if str(movement_type or "").strip().lower() == "entrata":
    return amt
  return -amt


def build_statement_rows(
  movements: List[Dict[str, Any]],
  *,
  current_balance,
  date_to: Optional[date] = None,
) -> Dict[str, Any]:
  """Saldo iniziale e progressivo a partire dal saldo contabile aggiornato.

  I movimenti con data successiva a date_to restano fuori dall'estratto e
  correggono il saldo finale. L'ordine è cronologico.
  """
  current = _dec(current_balance)
  period: List[Dict[str, Any]] = []
  net_after = Decimal("0")
  for row in movements:
    raw_day = row.get("movement_date")
    day = raw_day if isinstance(raw_day, date) else None
    if day is None and raw_day:
      day = date.fromisoformat(str(raw_day)[:10])
    signed = _signed_bank_amount(row.get("movement_type"), row.get("amount"))
    if date_to and day and day > date_to:
      net_after += signed
      continue
    period.append({**row, "_day": day, "_signed": signed})
  period.sort(key=lambda row: (row.get("_day") or date.min, int(row.get("id") or 0)))
  net_period = sum((row["_signed"] for row in period), Decimal("0"))
  closing = current - net_after
  opening = closing - net_period
  running = opening
  lines: List[Dict[str, Any]] = []
  entrate = Decimal("0")
  uscite = Decimal("0")
  for row in period:
    signed = row["_signed"]
    running += signed
    if signed >= 0:
      entrate += signed
    else:
      uscite += -signed
    day = row.get("_day")
    lines.append(
      {
        "id": row.get("id"),
        "date": day.isoformat() if day else "",
        "description": str(row.get("description") or "").strip(),
        "counterparty": str(row.get("counterparty") or "").strip(),
        "entrata": float(signed) if signed > 0 else 0.0,
        "uscita": float(-signed) if signed < 0 else 0.0,
        "saldo": float(running),
      }
    )
  return {
    "saldo_iniziale": float(opening),
    "saldo_finale": float(running),
    "entrate": float(entrate),
    "uscite": float(uscite),
    "lines": lines,
  }


def account_statement(
  db: Session,
  account_id: int,
  *,
  date_from: Optional[date] = None,
  date_to: Optional[date] = None,
) -> Dict[str, Any]:
  account = db.query(BankAccount).filter(BankAccount.id == int(account_id)).first()
  if not account:
    raise ValueError("Conto non trovato")
  q = db.query(BankMovement).filter(BankMovement.bank_account_id == account.id)
  if date_from:
    q = q.filter(BankMovement.movement_date >= date_from)
  rows = q.order_by(BankMovement.movement_date.asc(), BankMovement.id.asc()).limit(8000).all()
  built = build_statement_rows(
    [
      {
        "id": row.id,
        "movement_date": row.movement_date,
        "movement_type": row.movement_type,
        "amount": row.amount,
        "description": row.description,
        "counterparty": row.counterparty,
      }
      for row in rows
    ],
    current_balance=account.saldo_contabile,
    date_to=date_to,
  )
  return {
    "account_id": account.id,
    "bank_name": account.bank_name,
    "account_name": account.account_name,
    "label": _account_display_label(account),
    "date_from": date_from.isoformat() if date_from else None,
    "date_to": date_to.isoformat() if date_to else None,
    "count": len(built["lines"]),
    **built,
  }


def list_movements(
  db: Session,
  *,
  account_id: Optional[int] = None,
  date_from: Optional[date] = None,
  date_to: Optional[date] = None,
  category: Optional[str] = None,
  counterparty: Optional[str] = None,
  company: Optional[str] = None,
  limit: int = 200,
) -> List[Dict[str, Any]]:
  ensure_default_account(db)
  # Versamenti banca (VERS/VERSAM) → Prima Nota colonna versamento, senza inserimento manuale
  try:
    link_versamenti_to_prima_nota(
      db,
      account_id=account_id,
      date_from=date_from,
      date_to=date_to,
    )
  except Exception:
    logger.warning("Auto-link versamenti → Prima Nota fallito in list_movements", exc_info=True)
  try:
    link_pos_payments_to_prima_nota(
      db,
      account_id=account_id,
      date_from=date_from,
      date_to=date_to,
    )
  except Exception:
    logger.warning("Auto-link POS → Prima Nota Gazza fallito in list_movements", exc_info=True)
  try:
    mark_bank_fee_movements(
      db,
      account_id=account_id,
      date_from=date_from,
      date_to=date_to,
      company=company,
    )
  except Exception:
    logger.warning("Auto-riconciliazione spese bonifico fallita in list_movements", exc_info=True)
  q = db.query(BankMovement, BankAccount).join(BankAccount, BankMovement.bank_account_id == BankAccount.id)
  if account_id:
    q = q.filter(BankMovement.bank_account_id == account_id)
  company_id = (company or "").strip().lower()
  if company_id:
    q = q.filter(func.lower(func.coalesce(BankAccount.company, "")) == company_id)
  if date_from:
    q = q.filter(BankMovement.movement_date >= date_from)
  if date_to:
    q = q.filter(BankMovement.movement_date <= date_to)
  if category:
    q = q.filter(func.lower(BankMovement.category).like(f"%{category.lower()}%"))
  if counterparty:
    q = q.filter(func.lower(BankMovement.counterparty).like(f"%{counterparty.lower()}%"))
  rows = q.order_by(BankMovement.movement_date.desc(), BankMovement.id.desc()).limit(limit).all()
  invoice_ids = {m.matched_invoice_id for m, _ in rows if m.matched_invoice_id}
  lookup_tokens: List[str] = []
  for m, _ in rows:
    lookup_tokens.extend(_parse_linked_invoices_note(getattr(m, "notes", None)))
    if not _parse_linked_invoices_note(getattr(m, "notes", None)):
      lookup_tokens.extend(extract_invoice_digit_tokens(_movement_search_blob(m)))

  invoices_by_id: Dict[int, Invoice] = {}
  invoices_by_norm: Dict[str, List[Invoice]] = {}
  suppliers_by_id: Dict[int, str] = {}

  def _remember_norm(inv: Invoice) -> None:
    key = _normalize_doc_token(str(inv.invoice_number or ""))
    if not key:
      return
    bucket = invoices_by_norm.setdefault(key, [])
    if all(int(getattr(other, "id") or 0) != int(inv.id) for other in bucket):
      bucket.append(inv)

  if invoice_ids:
    inv_rows = db.query(Invoice).filter(Invoice.id.in_(invoice_ids)).all()
    for inv in inv_rows:
      invoices_by_id[inv.id] = inv
      _remember_norm(inv)

  digit_cores = sorted(
    {
      re.sub(r"\D", "", tok)
      for tok in lookup_tokens
      if len(re.sub(r"\D", "", tok)) >= 4
    },
    key=len,
    reverse=True,
  )
  if digit_cores:
    clauses = [Invoice.invoice_number.ilike(f"%{core}%") for core in digit_cores[:80]]
    if clauses:
      for inv in db.query(Invoice).filter(or_(*clauses)).limit(2500).all():
        invoices_by_id[inv.id] = inv
        _remember_norm(inv)

  # Il numero 2000 è anche un anno: la causale lo scarta, e il like %2000% si ferma a 2500 righe.
  # Qui si prendono tutte le fatture con quel numero esatto, così l'importo sceglie la giusta.
  exact_numbers = {
    str(inv.invoice_number or "").strip().lower()
    for inv in invoices_by_id.values()
    if str(inv.invoice_number or "").strip()
  }
  for tok in lookup_tokens:
    raw = str(tok or "").strip().lower()
    if len(re.sub(r"\D", "", raw)) >= 3:
      exact_numbers.add(raw)
  for mov, _acc in rows:
    for match in re.finditer(r"(?<!\d)(\d{3,6})(?!\d)", _movement_search_blob(mov)):
      exact_numbers.add(match.group(1))
  exact_numbers.discard("")
  if exact_numbers:
    needles = list(exact_numbers)[:300]
    for inv in db.query(Invoice).filter(func.lower(Invoice.invoice_number).in_(needles)).all():
      invoices_by_id[inv.id] = inv
      _remember_norm(inv)

  supplier_ids = {inv.supplier_id for inv in invoices_by_id.values() if inv.supplier_id}
  if supplier_ids:
    suppliers_by_id = {
      s.id: s.name
      for s in db.query(Supplier).filter(Supplier.id.in_(supplier_ids)).all()
    }

  out_rows: List[Dict[str, Any]] = []
  for m, a in rows:
    matched = invoices_by_id.get(m.matched_invoice_id) if m.matched_invoice_id else None
    sn = None
    if matched is not None and matched.supplier_id:
      sn = suppliers_by_id.get(matched.supplier_id)
    linked = _build_linked_invoices(
      m,
      matched=matched,
      supplier_name=sn,
      account=a,
      invoices_by_norm=invoices_by_norm,
      suppliers_by_id=suppliers_by_id,
    )
    # Se abbiamo più fatture ma matched_invoice assente, usa la prima come primaria in UI
    primary = matched
    primary_sn = sn
    linked_id = linked[0].get("id") if linked else None
    if linked_id and (primary is None or int(linked_id) != int(getattr(primary, "id") or 0)):
      alt = invoices_by_id.get(int(linked_id))
      if alt is not None:
        primary = alt
        primary_sn = suppliers_by_id.get(alt.supplier_id) if alt.supplier_id else linked[0].get("supplier_name")
    if primary is None and linked:
      first_id = linked[0].get("id")
      if first_id and first_id in invoices_by_id:
        primary = invoices_by_id[first_id]
        if primary.supplier_id:
          primary_sn = suppliers_by_id.get(primary.supplier_id)
    out_rows.append(
      _movement_out(
        m,
        a,
        primary,
        primary_sn,
        linked_invoices=linked,
      )
    )
  return out_rows


def get_dashboard(db: Session, company: Optional[str] = None) -> Dict[str, Any]:
  from .enable_banking_service import consent_monitor_summary

  company_id = (company or "").strip().lower() or None
  accounts_payload = list_accounts_payload(db)
  accounts = accounts_payload.get("items") or []
  scope_ids = None
  if company_id:
    accounts = [
      a for a in accounts if str(a.get("company") or "").strip().lower() == company_id
    ]
    scope_ids = [int(a["id"]) for a in accounts if a.get("id")] or [-1]
  if company_id and scope_ids and scope_ids != [-1]:
    scoped_rows = db.query(BankAccount).filter(BankAccount.id.in_(scope_ids)).all()
    eb_consent = consent_monitor_summary(scoped_rows)
  else:
    eb_consent = accounts_payload.get("eb_consent") or consent_monitor_summary([])
  today = date.today()
  month_start = today.replace(day=1)

  def _sum_bank(movement_type: str, *, on_day=None, start=None, end=None) -> Decimal:
    q = db.query(func.coalesce(func.sum(BankMovement.amount), 0)).filter(
      BankMovement.movement_type == movement_type
    )
    if scope_ids is not None:
      q = q.filter(BankMovement.bank_account_id.in_(scope_ids))
    if on_day is not None:
      q = q.filter(BankMovement.movement_date == on_day)
    if start is not None:
      q = q.filter(BankMovement.movement_date >= start)
    if end is not None:
      q = q.filter(BankMovement.movement_date < end)
    return _dec(q.scalar())

  ent_oggi = _sum_bank("entrata", on_day=today)
  usc_oggi = _sum_bank("uscita", on_day=today)

  count_q = db.query(func.count(BankMovement.id))
  if scope_ids is not None:
    count_q = count_q.filter(BankMovement.bank_account_id.in_(scope_ids))
  # Se inbox movimenti vuota, usa heuristic Prima Nota banca (non sul filtro società)
  mov_count = count_q.scalar() or 0
  if mov_count == 0 and not company_id:
    ent_e = db.query(func.coalesce(func.sum(CashEntry.amount), 0)).filter(
      _fiscale_filter(), CashEntry.type == "entrata", _banca_conto_sql(), func.date(CashEntry.entry_date) == today
    ).scalar()
    usc_e = db.query(func.coalesce(func.sum(CashEntry.amount), 0)).filter(
      _fiscale_filter(), CashEntry.type == "uscita", _banca_conto_sql(), func.date(CashEntry.entry_date) == today
    ).scalar()
    ent_oggi = _dec(ent_e)
    usc_oggi = _dec(usc_e)
    saldo_totale = _dec(
      db.query(func.coalesce(func.sum(CashEntry.amount), 0))
      .filter(_fiscale_filter(), CashEntry.type == "entrata", _banca_conto_sql())
      .scalar()
    ) - _dec(
      db.query(func.coalesce(func.sum(CashEntry.amount), 0))
      .filter(_fiscale_filter(), CashEntry.type == "uscita", _banca_conto_sql())
      .scalar()
    )
  else:
    saldo_totale = sum((_dec(a["saldo_disponibile"]) for a in accounts), Decimal("0.00"))

  # Flusso mensile (6 mesi) da bank_movements, fallback cash
  monthly = []
  y, m = today.year, today.month
  for _ in range(6):
    key = f"{y:04d}-{m:02d}"
    if mov_count > 0 or company_id:
      start = date(y, m, 1)
      if m == 12:
        end = date(y + 1, 1, 1)
      else:
        end = date(y, m + 1, 1)
      ent = _sum_bank("entrata", start=start, end=end)
      usc = _sum_bank("uscita", start=start, end=end)
    else:
      start_dt = datetime(y, m, 1, tzinfo=timezone.utc)
      if m == 12:
        end_dt = datetime(y + 1, 1, 1, tzinfo=timezone.utc)
      else:
        end_dt = datetime(y, m + 1, 1, tzinfo=timezone.utc)
      ent = _dec(
        db.query(func.coalesce(func.sum(CashEntry.amount), 0))
        .filter(
          _fiscale_filter(),
          CashEntry.type == "entrata",
          _banca_conto_sql(),
          CashEntry.entry_date >= start_dt,
          CashEntry.entry_date < end_dt,
        )
        .scalar()
      )
      usc = _dec(
        db.query(func.coalesce(func.sum(CashEntry.amount), 0))
        .filter(
          _fiscale_filter(),
          CashEntry.type == "uscita",
          _banca_conto_sql(),
          CashEntry.entry_date >= start_dt,
          CashEntry.entry_date < end_dt,
        )
        .scalar()
      )
    monthly.append(
      {
        "month_key": key,
        "month_label": f"{m:02d}/{y}",
        "entrate": float(ent),
        "uscite": float(usc),
        "netto": float(ent - usc),
      }
    )
    m -= 1
    if m == 0:
      m = 12
      y -= 1
  monthly.reverse()

  ultimi = list_movements(db, company=company_id, limit=8)
  if not ultimi and mov_count == 0:
    cash_q = db.query(CashEntry).filter(_fiscale_filter(), _banca_conto_sql())
    if company_id:
      cash_q = cash_q.filter(CashEntry.activity == _activity_for_bank_company(company_id))
    cash_recent = cash_q.order_by(CashEntry.entry_date.desc()).limit(8).all()
    for ce in cash_recent:
      d = ce.entry_date.date() if isinstance(ce.entry_date, datetime) else ce.entry_date
      ultimi.append(
        {
          "id": f"cash-{ce.id}",
          "bank_account_id": None,
          "account_label": ce.conto or "Banca",
          "movement_date": d.isoformat() if d else None,
          "description": ce.description,
          "causale": ce.conto,
          "movement_type": ce.type,
          "amount": float(_dec(ce.amount)),
          "counterparty": None,
          "category": None,
          "reconciliation_status": "matched" if ce.invoice_id else "unmatched",
          "source": "cash",
        }
      )

  unmatched_q = db.query(func.count(BankMovement.id)).filter(
    BankMovement.reconciliation_status == "unmatched"
  )
  difference_q = db.query(func.count(BankMovement.id)).filter(
    BankMovement.reconciliation_status == "difference"
  )
  if scope_ids is not None:
    unmatched_q = unmatched_q.filter(BankMovement.bank_account_id.in_(scope_ids))
    difference_q = difference_q.filter(BankMovement.bank_account_id.in_(scope_ids))
  unmatched = unmatched_q.scalar() or 0
  differences = difference_q.scalar() or 0
  avvisi = []
  disconnected = [a for a in accounts if a["connection_status"] != "connected"]
  if disconnected:
    avvisi.append(f"{len(disconnected)} conto/i non collegati")
  needs_relink = int(eb_consent.get("needs_action") or 0)
  if needs_relink:
    avvisi.append(
      f"{needs_relink} conto/i Enable Banking da ricollegare "
      f"(entro {eb_consent.get('warn_days') or 5} giorni o scaduti)"
    )
  if unmatched:
    avvisi.append(f"{unmatched} movimenti da riconciliare")
  if differences:
    avvisi.append(f"{differences} differenze da verificare")
  if mov_count == 0:
    avvisi.append("Nessun movimento bancario importato: usa Sincronizza sui conti o importa da Prima Nota")

  company_labels = {
    "mediazione_a": "Mediazione A · Mani in Pasta Abba",
    "mediazione_z": "Mediazione Z · Mani in Pasta Zanardelli",
    "via_lattea": "Via Lattea · Mucche Volanti",
    "risacca": "Risacca · Bar Momento",
    "pg": "PG · Gazza Ladra",
    "condiviso": "Condiviso",
  }
  company_order = ["mediazione_a", "mediazione_z", "via_lattea", "risacca", "pg", "condiviso"]
  grouped: Dict[str, List[Dict[str, Any]]] = {}
  for account in accounts:
    cid = str(account.get("company") or "").strip().lower() or "condiviso"
    grouped.setdefault(cid, []).append(account)
  societa = []
  for cid in company_order:
    rows = grouped.get(cid) or []
    if not rows:
      continue
    ids = [int(a["id"]) for a in rows if a.get("id")]
    id_set = set(ids)
    ent_c = Decimal("0.00")
    usc_c = Decimal("0.00")
    ultimi_c: List[Dict[str, Any]] = []
    if ids and mov_count:
      ent_c = _dec(
        db.query(func.coalesce(func.sum(BankMovement.amount), 0))
        .filter(
          BankMovement.bank_account_id.in_(ids),
          BankMovement.movement_date == today,
          BankMovement.movement_type == "entrata",
        )
        .scalar()
      )
      usc_c = _dec(
        db.query(func.coalesce(func.sum(BankMovement.amount), 0))
        .filter(
          BankMovement.bank_account_id.in_(ids),
          BankMovement.movement_date == today,
          BankMovement.movement_type == "uscita",
        )
        .scalar()
      )
      ultimi_c = [
        m
        for m in list_movements(db, limit=80)
        if int(m.get("bank_account_id") or 0) in id_set
      ][:3]
    saldo_c = sum((_dec(a.get("saldo_disponibile")) for a in rows), Decimal("0.00"))
    societa.append(
      {
        "company": cid,
        "label": company_labels.get(cid, cid),
        "saldo": float(saldo_c),
        "entrate_oggi": float(ent_c),
        "uscite_oggi": float(usc_c),
        "liquidita_disponibile": float(saldo_c),
        "conti": [
          {
            "id": a.get("id"),
            "label": a.get("label") or a.get("account_name") or a.get("bank_name"),
            "bank_name": a.get("bank_name"),
            "iban": a.get("iban"),
            "saldo_disponibile": a.get("saldo_disponibile"),
            "connection_status": a.get("connection_status"),
            "eb_consent_days_left": a.get("eb_consent_days_left"),
            "eb_consent_status": a.get("eb_consent_status"),
            "eb_consent_message": a.get("eb_consent_message"),
          }
          for a in rows
        ],
        "ultimi_movimenti": ultimi_c,
      }
    )

  return {
    "saldo_totale": float(saldo_totale),
    "entrate_oggi": float(ent_oggi),
    "uscite_oggi": float(usc_oggi),
    "liquidita_disponibile": float(saldo_totale),
    "flusso_cassa_mese": float(ent_oggi - usc_oggi),  # placeholder day; monthly below
    "flussi_mensili": monthly,
    "ultimi_movimenti": ultimi,
    "avvisi": avvisi,
    "accounts_count": len(accounts),
    "month_start": month_start.isoformat(),
    "societa": societa,
    "eb_consent": eb_consent,
  }


def _normalize_doc_token(value: str) -> str:
  return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def _movement_search_blob(mov: BankMovement) -> str:
  return " ".join(
    [
      str(mov.description or ""),
      str(mov.causale or ""),
      str(mov.counterparty or ""),
      str(mov.notes or ""),
    ]
  )


def _invoice_number_in_text(invoice_number: Optional[str], text: str) -> bool:
  """Cerca il numero documento nel testo movimento (bonifico / causale)."""
  num = (invoice_number or "").strip()
  if not num:
    return False
  norm_num = _normalize_doc_token(num)
  # Numeri troppo corti (1, 12, 18…) generano falsi positivi nei bonifici
  if len(norm_num) < 3:
    return False
  text_u = (text or "").upper()
  num_u = num.upper()
  # Match con confini alfanumerici (evita falsi positivi su numeri corti)
  pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(num_u)}(?![A-Z0-9])", re.IGNORECASE)
  if pattern.search(text_u):
    return True
  if len(norm_num) >= 4:
    return norm_num in _normalize_doc_token(text_u)
  return False


_BANK_NAME_STOPWORDS = frozenset(
  {
    "srl",
    "srls",
    "spa",
    "snc",
    "sas",
    "soc",
    "coop",
    "societa",
    "unipersonale",
  }
)


def _supplier_in_blob(supplier_name: Optional[str], blob: str) -> bool:
  blob_u = (blob or "").upper()
  if not blob_u:
    return False
  raw = re.sub(r"[^A-Z0-9]+", " ", (supplier_name or "").upper())
  tokens = [t for t in raw.split() if len(t) >= 4 and t.lower() not in _BANK_NAME_STOPWORDS]
  if not tokens:
    return False
  return any(re.search(rf"(?<![A-Z0-9]){re.escape(t)}(?![A-Z0-9])", blob_u) for t in tokens)


_PLACEHOLDER_COUNTERPARTY_RE = re.compile(
  r"^(?:id=\S+(?:\s+Enable Banking)?|Enable Banking(?:\s*[·•\-].*)?)$",
  re.IGNORECASE,
)
_POS_OPERATION_RE = re.compile(
  r"\bOperazione\s+POS\b|\bPAGAMENTO\s+POS\b",
  re.IGNORECASE,
)
_POS_DATE_RE = re.compile(
  r"Operazione\s+POS.{0,48}?(\d{1,2})[./](\d{1,2})[./](\d{2,4})",
  re.IGNORECASE,
)
_SDD_RE = re.compile(
  r"\bSDD\b|\bPAGAMENTO\s+ADUE\b|\bADUE\b",
  re.IGNORECASE,
)
_NON_SUPPLIER_OUT_RE = re.compile(
  r"\b(?:F24|DELEGA\s+UNIFICATA|PAGAM\.\s*DELEGHE|MUTUO|CHIROGRAFARIO|CANONE)\b",
  re.IGNORECASE,
)


def _counterparty_is_placeholder(value: Optional[str]) -> bool:
  text = str(value or "").strip()
  if not text:
    return True
  if _PLACEHOLDER_COUNTERPARTY_RE.match(text):
    return True
  return text.lower().startswith("id=") and "enable banking" in text.lower()


def _movement_is_pos(blob: str) -> bool:
  return bool(_POS_OPERATION_RE.search(blob or ""))


def _movement_is_sdd(blob: str) -> bool:
  return bool(_SDD_RE.search(blob or ""))


def _movement_is_non_supplier(blob: str) -> bool:
  return bool(_NON_SUPPLIER_OUT_RE.search(blob or ""))


_POS_MERCHANT_RE = re.compile(
  r"(?:Carta\s+\*\d+|NEXI\s+\*\d+|\*\d{4})\s+(.+)$",
  re.IGNORECASE,
)


def _pos_merchant(blob: str) -> str:
  found = _POS_MERCHANT_RE.search(re.sub(r"\s+", " ", blob or "").strip())
  if not found:
    return ""
  merchant = found.group(1).strip(" -*")
  merchant = re.sub(r"\s+(?:ITA|IT|LU|LUXEMBOURG)\s*$", "", merchant, flags=re.IGNORECASE)
  return merchant[:80]


def _pos_merchant_conflicts(inv: Any, blob: str) -> bool:
  merchant = _pos_merchant(blob)
  if not merchant:
    return False
  return not _supplier_on_movement(inv, merchant, merchant)


def _pos_operation_date(blob: str) -> Optional[date]:
  found = _POS_DATE_RE.search(blob or "")
  if not found:
    return None
  day, month, year = int(found.group(1)), int(found.group(2)), int(found.group(3))
  if year < 100:
    year += 2000
  try:
    return date(year, month, day)
  except ValueError:
    return None


def _supplier_on_movement(inv: Any, beneficiary: str, blob: str) -> bool:
  supplier = getattr(inv, "supplier_name", None)
  if beneficiary and not _counterparty_is_placeholder(beneficiary) and _party_names_align(supplier, beneficiary):
    return True
  return _supplier_in_blob(supplier, blob)


def _as_date(value: Any) -> Optional[date]:
  if value is None:
    return None
  if isinstance(value, datetime):
    return value.date()
  if isinstance(value, date):
    return value
  text = str(value).strip()[:10]
  if len(text) >= 10 and text[4] == "-" and text[7] == "-":
    try:
      return date.fromisoformat(text[:10])
    except ValueError:
      return None
  return None


def _dates_compatible(inv: Any, mov: Any, *, max_days: int = 365) -> bool:
  """Bonifico non prima della fattura (tolleranza 3 gg) e entro max_days (pagamenti ritardati)."""
  inv_d = _as_date(getattr(inv, "invoice_date", None))
  mov_d = _as_date(getattr(mov, "movement_date", None))
  if not inv_d or not mov_d:
    return False
  delta = (mov_d - inv_d).days
  return -3 <= delta <= max_days


def _date_match_points(inv: Any, mov: Any) -> int:
  """Punti data: fino a 180 gg pieni; intorno alla scadenza; metà fino a 365 gg."""
  inv_d = _as_date(getattr(inv, "invoice_date", None))
  due_d = _as_date(getattr(inv, "due_date", None))
  mov_d = _as_date(getattr(mov, "movement_date", None))
  if not inv_d or not mov_d:
    return 0
  delta_inv = (mov_d - inv_d).days
  if delta_inv < -3:
    return 0
  if due_d:
    delta_due = (mov_d - due_d).days
    # Tipico: pagata vicino alla scadenza o nelle settimane successive
    if -21 <= delta_due <= 90:
      return _SCORE_DATE
    if -45 <= delta_due <= 180:
      return _SCORE_DATE
  if delta_inv <= 180:
    return _SCORE_DATE
  if delta_inv <= 365:
    return 5
  return 0


_BENE_LABEL_RE = re.compile(
  r"(?:"
  r"A\s+FAVORE\s+DI|"
  r"IN\s+FAVORE\s+DI|"
  r"A\s+FAV\.?\s+DI|"
  r"VS\.?\s*FAV(?:ORE)?\.?|"
  r"BENEFICIARI[OA]|"
  r"BENEF\.?|"
  r"BEN\.|"
  r"DESTINATARIO|"
  r"CREDITORE|"
  r"FORNITORE"
  r")\s*[:\-]?\s*",
  re.IGNORECASE,
)
_BENE_STOP_RE = re.compile(
  r"\b(?:IBAN|CRO|CRI|TRN|CAUSALE|CAUS\.|IMPORTO|EUR|EURO|COMMISSION\w*|"
  r"RIF(?:ERIMENTO)?\.?|FATT(?:URA)?|FT\.?|COD(?:ICE)?|SEPA|ISTANTANEO|"
  r"DISPOSTO|ADDEBITO|BONIFICO|PAGAMENTO)\b",
  re.IGNORECASE,
)
_BENE_GENERIC_RE = re.compile(
  r"^(?:bonifico|pagamento|addebito|sepa|disposizione|movimento|storno|commissione)\b",
  re.IGNORECASE,
)


def _trim_beneficiary(raw: str) -> str:
  text = re.sub(r"\s+", " ", str(raw or "")).strip(" ·|-:;,.\"'")
  if not text:
    return ""
  cut = _BENE_STOP_RE.search(text)
  if cut and cut.start() >= 3:
    text = text[: cut.start()]
  text = re.sub(r"\s+", " ", text).strip(" ·|-:;,.\"'")
  words = text.split()
  if len(words) > 8:
    text = " ".join(words[:8])
  letters = re.sub(r"[^A-Za-zÀ-ÿ]", "", text)
  if len(letters) < 4 or _BENE_GENERIC_RE.match(text):
    return ""
  return text[:120]


def _extract_beneficiary_name(text: str) -> str:
  """Nome beneficiario del bonifico, dalla causale del movimento."""
  flat = re.sub(r"\s+", " ", str(text or "")).strip()
  if not flat:
    return ""
  labeled = _BENE_LABEL_RE.search(flat)
  if labeled:
    name = _trim_beneficiary(flat[labeled.end() :])
    if name:
      return name
  parts = [p.strip() for p in re.split(r"\s+[·|]\s+", flat) if p.strip()]
  for part in parts:
    if _BENE_GENERIC_RE.match(part):
      continue
    name = _trim_beneficiary(part)
    if name and not _BENE_LABEL_RE.match(name):
      return name
  return ""


def _movement_beneficiary(mov: Any = None, blob: str = "") -> str:
  """Stesso nominativo della colonna Beneficiario in Movimenti (counterparty)."""
  stored = str(getattr(mov, "counterparty", "") or "").strip() if mov is not None else ""
  if stored and not _BENE_GENERIC_RE.match(stored) and not _counterparty_is_placeholder(stored):
    return _trim_beneficiary(stored) or stored[:120]
  raw = blob
  if not raw and mov is not None:
    raw = _movement_search_blob(mov)
  return _extract_beneficiary_name(raw)


def _party_compact(name: Optional[str]) -> str:
  raw = re.sub(r"[^A-Z0-9]", "", (name or "").upper())
  for stop in ("UNIPERSONALE", "SOCIETA", "SRLS", "SRL", "SPA", "SNC", "SAS", "COOP"):
    raw = raw.replace(stop, "")
  return raw


def _party_name_tokens(name: Optional[str]) -> List[str]:
  raw = re.sub(r"[^A-Z0-9]+", " ", (name or "").upper())
  extra_stop = {"dei", "del", "della", "delle", "degli", "di", "da", "the", "and"}
  return [
    t
    for t in raw.split()
    if len(t) >= 3 and t.lower() not in _BANK_NAME_STOPWORDS and t.lower() not in extra_stop and not t.isdigit()
  ]


def _party_names_align_raw(supplier_name: Optional[str], beneficiary: str) -> bool:
  """Stesso nome, senza la tabella alias."""
  left = _party_name_tokens(supplier_name)
  right = _party_name_tokens(beneficiary)
  if not left or not right:
    # Sigle spezzate: «FR. E VA. SRL» non ha token lunghi, ma il compatto FREVA sì.
    left_c = _party_compact(supplier_name)
    right_c = _party_compact(beneficiary)
    return len(left_c) >= 5 and (left_c in right_c or right_c in left_c)
  shared = set(left) & set(right)
  if shared:
    shorter = left if len(left) <= len(right) else right
    if len(shared) >= max(1, (len(shorter) + 1) // 2):
      return True
    if max(len(token) for token in shared) >= 6:
      return True
  joined_l = "".join(left)
  joined_r = "".join(right)
  return len(joined_l) >= 5 and (joined_l in joined_r or joined_r in joined_l)


def supplier_bank_aliases_path() -> Path:
  raw = (os.getenv("SUPPLIER_BANK_ALIASES_PATH") or "").strip()
  if raw:
    return Path(raw)
  return Path(__file__).resolve().parents[2] / "data" / "supplier_bank_aliases.json"


def _alias_side_match(left: Optional[str], right: Optional[str]) -> bool:
  if _party_names_align_raw(left, right or ""):
    return True
  a = _party_compact(left)
  b = _party_compact(right)
  if not a or not b:
    return False
  if len(a) < 4 or len(b) < 4:
    return a == b and len(a) >= 2
  return a == b or a in b or b in a


def load_supplier_bank_aliases() -> List[tuple]:
  """Coppie (nome in banca, nome in fattura)."""
  path = supplier_bank_aliases_path()
  if not path.is_file():
    return []
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except Exception:
    logger.warning("Alias fornitori illeggibile: %s", path, exc_info=True)
    return []
  rows = raw.get("aliases") if isinstance(raw, dict) else raw
  if not isinstance(rows, list):
    return []
  out: List[tuple] = []
  for row in rows:
    if not isinstance(row, dict):
      continue
    bank = str(row.get("bank_name") or "").strip()
    supplier = str(row.get("supplier_name") or "").strip()
    if bank and supplier:
      out.append((bank, supplier))
  return out


def remember_supplier_bank_alias(bank_name: str, supplier_name: str) -> None:
  """Memorizza un nome banca diverso da quello in fattura, per i bonifici successivi."""
  bank = str(bank_name or "").strip()
  supplier = str(supplier_name or "").strip()
  if not bank or not supplier:
    return
  if _party_names_align_raw(supplier, bank):
    return
  current = load_supplier_bank_aliases()
  for known_bank, known_supplier in current:
    if _alias_side_match(bank, known_bank) and _alias_side_match(supplier, known_supplier):
      return
  path = supplier_bank_aliases_path()
  try:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
      "aliases": [
        {"bank_name": b, "supplier_name": s} for b, s in current
      ] + [{"bank_name": bank, "supplier_name": supplier}]
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
  except Exception:
    logger.warning("Alias fornitore non salvato", exc_info=True)


def _alias_links(supplier_name: Optional[str], beneficiary: str) -> bool:
  if not supplier_name or not beneficiary:
    return False
  for bank_name, alias_supplier in load_supplier_bank_aliases():
    if _alias_side_match(beneficiary, bank_name) and _alias_side_match(supplier_name, alias_supplier):
      return True
  return False


def _party_names_align(supplier_name: Optional[str], beneficiary: str) -> bool:
  if _party_names_align_raw(supplier_name, beneficiary):
    return True
  return _alias_links(supplier_name, beneficiary)


_DOC_REF_RE = re.compile(
  r"(?:FATTURA|FATT\.?|FT\.?|N\.?\s*FATT\.?|DOC(?:UMENTO)?|N\.?\s*DOC)\s*[:.\-]?\s*"
  r"([A-Z0-9][A-Z0-9/\-]{2,24})",
  re.IGNORECASE,
)


_FT_ANCHOR_RE = re.compile(
  r"(?<![A-Z0-9])(?:SALDO\s+)?(?:FATTURE|FATTURA|FT\.?)(?![A-Z0-9])\s*(?:N\.?\s*)?",
  re.IGNORECASE,
)
_FT_NOTE_STOP_RE = re.compile(
  r"COMMIS|ADDEBITO|VOSTRA\s+DISPOSIZIONE|ID\.?\s*BON|C\.\s*BENEF|\bNOTE\s*:",
  re.IGNORECASE,
)


def extract_invoice_refs(blob: str) -> List[str]:
  """Numeri fattura scritti nella causale (SALDO FT '8947/01' '7684/01', 4952-4953, …)."""
  text = re.sub(r"\s+", " ", str(blob or ""))
  refs: List[str] = []
  seen: set[str] = set()
  for match in _FT_ANCHOR_RE.finditer(text):
    chunk = text[match.end(): match.end() + 220]
    stop = _FT_NOTE_STOP_RE.search(chunk)
    if stop:
      chunk = chunk[: stop.start()]
    for ref in _tokenize_invoice_refs(chunk):
      key = ref.upper()
      if key in seen:
        continue
      seen.add(key)
      refs.append(ref)
  return refs


_INVOICE_DIGIT_TOKEN_RE = re.compile(
  r"(?<!\d)(\d{2,8}(?:\s*[/-]\s*\d{1,4})?)(?!\d)",
)


def invoice_ref_digits(value: Optional[str]) -> str:
  """Solo cifre (e / - tra gruppi), senza lettere/etichette."""
  raw = str(value or "").strip()
  if not raw:
    return ""
  parts = re.findall(r"\d+(?:[/-]\d+)*", raw)
  return ", ".join(parts) if parts else ""


_BANKISH_MULTI_DASH_RE = re.compile(
  r"^\d{1,4}([-/]\d{1,4}){2,}$"  # es. 01-08-02-000008, 050-2024-10 (codici banca/F24)
)


def _looks_like_tax_or_f24(blob: str) -> bool:
  """Pagamenti tributi / F24: non vanno letti come fatture fornitore."""
  t = str(blob or "").lower()
  return bool(
    re.search(
      r"\b(?:f24|tribut|agenzia\s+entrate|pagament[oi]\s+ad\b|trib\.?\s*[-–]|uni\s*[-–]\s*pagament)\b",
      t,
    )
  )


def _is_bankish_doc_token(token: str) -> bool:
  """Riferimenti CRO/CBI/F24 con più segmenti, non numeri fattura tipo 8947/01."""
  raw = re.sub(r"\s+", "", str(token or "").strip())
  if not raw:
    return False
  if _BANKISH_MULTI_DASH_RE.fullmatch(raw):
    return True
  digits = re.sub(r"\D", "", raw)
  # CRO lunghi senza slash tipico fattura
  if len(digits) >= 10 and "/" not in raw:
    return True
  return False


def extract_invoice_digit_tokens(blob: str) -> List[str]:
  """Token numerici fattura: prima da ancore FT/SALDO, poi cifre isolate in causale.

  Esclude anni (20xx), F24/tributi e riferimenti bancari (CRO/PV).
  """
  if _looks_like_tax_or_f24(blob):
    return []

  primary = extract_invoice_refs(blob)
  out: List[str] = []
  seen: set[str] = set()

  def add(token: str, *, min_digits: int = 2) -> None:
    cleaned = invoice_ref_digits(token) or str(token or "").strip()
    if not cleaned:
      return
    # un solo gruppo principale
    first = cleaned.split(",")[0].strip()
    if _is_bankish_doc_token(first):
      return
    digits = re.sub(r"\D", "", first)
    if len(digits) < min_digits or len(digits) > 12:
      return
    if re.fullmatch(r"20\d{2}", digits):
      return
    key = _normalize_doc_token(first)
    if not key or key in seen:
      return
    seen.add(key)
    out.append(first)

  for ref in primary:
    add(ref)
  if out:
    return out

  text = re.sub(r"\s+", " ", str(blob or ""))
  # Evita «saldo agosto» senza numeri utili
  lower = text.lower()
  if re.search(r"saldo\s+(?:ft|fattur)", lower) and not re.search(r"\d{2,}", text):
    return []
  # Senza ancora FT/fattura: solo token abbastanza lunghi (evita 050, 01-08 da F24/bonifici)
  for match in _INVOICE_DIGIT_TOKEN_RE.finditer(text):
    add(match.group(1), min_digits=4)
  return out


def _tokenize_invoice_refs(chunk: str) -> List[str]:
  chunk = (chunk or "").strip(" .:-")
  chunk = re.sub(r"\b(20\d)\s+(\d)\b", r"\1\2", chunk)
  if not re.search(r"\d", chunk):
    return []
  # «saldo fatture agosto» o «dal 17 al 31 luglio»: periodo, non un elenco di numeri.
  scrub = re.sub(
    r"(?i)\b(?:dal|da|al|a|del|di)\s+\d{1,2}(?:\s+(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre))?(?:\s+20\d{2})?",
    " ",
    chunk,
  )
  scrub = re.sub(
    r"(?i)\b(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)\b(?:\s+20\d{2})?",
    " ",
    scrub,
  )
  scrub = re.sub(r"\b20\d{2}\b", " ", scrub)
  if not re.search(r"\d", scrub):
    return []
  leftovers = re.findall(r"\d+", scrub)
  if leftovers and all(re.fullmatch(r"20\d{0,2}", n) for n in leftovers):
    return []
  found: List[str] = []

  def add(token: str) -> None:
    token = re.sub(r"\s+", "", str(token or "")).strip(" .'\"-/")
    if not token or not re.search(r"\d", token):
      return
    if re.fullmatch(r"20\d{2}", token):
      return
    digits = re.sub(r"\D", "", token)
    if len(digits) < 2 or len(digits) > 12:
      return
    found.append(token.upper())

  for quoted in re.findall(r"'([^']{1,40})'", chunk):
    piece = quoted.strip()
    if re.fullmatch(r"\d+(?:-\d+)+", re.sub(r"\s+", "", piece)):
      for part in re.split(r"\s*-\s*", piece):
        add(part)
    else:
      add(piece)

  rest = re.sub(r"'[^']*'", " ", chunk)
  rest = re.sub(r"(?i)\bdel\s+\d{1,2}(?:\s+[a-zàèéìòù]+)?(?:\s+\d{4})?", " ", rest)
  rest = re.split(r"(?i)\bal\s+netto\b", rest)[0]
  rest = re.sub(r"(\d{1,3})\s+(\d{3,})", r"\1\2", rest)
  rest = re.sub(r"(?i)\b(?:saldo|fatture|fattura|n)\b", " ", rest)
  rest = re.sub(r"\s+", " ", rest).strip(" .:-")
  if re.fullmatch(r"[A-Z]{1,4}-?\d[\w/\-]*", rest, re.IGNORECASE) and not re.fullmatch(
    r"\d+(?:-\d+)+", rest
  ):
    add(rest)
    rest = ""
  for part in re.split(r"[\s,;]+|\s+\be\b\s+|(?<=\d)\s*-\s*(?=\d)", rest):
    part = re.split(r"(?i)id\.?", part.strip(" .-'/"))[0]
    matched = re.match(r"([A-Z]{0,4}\d[\w./\-]{0,30})", part, re.IGNORECASE)
    if not matched:
      continue
    token = matched.group(1).strip("./-")
    if re.fullmatch(r"\d+(?:-\d+)+", token):
      for piece in token.split("-"):
        add(piece)
    else:
      add(token)
  if len(found) > 1 and len(re.sub(r"\D", "", found[-1])) <= 1:
    found = found[:-1]
  out: List[str] = []
  seen: set[str] = set()
  for token in found:
    if token in seen:
      continue
    seen.add(token)
    out.append(token)
  return out


def _ref_matches_number(ref: str, invoice_number: Optional[str]) -> bool:
  ref_s = re.sub(r"\s+", "", (ref or "").upper())
  num_s = re.sub(r"\s+", "", (invoice_number or "").upper())
  if not ref_s or not num_s:
    return False
  if ref_s == num_s:
    return True
  # Prefissi corti (050, 01-08) collegano per errore codici banca/F24 a fatture
  ref_digits = re.sub(r"\D", "", ref_s)
  if len(ref_digits) < 4:
    return False
  if _is_bankish_doc_token(ref_s) or _is_bankish_doc_token(num_s):
    return False
  if num_s.startswith(ref_s):
    sep = num_s[len(ref_s) : len(ref_s) + 1]
    rest = num_s[len(ref_s) + 1 :]
    # Tipico n. fattura: 8947 → 8947/01 (un suffisso, ref senza già - / .)
    if (
      sep in {"/", "-", "."}
      and re.fullmatch(r"[A-Z0-9]{1,12}", rest or "")
      and not re.search(r"[-/.]", ref_s)
    ):
      return True
  if len(ref_digits) >= 8 and num_s.startswith(ref_s) and not re.search(r"[-/.]", ref_s):
    return True
  return False


def _extract_doc_ref(blob: str) -> str:
  """Numero fattura citato nella causale del bonifico."""
  refs = extract_invoice_refs(blob)
  if refs:
    return ", ".join(refs)[:80]
  match = _DOC_REF_RE.search(str(blob or ""))
  if not match:
    return ""
  token = match.group(1).strip(" .-")
  if len(_normalize_doc_token(token)) < 3:
    return ""
  return token[:40]


def _extract_bonifico_ref(blob: str) -> Optional[str]:
  """Ricava CRO / CRI / TRN / ID bonifico (anche Enable Banking) dalla causale/note."""
  text = str(blob or "")
  if not text.strip():
    return None
  patterns = (
    r"\bCRO[\s.:/-]*([A-Z0-9]{6,35})\b",
    r"\bCRI[\s.:/-]*([A-Z0-9]{6,35})\b",
    r"\bTRN[\s.:/-]*([A-Z0-9]{6,35})\b",
    r"\bE2E[\s.:/-]*([A-Z0-9]{6,35})\b",
    r"\bEND[\s\-]?TO[\s\-]?END(?:[\s\-]?ID)?[\s.:/-]*([A-Z0-9]{6,35})\b",
    r"\bID[\s.:/-]*BON(?:IFICO)?[\s.:/-]*([A-Z0-9]{6,35})\b",
    r"\bBON(?:IFICO)?[\s.:/-]*N?[°.]?\s*([A-Z0-9]{6,35})\b",
    r"\bRIF(?:ERIMENTO)?[\s.:/-]*(?:BON(?:IFICO)?)?[\s.:/-]*([A-Z0-9]{6,35})\b",
    # Sync Enable Banking: notes = "Enable Banking · id=…"
    r"(?:Enable Banking\s*[·•\-]?\s*)?id=([A-Za-z0-9._\-]{6,64})",
  )
  up = text.upper()
  for pat in patterns:
    m = re.search(pat, up, re.IGNORECASE)
    if m:
      ref = str(m.group(1) or "").strip(" .-_/")
      if len(ref) >= 6:
        return ref[:40]
  return None


def _movement_amount_matches_invoice(inv: Any, mov: Any) -> bool:
  total = abs(_dec(getattr(inv, "total", 0)))
  amt = abs(_dec(getattr(mov, "amount", 0)))
  if total <= Decimal("0.009") or amt <= Decimal("1.00"):
    return False
  paid = abs(_dec(getattr(inv, "amount_paid", 0)))
  residuo = abs(total - paid)
  if residuo <= Decimal("0.009"):
    residuo = total
  if abs(total - amt) <= Decimal("0.05") or abs(residuo - amt) <= Decimal("0.05"):
    return True
  # Anche match diretto sull'importo già registrato come pagato
  if paid > Decimal("0.009") and abs(paid - amt) <= Decimal("0.05"):
    return True
  return False


# Pesi score riconciliazione (totale 100)
_SCORE_AMOUNT = 40
_SCORE_PARTY = 30
_SCORE_NUMBER = 20
_SCORE_DATE = 10
_SCORE_AUTO = 80  # riconcilia subito
_SCORE_PROBABLE = 70  # proposta / one-click
_AMOUNT_FEE_TOLERANCE = Decimal("2.00")  # abbuono/commissione


def _invoice_residuo(inv: Any) -> Decimal:
  total = abs(_dec(getattr(inv, "total", 0)))
  paid = abs(_dec(getattr(inv, "amount_paid", 0)))
  residuo = total - paid
  if residuo <= Decimal("0.009"):
    return Decimal("0.00")
  return residuo


def _score_amount_vs_targets(amt: Decimal, targets: List[tuple[str, Decimal]]) -> Dict[str, Any]:
  """Confronta l'importo banca con residuo / totale / importo pagato.

  Ritorna points (0–40), partial, best diff e quale target ha vinto.
  """
  best_points = 0
  best_diff: Optional[Decimal] = None
  best_label = ""
  partial = False
  if amt <= Decimal("1.00"):
    return {"points": 0, "partial": False, "diff": None, "matched_as": None}

  for label, target in targets:
    if target is None or target <= Decimal("0.009"):
      continue
    diff = abs(target - amt)
    if best_diff is None or diff < best_diff:
      best_diff = diff
    points = 0
    is_partial = False
    if diff <= Decimal("0.05"):
      points = _SCORE_AMOUNT
    elif diff <= _AMOUNT_FEE_TOLERANCE:
      points = 25
    elif amt < target - Decimal("0.05") and amt >= target * Decimal("0.4"):
      points = 15
      is_partial = True
    if points > best_points:
      best_points = points
      best_label = label
      partial = is_partial
      best_diff = diff
    elif points == best_points and points > 0 and (best_diff is None or diff < best_diff):
      best_label = label
      partial = is_partial
      best_diff = diff

  return {
    "points": best_points,
    "partial": partial if best_points > 0 else False,
    "diff": best_diff,
    "matched_as": best_label or None,
  }


def score_movement_invoice(inv: Any, mov: Any, blob: str) -> Dict[str, Any]:
  """Score 0–100: importo 40 + anagrafica 30 + n. fattura 20 + data 10.

  bande: auto (≥80), probable (70–79), review (<70).
  L'importo banca viene confrontato con residuo, totale e importo pagato.
  I bonifici ritardati (fino a ~1 anno) restano riconoscibili se importo+fornitore
  o importo+n. documento sono solidi.
  """
  breakdown = {"amount": 0, "party": 0, "number": 0, "date": 0}
  if getattr(mov, "movement_type", None) and str(mov.movement_type).lower() != "uscita":
    return {
      "score": 0,
      "band": "review",
      "breakdown": breakdown,
      "partial": False,
      "amount_diff": None,
      "amount_matched_as": None,
    }

  total = abs(_dec(getattr(inv, "total", 0)))
  paid = abs(_dec(getattr(inv, "amount_paid", 0)))
  residuo = _invoice_residuo(inv)
  amt = abs(_dec(getattr(mov, "amount", 0)))

  amount_targets: List[tuple[str, Decimal]] = []
  if residuo > Decimal("0.009"):
    amount_targets.append(("residuo", residuo))
  if total > Decimal("0.009"):
    amount_targets.append(("totale", total))
  if paid > Decimal("0.009"):
    amount_targets.append(("pagato", paid))
  # Se già saldata, confronta comunque col totale (riverifica bonifico)
  if not amount_targets and total > Decimal("0.009"):
    amount_targets.append(("totale", total))

  amount_hit = _score_amount_vs_targets(amt, amount_targets)
  breakdown["amount"] = int(amount_hit["points"])
  partial = bool(amount_hit["partial"])
  diff = amount_hit["diff"]

  beneficiary = _movement_beneficiary(mov, blob)
  supplier_name = getattr(inv, "supplier_name", None)
  party_hit = _supplier_on_movement(inv, beneficiary, blob)
  if party_hit:
    breakdown["party"] = _SCORE_PARTY
  else:
    # P.IVA in causale
    vat = str(
      getattr(inv, "supplier_vat", None) or getattr(inv, "vat_number", None) or ""
    ).strip()
    if vat and len(re.sub(r"\D", "", vat)) >= 11:
      vat_digits = re.sub(r"\D", "", vat)
      blob_digits = re.sub(r"\D", "", blob or "")
      if vat_digits and vat_digits in blob_digits:
        breakdown["party"] = _SCORE_PARTY

  num = str(getattr(inv, "invoice_number", None) or "").strip()
  norm = _normalize_doc_token(num)
  has_num = _invoice_number_in_text(num, blob)
  if has_num:
    if len(norm) < 4:
      # numeri corti: solo se c'è anche importo o fornitore
      if breakdown["amount"] >= 25 or breakdown["party"] >= _SCORE_PARTY:
        breakdown["number"] = _SCORE_NUMBER
    else:
      breakdown["number"] = _SCORE_NUMBER

  breakdown["date"] = _date_match_points(inv, mov)

  score = int(sum(breakdown.values()))
  amount_exact = breakdown["amount"] >= _SCORE_AMOUNT
  party_ok = breakdown["party"] >= _SCORE_PARTY
  number_ok = breakdown["number"] >= _SCORE_NUMBER
  date_ok = _dates_compatible(inv, mov, max_days=365)

  # Regole auto per bonifici tipici / ritardati (senza file pagamenti)
  if not partial and date_ok and amount_exact and number_ok and len(norm) >= 4:
    # Importo esatto + n. fattura in causale → prova forte
    score = max(score, _SCORE_AUTO)
  elif not partial and date_ok and amount_exact and party_ok:
    # Importo esatto + beneficiario/fornitore entro 1 anno dalla fattura
    score = max(score, _SCORE_AUTO)
  elif not partial and amount_exact and number_ok and party_ok and len(norm) >= 4:
    # Tre segnali solidi anche se la data è debole
    score = max(score, _SCORE_AUTO)

  if score >= _SCORE_AUTO:
    band = "auto"
  elif score >= _SCORE_PROBABLE:
    band = "probable"
  else:
    band = "review"

  # Numeri corti senza importo forte → mai auto
  if has_num and len(norm) < 4 and breakdown["amount"] < 25:
    if band == "auto":
      band = "probable"
      score = min(score, _SCORE_PROBABLE + 5)

  return {
    "score": score,
    "band": band,
    "breakdown": breakdown,
    "partial": partial,
    "amount_diff": float(diff) if diff is not None else None,
    "amount_matched_as": amount_hit.get("matched_as"),
  }


def _bank_movement_pays_invoice(inv: Any, mov: Any, blob: str) -> bool:
  """True se lo score è almeno auto (≥80): riconciliazione affidabile."""
  return score_movement_invoice(inv, mov, blob)["band"] == "auto"


def _enrich_movement_out(out: Dict[str, Any], mov: Any = None, blob: str = "") -> Dict[str, Any]:
  """Aggiunge beneficiario e n. bonifico/CRO ricavati dalla causale."""
  raw = blob
  if not raw and mov is not None:
    raw = _movement_search_blob(mov)
  enriched = dict(out)
  beneficiary = _movement_beneficiary(mov, raw)
  if beneficiary:
    enriched["beneficiary"] = beneficiary
    if not str(enriched.get("counterparty") or "").strip():
      enriched["counterparty"] = beneficiary
  ref = _extract_bonifico_ref(raw)
  if ref:
    enriched["bonifico_ref"] = ref
  doc_ref = _extract_doc_ref(raw)
  if doc_ref:
    enriched["doc_ref"] = doc_ref
  return enriched


_IT_MONTHS = {
  "gennaio": 1,
  "febbraio": 2,
  "marzo": 3,
  "aprile": 4,
  "maggio": 5,
  "giugno": 6,
  "luglio": 7,
  "agosto": 8,
  "settembre": 9,
  "ottobre": 10,
  "novembre": 11,
  "dicembre": 12,
}
_CREDIT_NOTE_RE = re.compile(r"(?i)(?:^|[^A-Z0-9])NC(?:[^A-Z0-9]|$)")


def _is_credit_note(inv: Any) -> bool:
  num = str(getattr(inv, "invoice_number", None) or "")
  if _CREDIT_NOTE_RE.search(num):
    return True
  return _dec(getattr(inv, "total", 0)) < Decimal("-0.009")


def _saldo_period(blob: str, mov_date: Optional[date]) -> Optional[tuple]:
  """(anno, mese, nome mese) se la causale è un saldo del mese, senza elenco numeri."""
  text = (blob or "").lower()
  if mov_date is None:
    return None
  idx = text.find("saldo fattur")
  if idx < 0:
    short = re.search(r"saldo\s+ft\b", text)
    if not short:
      return None
    # «saldo ft agosto», non «saldo ft 760» o un elenco di numeri.
    after = text[short.end(): short.end() + 48]
    if re.search(r"\d{3,}", after):
      return None
    idx = short.start()
  window = text[idx:idx + 80]
  month = None
  month_name = ""
  for name, num in _IT_MONTHS.items():
    if re.search(rf"\b{name}\b", window):
      month = num
      month_name = name
      break
  if month is None:
    return None
  year = mov_date.year
  if month > mov_date.month:
    year -= 1
  return year, month, month_name


def allocate_saldo_fatture(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  skip_invoice_ids: Optional[set] = None,
  skip_movement_ids: Optional[set] = None,
) -> Dict[int, Dict[str, Any]]:
  """Un bonifico «saldo fatture <mese>» che quadra con le fatture del fornitore.

  La nota di credito e la fattura dello stesso importo (quella stornata) restano fuori.
  Un movimento può coprire più fatture. I movimenti già usati 1:1 non vengono toccati.
  """
  skip_inv = set(skip_invoice_ids or ())
  skip_mov = skip_movement_ids if skip_movement_ids is not None else set()
  claimed: set[int] = set()
  out: Dict[int, Dict[str, Any]] = {}

  candidates: List[tuple] = []
  for meta in mov_meta:
    mov = meta["mov"]
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    mid = int(getattr(mov, "id") or 0)
    if mid and mid in skip_mov:
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    mov_d = _as_date(getattr(mov, "movement_date", None))
    period = _saldo_period(meta.get("blob") or "", mov_d)
    if not period:
      continue
    beneficiary = _movement_beneficiary(mov, meta.get("blob") or "")
    if not beneficiary:
      continue
    candidates.append((amt, meta, period, beneficiary))

  by_month: Dict[tuple, List[Any]] = {}
  for inv in invoices:
    inv_d = _as_date(getattr(inv, "invoice_date", None))
    if not inv_d:
      continue
    by_month.setdefault((inv_d.year, inv_d.month), []).append(inv)

  candidates.sort(key=lambda item: item[0], reverse=True)
  for amt, meta, (year, month, month_name), beneficiary in candidates:
    month_inv: List[Any] = []
    for inv in by_month.get((year, month), ()):
      iid = int(getattr(inv, "id"))
      if iid in skip_inv or iid in claimed:
        continue
      if not _supplier_on_movement(inv, beneficiary, meta.get("blob") or ""):
        continue
      month_inv.append(inv)
    chosen: Optional[List[Any]] = None
    for group in _saldo_candidate_groups(month_inv):
      remaining = _saldo_payable(group)
      if remaining is None:
        continue
      total = sum((abs(_dec(getattr(inv, "total", 0))) for inv in remaining), Decimal("0.00"))
      if abs(total - amt) <= Decimal("0.05"):
        chosen = remaining
        break
    if not chosen:
      continue
    mov_id = int(getattr(meta["mov"], "id") or 0)
    if mov_id:
      skip_mov.add(mov_id)
    for inv in chosen:
      iid = int(getattr(inv, "id"))
      claimed.add(iid)
      out[iid] = {"meta": meta, "month_label": month_name, "year": year}
  return out


def _saldo_candidate_groups(month_inv: List[Any]) -> List[List[Any]]:
  """Prima tutte le società insieme, poi una società alla volta."""
  groups = [month_inv]
  buckets: Dict[str, List[Any]] = {}
  for inv in month_inv:
    key = str(getattr(inv, "company", None) or "").strip()
    if key:
      buckets.setdefault(key, []).append(inv)
  if len(buckets) > 1:
    groups.extend(buckets.values())
  return groups


def _saldo_payable(month_inv: List[Any]) -> Optional[List[Any]]:
  credits = [inv for inv in month_inv if _is_credit_note(inv)]
  ordinary = [inv for inv in month_inv if inv not in credits]
  remaining = list(ordinary)
  for cred in credits:
    cred_amt = abs(_dec(getattr(cred, "total", 0)))
    twins = [
      inv
      for inv in remaining
      if abs(abs(_dec(getattr(inv, "total", 0))) - cred_amt) <= Decimal("0.05")
    ]
    if len(twins) != 1:
      return None
    remaining.remove(twins[0])
  if len(remaining) < 2:
    return None
  return remaining


def _invoice_for_ref(ref: str, invoices: List[Any]) -> Optional[Any]:
  hits = [
    inv
    for inv in invoices
    if _ref_matches_number(ref, getattr(inv, "invoice_number", None))
  ]
  if len(hits) == 1:
    return hits[0]
  exact = [
    inv
    for inv in hits
    if re.sub(r"\s+", "", str(getattr(inv, "invoice_number", "") or "")).upper() == re.sub(r"\s+", "", ref).upper()
  ]
  if len(exact) == 1:
    return exact[0]
  return None


def allocate_cited_invoices(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  skip_invoice_ids: Optional[set] = None,
  skip_movement_ids: Optional[set] = None,
) -> Dict[int, Dict[str, Any]]:
  """Bonifico che elenca i numeri fattura in causale e la cui somma quadra.

  Se manca anche un solo numero, o la somma non è l'importo del bonifico, non allega.
  """
  skip_inv = set(skip_invoice_ids or ())
  skip_mov = skip_movement_ids if skip_movement_ids is not None else set()
  claimed: set[int] = set()
  out: Dict[int, Dict[str, Any]] = {}

  candidates: List[tuple] = []
  for meta in mov_meta:
    mov = meta["mov"]
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    mid = int(getattr(mov, "id") or 0)
    if mid and mid in skip_mov:
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    refs = extract_invoice_digit_tokens(meta.get("blob") or "")
    if not refs:
      continue
    beneficiary = _movement_beneficiary(mov, meta.get("blob") or "")
    if not beneficiary:
      continue
    candidates.append((amt, meta, refs, beneficiary))

  candidates.sort(key=lambda item: item[0], reverse=True)
  for amt, meta, refs, beneficiary in candidates:
    pool = []
    for inv in invoices:
      iid = int(getattr(inv, "id"))
      if iid in skip_inv or iid in claimed:
        continue
      if not _supplier_on_movement(inv, beneficiary, meta.get("blob") or ""):
        continue
      pool.append(inv)
    chosen: List[Any] = []
    seen_ids: set[int] = set()
    complete = True
    for ref in refs:
      inv = _invoice_for_ref(ref, pool)
      if inv is None:
        complete = False
        break
      iid = int(getattr(inv, "id"))
      if iid in seen_ids:
        continue
      seen_ids.add(iid)
      chosen.append(inv)
    if not complete or not chosen:
      continue
    total = sum((abs(_dec(getattr(inv, "total", 0))) for inv in chosen), Decimal("0.00"))
    if abs(total - amt) > Decimal("0.05"):
      continue
    mov_id = int(getattr(meta["mov"], "id") or 0)
    if mov_id:
      skip_mov.add(mov_id)
    for inv in chosen:
      iid = int(getattr(inv, "id"))
      claimed.add(iid)
      out[iid] = {"meta": meta, "cited": True, "refs": refs}
  return out


_NUM_RANGE_RE = re.compile(
  r"(?:dalla|dal)\s+n?\.?\s*(\d{2,8})\s+(?:alla|al)\s+n?\.?\s*(\d{2,8})"
  r"|da\s+n\.?\s*(\d{2,8})\s+a\s+n\.?\s*(\d{2,8})",
  re.IGNORECASE,
)


def _invoice_leading_number(invoice_number: Optional[str]) -> Optional[int]:
  match = re.match(r"\D*(\d{2,8})", str(invoice_number or ""))
  if not match:
    return None
  return int(match.group(1))


def invoice_named_on_group_wire(inv: Any, mov: Any, blob: str) -> bool:
  """Un saldo di gruppo tiene pagata solo la fattura scritta in causale, non tutto il fornitore."""
  beneficiary = _movement_beneficiary(mov, blob)
  supplier = getattr(inv, "supplier_name", None)
  if beneficiary and not _party_names_align(supplier, beneficiary):
    return False
  num = str(getattr(inv, "invoice_number", None) or "").strip()
  if not num:
    return False
  for ref in extract_invoice_digit_tokens(blob):
    if _ref_matches_number(ref, num):
      return True
  text = blob or ""
  if "saldo" in text.lower():
    found = _NUM_RANGE_RE.search(text)
    if found:
      nums = [int(group) for group in found.groups() if group]
      if len(nums) == 2:
        lo, hi = sorted(nums)
        lead = _invoice_leading_number(num)
        if lead is not None and lo <= lead <= hi:
          return True
  return False


def _invoice_protected_by_bank_evidence(inv_dto: Any, mov_meta: List[Dict[str, Any]]) -> bool:
  """True se un bonifico matched prova il pagamento (FK, nota multi-fattura, numeri in causale)."""
  inv_id = int(getattr(inv_dto, "id") or 0)
  num = str(getattr(inv_dto, "invoice_number", None) or "").strip()
  num_key = _normalize_doc_token(num)
  supplier = getattr(inv_dto, "supplier_name", None)

  for meta in mov_meta:
    mov = meta["mov"]
    status = str(getattr(mov, "reconciliation_status", "") or "").lower()
    if status not in {"matched", "difference"}:
      continue
    linked = getattr(mov, "matched_invoice_id", None)
    if linked and int(linked) == inv_id:
      return True

    blob = meta.get("blob") or ""
    note_nums = _parse_linked_invoices_note(getattr(mov, "notes", None))
    for raw in note_nums:
      if num_key and _normalize_doc_token(raw) == num_key:
        return True
      if num and _ref_matches_number(raw, num):
        return True

    beneficiary = meta.get("beneficiary") or _movement_beneficiary(mov, blob)
    if beneficiary and supplier and not _party_names_align(supplier, beneficiary):
      continue
    if invoice_named_on_group_wire(inv_dto, mov, blob):
      return True
    if num:
      for ref in extract_invoice_digit_tokens(blob):
        if _ref_matches_number(ref, num):
          return True
  return False


def allocate_number_ranges(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  skip_invoice_ids: Optional[set] = None,
  skip_movement_ids: Optional[set] = None,
) -> Dict[int, Dict[str, Any]]:
  """«Dalla n. 7905 alla n. 8764»: allega se la somma di quel intervallo quadra."""
  skip_inv = set(skip_invoice_ids or ())
  skip_mov = skip_movement_ids if skip_movement_ids is not None else set()
  claimed: set[int] = set()
  out: Dict[int, Dict[str, Any]] = {}
  candidates: List[tuple] = []
  for meta in mov_meta:
    mov = meta["mov"]
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    mid = int(getattr(mov, "id") or 0)
    if mid and mid in skip_mov:
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    blob = meta.get("blob") or ""
    if "saldo" not in blob.lower():
      continue
    found = _NUM_RANGE_RE.search(blob)
    if not found:
      continue
    nums = [int(g) for g in found.groups() if g]
    if len(nums) != 2:
      continue
    lo, hi = sorted(nums)
    beneficiary = _movement_beneficiary(mov, blob)
    if not beneficiary:
      continue
    candidates.append((amt, meta, lo, hi, beneficiary))
  candidates.sort(key=lambda item: item[0], reverse=True)
  for amt, meta, lo, hi, beneficiary in candidates:
    chosen: List[Any] = []
    for inv in invoices:
      iid = int(getattr(inv, "id"))
      if iid in skip_inv or iid in claimed:
        continue
      if not _party_names_align(getattr(inv, "supplier_name", None), beneficiary):
        continue
      leading = _invoice_leading_number(getattr(inv, "invoice_number", None))
      if leading is None or leading < lo or leading > hi:
        continue
      chosen.append(inv)
    if len(chosen) < 2:
      continue
    total = sum((abs(_dec(getattr(inv, "total", 0))) for inv in chosen), Decimal("0.00"))
    if abs(total - amt) > Decimal("0.05"):
      continue
    mov_id = int(getattr(meta["mov"], "id") or 0)
    if mov_id:
      skip_mov.add(mov_id)
    for inv in chosen:
      iid = int(getattr(inv, "id"))
      claimed.add(iid)
      out[iid] = {"meta": meta, "cited": True, "refs": [str(lo), str(hi)]}
  return out


_SUBSET_POOL_MAX = 20  # C(20,6) ≈ 39k: enumerazione esatta ancora leggera
_SUBSET_CANDIDATE_WIRES = 120
_SUBSET_TOL = Decimal("0.05")


def _subset_pick_best(
  hits: Sequence[Tuple[int, ...]],
  amounts: Sequence[Tuple[Any, Decimal]],
) -> Optional[Tuple[int, ...]]:
  """Tra sottoinsiemi della stessa taglia: preferisci indici contigui, poi span date minimo.

  Se restano più candidati equivalenti → None (ambiguo, non auto-abbinare).
  """
  if not hits:
    return None
  if len(hits) == 1:
    return hits[0]

  def _span_days(idxs: Tuple[int, ...]) -> int:
    dates = [_as_date(getattr(amounts[i][0], "invoice_date", None)) or date.min for i in idxs]
    return (max(dates) - min(dates)).days

  contiguous = [h for h in hits if h[-1] - h[0] == len(h) - 1]
  pool = contiguous if contiguous else list(hits)
  if len(pool) == 1:
    return pool[0]
  best_span = min(_span_days(h) for h in pool)
  tight = [h for h in pool if _span_days(h) == best_span]
  if len(tight) == 1:
    return tight[0]
  return None


def _subset_sum_invoices(
  invoices: List[Any],
  target: Decimal,
  *,
  max_items: int = 6,
  around: Optional[date] = None,
) -> Optional[List[Any]]:
  """Sottoinsieme (2…max_items) la cui somma totale ≈ target (±0,05 €).

  Enumerazione esatta sul pool (no greedy). Preferisce il sottoinsieme più piccolo;
  a parità, fatture consecutive per data / span minimo. Ambiguità → None.
  """
  amounts: List[Tuple[Any, Decimal]] = []
  for inv in invoices:
    residuo = _invoice_residuo(inv)
    amt = residuo if residuo > Decimal("0.009") else abs(_dec(getattr(inv, "total", 0)))
    if amt > Decimal("0.009") and amt <= target + _SUBSET_TOL:
      amounts.append((inv, amt))
  if len(amounts) < 2:
    return None

  if len(amounts) > _SUBSET_POOL_MAX:
    if around is not None:
      amounts.sort(
        key=lambda item: (
          abs(((_as_date(getattr(item[0], "invoice_date", None)) or around) - around).days),
          item[1],
        )
      )
    else:
      amounts.sort(
        key=lambda item: (_as_date(getattr(item[0], "invoice_date", None)) or date.min, item[1])
      )
    amounts = amounts[:_SUBSET_POOL_MAX]

  # Ordine cronologico: serve per preferire blocchi contigui (saldo periodo)
  amounts.sort(key=lambda item: (_as_date(getattr(item[0], "invoice_date", None)) or date.min, item[1]))
  n = len(amounts)
  tol = _SUBSET_TOL
  limit = min(max_items, n)

  full = sum((amt for _, amt in amounts), Decimal("0.00"))
  if abs(full - target) <= tol and 2 <= n <= limit:
    return [inv for inv, _ in amounts]

  for k in range(2, limit + 1):
    hits: List[Tuple[int, ...]] = []
    for idxs in combinations(range(n), k):
      total = sum((amounts[i][1] for i in idxs), Decimal("0.00"))
      if abs(total - target) <= tol:
        hits.append(idxs)
    if not hits:
      continue
    best = _subset_pick_best(hits, amounts)
    if best is None:
      return None
    return [amounts[i][0] for i in best]
  return None


def allocate_supplier_bundles(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  skip_invoice_ids: Optional[set] = None,
  skip_movement_ids: Optional[set] = None,
  include_paid: bool = False,
) -> Dict[int, Dict[str, Any]]:
  """Un bonifico = somma di 2+ fatture aperte dello stesso fornitore (beneficiario allineato).

  Copre i pagamenti multipli anche senza testo «saldo fatture <mese>» in causale.
  Con include_paid=True serve a verificare che un gruppo multi resti valido (no riapertura).
  """
  skip_inv = set(skip_invoice_ids or ())
  skip_mov = skip_movement_ids if skip_movement_ids is not None else set()
  claimed: set[int] = set()
  out: Dict[int, Dict[str, Any]] = {}

  pool_src: List[Any] = []
  for inv in invoices:
    iid = int(getattr(inv, "id"))
    if iid in skip_inv:
      continue
    status = (getattr(inv, "payment_status", None) or "unpaid")
    if status == "paid" and not include_paid:
      continue
    residuo = _invoice_residuo(inv)
    total = abs(_dec(getattr(inv, "total", 0)))
    if status == "paid":
      if total <= Decimal("0.009"):
        continue
    elif residuo <= Decimal("0.009") and total <= Decimal("0.009"):
      continue
    pool_src.append(inv)

  candidates: List[tuple] = []
  # Solo uscite ancora unmatched (o matched multi senza id): evita scan su tutto lo storico
  for meta in mov_meta:
    mov = meta["mov"]
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    mid = int(getattr(mov, "id") or 0)
    if mid and mid in skip_mov:
      continue
    status = str(getattr(mov, "reconciliation_status", "") or "")
    linked = getattr(mov, "matched_invoice_id", None)
    if not include_paid:
      if status == "matched" and linked:
        continue
      if status not in ("", "unmatched", "matched"):
        continue
    elif status == "matched" and linked:
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    beneficiary = _movement_beneficiary(mov, meta.get("blob") or "")
    if not beneficiary:
      continue
    candidates.append((amt, meta, beneficiary))
  # Priorità ai bonifici più grandi; finestra ampliata per non perdere multi medi
  candidates.sort(key=lambda item: item[0], reverse=True)
  candidates = candidates[:_SUBSET_CANDIDATE_WIRES]
  for amt, meta, beneficiary in candidates:
    pool = [
      inv
      for inv in pool_src
      if int(getattr(inv, "id")) not in claimed
      and _supplier_on_movement(inv, beneficiary, meta.get("blob") or "")
      and _dates_compatible(inv, meta["mov"], max_days=365)
    ]
    if len(pool) < 2:
      continue
    mov_d = _as_date(getattr(meta["mov"], "movement_date", None))
    chosen = _subset_sum_invoices(pool, amt, max_items=6, around=mov_d)
    if not chosen or len(chosen) < 2:
      continue
    mov_id = int(getattr(meta["mov"], "id") or 0)
    if mov_id:
      skip_mov.add(mov_id)
    for inv in chosen:
      iid = int(getattr(inv, "id"))
      claimed.add(iid)
      out[iid] = {
        "meta": meta,
        "bundle": True,
        "bundle_size": len(chosen),
        "supplier": getattr(inv, "supplier_name", None),
      }
  return out


def assign_already_paid_wires(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  skip_invoice_ids: Optional[set] = None,
  skip_movement_ids: Optional[set] = None,
) -> Dict[int, Dict[str, Any]]:
  """Collega un bonifico ancora aperto a fatture già segnate pagate.

  Stesso fornitore (o alias), stesso importo, data entro un anno.
  Se l'importo è la somma di più fatture dello stesso fornitore, le collega tutte.
  Non cambia lo stato pagata: aggiorna solo il movimento.
  """
  skip_inv = set(skip_invoice_ids or ())
  skip_mov = set(skip_movement_ids or ())
  pool = [inv for inv in invoices if int(getattr(inv, "id")) not in skip_inv]
  if not pool:
    return {}

  def _rank(inv_dto: Any, mov: Any, blob: str, sc: Dict[str, Any]) -> tuple:
    inv_d = _as_date(getattr(inv_dto, "invoice_date", None))
    mov_d = _as_date(getattr(mov, "movement_date", None))
    gap = abs((mov_d - inv_d).days) if inv_d and mov_d else 9999
    return (int(sc.get("score") or 0), -gap, -int(getattr(inv_dto, "id") or 0))

  candidates: List[Dict[str, Any]] = []
  mov_index = _index_uscita_by_amount(mov_meta)
  for inv_dto in pool:
    inv_id = int(getattr(inv_dto, "id"))
    for meta in _uscita_near_targets(mov_index, _invoice_amount_targets(inv_dto)):
      mov = meta["mov"]
      if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
        continue
      mid = int(getattr(mov, "id") or 0)
      if mid and mid in skip_mov:
        continue
      status = str(getattr(mov, "reconciliation_status", "") or "")
      if status not in ("", "unmatched"):
        continue
      if getattr(mov, "matched_invoice_id", None):
        continue
      blob = meta.get("blob") or ""
      if not _pair_can_score(
        inv_dto,
        blob,
        meta.get("beneficiary") or "",
        meta.get("blob_digits") or "",
      ):
        continue
      sc = score_movement_invoice(inv_dto, mov, blob)
      if sc.get("band") != "auto":
        continue
      if not _dates_compatible(inv_dto, mov, max_days=365):
        continue
      candidates.append(
        {
          "inv": inv_dto,
          "mov": mov,
          "meta": meta,
          "sc": sc,
          "rank": _rank(inv_dto, mov, blob, sc),
        }
      )

  candidates.sort(key=lambda row: row["rank"], reverse=True)
  out: Dict[int, Dict[str, Any]] = {}
  used_inv: set[int] = set()
  used_mov: set[int] = set()
  for cand in candidates:
    inv_id = int(getattr(cand["inv"], "id"))
    mov_id = int(cand["mov"].id)
    if inv_id in used_inv or mov_id in used_mov:
      continue
    used_inv.add(inv_id)
    used_mov.add(mov_id)
    out[inv_id] = {
      "meta": cand["meta"],
      "mov": cand["mov"],
      "reason": "collegato_gia_pagata",
      "sc": cand["sc"],
    }

  for iid, hit in allocate_saldo_fatture(
    pool,
    mov_meta,
    skip_invoice_ids=used_inv | skip_inv,
    skip_movement_ids=used_mov | skip_mov,
  ).items():
    out[iid] = {"meta": hit["meta"], "mov": hit["meta"]["mov"], "reason": "saldo_fatture"}
    used_inv.add(iid)
    used_mov.add(int(hit["meta"]["mov"].id))

  for iid, hit in allocate_supplier_bundles(
    pool,
    mov_meta,
    include_paid=True,
    skip_invoice_ids=used_inv | skip_inv,
    skip_movement_ids=used_mov | skip_mov,
  ).items():
    out[iid] = {
      "meta": hit["meta"],
      "mov": hit["meta"]["mov"],
      "reason": "bundle_fornitore",
      "bundle": True,
    }
  return out


_PAYMENT_NOTE_RE = re.compile(
  r"\n?\[pagamenti banca\].*?\[/pagamenti banca\]\s*",
  re.DOTALL,
)
_LINKED_INVOICES_NOTE_RE = re.compile(
  r"\n?\[fatture collegate\].*?\[/fatture collegate\]\s*",
  re.DOTALL,
)
_LINKED_INVOICES_BODY_RE = re.compile(
  r"\[fatture collegate\](.*?)\[/fatture collegate\]",
  re.DOTALL,
)


def _eur_it(amount: Decimal) -> str:
  return f"{_dec(amount):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _set_payment_note(row: Any, body: Optional[str]) -> None:
  """Sostituisce solo il blocco dei pagamenti banca, senza cancellare le altre note."""
  note = _PAYMENT_NOTE_RE.sub("\n", str(getattr(row, "note", None) or "")).strip()
  if body:
    block = f"[pagamenti banca]\n{body}\n[/pagamenti banca]"
    row.note = f"{note}\n{block}".strip() if note else block
  else:
    row.note = note or None


def _parse_linked_invoices_note(notes: Optional[str]) -> List[str]:
  """Numeri fattura salvati sul bonifico (saldo cumulativo / multi-fattura)."""
  match = _LINKED_INVOICES_BODY_RE.search(str(notes or ""))
  if not match:
    return []
  body = match.group(1) or ""
  numbers: List[str] = []
  seen: set[str] = set()
  for raw in re.split(r"[\n;,]+", body):
    line = str(raw or "").strip()
    if not line or line.startswith("#"):
      continue
    key = _normalize_doc_token(line)
    if not key or key in seen:
      continue
    seen.add(key)
    numbers.append(line)
  return numbers


def _set_linked_invoices_note(
  mov: Any,
  numbers: List[str],
  *,
  reason: str = "",
) -> None:
  """Scrive sul movimento l'elenco fatture pagate dallo stesso bonifico."""
  note = _LINKED_INVOICES_NOTE_RE.sub("\n", str(getattr(mov, "notes", None) or "")).strip()
  uniq: List[str] = []
  seen: set[str] = set()
  for raw in numbers:
    n = invoice_ref_digits(raw) or str(raw or "").strip()
    if not n:
      continue
    key = _normalize_doc_token(n)
    if not key or key in seen:
      continue
    seen.add(key)
    uniq.append(n)
  if not uniq:
    mov.notes = note or None
    return
  header = f"# {reason}\n" if reason else ""
  block = f"[fatture collegate]\n{header}{'; '.join(uniq)}\n[/fatture collegate]"
  mov.notes = f"{note}\n{block}".strip() if note else block


def _invoice_brief(
  inv: Invoice,
  *,
  supplier_name: str = "",
  account: Optional[BankAccount] = None,
) -> Dict[str, Any]:
  return {
    "id": inv.id,
    "invoice_number": inv.invoice_number or str(inv.id),
    "supplier_id": getattr(inv, "supplier_id", None),
    "supplier_name": supplier_name or "",
    "total": float(_dec(inv.total)),
    "payment_status": payment_status_label(inv),
    "company": getattr(inv, "company", None) or (getattr(account, "company", None) if account else None),
  }


def _pick_invoice_for_movement_amount(
  candidates: List[Invoice],
  mov: Any,
  account: Optional[BankAccount] = None,
) -> Optional[Invoice]:
  """Stesso numero su più fatture: tiene quella il cui totale è l'importo del movimento."""
  if not candidates:
    return None
  company = str(getattr(account, "company", None) or "").strip().lower()
  pool = list(candidates)
  if company:
    same = [
      inv
      for inv in pool
      if str(getattr(inv, "company", None) or "").strip().lower() == company
    ]
    if same:
      pool = same
  if len(pool) == 1:
    return pool[0]
  amt = abs(_dec(getattr(mov, "amount", 0)))
  exact = [inv for inv in pool if abs(abs(_dec(getattr(inv, "total", 0))) - amt) <= Decimal("0.05")]
  if exact:
    return exact[0]
  return min(pool, key=lambda inv: (abs(abs(_dec(getattr(inv, "total", 0))) - amt), -int(getattr(inv, "id") or 0)))


def _build_linked_invoices(
  mov: BankMovement,
  *,
  matched: Optional[Invoice] = None,
  supplier_name: Optional[str] = None,
  account: Optional[BankAccount] = None,
  invoices_by_norm: Optional[Dict[str, List[Invoice]]] = None,
  suppliers_by_id: Optional[Dict[int, str]] = None,
) -> List[Dict[str, Any]]:
  """Elenco fatture collegate: nota sul movimento, FK singola, refs in causale."""
  by_norm = invoices_by_norm or {}
  suppliers = suppliers_by_id or {}
  out: List[Dict[str, Any]] = []
  seen_ids: set[int] = set()
  seen_norm: set[str] = set()

  def _add_inv(inv: Invoice, sn: str = "") -> None:
    if inv.id in seen_ids:
      return
    seen_ids.add(inv.id)
    num = inv.invoice_number or str(inv.id)
    seen_norm.add(_normalize_doc_token(num))
    name = sn or suppliers.get(getattr(inv, "supplier_id", None) or 0, "") or ""
    out.append(_invoice_brief(inv, supplier_name=name, account=account))

  def _candidates_for(raw: str) -> List[Invoice]:
    n = invoice_ref_digits(raw) or str(raw or "").strip()
    key = _normalize_doc_token(n)
    raw_found = by_norm.get(key) or []
    found: List[Invoice] = list(raw_found) if isinstance(raw_found, (list, tuple)) else [raw_found]
    if found:
      return found
    for group in by_norm.values():
      rows = group if isinstance(group, (list, tuple)) else [group]
      for cand in rows:
        if _ref_matches_number(n, getattr(cand, "invoice_number", None)):
          if all(int(getattr(other, "id") or 0) != int(cand.id) for other in found):
            found.append(cand)
    return found

  def _add_number(raw: str, *, require_match: bool = True) -> None:
    n = invoice_ref_digits(raw) or str(raw or "").strip()
    if not n:
      return
    if _is_bankish_doc_token(n):
      return
    key = _normalize_doc_token(n)
    if not key or key in seen_norm:
      return
    inv = _pick_invoice_for_movement_amount(_candidates_for(n), mov, account)
    if inv is not None:
      _add_inv(inv)
      return
    # Solo fatture reali in Atlas: niente link a CRO/codici banca non trovati
    if require_match:
      return
    seen_norm.add(key)
    out.append(
      {
        "id": None,
        "invoice_number": n,
        "supplier_id": None,
        "supplier_name": "",
        "total": None,
        "payment_status": None,
        "company": getattr(account, "company", None) if account else None,
      }
    )

  if matched is not None:
    key = _normalize_doc_token(str(matched.invoice_number or ""))
    siblings = list(by_norm.get(key) or [])
    if matched not in siblings:
      siblings = [matched, *siblings]
    # Anche con un solo «matched» stale: tra i fratelli n. uguale scegli per importo (es. 2000).
    picked = _pick_invoice_for_movement_amount(siblings, mov, account) if siblings else None
    amt = abs(_dec(getattr(mov, "amount", 0)))
    matched_gap = abs(abs(_dec(getattr(matched, "total", 0))) - amt)
    picked_gap = abs(abs(_dec(getattr(picked, "total", 0))) - amt) if picked is not None else matched_gap
    if (
      picked is not None
      and int(getattr(picked, "id") or 0) != int(getattr(matched, "id") or 0)
      and picked_gap + Decimal("0.05") < matched_gap
    ):
      _add_inv(picked)
    else:
      _add_inv(matched, supplier_name or "")

  for num in _parse_linked_invoices_note(getattr(mov, "notes", None)):
    _add_number(num, require_match=True)

  # Causale: numeri fattura (anche senza prefisso FT) da collegare al beneficiario
  blob = _movement_search_blob(mov)
  if len(out) <= 1 and not _looks_like_tax_or_f24(blob):
    for ref in extract_invoice_digit_tokens(blob):
      _add_number(ref, require_match=True)

  return out


def _movement_pay_line(meta: Dict[str, Any]) -> str:
  mov = meta["mov"]
  mov_d = _as_date(getattr(mov, "movement_date", None))
  when = mov_d.strftime("%d/%m/%Y") if mov_d else "data n.d."
  return f"{when} € {_eur_it(abs(_dec(getattr(mov, 'amount', 0))))}"


def allocate_acconti(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  skip_invoice_ids: Optional[set] = None,
  skip_movement_ids: Optional[set] = None,
) -> Dict[int, Dict[str, Any]]:
  """Bonifico che cita la fattura principale e ne paga solo una parte.

  Più acconti sulla stessa fattura si sommano. La fattura diventa pagata
  solo quando la somma raggiunge il totale.
  """
  skip_inv = set(skip_invoice_ids or ())
  skip_mov = set(skip_movement_ids or ())
  grouped: Dict[int, Dict[str, Any]] = {}

  for meta in mov_meta:
    mov = meta["mov"]
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    mid = int(getattr(mov, "id") or 0)
    if mid and mid in skip_mov:
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    blob = meta.get("blob") or ""
    beneficiary = _movement_beneficiary(mov, blob)
    pool = invoices
    if beneficiary:
      aligned = [
        inv
        for inv in invoices
        if _party_names_align(getattr(inv, "supplier_name", None), beneficiary)
      ]
      if aligned:
        pool = aligned
    chosen: Optional[Any] = None
    refs = [ref for ref in extract_invoice_refs(blob) if len(_normalize_doc_token(ref)) >= 4]
    if refs:
      found: List[Any] = []
      seen_ids: set[int] = set()
      for ref in refs:
        inv = _invoice_for_ref(ref, pool)
        if inv is None:
          continue
        iid = int(getattr(inv, "id"))
        if iid in seen_ids:
          continue
        seen_ids.add(iid)
        found.append(inv)
      if len(found) == 1:
        chosen = found[0]
    if chosen is None:
      named = [
        inv
        for inv in pool
        if len(_normalize_doc_token(str(getattr(inv, "invoice_number", None) or ""))) >= 4
        and _invoice_number_in_text(getattr(inv, "invoice_number", None), blob)
      ]
      if len(named) == 1:
        chosen = named[0]
    if chosen is None:
      continue
    iid = int(getattr(chosen, "id"))
    if iid in skip_inv:
      continue
    linked = getattr(mov, "matched_invoice_id", None)
    if linked and int(linked) != iid:
      continue
    total = abs(_dec(getattr(chosen, "total", 0)))
    if total <= Decimal("0.009") or amt + Decimal("0.05") >= total:
      continue
    bucket = grouped.setdefault(iid, {"inv": chosen, "parts": []})
    bucket["parts"].append(meta)

  out: Dict[int, Dict[str, Any]] = {}
  for iid, bucket in grouped.items():
    parts = bucket["parts"]
    total = abs(_dec(getattr(bucket["inv"], "total", 0)))
    paid = sum((abs(_dec(getattr(meta["mov"], "amount", 0))) for meta in parts), Decimal("0.00"))
    if paid <= Decimal("0.009"):
      continue
    out[iid] = {
      "inv": bucket["inv"],
      "parts": parts,
      "paid": paid,
      "total": total,
      "residuo": max(Decimal("0.00"), total - paid),
      "settled": paid + Decimal("0.05") >= total,
    }
  return out


def _apply_acconto_state(row: Any, hit: Dict[str, Any]) -> bool:
  """Aggiorna importo, stato e nota. Ritorna True se la fattura è saldata."""
  total = abs(_dec(getattr(row, "total", 0)))
  paid = _dec(hit.get("paid"))
  settled = bool(hit.get("settled")) or paid + Decimal("0.05") >= total
  number = str(getattr(row, "invoice_number", None) or "").strip()
  lines = [_movement_pay_line(meta) for meta in hit.get("parts") or []]
  detail = "; ".join(lines)
  if settled:
    row.amount_paid = total
    row.is_paid = True
    body = f"Fattura {number} saldata. Pagamenti: {detail}."
  else:
    residuo = max(Decimal("0.00"), total - paid)
    row.amount_paid = min(paid, total)
    row.is_paid = False
    body = (
      f"Fattura {number} pagata in parte. Pagamenti: {detail}. "
      f"Residuo da saldare € {_eur_it(residuo)}."
    )
  _set_payment_note(row, body)
  for meta in hit.get("parts") or []:
    mov = meta["mov"]
    mov.reconciliation_status = "matched"
    mov.matched_invoice_id = int(getattr(row, "id"))
    mov.difference_amount = None if settled else (total - paid)
  return settled


def _invoice_row_out(
  inv: Any,
  *,
  match_movement: Optional[Dict[str, Any]] = None,
  reason: str = "",
  match_score: Optional[int] = None,
  match_band: Optional[str] = None,
  match_breakdown: Optional[Dict[str, Any]] = None,
  amount_matched_as: Optional[str] = None,
) -> Dict[str, Any]:
  total = _dec(getattr(inv, "total", 0))
  paid = _dec(getattr(inv, "amount_paid", 0))
  residuo = total - paid
  due = getattr(inv, "due_date", None)
  inv_date = getattr(inv, "invoice_date", None)
  status = getattr(inv, "payment_status", None) or payment_status_label(inv)
  # Spunta piena: movimento banca sulla riga, contanti/carta, oppure storico pre-giugno.
  movement_id = (match_movement or {}).get("id")
  aligned = bool(movement_id) or reason in {
    "file_contanti",
    "file_carta",
    "pagata_contanti",
  }
  if not aligned and reason == "file_pagamenti" and _uses_pagamenti_file_recon(inv):
    aligned = True
  # Ciclo di vita stile Sibill (una sola verità operativa)
  if status == "paid" or aligned:
    lifecycle = "pagata"
  elif status == "partial" or reason == "acconto":
    lifecycle = "parziale"
  else:
    lifecycle = "aperta"
  out = {
    "invoice_id": getattr(inv, "id", None),
    "supplier_name": getattr(inv, "supplier_name", "") or "",
    "invoice_number": getattr(inv, "invoice_number", None),
    "invoice_date": inv_date.date().isoformat() if hasattr(inv_date, "date") else (inv_date.isoformat() if inv_date else None),
    "due_date": due.date().isoformat() if hasattr(due, "date") else (due.isoformat() if due else None),
    "total": float(total),
    "amount_paid": float(paid),
    "residuo": float(residuo),
    "payment_status": status,
    "lifecycle": lifecycle,
    "payment_method": getattr(inv, "payment_method", None),
    "company": getattr(inv, "company", None),
    "match_reason": reason,
    "aligned": aligned,
    "paid_ok": aligned,
    "matched_movement": match_movement,
  }
  if match_score is not None:
    out["match_score"] = int(match_score)
  if match_band:
    out["match_band"] = match_band
  if match_breakdown:
    out["match_breakdown"] = match_breakdown
  if amount_matched_as:
    out["amount_matched_as"] = amount_matched_as
  return out


# Un abbinamento auto (score ≥80) ha sempre l'importo entro 2 €.
# Sotto quella soglia i punti importo sono 0 o 15 e lo score non arriva a 80.
_AUTO_AMOUNT_CENTS = 200


def _money_cents(value: Any) -> int:
  return int((abs(_dec(value)) * Decimal("100")).quantize(Decimal("1")))


def _invoice_amount_targets(inv: Any) -> List[Decimal]:
  total = abs(_dec(getattr(inv, "total", 0)))
  paid = abs(_dec(getattr(inv, "amount_paid", 0)))
  residuo = _invoice_residuo(inv)
  targets: List[Decimal] = []
  if residuo > Decimal("0.009"):
    targets.append(residuo)
  if total > Decimal("0.009"):
    targets.append(total)
  if paid > Decimal("0.009"):
    targets.append(paid)
  if not targets and total > Decimal("0.009"):
    targets.append(total)
  return targets


def _index_uscita_by_amount(mov_meta: List[Dict[str, Any]]) -> Dict[str, Any]:
  """Uscite indicizzate per centesimi e per fattura già collegata."""
  by_invoice: Dict[int, Dict[str, Any]] = {}
  buckets: Dict[int, List[Dict[str, Any]]] = {}
  for meta in mov_meta:
    mov = meta["mov"]
    linked = getattr(mov, "matched_invoice_id", None)
    if linked:
      by_invoice.setdefault(int(linked), meta)
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    buckets.setdefault(_money_cents(amt), []).append(meta)
  return {"by_invoice": by_invoice, "buckets": buckets}


def _uscita_near_targets(index: Dict[str, Any], targets: List[Any]) -> List[Dict[str, Any]]:
  """Movimenti il cui importo è entro 2 € da residuo, totale o pagato."""
  seen: set[int] = set()
  out: List[Dict[str, Any]] = []
  buckets = index["buckets"]
  for target in targets:
    if _dec(target) <= Decimal("0.009"):
      continue
    center = _money_cents(target)
    for delta in range(-_AUTO_AMOUNT_CENTS, _AUTO_AMOUNT_CENTS + 1):
      for meta in buckets.get(center + delta, ()):
        mid = int(getattr(meta["mov"], "id") or 0) or id(meta)
        if mid in seen:
          continue
        seen.add(mid)
        out.append(meta)
  return out


def _index_open_invoices_by_amount(invoices: List[Any]) -> List[tuple]:
  """Fatture ancora aperte, ordinate per centesimi di residuo/totale/pagato."""
  items: List[tuple] = []
  for inv in invoices:
    if (getattr(inv, "payment_status", None) or "") == "paid":
      continue
    if _invoice_residuo(inv) <= Decimal("0.009"):
      continue
    seen_cents: set[int] = set()
    inv_id = int(getattr(inv, "id"))
    for target in _invoice_amount_targets(inv):
      cents = _money_cents(target)
      if cents in seen_cents:
        continue
      seen_cents.add(cents)
      items.append((cents, inv_id, inv))
  items.sort(key=lambda row: row[0])
  return items


def _open_invoices_near_amount(indexed: List[tuple], amount: Decimal) -> List[Any]:
  """Fatture che possono arrivare almeno a «probable» con questo importo.

  Include l'importo esatto (±2 €) e l'acconto (dal 40% del totale in su).
  Senza punti importo lo score massimo è 60, sotto la soglia 70.
  """
  amt = abs(_dec(amount))
  if amt <= Decimal("1.00") or not indexed:
    return []
  cents_list = [row[0] for row in indexed]
  cents = _money_cents(amt)
  ranges = (
    (cents - _AUTO_AMOUNT_CENTS, cents + _AUTO_AMOUNT_CENTS),
    (cents + 1, _money_cents(amt / Decimal("0.4"))),
  )
  seen: set[int] = set()
  out: List[Any] = []
  for lo, hi in ranges:
    if hi < lo:
      continue
    start = bisect.bisect_left(cents_list, lo)
    end = bisect.bisect_right(cents_list, hi)
    for pos in range(start, end):
      inv_id = indexed[pos][1]
      if inv_id in seen:
        continue
      seen.add(inv_id)
      out.append(indexed[pos][2])
  return out


_RECON_INVOICE_LOOKBACK_DAYS = 800  # ~26 mesi: abbastanza per bonifici ritardati
_RECON_MOVEMENT_LIMIT = 1200
# Enable Banking ha storico da ~giugno 2026: prima di questa data vale solo il file Pagamenti.
BANK_AUTO_RECON_FROM = date(2026, 6, 1)


def _is_pg_company(company: Optional[str] = None, inv: Any = None) -> bool:
  """PG S.r.l. non ha il file Pagamenti: la riconciliazione è solo estratto conto."""
  if str(company or "").strip().lower() == "pg":
    return True
  return str(getattr(inv, "company", None) or "").strip().lower() == "pg"


def _uses_pagamenti_file_recon(inv: Any) -> bool:
  """True se la fattura è anteriore a BANK_AUTO_RECON_FROM: niente match banca auto.

  PG resta sempre sul bonifico dell'estratto, anche prima di giugno.
  """
  if _is_pg_company(inv=inv):
    return False
  d = _as_date(getattr(inv, "invoice_date", None))
  return d is not None and d < BANK_AUTO_RECON_FROM


def _load_pg_received_invoices(db: Session) -> List[Dict[str, Any]]:
  """Fatture ricevute PG: numero, fornitore e importo (per collegare l'estratto)."""
  from ..constants.sdi_companies import (
    company_pivas,
    is_our_issued_to_external,
    normalize_vat,
    pick_company,
  )
  from ..models.electronic_invoice import ElectronicInvoice, IncomingInvoice
  from ..models.sdi_invoice import SdiInvoice

  pg_vats = {normalize_vat(v) for v in company_pivas("pg")}
  pg_vats.discard("")
  since = date.today() - timedelta(days=_RECON_INVOICE_LOOKBACK_DAYS)
  rows = (
    db.query(SdiInvoice, ElectronicInvoice, IncomingInvoice)
    .outerjoin(ElectronicInvoice, ElectronicInvoice.id == SdiInvoice.electronic_invoice_id)
    .outerjoin(
      IncomingInvoice,
      IncomingInvoice.electronic_invoice_id == SdiInvoice.electronic_invoice_id,
    )
    .filter(
      or_(
        SdiInvoice.invoice_date >= since,
        and_(SdiInvoice.invoice_date.is_(None), SdiInvoice.created_at >= datetime.combine(since, datetime.min.time()).replace(tzinfo=timezone.utc)),
      )
    )
    .order_by(SdiInvoice.invoice_date.desc().nullslast(), SdiInvoice.id.desc())
    .limit(4000)
    .all()
  )
  out: List[Dict[str, Any]] = []
  seen: set = set()
  for sdi, electronic, incoming in rows:
    if is_our_issued_to_external(
      seller_vat=getattr(sdi, "supplier_vat", None),
      receiver_vat=getattr(sdi, "receiver_vat", None),
    ):
      continue
    receiver = normalize_vat(getattr(sdi, "receiver_vat", None))
    company = "pg" if receiver and receiver in pg_vats else pick_company(
      receiver_vat=getattr(sdi, "receiver_vat", None),
      ade_profile_id=getattr(sdi, "ade_profile_id", None),
      seller_vat=getattr(sdi, "supplier_vat", None),
    )
    if company != "pg":
      continue
    number = str(getattr(sdi, "invoice_number", None) or "").strip()
    if not number:
      continue
    key = (number, normalize_vat(getattr(sdi, "supplier_vat", None)), str(getattr(sdi, "invoice_date", None) or ""))
    if key in seen:
      continue
    seen.add(key)
    total = None
    if electronic is not None and getattr(electronic, "total_amount", None) is not None:
      total = abs(_dec(electronic.total_amount))
    elif incoming is not None and getattr(incoming, "total_amount", None) is not None:
      total = abs(_dec(incoming.total_amount))
    out.append(
      {
        "sdi_id": int(sdi.id),
        "invoice_number": number,
        "supplier_name": str(getattr(sdi, "supplier_name", None) or "").strip(),
        "supplier_vat": str(getattr(sdi, "supplier_vat", None) or "").strip(),
        "invoice_date": getattr(sdi, "invoice_date", None),
        "total": total,
        "atlas_invoice_id": int(incoming.atlas_invoice_id)
        if incoming is not None and getattr(incoming, "atlas_invoice_id", None)
        else None,
      }
    )
  return out


def _best_pg_received_match(
  mov: Any,
  blob: str,
  received: List[Dict[str, Any]],
  used_sdi_ids: set,
) -> Optional[Dict[str, Any]]:
  """Collega un'uscita dell'estratto a una fattura ricevuta PG.

  Serve l'importo insieme al beneficiario, oppure il numero già scritto in causale.
  """
  amt = abs(_dec(getattr(mov, "amount", 0)))
  if amt < Decimal("0.01"):
    return None
  beneficiary = _movement_beneficiary(mov, blob)
  numbered: List[tuple] = []
  named: List[Dict[str, Any]] = []
  for row in received:
    sdi_id = int(row.get("sdi_id") or 0)
    if sdi_id and sdi_id in used_sdi_ids:
      continue
    number = str(row.get("invoice_number") or "").strip()
    total = row.get("total")
    amount_hit = total is not None and abs(_dec(total) - amt) <= Decimal("0.05")
    number_hit = bool(number) and _invoice_number_in_text(number, blob)
    name_hit = bool(beneficiary) and _party_names_align(row.get("supplier_name"), beneficiary)
    if number_hit and (amount_hit or name_hit or total is None):
      numbered.append((0 if amount_hit else 1, 0 if name_hit else 1, row))
    elif name_hit and amount_hit:
      named.append(row)
  if numbered:
    numbered.sort(key=lambda item: (item[0], item[1]))
    return numbered[0][2]
  if len(named) == 1:
    return named[0]
  if named:
    named.sort(key=lambda row: abs(_dec(row.get("total") or 0) - amt))
    return named[0]
  return None


def _pg_received_suggestion(row: Dict[str, Any], mov: Any, blob: str) -> Dict[str, Any]:
  amt = abs(_dec(getattr(mov, "amount", 0)))
  total = row.get("total")
  diff = abs(_dec(total) - amt) if total is not None else None
  number = str(row.get("invoice_number") or "").strip()
  number_hit = bool(number) and _invoice_number_in_text(number, blob)
  return {
    "invoice_id": row.get("atlas_invoice_id"),
    "sdi_invoice_id": row.get("sdi_id"),
    "supplier_name": row.get("supplier_name") or "",
    "invoice_number": number,
    "due_date": row.get("invoice_date").isoformat() if getattr(row.get("invoice_date"), "isoformat", None) else None,
    "residuo": float(total) if total is not None else None,
    "difference": float(diff) if diff is not None else None,
    "match_quality": "number" if number_hit else "exact",
    "match_score": 90 if number_hit else 80,
    "match_band": "probable",
    "match_breakdown": {"amount": 40 if diff is not None and diff <= Decimal("0.05") else 0, "party": 30, "number": 20 if number_hit else 0, "date": 0},
    "partial": False,
    "source": "fatture_ricevute",
  }


def apply_pagamenti_file_window_payments(
  db: Session,
  company: Optional[str] = None,
) -> int:
  """Chiude le fatture se PAGATO (DARE) > 0 nel file Pagamenti (tutti i workbook)."""
  from . import supplier_payments_service

  company_id = (company or "").strip() or None
  if _is_pg_company(company_id):
    return 0
  listed, _ = _load_recon_invoices(db, company_id)
  unpaid = [
    inv
    for inv in listed
    if (getattr(inv, "payment_status", None) or "unpaid") != "paid"
  ]
  if not unpaid:
    return 0
  try:
    paid_file_rows = supplier_payments_service.list_paid_document_rows(
      db, company=company_id, all_workbooks=True
    )
  except Exception:
    logger.warning("File Pagamenti non leggibile per riconciliazione scheda", exc_info=True)
    return 0
  by_number = _cash_rows_by_number(paid_file_rows)
  ids = [int(getattr(inv, "id")) for inv in unpaid if getattr(inv, "id", None) is not None]
  if not ids:
    return 0
  orm_by_id = {
    int(row.id): row for row in db.query(Invoice).filter(Invoice.id.in_(ids)).all()
  }
  marked = 0
  for inv in unpaid:
    # Note di credito / documenti a zero: non restano «da pagare»
    if abs(_dec(getattr(inv, "total", 0))) <= Decimal("0.009"):
      row = orm_by_id.get(int(getattr(inv, "id")))
      if row and not row.is_paid:
        row.amount_paid = _dec(row.total)
        row.is_paid = True
        marked += 1
      continue
    num = str(getattr(inv, "invoice_number", None) or "").strip()
    if not num:
      continue
    subset = by_number.get(supplier_payments_service._normalize_doc(num)) or []
    if not subset:
      continue
    hit = supplier_payments_service.find_paid_row_for_invoice(
      subset,
      invoice_number=num,
      supplier_name=str(getattr(inv, "supplier_name", None) or "").strip(),
      supplier_vat=str(
        getattr(inv, "supplier_vat", None) or getattr(inv, "vat_number", None) or ""
      ).strip(),
      invoice_total=float(_dec(getattr(inv, "total", 0)) or 0),
      invoice_amount_paid=float(_dec(getattr(inv, "amount_paid", 0)) or 0),
    )
    if not hit:
      continue
    row = orm_by_id.get(int(getattr(inv, "id")))
    if not row:
      continue
    row.amount_paid = _dec(row.total)
    row.is_paid = True
    marked += 1
  if marked:
    db.commit()
  return marked


def _load_recon_invoices(db: Session, company_id: Optional[str]) -> tuple:
  """Una sola lettura fatture (periodo recente) per la società in esame."""
  since = date.today() - timedelta(days=_RECON_INVOICE_LOOKBACK_DAYS)
  all_invoices = list_invoices(db, include_ignored=False, light=True, since_date=since)
  if not company_id:
    scoped = all_invoices[:4000]
    return scoped, scoped
  raw = company_id.strip().lower()
  if raw in {"non_classificata", "non-classificata"}:
    wanted = "non_classificata"
  else:
    from ..constants.sdi_companies import normalize_company_section

    wanted = normalize_company_section(raw)
    if wanted == "non_classificata":
      scoped = all_invoices[:4000]
      return scoped, scoped
  scoped = [
    inv for inv in all_invoices if (getattr(inv, "company", None) or "") == wanted
  ][:4000]
  # Match solo sulla società: evita O(n×m) su tutte le fatture Atlas
  return scoped, scoped


def _cash_rows_by_number(cash_file_rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
  grouped: Dict[str, List[Dict[str, Any]]] = {}
  for row in cash_file_rows:
    key = str(row.get("invoice_number_norm") or "")
    if not key:
      continue
    grouped.setdefault(key, []).append(row)
  return grouped


def _load_recon_movements(
  db: Session,
  account_ids: set,
  *,
  limit: int = _RECON_MOVEMENT_LIMIT,
) -> List[Dict[str, Any]]:
  """Carica uscite recenti: prima da riconciliare, poi matched (per verifica)."""
  mov_q = db.query(BankMovement).filter(BankMovement.movement_type == "uscita")
  if account_ids:
    mov_q = mov_q.filter(BankMovement.bank_account_id.in_(account_ids))

  unmatched = (
    mov_q.filter(BankMovement.reconciliation_status == "unmatched")
    .order_by(BankMovement.movement_date.desc(), BankMovement.id.desc())
    .limit(limit)
    .all()
  )
  need = max(0, limit - len(unmatched))
  matched: List[BankMovement] = []
  if need:
    seen = {int(m.id) for m in unmatched}
    extra = (
      mov_q.filter(BankMovement.reconciliation_status != "unmatched")
      .order_by(BankMovement.movement_date.desc(), BankMovement.id.desc())
      .limit(need + 50)
      .all()
    )
    for m in extra:
      if int(m.id) in seen:
        continue
      matched.append(m)
      if len(matched) >= need:
        break

  movements = unmatched + matched
  acc_ids = {int(m.bank_account_id) for m in movements if m.bank_account_id}
  accounts = {
    int(a.id): a
    for a in db.query(BankAccount).filter(BankAccount.id.in_(list(acc_ids))).all()
  } if acc_ids else {}

  mov_meta: List[Dict[str, Any]] = []
  for movement in movements:
    blob = _movement_search_blob(movement)
    acc = accounts.get(int(movement.bank_account_id or 0))
    mov_meta.append(
      {
        "mov": movement,
        "acc": acc,
        "blob": blob,
        "beneficiary": _movement_beneficiary(movement, blob),
        "blob_digits": re.sub(r"\D", "", blob),
        "out": _movement_out(movement, acc),
      }
    )
  return mov_meta


def _load_recon_movements_by_tiers(
  db: Session,
  tiers: Sequence[set],
) -> Tuple[List[Dict[str, Any]], Dict[int, int]]:
  """Carica le uscite partendo dal conto principale. tier 2 = principale, 1 = società, 0 = altri."""
  seen: set[int] = set()
  out: List[Dict[str, Any]] = []
  tier_of: Dict[int, int] = {}
  for level, ids in enumerate(reversed(list(tiers))):
    if not ids:
      continue
    for aid in ids:
      tier_of[int(aid)] = level
    for meta in _load_recon_movements(db, ids):
      mid = int(meta["mov"].id)
      if mid in seen:
        continue
      seen.add(mid)
      out.append(meta)
  return out, tier_of


def _load_wires_on_dates(
  db: Session,
  account_ids: set,
  days: set,
) -> Dict[date, List[Dict[str, Any]]]:
  """Uscite dell'estratto nei giorni scritti in DATA PAGAMENTO."""
  if not days:
    return {}
  q = (
    db.query(BankMovement, BankAccount)
    .join(BankAccount, BankMovement.bank_account_id == BankAccount.id)
    .filter(
      BankMovement.movement_type == "uscita",
      BankMovement.movement_date.in_(list(days)),
    )
  )
  if account_ids:
    q = q.filter(BankMovement.bank_account_id.in_(list(account_ids)))
  grouped: Dict[date, List[Dict[str, Any]]] = {}
  for mov, acc in q.all():
    day = _as_date(mov.movement_date)
    if day is None:
      continue
    grouped.setdefault(day, []).append(
      {
        "mov": mov,
        "blob": _movement_search_blob(mov),
        "out": _movement_out(mov, acc),
      }
    )
  return grouped


def _pick_wire_on_payment_date(
  candidates: List[Dict[str, Any]],
  *,
  invoice_number: Optional[str],
  supplier_name: Optional[str],
  amount: Any,
) -> Optional[Dict[str, Any]]:
  """Bonifico del giorno indicato nel file: prima il numero fattura, poi il fornitore."""
  target = abs(_dec(amount))
  numbered: List[Dict[str, Any]] = []
  named: List[Dict[str, Any]] = []
  for meta in candidates:
    amt = abs(_dec(getattr(meta["mov"], "amount", 0)))
    if amt < Decimal("1"):
      continue
    blob = meta.get("blob") or ""
    if _invoice_number_in_text(invoice_number, blob):
      numbered.append(meta)
    elif _supplier_in_blob(supplier_name, blob):
      named.append(meta)
  pool = numbered or named
  if not pool:
    return None

  def _rank(meta: Dict[str, Any]) -> tuple:
    amt = abs(_dec(getattr(meta["mov"], "amount", 0)))
    cites = 0 if _invoice_number_in_text(invoice_number, meta.get("blob") or "") else 1
    return (cites, abs(amt - target), int(getattr(meta["mov"], "id") or 0))

  return min(pool, key=_rank)


_CARD_PAY_RE = re.compile(
  r"\b(?:PAGAMENTO\s+CON\s+CARTA|PAGATO\s+CON\s+CARTA|CARTA\s+DI\s+CREDITO|"
  r"CARTE\s+DI\s+CREDITO|PAGOBANCOMAT|BANCOMAT|ADDEBITO\s+CARTA|"
  r"OPERAZIONE\s+POS|PAGAMENTO\s+POS)\b",
  re.IGNORECASE,
)


def _movement_is_card_payment(blob: str) -> bool:
  return bool(_CARD_PAY_RE.search(blob or "")) or _movement_is_pos(blob)


def _statement_amount_hit(inv: Any, amount: Decimal) -> bool:
  """Per l'estratto conta il totale o il residuo, non un acconto già registrato."""
  total = abs(_dec(getattr(inv, "total", 0)))
  residuo = _invoice_residuo(inv)
  targets = [value for value in (residuo, total) if value > Decimal("0.009")]
  return any(abs(target - amount) <= Decimal("0.05") for target in targets)


def _cited_invoice_conflicts(inv: Any, blob: str) -> bool:
  refs = extract_invoice_refs(blob)
  if not refs:
    return False
  num = str(getattr(inv, "invoice_number", None) or "")
  return not any(_ref_matches_number(ref, num) for ref in refs)


def _pos_dates_close(inv: Any, mov: Any, blob: str) -> bool:
  inv_d = _as_date(getattr(inv, "invoice_date", None))
  if not inv_d:
    return False
  pos_d = _pos_operation_date(blob) or _as_date(getattr(mov, "movement_date", None))
  if not pos_d:
    return False
  delta = (pos_d - inv_d).days
  return -1 <= delta <= 10


def _sdd_dates_close(inv: Any, mov: Any) -> bool:
  if not _dates_compatible(inv, mov, max_days=120):
    return False
  return True


def match_statement_payments(
  invoices: List[Any],
  mov_meta: List[Dict[str, Any]],
  *,
  include_paid: bool = False,
) -> Dict[int, Dict[str, Any]]:
  """Estratto delle altre società: bonifico col nome, POS o SDD.

  Il POS o l'SDD senza nome chiude solo se l'importo appartiene a una sola
  fattura nella finestra di date. Un bonifico senza nome non si chiude per
  il solo importo.
  """
  pool: List[Any] = []
  for inv in invoices:
    if _uses_pagamenti_file_recon(inv):
      continue
    status = str(getattr(inv, "payment_status", None) or "unpaid")
    if status == "paid" and not include_paid:
      continue
    if abs(_dec(getattr(inv, "total", 0))) <= Decimal("0.009"):
      continue
    if str(getattr(inv, "payment_method", None) or "").strip().lower() == "contanti":
      continue
    pool.append(inv)

  eligible_mov: List[Dict[str, Any]] = []
  for meta in mov_meta:
    mov = meta["mov"]
    if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
      continue
    if _is_bank_fee_movement(mov):
      continue
    blob = meta.get("blob") or ""
    if _movement_is_non_supplier(blob):
      continue
    status = str(getattr(mov, "reconciliation_status", "") or "")
    if status not in ("", "unmatched"):
      continue
    if getattr(mov, "matched_invoice_id", None):
      continue
    amt = abs(_dec(getattr(mov, "amount", 0)))
    if amt <= Decimal("1.00"):
      continue
    eligible_mov.append(meta)

  by_cents: Dict[int, List[Any]] = {}
  for inv in pool:
    seen_cents: set[int] = set()
    for target in (_invoice_residuo(inv), abs(_dec(getattr(inv, "total", 0)))):
      if target <= Decimal("0.009"):
        continue
      cents = _money_cents(target)
      if cents in seen_cents:
        continue
      seen_cents.add(cents)
      by_cents.setdefault(cents, []).append(inv)

  def _invoices_for_amount(amount: Decimal) -> List[Any]:
    cents = _money_cents(amount)
    found: List[Any] = []
    seen_ids: set[int] = set()
    for delta in range(-5, 6):
      for inv in by_cents.get(cents + delta, ()):
        inv_id = int(getattr(inv, "id"))
        if inv_id in seen_ids:
          continue
        if not _statement_amount_hit(inv, amount):
          continue
        seen_ids.add(inv_id)
        found.append(inv)
    return found

  def _unique_amount(mov_meta_row: Dict[str, Any], amount: Decimal, window) -> bool:
    owners = []
    for inv in _invoices_for_amount(amount):
      if not window(inv, mov_meta_row["mov"], mov_meta_row.get("blob") or ""):
        continue
      owners.append(int(getattr(inv, "id")))
    return len(set(owners)) == 1

  pairs: List[tuple] = []
  for meta in eligible_mov:
    mov = meta["mov"]
    blob = meta.get("blob") or ""
    amt = abs(_dec(getattr(mov, "amount", 0)))
    beneficiary = meta.get("beneficiary") or _movement_beneficiary(mov, blob)
    pos = _movement_is_card_payment(blob)
    sdd = _movement_is_sdd(blob)
    for inv in _invoices_for_amount(amt):
      inv_id = int(getattr(inv, "id"))
      if _cited_invoice_conflicts(inv, blob):
        continue
      named = _supplier_on_movement(inv, beneficiary, blob)
      number_cited = bool(extract_invoice_refs(blob)) and not _cited_invoice_conflicts(inv, blob)
      if named and _dates_compatible(inv, mov, max_days=365):
        kind = 0
        reason = "file_carta" if pos else "matched"
      elif (
        pos
        and not _pos_merchant_conflicts(inv, blob)
        and _pos_dates_close(inv, mov, blob)
        and _unique_amount(meta, amt, _pos_dates_close)
      ):
        kind = 1
        reason = "file_carta"
      elif sdd and (named or number_cited) and _sdd_dates_close(inv, mov):
        kind = 2
        reason = "importo_in_movimento"
      else:
        continue
      mov_d = _pos_operation_date(blob) or _as_date(getattr(mov, "movement_date", None))
      inv_d = _as_date(getattr(inv, "invoice_date", None))
      gap = abs((mov_d - inv_d).days) if mov_d and inv_d else 9999
      pairs.append((kind, gap, inv_id, meta, reason))

  pairs.sort(key=lambda item: (item[0], item[1], item[2]))
  used_inv: set[int] = set()
  used_mov: set[int] = set()
  hits: Dict[int, Dict[str, Any]] = {}
  for _kind, _gap, inv_id, meta, reason in pairs:
    mov_id = int(getattr(meta["mov"], "id") or 0)
    if inv_id in used_inv or (mov_id and mov_id in used_mov):
      continue
    used_inv.add(inv_id)
    if mov_id:
      used_mov.add(mov_id)
    hits[inv_id] = {"meta": meta, "reason": reason}
  return hits


def apply_company_statement_payments(db: Session, company: Optional[str] = None) -> int:
  """Chiude o collega le fatture delle altre società con l'estratto conto."""
  company_id = (company or "").strip() or None
  if not company_id or _is_pg_company(company_id):
    return 0
  listed, _ = _load_recon_invoices(db, company_id)
  if not listed:
    return 0
  primary_ids, secondary_ids, other_ids = recon_account_tiers(db, company_id)
  mov_meta, _tier = _load_recon_movements_by_tiers(db, (primary_ids, secondary_ids, other_ids))
  linked_ids = {
    int(meta["mov"].matched_invoice_id)
    for meta in mov_meta
    if getattr(meta["mov"], "matched_invoice_id", None)
  }
  pool = []
  for inv in listed:
    inv_id = int(getattr(inv, "id"))
    status = str(getattr(inv, "payment_status", None) or "unpaid")
    if status == "paid" and inv_id in linked_ids:
      continue
    pool.append(inv)
  hits = match_statement_payments(pool, mov_meta, include_paid=True)
  if not hits:
    return 0
  rows = {
    int(row.id): row
    for row in db.query(Invoice).filter(Invoice.id.in_(list(hits.keys()))).all()
  }
  marked = 0
  for inv_id, hit in hits.items():
    row = rows.get(inv_id)
    mov = hit["meta"]["mov"]
    if row is None:
      continue
    newly_paid = not bool(row.is_paid)
    if newly_paid:
      row.amount_paid = _dec(row.total)
      row.is_paid = True
      marked += 1
    if getattr(mov, "id", None) and (
      mov.matched_invoice_id is None or int(mov.matched_invoice_id) == inv_id
    ):
      mov.matched_invoice_id = inv_id
      mov.reconciliation_status = "matched"
      mov.difference_amount = None
  db.commit()
  return marked


def match_pg_statement_payments(
  unpaid: List[Any],
  mov_meta: List[Dict[str, Any]],
) -> Dict[int, Dict[str, Any]]:
  """PG: chiude senza il numero in causale.

  Bonifico se importo, data e beneficiario coincidono.
  Carta, o bonifico senza nome, solo se quell'importo è di una sola fattura aperta.
  """
  open_rows = [
    inv
    for inv in unpaid
    if (getattr(inv, "payment_status", None) or "unpaid") != "paid"
    and abs(_dec(getattr(inv, "total", 0))) > Decimal("0.009")
  ]
  amount_owners: Dict[int, List[Any]] = {}
  for inv in open_rows:
    for target in _invoice_amount_targets(inv):
      cents = int((abs(target) * 100).to_integral_value())
      amount_owners.setdefault(cents, [])
      if all(int(getattr(other, "id") or 0) != int(getattr(inv, "id") or 0) for other in amount_owners[cents]):
        amount_owners[cents].append(inv)

  pairs: List[tuple] = []
  for inv in open_rows:
    inv_id = int(getattr(inv, "id"))
    inv_date = _as_date(getattr(inv, "invoice_date", None))
    for meta in mov_meta:
      mov = meta["mov"]
      if str(getattr(mov, "movement_type", "") or "").lower() != "uscita":
        continue
      if _is_bank_fee_movement(mov):
        continue
      linked = getattr(mov, "matched_invoice_id", None)
      if linked and int(linked) != inv_id:
        continue
      amt = abs(_dec(getattr(mov, "amount", 0)))
      if amt <= Decimal("1.00"):
        continue
      if not any(abs(abs(target) - amt) <= Decimal("0.05") for target in _invoice_amount_targets(inv)):
        continue
      blob = meta.get("blob") or ""
      if not _dates_compatible(inv, mov, max_days=365):
        continue
      beneficiary = meta.get("beneficiary") or _movement_beneficiary(mov, blob)
      name_ok = bool(beneficiary) and _party_names_align(getattr(inv, "supplier_name", None), beneficiary)
      card_ok = _movement_is_card_payment(blob)
      cents = int((amt * 100).to_integral_value())
      unique_amount = len(amount_owners.get(cents) or []) == 1
      # Senza il nome serve un importo che appartiene a una sola fattura aperta.
      if not name_ok and not unique_amount:
        continue
      mov_date = _as_date(getattr(mov, "movement_date", None))
      gap = abs((mov_date - inv_date).days) if mov_date and inv_date else 9999
      if not name_ok and gap > 120:
        continue
      kind = 0 if name_ok else (1 if card_ok else 2)
      pairs.append((kind, gap, inv_id, meta, "file_carta" if card_ok and not name_ok else "bonifico_data"))

  pairs.sort(key=lambda item: (item[0], item[1], item[2]))
  used_inv: set[int] = set()
  used_mov: set[int] = set()
  hits: Dict[int, Dict[str, Any]] = {}
  for _kind, _gap, inv_id, meta, reason in pairs:
    mov_id = int(getattr(meta["mov"], "id") or 0)
    if inv_id in used_inv or (mov_id and mov_id in used_mov):
      continue
    used_inv.add(inv_id)
    if mov_id:
      used_mov.add(mov_id)
    hits[inv_id] = {"meta": meta, "reason": reason}
  return hits


def apply_pg_statement_payments(db: Session, company: Optional[str] = None) -> int:
  """Segna pagate le fatture PG se l'estratto ha il bonifico o la carta, anche senza n. fattura."""
  company_id = (company or "").strip() or None
  if not _is_pg_company(company_id):
    return 0
  listed, _ = _load_recon_invoices(db, company_id)
  unpaid = [
    inv
    for inv in listed
    if (getattr(inv, "payment_status", None) or "unpaid") != "paid"
  ]
  if not unpaid:
    return 0
  primary_ids, secondary_ids, other_ids = recon_account_tiers(db, company_id)
  mov_meta, _tier = _load_recon_movements_by_tiers(db, (primary_ids, secondary_ids, other_ids))
  hits = match_pg_statement_payments(unpaid, mov_meta)
  if not hits:
    return 0
  rows = {
    int(row.id): row
    for row in db.query(Invoice).filter(Invoice.id.in_(list(hits.keys()))).all()
  }
  marked = 0
  for inv_id, hit in hits.items():
    row = rows.get(inv_id)
    mov = hit["meta"]["mov"]
    if row is None:
      continue
    row.amount_paid = _dec(row.total)
    row.is_paid = True
    if getattr(mov, "id", None) and (
      mov.matched_invoice_id is None or int(mov.matched_invoice_id) == inv_id
    ):
      mov.matched_invoice_id = inv_id
      mov.reconciliation_status = "matched"
      mov.difference_amount = None
    marked += 1
  if marked:
    db.commit()
  return marked


def reconciliation_snapshot(
  db: Session,
  limit: int = 40,
  company: Optional[str] = None,
) -> Dict[str, Any]:
  """Elenco pagate/da pagare: chiude dal file Pagamenti ogni fattura con PAGATO > 0.

  DATA PAGAMENTO è la data del bonifico. Contanti solo se la cella lo scrive.
  Il confronto completo sui bonifici (da agosto) resta su POST /riconciliazione/auto.
  """
  company_id = (company or "").strip() or None
  try:
    mark_bank_fee_movements(db, company=company_id)
  except Exception:
    logger.warning("Auto-riconciliazione spese bonifico fallita in snapshot", exc_info=True)
  marked_from_file = 0
  try:
    apply_company_statement_payments(db, company_id)
  except Exception:
    logger.warning("Chiusura da estratto conto fallita in snapshot", exc_info=True)
  try:
    marked_from_file = apply_pagamenti_file_window_payments(db, company_id)
  except Exception:
    logger.warning("Chiusura da file Pagamenti in snapshot fallita", exc_info=True)
  try:
    apply_company_statement_payments(db, company_id)
  except Exception:
    logger.warning("Collegamento estratto dopo il file Pagamenti fallito in snapshot", exc_info=True)
  try:
    apply_pg_statement_payments(db, company_id)
  except Exception:
    logger.warning("Chiusura PG da estratto conto fallita in snapshot", exc_info=True)

  invoices, _match_invoices = _load_recon_invoices(db, company_id)
  account_items = accounts_for_company(db, company_id) if company_id else list_accounts(db)
  account_ids = {int(a["id"]) for a in account_items if a.get("id") is not None}

  inv_ids = [int(inv.id) for inv in invoices if getattr(inv, "id", None) is not None]
  linked_by_invoice: Dict[int, Dict[str, Any]] = {}
  if inv_ids:
    linked_rows = (
      db.query(BankMovement, BankAccount)
      .join(BankAccount, BankMovement.bank_account_id == BankAccount.id)
      .filter(BankMovement.matched_invoice_id.in_(inv_ids))
      .all()
    )
    for mov, acc in linked_rows:
      linked_by_invoice[int(mov.matched_invoice_id)] = {
        "mov": mov,
        "blob": _movement_search_blob(mov),
        "out": _movement_out(mov, acc),
      }

  from . import supplier_payments_service

  if _is_pg_company(company_id):
    paid_file_rows = []
  else:
    try:
      paid_file_rows = supplier_payments_service.list_paid_document_rows(
        db, company=company_id, all_workbooks=True
      )
    except Exception:
      logger.warning("File Pagamenti non leggibile in verifica scheda", exc_info=True)
      paid_file_rows = []
  file_by_number = _cash_rows_by_number(paid_file_rows)

  def _file_hit(inv: Any) -> Optional[Dict[str, Any]]:
    num = str(getattr(inv, "invoice_number", None) or "").strip()
    if not num:
      return None
    subset = file_by_number.get(supplier_payments_service._normalize_doc(num)) or []
    if not subset:
      return None
    return supplier_payments_service.find_paid_row_for_invoice(
      subset,
      invoice_number=num,
      supplier_name=str(getattr(inv, "supplier_name", None) or "").strip(),
      supplier_vat=str(
        getattr(inv, "supplier_vat", None) or getattr(inv, "vat_number", None) or ""
      ).strip(),
      invoice_total=float(_dec(getattr(inv, "total", 0)) or 0),
      invoice_amount_paid=float(_dec(getattr(inv, "amount_paid", 0)) or 0),
    )

  file_hit_by_id: Dict[int, Optional[Dict[str, Any]]] = {}
  pay_days = set()
  for inv in invoices:
    if str(getattr(inv, "payment_status", None) or "") != "paid":
      continue
    hit = _file_hit(inv)
    file_hit_by_id[int(inv.id)] = hit
    if hit and supplier_payments_service.payment_cell_kind(hit.get("payment_date")) == "data":
      day = supplier_payments_service.parse_file_payment_date(hit.get("payment_date"))
      if day is not None:
        pay_days.add(day)
  wires_by_day = _load_wires_on_dates(db, account_ids, pay_days)

  paid_by_bank: List[Dict[str, Any]] = []
  da_pagare: List[Dict[str, Any]] = []
  for inv in invoices:
    inv_id = int(inv.id)
    status = str(getattr(inv, "payment_status", None) or "")
    linked = linked_by_invoice.get(inv_id)
    if status == "paid":
      hit = file_hit_by_id.get(inv_id)
      cell_kind = supplier_payments_service.payment_cell_kind((hit or {}).get("payment_date"))
      cash_method = str(getattr(inv, "payment_method", None) or "").strip().lower() == "contanti"
      pay_day = (
        supplier_payments_service.parse_file_payment_date((hit or {}).get("payment_date"))
        if cell_kind == "data"
        else None
      )
      wire = None
      if pay_day is not None and not cash_method:
        wire = _pick_wire_on_payment_date(
          wires_by_day.get(pay_day) or [],
          invoice_number=str(getattr(inv, "invoice_number", None) or ""),
          supplier_name=str(getattr(inv, "supplier_name", None) or ""),
          amount=getattr(inv, "total", 0),
        )
      if wire:
        cited = _invoice_number_in_text(
          str(getattr(inv, "invoice_number", None) or ""),
          wire.get("blob") or "",
        )
        mov_out = dict(wire["out"])
        mov_out["description"] = "Bonifico"
        mov_out["causale"] = "BONIFICO"
        reason = "numero_in_movimento" if cited else "bonifico_data"
        movement = mov_out
      elif linked:
        reason = "matched"
        movement = _enrich_movement_out(linked["out"], linked["mov"], linked["blob"])
      elif cell_kind == "contanti" or cash_method:
        reason = "pagata_contanti" if cash_method and cell_kind != "contanti" else "file_contanti"
        movement = {
          "description": "Pagata in contanti",
          "causale": "CONTANTI",
          "amount": float(_dec(getattr(inv, "total", 0))),
          "id": None,
        }
      elif cell_kind == "carta":
        reason = "file_carta"
        movement = {
          "description": "Carta",
          "causale": "CARTA",
          "amount": float((hit or {}).get("amount_paid") or 0),
          "id": None,
        }
      else:
        # Data o PAGATO (DARE): bonifico, anche se l'estratto di quel giorno non cita la fattura.
        reason = "file_pagamenti"
        movement = {
          "movement_date": pay_day.isoformat() if pay_day else None,
          "description": "Data bonifico" if pay_day else "File Pagamenti",
          "causale": "BONIFICO",
          "amount": float((hit or {}).get("amount_paid") or _dec(getattr(inv, "total", 0))),
          "id": None,
        }
      paid_by_bank.append(
        _invoice_row_out(
          inv,
          match_movement=movement,
          reason=reason,
          match_score=100,
          match_band="auto",
        )
      )
    elif status == "partial":
      da_pagare.append(
        _invoice_row_out(
          inv,
          match_movement=_enrich_movement_out(linked["out"], linked["mov"], linked["blob"]) if linked else None,
          reason="acconto",
        )
      )
    else:
      da_pagare.append(_invoice_row_out(inv, reason="da_pagare"))

  unmatched_q = (
    db.query(BankMovement, BankAccount)
    .join(BankAccount, BankMovement.bank_account_id == BankAccount.id)
    .filter(
      BankMovement.reconciliation_status == "unmatched",
      BankMovement.movement_type == "uscita",
    )
  )
  if account_ids:
    unmatched_q = unmatched_q.filter(BankMovement.bank_account_id.in_(account_ids))
  unmatched_count = unmatched_q.count()
  suggestions = []
  for mov, acc in (
    unmatched_q.order_by(BankMovement.movement_date.desc(), BankMovement.id.desc()).limit(limit).all()
  ):
    suggestions.append(
      {
        "movement": _movement_out(mov, acc),
        "suggested_invoice": None,
        "status": "unmatched",
        "match_score": 0,
        "match_band": "review",
      }
    )

  partial_rows = [r for r in da_pagare if r.get("lifecycle") == "parziale"]
  open_rows = [r for r in da_pagare if r.get("lifecycle") != "parziale"]
  return {
    "company": company_id or "",
    "suggestions": suggestions,
    "paid_by_bank": paid_by_bank,
    "da_pagare": da_pagare,
    "open_invoices_count": len(da_pagare),
    "paid_count": len(paid_by_bank),
    "pagamenti_paid_rows": marked_from_file,
    "pagamenti_cash_rows": 0,
    "marked_from_pagamenti": marked_from_file,
    "unmatched_movements": unmatched_count,
    "score_thresholds": {"auto": _SCORE_AUTO, "probable": _SCORE_PROBABLE},
    "accounts_used": [
      {
        "id": a.get("id"),
        "label": a.get("label") or f"{a.get('bank_name')} · {a.get('account_name')}",
        "company": a.get("company"),
        "bank_name": a.get("bank_name"),
        "iban": a.get("iban"),
      }
      for a in account_items
    ],
    "expected_banks": expected_banks_for_company(company_id),
    "fast": True,
    # Modello inbox (Sibill-like): banca = verità post cut-off; file = storico/contanti
    "truth_model": (
      {
        "primary": "estratto_conto",
        "secondary": "fatture_ricevute",
        "bank_auto_from": None,
        "label": "PG: estratto conto (importo e a favore di chi). Il numero fattura arriva dalle fatture ricevute.",
      }
      if _is_pg_company(company_id)
      else {
        "primary": "enable_banking",
        "secondary": "pagamenti_file_contanti_e_storico",
        "bank_auto_from": "2026-06-01",
        "label": "Da giugno prima l’estratto conto; file Pagamenti per contanti, carta e storico pre-giugno.",
      }
    ),
    "lifecycle_counts": {
      "pagata": len(paid_by_bank),
      "parziale": len(partial_rows),
      "aperta": len(open_rows),
      "da_riconciliare": unmatched_count,
      "proposta": 0,
    },
  }


def _pair_can_score(inv: Any, blob: str, beneficiary: str, blob_digits: str) -> bool:
  """Senza fornitore o numero in causale lo score non arriva a 70. Evita il confronto completo."""
  if _supplier_on_movement(inv, beneficiary, blob):
    return True
  num = str(getattr(inv, "invoice_number", None) or "").strip()
  if num and _invoice_number_in_text(num, blob):
    return True
  vat = str(getattr(inv, "supplier_vat", None) or getattr(inv, "vat_number", None) or "")
  digits = re.sub(r"\D", "", vat)
  return bool(digits) and len(digits) >= 11 and digits in (blob_digits or "")


def enrich_probable_suggestions(
  db: Session,
  snapshot: Optional[Dict[str, Any]] = None,
  *,
  company: Optional[str] = None,
  limit: int = 40,
) -> Dict[str, Any]:
  """Riempie le proposte 70–79 (one-click) sui movimenti ancora unmatched.

  Lo snapshot veloce non calcola gli score: senza questo passo la griglia
  «Da controllare» non ha mai il pulsante Conferma.
  """
  company_id = (company or (snapshot or {}).get("company") or "").strip() or None
  invoices, _ = _load_recon_invoices(db, company_id)
  open_by_amount = _index_open_invoices_by_amount(invoices)
  used_invoices: set[int] = set()
  pg_mode = _is_pg_company(company_id)
  pg_received = _load_pg_received_invoices(db) if pg_mode else []
  used_sdi_ids: set = set()

  account_items = accounts_for_company(db, company_id) if company_id else list_accounts(db)
  account_ids = {int(a["id"]) for a in account_items if a.get("id") is not None}
  mov_q = (
    db.query(BankMovement, BankAccount)
    .join(BankAccount, BankMovement.bank_account_id == BankAccount.id)
    .filter(
      BankMovement.reconciliation_status == "unmatched",
      BankMovement.movement_type == "uscita",
    )
  )
  if account_ids:
    mov_q = mov_q.filter(BankMovement.bank_account_id.in_(account_ids))
  unmatched_rows = (
    mov_q.order_by(BankMovement.movement_date.desc(), BankMovement.id.desc()).limit(limit).all()
  )

  suggestions: List[Dict[str, Any]] = []
  for mov, acc in unmatched_rows:
    blob = _movement_search_blob(mov)
    beneficiary = _movement_beneficiary(mov, blob)
    blob_digits = re.sub(r"\D", "", blob)
    mov_out = _enrich_movement_out(_movement_out(mov, acc), mov, blob)
    best = None
    best_sc: Optional[Dict[str, Any]] = None
    for inv in _open_invoices_near_amount(open_by_amount, _dec(mov.amount)):
      inv_id = int(inv.id)
      if inv_id in used_invoices:
        continue
      residuo = _invoice_residuo(inv)
      if residuo <= Decimal("0.009"):
        continue
      if not _pair_can_score(inv, blob, beneficiary, blob_digits):
        continue
      sc = score_movement_invoice(inv, mov, blob)
      if sc["score"] < _SCORE_PROBABLE:
        continue
      if best_sc is None or sc["score"] > best_sc["score"]:
        best_sc = sc
        diff = abs(residuo - _dec(mov.amount))
        quality = (
          "number"
          if sc["breakdown"].get("number", 0) >= _SCORE_NUMBER
          else ("exact" if sc["breakdown"].get("amount", 0) >= 25 else "near")
        )
        best = {
          "invoice_id": inv_id,
          "supplier_name": inv.supplier_name,
          "invoice_number": inv.invoice_number,
          "due_date": inv.due_date.date().isoformat()
          if hasattr(inv.due_date, "date")
          else (inv.due_date.isoformat() if inv.due_date else None),
          "residuo": float(residuo),
          "difference": float(diff),
          "match_quality": quality,
          "match_score": sc["score"],
          "match_band": sc["band"],
          "match_breakdown": sc["breakdown"],
          "partial": sc.get("partial"),
        }

    received_hit = (
      _best_pg_received_match(mov, blob, pg_received, used_sdi_ids) if pg_mode else None
    )
    if received_hit:
      if received_hit.get("sdi_id"):
        used_sdi_ids.add(int(received_hit["sdi_id"]))
      best = _pg_received_suggestion(received_hit, mov, blob)
      best_sc = {"score": best.get("match_score"), "band": best.get("match_band")}

    if best and best_sc:
      if best.get("invoice_id"):
        used_invoices.add(int(best["invoice_id"]))
      band = best.get("match_band") or "review"
      linked_number = str(best.get("invoice_number") or "").strip()
      if linked_number and (
        best.get("source") == "fatture_ricevute" or _invoice_number_in_text(linked_number, blob)
      ):
        mov_out = dict(mov_out)
        mov_out["doc_ref"] = linked_number
      # auto: già applicati da sync; qui restano i probable da one-click
      if band == "auto" and not best.get("partial"):
        status = "matched"
      elif band == "probable" or best.get("partial"):
        status = "difference"
      else:
        status = "unmatched"
      suggestions.append(
        {
          "movement": mov_out,
          "suggested_invoice": best,
          "status": status,
          "match_score": best.get("match_score"),
          "match_band": band,
        }
      )
    else:
      suggestions.append(
        {
          "movement": mov_out,
          "suggested_invoice": None,
          "status": "unmatched",
          "match_score": 0,
          "match_band": "review",
        }
      )

  out = dict(snapshot or {})
  out["suggestions"] = suggestions
  proposals = [
    s
    for s in suggestions
    if s.get("suggested_invoice")
    and (s.get("match_band") == "probable" or s.get("status") == "difference" or (s.get("match_score") or 0) >= _SCORE_PROBABLE)
  ]
  unmatched_only = [s for s in suggestions if not s.get("suggested_invoice")]
  out["unmatched_movements"] = len(unmatched_only)
  out["probable_count"] = len(proposals)
  out["proposals"] = proposals
  out["unmatched"] = unmatched_only
  lc = dict(out.get("lifecycle_counts") or {})
  lc["proposta"] = len(proposals)
  lc["da_riconciliare"] = len(unmatched_only)
  out["lifecycle_counts"] = lc
  out["inbox"] = {
    "proposals": proposals,
    "unmatched": unmatched_only,
    "partial": [r for r in (out.get("da_pagare") or []) if r.get("lifecycle") == "parziale"],
    "open": [r for r in (out.get("da_pagare") or []) if r.get("lifecycle") != "parziale"],
    "paid": list(out.get("paid_by_bank") or []),
  }
  out["fast"] = False
  return out


def reconciliation_preview(
  db: Session,
  limit: int = 40,
  company: Optional[str] = None,
) -> Dict[str, Any]:
  """Classifica fatture pagate/da pagare tramite n. documento nei movimenti banca; propone abbinamenti."""
  ensure_default_account(db)
  company_id = (company or "").strip() or None

  # Il saldo di un mese può coprire la stessa fornitura su più società.
  invoices, match_invoices = _load_recon_invoices(db, company_id)
  bank_invoices = [inv for inv in invoices if not _uses_pagamenti_file_recon(inv)]
  bank_match_invoices = [inv for inv in match_invoices if not _uses_pagamenti_file_recon(inv)]

  primary_ids, secondary_ids, other_ids = recon_account_tiers(db, company_id)
  mov_meta, tier_of = _load_recon_movements_by_tiers(
    db, (primary_ids, secondary_ids, other_ids)
  )

  from . import supplier_payments_service

  if _is_pg_company(company_id):
    paid_file_rows = []
  else:
    try:
      paid_file_rows = supplier_payments_service.list_paid_document_rows(
        db, company=company_id, all_workbooks=True
      )
    except Exception:
      paid_file_rows = []
  cash_file_rows = [row for row in paid_file_rows if row.get("is_cash_payment")]
  paid_file_by_number = _cash_rows_by_number(paid_file_rows)

  paid_by_bank: List[Dict[str, Any]] = []
  da_pagare: List[Dict[str, Any]] = []
  used_mov_ids: set[int] = set()

  # Prima passata: candidati auto solo tra i bonifici con importo vicino
  mov_index = _index_uscita_by_amount(mov_meta)
  auto_pairs: List[Dict[str, Any]] = []
  for inv in bank_invoices:
    inv_id = int(inv.id)
    already = mov_index["by_invoice"].get(inv_id)
    if already:
      sc = score_movement_invoice(inv, already["mov"], already["blob"])
      if sc["band"] == "auto" or already["mov"].matched_invoice_id == inv_id:
        auto_pairs.append(
          {
            "inv": inv,
            "found": already,
            "sc": sc,
            "rank": (
              10_000,
              int(sc.get("score") or 0),
              1 if _invoice_number_in_text(str(inv.invoice_number or ""), already["blob"]) else 0,
            ),
            "prelinked": True,
          }
        )
        continue
    best_sc = None
    best_m = None
    best_key = None
    for m in _uscita_near_targets(mov_index, _invoice_amount_targets(inv)):
      linked = m["mov"].matched_invoice_id
      if linked and int(linked) != inv_id:
        continue
      sc = score_movement_invoice(inv, m["mov"], m["blob"])
      if sc["band"] != "auto":
        continue
      key = (
        tier_of.get(int(m["mov"].bank_account_id or 0), 0),
        int(sc.get("score") or 0),
      )
      if best_key is None or key > best_key:
        best_key = key
        best_sc = sc
        best_m = m
    if best_m is not None and best_sc is not None:
      auto_pairs.append(
        {
          "inv": inv,
          "found": best_m,
          "sc": best_sc,
          "rank": (
            tier_of.get(int(best_m["mov"].bank_account_id or 0), 0),
            int(best_sc.get("score") or 0),
            1 if _invoice_number_in_text(str(inv.invoice_number or ""), best_m["blob"]) else 0,
            -int(best_m["mov"].id or 0),
          ),
          "prelinked": False,
        }
      )

  auto_pairs.sort(key=lambda p: p["rank"], reverse=True)
  inv_to_pair: Dict[int, Dict[str, Any]] = {}
  for pair in auto_pairs:
    inv_id = int(pair["inv"].id)
    mov_id = int(pair["found"]["mov"].id)
    if inv_id in inv_to_pair or (mov_id in used_mov_ids and not pair["prelinked"]):
      continue
    if mov_id in used_mov_ids and pair["prelinked"]:
      # prelinked vince sul movimento già usato
      pass
    used_mov_ids.add(mov_id)
    inv_to_pair[inv_id] = pair

  saldo_by_invoice = allocate_saldo_fatture(
    bank_match_invoices,
    mov_meta,
    skip_invoice_ids=set(inv_to_pair.keys()),
    skip_movement_ids=used_mov_ids,
  )
  cited_by_invoice = allocate_cited_invoices(
    bank_match_invoices,
    mov_meta,
    skip_invoice_ids=set(inv_to_pair.keys()) | set(saldo_by_invoice.keys()),
    skip_movement_ids=used_mov_ids,
  )
  for iid, hit in allocate_number_ranges(
    bank_match_invoices,
    mov_meta,
    skip_invoice_ids=set(inv_to_pair.keys()) | set(saldo_by_invoice.keys()) | set(cited_by_invoice.keys()),
    skip_movement_ids=used_mov_ids,
  ).items():
    cited_by_invoice[iid] = hit

  for inv in invoices:
    inv_id = int(inv.id)
    num = str(inv.invoice_number or "").strip()
    pair = inv_to_pair.get(inv_id)
    found = pair["found"] if pair else None
    found_score = pair["sc"] if pair else None

    cash_hit = None
    file_window = _uses_pagamenti_file_recon(inv)
    if not found:
      file_grouped = paid_file_by_number
      file_rows = paid_file_rows
      if file_rows:
        cash_subset = file_grouped.get(supplier_payments_service._normalize_doc(num)) or []
        cash_hit = supplier_payments_service.find_paid_row_for_invoice(
          cash_subset,
          invoice_number=num,
          supplier_name=getattr(inv, "supplier_name", None),
          supplier_vat=getattr(inv, "supplier_vat", None) or getattr(inv, "vat_number", None),
          invoice_total=float(_dec(getattr(inv, "total", 0)) or 0),
          invoice_amount_paid=float(_dec(getattr(inv, "amount_paid", 0)) or 0),
        )
    if file_window:
      found = None
      found_score = None
      saldo_hit = None
      cited_hit = None
    else:
      saldo_hit = None if found else saldo_by_invoice.get(inv_id)
      cited_hit = None if found or saldo_hit else cited_by_invoice.get(inv_id)
    if saldo_hit and not found:
      found = saldo_hit["meta"]
      found_score = {
        "score": 100,
        "band": "auto",
        "breakdown": {"amount": 40, "party": 30, "number": 0, "date": 10},
        "amount_matched_as": "saldo",
      }
    elif cited_hit and not found:
      found = cited_hit["meta"]
      found_score = {
        "score": 100,
        "band": "auto",
        "breakdown": {"amount": 40, "party": 30, "number": 20, "date": 10},
        "amount_matched_as": "numeri",
      }

    manual_cash = str(getattr(inv, "payment_method", None) or "").strip().lower() == "contanti"
    if manual_cash:
      paid_by_bank.append(
        _invoice_row_out(
          inv,
          reason="pagata_contanti",
          match_movement={
            "description": "Pagata in contanti",
            "causale": "CONTANTI",
            "amount": float(_dec(getattr(inv, "total", 0))),
            "id": None,
          },
          match_score=100,
          match_band="auto",
        )
      )
    elif found:
      has_num = _invoice_number_in_text(num, found["blob"])
      if saldo_hit:
        reason = "saldo_fatture"
      elif cited_hit:
        reason = "numero_in_movimento"
      else:
        reason = "matched" if found["mov"].matched_invoice_id == inv_id else (
          "numero_in_movimento" if has_num else "importo_in_movimento"
        )
      if found_score and found_score.get("band") == "auto" and reason not in {"saldo_fatture", "numero_in_movimento"}:
        reason = "score_auto" if reason != "matched" else reason
      mov_out = _enrich_movement_out(found["out"], found["mov"], found["blob"])
      if saldo_hit:
        mov_out = dict(mov_out)
        mov_out["doc_ref"] = f"saldo {saldo_hit['month_label']}"
      elif cited_hit and num:
        mov_out = dict(mov_out)
        mov_out["doc_ref"] = num
      elif has_num and num:
        mov_out = dict(mov_out)
        mov_out["doc_ref"] = num
      paid_by_bank.append(
        _invoice_row_out(
          inv,
          match_movement=mov_out,
          reason=reason,
          match_score=(found_score or {}).get("score"),
          match_band=(found_score or {}).get("band"),
          match_breakdown=(found_score or {}).get("breakdown"),
          amount_matched_as=(found_score or {}).get("amount_matched_as"),
        )
      )
    elif cash_hit:
      cell_kind = supplier_payments_service.payment_cell_kind(cash_hit.get("payment_date"))
      pay_day = (
        supplier_payments_service.parse_file_payment_date(cash_hit.get("payment_date"))
        if cell_kind == "data"
        else None
      )
      if cell_kind == "contanti":
        file_reason = "file_contanti"
        file_desc = "Pagata in contanti"
        file_causale = "CONTANTI"
      elif cell_kind == "carta":
        file_reason = "file_carta"
        file_desc = "Carta"
        file_causale = "CARTA"
      else:
        file_reason = "file_pagamenti"
        file_desc = "Data bonifico" if pay_day else "File Pagamenti"
        file_causale = "BONIFICO"
      paid_by_bank.append(
        _invoice_row_out(
          inv,
          reason=file_reason,
          match_movement={
            "movement_date": pay_day.isoformat() if pay_day else None,
            "description": file_desc,
            "causale": file_causale,
            "amount": cash_hit.get("amount_paid"),
            "id": None,
          },
          match_score=100,
          match_band="auto",
        )
      )
    else:
      # Senza prova in movimenti (score auto) e senza contanti → da pagare
      da_pagare.append(_invoice_row_out(inv, reason="da_pagare"))

  unmatched = [
    (m["mov"], m["acc"], m["blob"], m["out"])
    for m in mov_meta
    if m["mov"].reconciliation_status == "unmatched"
    and m["mov"].movement_type == "uscita"
    and int(m["mov"].id) not in used_mov_ids
  ][:limit]

  suggestions = []
  used_invoices = set()
  open_by_amount = _index_open_invoices_by_amount(invoices)
  for mov, acc, blob, mov_out in unmatched:
    best = None
    best_score_info: Optional[Dict[str, Any]] = None
    for inv in _open_invoices_near_amount(open_by_amount, _dec(mov.amount)):
      inv_id = int(inv.id)
      if inv_id in used_invoices:
        continue
      residuo = _invoice_residuo(inv)
      if residuo <= Decimal("0.009"):
        continue
      sc = score_movement_invoice(inv, mov, blob)
      if sc["score"] < _SCORE_PROBABLE:
        continue
      if best_score_info is None or sc["score"] > best_score_info["score"]:
        best_score_info = sc
        diff = abs(residuo - _dec(mov.amount))
        quality = (
          "number"
          if sc["breakdown"].get("number", 0) >= _SCORE_NUMBER
          else ("exact" if sc["breakdown"].get("amount", 0) >= 25 else "near")
        )
        best = {
          "invoice_id": inv_id,
          "supplier_name": inv.supplier_name,
          "invoice_number": inv.invoice_number,
          "due_date": inv.due_date.date().isoformat()
          if hasattr(inv.due_date, "date")
          else (inv.due_date.isoformat() if inv.due_date else None),
          "residuo": float(residuo),
          "difference": float(diff),
          "match_quality": quality,
          "match_score": sc["score"],
          "match_band": sc["band"],
          "match_breakdown": sc["breakdown"],
          "partial": sc.get("partial"),
        }

    linked_number = str((best or {}).get("invoice_number") or "").strip()
    if linked_number and _invoice_number_in_text(linked_number, blob):
      mov_out = dict(mov_out)
      mov_out["doc_ref"] = linked_number
    elif not mov_out.get("doc_ref"):
      found_doc = _extract_doc_ref(blob)
      if found_doc:
        mov_out = dict(mov_out)
        mov_out["doc_ref"] = found_doc

    if best:
      used_invoices.add(best["invoice_id"])
      band = best.get("match_band") or "review"
      if band == "auto" and not best.get("partial"):
        status = "matched"
      elif band in ("auto", "probable"):
        status = "difference" if best.get("partial") or _dec(best.get("difference", 0)) > Decimal("0.05") else "matched"
        if band == "probable":
          status = "difference"  # richiede conferma one-click
      else:
        status = "unmatched"
      suggestions.append(
        {
          "movement": mov_out,
          "suggested_invoice": best,
          "status": status,
          "match_score": best.get("match_score"),
          "match_band": band,
        }
      )
    else:
      suggestions.append(
        {
          "movement": mov_out,
          "suggested_invoice": None,
          "status": "unmatched",
          "match_score": 0,
          "match_band": "review",
        }
      )

  return {
    "company": company_id or "",
    "suggestions": suggestions,
    "paid_by_bank": paid_by_bank,
    "da_pagare": da_pagare,
    "open_invoices_count": len(da_pagare),
    "paid_count": len(paid_by_bank),
    "pagamenti_paid_rows": len(paid_file_rows),
    "pagamenti_cash_rows": len(cash_file_rows),
    "unmatched_movements": len([s for s in suggestions if s["status"] == "unmatched"]),
    "score_thresholds": {"auto": _SCORE_AUTO, "probable": _SCORE_PROBABLE},
    "accounts_used": [
      {
        "id": a.get("id"),
        "label": a.get("label") or f"{a.get('bank_name')} · {a.get('account_name')}",
        "company": a.get("company"),
        "bank_name": a.get("bank_name"),
        "iban": a.get("iban"),
      }
      for a in account_items
    ],
    "expected_banks": expected_banks_for_company(company_id),
  }


def sync_payment_status_from_bank(
  db: Session,
  company: Optional[str] = None,
) -> Dict[str, Any]:
  """
  Aggiorna lo stato pagamento fatture ricevute in base a:
  - file Pagamenti (colonna PAGATO DARE > 0), in qualsiasi mese.
  - fino al 31/05/2026 i movimenti banca non sono recuperabili: vale solo il file.
  - dal 1/06/2026: prima il bonifico (importo + fornitore e/o n. documento);
    se il bonifico non c'è, chiude comunque il file Pagamenti.
  - fatture già chiuse dal file: il bonifico si collega lo stesso (stesso fornitore
    o alias, stesso importo oppure somma di più fatture, data entro un anno).

  Un movimento con importo di una sola fattura paga quella fattura.
  Un bonifico «saldo fatture <mese>» che quadra con più fatture dello stesso fornitore
  le segna tutte pagate (la nota di credito e la fattura stornata restano fuori).
  """
  from decimal import Decimal

  from . import supplier_payments_service

  company_id = (company or "").strip() or None
  try:
    apply_pg_statement_payments(db, company_id)
  except Exception:
    logger.warning("Chiusura PG da estratto conto fallita in sync", exc_info=True)
  try:
    apply_company_statement_payments(db, company_id)
  except Exception:
    logger.warning("Chiusura da estratto conto fallita in sync", exc_info=True)
  listed, _match_invoices = _load_recon_invoices(db, company_id)
  unpaid = [
    inv
    for inv in listed
    if (getattr(inv, "payment_status", None) or "unpaid") != "paid"
  ]
  bank_unpaid = [inv for inv in unpaid if not _uses_pagamenti_file_recon(inv)]
  paid_listed = [
    inv
    for inv in listed
    if (getattr(inv, "payment_status", None) or "unpaid") == "paid"
  ]
  primary_ids, secondary_ids, other_ids = recon_account_tiers(db, company_id)
  account_ids = primary_ids | secondary_ids | other_ids
  mov_meta, tier_of = _load_recon_movements_by_tiers(
    db, (primary_ids, secondary_ids, other_ids)
  )

  if _is_pg_company(company_id):
    paid_file_rows = []
  else:
    try:
      # Tutti i workbook: evita di lasciare aperte fatture pagate in un altro foglio/società
      paid_file_rows = supplier_payments_service.list_paid_document_rows(
        db, company=company_id, all_workbooks=True
      )
    except Exception:
      paid_file_rows = []
  cash_file_rows = [row for row in paid_file_rows if row.get("is_cash_payment")]
  paid_file_by_number = _cash_rows_by_number(paid_file_rows)
  cash_by_number = _cash_rows_by_number(cash_file_rows)

  def _file_hit(inv_dto: Any, grouped: Dict[str, List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    num = str(getattr(inv_dto, "invoice_number", None) or "").strip()
    if not num or not grouped:
      return None
    subset = grouped.get(supplier_payments_service._normalize_doc(num)) or []
    if not subset:
      return None
    return supplier_payments_service.find_paid_row_for_invoice(
      subset,
      invoice_number=num,
      supplier_name=str(getattr(inv_dto, "supplier_name", None) or "").strip(),
      supplier_vat=str(
        getattr(inv_dto, "supplier_vat", None)
        or getattr(inv_dto, "vat_number", None)
        or ""
      ).strip(),
      invoice_total=float(_dec(getattr(inv_dto, "total", 0)) or 0),
      invoice_amount_paid=float(_dec(getattr(inv_dto, "amount_paid", 0)) or 0),
    )

  def _cash_file_hit(inv_dto: Any) -> Optional[Dict[str, Any]]:
    return _file_hit(inv_dto, cash_by_number)

  def _pagamenti_file_hit(inv_dto: Any) -> Optional[Dict[str, Any]]:
    return _file_hit(inv_dto, paid_file_by_number)

  def _pair_rank(inv_dto: Any, mov: Any, blob: str, sc: Dict[str, Any]) -> tuple:
    """Ordine: score, n. in causale, vicinanza data, fattura più vecchia."""
    num = str(getattr(inv_dto, "invoice_number", None) or "").strip()
    has_num = 1 if _invoice_number_in_text(num, blob) else 0
    inv_d = _as_date(getattr(inv_dto, "invoice_date", None))
    due_d = _as_date(getattr(inv_dto, "due_date", None))
    mov_d = _as_date(getattr(mov, "movement_date", None))
    anchor = due_d or inv_d
    date_gap = abs((mov_d - anchor).days) if mov_d and anchor else 9999
    inv_ord = inv_d.toordinal() if inv_d else 0
    return (
      tier_of.get(int(getattr(mov, "bank_account_id") or 0), 0),
      int(sc.get("score") or 0),
      has_num,
      -date_gap,
      -inv_ord,
      -int(getattr(mov, "id") or 0),
    )

  mov_index = _index_uscita_by_amount(mov_meta)

  def _bank_hit_for_verify(inv_dto: Any, *, reserved_mov_ids: Optional[set] = None) -> Optional[Any]:
    """Usato per verificare fatture già pagate (riapertura)."""
    reserved = reserved_mov_ids or set()
    inv_id = int(getattr(inv_dto, "id"))
    already = mov_index["by_invoice"].get(inv_id)
    if already and _bank_movement_pays_invoice(inv_dto, already["mov"], already["blob"]):
      return already["mov"]
    best_mov = None
    best_rank: Optional[tuple] = None
    for meta in _uscita_near_targets(mov_index, _invoice_amount_targets(inv_dto)):
      mov = meta["mov"]
      mid = int(mov.id)
      if mid in reserved:
        continue
      # Già abbinato ad altra fattura → non riusarlo in verifica
      linked = mov.matched_invoice_id
      if linked and int(linked) != inv_id:
        continue
      if not _pair_can_score(
        inv_dto,
        meta["blob"],
        meta.get("beneficiary") or "",
        meta.get("blob_digits") or "",
      ):
        continue
      sc = score_movement_invoice(inv_dto, mov, meta["blob"])
      if sc["band"] != "auto":
        continue
      rank = _pair_rank(inv_dto, mov, meta["blob"], sc)
      if best_rank is None or rank > best_rank:
        best_rank = rank
        best_mov = mov
    return best_mov

  # Acconti / multi-fattura: solo fatture ancora aperte (pool molto più piccolo)
  acconti = allocate_acconti(bank_unpaid, mov_meta)
  acconto_mov_ids = {
    int(part["mov"].id)
    for hit in acconti.values()
    for part in hit["parts"]
    if getattr(part["mov"], "id", None) is not None
  }

  # --- Assegnazione esclusiva bonifico → fattura da pagare ---
  candidates: List[Dict[str, Any]] = []
  for inv_dto in bank_unpaid:
    inv_id = int(getattr(inv_dto, "id"))
    already = mov_index["by_invoice"].get(inv_id)
    if already and _bank_movement_pays_invoice(inv_dto, already["mov"], already["blob"]):
      sc = score_movement_invoice(inv_dto, already["mov"], already["blob"])
      candidates.append(
        {
          "inv": inv_dto,
          "mov": already["mov"],
          "blob": already["blob"],
          "sc": sc,
          "rank": (10_000, *_pair_rank(inv_dto, already["mov"], already["blob"], sc)),
          "prelinked": True,
        }
      )
      continue
    for meta in _uscita_near_targets(mov_index, _invoice_amount_targets(inv_dto)):
      mov = meta["mov"]
      if int(mov.id) in acconto_mov_ids:
        continue
      linked = mov.matched_invoice_id
      if linked and int(linked) != inv_id:
        continue
      if not _pair_can_score(
        inv_dto,
        meta["blob"],
        meta.get("beneficiary") or "",
        meta.get("blob_digits") or "",
      ):
        continue
      sc = score_movement_invoice(inv_dto, mov, meta["blob"])
      if sc["band"] != "auto":
        continue
      candidates.append(
        {
          "inv": inv_dto,
          "mov": mov,
          "blob": meta["blob"],
          "sc": sc,
          "rank": _pair_rank(inv_dto, mov, meta["blob"], sc),
          "prelinked": False,
        }
      )

  candidates.sort(key=lambda c: c["rank"], reverse=True)
  assigned_inv: set[int] = set()
  assigned_mov: set[int] = set()
  bank_assignments: Dict[int, Dict[str, Any]] = {}
  for cand in candidates:
    inv_id = int(getattr(cand["inv"], "id"))
    mov_id = int(cand["mov"].id)
    if inv_id in assigned_inv or mov_id in assigned_mov:
      continue
    assigned_inv.add(inv_id)
    assigned_mov.add(mov_id)
    bank_assignments[inv_id] = cand

  saldo_by_invoice = allocate_saldo_fatture(
    bank_unpaid,
    mov_meta,
    skip_invoice_ids=set(bank_assignments.keys()),
    skip_movement_ids=assigned_mov | acconto_mov_ids,
  )
  cited_by_invoice = allocate_cited_invoices(
    bank_unpaid,
    mov_meta,
    skip_invoice_ids=set(bank_assignments.keys()) | set(saldo_by_invoice.keys()),
    skip_movement_ids=assigned_mov | acconto_mov_ids,
  )
  for iid, hit in allocate_number_ranges(
    bank_unpaid,
    mov_meta,
    skip_invoice_ids=set(bank_assignments.keys()) | set(saldo_by_invoice.keys()) | set(cited_by_invoice.keys()),
    skip_movement_ids=assigned_mov | acconto_mov_ids,
  ).items():
    cited_by_invoice[iid] = hit

  bundle_by_invoice = allocate_supplier_bundles(
    bank_unpaid,
    mov_meta,
    skip_invoice_ids=set(bank_assignments.keys()) | set(saldo_by_invoice.keys()) | set(cited_by_invoice.keys()),
    skip_movement_ids=assigned_mov | acconto_mov_ids,
  )
  for iid, hit in bundle_by_invoice.items():
    # Stesso canale «multi-fattura» di saldo/cited in UI
    saldo_by_invoice[iid] = hit

  already_linked_ids = (
    set(bank_assignments.keys()) | set(saldo_by_invoice.keys()) | set(cited_by_invoice.keys())
  )
  file_closed = []
  for inv_dto in paid_listed:
    inv_id = int(getattr(inv_dto, "id"))
    if inv_id in already_linked_ids:
      continue
    if _uses_pagamenti_file_recon(inv_dto):
      continue
    if str(getattr(inv_dto, "payment_method", None) or "").strip().lower() == "contanti":
      continue
    already = mov_index["by_invoice"].get(inv_id)
    if already and str(getattr(already["mov"], "reconciliation_status", "") or "") in {
      "matched",
      "difference",
    }:
      continue
    file_closed.append(inv_dto)
  paid_wire_by_invoice = assign_already_paid_wires(
    file_closed,
    mov_meta,
    skip_movement_ids=assigned_mov | acconto_mov_ids,
  )

  marked: List[Dict[str, Any]] = []
  reopened: List[Dict[str, Any]] = []
  marked_from_file = 0
  changed = False

  touch_ids = (
    {int(getattr(inv, "id")) for inv in unpaid}
    | {int(getattr(inv, "id")) for inv in paid_listed}
    | set(acconti.keys())
    | set(saldo_by_invoice.keys())
    | set(cited_by_invoice.keys())
  )
  orm_by_id: Dict[int, Invoice] = {}
  if touch_ids:
    orm_by_id = {
      int(row.id): row
      for row in db.query(Invoice).filter(Invoice.id.in_(list(touch_ids))).all()
    }

  for inv_dto in unpaid:
    inv_id = int(getattr(inv_dto, "id"))
    num = str(getattr(inv_dto, "invoice_number", None) or "").strip()
    row = orm_by_id.get(inv_id)
    if not row:
      continue
    # Documenti a zero (NC / annulli): chiudi senza cercare bonifico
    if abs(_dec(getattr(inv_dto, "total", 0))) <= Decimal("0.009"):
      row.amount_paid = _dec(row.total)
      row.is_paid = True
      changed = True
      marked.append(
        {
          "invoice_id": inv_id,
          "invoice_number": num,
          "reason": "file_pagamenti",
        }
      )
      continue
    cand = bank_assignments.get(inv_id)
    found = cand["mov"] if cand else None
    saldo_hit = None if found else saldo_by_invoice.get(inv_id)
    cited_hit = None if found or saldo_hit else cited_by_invoice.get(inv_id)
    file_window = _uses_pagamenti_file_recon(inv_dto)
    if file_window:
      found = None
      saldo_hit = None
      cited_hit = None
      cash_hit = _pagamenti_file_hit(inv_dto)
      acconto_hit = None
    else:
      cash_hit = None if (found or saldo_hit or cited_hit) else _pagamenti_file_hit(inv_dto)
      acconto_hit = None if (found or saldo_hit or cited_hit or cash_hit) else acconti.get(inv_id)
    if not found and not saldo_hit and not cited_hit and not cash_hit and not acconto_hit:
      continue

    if acconto_hit and not found and not saldo_hit and not cited_hit and not cash_hit:
      settled = _apply_acconto_state(row, acconto_hit)
      changed = True
      marked.append(
        {
          "invoice_id": inv_id,
          "invoice_number": num,
          "reason": "matched" if settled else "acconto",
          "amount_paid": float(_dec(row.amount_paid)),
          "residuo": float(_dec(row.total) - _dec(row.amount_paid)),
        }
      )
      continue
    row.amount_paid = _dec(row.total)
    row.is_paid = True
    cell_kind = supplier_payments_service.payment_cell_kind((cash_hit or {}).get("payment_date"))
    if cell_kind == "contanti":
      reason = "file_contanti"
    elif cell_kind == "carta":
      reason = "file_carta"
    else:
      reason = "file_pagamenti"
    movement_id = None
    match_score = None
    match_band = None
    if found and cand:
      blob = cand["blob"]
      sc = cand["sc"]
      match_score = sc.get("score")
      match_band = sc.get("band")
      has_num = _invoice_number_in_text(num, blob)
      reason = "score_auto"
      if has_num:
        reason = "numero_in_movimento"
      elif sc.get("breakdown", {}).get("amount", 0) >= 25:
        reason = "importo_in_movimento"
      movement_id = int(found.id)
      if found.movement_type == "uscita" and (
        found.matched_invoice_id is None
        or int(found.matched_invoice_id) == inv_id
        or found.reconciliation_status == "unmatched"
      ):
        found.reconciliation_status = "matched"
        found.matched_invoice_id = inv_id
        found.difference_amount = None
    elif saldo_hit or cited_hit:
      group = saldo_hit or cited_hit
      if group.get("bundle"):
        reason = "bundle_fornitore"
      elif saldo_hit:
        reason = "saldo_fatture"
      else:
        reason = "numero_in_movimento"
      match_score = 100
      match_band = "auto"
      movement_id = int(group["meta"]["mov"].id)
      group_mov = group["meta"]["mov"]
      if group_mov.reconciliation_status == "unmatched":
        group_mov.reconciliation_status = "matched"
        group_mov.difference_amount = None
    else:
      marked_from_file += 1
      if cell_kind == "contanti":
        reason = "file_contanti"
      elif cell_kind == "carta":
        reason = "file_carta"
      else:
        reason = "file_pagamenti"
    changed = True
    item = {
      "invoice_id": inv_id,
      "invoice_number": num,
      "reason": reason,
    }
    if match_score is not None:
      item["match_score"] = int(match_score)
    if match_band:
      item["match_band"] = match_band
    if movement_id is not None:
      item["movement_id"] = movement_id
      if cand:
        blob_for_ref = cand["blob"]
      elif saldo_hit or cited_hit:
        blob_for_ref = (saldo_hit or cited_hit)["meta"].get("blob") or ""
      else:
        blob_for_ref = ""
      bonifico = _extract_bonifico_ref(blob_for_ref)
      if bonifico:
        item["bonifico_ref"] = bonifico
    if cash_hit:
      item["pagamenti_sheet"] = cash_hit.get("sheet")
      item["pagamenti_payment_date"] = cash_hit.get("payment_date")
    marked.append(item)

  covered_ids = {int(item["invoice_id"]) for item in marked}
  for inv_id, hit in list(saldo_by_invoice.items()) + list(cited_by_invoice.items()):
    if inv_id in covered_ids:
      continue
    covered_ids.add(inv_id)
    row = orm_by_id.get(inv_id)
    if not row or row.is_paid:
      continue
    row.amount_paid = _dec(row.total)
    row.is_paid = True
    group_mov = hit["meta"]["mov"]
    if getattr(group_mov, "reconciliation_status", None) == "unmatched":
      group_mov.reconciliation_status = "matched"
      group_mov.difference_amount = None
    changed = True
    marked.append(
      {
        "invoice_id": inv_id,
        "invoice_number": str(getattr(row, "invoice_number", "") or ""),
        "reason": (
          "bundle_fornitore"
          if hit.get("bundle")
          else ("saldo_fatture" if inv_id in saldo_by_invoice else "numero_in_movimento")
        ),
        "movement_id": int(group_mov.id),
        "match_band": "auto",
      }
    )

  handled_ids = {int(item["invoice_id"]) for item in marked}
  for inv_id, hit in acconti.items():
    if inv_id in handled_ids or inv_id in bank_assignments or inv_id in saldo_by_invoice or inv_id in cited_by_invoice:
      continue
    row = orm_by_id.get(inv_id)
    if not row or row.is_paid:
      continue
    settled = _apply_acconto_state(row, hit)
    changed = True
    handled_ids.add(inv_id)
    marked.append(
      {
        "invoice_id": inv_id,
        "invoice_number": str(getattr(row, "invoice_number", "") or ""),
        "reason": "matched" if settled else "acconto",
        "amount_paid": float(_dec(row.amount_paid)),
        "residuo": float(_dec(row.total) - _dec(row.amount_paid)),
      }
    )

  # Fatture già chiuse dal file: collega il bonifico, senza riaprirle e senza
  # segnarle di nuovo pagate.
  for inv_id, hit in paid_wire_by_invoice.items():
    if inv_id in {int(item["invoice_id"]) for item in marked if item.get("invoice_id") is not None}:
      continue
    mov = hit["mov"]
    meta = hit["meta"]
    blob = meta.get("blob") or ""
    num = ""
    inv_dto = next((inv for inv in file_closed if int(getattr(inv, "id")) == inv_id), None)
    if inv_dto is not None:
      num = str(getattr(inv_dto, "invoice_number", None) or "").strip()
      beneficiary = _movement_beneficiary(mov, blob)
      supplier = getattr(inv_dto, "supplier_name", None)
      if beneficiary and supplier and not _party_names_align_raw(supplier, beneficiary):
        remember_supplier_bank_alias(beneficiary, str(supplier))
    if str(getattr(mov, "reconciliation_status", "") or "") in ("", "unmatched"):
      mov.reconciliation_status = "matched"
      mov.difference_amount = None
      if hit.get("reason") == "collegato_gia_pagata":
        mov.matched_invoice_id = inv_id
    changed = True
    marked.append(
      {
        "invoice_id": inv_id,
        "invoice_number": num,
        "reason": hit.get("reason") or "collegato_gia_pagata",
        "movement_id": int(mov.id),
        "match_band": "auto",
        "already_paid": True,
      }
    )

  # Riapri «pagate» senza prova banca né file Pagamenti — solo se esplicitamente attivo.
  # Di default OFF: riaprire 70+ documenti già chiusi gonfiava «Da pagare» senza prova.
  # BANK_RECON_REOPEN=1 per riabilitare la verifica aggressiva.
  allow_reopen = (os.getenv("BANK_RECON_REOPEN") or "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
  }
  marked_ids = {int(item["invoice_id"]) for item in marked if item.get("invoice_id") is not None}
  if allow_reopen:
    for inv_dto in paid_listed:
      inv_id = int(getattr(inv_dto, "id"))
      num = str(getattr(inv_dto, "invoice_number", None) or "").strip()
      if str(getattr(inv_dto, "payment_method", None) or "").strip().lower() == "contanti":
        continue
      if (
        inv_id in marked_ids
        or inv_id in bank_assignments
        or inv_id in saldo_by_invoice
        or inv_id in cited_by_invoice
        or inv_id in paid_wire_by_invoice
      ):
        continue
      if _invoice_protected_by_bank_evidence(inv_dto, mov_meta):
        continue
      part_sum = sum(
        (
          abs(_dec(meta["mov"].amount))
          for meta in mov_meta
          if getattr(meta["mov"], "matched_invoice_id", None)
          and int(meta["mov"].matched_invoice_id) == inv_id
        ),
        Decimal("0.00"),
      )
      total_inv = abs(_dec(getattr(inv_dto, "total", 0)))
      if total_inv > Decimal("0.009") and part_sum + Decimal("0.05") >= total_inv:
        continue
      already = mov_index["by_invoice"].get(inv_id)
      if already and str(getattr(already["mov"], "reconciliation_status", "") or "") in {
        "matched",
        "difference",
      }:
        continue
      if _uses_pagamenti_file_recon(inv_dto):
        continue
      if _pagamenti_file_hit(inv_dto):
        continue
      row = orm_by_id.get(inv_id)
      if not row:
        continue
      if str(getattr(row, "payment_method", None) or "").strip().lower() == "contanti":
        continue
      row.amount_paid = Decimal("0.00")
      row.is_paid = False
      for meta in mov_meta:
        mov = meta["mov"]
        if mov.matched_invoice_id == inv_id:
          mov.matched_invoice_id = None
          mov.reconciliation_status = "unmatched"
          mov.difference_amount = None
      changed = True
      reopened.append(
        {
          "invoice_id": inv_id,
          "invoice_number": num,
          "reason": "no_bank_match",
        }
      )

  # Persisti sul bonifico l'elenco fatture (saldo cumulativo / multi-fattura)
  by_mov_items: Dict[int, List[Dict[str, Any]]] = {}
  for item in marked:
    mid = item.get("movement_id")
    if mid is None:
      continue
    by_mov_items.setdefault(int(mid), []).append(item)

  # Ricostruzione storica solo se poche pagate (altrimenti O(mov×paid) troppo lenta)
  if len(paid_listed) <= 200:
    for meta in mov_meta:
      mov = meta["mov"]
      if str(getattr(mov, "reconciliation_status", "") or "") != "matched":
        continue
      mid = int(mov.id)
      if mid in by_mov_items:
        continue
      if getattr(mov, "matched_invoice_id", None):
        continue
      if _parse_linked_invoices_note(getattr(mov, "notes", None)):
        continue
      blob = meta.get("blob") or ""
      named: List[Dict[str, Any]] = []
      for inv_dto in paid_listed:
        if invoice_named_on_group_wire(inv_dto, mov, blob):
          named.append(
            {
              "invoice_id": int(getattr(inv_dto, "id")),
              "invoice_number": str(getattr(inv_dto, "invoice_number", "") or ""),
              "reason": "saldo_fatture",
            }
          )
      if len(named) > 1:
        by_mov_items[mid] = named

  mov_by_id = {int(meta["mov"].id): meta["mov"] for meta in mov_meta}
  for mid, items in by_mov_items.items():
    mov = mov_by_id.get(mid)
    if not mov:
      continue
    numbers = [
      str(it.get("invoice_number") or "").strip()
      for it in items
      if str(it.get("invoice_number") or "").strip()
    ]
    if len(numbers) < 2:
      continue
    reasons = {str(it.get("reason") or "") for it in items}
    if "bundle_fornitore" in reasons:
      reason_label = "bundle fornitore"
    elif "saldo_fatture" in reasons:
      reason_label = "saldo cumulativo"
    else:
      reason_label = "saldo cumulativo"
    prev_note = _parse_linked_invoices_note(getattr(mov, "notes", None))
    prev_keys = {_normalize_doc_token(n) for n in prev_note}
    next_keys = {_normalize_doc_token(n) for n in numbers}
    if prev_keys != next_keys:
      _set_linked_invoices_note(mov, numbers, reason=reason_label)
      changed = True
    if not getattr(mov, "matched_invoice_id", None):
      first_id = items[0].get("invoice_id")
      if first_id:
        mov.matched_invoice_id = int(first_id)
        mov.reconciliation_status = "matched"
        mov.difference_amount = None
        changed = True

  if changed:
    db.commit()

  try:
    apply_company_statement_payments(db, company_id)
  except Exception:
    logger.warning("Collegamento estratto dopo il file Pagamenti fallito in sync", exc_info=True)

  fully_marked = [
    item for item in marked if item.get("reason") != "acconto" and not item.get("already_paid")
  ]
  da_pagare_count = max(0, len(unpaid) - len(fully_marked) + len(reopened))
  return {
    "ok": True,
    "company": company_id or "",
    "marked_paid": len(fully_marked),
    "marked_partial": len(marked) - len(fully_marked),
    "marked_from_pagamenti": marked_from_file,
    "reopened_unpaid": len(reopened),
    "da_pagare": da_pagare_count,
    "accounts_checked": len(account_ids),
    "pagamenti_paid_rows": len(paid_file_rows),
    "pagamenti_cash_rows": len(cash_file_rows),
    "items": marked,
    "reopened_items": reopened[:80],
  }


def auto_reconcile(
  db: Session,
  company: Optional[str] = None,
  limit: int = 80,
) -> Dict[str, Any]:
  """Segna le fatture con match auto (anche multi-fattura) e restituisce lo snapshot.

  Le proposte 70–79 (one-click) sono su GET /riconciliazione/proposte, separate,
  così il gateway non va in 504 sulla stessa richiesta lunga.
  """
  bank_sync = sync_payment_status_from_bank(db, company=company)
  refreshed = reconciliation_snapshot(db, limit=limit, company=company)
  refreshed["auto_applied"] = int(bank_sync.get("marked_paid") or 0)
  refreshed["auto_applied_items"] = list(bank_sync.get("items") or [])
  refreshed["auto_errors"] = []
  refreshed["bank_sync"] = bank_sync
  refreshed["score_thresholds"] = {"auto": _SCORE_AUTO, "probable": _SCORE_PROBABLE}
  refreshed["suggestions_pending"] = True
  return refreshed


def apply_match(db: Session, movement_id: int, invoice_id: Optional[int], status: str = "matched") -> Dict[str, Any]:
  mov = db.query(BankMovement).filter(BankMovement.id == movement_id).first()
  if not mov:
    raise ValueError("Movimento non trovato")
  if status not in {"matched", "unmatched", "difference", "excluded"}:
    raise ValueError("Stato non valido")
  prev_invoice_id = mov.matched_invoice_id
  mov.reconciliation_status = status
  # Escluso = non è un pagamento fornitore (commissioni, F24, stipendi…): fuori dall'inbox
  if status == "excluded":
    invoice_id = None
  mov.matched_invoice_id = invoice_id if status not in {"unmatched", "excluded"} else None
  if status == "difference" and invoice_id:
    inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if inv:
      residuo = _dec(inv.total) - _dec(inv.amount_paid)
      mov.difference_amount = residuo - _dec(mov.amount)
      paid = _dec(inv.amount_paid) + _dec(mov.amount)
      inv.amount_paid = min(_dec(inv.total), paid)
      inv.is_paid = payment_status_label(inv) == "paid"
  elif status == "matched" and invoice_id:
    mov.difference_amount = None
    inv = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if inv:
      inv.amount_paid = _dec(inv.total)
      inv.is_paid = True
  else:
    mov.difference_amount = None
    # Scollega / escludi: ripristina da pagare se non resta altro match valido
    if status in {"unmatched", "excluded"} and prev_invoice_id:
      still = (
        db.query(BankMovement)
        .filter(
          BankMovement.matched_invoice_id == prev_invoice_id,
          BankMovement.id != mov.id,
          BankMovement.reconciliation_status.in_(("matched", "difference")),
        )
        .first()
      )
      if not still:
        inv = db.query(Invoice).filter(Invoice.id == prev_invoice_id).first()
        if inv:
          inv.amount_paid = Decimal("0.00")
          inv.is_paid = False
  db.commit()
  db.refresh(mov)
  acc = db.query(BankAccount).filter(BankAccount.id == mov.bank_account_id).first()
  inv = db.query(Invoice).filter(Invoice.id == mov.matched_invoice_id).first() if mov.matched_invoice_id else None
  supplier_name = None
  if inv and inv.supplier_id:
    sup = db.query(Supplier).filter(Supplier.id == inv.supplier_id).first()
    supplier_name = sup.name if sup else None
  return _movement_out(mov, acc, inv, supplier_name)


def _refresh_account_balances(db: Session, account: BankAccount) -> None:
  # Non sovrascrivere saldi Enable Banking con Σ movimenti locali
  if (account.eb_account_uid or "").strip():
    return
  ent = (
    db.query(func.coalesce(func.sum(BankMovement.amount), 0))
    .filter(BankMovement.bank_account_id == account.id, BankMovement.movement_type == "entrata")
    .scalar()
  )
  usc = (
    db.query(func.coalesce(func.sum(BankMovement.amount), 0))
    .filter(BankMovement.bank_account_id == account.id, BankMovement.movement_type == "uscita")
    .scalar()
  )
  saldo = _dec(ent) - _dec(usc)
  account.saldo_contabile = saldo
  account.saldo_disponibile = saldo
  account.connection_status = "connected"
  account.last_sync_at = datetime.now(timezone.utc)


def import_ban_movements(db: Session, account_id: int, movements: List[Dict[str, Any]]) -> Dict[str, Any]:
  """Importa movimenti da file BAN/CBI su un conto (deduplica date+importo+descrizione+tipo)."""
  account = db.query(BankAccount).filter(BankAccount.id == account_id).first()
  if not account:
    raise ValueError("Conto non trovato")
  if not isinstance(movements, list) or not movements:
    raise ValueError("Nessun movimento da importare")

  existing_keys = {
    (
      m.movement_date.isoformat() if m.movement_date else "",
      m.movement_type or "",
      f"{_dec(m.amount):.2f}",
      (m.description or "")[:80],
    )
    for m in db.query(BankMovement)
    .filter(BankMovement.bank_account_id == account_id, BankMovement.source.in_(["import", "ban"]))
    .all()
  }
  # Include anche altri source per evitare doppioni evidenti
  for m in (
    db.query(BankMovement)
    .filter(BankMovement.bank_account_id == account_id)
    .order_by(BankMovement.id.desc())
    .limit(2000)
    .all()
  ):
    existing_keys.add(
      (
        m.movement_date.isoformat() if m.movement_date else "",
        m.movement_type or "",
        f"{_dec(m.amount):.2f}",
        (m.description or "")[:80],
      )
    )

  created = 0
  skipped = 0
  for raw in movements[:2000]:
    if not isinstance(raw, dict):
      skipped += 1
      continue
    date_raw = str(raw.get("movement_date") or "").strip()
    try:
      mov_date = date.fromisoformat(date_raw[:10])
    except ValueError:
      skipped += 1
      continue
    amount = _dec(raw.get("amount"))
    if amount <= 0:
      skipped += 1
      continue
    mov_type = str(raw.get("movement_type") or "").strip().lower()
    if mov_type not in {"entrata", "uscita"}:
      skipped += 1
      continue
    description = (str(raw.get("description") or "").strip() or "Movimento BAN")[:512]
    causale = (str(raw.get("causale") or "").strip() or None)
    if causale:
      causale = causale[:256]
    counterparty = (str(raw.get("counterparty") or "").strip() or None)
    if counterparty:
      counterparty = counterparty[:256]

    key = (mov_date.isoformat(), mov_type, f"{amount:.2f}", description[:80])
    if key in existing_keys:
      skipped += 1
      continue

    db.add(
      BankMovement(
        bank_account_id=account_id,
        movement_date=mov_date,
        description=description,
        causale=causale,
        movement_type=mov_type,
        amount=amount,
        counterparty=counterparty,
        category=None,
        reconciliation_status="unmatched",
        source="import",
        notes="Importato da file BAN",
      )
    )
    existing_keys.add(key)
    created += 1

  _refresh_account_balances(db, account)
  db.commit()
  db.refresh(account)
  versamenti = link_versamenti_to_prima_nota(db, account_id=account_id)
  try:
    link_pos_payments_to_prima_nota(db, account_id=account_id)
  except Exception:
    logger.warning("Auto-link POS → Prima Nota Gazza fallito import BAN account %s", account_id, exc_info=True)
  vers_n = int((versamenti or {}).get("created") or 0)
  msg = f"Import BAN: {created} nuovi movimenti ({skipped} già presenti o non validi)."
  if vers_n:
    msg += f" Versamenti → Prima Nota: {vers_n}."
  return {
    "ok": True,
    "created": created,
    "skipped": skipped,
    "versamenti_prima_nota": versamenti,
    "account": _account_out(account),
    "message": msg,
  }
