"""NEWS-02 V2: finite research collector and offline snapshot replay.
No trade orders, signals, notifications, external state writes, or schedule activation.
"""
from __future__ import annotations
import argparse
from collections import Counter
import concurrent.futures
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from typing import Any
import zipfile

from news02_fetch import SOURCES, fetch, self_check

UTC = timezone.utc
WINDOW_MAX = timedelta(days=8)
SLOT_HOURS = 6
MAX_ATTEMPTS = 3
FRESH_MAX_HOURS = 24
LATE_HOURS = 6
STATE_SCHEMA = 2
MAX_STATE_KEYS = 20000
MAX_FILE = 2_000_000
SOURCE_BY_URL = {url: (asset, kind) for asset, kind, url in SOURCES}
KNOWN_STATES = {"ok", "empty_or_filtered", "error"}
ACTIONABLE_AAVE = re.compile(
    r"(?:^\[(?:arfc|aip|temp check|arc)\]|\brisk stewards?\b|\bassessments?\b|"
    r"\b(?:supply|borrow|draw) cap(?:s| changes| increases)?\b|\b(?:governance proposal|security incident|"
    r"protocol upgrade|liquidation parameter)\b)", re.I
)

class ContractError(ValueError):
    """Malformed/missing checkpoint/input: fail closed before collecting."""

def parse_time(v: Any) -> datetime:
    if not isinstance(v, str) or len(v) > 64:
        raise ContractError("timestamp must be a bounded string")
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as e:
        raise ContractError("invalid timestamp") from e
    if t.tzinfo is None:
        raise ContractError("timestamp without timezone")
    return t.astimezone(UTC)

def z(t: datetime) -> str:
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")

