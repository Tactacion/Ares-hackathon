# ARES - Aerial Risk Evaluation System

A demo air traffic control dashboard for the airspace around Denver (KDEN). A FastAPI backend checks every pair of aircraft for lost separation, scores each conflict from 0 to 100, lets five rule-based agents turn the traffic picture into ATC clearances and sends those through a text-to-speech API. A React + Mapbox HUD shows the result, pushed over a WebSocket every 2 seconds.

Out of the box the traffic is a generated scenario, not live data (`backend/main.py` loads `high_workload` at startup).

![Overview: aircraft and weather enter the FastAPI backend, which turns them into alerts, clearances and speech audio for three panels of the React frontend](docs/figures/overview.svg)

*Figure 1 - where the data comes from and which frontend panel each result ends up in. The agent controller is plain rules, not an LLM. Gemini (two on-demand endpoints) and Redis (a 2 second cache for the ADS-B response) are not drawn.*

## Setup & Run

Needs Python 3, Node.js and a Redis server on `localhost:6379`.

```bash
git clone https://github.com/Tactacion/Ares-hackathon.git
cd Ares-hackathon

# 1. Redis (on macOS with Homebrew: brew services start redis)
redis-server

# 2. backend, second terminal
cd backend
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
pip install elevenlabs rich requests
python3 main.py

# 3. frontend, third terminal
cd frontend
npm install
npm run dev
```

Dashboard is on http://localhost:5173. The API is on http://localhost:8000, with FastAPI's generated docs at `/docs` and a status check at `/health`.

- the commands come from the original README, `frontend/package.json` and the `__main__` block of `backend/main.py`. They were not re-run for this write-up
- `pip install elevenlabs rich requests` is not in `requirements.txt`. `elevenlabs` and `requests` are imported when `main.py` starts (`services/voice_controller.py`, `services/voice_controller_pro.py`), `rich` on every agent cycle (`utils/console_logger.py`). The repo pins no versions for them, so these are the usual package names for those imports
- `voice_controller.py` does `from elevenlabs import generate, Voice`, so it needs an `elevenlabs` release that still has `generate` at the top level (the repo does not say which)
- no `.env` is needed to start - every field of `Settings` in `backend/config.py` has a default
- `GEMINI_API_KEY` - optional. Export it, or put it in `backend/.env` (`voice_controller_pro.py` calls `load_dotenv()`), to turn on the two Gemini endpoints (`/api/ai/analyze`, `/api/tactical/analyze`)
- `backend/.env.example` has four keys that `Settings` does not define (`OPENAI_API_KEY`, `VITE_MAPBOX_TOKEN`, `ENVIRONMENT`, `DEBUG`) and `Settings` does not set `extra`. If startup stops on a validation error about extra inputs, delete those lines from your `.env`
- the text-to-speech key and the Mapbox token are constants in the source (`voice_controller_pro.py`, `MapView.tsx`), so `ELEVENLABS_API_KEY` and `VITE_MAPBOX_TOKEN` from the `.env.example` files do nothing for the voice queue or the map
- `docker-compose.yml` describes `redis`, `backend` and `frontend` services, but the `Dockerfile`s it builds from are not in the repo, so the manual steps above are the way to run it

The header has no scenario buttons. To switch scenario, call the route behind `load_scenario()` in `backend/main.py`:

```bash
curl -X POST http://localhost:8000/api/simulation/scenario \
  -H "Content-Type: application/json" \
  -d '{"scenario_id": "separation_violation"}'
```

Scenario ids are `separation_violation` (6 aircraft), `high_workload` (15-25), `emergency` (5) and `approach_sequence` (5). An unknown id falls back to `separation_violation`.

## How It Works

### Traffic and weather

- aircraft - the scenario list if one is loaded. Otherwise ADS-B from `airplanes.live` (40 nm around KDEN, response cached in Redis for 2 s). If that returns nothing, generated traffic from `demo_data.py` (5 to 8 aircraft around each of 10 US airports)
- weather - the KDEN METAR from `avwx.rest`. If that fails, one of 5 canned conditions from `demo_data.py`, picked at random on every call
- scenario aircraft do not move - `create_scenario()` builds the list once and both loops reuse it
- startup loads `high_workload` and nothing sets `active_scenario_aircraft` back to `None`, so the WebSocket feed and the agent loop stay on scenario traffic. The REST routes `/api/sector/status`, `/api/risk/workload`, `/api/ai/analyze` and `/api/tactical/analyze` always call the flight tracker, so they can disagree with the map

