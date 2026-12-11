import asyncio
from datetime import datetime

import pytest

from mywhoosh_mcp import server as s
from mywhoosh_mcp.client import MyWhooshError

LIB = [
    {"id": 229, "name": "Extensive Anaerobic 6 x 1min", "description": "Six one minute efforts",
     "tss": 70, "time": 3420, "_steps": []},
    {"id": 5, "name": "Dup", "description": "a", "tss": 1, "time": 60, "_steps": []},
    {"id": 6, "name": "Dup", "description": "b", "tss": 1, "time": 60, "_steps": []},
]
CUSTOM = [{"Id": 1794986865, "Name": "Rad 120 Z2", "Description": "z2", "TSS": 73, "Time": 7200}]


class Fake:
    def __init__(self):
        self.created = []

    async def list_workouts(self, *a, **k):
        return CUSTOM

    async def create_task(self, **kw):
        self.created.append(kw)
        return {"status": True}

    async def list_tasks(self, lo, hi):
        return {"data": {"taskList": [
            {"TaskId": f"t{i}", "TaskType": "E_Simple_Workout", "TaskTypeId": str(c["workout_id"]),
             "TaskStartedTimeEpoc": c["start_epoch"], "TaskEndEpochTime": c["end_epoch"],
             "TaskName": c["name"], "TaskState": "E_NotStarted"}
            for i, c in enumerate(self.created)]}}


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(s, "_client", f)

    async def lib():
        return LIB
    monkeypatch.setattr(s, "_library", lib)
    return f


def run(coro):
    return asyncio.run(coro)


def test_custom_unchanged(fake):
    out = run(s.mywhoosh_schedule_workout(workout_id=1794986865, date="2026-12-13", start_time="10:00"))
    c = fake.created[0]
    assert c["workout_id"] == 1794986865 and c["name"] == "Rad 120 Z2" and c["tss"] == 73
    assert c["end_epoch"] - c["start_epoch"] == 7200
    assert out["scheduled"] and out["source"] == "custom"


def test_custom_unknown_id(fake):
    with pytest.raises(MyWhooshError, match="No custom workout"):
        run(s.mywhoosh_schedule_workout(workout_id=229, date="2026-12-13"))
    assert not fake.created


def test_library_by_id(fake):
    out = run(s.mywhoosh_schedule_workout(workout_id=229, date="2026-12-13", start_time="10:00", source="library"))
    c = fake.created[0]
    assert c["workout_id"] == 229
    assert c["name"] == "Extensive Anaerobic 6 x 1min" and c["description"] == "Six one minute efforts"
    assert c["tss"] == 70 and c["end_epoch"] - c["start_epoch"] == 3420
    assert c["start_epoch"] == int(datetime(2026, 12, 13, 10, 0, tzinfo=s._TZ).timestamp())
    assert out["scheduled"] and out["source"] == "library"


def test_library_by_name(fake):
    run(s.mywhoosh_schedule_workout(date="2026-12-13", source="library",
                                    library_name="extensive anaerobic 6 x 1min"))
    assert fake.created[0]["workout_id"] == 229


def test_library_errors(fake):
    with pytest.raises(MyWhooshError, match="No library workout"):
        run(s.mywhoosh_schedule_workout(workout_id=99999, date="2026-12-13", source="library"))
    with pytest.raises(MyWhooshError, match="Several"):
        run(s.mywhoosh_schedule_workout(date="2026-12-13", source="library", library_name="Dup"))
    with pytest.raises(MyWhooshError, match="workout_id or library_name"):
        run(s.mywhoosh_schedule_workout(date="2026-12-13", source="library"))
    with pytest.raises(MyWhooshError, match="workout_id is required"):
        run(s.mywhoosh_schedule_workout(date="2026-12-13"))
    with pytest.raises(MyWhooshError, match="date is required"):
        run(s.mywhoosh_schedule_workout(workout_id=229, source="library"))
    assert not fake.created
