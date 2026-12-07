"""Running the benchmark against paid models: parallel calls, repeats, a rows file that
survives an interrupted run, a cost cap, the new summary fields and the cost estimate.

Every model here is a fake command (a small script in a temporary folder) that prints a
decision with a made-up latency, cost, token counts and model name. Nothing reaches the
network and no API key is read."""
from __future__ import annotations

import collections
import hashlib
import importlib
import json
import shlex
import subprocess
import sys
import time
import urllib.request
import uuid

import pytest

from flexbench import bench, policies
from flexbench import cases as cases_mod
from flexbench.__main__ import main

FAKE_MODEL = r'''
"""Fake model command for the bench tests: one packet in, one decision out."""
import hashlib, json, os, sys, time
cfg = json.loads(sys.argv[1])
p = json.load(sys.stdin)
if "case_id" in p:   # models are never sent it: its last digit is the index of the hidden kind
    sys.exit("the packet carries case_id")
# a number from the packet itself; fake_idx() in the tests computes the same
idx = int(hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest(), 16) % 8
# sleep_desc: different cases take different times, so parallel calls finish out of order
time.sleep(cfg.get("sleep", 0.0) + cfg.get("sleep_desc", 0.0) * (4 - idx % 4))
if cfg.get("calls"):
    # one new file per call, so concurrent calls never write the same file
    name = "%d-%d-%d" % (idx, os.getpid(), time.time_ns())
    open(os.path.join(cfg["calls"], name), "w").close()
d = {"call": "handling_error" if idx % 2 else "genuine", "suspect_wells": [], "exclude_wells": [],
     "next": {"type": "new_concentration", "final_uM": 30.0}, "rationale": "fake %d" % idx,
     "model": cfg.get("model", "fake-1"), "latency_s": 1.0 + idx, "cost_usd": cfg.get("cost", 0.01),
     "input_tokens": 1000 + idx, "output_tokens": 200 + idx}
print("thinking out loud first")
print(json.dumps(d))
'''

FAKE_ADAPTER = '''
"""Fake adapter module for estimate(): the names bench.estimate reads, and a record of sends."""
DEFAULT_MODEL = "fake-model-1"
PRICES_PER_MTOK = {"fake-model-1": {"input": 3.0, "output": 15.0, "cached_input": 0.3},
                   "fake-model-2": {"input": 1.0, "output": 2.0}}
SENT = []


def build_request(packet, model=DEFAULT_MODEL):
    assert "case_id" not in packet, "estimate must size what a model is sent"
    return {"model": model, "max_output_tokens": 8000, "input": "case " + packet["assay"] + " " + "x" * 3000}


def send(body):
    SENT.append(body)
'''

BUILTIN_KEYS = [(name, 0) for name in bench.BUILTIN]


def _dump(x) -> str:
    return json.dumps(x, sort_keys=True, default=str)


def _key(r) -> tuple:
    return (r["case_id"], r["policy"], r["repeat"])


def fake_idx(packet) -> int:
    """The number the fake model computes from the packet it is sent."""
    sent = json.loads(json.dumps(policies.model_packet(packet)))
    return int(hashlib.sha256(json.dumps(sent, sort_keys=True).encode()).hexdigest(), 16) % 8


def _no_builtin_latency(rows) -> list[dict]:
    """Built-in latencies are measured, so they change run to run; a model's comes from the fake."""
    return [{k: v for k, v in r.items() if not (k == "latency_s" and r["policy"] in bench.BUILTIN)}
            for r in rows]


def _files(folder) -> int:
    return len(list(folder.iterdir()))


@pytest.fixture(scope="module")
def cases8():
    return bench.make_cases(["barr"], [101])


@pytest.fixture(scope="module")
def fake(tmp_path_factory):
    """fake(**cfg) -> a model command running the fake script with that config."""
    script = tmp_path_factory.mktemp("fake_model") / "fake_model.py"
    script.write_text(FAKE_MODEL)

    def cmd(**cfg) -> str:
        return f"{shlex.quote(sys.executable)} -S {shlex.quote(str(script))} {shlex.quote(json.dumps(cfg))}"
    return cmd


