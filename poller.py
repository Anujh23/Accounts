"""Background polling job — auto-posts Cashfree payments to CRM.

No webhook URL needed. Every POLL_INTERVAL_SECONDS this fetches today's
Cashfree payments for each product (ELI/NBL), matches them against the
CRM, and either posts to setCollection (AUTO_LIVE=1) or just logs the
payload (default — same dry-run idea as the dashboard).

State (processed cf_payment_ids + review queue entries) is persisted to
Postgres via db.py so it survives Render redeploys and worker recycles.

Ordering guarantee: a row is marked *processed* only AFTER its outcome
(a CRM post, a skip, or a review write) has succeeded. So if a review
write fails, the row is left un-finalized and retried on the next tick —
it is never silently dropped (the old bug behind "review entries not
updating")."""
import json
import os
import threading
import time
from datetime import date

from flask import Blueprint, jsonify, request

import core
import db

bp = Blueprint("poller", __name__)

POLL_INTERVAL = int(os.getenv("POLL_INTERVAL_SECONDS", "120"))  # 2 min default

_processed = set()  # cf_payment_ids handled in any tick (loaded from DB at start)
_processed_lock = threading.Lock()
_poller_started = False
_last_tick_at = 0.0
_last_tick_summary = {}


def _auto_live():
    return os.getenv("AUTO_LIVE", "").strip() == "1"


def _load_processed():
    """Hydrate the in-memory dedup set from Postgres on poller startup.
    If DB is unreachable we log it and start empty — the CRM's own UTR
    uniqueness check still prevents double-posting."""
    try:
        ids = db.load_processed()
        _processed.update(ids)
        print(f"[poller] loaded {len(_processed)} processed cf_payment_ids from DB")
    except Exception as e:
        print(f"[poller] FAILED to load processed from DB: {e}")


def _finalize(cf_id, product):
    """Mark a row terminally handled: add to the in-memory dedup set, then
    persist to poller_processed. A persist failure is non-fatal — the
    in-memory set stops a re-post this run, and the CRM's UTR uniqueness
    check stops double-posting after a worker recycle."""
    with _processed_lock:
        _processed.add(cf_id)
    try:
        db.mark_processed(cf_id, product)
    except Exception as e:
        print(f"[poller:{product}] FAILED to persist processed {cf_id}: {e}")


def _review(product, cf_id, reason, row, extras=None):
    """Write/refresh this payment's review entry. RAISES on DB failure so the
    caller does NOT finalize the row — it will be retried next tick rather
    than lost."""
    payload = {"row": row}
    if extras:
        payload.update(extras)
    db.log_review(product, reason, cf_id, payload)


def _process_row(product, row):
    """Match + decide + (maybe) post for one Cashfree row.
    Returns one of: 'posted', 'dry_run', 'review', 'skip_closed', 'skip_dup'.
    May raise (e.g. a DB write failure) — _poll_once catches it and leaves the
    row un-finalized so the next tick retries it."""
    cf_id = row.get("cf_payment_id")
    if not cf_id:
        return "review"
    if cf_id in _processed:
        return "skip_dup"

    mobile = (row.get("customer_phone") or "").strip()
    try:
        amount = float(row.get("order_amount"))
    except (TypeError, ValueError):
        _review(product, cf_id, "bad order_amount", row)
        _finalize(cf_id, product)
        return "review"
    if not mobile:
        _review(product, cf_id, "no mobile in CF row", row)
        _finalize(cf_id, product)
        return "review"

    crm = core.PRODUCTS[product]["crm"]
    s = core.get_session(product)
    try:
        lead = crm.get_latest_lead(s, mobile)
    except Exception as e:
        _review(product, cf_id, f"CRM lookup failed: {e}", row)
        _finalize(cf_id, product)
        return "review"

    if not lead:
        _review(product, cf_id, "no lead found in CRM", row)
        _finalize(cf_id, product)
        return "review"

    if lead.get("Status") in crm.CLOSED_STATUSES:
        # Already closed by someone — quiet skip, no review entry needed.
        _finalize(cf_id, product)
        return "skip_closed"

    try:
        info = crm.get_repay_info(s, lead["LeadID"])
    except Exception as e:
        _review(product, cf_id, f"profile fetch failed: {e}", row,
                extras={"leadID": lead.get("LeadID")})
        _finalize(cf_id, product)
        return "review"

    info.update(name=lead.get("Name", ""), status=lead.get("Status", ""),
                mobile=lead.get("Mobile", ""), product=product)

    ok, status, remark, reason = core.decide_action(
        amount, info.get("repay_amount"),
        info.get("no_of_days"), info.get("real_days"))
    if not ok:
        _review(product, cf_id, f"decide_action refused: {reason}", row,
                extras={"lead": info})
        _finalize(cf_id, product)
        return "review"

    payload = core.build_payload(product, amount, cf_id, info, status, remark)

    if not _auto_live():
        print(f"[poller:{product} DRY RUN] would POST setCollection for cf_payment_id={cf_id}:")
        print(json.dumps(payload, indent=2))
        _finalize(cf_id, product)
        return "dry_run"

    print(f"[poller:{product} LIVE] POSTING setCollection for cf_payment_id={cf_id}:")
    print(json.dumps(payload, indent=2))
    try:
        code, body = crm.set_collection(s, payload)
    except Exception as e:
        _review(product, cf_id, f"set_collection threw: {e}", row,
                extras={"payload": payload})
        _finalize(cf_id, product)
        return "review"

    if not core.was_accepted(product, code, body):
        print(f"[poller:{product}] CRM REJECTED — HTTP {code}  body={body[:300]!r}")
        _review(product, cf_id, f"CRM rejected: HTTP {code} body={body[:300]}",
                row, extras={"payload": payload})
        _finalize(cf_id, product)
        return "review"

    print(f"[poller:{product}] POSTED leadID={info['leadID']} status={status}")
    _finalize(cf_id, product)
    return "posted"


