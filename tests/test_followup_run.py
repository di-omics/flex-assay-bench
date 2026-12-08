"""The follow-up robot side (flexbench.followup_run, flexbench.fakeflex): spec section 11, items 1-13.

Offline: the only robot is FakeFlex on 127.0.0.1, and the step records are written by hand in the formats of spec
section 3 (no plan side, no engine). Test 7 is the kill-and-restart drill of spec 8.3 with a child process.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from flexbench import followup_io as fio
from flexbench import followup_run as fr
from flexbench import robot
from flexbench.fakeflex import FakeFlex

ROOT = pathlib.Path(__file__).resolve().parent.parent
TAG = "fu01-0123abcd"
PROTO = f"followup_ip1_96_p1000_{TAG}.py"
DECK = [["D2", "nest_12_reservoir_15ml"], ["B2", "corning_96_wellplate_360ul_flat"],
        ["A1", "opentrons_flex_96_filtertiprack_200ul"]]
ANALYSIS = {
    "labware": [{"id": f"lw-{s}", "loadName": n, "definitionUri": f"opentrons/{n}/1", "location": {"slotName": s}}
                for s, n in DECK],
    "runTimeParameters": [{"variableName": "mount", "type": "str", "value": "left", "default": "left"},
                          {"variableName": "dry_run", "type": "bool", "value": False, "default": False},
                          {"variableName": "lift_mm", "type": "float", "value": 0.0, "default": 0.0}],
    "commands": [{"commandType": t, "params": p} for t, p in (
        ("home", {}), ("loadLabware", {"loadName": DECK[0][1]}),
        ("comment", {"message": "g001 cells: fresh cells into columns 2-4"}), ("pickUpTip", {}),
        ("aspirate", {"volume": 35.0}), ("dispense", {"volume": 35.0}), ("dropTipInPlace", {}))],
    "errors": []}


def make_step(tmp: pathlib.Path, purpose="demo", evidence="fixture", tips="fresh") -> pathlib.Path:
    """A campaign folder with step-01 ready to upload: hand-written records of spec 3.1, 3.4 and 3.6."""
    root, fx = tmp / "campaign", evidence == "fixture"
    s1 = root / "step-01"
    s1.mkdir(parents=True)
    intake = ({"file": "step-00/FIXTURE_intake.json", "evidence": "fixture", "run_ids": {"assay": "FIXTURE-RUN-1"}}
              if fx else {"file": "step-00/intake.json", "evidence": "measured", "run_ids": {"assay": "run-1"}})
    fio.write_replace(root / "campaign.json", {"schema": fio.SCHEMAS["campaign"], "purpose": purpose,
                                               "main": {"intake": intake, "run_log": None}})
    name = f"flexbench ip1 96-well follow-up {TAG}" + (" FIXTURE" if fx else "")
    (s1 / PROTO).write_text(f'metadata = {{"protocolName": {json.dumps(name)}, "author": "test"}}\n'
                            'requirements = {"robotType": "Flex", "apiLevel": "2.20"}\n\n\n'
                            "def run(protocol):\n    pass\n")
    fio.write_replace(s1 / "plan.json", {"schema": "flexbench.plan/1", "followup": {"tag": TAG}})
    fio.write_replace(s1 / "resolved.json", {"schema": fio.SCHEMAS["resolved"], "step": 1, "tag": TAG,
                                             "evidence": evidence, "label": fio.FIXTURE_NOTE if fx else "measured",
                                             "tips": {"mode": tips}, "deck": DECK, "protocol_file": PROTO,
                                             "protocol_name": name})
    fio.write_replace(s1 / "engine_check.json", {"schema": fio.SCHEMAS["engine"], "ok": True, "protocol_file": PROTO,
                                                 "protocol_sha256": fio.sha256_file(s1 / PROTO),
                                                 "plan_sha256": fio.sha256_file(s1 / "plan.json"),
                                                 "pipetting_commands": 2})
    return root


@pytest.fixture
def fake():
    with FakeFlex(ANALYSIS).serve() as f:
        yield f


def cli(capsys, cmd, root, fake=None, *extra) -> tuple[int, str]:
    rc = fr.main([str(a) for a in (cmd, "--dir", root, *(("--host", fake.host) if fake else ()), *extra)])
    return rc, capsys.readouterr().out


def rows(root) -> list[dict]:
    return fio.journal_read(root / "step-01")[0]


def state(root) -> dict:
    return fio.journal_state(rows(root))


def dargs(root, lpc, mode="practice", go=True, ok=None, note="deck matches the sheet", extra=()) -> list:
    ok = fio.sha256_file(root / "step-01" / PROTO)[:12] if ok is None else ok
    return (["--mode", mode, "--offsets-from-run", lpc] + ["--go"] * go + ["--operator-ok", ok] * bool(ok)
            + ["--note", note] * bool(note) + list(extra))


def ready(capsys, tmp, fake, mode="practice", **kw) -> tuple[pathlib.Path, str, str]:
    """A verified upload and an LPC run (the App's Labware Position Check): (root, protocol id, LPC run id)."""
    root = make_step(tmp, **kw)
    rc, out = cli(capsys, "upload", root, fake, "--mode", mode, "--wait", 5)
    assert rc == 0, out
    pid = state(root)["upload"]["protocol_id"]
    return root, pid, fake.lpc_run(pid)


def child_env() -> dict:
    return dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])))


