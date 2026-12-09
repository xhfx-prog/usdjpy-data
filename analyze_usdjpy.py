#!/usr/bin/env python3
"""Deterministic USD/JPY market-structure analysis; Python 3.11, stdlib only.

Do not infer order-flow participant identities or event causation from OHLC.
Do not present stale prices as executable quotes. Source bars are provider OHLC,
not explicitly bid, ask, or mid.
"""
import argparse
import json
import math
import statistics
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import chart_structure

JST = ZoneInfo("Asia/Tokyo")
NY = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc
DATA = Path("data")
VERSION = "1.3.0"


@lru_cache(maxsize=32768)
def stamp(s):
    # ISO-formatted provider timestamps: fromisoformat avoids the expensive
    # _strptime parser thousands of times inside the Cloudflare Python Worker.
    return datetime.fromisoformat(s).replace(tzinfo=JST)


def iso(d):
    return d.isoformat(timespec="seconds")


def n(x):
    return round(float(x), 5)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def safe_read(path):
    try:
        return read(path)
    except (OSError, ValueError):
        return {}


def validate_source(obj, interval):
    if obj.get("source") != "Twelve Data" or obj.get("interval") != interval:
        raise ValueError("source_or_interval_mismatch:" + interval)
    if obj.get("data", {}).get("status") != "ok":
        raise ValueError("source_data_not_ok:" + interval)
    if interval != "1day" and obj.get("timezone") != "Asia/Tokyo":
        raise ValueError("timezone_mismatch:" + interval)
    if not obj.get("fetched_at") or not obj.get("data", {}).get("values"):
        raise ValueError("missing_source_time_or_values:" + interval)


def normalized(rows, asof, interval, max_invalid_fraction=0.015):
    out = {}
    rejected = 0
    for b in rows:
        try:
            op, hi, lo, cl = (float(b[k]) for k in ("open", "high", "low", "close"))
            if not all(math.isfinite(z) for z in (op, hi, lo, cl)):
                raise ValueError("nonfinite")
            if not (0 < lo <= op <= hi and lo <= cl <= hi):
                raise ValueError("invalid_ohlc")
            dt = stamp(b["datetime"]) if interval != "1day" else None
            duration = {"1min": 1, "5min": 5, "15min": 15, "1h": 60, "4h": 240}.get(interval)
            if interval == "1day":
                if b["datetime"][:10] >= asof.date().isoformat():
                    continue
            elif (dt + timedelta(minutes=duration) > asof or
                  not fx_hour_open(dt) or
                  not fx_hour_open(dt + timedelta(minutes=duration, microseconds=-1))):
                continue
            out[b["datetime"]] = {"t": b["datetime"], "o": op, "h": hi, "l": lo, "c": cl}
        except (KeyError, ValueError, TypeError):
            rejected += 1
    if rows and rejected / len(rows) > max_invalid_fraction:
        raise ValueError("excess_invalid_candles")
    return [out[k] for k in sorted(out)]


def load_market(data_dir=DATA, asof=None):
    asof = asof or datetime.now(JST)
    if asof.tzinfo is None:
        raise ValueError("asof_requires_timezone")
    asof = asof.astimezone(JST)
    objs = {i: read(Path(data_dir) / ("usdjpy_" + i + ".json"))
            for i in ("1min", "1h", "1day")}
    for k, v in objs.items():
        validate_source(v, k)
    def archive(interval, key, horizon, minimum):
        index = safe_read(Path(data_dir) / f"history_{interval}_index.json")
        rows = []
        for item in index.get(key, []):
            if (item.get("first", "")[:10] > asof.date().isoformat() or
                    item.get("last", "9999")[:10] < (asof-horizon).date().isoformat()):
                continue
            relative = Path(item["path"])
            if not relative.is_relative_to("data") or ".." in relative.parts:
                raise ValueError("unsafe_archive_path")
            partition = safe_read(Path(data_dir) / relative.relative_to("data"))
            if partition:
                validate_source(partition, interval)
                rows.extend(partition["data"]["values"])
            if len(rows) >= minimum:
                break
        # Prefer the latest snapshot for timestamps also found in partitions.
        rows.extend(objs[interval]["data"]["values"])
        return normalized(rows, asof, interval), index

    minute, ix = archive("1min", "sessions", timedelta(days=30), 27000)
    hourly, hix = archive("1h", "partitions", timedelta(days=400), 10000)
    daily, _ = archive("1day", "partitions", timedelta(days=3653), 4000)
    daily = [b for b in daily if datetime.fromisoformat(b["t"]).weekday() < 5]
    return minute, hourly, daily, objs, ix, hix


