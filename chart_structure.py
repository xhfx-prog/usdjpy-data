"""Describe visible USD/JPY chart geometry from completed OHLC candles."""
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, timedelta
from math import log1p, sqrt
from statistics import median

# Calendar days, including fractional days for intraday displays.
WINDOWS = {
    "1month": (365, 1826, None), "1week": (91, 365, 1826),
    "1day": (31, 183, 3653), "4h": (7, 31, 183),
    "1h": (3, 14, 91), "15min": (1, 3, 14),
    "5min": (.25, 1, 7), "1min": (1/24, .25, 1),
}
MINUTES = {"1min": 1, "5min": 5, "15min": 15, "1h": 60, "4h": 240}


def calendar_bars(daily, asof, monthly=False):
    groups = defaultdict(list)
    for bar in daily:
        day = date.fromisoformat(bar["t"][:10])
        start = day.replace(day=1) if monthly else day - timedelta(days=day.weekday())
        groups[start].append(bar)
    result = []
    for start, rows in sorted(groups.items()):
        end = ((start + timedelta(days=32)).replace(day=1)
               if monthly else start + timedelta(days=7))
        first_session = start
        while first_session.weekday() >= 5:
            first_session += timedelta(days=1)
        if end > asof.date() or rows[0]["t"][:10] != first_session.isoformat():
            continue
        # Reject internally gapped periods. Friday holidays may also be
        # conservatively omitted when there is no provider candle.
        expected = {(start + timedelta(days=i)).isoformat()
                    for i in range((end-start).days)
                    if (start + timedelta(days=i)).weekday() < 5}
        if {row["t"][:10] for row in rows} != expected:
            continue
        result.append(dict(t=start.isoformat(), end=end.isoformat(),
                           o=rows[0]["o"], c=rows[-1]["c"],
                           h=max(b["h"] for b in rows), l=min(b["l"] for b in rows)))
    return result


def swing_points(rows, radius, volatility):
    points = []
    for field, sign, opposite in (("h", 1, "l"), ("l", -1, "h")):
        for i in range(radius, len(rows)-radius):
            price = rows[i][field]
            left = rows[i-radius:i]
            right = rows[i+1:i+radius+1]
            if any(sign*(price-b[field]) <= 0 for b in left):
                continue
            if any(sign*(price-b[field]) < 0 for b in right):
                continue
            prominence = min(max(sign*(price-b[opposite]) for b in side)
                             for side in (left, right))
            if prominence >= .65*volatility:
                points.append((i, price, field, prominence))
    return sorted(points)


def fit_boundary(rows, points, side, vol):
    """Rank candidate boundaries by fit and distribution of swing evidence."""
    anchors = [p for p in points if p[2] == side]
    if len(anchors) > 48:
        anchors = [anchors[round(k*(len(anchors)-1)/47)] for k in range(48)]
    tolerance = .32*vol
    sign = 1 if side == "h" else -1
    candidates = []
    for j, (start, a, _, _) in enumerate(anchors):
        for end, b, _, _ in anchors[j+1:]:
            if end-start < 5:
                continue
            slope = (b-a)/(end-start)
            matches = [i for i, p, _, _ in anchors
                       if start <= i <= end and abs(p-a-slope*(i-start)) <= tolerance]
            error = median(abs(rows[i][side]-a-slope*(i-start)) for i in matches)
            gaps = [y-x for x, y in zip(matches, matches[1:])]
            unattended = max(gaps)/(end-start)
            score = (.38*log1p(len(matches)) - .25*unattended - .35*error/vol
                     + .10*end/max(1,len(rows)-1))
            candidates.append((score, start, end, a, b, matches))
    # The score does not depend on close breaches. Test the best-fitting
    # candidate first and stop as soon as it passes the exact candle check.
    closes = [bar["c"] for bar in rows]
    for score, start, end, a, b, matches in sorted(candidates, key=lambda x: -x[0])[:24]:
        slope = (b-a)/(end-start)
        limit = (end-start+1)*.10
        breaches = consecutive_deep = 0
        for offset, close in enumerate(closes[start:end+1]):
            penetration = sign*(close-a-slope*offset)
            consecutive_deep = consecutive_deep+1 if penetration > .55*vol else 0
            breaches += penetration > tolerance
            if breaches > limit or consecutive_deep >= 3:
                break
        else:
            return dict(side=side, start=rows[start]["t"], end=rows[end]["t"],
                        start_price=a, end_price=b, start_index=start, end_index=end,
                        slope_per_bar=slope, touches=[rows[i]["t"] for i in matches],
                        touch_indices=matches, evidence_score=round(score, 4))
    return None