def plays(fake) -> list:
    return [r["action"] for r in fake.requests if r.get("action")]


def creates(fake) -> int:
    return sum(p["path"] == "/runs" for p in fake.posts())


def test_upload_journals_and_verifies(tmp_path, fake, capsys):
    root = make_step(tmp_path)
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
    r = rows(root)
    assert rc == 0 and [x["event"] for x in r] == ["upload_sent", "upload_returned"], out
    assert r[0]["robot"]["fake"] is True and r[0]["protocol_sha256"] == fio.sha256_file(root / "step-01" / PROTO)
    assert r[1]["verified"] is True and r[1]["known"] is False and r[1]["protocol_id"] in fake.protocols
    assert "[FIXTURE] UPLOADED: protocol " + r[1]["protocol_id"] in out
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
    assert rc == 0 and rows(root)[-1]["protocol_id"] == r[1]["protocol_id"] and rows(root)[-1]["known"] is True
    assert len(fake.protocols) == 1


def test_upload_refuses_changed_bytes(tmp_path, fake, capsys):
    root = make_step(tmp_path)
    with open(root / "step-01" / PROTO, "a", encoding="utf-8") as f:
        f.write("# edited after the engine check\n")
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice")
    assert rc == 2 and "REFUSED [protocol_unchecked]" in out and fake.requests == [] and rows(root) == []


@pytest.mark.parametrize("kw, code", [({"go": False}, "no_go"), ({"ok": ""}, "operator_ok_missing"),
                                      ({"ok": "0123456789ab"}, "operator_ok_mismatch"),
                                      ({"note": "looks fine"}, "note_missing")])
def test_operator_ok_refusals_send_nothing(tmp_path, fake, capsys, kw, code):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    n, journal = len(fake.requests), (root / "step-01" / fio.JOURNAL).read_bytes()
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, **kw))
    assert rc == 2 and f"REFUSED [{code}]" in out
    assert len(fake.requests) == n and (root / "step-01" / fio.JOURNAL).read_bytes() == journal


def test_real_mode_refusals(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path / "fixture", fake)
    n = len(fake.requests)
    assert "REFUSED [fixture_real]" in cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real"))[1]
    plan_tips = make_step(tmp_path / "plan", evidence="measured", tips="plan")
    assert "REFUSED [tips_unverified_real]" in cli(capsys, "upload", plan_tips, fake, "--mode", "real")[1]
    assert len(fake.requests) == n
    root, pid, _ = ready(capsys, tmp_path / "measured", fake, "real", evidence="measured")
    lpc, n = fake.lpc_run(pid, {"dry_run": True}), len(fake.requests)
    assert "REFUSED [mount_unknown]" in cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real"))[1]
    assert len(fake.requests) == n
    left = ["--expect-mount", "left"]
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=left))
    assert rc == 2 and "REFUSED [lpc_dry_run_real]" in out
    lpc = fake.lpc_run(pid, {"lift_mm": 1.5})
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=left))
    assert rc == 2 and "REFUSED [lpc_params_mismatch]" in out and "lift_mm 1.5 (expected 0.0)" in out
    assert len(fake.requests) > n and all(r["method"] == "GET" for r in fake.requests[n:])
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=left + ["--expect-lift-mm", 1.5]))
    sent = next(r for r in rows(root) if r["event"] == "start_sent")
    assert rc == 0 and "REAL RUN" in out and creates(fake) == 1 and plays(fake) == ["play"]
    assert sent["expected_parameters"] == {"mount": "left", "dry_run": False, "lift_mm": 1.5}


