import unittest
from datetime import datetime, timedelta

import analyze_usdjpy as engine
import chart_structure as chart


class VisibleChartTests(unittest.TestCase):
    def test_same_move_across_scales_and_frames_counts_once(self):
        start = engine.stamp("2026-11-02")
        one = timedelta(minutes=1)
        base = dict(center=158.00, tolerance=.04, score=4,
                    first_reaction="2026-11-02", last_reaction="2026-11-02",
                    role_transition=False)
        zones = [
            dict(base, tf="1day", scale="short", events=[(start, start+1440*one)]),
            dict(base, tf="5min", scale="short",
                 events=[(start+10*one, start+15*one), (start+40*one, start+45*one)]),
            dict(base, tf="5min", scale="long", events=[(start+10*one, start+15*one)]),
            dict(base, center=158.045, tf="5min", scale="long",
                 events=[(start+10*one, start+15*one)]),
        ]
        merged = chart.consolidate(zones)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["independent_reactions"], 2)

    def test_reaction_excludes_touch_bar_high_and_censors_a_gap(self):
        times = [engine.stamp("2026-11-02 08:00:00")+timedelta(minutes=5*i)
                 for i in range(14)]
        outside = dict(o=158.03, h=158.05, l=158.025, c=158.03)
        rows = [outside]*14
        rows[1] = dict(o=158.03, h=158.40, l=157.97, c=158.01)
        zone = dict(low=157.99, high=158.02)
        result = chart.reactions(zone, rows, True, times)
        self.assertEqual(result["samples"], 1)
        self.assertEqual(result["hit_counts_pips"][10], 0)
        self.assertEqual(result["median_adverse_pips"], 5)
        times[-1] += timedelta(minutes=5)
        self.assertEqual(chart.reactions(zone, rows, True, times)["censored"], 1)

    def test_calendar_rejects_unfinished_and_incomplete_periods(self):
        dates = [f"2026-11-{d:02d}" for d in range(2, 14) if d not in (7, 8)]
        rows = [dict(t=d,o=1,h=2,l=1,c=2) for d in dates]
        cutoff = datetime.fromisoformat("2026-11-13T18:00:00+09:00")
        weekly = chart.calendar_bars(rows, cutoff)
        self.assertEqual([b["t"] for b in weekly], ["2026-11-02"])
        self.assertEqual(chart.calendar_bars(rows[1:], cutoff), [])

    def test_daily_view_keeps_two_different_formation_periods(self):
        from math import cos, pi

        start = datetime.fromisoformat("2020-01-01")
        rows = []
        for i in range(70):
            close = 145 + max(0, i-30)*.12 + .65*cos(i*pi/3)
            rows.append(dict(t=(start+timedelta(days=i)).date().isoformat(),
                             o=close, c=close, h=close+.09, l=close-.09))
        view, _ = chart.scan(rows, "1day", "medium", engine.stamp)
        box = next(s for s in view["structures"] if s["kind"] == "horizontal_range")
        channel = next(s for s in view["structures"] if s["kind"] == "ascending_channel")
        self.assertLess(box["end"], channel["start"])
        self.assertLess(view["start"], box["start"])
        for structure in view["structures"]:
            for boundary in structure["boundaries"]:
                self.assertEqual(rows[boundary["start_index"]]["t"], boundary["start"])
                self.assertEqual(rows[boundary["end_index"]]["t"], boundary["end"])