def structure_pair(top, bottom, rows, vol):
    if not top or not bottom:
        return None
    start = max(top["start_index"], bottom["start_index"])
    end = min(top["end_index"], bottom["end_index"])
    span = end-start
    if span < 5:
        return None
    def price(line, i):
        return line["start_price"] + (i-line["start_index"])*line["slope_per_bar"]
    opening = price(top, start)-price(bottom, start)
    closing = price(top, end)-price(bottom, end)
    if min(opening, closing) < .6*vol:
        return None
    upper, lower = (line["slope_per_bar"]*span for line in (top, bottom))
    if closing < .78*opening and upper <= .3*vol and lower >= -.3*vol:
        kind = "triangle"
    elif max(abs(upper), abs(lower)) < min(.40*vol, .30*opening):
        kind = "horizontal_range"
    elif (upper*lower > 0 and min(abs(upper), abs(lower)) >= .55*vol
          and abs(closing-opening) < .25*opening):
        kind = "ascending_channel" if upper > 0 else "descending_channel"
    else:
        return None
    # Assess the two boundaries over the same episode. A run of movements
    # between the edges carries more evidence than old, isolated anchors.
    near = []
    outside = 0
    for i in range(start, end+1):
        bar = rows[i]
        ceiling, floor = price(top, i), price(bottom, i)
        band = min(.8*vol, .25*(ceiling-floor))
        distances = (abs(bar["h"]-ceiling), abs(bar["l"]-floor))
        edge = min(range(2), key=distances.__getitem__)
        if distances[edge] <= band and (not near or near[-1] != edge):
            near.append(edge)
        outside += max(0.0, bar["c"]-ceiling, floor-bar["c"])/vol
    overlap = span/(max(top["end_index"], bottom["end_index"]) -
                    min(top["start_index"], bottom["start_index"]))
    fit = sum(line["evidence_score"] for line in (top,bottom))/2
    interaction = log1p(max(0,len(near)-1))
    score = .55*interaction + .95*overlap + fit - 1.8*outside/(span+1)
    if score < 1.25:
        return None
    end_price = rows[end]["c"]
    breakout = None
    last_contact = max(top["end_index"], bottom["end_index"])
    for i in range(last_contact+2, min(len(rows), last_contact+span+1)):
        if price(top,i) <= price(bottom,i):
            break
        pair = rows[i-1:i+1]
        if all(bar["c"] > price(top, k)+.32*vol for k, bar in enumerate(pair, i-1)):
            breakout = dict(direction="above", confirmed=rows[i]["t"],
                            boundary_price=round(price(top, i), 5))
        elif all(bar["c"] < price(bottom, k)-.32*vol for k, bar in enumerate(pair, i-1)):
            breakout = dict(direction="below", confirmed=rows[i]["t"],
                            boundary_price=round(price(bottom, i), 5))
        if breakout:
            break
    return dict(kind=kind, start=rows[start]["t"], end=rows[end]["t"],
                opening_width=opening, closing_width=closing,
                last_formation_close=end_price, observed_breakout=breakout,
                salience=round(score, 3), common_coverage=round(overlap, 3),
                boundary_switches=max(0,len(near)-1))


