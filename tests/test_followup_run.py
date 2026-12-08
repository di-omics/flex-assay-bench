"""The follow-up robot side (flexbench.followup_run, flexbench.fakeflex): spec section 11, items 1-13, and round 2.

Offline: the only robot is FakeFlex on 127.0.0.1, and the step records are written by hand in the formats of spec
section 3 (no engine): resolved.json carries followup_plan.tag_of of itself, as prepare writes it, and journal rows
are written with followup_io.journal_append only. Test 7 is the kill-and-restart drill of spec 8.3 with a child
process; Killed stands in for a kill inside the test process.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys

import pytest

from flexbench import fakeflex, robot
from flexbench import followup_io as fio
from flexbench import followup_plan as fp
from flexbench import followup_run as fr
from flexbench.fakeflex import FakeFlex

ROOT = pathlib.Path(__file__).resolve().parent.parent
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
REAL = ["--expect-mount", "left", "--expect-lift-mm", "0"]      # real mode with no main run log (round 4 OP4-6)


def make_step(tmp: pathlib.Path, purpose="demo", evidence="fixture", tips="fresh", anchors=("A11", "E11")):
    """A campaign folder with step-01 ready to upload: hand-written records of spec 3.1, 3.4 and 3.6."""
    root, fx = tmp / "campaign", evidence == "fixture"
    s1 = root / "step-01"
    s1.mkdir(parents=True)
    intake = ({"file": "step-00/FIXTURE_intake.json", "evidence": "fixture", "run_ids": {"assay": "FIXTURE-RUN-1"}}
              if fx else {"file": "step-00/intake.json", "evidence": "measured", "run_ids": {"assay": "run-1"}})
    fio.write_replace(root / "campaign.json", {"schema": fio.SCHEMAS["campaign"], "purpose": purpose,
                                               "main": {"intake": intake, "run_log": None}})
    res = {"schema": fio.SCHEMAS["resolved"], "step": 1, "evidence": evidence,
           "label": fio.FIXTURE_NOTE if fx else "measured", "tips": {"mode": tips}, "deck": DECK,
           "bridge": {"compound": "carbachol", "final_uM": 10.0, "main_anchor_wells": list(anchors)}}
    tag = fp.tag_of(res)
    res.update(tag=tag, protocol_file=f"followup_ip1_96_p1000_{tag}.py",
               protocol_name=f"flexbench ip1 96-well follow-up {tag}" + (" FIXTURE" if fx else ""))
    (s1 / res["protocol_file"]).write_text(f'metadata = {{"protocolName": {json.dumps(res["protocol_name"])}, '
                                           '"author": "test"}\nrequirements = {"robotType": "Flex", "apiLevel": '
                                           '"2.20"}\n\n\ndef run(protocol):\n    pass\n')
    fio.write_replace(s1 / "plan.json", {"schema": "flexbench.plan/1", "followup": {"tag": tag}})
    fio.write_replace(s1 / "resolved.json", res)
    checked(root)
    return root


def protocol(root) -> pathlib.Path:
    return root / "step-01" / fio.read_json(root / "step-01" / "resolved.json")["protocol_file"]


def checked(root) -> None:
    """engine_check.json ok for the protocol and plan bytes on disk, as followup check writes it."""
    s1, p = root / "step-01", protocol(root)
    fio.write_replace(s1 / "engine_check.json", {"schema": fio.SCHEMAS["engine"], "ok": True, "protocol_file": p.name,
                                                 "protocol_sha256": fio.sha256_file(p),
                                                 "plan_sha256": fio.sha256_file(s1 / "plan.json"),
                                                 "pipetting_commands": 2})


def edit(path, change) -> None:
    rec = fio.read_json(path)
    change(rec)
    fio.write_replace(path, rec)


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
    ok = fio.sha256_file(protocol(root))[:12] if ok is None else ok
    return (["--mode", mode, "--offsets-from-run", lpc] + ["--go"] * go + ["--operator-ok", ok] * bool(ok)
            + ["--note", note] * bool(note) + list(extra))


def ready(capsys, tmp, fake, mode="practice", **kw) -> tuple[pathlib.Path, str, str]:
    """A verified upload and an LPC run (the App's Labware Position Check): (root, protocol id, LPC run id). A
    measured step's robot has a run history at the upload, as a real robot does (round 4 RS4-1: a real dispatch needs
    a look at the run list that shares a run with the next)."""
    root = make_step(tmp, **kw)
    if kw.get("evidence") == "measured" and not fake.runs:
        other_runs(fake, tmp, 1)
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


def gets_only(fake, n) -> bool:
    return all(r["method"] == "GET" for r in fake.requests[n:])


class Killed(BaseException):
    """Stands in for SIGKILL: no except Exception catches it, and no journal row comes after it."""


def kill_after_play(m) -> None:
    """robot start dies right after its play request (round 1 child.py, kill point after_play)."""
    play = robot.send_action

    def send_action(c, rid, action):
        out = play(c, rid, action)
        if action == "play":
            raise Killed
        return out

    m.setattr(robot, "send_action", send_action)


def open_without_a_run(capsys, root, fake, lpc, monkeypatch, mode="practice", extra=()) -> None:
    """A dispatch left open by a robot start that made no run (robot.py returns 1 for a 409 on POST /runs)."""
    with monkeypatch.context() as m:
        m.setattr(fr, "run_robot", lambda argv, echo=None: (1, ["START FAILED: refused by the test"], None))
        assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc, mode, extra=extra))[0] == 1
    assert state(root)["open"]


def lag(monkeypatch, hours=3.0) -> None:
    """The robot's clock runs this many hours behind the computer's (round 1 skew.py)."""
    monkeypatch.setattr(fakeflex, "_now", lambda: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours))
                        .isoformat(timespec="microseconds"))


def other_runs(fake, tmp, n=25) -> None:
    """n runs of another protocol POSTed straight to the robot, which keeps 20: older runs drop off its list."""
    other = tmp / "other.py"
    other.write_text('metadata = {"protocolName": "another protocol"}\n')
    c = robot.Client(fake.host, read_only=False)
    opid = c.post_file("/protocols", "files", other)["data"]["id"]
    for _ in range(n):
        c.post("/runs", {"protocolId": opid})


def clear_history(fake) -> None:
    """The robot's run history cleared (a reset in the App): GET /runs lists nothing."""
    with fake.lock:
        fake.runs.clear()
        fake.commands.clear()


@contextlib.contextmanager
def held(*sdirs):
    """Another process holds the step lock of each folder, as a second command would; yields its pid."""
    code = ("import sys, time\nfrom flexbench import followup_io as fio\nfor d in sys.argv[1:]:\n"
            "    fio.step_lock(d).acquire()\nprint('held', flush=True)\ntime.sleep(120)\n")
    p = subprocess.Popen([sys.executable, "-c", code, *map(str, sdirs)], cwd=ROOT, env=child_env(),
                         stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "held"
        yield p.pid
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


def stop_args(cmd: str) -> tuple:
    """A stop command as printed, <robot IP> filled in, through python -m flexbench's own parser (parse only)."""
    words = shlex.split(cmd.replace("<robot IP>", "127.0.0.1"))
    assert words[:4] == ["python", "-m", "flexbench", "robot"] and "<" not in " ".join(words), cmd
    ap = argparse.ArgumentParser(prog="python -m flexbench")
    robot.add_parser(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args(words[3:])
    assert a.robot_fn is robot.cmd_stop and a.go is True
    return a.host, a.run


def test_upload_journals_and_verifies(tmp_path, fake, capsys):
    root = make_step(tmp_path)
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
    r = rows(root)
    assert rc == 0 and [x["event"] for x in r] == ["upload_sent", "upload_returned"], out
    assert r[0]["robot"]["fake"] is True and r[0]["protocol_sha256"] == fio.sha256_file(protocol(root))
    assert r[1]["verified"] is True and r[1]["known"] is False and r[1]["protocol_id"] in fake.protocols
    assert "[FIXTURE] UPLOADED: protocol " + r[1]["protocol_id"] in out
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
    assert rc == 0 and rows(root)[-1]["protocol_id"] == r[1]["protocol_id"] and rows(root)[-1]["known"] is True
    assert len(fake.protocols) == 1


def test_upload_refuses_changed_bytes(tmp_path, fake, capsys):
    root = make_step(tmp_path)
    with open(protocol(root), "a", encoding="utf-8") as f:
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
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    assert rc == 2 and "REFUSED [lpc_dry_run_real]" in out
    lpc = fake.lpc_run(pid, {"lift_mm": 1.5})
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    assert rc == 2 and "REFUSED [lpc_params_mismatch]" in out and "lift_mm 1.5 (expected 0.0)" in out
    assert len(fake.requests) > n and gets_only(fake, n)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL + ["--expect-lift-mm", 1.5]))
    sent = next(r for r in rows(root) if r["event"] == "start_sent")
    assert rc == 0 and "REAL RUN" in out and creates(fake) == 1 and plays(fake) == ["play"]
    assert sent["expected_parameters"] == {"mount": "left", "dry_run": False, "lift_mm": 1.5}


