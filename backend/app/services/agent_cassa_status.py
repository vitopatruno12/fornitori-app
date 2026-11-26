"""Stato heartbeat agent EasyRetail (PC cassa → ATLAS)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

# Verde: agent ha contattato ATLAS di recente
_DEFAULT_OK_SEC = 15 * 60
# Giallo: ritardo / problemi comunicazione (oltre ok, sotto stale)
_DEFAULT_STALE_SEC = 45 * 60

_MODEL_LABELS = {
    "model-1": "La Risacca",
    "model-2": "Mani in Pasta (Via Abba)",
    "model-3": "Le Mucche Volanti (Via Lattea)",
    "model-4": "Mani in Pasta (Via Zanardelli)",
    "model-5": "Gazza Ladra",
}


def _heartbeat_path() -> Path:
    raw = (os.getenv("EASYRETAIL_AGENT_HEARTBEAT_PATH") or "").strip()
    if raw:
        return Path(raw)
    # backend/app/services → backend/data
    return Path(__file__).resolve().parents[2] / "data" / "easyretail_agent_heartbeat.json"


def _parse_iso(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_model_id(value: Any) -> Optional[str]:
    mid = str(value or "").strip()
    if mid in _MODEL_LABELS:
        return mid
    return None


def touch_agent_heartbeat(*, source: str = "ingest", meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Registra contatto riuscito dell'agent (o sync GDB server).

    Non deve mai far fallire l'ingest: se la directory data non è scrivibile,
    loggiamo e restituiamo comunque il payload in memoria.
    """
    now = datetime.now(timezone.utc)
    meta_payload = dict(meta or {})
    model_id = _normalize_model_id(meta_payload.get("model_id"))
    prev = read_agent_heartbeat()
    last_by_model: Dict[str, Any] = {}
    if isinstance(prev.get("last_by_model"), dict):
        last_by_model = dict(prev.get("last_by_model") or {})
    if model_id:
        last_by_model[model_id] = {
            "at": now.isoformat(),
            "source": str(source or "ingest")[:64],
            "label": _MODEL_LABELS.get(model_id, model_id),
        }
        meta_payload["model_id"] = model_id
    payload: Dict[str, Any] = {
        "last_agent_at": now.isoformat(),
        "source": str(source or "ingest")[:64],
        "meta": meta_payload,
        "last_by_model": last_by_model,
    }
    path = _heartbeat_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        # Permission denied / read-only FS: ingest deve comunque riuscire
        payload["write_error"] = str(exc)[:200]
    return payload


def read_agent_heartbeat() -> Dict[str, Any]:
    path = _heartbeat_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _latest_receipt_created_at(db: Optional[Session]) -> Optional[datetime]:
    if db is None:
        return None
    try:
        from ..models.pos_receipt import PosReceipt

        value = db.query(func.max(PosReceipt.created_at)).scalar()
        return _parse_iso(value)
    except Exception:
        return None


def _last_receipt_by_model(db: Optional[Session]) -> List[Dict[str, Any]]:
    if db is None:
        return []
    try:
        from ..models.pos_receipt import PosReceipt

        rows = (
            db.query(
                PosReceipt.model_id,
                func.max(PosReceipt.created_at),
                func.max(PosReceipt.receipt_at),
                func.count(PosReceipt.id),
            )
            .group_by(PosReceipt.model_id)
            .all()
        )
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for mid_raw, created_at, receipt_at, count in rows:
        mid = _normalize_model_id(mid_raw) or (str(mid_raw or "").strip() or "unknown")
        created = _parse_iso(created_at)
        receipt = _parse_iso(receipt_at)
        out.append(
            {
                "model_id": mid,
                "label": _MODEL_LABELS.get(mid, mid),
                "last_created_at": created.isoformat() if created else None,
                "last_receipt_at": receipt.isoformat() if receipt else None,
                "receipts": int(count or 0),
            }
        )
    out.sort(key=lambda r: r.get("last_created_at") or "", reverse=True)
    return out


def resolve_agent_light(*, age_sec: Optional[float], ok_sec: int, stale_sec: int) -> str:
    if age_sec is None:
        return "red"
    if age_sec <= ok_sec:
        return "green"
    if age_sec <= stale_sec:
        return "yellow"
    return "red"


def agent_cassa_status(db: Optional[Session] = None) -> Dict[str, Any]:
    """Semaforo agent cassa: green operativo, yellow comunicazione, red fermo."""
    ok_sec = max(60, int(os.getenv("EASYRETAIL_AGENT_OK_SEC", str(_DEFAULT_OK_SEC)) or _DEFAULT_OK_SEC))
    stale_sec = max(
        ok_sec + 60,
        int(os.getenv("EASYRETAIL_AGENT_STALE_SEC", str(_DEFAULT_STALE_SEC)) or _DEFAULT_STALE_SEC),
    )

    hb = read_agent_heartbeat()
    last_hb = _parse_iso(hb.get("last_agent_at"))
    last_receipt = _latest_receipt_created_at(db)
    meta = hb.get("meta") if isinstance(hb.get("meta"), dict) else {}
    heartbeat_model_id = _normalize_model_id((meta or {}).get("model_id"))

    # Contatto = heartbeat file, altrimenti fallback su ultimo scontrino inserito (agent vecchio).
    last_contact = last_hb or last_receipt
    contact_source = "heartbeat" if last_hb else ("receipt" if last_receipt else None)

    now = datetime.now(timezone.utc)
    age_sec: Optional[float] = None
    if last_contact is not None:
        age_sec = max(0.0, (now - last_contact).total_seconds())

    light = resolve_agent_light(age_sec=age_sec, ok_sec=ok_sec, stale_sec=stale_sec)
    labels = {
        "green": "Operativo — agent cassa attivo",
        "yellow": "In attesa / problemi di comunicazione cassa ↔ ATLAS",
        "red": "Fermo — agent non contatta ATLAS (PC cassa spento o agent fermo)",
    }

    last_by_model_raw = hb.get("last_by_model") if isinstance(hb.get("last_by_model"), dict) else {}
    last_by_model = []
    for mid, slot in (last_by_model_raw or {}).items():
        if not isinstance(slot, dict):
            continue
        at = _parse_iso(slot.get("at"))
        age = int(max(0.0, (now - at).total_seconds())) if at else None
        last_by_model.append(
            {
                "model_id": mid,
                "label": slot.get("label") or _MODEL_LABELS.get(mid, mid),
                "at": at.isoformat() if at else None,
                "source": slot.get("source"),
                "age_sec": age,
                "light": resolve_agent_light(age_sec=float(age) if age is not None else None, ok_sec=ok_sec, stale_sec=stale_sec),
            }
        )
    last_by_model.sort(key=lambda r: r.get("at") or "", reverse=True)

    return {
        "agent_light": light,
        "agent_label": labels[light],
        "last_agent_at": last_contact.isoformat() if last_contact else None,
        "last_heartbeat_at": last_hb.isoformat() if last_hb else None,
        "last_receipt_created_at": last_receipt.isoformat() if last_receipt else None,
        "contact_source": contact_source,
        "age_sec": int(age_sec) if age_sec is not None else None,
        "ok_sec": ok_sec,
        "stale_sec": stale_sec,
        "heartbeat_source": hb.get("source"),
        "heartbeat_model_id": heartbeat_model_id,
        "heartbeat_model_label": _MODEL_LABELS.get(heartbeat_model_id or "", None),
        "last_by_model": last_by_model,
        "last_receipt_by_model": _last_receipt_by_model(db),
    }
