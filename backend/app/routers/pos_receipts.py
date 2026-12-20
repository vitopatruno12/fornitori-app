import hmac
import os
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..services import pos_receipts_service

router = APIRouter(prefix="/pos-receipts", tags=["pos-receipts"])


def _sync_token_ok(provided: Optional[str]) -> bool:
    expected = (os.getenv("EASYRETAIL_SYNC_TOKEN") or os.getenv("POS_RECEIPTS_SYNC_TOKEN") or "").strip()
    if not expected:
        # Dev: allow without token if explicitly enabled
        return (os.getenv("EASYRETAIL_SYNC_ALLOW_OPEN") or "").strip().lower() in ("1", "true", "yes")
    if not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected)


def _require_sync_token(x_atlas_sync_token: Optional[str] = Header(None, alias="X-Atlas-Sync-Token")):
    if not _sync_token_ok(x_atlas_sync_token):
        raise HTTPException(
            status_code=401,
            detail="Token sync mancante o non valido (header X-Atlas-Sync-Token / EASYRETAIL_SYNC_TOKEN)",
        )


def _require_sync_token_or_server_gdb(x_atlas_sync_token: Optional[str] = Header(None, alias="X-Atlas-Sync-Token")):
    """Ingest richiede token; sync-gdb sul server abilitato può partire senza header."""
    if _sync_token_ok(x_atlas_sync_token):
        return
    from ..services.easyretail_gdb_service import gdb_config_from_env

    cfg = gdb_config_from_env()
    if cfg.get("enabled") and cfg.get("dsn"):
        return
    raise HTTPException(
        status_code=401,
        detail="Token sync mancante o sync GDB server non abilitata",
    )


@router.get("/stats")
def pos_receipts_stats(db: Session = Depends(get_db)):
    return pos_receipts_service.pos_receipt_stats(db)


