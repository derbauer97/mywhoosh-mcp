import io
import json
import zipfile

from mywhoosh_mcp.library import compress, filter_library, parse_library, summarize_library


def _zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n, d in files.items():
            z.writestr(n, json.dumps(d))
    return b.getvalue()


def _w(wid, name, steps, **kw):
    return {"id": wid, "Name": name, "time": sum(s["time"] for s in steps), "workoutstepsTMap": steps, **kw}


ON = {"stepType": "E_Normal", "power": 1.15, "time": 30}
OFF = {"stepType": "E_Normal", "power": 0.5045, "time": 30}


def test_parse_summarize_filter():
    z = _zip({
        "Workouts/Categories/Anaerobic_Category_6/a.json": _w(1, "A", [ON, OFF] * 4),
        "Workouts/Categories/Beginner_Category_2/b.json": {"Id": 2, "Name": "B", "Time": 600,
            "WorkoutstepsTMap": [{"StepType": "E_Normal", "Power": 0.6, "Time": 600}]},
        "Workouts/WorkoutCategory.json": {"x": 1},
    })
    ws = parse_library(z)
    assert [w["category"] for w in ws] == ["Anaerobic", "Beginner"]
    s = summarize_library(ws[0])
    assert s["structure"] == ["4x (30s 115% + 30s 50%)"]
    assert s["peak_pct_ftp"] == 115 and s["duration_min"] == 4.0
    assert [w["id"] for w in filter_library(ws, category="anaer")] == [1]
    assert [w["id"] for w in filter_library(ws, max_duration_min=5)] == [1]
    assert [w["id"] for w in filter_library(ws, min_peak_pct=100)] == [1]
    assert summarize_library(ws[1])["structure"] == ["600s 60%"]


def test_compress():
    assert compress(["a", "a", "a"]) == ["3x (a)"]
    assert compress(["x", "a", "b", "a", "b", "y"]) == ["x", "2x (a + b)", "y"]
