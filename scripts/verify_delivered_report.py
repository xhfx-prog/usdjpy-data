"""Audit the archived delivery against the user-visible report and source evidence."""
import argparse
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

JST = timezone(timedelta(hours=9))
SLOTS = {"06": "06:00", "0830": "08:30", "1330": "13:30"}
PREVIOUS = {"0830": "06", "1330": "0830"}
TFX_FIELDS = {"daily": ("volume", "open_interest"), "weekly": ("sell_open_interest", "buy_open_interest")}
TFX_LINES = {
    "daily": r"TFX日次\s+(\d{4}-\d{2}-\d{2})\s+取引数量\s+([\d,]+)枚\s+建玉残高\s+([\d,]+)枚",
    "weekly": r"TFX週次\s+(\d{4}-\d{2}-\d{2})\s+売り\s+([\d,]+)枚\s+買い\s+([\d,]+)枚",
}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rounded(value, places):
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def local(stamp):
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)


def fx_open(at):
    from zoneinfo import ZoneInfo

    at = at.astimezone(ZoneInfo("America/New_York"))
    return at.weekday() < 4 or at.weekday() == 4 and at.hour < 17 or at.weekday() == 6 and at.hour >= 17


def tfx_as_of(feed, cutoff):
    return next((row for row in reversed(feed["history"])
                 if row["trade_date"] < cutoff.date().isoformat() and (
                     datetime.fromisoformat(row["first_observed_at_utc"]) <= cutoff or
                     (row.get("publication_date_jst") or "9999") < cutoff.date().isoformat())), None)


def verify(payload, archived, tfx, previous=None):
    delivery = payload["delivery"]
    profile = delivery["profile"]
    captured = datetime.fromisoformat(delivery["fetched_at"]).astimezone(JST)
    scheduled = captured.replace(hour=int(SLOTS[profile][:2]), minute=int(SLOTS[profile][3:]), second=0, microsecond=0)
    adopted = local(delivery["adopted_bar"])
    actual = payload.get("execution_started_at")
    started = datetime.fromisoformat(actual).astimezone(JST) if actual else None
    body = unicodedata.normalize("NFKC", payload.get("report_body", "")).replace("**", "")
    body = body.replace("−", "-")
    checks = {}

    def check(name, value):
        checks[name] = "PASS" if value else "FAIL"

    check("profile", archived.get("profile") == profile and archived.get("snapshot_id") == delivery["snapshot_id"])
    check("archive", archived.get("report_body") == payload.get("report_body") and bool(body))
    check("execution_time", bool(started and started <= captured and started.date() == scheduled.date()))
    execution_delay = (started - scheduled).total_seconds() if started else None
    check("adopted_bar", archived.get("adopted_bar") == delivery["adopted_bar"] and adopted < captured)
    lag = (captured - adopted - timedelta(minutes=1)).total_seconds()
    market = delivery["audit"].get("data_quality", {}).get("market_session_status")
    check("freshness", 0 <= lag <= 180 or market == "WEEKLY_CLOSED" and not fx_open(captured))
    window = delivery["report_window"]
    state = window["status"]
    end = local(window["end_jst"])
    start = local(window["start_jst"])
    if state == "COMPLETE":
        check("observation_window", start < end and end <= captured and
              window["bars"] == (end - start).total_seconds() / 60 and local(window["end_bar"]) == end - timedelta(minutes=1))
        check("range_arithmetic", rounded((Decimal(str(window["high"])) - Decimal(str(window["low"]))) * 100, 3) ==
              rounded(window["range_pips"], 3) and
              rounded((Decimal(str(window["end_close"])) - Decimal(str(window["start_close"]))) * 100, 3) ==
              rounded(window["change_pips"], 3))
        for item, places in (("high", 2), ("low", 2), ("range_pips", 1), ("change_pips", 1)):
            value = f"{rounded(window[item], places):.{places}f}"
            check("body_" + item, bool(re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d.])", body)))
    elif state == "WEEKLY_CLOSED" and market == "WEEKLY_CLOSED":
        checks["observation_window"] = "WEEKLY_CLOSED"
    elif state in {"PENDING_WINDOW", "INCOMPLETE_WINDOW"} and captured < end and not window.get("missing_bars"):
        checks["observation_window"] = "PENDING_WINDOW"
    else:
        checks["observation_window"] = "FAIL"
    comparison = delivery.get("prior_report_comparison") or {}
    if profile in PREVIOUS:
        check("prior_report", bool(previous and comparison.get("prior_snapshot_id") == previous.get("snapshot_id")
                                    and comparison.get("base_bar") == previous.get("adopted_bar")))
        if comparison.get("status") == "NO_NEW_CONFIRMED_BARS" and comparison.get("base_bar") == delivery["adopted_bar"]:
            checks["prior_bands"] = "NO_NEW_CONFIRMED_BARS"
        else:
            actual_bands = comparison.get("prior_band_observations", [])
            prior_bands = previous.get("displayed_bands", []) if previous else []
            check("prior_bands", bool(previous) and
                  [(b["side"], b["low"], b["high"]) for b in actual_bands] ==
                  [(b["side"], b["low"], b["high"]) for b in prior_bands])
        comparison_state = comparison.get("status")
        check("prior_window", comparison_state == "NO_NEW_CONFIRMED_BARS" or
              comparison_state == "COMPLETE" and comparison.get("bars") == comparison.get("expected_open_bars"))
        if comparison_state == "COMPLETE" and comparison.get("observed_range_pips") is not None:
            check("prior_range_arithmetic",
                  rounded((Decimal(str(comparison["observed_high"])) - Decimal(str(comparison["observed_low"]))) * 100, 3)
                  == rounded(comparison["observed_range_pips"], 3))
    bands = archived.get("displayed_bands", [])
    check("displayed_bands", all(all(f"{rounded(b[key], 2):.2f}" in body for key in ("low", "high")) for b in bands))
    required = {
        "06": ("日足", "4時間足", "1時間足", "支持", "抵抗", "実現値幅"),
        "0830": ("日足", "4時間足", "1時間足", "5分足", "支持", "抵抗"),
        "1330": ("支持", "抵抗", "観測価格帯A", "観測価格帯B"),
    }
    check("required_body_items", all(label in body for label in required[profile]))
    # The morning slots use their scheduled cutoff, or the actual earlier capture.
    # The afternoon includes official figures verified by the scheduled cutoff.
    cutoff = min(scheduled, captured)
    tfx_result = {}
    for name, fields in TFX_FIELDS.items():
        expected = tfx_as_of(tfx[name], cutoff)
        match = re.search(r"(?m)^(?:[-・]\s*)?" + TFX_LINES[name] + r"\s*$", body)
        observed = ((match[1], *(int(match[i].replace(",", "")) for i in (2, 3))) if match else None)
        reference = (expected["trade_date"], *(expected[field] for field in fields)) if expected else None
        check("tfx_" + name, bool(reference and observed == reference))
        tfx_result[name] = {"expected": reference, "body": observed}
    return {
        "report_date_jst": captured.date().isoformat(),
        "scheduled_at_jst": scheduled.isoformat(), "execution_started_at_jst": started.isoformat() if started else None,
        "execution_offset_seconds": execution_delay,
        "fetched_at_jst": captured.isoformat(), "adopted_bar_jst": adopted.isoformat(), "candle_lag_seconds": lag,
        "snapshot_id": delivery["snapshot_id"], "observation_status": state, "checks": checks,
        "status": "FAIL" if "FAIL" in checks.values() else "PASS", "tfx": tfx_result,
        "body_evidence": "ARCHIVED_REPORT_TEXT" if body else "UNAVAILABLE",
    }