@pytest.fixture
def calls(tmp_path):
    """A folder where the fake model drops one file per call."""
    d = tmp_path / "calls"
    d.mkdir()
    return d


# ----------------------------------------------------------------------------- parallel calls and repeats

def test_rows_are_the_same_and_in_order_for_jobs_1_and_4(cases8, fake):
    cs = cases8[:4]
    models = {"fake": fake(sleep_desc=0.02), "fake2": fake(model="fake-2")}
    one = bench.run(cs, models=models, jobs=1, repeats=2)
    four = bench.run(cs, models=models, jobs=4, repeats=2)
    assert _dump(_no_builtin_latency(one)) == _dump(_no_builtin_latency(four))
    # case order, then policy (built-ins first, then the models in the order given), then repeat
    want = [(c["packet"]["case_id"], pol, r) for c in cs
            for pol, r in BUILTIN_KEYS + [("fake", 0), ("fake", 1), ("fake2", 0), ("fake2", 1)]]
    assert [_key(r) for r in one] == [_key(r) for r in four] == want
    packets = {c["packet"]["case_id"]: c["packet"] for c in cs}
    for r in four:
        if r["policy"] in bench.BUILTIN:
            assert r["repeat"] == 0 and "model_served" not in r and "input_tokens" not in r
        else:
            idx = fake_idx(packets[r["case_id"]])
            served = "fake-1" if r["policy"] == "fake" else "fake-2"
            assert r["model_served"] == r["version"] == served
            assert (r["input_tokens"], r["output_tokens"]) == (1000 + idx, 200 + idx)
            assert r["latency_s"] == 1.0 + idx and r["cost_usd"] == 0.01
    assert four.skipped == [] and four.resumed == 0 and isinstance(four, list)


def test_jobs_4_is_faster_than_jobs_1(cases8, fake):
    cs, cmd = cases8[:2], fake(sleep=0.6)
    t = time.perf_counter()
    bench.run(cs, models={"slow": cmd}, jobs=1, repeats=2)
    t1 = time.perf_counter() - t
    t = time.perf_counter()
    rows = bench.run(cs, models={"slow": cmd}, jobs=4, repeats=2)
    t4 = time.perf_counter() - t
    assert t1 > 4 * 0.6                     # one call at a time: four waits
    assert t4 < t1 - 1.0, (t1, t4)          # four at once: about one wait
    assert sum(r["policy"] == "slow" for r in rows) == 4


def test_repeats_multiply_model_rows_only(cases8, fake):
    rows = bench.run(cases8[:2], models={"m": fake()}, repeats=3, jobs=3)
    assert collections.Counter(r["policy"] for r in rows) == {"baseline": 2, "naive": 2, "oracle": 2, "m": 6}
    assert sorted(r["repeat"] for r in rows if r["policy"] == "m") == [0, 0, 1, 1, 2, 2]
    s = bench.summarize(rows)["policies"]
    assert s["m"]["n"] == 6 and s["m"]["repeats"] == 3
    assert s["baseline"]["n"] == 2 and s["baseline"]["repeats"] == 1
    assert s["m"]["overall_sd_across_repeats"] == 0.0     # the fake answers the same each time
    assert "overall_sd_across_repeats" not in s["baseline"]


# ----------------------------------------------------------------------------- rows file and resume

def test_every_finished_row_is_in_the_rows_file(tmp_path, cases8, fake):
    path = tmp_path / "bench" / "rows.jsonl"
    rows = bench.run(cases8[:2], models={"m": fake()}, repeats=2, jobs=2, rows_path=path)
    lines = path.read_text().splitlines()
    assert len(lines) == len(rows) == 2 * 3 + 2 * 2
    in_file = {_key(json.loads(line)): json.loads(line) for line in lines}
    assert in_file == {_key(r): json.loads(json.dumps(r, default=str)) for r in rows}