def test_real_mode_takes_mount_and_lift_from_the_main_log(tmp_path, fake, capsys):
    """Spec 7; round 2 RUN-4 (records-3): the main log is used only while it is the one campaign.json recorded at
    init (sha256 and run id), else bad_campaign before any request."""
    root, pid, _ = ready(capsys, tmp_path, fake, "real", evidence="measured")
    f = "step-00/runs/run-1.json"
    log = {"data": {"id": "run-1", "runTimeParameters": [{"variableName": "mount", "value": "left"},
                                                         {"variableName": "lift_mm", "value": 1.5}]}}
    fio.write_replace(root / f, log)
    edit(root / "campaign.json", lambda c: c["main"].update(
        run_log={"file": f, "sha256": fio.sha256_file(root / f), "run_id": "run-1"}))
    right = fake.lpc_run(pid, {"mount": "right", "lift_mm": 1.5})
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, right, "real"))
    assert rc == 2 and "REFUSED [lpc_params_mismatch]" in out and "mount right (expected left)" in out
    n = len(fake.requests)
    log["data"]["runTimeParameters"][0]["value"] = "right"         # the main log edited after init
    fio.write_replace(root / f, log)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, right, "real"))
    assert rc == 2 and "REFUSED [bad_campaign]: the main run log" in out and len(fake.requests) == n, out
    log["data"]["runTimeParameters"][0]["value"] = "left"
    fio.write_replace(root / f, log)
    edit(root / "campaign.json", lambda c: c["main"]["run_log"].update(run_id="run-2"))
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, right, "real"))
    assert rc == 2 and "REFUSED [bad_campaign]" in out and len(fake.requests) == n
    edit(root / "campaign.json", lambda c: c["main"]["run_log"].update(run_id="run-1"))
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
        rc, out = cli(capsys, "reconcile", root, named)     # nothing open: it looks for runs no row records
        assert rc == 2 and "REFUSED [real_robot_for_demo]" in out
        rc, out = cli(capsys, "upload", make_step(tmp_path / "demo2"), named, "--mode", "practice")
        assert rc == 2 and "REFUSED [real_robot_for_demo]" in out
        assert [(r["method"], r["path"]) for r in named.requests] == [("GET", "/health")] * 2


def test_protocol_checks_send_gets_only(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    proto, n = fake.protocols.pop(pid), len(fake.requests)
    assert "REFUSED [protocol_missing]" in cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[1]
    fake.protocols[pid] = dict(proto, metadata={"protocolName": "flexbench ip1 96-well follow-up fu01-ffffffff"})
    assert "REFUSED [protocol_mismatch]" in cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[1]
    fake.protocols[pid] = proto
    assert "REFUSED [lpc_wrong_protocol]" in cli(capsys, "dispatch", root, fake, *dargs(root, "fake-run-999"))[1]
    assert gets_only(fake, n) and rows(root)[-1]["event"] == "upload_returned"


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
    assert "robot stop --host <robot IP> --run <current run id> --go" in out and f"--run {rid}" not in out  # RS3-5
    n = len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    assert rc == 2 and "REFUSED [dispatch_open]" in out and "its outcome was never recorded" in out
    assert len(fake.requests) == n
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and f"candidate {rid}" in out and "1 candidate. Match it at the robot" in out, out
    assert "status     running (started, current run)" in out and "pipetting  0 of 2 commands done" in out
    assert "deck       3 of 3 labware as planned; 3 labware offsets" in out
    assert "last step  g001 cells: fresh cells into columns 2-4" in out
    assert "parameters mount left, dry_run false, lift_mm 0.0" in out
    assert "robot start printed this run id before the interruption" in out and "WARNING" not in out
    stop = f"python -m flexbench robot stop --host {fake.host} --run {rid} --go"   # the started candidate's own
    assert f"  to stop it: the touchscreen, or {stop}" in out and stop_args(stop) == (fake.host, rid)
    for prefix, code in ((rid[:7], "prefix_short"), ("fake-run", "prefix_ambiguous")):
        rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", prefix)
        assert rc == 2 and f"REFUSED [{code}]" in out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", "fake-run-002")
    assert rc == 0 and f"RECONCILED: the follow-up's Flex run is {rid} (running, practice)" in out
    assert gets_only(fake, n)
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
    rc, out = cli(capsys, "status", root)
    assert rc == 1 and f"robot start returned rc 1, run {rid} created; not reconciled yet" in out
    rc, out = cli(capsys, "reconcile", root, fake)
    stop = f"python -m flexbench robot stop --host {fake.host} --run {rid} --go"
    assert rc == 1 and "status     idle (never started, current run)" in out and "An idle run" in out
    assert stop in out and stop_args(stop) == (fake.host, rid)
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid)
    assert rc == 2 and "REFUSED [run_idle]" in out and stop in out
    fake.touchscreen(rid, "cancel")
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid)[0] == 0
    st = state(root)
    assert st["open"] is None and not st["spent"] and st["runs"][-1]["run_id"] == rid
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play"]


@pytest.mark.parametrize("case", ["rc2", "system_exit", "failed_look", "new_run"])
def test_rc2_auto_close_only_without_new_run(tmp_path, fake, capsys, monkeypatch, case):
    """Spec 8.1.6 and round 2 RUN-8 (C6): robot start rc 2 plus a fresh look with no new run closes the dispatch
    (exit 2), also when robot.main raises SystemExit(2) inside run_robot; a failed look or a new run keeps it open."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    made = []

    def refused_by_the_test(argv, echo=None):
        if case == "new_run":
            made.append(fake.lpc_run(pid))
        return 2, ["REFUSED: refused by the test"], None

    if case == "system_exit":
        monkeypatch.setattr(robot, "main", lambda argv: sys.exit(2))
    else:
        monkeypatch.setattr(fr, "run_robot", refused_by_the_test)
    if case == "failed_look":
        monkeypatch.setattr(fr, "_look", lambda *a: (None, None, "no look at the robot's runs after robot start"))
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    ret, last = next(r for r in rows(root) if r["event"] == "start_returned"), rows(root)[-1]
    assert ret["rc"] == 2 and fake.posts("/runs") == [] and plays(fake) == []
    if case in ("rc2", "system_exit"):
        assert rc == 2 and "CLOSED" in out and last["event"] == "reconciled" and last["run_id"] is None
        assert last["by"] == "robot start refused before any POST (rc 2); no new run seen" and not state(root)["open"]
    else:
        assert rc == 1 and state(root)["open"] and last["event"] == "start_returned"
        assert last["new_runs"] == ([{"id": made[0], "status": "idle"}] if made else None)


@pytest.mark.parametrize("case", ["none", "lpc_started", "rolled_over", "nothing_open"])
def test_confirm_none_rules(tmp_path, fake, capsys, monkeypatch, case):
    root, pid, lpc = ready(capsys, tmp_path, fake)
    if case == "nothing_open":
        n = len(fake.requests)
        rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
        assert rc == 2 and "REFUSED [nothing_open]" in out and len(fake.requests) == n
        return
    open_without_a_run(capsys, root, fake, lpc, monkeypatch)
    if case == "lpc_started":
        fake.touchscreen(lpc, "start")
    if case == "rolled_over":
        other_runs(fake, tmp_path)
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and ("1 candidate." if case == "lpc_started" else "0 candidates.") in out
    assert ("If the robot shows no new run of this tag: --confirm-none" in out) == (case == "none")
    n = len(fake.requests)
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
    assert gets_only(fake, n)
    if case == "none":
        assert rc == 0 and rows(root)[-1]["run_id"] is None and rows(root)[-1]["by"] == "operator --confirm-none"
        assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play"]
    else:
        code = "candidates_exist" if case == "lpc_started" else "history_rolled_over"
        assert rc == 2 and f"REFUSED [{code}]" in out and state(root)["open"]


@pytest.mark.parametrize("history", ["skew", "cleared"])
def test_confirm_none_refused_when_start_made_a_run(tmp_path, fake, capsys, monkeypatch, history):
    """Round 1 RS1, repros skew.py and cleared.py: a REAL dispatch dies right after play; its run ends, then leaves
    the robot's list (25 newer runs with the robot clock 3 h behind, or the run history cleared). The run named in
    start_<dispatch_id>.txt keeps --confirm-none refused, so no second real run of the decision plays."""
    if history == "skew":
        lag(monkeypatch)
    root, pid, lpc = ready(capsys, tmp_path, fake, "real", evidence="measured")
    with monkeypatch.context() as m, pytest.raises(Killed):
        kill_after_play(m)
        cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    capsys.readouterr()
    rid = list(fake.runs)[-1]               # the run robot start made (the robot also lists an older other run)
    assert [r["event"] for r in rows(root)][-1] == "start_sent" and fake.runs[rid]["startedAt"]
    fake.finish(rid)
    other_runs(fake, tmp_path) if history == "skew" else clear_history(fake)
    n, posts = len(fake.requests), creates(fake)
    assert rid not in fake.runs and posts == (27 if history == "skew" else 2) and plays(fake) == ["play"]  # +1: ready
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
    assert rc == 2 and f"REFUSED [run_created]: robot start reported run {rid}, so --confirm-none cannot" in out, out
    assert "If the robot lists that run, confirm it with --confirm-run" in out and "new campaign folder" in out
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and f"0 candidates. Robot start reported run {rid}" in out and "WARNING: none of the runs" in out
    assert f"robot start reported run {rid}; the robot does not list it now" in out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid), "real", extra=REAL))
    assert rc == 2 and "REFUSED [dispatch_open]" in out and state(root)["open"]
    assert gets_only(fake, n) and creates(fake) == posts and plays(fake) == ["play"]


@pytest.mark.parametrize("history", ["skew", "cleared"])
def test_confirm_none_needs_a_run_listed_before_the_dispatch(tmp_path, fake, capsys, monkeypatch, history):
    """RS1 with no run in the records: once the robot lists none of the runs it listed before the dispatch,
    --confirm-none is history_rolled_over whatever the clocks and the run count (round 1 needed 20 runs listed and
    none made before start_sent by the robot's clock), and no real run plays after it."""
    if history == "skew":
        lag(monkeypatch)
    root, pid, lpc = ready(capsys, tmp_path, fake, "real", evidence="measured")
    open_without_a_run(capsys, root, fake, lpc, monkeypatch, "real", REAL)
    other_runs(fake, tmp_path) if history == "skew" else clear_history(fake)
    n, posts = len(fake.requests), creates(fake)
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
    assert rc == 2 and "REFUSED [history_rolled_over]: none of the runs the robot listed before" in out, out
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and "WARNING: none of the runs" in out and "0 candidates. None of the runs" in out
    assert "If the robot shows no new run of this tag" not in out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid), "real", extra=REAL))
    assert rc == 2 and "REFUSED [dispatch_open]" in out and state(root)["open"]
    assert gets_only(fake, n) and creates(fake) == posts and plays(fake) == []


