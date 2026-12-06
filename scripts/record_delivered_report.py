"""Prepare the GitHub snapshot from the exact report selected for delivery."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sys
import tempfile

JST = timezone(timedelta(hours=9))
PROFILES = {"06", "0830", "1330"}
BLOCKS = {"technical", "macro", "markets", "audit"}


def record(payload):
    blocks = [json.loads(item["text"]) for item in payload["mcp_result"]["content"]]
    if payload["mcp_result"].get("isError") or not blocks:
        raise ValueError("Invalid MCP result")
    identity = tuple(blocks[0][key] for key in ("profile", "snapshot_id", "latest_confirmed_1min_bar"))
    if any(tuple(block[key] for key in ("profile", "snapshot_id", "latest_confirmed_1min_bar")) != identity
           for block in blocks):
        raise ValueError("Mixed report snapshots")
    profile, snapshot_id, adopted_bar = identity
    if profile not in PROFILES or not re.fullmatch(r"[a-f0-9]{64}", snapshot_id):
        raise ValueError("Invalid report identity")
    sections = {block["section"]: block["data"] for block in blocks}
    required = BLOCKS | ({"limit_candidates", "prior_report_comparison"} if profile != "06" else set())
    if len(sections) != len(blocks) or not required <= sections.keys():
        raise ValueError("Missing or repeated report sections")
    technical = sections["technical"]
    overlay = technical["live_overlay"]
    close = overlay["latest_close"]
    captured = datetime.fromisoformat(technical["fetched_at"])
    if captured.tzinfo is None:
        raise ValueError("Capture timestamp requires a timezone")
    fetched_at = captured.astimezone(JST)
    adopted = datetime.strptime(adopted_bar, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)
    if overlay["last_confirmed_1min_start_jst"] != adopted_bar or adopted + timedelta(minutes=1) > fetched_at:
        raise ValueError("Adopted candle mismatch")
    if not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0:
        raise ValueError("Invalid adopted close")
    bands = payload["displayed_bands"]
    if not isinstance(bands, list):
        raise ValueError("Missing displayed price bands")
    for band in bands:
        if band["side"] not in {"support", "resistance"} or not 0 < band["low"] <= band["high"] < math.inf:
            raise ValueError("Invalid displayed price band")
    return {"schema_version": 1, "report_date_jst": fetched_at.date().isoformat(),
            "profile": profile, "snapshot_id": snapshot_id, "adopted_bar": adopted_bar,
            "close": close, "displayed_bands": bands,
            "report_window": blocks[0]["report_window"], "audit": sections["audit"],
            "prior_report_comparison": sections.get("prior_report_comparison")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("data/report_snapshots"))
    args = parser.parse_args()
    snapshot = record(json.load(sys.stdin))
    directory = args.root / snapshot["report_date_jst"]
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"delivered-{snapshot['profile']}.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(snapshot, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.close()
            try:
                path.hardlink_to(staged)
            except FileExistsError:
                if json.loads(path.read_text(encoding="utf-8")) != snapshot:
                    raise ValueError("A different record already exists for this slot") from None
        finally:
            staged.unlink()
    print(path)


if __name__ == "__main__":
    main()
