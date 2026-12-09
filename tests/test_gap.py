"""Sim-to-real gap: fixed dimensions, the spread of repeat runs as tolerance, enough-data rule."""
from __future__ import annotations

import numpy as np
import pytest

from flexbench import gap as G


def fake_runs(n_sessions=3, per_session=7, twin_offset=0.0, seed=0):
    """Real runs (numbers only) of 3 conditions; the twin predicts the true mean plus an offset."""
    rng = np.random.default_rng(seed)
    truth = {"U1": {"volume_ul": 99.0, "cv_pct": 1.8, "signal_rel": 1.0, "seconds": 85.0},
             "D1": {"volume_ul": 100.0, "cv_pct": 4.0, "signal_rel": 0.5, "seconds": 310.0},
             "U2": {"volume_ul": 98.0, "cv_pct": 2.5, "signal_rel": 0.98, "seconds": 90.0}}
    sd = {"volume_ul": 1.0, "cv_pct": 0.3, "signal_rel": 0.02, "seconds": 3.0}
    runs = []
    conds = list(truth)
    for s in range(n_sessions):
        for k in range(per_session):
            c = conds[k % len(conds)]
            r = {"condition": c, "session": f"S{s + 1}", "day": f"day {s + 1}"}
            r.update({d: truth[c][d] + rng.normal(0, sd[d]) for d in G.DEFAULT_DIMS})
            runs.append(r)
    pred = {c: {d: v + twin_offset * sd[d] for d, v in m.items()} for c, m in truth.items()}
    return pred, runs


def test_not_enough_data():
    pred, runs = fake_runs(n_sessions=2, per_session=7)
    res = G.compute(pred, runs)
    assert res["status"].startswith("not enough data") and res["pass"] is False
    pred, runs = fake_runs(n_sessions=3, per_session=4)          # 12 runs < 20
    assert G.compute(pred, runs)["status"].startswith("not enough data")


def test_good_twin_passes_and_bad_twin_fails():
    pred, runs = fake_runs(n_sessions=4, per_session=9, twin_offset=0.0, seed=1)
    good = G.compute(pred, runs, n_boot=500)
    assert good["status"] == "ok"
    pred_bad, _ = fake_runs(n_sessions=4, per_session=9, twin_offset=4.0, seed=1)
    bad = G.compute(pred_bad, runs, n_boot=500)
    assert bad["pass"] is False and bad["level_2c"] == "twin not yet within tolerance"
    for d in G.DEFAULT_DIMS:
        assert bad["dims"][d]["gap"] > good["dims"][d]["gap"]
        assert bad["dims"][d]["upper95"] > 1.0


def test_dimensions_are_fixed():
    pred, runs = fake_runs()
    with pytest.raises(ValueError):
        G.compute(pred, runs, dims=("volume_ul", "happiness"))
    assert set(G.DEFAULT_DIMS) == {"volume_ul", "cv_pct", "signal_rel", "seconds"} and set(G.DEFAULT_DIMS) < set(G.DIMS)


def test_runs_needed_meets_the_rule():
    plan = G.runs_needed()
    assert plan["runs"] >= G.MIN_RUNS and len(plan["sessions"]) >= G.MIN_SESSIONS
    tasks = " ".join(p["task"] for s in plan["sessions"] for p in s["plates"])
    assert "uniform" in tasks and "dilution" in tasks
    # every condition comes back in every session, so its spread across sessions is measurable
    per_session = [sorted({p["condition"] for p in s["plates"]}) for s in plan["sessions"]]
    assert all(c == per_session[0] for c in per_session)


def test_per_point_dimensions_compare_element_by_element():
    rng = np.random.default_rng(3)
    want = [0.0, 0.02, -0.03, 0.05]
    runs = [{"condition": "D1", "session": f"S{s}", "day": f"day {s}",
             "log2_error": [w + rng.normal(0, 0.05) for w in want]} for s in range(1, 4) for _ in range(7)]
    good = G.compute({"D1": {"log2_error": want}}, runs, dims=("log2_error",), n_boot=300)
    bad = G.compute({"D1": {"log2_error": [w + 0.5 for w in want]}}, runs, dims=("log2_error",), n_boot=300)
    assert good["dims"]["log2_error"]["conditions"] == 4
    assert good["dims"]["log2_error"]["gap"] < 1.0 < bad["dims"]["log2_error"]["gap"]


def test_command_and_error_agreement_by_step_key():
    twin = [{"step": "g001", "command": "aspirate", "error": None},
            {"step": "g002", "command": "dispense", "error": None}]
    same = G.agreement(twin, [dict(s) for s in twin])
    assert same["pass"] and same["agreement"] == 1.0
    real = [dict(twin[0]), {"step": "g002", "command": "dispense", "error": "tip collision"}]
    diff = G.agreement(twin, real)
    assert not diff["pass"] and diff["mismatches"][0]["why"] == "different error"