@pytest.mark.parametrize("source", ["created_run_id", "new_runs", "printed", "start_txt", "no_runs_before"])
def test_confirm_none_reads_every_record_of_the_dispatch(tmp_path, fake, capsys, source):
    """RUN-1 with journal rows from journal_append (RUN-9): a run named by start_returned created_run_id, new_runs or
    printed, or by start_<dispatch_id>.txt, gives run_created; a dispatch that recorded no run listed before it
    gives history_rolled_over. Neither hint offers --confirm-none."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    s1, gone = root / "step-01", "fake-run-777-0badc0de"
    tag = fio.read_json(s1 / "resolved.json")["tag"]
    did, said = f"d-20300101T120000Z-{tag}", [f"created run   {gone} with 3 labware offsets"]
    fio.journal_append(s1, "start_sent", dispatch_id=did, mode="practice", tag=tag, protocol_id=pid,
                       runs_before=[] if source == "no_runs_before" else [lpc], evidence="fixture")
    if source == "start_txt":
        (s1 / f"start_{did}.txt").write_text(said[0] + "\n", encoding="utf-8")
    elif source == "no_runs_before":
        clear_history(fake)                 # else the LPC run, not listed before, is a candidate
    else:
        fio.journal_append(s1, "start_returned", dispatch_id=did, rc=1, error=None,
                           created_run_id=gone if source == "created_run_id" else None,
                           new_runs=[{"id": gone, "status": "stopped"}] if source == "new_runs" else [],
                           printed=said if source == "printed" else [])
    assert fio.journal_read(s1)[1] == 0 and state(root)["open"]["dispatch_id"] == did
    n, code = len(fake.requests), "history_rolled_over" if source == "no_runs_before" else "run_created"
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
    assert rc == 2 and f"REFUSED [{code}]" in out and (gone in out) == (code == "run_created"), out
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and "0 candidates." in out and "If the robot shows no new run of this tag" not in out
    said = (f"the robot listed run {gone} right after this dispatch (robot start did not print it)" if source ==
            "new_runs" else f"robot start reported run {gone}")         # OP-9: each id with its own source
    assert (f"{said}; the robot does not list it now" in out) == (code == "run_created"), out
    assert state(root)["open"] and gets_only(fake, n) and creates(fake) == 0


def test_status_says_how_robot_start_returned(tmp_path, fake, capsys):
    """Round 1 RS3: with a start_returned row, status and the dispatch_open refusal say how robot start returned,
    not that its outcome was never recorded; the stop command status prints parses as printed."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid, n = list(fake.runs)[-1], len(fake.requests)
    said = f"robot start returned rc 0, run {rid} created; not reconciled yet"
    rc, out = cli(capsys, "status", root)
    stop = "python -m flexbench robot stop --host <robot IP> --run <current run id> --go"     # RS3-5: no guessed id
    assert rc == 1 and said in out and "never recorded" not in out and stop in out and f"--run {rid}" not in out, out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    assert rc == 2 and "REFUSED [dispatch_open]: dispatch " in out and said in out and "never recorded" not in out
    assert len(fake.requests) == n


@pytest.mark.parametrize("change", ["contents", "names", "plan"])
def test_resolved_must_carry_its_own_tag(tmp_path, fake, capsys, change):
    """records-2: resolved.json edited after prepare (tips mode plan -> fresh with the tag kept once let a real upload
    and dispatch through), names without the tag, or plan.json with another tag: upload and dispatch refuse bad_json
    and send nothing; reconcile, pull and status go on with a WARNING line."""

    def spoil(root):
        s1 = root / "step-01"
        if change == "contents":
            edit(s1 / "resolved.json", lambda r: r["tips"].update(mode="fresh"))
        elif change == "names":
            edit(s1 / "resolved.json", lambda r: r.update(protocol_name="flexbench ip1 96-well follow-up"))
        else:
            edit(s1 / "plan.json", lambda p: p["followup"].update(tag="fu01-ffffffff"))
            checked(root)                   # an engine record for those plan bytes: only the tag is wrong

    root = make_step(tmp_path / "new", evidence="measured", tips="plan")
    spoil(root)
    rc, out = cli(capsys, "upload", root, fake, "--mode", "real")
    assert rc == 2 and "REFUSED [bad_json]" in out and "has no upload yet: run prepare again." in out, out
    assert fake.requests == []
    root, pid, lpc = ready(capsys, tmp_path / "uploaded", fake, evidence="measured", tips="plan")
    spoil(root)
    n = len(fake.requests)
    for cmd, extra in (("upload", ("--mode", "real")), ("dispatch", dargs(root, lpc, "real", extra=REAL))):
        rc, out = cli(capsys, cmd, root, fake, *extra)
        assert rc == 2 and "REFUSED [bad_json]" in out, out
        assert "This step has an upload, so start a new campaign folder: python -m flexbench.followup init" in out
    assert len(fake.requests) == n
    for cmd, want in (("status", 0), ("reconcile", 0), ("pull", 2)):
        rc, out = cli(capsys, cmd, root, None if cmd == "status" else fake)
        assert rc == want and "WARNING: " in out and "REFUSED [bad_json]" not in out, (cmd, out)
    assert gets_only(fake, n)


def test_frozen_at_the_first_upload(tmp_path, fake, capsys):
    """records-8: once the journal holds an upload_sent, upload and dispatch refuse frozen for other protocol bytes,
    even with an engine record made for them, and send nothing; the same bytes may go again."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    p = protocol(root)
    first = p.read_bytes()
    p.write_bytes(first + b"# edited after the first upload\n")
    checked(root)                           # followup check passes for the new bytes
    n = len(fake.requests)
    for cmd, extra in (("upload", ("--mode", "practice")), ("dispatch", dargs(root, lpc))):
        rc, out = cli(capsys, cmd, root, fake, *extra)
        assert rc == 2 and "REFUSED [frozen]" in out and "start a new campaign folder" in out, (cmd, out)
    assert len(fake.requests) == n and len(fake.protocols) == 1
    assert "next       put back the protocol and plan.json bytes of the first upload" in cli(capsys, "status", root)[1]
    p.write_bytes(first)
    checked(root)
    assert cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[0] == 0 and len(fake.protocols) == 1
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play"]


def test_tips_refusal_on_a_frozen_step(tmp_path, fake, capsys):
    """RUN-6: once an upload froze the step, tips_unverified_real says to start a new campaign folder with prepare
    --tips fresh or --tips operator, not to run prepare again."""
    root = make_step(tmp_path, evidence="measured", tips="plan")
    rc, out = cli(capsys, "upload", root, fake, "--mode", "real")
    assert rc == 2 and "REFUSED [tips_unverified_real]" in out and "--tips fresh, or --tips operator" in out
    assert "new campaign folder" not in out
    assert cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[0] == 0
    lpc, n = fake.lpc_run(state(root)["upload"]["protocol_id"]), len(fake.requests)
    for cmd, extra in (("upload", ("--mode", "real")), ("dispatch", dargs(root, lpc, "real", extra=REAL))):
        rc, out = cli(capsys, cmd, root, fake, *extra)
        assert rc == 2 and "REFUSED [tips_unverified_real]" in out and "Run prepare again" not in out, out
        assert "start a new campaign folder: python -m flexbench.followup init --dir <new folder>" in out
        assert "with prepare --tips fresh, or --tips operator" in out
    assert len(fake.requests) == n


def test_no_clean_anchor_is_practice_only(tmp_path, fake, capsys):
    """PHYS-4: with no clean main anchor left (resolved bridge main_anchor_wells empty) QC cannot bridge the
    follow-up, so real mode is refused no_clean_anchor before any request; practice goes."""
    root = make_step(tmp_path, evidence="measured", anchors=())
    rc, out = cli(capsys, "upload", root, fake, "--mode", "real")
    assert rc == 2 and "REFUSED [no_clean_anchor]: no clean main anchor at 10 uM is left" in out, out
    assert fake.requests == []
    assert cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[0] == 0
    lpc, n = fake.lpc_run(state(root)["upload"]["protocol_id"]), len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    assert rc == 2 and "REFUSED [no_clean_anchor]" in out and len(fake.requests) == n
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play"]


def test_journal_on_disk_before_each_robot_call(tmp_path, fake, capsys, monkeypatch):
    """C5: when robot upload runs, the journal on disk ends with upload_sent; when robot start runs, with start_sent."""
    root, seen, real = make_step(tmp_path), [], fr.run_robot

    def spy(argv, echo=None, **kw):
        seen.append((argv[0], [r["event"] for r in rows(root)]))
        return real(argv, echo, **kw)

    monkeypatch.setattr(fr, "run_robot", spy)
    assert cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[0] == 0
    lpc = fake.lpc_run(state(root)["upload"]["protocol_id"])
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    assert seen == [("upload", ["upload_sent"]), ("start", ["upload_sent", "upload_returned", "start_sent"])]


@pytest.mark.parametrize("evidence", ["fixture", "measured"])
def test_journal_rows_carry_the_evidence(tmp_path, fake, capsys, evidence):
    """C7a: upload_sent and start_sent carry the step's evidence."""
    root, pid, lpc = ready(capsys, tmp_path, fake, evidence=evidence)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    assert [(r["event"], r["evidence"]) for r in rows(root) if "evidence" in r] == [("upload_sent", evidence),
                                                                                    ("start_sent", evidence)]


