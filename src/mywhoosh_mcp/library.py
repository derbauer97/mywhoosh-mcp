"""MyWhoosh's built-in workout library (the ready-made workouts in the app, by category).

The app downloads a ZIP from a public CDN; its URL is listed in game-title-data
(``MyWhooshWorkoutsZipURL``). Layout: ``Workouts/Categories/<Name>_Category_<n>/<workout>.json``.
Power is stored as FTP fractions (1.15 -> 115 %), so everything here is in % FTP.
"""

from __future__ import annotations

import io
import json
import zipfile

_STEP_KEYS = ("workoutstepstmap", "workoutstepsarray", "workoutsteps")


def _lower(d: dict) -> dict:
    # ~3 % of files use PascalCase keys (older custom-style exports); normalise.
    return {k.lower(): v for k, v in d.items()}


def parse_library(zip_bytes: bytes) -> list[dict]:
    """All workouts in the library ZIP as dicts with lower-case keys plus ``category``."""
    out = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for name in zf.namelist():
            parts = name.split("/")
            if len(parts) != 4 or parts[1] != "Categories" or not name.endswith(".json"):
                continue
            try:
                w = _lower(json.loads(zf.read(name)))
            except ValueError:
                continue
            folder = parts[2]
            cat_name, _, cat_id = folder.rpartition("_Category_")
            w["category"] = cat_name or folder
            if cat_id.isdigit():
                w.setdefault("categoryid", int(cat_id))
            steps = None
            for k in _STEP_KEYS:
                v = w.get(k)
                if isinstance(v, list) and v:
                    steps = v
                    break
                if isinstance(v, dict) and v:
                    steps = list(v.values())
                    break
            w["_steps"] = sorted((_lower(s) for s in steps or []), key=lambda s: s.get("id", 0))
            out.append(w)
    return out


def _pct(x: float | None) -> int:
    return round((x or 0) * 100)


def _token(s: dict) -> str:
    t, st = int(s.get("time", 0)), s.get("steptype")
    if st in ("E_WarmUp", "E_CoolDown", "E_Ramp"):
        return f"{t}s {_pct(s.get('startpower'))}->{_pct(s.get('endpower'))}%"
    if st == "E_FreeRide":
        return f"{t}s freeride"
    return f"{t}s {_pct(s.get('power'))}%"


def compress(tokens: list[str]) -> list[str]:
    """Fold repeated runs: ['30s 115%','30s 50%']*7 -> '7x (30s 115% + 30s 50%)'."""
    out, i, n = [], 0, len(tokens)
    while i < n:
        best_cov, best_k, best_r = 1, 1, 1
        for k in range(1, 7):
            r = 1
            while i + (r + 1) * k <= n and tokens[i + r * k:i + (r + 1) * k] == tokens[i:i + k]:
                r += 1
            if r >= 2 and r * k > best_cov:
                best_cov, best_k, best_r = r * k, k, r
        if best_r >= 2:
            out.append(f"{best_r}x (" + " + ".join(tokens[i:i + best_k]) + ")")
            i += best_cov
        else:
            out.append(tokens[i])
            i += 1
    return out


def summarize_library(w: dict, include_steps: bool = False, include_messages: bool = False) -> dict:
    steps = w.get("_steps", [])
    total = sum(int(s.get("time", 0)) for s in steps)
    out = {
        "id": w.get("id"),
        "name": w.get("name"),
        "category": w.get("category"),
        "duration_min": round((w.get("time") or total) / 60, 1),
        "tss": w.get("tss"),
        "if": round(w["if"], 2) if isinstance(w.get("if"), (int, float)) else None,
        "peak_pct_ftp": max((max(_pct(s.get("power")), _pct(s.get("endpower")), _pct(s.get("startpower")))
                             for s in steps), default=0),
        "author": w.get("authorname"),
        "description": w.get("description"),
        "structure": compress([_token(s) for s in steps]),
    }
    if include_steps:
        out["steps"] = [_token(s) + (f" @{s['rpm']}rpm" if s.get("rpm") else "") for s in steps]
    if include_messages:
        out["messages"] = [m.get("message") for s in steps for m in (s.get("workoutmessage") or [])]
    return out


def filter_library(ws: list[dict], category: str | None = None, name_contains: str | None = None,
                   max_duration_min: float | None = None, min_duration_min: float | None = None,
                   min_peak_pct: float | None = None, max_peak_pct: float | None = None) -> list[dict]:
    res = []
    for w in ws:
        if category and category.lower() not in str(w.get("category", "")).lower():
            continue
        if name_contains and name_contains.lower() not in str(w.get("name", "")).lower():
            continue
        dur = (w.get("time") or sum(int(s.get("time", 0)) for s in w.get("_steps", []))) / 60
        if max_duration_min is not None and dur > max_duration_min:
            continue
        if min_duration_min is not None and dur < min_duration_min:
            continue
        if min_peak_pct is not None or max_peak_pct is not None:
            peak = max((max(_pct(s.get("power")), _pct(s.get("endpower"))) for s in w.get("_steps", [])), default=0)
            if min_peak_pct is not None and peak < min_peak_pct:
                continue
            if max_peak_pct is not None and peak > max_peak_pct:
                continue
        res.append(w)
    return sorted(res, key=lambda w: (str(w.get("category")), str(w.get("name"))))