def aggregate(rows, minutes):
    """Only form bars with all expected constituent 1min or 1h candles."""
    if not rows:
        return []
    base = 1
    if minutes >= 60 and len(rows) > 1:
        delta = (stamp(rows[1]["t"]) - stamp(rows[0]["t"])).total_seconds() / 60
        if delta >= 60:
            base = 60
    expected = minutes // base
    grouped = defaultdict(list)
    for bar in rows:
        dt = stamp(bar["t"])
        if dt.second or dt.microsecond or dt.minute % base:
            continue
        if base == 1:
            start = dt.replace(minute=(dt.minute // minutes) * minutes, second=0)
        else:
            start = dt.replace(hour=(dt.hour // (minutes // 60)) * (minutes // 60),
                               minute=0, second=0)
        grouped[start].append((dt, bar))
    answer = []
    elapsed = timedelta(minutes=minutes-base)
    for dt, group in sorted(grouped.items()):
        if len(group) != expected:
            continue
        group.sort(key=lambda candle: candle[0])
        indices = {at.minute if base == 1 else at.hour for at, _ in group}
        if len(indices) != expected or group[0][0] != dt or group[-1][0] != dt+elapsed:
            continue
        answer.append({"t": group[0][1]["t"], "o": group[0][1]["o"],
                       "h": max(bar["h"] for _, bar in group),
                       "l": min(bar["l"] for _, bar in group), "c": group[-1][1]["c"]})
    return answer


def pivots(rows, field, radius):
    found = []
    for i in range(radius, len(rows)-radius):
        cur = rows[i][field]
        near = rows[i-radius:i] + rows[i+1:i+radius+1]
        if all((cur > z[field] if field == "h" else cur < z[field]) for z in near):
            found.append({"t": rows[i]["t"], "price": cur})
    return found


def levels(m5, m15, hour, fourh, daily, latest):
    """Group separated swing turning points; require repeated reactions."""
    points = []
    for label, arr, rad, width in (
        ("5min", m5[-240:], 3, 0.025),
        ("15min", m15[-240:], 2, 0.035),
        ("1h", hour[-240:], 2, 0.055),
        ("4h", fourh[-180:], 2, 0.075),
        ("1day", daily[-180:], 2, 0.095),
    ):
        for side in ("h", "l"):
            for p in pivots(arr, side, rad):
                points.append({"t": p["t"], "price": p["price"], "side":side,
                               "tf":label, "width": width})
    out = {"support": [], "resistance": []}
    for side, name in (("l", "support"), ("h", "resistance")):
        selected = sorted((x for x in points if x["side"] == side), key=lambda x:x["price"])
        clusters = []
        # Fixed maximum span prevents transitive chaining into unusable
        # 15-20 pip "zones" which obscure nearby distinct supports/resistances.
        max_span = 0.065
        for p in selected:
            matches = [c for c in clusters
                       if abs(p["price"] - c["center"]) <= 0.0325
                       and max(c["hi"],p["price"])-min(c["lo"],p["price"]) <= max_span]
            if matches:
                c = min(matches, key=lambda x: abs(x["center"]-p["price"]))
                c["points"].append(p)
                c["center"] = statistics.median(q["price"] for q in c["points"])
                c["lo"] = min(c["lo"],p["price"])
                c["hi"] = max(c["hi"],p["price"])
            else:
                clusters.append({"points":[p], "center":p["price"],
                                 "lo":p["price"],"hi":p["price"]})
        for c in clusters:
            z = sorted(c["points"], key=lambda x:x["t"])
            # A single event visible on multiple timeframes is not multiple reactions.
            independent = []
            for item in z:
                try:
                    dt = stamp(item["t"]) if len(item["t"]) > 10 else None
                except ValueError:
                    dt = None
                if dt is None:
                    # Daily events are independent only on different dates.
                    if not any(y["t"][:10] == item["t"][:10] for y in independent):
                        independent.append(item)
                elif not any(abs((dt-stamp(y["t"])).total_seconds()) < 30*60
                             for y in independent if len(y["t"]) > 10):
                    independent.append(item)
            if len(independent) < 2:
                continue
            lower, upper = min(zq["price"] for zq in z), max(zq["price"] for zq in z)
            mid = statistics.median(zq["price"] for zq in z)
            if name == "support" and mid > latest + 0.012:
                continue
            if name == "resistance" and mid < latest - 0.012:
                continue
            entry = {"low": n(lower), "high": n(upper), "center": n(mid),
                     "independent_reactions": len(independent),
                     "timeframes": sorted(set(q["tf"] for q in z)),
                     "last_reaction": max(q["t"] for q in z),
                     "distance_pips": n(abs(mid-latest)*100)}
            out[name].append(entry)
        out[name].sort(key=lambda q: abs(q["center"]-latest))
        out[name] = out[name][:3]
    return out


def upper_plateau(minutes, asof, lookback=480):
    """Find repeated near-ceiling tests in a 40-minute window.

    A 1-minute touch count is never labeled the number of independent failures.
    """
    series = minutes[-lookback:]
    candidates = []
    if len(series) < 50:
        return None
    for end in range(40, len(series)+1, 5):
        w = series[end-40:end]
        ceiling = max(b["h"] for b in w)
        touch = [b for b in w if b["h"] >= ceiling - 0.020]
        if len(touch) < 12:
            continue
        span = (stamp(touch[-1]["t"])-stamp(touch[0]["t"])).total_seconds()/60
        if span < 18 or ceiling-min(b["l"] for b in w) > 0.115:
            continue
        # Independent failed attempts require a 2-pip excursion away first.
        visits = 0
        away = True
        for b in w:
            # A completed close away from the top establishes a separate attempt.
            # OHLC lows alone cannot establish the intrabar order of events.
            if b["c"] < ceiling - 0.027:
                away = True
            elif b["h"] >= ceiling - 0.020 and away:
                visits += 1
                away = False
        if visits < 2:
            continue
        after = series[end:]
        drop = max(0, ceiling-min((b["c"] for b in after), default=ceiling))
        invalidated = any(b["c"] > ceiling + 0.018 for b in after)
        # Once price trades/settles materially above this ceiling it is not
        # a currently active failed resistance. An older 158.20 plateau must
        # not outrank the more recent 158.30 rejection.
        if invalidated:
            continue
        candidates.append({"start":touch[0]["t"], "end":touch[-1]["t"],
                           "ceiling":n(ceiling), "near_ceiling_bars":len(touch),
                           "independent_attempts":visits, "duration_minutes":int(span),
                           "subsequent_drop_pips":n(drop*100),
                           "breakout_confirmed_after":invalidated,
                           "_score":len(touch)+3*visits+min(drop*50,12)})
    if not candidates:
        return None
    # A more recent plateau can replace an older one if similarly well supported.
    best=max(candidates,key=lambda q:(q["_score"]-0.03*((asof-stamp(q["end"])).total_seconds()/60)))
    best.pop("_score")
    return best


def shock_and_recovery(minutes, lookback=150):
    """Identify a sharp downward impulse, then measure actual recovery."""
    xs=minutes[-lookback:]
    if len(xs) < 20:
        return None
    candidates=[]
    for i in range(15,len(xs)-2):
        pre=xs[max(0,i-20):i]
        peak=max(b["h"] for b in pre)
        fall=peak-xs[i]["l"]
        if fall < 0.14:
            continue
        # Focus on locally distinct troughs, not every candle of the descent.
        if any(z["l"] < xs[i]["l"] for z in xs[max(0,i-3):min(len(xs),i+4)]):
            continue
        recovered=xs[-1]["c"]-xs[i]["l"]
        if recovered < 0:
            recovered=0
        candidates.append({"trough_time":xs[i]["t"],"trough":n(xs[i]["l"]),
                           "pre_20min_high":n(peak),"drop_pips":n(fall*100),
                           "last_close":n(xs[-1]["c"]),
                           "recovery_fraction":n(min(1.0,recovered/fall)),
                           "recovered_above_pre_high":xs[-1]["c"]>=peak,
                           "seconds_since_trough":int((stamp(xs[-1]["t"])-stamp(xs[i]["t"])).total_seconds())})
    if not candidates:
        return None
    return max(candidates,key=lambda z:(z["drop_pips"],z["trough_time"]))


def atr(rows, count=14):
    if len(rows) < count+1:
        return None
    tr=[]
    for i in range(len(rows)-count,len(rows)):
        b,p=rows[i],rows[i-1]
        tr.append(max(b["h"]-b["l"],abs(b["h"]-p["c"]),abs(b["l"]-p["c"])))
    return n(statistics.mean(tr))


def session_info(asof, minute):
    local={"tokyo":asof.astimezone(JST),"london":asof.astimezone(LONDON),
           "new_york":asof.astimezone(NY)}
    windows={"tokyo":(9,17),"london":(8,17),"new_york":(8,17)}
    active={k:hours[0] <= d.hour < hours[1] and d.weekday()<5
            for (k,d),hours in zip(local.items(),windows.values())}
    # 08:30 NY is a common release/flow time, not necessarily a scheduled release.
    ny=local["new_york"]
    flags=[]
    if 8<=ny.hour<=9:
        flags.append("US_OPENING_FLOW_WINDOW_NO_CAUSAL_ATTRIBUTION")
    if 8==ny.hour and ny.minute>=25 and ny.minute<=40:
        flags.append("US_0830_WINDOW_VERIFY_OFFICIAL_RELEASE")
    if 9==local["tokyo"].hour and 45<=local["tokyo"].minute<=59:
        flags.append("TOKYO_0955_FIX_WINDOW")
    if local["tokyo"].day in (5,10,15,20,25,30):
        flags.append("GOTOBI_CALENDAR_DAY_NOT_HOLIDAY_ADJUSTED")
    if local["tokyo"].month in (3,6,9,12) and local["tokyo"].day>=26:
        flags.append("QUARTER_END_CANDIDATE_NOT_HOLIDAY_ADJUSTED")
    if local["tokyo"].weekday()==4:
        flags.append("FRIDAY_WEEKEND_POSITIONING_POSSIBLE")
    # Observe real session moves, not participant motives.
    observed={}
    for k,on in active.items():
        d=local[k]
        start=d.replace(hour=windows[k][0],minute=0,second=0,microsecond=0).astimezone(JST)
        bars=[b for b in minute if stamp(b["t"])>=start] if on else []
        observed[k]={"active":on,"local_time":iso(d),"bars":len(bars),
                     "session_high":n(max(b["h"] for b in bars)) if bars else None,
                     "session_low":n(min(b["l"] for b in bars)) if bars else None}
    return {"observed_sessions":observed,"time_flags":flags,
            "weekday_jst":asof.strftime("%A"),"session_effect_probabilities":"UNVALIDATED"}



def session_opening_behavior(minute, asof):
    """Observe initial moves and their reversal; never infer participant motives."""
    specs=(("TOKYO_0900",JST,9,0),("TOKYO_FIX_0955",JST,9,55),
           ("LONDON_0800",LONDON,8,0),("NEW_YORK_0830",NY,8,30),
           ("NEW_YORK_CASH_0930",NY,9,30))
    result=[]
    for label,zone,hh,mm in specs:
        local=asof.astimezone(zone)
        event=local.replace(hour=hh,minute=mm,second=0,microsecond=0)
        start=event.astimezone(JST)
        elapsed=(asof-start).total_seconds()/60
        if elapsed<15 or elapsed>90 or event.weekday()>=5:
            continue
        before=[b for b in minute if start-timedelta(minutes=20)<=stamp(b["t"])<start]
        first=[b for b in minute if start<=stamp(b["t"])<start+timedelta(minutes=15)]
        if len(before)<12 or len(first)<12:
            continue
        reference=before[-1]["c"]
        hi=max(b["h"] for b in first)
        lo=min(b["l"] for b in first)
        up=hi-reference
        down=reference-lo
        if max(up,down)<0.08:
            interpretation="NO_LARGE_INITIAL_IMPULSE"
            move="none"
        else:
            move="down" if down>up else "up"
            if move=="down":
                interpretation=("INITIAL_DOWN_REJECTED" if minute[-1]["c"]>=reference-0.025
                                else "INITIAL_DOWN_NOT_FULLY_REVERSED")
            else:
                interpretation=("INITIAL_UP_REJECTED" if minute[-1]["c"]<=reference+0.025
                                else "INITIAL_UP_NOT_FULLY_REVERSED")
        result.append({"window":label,"window_start_jst":iso(start),
                       "minutes_since_window":int(elapsed),
                       "pre_window_close":n(reference),"first_15min_high":n(hi),
                       "first_15min_low":n(lo),"first_direction":move,
                       "latest_close":n(minute[-1]["c"]),
                       "interpretation":interpretation,
                       "causality":"NOT_ESTABLISHED_FROM_OHLC"})
    return result



def ema_series(values, period):
    """Standard EMA, with a simple-average seed to avoid startup distortion."""
    if len(values) < period:
        return []
    seed = statistics.mean(values[:period])
    result = [None] * (period - 1) + [seed]
    for value in values[period:]:
        result.append(result[-1] + (value-result[-1]) * 2/(period+1))
    return result


def describe_timeframe(rows, name):
    """Classify the CURRENT structure, not the lagged 20/50-bar EMA trend.

    A prior rally may leave a bullish background, but ten sideways 1h
    candles must be called a range rather than an ongoing hourly uptrend.
    Every observation uses closed candles only.
    """
    window = {"1day": 8, "4h": 8, "1h": 10,
              "15min": 12, "5min": 12, "1min": 20}.get(name, 10)
    if len(rows) < max(16, window + 2):
        return {"state": "INSUFFICIENT_HISTORY", "bars": len(rows)}
    volatility = atr(rows)
    if not volatility or volatility <= 0:
        return {"state": "INSUFFICIENT_VOLATILITY", "bars": len(rows)}
    recent = rows[-window:]
    width = max(x["h"] for x in recent) - min(x["l"] for x in recent)
    if width <= 0:
        return {"state": "UNRESOLVED", "bars": len(rows)}
    closes = [x["c"] for x in recent]
    net = closes[-1] - closes[0]
    progress = net / width
    step_threshold = max(width * 0.012, volatility * 0.04)
    changes = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    signs = [1 if d > step_threshold else -1 if d < -step_threshold else 0
             for d in changes]
    active = [x for x in signs if x]
    reversals = sum(active[i] != active[i-1] for i in range(1, len(active)))
    prior = rows[-min(100, len(rows)):]
    highs = pivots(prior, "h", 2)
    lows = pivots(prior, "l", 2)
    swing = "UNRESOLVED"
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1]["price"] > highs[-2]["price"]
        hl = lows[-1]["price"] > lows[-2]["price"]
        lh = highs[-1]["price"] < highs[-2]["price"]
        ll = lows[-1]["price"] < lows[-2]["price"]
        swing = "UP" if hh and hl else "DOWN" if lh and ll else "MIXED"
    # Near-zero net progress despite substantial movement is an actual range
    # (not an EMA-delayed trend). Use reversals as supporting evidence.
    if abs(progress) <= 0.25 and (reversals >= 2 or abs(net) <= volatility * 0.10):
        state = "RANGE"
    elif progress >= 0.38 and net >= volatility * 0.5:
        state = "UP"
    elif progress <= -0.38 and -net >= volatility * 0.5:
        state = "DOWN"
    elif progress >= 0.25 and swing == "UP":
        state = "UP"
    elif progress <= -0.25 and swing == "DOWN":
        state = "DOWN"
    else:
        state = "UNRESOLVED"
    return {
        "state": state,
        "swing_structure": swing,
        "recent_net_change": n(net),
        "recent_net_change_pips": n(net * 100),
        "recent_progress_fraction": n(progress),
        "recent_direction_reversals": reversals,
        "recent_observed_width": n(width),
        "recent_width_in_atr": n(width / volatility),
        "recent_window_bars": len(recent),
        "atr14": n(volatility),
        "bars": len(rows),
        "last_complete_bar": rows[-1]["t"]
    }


def chart_geometry(rows, name):
    """Structure of completed OHLC candles. Local direction is kept separate.

    Prefer recent complete turning points and tolerate intrabar line overshoots.
    A new trend needs a break followed by acceptance, not a single wick.
    """
    # Full structural window, followed by a shorter local-shape window.
    # Kept separately from describe_timeframe()'s momentum lookback.
    # Daily: 12 trading weeks; 4h: 10 trading days; 1h: 6 trading days;
    # 15m: 48h; 5m: 20h; 1m: 6h. Time ranges are reported from real bars.
    scale={"1day":(60,2),"4h":(60,2),"1h":(144,2),
           "15min":(192,2),"5min":(240,3),"1min":(360,4)}
    if name not in scale or len(rows)<18:
        return {"pattern":"NOT_EVALUATED","structure":"UNRESOLVED",
                "available_closed_candles":len(rows)}
    span, radius=scale[name]
    observed=rows[-span:]
    vol=atr(observed) or 0.01
    tolerance=max(vol*0.26, 0.018 if name in ("4h","1h") else 0.009)
    hi=pivots(observed,"h",radius)
    lo=pivots(observed,"l",radius)
    # Keep both pivot age and price. Do not count unfinished swings.
    highs=hi[-4:]
    lows=lo[-4:]
    candles=len(observed)
    # Local shape is never inferred from the whole structural window alone.
    lookback=max(12,candles//2)
    recent=observed[-lookback:]
    ceiling=max(x["h"] for x in recent)
    floor=min(x["l"] for x in recent)
    price=observed[-1]["c"]
    recent_width=ceiling-floor
    # Independent high/low families: comparison uses a volatility-scaled
    # neighborhood rather than requiring precise equality.
    top2=highs[-2:] if len(highs)>=2 else []
    bot2=lows[-2:] if len(lows)>=2 else []
    descending=bool(top2 and top2[-1]["price"]<top2[0]["price"]+tolerance)
    ascending=bool(bot2 and bot2[-1]["price"]>bot2[0]["price"]-tolerance)
    top_step=(top2[-1]["price"]-top2[0]["price"]) if top2 else None
    bottom_step=(bot2[-1]["price"]-bot2[0]["price"]) if bot2 else None
    # Confirmed local squeeze requires confirmed pivots on both boundaries.
    # The boundary may be overshot by a wick; close and later follow-through
    # are more important than mathematically exact line contact.
    is_compression=bool(top2 and bot2 and descending and ascending and
        (top_step < -tolerance*0.5 or bottom_step > tolerance*0.5) and
        top2[-1]["price"] > bot2[-1]["price"]+vol*0.55 and
        max(top2[-1]["t"],bot2[-1]["t"])>=observed[max(0,candles-20)]["t"])
    # A broad, repeatedly traversed region is not a directional trend just
    # because its last 8 bars are falling. Count changes across recent closes.
    slices=max(1,len(recent)//5)
    checkpoints=[recent[k]["c"] for k in range(0,len(recent),slices)]
    if checkpoints[-1]!=recent[-1]["c"]:
        checkpoints.append(recent[-1]["c"])
    steps=[checkpoints[k]-checkpoints[k-1] for k in range(1,len(checkpoints))]
    turns=sum(steps[k]*steps[k-1]<0 for k in range(1,len(steps)) if
              abs(steps[k])>vol*.10 and abs(steps[k-1])>vol*.10)
    has_range=turns>=2 and recent_width>=vol*2
    # Assess the latest price against the confirmed support *zone*, with an
    # ATR tolerance. Require two finished bars closing beyond it for breakout.
    # A confirmed pivot low need not line up to the nearest pip.
    support=bot2[-1]["price"] if bot2 else floor
    resistance=top2[-1]["price"] if top2 else ceiling
    close_below=bool(len(observed)>=2 and
                     all(x["c"]<support-tolerance for x in observed[-2:]))
    close_above=bool(len(observed)>=2 and
                     all(x["c"]>resistance+tolerance for x in observed[-2:]))
    recent_wick_below=bool(any(x["l"]<support-tolerance for x in observed[-4:]))
    recovered=recent_wick_below and not close_below and price>=support-tolerance
    pattern=("CONVERGING_RANGE_CANDIDATE" if is_compression else
             "BROAD_RANGE_CANDIDATE" if has_range else "NO_CONFIRMED_RANGE")
    structure=("BREAKDOWN_CONFIRMED" if close_below and bot2 else
               "BREAKOUT_CONFIRMED" if close_above and top2 else
               "RANGE_WITH_LOWER_REJECTION" if recovered else
               "CONSOLIDATION" if is_compression or has_range else
               "UNRESOLVED")
    # Put the actual observation period and reasons in every result so that
    # consumers can audit each timeframe rather than receiving opaque labels.
    swing_highs=[{"t":p["t"],"price":n(p["price"])} for p in highs]
    swing_lows=[{"t":p["t"],"price":n(p["price"])} for p in lows]
    return {"pattern":pattern,"structure":structure,
            "local_direction_not_structural_trend":True,
            "analysis_window":{
                "configured_candles":span,
                "actual_completed_candles":candles,
                "window_from_jst":observed[0]["t"],
                "window_to_jst":observed[-1]["t"],
                "local_pattern_candles":len(recent),
                "local_pattern_from_jst":recent[0]["t"],
                "local_pattern_to_jst":recent[-1]["t"],
                "confirmed_swing_radius_candles":radius,
                "strict_future_data_exclusion":True},
            "chart_observations":{
                "structural_window_high":n(max(x["h"] for x in observed)),
                "structural_window_low":n(min(x["l"] for x in observed)),
                "local_window_high":n(ceiling),
                "local_window_low":n(floor),
                "local_last_close":n(price),
                "local_net_change":n(recent[-1]["c"]-recent[0]["c"]),
                "recent_swing_high_difference":n(top_step) if top_step is not None else None,
                "recent_swing_low_difference":n(bottom_step) if bottom_step is not None else None,
                "confirmed_swing_highs":swing_highs,
                "confirmed_swing_lows":swing_lows},
            "judgement_evidence":{
                "highs_non_rising_with_tolerance":descending,
                "lows_non_falling_with_tolerance":ascending,
                "converging_pivots":is_compression,
                "range_oscillations_at_least_2":has_range,
                "two_closes_below_support_zone":close_below,
                "two_closes_above_resistance_zone":close_above,
                "wick_below_support_followed_by_recovery":recovered},
            "support_zone":{"center":n(support),"tolerance":n(tolerance)},
            "resistance_zone":{"center":n(resistance),"tolerance":n(tolerance)},
            "recovered_after_wick_below_support":recovered,
            "last_two_confirmed_swing_highs":top2,
            "last_two_confirmed_swing_lows":bot2,
            "range_oscillations":turns,
            "lookback_bars":len(recent),
            "volatility_atr14":n(vol),
            "boundary_confirmation":"TWO_CLOSED_CANDLES_OUTSIDE_ATR_ADJUSTED_ZONE"}

def lower_timeframe_recovery(m5):
    """Measure a sharp intraday low and subsequent rebound in completed 5m."""
    bars=m5[-32:]
    if len(bars)<12:
        return {"status":"INSUFFICIENT_DATA"}
    lowidx=min(range(len(bars)),key=lambda i:bars[i]["l"])
    trough=bars[lowidx]["l"]
    if lowidx<3 or lowidx>=len(bars)-1:
        return {"status":"NO_CONFIRMED_POST_LOW_RECOVERY"}
    peak=max(x["h"] for x in bars[max(0,lowidx-12):lowidx])
    rebound=max(x["h"] for x in bars[lowidx+1:])
    last=bars[-1]["c"]
    prior_drop=peak-trough
    if prior_drop<=0.06:
        return {"status":"NO_SHARP_DROP"}
    fraction=(last-trough)/prior_drop
    return {"status":("REBOUND_IN_PROGRESS" if fraction>=0.25 else
                      "WEAK_REBOUND_OR_RETEST"),
            "trough_start_jst":bars[lowidx]["t"],
            "trough":n(trough),"pre_trough_high":n(peak),
            "last_complete_5m_close":n(last),
            "recovery_fraction":n(fraction),
            "post_trough_high":n(rebound),
            "low_retested":any(x["l"]<trough-0.005 for x in bars[lowidx+1:])}

def multi_timeframe_structure(daily, h4, h1, m15, m5, minute):
    # Every timeframe receives the same shape recognition algorithm, with
    # explicit scale-specific windows and two distinct output labels:
    # recent candle direction and the wider chart structure.
    ordered=(("1day",daily),("4h",h4),("1h",h1),
             ("15min",m15),("5min",m5),("1min",minute))
    frames={}
    for name,bars in ordered:
        momentum=describe_timeframe(bars,name)
        recent_direction=momentum["state"]
        shape=chart_geometry(bars,name)
        momentum["recent_candle_direction"]=recent_direction
        momentum["chart_geometry"]=shape
        structure=shape["structure"]
        if structure in ("CONSOLIDATION","RANGE_WITH_LOWER_REJECTION"):
            momentum["state"]="RANGE"
        elif structure=="BREAKDOWN_CONFIRMED":
            momentum["state"]="DOWN"
        elif structure=="BREAKOUT_CONFIRMED":
            momentum["state"]="UP"
        # Unknown structure: report local direction but do not pretend the
        # structure itself is a trend. The two labels remain available.
        frames[name]=momentum
    if frames["4h"]["state"]=="RANGE":
        parent="RANGE"
    else:
        parent=next((frames[k]["state"] for k in ("4h","1h","1day")
                      if frames[k]["state"] in ("UP","DOWN")),"UNRESOLVED")
    return frames,parent

def conditional_outlook(hourly, levels, close, direction, minute=None):
    """Historical rolling excursions, not calibrated forecasts or probabilities."""
    runs=[]
    for bar in hourly:
        if not runs or stamp(bar["t"])-stamp(runs[-1][-1]["t"]) != timedelta(hours=1):
            runs.append([])
        runs[-1].append(bar)
    result={}
    for horizon in (24,72):
        samples=[]
        for run in runs:
            for start in range(0,len(run)-horizon,horizon):
                base=run[start]["c"]
                window=run[start+1:start+horizon+1]
                high=max(b["h"] for b in window)
                low=min(b["l"] for b in window)
                samples.append((max(0,high-base),max(0,base-low),high-low))
        if len(samples)<5:
            result[str(horizon)+"h"]={"status":"INSUFFICIENT_CONTIGUOUS_SAMPLES","samples":len(samples)}
            continue
        up,down,width=(statistics.median(values) for values in zip(*samples))
        result[str(horizon)+"h"]={"status":"HISTORICAL_MEDIAN_EXCURSION_NOT_FORECAST",
            "method":"NON_OVERLAPPING_CONTIGUOUS_HOURLY_WINDOWS",
            "samples":len(samples),"lower":n(close-down),"upper":n(close+up),
            "median_up_pips":n(up*100),"median_down_pips":n(down*100),
            "median_realized_range_pips":n(width*100),"hourly_atr14":atr(hourly),
            "source_first_hour_jst":hourly[0]["t"],"source_last_hour_jst":hourly[-1]["t"],
            "direction":direction,"support":levels["support"],"resistance":levels["resistance"]}
    if minute:
        through=stamp(minute[-1]["t"])+timedelta(minutes=1)
        start=through.replace(minute=0,second=0,microsecond=0)
        reference_time=start-timedelta(minutes=1)
        reference=next((bar for bar in reversed(minute) if stamp(bar["t"])==reference_time),None)
        for horizon in (24,72):
            comparison=weekend_window_outlook(hourly, start, reference, horizon)
            if comparison:
                result[str(horizon)+"h"]["weekend_clock_comparison"]=comparison
    return result


def fx_hour_open(at):
    ny=at.astimezone(NY)
    return (ny.weekday()<4 or (ny.weekday()==4 and ny.hour<17)
            or (ny.weekday()==6 and ny.hour>=17))


def weekend_window_outlook(hourly, start, reference, horizon):
    """Compare the same weekday and hour, including the weekly FX closure."""
    deadline=start+timedelta(hours=horizon)
    open_hours=sum(fx_hour_open(start+timedelta(hours=offset)) for offset in range(horizon))
    if open_hours==horizon:
        return None
    observed={stamp(bar["t"]):bar for bar in hourly}
    up=[]; down=[]; widths=[]
    ny_start=start.astimezone(NY)
    for anchor, base in observed.items():
        window_start=anchor+timedelta(hours=1)
        ny_window_start=window_start.astimezone(NY)
        if (ny_window_start.weekday(),ny_window_start.hour)!=(ny_start.weekday(),ny_start.hour):
            continue
        if window_start+timedelta(hours=horizon)>start:
            continue
        starts=[window_start+timedelta(hours=offset) for offset in range(horizon)]
        expected=[hour for hour in starts if fx_hour_open(hour)]
        if not expected or len(expected)!=open_hours or any(hour not in observed for hour in expected):
            continue
        high=max(observed[hour]["h"] for hour in expected)
        low=min(observed[hour]["l"] for hour in expected)
        up.append(max(0,high-base["c"]))
        down.append(max(0,base["c"]-low))
        widths.append(high-low)
    result={"status":"INSUFFICIENT_MATCHED_WEEKEND_SAMPLES","samples":len(up),
            "open_hours_at_hour_boundaries":open_hours,"closed_hours":horizon-open_hours,
            "start_hour_jst":iso(start),"end_hour_jst":iso(deadline),
            "clock":"NEW_YORK_WEEKLY_FX_SESSION_EXCLUDES_HOLIDAY_OVERRIDES"}
    if len(up)>=4:
        up_mid,down_mid,width=map(statistics.median,(up,down,widths))
        result.update(status="MISSING_HOUR_BOUNDARY_REFERENCE",
                      median_up_pips=n(up_mid*100),median_down_pips=n(down_mid*100),
                      median_realized_range_pips=n(width*100))
        if reference is not None:
            price=reference["c"]
            result.update(status="MATCHED_WEEKDAY_HOUR_MEDIAN_EXCURSION",
                          reference_bar_start_jst=reference["t"],reference_price=price,
                          lower=n(price-down_mid),upper=n(price+up_mid))
    return result


def add_level_dwell(levels, five_minute):
    """Count completed five-minute closes inside each level in the latest 72 hours."""
    cutoff=stamp(five_minute[-1]["t"])-timedelta(hours=72)
    bars=[bar for bar in five_minute if stamp(bar["t"])>cutoff]
    for side in levels.values():
        for level in side:
            longest=current=0
            previous=None
            count=0
            for bar in bars:
                at=stamp(bar["t"])
                if level["low"]<=bar["c"]<=level["high"]:
                    current=current+1 if previous and at-previous==timedelta(minutes=5) else 1
                    count+=1
                    longest=max(longest,current)
                    previous=at
                else:
                    current=0
                    previous=None
            level["five_minute_dwell"]={"total_minutes":count*5,"longest_run_minutes":longest*5,
                                        "observed_bars":len(bars),"lookback_hours":72}


def long_candidates(levels, direction, close):
    if direction=="DOWN":
        return {"status":"WAIT_DOWNTREND","candidates":[]}
    candidates=[]
    for support in levels["support"]:
        if support["high"]>close: continue
        entry=support["center"]
        overhead=[r for r in levels["resistance"] if r["high"]>=entry]
        if not overhead: continue
        resistance=min(overhead,key=lambda r:r["low"])
        candidates.append({"support":support,"reference_entry":entry,
            "first_resistance":resistance,"gross_room_pips":n(max(0,resistance["low"]-entry)*100),
            "structural_invalidation_below":support["low"],
            "status":"CONDITIONAL_NOT_ORDER","macro_check_required":True})
    return {"status":"OBSERVATION_ONLY","candidates":candidates}


def six_am_structure(minute, h1, daily, asof, h4, h5, h15):
    """Reuse already completed candles through the fixed 06:00 JST cutoff."""
    if asof.hour < 9:
        return None
    baseline = asof.replace(hour=6, minute=0, second=0, microsecond=0)
    def completed_before(rows, minutes):
        limit = (baseline-timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        return rows[:bisect_right(rows, limit, key=lambda bar: bar["t"])]

    before = completed_before(minute, 1)
    if not before or stamp(before[-1]["t"])+timedelta(minutes=1) != baseline:
        return None
    h1 = completed_before(h1, 60)
    h4 = completed_before(h4, 240)
    h5 = completed_before(h5, 5)
    h15 = completed_before(h15, 15)
    daily = [bar for bar in daily if bar["t"] < baseline.date().isoformat()]
    assessments,direction=multi_timeframe_structure(daily,h4,h1,h15,h5,before)
    return {"asof_jst":iso(baseline),"parent_direction":direction,
            "timeframe_assessments":{
                name:{key: assessments[name].get(key) for key in ("state","swing_structure","atr14","last_complete_bar")}
                for name in ("1day","4h","1h")},
            "support_resistance":levels(h5,h15,h1,h4,daily,before[-1]["c"])}

def morning_chart(minute, h5, h1, h4, daily, asof, sources):
    latest = minute[-1]
    frames = {}
    background = {}
    for name, rows, size in (("1day", daily, 260), ("4h", h4, 450), ("1h", h1, 360)):
        window = rows[-size:]
        frame = describe_timeframe(window, name)
        shape = chart_geometry(window, name)
        frame["chart_geometry"] = shape
        state = {"CONSOLIDATION": "RANGE", "RANGE_WITH_LOWER_REJECTION": "RANGE",
                 "BREAKDOWN_CONFIRMED": "DOWN", "BREAKOUT_CONFIRMED": "UP"}
        frame["state"] = state.get(shape["structure"], frame["state"])
        frames[name] = frame
        low = min(window, key=lambda bar: bar["l"])
        high = max(window, key=lambda bar: bar["h"])
        background[name] = dict(bars=len(window), start=window[0]["t"], end=window[-1]["t"],
                                high=high["h"], high_at=high["t"], low=low["l"], low_at=low["t"],
                                structure_window=shape.get("analysis_window"),
                                recent_swings=shape.get("chart_observations"))

    asof_bar = stamp(latest["t"]) + timedelta(minutes=1)
    chart = dict(status="NO_CONFIRMED_WIDE_STRUCTURE", minimum_width_pips=10,
                 evaluated_windows=[])
    # Fit the same boundary model on a short and a broader window. A narrow
    # pause or an extrapolated crossed pair cannot become a trading range.
    contiguous = h5[-96:]
    gap = timedelta(minutes=5)
    timestamps = [stamp(bar["t"]) for bar in contiguous]
    for i in range(len(timestamps)-1, 0, -1):
        if timestamps[i]-timestamps[i-1] != gap:
            contiguous = contiguous[i:]
            break
    for size in sorted({min(36, len(contiguous)), len(contiguous)}):
        recent = contiguous[-size:]
        view, _ = chart_structure.scan(recent, "5min", "morning", stamp)
        pair = view.get("structure")
        chart["evaluated_windows"].append(dict(bars=len(recent), start=recent[0]["t"], end=recent[-1]["t"]))
        if not pair or pair["kind"] not in ("horizontal_range", "ascending_channel", "descending_channel"):
            continue
        upper, lower = view["boundaries"]
        def price(line):
            steps = (asof_bar-stamp(line["end"])).total_seconds()/300
            return line["end_price"] + steps*line["slope_per_bar"]
        top, bottom = price(upper), price(lower)
        width = round((top-bottom)*100, 3)
        if width < 10:
            continue
        candidate = dict(kind=pair["kind"], start=pair["start"], end=pair["end"],
                         asof_jst=iso(asof_bar), upper=top, lower=bottom, width_pips=width,
                         upper_evidence=upper, lower_evidence=lower, breakout=pair["observed_breakout"])
        if pair["kind"] == "horizontal_range":
            candidate["center"] = (top+bottom)/2
        if "structure" not in chart or (chart["structure"]["breakout"] and not candidate["breakout"]):
            chart.update(status="BOUNDARIES_OBSERVED", structure=candidate)

    ema = h5[-min(len(h5), 100):]
    if len(ema) >= 20:
        value = sum(bar["c"] for bar in ema[:20])/20
        for bar in ema[20:]:
            value += (bar["c"]-value)*2/21
        chart["ema20"] = dict(value=value, bar=ema[-1]["t"], input_bars=len(ema))
    age = (asof-stamp(latest["t"])).total_seconds()/60
    market_open = fx_hour_open(asof)
    return dict(generated_at_utc=iso(datetime.now(UTC)), instrument="USD/JPY",
                timeframes=dict(complete_5min=len(h5), complete_1h=len(h1), day_candles=len(daily)),
                data_quality=dict(usable_for_current_trading=market_open and 0 <= age <= 10,
                                  last_confirmed_1min_start_jst=latest["t"], last_close=n(latest["c"]),
                                  market_session_status="OPEN" if market_open else "WEEKLY_CLOSED",
                                  age_minutes=n(age), source_fetched_at_utc=(sources or {}).get("fetched_at")),
                market_structure=dict(timeframe_assessments=frames, morning_background=background,
                                      five_minute_structure=chart), decision={})


def evaluate(minute, hourly, daily, asof, sources=None, extra=None, native_frames=None, report_profile=None,
             compact_chart_retry=False):
    asof=asof.astimezone(JST)
    if not minute:
        raise ValueError("no_confirmed_minute_candles")
    minute=[b for b in minute if fx_hour_open(stamp(b["t"]))]
    hourly=[b for b in hourly if fx_hour_open(stamp(b["t"])) and fx_hour_open(stamp(b["t"])+timedelta(hours=1,microseconds=-1))]
    if not minute:
        raise ValueError("no_open_session_minute_candles")
    latest=minute[-1]
    age=(asof-stamp(latest["t"])).total_seconds()/60
    native_frames = native_frames or {}
    h5=native_frames.get("5min") or aggregate(minute,5)
    h15=native_frames.get("15min") or aggregate(minute,15)
    # Prefer the provider hour when available; fill gaps with complete 1-minute hours.
    h1=normalized_hourly_merge(hourly, aggregate(minute,60))
    h4=native_frames.get("4h") or aggregate(h1,240)
    if len(h5)<10 or len(h1)<10 or len(daily)<50:
        raise ValueError("insufficient_confirmed_multitimeframe_history")
    if report_profile == "0830":
        return morning_chart(minute, h5, h1, h4, daily, asof, sources)
    pl=upper_plateau(minute,asof)
    shock=shock_and_recovery(minute)
    ls=levels(h5,h15,h1,h4,daily,latest["c"])
    add_level_dwell(ls,h5)
    # Keep the legacy level inputs for the pre-existing outlook calculations.
    chart = analyze_visible_chart(minute, h5, h15, h1, h4, daily, asof, latest["c"],
                                  compact_profile=report_profile if compact_chart_retry else None)
    timeframe_states, parent_direction = multi_timeframe_structure(daily,h4,h1,h15,h5,minute)
    hour6=h1[-6:]
    ups=sum(hour6[i]["h"]>hour6[i-1]["h"] and hour6[i]["l"]>hour6[i-1]["l"]
            for i in range(1,len(hour6)))
    downs=sum(hour6[i]["h"]<hour6[i-1]["h"] and hour6[i]["l"]<hour6[i-1]["l"]
              for i in range(1,len(hour6)))
    past_up=ups>=3
    recent_fade=bool(pl and pl["subsequent_drop_pips"]>=6 and
                     latest["c"]<pl["ceiling"]-0.06 and not pl["breakout_confirmed_after"])
    recovered=bool(shock and shock["recovery_fraction"]>=0.60)
    five_rebound=lower_timeframe_recovery(h5)
    shape4=timeframe_states["4h"].get("chart_geometry",{})
    shape1=timeframe_states["1h"].get("chart_geometry",{})
    stale=age>10 or age<0
    if stale:
        phase="UNAVAILABLE_STALE"
        bias="NO_CURRENT_DIRECTION"
    elif parent_direction=="RANGE":
        phase=("HIGHER_TIMEFRAME_CONSOLIDATION_WITH_5M_REBOUND"
               if five_rebound.get("status")=="REBOUND_IN_PROGRESS"
               else "HIGHER_TIMEFRAME_CONSOLIDATION")
        bias="WAIT_FOR_RANGE_BOUNDARY_CONFIRMATION"
    elif parent_direction=="UP":
        if timeframe_states["1h"]["state"]=="RANGE":
            phase="PRIOR_UPTREND_WITH_1H_CONSOLIDATION"
            bias="RANGE_WAIT_BREAK"
        else:
            phase=("UPTREND_WITH_LOCAL_REJECTION" if recent_fade else
                   "UPTREND_WITH_LOCAL_CONSOLIDATION" if pl else "UPTREND")
            bias="UPTREND_PULLBACK_UNCONFIRMED" if recent_fade else "UP_CANDIDATE"
    elif parent_direction=="DOWN":
        if timeframe_states["1h"]["state"]=="RANGE":
            phase="PRIOR_DOWNTREND_WITH_1H_CONSOLIDATION"
            bias="RANGE_WAIT_BREAK"
        else:
            phase=("DOWNTREND_WITH_LOCAL_REBOUND" if recovered else
                   "DOWNTREND_WITH_LOCAL_CONSOLIDATION" if pl else "DOWNTREND")
            bias="DOWNTREND_REBOUND_UNCONFIRMED" if recovered else "DOWN_CANDIDATE"
    elif recent_fade and recovered:
        phase="FAILED_CEILING_WITH_SHOCK_REBOUND"
        bias="TRANSITION_NO_DIRECTIONAL_EDGE"
    elif recent_fade:
        phase="UPWARD_MOMENTUM_STALLED"
        bias="RANGE_OR_PULLBACK"
    elif recovered:
        phase="SHOCK_REBOUND_UNCONFIRMED"
        bias="TRANSITION_NO_DIRECTIONAL_EDGE"
    else:
        phase="RANGE_OR_UNRESOLVED"
        bias="NO_DIRECTIONAL_EDGE"
    # Unlike the former 6-candle rule, local pullbacks and plateaus cannot
    # override independently measured 1h/4h trend evidence.
    session=session_info(asof,minute)
    first_res=next((x for x in ls["resistance"] if x["center"]>latest["c"]+0.005),None)
    first_sup=next((x for x in ls["support"] if x["center"]<latest["c"]-0.005),None)
    # These are detected observations, never invented forecasts or guaranteed fills.
    market_open=fx_hour_open(asof)
    price_usable=not stale and market_open
    report={
        "schema_version":VERSION,
        "generated_at_utc":iso(datetime.now(UTC)),
        "analysis_asof_jst":iso(asof),
        "instrument":"USD/JPY",
        "data_quality":{"usable_for_current_trading":price_usable,
            "market_session_status":"OPEN" if market_open else "WEEKLY_CLOSED",
            "last_confirmed_1min_start_jst":latest["t"],
            "last_close":n(latest["c"]),
            "price_type":"OHLC_UNSPECIFIED_BID_ASK_MID",
            "age_minutes":n(age),
            "stale_threshold_minutes":10,
            "source_fetched_at_utc":(sources or {}).get("fetched_at"),
            "quality_flags":([] if not stale else ["STALE_PRICE_NO_CURRENT_LEVELS"])
             + ([] if len(minute)>2500 else ["SHORT_INTRADAY_ARCHIVE"] )},
        "timeframes":{"complete_5min":len(h5),"complete_15min":len(h15),
             "complete_1h":len(h1),"complete_4h":len(h4),
             "day_candles":len(daily),"hourly_atr14":atr(h1),
             "last_complete_5min":h5[-1]["t"],"last_complete_1h":h1[-1]["t"]},
        "market_structure":{"timeframe_assessments":timeframe_states,
                            "six_am_reconstruction":six_am_structure(minute,h1,daily,asof,h4,h5,h15) if not report_profile else None,
                            "parent_direction":parent_direction,
                            "higher_timeframe_chart_context":{
                                "4h":shape4,"1h":shape1},
                            "five_minute_rebound":five_rebound,
                            "hourly_higher_high_higher_low_pairs_last5":ups,
                            "hourly_lower_high_lower_low_pairs_last5":downs,
                            "prior_hours_rising":past_up,
                            "upper_stall":pl,
                            "sharp_decline_recovery":shock,
                            "support_resistance":chart["limit_candidates"]["A"],
                            "visible_chart":chart,
                            "phase":phase,
                            "directional_bias":bias},
        "session_calendar":session,
        "session_opening_reversals":session_opening_behavior(minute,asof) if not report_profile else None,
        "fundamentals":{"event_calendar":"UNAVAILABLE_UNLESS_VERIFIED_EVENT_FEED_CONNECTED",
                        "usd_rates":"NOT_CONNECTED",
                        "dxy":"NOT_CONNECTED",
                        "order_flow":"NOT_CONNECTED",
                        "cftc":"NOT_CONNECTED"},
        "decision":{"status":"EVALUATED" if price_usable else ("BLOCKED_STALE" if market_open else "BLOCKED_MARKET_CLOSED"),
           "new_short":"NOT_PROPOSED_NO_VERIFIED_MACRO_CONFIRMATION",
           "long":"NO_AUTOMATIC_ENTRY",
           "first_verified_resistance":first_res if price_usable else None,
           "first_verified_support":first_sup if price_usable else None,
           "conditional_outlook":conditional_outlook(h1,ls,latest["c"],parent_direction,minute) if price_usable and report_profile in {None, "06"} else {},
           "long_candidates":long_candidates(ls,parent_direction,latest["c"]) if price_usable and not report_profile else {},
           "prediction_24h":"NOT_CALIBRATED",
           "prediction_72h":"NOT_CALIBRATED",
           "note":"Observed price structure only. No probabilities or catalyst claims without validated inputs."}
    }
    return report


def analyze_visible_chart(minute, m5, m15, h1, h4, daily, asof, close, compact_profile=None):
    frames = {
        "1month": [] if compact_profile else chart_structure.calendar_bars(daily, asof, monthly=True),
        "1week": [] if compact_profile else chart_structure.calendar_bars(daily, asof),
        "1day": daily, "4h": h4, "1h": h1, "15min": m15,
        "5min": m5, "1min": [] if compact_profile else minute,
    }
    if compact_profile == "06":
        # The overseas report projects only these chart windows, and never uses A/B.
        frames["5min"] = frames["15min"] = []
    return chart_structure.analyze(frames, close, stamp)


def normalized_hourly_merge(provider, aggregate_hour):
    union={b["t"]:b for b in provider}
    for b in aggregate_hour:
        if b["t"] not in union:
            union[b["t"]]=b
    return [union[k] for k in sorted(union)]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--data-dir",default="data")
    parser.add_argument("--out",default="data/analysis_latest.json")
    parser.add_argument("--as-of",default=None,
                        help="ISO8601 with offset; for deterministic historical tests")
    parser.add_argument("--check-only",action="store_true")
    args=parser.parse_args()
    asof=datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(JST)
    asof=asof.astimezone(JST)
    minute,hourly,daily,sources,mix,hix=load_market(Path(args.data_dir),asof)
    report=evaluate(minute,hourly,daily,asof,
       sources={"fetched_at":sources["1min"]["fetched_at"]})
    if args.check_only:
        print(json.dumps({"data_quality":report["data_quality"],
                          "market_structure":report["market_structure"]},ensure_ascii=False))
    else:
        out=Path(args.out)
        out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        print("Analysis published:",out,"phase=",report["market_structure"]["phase"],
              "latest=",report["data_quality"]["last_confirmed_1min_start_jst"])


if __name__=="__main__":
    main()