def test_dispatch_needs_a_verified_upload(tmp_path, capsys):
    """C8: dispatch before any upload is refused not_uploaded with no request. A robot copy whose protocolName lacks
    the tag: upload exits 1 with verified false, then dispatch is refused not_uploaded."""
    root = make_step(tmp_path / "none")
    with FakeFlex(ANALYSIS).serve() as fake:
        rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, "fake-run-001"))
        assert rc == 2 and "REFUSED [not_uploaded]" in out and fake.requests == []

    class Renamed(FakeFlex):                # keeps the bytes under a name without the tag
        def _upload(self, body, headers):
            status, payload = super()._upload(body, headers)
            payload["data"]["metadata"] = {"protocolName": "flexbench ip1 96-well follow-up"}
            return status, payload

    root = make_step(tmp_path / "renamed")
    with Renamed(ANALYSIS).serve() as fake:
        rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
        last = rows(root)[-1]
        assert rc == 1 and last["event"] == "upload_returned" and last["verified"] is False, out
        assert "upload NOT verified" in out
        lpc, n = fake.lpc_run(last["protocol_id"]), len(fake.requests)
        rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
        assert rc == 2 and "REFUSED [not_uploaded]" in out and len(fake.requests) == n


def test_lock_and_damaged_journal(tmp_path, fake, capsys, monkeypatch):
    """C4: while another process holds the step lock, upload, dispatch and reconcile refuse locked and send nothing;
    a torn journal line makes the robot commands refuse journal_damaged, with nothing sent."""
    up = make_step(tmp_path / "up")
    go, _, lpc = ready(capsys, tmp_path / "go", fake)
    rec, _, lpc2 = ready(capsys, tmp_path / "rec", fake)
    open_without_a_run(capsys, rec, fake, lpc2, monkeypatch)
    n = len(fake.requests)
    with held(*(r / "step-01" for r in (up, go, rec))) as holder:
        for cmd, root, extra in (("upload", up, ("--mode", "practice")), ("dispatch", go, dargs(go, lpc)),
                                 ("reconcile", rec, ())):
            rc, out = cli(capsys, cmd, root, fake, *extra)
            assert rc == 2 and "REFUSED [locked]" in out and f"pid {holder}" in out, (cmd, out)
    assert len(fake.requests) == n
    with open(up / "step-01" / fio.JOURNAL, "ab") as f:
        f.write(b'{"schema": "flexbench.followup_journal/1", "seq": 1, "at": "2030-01-01T12:00:00+00:00", "ev')
    for cmd, extra in (("upload", ("--mode", "practice")), ("reconcile", ()), ("pull", ())):
        rc, out = cli(capsys, cmd, up, fake, *extra)
        assert rc == 2 and "REFUSED [journal_damaged]" in out
    assert len(fake.requests) == n
    did = state(rec)["open"]["dispatch_id"]         # IO-3: a row typed by hand, or a row deleted, is damage too
    with open(rec / "step-01" / fio.JOURNAL, "a", encoding="utf-8") as f:   # typed to close the open dispatch
        f.write(json.dumps({"event": "reconciled", "dispatch_id": did, "run_id": None}) + "\n")
    j = go / "step-01" / fio.JOURNAL
    j.write_bytes(b"".join(j.read_bytes().splitlines(keepends=True)[1:]))     # its upload_sent row deleted
    for cmd, root, extra in (("dispatch", rec, dargs(rec, lpc2)), ("reconcile", rec, ("--confirm-none",)),
                             ("dispatch", go, dargs(go, lpc))):
        rc, out = cli(capsys, cmd, root, fake, *extra)
        assert rc == 2 and "REFUSED [journal_damaged]" in out, (cmd, out)
    assert len(fake.requests) == n


def test_practice_does_not_spend_real_does(tmp_path, fake, capsys):
    root, pid, lpc = ready(capsys, tmp_path, fake, evidence="measured")
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = list(fake.runs)[-1]
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid)[0] == 0 and not state(root)["spent"]
    fake.finish(rid)
    real = dargs(root, fake.lpc_run(pid), "real", extra=REAL)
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


# ------------------------------------------------------------------ round 3
def started(root) -> str:
    """The run robot start reported for the newest dispatch."""
    return next(r for r in reversed(rows(root)) if r["event"] == "start_returned")["created_run_id"]


def test_upload_hides_robot_start(tmp_path, fake, capsys):
    """Round 3 RS3-1, OP-6: upload keeps robot.py's own robot start line off the screen and out of the journal (pasted,
    it plays a run no dispatch journals or guards); its next lines say where the LPC run id comes from and give the
    dispatch command with the operator code. plan.json's sha256 is journaled with the upload (REC-1)."""
    root = make_step(tmp_path)
    rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
    sent, back = rows(root)
    assert rc == 0 and "protocol id " in out and "flexbench robot start" not in out and "Next: " not in out, out
    assert not any("robot start" in s or "Next: " in s for s in back["printed"]) and back["printed"]
    d, sha12 = shlex.quote(str(root)), fio.sha256_file(protocol(root))[:12]
    assert (f"[FIXTURE] Its run id: python -m flexbench robot runs --host {fake.host} (the idle current run of this "
            "protocol, with its offsets).\n") in out
    assert (f"[FIXTURE] Then (this moves the robot): python -m flexbench.followup_run dispatch --dir {d} --host "
            f"{fake.host} --mode practice --offsets-from-run <LPC run id> --go --operator-ok {sha12} --note") in out
    assert sent["plan_sha256"] == fio.sha256_file(root / "step-01" / "plan.json") and back["runs_listed"] == []


