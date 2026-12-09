"""Build reusable price-only context images from saved, completed FX candles."""
import argparse
import base64
import hashlib
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from analyze_usdjpy import JST, normalized, stamp

CHART_VERSION = 1
WINDOWS = {"1day": ("1day", 366, "1 year"), "4h": ("4h", 122, "4 months"),
           "1h_long": ("1h", 42, "6 weeks"), "1h_short": ("1h", 2, "48 hours")}


def inputs(data, now):
    photos = {}
    for key, (frame, days, _) in WINDOWS.items():
        if frame in ("1day", "1h"):
            paths = sorted((data / f"history_{frame}").glob("*.json"))[-(2 if frame == "1day" else 3):]
            raw = [bar for path in paths for bar in json.loads(path.read_text())["data"]["values"]]
            if frame == "1day":
                raw = [bar for bar in raw if datetime.fromisoformat(bar["datetime"]).weekday() < 5]
        else:
            raw = json.loads((data / "usdjpy_native_intraday.json").read_text())["series"]["4h"]
        completed = normalized(raw, now, frame)
        if not completed:
            raise ValueError(f"No completed {frame} context candles")
        cutoff = stamp(completed[-1]["t"]) - timedelta(days=days)
        photos[key] = [bar for bar in completed if stamp(bar["t"]) > cutoff]
    return photos


def render(frame, period, candles):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    fig, ax = plt.subplots(figsize=(12, 4.2), dpi=115)
    width = .63
    for i, row in enumerate(candles):
        o, h, low, c = (row[key] for key in ("o", "h", "l", "c"))
        color = "#147a62" if c >= o else "#bd4242"
        ax.vlines(i, low, h, color=color, linewidth=.65)
        ax.add_patch(Rectangle((i-width/2, min(o,c)), width, max(.003, abs(c-o)),
                               color=color, linewidth=0))
    ticks = list(range(0, len(candles), max(1, len(candles)//8)))
    labels = [candles[i]["t"][5:16] if period == "48 hours" else candles[i]["t"][5:10] for i in ticks]
    ax.set_xticks(ticks, labels, rotation=35, ha="right")
    ax.yaxis.set_major_formatter("{x:.2f}")
    ax.set_xlim(-2, len(candles)+1)
    ax.grid(axis="y", alpha=.23)
    ax.set_title(f"USD/JPY {frame} | {period}")
    fig.tight_layout()
    buffer = io.BytesIO()
    fig.savefig(buffer, format="png")
    plt.close(fig)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def build(data, now, check=False):
    path = data / "context_charts.json"
    previous = json.loads(path.read_text()) if path.exists() else {}
    charts = previous.get("charts", {})
    changed = []
    for key, candles in inputs(data, now).items():
        frame, _, period = WINDOWS[key]
        fingerprint = hashlib.sha256(json.dumps([CHART_VERSION, key, candles], sort_keys=True).encode()).hexdigest()
        old = charts.get(key, {})
        if old.get("input_sha256") == fingerprint and old.get("png_base64"):
            continue
        changed.append(key)
        if check:
            continue
        lowest = min(candles, key=lambda bar: bar["l"])
        highest = max(candles, key=lambda bar: bar["h"])
        charts[key] = dict(timeframe=frame, period=period, input_sha256=fingerprint,
                           bars=len(candles), first_bar=candles[0]["t"], last_bar=candles[-1]["t"],
                           high=highest["h"], high_at=highest["t"], low=lowest["l"], low_at=lowest["t"],
                           png_base64=render(frame, period, candles))
    if changed and not check:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(dict(schema_version=1, generated_at_utc=now.astimezone(timezone.utc).isoformat(),
                                             charts=charts), separators=(",", ":"))+"\n")
        temporary.replace(path)
    return changed


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    args = parser.parse_args()
    now = args.as_of or datetime.now(JST)
    if now.tzinfo is None:
        parser.error("--as-of requires a timezone offset")
    result = build(args.data, now.astimezone(JST), args.check)
    print(" ".join(result))