@router.get("/payment-summary")
def pos_receipts_payment_summary(
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    model_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Incassi contanti vs carta/POS da scontrini sincronizzati."""
    return pos_receipts_service.payment_summary(
        db,
        date_from=date_from,
        date_to=date_to,
        model_id=(model_id or "").strip() or None,
    )


@router.get("/gdb-probe")
def probe_pos_gdb(
    dsn: Optional[str] = None,
    _: None = Depends(_require_sync_token_or_server_gdb),
):
    """Diagnostica flusso pagamenti nel database EasyRetail (PC cassa)."""
    from ..services import easyretail_gdb_service as gdb

    cfg = gdb.gdb_config_from_env()
    path = (dsn or cfg["dsn"] or "").strip()
    if not path:
        raise HTTPException(
            status_code=400,
            detail="Imposta EASYRETAIL_GDB_PATH sul PC cassa o passa dsn= nella query.",
        )
    try:
        return gdb.probe_gdb(
            path,
            user=cfg["user"],
            password=cfg["password"],
            fbclient=cfg.get("fbclient"),
            charset=cfg.get("charset") or "WIN1252",
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Probe GDB fallita: {e}") from e


@router.get("/template.csv")
def pos_receipts_template():
    return PlainTextResponse(
        pos_receipts_service.csv_template(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="easyretail_scontrini_template.csv"'},
    )


@router.post("/import-csv")
async def import_pos_receipts_csv(
    file: UploadFile = File(..., description="CSV/TSV export scontrini EasyRetail"),
    model_id: Optional[str] = Form(None, description="model-1|model-2|model-3 se il CSV non ha colonna negozio"),
    db: Session = Depends(get_db),
):
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="File vuoto")
    name = file.filename or "scontrini.csv"
    if not name.lower().endswith((".csv", ".tsv", ".txt")):
        raise HTTPException(status_code=400, detail="Carica un file CSV/TSV (esporta da EasyRetail)")
    try:
        return pos_receipts_service.import_csv_bytes(
            db,
            raw,
            default_model_id=(model_id or "").strip() or None,
            filename=name,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Import fallito: {e}") from e


class IngestBody(BaseModel):
    receipts: List[Dict[str, Any]] = Field(default_factory=list)
    model_id: Optional[str] = None


class CassettoOperazioneBody(BaseModel):
    ora: str = ""
    verso: str = ""
    importo: float = 0
    testo: str = ""


class CassettoDayBody(BaseModel):
    day: str
    amount_uscita: float = 0
    amount_net: float = 0
    count: int = 0
    causali: List[str] = Field(default_factory=list)
    operazioni: List[CassettoOperazioneBody] = Field(default_factory=list)


class CassettoIngestBody(BaseModel):
    model_id: Optional[str] = None
    activity: Optional[str] = None
    days: List[CassettoDayBody] = Field(default_factory=list)


class LetturaDayBody(BaseModel):
    day: str
    contanti: float = 0
    bancomat: float = 0
    pos: float = 0
    fatture: float = 0
    nc: float = 0
    sconto: float = 0
    incasso: float = 0
    docs: int = 0


class LetturaIngestBody(BaseModel):
    model_id: Optional[str] = None
    activity: Optional[str] = None
    days: List[LetturaDayBody] = Field(default_factory=list)


class SyncGdbBody(BaseModel):
    dsn: Optional[str] = None
    model_id: Optional[str] = None
    lookback_hours: Optional[int] = None


class PurgeModelBody(BaseModel):
    model_id: str = Field(..., description="model-1|model-2|model-3 da eliminare")
    confirm: str = Field(..., description='Deve essere esattamente "DELETE"')


@router.post("/ingest")
def ingest_pos_receipts(
    body: IngestBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_sync_token),
):
    """Riceve scontrini dall'agent GDB sul PC cassa (JSON)."""
    from ..services import agent_cassa_status as agent_status

    items = list(body.receipts or [])
    # L'agent sul PC cassa conosce il locale: forza sempre model_id del payload
    # (evita che NUMEROPOS=4 finisca su model-4 Zanardelli).
    if body.model_id:
        mid = str(body.model_id).strip()
        for it in items:
            if isinstance(it, dict):
                it["model_id"] = mid
    try:
        result = pos_receipts_service.ingest_receipt_dicts(db, items)
        mid = str(body.model_id or "").strip()
        if mid:
            from ..services.paper_closing_overrides import (
                activity_for_model_id,
                activity_has_zero_automatic_nc,
                apply_automatic_realign,
            )

            act = activity_for_model_id(mid)
            if act and activity_has_zero_automatic_nc(act):
                try:
                    result["realigned"] = apply_automatic_realign(
                        db,
                        activity=act,
                        model_id=mid,
                    )
                except Exception:
                    result["realigned"] = {"ok": False}
        agent_status.touch_agent_heartbeat(
            source="ingest",
            meta={"parsed": result.get("parsed"), "model_id": body.model_id},
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Ingest fallito: {e}") from e


class AgentPingBody(BaseModel):
    model_id: Optional[str] = None


@router.post("/agent-ping")
def pos_receipts_agent_ping(
    body: AgentPingBody = Body(default_factory=AgentPingBody),
    _: None = Depends(_require_sync_token),
):
    """Heartbeat agent PC cassa (anche senza scontrini nuovi)."""
    from ..services import agent_cassa_status as agent_status

    mid = (body.model_id or "").strip() or None
    payload = agent_status.touch_agent_heartbeat(
        source="agent-ping",
        meta={"model_id": mid} if mid else {},
    )
    return {"ok": True, **payload}


@router.post("/cassetto-daily")
def ingest_cassetto_daily(
    body: CassettoIngestBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_sync_token),
):
    """Riceve totali giornalieri movimento cassetto dall'agent (→ Prima Nota)."""
    from datetime import date as date_cls

    from ..services import agent_cassa_status as agent_status
    from ..services import cash_closing_sync, cassetto_daily_store
    from ..services.paper_closing_overrides import activity_for_model_id

    if not body.days:
        return {"ok": True, "saved": 0, "sync": None}
    try:
        saved = cassetto_daily_store.upsert_cassetto_days(
            model_id=body.model_id,
            activity=body.activity,
            days=[d.model_dump() if hasattr(d, "model_dump") else d.dict() for d in body.days],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    days: List[date] = []
    for d in body.days:
        try:
            days.append(date_cls.fromisoformat(str(d.day)[:10]))
        except ValueError:
            continue
    act = (body.activity or "").strip() or activity_for_model_id(body.model_id)
    sync = None
    if days and act:
        try:
            sync = cash_closing_sync.upsert_cassetto_auto_entries(
                db,
                activity=act,
                days=days,
            )
        except Exception as exc:
            sync = {"ok": False, "error": str(exc)}
    agent_status.touch_agent_heartbeat(
        source="cassetto-daily",
        meta={"saved": saved.get("saved"), "model_id": body.model_id},
    )
    return {"ok": True, **saved, "sync": sync}


@router.post("/lettura-daily")
def ingest_lettura_daily(
    body: LetturaIngestBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_sync_token),
):
    """Riceve totali lettura operatore (PAGAMENTI per forma) → paper_closing + Prima Nota."""
    from datetime import date as date_cls

    from ..services import agent_cassa_status as agent_status
    from ..services import cash_closing_sync, paper_closing_overrides
    from ..services.paper_closing_overrides import activity_for_model_id

    if not body.days:
        return {"ok": True, "saved": 0, "sync": None}

    act = (body.activity or "").strip() or activity_for_model_id(body.model_id)
    if not act:
        raise HTTPException(status_code=400, detail="model_id / activity obbligatorio")

    saved = 0
    force_days: List[date] = []
    for raw in body.days:
        d = raw.model_dump() if hasattr(raw, "model_dump") else raw.dict()
        try:
            day = date_cls.fromisoformat(str(d.get("day") or "")[:10])
        except ValueError:
            continue
        # Seed e correzioni fatte con «Salva lettura» non vanno riscritti dal GDB.
        if paper_closing_overrides.is_seed_paper_day(act, day) or paper_closing_overrides.is_operator_locked(act, day):
            force_days.append(day)
            saved += 1
            continue
        # CONTANTI/POS/FATTURE = scontrini già in Atlas. NC resta quella della cassa,
        # tranne quando arriva 0 e gli scontrini hanno preventivi.
        # clamp: se GDB ha ancora doppi (BIL/specchio) e gli scontrini non ci sono ancora.
        contanti = d.get("contanti")
        pos = d.get("pos")
        nc = d.get("nc")
        fatture = d.get("fatture")
        try:
            from ..services.pos_receipts_service import load_pos_daily_incasso

            model_id = (body.model_id or "").strip()
            if not model_id:
                model_id = next(
                    (
                        mid
                        for mid, slug in paper_closing_overrides.MODEL_ID_TO_ACTIVITY.items()
                        if slug == act
                    ),
                    "",
                )
            raw_split = load_pos_daily_incasso(
                db,
                date_from=day,
                date_to=day,
                model_id=model_id or None,
                apply_paper=False,
            )
            hit = raw_split.get(day) or {}
            before_c, before_p = contanti, pos
            contanti, pos = paper_closing_overrides.clamp_inflated_lettura(
                contanti,
                pos,
                cash=hit.get("cash_eur"),
                card=hit.get("card_eur"),
            )
            aligned = paper_closing_overrides.align_automatic_lettura(
                contanti=contanti,
                pos=pos,
                nc=nc,
                fatture=fatture,
                receipt_hit=hit,
            )
            contanti = aligned["contanti"]
            pos = aligned["pos"]
            nc = aligned["nc"]
            fatture = aligned["fatture"]
            if str(contanti) != str(before_c) or str(pos) != str(before_p):
                print(
                    f"LETTURA-DAILY: allinea {act} {day} "
                    f"{before_c}/{before_p} → {contanti}/{pos}",
                    flush=True,
                )
        except Exception:
            pass
        paper_closing_overrides.upsert_paper_closing(
            act,
            day,
            contanti=contanti,
            pos=pos,
            fatture=fatture,
            nc=nc,
        )
        force_days.append(day)
        saved += 1

    sync = None
    realigned = None
    model_for_realign = (body.model_id or "").strip() or next(
        (
            mid
            for mid, slug in paper_closing_overrides.MODEL_ID_TO_ACTIVITY.items()
            if slug == act
        ),
        "",
    )
    if model_for_realign:
        try:
            realigned = paper_closing_overrides.apply_automatic_realign(
                db,
                activity=act,
                model_id=model_for_realign,
            )
            for raw_day in realigned.get("days") or []:
                try:
                    force_days.append(date_cls.fromisoformat(str(raw_day)[:10]))
                except ValueError:
                    continue
            force_days = sorted(set(force_days))
        except Exception as exc:
            realigned = {"ok": False, "error": str(exc)}
    if force_days:
        try:
            sync = cash_closing_sync.sync_daily_closings_to_prima_nota(
                db,
                activity=act,
                date_from=min(force_days),
                date_to=max(force_days),
                force_days=force_days,
            )
        except Exception as exc:
            sync = {"ok": False, "error": str(exc)}

    agent_status.touch_agent_heartbeat(
        source="lettura-daily",
        meta={"saved": saved, "model_id": body.model_id},
    )
    return {"ok": True, "activity": act, "saved": saved, "sync": sync, "realigned": realigned}


@router.post("/sync-gdb")
def sync_pos_receipts_from_gdb(
    body: SyncGdbBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_sync_token_or_server_gdb),
):
    """Sync diretta GDB→ATLAS (solo se il server vede il file Firebird)."""
    from ..services import agent_cassa_status as agent_status

    try:
        result = pos_receipts_service.sync_from_easyretail_gdb(
            db,
            dsn=(body.dsn or None),
            model_id=(body.model_id or None),
            lookback_hours=body.lookback_hours,
        )
        agent_status.touch_agent_heartbeat(
            source="server-gdb",
            meta={"parsed": result.get("parsed"), "model_id": body.model_id},
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Sync GDB fallita: {e}") from e


@router.get("/sync-status")
def pos_receipts_sync_status(db: Session = Depends(get_db)):
    from ..services import agent_cassa_status as agent_status
    from ..services import easyretail_gdb_service as gdb

    cfg = gdb.gdb_config_from_env()
    token_set = bool((os.getenv("EASYRETAIL_SYNC_TOKEN") or os.getenv("POS_RECEIPTS_SYNC_TOKEN") or "").strip())
    agent = agent_status.agent_cassa_status(db)
    return {
        "gdb_sync_enabled": cfg["enabled"],
        "gdb_dsn_configured": bool(cfg["dsn"]),
        "gdb_interval_sec": cfg["interval_sec"],
        "gdb_lookback_hours": cfg["lookback_hours"],
        "model_id": cfg.get("model_id"),
        "fbclient_resolved": gdb.resolve_fbclient(cfg.get("fbclient")),
        "sync_token_configured": token_set,
        "mode": "server-gdb" if cfg["enabled"] and cfg["dsn"] else "agent-push",
        **agent,
    }


@router.post("/purge-model")
def purge_pos_receipts_model(
    body: PurgeModelBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_sync_token),
):
    """Elimina scontrini di un model_id (cleanup import con model sbagliato)."""
    if (body.confirm or "").strip() != "DELETE":
        raise HTTPException(status_code=400, detail='confirm deve essere "DELETE"')
    try:
        return pos_receipts_service.purge_receipts_by_model(db, model_id=body.model_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Purge fallita: {e}") from e


class PurgeOverlapBody(BaseModel):
    confirm: str = Field(..., description='Deve essere esattamente "DELETE"')


@router.post("/purge-abba-zanardelli-overlap")
def purge_abba_zanardelli_overlap(
    body: PurgeOverlapBody,
    db: Session = Depends(get_db),
    _: None = Depends(_require_sync_token),
):
    """Elimina da model-2 gli scontrini già presenti su model-4 (GDB Abba condiviso)."""
    if (body.confirm or "").strip() != "DELETE":
        raise HTTPException(status_code=400, detail='confirm deve essere "DELETE"')
    try:
        return pos_receipts_service.purge_model2_overlap_with_model4(db)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Purge overlap fallita: {e}") from e
