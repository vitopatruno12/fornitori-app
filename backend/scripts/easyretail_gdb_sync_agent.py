#!/usr/bin/env python3
"""Agent sync EasyRetail GDB → ATLAS (da eseguire sul PC cassa).

Legge scontrini dal database Firebird EasyRetail e invia ad ATLAS anche
la ripartizione contanti vs carta/POS quando disponibile nel GDB.

Sincronizza:
  - VEN = scontrini fiscali (incasso / chiusura)
  - VEA = vendite non fiscali salvate (preventivo operativo; fuori chiusura)

Esempio (Task Scheduler ogni 3 minuti):
  python easyretail_gdb_sync_agent.py

Probe flusso pagamenti (solo diagnostica, senza invio):
  python easyretail_gdb_sync_agent.py --probe

Variabili (o file .env accanto allo script):
  ATLAS_API_BASE=https://www.atlass.it/api
  EASYRETAIL_SYNC_TOKEN=...          # stesso token sul server
  EASYRETAIL_GDB_PATH=C:\\EasyRetail\\DBase\\DBRETAIL.GDB
  EASYRETAIL_FBCLIENT=C:\\EasyRetail\\DBase\\fbclient.dll
  EASYRETAIL_MODEL_ID=model-2        # obbligatorio Mediazione: model-2=Abba, model-4=Zanardelli
  EASYRETAIL_NUMEROPOS=1             # opzionale; default da MODEL_ID (Abba=1, Zanardelli=2)
  EASYRETAIL_STORE_FILTER=...        # opzionale: solo certe casse/POS (es. codice Abba)
  EASYRETAIL_GDB_LOOKBACK_HOURS=48
  EASYRETAIL_GDB_USER=SYSDBA
  EASYRETAIL_GDB_PASSWORD=masterkey
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Root = cartella che contiene `app/`
# - repo: backend/scripts/agent.py → backend/
# - PC cassa flat: C:\AtlasSync\agent.py → C:\AtlasSync\ (con app\ accanto)
_HERE = Path(__file__).resolve().parent
if (_HERE / "app").is_dir():
    ROOT = _HERE
elif (_HERE.parent / "app").is_dir():
    ROOT = _HERE.parent
else:
    ROOT = _HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_dotenv():
    for p in (Path(__file__).with_name(".env"), ROOT / ".env", ROOT / "app" / ".." / ".env"):
        p = p.resolve()
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def _serialize_receipt(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if k == "receipt_at" and isinstance(v, datetime):
            out[k] = v.astimezone(timezone.utc).isoformat()
        elif k in ("amount_eur", "cash_amount_eur", "card_amount_eur") and v is not None:
            out[k] = float(v)
        else:
            out[k] = v
    return out


def run_probe() -> int:
    print("PROBE: avvio…", flush=True)
    print(f"PROBE: script={Path(__file__).resolve()}", flush=True)
    print(f"PROBE: root={ROOT}", flush=True)

    try:
        from app.services.easyretail_gdb_service import gdb_config_from_env, probe_gdb
    except Exception as e:
        print(f"ERRORE import: {e}", file=sys.stderr, flush=True)
        return 2

    cfg = gdb_config_from_env()
    dsn = (os.getenv("EASYRETAIL_GDB_PATH") or os.getenv("EASYRETAIL_GDB_DSN") or cfg.get("dsn") or "").strip()
    if not dsn:
        print("ERRORE: imposta EASYRETAIL_GDB_PATH", file=sys.stderr, flush=True)
        return 2

    print(f"PROBE: connessione a {dsn} …", flush=True)
    print("(puo richiedere 10-60s se EasyRetail tiene aperto il GDB)", flush=True)
    try:
        result = probe_gdb(
            dsn,
            user=os.getenv("EASYRETAIL_GDB_USER", "SYSDBA") or "SYSDBA",
            password=os.getenv("EASYRETAIL_GDB_PASSWORD", "masterkey") or "masterkey",
            fbclient=(os.getenv("EASYRETAIL_FBCLIENT") or None),
            charset=os.getenv("EASYRETAIL_GDB_CHARSET", "WIN1252") or "WIN1252",
        )
    except Exception as e:
        print(f"ERRORE probe: {e}", file=sys.stderr, flush=True)
        return 1

    print("PROBE: ok, stampo risultato…", flush=True)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str), flush=True)
    print(f"\nagent_schema_version: {result.get('agent_schema_version')}", flush=True)
    schema = (result.get("payment_schema") or {})
    mode = schema.get("mode") or "unknown"
    print(f"\nFlusso pagamenti rilevato: {mode}", flush=True)
    if mode == "receipt_columns":
        print("Colonne importo pagamento su scontrini:", schema.get("receipt_payment_columns"), flush=True)
    elif mode == "payment_lines":
        lines = schema.get("payment_lines") or {}
        lookup = schema.get("payment_lookup") or {}
        print(
            f"Tabella righe pagamento: {lines.get('table')} "
            f"(link={lines.get('link_col')}, tipo={lines.get('type_col')}, importo={lines.get('amount_col')})",
            flush=True,
        )
        if lookup:
            print(
                f"Lookup forme: {lookup.get('table')} "
                f"({lookup.get('id_col')}→{lookup.get('desc_col')})",
                flush=True,
            )
        sample = result.get("payment_lookup_sample") or {}
        if sample and "_error" not in sample:
            print("Esempi forme pagamento:", sample, flush=True)
    elif mode == "receipt_payment_ref":
        lookup = schema.get("payment_lookup") or {}
        cols = schema.get("receipt_payment_columns") or {}
        print(
            f"Codice pagamento sullo scontrino ({cols.get('payment_type')}) "
            f"→ lookup {lookup.get('table')} ({lookup.get('id_col')}→{lookup.get('desc_col')})",
            flush=True,
        )
        sample = result.get("payment_lookup_sample") or {}
        if sample and "_error" not in sample:
            print("Esempi forme pagamento:", sample, flush=True)
    elif mode == "receipt_payment_code":
        cols = schema.get("receipt_payment_columns") or {}
        print(
            f"Trovato codice pagamento ({cols.get('payment_type')}) ma nessuna tabella lookup. "
            f"Tabelle correlate: {result.get('payment_related_tables') or []}",
            flush=True,
        )
    else:
        print("ATTENZIONE: pagamenti non mappati automaticamente — verifica tabelle nel GDB.", flush=True)
        related = result.get("payment_related_tables") or []
        if related:
            print("Tabelle correlate trovate:", related, flush=True)

    debug = result.get("payment_debug") or {}
    if debug:
        print("\n--- payment_debug ---", flush=True)
        overlap = debug.get("overlap_on_sample")
        if overlap:
            print(
                f"Overlap sample: matched={overlap.get('matched')}/{overlap.get('sample_size')} "
                f"with_payments={overlap.get('with_payments')}",
                flush=True,
            )
        dist = debug.get("receipt_payment_type_dist")
        if dist:
            print(f"Distribuzione NUMEROFORMAPAGAMENTO (ultimi 500): {dist}", flush=True)
        if debug.get("payment_lines_count") is not None:
            print(f"Righe in tabella pagamenti: {debug.get('payment_lines_count')}", flush=True)
        if debug.get("join_sample"):
            print("Join sample (movimento / forma_testata / importo_riga / forma_riga):", flush=True)
            for row in debug["join_sample"][:8]:
                print(" ", row, flush=True)
        if debug.get("pagamenti_overlap") is not None:
            print(
                f"PAGAMENTI overlap: matched_movimenti={debug.get('pagamenti_overlap_matched')} "
                f"righe={len(debug.get('pagamenti_overlap') or [])}",
                flush=True,
            )
            for row in (debug.get("pagamenti_overlap") or [])[:8]:
                print(" ", row, flush=True)
        if debug.get("pagamenti_sample"):
            print("PAGAMENTI sample recenti:", flush=True)
            for row in (debug.get("pagamenti_sample") or [])[:5]:
                print(" ", row, flush=True)
        for err_key in (
            "overlap_error",
            "join_sample_error",
            "payment_lines_sample_error",
            "receipt_sample_error",
            "_error",
        ):
            if debug.get(err_key):
                print(f"{err_key}: {debug.get(err_key)}", flush=True)
    else:
        print("\n(nessun payment_debug — ricopia anche app\\services\\easyretail_gdb_service.py)", flush=True)
    return 0


def _post_ingest(api: str, token: str, model_id: str | None, receipts: list[dict]) -> str:
    payload = {
        "model_id": model_id,
        "receipts": receipts,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{api}/pos-receipts/ingest",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Atlas-Sync-Token": token,
            "User-Agent": "atlas-easyretail-gdb-agent/1.4",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _post_agent_ping(api: str, token: str, model_id: str | None = None) -> str:
    payload = {"model_id": model_id} if model_id else {}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{api}/pos-receipts/agent-ping",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Atlas-Sync-Token": token,
            "User-Agent": "atlas-easyretail-gdb-agent/1.4",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _post_cassetto_daily(api: str, token: str, model_id: str | None, days: list[dict]) -> str:
    payload = {"model_id": model_id, "days": days}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{api}/pos-receipts/cassetto-daily",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Atlas-Sync-Token": token,
            "User-Agent": "atlas-easyretail-gdb-agent/1.4",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read().decode("utf-8", errors="replace")


_SHARED_GDB_MODELS = {
    "model-2": "1",  # Abba · Mediazione (GDB condiviso)
    "model-4": "2",  # Zanardelli · Mediazione (GDB condiviso)
}


def _resolve_numeropos(model_id: str | None, store_filter: tuple[str, ...]) -> str | None:
    """Cassa EasyRetail (NUMEROPOS) per allineare la lettura operatore.

    - Zanardelli/Abba: obbligatorio (stesso GDB condiviso).
    - Via Lattea: nessuna filtro (GDB a cassa unica; NUMEROPOS storico inaffidabile).
    - EASYRETAIL_NUMEROPOS=all|none|* → nessun filtro (vietato su Abba/Zanardelli).
    """
    mid = (model_id or "").strip()
    env = (os.getenv("EASYRETAIL_NUMEROPOS") or "").strip()
    if env.lower() in ("all", "none", "*", "-"):
        if mid in _SHARED_GDB_MODELS:
            # Mai «tutti i cassetti» su GDB Mediazione: MIWA di Z finirebbe anche su Abba.
            print(
                f"CASSETTO/LETTURA: EASYRETAIL_NUMEROPOS={env} ignorato per {mid} "
                f"(uso cassa {_SHARED_GDB_MODELS[mid]})",
                flush=True,
            )
            return _SHARED_GDB_MODELS[mid]
        return None
    if env:
        return env
    for p in store_filter:
        if p.isdigit():
            return p
    if mid == "model-3":
        return None  # Via Lattea: non filtrare
    return _SHARED_GDB_MODELS.get(mid)


def _require_shared_gdb_numeropos(model_id: str | None, numeropos: str | None, *, what: str) -> bool:
    """True se si può procedere. Su Abba/Zanardelli senza NUMEROPOS → stop."""
    mid = (model_id or "").strip()
    if mid in _SHARED_GDB_MODELS and not numeropos:
        print(
            f"{what}: STOP model={mid} senza NUMEROPOS "
            f"(imposta EASYRETAIL_MODEL_ID={mid} o EASYRETAIL_NUMEROPOS="
            f"{_SHARED_GDB_MODELS[mid]}). Evito di mischiare i cassetti Mediazione.",
            file=sys.stderr,
            flush=True,
        )
        return False
    return True


def _post_lettura_daily(api: str, token: str, model_id: str | None, days: list[dict]) -> str:
    payload = {"model_id": model_id, "days": days}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{api}/pos-receipts/lettura-daily",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Atlas-Sync-Token": token,
            "User-Agent": "atlas-easyretail-gdb-agent/1.5",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _sync_lettura(
    api: str,
    token: str,
    model_id: str | None,
    dsn: str,
    lookback_hours: int,
    store_filter: tuple[str, ...],
) -> None:
    """Somma PAGAMENTI = totali lettura operatore → Prima Nota."""
    from datetime import date, timedelta

    from app.services.easyretail_gdb_service import fetch_lettura_operatore_daily

    # Finestra corta: chiusura automatica degli ultimi giorni (veloce, ogni 3 min).
    days_back = max(1, min(5, (int(lookback_hours) + 23) // 24))
    today = date.today()
    date_from = today - timedelta(days=days_back)
    numeropos = _resolve_numeropos(model_id, store_filter)
    if not _require_shared_gdb_numeropos(model_id, numeropos, what="LETTURA"):
        return
    print(
        f"LETTURA: {date_from}…{today} model={model_id} "
        f"NUMEROPOS={numeropos if numeropos is not None else 'ALL'}",
        flush=True,
    )
    rows, meta = fetch_lettura_operatore_daily(
        dsn,
        user=os.getenv("EASYRETAIL_GDB_USER", "SYSDBA") or "SYSDBA",
        password=os.getenv("EASYRETAIL_GDB_PASSWORD", "masterkey") or "masterkey",
        fbclient=(os.getenv("EASYRETAIL_FBCLIENT") or None),
        charset=os.getenv("EASYRETAIL_GDB_CHARSET", "WIN1252") or "WIN1252",
        date_from=date_from,
        date_to=today,
        numeropos=numeropos,
    )
    if not meta.get("ok"):
        print(f"LETTURA: skip ({meta.get('error')})", flush=True)
        return
    if not rows:
        print(f"LETTURA: nessun pagamento in {days_back}g (ok)", flush=True)
        return
    body = _post_lettura_daily(api, token, model_id, rows)
    print(
        f"LETTURA AUTO: days={len(rows)} "
        f"contanti={sum(float(r.get('contanti') or 0) for r in rows):.2f} "
        f"pos={sum(float(r.get('pos') or 0) for r in rows):.2f} "
        f"nc={sum(float(r.get('nc') or 0) for r in rows):.2f} "
        f"fatture={sum(float(r.get('fatture') or 0) for r in rows):.2f} → {body}",
        flush=True,
    )


def _pad_cassetto_days(
    rows: list[dict],
    *,
    date_from,
    date_to,
) -> list[dict]:
    """Copre ogni giorno del periodo: i giorni vuoti azzerano dati sbagliati già su Atlas."""
    from datetime import timedelta

    by_day = {str(r.get("day") or "")[:10]: r for r in rows if r.get("day")}
    out: list[dict] = []
    cur = date_from
    while cur <= date_to:
        key = cur.isoformat()
        if key in by_day:
            out.append(by_day[key])
        else:
            out.append(
                {
                    "day": key,
                    "amount_uscita": 0.0,
                    "amount_net": 0.0,
                    "count": 0,
                    "causali": [],
                    "operazioni": [],
                }
            )
        cur += timedelta(days=1)
    return out


def _sync_cassetto(
    api: str,
    token: str,
    model_id: str | None,
    dsn: str,
    lookback_hours: int,
    store_filter: tuple[str, ...] = (),
    *,
    date_from_override=None,
    date_to_override=None,
) -> None:
    """Legge MOVIMENTICASSETTIT e invia i totali giornalieri ad ATLAS.

    Abba e Zanardelli condividono il GDB: si tiene solo NUMEROPOS del locale
    (1 Abba, 2 Zanardelli). Via Lattea non filtra.
    """
    from datetime import date, timedelta

    from app.services.easyretail_gdb_service import fetch_cassetto_daily

    numeropos = _resolve_numeropos(model_id, store_filter)
    if not _require_shared_gdb_numeropos(model_id, numeropos, what="CASSETTO"):
        return
    today = date_to_override or date.today()
    if date_from_override is not None:
        date_from = date_from_override
    elif numeropos:
        # Mediazione (Abba/Zanardelli): riscrivi sempre dal 1 ottobre 2026 in poi
        oct1 = date(2026, 10, 1)
        date_from = oct1 if today >= oct1 else today - timedelta(days=20)
    else:
        days_back = max(1, min(14, (int(lookback_hours) + 23) // 24))
        date_from = today - timedelta(days=days_back)
    if date_from > today:
        date_from = today
    print(
        f"CASSETTO: lettura {date_from}…{today} model={model_id} "
        f"NUMEROPOS={numeropos or 'ALL'}",
        flush=True,
    )
    rows, meta = fetch_cassetto_daily(
        dsn,
        user=os.getenv("EASYRETAIL_GDB_USER", "SYSDBA") or "SYSDBA",
        password=os.getenv("EASYRETAIL_GDB_PASSWORD", "masterkey") or "masterkey",
        fbclient=(os.getenv("EASYRETAIL_FBCLIENT") or None),
        charset=os.getenv("EASYRETAIL_GDB_CHARSET", "WIN1252") or "WIN1252",
        date_from=date_from,
        date_to=today,
        numeropos=numeropos,
    )
    if not meta.get("ok"):
        print(f"CASSETTO: skip ({meta.get('error')})", flush=True)
        return
    # Sempre una riga per giorno: i giorni a zero cancellano MIWA/operazioni dell'altro locale.
    rows = _pad_cassetto_days(rows or [], date_from=date_from, date_to=today)
    body = _post_cassetto_daily(api, token, model_id, rows)
    tot = sum(float(r.get("amount_uscita") or 0) for r in rows)
    print(
        f"CASSETTO: days={len(rows)} uscita_tot={tot:.2f} "
        f"col={meta.get('store_col')} skipped_other={meta.get('skipped_other_pos')} → {body}",
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync EasyRetail GDB → ATLAS")
    parser.add_argument("--probe", action="store_true", help="Solo diagnostica flusso pagamenti (no invio API)")
    parser.add_argument(
        "--repair-cassetto-from",
        default="",
        help="Solo cassetto: riparte da questa data (YYYY-MM-DD), es. 2026-10-01",
    )
    parser.add_argument(
        "--repair-cassetto-to",
        default="",
        help="Solo cassetto: fino a questa data (default oggi)",
    )
    args = parser.parse_args()

    print(f"AtlasSync agent start argv={sys.argv}", flush=True)
    _load_dotenv()
    if args.probe:
        return run_probe()

    repair_from = (args.repair_cassetto_from or "").strip()
    repair_to = (args.repair_cassetto_to or "").strip()
    if repair_from or repair_to:
        from datetime import date as date_cls

        api = (os.getenv("ATLAS_API_BASE") or "https://www.atlass.it/api").rstrip("/")
        token = (os.getenv("EASYRETAIL_SYNC_TOKEN") or os.getenv("POS_RECEIPTS_SYNC_TOKEN") or "").strip()
        dsn = (os.getenv("EASYRETAIL_GDB_PATH") or os.getenv("EASYRETAIL_GDB_DSN") or "").strip()
        if not dsn or not token:
            print("ERRORE: servono EASYRETAIL_GDB_PATH e EASYRETAIL_SYNC_TOKEN", file=sys.stderr)
            return 2
        model_id = (os.getenv("EASYRETAIL_MODEL_ID") or "").strip() or None
        store_filter = tuple(
            p.strip()
            for p in (os.getenv("EASYRETAIL_STORE_FILTER") or "").split(",")
            if p.strip()
        )
        try:
            d_from = date_cls.fromisoformat(repair_from) if repair_from else date_cls(2026, 10, 1)
            d_to = date_cls.fromisoformat(repair_to) if repair_to else date_cls.today()
        except ValueError as exc:
            print(f"ERRORE date: {exc}", file=sys.stderr)
            return 2
        print(f"REPAIR CASSETTO {d_from}…{d_to} model={model_id}", flush=True)
        try:
            _sync_cassetto(
                api,
                token,
                model_id,
                dsn,
                lookback_hours=24,
                store_filter=store_filter,
                date_from_override=d_from,
                date_to_override=d_to,
            )
            return 0
        except Exception as e:
            print(f"CASSETTO REPAIR ERRORE: {e}", file=sys.stderr, flush=True)
            return 1

    api = (os.getenv("ATLAS_API_BASE") or "https://www.atlass.it/api").rstrip("/")
    token = (os.getenv("EASYRETAIL_SYNC_TOKEN") or os.getenv("POS_RECEIPTS_SYNC_TOKEN") or "").strip()
    dsn = (os.getenv("EASYRETAIL_GDB_PATH") or os.getenv("EASYRETAIL_GDB_DSN") or "").strip()
    if not dsn:
        print("ERRORE: imposta EASYRETAIL_GDB_PATH (es. C:\\EasyRetail\\DBase\\DBRETAIL.GDB)", file=sys.stderr)
        return 2
    if not token:
        print("ERRORE: imposta EASYRETAIL_SYNC_TOKEN (stesso valore sul server ATLAS)", file=sys.stderr)
        return 2

    from app.services.easyretail_gdb_service import fetch_receipts_from_gdb

    lookback = int(os.getenv("EASYRETAIL_GDB_LOOKBACK_HOURS", "48") or "48")
    model_id = (os.getenv("EASYRETAIL_MODEL_ID") or "").strip() or None
    store_filter = tuple(
        p.strip()
        for p in (os.getenv("EASYRETAIL_STORE_FILTER") or "").split(",")
        if p.strip()
    )
    # nginx default ~1MB: batch piccoli evitano 413
    batch_size = max(50, int(os.getenv("EASYRETAIL_INGEST_BATCH_SIZE", "200") or "200"))
    filt = f" store_filter={list(store_filter)}" if store_filter else ""
    print(f"SYNC: lettura GDB lookback={lookback}h model={model_id}{filt} …", flush=True)
    rows, meta = fetch_receipts_from_gdb(
        dsn=dsn,
        user=os.getenv("EASYRETAIL_GDB_USER", "SYSDBA") or "SYSDBA",
        password=os.getenv("EASYRETAIL_GDB_PASSWORD", "masterkey") or "masterkey",
        fbclient=(os.getenv("EASYRETAIL_FBCLIENT") or None),
        charset=os.getenv("EASYRETAIL_GDB_CHARSET", "WIN1252") or "WIN1252",
        lookback_hours=lookback,
        default_model_id=model_id,
        store_filter=store_filter,
    )

    if meta.get("store_counts"):
        print(f"store_col={meta.get('store_column')} counts={meta.get('store_counts')}", flush=True)
        if meta.get("skipped_store"):
            print(f"skipped_store={meta.get('skipped_store')} (filtro attivo)", flush=True)

    serialized = [_serialize_receipt(r) for r in rows]
    try:
        if not serialized:
            ping_body = _post_agent_ping(api, token, model_id)
            print(
                f"OK fetched=0 with_payment=0 model={model_id} "
                f"mode={(meta.get('payment_schema') or {}).get('mode')} "
                f"table={meta.get('table')} (nessuno scontrino) ping={ping_body}",
                flush=True,
            )
        else:
            total_batches = (len(serialized) + batch_size - 1) // batch_size
            for i in range(0, len(serialized), batch_size):
                chunk = serialized[i : i + batch_size]
                batch_no = i // batch_size + 1
                body = _post_ingest(api, token, model_id, chunk)
                print(f"batch {batch_no}/{total_batches} sent={len(chunk)} → {body}", flush=True)
            print(
                f"OK fetched={meta.get('fetched')} "
                f"with_payment={meta.get('with_payment_type', 0)} "
                f"preventivi={meta.get('preventivo_non_fiscal', 0)} "
                f"vea={meta.get('vea_non_fiscal', 0)} "
                f"fatture={meta.get('fattura_count', 0)} "
                f"mode={(meta.get('payment_schema') or {}).get('mode')} "
                f"matched={(meta.get('payment_schema') or {}).get('payment_lines_matched')} "
                f"table={meta.get('table')} batches={total_batches}",
                flush=True,
            )
        # Lettura operatore (CONTANTI/POS/FATTURE come la carta) + cassetto
        try:
            _sync_lettura(api, token, model_id, dsn, lookback, store_filter)
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            print(f"LETTURA HTTP {e.code}: {err}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"LETTURA ERRORE: {e}", file=sys.stderr, flush=True)
        try:
            _sync_cassetto(api, token, model_id, dsn, lookback, store_filter)
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            print(f"CASSETTO HTTP {e.code}: {err}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"CASSETTO ERRORE: {e}", file=sys.stderr, flush=True)
        return 0
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")
        print(f"HTTP {e.code}: {err}", file=sys.stderr, flush=True)
        return 1
    except Exception as e:
        print(f"ERRORE: {e}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