def test_real_mode_takes_mount_and_lift_from_the_main_log(tmp_path, fake, capsys):
    root, pid, _ = ready(capsys, tmp_path, fake, "real", evidence="measured")
    f = "step-00/runs/run-1.json"
    fio.write_replace(root / f, {"data": {"id": "run-1", "runTimeParameters": [
        {"variableName": "mount", "value": "left"}, {"variableName": "lift_mm", "value": 1.5}]}})
    camp = fio.read_json(root / "campaign.json")
    camp["main"]["run_log"] = {"file": f, "sha256": fio.sha256_file(root / f), "run_id": "run-1"}
    fio.write_replace(root / "campaign.json", camp)
    lpc, n = fake.lpc_run(pid, {"lift_mm": 1.5}), len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=["--expect-lift-mm", 0.5]))
    assert rc == 2 and "REFUSED [lpc_params_mismatch]" in out and len(fake.requests) == n
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real"))
    sent = next(r for r in rows(root) if r["event"] == "start_sent")
    assert rc == 0 and sent["expected_parameters"] == {"mount": "left", "dry_run": False, "lift_mm": 1.5}, out
    assert sent["expected_from"] == f"the main run log {f}" and sent["lpc_parameters"]["lift_mm"] == 1.5


def test_purpose_and_identity(tmp_path, fake, capsys):
    root = make_step(tmp_path / "experiment", purpose="experiment")
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice")
    assert rc == 2 and "REFUSED [fake_robot_for_experiment]" in out and rows(root) == []
    assert [(r["method"], r["path"]) for r in fake.requests] == [("GET", "/health")]
    root, pid, lpc = ready(capsys, tmp_path / "demo", fake)
    with FakeFlex(ANALYSIS, serial="FAKE-0002").serve() as other:
        rc, out = cli(capsys, "dispatch", root, other, *dargs(root, lpc))
        assert rc == 2 and "REFUSED [robot_changed]" in out
        assert [(r["method"], r["path"]) for r in other.requests] == [("GET", "/health")]

    class NamedFlex(FakeFlex):             # answers /health with a robot's name, not FAKE_MARK
        def route(self, method, path, q, body, headers):
            status, payload, after = super().route(method, path, q, body, headers)
            return status, (dict(payload, name="flex-01") if path == "/health" else payload), after

    with NamedFlex(ANALYSIS).serve() as named:
        rc, out = cli(capsys, "reconcile", root, named)
        assert rc == 0 and "nothing open" in out and named.requests == []      # plain reconcile, nothing open
        rc, out = cli(capsys, "upload", make_step(tmp_path / "demo2"), named, "--mode", "practice")
        assert rc == 2 and "REFUSED [real_robot_for_demo]" in out
        assert [(r["method"], r["path"]) for r in named.requests] == [("GET", "/health")]


def test_protocol_checks_send_gets_only(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    proto, n = fake.protocols.pop(pid), len(fake.requests)
    assert "REFUSED [protocol_missing]" in cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[1]
    fake.protocols[pid] = dict(proto, metadata={"protocolName": "flexbench ip1 96-well follow-up fu01-ffffffff"})
    assert "REFUSED [protocol_mismatch]" in cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[1]
    fake.protocols[pid] = proto
    assert "REFUSED [lpc_wrong_protocol]" in cli(capsys, "dispatch", root, fake, *dargs(root, "fake-run-999"))[1]
    assert all(r["method"] == "GET" for r in fake.requests[n:]) and rows(root)[-1]["event"] == "upload_returned"


def test_active_or_started_runs_refused(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    fake.touchscreen(lpc, "start")
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    assert rc == 2 and "REFUSED [run_active]" in out
    fake.finish(lpc)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid)))
    assert rc == 2 and "REFUSED [protocol_already_ran]" in out and lpc in out
    assert fake.posts("/runs") == [] and [r["event"] for r in rows(root)] == ["upload_sent", "upload_returned"]


