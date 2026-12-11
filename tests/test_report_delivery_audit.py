import json
import unittest
from pathlib import Path

from scripts.record_delivered_report import archive_input
from scripts.verify_delivered_report import verify


class ReportDeliveryAuditTest(unittest.TestCase):
    def test_checks_body_numbers_and_archive_independently(self):
        data = Path("data")
        source = Path("control/report_deliveries/2026-12-11-1330.json")
        payload = json.loads(source.read_text())
        previous = json.loads((data / "report_snapshots/2026-12-11/delivered-0830.json").read_text())
        tfx = json.loads((data / "tfx_usdjpy.json").read_text())
        history = tfx["daily"]["history"]
        tfx["daily"]["history"] = [row for row in history if row["trade_date"] <= "2026-12-09"]
        payload["execution_started_at"] = "2026-12-11T13:46:37+09:00"
        payload["report_body"] = (
            "固定窓 +9.0 pips、161.69、161.38、31.2 pips\n"
            "支持 161.37〜161.41、161.50〜161.53、161.30、抵抗 161.75\n"
            "観測価格帯A、観測価格帯B\n"
            "TFX日次 2026-12-09 取引数量 16,123枚 建玉残高 359,191枚\n"
            "TFX週次 2026-12-01 売り 358,667枚 買い 122,772枚"
        )
        archive = archive_input(payload, source)
        result = verify(payload, archive, tfx, previous)
        self.assertEqual(result["status"], "PASS", result)
        payload["report_body"] = payload["report_body"].replace("359,191", "359,698")
        result = verify(payload, archive, tfx, previous)
        self.assertEqual(result["checks"]["tfx_daily"], "FAIL")
        self.assertEqual(result["checks"]["tfx_weekly"], "PASS")
        self.assertEqual(result["checks"]["archive"], "FAIL")
