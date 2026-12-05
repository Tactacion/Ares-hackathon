# Offline synthetic WebSocket fixture audit

The ARES frontend hook parses JSON and treats sector updates as TypeScript
`SectorStatus` objects, but the annotation does not validate the incoming data.
This offline development tool checks a bounded structural subset of the
`sector_update` envelope emitted by the backend. It deliberately does not
connect to any service or assess aircraft movements, risk, or safety.

## Usage

Create a local JSONL fixture (one synthetic sector update per line), for example:

```json
{"type":"sector_update","data":{"timestamp":"2025-01-01T00:00:00Z","aircraft_count":0,"aircraft":[],"active_alerts":[],"weather":null,"controller_workload":"LOW"}}
```

```sh
python3 tools/audit_demo_frames.py fixture.jsonl
python3 -m unittest discover -s tests -p test_demo_frame_audit.py -v
```

The audit returns a JSON summary with frame counts, error-code counts and at
most 20 examples of line numbers and field paths. Exit status 0 indicates a
nonempty fixture with no detected problems, 1 indicates invalid or empty data,
and 2 indicates a file read failure. Blank lines are ignored; the last record
may omit its newline. Records over 4 MiB are rejected and drained. Duplicate
JSON keys, nonstandard numeric constants and invalid UTF-8 are rejected.
No input field values are copied into the diagnostic output.

Checks cover the envelope, timestamp shape, workload label, required aircraft
fields and counts, duplicate case-insensitive aircraft identities, optional
predicted-path structure, weather fields and the shared subset of basic and
enhanced alert fields. Extra keys are permitted. These are fixture contract
checks, not a complete schema or a guarantee of valid physical data. This
utility must not be used to validate live aviation operations. The application,
WebSocket handling, models, risk algorithms, and voice features are unchanged.

The local submission check additionally serializes a synthetic `SectorStatus`
using the existing backend Pydantic models and passes it through the auditor.
No Redis, AI services, or live APIs are required. Full runtime integration is
outside scope.