def test_restart_after_dispatch_then_reconcile(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    fake.hold_play_s = 120.0
    with open(tmp_path / "child.txt", "w", encoding="utf-8") as log:
        child = subprocess.Popen([sys.executable, "-m", "flexbench.followup_run", "dispatch", "--dir", str(root),
                                  "--host", fake.host, "--timeout", "120", *dargs(root, lpc)],
                                 cwd=ROOT, env=child_env(), stdout=log, stderr=subprocess.STDOUT)
        try:
            seen = fake.play_seen.wait(60)
        finally:
            child.kill()
            child.wait()
    assert seen, (tmp_path / "child.txt").read_text()
    assert [r["event"] for r in rows(root)] == ["upload_sent", "upload_returned", "start_sent"]
    rid = next(r for r in fake.runs if r != lpc)
    assert rid.startswith("fake-run-002-")
    rc, out = cli(capsys, "status", root)
    assert rc == 1 and "OPEN since" in out and "robot start was sent and its outcome was never recorded" in out
    n = len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    assert rc == 2 and "REFUSED [dispatch_open]" in out and len(fake.requests) == n
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and f"candidate {rid}" in out and "1 candidate. Match it at the robot" in out, out
    assert "status     running (started, current run)" in out and "pipetting  0 of 2 commands done" in out
    assert "deck       3 of 3 labware as planned; 3 labware offsets" in out
    assert "last step  g001 cells: fresh cells into columns 2-4" in out
    assert "parameters mount left, dry_run false, lift_mm 0.0" in out
    assert "robot start printed this run id before the interruption" in out
    for prefix, code in ((rid[:7], "prefix_short"), ("fake-run", "prefix_ambiguous")):
        rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", prefix)
        assert rc == 2 and f"REFUSED [{code}]" in out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", "fake-run-002")
    assert rc == 0 and f"RECONCILED: the follow-up's Flex run is {rid} (running, practice)" in out
    assert all(r["method"] == "GET" for r in fake.requests[n:])
    n = len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real"))
    assert rc == 2 and "REFUSED [fixture_real]" in out and len(fake.requests) == n
    fake.finish(rid)
    assert cli(capsys, "pull", root, fake)[0] == 0
    assert [r["event"] for r in rows(root)] == ["upload_sent", "upload_returned", "start_sent", "reconciled", "pulled"]
    assert creates(fake) == 1 and plays(fake) == ["play"]


def test_lost_answer_idle_run(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    fake.drop_next_create = True
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    rid = next(r for r in fake.runs if r != lpc)
    assert rc == 1 and "stays OPEN" in out and state(root)["open"] and fake.runs[rid]["status"] == "idle"
    assert rows(root)[-1]["new_runs"] == [{"id": rid, "status": "idle"}] and plays(fake) == []
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and "status     idle (never started, current run)" in out and "An idle run" in out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid)
    assert rc == 2 and "REFUSED [run_idle]" in out
    fake.touchscreen(rid, "cancel")
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid)[0] == 0
    st = state(root)
    assert st["open"] is None and not st["spent"] and st["runs"][-1]["run_id"] == rid
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play"]


def test_rc2_auto_close_only_without_new_run(tmp_path, fake, capsys, monkeypatch):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    monkeypatch.setattr(fr, "run_robot", lambda argv, echo=None: (2, ["REFUSED: refused by the test"], None))
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    last = rows(root)[-1]
    assert rc == 2 and "CLOSED" in out and last["event"] == "reconciled" and last["run_id"] is None
    assert last["by"] == "robot start refused before any POST (rc 2); no new run seen" and not state(root)["open"]

    def made_a_run(argv, echo=None):
        fake.lpc_run(pid)
        return 2, ["REFUSED: refused by the test"], None

    monkeypatch.setattr(fr, "run_robot", made_a_run)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    assert rc == 1 and state(root)["open"] and rows(root)[-1]["event"] == "start_returned"
    assert fake.posts("/runs") == []


