"""Render a reproducible before/after chart audit (optional matplotlib dependency)."""
import argparse
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import analyze_usdjpy as engine
import chart_structure as chart

CASES = [
    ("Multi-year range / return to older prices", "2022-04-20T23:00:00", "1month", "long"),
    ("Extended rise / multi-month breakout", "2022-10-22T05:00:00", "1week", "medium"),
    ("Sudden fall / extended decline", "2024-08-07T20:00:00", "1day", "medium"),
    ("July 2026 consolidation and 162.50 reference", "2026-07-10T20:00:00", "1h", "medium"),
    ("July 2026 subsequent range", "2026-07-24T20:00:00", "4h", "medium"),
    ("November short range", "2026-11-06T00:00:00", "4h", "medium"),
    ("November shock / volatility change", "2026-11-03T23:04:00", "5min", "short"),
    ("Latest stored bars", None, "1h", "short"),
    ("July levels on the latest daily chart", None, "1day", "medium"),
]


def render(ax, bars, zones, boundaries, caption):
    from matplotlib.collections import LineCollection
    from matplotlib.patches import Rectangle

    lo = min(row["l"] for row in bars)
    hi = max(row["h"] for row in bars)
    ax.set_ylim(lo-(hi-lo)*.04, hi+(hi-lo)*.04)
    ax.set_xlim(-1, len(bars)+1)
    segments, colors = [], []
    for i, row in enumerate(bars):
        color = "#158474" if row["c"] >= row["o"] else "#a9443f"
        segments.append([(i, row["l"]), (i, row["h"])])
        colors.append(color)
        ax.add_patch(Rectangle((i-.31, min(row["o"], row["c"])), .62,
                               max((hi-lo)/1000, abs(row["o"]-row["c"])),
                               color=color, linewidth=0))
    ax.add_collection(LineCollection(segments, colors=colors, linewidths=.6))
    plotted = []
    for zone in zones:
        y = zone["center"]
        if not lo <= y <= hi:
            continue
        ax.axhspan(zone["low"], zone["high"], alpha=.20, color="#4b74bb")
        ax.axhline(y, linewidth=.65, color="#4b74bb")
        plotted.append(y)
    idx = {b["t"]: i for i, b in enumerate(bars)}
    for line in boundaries:
        if line["start"] not in idx or line["end"] not in idx:
            continue
        ax.plot([idx[line["start"]], idx[line["end"]]],
                [line["start_price"], line["end_price"]], color="#804bbb", lw=1.6)
        anchors = [i for i in line["touches"] if i in idx]
        ax.scatter([idx[t] for t in anchors], [bars[idx[t]][line["side"]] for t in anchors],
                   s=11, zorder=3, color="#804bbb")
    ticks = sorted({round(i*(len(bars)-1)/6) for i in range(7)})
    labels = [bars[i]["t"][:16] for i in ticks]
    ax.set_xticks(ticks, labels, fontsize=8)
    ax.set_ylabel("JPY per USD")
    shown = ", ".join(f"{p:.3f}" for p in plotted) if plotted else "none in displayed range"
    ax.set_title(f"{caption}\nHorizontal levels shown: {shown}", loc="left", fontsize=10)
    ax.grid(axis="y", alpha=.15)
    return plotted


def main():
    from matplotlib import pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--latest-as-of", type=datetime.fromisoformat,
                        default=datetime.now(engine.JST))
    args = parser.parse_args()
    with PdfPages(args.output) as pdf:
        for label, timestamp, tf, scale in CASES:
            at = (datetime.fromisoformat(timestamp).replace(tzinfo=engine.JST)
                  if timestamp else args.latest_as_of)
            minute, hour, day, *_ = engine.load_market(asof=at)
            m5, m15 = (engine.aggregate(minute, n) for n in (5, 15))
            h4 = engine.aggregate(hour, 240)
            daily_available = len(day) > 0
            # Older cases have no retained intraday tape. Use their last
            # completed daily close as reference and report missing horizons.
            close = (minute or hour or day)[-1]["c"]
            visible = engine.analyze_visible_chart(minute, m5, m15, hour, h4, day, at, close)
            snapshot = visible["windows"][tf][scale]
            frames = {"1month": chart.calendar_bars(day, at, True),
                      "1week": chart.calendar_bars(day, at), "1day": day,
                      "4h": h4, "1h": hour, "5min": m5}
            bars = [b for b in frames[tf] if snapshot["start"] <= b["t"] <= snapshot["end"]]
            old = engine.levels(m5, m15, hour, h4, day, close)
            before = old["support"] + old["resistance"]
            _, local = chart.scan(bars, tf, scale, engine.stamp)
            after = local[:7]
            fig, (top, bottom) = plt.subplots(2, 1, figsize=(12, 8.5))
            fig.suptitle(f"{label}\n{tf} | {scale} display | as of {at.isoformat()} | "
                         f"{len(bars)} completed bars | reference {close:.3f}", fontsize=13)
            previous_kind = (engine.chart_geometry(frames[tf], tf)["pattern"]
                             if tf not in ("1month","1week") else "timeframe unsupported")
            prior = render(top, bars, before, [], f"Legacy: {previous_kind}")
            kind = (snapshot["structure"] or {}).get("kind", "no paired structure")
            next_ = render(bottom, bars, after, snapshot["boundaries"], f"New: {kind}")
            fig.text(.10, .025, "Blue: horizontal zones. Purple: fitted boundaries and confirmed "
                     "swing contacts. Charts show the same completed candles in both panels.", fontsize=9)
            fig.subplots_adjust(left=.10, right=.97, bottom=.09, top=.84, hspace=.50)
            pdf.savefig(fig)
            plt.close(fig)
            print(f"{at.isoformat()} | {tf} | {scale} | {len(bars)} | {previous_kind} -> "
                  f"{kind} | old {[round(x, 3) for x in prior]} | new {[round(x, 3) for x in next_]}"
                  f" | intraday {'yes' if minute or hour else 'no'} | daily {daily_available}")
    print(args.output)


if __name__ == "__main__":
    main()
