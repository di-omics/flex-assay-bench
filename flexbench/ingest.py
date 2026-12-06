"""Sim to real for the dyed-water run.

Predicted values come from a noise-free simulation of the same plan the robot
runs. Observed values come from:
- the Opentrons run log (App: run -> Download run log; JSON). Every group of
  strokes opens with a comment "gNNN step: note", so timing splits by step.
- a per-well plate table (CSV: Well,value) from a plate reader or from
  flexbench.photo on a top-down photo,
- the hand-made dye standard (CSV: Well,value) read the same way: its known
  fractions of the dye stock turn plate values into dye fractions.

Water results stay apart from biology results: nothing here is an assay result.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import pathlib
import re
import statistics

import numpy as np

from . import labware as L
from .sim import nominal_run

STEP_LABEL = {"compound_prep": "dye stock into the top column", "diluent": "water into the wells",
              "serial_dilution": "serial dilution (10 steps)", "stamp": "stamp to the read plate"}


# ------------------------------------------------------------------ predicted
def predicted(plan: dict) -> dict:
    sim = nominal_run(plan)
    per_step: dict[str, float] = {}
    for e in sim.events:
        if e["commandType"] == "waitForResume":
            continue
        step = None
        g = e["params"].get("group")
        if g:
            step = next(op["step"] for op in plan["ops"] if op.get("id") == g)
        if step:
            per_step[step] = per_step.get(step, 0.0) + (e["completedAt"] - e["startedAt"])
    dose = {w: m for w, m in plan["assay_map"].items() if m.get("kind") == "dose"}
    blank = [w for w, m in plan["assay_map"].items() if m.get("kind") == "blank"]
    levels = sorted({m["final_uM"] for m in dose.values()})
    folds = [levels[i + 1] / levels[i] for i in range(len(levels) - 1)]
    tip_cols = sum(plan["tip_columns"].values())
    return {"seconds": round(sim.robot_seconds(), 1), "per_step": {k: round(v, 1) for k, v in per_step.items()},
            "n_dose": len(dose), "n_blank": len(blank), "n_levels": len(levels), "fold": statistics.mean(folds),
            "top_fraction": max(levels), "bottom_fraction": min(levels), "read_volume_uL": plan["volumes_uL"]["final"],
            "tip_columns": tip_cols, "tips": tip_cols * 8,
            "dose_fraction": {w: m["final_uM"] for w, m in dose.items()}, "blank_wells": blank}


# ------------------------------------------------------------------ observed: run log
def _t(x) -> float:
    if isinstance(x, (int, float)):
        return float(x)
    return dt.datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()


def _commands(obj):
    """Find the command list in a run log, whatever wraps it."""
    if isinstance(obj, list) and obj and isinstance(obj[0], dict) and "commandType" in obj[0]:
        return obj
    if isinstance(obj, dict):
        for k in ("commands", "data"):
            if k in obj:
                found = _commands(obj[k])
                if found:
                    return found
        for v in obj.values():
            found = _commands(v)
            if found:
                return found
    return None


GROUP_RE = re.compile(r"^(g\d{3}) (\w+):")


def parse_run_log(path: pathlib.Path) -> dict:
    cmds = _commands(json.loads(pathlib.Path(path).read_text())) or []
    per_step: dict[str, float] = {}
    step, failed, motion = None, [], 0.0
    first = last = None
    for c in cmds:
        ctype = c.get("commandType")
        if ctype == "comment":
            m = GROUP_RE.match(c.get("params", {}).get("message", ""))
            step = m.group(2) if m else step
            continue
        if c.get("status") == "failed":   # listed even if it never started
            failed.append(f'{ctype} {(c.get("params") or {}).get("wellName", "")} '
                          f'{(c.get("error") or {}).get("detail", "")}'.strip())
        if c.get("startedAt") in (None, "") or c.get("completedAt") in (None, ""):   # 0 s is a valid start
            continue
        a, b = _t(c["startedAt"]), _t(c["completedAt"])
        first = a if first is None else min(first, a)
        last = b if last is None else max(last, b)
        if ctype in ("waitForResume", "pause") or step is None:
            continue
        per_step[step] = per_step.get(step, 0.0) + (b - a)
        motion += b - a
    return {"n_commands": len(cmds), "seconds": round(motion, 1), "per_step": {k: round(v, 1) for k, v in per_step.items()},
            "wall_seconds": round(last - first, 1) if first is not None else None, "failed": failed}


# ------------------------------------------------------------------ observed: plate values
def read_plate_csv(path: pathlib.Path) -> dict[str, float]:
    """Per-well values from a CSV in either shape:
    - rows "Well,value" (A1,0.52), as flexbench.photo writes;
    - a plate-reader grid: a header row 1..12 (or 1..24) and one row per plate row (A,0.51,0.49,...).
      Without a header row the columns are taken as 1, 2, 3, ... in order.
    Lines starting with # and any other text rows (reader metadata) are skipped."""
    out, header = {}, None
    with open(path, newline="") as f:
        for row in csv.reader(r for r in f if not r.startswith("#")):
            cells = [c.strip() for c in row]
            if len(cells) >= 2 and re.fullmatch(r"[A-P]\d{1,2}", cells[0]):
                try:
                    out[cells[0]] = float(cells[1])
                except ValueError:
                    pass
                continue
            rest = [c for c in cells[1:] if c]
            if len(rest) >= 6 and not re.fullmatch(r"[A-P]", cells[0] if cells else "") \
                    and rest == [str(i) for i in range(1, len(rest) + 1)]:
                header = [int(c) for c in rest]          # the grid's column numbers
                continue
            if cells and re.fullmatch(r"[A-P]", cells[0]) and len(cells) > 2:
                cols = header or list(range(1, len(cells)))
                for c, v in zip(cols, cells[1:]):
                    try:
                        out[f"{cells[0]}{c}"] = float(v)
                    except ValueError:
                        pass
    return out


