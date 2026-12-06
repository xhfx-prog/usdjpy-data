"""Compare provider-native candles to the current deterministic aggregation."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import analyze_usdjpy as engine

JST = timezone(timedelta(hours=9))
NOW = datetime.now(JST)
END = NOW.replace(second=0, microsecond=0)
if not engine.fx_hour_open(END):
    END = END.replace(minute=59)
    while not engine.fx_hour_open(END):
        END -= timedelta(hours=1)
API_ROOT = "https://api.twelvedata.com/"


def request(endpoint, **params):
    url = API_ROOT + endpoint + "?" + urlencode({**params, "apikey": os.environ["TWELVE_API_KEY"]})
    try:
        with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=25) as response:
            body = json.load(response)
    except HTTPError as error:
        return {"status": "HTTP_ERROR", "code": error.code}
    except (URLError, TimeoutError, ValueError):
        return {"status": "TRANSPORT_ERROR"}
    if body.get("status") == "error":
        return {"status": "API_ERROR", "code": body.get("code")}
    return body


def usage():
    body = request("api_usage")
    return {key: body[key] for key in (
        "status", "code", "plan_category", "current_usage", "plan_limit", "daily_usage", "plan_daily_limit"
    ) if key in body}


def candles(interval, minutes, size):
    body = request("time_series", symbol="USD/JPY", interval=interval, timezone="Asia/Tokyo", outputsize=size, end_date=END.strftime("%Y-%m-%d %H:%M:%S"))
    rows = body.get("values", [])
    result = []
    for row in rows:
        start = datetime.fromisoformat(row["datetime"]).replace(tzinfo=JST)
        close = start + timedelta(minutes=minutes)
        if close > NOW or not engine.fx_hour_open(start) or not engine.fx_hour_open(close - timedelta(seconds=1)):
            continue
        result.append({"t": row["datetime"], **{key[0]: Decimal(row[key]) for key in ("open","high","low","close")}})
    return sorted(result, key=lambda row: row["t"]), {
        "status": "AVAILABLE" if result else body.get("status", "NO_CANDLES"),
        "code": body.get("code"),
        "confirmed_count": len(result)
    }


def compare(native, base, intervals):
    # The existing aggregate only does grouping/comparison on timestamps and OHLC.
    calculated = {bar["t"]: bar for bar in engine.aggregate(base, intervals)}
    comparisons = []
    for bar in native:
        if bar["t"] not in calculated:
            continue
        peer = calculated[bar["t"]]
        diff = max(abs(bar[k] - peer[k]) for k in ("o","h","l","c")) * 100
        comparisons.append((bar["t"], diff))
    gaps = [item for item in comparisons if item[1] > 0]
    return {"native_example_starts_jst": [b["t"] for b in native[-8:]],
            "matched_start_count": len(comparisons), "exact_ohlc_count": len(comparisons) - len(gaps),
            "median_max_ohlc_difference_pips": float(median([d for _, d in comparisons])) if comparisons else None,
            "max_ohlc_difference_pips": float(max(d for _, d in comparisons)) if comparisons else None,
            "largest_difference_examples": [{"start_jst": t, "difference_pips": float(d)}
                for t,d in sorted(gaps, key=lambda entry: entry[1], reverse=True)[:3]]}


def main():
    result = {"observed_at_jst": NOW.isoformat(), "requested_through_jst": END.isoformat(), "usage_before": usage()}
    minute, m_status = candles("1min", 1, 2400)
    hourly, h_status = candles("1h", 60, 192)
    result["reference"] = {"1min": m_status, "1h": h_status}
    for label, interval, size, base in [("5min",5,300,minute),("15min",15,150,minute),("4h",240,40,hourly)]:
        native, status = candles(label, interval, size)
        result[label] = {**status, **compare(native, base, interval)}
    result["usage_after"] = usage()
    print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
