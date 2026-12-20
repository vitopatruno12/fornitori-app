"""Lettura operatore (carta chiusura): fonte ufficiale per contanti e POS.

Priorità:
1. Correzione manuale (Salva lettura in Prima Nota): la cassa non la riscrive
2. Seed noti (giorni già verificati a mano), se nessuno li ha corretti dopo
3. Lettura automatica della cassa
4. Fallback scontrini EasyRetail (GDB)

I preventivi / NC restano dagli scontrini e in Prima Nota dopo le 21:30.
Le fatture restano fuori da contanti/POS (campo fatture / invoice_eur).
Lo Storico Analisi usa solo contanti + POS (senza arancio).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Seed verificati su carta. Una correzione con Salva lettura (operator) li sostituisce.
_SEED_PAPER_CLOSINGS: Dict[Tuple[str, date], Dict[str, Decimal]] = {
    # Zanardelli 5 ott 2026: contanti carta 1366,10 (GDB 803,90); POS ok.
    ("via_zanardelli", date(2026, 10, 5)): {
        "contanti": Decimal("1366.10"),
        "pos": Decimal("2312.35"),
    },
    # Zanardelli 6 ott 2026: lettura CONTANTI 1403,15 · BANCOMAT 2016,77
    # di cui FATTURE 143,99 → POS chiusura elettronico 1872,78 (senza fatture).
    ("via_zanardelli", date(2026, 10, 6)): {
        "contanti": Decimal("1403.15"),
        "pos": Decimal("1872.78"),
        "fatture": Decimal("143.99"),
    },
    # Abba 6 ott 2026: CONTANTI 2216,99 · CARTA 2816,81 · FATTURE 128,73
    # → POS = carta − fatture (niente doppio conteggio).
    ("via_abba", date(2026, 10, 6)): {
        "contanti": Decimal("2216.99"),
        "pos": Decimal("2688.08"),
        "fatture": Decimal("128.73"),
    },
    # Via Lattea 6 ott 2026 (lettura finanziaria): BANCOMAT 703,90 ok;
    # CONTANTI 1162,90 − CASSETTO 230,60 = IN CASSA 932,30 (usa IN CASSA).
    ("via_lattea", date(2026, 10, 6)): {
        "contanti": Decimal("932.30"),
        "pos": Decimal("703.90"),
        "fatture": Decimal("12.30"),
    },
    # Zanardelli 7 ott 2026 — chiusura fiscale CONTANTI 776,85 · ELETTRONICO 1702,62;
    # lettura FATTURE 80; preventivi GDB 640,15 → NC entrata.
    # (carta CONTANTI 1449,15 = 776,85 + 640,15 + quota fatture contanti)
    ("via_zanardelli", date(2026, 10, 7)): {
        "contanti": Decimal("776.85"),
        "pos": Decimal("1702.62"),
        "fatture": Decimal("80.00"),
        "nc": Decimal("640.15"),
    },
    # Abba 7 ott 2026 — LETTURA OPERATORE CONTANTI 1989,70 · CARTA 2674,61.
    ("via_abba", date(2026, 10, 7)): {
        "contanti": Decimal("1989.70"),
        "pos": Decimal("2674.61"),
        "fatture": Decimal("0.00"),
    },
    # Via Lattea 7 ott 2026 — CONTANTI lordi 930,20 · BANCOMAT 603,00
    # (IN CASSA 693,30 = 930,20 − cassetto 236,80; cassetto è riga a parte).
    ("via_lattea", date(2026, 10, 7)): {
        "contanti": Decimal("930.20"),
        "pos": Decimal("603.00"),
        "fatture": Decimal("0.00"),
    },
    # Zanardelli 8 ott 2026 — lettura IN CASSA 1223,95 (non i contanti lordi 1957,61).
    # PAGATO ELETTRONICO 1840,27 · TOT FATTURE 89,34.
    ("via_zanardelli", date(2026, 10, 8)): {
        "contanti": Decimal("1223.95"),
        "pos": Decimal("1840.27"),
        "nc": Decimal("640.72"),
        "fatture": Decimal("89.34"),
    },
    # Zanardelli 10 ott 2026 — lettura: CONTANTI 1291,80 · BANCOMAT 1184,02
    # · FATTURE 58,46 → POS = 1184,02 − 58,46 = 1125,56. Cassetto 156,60.
    ("via_zanardelli", date(2026, 10, 10)): {
        "contanti": Decimal("1291.80"),
        "pos": Decimal("1125.56"),
        "fatture": Decimal("58.46"),
    },
}

MODEL_ID_TO_ACTIVITY = {
    "model-1": "risacca",
    "model-2": "via_abba",
    "model-3": "via_lattea",
    "model-4": "via_zanardelli",
    "model-5": "pg",
}


def _dec(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def activity_for_model_id(model_id: Optional[str]) -> str:
    mid = str(model_id or "").strip()
    return MODEL_ID_TO_ACTIVITY.get(mid, mid)


def _activity_key(activity: str) -> str:
    raw = str(activity or "").strip()
    return MODEL_ID_TO_ACTIVITY.get(raw, raw)


def _data_dir() -> Path:
    raw = (os.getenv("PAPER_CLOSINGS_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve().parent
    return Path(__file__).resolve().parents[2] / "data"


def paper_closings_path() -> Path:
    raw = (os.getenv("PAPER_CLOSINGS_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return _data_dir() / "paper_closings.json"


def _parse_day(value: Any) -> Optional[date]:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _load_file_state() -> Tuple[Dict[Tuple[str, date], Dict[str, Decimal]], set]:
    """Importi del file e giorni corretti a mano in Prima Nota (operator=true)."""
    path = paper_closings_path()
    if not path.is_file():
        return {}, set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("File letture operatore illeggibile: %s", path, exc_info=True)
        return {}, set()
    rows = raw.get("rows") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return {}, set()
    out: Dict[Tuple[str, date], Dict[str, Decimal]] = {}
    locked: set = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        act = _activity_key(str(row.get("activity") or ""))
        day = _parse_day(row.get("day") or row.get("date"))
        if not act or day is None:
            continue
        slot: Dict[str, Decimal] = {}
        if row.get("contanti") is not None:
            slot["contanti"] = _dec(row.get("contanti"))
        if row.get("pos") is not None:
            slot["pos"] = _dec(row.get("pos"))
        if row.get("nc") is not None:
            slot["nc"] = _dec(row.get("nc"))
        if row.get("fatture") is not None:
            slot["fatture"] = _dec(row.get("fatture"))
        if not slot:
            continue
        out[(act, day)] = slot
        if row.get("operator") is True:
            locked.add((act, day))
    return out, locked


def _load_file_overrides() -> Dict[Tuple[str, date], Dict[str, Decimal]]:
    amounts, _locked = _load_file_state()
    return amounts


def all_paper_overrides() -> Dict[Tuple[str, date], Dict[str, Decimal]]:
    # Il file automatico non ribalta i seed. Una correzione fatta con
    # «Salva lettura» (operator) resta, anche sui giorni seed.
    file_map, locked = _load_file_state()
    merged = dict(file_map)
    for key, seed in _SEED_PAPER_CLOSINGS.items():
        if key not in locked:
            merged[key] = dict(seed)
    return merged


def is_seed_paper_day(activity: str, day: date) -> bool:
    return (_activity_key(activity), day) in _SEED_PAPER_CLOSINGS


def is_operator_locked(activity: str, day: date) -> bool:
    """True se quel giorno è stato salvato a mano da Prima Nota."""
    _amounts, locked = _load_file_state()
    return (_activity_key(activity), day) in locked


def get_paper_override(activity: str, day: date) -> Dict[str, Decimal]:
    return dict(all_paper_overrides().get((_activity_key(activity), day)) or {})


def has_paper_override(activity: str, day: date) -> bool:
    return bool(get_paper_override(activity, day))


def list_paper_closings(
    *,
    activity: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
) -> List[Dict[str, Any]]:
    act_filter = _activity_key(activity) if activity else ""
    _file_map, locked = _load_file_state()
    rows: List[Dict[str, Any]] = []
    for (act, day), amounts in sorted(all_paper_overrides().items(), key=lambda x: (x[0][1], x[0][0])):
        if act_filter and act != act_filter:
            continue
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        source = "operator" if (act, day) in locked else (
            "seed" if (act, day) in _SEED_PAPER_CLOSINGS else "file"
        )
        rows.append(
            {
                "activity": act,
                "day": day.isoformat(),
                "contanti": amounts.get("contanti"),
                "pos": amounts.get("pos"),
                "nc": amounts.get("nc"),
                "fatture": amounts.get("fatture"),
                "source": source,
            }
        )
    return rows


def upsert_paper_closing(
    activity: str,
    day: date,
    *,
    contanti: Optional[Any] = None,
    pos: Optional[Any] = None,
    nc: Optional[Any] = None,
    fatture: Optional[Any] = None,
    operator: bool = False,
) -> Dict[str, Any]:
    """Salva la lettura. operator=True è il tasto Salva in Prima Nota e non va ribaltato."""
    act = _activity_key(activity)
    if not act:
        raise ValueError("Attività non valida")
    path = paper_closings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    file_map, locked = _load_file_state()
    slot = dict(file_map.get((act, day)) or {})
    if contanti is not None:
        slot["contanti"] = _dec(contanti)
    if pos is not None:
        slot["pos"] = _dec(pos)
    if nc is not None:
        slot["nc"] = _dec(nc)
    if fatture is not None:
        slot["fatture"] = _dec(fatture)
    if not slot:
        raise ValueError("Indica almeno contanti o POS della lettura")
    file_map[(act, day)] = slot
    if operator:
        locked.add((act, day))
    else:
        locked.discard((act, day))
    payload = {
        "version": 1,
        "note": (
            "Letture operatore Prima Nota / Analisi. Prevalgono sul GDB per contanti e POS. "
            "Il POS è senza fatture; le fatture vanno nel campo fatture. "
            "operator=true: correzione manuale, la cassa non la riscrive."
        ),
        "rows": [
            {
                "activity": a,
                "day": d.isoformat(),
                **({"operator": True} if (a, d) in locked else {}),
                **{k: str(v) for k, v in am.items()},
            }
            for (a, d), am in sorted(file_map.items(), key=lambda x: (x[0][1], x[0][0]))
        ],
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return {
        "ok": True,
        "activity": act,
        "day": day.isoformat(),
        "contanti": slot.get("contanti"),
        "pos": slot.get("pos"),
        "nc": slot.get("nc"),
        "fatture": slot.get("fatture"),
    }


def clamp_inflated_lettura(
    contanti: Optional[Any],
    pos: Optional[Any],
    *,
    cash: Any,
    card: Any,
) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """Abbassa una lettura automatica gonfiata, lasciando stare la carta operatore.

    Il POS è gonfiato quando vale circa il doppio degli scontrini in carta.
    I contanti sono gonfiati quando valgono l'incasso intero (contanti + carta)
    invece della sola quota contanti. Le letture già uguali agli scontrini restano.
    """
    cash_d = _dec(cash)
    card_d = _dec(card)
    out_c = None if contanti is None else _dec(contanti)
    out_p = None if pos is None else _dec(pos)
    if out_p is not None and card_d > 0:
        twice = (card_d * 2).quantize(Decimal("0.01"))
        if out_p >= (card_d * Decimal("1.85")).quantize(Decimal("0.01")):
            slack = max(Decimal("1.00"), (twice * Decimal("0.08")).quantize(Decimal("0.01")))
            if abs(out_p - twice) <= slack or (
                out_p > twice and (out_p - twice) <= slack
            ):
                out_p = card_d
    full = (cash_d + card_d).quantize(Decimal("0.01"))
    if (
        out_c is not None
        and full > 0
        and out_c > (cash_d * Decimal("1.5") if cash_d > 0 else full)
    ):
        slack_full = (full * Decimal("0.05")).quantize(Decimal("0.01"))
        if abs(out_c - full) <= slack_full:
            out_c = cash_d
    return out_c, out_p


def paper_amounts(
    activity: str,
    day: date,
    cash: Decimal,
    card: Decimal,
    quote: Decimal,
) -> Tuple[Decimal, Decimal, Decimal]:
    extra = get_paper_override(activity, day)
    return (
        _dec(extra["contanti"]) if "contanti" in extra else cash,
        _dec(extra["pos"]) if "pos" in extra else card,
        _dec(extra["nc"]) if "nc" in extra else quote,
    )


def paper_fatture(activity: str, day: date) -> Decimal:
    """Importo FATTURE EMESSE della lettura. Resta fuori dal bancomat/POS."""
    extra = get_paper_override(activity, day)
    if "fatture" not in extra:
        return Decimal("0.00")
    return _dec(extra["fatture"])


def apply_paper_closing_hit(activity: str, day: date, hit: Dict[str, Any]) -> Dict[str, Any]:
    extra = get_paper_override(activity, day)
    if not extra:
        return hit
    cash, card, quote = paper_amounts(
        activity,
        day,
        _dec(hit.get("cash_eur")),
        _dec(hit.get("card_eur")),
        _dec(hit.get("quote_eur")),
    )
    out = dict(hit)
    out["cash_eur"] = cash
    out["card_eur"] = card
    out["quote_eur"] = quote
    if "fatture" in extra:
        out["invoice_eur"] = _dec(extra["fatture"])
    out["incasso"] = (cash + card).quantize(Decimal("0.01"))
    out["paper_closing"] = True
    return out


def apply_paper_closing_daily(
    model_id: Optional[str],
    by_day: Dict[date, Dict[str, Any]],
) -> Dict[date, Dict[str, Any]]:
    activity = activity_for_model_id(model_id)
    if not by_day:
        return by_day
    return {day: apply_paper_closing_hit(activity, day, hit or {}) for day, hit in by_day.items()}


def _receipt_day_has_totals(hit: Optional[Dict[str, Any]]) -> bool:
    if not hit:
        return False
    return bool(
        int(hit.get("movimenti") or 0)
        or int(hit.get("quote_receipts") or 0)
        or int(hit.get("invoice_receipts") or 0)
        or _dec(hit.get("cash_eur"))
        or _dec(hit.get("card_eur"))
        or _dec(hit.get("quote_eur"))
        or _dec(hit.get("invoice_eur"))
    )


def align_automatic_lettura(
    *,
    contanti: Optional[Any],
    pos: Optional[Any],
    nc: Optional[Any],
    fatture: Optional[Any],
    receipt_hit: Optional[Dict[str, Any]],
) -> Dict[str, Optional[Decimal]]:
    """La lettura automatica segue gli scontrini già arrivati.

    Contanti, POS e fatture vengono dagli scontrini. I preventivi restano quelli
    della cassa, salvo quando la cassa manda 0 e gli scontrini hanno preventivi:
    in quel caso lo 0 cancellerebbe l'entrata NC.
    """
    out_c = None if contanti is None else _dec(contanti)
    out_p = None if pos is None else _dec(pos)
    out_nc = None if nc is None else _dec(nc)
    out_f = None if fatture is None else _dec(fatture)
    if not _receipt_day_has_totals(receipt_hit):
        return {"contanti": out_c, "pos": out_p, "nc": out_nc, "fatture": out_f}
    hit = receipt_hit or {}
    out_c = _dec(hit.get("cash_eur"))
    out_p = _dec(hit.get("card_eur"))
    out_f = _dec(hit.get("invoice_eur"))
    quote = _dec(hit.get("quote_eur"))
    if quote > 0 and (out_nc is None or out_nc == 0):
        out_nc = quote
    return {"contanti": out_c, "pos": out_p, "nc": out_nc, "fatture": out_f}


def realign_automatic_paper_closings(
    db: Any,
    *,
    activity: str,
    model_id: str,
) -> Dict[str, Any]:
    """Riscrive le letture automatiche già salvate con i totali scontrino del giorno."""
    from .pos_receipts_service import load_pos_daily_incasso

    act = _activity_key(activity)
    rows = [
        row
        for row in list_paper_closings(activity=act)
        if row.get("source") == "file" and row.get("day")
    ]
    if not rows:
        return {"ok": True, "updated": 0}
    days = [_parse_day(row.get("day")) for row in rows]
    days = [day for day in days if day is not None]
    if not days:
        return {"ok": True, "updated": 0}
    by_day = load_pos_daily_incasso(
        db,
        date_from=min(days),
        date_to=max(days),
        model_id=model_id,
        apply_paper=False,
    )
    updated = 0
    updated_days: List[date] = []
    for row in rows:
        day = _parse_day(row.get("day"))
        if day is None:
            continue
        hit = (by_day or {}).get(day) or {}
        if not _receipt_day_has_totals(hit):
            continue
        aligned = align_automatic_lettura(
            contanti=row.get("contanti"),
            pos=row.get("pos"),
            nc=row.get("nc"),
            fatture=row.get("fatture"),
            receipt_hit=hit,
        )
        def _same_amount(stored: Any, aligned_value: Optional[Decimal]) -> bool:
            if stored is None and aligned_value is None:
                return True
            if stored is None or aligned_value is None:
                return False
            return _dec(stored) == aligned_value

        same = (
            _same_amount(row.get("contanti"), aligned["contanti"])
            and _same_amount(row.get("pos"), aligned["pos"])
            and _same_amount(row.get("nc"), aligned["nc"])
            and _same_amount(row.get("fatture"), aligned["fatture"])
        )
        if same:
            continue
        upsert_paper_closing(
            act,
            day,
            contanti=aligned["contanti"],
            pos=aligned["pos"],
            nc=aligned["nc"],
            fatture=aligned["fatture"],
            operator=False,
        )
        updated += 1
        updated_days.append(day)
    return {"ok": True, "updated": updated, "days": [day.isoformat() for day in updated_days]}


def activity_has_zero_automatic_nc(activity: str) -> bool:
    """True se una lettura automatica ha preventivi a 0 o assenti."""
    for row in list_paper_closings(activity=activity):
        if row.get("source") != "file":
            continue
        if row.get("nc") is None or _dec(row.get("nc")) == 0:
            return True
    return False


def apply_automatic_realign(db: Any, *, activity: str, model_id: str) -> Dict[str, Any]:
    """Riscrive le letture automatiche e aggiorna la Prima Nota dei giorni cambiati."""
    result = realign_automatic_paper_closings(db, activity=activity, model_id=model_id)
    days = []
    for raw in result.get("days") or []:
        parsed = _parse_day(raw)
        if parsed is not None:
            days.append(parsed)
    if not days:
        return result
    try:
        from .cash_closing_sync import sync_daily_closings_to_prima_nota

        result["sync"] = sync_daily_closings_to_prima_nota(
            db,
            activity=activity,
            date_from=min(days),
            date_to=max(days),
            force_days=days,
        )
    except Exception as exc:
        logger.warning("Sync Prima Nota dopo riallineamento %s fallito: %s", activity, exc)
        result["sync"] = {"ok": False, "error": str(exc)}
    return result


def realign_all_automatic_paper_closings(db: Any) -> Dict[str, Any]:
    """Riallinea ogni locale senza aspettare la lettura della cassa."""
    results = {}
    updated = 0
    for model_id, activity in MODEL_ID_TO_ACTIVITY.items():
        try:
            hit = apply_automatic_realign(db, activity=activity, model_id=model_id)
        except Exception as exc:
            logger.warning("Riallineamento letture %s fallito: %s", activity, exc)
            results[activity] = {"ok": False, "error": str(exc)}
            continue
        results[activity] = hit
        updated += int(hit.get("updated") or 0)
    return {"ok": True, "updated": updated, "activities": results}
