import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import audit_demo_frames as a


def frame():
    return {"type": "sector_update", "data": {
        "timestamp": "2025-01-01T00:00:00Z", "aircraft_count": 1,
        "aircraft": [{"callsign": "SYNTH-1", "icao24": "fixture-1",
                      "latitude": 0.0, "longitude": 0.0, "altitude_ft": 0.0,
                      "velocity_kts": 0.0, "heading_deg": 0.0,
                      "vertical_rate_fpm": 0.0, "on_ground": True, "last_contact": 0.0}],
        "active_alerts": [], "controller_workload": "LOW", "weather": None}}


def lines(*frames):
    return io.BytesIO(b"\n".join(json.dumps(f).encode() for f in frames))


class AuditTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(a.validate_frame(frame()), [])
        self.assertEqual(a.audit(lines(frame()))["status"], "pass")

    def test_count_mismatch(self):
        f = frame(); f["data"]["aircraft_count"] = 2
        self.assertIn("count_mismatch", a.audit(lines(f))["error_counts"])

    def test_duplicate_identity(self):
        f = frame(); f["data"]["aircraft"].append(copy.deepcopy(f["data"]["aircraft"][0]))
        f["data"]["aircraft_count"] = 2
        self.assertIn("duplicate_identity", a.audit(lines(f))["error_counts"])

    def test_invalid_numeric_and_boolean(self):
        f = frame(); f["data"]["aircraft"][0].update(latitude=True, on_ground=1, last_contact="0")
        self.assertEqual(len(a.validate_frame(f)), 3)

    def test_nonstandard_and_duplicate_json(self):
        r = a.audit(io.BytesIO(b'{"x":NaN}\n{"x":1,"x":2}\n\xff\n'))
        self.assertEqual(r["error_counts"], {"invalid_json": 3})

    def test_overflow_number(self):
        raw = json.dumps(frame()).replace('"latitude": 0.0', '"latitude": 1e400').encode()
        self.assertEqual(a.audit(io.BytesIO(raw))["invalid_frames"], 1)
        raw = json.dumps(frame()).replace('"latitude": 0.0', '"latitude": ' + str(10**400)).encode()
        self.assertEqual(a.audit(io.BytesIO(raw))["invalid_frames"], 1)

    def test_unknown_workload_object(self):
        f = frame(); f["data"]["controller_workload"] = {}
        self.assertEqual(len(a.validate_frame(f)), 1)

    def test_alert_shared_fields(self):
        f = frame(); f["data"]["active_alerts"] = [{"id": "a", "risk_type": "synthetic", "severity": "LOW", "description": "fixture", "timestamp": "2025-01-01T00:00:00", "aircraft_involved": [], "risk_score": {}}]
        self.assertEqual(a.validate_frame(f), [])
        f["data"]["active_alerts"][0]["aircraft_involved"] = None
        self.assertEqual(len(a.validate_frame(f)), 1)

    def test_weather_contract(self):
        f = frame(); f["data"]["weather"] = {"airport": "TEST", "raw_metar": "synthetic", "observation_time": "2025-01-01T00:00:00", "ceiling_ft": None, "phenomena": [], **{k: 0 for k in a.WEATHER_NUMBERS}}
        self.assertEqual(a.validate_frame(f), [])
        del f["data"]["weather"]["ceiling_ft"]
        self.assertEqual(len(a.validate_frame(f)), 1)

    def test_oversize_and_recovery(self):
        with patch.object(a, "MAX_LINE", 1000):
            r = a.audit(io.BytesIO(b"x"*3100+b"\n"+json.dumps(frame()).encode()))
        self.assertEqual((r["frames"], r["valid_frames"], r["invalid_frames"]), (2,1,1))
        self.assertEqual(r["examples"][0]["code"], "line_too_large")

    def test_error_output_bounded_and_redacted(self):
        f = frame(); f["data"]["controller_workload"] = "SECRET-FIXTURE"
        r = a.audit(lines(*([f]*40)), max_errors=2)
        self.assertEqual(r["invalid_frames"], 40)
        self.assertEqual(len(r["examples"]), 2)
        self.assertNotIn("SECRET-FIXTURE", json.dumps(r))

    def test_empty_and_malformed(self):
        self.assertEqual(a.audit(io.BytesIO(b"\n \n"))["status"], "fail")
        self.assertEqual(a.audit(lines([], {"type": "weather_update"}))["invalid_frames"], 2)

    def test_cli(self):
        script = Path(__file__).resolve().parents[1]/"tools"/"audit_demo_frames.py"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"fixture.jsonl"
            path.write_text(json.dumps(frame()))
            good = subprocess.run([sys.executable, str(script), str(path)], capture_output=True)
            self.assertEqual(good.returncode, 0)
            path.write_text("{")
            bad = subprocess.run([sys.executable, str(script), str(path)], capture_output=True)
            self.assertEqual(bad.returncode, 1)
            self.assertEqual(json.loads(bad.stdout)["status"], "fail")

if __name__ == "__main__":
    unittest.main()
