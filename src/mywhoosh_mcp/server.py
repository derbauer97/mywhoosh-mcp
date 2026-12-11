"""MyWhoosh MCP server (stdio): create and list custom cycling workouts."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Literal
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer

from .client import MyWhooshClient, MyWhooshError
from .library import filter_library, parse_library, summarize_library
from .workout import Block, build_workout, summarize

# httpx INFO logs would print pre-signed S3 URLs to stderr.
logging.getLogger("httpx").setLevel(logging.WARNING)

server = MCPServer(
    name="mywhoosh",
    version="0.2.0",
    instructions=(
        "Create, list, delete and schedule MyWhoosh custom cycling workouts, and browse the built-in "
        "workout library (read-only). Power is in % FTP. "
        "Workouts appear in the MyWhoosh app under Custom Workouts after a resync/restart. "
        "Calls may be issued in parallel; the server serializes writes itself."
    ),
)
_client = MyWhooshClient()

# The backend processes uploads/deletes asynchronously and rewrites the whole per-user
# workout archive; overlapping writes lose each other (verified 2026-11). All writes go
# through this lock and each one waits until the change is visible before releasing it.
_write_lock = asyncio.Lock()
_issued_ids: set[int] = set()
CONFIRM_TIMEOUT_S = 45.0
CONFIRM_INTERVAL_S = 2.0


async def _wait_for(predicate) -> list[dict] | None:
    deadline = time.monotonic() + CONFIRM_TIMEOUT_S
    while True:
        ws = await _client.list_workouts()
        if predicate(ws):
            return ws
        if time.monotonic() > deadline:
            return None
        await asyncio.sleep(CONFIRM_INTERVAL_S)


@server.tool()
async def mywhoosh_create_workout(
    name: str,
    blocks: list[Block],
    erg_mode: bool = False,
    description: str = "",
    ftp_watts: int | None = None,
) -> dict:
    """Create a custom cycling workout in MyWhoosh.

    blocks are executed in order. Power in % FTP (e.g. 90 = 90% FTP).
    erg_mode=True: trainer holds the target power (ERG). False: rider controls resistance.
    ftp_watts is optional and only used to compute kJ.
    Text (name, description, messages) is transliterated to ASCII (ö->oe, ß->ss, – -> -),
    because MyWhoosh drops all non-ASCII characters.

    Example blocks:
      {"type":"warmup","duration_s":600,"start_power":50,"end_power":75}
      {"type":"interval","duration_s":240,"power":105,"repeat":4,"rest_duration_s":180,"rest_power":55}
      {"type":"steady","duration_s":1200,"power":70,"cadence":90}
      {"type":"cooldown","duration_s":300,"start_power":65,"end_power":45}
    """
    if not blocks:
        raise MyWhooshError("blocks must not be empty")
    w = build_workout(name, blocks, description=description, erg_mode=erg_mode, ftp_watts=ftp_watts)
    async with _write_lock:
        # Ids are unix seconds (as the app does); never reuse one, an equal Id overwrites.
        taken = {x.get("Id") for x in await _client.list_workouts()} | _issued_ids
        while w["Id"] in taken:
            w["Id"] += 1
        _issued_ids.add(w["Id"])
        await _client.upload_workouts([w])
        confirmed = await _wait_for(lambda ws: any(x.get("Id") == w["Id"] for x in ws)) is not None
    out = {"confirmed": confirmed, "workout": summarize(w)}
    if not confirmed:
        out["warning"] = f"Upload accepted but not visible after {CONFIRM_TIMEOUT_S:.0f}s; check mywhoosh_list_workouts later."
    return out


def _content(w: dict) -> dict:
    """The parts an edit can change; used to see whether the stored workout shows the edit."""
    s = summarize(w, include_steps=True)
    return {k: s[k] for k in ("name", "description", "erg_mode", "duration_min", "steps")}


@server.tool()
async def mywhoosh_update_workout(
    workout_id: int,
    name: str,
    blocks: list[Block],
    erg_mode: bool = False,
    description: str = "",
    ftp_watts: int | None = None,
) -> dict:
    """Replace an existing custom workout in place (same id), e.g. to fix a typo or change targets.

    Same arguments as mywhoosh_create_workout plus workout_id; the whole workout is replaced.
    The id stays, so calendar entries keep pointing at it. Calendar entries keep their own copy
    of name and TSS, which is not updated: re-schedule if those must change.
    """
    if not blocks:
        raise MyWhooshError("blocks must not be empty")
    w = build_workout(name, blocks, description=description, erg_mode=erg_mode,
                      ftp_watts=ftp_watts, workout_id=workout_id)
    async with _write_lock:
        old = next((x for x in await _client.list_workouts() if x.get("Id") == workout_id), None)
        if old is None:
            raise MyWhooshError(f"No custom workout with id {workout_id}")
        for keep in ("IsFavorite", "CompletedCount"):
            if keep in old:
                w[keep] = old[keep]
        # An upload with an existing Id overwrites that workout instead of adding one.
        await _client.upload_workouts([w])
        want = _content(w)
        ws = await _wait_for(lambda ws: [_content(x) for x in ws if x.get("Id") == workout_id] == [want])
    out = {"confirmed": ws is not None, "workout": summarize(w),
           "previous": summarize(old, include_steps=False)}
    if ws is None:
        out["warning"] = (f"Upload accepted, but after {CONFIRM_TIMEOUT_S:.0f}s there is not exactly one "
                          f"workout with id {workout_id} showing the edit; check mywhoosh_list_workouts.")
    return out


@server.tool()
async def mywhoosh_delete_workout(workout_id: int, force: bool = False) -> dict:
    """Delete a custom cycling workout by id (see mywhoosh_list_workouts).

    If the workout is used by a training plan, nothing is deleted unless force=True.
    """
    async with _write_lock:
        ws = await _client.list_workouts()
        target = next((x for x in ws if x.get("Id") == workout_id), None)
        if target is None:
            raise MyWhooshError(f"No custom workout with id {workout_id}")
        usage = await _client.delete_usage(workout_id)
        if usage and not force:
            return {"deleted": False, "reason": "workout is referenced; pass force=True to delete anyway",
                    "used_by": usage}
        await _client.delete_workout(workout_id)
        confirmed = await _wait_for(lambda ws: all(x.get("Id") != workout_id for x in ws)) is not None
    return {"deleted": True, "confirmed": confirmed, "name": target.get("Name")}


@server.tool()
async def mywhoosh_list_workouts(include_steps: bool = False, name_contains: str | None = None) -> dict:
    """List custom cycling workouts stored in MyWhoosh (newest first).

    include_steps adds a compact per-step breakdown. name_contains filters case-insensitively.
    """
    ws = await _client.list_workouts()
    if name_contains:
        ws = [w for w in ws if name_contains.lower() in (w.get("Name") or "").lower()]
    ws.sort(key=lambda w: w.get("Id") or 0, reverse=True)
    return {
        "count": len(ws),
        **(await _client.credits()),
        "workouts": [summarize(w, include_steps) | {"created": _ts(w.get("Id"))} for w in ws],
    }


# --- built-in workout library (read-only) --------------------------------------------

_LIB_TTL_S = 3600.0
_lib_cache: tuple[float, list[dict]] | None = None


async def _library() -> list[dict]:
    global _lib_cache
    if _lib_cache is None or time.monotonic() - _lib_cache[0] > _LIB_TTL_S:
        _lib_cache = (time.monotonic(), parse_library(await _client.library_zip()))
    return _lib_cache[1]


@server.tool()
async def mywhoosh_list_library_workouts(
    category: str | None = None,
    name_contains: str | None = None,
    max_duration_min: float | None = None,
    min_duration_min: float | None = None,
    min_peak_pct_ftp: float | None = None,
    include_steps: bool = False,
) -> dict:
    """List MyWhoosh's built-in (ready-made) workouts, read-only; not the user's custom ones.

    category: case-insensitive part of the category name, e.g. "Anaerobic", "VO2max", "Sprint",
    "Threshold", "Sweetspot", "Endurance", "Tempo", "Fast Fitness". Without a category only
    the category list with counts is returned (the library has ~780 workouts). Each workout
    has a compact `structure` (repeats folded, durations in s, power in % FTP);
    include_steps adds the raw step list. Use mywhoosh_get_library_workout for one workout
    in full (description, on-screen coaching texts). These cannot be scheduled directly.
    """
    ws = await _library()
    if not (category or name_contains or max_duration_min or min_duration_min or min_peak_pct_ftp):
        cats: dict[str, int] = {}
        for w in ws:
            cats[w["category"]] = cats.get(w["category"], 0) + 1
        return {"count": len(ws), "categories": dict(sorted(cats.items())),
                "hint": "pass category=... (or name_contains) to list workouts"}
    sel = filter_library(ws, category, name_contains, max_duration_min, min_duration_min, min_peak_pct_ftp)
    return {"count": len(sel), "workouts": [summarize_library(w, include_steps) for w in sel]}


@server.tool()
async def mywhoosh_get_library_workout(workout_id: int | None = None, name: str | None = None,
                                       include_messages: bool = True) -> dict:
    """One built-in MyWhoosh workout in full: structure, steps (% FTP), description and the
    on-screen coaching messages. Pass the id from mywhoosh_list_library_workouts, or an exact
    (case-insensitive) name."""
    if workout_id is None and not name:
        raise MyWhooshError("Pass workout_id or name")
    ws = await _library()
    hits = [w for w in ws if (workout_id is not None and w.get("id") == workout_id)
            or (workout_id is None and str(w.get("name", "")).lower() == name.lower())]
    if not hits:
        raise MyWhooshError("No library workout found; use mywhoosh_list_library_workouts to search")
    return {"matches": [summarize_library(w, include_steps=True, include_messages=include_messages) for w in hits]}


def _ts(wid: int | None) -> str | None:
    # Ids are unix seconds for workouts created by the app / this server.
    if isinstance(wid, int) and 1_000_000_000 < wid < 10_000_000_000:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(wid))
    return None


# --- calendar -------------------------------------------------------------------------

_TZ = ZoneInfo(os.environ.get("MYWHOOSH_TZ", "Europe/Berlin"))


def _day_bounds(day: date) -> tuple[int, int]:
    start = datetime.combine(day, dtime.min, _TZ)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp()) - 1


def _parse_date(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise MyWhooshError(f"Invalid date {s!r}, expected YYYY-MM-DD") from e


def _tasks(resp) -> list[dict]:
    """Find the task dicts in whatever envelope the calendar API returns."""
    if isinstance(resp, list):
        if all(isinstance(x, dict) for x in resp) and any("TaskId" in x for x in resp):
            return resp
        return [t for x in resp for t in _tasks(x)]
    if isinstance(resp, dict):
        if "TaskId" in resp:
            return [resp]
        return [t for v in resp.values() for t in _tasks(v)]
    return []


def _task_summary(t: dict) -> dict:
    start = t.get("TaskStartedTimeEpoc") or 0
    end = t.get("TaskEndEpochTime") or start
    local = datetime.fromtimestamp(start, _TZ) if start else None
    return {
        "task_id": t.get("TaskId"),
        "type": t.get("TaskType"),
        "workout_id": t.get("TaskTypeId"),
        "name": t.get("TaskName"),
        "date": local.strftime("%Y-%m-%d") if local else None,
        "start": local.strftime("%H:%M") if local else None,
        "duration_min": round((end - start) / 60) if end and start else None,
        "state": t.get("TaskState"),
    }


async def _tasks_between(first: date, last: date) -> list[dict]:
    lo, _ = _day_bounds(first)
    _, hi = _day_bounds(last)
    ts = [_task_summary(t) for t in _tasks(await _client.list_tasks(lo, hi))]
    return sorted(ts, key=lambda t: (t["date"] or "", t["start"] or ""))


def _find_library_workout(ws: list[dict], workout_id: int | None, name: str | None) -> dict:
    if workout_id is None and not name:
        raise MyWhooshError("Pass workout_id or library_name for a library workout")
    if workout_id is not None:
        hits = [w for w in ws if w.get("id") == workout_id]
    else:
        hits = [w for w in ws if str(w.get("name", "")).strip().lower() == name.strip().lower()]
    if not hits:
        raise MyWhooshError("No library workout found; use mywhoosh_list_library_workouts to search")
    if len(hits) > 1:
        raise MyWhooshError(f"Several library workouts match; pass workout_id: {[w.get('id') for w in hits]}")
    return hits[0]


@server.tool()
async def mywhoosh_schedule_workout(workout_id: int | None = None, date: str = "", start_time: str = "18:00",
                                   source: Literal["custom", "library"] = "custom",
                                   library_name: str | None = None) -> dict:
    """Put a workout on the MyWhoosh calendar.

    source="custom" (default): workout_id is a custom workout (from mywhoosh_list_workouts/mywhoosh_create_workout).
    source="library": a built-in MyWhoosh workout, given by workout_id (id from
    mywhoosh_list_library_workouts) or by library_name (exact name, case-insensitive). Name,
    description, TSS and duration are taken from the library. The calendar entry references the
    library workout directly (TaskTypeId = library id); nothing is copied.
    date: YYYY-MM-DD, start_time: HH:MM, both local time (Europe/Berlin).
    """
    if not date:
        raise MyWhooshError("date is required (YYYY-MM-DD)")
    day = _parse_date(date)
    try:
        hh, mm = (int(x) for x in start_time.split(":"))
        start = datetime.combine(day, dtime(hh, mm), _TZ)
    except ValueError as e:
        raise MyWhooshError(f"Invalid start_time {start_time!r}, expected HH:MM") from e
    if source == "library":
        w = _find_library_workout(await _library(), workout_id, library_name)
        wid = int(w["id"])
        name, description = w.get("name") or "", w.get("description") or ""
        tss = w.get("tss") or 0
        duration = int(w.get("time") or sum(int(x.get("time", 0)) for x in w.get("_steps", [])))
    elif source == "custom":
        if workout_id is None:
            raise MyWhooshError("workout_id is required for custom workouts")
        w = next((x for x in await _client.list_workouts() if x.get("Id") == workout_id), None)
        if w is None:
            raise MyWhooshError(f"No custom workout with id {workout_id}")
        wid = workout_id
        name, description = w.get("Name") or "", w.get("Description") or ""
        tss, duration = w.get("TSS") or 0, int(w.get("Time") or 0)
    else:
        raise MyWhooshError(f"Unknown source {source!r}, expected 'custom' or 'library'")
    start_epoch = int(start.timestamp())
    await _client.create_task(
        workout_id=wid, name=name, description=description,
        tss=tss, start_epoch=start_epoch, end_epoch=start_epoch + duration,
    )
    workout_id = wid
    same_day = await _tasks_between(day, day)
    match = [t for t in same_day if str(t["workout_id"]) == str(workout_id)]
    return {"scheduled": bool(match), "source": source, "task": match[-1] if match else None,
            **({} if match else {"warning": "Accepted, but not found in the calendar for that day",
                                 "calendar_that_day": same_day})}


@server.tool()
async def mywhoosh_list_scheduled_workouts(start_date: str, end_date: str) -> dict:
    """List MyWhoosh calendar entries between two dates (YYYY-MM-DD, inclusive, local time)."""
    first, last = _parse_date(start_date), _parse_date(end_date)
    if last < first:
        raise MyWhooshError("end_date is before start_date")
    ts = await _tasks_between(first, last)
    return {"count": len(ts), "tasks": ts}


@server.tool()
async def mywhoosh_unschedule_workout(task_id: str) -> dict:
    """Remove a calendar entry by task_id (from mywhoosh_list_scheduled_workouts). The workout itself stays."""
    res = await _client.delete_task(task_id)
    return {"unscheduled": True, "response": res}


# --- profile / FTP ----------------------------------------------------------------------


@server.tool()
async def mywhoosh_get_profile() -> dict:
    """FTP, weight, height and best power values stored in the MyWhoosh profile.

    Workout targets in MyWhoosh are % of this FTP, so check it before planning watt targets.
    """
    pd = await _client.player_data()
    p = (pd.get("PlayerDataStruct") or {}).get("PlayerPersonalStruct") or {}
    prof = (pd.get("PlayerDataStruct") or {}).get("PlayerProfileStruct") or {}
    return {
        "ftp_watts": p.get("FtpPlayer"),
        "weight_kg": prof.get("Weight"),
        "verified_weight_kg": p.get("VerifiedWeight"),
        "height_cm": prof.get("HeightCm"),
        "best_power": {k.removeprefix("BestPower"): v for k, v in p.items()
                       if k.startswith("BestPower") and v},
        "max_power": p.get("MaxPower"),
    }


@server.tool()
async def mywhoosh_set_ftp(ftp_watts: int) -> dict:
    """Set the cycling FTP in the MyWhoosh profile (watts, 50-600).

    Rewrites the profile with only FtpPlayer changed and verifies that nothing else changed.
    """
    if not 50 <= ftp_watts <= 600:
        raise MyWhooshError("ftp_watts must be between 50 and 600")
    async with _write_lock:
        res = await _client.set_ftp(ftp_watts)
    expected = ["PlayerDataStruct.PlayerPersonalStruct.FtpPlayer"]
    ok = res["after"] == float(ftp_watts) and res["changed_fields"] in ([], expected)
    out = {"confirmed": ok, "before": res["before"], "after": res["after"]}
    if not ok:
        out["warning"] = f"Unexpected result, changed fields: {res['changed_fields']}"
    return out


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
