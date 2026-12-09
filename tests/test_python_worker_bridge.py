"""Exercise the actual existing analyzer with the same JSON shape as the private Worker."""
import json
import sys
import unittest
from unittest import mock
from datetime import timedelta
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/"cloudflare-python"))
import analyze_usdjpy as engine
from analysis_core import analyze_payload

class PythonWorkerBridgeTest(unittest.TestCase):
    def prepare(self):
        sources={}
        for interval in ("1min","1h","1day"):
            data=json.loads((ROOT/"data"/f"usdjpy_{interval}.json").read_text(encoding="utf-8"))
            sources[interval]=data["data"]["values"]
        # Supply enough real historical data; newest candle must be fully confirmed.
        latest=sorted(sources["1min"],key=lambda r:r["datetime"])[-1]["datetime"]
        now=engine.stamp(latest)+timedelta(minutes=1, seconds=10)
        return {
          "symbol":"USD/JPY","source":"USDJPY_MCP_FRESH_BUNDLE",
          "fetched_at":now.isoformat(),
          "latest_confirmed_1min_bar":latest,
          **sources
        }, now

    def test_engine_recomputes_same_candle(self):
        payload,now=self.prepare()
        result=analyze_payload(payload,now=now)
        self.assertTrue(result["full_python_engine_recomputed"])
        self.assertEqual(result["analysis_input_latest_confirmed_1min_start_jst"],
                         result["analysis"]["data_quality"]["last_confirmed_1min_start_jst"])
        self.assertIn("timeframe_assessments",result["analysis"]["market_structure"])
        self.assertEqual(result["execution"],"CLOUDFLARE_PYTHON_WORKER_INLINE")

    def test_morning_uses_focused_structure_and_keeps_the_same_candle(self):
        payload, now = self.prepare()
        payload["report_profile"] = "0830"
        with mock.patch.object(engine, "analyze_visible_chart", side_effect=AssertionError("full chart called")):
            result = analyze_payload(payload, now=now)["analysis"]
        structure = result["market_structure"]
        self.assertEqual(result["data_quality"]["last_confirmed_1min_start_jst"],
                         payload["latest_confirmed_1min_bar"])
        self.assertEqual(structure["morning_background"]["1day"]["bars"], min(260, result["timeframes"]["day_candles"]))
        self.assertEqual(set(structure["timeframe_assessments"]), {"1day", "4h", "1h"})
        chart = structure["five_minute_structure"]
        self.assertEqual(chart["ema20"]["input_bars"], 100)
        if "structure" in chart:
            self.assertGreaterEqual(chart["structure"]["width_pips"], 10)
            self.assertEqual("center" in chart["structure"],
                             chart["structure"]["kind"] == "horizontal_range")

    def test_reject_wrong_source(self):
        p,now=self.prepare()
        p["source"]="untrusted"
        with self.assertRaisesRegex(ValueError,"INVALID_SOURCE"):
            analyze_payload(p,now=now)

    def test_reject_stale_input(self):
        p,now=self.prepare()
        with self.assertRaisesRegex(ValueError,"STALE_1MIN"):
            analyze_payload(p,now=now+timedelta(minutes=5))

if __name__=="__main__": unittest.main()