def test_resume_finishes_a_partial_run_with_no_duplicates(tmp_path, cases8, fake, calls):
    cs = cases8[:3]
    full_path = tmp_path / "full.jsonl"
    full = bench.run(cs, models={"m": fake()}, repeats=2, rows_path=full_path)
    lines = full_path.read_text().splitlines()
    assert len(lines) == 3 * 3 + 3 * 2
    builtin = [x for x in lines if json.loads(x)["policy"] in bench.BUILTIN]
    model = [x for x in lines if json.loads(x)["policy"] == "m"]
    # a run killed part way: 4 built-in rows and 3 model rows whole, then half of a 4th model row
    path = tmp_path / "rows.jsonl"
    path.write_text("\n".join(builtin[:4] + model[:3]) + "\n" + model[3][: len(model[3]) // 2])
    notes = []
    again = bench.run(cs, models={"m": fake(calls=str(calls))}, repeats=2, rows_path=path, resume=True,
                      log=notes.append)
    assert _files(calls) == 6 - 3                          # only the missing calls were made
    assert again.resumed == 3 and again.skipped == []
    assert _dump(_no_builtin_latency(again)) == _dump(_no_builtin_latency(full))
    good, bad = bench.load_rows(path)
    assert bad == 1                                        # the half line stays apart, unread
    assert sorted(_key(r) for r in good) == sorted(_key(r) for r in full)    # each row once
    assert len(path.read_text().splitlines()) == 7 + 1 + (9 - 4) + 3
    assert any(n.startswith("resume: read back 7 rows from rows.jsonl (3 model rows)") for n in notes)


def test_an_interrupted_run_loses_no_finished_row(tmp_path, cases8, fake, calls):
    class Stop(Exception):
        """Stands in for Ctrl-C right after the second answer is written."""

    def log(line):
        if line.startswith("  [2/"):
            raise Stop

    cs, path = cases8[:3], tmp_path / "rows.jsonl"
    with pytest.raises(Stop):
        bench.run(cs, models={"m": fake()}, repeats=2, jobs=2, rows_path=path, log=log)
    good, bad = bench.load_rows(path)
    assert bad == 0 and sum(r["policy"] == "m" for r in good) == 2
    rows = bench.run(cs, models={"m": fake(calls=str(calls))}, repeats=2, jobs=2, rows_path=path,
                     resume=True, log=[].append)
    assert _files(calls) == 6 - 2 and rows.resumed == 2
    good, bad = bench.load_rows(path)
    keys = [_key(r) for r in good]
    assert bad == 0 and len(keys) == len(set(keys)) == 3 * 3 + 6
    assert [_key(r) for r in rows] == [(c["packet"]["case_id"], pol, r) for c in cs
                                       for pol, r in BUILTIN_KEYS + [("m", 0), ("m", 1)]]


def test_a_new_run_keeps_an_older_rows_file_that_holds_model_rows(tmp_path, cases8, fake):
    path, notes = tmp_path / "rows.jsonl", []
    bench.run(cases8[:1], models={"m": fake()}, rows_path=path, log=notes.append)
    first = path.read_text()
    bench.run(cases8[:1], models={"m": fake()}, rows_path=path, log=notes.append)
    kept = [p for p in tmp_path.iterdir() if p.name != "rows.jsonl"]
    assert len(kept) == 1 and kept[0].name.startswith("rows.") and kept[0].read_text() == first
    assert len(path.read_text().splitlines()) == 3 + 1
    assert any("kept it as " + kept[0].name in n for n in notes)
    # built-in rows only: cheap to make again, so the file just starts over
    only = tmp_path / "builtin" / "rows.jsonl"
    bench.run(cases8[:1], rows_path=only)
    bench.run(cases8[:1], rows_path=only)
    assert [p.name for p in only.parent.iterdir()] == ["rows.jsonl"]
    assert len(only.read_text().splitlines()) == 3


def test_load_rows_reads_old_rows_and_counts_broken_lines(tmp_path, cases8):
    path = tmp_path / "rows.jsonl"
    old = {k: v for k, v in bench.run(cases8[:1])[0].items() if k != "repeat"}   # written before repeats
    path.write_text("\n".join([json.dumps(old), "[1, 2]", "{\"case_id\": \"x\"}", "{not json", ""]) + "\n")
    good, bad = bench.load_rows(path)
    assert bad == 3 and len(good) == 1 and good[0]["repeat"] == 0


# ----------------------------------------------------------------------------- cost cap

def test_the_cost_cap_stops_new_calls_and_lists_the_skipped_ones(cases8, fake, calls):
    cs, notes = cases8[:3], []
    rows = bench.run(cs, models={"m": fake(cost=0.01, calls=str(calls))}, repeats=2, max_cost_usd=0.025,
                     log=notes.append)
    # spent before each start: 0.00, 0.01, 0.02 (under 0.025), then 0.03: three calls start
    assert _files(calls) == 3 and sum(r["policy"] == "m" for r in rows) == 3
    ids = [c["packet"]["case_id"] for c in cs]
    assert rows.skipped == [{"case_id": ids[1], "policy": "m", "repeat": 1},
                            {"case_id": ids[2], "policy": "m", "repeat": 0},
                            {"case_id": ids[2], "policy": "m", "repeat": 1}]
    assert any(n.startswith("skipped 3 model calls: cost cap $0.025 reached") for n in notes)
    assert sum(r["policy"] in bench.BUILTIN for r in rows) == 3 * 3      # built-in policies cost nothing


def test_the_cap_is_never_silent(cases8, fake, capsys):
    rows = bench.run(cases8[:1], models={"m": fake()}, repeats=2, max_cost_usd=0)
    assert len(rows.skipped) == 2 and not any(r["policy"] == "m" for r in rows)
    assert "skipped 2 model calls: cost cap $0 reached" in capsys.readouterr().err


def test_a_model_without_costs_is_named_when_a_cap_is_set(cases8, fake):
    notes = []
    rows = bench.run(cases8[:2], models={"m": fake(cost=None)}, max_cost_usd=1.0, log=notes.append)
    assert sum(r["policy"] == "m" for r in rows) == 2        # nothing to count, so nothing stops
    assert any("m reported no cost_usd" in n for n in notes)


def test_resumed_rows_count_toward_the_cap(tmp_path, cases8, fake, calls):
    cs, path = cases8[:2], tmp_path / "rows.jsonl"
    cmd = fake(cost=0.01, calls=str(calls))
    first = bench.run(cs, models={"m": cmd}, repeats=2, rows_path=path, max_cost_usd=0.015, log=[].append)
    assert _files(calls) == 2 and len(first.skipped) == 2
    again = bench.run(cs, models={"m": cmd}, repeats=2, rows_path=path, resume=True, max_cost_usd=0.02,
                      log=[].append)
    assert _files(calls) == 2 and again.resumed == 2 and len(again.skipped) == 2
    last = bench.run(cs, models={"m": cmd}, repeats=2, rows_path=path, resume=True, log=[].append)
    assert _files(calls) == 4 and last.skipped == [] and sum(r["policy"] == "m" for r in last) == 4
    good, bad = bench.load_rows(path)
    keys = [_key(r) for r in good]
    assert bad == 0 and len(keys) == len(set(keys)) == 2 * 3 + 4


def test_bad_settings_fail_before_any_call(tmp_path, cases8, fake):
    cs, path = cases8[:1], tmp_path / "rows.jsonl"
    for kw in ({"jobs": 0}, {"repeats": 0}, {"max_cost_usd": -1}, {"max_cost_usd": float("nan")},
               {"resume": True}):
        with pytest.raises(ValueError):
            bench.run(cs, models={"m": fake()}, **kw)
    with pytest.raises(ValueError, match="built-in"):
        bench.run(cs, models={"baseline": fake()}, rows_path=path)
    with pytest.raises(ValueError, match="no program"):
        bench.run(cs, models={"m": "/nonexistent/flexbench-model --x"}, rows_path=path)
    with pytest.raises(ValueError, match="split"):
        bench.run(cs, models={"m": "python -c 'unclosed"}, rows_path=path)
    with pytest.raises(ValueError) as e:     # with or without a rows file: the value never shows
        bench.run(cs, models={"m": "ANTHROPIC_API_KEY=sk-ant-test-0000 python -m flexbench.claude_policy"})
    assert "sk-ant" not in str(e.value)
    assert not path.exists()


def test_without_a_rows_file_a_missing_program_scores_invalid_as_before(cases8):
    rows = bench.run(cases8[:1], models={"m": "/nonexistent/flexbench-model"})
    m = [r for r in rows if r["policy"] == "m"]
    assert len(m) == 1 and m[0]["decision"]["call"] == "invalid"
    assert "could not start" in m[0]["decision"]["rationale"]


# ----------------------------------------------------------------------------- summary fields

def _srow(pol, case, rep, overall, latency, cost=None, tin=None, tout=None, served=None, version="v1"):
    r = {"case_id": f"ip1-0101-{case}", "assay": "ip1", "kind": "clean", "is_fault": False, "policy": pol,
         "repeat": rep, "version": version, "latency_s": latency, "cost_usd": cost,
         "decision": {"call": "genuine"}, **{m: overall for m in bench.METRICS}}
    for k, v in (("model_served", served), ("input_tokens", tin), ("output_tokens", tout)):
        if v is not None:
            r[k] = v
    return r


def test_summarize_adds_repeats_p90_cost_tokens_versions_and_sd():
    rows = [_srow("m", i, rep, 0.5 if rep == 0 else 0.7, latency=1.0 + i + 10 * rep, cost=0.01, tin=100,
                  tout=50, served=f"m-2026-0{rep + 1}") for rep in (0, 1) for i in range(10)]
    rows[3]["cost_usd"] = "free"                       # not a number: left out of the cost fields
    rows += [_srow("b", i, 0, 1.0, latency=0.001, cost=0.0) for i in range(8)]
    s = bench.summarize(rows)["policies"]
    m, b = s["m"], s["b"]
    # the existing fields keep their meaning
    assert m["n"] == 20 and m["overall"] == 0.6 and m["latency_median_s"] == 10.5
    assert m["cost_usd_total"] == 0.19 and m["invalid"] == 0
    assert m["repeats"] == 2
    assert m["latency_p90_s"] == 18.0                  # nearest rank: the 18th of 20 latencies, 1 to 20
    assert m["cost_usd_per_case"] == 0.01
    assert m["input_tokens_total"] == 2000 and m["output_tokens_total"] == 1000
    assert m["versions_served"] == ["m-2026-01", "m-2026-02"]
    assert m["overall_sd_across_repeats"] == pytest.approx(0.1414, abs=1e-4)   # sd of 0.5 and 0.7
    assert b["repeats"] == 1 and "overall_sd_across_repeats" not in b
    assert b["latency_p90_s"] is None                  # 8 latencies: too few for a 90th percentile
    assert b["input_tokens_total"] is None and b["output_tokens_total"] is None
    assert b["versions_served"] == ["v1"] and b["cost_usd_per_case"] == 0.0


def test_sd_across_repeats_compares_the_same_cases():
    """A repeat cut short (cost cap) is compared on the cases both repeats answered."""
    rows = [_srow("k", i, 0, 1.0 if i < 5 else 0.0, latency=1.0) for i in range(10)]
    rows += [_srow("k", i, 1, 1.0, latency=1.0) for i in range(5)]
    assert bench.summarize(rows)["policies"]["k"]["overall_sd_across_repeats"] == 0.0


# ----------------------------------------------------------------------------- estimate

def test_estimate_math_on_a_fake_adapter(tmp_path, monkeypatch, request, cases8):
    name = "fake_adapter_" + uuid.uuid4().hex[:8]
    (tmp_path / f"{name}.py").write_text(FAKE_ADAPTER)
    monkeypatch.syspath_prepend(str(tmp_path))
    request.addfinalizer(lambda: sys.modules.pop(name, None))
    cs, py = cases8[:2], shlex.quote(sys.executable)
    est = bench.estimate(cs, {"a": f"{py} -m {name}",
                              "b": f"{py} -m {name} --model fake-model-2",
                              "c": f"{py} -m{name} --model=nope-9",
                              "d": f"{py} -c 'print(1)'",
                              "e": f"{py} -m no_such_module_{uuid.uuid4().hex[:8]}"}, repeats=3)
    mod = importlib.import_module(name)
    tok = 3 * sum(len(json.dumps(mod.build_request(policies.model_packet(c["packet"])))) / 3.0 for c in cs)
    a = est["a"]
    assert (a["module"], a["model"], a["requests"]) == (name, "fake-model-1", 6)
    assert a["input_tokens"] == round(tok)
    assert a["price_per_mtok"] == {"input": 3.0, "output": 15.0, "cached_input": 0.3}
    assert a["usd_input"] == pytest.approx(tok * 3.0 / 1e6, abs=1e-4)
    for k in bench.OUTPUT_TOKEN_SCENARIOS:
        assert a["usd"][k] == pytest.approx((tok * 3.0 + 6 * k * 15.0) / 1e6, abs=1e-4)
    assert sorted(a["usd"]) == [2000, 5000, 10000]
    assert a["max_output_tokens"] == 8000
    assert a["usd_at_max_output"] == pytest.approx((tok * 3.0 + 6 * 8000 * 15.0) / 1e6, abs=1e-4)
    assert "/ 3.0" in a["assumption"]
    b = est["b"]                                   # the command's --model picks the price
    assert b["model"] == "fake-model-2"
    assert b["usd"][2000] == pytest.approx((tok * 1.0 + 6 * 2000 * 2.0) / 1e6, abs=1e-4)
    for k in "cde":
        assert est[k]["usd"] == bench.NO_PRICE and est[k]["why"], k
    assert est["c"]["model"] == "nope-9" and est["c"]["input_tokens"] == round(tok)
    assert est["d"]["module"] is None and est["e"]["input_tokens"] is None
    assert mod.SENT == []
    table = bench.format_estimate(est)
    assert "/ 3.0" in table and "no price" in table and "fake-model-2" in table and table.isascii()


def test_estimate_with_the_claude_adapter_sends_nothing(cases8, monkeypatch):
    from flexbench import claude_policy as cp
    sent = []

    def no_network(*args, **kwargs):
        sent.append(args)
        raise AssertionError("estimate opened a connection")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    cs = cases8[:2]
    e = bench.estimate(cs, {"opus": f"{shlex.quote(sys.executable)} -m flexbench.claude_policy"})["opus"]
    tok = sum(len(json.dumps(cp.build_request(policies.model_packet(c["packet"])))) / 3.0 for c in cs)
    price = cp.PRICES_PER_MTOK[cp.DEFAULT_MODEL]
    assert e["model"] == cp.DEFAULT_MODEL and e["requests"] == 2 and e["input_tokens"] == round(tok)
    assert e["usd"][5000] == pytest.approx((tok * price["input"] + 2 * 5000 * price["output"]) / 1e6, abs=1e-4)
    assert e["max_output_tokens"] == cp.build_request(cs[0]["packet"])["max_tokens"]
    assert sent == []


def test_the_estimate_ceiling_uses_the_output_cap_the_command_sets(cases8):
    """estimate() builds each request with the adapter's defaults; a cap set on the command itself
    (claude_policy --max-tokens, openai_policy --max-output-tokens) must still set the ceiling."""
    from flexbench import claude_policy as cp
    py, cs = shlex.quote(sys.executable), cases8[:2]
    est = bench.estimate(cs, {"default": f"{py} -m flexbench.claude_policy",
                              "big": f"{py} -m flexbench.claude_policy --max-tokens 32000",
                              "small": f"{py} -m flexbench.claude_policy --effort low --max-tokens=4000",
                              "out": f"{py} -m flexbench.claude_policy --max-output-tokens 20000",
                              "junk": f"{py} -m flexbench.claude_policy --max-tokens lots"})
    out_price = cp.PRICES_PER_MTOK[cp.DEFAULT_MODEL]["output"]
    assert est["default"]["max_output_tokens"] == est["junk"]["max_output_tokens"] == cp.DEFAULT_MAX_TOKENS
    for name, cap in (("big", 32000), ("small", 4000), ("out", 20000)):
        e = est[name]
        assert e["max_output_tokens"] == cap, name
        assert e["usd_at_max_output"] == pytest.approx(e["usd_input"] + 2 * cap * out_price / 1e6, abs=1e-4)
        assert e["usd"] == est["default"]["usd"]          # the output scenarios do not depend on the cap


# ----------------------------------------------------------------------------- command line

def test_cli_estimate_sends_nothing_and_starts_nothing(tmp_path, monkeypatch, capsys, fake, calls):
    started, sent = [], []

    def no_process(*args, **kwargs):
        started.append(args)
        raise AssertionError("--estimate started a process")

    def no_network(*args, **kwargs):
        sent.append(args)
        raise AssertionError("--estimate opened a connection")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    out = tmp_path / "out"
    rc = main(["bench", "--assays", "barr", "--seeds", "101", "--estimate", "--repeats", "2",
               "--model", f"opus={shlex.quote(sys.executable)} -m flexbench.claude_policy",
               "--model", f"fake={fake(calls=str(calls))}", "--out", str(out)])
    text = capsys.readouterr().out
    assert rc == 0
    assert "claude-opus-5-5" in text and "no price" in text and "/ 3.0" in text and " 16 " in text
    assert started == [] and sent == [] and _files(calls) == 0 and not out.exists()


def test_cli_run_with_a_cost_cap_then_resume(tmp_path, capsys, fake, calls):
    out = tmp_path / "out"
    base = ["bench", "--assays", "barr", "--seeds", "101", "--out", str(out),
            "--model", f"fake={fake(cost=0.01, calls=str(calls))}"]
    assert main(base + ["--max-cost", "0.025"]) == 0
    text = capsys.readouterr().out
    assert "skipped 5 model calls: cost cap $0.025 reached" in text
    assert '"fake"' in text and '"overall"' in text            # the per-policy summary, as before
    summary = json.loads((out / "bench" / "summary.json").read_text())
    assert len(summary["run"]["skipped"]) == 5 and summary["policies"]["fake"]["n"] == 3
    assert _files(calls) == 3
    assert main(base + ["--resume", "--jobs", "4"]) == 0
    assert _files(calls) == 8                                   # only the 5 skipped calls were made
    good, bad = bench.load_rows(out / "bench" / "rows.jsonl")
    keys = [_key(r) for r in good]
    assert bad == 0 and len(keys) == len(set(keys)) == 8 * 3 + 8
    scores = [json.loads(line) for line in (out / "bench" / "scores.jsonl").read_text().splitlines()]
    assert [_key(r) for r in scores] == [(f"barr-0101-{i}", pol, r) for i in range(8)
                                         for pol, r in BUILTIN_KEYS + [("fake", 0)]]
    summary = json.loads((out / "bench" / "summary.json").read_text())
    assert summary["run"]["skipped"] == [] and summary["run"]["resumed_model_rows"] == 3
    assert summary["policies"]["fake"]["n"] == 8 and summary["policies"]["fake"]["cost_usd_total"] == 0.08
    assert summary["policies"]["baseline"]["n"] == 8
    assert _files(out / "bench" / "packets") == _files(out / "bench" / "answers") == 8


# ----------------------------------------------------------------------------- what a model is sent

def test_no_model_packet_names_its_hidden_kind():
    # case_id ends in the index of the hidden kind, so models are never sent it; no other
    # value may carry a kind's name either (all 128 held-out cases)
    cs = bench.make_cases(bench.CASE_ASSAYS, bench.HELD_OUT_SEEDS)
    for c in cs:
        sent = policies.model_packet(c["packet"])
        assert "case_id" not in sent and set(sent) == set(c["packet"]) - {"case_id"}
        text = json.dumps(sent)
        assert not [k for k in cases_mod.KINDS if k in text], c["packet"]["case_id"]


def test_output_that_is_not_utf8_is_an_unparseable_answer_not_a_crash(cases8):
    code = ("import sys; sys.stdout.buffer.write(b'\\xff\\xfe not utf-8\\n'); "
            "sys.stderr.buffer.write(b'\\xc3\\x28\\n')")
    d = policies.external(f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}", cases8[0]["packet"], timeout=30)
    assert d["call"] == "invalid" and "unparseable output" in d["rationale"]
    ok = ("import sys; sys.stdout.buffer.write(b'\\xff\\n'); "
          "print('{\"call\": \"genuine\", \"suspect_wells\": [], \"exclude_wells\": [], \"next\": {\"type\": \"none\"}}')")
    d = policies.external(f"{shlex.quote(sys.executable)} -c {shlex.quote(ok)}", cases8[0]["packet"], timeout=30)
    assert d["call"] == "genuine"      # the last line still decides