def slot_for(t: datetime) -> datetime:
    u = t.astimezone(UTC)
    return u.replace(hour=(u.hour // SLOT_HOURS) * SLOT_HOURS, minute=0, second=0, microsecond=0)

def expected_slots(eligible: datetime, stop: datetime) -> list[str]:
    q = slot_for(eligible)
    if q < eligible:
        q += timedelta(hours=SLOT_HOURS)
    out = []
    while q < stop:
        out.append(z(q))
        q += timedelta(hours=SLOT_HOURS)
    return out

def window(start: str, stop: str, eligible: str | None = None) -> dict[str,str]:
    a, b = parse_time(start), parse_time(stop)
    e = parse_time(eligible) if eligible else a
    if not (a <= e < b and timedelta() < b-a <= WINDOW_MAX):
        raise ContractError("finite window must be positive, <= 8 days, eligibility inside window")
    # Pilot ID includes exact interval and eligibility; incompatible ledgers cannot be reused.
    result = {"start": z(a), "stop": z(b), "eligible_from": z(e)}
    result["id"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:20]
    return result

def blank_state(w: dict[str,str]) -> dict:
    return {"schema": STATE_SCHEMA, "window": w, "last_observed": None, "seen": {}, "slots": {}, "stats": {}}

def read_json(path: Path) -> dict:
    if not path.is_file() or path.stat().st_size > MAX_FILE:
        raise ContractError(f"missing/oversize JSON: {path.name}")
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        raise ContractError(f"invalid JSON: {path.name}") from e
    if not isinstance(obj, dict):
        raise ContractError("JSON object required")
    return obj

def validate_state(s: Any, w: dict) -> dict:
    if not isinstance(s, dict) or s.get("schema") != STATE_SCHEMA or s.get("window") != w:
        raise ContractError("checkpoint schema/window mismatch")
    seen, slots, stats = s.get("seen"), s.get("slots"), s.get("stats")
    if (not isinstance(seen, dict) or len(seen) > MAX_STATE_KEYS or
        not isinstance(slots, dict) or len(slots) > 34 or not isinstance(stats, dict)):
        raise ContractError("invalid checkpoint shape/capacity")
    if s.get("last_observed") is not None:
        t = parse_time(s["last_observed"])
        if not parse_time(w["start"]) <= t < parse_time(w["stop"]):
            raise ContractError("checkpoint observation outside window")
    for key, rec in seen.items():
        if not re.fullmatch(r"[0-9a-f]{64}", key) or not isinstance(rec, dict):
            raise ContractError("bad checkpoint identity")
        a, b = parse_time(rec.get("first")), parse_time(rec.get("last"))
        if a > b or not isinstance(rec.get("emitted"), bool) or not isinstance(rec.get("observations"), int) or rec["observations"] < 1:
            raise ContractError("bad checkpoint record")
        if a < parse_time(w["start"]) or b >= parse_time(w["stop"]):
            raise ContractError("checkpoint record outside window")
    valid_slots = set(expected_slots(parse_time(w["eligible_from"]), parse_time(w["stop"])))
    for key, rec in slots.items():
        if key not in valid_slots or not isinstance(rec, dict):
            raise ContractError("bad checkpoint slot")
        n, good = rec.get("attempts"), rec.get("successful_sources")
        if not isinstance(n,int) or n < 1 or not isinstance(good,list) or len(set(good)) != len(good) or any(v not in SOURCE_BY_URL for v in good):
            raise ContractError("bad checkpoint slot counters")
        a, b = parse_time(rec.get("first_observed")), parse_time(rec.get("last_observed"))
        if a > b or z(slot_for(a)) != key or z(slot_for(b)) != key:
            raise ContractError("bad checkpoint slot timestamps")
    if any(not isinstance(v,int) or v < 0 for v in stats.values()):
        raise ContractError("bad checkpoint stats")
    if (stats.get("unique",0)!=len(seen) or
        stats.get("observations",0)!=sum(x["observations"] for x in seen.values()) or
        stats.get("unique",0)+stats.get("repeated",0)!=stats.get("observations",0) or
        stats.get("fresh",0)+stats.get("late_6_to_24h",0)!=sum(x["emitted"] for x in seen.values())):
        raise ContractError("checkpoint counters do not match durable identities")
    if slots:
        if not s.get("last_observed") or parse_time(s["last_observed"])!=max(parse_time(x["last_observed"]) for x in slots.values()):
            raise ContractError("checkpoint observation head inconsistent")
    elif s.get("last_observed") is not None or seen or stats:
        raise ContractError("checkpoint empty slot ledger inconsistent")
    return s

def source_record_key(src: str, ident: str) -> str:
    return hashlib.sha256((src + "\x00" + ident).encode()).hexdigest()

def audit_event(rec: dict, key: str, reason: str, delay: float | None) -> dict:
    return {
        "key": key, "asset": rec["asset"], "kind": rec["kind"], "title": rec["title"],
        "url": rec["url"], "source_utc": rec.get("source_utc"), "observed_utc": rec["observed_utc"],
        "delay_hours": round(delay, 3) if delay is not None else None,
        "classification": reason,
    }

def classify(record: dict, w: dict) -> tuple[str, float | None]:
    """Do not treat an RSS incident's maintenance/update date as publication time."""
    if record["kind"]=="status_rss" or record.get("source_time_type") != "source_publication_or_creation":
        return "unverified_source_time", None
    try:
        published, seen = parse_time(record.get("source_utc")), parse_time(record.get("observed_utc"))
    except ContractError:
        return "unverified_source_time", None
    delay = (seen-published).total_seconds()/3600
    if delay < 0:
        return "future_source_time", None
    if not parse_time(w["start"]) <= published < parse_time(w["stop"]):
        return "backlog", delay
    if delay > FRESH_MAX_HOURS:
        return "stale_over_24h", delay
    if record["kind"] == "release" and re.search(r"(?:^|[^a-z0-9])(?:alpha|beta|rc\d*|testnet)(?:$|[^a-z0-9])",record["title"],re.I):
        return "review_only",delay
    if record["kind"] == "governance" and not ACTIONABLE_AAVE.search(record["title"]):
        return "review_only", delay
    return ("late_6_to_24h" if delay > LATE_HOURS else "fresh"), delay

def load_snapshot(path: Path) -> dict:
    if path.suffix == ".zip":
        if path.stat().st_size > MAX_FILE:
            raise ContractError("oversize archive")
        with zipfile.ZipFile(path) as f:
            if f.namelist() != ["news-02-snapshot.json"]:
                raise ContractError("unexpected snapshot archive entries")
            if f.getinfo("news-02-snapshot.json").file_size > MAX_FILE:
                raise ContractError("oversize snapshot")
            return json.loads(f.read("news-02-snapshot.json"))
    return read_json(path)

def validate_snapshot(snapshot: Any, w: dict) -> datetime:
    if not isinstance(snapshot,dict) or snapshot.get("schema_version") != 1 or not isinstance(snapshot.get("sources"),list):
        raise ContractError("invalid snapshot schema")
    seen = parse_time(snapshot.get("observed_utc"))
    if not parse_time(w["start"]) <= seen < parse_time(w["stop"]):
        raise ContractError("snapshot outside finite window")
    keys = set()
    for s in snapshot["sources"]:
        if not isinstance(s,dict) or s.get("source") not in SOURCE_BY_URL or s["source"] in keys:
            raise ContractError("unexpected or duplicated source")
        keys.add(s["source"])
        asset, kind = SOURCE_BY_URL[s["source"]]
        if (s.get("asset"), s.get("kind")) != (asset,kind) or s.get("state") not in KNOWN_STATES or not isinstance(s.get("records"),list):
            raise ContractError("invalid source metadata")
        if s["state"] == "error" and s["records"]:
            raise ContractError("failed source contains records")
        ids = set()
        for r in s["records"]:
            if not isinstance(r,dict) or (r.get("asset"),r.get("kind")) != (asset,kind):
                raise ContractError("invalid record")
            if (not isinstance(r.get("id"),str) or not r["id"] or len(r["id"]) > 600 or
                not isinstance(r.get("title"),str) or len(r["title"]) > 280 or
                not isinstance(r.get("url"),str) or not r["url"].startswith("https://") or r["id"] in ids):
                raise ContractError("invalid record identity/link")
            # Replay artifacts and network responses remain untrusted input.
            try:
                link = urlsplit(r["url"])
                source_url = urlsplit(s["source"])
                allowed_hosts = {"github.com"} if kind=="release" else ({"status.hedera.com","stspg.io"} if kind=="status_json" else {source_url.hostname})
                if link.scheme!="https" or link.hostname not in allowed_hosts or link.username or link.password or link.port not in (None,443):
                    raise ContractError("unexpected event URL")
                if kind=="release":
                    prefix = source_url.path.removeprefix("/repos/").removesuffix("/releases")
                    if not link.path.lower().startswith(("/"+prefix+"/releases/tag/").lower()):
                        raise ContractError("release URL outside expected repository")
                elif kind=="governance":
                    match = re.match(r"/t/(?:[^/]+/)?(\d+)(?:/|$)",link.path)
                    if not match or match.group(1)!=r["id"]:
                        raise ContractError("governance URL/ID mismatch")
            except ValueError as e:
                raise ContractError("invalid event URL") from e
            ids.add(r["id"])
            t = parse_time(r.get("observed_utc"))
            if t > seen or t < parse_time(w["start"]) or seen-t > timedelta(minutes=3):
                raise ContractError("record observation time outside snapshot")
    return seen

def ingest(s: dict, snapshot: dict, w: dict) -> dict:
    validate_state(s, w)
    seen_at = validate_snapshot(snapshot,w)
    if s.get("last_observed") and seen_at <= parse_time(s["last_observed"]):
        raise ContractError("checkpoint replay/out-of-order snapshot; do not emit again")
    slot = z(slot_for(seen_at))
    eligible = set(expected_slots(parse_time(w["eligible_from"]),parse_time(w["stop"])))
    if slot not in eligible:
        raise ContractError("snapshot did not occur in an eligible coverage slot")
    slotrec = s["slots"].setdefault(slot,{"attempts":0,"successful_sources":[],"first_observed":z(seen_at)})
    slotrec["attempts"] += 1
    slotrec["last_observed"] = z(seen_at)
    good = set(slotrec["successful_sources"])
    counts = Counter()
    source_status = []
    fresh, late, review = [],[],[]
    for src in snapshot["sources"]:
        is_good = src["state"] != "error"
        if is_good:
            good.add(src["source"])
        counts["source_ok" if is_good else "source_error"] += 1
        source_status.append({"asset":src["asset"],"source":src["source"],"state":src["state"],"http":src.get("http"),"records":len(src["records"])})
        for r in src["records"]:
            counts["observations"] += 1
            k = source_record_key(src["source"],r["id"])
            if k in s["seen"]:
                item = s["seen"][k]
                item["last"] = z(parse_time(r["observed_utc"]))
                item["observations"] += 1
                counts["repeated"] += 1
                # First sight is immutable; no duplicate output even after title/date changes.
                continue
            if len(s["seen"]) >= MAX_STATE_KEYS:
                raise ContractError("checkpoint capacity reached; no eviction or silent dedup reset")
            counts["unique"] += 1
            t = z(parse_time(r["observed_utc"]))
            reason, delay = classify(r,w)
            counts[reason] += 1
            emitted = reason in {"fresh","late_6_to_24h"}
            s["seen"][k] = {"first":t,"last":t,"observations":1,"emitted":emitted}
            ev = audit_event(r,k,reason,delay)
            if reason == "fresh":
                fresh.append(ev)
            elif reason == "late_6_to_24h":
                late.append(ev)
            elif reason == "review_only":
                review.append(ev)
    slotrec["successful_sources"] = sorted(good)
    s["last_observed"] = z(seen_at)
    cumulative = Counter(s["stats"])
    cumulative.update(counts)
    s["stats"] = dict(cumulative)
    return {"schema":STATE_SCHEMA,"window":w,"observed_at":z(seen_at),"slot":slot,
            "fresh_relevant":fresh,"late_relevant":late,"review_only":review,
            "counts":dict(counts),"source_status":source_status,
            "notice":"Research observations, not price/trade signals. Late and review-only items are separate."}

def coverage(s: dict, at: datetime) -> dict:
    w = s["window"]
    expected = [x for x in expected_slots(parse_time(w["eligible_from"]),parse_time(w["stop"])) if parse_time(x)<at]
    # Count only elapsed intervals; exclude ongoing interval from missing; include observed current interval.
    elapsed = [x for x in expected if parse_time(x)+timedelta(hours=SLOT_HOURS)<=at]
    observed = [x for x in expected if x in s["slots"]]
    complete = [x for x in observed if len(s["slots"][x]["successful_sources"]) == len(SOURCES)]
    return {"expected_slots_started":len(expected),"elapsed_slots":len(elapsed),"observed_slots":len(observed),
            "complete_source_slots":len(complete),"partial_slots":[x for x in observed if x not in complete],
            "missing_elapsed_slots":[x for x in elapsed if x not in observed],
            "counts":s["stats"],
            "definition":"Actual UTC six-hour coverage, not a claim about which delayed cron trigger fired."}

def plan_sources(s: dict, w: dict, now: datetime) -> tuple[str,list[tuple[str,str,str]]]:
    validate_state(s,w)
    if not parse_time(w["eligible_from"]) <= now < parse_time(w["stop"]):
        return "outside_window", []
    slot = z(slot_for(now))
    if slot not in expected_slots(parse_time(w["eligible_from"]),parse_time(w["stop"])):
        return "not_eligible_slot", []
    previous = s["slots"].get(slot)
    if not previous:
        return "new_slot",list(SOURCES)
    if previous["attempts"] >= MAX_ATTEMPTS:
        return "attempt_cap",[]
    missing = [x for x in SOURCES if x[2] not in previous["successful_sources"]]
    return ("retry_failed_sources",missing) if missing else ("slot_already_complete",[])

def atomic_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp = path.with_name(path.name+".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False,sort_keys=True,indent=2)+"\n",encoding="utf-8")
    if tmp.stat().st_size > MAX_FILE:
        tmp.unlink()
        raise ContractError("checkpoint/report exceeds configured size limit")
    os.replace(tmp,path)

def replay(paths: list[Path], w: dict, out: Path) -> None:
    snaps = sorted((load_snapshot(p) for p in paths),key=lambda x:parse_time(x["observed_utc"]))
    if not snaps:
        raise ContractError("at least one snapshot required")
    state = blank_state(w)
    reports = [ingest(state,x,w) for x in snaps]
    audit = {"window":w,"coverage":coverage(state,parse_time(w["stop"])),"reports":reports}
    atomic_json(out/"replay-report.json",audit)
    atomic_json(out/"state.json",state)
    print(json.dumps(audit["coverage"],ensure_ascii=False,indent=2))

def collect(w: dict, state: dict, output: Path, now: datetime | None=None) -> None:
    # Explicit research branch, manual dispatch and bounded window; no automatic activation.
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or os.environ.get("GITHUB_RUN_ATTEMPT") != "1" or not os.environ.get("GITHUB_REF","").startswith("refs/heads/research/news-02-v2-"):
        raise ContractError("live TEST collection requires explicit workflow_dispatch on dedicated research branch")
    now = now or datetime.now(UTC)
    reason, selected = plan_sources(state,w,now)
    if not selected:
        print("NEWS02_NO_REQUESTS "+reason)
        # Publish the prior state unchanged on an approved no-op run, never a reset.
        atomic_json(output/"state.json",state)
        atomic_json(output/"report.json",{"reason":reason,"coverage":coverage(state,now)})
        return
    self_check()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(fetch,selected))
    observed = datetime.now(UTC)
    if observed >= parse_time(w["stop"]) or slot_for(observed) != slot_for(now):
        # No record accepted into a later window/slot; fail visibly.
        raise ContractError("collection crossed a window or slot boundary; no emission")
    snapshot = {"schema_version":1,"observed_utc":z(observed),"sources":records}
    report = ingest(state,snapshot,w)
    report["coverage"] = coverage(state,observed)
    # State is written before report; state is authoritative for dedup on retry.
    atomic_json(output/"state.json",state)
    atomic_json(output/"report.json",report)
    print(json.dumps({"reason":reason,"counts":report["counts"],"coverage":report["coverage"]},indent=2))
    if all(x["state"]=="error" for x in records):
        raise RuntimeError("all selected sources failed; checkpoint preserves attempt count")

def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="mode",required=True)
    for name in ("replay","collect"):
        s=sub.add_parser(name)
        s.add_argument("--start",required=True);s.add_argument("--stop",required=True)
        s.add_argument("--eligible-from");s.add_argument("--out",required=True,type=Path)
        if name=="replay":
            s.add_argument("snapshots",nargs="+",type=Path)
        else:
            s.add_argument("--checkpoint",type=Path);s.add_argument("--bootstrap",action="store_true")
    a=p.parse_args();w=window(a.start,a.stop,a.eligible_from)
    if a.mode=="replay":
        replay(a.snapshots,w,a.out)
    else:
        if a.checkpoint is None and not a.bootstrap:
            raise ContractError("required checkpoint absent; cannot silently re-emit")
        if a.checkpoint is not None and a.bootstrap:
            raise ContractError("choose checkpoint or explicit bootstrap, not both")
        state=validate_state(read_json(a.checkpoint),w) if a.checkpoint else blank_state(w)
        collect(w,state,a.out)

if __name__ == "__main__":
    try:
        main()
    except (ContractError, OSError, RuntimeError) as e:
        print("NEWS02_V2_ERROR: "+str(e),file=sys.stderr)
        sys.exit(2)