def test_run_again_is_recorded_by_adopt_run(tmp_path, fake, capsys):
    """Round 3 RS3-2: a run of the protocol started outside dispatch (Run again at the touchscreen) blocks the next
    dispatch, and the refusal, plain reconcile and the run's adoption say how to record it; then dispatch goes on."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = started(root)
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0
    fake.finish(rid)
    again = fake.lpc_run(pid)               # Run again: a new run of the protocol, Start pressed at the touchscreen
    fake.touchscreen(again, "start")
    fake.finish(again)
    lpc, n = fake.lpc_run(pid), len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    hint = (f"python -m flexbench.followup_run reconcile --dir {shlex.quote(str(root))} --host <robot IP> --adopt-run "
            "<first 8+ characters of the run id> --as <real if cells and kit reagents were on the deck, practice if "
            "water stood in> --note \"<what ran, in your own words>\"")             # round 4 RS4-5: what --as means
    assert rc == 2 and f"REFUSED [protocol_already_ran]: run {again} of this protocol has started" in out, out
    assert f"Record it first: {hint}. Only GET requests" in out and gets_only(fake, n)
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and f"nothing open, but run {again} of this protocol started on the robot outside followup_run " \
                       "dispatch and is not recorded" in out and hint.replace("<robot IP>", fake.host) in out, out
    for extra, code in ((("--as", "practice"), "note_missing"), (("--note", "Run again at the touchscreen"), "no_mode"),
                        (("--as", "practice", "--note", "Run again pressed"), "prefix_short")):
        prefix = again[:7] if code == "prefix_short" else again[:12]
        rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", prefix, *extra)
        assert rc == 2 and f"REFUSED [{code}]" in out, out
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", rid[:12], "--as", "practice", "--note",
                  "it ran twice")
    assert rc == 2 and f"REFUSED [adopt_refused]: --adopt-run '{rid[:12]}' is run {rid}, which this journal" in out
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", again[:12], "--as", "practice", "--note",
                  "Run again at the touchscreen")
    row = rows(root)[-1]
    assert rc == 0 and f"ADOPTED: run {again} (succeeded, started " in out and "dispatch check" in out, out
    assert (row["event"], row["run_id"], row["adopted"], row["mode"], row["dispatch_id"]) == (
        "reconciled", again, True, "practice", f"adopt-{again}") and not state(root)["spent"]
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 0 and "nothing open: every dispatch of this step is reconciled, and the robot lists no other" in out
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0 and plays(fake) == ["play", "play"]


def test_adopted_real_run_spends_the_decision(tmp_path, fake, capsys):
    """Round 3 RS3-2: Start pressed in the App on the LPC run of a real upload plays the decision with no dispatch;
    adopted --as real, it spends the decision, so a real dispatch is refused."""
    root, pid, lpc = ready(capsys, tmp_path, fake, mode="real", evidence="measured")
    fake.touchscreen(lpc, "start")
    fake.finish(lpc)
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", lpc[:12], "--as", "real", "--note",
                  "Start pressed in the App")
    assert rc == 0 and "this started real run spends the decision" in out, out
    st = state(root)
    assert st["spent"] and st["spent_by"]["run_id"] == lpc and st["run"]["run_id"] == lpc
    rc, out = cli(capsys, "status", root)
    assert f"decision   SPENT by the started real run {lpc}" in out and f"adopted    run {lpc} (real, succeeded)" in out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid), "real", extra=REAL))
    assert rc == 2 and "REFUSED [decision_spent]" in out


def test_real_dispatch_refuses_a_rolled_over_run_list(tmp_path, fake, capsys):
    """Round 3 RS3-2: a real dispatch whose look at the run list shares no run with the step's last journaled look is
    refused (a run of this protocol started since may have dropped off the list), until --nothing-ran says the operator
    checked at the robot; the flag is journaled."""
    root = make_step(tmp_path, evidence="measured")
    other_runs(fake, tmp_path, 3)
    assert cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)[0] == 0
    pid = state(root)["upload"]["protocol_id"]
    again = fake.lpc_run(pid)
    fake.touchscreen(again, "start")
    fake.finish(again)
    other_runs(fake, tmp_path, 25)          # the robot keeps 20: that run and the 3 from the upload drop off
    lpc, n = fake.lpc_run(pid), len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    assert rc == 2 and "REFUSED [history_rolled_over]: none of the 3 runs the robot listed at this step's look at " \
                       in out and " is listed now, so a run of this protocol may have started" in out, out
    assert "--adopt-run" in out and "if you know from the bench or your records" in out.lower() and \
           "add --nothing-ran to this dispatch" in out
    assert gets_only(fake, n) and plays(fake) == []
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=[*REAL, "--nothing-ran"]))
    assert rc == 0 and plays(fake) == ["play"], out
    assert next(r for r in rows(root) if r["event"] == "start_sent")["nothing_ran"] is True
    assert len(next(r for r in rows(root) if r["event"] == "upload_returned")["runs_listed"]) == 3


def test_confirm_refuses_a_never_started_run_when_another_played(tmp_path, fake, capsys, monkeypatch):
    """Round 3 RS3-3: robot start made run P and never played it; a new run X of the protocol played. Confirming P
    would record that nothing ran while the decision ran in X: refused, and X confirms."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    made = {}

    def idle_start(argv, echo=None):
        made["p"] = fake.lpc_run(pid)
        return 1, [f"created run   {made['p']}", "START FAILED: refused by the test"], None

    monkeypatch.setattr(fr, "run_robot", idle_start)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 1
    p, x = made["p"], fake.lpc_run(pid)        # a new run in the App: P ends stopped, never started; X is played
    fake.touchscreen(x, "start")
    n = len(fake.requests)
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", p[:12])
    assert rc == 2 and f"REFUSED [other_run_started]: run {p} never started, but run {x} of this protocol started " \
                       "after this dispatch" in out and gets_only(fake, n), out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", x[:12])
    assert rc == 0 and f"RECONCILED: the follow-up's Flex run is {x} (running, practice)" in out


def test_confirm_refuses_another_started_run_when_the_printed_one_played(tmp_path, fake, capsys):
    """Round 3 RS3-3: robot start printed run P, which played and ended; Run again then played X. X is not this
    dispatch's run: refused; P confirms, and X is then recorded with --adopt-run."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    p = started(root)
    fake.finish(p)
    x = fake.lpc_run(pid)
    fake.touchscreen(x, "start")
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", x[:12])
    assert rc == 2 and f"REFUSED [not_this_dispatch]: robot start printed run {p}, which started; run {x} is not " \
                       "the run this dispatch made" in out, out
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", p[:12])[0] == 0 and state(root)["run"]["run_id"] == p
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", x[:12], "--as", "practice", "--note",
                  "Run again at the touchscreen")
    assert rc == 0 and f"ADOPTED: run {x} (running" in out, out


@pytest.mark.parametrize("case", ["another_played", "not_started"])
def test_idle_run_advice(tmp_path, fake, capsys, monkeypatch, case):
    """Round 3 RS3-4: an idle candidate is to be Started only when no other run of the protocol played and robot
    start did not keep it idle for missing offsets; else reconcile, and --confirm-run's run_idle, say Cancel and why."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    made = {}

    def start(argv, echo=None):
        if case == "another_played":         # another run of the protocol played and ended first
            made["x"] = fake.lpc_run(pid)
            fake.touchscreen(made["x"], "start")
            fake.finish(made["x"])
        made["p"] = p = fake.lpc_run(pid)
        said = (f"PRACTICE NOT STARTED: the robot kept 1 of 3 offsets. Run {p} stays idle; not playing it."
                if case == "not_started" else "START FAILED: refused by the test")
        return 1, [f"created run   {p}", said], None

    monkeypatch.setattr(fr, "run_robot", start)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 1
    p = made["p"]
    why = (f"run {made['x']} of this protocol already played, so Start would play the decision again"
           if case == "another_played" else "robot start left it idle because the robot kept fewer labware offsets "
                                            "than the LPC run had, so Start would run without them")
    advice = f"Cancel it at the touchscreen (python -m flexbench robot stop --host {fake.host} --run {p} --go also " \
             f"cancels it): {why}"
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and f"An idle run (made, never started), {p}: {advice}; then reconcile again." in out, out
    assert "Start or Cancel" not in out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", p[:12])      # another played: confirm that one
    assert rc == 2 and (f"REFUSED [other_run_started]: run {p} never started, but run {made['x']} " if made.get("x")
                        else f"REFUSED [run_idle]: run {p} is idle (made, never started): {advice}; then") in out, out


def test_confirm_warns_when_the_run_lacks_an_offset(tmp_path, fake, capsys, monkeypatch):
    """Round 3 RS3-4: dispatch journals the LPC run's offsets; a confirmed run that lacks some (robot start kept
    fewer) gets a WARNING and offsets_missing in its reconciled row, which the report's offsets check fails."""
    root, pid, lpc = ready(capsys, tmp_path, fake)

    def short(argv, echo=None):             # the run robot start made kept 1 of the LPC run's 3 offsets, and played
        with fake.lock:
            one = [{k: o[k] for k in ("definitionUri", "location", "vector")} for o in fake.runs[lpc]["labwareOffsets"]]
            rid = fake._create(pid, one[:1], {})[1]["data"]["id"]
        fake.touchscreen(rid, "start")
        return 0, [f"created run   {rid}", f"PRACTICE PLAYING: run {rid}"], None

    monkeypatch.setattr(fr, "run_robot", short)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = started(root)
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])
    assert rc == 0 and (f"WARNING: run {rid} has no labware offset for opentrons/corning_96_wellplate_360ul_flat/1 in "
                        "B2, opentrons/opentrons_flex_96_filtertiprack_200ul/1 in A1 (LPC run ") in out, out
    sent = next(r for r in rows(root) if r["event"] == "start_sent")
    assert sent["lpc_offsets"] == [{"definitionUri": f"opentrons/{n}/1", "slot": s} for s, n in DECK]
    seen = rows(root)[-1]["seen"]
    assert seen["offsets"] == 1 and seen["offsets_missing"] == [["opentrons/corning_96_wellplate_360ul_flat/1", "B2"],
                                                                ["opentrons/opentrons_flex_96_filtertiprack_200ul/1",
                                                                 "A1"]]