### Sector loop, every 2 s

`websocket_endpoint()` in `backend/main.py` runs this for each connected client:

1. pick aircraft and weather (above)
2. `EnhancedRiskDetector.analyze_sector()` compares every pair. Under 3.0 nm (haversine) and under 1000 ft apart is a separation alert. It also checks for an aircraft on the ground with another on approach (runway incursion) and for visibility under 3 SM. Each alert gets a risk score (see Example) and becomes a task in `data/tasks.json`
3. workload score = `min(aircraft / 55 x 60 + 10 x critical + 5 x high + 2 x medium alerts, 100)`. 80 and up is `CRITICAL`, 60 `HIGH`, 40 `MODERATE`, below that `LOW`
4. each aircraft gets a predicted path (3 points: 30, 60 and 90 s ahead on its current heading). Airborne aircraft faster than 50 kt also get a "safe corridor" of 31 points (a 40 degree right turn over 20 nm, then 10 nm straight). The corridor has the same shape for every aircraft and does not look at any hazard
5. one `sector_update` message goes to every connected client, then the loop sleeps `flight_update_interval_sec` (2)

Tasks are deduplicated by a fingerprint of aircraft, category and priority, so a repeated alert updates `last_seen` on its task. A task not seen for 10 minutes is marked expired, but only when `GET /api/tasks` is called.

### Agent loop, every 15 s

![How it works: five rule-based agents run in a fixed order every 15 seconds, their actions go to the flight strip bay and through text-to-speech into a queue that is worked off one transmission at a time](docs/figures/how-it-works.svg)

*Figure 2 - one agent cycle and what happens to its output. The line under each agent is the condition that lets it act. Everything in green lives in process memory and is gone on restart.*

`autonomous_monitoring_loop()` recomputes alerts and workload, then calls `MultiAgentController.autonomous_cycle()`. The five agents are methods that run one after the other:

1. separation manager - pairs under 3 nm and 1000 ft get an `IMMEDIATE` climb, descend or turn. Pairs under 6 nm and 2000 ft get an `URGENT` spacing instruction. It measures distance as flat degrees x 60 (not the detector's haversine) and stops at about 5 actions
2. traffic sequencer - only with more than 10 aircraft. With more than 3 below 15,000 ft the 3 highest of them get a sequence number. With more than 5 at or above 15,000 ft, 2 random ones get a flow instruction
3. handoff coordinator - up to 2 random aircraft above 30,000 ft are told to contact the next sector on one of 4 frequencies, on every cycle
4. safety monitor - on the ground above 200 kt, or a vertical rate over 3000 fpm below 10,000 ft. It also checks NTSB risk profiles, which need a `risk_profiles.json` the repo does not have (see Issues). Stops at about 3 actions
5. workload balancer - called at workload `HIGH` or `CRITICAL`, but only acts at `CRITICAL` with more than 30 aircraft (the 2 highest above 20,000 ft are handed off)

The clearance text is picked with `random.choice` from fixed phrase templates. Every action these agents create is `IMMEDIATE` or `URGENT`, and `_execute_voice_transmissions()` voices exactly those, so every action goes to text-to-speech. Actions are kept for 1 hour and `/api/ai/actions` returns the newest 20.

### Voice

- `queue_transmission()` posts the text to `https://api.fish.audio/v1/tts` (MP3 at 128 kbit/s, one fixed reference voice) and keeps the bytes on the transmission. Playback length is estimated as `len(audio) // 16` ms
- if synthesis fails the transmission is queued without audio, with a length of `max(2000, 60 x characters)` ms
- `voice_queue_processor_loop()` in `main.py` wakes every second, pops the head of the queue, sleeps for that length (nothing is played on the server) and moves the transmission into a 10 item history
- the comms console polls `/api/voice/transmitted` every 2 s and plays the newest MP3 from `/api/voice/transmitted/{id}` in an `<audio>` element
- urgency does not change the voice - `VoiceParameters.for_urgency()` exists, but `synthesize_with_context()` sends the same payload for every urgency
- at startup a welcome transmission ("Sector saturation at 85%", a fixed string) is queued for callsign `SYSTEM`

### Frontend

- `useWebSocket.ts` connects to `ws://localhost:8000/ws`, keeps the latest `sector_update` and reconnects after a drop
- `MapView.tsx` - Mapbox GL map centred on KDEN with aircraft markers, predicted paths, corridors and range rings at 5, 10 and 20 nm. It also draws red lines between pairs closer than 5 nm and 1000 ft and dots at +2, +5 and +8 minutes, both computed in the browser
- `AlertOverlay.tsx` covers the screen with the first `CRITICAL` or `HIGH` alert
- clicking an aircraft opens `FlightDetailPanel.tsx` and a radial menu (descend, climb, slow, vector)
- `FlightStripBay.tsx` lists the agent actions (polled every 2 s), `CommsConsole.tsx` plays the audio
- the "AI SECTOR ANALYSIS" button posts to `/api/tactical/analyze` and puts the returned GeoJSON zones on the map
- the HUD header switches between the map and a plain table of the aircraft
- the frontend calls `http://localhost:8000` directly (26 places), so the `/api` and `/ws` proxy in `vite.config.ts` is not used

## What's In The Repo

```
backend/
  main.py                        FastAPI app: 41 REST routes, the /ws loop, the agent and voice loops
  config.py                      Settings (pydantic-settings), every field has a default
  models.py, task_models.py      pydantic models
  redis_client.py                JSON cache with a 2 s TTL
  services/
    risk_detector_enhanced.py    pair check -> alerts -> tasks
    risk_scoring.py              0-100 score, tiers, workload
    autonomous_controller_v2.py  the five agents
    voice_controller_pro.py      text-to-speech call and transmission queue
    simulation_manager.py        the four scenarios
    demo_data.py                 generated traffic and weather
    flight_tracker.py            ADS-B client
    weather_service.py           METAR client
    trajectory_service.py        predicted path
    navigation_service.py        safe corridor
    task_manager.py              tasks with dedupe, stored in data/tasks.json
    ntsb_analyzer.py             risk profile matcher (its data file is not in the repo)
    tactical_analyst.py          Gemini -> GeoJSON zones
    ai_copilot.py                Gemini -> text assessment
    testing_suite.py             self-checks behind /api/testing/*
  test_ws.py                     connects to /ws and prints the first message
frontend/src/
  main.tsx, App.tsx              entry point and the HUD
  hooks/useWebSocket.ts          WebSocket client
  components/                    23 files, 12 of them reachable from App.tsx
scripts/scrape_ntsb.py           writes 15 hardcoded sample records, makes no network calls
diagnose_websocket.sh            health, port and WebSocket checks against a running stack
docker-compose.yml               redis, backend and frontend services
```

The running app does not import `backend/services/autonomous_controller.py` (an earlier controller built on Claude tool calls), `backend/services/central_cortex.py`, the `backend/models/` folder (`import models` resolves to `models.py`), `frontend/src/App-Old.tsx` or 11 of the 23 components (among them `TaskPanel`, `WeatherTimeline` and `ConflictTimeline`, which the original README described). `risk_detector.py` and `voice_controller.py` are first versions that `main.py` still uses for `/api/ai/analyze`, `/api/voice/synthesize` and `/health`.

Routes, by group (FastAPI lists all of them at `/docs`):

- `/ws` - the sector feed
- `/api/sector/status`, `/api/risk/workload`, `/api/risk/scoring-info` - REST views of the same calculation
- `/api/ai/actions`, `/api/ai/status`, `/api/ai/statistics`, `/api/ai/autopilot/toggle` - the agent controller
- `/api/simulation/*` - 4 routes: list, load and reset scenarios
- `/api/voice/*` - 9 routes: queue, history, audio by id, direct synthesis
- `/api/tasks*` - 5 routes: list, get, resolve, stats, create
- `/api/testing/*` (9) and `/api/helper/*` (3) - self-checks, a separation calculator and a phraseology template filler
- `/api/ai/analyze`, `/api/tactical/analyze`, `/api/ai/command` - the LLM routes
- `/health`

## Example

![Worked example: the AAL123 and UAL456 pair, 2.04 nm and 200 ft apart, scores 28.8 + 30.0 + 20.0 + 3.0 = 81.8, tier HIGH](docs/figures/example.svg)

*Figure 3 - the score for the first pair of the `separation_violation` scenario. Illustrative: worked out from the formulas in `risk_scoring.py`, the backend was not run to produce it.*

`score = NTSB frequency x 40 + severity x 30 + time urgency x 20 + environment x 10`, each factor between 0 and 1.

- NTSB frequency - a constant per risk type, 0.72 for a separation violation
- severity - 0.5, plus 0.1 for two aircraft, 0.1 because 2.04 nm is under 3 nm, 0.3 because 200 ft is under 500 ft and 0.2 for the risk type. That is 1.2, capped at 1.0
- time urgency - time to impact is the distance over the average ground speed, 2.04 nm / (450 kt / 3600) = 16.3 s. Anything up to 30 s scores 1.0
- environment - base 0.3. Separation alerts are scored without weather, and 6 aircraft is not more than 10, so nothing is added

81.8 is tier `HIGH` (70 to 89): `action_time_seconds` is 180, `requires_buzzer` is true and `auto_transmit` is false (that needs 90). The urgency is `IMMEDIATE` because time urgency is at least 0.9.

With every factor at its cap a separation alert scores 0.72 x 40 + 30 + 20 + 0.6 x 10 = 84.8, so separation alerts are `HIGH` at most.

## Optimizations Worth Doing Next (not done here)

- `backend/main.py` `websocket_endpoint()` - every connection runs the whole detect -> score -> corridor pipeline and then broadcasts to all clients, so N open tabs mean N pipelines per tick and N updates per client. One shared background task that builds the `SectorStatus` once per tick would make it one pipeline per tick. Not done because it changes how often each client gets a message
- `backend/main.py` sector loop and agent loop - `weather_service.get_metar()` is awaited on every tick (one HTTP request per 2 s per client, 10 s timeout), while `weather_update_interval_sec = 60` in `config.py` is never read. Caching the METAR for that interval would mean 30x fewer weather requests per client, and a slow API would stop stalling the tick. Not done because cached weather is a behaviour change (the random demo weather would freeze for a minute too)
- `backend/services/task_manager.py` `create_or_update_task()` - runs once per alert per tick. Each call scans every stored task for the fingerprint and `_save_tasks()` rewrites the whole `data/tasks.json`. A fingerprint -> task dict plus one write per tick would turn O(alerts x tasks) scans and one file write per alert into O(alerts) and one write. Not done because `last_seen` on disk would lag behind memory
- `backend/main.py` `voice_queue_processor_loop()` - sleeps for the audio length while holding `queue_lock`, and `queue_transmission()` holds the same lock during the text-to-speech request (30 s timeout). The agent cycle queues its transmissions one by one, so it waits behind playback. Popping under the lock and sleeping outside it would decouple the two. Not done because it changes the interleaving and needs a run to check the queue order
- `backend/services/flight_tracker.py`, `weather_service.py`, `voice_controller_pro.py` - every request opens a new `httpx.AsyncClient`, so nothing reuses a connection. One client per service, created in `lifespan`, would. Not done because the client lifetime has to be tied to startup and shutdown
- `frontend/src/components/MapView.tsx` marker effect - every `sector_update` rebuilds the full HTML of every aircraft marker and reruns an O(n^2) pair check in the browser for the red conflict lines. Updating only position and rotation, and drawing the lines from `active_alerts`, would remove both. Not done because TSX cannot be syntax-checked here, and the browser check uses 5 nm where the backend uses 3 nm, so the lines would change

## Issues & Special Notes

All of this comes from reading the code. Nothing was run.

- the agents are `if` rules with randomly picked phrasing. `MultiAgentController.__init__` creates a Gemini model and no method calls it
- NTSB data is constant - the frequencies and case counts in `risk_scoring.py` are fixed numbers (the comment there says they would be loaded from the real database). `ntsb_analyzer.py` reads `backend/data/risk_profiles.json`, which is not in the repo and which nothing writes. `scripts/scrape_ntsb.py` writes `ntsb_accidents.json` and `risk_patterns.json` from 15 hardcoded records
- some on-screen text is fixed in the frontend: the Sector Analysis Report (a fixed text in `App.tsx`, whatever `/api/tactical/analyze` returned), the "CORTEX STREAM" box (`AIStream.tsx` rotates 10 fixed lines every 800 ms), the two storm cells on the map, and the flight detail panel's "NTSB match", aircraft type, operator and route (derived from altitude, speed, callsign prefix and heading)
- three UI actions return an error as committed: the command bar (`POST /api/ai/command` uses `aircraft_db` and `central_cortex`, which `main.py` does not define), the radial menu (`POST /api/voice/transmit` does `Priority[...]` on a plain `str` subclass, which raises `TypeError`) and, with a Gemini key set, the analysis button (`main.py` hands dicts to `TacticalAnalyst.analyze_sector()`, which reads `ac.callsign`). Without a key the analysis route returns an empty FeatureCollection
- runway incursion and low visibility alerts call `NTSBAnalyzer.find_similar_runway_incursion()` and `get_weather_accident_count()`, which the class does not have. No built-in scenario has an aircraft on the ground and the demo weather never goes under 3 SM, but a real METAR can. When it happens the sector loop logs the error and retries, so no update goes out while the condition lasts
- state - tasks go to `data/tasks.json` relative to the directory the backend is started from, and resolved or expired tasks are never deleted (`cleanup_old_tasks()` has no caller). Agent actions, the voice queue and the audio history live in memory only
- two credentials sit in source files instead of environment variables: the text-to-speech key in `voice_controller_pro.py` and the Mapbox token in `MapView.tsx`. Some routes and messages still say ElevenLabs (`/api/testing/elevenlabs-basic`, "ElevenLabs not configured") although the queue path calls Fish Audio
- older docs describe earlier states of the code: [`CURRENT_STATUS_AND_ISSUES.md`](CURRENT_STATUS_AND_ISSUES.md) (last updated 2025-11-15) and [`COMPREHENSIVE_FIX_PLAN.md`](COMPREHENSIVE_FIX_PLAN.md) are bug notes from that time (the code now has the `transmitted_at` field, the guard around `.value`, an audio route and an `<audio>` player they ask for), and [`AUTONOMOUS_AI_COMPLETE.md`](AUTONOMOUS_AI_COMPLETE.md) describes the earlier Claude tool-calling controller with 20 second cycles

## Requirements

- Python 3 and Node.js - the original README asks for Python 3.10+ and Node.js 18+. The repo itself pins neither
- Redis on `localhost:6379` (`redis_host` and `redis_port` in `backend/config.py`). The ADS-B cache in `flight_tracker.py` is its only user
- Python packages - `backend/requirements.txt` (fastapi 0.109.0, uvicorn 0.27.0, pydantic 2.6.0, pydantic-settings 2.1.0, httpx 0.26.0, redis 5.0.1, google-generativeai and others) plus `elevenlabs`, `rich` and `requests`. `ormsgpack`, `aiohttp`, `beautifulsoup4`, `pandas` and `numpy` are listed but not imported
- Node packages - `frontend/package.json` (react 18, vite 5, mapbox-gl 3, tailwindcss 3, framer-motion, lucide-react, date-fns). `deck.gl` and `react-map-gl` are listed but not imported
- network access to `api.fish.audio` for voice and to Mapbox for the map. `api.airplanes.live` and `avwx.rest` are optional because both have generated fallbacks
- a Gemini API key, only for `/api/ai/analyze` and `/api/tactical/analyze`

The original README calls this a hackathon project built for demonstration purposes and welcomes contributions and feedback. The scoring, the scenarios, the voice queue and the HUD are wired together end to end on generated traffic. The agents and the on-screen NTSB and analysis text are rule-based or fixed.

## License

MIT License - See LICENSE file for details

## Acknowledgments

- Inspired by the Princeton Hackathon project "Amelia - Cursor for Air Traffic Controllers"
- Built with Claude Code
- NTSB aviation incident database for risk analysis
- OpenSky Network for live flight data