def status_file(data):
    path = data / "mcp_connector_smoke_status.json"
    state = read(path) if path.exists() else {}
    if state.get("schema_version") != 2:
        state = {"schema_version": 2, "legacy_connector_smoke": state}
    windows = state.setdefault("tfx_report_windows", {})
    for slot in SLOTS:
        windows.setdefault(slot, {"status": "AWAITING_DELIVERY"})
    return path, state, windows


def write_status(path, state):
    state["tested_at_utc"] = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def check_missing_deliveries(data, inbox, now):
    path, state, windows = status_file(data)
    day = now.date().isoformat()
    changed = False
    for profile, clock in SLOTS.items():
        deadline = datetime.fromisoformat(f"{day}T{clock}:00+09:00") + timedelta(minutes=45)
        if now < deadline or windows[profile].get("report_date_jst", "") >= day:
            continue
        queue = inbox / f"{day}-{profile}.json"
        archive = data / "report_snapshots" / day / f"delivered-{profile}.json"
        windows[profile] = {"report_date_jst": day, "status": "AUDIT_MISSING" if archive.exists() else
                            "ARCHIVE_MISSING" if queue.exists() else "DELIVERY_RECORD_MISSING",
                            "scheduled_at_jst": (deadline - timedelta(minutes=45)).isoformat()}
        changed = True
    if changed:
        write_status(path, state)
    print(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--inbox", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--check-missing", action="store_true")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    if args.check_missing:
        check_missing_deliveries(args.data, args.inbox or Path("control/report_deliveries"), datetime.now(JST))
        return
    if not args.inbox or not args.archive:
        parser.error("--inbox and --archive are required for report validation")
    payload = read(args.inbox)
    archive = read(args.archive)
    profile = archive["profile"]
    prior_path = args.archive.with_name(f"delivered-{PREVIOUS.get(profile)}.json")
    previous = read(prior_path) if prior_path.exists() else None
    result = verify(payload, archive, read(args.data / "tfx_usdjpy.json"), previous)
    if args.check_only:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    path, state, windows = status_file(args.data)
    history = windows[profile]
    if history.get("report_date_jst", "") <= result["report_date_jst"] and history != result:
        windows[profile] = result
        write_status(path, state)
    print(path)


if __name__ == "__main__":
    main()