def test_plan_json_is_frozen_at_the_first_upload(tmp_path, fake, capsys):
    """Round 3 REC-1: plan.json is frozen at the first upload as the protocol is: edited and checked again, upload and
    dispatch refuse it and send nothing."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    edit(root / "step-01" / "plan.json", lambda p: p.update(note="edited after the upload"))
    checked(root)
    n = len(fake.requests)
    for cmd, extra in (("upload", ("--mode", "practice")), ("dispatch", dargs(root, lpc))):
        rc, out = cli(capsys, cmd, root, fake, *extra)
        assert rc == 2 and "REFUSED [frozen]: plan.json changed after this step's first upload (sha256 " in out, out
        assert "Put them back, or start a new campaign folder: python -m flexbench.followup init" in out
    assert len(fake.requests) == n and [r["event"] for r in rows(root)] == ["upload_sent", "upload_returned"]


def test_open_dispatch_reconciles_without_plan_json(tmp_path, fake, capsys):
    """Round 3 REC-3 (RUN-3's non-strict branch): with a dispatch open, plan.json deleted, then torn: status and
    reconcile go on with a WARNING line (exit 1) and --confirm-run closes the dispatch, while upload and dispatch refuse
    (missing, then bad_json) and send nothing."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    plan = root / "step-01" / "plan.json"
    keep = plan.read_bytes()
    for damage, code in ((plan.unlink, "missing"), (lambda: plan.write_bytes(keep[:-9]), "bad_json")):
        assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
        rid = started(root)
        damage()
        rc, out = cli(capsys, "status", root)
        assert rc == 1 and "[FIXTURE] WARNING: " in out and "OPEN since" in out, out
        rc, out = cli(capsys, "reconcile", root, fake)
        assert rc == 1 and "[FIXTURE] WARNING: " in out and f"candidate {rid}" in out, out
        n = len(fake.requests)
        for cmd, extra in (("upload", ("--mode", "practice")), ("dispatch", dargs(root, lpc))):
            rc, out = cli(capsys, cmd, root, fake, *extra)
            assert rc == 2 and f"REFUSED [{code}]" in out, out
        assert len(fake.requests) == n
        assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0 and not state(root)["open"]
        fake.finish(rid)
        plan.write_bytes(keep)
        lpc = fake.lpc_run(pid)


def test_pull_and_confirm_from_a_saved_log(tmp_path, fake, capsys):
    """Round 3 OP-3: once the robot no longer lists the run, --confirm-run and pull say to use its saved log, and
    --from-file takes only a complete log of that run (GET only, then nothing sent)."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = started(root)
    fake.finish(rid)
    saved = robot.pull_run(robot.Client(fake.host), rid, tmp_path / "saved")[0]     # as robot watch --out saves it
    clear_history(fake)
    n = len(fake.requests)
    for path, code in ((tmp_path / "nothing.json", "missing"), (tmp_path / "saved", "missing")):  # RS4-9: a folder
        rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12], "--from-file", path)
        assert rc == 2 and f"REFUSED [{code}]" in out and "Nothing was sent" in out and len(fake.requests) == n, out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12], "--from-file", saved)
    assert rc == 0 and f"RECONCILED: the follow-up's Flex run is {rid} (succeeded, practice)" in out, out
    assert f"pull --dir {shlex.quote(str(root))} --from-file {shlex.quote(str(saved))}" in out and gets_only(fake, n)
    rc, out = cli(capsys, "pull", root, fake)
    assert rc == 2 and "REFUSED [run_not_listed]" in out and "--from-file <that file>" in out, out
    other, n = tmp_path / "other.json", len(fake.requests)
    edit_doc = fio.read_json(saved)
    edit_doc["data"]["id"] = "run-other"
    fio.write_replace(other, edit_doc)
    for path, rc_want, said in ((other, 2, "REFUSED [log_mismatch]"),
                                (saved, 0, f"PULLED run {rid} (succeeded, log complete) from {saved}")):
        rc = fr.main(["pull", "--dir", str(root), "--from-file", str(path)])
        out = capsys.readouterr().out
        assert rc == rc_want and said in out, out
    last = rows(root)[-1]
    assert (last["event"], last["source"], last["complete"]) == ("pulled", str(saved), True) and len(fake.requests) == n
    assert (root / "step-01" / last["file"]).read_bytes() == saved.read_bytes()


def sheet_campaign(tmp) -> tuple[pathlib.Path, str]:
    """A FIXTURE campaign made by followup init, decide, prepare and check (engine record as check writes it): (its
    folder, step-01/deck.txt)."""
    from flexbench import followup as fu
    from flexbench.design import Compound, Config, build
    plan, root = tmp / "main_plan.json", tmp / "campaign"
    fio.write_once(plan, json.dumps(build(Config(assay="ip1", fmt="96", pipette="p1000", compounds=[
        Compound("carbachol", "reference", 10.0, 10.0)])), indent=1) + "\n")
    fu.init(root, plan, fu.make_fixture(plan, tmp / "main", 7, fault_well="A10")["intake"], "demo")
    fu.decide(root)
    fu.prepare(root)
    checked(root)
    return root, (root / "step-01" / "deck.txt").read_text()


def test_sheet_normal_path_on_the_fake(tmp_path, fake, capsys):
    """Round 3 OP-5: the sheet's normal path, its commands taken from deck.txt in order with the placeholders filled in,
    runs on the fake robot: upload, robot runs (lists the LPC run), dispatch, reconcile (lists the run: exit 1),
    --confirm-run, and once the run has ended, pull, then the FIXTURE reads (round 4 OP4-5: as pull's next line)."""
    from flexbench import __main__ as flexcli
    from flexbench import followup as fu
    root, text = sheet_campaign(tmp_path)
    steps = text[text.index("Run steps"):text.index("If anything is interrupted")] + text[text.index("After the run"):]
    cmds = re.findall(r"python -m .+?(?= \(| lists | shows |$)", steps, re.M)
    capsys.readouterr()
    lpc = rid = None
    done = []
    for cmd in cmds:
        if " flexbench.reader_packet " in cmd or " flexbench.followup_report " in cmd:
            continue
        if " pull " in cmd:
            fake.finish(rid)
        cmd = cmd.replace("<robot IP>", fake.host).replace("<what you checked, in your own words>", "deck matches it")
        cmd = cmd.replace("<LPC run id>", str(lpc)).replace("<first 8+ characters of the run id>", str(rid)[:12])
        argv = shlex.split(cmd.replace("<n>", "7"))
        assert "<" not in cmd.replace("<n>", "7"), cmd
        rc = {"flexbench.followup_run": fr.main, "flexbench": flexcli.main, "flexbench.followup": fu.main}[argv[2]](
            argv[3:])
        out = capsys.readouterr().out
        done.append((argv[4] if argv[3] == "robot" else argv[3], rc))
        if argv[3] == "upload":                     # the App: Labware Position Check on a run of the protocol
            lpc = fake.lpc_run(state(root)["upload"]["protocol_id"])
        elif argv[3] == "robot":
            assert lpc in out and "<- current" in out, out
        elif argv[3] == "dispatch":
            rid = started(root)
    assert done == [("upload", 0), ("runs", 0), ("dispatch", 0), ("reconcile", 1), ("reconcile", 0), ("pull", 0),
                    ("fixture", 0)]
    assert state(root)["pulled"][-1]["run_id"] == rid and plays(fake) == ["play"]
    assert (root / "step-01" / "FIXTURE_intake.json").is_file()


def test_sheet_robot_commands_on_the_fake(tmp_path, fake, capsys):
    """Round 3 OP-6: the robot commands of the sheet's interrupted steps run on the fake robot while a dispatched run is
    on it (robot status reads GET /instruments): robot stop, robot status, then robot watch saves the stopped run
    (exit 1: the run did not succeed)."""
    from flexbench import __main__ as flexcli
    root, text = sheet_campaign(tmp_path)
    assert fr.main(["upload", "--dir", str(root), "--host", fake.host, "--mode", "practice", "--wait", "5"]) == 0
    assert fr.main(["dispatch", "--dir", str(root), "--host", fake.host,
                    *dargs(root, fake.lpc_run(state(root)["upload"]["protocol_id"]))]) == 0
    rid = started(root)
    capsys.readouterr()
    steps = text[text.index("If anything is interrupted"):text.index("After the run")]
    cmds = re.findall(r"python -m flexbench robot .+?(?= \(| shows |$)", steps, re.M)
    assert [c.split()[4] for c in cmds] == ["stop", "status", "watch"], cmds
    for cmd in cmds:
        argv = shlex.split(cmd.replace("<robot IP>", fake.host).replace("<run id>", rid))
        rc, out = flexcli.main(argv[3:]), capsys.readouterr().out
        assert rc == (argv[4] == "watch") and "error" not in out, (cmd, out)
        if argv[4] == "status":
            assert "left mount    pipette " in out and f"current run   {rid}: stopped" in out, out
    assert plays(fake) == ["play", "stop"] and (root / "step-01" / "runs" / f"{rid}.json").exists()


def test_stale_lock_notice(tmp_path, fake, capsys):
    """Round 3 OP-10: a run.lock left by a killed followup command is taken over with a notice that says what it was
    and that the robot run is not affected."""
    root = make_step(tmp_path)
    (root / "step-01" / "run.lock").write_text("999999\n")
    assert fr.main(["upload", "--dir", str(root), "--host", fake.host, "--mode", "practice", "--wait", "5"]) == 0
    assert ("run.lock: took over the lock of a followup command that is no longer running (pid 999999; killed?); "
            "the robot run is not affected\n") in capsys.readouterr().err


def test_robot_is_bound_by_serial(tmp_path, fake, capsys, monkeypatch):
    """Round 3 RS3-6: the step's robot is bound by its serial: the same serial under a new name is a WARNING and goes
    on; another serial is robot_changed, and with no serial to compare the refusal says to rename it back."""
    root = make_step(tmp_path)
    assert cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[0] == 0
    real, then = fr.identity, f"this step's first upload went to {fio.FAKE_MARK!r} (serial {fake.serial})"
    for change, rc_want, said in (
            ({"name": "flex-renamed"}, 0, f"WARNING: {then}; the robot with that serial is now named 'flex-renamed'. "
                                          "Going on."),
            ({"name": "flex-renamed", "robot_serial": None}, 2,
             "is another robot (no serial to compare: if it is the same robot renamed, rename it back): use the first "
             f"robot (serial {fake.serial}) at its address, or start a new campaign folder: python -m flexbench."
             "followup init"),                                                   # round 4 OP4-4: a way forward
            ({"robot_serial": "FAKE-0002"}, 2, f"REFUSED [robot_changed]: {then}; ")):
        monkeypatch.setattr(fr, "identity", lambda c, ch=change: {**real(c), **ch})
        rc, out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)
        assert rc == rc_want and said in out, out


def test_next_step_after_each_pull(tmp_path, fake, capsys):
    """Round 3 OP-2, OP-8: pull says what comes next: after a practice run of a step that may still run real, renew
    the deck and run real; after the real run, the reader_packet line with its run id (status says the same)."""
    root, pid, lpc = ready(capsys, tmp_path, fake, evidence="measured")
    d = shlex.quote(str(root))

    def run_once(mode, lpc, extra=()) -> tuple[str, str]:
        assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc, mode, extra=extra))[0] == 0
        rid = started(root)
        assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0
        fake.finish(rid)
        rc, out = cli(capsys, "pull", root, fake)
        assert rc == 0, out
        return rid, out

    rid, out = run_once("practice", lpc)
    assert ("next       the practice run is done: renew the deck for the real run (deck.txt: Practice run, then the "
            f"real run), then python -m flexbench.followup_run upload --dir {d} --host <robot IP> --mode real") in out
    assert cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)[0] == 0
    rid, out = run_once("real", fake.lpc_run(pid), REAL)
    reads = (f"next       read both NEW plates, then python -m flexbench.reader_packet --plan {d}/step-01/plan.json "
             f"--assay-plate-id <NEW id> --standards-plate-id <NEW id> --run-id {rid} --input <export.csv> --out "
             f"{d}/step-01/intake.json\n")
    assert reads in out and reads in cli(capsys, "status", root)[1]