def _poll_once():
    """One tick: fetch today's Cashfree payments per product, process new rows."""
    global _last_tick_at, _last_tick_summary
    today = date.today().isoformat()
    summary = {}
    tick_start = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[poller] === tick start @ {stamp} ===")
    for product in core.PRODUCTS:
        cashfree = core.PRODUCTS[product]["cashfree"]
        counts = {"posted": 0, "dry_run": 0, "review": 0,
                  "skip_closed": 0, "skip_dup": 0, "error": 0, "rows": 0}
        try:
            _, rows = cashfree.fetch(today, today, enrich_bank_reference=False,
                                     quiet=True)
        except Exception as e:
            print(f"[poller:{product}] fetch failed: {e}")
            summary[product] = {**counts, "error_msg": str(e)}
            continue
        # Dedupe by phone — same logic as dashboard /api/cashfree.
        latest = {}
        for r in rows:
            ph = (r.get("customer_phone") or "").strip()
            if not ph:
                continue
            prev = latest.get(ph)
            if prev is None or r.get("event_time", "") > prev.get("event_time", ""):
                latest[ph] = r
        counts["rows"] = len(latest)
        for row in latest.values():
            try:
                outcome = _process_row(product, row)
            except Exception as e:
                # Un-finalized on purpose — retried next tick, never dropped.
                print(f"[poller:{product}] row {row.get('cf_payment_id')} "
                      f"error (will retry next tick): {e}")
                outcome = "error"
            counts[outcome] = counts.get(outcome, 0) + 1
        summary[product] = counts
        print(f"[poller:{product}] posted={counts['posted']} "
              f"review={counts['review']} dry_run={counts['dry_run']} "
              f"skip_closed={counts['skip_closed']} skip_dup={counts['skip_dup']} "
              f"error={counts['error']} rows={counts['rows']}")
    elapsed = time.time() - tick_start
    _last_tick_at = time.time()
    _last_tick_summary = summary
    print(f"[poller] === tick done in {elapsed:.1f}s, next in {POLL_INTERVAL}s ===")


def _poll_loop():
    print(f"[poller] starting, interval={POLL_INTERVAL}s, auto_live={_auto_live()}")
    while True:
        try:
            _poll_once()
        except Exception as e:
            print(f"[poller] tick error: {e}")
        time.sleep(POLL_INTERVAL)


def start_background():
    """Called once at app startup. Idempotent — only starts the thread
    on the first call."""
    global _poller_started
    if _poller_started:
        return
    _poller_started = True
    _load_processed()
    t = threading.Thread(target=_poll_loop, daemon=True, name="cashfree-poller")
    t.start()


@bp.route("/api/review-queue", methods=["GET"])
def review_queue():
    """Unresolved review entries (newest first) + poller status. Supports
    ?limit= (default 100), ?product=, and ?include_resolved=1. Sends
    no-store so the browser never shows a cached copy."""
    limit = request.args.get("limit", default=100, type=int)
    product = request.args.get("product")
    include_resolved = request.args.get("include_resolved") == "1"
    try:
        entries = db.fetch_review_queue(limit=limit, product=product,
                                        include_resolved=include_resolved)
        db_error = None
    except Exception as e:
        entries = []
        db_error = str(e)
    resp = jsonify({
        "entries": entries,
        "count": len(entries),
        "auto_live": _auto_live(),
        "poll_interval_seconds": POLL_INTERVAL,
        "last_tick_at": _last_tick_at,
        "last_tick_summary": _last_tick_summary,
        "processed_in_memory": len(_processed),
        "db_error": db_error,
    })
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/api/review-resolve", methods=["POST"])
def review_resolve():
    """Mark a review entry resolved (by cf_payment_id) so it drops out of the
    default queue view."""
    body = request.get_json(silent=True) or {}
    cf = (body.get("cf_payment_id") or "").strip()
    if not cf:
        return jsonify({"ok": False, "error": "cf_payment_id required"}), 400
    try:
        n = db.mark_resolved(cf)
        return jsonify({"ok": True, "updated": n})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
