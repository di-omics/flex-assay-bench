"""Run every policy on the same held-out cases and collect scores.

Every policy (the deterministic baseline, the naive and oracle references, and
any model behind an external command) answers the same packets with the same
budget: one extra experiment. The baseline's thresholds were set on seeds 1
and 2; the held-out seeds below were not used to tune anything.

For paid model runs, run() makes up to `jobs` model calls at once, asks each
case `repeats` times, appends every finished row to a JSON-lines file as soon
as it lands (resume picks an interrupted run up where it stopped) and starts no
new call once the finished calls cost `max_cost_usd`. estimate() sizes a run in
requests, tokens and dollars without sending anything.
"""
from __future__ import annotations

import collections
import importlib
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import statistics
import sys
import textwrap
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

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

METRICS = ("fault_call", "localization", "next_choice", "recovery", "overall")
# what a row read back from a rows file needs before resume or summarize can use it
ROW_KEYS = ("case_id", "assay", "kind", "is_fault", "policy", "version", "latency_s", "cost_usd", "decision")


def make_cases(assays=CASE_ASSAYS, seeds=HELD_OUT_SEEDS, fmt: str = "96") -> list[dict]:
    out = []
    for a in assays:
        plan = build(Config(assay=a, fmt=fmt, pipette="p1000" if fmt == "96" else "p50"))
        for s in seeds:
            for k in cases.KINDS:
                out.append(cases.make_case(plan, k, s))
    return out


def _row(c: dict, name: str, version: str, d: dict, latency_s, cost_usd, repeat: int = 0,
         extra: dict | None = None) -> dict:
    s = score.score(c, d)
    h = c["hidden"]
    return {"case_id": c["packet"]["case_id"], "assay": c["packet"]["assay"], "kind": h["kind"],
            "is_fault": h["is_fault"], "policy": name, "repeat": repeat, "version": version,
            "latency_s": latency_s, "cost_usd": cost_usd, **(extra or {}), "decision": d, **s}


def _model_row(c: dict, name: str, d: dict, repeat: int) -> dict:
    """A model's row: version is the model the decision says answered; tokens when it reports them."""
    extra = {}
    if "model" in d:
        extra["model_served"] = d["model"]
    for k in ("input_tokens", "output_tokens"):
        if k in d:
            extra[k] = d[k]
    return _row(c, name, d.get("model", "unknown"), d, d.get("latency_s"), d.get("cost_usd"), repeat, extra)


def _number(x) -> bool:
    """A real int or float: not a bool, not NaN, not infinite."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    return isinstance(x, int) or math.isfinite(x)


def _cost(x) -> float:
    """A row's cost as the cap counts it; 0 when the model reported none (or nonsense)."""
    return float(x) if _number(x) and x >= 0 else 0.0