# ------------------------------------------------------------------ round 4
def outside_real_run(capsys, tmp, fake, before=3) -> tuple[pathlib.Path, str, str]:
    """A real upload (the robot lists `before` other runs), then Start in the App on its LPC run, which plays and
    ends: a run of the protocol started outside dispatch. (root, protocol id, that run)."""
    root = make_step(tmp, evidence="measured")
    other_runs(fake, tmp, before)
    assert cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)[0] == 0
    pid = state(root)["upload"]["protocol_id"]
    x = fake.lpc_run(pid)
    fake.touchscreen(x, "start")
    fake.finish(x)
    return root, pid, x


@pytest.mark.parametrize("case", ["N", "C", "D", "V"])
def test_real_dispatch_checks_every_look_since_the_first_upload(tmp_path, fake, capsys, case):
    """Round 4 RS4-1, OP4-3: a run started outside dispatch drops off the robot's 20-run list. N: the sheet's upload
    again journals a fresh list; C: the upload saw an empty list; D: a practice dispatch's looks come between. Each
    breaks the chain of looks since the first upload: history_rolled_over. V: a later look journaled the run started
    and it dropped off while the lists still chain: protocol_already_ran, and adopted by its journaled id --as real it
    spends the decision."""
    root, pid, x = outside_real_run(capsys, tmp_path, fake, 0 if case == "C" else 3)
    other_runs(fake, tmp_path, 16 if case == "V" else 25)
    if case in ("N", "V"):                  # sheet step 1 again: the same bytes
        assert cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)[0] == 0
    if case == "D":
        assert cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid)))[0] == 0
        rid = started(root)
        assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0
        fake.finish(rid)
        assert cli(capsys, "pull", root, fake)[0] == 0
    if case == "V":
        other_runs(fake, tmp_path, 4)
    lpc, n, played = fake.lpc_run(pid), len(fake.requests), plays(fake)
    assert x not in fake.runs
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    code = "protocol_already_ran" if case == "V" else "history_rolled_over"
    assert rc == 2 and f"REFUSED [{code}]" in out and gets_only(fake, n) and plays(fake) == played, out
    assert "--adopt-run" in out and ("--nothing-ran" in out) == (case != "V")
    if case == "C":
        assert "REFUSED [history_rolled_over]: the robot listed no run at this step's look at " in out
    if case != "V":
        return
    assert f"run {x} of this protocol has started on the robot and is not reconciled" in out
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", x[:12], "--as", "real", "--note",
                  "Start pressed in the App")
    assert rc == 0 and f"ADOPTED: run {x} " in out and "The robot no longer lists it" in out, out
    assert state(root)["spent"] and rows(root)[-1]["unlisted"] is True
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))
    assert rc == 2 and "REFUSED [decision_spent]" in out


def test_reconcile_warns_where_a_real_dispatch_would_refuse(tmp_path, fake, capsys):
    """Round 4 RS4-7, OP4-3: plain reconcile with nothing open gives no all-clear when a real dispatch would refuse
    history_rolled_over; --nothing-ran is worded as something checkable and shows in status once used."""
    root, pid, x = outside_real_run(capsys, tmp_path, fake)
    other_runs(fake, tmp_path, 25)
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and "nothing open, but none of the 3 runs the robot listed at this step's look at " in out, out
    assert "only if you know from the bench or your records that no run of this protocol started since " in out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid), "real", extra=[*REAL,
                                                                                                  "--nothing-ran"]))
    assert rc == 0 and plays(fake) == ["play"], out
    assert "--nothing-ran: the operator stated that no run of this protocol had started unseen" in cli(
        capsys, "status", root)[1]


def test_idle_run_robot_start_did_not_make_is_cancelled(tmp_path, fake, capsys, monkeypatch):
    """Round 4 RS4-2: robot start made no run, and the operator set one up in the App with Skip pauses on. Reconcile
    offers Start only for a run robot start made with the parameters dispatch checked, so this one is to be
    Cancelled; started anyway and confirmed, it gets WARNINGs and made_by_robot_start false."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    open_without_a_run(capsys, root, fake, lpc, monkeypatch)
    x = fake.lpc_run(pid, {"dry_run": True})
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and (f"An idle run (made, never started), {x}: Cancel it at the touchscreen "
                        f"({fr._stop(fake.host, x)} also cancels it): robot start did not make it, so Start would play "
                        "a run no dispatch checked; then reconcile again.") in out and "Start or Cancel" not in out, out
    assert "1 candidate. See the idle run below first, then reconcile again" in out      # round 4 OP4-7
    fake.touchscreen(x, "start")
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", x[:12])
    assert rc == 0 and f"WARNING: robot start did not report run {x}" in out, out
    assert f"WARNING: run {x} has dry_run true (dispatch checked false)" in out
    seen = rows(root)[-1]["seen"]
    assert seen["made_by_robot_start"] is False and seen["parameters_differ"]


def test_confirm_run_names_robot_starts_run_once_unlisted(tmp_path, fake, capsys):
    """Round 4 RS4-3, RS4-4: robot start reported run P PLAYING; P ended and dropped off the list. A Run again X that
    is still listed is not this dispatch's run; --confirm-none cannot close it (the decision ran there); P confirms
    from robot start's report."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    p = started(root)
    fake.finish(p)
    x = fake.lpc_run(pid)
    fake.touchscreen(x, "start")
    fake.finish(x)
    other_runs(fake, tmp_path, 19)          # P drops off the list; X stays
    assert p not in fake.runs and x in fake.runs
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", x[:12])
    assert rc == 2 and (f"REFUSED [not_this_dispatch]: robot start printed run {p}, which started; run {x} is not the "
                        f"run this dispatch made: confirm {p} (the robot no longer lists it: --confirm-run with its id "
                        "closes this dispatch from robot start's report)") in out, out
    other_runs(fake, tmp_path, 1)           # X drops off too: no candidate is left
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-none")
    assert rc == 2 and f"robot start reported run {p} PLAYING, so the decision ran there and --confirm-none" in out, out
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", p[:12])
    assert rc == 0 and (f"RECONCILED: the follow-up's Flex run is {p} (robot start reported it PLAYING; the robot no "
                        "longer lists it, practice)") in out, out
    assert rows(root)[-1]["run_id"] == p and rows(root)[-1]["seen"]["from_journal"] is True


def test_spent_and_repeated_decisions_say_what_a_new_campaign_does(tmp_path, fake, capsys):
    """Round 4 RS4-4, RS4-6: a new campaign from the same main records makes the same decision, so the spent refusal
    says it repeats this follow-up; a second started real run of a spent decision is recorded as such, and status
    counts the plays."""
    root, pid, lpc = ready(capsys, tmp_path, fake, "real", evidence="measured")
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=REAL))[0] == 0
    p = started(root)
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", p[:12])[0] == 0
    fake.finish(p)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid), "real", extra=REAL))
    assert rc == 2 and f"REFUSED [decision_spent]: a started real run spent this decision ({p}); a new campaign " \
                       "from these main records makes this same decision again, so it repeats this follow-up: only " \
                       "to redo it (for example, the real run failed), start a new campaign folder" in out, out
    x = fake.lpc_run(pid)                   # Run again on the real deck
    fake.touchscreen(x, "start")
    fake.finish(x)
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", x[:12], "--as", "real", "--note",
                  "Run again at the touchscreen")
    assert rc == 0 and f"; it records a second real run of this decision, which run {p} spent already." in out, out
    assert f"decision   SPENT by the started real run {p}; played 2 times ({p}, {x})" in cli(capsys, "status", root)[1]