def formation_candidates(rows, ranges, vol, full_lines, search_local):
    """Search overlapping local episodes independently of the display length."""
    primary = structure_pair(*full_lines, rows, vol)
    candidates = [dict(primary, boundaries=full_lines)] if primary else []
    if not search_local:
        return candidates
    windows = set()
    # Bound the number of fits independently of the available archive size.
    for length in (18, 34, 64):
        if len(rows) <= length:
            continue
        for end in (len(rows), len(rows)-length//2, len(rows)-length):
            if end >= length:
                windows.add((end-length,end))
    for start, end in sorted(windows):
        local = rows[start:end]
        local_vol = max(.001, median(ranges[start:end-1]))
        radius = min(5,max(2,round(sqrt(len(local))/4)))
        swings = swing_points(local,radius,local_vol)
        lines = [fit_boundary(local,swings,side,local_vol) for side in ("h","l")]
        pair = structure_pair(*lines,local,local_vol)
        if pair:
            boundaries = [dict(line, start_index=line["start_index"]+start,
                               end_index=line["end_index"]+start,
                               touch_indices=[i+start for i in line["touch_indices"]])
                          for line in lines]
            candidates.append(dict(pair,boundaries=boundaries))
    selected = []
    index = {bar["t"]:i for i, bar in enumerate(rows)}
    display_vol = vol
    def same_boundaries(first, second):
        if first["kind"] != second["kind"]:
            return False
        a, b = (index[first[k]] for k in ("start","end"))
        c, d = (index[second[k]] for k in ("start","end"))
        start, end = max(a,c), min(b,d)
        if end-start < .72*min(b-a,d-c):
            return False
        def price(line,i):
            return line["start_price"]+(i-line["start_index"])*line["slope_per_bar"]
        return all(abs(price(x,i)-price(y,i)) <= .65*display_vol
                   for x,y in zip(first["boundaries"],second["boundaries"])
                   for i in (start,end))

    for candidate in sorted(candidates,key=lambda item:-item["salience"]):
        if any(same_boundaries(candidate,old) for old in selected):
            continue
        selected.append(candidate)
        if len(selected) == 4:
            break
    return selected


def event_interval(bar, tf, stamp):
    at = stamp(bar["t"])
    if tf in MINUTES:
        return at, at + timedelta(minutes=MINUTES[tf])
    end = stamp(bar["end"]) if "end" in bar else at + timedelta(days=1)
    return at, end


def price_path(rows, volatility):
    """Describe completed close-based swings, recording their confirmation dates."""
    close = [bar["c"] for bar in rows]
    anchors = [(0, 0)]
    shocks = {}
    direction = 0
    pivot = extreme = 0
    local_vol = volatility
    for i in range(1,len(rows)):
        bar = rows[i]
        change = close[i]-close[i-1]
        true_range = max(bar["h"]-bar["l"], abs(bar["h"]-close[i-1]),
                         abs(bar["l"]-close[i-1]))
        shock_direction = (1 if change > 0 else -1) if abs(change) >= 2.6*local_vol else 0
        if not shock_direction and true_range >= 4*local_vol:
            # Report a two-sided excursion as such if the close recovered.
            excursions = (bar["h"]-close[i-1], close[i-1]-bar["l"])
            if max(excursions) >= 3.5*local_vol:
                shock_direction = 1 if excursions[0] > excursions[1] else -1
        if shock_direction:
            shocks[i] = dict(kind="surge" if shock_direction > 0 else "selloff",
                             date=bar["t"], close_change=round(change,5),
                             high=bar["h"],low=bar["l"])
            if i-1 > anchors[-1][0]:
                anchors.append((i-1,i))
            anchors.append((i,i))
            pivot = extreme = i
            direction = 0
        else:
            swing = 1.65*local_vol
            displacement = close[i]-close[pivot]
            if not direction and abs(displacement) >= swing:
                direction = 1 if displacement > 0 else -1
                extreme = i
            if direction and direction*(close[i]-close[extreme]) >= 0:
                extreme = i
            elif direction and direction*(close[extreme]-close[i]) >= swing:
                if extreme > anchors[-1][0]:
                    anchors.append((extreme,i))
                direction = -direction
                pivot, extreme = extreme, i
        local_vol += .12*(min(true_range,2.5*local_vol)-local_vol)
        local_vol = max(.001,local_vol)
    if direction and anchors[-1][0] < extreme < len(rows)-1:
        anchors.append((extreme,None))
    if anchors[-1][0] != len(rows)-1:
        anchors.append((len(rows)-1,None))

    phases = []
    for (start,_),(end,confirmed) in zip(anchors,anchors[1:]):
        move = close[end]-close[start]
        travel = sum(abs(close[i]-close[i-1]) for i in range(start+1,end+1))
        efficiency = abs(move)/travel if travel else 0
        move_side = 1 if move > 0 else -1
        step = max(1,(end-start+1)//4)
        checkpoints = [median(close[i:min(i+step,end+1)]) for i in range(start,end+1,step)]
        steps = [move_side*(b-a) for a,b in zip(checkpoints,checkpoints[1:])]
        coherent = (len(steps) >= 2 and sum(value > 0 for value in steps) >= .75*len(steps)
                    and (checkpoints[-1]-checkpoints[0])*move_side >= 1.35*volatility)
        if end in shocks and end-start == 1:
            kind = shocks[end]["kind"]
        elif abs(move) >= 1.8*volatility and (efficiency >= .37 or coherent) and end-start >= 3:
            kind = "uptrend" if move > 0 else "downtrend"
        else:
            kind = "directionless"
        phases.append(dict(kind=kind,start=rows[start]["t"],end=rows[end]["t"],
                           confirmed=rows[confirmed]["t"] if confirmed is not None else None,
                           change=round(move,5),efficiency=round(efficiency,3)))
    turns = []
    for a,b in zip(phases,phases[1:]):
        if {a["kind"],b["kind"]} == {"uptrend","downtrend"}:
            turns.append(dict(kind="trend_reversal",date=b["start"],
                              confirmed=b["confirmed"],direction=b["kind"]))
    return phases,list(shocks.values()),turns


def level_observations(rows, zone, volatility):
    """Replay approaches, acceptance, failed breaks and subsequent retests."""
    lo, hi = zone["low"], zone["high"]
    margin = .23*volatility
    first = rows[0]["c"] if rows else 0
    previous = 1 if first > hi+margin else -1 if first < lo-margin else 0
    accepted = attempt = run = 0
    crossed_at = None
    observed_roles = set()
    events = []
    for i in range(1,len(rows)):
        bar = rows[i]
        side = 1 if bar["c"] > hi+margin else -1 if bar["c"] < lo-margin else 0
        if previous and bar["l"] <= hi+margin and bar["h"] >= lo-margin:
            if side == previous:
                observed_roles.add(side)
                pierced = bar["l"] < lo-margin if side > 0 else bar["h"] > hi+margin
                kind = ("rejected_probe" if pierced else
                        "support_rejection" if side > 0 else "resistance_rejection")
                if accepted == side and -side in observed_roles:
                    kind = "resistance_to_support" if side > 0 else "support_to_resistance"
                    accepted = 0
                    observed_roles.discard(-side)
                if not events or events[-1]["kind"] != kind or i-events[-1]["index"] > 2:
                    events.append(dict(kind=kind,date=bar["t"],index=i))
        if side and previous and side != previous and not attempt:
            attempt, run, crossed_at = side, 1, i
        elif attempt and side == attempt:
            run += 1
            if run == 2:
                accepted = attempt
                events.append(dict(kind="breakout",date=bar["t"],direction=attempt,index=i))
        elif attempt and side == -attempt:
            if i-crossed_at <= 4:
                events.append(dict(kind="failed_breakout",date=bar["t"],direction=attempt,index=i))
            attempt = run = accepted = 0
        elif attempt and not side:
            run = 0
        if attempt and (run > 4 or i-crossed_at > 4):
            attempt = run = 0
        if side:
            previous = side
    return events


def value_shifts(rows, volatility):
    """Find sustained movement of the middle of the closing-price distribution."""
    result = []
    size = 8
    closes = [bar["c"] for bar in rows]
    for i in range(size, len(rows)-size+1, size):
        before = sorted(closes[i-size:i])
        after = sorted(closes[i:i+size])
        delta = median(after)-median(before)
        disjoint = before[-2] < after[1] or after[-2] < before[1]
        if disjoint and abs(delta) >= 2.25*volatility:
            result.append(dict(kind="value_shift",date=rows[i]["t"],
                               confirmed=rows[i+size-1]["t"],from_band=[before[1],before[-2]],
                               to_band=[after[1],after[-2]],direction=1 if delta>0 else -1))
    return result


def observed_ranges(rows, vol, shocks):
    """Require repeated body travel between stationary price areas."""
    candidates = []
    shock_dates = {event["date"] for event in shocks}
    closes = [bar["c"] for bar in rows]
    windows = {(0,len(rows))}
    for size in (16,32,64):
        for offset in (0,size//2,size):
            end = len(rows)-offset
            if 0 < size < end:
                windows.add((end-size,end))
    for start,end in sorted(windows):
        if end-start < 8 or any(b["t"] in shock_dates for b in rows[start+1:end]):
            continue
        prices = closes[start:end]
        ordered = sorted(prices)
        lo,hi = (ordered[round((len(prices)-1)*q)] for q in (.13,.87))
        width = hi-lo
        if width < 1.4*vol:
            continue
        sides = []
        for c in prices:
            side = -1 if c <= lo+.15*width else 1 if c >= hi-.15*width else 0
            if side and (not sides or sides[-1] != side):
                sides.append(side)
        drift = abs(median(prices[:len(prices)//2])-median(prices[len(prices)//2:]))
        tail = max(ordered[-1]-hi,lo-ordered[0])
        if len(sides) >= 4 and drift <= .26*width and tail <= .55*width:
            candidates.append((len(sides),start,end,lo,hi))
    selected = []
    for _,start,end,lo,hi in sorted(candidates,reverse=True):
        if any(max(0,min(end,b)-max(start,a)) >= .72*min(end-start,b-a)
               for a,b,_ in selected):
            continue
        selected.append((start,end,dict(kind="range",start=rows[start]["t"],
                                        end=rows[end-1]["t"],low=round(lo,5),high=round(hi,5))))
    return [band for _,_,band in sorted(selected)]


def supported_formations(formations, rows, shocks, phases):
    if not formations:
        return []
    index = {bar["t"]:i for i,bar in enumerate(rows)}
    retained = []
    for shape in formations:
        start,end = shape["start"],shape["end"]
        if any(start < shock["date"] <= end for shock in shocks):
            continue
        if shape["kind"] == "horizontal_range":
            # A round trip has only one change of edge. A useful range
            # should also show repeated crossings in the candle bodies.
            lower,upper = shape["boundaries"][1],shape["boundaries"][0]
            sides = []
            for i in range(index[start],index[end]+1):
                bottom,top = [line["start_price"]+(i-line["start_index"])*line["slope_per_bar"]
                              for line in (lower,upper)]
                position = (rows[i]["c"]-bottom)/(top-bottom)
                side = 1 if position >= .74 else -1 if position <= .26 else 0
                if side and (not sides or sides[-1] != side):
                    sides.append(side)
            if len(sides) < 4 or shape["boundary_switches"] < 3:
                continue
        else:
            if shape["boundary_switches"] < 3 or shape["common_coverage"] < .58:
                continue
            # A triangle spanning successive directional legs describes
            # those legs poorly even if the envelope happens to converge.
            if shape["kind"] == "triangle":
                directional = sum(
                    max(0,min(index[end],index[p["end"]])-max(index[start],index[p["start"]]))
                    for p in phases if p["kind"] in ("uptrend","downtrend"))
                if directional > .7*(index[end]-index[start]):
                    continue
                a,b = index[start],index[end]
                close = [row["c"] for row in rows[a:b+1]]
                progress = abs(close[-1]-close[0])
                if progress > .4*shape["opening_width"]:
                    continue
        retained.append(shape)
    return retained


def scan(rows, tf, scale, stamp):
    if len(rows) < 8:
        return dict(status="insufficient_bars", bars=len(rows)), []
    ranges = [max(b["h"]-b["l"], abs(b["h"]-a["c"]), abs(b["l"]-a["c"]))
              for a, b in zip(rows, rows[1:])]
    vol = max(.001, median(ranges))
    low, high = min(b["l"] for b in rows), max(b["h"] for b in rows)
    radius = min(7, max(2, round(sqrt(len(rows))/4)))
    points = swing_points(rows, radius, vol)
    full_lines = [fit_boundary(rows,points,side,vol) for side in ("h","l")]
    formations = formation_candidates(rows, ranges, vol, full_lines,
                                      tf == "1day" and scale in ("short","medium","long"))
    # Geometry contributes only when the underlying price path supports it.
    phases, shocks, turns = price_path(rows,vol)
    formations = supported_formations(formations,rows,shocks,phases)
    pair = next(iter(formations),None)
    lines = pair["boundaries"] if pair else full_lines
    typical_wick = median((b["h"]-max(b["o"], b["c"]) +
                           min(b["o"], b["c"])-b["l"])/2 for b in rows)
    chart_range = high-low
    width = max(.002, min(.38*vol, .035*chart_range,
                          .09*vol + .40*typical_wick + .007*chart_range))
    clusters = []
    for p in sorted(points, key=lambda p: p[1]):
        if not clusters or p[1]-clusters[-1][0][1] > width:
            clusters.append([])
        clusters[-1].append(p)
    prices = [b["c"] for b in rows]
    ordered_closes = sorted(prices)
    close_buckets = Counter(round(close/width) for close in prices)
    density = sorted(close_buckets, key=lambda k: (-close_buckets[k], k))
    concentration = []
    for bucket in density:
        if close_buckets[bucket] < max(4, .035*len(rows)):
            break
        if any(abs(bucket-item["bucket"]) <= 1 for item in concentration):
            continue
        members = [i for i, price in enumerate(prices) if round(price/width) == bucket]
        if members[-1]-members[0] < .18*len(rows):
            continue
        concentration.append(dict(bucket=bucket, low=min(prices[i] for i in members),
                                  high=max(prices[i] for i in members),
                                  center=median(prices[i] for i in members),
                                  close_bars=len(members), first=rows[members[0]]["t"],
                                  last=rows[members[-1]]["t"]))
        if len(concentration) == 3:
            break
    for item in concentration:
        del item["bucket"]
    zones = []
    for cluster in clusters:
        indices, values, sides, prominences = zip(*cluster)
        center = median(values)
        extreme = min(abs(center-low), abs(center-high)) <= .45*vol
        near_boundary = bool(pair and pair["kind"] == "horizontal_range" and
                             any(abs(center-line["end_price"]) <= width for line in lines))
        if len(cluster) < 2 and not extreme and max(prominences) < 2.5*vol:
            continue
        first, last = min(indices), max(indices)
        pad = max(.001, min(width*.25, typical_wick*.4))
        floor, ceiling = min(values)-pad, max(values)+pad
        dwell = (bisect_left(ordered_closes, ceiling) -
                 bisect_left(ordered_closes, floor))
        observations = sorted((i, side) for i, _, side, _ in cluster)
        flip = any(a != b and j-i > radius and
                   (max(prices[i:j]) > ceiling+vol or min(prices[i:j]) < floor-vol)
                   for (i, a), (j, b) in zip(observations, observations[1:]))
        formation = (last-first)/max(1, len(rows)-1)
        reaction = median(prominences)/vol
        straightness = 1-min(1, (max(values)-min(values))/width)
        recency = last/max(1, len(rows)-1)
        breakout = None
        if len(cluster) >= 2:
            for i in range(last+2, len(rows)):
                previous, current = prices[i-1:i+1]
                if "h" in sides and min(previous, current) > ceiling+.45*vol:
                    breakout = dict(direction="above", confirmed=rows[i]["t"])
                elif "l" in sides and max(previous, current) < floor-.45*vol:
                    breakout = dict(direction="below", confirmed=rows[i]["t"])
                if breakout:
                    break
        score = (1.1*log1p(len(cluster)) + 1.35*formation +
                 .7*min(3, reaction) + .45*straightness +
                 .65*min(1, 12*dwell/len(rows)) + .7*extreme +
                 .85*near_boundary + .55*flip + .15*recency)
        zones.append(dict(center=center, low=floor, high=ceiling, score=score,
                          tf=tf, scale=scale, first_reaction=rows[first]["t"],
                          last_reaction=rows[last]["t"], dwell_bars=dwell,
                          formation_fraction=round(formation, 4),
                          median_swing_prominence_pips=round(median(prominences)*100, 2),
                          straightness=round(straightness, 3),
                          range_boundary=near_boundary, window_extreme=extreme,
                          role_transition=flip, sides=sorted(set(sides)), observed_breakout=breakout,
                          tolerance=width,
                          events=[event_interval(rows[i], tf, stamp) for i in set(indices)]))
    families = {}
    for side in ("h", "l"):
        values = [p[1] for p in points if p[2] == side][-12:]
        changes = [b-a for a, b in zip(values, values[1:])]
        up = sum(x > .2*vol for x in changes)
        down = sum(x < -.2*vol for x in changes)
        families[side] = dict(higher=up, lower=down, comparisons=len(changes))
    major_swings = sorted(sorted(points, key=lambda p: p[3], reverse=True)[:12])
    origins = []
    for i in range(len(rows)-3):
        move = rows[i+3]["c"]-rows[i]["c"]
        if abs(move) >= 3.5*vol:
            origins.append((abs(move), i, move))
    origins.sort(reverse=True)
    selected_origins = []
    origin_indices = []
    for _, i, move in origins:
        if any(abs(i-j) <= 3 for j in origin_indices):
            continue
        origin_indices.append(i)
        selected_origins.append(dict(time=rows[i]["t"], price=rows[i]["c"],
                                     move_pips=round(100*move, 2),
                                     observed_through=rows[i+3]["t"]))
        if len(selected_origins) == 3:
            break
    ranked_zones = sorted(zones,key=lambda zone:-zone["score"])
    horizontal_bands = [{k: zone[k] for k in ("low","high","center","first_reaction",
                                             "last_reaction","sides","role_transition")}
                        for zone in ranked_zones[:8]]
    windows = observed_ranges(rows,vol,shocks)
    events = []
    for zone in horizontal_bands:
        start = bisect_left(rows,zone["first_reaction"],key=lambda bar:bar["t"])
        # The first swing is known after its pivot confirmation. Keep its
        # approach as context for the replay.
        for event in level_observations(rows[max(0,start-2):],zone,vol):
            if event["date"] < rows[min(len(rows)-1,start+radius)]["t"]:
                continue
            event.pop("index")
            events.append(dict(event,center=zone["center"]))
    observations = dict(phases=phases[-36:], ranges=windows, shocks=shocks[-16:], trend_turns=turns[-12:],
                        value_shifts=value_shifts(rows,vol)[-12:],
                        level_events=sorted((ev for ev in events if ev["kind"] not in
                                             ("support_rejection","resistance_rejection")),
                                            key=lambda ev:ev["date"])[-32:])
    return (dict(status="observed", bars=len(rows), start=rows[0]["t"],
                 end=rows[-1]["t"], volatility=round(vol, 5), range=[low, high],
                 boundaries=[line for line in lines if line], structure=pair,
                 structures=formations, price_action=observations,
                 swing_sequence=families, move_origins=selected_origins,
                 concentration_zones=concentration,
                 swings=[dict(time=rows[i]["t"], price=p, side=side)
                         for i, p, side, _ in major_swings],
                 horizontal_bands=horizontal_bands,
                 horizontal_levels=[round(z["center"],5) for z in horizontal_bands]),
            ranked_zones[:24])


def consolidate(zones):
    groups = []
    for zone in sorted(zones, key=lambda z: -z["score"]):
        for group in groups:
            anchor = group[0]
            smaller = min(zone["tolerance"], anchor["tolerance"])
            if abs(zone["center"]-anchor["center"]) <= .65*smaller:
                group.append(zone)
                break
        else:
            groups.append([zone])
    output = []
    for group in groups:
        anchor = group[0]
        intervals = sorted({event for z in group for event in z["events"]})
        # A coarse candle overlapping several distinct fine events does not
        # join those events or add another reaction.
        accepted = []
        for start, end in sorted(intervals, key=lambda x: (x[1]-x[0], x[0])):
            if not any(start < b and end > a for a, b in accepted):
                accepted.append((start, end))
        frames = sorted({z["tf"] for z in group}, key=list(WINDOWS).index)
        views = sorted({(z["tf"], z["scale"]) for z in group})
        score = anchor["score"] + .25*log1p(len(views)-1) + .3*log1p(len(frames)-1)
        output.append(dict(
            {k: v for k, v in anchor.items() if k not in {"events", "tolerance", "score"}},
            salience=round(score, 3), timeframes=frames, views=views,
            independent_reactions=len(accepted),
            first_reaction=min(z["first_reaction"] for z in group),
            last_reaction=max(z["last_reaction"] for z in group),
            role_transition=any(z["role_transition"] for z in group)))
    return sorted(output, key=lambda z: -z["salience"])


def reactions(zone, rows, support, times, adjacent=None):
    """Observe disjoint 5-minute visits with 60 minutes of continuous follow-up."""
    floor, ceiling = zone["low"], zone["high"]
    sign = 1 if support else -1
    entry = ceiling if support else floor
    opposite = "l" if support else "h"
    favorable = "h" if support else "l"
    gap = timedelta(minutes=5)
    if adjacent is None:
        adjacent = [i > 0 and t-times[i-1] == gap for i, t in enumerate(times)]
    thresholds = (10, 15, 20)
    hit_counts = dict.fromkeys(thresholds, 0)
    adverse_at_hit = {p: [] for p in thresholds}
    moves, adverse = [], []
    visits = dwell = censored = 0
    next_index = 1
    armed = bool(rows and sign*(rows[0]["c"]-entry) > 0)
    for i in range(1, len(rows)):
        if i < next_index:
            continue
        bar = rows[i]
        if (not adjacent[i] or not armed or
                bar["l"] > ceiling or bar["h"] < floor):
            armed = sign*(bar["c"]-entry) > 0
            continue
        armed = False
        visits += 1
        next_index = i+13
        if i+12 >= len(rows) or times[i+12]-times[i] != 12*gap:
            censored += 1
            continue
        follow = rows[i+1:i+13]
        dwell += sum(floor <= b["c"] <= ceiling for b in rows[i:i+13])*5
        # Touch-bar favorable highs/lows are excluded because their order is
        # unknown. Its adverse extreme and the hit-bar adverse extreme count.
        worst = max(0, sign*(entry-bar[opposite])*100)
        best = 0
        observed_hits = set()
        for b in follow:
            worst = max(worst, sign*(entry-b[opposite])*100)
            best = max(best, sign*(b[favorable]-entry)*100)
            for p in thresholds:
                if p not in observed_hits and best >= p-1e-8:
                    observed_hits.add(p)
                    hit_counts[p] += 1
                    adverse_at_hit[p].append(worst)
        moves.append(best)
        adverse.append(worst)
    return dict(visits=visits, samples=len(moves), censored=censored,
                horizon_minutes=60, assumed_entry_price=round(entry, 5),
                hit_counts_pips=hit_counts, dwell_minutes=dwell,
                median_favorable_pips=round(median(moves), 2) if moves else None,
                median_adverse_pips=round(median(adverse), 2) if adverse else None,
                median_adverse_through_hit_pips={
                    p: round(median(values), 2) if values else None
                    for p, values in adverse_at_hit.items()})


def select_distinct(zones):
    selected = []
    for z in zones:
        if all(z["high"] < s["low"] or z["low"] > s["high"] for s in selected):
            selected.append(z)
        if len(selected) == 3:
            break
    return selected


def analyze(frames, latest, stamp):
    windows, zones = {}, []
    for tf, periods in WINDOWS.items():
        rows = frames[tf]
        views = windows[tf] = {}
        if not rows:
            views["status"] = "no_completed_bars"
            continue
        starts = set()
        short_index = None
        for scale, days in zip(("short", "medium", "long"), periods):
            index = 0
            if days:
                cutoff = stamp(rows[-1]["t"])-timedelta(days=days)
                boundary = cutoff.strftime("%Y-%m-%d %H:%M:%S")[:len(rows[-1]["t"])]
                index = bisect_left(rows, boundary, key=lambda b: b["t"])
            # A calendar-short window can contain a weekend or just one month.
            index = min(index, max(0, len(rows)-8))
            if index in starts:
                views[scale] = dict(status="same_available_history", bars=len(rows)-index)
                continue
            starts.add(index)
            if scale == "short":
                short_index = index
            views[scale], local = scan(rows[index:], tf, scale, stamp)
            views[scale]["requested_calendar_days"] = days
            zones.extend(local)
        short = views["short"]
        long = views["long"]
        if short.get("status") != "observed":
            continue
        low, high = short["range"]
        vol = short["volatility"]
        reasons = []
        if latest < low-vol or latest > high+vol:
            reasons.append("outside_recent_range")
        if high-low >= 9*vol and abs(rows[-1]["c"]-rows[short_index]["c"]) >= .55*(high-low):
            reasons.append("large_displacement")
        if not any(abs(price-latest) <= 2*vol for price in short["horizontal_levels"]):
            reasons.append("no_nearby_visible_short_level")
        if len(short["horizontal_levels"]) < 2:
            reasons.append("few_visible_short_levels")
        if long.get("range") and not long["range"][0] <= latest <= long["range"][1]:
            reasons.append("outside_long_display")
        if reasons:
            views["expansion"] = dict(reasons=reasons, bars=len(rows),
                                      additional_history_available=0 not in starts)
            if 0 not in starts:
                views["extended"], extended = scan(rows, tf, "extended", stamp)
                zones.extend(extended)
    horizontal = consolidate(zones)
    a, b = {}, {}
    times5 = [stamp(bar["t"]) for bar in frames["5min"]]
    five_minutes = timedelta(minutes=5)
    adjacent5 = [i > 0 and t-times5[i-1] == five_minutes for i, t in enumerate(times5)]
    min5 = min((bar["l"] for bar in frames["5min"]), default=float("inf"))
    max5 = max((bar["h"] for bar in frames["5min"]), default=-float("inf"))
    for label, sign in (("support", -1), ("resistance", 1)):
        eligible = [dict(z, distance_pips=round(abs(z["center"]-latest)*100, 2))
                    for z in horizontal if sign*(z["center"]-latest) > 0
                    and z["salience"] >= 2.4]
        a[label] = select_distinct(sorted(eligible, key=lambda z: (-z["salience"], z["distance_pips"])))
        observed = []
        for z in eligible:
            if z["high"] < min5 or z["low"] > max5:
                continue
            stats = reactions(z, frames["5min"], sign < 0, times5, adjacent5)
            if stats["samples"] >= 3 and stats["hit_counts_pips"][10] >= 1:
                observed.append(dict(z, observations=stats))
        def observed_score(z):
            s = z["observations"]
            h = s["hit_counts_pips"]
            return ((h[10]+h[15]+h[20])/(s["samples"]+3) +
                    .2*log1p(s["samples"]) - min(100, s["median_adverse_pips"])/100)
        b[label] = select_distinct(sorted(observed, key=lambda z: (-observed_score(z), z["distance_pips"])))
    return dict(version="2.0", windows=windows, horizontal_zones=horizontal[:60],
                limit_candidates=dict(A=a, B=b,
                    B_coverage=dict(start=frames["5min"][0]["t"] if times5 else None,
                                    end=frames["5min"][-1]["t"] if times5 else None,
                                    completed_bars=len(times5)),
                    overlap={
                    side: [x["center"] for x in a[side] if any(
                        x["low"] <= y["high"] and y["low"] <= x["high"] for y in b[side])]
                    for side in a},
                    B_observation_method="Retrospective, same-sample discovery; 5m OHLC, disjoint visits, 60m contiguous follow-up, adverse extreme includes hit candle; no fills/spread modeled."))
