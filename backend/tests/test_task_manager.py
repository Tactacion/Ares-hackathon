"""Unit tests for services/task_manager.py: deduplication, lifecycle and persistence.

Each test gets its own JSON store under tmp_path.
"""
from datetime import datetime, timedelta

import pytest

from services import task_manager as tm_mod
from services.task_manager import TaskManager
from task_models import TaskCategory, TaskPriority, TaskStatus


@pytest.fixture
def tm(tmp_path):
    return TaskManager(storage_path=str(tmp_path / "data" / "tasks.json"), expiry_minutes=10)


def make(tm, icao="abc123", cat=TaskCategory.SEPARATION, prio=TaskPriority.HIGH, summary="s", **kw):
    return tm.create_or_update_task(icao, "UAL1", prio, cat, summary, "desc", **kw)


# --- deduplication ----------------------------------------------------------------------

def test_same_fingerprint_updates_instead_of_duplicating(tm):
    """The same aircraft, category and priority is one task; the latest text wins."""
    a = make(tm, summary="first", ai_action="climb")
    b = make(tm, summary="second")
    assert b.id == a.id and len(tm.tasks) == 1
    assert b.summary == "second"
    assert b.ai_action == "climb"  # not overwritten by None
    assert b.fingerprint == "abc123_SEPARATION_HIGH"


def test_different_priority_or_category_is_a_new_task(tm, monkeypatch):
    times = iter(datetime(2026, 1, 1, 0, 0, s) for s in range(10))
    _patch_clock(monkeypatch, times)
    make(tm)
    make(tm, prio=TaskPriority.LOW)
    make(tm, cat=TaskCategory.WEATHER)
    assert len(tm.tasks) == 3


def test_resolved_task_is_not_reused(tm, monkeypatch):
    times = iter(datetime(2026, 1, 1, 0, 0, s) for s in range(10))
    _patch_clock(monkeypatch, times)
    a = make(tm)
    tm.resolve_task(a.id)
    b = make(tm)
    assert b.id != a.id and b.status == TaskStatus.ACTIVE


# --- lifecycle ------------------------------------------------------------------------------

def test_resolve_marks_resolved_and_stamps_time(tm):
    t = make(tm)
    assert tm.resolve_task(t.id) is True
    assert t.status == TaskStatus.RESOLVED and t.resolved_at is not None
    assert tm.get_active_tasks() == []


def test_resolve_unknown_task_returns_false(tm):
    assert tm.resolve_task("nope") is False


def test_stale_active_tasks_expire(tm):
    t = make(tm)
    t.last_seen = datetime.now() - timedelta(minutes=11)
    fresh = make(tm, icao="fresh")
    assert tm.expire_stale_tasks() == 1
    assert t.status == TaskStatus.EXPIRED and fresh.status == TaskStatus.ACTIVE


def test_resolved_tasks_are_not_expired(tm):
    t = make(tm)
    tm.resolve_task(t.id)
    t.last_seen = datetime.now() - timedelta(hours=1)
    assert tm.expire_stale_tasks() == 0 and t.status == TaskStatus.RESOLVED


def test_cleanup_removes_only_old_finished_tasks(tm, monkeypatch):
    times = iter(datetime(2026, 1, 1, 0, 0, s) for s in range(10))
    _patch_clock(monkeypatch, times)
    old_done = make(tm, icao="a")
    tm.resolve_task(old_done.id)
    old_done.resolved_at = datetime.now() - timedelta(hours=30)
    old_active = make(tm, icao="b")
    old_active.last_seen = datetime.now() - timedelta(hours=30)
    _patch_clock(monkeypatch, iter([datetime.now()] * 10), real=True)
    assert tm.cleanup_old_tasks(hours=24) == 1
    assert old_done.id not in tm.tasks and old_active.id in tm.tasks


def test_active_tasks_sorted_high_to_low(tm, monkeypatch):
    times = iter(datetime(2026, 1, 1, 0, 0, s) for s in range(10))
    _patch_clock(monkeypatch, times)
    make(tm, icao="l", prio=TaskPriority.LOW)
    make(tm, icao="h", prio=TaskPriority.HIGH)
    make(tm, icao="m", prio=TaskPriority.MEDIUM)
    assert [t.priority for t in tm.get_active_tasks()] == [TaskPriority.HIGH, TaskPriority.MEDIUM, TaskPriority.LOW]


def test_statistics(tm, monkeypatch):
    times = iter(datetime(2026, 1, 1, 0, 0, s) for s in range(10))
    _patch_clock(monkeypatch, times)
    a = make(tm, icao="a")
    make(tm, icao="b", prio=TaskPriority.MEDIUM)
    tm.resolve_task(a.id)
    st = tm.get_statistics()
    assert st["total_tasks"] == 2 and st["active_tasks"] == 1
    assert st["medium_priority"] == 1 and st["resolved_tasks"] == 1


# --- persistence --------------------------------------------------------------------------

def test_tasks_survive_a_restart(tmp_path):
    path = str(tmp_path / "store" / "tasks.json")
    first = TaskManager(storage_path=path)
    t = make(first, summary="persist me")
    second = TaskManager(storage_path=path)
    assert second.get_task(t.id).summary == "persist me"


def test_corrupt_store_starts_empty(tmp_path):
    p = tmp_path / "tasks.json"
    p.write_text("{not json")
    assert TaskManager(storage_path=str(p)).tasks == {}


# --- known bug ---------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason="BUG: task ids are f'task_{timestamp}', so two different "
                   "tasks created in the same clock tick get the same id and the second silently "
                   "replaces the first")
def test_distinct_tasks_created_at_the_same_instant_are_both_kept(tm, monkeypatch):
    _patch_clock(monkeypatch, iter([datetime(2026, 1, 1)] * 10))
    make(tm, icao="first")
    make(tm, icao="second")
    assert len(tm.tasks) == 2


# --- helpers ----------------------------------------------------------------------------------

def _patch_clock(monkeypatch, times, real=False):
    """Replace task_manager.datetime so ids are deterministic (or restore real time)."""
    if real:
        monkeypatch.setattr(tm_mod, "datetime", datetime)
        return

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(times)
    monkeypatch.setattr(tm_mod, "datetime", Clock)