def test_adopted_practice_after_the_real_upload_warns(tmp_path, fake, capsys):
    """Round 4 RS4-5: a run made after the step's real upload adopted --as practice leaves the decision unspent: a
    WARNING, and pull's next line says how to adopt it again as real, which then spends the decision."""
    root, pid, lpc = ready(capsys, tmp_path, fake, "real", evidence="measured")
    fake.touchscreen(lpc, "start")
    fake.finish(lpc)
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", lpc[:12], "--note", "Start pressed in the App")
    assert rc == 2 and "REFUSED [no_mode]: --adopt-run needs --as real (cells and kit reagents were on the deck) or " \
                       "--as practice (water stood in)." in out
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", lpc[:12], "--as", "practice", "--note",
                  "Start pressed in the App")
    assert rc == 0 and f"WARNING: run {lpc} was made after this step's real upload" in out and not state(root)["spent"]
    rc, out = cli(capsys, "pull", root, fake)
    assert rc == 0 and f"run {lpc} was adopted as practice: if cells and kit reagents were on its deck, adopt it " \
                       "again as real" in out and "--as real" in out, out
    rc, out = cli(capsys, "reconcile", root, fake, "--adopt-run", lpc[:12], "--as", "real", "--note", "the real deck")
    assert rc == 0 and "this started real run spends the decision" in out and state(root)["spent"], out


def test_failed_practice_run_is_not_followed_by_the_real_run(tmp_path, fake, capsys):
    """Round 4 RS4-8: after a practice run that failed, pull does not offer the real run: fix the cause and run
    practice again."""
    root, pid, lpc = ready(capsys, tmp_path, fake, evidence="measured")
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = started(root)
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0
    fake.finish(rid, "failed")
    rc, out = cli(capsys, "pull", root, fake)
    assert "the practice run ended failed: see python -m flexbench.followup_report --dir " in out, out
    assert "renew the deck" not in out and "--mode real" not in out


def test_saved_log_is_read_before_any_request(tmp_path, fake, capsys):
    """Round 4 RS4-9: --from-file is read before any request, in reconcile and in pull; a folder or a missing file is
    REFUSED [missing] with nothing sent, never a traceback."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = started(root)
    (tmp_path / "saved").mkdir()
    for bad in (tmp_path / "saved", tmp_path / "nothing.json"):
        n = len(fake.requests)
        rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12], "--from-file", bad)
        assert rc == 2 and "REFUSED [missing]" in out and "Nothing was sent" in out and len(fake.requests) == n, out
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0
    fake.finish(rid)
    n = len(fake.requests)
    rc, out = cli(capsys, "pull", root, fake, "--from-file", tmp_path / "saved")
    assert rc == 2 and "REFUSED [missing]" in out and len(fake.requests) == n, out


def test_pull_and_upload_see_a_run_started_outside_dispatch(tmp_path, fake, capsys):
    """Round 4 OP4-2: after the practice run, Run again and Start make a run no dispatch checked. pull and upload
    already talk to the robot: neither says to renew the deck while it is unrecorded; both name the adopt way."""
    root, pid, lpc = ready(capsys, tmp_path, fake, evidence="measured")
    assert cli(capsys, "dispatch", root, fake, *dargs(root, lpc))[0] == 0
    rid = started(root)
    assert cli(capsys, "reconcile", root, fake, "--confirm-run", rid[:12])[0] == 0
    fake.finish(rid)
    x = fake.lpc_run(pid)                   # Run again, then Start at the touchscreen
    fake.touchscreen(x, "start")
    rc, out = cli(capsys, "pull", root, fake)
    assert f"run {x} of this protocol started outside followup_run dispatch and is not recorded: record it before " \
           "anything else: python -m flexbench.followup_run reconcile" in out, out
    assert "renew the deck" not in out
    fake.finish(x)
    rc, out = cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)
    assert rc == 0 and f"WARNING: run {x} of this protocol started outside followup_run dispatch" in out, out


def test_upload_next_steps_name_what_dispatch_checks(tmp_path, fake, capsys):
    """Round 4 OP4-6, OP4-8: a real upload without a main run log prints the dispatch line with both flags it needs,
    and a real dispatch without the lift refuses lift_unknown; a practice upload says a practice dispatch checks
    neither; a practice dispatch that copies Skip pauses on warns, and its closing line does not wait for a pause.
    With the main run log, upload prints the main run's values."""
    root, pid, lpc = ready(capsys, tmp_path / "real", fake, "real", evidence="measured")
    out = capsys.readouterr().out or cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)[1]
    assert ("--expect-mount <left or right> --expect-lift-mm <the main run's mm, 0 if it raised none>" in out
            and "a real dispatch checks mount, lift and Skip pauses." in out), out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=["--expect-mount", "left"]))
    assert rc == 2 and "REFUSED [lift_unknown]: a real run keeps the main run's mount and lift, and no main run log " \
                       "(init --main-log) names them: add --expect-lift-mm <the main run's mm, 0 if it raised none>." \
                       in out, out
    f = "step-00/runs/run-1.json"
    fio.write_replace(root / f, {"data": {"id": "run-1", "runTimeParameters": [
        {"variableName": "mount", "value": "left"}, {"variableName": "lift_mm", "value": 0.0}]}})
    edit(root / "campaign.json", lambda c: c["main"].update(
        run_log={"file": f, "sha256": fio.sha256_file(root / f), "run_id": "run-1"}))
    rc, out = cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)
    assert rc == 0 and "Pipette mount left, Skip pauses off, Raise heights 0 mm (from the main run log)" in out, out
    root, pid, _ = ready(capsys, tmp_path / "practice", fake)
    out = cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[1]
    assert "a practice dispatch does not check mount, lift or Skip pauses, a real one does." in out, out
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid, {"dry_run": True})))
    assert rc == 0 and "has Skip pauses on, and this practice run copies it: it will not pause" in out, out
    assert "Before anything else (now): " in out


def test_dispatch_that_played_nothing_says_now_and_never_started_closes(tmp_path, fake, capsys, monkeypatch):
    """Round 4 OP4-7: robot start returned rc 1 with its run idle: the closing line says reconcile now; once that run
    is cancelled, never started, --confirm-run records that nothing ran and allows a new dispatch."""
    root, pid, lpc = ready(capsys, tmp_path, fake)
    made = {}

    def idle_start(argv, echo=None):
        made["p"] = fake.lpc_run(pid)
        return 1, [f"created run   {made['p']}", "START FAILED: refused by the test"], None

    monkeypatch.setattr(fr, "run_robot", idle_start)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc))
    assert rc == 1 and "Before anything else (now): " in out and "first pause" not in out, out
    rc, out = cli(capsys, "reconcile", root, fake)
    assert rc == 1 and "1 candidate. See the idle run below first, then reconcile again" in out, out
    fake.touchscreen(made["p"], "cancel")
    rc, out = cli(capsys, "reconcile", root, fake, "--confirm-run", made["p"][:12])
    assert rc == 0 and "never started: nothing ran; a new dispatch is allowed." in out and "watch" not in out, out


def troughs_step(tmp, lift=0.0, **kw) -> pathlib.Path:
    """make_step with a real follow-up plan.json, whose troughs are loaded for this lift."""
    from flexbench.design import Compound, Config, build
    root = make_step(tmp, evidence="measured", **kw)
    main = build(Config(assay="ip1", fmt="96", pipette="p1000", compounds=[Compound("carbachol", "reference", 10.0,
                                                                                    10.0)]))
    plan = fp.followup_plan(main, fp.choose(main, {"call": "handling_error", "suspect_wells": ["A10"],
                                                   "exclude_wells": ["A10"], "next": {"type": "repeat", "well": "A10"},
                                                   "rationale": "series disagree"}), 10.0, lift)
    plan["followup"] = {"tag": fio.read_json(root / "step-01" / "resolved.json")["tag"]}
    fio.write_replace(root / "step-01" / "plan.json", plan)
    checked(root)
    return root


def test_real_dispatch_refuses_troughs_that_run_below_the_tips(tmp_path, fake, capsys):
    """Round 4 SCI-R4-4: Raise heights lifts the trough tips too. A real dispatch at a lift the trough loads were not
    made for refuses troughs_short before any request, naming the uL each trough needs more and the way on; at the
    lift they were made for it plays. A practice dispatch at such a lift warns."""
    root = troughs_step(tmp_path / "zero")
    other_runs(fake, tmp_path, 1)
    assert cli(capsys, "upload", root, fake, "--mode", "real", "--wait", 5)[0] == 0
    pid = state(root)["upload"]["protocol_id"]
    lpc, n = fake.lpc_run(pid, {"lift_mm": 1.0}), len(fake.requests)
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, lpc, "real", extra=["--expect-mount", "left",
                                                                                   "--expect-lift-mm", "1.0"]))
    assert rc == 2 and "REFUSED [troughs_short]: at Raise heights 1 mm (--expect-mount and --expect-lift-mm) the " \
                       "trough loads of this step's sheet, made for 0 mm, leave under 0.5 mm of liquid over the tips " \
                       "at their last draws (A1 350 uL more, A2 300 uL more, A3 350 uL more" in out, out
    assert "with init --main-log <the main run's log" in out and len(fake.requests) == n
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid), "real", extra=REAL))
    assert rc == 0 and plays(fake) == ["play"], out
    fake.finish(started(root))
    root = troughs_step(tmp_path / "one", lift=1.0, anchors=("A11",))     # another tag: another protocol
    assert cli(capsys, "upload", root, fake, "--mode", "practice", "--wait", 5)[0] == 0
    pid = state(root)["upload"]["protocol_id"]
    rc, out = cli(capsys, "dispatch", root, fake, *dargs(root, fake.lpc_run(pid, {"lift_mm": 1.5})))
    assert rc == 0 and "WARNING: at Raise heights 1.5 mm the troughs as the sheet loads them run below the tips" in out