def calibrate(standard: dict[str, float], known: dict[str, float], blank: float):
    """Fit value - blank = k * fraction^p on the hand standard (log-log line).
    Returns a function from a plate value to a dye fraction."""
    xs, ys = [], []
    for w, frac in known.items():
        if w in standard and standard[w] - blank > 0 and frac > 0:
            xs.append(math.log10(frac))
            ys.append(math.log10(standard[w] - blank))
    if len(xs) < 3:
        raise ValueError("need at least 3 readable standard wells")
    p, logk = np.polyfit(xs, ys, 1)

    def to_fraction(v):
        return 10 ** ((math.log10(v - blank) - logk) / p) if v - blank > 0 else 0.0
    return to_fraction, {"slope": round(float(p), 3), "points": len(xs)}


def dilution_vs_plan(plan: dict, plate: dict[str, float], standard: dict[str, float]) -> dict:
    pred = predicted(plan)
    blank = statistics.median(plate[w] for w in pred["blank_wells"] if w in plate)
    known = {s["well"]: s["fraction_of_stock"] for s in plan["hand_standard"]}
    to_frac, cal = calibrate(standard, known, blank)
    errs, wrong = [], []
    for w, f in pred["dose_fraction"].items():
        if w not in plate:
            continue
        got = to_frac(plate[w])
        if got > 0:
            errs.append(math.log2(got / f))
        # well identity: the observed level should sit nearer its own planned level than a neighbour's
        if got <= 0 or abs(math.log2(got / f)) > 0.5:
            wrong.append(w)
    # observed fold per step from column medians
    cols = sorted({int(w[1:]) for w in pred["dose_fraction"]})
    med = {c: statistics.median(to_frac(plate[f"{L.ROWS[r]}{c}"]) for r in range(8) if f"{L.ROWS[r]}{c}" in plate)
           for c in cols}
    folds = [med[c + 1] / med[c] for c in cols[:-1] if med.get(c, 0) > 0 and med.get(c + 1, 0) > 0]
    return {"calibration": cal, "blank": blank, "median_log2_error": round(statistics.median(errs), 3) if errs else None,
            "off_by_more_than_1_4_fold": wrong, "fold_median": round(statistics.median(folds), 3) if folds else None}


# ------------------------------------------------------------------ report rows
def rows(plan: dict, run_log: dict | None = None, dil: dict | None = None) -> list[dict]:
    p = predicted(plan)
    out = [{"what": "Well identity", "predicted": f"{p['n_dose']} dye wells ({p['n_levels']} levels x 8 rows) + "
            f"{p['n_blank']} water blanks, each at its planned position",
            "how": "photo of the read plate next to the hand-made standard; every well within 1.4-fold of its "
                   "planned level"}]
    if dil:
        bad = dil["off_by_more_than_1_4_fold"]
        out[0]["observed"] = f"{p['n_dose'] - len(bad)} of {p['n_dose']} dye wells on plan" + (
            f"; off: {', '.join(sorted(bad)[:8])}" if bad else "")
        out[0]["diff"] = f"{len(bad)} wells"
    out.append({"what": "Robot motion time", "predicted": f"{p['seconds'] / 60:.1f} min (timing model)",
                "how": "run log: sum of command durations, pauses excluded"})
    if run_log:
        out[-1]["observed"] = f"{run_log['seconds'] / 60:.1f} min"
        out[-1]["diff"] = f"{(run_log['seconds'] - p['seconds']) / 60:+.1f} min"
    for step, sec in p["per_step"].items():
        r = {"what": f"  {STEP_LABEL.get(step, step)}", "predicted": f"{sec:.0f} s",
             "how": "run log, split at each group's comment"}
        if run_log and step in run_log["per_step"]:
            r["observed"] = f"{run_log['per_step'][step]:.0f} s"
            r["diff"] = f"{run_log['per_step'][step] - sec:+.0f} s"
        out.append(r)
    out.append({"what": "Dilution factor per step", "predicted": f"{p['fold']:.2f}-fold, {p['top_fraction']:g} to "
                f"{p['bottom_fraction']:.2g} of the dye stock",
                "how": "column medians, converted to dye fraction with the hand standard"})
    if dil and dil.get("fold_median"):
        out[-1]["observed"] = f"{dil['fold_median']:.2f}-fold (median)"
        out[-1]["diff"] = f"{dil['fold_median'] - p['fold']:+.2f}"
    out.append({"what": "Volume per well", "predicted": f"{p['read_volume_uL']:g} uL in every well",
                "how": "side camera against a marked reference well, or weigh the plate"})
    out.append({"what": "Tips used", "predicted": f"{p['tip_columns']} columns of 200 uL filter tips ({p['tips']} tips)",
                "how": "count empty tip columns after the run"})
    return out
