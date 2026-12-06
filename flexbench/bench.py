"""Run every policy on the same held-out cases and collect scores.

Every policy (the deterministic baseline, the naive and oracle references, and
any model behind an external command) answers the same packets with the same
budget: one extra experiment. The baseline's thresholds were set on seeds 1
and 2; the held-out seeds below were not used to tune anything.
"""
from __future__ import annotations

import json
import pathlib
import statistics
import time

from . import __version__, cases, policies, score
from .design import Config, build

HELD_OUT_SEEDS = (101, 102, 103, 104)
CASE_ASSAYS = ("ip1", "camp_gs", "camp_gi", "barr")

BUILTIN = {
    "baseline": {"label": "Deterministic baseline", "version": f"flexbench {__version__} rules",
                 "role": "contender"},
    "naive": {"label": "Naive (always genuine)", "version": f"flexbench {__version__}", "role": "floor"},
    "oracle": {"label": "Oracle (reads the hidden cause)", "version": f"flexbench {__version__}",
               "role": "ceiling"},
}
# models named in the plan; they run only through an external command (see adapters/)
PLANNED_MODELS = {"opus-5.5": "Claude Opus 5.5", "astra-6.2": "Astra 6.2"}


def make_cases(assays=CASE_ASSAYS, seeds=HELD_OUT_SEEDS, fmt: str = "96") -> list[dict]:
    out = []
    for a in assays:
        plan = build(Config(assay=a, fmt=fmt, pipette="p1000" if fmt == "96" else "p50"))
        for s in seeds:
            for k in cases.KINDS:
                out.append(cases.make_case(plan, k, s))
    return out


def _row(c: dict, name: str, version: str, d: dict, latency_s, cost_usd) -> dict:
    s = score.score(c, d)
    h = c["hidden"]
    return {"case_id": c["packet"]["case_id"], "assay": c["packet"]["assay"], "kind": h["kind"],
            "is_fault": h["is_fault"], "policy": name, "version": version,
            "latency_s": latency_s, "cost_usd": cost_usd, "decision": d, **s}


def run(cases_: list[dict], models: dict[str, str] | None = None, timeout: float = 600.0) -> list[dict]:
    """models: name -> shell command that reads a packet on stdin and prints a decision."""
    rows = []
    for c in cases_:
        p, h = c["packet"], c["hidden"]
        for name, spec in BUILTIN.items():
            t0 = time.perf_counter()
            d = policies.oracle(p, h) if name == "oracle" else getattr(policies, name)(p)
            rows.append(_row(c, name, spec["version"], d, round(time.perf_counter() - t0, 4), 0.0))
        for name, cmd in (models or {}).items():
            d = policies.external(cmd, p, timeout=timeout)
            rows.append(_row(c, name, d.get("model", "unknown"), d, d.get("latency_s"), d.get("cost_usd")))
    return rows


METRICS = ("fault_call", "localization", "next_choice", "recovery", "overall")


def summarize(rows: list[dict]) -> dict:
    out: dict = {"policies": {}, "by_kind": {}, "by_assay": {}, "n_cases": len({r["case_id"] for r in rows})}
    pols = list(dict.fromkeys(r["policy"] for r in rows))
    for pol in pols:
        rs = [r for r in rows if r["policy"] == pol]
        # numbers only: an external model may report latency_s or cost_usd as anything
        lat = [r["latency_s"] for r in rs if isinstance(r["latency_s"], (int, float))]
        cost = [r["cost_usd"] for r in rs if isinstance(r["cost_usd"], (int, float))]
        out["policies"][pol] = {
            "n": len(rs), "version": rs[0]["version"],
            **{m: round(statistics.mean(r[m] for r in rs), 3) for m in METRICS},
            "invalid": sum(1 for r in rs if r["decision"].get("call") not in ("genuine", "handling_error")),
            "latency_median_s": round(statistics.median(lat), 4) if lat else None,
            "cost_usd_total": round(sum(cost), 4) if cost else None,
        }
        for key, field in (("by_kind", "kind"), ("by_assay", "assay")):
            for v in dict.fromkeys(r[field] for r in rs):
                sub = [r for r in rs if r[field] == v]
                out[key].setdefault(v, {})[pol] = round(statistics.mean(r["overall"] for r in sub), 3)
    return out


def save(out_dir: pathlib.Path, cases_: list[dict], rows: list[dict]) -> None:
    """Packets (what every policy sees) and answers (hidden) go to separate folders."""
    (out_dir / "packets").mkdir(parents=True, exist_ok=True)
    (out_dir / "answers").mkdir(parents=True, exist_ok=True)
    for c in cases_:
        cid = c["packet"]["case_id"]
        (out_dir / "packets" / f"{cid}.json").write_text(json.dumps(c["packet"], indent=1))
        (out_dir / "answers" / f"{cid}.json").write_text(json.dumps(c["hidden"], indent=1, default=str))
    with open(out_dir / "scores.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
