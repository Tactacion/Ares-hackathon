"""Unit tests for services/risk_scoring.py.

SAFETY NOTE: this engine decides alert tiers, whether a buzzer sounds and
whether a transmission is sent automatically. These tests pin down the
documented formula and thresholds; they do not validate the model itself.
This is a hackathon prototype, not a certified ATC system.

Score = NTSB_freq*40 + severity*30 + time_urgency*20 + environmental*10
"""
from datetime import datetime

import pytest

from models import Aircraft, RiskTier, UrgencyLevel, WeatherCondition
from services.risk_scoring import RiskScoringEngine


@pytest.fixture
def engine():
    return RiskScoringEngine()


def aircraft(n):
    return [Aircraft(callsign=f"UAL{i}", icao24=f"a{i}", latitude=39.8, longitude=-104.6, altitude_ft=5000,
                     velocity_kts=180, heading_deg=90, vertical_rate_fpm=0, on_ground=False, last_contact=0)
            for i in range(n)]


def weather(vis=10.0, wind=5, phenomena=()):
    return WeatherCondition(airport="KDEN", observation_time=datetime(2026, 1, 1), visibility_sm=vis, wind_speed_kts=wind,
                            wind_direction_deg=270, phenomena=list(phenomena), temperature_c=10, dewpoint_c=0,
                            altimeter_inhg=30.0, raw_metar="KDEN")


# --- the overall score --------------------------------------------------------------

def test_hand_computed_runway_incursion(engine):
    """2 aircraft 0.5 nm apart, 20 s to impact, no weather, 5 aircraft on frequency:
    0.85*40 + min(0.5+0.1+0.3+0.2, 1)*30 + 1.0*20 + 0.3*10 = 34 + 30 + 20 + 3 = 87."""
    s = engine.calculate_risk_score("RUNWAY_INCURSION", aircraft(2), None, 5, separation_nm=0.5, time_to_impact_seconds=20)
    assert s.score == 87.0
    assert s.tier == RiskTier.HIGH
    assert s.urgency == UrgencyLevel.IMMEDIATE  # time urgency >= 0.9 escalates the voice even below 90
    assert s.requires_buzzer is True and s.auto_transmit is False
    assert s.action_time_seconds == 180
    assert (s.ntsb_case_count, s.incident_percentage) == (342, 85.0)


def test_unknown_risk_type_uses_neutral_defaults(engine):
    """Unknown type: NTSB freq 0.5, severity 0.5, urgency 0.5, env 0.3 -> 20+15+10+3 = 48 (LOW)."""
    s = engine.calculate_risk_score("SOMETHING_NEW", [], None, 0)
    assert s.score == 48.0
    assert s.tier == RiskTier.LOW and s.urgency == UrgencyLevel.ADVISORY
    assert s.ntsb_case_count == 0 and s.action_time_seconds == 1800


def test_worst_case_score_stays_within_0_100(engine):
    """Every component capped at 1.0 -> the maximum is 0.85*40 + 30 + 20 + 10 = 94."""
    s = engine.calculate_risk_score("RUNWAY_INCURSION", aircraft(5), weather(vis=0.5, wind=40, phenomena=["TS", "FG"]),
                                    50, separation_nm=0.1, separation_ft=100, time_to_impact_seconds=1)
    assert s.score == 94.0
    assert s.tier == RiskTier.CRITICAL and s.auto_transmit is True
    for c in (s.severity, s.time_urgency, s.environmental):
        assert 0.0 <= c <= 1.0


# --- tier and urgency thresholds ------------------------------------------------------

@pytest.mark.parametrize("score, tier", [(100, "CRITICAL"), (90, "CRITICAL"), (89.9, "HIGH"), (70, "HIGH"),
                                         (69.9, "MEDIUM"), (50, "MEDIUM"), (49.9, "LOW"), (0, "LOW")])
def test_tier_boundaries_are_inclusive_at_the_lower_edge(engine, score, tier):
    assert engine._get_tier(score) == tier


def test_action_time_shrinks_as_tier_rises(engine):
    times = [engine._get_action_time(t) for t in ("LOW", "MEDIUM", "HIGH", "CRITICAL")]
    assert times == [1800, 600, 180, 60]


