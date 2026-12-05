"""Offline structural audit of synthetic ARES sector_update JSONL fixtures.

No network, flight assessment, or control functions. Never use as a live feed.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

WORKLOAD = {"LOW", "MODERATE", "HIGH", "CRITICAL"}
AIRCRAFT_NUMBERS = ("latitude", "longitude", "altitude_ft", "velocity_kts",
                    "heading_deg", "vertical_rate_fpm", "last_contact")
WEATHER_NUMBERS = ("visibility_sm", "wind_speed_kts", "wind_direction_deg",
                   "temperature_c", "dewpoint_c", "altimeter_inhg")
MAX_LINE = 4 * 1024 * 1024


def finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return "T" in value
    except ValueError:
        return False


def validate_frame(frame):
    """Return field paths and error codes; never echo source payloads."""
    errors = []

    def need(ok, path, code="invalid_type_or_value"):
        if not ok:
            errors.append({"path": path, "code": code})

    def fields(obj, path, strings=(), numbers=(), booleans=()):
        for key in strings:
            value = obj.get(key)
            need(isinstance(value, str) and bool(value.strip()), f"{path}.{key}")
        for key in numbers:
            need(finite(obj.get(key)), f"{path}.{key}")
        for key in booleans:
            need(type(obj.get(key)) is bool, f"{path}.{key}")

    if not isinstance(frame, dict) or frame.get("type") != "sector_update":
        return [{"path": "type", "code": "expected_sector_update"}]
    data = frame.get("data")
    if not isinstance(data, dict):
        return [{"path": "data", "code": "expected_object"}]
    need(timestamp(data.get("timestamp")), "data.timestamp")
    workload = data.get("controller_workload")
    need(isinstance(workload, str) and workload in WORKLOAD, "data.controller_workload")
    aircraft = data.get("aircraft")
    count = data.get("aircraft_count")
    need(type(count) is int and count >= 0, "data.aircraft_count")
    if isinstance(aircraft, list):
        need(type(count) is int and count == len(aircraft), "data.aircraft_count", "count_mismatch")
        identities = Counter()
        for i, entry in enumerate(aircraft):
            path = f"data.aircraft[{i}]"
            if not isinstance(entry, dict):
                need(False, path, "expected_object")
                continue
            fields(entry, path, ("callsign", "icao24"), AIRCRAFT_NUMBERS, ("on_ground",))
            ident = entry.get("icao24")
            if isinstance(ident, str) and ident.strip():
                identities[ident.casefold()] += 1
            if "predicted_path" in entry:
                points = entry["predicted_path"]
                need(isinstance(points, list) and all(isinstance(p, list) and len(p) == 2
                     and all(finite(v) for v in p) for p in points), path + ".predicted_path")
        need(not any(n > 1 for n in identities.values()), "data.aircraft", "duplicate_identity")
    else:
        need(False, "data.aircraft", "expected_array")
    alerts = data.get("active_alerts")
    if isinstance(alerts, list):
        for i, alert in enumerate(alerts):
            path = f"data.active_alerts[{i}]"
            if not isinstance(alert, dict):
                need(False, path, "expected_object")
                continue
            # Shared fields only: backend supports both basic and enhanced alerts.
            fields(alert, path, ("id", "risk_type", "severity", "description"))
            need(timestamp(alert.get("timestamp")), path + ".timestamp")
            refs = alert.get("aircraft_involved")
            need(isinstance(refs, list) and all(isinstance(x, str) for x in refs), path + ".aircraft_involved")
    else:
        need(False, "data.active_alerts", "expected_array")
    weather = data.get("weather")
    if "weather" not in data:
        need(False, "data.weather", "missing_field")
    elif weather is not None:
        if not isinstance(weather, dict):
            need(False, "data.weather", "expected_object_or_null")
        else:
            fields(weather, "data.weather", ("airport", "raw_metar"), WEATHER_NUMBERS)
            need(timestamp(weather.get("observation_time")), "data.weather.observation_time")
            need("ceiling_ft" in weather and (weather["ceiling_ft"] is None or finite(weather["ceiling_ft"])), "data.weather.ceiling_ft")
            phenomena = weather.get("phenomena")
            need(isinstance(phenomena, list) and all(isinstance(x, str) for x in phenomena), "data.weather.phenomena")
    return errors


def reject_constant(value):
    raise ValueError("nonstandard JSON constant")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def audit(stream, max_errors=20):
    """Bounded error samples; retain counts for every complete fixture record."""
    report = {"schema_version": 1, "scope": "synthetic_demo_only", "frames": 0,
              "valid_frames": 0, "invalid_frames": 0, "error_counts": {}, "examples": []}
    counts = Counter()
    line_no = 0
    while True:
        raw = stream.readline(MAX_LINE + 1)
        if not raw:
            break
        line_no += 1
        if len(raw) > MAX_LINE:
            # Drain oversized record without retaining it.
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(MAX_LINE + 1)
            issues = [{"path": "$", "code": "line_too_large"}]
        elif not raw.strip():
            continue
        else:
            try:
                frame = json.loads(raw.decode("utf-8"), parse_constant=reject_constant,
                                   object_pairs_hook=unique_object)
                issues = validate_frame(frame)
            except (UnicodeError, ValueError, RecursionError):
                issues = [{"path": "$", "code": "invalid_json"}]
        report["frames"] += 1
        if issues:
            report["invalid_frames"] += 1
            for issue in issues:
                counts[issue["code"]] += 1
                if len(report["examples"]) < max_errors:
                    report["examples"].append({"line": line_no, **issue})
        else:
            report["valid_frames"] += 1
    report["error_counts"] = dict(sorted(counts.items()))
    report["status"] = "pass" if report["frames"] and not report["invalid_frames"] else "fail"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path, help="local synthetic sector_update JSONL file")
    args = parser.parse_args()
    try:
        with args.fixture.open("rb") as stream:
            report = audit(stream)
    except OSError:
        print("Unable to read fixture", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