@pytest.mark.parametrize("case", ["none", "lpc_started", "rolled_over", "nothing_open"])
def test_confirm_none_rules(tmp_path, fake, capsys, monkeypatch, case):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    if case == "nothing_open":
        n = len(fake.requests)
        rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
        assert rc == 2 and "REFUSED [nothing_open]" in out and len(fake.requests) == n
        return
    with monkeypatch.context() as m:        # robot.py returns 1 for a 409 on POST /runs: nothing made, nothing played
        m.setattr(fr, "run_robot", lambda argv, echo=None: (1, ["START FAILED: refused by the test"], None))
        assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 1 and state(root)["open"]
    if case == "lpc_started":
        fake.touchscreen(lpc, "start")
    if case == "rolled_over":
        other = tmp_path / "other.py"
        other.write_text('metadata = {"protocolName": "another protocol"}\n')
        c = robot.Client(fake.host, read_only=False)
        opid = c.post_file("/protocols", "files", other)["data"]["id"]
        for _ in range(25):
            c.post("/runs", {"protocolId": opid})
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and ("1 candidate." if case == "lpc_started" else "0 candidates.") in out
    n = len(fake.requests)
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
    assert all(r["method"] == "GET" for r in fake.requests[n:])
    if case == "none":
        assert rc == 0 and rows(root)[-1]["run_id"] is None and rows(root)[-1]["by"] == "operator --confirm-none"
        assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play"]
    else:
        code = "candidates_exist" if case == "lpc_started" else "history_rolled_over"
        assert rc == 2 and f"REFUSED [{code}]" in out and state(root)["open"]


def test_lock_and_damaged_journal(tmp_path, fake, capsys):
    root = make_step(tmp_path)
    code = ("import sys, time\nfrom flexbench import followup_io as fio\nfio.step_lock(sys.argv[1]).acquire()\n"
            "print('held', flush=True)\ntime.sleep(120)\n")
    holder = subprocess.Popen([sys.executable, "-c", code, str(root / "step-01")], cwd=ROOT, env=child_env(),
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        rc, out = cli(capsys, "upload", root, fake, "--mode", "practice")
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()
    assert rc == 2 and "REFUSED [locked]" in out and f"pid {holder.pid}" in out
    with open(root / "step-01" / fio.JOURNAL, "ab") as f:
        f.write(b'{"schema": "flexbench.followup_journal/1", "seq": 1, "at": "2030-01-01T12:00:00+00:00", "ev')
    for cmd, extra in (("upload", ("--mode", "practice")), ("reconcile", ()), ("pull", ())):
        rc, out = cli(capsys, cmd, root, fake, *extra)
        assert rc == 2 and "REFUSED [journal_damaged]" in out
    assert fake.requests == []


def test_practice_does_not_spend_real_does(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake, evidence="measured")
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = list(fake.runs)[-1]
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid)[0] == 0 and not state(root)["spent"]
    fake.finish(rid)
    real = dargs(root, fake.lpc_run(pid), "real", extra=["--expect-mount", "left"])
    rc, out = cli(capsys, "dispatch", root, fake, *real)
    assert rc == 0 and "REAL RUN" in out, out
    rid = list(fake.runs)[-1]
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid)
    assert rc == 0 and "spends the decision" in out and state(root)["spent"]
    n = len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *real)
    assert rc == 2 and "REFUSED [decision_spent]" in out and len(fake.requests) == n
    assert cli(capsys, "status", root)[0] == 0


def test_pull(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid, n = list(fake.runs)[-1], len(fake.requests)
    rc, out = cli(capsys, "pull", root, fake)
    assert rc == 2 and "REFUSED [not_reconciled]" in out and len(fake.requests) == n
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid)[0] == 0
    assert cli(capsys, "pull", root, fake)[0] == 1          # saved, but the run is still going
    fake.finish(rid)
    rc, out = cli(capsys, "pull", root, fake)
    path, last = root / "step-01" / "runs" / f"{rid}.json", rows(root)[-1]
    assert rc == 0 and last["event"] == "pulled" and last["file"] == f"runs/{rid}.json"
    assert last["sha256"] == fio.sha256_file(path) and last["status"] == "succeeded" and last["complete"] is True
    assert len(json.loads(path.read_text())["commands"]["data"]) == len(ANALYSIS["commands"])