def _to_stderr(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------- model commands

_ENV_SETTING = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def check_commands(models: dict[str, str] | None, programs: bool = True) -> None:
    """Raise ValueError, before any call, for a model command that cannot start or a taken name.

    programs: also check that each command's program exists. A command that cannot start
    writes an invalid row for every case, and resume counts a written row as done. Messages
    never repeat a NAME=value setting: it may hold an API key."""
    for name, cmd in (models or {}).items():
        if name in BUILTIN:
            raise ValueError(f"model name {name!r} is a built-in policy; pick another name")
        try:
            argv = shlex.split(cmd)
        except ValueError as e:
            raise ValueError(f"model {name!r}: its command does not split into words ({e})") from None
        if not argv:
            raise ValueError(f"model {name!r}: empty command")
        if _ENV_SETTING.match(argv[0]):
            raise ValueError(f"model {name!r}: the command starts with a NAME=value setting; "
                             "set it in the environment instead")
        if programs and shutil.which(argv[0]) is None:
            raise ValueError(f"model {name!r}: no program {argv[0]!r} (not on PATH, or not executable)")


# ----------------------------------------------------------------------------- rows file

class Rows(list):
    """What run() returns: the rows, a plain list to every caller, plus
    skipped: model calls the cost cap kept from starting, as {"case_id", "policy", "repeat"}
    resumed: how many model rows were read back from rows_path instead of being asked again"""

    def __init__(self, rows=(), skipped=(), resumed: int = 0):
        super().__init__(rows)
        self.skipped = list(skipped)
        self.resumed = resumed


def _usable(r) -> bool:
    if not isinstance(r, dict) or not all(k in r for k in ROW_KEYS):
        return False
    if not (isinstance(r["case_id"], str) and isinstance(r["policy"], str) and isinstance(r["decision"], dict)):
        return False
    rep = r.get("repeat", 0)
    if not isinstance(rep, int) or isinstance(rep, bool) or rep < 0:
        return False
    return all(_number(r.get(m)) for m in METRICS)


def load_rows(path) -> tuple[list[dict], int]:
    """The rows in a rows file, and how many lines are not a usable row (for example a last
    line cut off when a run was killed). A row without "repeat" is repeat 0."""
    rows, bad = [], 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if not _usable(r):
                bad += 1
                continue
            r.setdefault("repeat", 0)
            rows.append(r)
    return rows, bad


def _keep_aside(path: pathlib.Path, notice) -> None:
    """A new run never overwrites model rows (they cost money): a file holding any is renamed."""
    if not path.exists() or path.stat().st_size == 0:
        return
    rows, bad = load_rows(path)
    paid = sum(r["policy"] not in BUILTIN for r in rows)
    if not paid and not bad:
        return              # built-in rows only: cheap to make again, so the file starts over
    stamp = time.strftime("%Y%m%d-%H%M%S")
    new, i = path.with_name(f"{path.stem}.{stamp}{path.suffix}"), 1
    while new.exists():
        new, i = path.with_name(f"{path.stem}.{stamp}-{i}{path.suffix}"), i + 1
    path.rename(new)
    notice(f"{path.name} held {paid} model rows from an earlier run: kept it as {new.name} "
           f"(resume continues a run instead of starting a new one)")


def _read_back(path: pathlib.Path, cases_: list[dict], models: dict, repeats: int, notice) -> dict:
    """Rows already in the file that belong to this run, by (case_id, policy, repeat)."""
    if not path.exists():
        notice(f"resume: no {path.name} yet; starting a new run")
        return {}
    rows, bad = load_rows(path)
    ids = {c["packet"]["case_id"] for c in cases_}
    stored, dup, other = {}, 0, 0
    for r in rows:
        key = (r["case_id"], r["policy"], r["repeat"])
        if r["policy"] in BUILTIN:
            ours = r["repeat"] == 0
        else:
            ours = r["policy"] in models and r["repeat"] < repeats
        if not ours or r["case_id"] not in ids:
            other += 1
        elif key in stored:
            dup += 1        # the first answer counts; a second copy is never used
        else:
            stored[key] = r
    n_model = sum(1 for k in stored if k[1] not in BUILTIN)
    msg = f"resume: read back {len(stored)} rows from {path.name} ({n_model} model rows)"
    if bad:
        msg += f"; {bad} unreadable lines skipped"
    if dup:
        msg += f"; {dup} repeated rows ignored"
    if other:
        msg += f"; {other} rows of other cases, policies or repeats left in the file, not used"
    notice(msg)
    return stored


def _ends_mid_line(path: pathlib.Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    with open(path, "rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) != b"\n"


class _RowLog:
    """Appends each row to the rows file as one JSON line, flushed at once (model rows also synced)."""

    def __init__(self, path: pathlib.Path | None, resume: bool):
        self.f = None
        if path is None:
            return
        cut = resume and _ends_mid_line(path)
        self.f = open(path, "a" if resume else "w", encoding="utf-8")
        if cut:
            self.f.write("\n")     # a line cut off by a kill stays its own unreadable line
            self.f.flush()

    def write(self, row: dict, sync: bool = False) -> None:
        if self.f is None:
            return
        self.f.write(json.dumps(row, default=str) + "\n")
        self.f.flush()
        if sync:
            os.fsync(self.f.fileno())

    def close(self) -> None:
        if self.f is not None:
            self.f.close()


def _progress(k: int, n: int, row: dict, spent: float) -> str:
    lat, cost = row["latency_s"], row["cost_usd"]
    lat_s = f"{lat:.1f} s" if _number(lat) else "no latency"
    cost_s = f"${cost:.4f}" if _number(cost) else "no cost"
    call = str(row["decision"].get("call"))[:20]
    return (f"  [{k}/{n}] {row['policy']} {row['case_id']} repeat {row['repeat']}: {call}, {lat_s}, "
            f"{cost_s} (spent ${spent:.4f})")


# ----------------------------------------------------------------------------- run

def run(cases_: list[dict], models: dict[str, str] | None = None, timeout: float = 600.0, jobs: int = 1,
        repeats: int = 1, rows_path=None, resume: bool = False, max_cost_usd: float | None = None,
        log=None) -> Rows:
    """Every built-in policy and every model on every case. Returns Rows (a list).

    models: name -> shell command that reads a packet on stdin and prints a decision.
    Built-in policies run here, one after another, as repeat 0. Each model call is a task
    (case, model, repeat r for r in range(repeats)); up to `jobs` run at once, each through
    policies.external (timeout seconds each). Rows come back in case order, then model, then
    repeat, whatever `jobs` is; a row gets "repeat", and a model row "model_served",
    "input_tokens" and "output_tokens" when its decision reports them.

    rows_path: every finished row is appended there as one JSON line and flushed at once. A
    model whose program does not exist then stops the run before any call (check_commands).
    resume: read rows_path first; tasks already there, by (case_id, policy, repeat), are not
    asked again and no row is written twice. Without resume a rows file holding model rows is
    renamed (rows.YYYYMMDD-HHMMSS.jsonl), never overwritten. Calls still running when the run
    is stopped (Ctrl-C) are not written; resume asks them again.
    max_cost_usd: before each model call, if the finished model rows (resumed ones included)
    cost this much, no more calls start. The rest are listed in .skipped and logged. Calls
    already running finish, so with jobs > 1 the spend can pass the cap by up to jobs calls.
    log: called with one line per finished model call and with notices; None prints only
    the notices (resume, cost cap, missing costs) to stderr.
    """
    cases_, models = list(cases_), dict(models or {})      # both are read more than once
    jobs, repeats = int(jobs), int(repeats)
    if jobs < 1 or repeats < 1:
        raise ValueError("jobs and repeats must be at least 1")
    if max_cost_usd is not None:
        max_cost_usd = float(max_cost_usd)
        if not max_cost_usd >= 0:
            raise ValueError("max_cost_usd must be a dollar amount of 0 or more")
    if resume and rows_path is None:
        raise ValueError("resume needs rows_path")
    # a missing program stops a run that keeps a rows file; without one it scores invalid, as before
    check_commands(models, programs=rows_path is not None)
    notice = log or _to_stderr
    path = pathlib.Path(rows_path) if rows_path is not None else None
    stored: dict = {}
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if resume:
            stored = _read_back(path, cases_, models, repeats, notice)
        else:
            _keep_aside(path, notice)

    ids = [c["packet"]["case_id"] for c in cases_]
    tasks = [(ci, name, r) for ci in range(len(cases_)) for name in models for r in range(repeats)]
    order = {t: i for i, t in enumerate(tasks)}
    model_rows: dict = {}          # task -> row
    pending: collections.deque = collections.deque()
    in_flight: dict = {}           # future -> task
    skipped: list = []
    no_cost: set = set()
    state = {"spent": 0.0, "done": 0}

    def count(row: dict) -> None:
        state["spent"] += _cost(row.get("cost_usd"))
        c = row.get("cost_usd")
        if max_cost_usd is not None and not (_number(c) and c >= 0) and row["policy"] not in no_cost:
            no_cost.add(row["policy"])
            notice(f"note: {row['policy']} reported no cost_usd; the cost cap cannot count its calls")

    for t in tasks:
        row = stored.get((ids[t[0]], t[1], t[2]))
        if row is None:
            pending.append(t)
        else:
            model_rows[t] = row
            count(row)
    resumed, n_new = len(model_rows), len(pending)
    out = _RowLog(path, resume)
    pool = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="flexbench-model") if pending else None
    if pool and log:
        log(f"model calls: {n_new} to make, up to {jobs} at once"
            + (f"; {resumed} already in {path.name}" if resumed else ""))

    def launch() -> None:
        while pending and len(in_flight) < jobs:
            if max_cost_usd is not None and state["spent"] >= max_cost_usd:
                skipped.extend(pending)
                pending.clear()
                return
            t = pending.popleft()
            fut = pool.submit(policies.external, models[t[1]], cases_[t[0]]["packet"], timeout)
            in_flight[fut] = t

    def collect(block: bool) -> None:
        if not in_flight:
            return
        done, _ = wait(list(in_flight), timeout=None if block else 0, return_when=FIRST_COMPLETED)
        for fut in sorted(done, key=lambda f: order[in_flight[f]]):
            t = in_flight.pop(fut)
            row = _model_row(cases_[t[0]], t[1], fut.result(), t[2])
            out.write(row, sync=True)
            model_rows[t] = row
            count(row)
            state["done"] += 1
            if log:
                log(_progress(state["done"], n_new, row, state["spent"]))

    builtin_rows: dict = {}
    try:
        if pool:
            launch()        # model calls start first and run while the built-in policies are scored
        for ci, c in enumerate(cases_):
            p, h = c["packet"], c["hidden"]
            for name, spec in BUILTIN.items():
                row = stored.get((ids[ci], name, 0))
                if row is None:
                    t0 = time.perf_counter()
                    d = policies.oracle(p, h) if name == "oracle" else getattr(policies, name)(p)
                    row = _row(c, name, spec["version"], d, round(time.perf_counter() - t0, 4), 0.0)
                    out.write(row)
                builtin_rows[(ci, name)] = row
            if pool:
                collect(False)
                launch()
        if pool:
            while True:
                launch()
                if not in_flight:
                    break
                collect(True)
    except BaseException:
        if pool:
            pool.shutdown(wait=False, cancel_futures=True)    # answers still on their way are dropped
        raise
    finally:
        out.close()
    if pool:
        pool.shutdown()
    if skipped:
        notice(f"skipped {len(skipped)} model calls: cost cap ${max_cost_usd:g} reached "
               f"(finished model calls cost ${state['spent']:.4f})")
    if pool and log:
        log(f"model calls: {state['done']} made, {resumed} read back, {len(skipped)} skipped")

    rows = []
    for ci in range(len(cases_)):
        rows.extend(builtin_rows[(ci, name)] for name in BUILTIN)
        rows.extend(model_rows[(ci, name, r)] for name in models for r in range(repeats)
                    if (ci, name, r) in model_rows)
    return Rows(rows, skipped=[{"case_id": ids[ci], "policy": name, "repeat": r} for ci, name, r in skipped],
                resumed=resumed)


# ----------------------------------------------------------------------------- summary

def _p90(xs: list) -> float | None:
    """90th percentile by nearest rank; None under 10 values, where it would only be the slowest one."""
    if len(xs) < 10:
        return None
    return sorted(xs)[(9 * len(xs) + 9) // 10 - 1]


def _sd_across_repeats(rs: list[dict]) -> float | None:
    """Sample SD of the per-repeat mean overall, taken over the cases every repeat answered."""
    by: dict = {}
    for r in rs:
        by.setdefault(r.get("repeat", 0), {})[r["case_id"]] = r["overall"]
    if len(by) < 2:
        return None
    common = sorted(set.intersection(*(set(v) for v in by.values())))
    if not common:
        return None
    return round(statistics.stdev([statistics.mean(v[c] for c in common) for v in by.values()]), 4)


def _run_fields(rs: list[dict]) -> dict:
    """Repeats, latency tail, cost per answer, tokens and the versions that answered."""
    lat = [r["latency_s"] for r in rs if _number(r.get("latency_s"))]
    cost = [r["cost_usd"] for r in rs if _number(r.get("cost_usd"))]
    tin = [r["input_tokens"] for r in rs if _number(r.get("input_tokens"))]
    tout = [r["output_tokens"] for r in rs if _number(r.get("output_tokens"))]
    reps = {r.get("repeat", 0) for r in rs}
    p90 = _p90(lat)
    f = {"repeats": len(reps),
         "latency_p90_s": None if p90 is None else round(p90, 4),
         # one answer (one case, one repeat); rows without a cost are left out
         "cost_usd_per_case": round(sum(cost) / len(cost), 6) if cost else None,
         "input_tokens_total": sum(tin) if tin else None,
         "output_tokens_total": sum(tout) if tout else None,
         "versions_served": sorted({str(r["model_served"]) if r.get("model_served") is not None
                                    else str(r.get("version")) for r in rs})}
    if len(reps) > 1:
        f["overall_sd_across_repeats"] = _sd_across_repeats(rs)
    return f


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
            **_run_fields(rs),
        }
        for key, field in (("by_kind", "kind"), ("by_assay", "assay")):
            for v in dict.fromkeys(r[field] for r in rs):
                sub = [r for r in rs if r[field] == v]
                out[key].setdefault(v, {})[pol] = round(statistics.mean(r["overall"] for r in sub), 3)
    return out


def save(out_dir: pathlib.Path, cases_: list[dict], rows: list[dict], summary: dict | None = None) -> None:
    """Packets (what every policy sees) and answers (hidden) go to separate folders; the
    summary, when given, to summary.json."""
    (out_dir / "packets").mkdir(parents=True, exist_ok=True)
    (out_dir / "answers").mkdir(parents=True, exist_ok=True)
    for c in cases_:
        cid = c["packet"]["case_id"]
        (out_dir / "packets" / f"{cid}.json").write_text(json.dumps(c["packet"], indent=1))
        (out_dir / "answers" / f"{cid}.json").write_text(json.dumps(c["hidden"], indent=1, default=str))
    with open(out_dir / "scores.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
    if summary is not None:
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, default=str))


# ----------------------------------------------------------------------------- cost estimate

OUTPUT_TOKEN_SCENARIOS = (2000, 5000, 10000)
CHARS_PER_TOKEN = 3.0
NO_PRICE = "no price"
ESTIMATE_ASSUMPTION = (
    "Input tokens = characters of json.dumps(request body) / 3.0 for each request (an assumption, "
    "not a token count). Every input token at the full input price (no prompt caching). Output "
    "tokens per request (thinking included) as in each column.")
_MAX_OUT_KEYS = ("max_tokens", "max_output_tokens", "max_completion_tokens")
# the same caps as command options (claude_policy --max-tokens, openai_policy --max-output-tokens)
_MAX_OUT_FLAGS = ("--max-tokens", "--max-output-tokens", "--max-completion-tokens")


def adapter_of(cmd: str) -> tuple[str | None, str | None]:
    """(the module after -m, the value of --model after it) in a model command; None where absent."""
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return None, None
    mod, rest = None, []
    for i, tok in enumerate(argv):
        if tok == "-m" and i + 1 < len(argv):
            mod, rest = argv[i + 1], argv[i + 2:]
            break
        if tok.startswith("-m") and not tok.startswith("--") and len(tok) > 2:
            mod, rest = tok[2:], argv[i + 1:]
            break
    model = None
    for i, tok in enumerate(rest):
        if tok == "--model" and i + 1 < len(rest):
            model = rest[i + 1]
        elif tok.startswith("--model="):
            model = tok.split("=", 1)[1]
    return mod, model


def _own_output_cap(cmd: str) -> int | None:
    """The output cap a command sets itself ("--max-tokens 32000" or "--max-tokens=32000");
    None when it sets none. build_request runs with the adapter's default, so this one wins."""
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return None
    cap = None
    for i, tok in enumerate(argv):
        name, eq, val = tok.partition("=")
        if name in _MAX_OUT_FLAGS:
            val = val if eq else (argv[i + 1] if i + 1 < len(argv) else "")
            try:
                n = int(val)        # read as the adapter's argparse type=int reads it
            except ValueError:
                continue
            if n > 0:
                cap = n
    return cap


def _estimate_one(cases_: list[dict], cmd: str, repeats: int) -> dict:
    n = len(cases_) * repeats
    e = {"module": None, "model": None, "requests": n, "input_tokens": None, "input_tokens_per_request": None,
         "max_output_tokens": None, "price_per_mtok": None, "usd_input": None, "usd": NO_PRICE,
         "usd_at_max_output": None, "why": None, "assumption": ESTIMATE_ASSUMPTION}
    mod_name, model_arg = adapter_of(cmd)
    if not mod_name:
        e["why"] = "no '-m module' in the command"
        return e
    e["module"] = mod_name
    try:
        mod = importlib.import_module(mod_name)
    except (Exception, SystemExit) as ex:  # noqa: BLE001  an unknown adapter gets no price, not a crash
        e["why"] = f"cannot import {mod_name} ({type(ex).__name__})"
        return e
    model = model_arg or getattr(mod, "DEFAULT_MODEL", None)
    e["model"] = model if isinstance(model, str) else None
    build_request = getattr(mod, "build_request", None)
    if not callable(build_request):
        e["why"] = f"{mod_name} has no build_request"
        return e
    sizes, first = [], None
    try:
        for c in cases_:
            body = build_request(policies.model_packet(c["packet"]))   # what the command is sent
            first = body if first is None else first
            sizes.append(len(json.dumps(body)) / CHARS_PER_TOKEN)
    except Exception as ex:  # noqa: BLE001  the message could carry anything; the type is enough
        e["why"] = f"{mod_name}.build_request failed ({type(ex).__name__})"
        return e
    tokens = sum(sizes) * repeats
    e["input_tokens"] = round(tokens)
    e["input_tokens_per_request"] = round(sum(sizes) / len(sizes)) if sizes else 0
    if isinstance(first, dict):
        cap = next((first[k] for k in _MAX_OUT_KEYS if _number(first.get(k))), None)
        e["max_output_tokens"] = int(cap) if cap else None
    e["max_output_tokens"] = _own_output_cap(cmd) or e["max_output_tokens"]
    prices = getattr(mod, "PRICES_PER_MTOK", None)
    p = prices.get(e["model"]) if isinstance(prices, dict) and e["model"] else None
    if not (isinstance(p, dict) and _number(p.get("input")) and _number(p.get("output"))):
        e["why"] = f"no price for {e['model']!r} in {mod_name}.PRICES_PER_MTOK"
        return e
    e["price_per_mtok"] = {k: p[k] for k in ("input", "output", "cached_input") if _number(p.get(k))}
    usd_in = tokens * p["input"] / 1e6
    e["usd_input"] = round(usd_in, 4)
    e["usd"] = {k: round(usd_in + n * k * p["output"] / 1e6, 4) for k in OUTPUT_TOKEN_SCENARIOS}
    if e["max_output_tokens"]:
        e["usd_at_max_output"] = round(usd_in + n * e["max_output_tokens"] * p["output"] / 1e6, 4)
    return e


def estimate(cases_: list[dict], models: dict[str, str], repeats: int = 1) -> dict[str, dict]:
    """What a model run would cost, per model, without sending anything or starting a command.

    The adapter is the module after "-m" in the command (flexbench.claude_policy,
    flexbench.openai_policy, ...), imported here. Its build_request(packet) sizes every request
    (characters of json.dumps(body) / 3.0 tokens, see ESTIMATE_ASSUMPTION); its DEFAULT_MODEL
    (or the command's --model) and PRICES_PER_MTOK ("input", "output" in USD per million tokens)
    price it. Per model: requests, input_tokens, input_tokens_per_request, usd_input and usd, the
    dollars for each output size in OUTPUT_TOKEN_SCENARIOS, plus usd_at_max_output when the
    request caps its output. Without an adapter or a price, usd is "no price" and why says why.
    """
    cases_ = list(cases_)
    return {name: _estimate_one(cases_, cmd, int(repeats)) for name, cmd in (models or {}).items()}


def _usd(x: float) -> str:
    return f"${x:,.2f}" if x >= 1 else f"${x:.4f}"


def format_estimate(est: dict[str, dict]) -> str:
    """The estimate as a plain-text table, the assumption first."""
    head = ["policy", "adapter", "model", "requests", "input tok/request", "input $"] + \
           [f"$ at {k:,} out" for k in OUTPUT_TOKEN_SCENARIOS] + ["$ at max out"]
    n_left = 5                  # policy .. input tok/request; a "no price" note follows them
    priced, unpriced = [], []
    for name, e in est.items():
        left = [name, e["module"] or "-", e["model"] or "-", f"{e['requests']:,}",
                "-" if e["input_tokens_per_request"] is None else f"{e['input_tokens_per_request']:,}"]
        if isinstance(e["usd"], dict):
            mx = "-" if e["usd_at_max_output"] is None else \
                f"{_usd(e['usd_at_max_output'])} ({e['max_output_tokens']:,} out)"
            priced.append(left + [_usd(e["usd_input"])] + [_usd(e["usd"][k]) for k in OUTPUT_TOKEN_SCENARIOS]
                          + [mx])
        else:
            unpriced.append(left + [f"{NO_PRICE}: {e['why']}"])
    width = [len(h) for h in head]
    for r in priced + [u[:n_left] for u in unpriced]:
        for i, c in enumerate(r):
            width[i] = max(width[i], len(c))

    def line(cells: list[str], aligned: int) -> str:
        parts = [c if i >= aligned else c.rjust(width[i]) if i >= 3 else c.ljust(width[i])
                 for i, c in enumerate(cells)]
        return "  ".join(parts).rstrip()

    out = ["Cost estimate: nothing sent, no model command started.",
           textwrap.fill("Assumption: " + ESTIMATE_ASSUMPTION, 100), "", line(head, len(head))]
    out += [line(r, len(head)) for r in priced] + [line(r, n_left) for r in unpriced]
    return "\n".join(out)