@pytest.mark.parametrize("score, urgency, level", [
    (95, 0.0, "IMMEDIATE"), (10, 0.9, "IMMEDIATE"), (75, 0.0, "URGENT"), (10, 0.7, "URGENT"),
    (55, 0.5, "ROUTINE"), (10, 0.5, "ADVISORY"),
])
def test_urgency_level_uses_score_or_time(engine, score, urgency, level):
    assert engine._get_urgency_level(score, urgency) == level


# --- monotonicity: more risk never lowers a component ------------------------------------

def test_severity_never_decreases_as_horizontal_separation_shrinks(engine):
    values = [engine._calculate_severity("OTHER", [], nm, None) for nm in (10, 2.9, 1.9, 0.9)]
    assert values == sorted(values) and values[0] < values[-1]


def test_severity_never_decreases_as_vertical_separation_shrinks(engine):
    values = [engine._calculate_severity("OTHER", [], None, ft) for ft in (5000, 1400, 900, 400)]
    assert values == sorted(values) and values[0] < values[-1]


def test_severity_grows_with_aircraft_count(engine):
    values = [engine._calculate_severity("OTHER", aircraft(n), None, None) for n in (1, 2, 3)]
    assert values == pytest.approx([0.5, 0.6, 0.7])


@pytest.mark.parametrize("tti, expected", [(0, 1.0), (30, 1.0), (31, 0.9), (60, 0.9), (61, 0.7), (120, 0.7),
                                           (121, 0.5), (300, 0.5), (301, 0.3)])
def test_time_urgency_steps(engine, tti, expected):
    assert engine._calculate_time_urgency(tti, "OTHER") == expected


def test_time_urgency_default_is_higher_for_runway_and_separation(engine):
    assert engine._calculate_time_urgency(None, "RUNWAY_INCURSION") == 0.8
    assert engine._calculate_time_urgency(None, "WAKE_TURBULENCE") == 0.5


def test_environment_rises_with_weather_and_workload(engine):
    calm = engine._calculate_environmental(weather(), 0)
    assert calm == pytest.approx(0.3)
    assert engine._calculate_environmental(weather(vis=4), 0) == pytest.approx(0.5)
    assert engine._calculate_environmental(weather(wind=20), 0) == pytest.approx(0.4)
    assert engine._calculate_environmental(weather(phenomena=["SN"]), 0) == pytest.approx(0.5)
    assert engine._calculate_environmental(None, 16) == pytest.approx(0.5)
    assert engine._calculate_environmental(weather(vis=1, wind=30, phenomena=["TS"]), 25) == 1.0


def test_light_rain_is_not_a_hazard_phenomenon(engine):
    """Only TS, SN and FG add risk; RA does not."""
    assert engine._calculate_environmental(weather(phenomena=["RA"]), 0) == pytest.approx(0.3)


# --- factor breakdown --------------------------------------------------------------------

def test_factor_contributions_sum_to_the_score(engine):
    s = engine.calculate_risk_score("SEPARATION_VIOLATION", aircraft(2), weather(vis=4), 12, separation_nm=1.5)
    factors = engine.get_risk_factors(s, "SEPARATION_VIOLATION")
    assert [f.weight for f in factors] == [0.4, 0.3, 0.2, 0.1]
    assert sum(f.contribution for f in factors) == pytest.approx(s.score, abs=0.05)
    assert "separation violation" in factors[0].description


# --- workload ------------------------------------------------------------------------------

def test_workload_with_no_traffic_is_low(engine):
    w = engine.calculate_workload_metrics(0, [])
    assert (w.workload_score, w.workload_level, w.capacity_percentage) == (0.0, "LOW", 0.0)
    assert w.workload_recommendations == []


def test_workload_is_capped_at_100_and_critical(engine):
    w = engine.calculate_workload_metrics(200, [])
    assert w.workload_score == 100.0 and w.workload_level == "CRITICAL"
    assert w.capacity_percentage == 100.0
    assert "Request additional controller support" in w.workload_recommendations


def test_workload_hand_computed():
    """55 aircraft = full sector capacity -> 60 points -> HIGH; projections +10% / +20%."""
    w = RiskScoringEngine().calculate_workload_metrics(55, [])
    assert (w.workload_score, w.workload_level) == (60.0, "HIGH")
    assert (w.projected_workload_15min, w.projected_workload_30min) == (66.0, 72.0)
