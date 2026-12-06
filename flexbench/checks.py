"""Fill in load volumes, tip racks and deck, then check the plan.

Checks run on a noise-free simulation of the plan itself, so the dilution math
is checked by what actually lands in each well, not by a second formula.
"""
from __future__ import annotations

import math
from collections import Counter

from . import labware as L
from .design import DEAD_DEEP_UL, DEAD_PCR_UL, DEAD_RES_UL
from .sim import GEOM, Sim, nominal_run


def _ok(checks, name, ok, detail, level="fail"):
    """level 'fail' blocks a real run; 'warn' is shown but does not block."""
    checks.append({"name": name, "ok": bool(ok), "detail": detail, "level": level})


def finalize(plan: dict) -> dict:
    checks: list[dict] = []
    # 1. how much each source well must hold
    inf = nominal_run(plan, infinite=True)
    res_load, src_load, std_load = {}, {}, 0.0
    for (lw, w), v in inf.drawn.items():
        if lw == "res12":
            res_load[w] = res_load.get(w, 0.0) + v
        elif lw == "pcr96":
            src_load[w] = src_load.get(w, 0.0) + v
        elif lw == "deep96" and w.endswith("12") and plan["assay"] in ("ip1", "camp_gs", "camp_gi"):
            std_load = max(std_load, v)
    # 8 channels draw from one trough at once: a trough's draw is the sum over channels
    plan["reservoir_load_uL"] = {w: round(math.ceil((v + DEAD_RES_UL) / 50.0) * 50.0, 0)
                                 for w, v in res_load.items()}
    plan["source_load_uL"] = {w: round(v + DEAD_PCR_UL, 1) for w, v in src_load.items()}
    plan["standards_load_uL"] = round(std_load + DEAD_DEEP_UL, 1) if std_load else 0.0
    names = {
        "dye": {"A1": "water", "A3": "dye stock (food dye diluted in water)"},
        "barr": {"A1": "CP reagent", "A2": "CP reagent + matched DMSO (diluent)",
                 "A3": "eXpress cells in CP reagent (day 1)",
                 "A4": "detection working solution 19:5:1 (day 2, make within 8 h... use fresh)"},
    }.get(plan["assay"], {
        "A1": "stimulation buffer (1X)" + (" + IBMX 0.5 mM" if plan["assay"].startswith("camp") else ""),
        "A2": "stimulation buffer + matched DMSO (diluent)",
        "A3": "cells in stimulation buffer",
        "A4": "acceptor working solution (d2)",
        "A5": "donor working solution (cryptate)",
        "A6": "Lysis & Detection Buffer (negative controls)",
        "A7": "forskolin working solution",
    })
    plan["reservoir"] = {w: {"contents": names.get(w, "?"), "load_uL": plan["reservoir_load_uL"][w]}
                         for w in sorted(plan["reservoir_load_uL"], key=lambda s: int(s[1:]))}
    # troughs the robot only dispenses into (waste): they start empty
    plan["reservoir_empty"] = sorted({L.target_well("res12", tr["dst"]["col"], 0) for op in plan["ops"]
                                      if op["op"] == "group" for tr in op["transfers"]
                                      if tr["dst"]["lw"] == "res12"} - set(plan["reservoir"]),
                                     key=lambda s: int(s[1:]))

    # 2. tips and deck
    tip_cols = Counter(op["tips"] for op in plan["ops"] if op["op"] == "group")
    racks = {t: math.ceil(n / 12) for t, n in tip_cols.items()}
    slots = list(L.TIP_SLOTS)
    tip_racks = []
    for t in ("t50", "t200", "t1000"):
        for i in range(racks.get(t, 0)):
            tip_racks.append({"tips": t, "load_name": L.TIPS[t]["load_name"],
                              "slot": slots.pop(0) if slots else None})
    plan["tip_racks"] = tip_racks
    plan["tip_columns"] = dict(tip_cols)
    _ok(checks, "tip racks fit the deck", all(r["slot"] for r in tip_racks),
        f"{sum(racks.values())} racks ({dict(racks)}) in {len(L.TIP_SLOTS)} free slots; "
        f"tip columns used {dict(tip_cols)}")
    used_lw = {tr[s]["lw"] for op in plan["ops"] if op["op"] == "group" for tr in op["transfers"]
               for s in ("src", "dst")}
    deck = {"trash": L.TRASH_SLOT, "reservoir": L.DECK["reservoir"]}
    if "deep96" in used_lw:
        deck["dilution"] = L.DECK["dilution"]
    if "pcr96" in used_lw:
        deck["source"] = L.DECK["source"]
    deck["read" if plan["assay"] == "dye" else "assay"] = L.DECK["assay"]
    if "plate96s" in used_lw:
        deck["standards"] = L.DECK["standards"]
    plan["deck"] = deck

    # 3. pipette range per stroke
    pip = L.PIPETTES[plan["pipette"]]
    bad = []
    for op in plan["ops"]:
        if op["op"] != "group":
            continue
        for tr in op["transfers"]:
            vol = tr["vol"]
            lo = pip.get("low_volume_min_ul", pip["min_ul"]) if plan["pipette"] == "p50" else pip["min_ul"]
            hi = L.TIPS[op["tips"]]["max_ul"]
            if plan["pipette"] == "p50" and vol < 5.0:
                hi = pip["low_volume_max_ul"]
            if not (lo <= vol <= hi):
                bad.append(f"{op['id']} {op['step']} {vol} uL (range {lo}-{hi})")
            for m in ("mix_before", "mix_after"):
                if tr.get(m) and tr[m][1] > hi:
                    bad.append(f"{op['id']} {m} {tr[m][1]} uL > tip {hi}")
    _ok(checks, "every stroke inside the pipette and tip range", not bad,
        "; ".join(bad[:6]) or f"{pip['load_name']}: all strokes in range")
    small = sorted({tr["vol"] for op in plan["ops"] if op["op"] == "group" for tr in op["transfers"]
                    if tr["vol"] < 2 * (pip.get("low_volume_min_ul", pip["min_ul"]) if plan["pipette"] == "p50" else pip["min_ul"])})
    _ok(checks, "no stroke near the pipette minimum", not small,
        f"strokes within 2x of the minimum (wider accuracy spec): {small}" if small else "none",
        level="warn")

    # 4. noise-free run with the real loads: dead volume, overflow, concentrations
    sim = Sim(plan, seed=0, nominal=True)
    sim.trace = []      # every touched well after every stroke: a well can overfill mid-run and end fine
    sim.run()
    _ok(checks, "dead volume respected (no source runs dry)", not sim.underflows,
        "; ".join(f"{u['lw']} {u['well']} wanted {u['wanted']} had {u['had']}" for u in sim.underflows[:5])
        or f"reservoir dead {DEAD_RES_UL:g} uL, deep well {DEAD_DEEP_UL:g} uL, source {DEAD_PCR_UL:g} uL kept")
    peak = {key: x.vol for key, x in sim.W.items()}
    for snap in sim.trace:
        for lw, w, v, _ in snap["wells"]:
            peak[(lw, w)] = max(peak.get((lw, w), 0.0), v)
    over = [f"{lw} {w} {v:.0f}>{GEOM[lw]['max_ul']:.0f}" for (lw, w), v in peak.items()
            if lw in GEOM and v > GEOM[lw]["max_ul"] + 1e-6]
    _ok(checks, "no well overfills", not over, "; ".join(over[:5]) or "all wells under capacity")

    exp_vol, conc_err, dmso = {}, [], []
    stim = sim.snapshots.get(plan.get("conc_snapshot", "stimulate"), {})
    for key, meta in plan["assay_map"].items():
        lw, w = (("plate96s", key.split(":", 1)[1]) if key.startswith("standards:")
                 else (plan["plate_lw"], key))
        x = sim.W.get((lw, w))
        if x is None:
            continue
        exp_vol[key] = round(x.vol, 2)
        if meta.get("kind") in ("dose",) and plan["assay"] != "dye":
            svol, sspec = stim.get(f"{lw}:{w}", (x.vol, dict(x.s)))
            got = sum(a for k_, a in sspec.items() if k_.startswith("cmp:")) / svol
            want = meta["final_uM"]
            if want > 0 and abs(got - want) / want > 0.01:
                conc_err.append(f"{key} {got:.4g} vs {want:.4g} uM")
            dmso.append(sspec.get("dmso", 0.0) / svol * 100.0)
        if meta.get("kind") in ("vehicle", "neg_control") and plan["assay"] != "dye":
            svol, sspec = stim.get(f"{lw}:{w}", (x.vol, dict(x.s)))
            dmso.append(sspec.get("dmso", 0.0) / svol * 100.0)
        if plan["assay"] == "dye" and meta.get("kind") in ("dose", "vehicle"):
            got = x.s.get("dye", 0.0) / x.vol
            want = meta["final_uM"]
            if want > 0 and abs(got - want) / want > 0.01:
                conc_err.append(f"{key} {got:.4g} vs {want:.4g}")
    plan["expected_volume_uL"] = exp_vol
    _ok(checks, "final concentrations match the plate map (within 1 percent)", not conc_err,
        "; ".join(conc_err[:5]) or "every dose well lands on its planned concentration")
    if dmso:
        lo, hi = min(dmso), max(dmso)
        limit = 1.0
        _ok(checks, "matched vehicle: same DMSO in every compound and vehicle well",
            hi - lo < 0.01, f"DMSO during stimulation {lo:.3f} to {hi:.3f} percent")
        _ok(checks, "DMSO at or under 1 percent", hi <= limit + 1e-9,
            f"max {hi:.3f} percent (PathHunter manual: solvent <= 1 percent; HTRF kits give no limit, "
            "we use the same)")
    big = {w: r["load_uL"] for w, r in plan["reservoir"].items() if r["load_uL"] > 15000}
    _ok(checks, "reservoir troughs under 15 mL", not big, str(big) if big else "all troughs fit")
    small_src = {w: v for w, v in plan["source_load_uL"].items() if v > 100}
    _ok(checks, "source plate wells under 100 uL", not small_src, str(small_src) if small_src else "fits")
    if plan["assay"] == "camp_gi":
        _ok(checks, "forskolin final concentration set", plan["config"].get("fsk_final_uM") is not None,
            "the Gi manual says to optimize it; set --fsk-final-uM before a real run", level="warn")
    plan["robot_seconds_nominal"] = round(sim.robot_seconds(), 1)
    plan["checks"] = checks
    return plan
