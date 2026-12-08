"""Robot side of the one-step follow-up: upload, dispatch, reconcile, pull and status, around robot.py.

What it is: the only follow-up module that talks to a robot, through robot.py. upload sends the engine-checked
bytes and verifies them with a GET. dispatch checks locally, then with GETs only, journals start_sent (fsynced)
before any POST and calls robot.py start once, never retried, its output teed to step-01/start_<dispatch_id>.txt.
The dispatch then stays OPEN (upload, dispatch and pull refuse and send nothing) until reconcile, GET only, journals
the run the operator matched at the robot, or none: never while the dispatch's own records name a run robot start
made, or once the robot lists no run it listed before the dispatch. pull saves that run's log; status reads the
journal only. A step is frozen at its first upload: only those protocol bytes go to the robot.
What it is not: no play, pause or stop of its own (stopping stays at the touchscreen or robot stop), no retry of a
robot write, no plan, no report. Only a started real run spends the decision. Tests use fakeflex on 127.0.0.1.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import pathlib
import re
import shlex
import sys

from . import robot
from .followup_io import (FAKE_MARK, JOURNAL, REAL_TIP_MODES, Refusal, evidence_of, journal_append, journal_read,
                          journal_state, labeled, load_campaign, read_json, refused, sha256_file, step_dir, step_lock)

LOOK = 50               # runs listed per look (the robot keeps about 20)
PREFIX_MIN = 8          # characters of a run id the operator types to confirm it
IDLE = "idle"
_NS = "Nothing was sent to the robot."
_GETS = "Only GET requests were sent; nothing was recorded."
_CREATED, _PROTO_ID = re.compile(r"created run\s+(\S+)"), re.compile(r"protocol id\s+(\S+)")


def active(status) -> bool:
    """Moving or able to move again: any status but idle and the end states."""
    return status not in (IDLE, *robot.TERMINAL)


# ------------------------------------------------------------------ robot.py, teed
class _Tee:
    """Shown, kept as lines, and appended to the echo file line by line with a flush, so they survive a kill."""

    def __init__(self, shown, echo=None):
        self.shown, self.lines, self.part = shown, [], ""
        self.file = open(echo, "a", encoding="utf-8") if echo else None

    def write(self, s: str) -> int:
        self.shown.write(s)
        self.shown.flush()
        *done, self.part = (self.part + s).split("\n")
        for line in done:
            self.lines.append(line)
            if self.file:
                self.file.write(line + "\n")
                self.file.flush()
        return len(s)

    def flush(self) -> None:
        self.shown.flush()

    def end(self) -> None:
        if self.part:
            self.write("\n")
        if self.file:
            self.file.close()
        self.file = None


def run_robot(argv, echo=None) -> tuple[int | None, list[str], str | None]:
    """robot.main(argv), its output teed: (rc, printed lines, error). SystemExit gives its code, another exception rc
    None and its text. A KeyboardInterrupt outside robot.py's own handler (130) is re-raised with .printed set."""
    tee, rc, err = _Tee(sys.stdout, echo), None, None
    try:
        with contextlib.redirect_stdout(tee), contextlib.redirect_stderr(tee):
            rc = robot.main([str(a) for a in argv])
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except KeyboardInterrupt as e:
        e.printed = tee.lines           # the same list: finally adds a last partial line to it
        raise
    except Exception as e:          # an error robot.py does not catch: recorded, and a dispatch stays open
        err = f"{type(e).__name__}: {e}"
    finally:
        tee.end()
    return rc, tee.lines, err


def _net(host, port, timeout) -> list:
    return ["--host", host, "--port", port, "--timeout", timeout]


# ------------------------------------------------------------------ records and checks
def _local(ts, fmt: str = "%Y-%m-%d %H:%M:%S local") -> str:
    return robot._local(ts, fmt)


def _say(ctx: dict, *lines: str) -> None:
    for line in lines:
        print(labeled(line, ctx["evidence"]), flush=True)


def context(root, need_check: bool = True) -> dict:
    """Records, hashes and journal of step-01. With need_check (upload, dispatch) resolved.json must carry the tag of
    its own contents, in its names and in plan.json (bad_json), and the engine record must be ok for these exact
    protocol and plan bytes (protocol_unchecked); reconcile, pull and status pass False, so an open dispatch stays
    reconcilable whatever happens to those files (a broken tag is a WARNING line there)."""
    root = pathlib.Path(root)
    camp, sdir = load_campaign(root), step_dir(root, 1)
    res = read_json(sdir / "resolved.json")
    lost = [k for k in ("tag", "protocol_file", "deck", "tips") if k not in res]
    if lost:
        raise Refusal("bad_json", f"{sdir / 'resolved.json'} lacks {', '.join(lost)}. {_NS}")
    rows, bad = journal_read(sdir)
    if bad:
        raise Refusal("journal_damaged", f"{sdir / JOURNAL} has {bad} unreadable line(s), a torn write or a hand edit: "
                                         f"inspect it by hand; nothing is guessed. {_NS}")
    st, unbound = journal_state(rows), _unbound(sdir, res, need_check)
    if unbound and need_check:
        raise Refusal("bad_json", f"{unbound}. {_redo(st)} {_NS}")
    proto = sdir / pathlib.Path(str(res["protocol_file"])).name
    sha, plan_sha = (sha256_file(p) if need_check or p.is_file() else None for p in (proto, sdir / "plan.json"))
    eng_path = sdir / "engine_check.json"
    eng = read_json(eng_path) if eng_path.exists() else {}
    why = (f"{eng_path.name} is missing" if not eng else "the engine record is not ok" if eng.get("ok") is not True
           else f"{proto.name} changed after its engine check"
           if (eng.get("protocol_sha256"), eng.get("protocol_file")) != (sha, proto.name)
           else "plan.json changed after the engine check" if eng.get("plan_sha256") != plan_sha else None)
    if why and need_check:
        raise Refusal("protocol_unchecked", f"{why}: run python -m flexbench.followup check --dir "
                                            f"{shlex.quote(str(root))}; only a protocol whose record is ok goes. {_NS}")
    return {"root": root, "campaign": camp, "sdir": sdir, "resolved": res, "plan_path": sdir / "plan.json",
            "protocol": proto, "sha256": sha, "engine": eng, "unchecked": why, "unbound": unbound, "rows": rows,
            "state": st, "evidence": evidence_of((camp.get("main") or {}).get("intake") or {}, res)}


def _unbound(sdir: pathlib.Path, res: dict, strict: bool) -> str | None:
    """Why resolved.json is not bound to its tag (spec 3.4): the tag of its contents, its names, plan.json's tag."""
    from .followup_plan import names_ok, tag_of     # the plan side loads numpy and the engine, so only here
    tag, want = res["tag"], tag_of(res)
    if tag != want:
        return f"{sdir / 'resolved.json'} carries tag {tag}, but its contents give {want}: it was edited after prepare"
    if not names_ok(res):
        return (f"{sdir / 'resolved.json'} names {res['protocol_file']!r} and {res.get('protocol_name')!r}, which do "
                f"not both carry its tag {tag}")
    try:
        fu = read_json(sdir / "plan.json").get("followup")
    except Refusal as e:
        if strict:
            raise
        return e.msg.removesuffix(f" {_NS}").rstrip(".")
    got = fu.get("tag") if isinstance(fu, dict) else None
    return None if got == tag else f"{sdir / 'plan.json'} has follow-up tag {got}, not {tag} as resolved.json"


def _redo(st: dict) -> str:
    return ("Before the first upload, run prepare again; after it, start a new campaign folder. This step has "
            + ("an upload." if st["frozen"] else "no upload yet."))


def _warning(ctx: dict) -> list[str]:
    """The WARNING line of reconcile, pull and status when resolved.json is not bound to its tag (they go on)."""
    return [f"WARNING: {ctx['unbound']}. {_redo(ctx['state'])}"] if ctx["unbound"] else []


def identity(c) -> dict:
    h = c.get("/health")
    return {"name": h.get("name"), "robot_serial": h.get("robot_serial"), "robot_model": h.get("robot_model"),
            "base": c.base, "fake": h.get("name") == FAKE_MARK}


def check_robot(ctx: dict, ident: dict) -> None:
    """A demo talks to the fake robot only, an experiment never; and the step's robot is its first upload's."""
    who, sent = f"{ident['name']!r} (serial {ident['robot_serial']}) at {ident['base']}", "Only GET /health was sent."
    if ctx["campaign"]["purpose"] == "demo" and not ident["fake"]:
        raise Refusal("real_robot_for_demo", f"this campaign is a demo, which talks to the fake robot only; {who} is "
                                             f"not it. {sent}")
    if ctx["campaign"]["purpose"] == "experiment" and ident["fake"]:
        raise Refusal("fake_robot_for_experiment", f"this campaign is an experiment and {who} is the fake robot of the "
                                                   f"offline demo and tests. {sent}")
    first = _first_upload(ctx)
    was = (first or {}).get("robot") or {}
    if first and (was.get("name"), was.get("robot_serial")) != (ident["name"], ident["robot_serial"]):
        raise Refusal("robot_changed", f"this step's first upload went to {was.get('name')!r} (serial "
                                       f"{was.get('robot_serial')}); {who} is another robot. {sent}")


def _checked_identity(c, ctx: dict) -> dict:
    ident = identity(c)
    check_robot(ctx, ident)
    return ident


def _first_upload(ctx: dict) -> dict | None:
    return next((r for r in ctx["rows"] if r.get("event") == "upload_sent"), None)


def _guard(fn, *args):
    """fn(*args), which sends GET requests only: a lost or broken answer is a refusal."""
    try:
        return fn(*args)
    except robot.RobotError as e:
        raise Refusal("robot_error", f"the robot answered {e}. {_GETS}") from None
    except (OSError, ValueError) as e:
        raise Refusal("robot_error", f"no usable answer from the robot ({getattr(e, 'reason', None) or e}). "
                                     f"{_GETS}") from None


@contextlib.contextmanager
def _locked(sdir):
    from . import bench             # step_lock gives a bench.RunLock; bench loads cases and scores, so only here
    lock = step_lock(sdir)
    try:
        lock.acquire()
    except bench.RunLocked as e:
        pid = re.search(r"\(pid (\d+)\)", str(e))
        held = f"held by pid {pid.group(1)}, another command for this step" if pid else f"not available ({e})"
        raise Refusal("locked", f"{lock.path} is {held}; wait for it to end. {_NS}") from None
    try:
        yield
    finally:
        lock.release()


def _gate(ctx: dict, mode: str, need_upload: bool) -> dict | None:
    """The local refusals of upload and dispatch: open, spent, frozen bytes, (dispatch) not uploaded, real mode.
    Returns the verified upload of these bytes."""
    st, d, o, res = ctx["state"], shlex.quote(str(ctx["root"])), ctx["state"]["open"], ctx["resolved"]
    if o:
        raise Refusal("dispatch_open", f"dispatch {o['dispatch_id']} is OPEN since {_local(o.get('at'))}: "
                                       f"{_outcome(ctx, o)}. Reconcile first: python -m flexbench.followup_run "
                                       f"reconcile --dir {d} --host <robot IP>. {_NS}")
    if st["spent"]:
        raise Refusal("decision_spent", "a started real run spent this decision "
                                        f"({', '.join(r['run_id'] for r in st['runs'] if r.get('mode') == 'real')}); a "
                                        f"new decision needs a new campaign. {_NS}")
    first = _first_upload(ctx)
    if first and first.get("protocol_sha256") != ctx["sha256"]:
        raise Refusal("frozen", f"{ctx['protocol'].name} changed after this step's first upload (sha256 "
                                f"{str(first.get('protocol_sha256'))[:12]} then, {str(ctx['sha256'])[:12]} now): a "
                                "step is frozen at its first upload, so only those bytes go to the robot. Put them "
                                f"back, or start a new campaign folder. {_NS}")
    up = next((r for r in reversed(ctx["rows"]) if r.get("event") == "upload_returned" and r.get("rc") == 0
               and r.get("verified") is True and r.get("protocol_sha256") == ctx["sha256"]), None)
    if need_upload and up is None:
        raise Refusal("not_uploaded", f"no verified upload of these protocol bytes is journaled: run python -m "
                                      f"flexbench.followup_run upload first. {_NS}")
    tips, br = res["tips"].get("mode"), res.get("bridge") if isinstance(res.get("bridge"), dict) else {}
    if mode == "real" and ctx["evidence"] == "fixture":
        raise Refusal("fixture_real", f"real mode with FIXTURE evidence: the decision came from synthetic counts, so "
                                      f"this follow-up runs in practice mode only. {_NS}")
    if mode == "real" and not br.get("main_anchor_wells"):
        x = br.get("final_uM")
        at = f"{x:g} uM" if isinstance(x, (int, float)) else "the bridge dose"
        raise Refusal("no_clean_anchor", f"no clean main anchor at {at} is left, so QC cannot bridge this follow-up "
                                         f"to the main plate: it runs in practice mode only. {_NS}")
    if mode == "real" and tips not in REAL_TIP_MODES:
        redo = ("This step is frozen by its first upload: start a new campaign folder and run prepare there with "
                "--tips fresh" if st["frozen"] else "Run prepare again with --tips fresh")
        raise Refusal("tips_unverified_real", f"real mode with tips mode {tips}: those start columns come from a log "
                                              f"or the plan, not the deck. {redo}, or --tips operator with the start "
                                              f"columns you name at the deck. {_NS}")
    return up


def _expected(ctx: dict, mode: str, mount, lift) -> tuple[dict | None, str | None]:
    """Real mode: the main run's mount and lift (its pulled log, which must be the one campaign.json main.run_log
    recorded: sha256 and run id, else bad_campaign), else --expect-mount (required) and --expect-lift-mm (default
    0.0); dry_run false. Practice: no expectation."""
    if mode != "real":
        return None, None
    rl = (ctx["campaign"].get("main") or {}).get("run_log")
    f, doc = rl.get("file") if isinstance(rl, dict) else rl, {}
    if rl is not None:
        same = isinstance(rl, dict) and isinstance(f, str) and sha256_file(ctx["root"] / f) == rl.get("sha256")
        doc = read_json(ctx["root"] / f) if same else {}
        if not same or (doc.get("data") or {}).get("id") != rl.get("run_id"):
            raise Refusal("bad_campaign", f"the main run log {f} is not the one campaign.json main.run_log recorded at "
                                          "init (sha256 and run id), so its mount and lift are not used: put back the "
                                          f"log init copied, or start a new campaign folder. {_NS}")
    have = {p.get("variableName"): p.get("value") for p in (doc.get("data") or {}).get("runTimeParameters") or []}
    src = f"the main run log {f}" if rl is not None else "--expect-mount and --expect-lift-mm"
    for key, flag, val in (("mount", "--expect-mount", mount), ("lift_mm", "--expect-lift-mm", lift)):
        if key in have and val is not None and val != have[key]:
            raise Refusal("lpc_params_mismatch", f"{flag} {val} disagrees with {src} ({key} {have[key]}). {_NS}")
    mount = have.get("mount", mount)
    if mount is None:
        raise Refusal("mount_unknown", "a real run keeps the main run's mount, and no main run log (init --main-log) "
                                       f"names it: add --expect-mount left or right. {_NS}")
    return {"mount": mount, "dry_run": False, "lift_mm": float(have.get("lift_mm", lift or 0.0))}, src


def _robot_checks(c, ctx: dict, pid: str, lpc_run: str, expected: dict | None) -> tuple:
    """Step 2 of spec 8.1, GET requests only: identity and purpose, the protocol, the run list, the LPC run."""
    ident, res = _checked_identity(c, ctx), ctx["resolved"]
    try:
        p = c.get(f"/protocols/{pid}").get("data") or {}
    except robot.RobotError as e:
        if e.status != 404:
            raise
        raise Refusal("protocol_missing", f"protocol {pid} of the journaled upload is no longer on the robot: upload "
                                          f"again. {_GETS}") from None
    why = _protocol_problem(p, res)
    if why:
        raise Refusal("protocol_mismatch", f"protocol {pid}: {why}. {_GETS}")
    runs = c.get("/runs", pageLength=LOOK).get("data") or []
    busy = [r for r in runs if active(r.get("status"))]
    if busy:
        raise Refusal("run_active", f"run {busy[0].get('id')} is {busy[0].get('status')} on the robot: let it end, or "
                                    f"stop it at the touchscreen. {_GETS}")
    ran = [r.get("id") for r in runs if r.get("protocolId") == pid and r.get("startedAt")
           and r.get("id") not in ctx["state"]["known_runs"]]
    if ran:
        raise Refusal("protocol_already_ran", f"run {', '.join(ran)} of this protocol has started on the robot and is "
                                              f"not reconciled in this journal. {_GETS}")
    try:
        lpc = c.get(f"/runs/{lpc_run}").get("data") or {}
    except robot.RobotError as e:
        if e.status != 404:
            raise
        lpc = {}
    if lpc.get("protocolId") != pid:
        what = f"a run of protocol {lpc.get('protocolId')}" if lpc else "not on the robot"
        raise Refusal("lpc_wrong_protocol", f"--offsets-from-run {lpc_run} is {what}; name the run of {pid} on which "
                                            f"Labware Position Check was done in the App. {_GETS}")
    vals = {q.get("variableName"): q.get("value", q.get("default")) for q in lpc.get("runTimeParameters") or []}
    if expected and vals.get("dry_run", False) is not False:
        raise Refusal("lpc_dry_run_real", f"run {lpc_run} has Skip pauses (dry_run) {vals.get('dry_run')}, which the "
                                          "real run would copy and so skip the incubations: set it off in the App and "
                                          f"check the labware again. {_GETS}")
    bad = [f"{k} {vals.get(k)} (expected {expected[k]})" for k in ("mount", "lift_mm")
           if expected and vals.get(k) != expected[k]]
    if bad:
        raise Refusal("lpc_params_mismatch", f"run {lpc_run} has {', '.join(bad)}; a real run keeps the main run's. "
                                             f"{_GETS}")
    return ident, (p.get("metadata") or {}).get("protocolName"), runs, vals


def _protocol_problem(p: dict, res: dict) -> str | None:
    name = (p.get("metadata") or {}).get("protocolName") or ""
    files = [f.get("name") for f in p.get("files") or [] if f.get("role") == "main"]
    if files != [res["protocol_file"]] or res["tag"] not in name:
        return f"the robot holds {files} named {name!r}, not {res['protocol_file']} with {res['tag']} in its name"
    return None


def _candidate(r: dict, pid, before: set, known: set) -> bool:
    return r.get("protocolId") == pid and r.get("id") not in known and (r.get("id") not in before
                                                                         or bool(r.get("startedAt")))


def _look(c, pid: str, before: set, known: set) -> tuple[list | None, str | None]:
    """After robot start, best effort: the runs of the protocol a reconcile would list."""
    try:
        runs = c.get("/runs", pageLength=LOOK).get("data") or []
    except (robot.RobotError, OSError, ValueError) as e:
        return None, f"no look at the robot's runs after robot start ({e})"
    return [{"id": r.get("id"), "status": r.get("status")} for r in runs if _candidate(r, pid, before, known)], None


def _created(lines: list) -> str | None:
    return next((m.group(1) for m in map(_CREATED.match, lines) if m), None)


def _rolled_over(o: dict, runs: list) -> str | None:
    """Why the run list may no longer reach back to dispatch o: none of its runs_before is listed now (an empty
    runs_before counts too). Clock-free: no robot time and no run count is trusted. None while one is listed."""
    before = set(o.get("runs_before") or [])
    if before & {r.get("id") for r in runs}:
        return None
    return (f"none of the runs the robot listed before this dispatch is listed now ({len(runs)} listed)" if before
            else "this dispatch recorded no run listed before it")


def _said(ctx: dict, o: dict) -> list[str]:
    """robot start's lines for dispatch o: start_returned.printed, then start_<dispatch_id>.txt (kept after a kill)."""
    path = ctx["sdir"] / f"start_{o.get('dispatch_id')}.txt"
    lines = ((_returned(ctx, o) or {}).get("printed") or []) + (path.read_text("utf-8", "replace").splitlines()
                                                                 if path.is_file() else [])
    return [s for s in lines if isinstance(s, str)]


def _made(ctx: dict, o: dict, fresh: bool = False) -> list[str]:
    """Runs dispatch o's own records name: start_returned.created_run_id, "created run <id>" lines robot start
    printed, and start_returned.new_runs (with fresh, only those not listed before the dispatch)."""
    ret, before = _returned(ctx, o) or {}, set(o.get("runs_before") or []) if fresh else set()
    ids = [ret.get("created_run_id"), *(m.group(1) for m in map(_CREATED.match, _said(ctx, o)) if m),
           *(x.get("id") for x in ret.get("new_runs") or [] if isinstance(x, dict) and x.get("id") not in before)]
    return list(dict.fromkeys(i for i in ids if isinstance(i, str) and i))


def _outcome(ctx: dict, o: dict) -> str:
    """What the journal knows of robot start for open dispatch o (spec 8.2.1)."""
    ret, rid = _returned(ctx, o), next(iter(_made(ctx, o, fresh=True)), None)
    if ret is None:
        return "robot start was sent and its outcome was never recorded"
    return f"robot start returned rc {ret.get('rc')}" + (f", run {rid} created" if rid else "") + "; not reconciled yet"


def _stop(host: str, run_id: str) -> str:
    return f"python -m flexbench robot stop --host {host} --run {run_id} --go"


def _blocked(made: list, rolled: str | None) -> str | None:
    """Why --confirm-none cannot close the open dispatch (with no candidate), and what to do; None when it can."""
    if made:
        return (f"robot start reported run {', '.join(made)}, so --confirm-none cannot close this dispatch. If the "
                f"robot lists that run, confirm it with --confirm-run <first {PREFIX_MIN}+ characters>; if not, the "
                "dispatch stays open, because the decision may have run: a new follow-up needs a new campaign folder")
    if rolled:
        return (f"{rolled}: a run this dispatch made may have dropped off the list, so --confirm-none cannot be "
                "decided from here. The dispatch stays open, because the decision may have run: a new follow-up "
                "needs a new campaign folder")
    return None


# ------------------------------------------------------------------ upload and dispatch
def upload(root, host, port, timeout, mode, wait=600.0) -> int:
    """robot.py upload of the engine-checked bytes, then GET /protocols/<id>: the main file name and the tag. 0 on the
    robot, analysis ok and verified; 1 otherwise."""
    if mode not in robot.MODES:
        raise Refusal("no_mode", f"upload needs --mode practice or --mode real. {_NS}")
    _gate(context(root), mode, False)                   # local refusals first, then again under the lock
    with _locked(step_dir(root, 1)):
        ctx = context(root)
        _gate(ctx, mode, False)
        sdir, res, sha, c = ctx["sdir"], ctx["resolved"], ctx["sha256"], robot.Client(host, port, timeout)
        ident = _guard(_checked_identity, c, ctx)
        journal_append(sdir, "upload_sent", mode=mode, protocol_file=ctx["protocol"].name, protocol_sha256=sha,
                       evidence=ctx["evidence"], robot=ident)
        try:
            rc, lines, err = run_robot(["upload", ctx["protocol"], *_net(host, port, timeout), "--mode", mode,
                                        "--wait", wait])
        except KeyboardInterrupt as e:
            journal_append(sdir, "upload_returned", rc=130, protocol_id=None, known=None, verified=False,
                           protocol_sha256=sha, printed=getattr(e, "printed", [])[-12:], error="interrupted")
            raise
        line = next((ln for ln in lines if _PROTO_ID.match(ln)), None)
        pid = _PROTO_ID.match(line).group(1) if line else None
        why = None if pid else "robot upload printed no protocol id"
        try:
            why = why or _protocol_problem(c.get(f"/protocols/{pid}").get("data") or {}, res)
        except (robot.RobotError, OSError, ValueError) as e:
            why = f"GET /protocols/{pid} failed ({e})"
        journal_append(sdir, "upload_returned", rc=rc, protocol_id=pid, known=line and "already on the robot" in line,
                       verified=why is None, protocol_sha256=sha, printed=lines[-12:], error=err or why)
    if rc == 0 and why is None:
        _say(ctx, f"UPLOADED: protocol {pid} on {c.base} holds these bytes ({res['protocol_file']}; its name holds "
                  f"{res['tag']}). Next: Labware Position Check in the App on a run of this protocol (do not press "
                  "Start there), then followup_run dispatch with --offsets-from-run <that run id>.")
        return 0
    _say(ctx, f"upload NOT verified (robot upload rc {rc}): {err or why or 'see the robot output above'}")
    return 1


def _dispatch_id(ctx: dict) -> str:
    base = f"d-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}-{ctx['resolved']['tag']}"
    used, did, k = {r.get("dispatch_id") for r in ctx["rows"]}, base, 1
    while did in used or (ctx["sdir"] / f"start_{did}.txt").exists():     # a second dispatch in the same second
        k += 1
        did = f"{base}-{k}"
    return did


def dispatch(root, host, port, timeout, mode, go, lpc_run, operator_ok, note, expect_mount=None,
             expect_lift_mm=None) -> int:
    """Spec 8.1. 0 robot start reported PLAYING (open until reconcile); 1 start failed or uncertain (open); 130
    interrupted (open); 2 refused with nothing sent, or robot start refused (rc 2) and no new run seen (closed)."""
    if mode not in robot.MODES:
        raise Refusal("no_mode", f"dispatch moves the robot: it needs --mode practice or --mode real. {_NS}")
    if not go:
        raise Refusal("no_go", f"{mode.upper()} dispatch moves the robot: add --go to start it. {_NS}")
    if not operator_ok:
        raise Refusal("operator_ok_missing", "dispatch needs --operator-ok with the 12-character code of the deck "
                                             f"sheet, given once you have checked the deck against it. {_NS}")
    if len((note or "").split()) < 3:
        raise Refusal("note_missing", f"--note needs 3 or more words of your own: what you checked at the deck. {_NS}")
    ctx = context(root)             # the code is sha256[:12] of the engine-checked protocol, so it needs the records
    if operator_ok.strip().lower() != ctx["sha256"][:12]:
        raise Refusal("operator_ok_mismatch", f"--operator-ok {operator_ok} is not the code of the engine-checked "
                                              f"protocol {ctx['protocol'].name} (deck.txt prints it). {_NS}")
    _gate(ctx, mode, True)
    expected, source = _expected(ctx, mode, expect_mount, expect_lift_mm)
    with _locked(ctx["sdir"]):
        ctx = context(root)
        up, sdir, res = _gate(ctx, mode, True), ctx["sdir"], ctx["resolved"]
        pid, c = up["protocol_id"], robot.Client(host, port, timeout)
        ident, name, runs, params = _guard(_robot_checks, c, ctx, pid, lpc_run, expected)
        before, known, did = [r.get("id") for r in runs], ctx["state"]["known_runs"], _dispatch_id(ctx)
        journal_append(sdir, "start_sent", dispatch_id=did, mode=mode, tag=res["tag"], protocol_id=pid,
                       protocol_name=name, protocol_sha256=ctx["sha256"], offsets_from_run=lpc_run,
                       lpc_parameters=params, expected_parameters=expected, expected_from=source,
                       operator_ok=ctx["sha256"][:12], note=note.strip(), robot=ident, runs_before=before,
                       evidence=ctx["evidence"])
        _say(ctx, f"dispatch {did}: start_sent is journaled; robot start runs once now and is never retried")
        try:
            rc, lines, err = run_robot(["start", *_net(host, port, timeout), "--protocol-id", pid, "--mode", mode,
                                        "--offsets-from-run", lpc_run, "--go"], echo=sdir / f"start_{did}.txt")
        except KeyboardInterrupt as e:
            printed = getattr(e, "printed", [])
            journal_append(sdir, "start_returned", dispatch_id=did, rc=130, created_run_id=_created(printed),
                           new_runs=None, printed=printed[-12:], error="interrupted outside robot start")
            raise
        new, look = _look(c, pid, set(before), known)
        journal_append(sdir, "start_returned", dispatch_id=did, rc=rc, created_run_id=_created(lines), new_runs=new,
                       printed=lines[-12:], error=err or look)
        if rc == 2 and new == []:
            journal_append(sdir, "reconciled", dispatch_id=did, run_id=None, mode=mode, status=None, created_at=None,
                           started_at=None, by="robot start refused before any POST (rc 2); no new run seen")
            _say(ctx, f"dispatch {did} CLOSED: robot start refused before any POST and the robot shows no new run of "
                      "this protocol; nothing ran.")
            return 2
    _say(ctx, f"dispatch {did} stays OPEN (robot start rc {rc}{'; ' + err if err else ''}). Before anything else: "
              f"python -m flexbench.followup_run reconcile --dir {shlex.quote(str(ctx['root']))} --host {host}")
    return rc if rc in (0, 130) else 1


# ------------------------------------------------------------------ reconcile, pull, status
def _deck(seen: set, planned: set) -> str:
    if not seen:
        return "no labware loaded yet (the run never started)"
    miss, extra = sorted(planned - seen, key=str), sorted(seen - planned, key=str)
    return (f"{len(seen & planned)} of {len(planned)} labware as planned"
            + ("; missing " + ", ".join(f"{s} {n}" for s, n in miss) if miss else "")
            + ("; not planned " + ", ".join(f"{s} {n}" for s, n in extra) if extra else ""))


def candidates(c, ctx: dict, open_row: dict, runs: list | None = None) -> list[dict]:
    """Runs of the journaled protocol made after the dispatch, plus runs listed before it that have started since;
    runs this journal reconciled are left out. Each with what the operator matches at the robot. GET only."""
    pid, before, known = open_row.get("protocol_id"), set(open_row.get("runs_before") or []), ctx["state"]["known_runs"]
    runs = (c.get("/runs", pageLength=LOOK).get("data") or []) if runs is None else runs
    res, total = ctx["resolved"], ctx["engine"].get("pipetting_commands")
    said_ids = {m.group(1) for m in map(_CREATED.match, _said(ctx, open_row)) if m}   # kept after a kill too
    name, out = robot.protocol_name(c, pid), []
    for r in (r for r in runs if _candidate(r, pid, before, known)):
        cmds = robot.fetch_commands(c, r["id"])[0]
        seen = {((x.get("location") or {}).get("slotName"), x.get("loadName")) for x in r.get("labware") or []
                if "trash" not in str(x.get("loadName"))}
        done = sum(x.get("commandType") in ("aspirate", "dispense") and x.get("status") == "succeeded" for x in cmds)
        out.append({"id": r["id"], "status": r.get("status"), "current": bool(r.get("current")),
                    "created": r.get("createdAt"), "started": r.get("startedAt"), "completed": r.get("completedAt"),
                    "protocol_name": name, "tag_in_name": res["tag"] in name, "last_step": robot.last_step(c, r["id"]),
                    "pipetting": f"{done} of {'?' if total is None else total}",
                    "deck": _deck(seen, {tuple(x) for x in res["deck"]}), "offsets": len(r.get("labwareOffsets") or []),
                    "parameters": {p.get("variableName"): p.get("value") for p in r.get("runTimeParameters") or []},
                    "printed_by_start": r["id"] in said_ids})
    return out


def _listing(c, ctx: dict, o: dict) -> tuple[list, list]:
    _checked_identity(c, ctx)
    runs = c.get("/runs", pageLength=LOOK).get("data") or []
    return runs, candidates(c, ctx, o, runs)


def _returned(ctx: dict, o: dict) -> dict | None:
    return next((r for r in ctx["rows"] if r.get("event") == "start_returned"
                 and r.get("dispatch_id") == o.get("dispatch_id")), None)


def _show(ctx: dict, o: dict, runs: list, cands: list, made: list, rolled: str | None) -> None:
    ret, tag, listed = _returned(ctx, o), ctx["resolved"]["tag"], {r.get("id") for r in runs}
    _say(ctx, f"dispatch {o['dispatch_id']} OPEN since {_local(o.get('at'))}: {o.get('mode')} robot start of protocol "
              f"{o.get('protocol_id')}, " + (f"robot start rc {ret.get('rc')}" if ret else "outcome never recorded"))
    for x in cands:
        when = ("started" if x["started"] else "never started") + (", current run" if x["current"] else "")
        printed = "printed this run id" + ("" if ret else " before the interruption")
        _say(ctx, f"candidate {x['id']}",
             f"  protocol   \"{x['protocol_name']}\" (tag {tag}: {'yes' if x['tag_in_name'] else 'NO'})",
             f"  status     {x['status']} ({when})",
             f"  created    {_local(x['created'])}   started {_local(x['started'], '%H:%M:%S')}   completed "
             f"{_local(x['completed'], '%H:%M:%S')}",
             f"  last step  {x['last_step'] or '-'}", f"  pipetting  {x['pipetting']} commands done",
             f"  deck       {x['deck']}; {x['offsets']} labware offsets",
             "  parameters " + (", ".join(f"{k} {v if isinstance(v, str) else json.dumps(v)}"
                                          for k, v in x["parameters"].items()) or "-"),
             "  robot start " + (printed if x["printed_by_start"] else "did not print this run id"))
    for rid in made:
        if rid not in listed:
            _say(ctx, f"robot start reported run {rid}; the robot does not list it now")
    if rolled:
        _say(ctx, f"WARNING: {rolled}: a run this dispatch made may have dropped off the list.")


def reconcile(root, host, port, timeout, confirm_run=None, confirm_none=False) -> int:
    """Spec 8.2, GET requests only (robot.Client(read_only=True)). 0 reconciled, or nothing open (plain reconcile);
    1 candidates listed, waiting for the operator. --confirm-none is refused with any candidate, when the dispatch's
    own records name a run robot start made, or when the robot lists no run from before the dispatch."""
    ctx, prefix = context(root, need_check=False), (confirm_run or "").strip()
    _say(ctx, *_warning(ctx))
    if not ctx["state"]["open"]:
        if confirm_run is not None or confirm_none:
            raise Refusal("nothing_open", f"no dispatch is open, so there is nothing to confirm. {_NS}")
        _say(ctx, "nothing open: every dispatch of this step is reconciled.")
        return 0
    if confirm_run is not None and len(prefix) < PREFIX_MIN:
        raise Refusal("prefix_short", f"--confirm-run {prefix!r} has {len(prefix)} characters; type the first "
                                      f"{PREFIX_MIN} or more of the run id. {_NS}")
    with _locked(ctx["sdir"]):
        ctx = context(root, need_check=False)
        o, c = ctx["state"]["open"], robot.Client(host, port, timeout)      # read-only: GET or nothing
        if o is None:
            raise Refusal("nothing_open", f"the dispatch was reconciled meanwhile. {_NS}")
        runs, cands = _guard(_listing, c, ctx, o)
        made, rolled = _made(ctx, o), _rolled_over(o, runs)
        _show(ctx, o, runs, cands, made, rolled)
        if confirm_run is not None:
            return _confirm_run(ctx, o, prefix, runs, cands, host)
        if confirm_none:
            if cands:
                raise Refusal("candidates_exist", f"{len(cands)} candidate run(s) of this protocol are on the robot "
                                                  f"({', '.join(x['id'] for x in cands)}): confirm this dispatch's run "
                                                  f"with --confirm-run. {_GETS}")
            why = _blocked(made, rolled)
            if why:
                raise Refusal("run_created" if made else "history_rolled_over", f"{why}. {_GETS}")
            journal_append(ctx["sdir"], "reconciled", dispatch_id=o["dispatch_id"], run_id=None, mode=o.get("mode"),
                           status=None, created_at=None, started_at=None, by="operator --confirm-none")
            _say(ctx, f"RECONCILED: dispatch {o['dispatch_id']} made no run; a new dispatch is allowed.")
            return 0
    n, why = len(cands), _blocked(made, rolled)
    _say(ctx, f"{n} candidate{'' if n == 1 else 's'}. " + (
        f"Match {'it' if n == 1 else 'each'} at the robot by protocol name and start time, then --confirm-run <first "
        f"{PREFIX_MIN}+ characters>" if n else f"{why[0].upper()}{why[1:]}." if why else
        "If the robot shows no new run of this tag: --confirm-none"))
    idle = next((x["id"] for x in cands if x["status"] == IDLE), None)
    if idle:
        _say(ctx, f"An idle run (made, never started): Start or Cancel it at the touchscreen ({_stop(host, idle)} also "
                  "cancels it), then reconcile again.")
    return 1


def _confirm_run(ctx: dict, o: dict, prefix: str, runs: list, cands: list, host) -> int:
    hits = [str(r.get("id")) for r in runs if str(r.get("id") or "").startswith(prefix)]
    if len(hits) > 1:
        raise Refusal("prefix_ambiguous", f"{prefix!r} matches {len(hits)} runs on the robot ({', '.join(hits)}): type "
                                          f"more characters. {_GETS}")
    x = next((x for x in cands if hits and x["id"] == hits[0]), None)
    if x is None:
        raise Refusal("prefix_unknown", f"{prefix!r} matches {'run ' + hits[0] if hits else 'no run on the robot'}, "
                                        f"which is not a candidate of dispatch {o['dispatch_id']}. {_GETS}")
    if x["status"] == IDLE:
        raise Refusal("run_idle", f"run {x['id']} is idle (made, never started): Start or Cancel it at the "
                                  f"touchscreen ({_stop(host, x['id'])} also cancels it), then reconcile again. "
                                  f"{_GETS}")
    journal_append(ctx["sdir"], "reconciled", dispatch_id=o["dispatch_id"], run_id=x["id"], mode=o.get("mode"),
                   status=x["status"], created_at=x["created"], started_at=x["started"],
                   by=f"operator --confirm-run {prefix}",
                   seen={k: x[k] for k in ("tag_in_name", "deck", "pipetting", "last_step", "parameters")})
    spends = "; this started real run spends the decision" if x["started"] and o.get("mode") == "real" else ""
    _say(ctx, f"RECONCILED: the follow-up's Flex run is {x['id']} ({x['status']}, {o.get('mode')}){spends}",
         f"Follow it read-only: python -m flexbench robot watch --host {host} --run {x['id']}; when it has ended: "
         f"python -m flexbench.followup_run pull --dir {shlex.quote(str(ctx['root']))} --host {host}")
    return 0


def _reconciled_run(ctx: dict) -> str:
    st = ctx["state"]
    if st["open"] or not st["runs"]:
        why = f"dispatch {st['open']['dispatch_id']} is OPEN: reconcile it first" if st["open"] else \
            "no run is reconciled for this step"
        raise Refusal("not_reconciled", f"{why}. {_NS}")
    return st["runs"][-1]["run_id"]


def _pull_run(c, ctx: dict, run_id: str) -> tuple:
    _checked_identity(c, ctx)
    return robot.pull_run(c, run_id, ctx["sdir"] / "runs")


def pull(root, host, port, timeout) -> int:
    """robot.pull_run of the reconciled run into step-01/runs/. 0 saved, the run finished and its log complete;
    1 saved, not finished or incomplete."""
    ctx = context(root, need_check=False)
    _say(ctx, *_warning(ctx))
    _reconciled_run(ctx)
    with _locked(step_dir(root, 1)):
        ctx = context(root, need_check=False)
        run_id, c = _reconciled_run(ctx), robot.Client(host, port, timeout)
        path, doc = _guard(_pull_run, c, ctx, run_id)
        st, complete = (doc.get("data") or {}).get("status"), (doc.get("pulled") or {}).get("complete") is True
        journal_append(ctx["sdir"], "pulled", run_id=run_id, file=f"runs/{path.name}", sha256=sha256_file(path),
                       status=st, complete=complete)
    done = st in robot.TERMINAL and complete
    _say(ctx, f"PULLED run {run_id} ({st}, log {'complete' if complete else 'NOT complete'}) into {path}"
         + ("" if done else "; pull again once the run has ended"))
    return 0 if done else 1


def _next(ctx: dict) -> str:
    st, d, host = ctx["state"], shlex.quote(str(ctx["root"])), "--host <robot IP>"
    last = st["runs"][-1] if st["runs"] else None
    pulled = last and any(p.get("run_id") == last["run_id"] and p.get("complete") and p.get("status") in robot.TERMINAL
                          for p in st["pulled"])
    try:
        uploaded, frozen = _gate(ctx, "practice", True) is not None, False
    except Refusal as e:
        uploaded, frozen = False, e.code == "frozen"
    return (f"python -m flexbench.followup_run reconcile --dir {d} {host}" if st["open"] else
            f"python -m flexbench.followup_run pull --dir {d} {host} (once the run has ended)"
            if last and last.get("started_at") and not pulled else
            f"python -m flexbench.followup_report --dir {d}" if pulled or st["spent"] else
            _redo(st) if ctx["unbound"] else
            "put back the protocol bytes of the first upload, or start a new campaign folder" if frozen else
            f"python -m flexbench.followup check --dir {d}" if ctx["unchecked"] else
            f"python -m flexbench.followup_run upload --dir {d} {host} --mode practice" if not uploaded else
            "Labware Position Check in the App on a run of this protocol, then followup_run dispatch (deck.txt step 3)")


def status(root) -> int:
    """Local only: uploads, dispatches (open, or how each closed), runs, spent, the next command. 1 while a dispatch
    is open, else 0."""
    ctx = context(root, need_check=False)
    st, rows = ctx["state"], ctx["rows"]
    closed = {r.get("dispatch_id"): r for r in rows if r.get("event") == "reconciled"}
    out = [f"follow-up {ctx['resolved']['tag']} ({ctx['evidence']} evidence, {ctx['campaign']['purpose']} campaign): "
           f"{ctx['root']}", *_warning(ctx), f"uploads    {sum(r.get('event') == 'upload_returned' for r in rows)} "
           "returned; " + (f"verified: protocol {st['upload']['protocol_id']}" if st["upload"] else "none verified")]
    for s in (r for r in rows if r.get("event") == "start_sent"):
        r, did, mode = closed.get(s.get("dispatch_id")), s.get("dispatch_id"), s.get("mode")
        began = "started" if (r or {}).get("started_at") else "never started"
        out.append(f"dispatch {did} OPEN since {_local(s.get('at'))}: {_outcome(ctx, s)} ({mode})" if r is None else
                   f"dispatch {did} ({mode}): no run, by {r.get('by')}" if not r.get("run_id") else
                   f"dispatch {did} ({mode}): run {r['run_id']} ({r.get('status')}, {began}), by {r.get('by')}")
    out += [f"pulled     {p.get('run_id')} ({p.get('status')}, log {'complete' if p.get('complete') else 'incomplete'})"
            f": {p.get('file')}" for p in st["pulled"]]
    out.append("decision   " + ("SPENT by a started real run" if st["spent"] else "not spent (only a started real run "
                                                                                   "spends it)"))
    if st["open"]:
        rid = next(iter(_made(ctx, st["open"], fresh=True)), "<run id>")
        out.append("upload, dispatch and pull refuse until it is reconciled, and send nothing. To stop the robot: the "
                   f"touchscreen, or {_stop('<robot IP>', rid)} (python -m flexbench robot status --host <robot IP> "
                   "shows the current run)")
    _say(ctx, *out, f"next       {_next(ctx)}")
    return 1 if st["open"] else 0


# ------------------------------------------------------------------ command line
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m flexbench.followup_run", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    d = argparse.ArgumentParser(add_help=False)
    d.add_argument("--dir", required=True, help="the campaign folder")
    net = argparse.ArgumentParser(add_help=False)
    net.add_argument("--host", required=True, help="robot IP address, or IP:PORT")
    net.add_argument("--port", type=int, default=robot.PORT, help=f"robot-server port (default {robot.PORT})")
    net.add_argument("--timeout", type=float, default=10.0, help="seconds to wait for each HTTP answer (default 10)")
    sub.add_parser("status", parents=[d], help="local only: uploads, dispatches, runs and the next command")
    s = sub.add_parser("upload", parents=[d, net], help="upload the engine-checked protocol and verify it")
    s.add_argument("--mode", type=str.lower, choices=robot.MODES, help="practice or real (required)")
    s.add_argument("--wait", type=float, default=600.0, help="seconds to wait for the robot's analysis (default 600)")
    s = sub.add_parser("dispatch", parents=[d, net], help="MOVES THE ROBOT: journal, then robot start once")
    s.add_argument("--mode", type=str.lower, choices=robot.MODES, help="practice or real (required)")
    s.add_argument("--offsets-from-run", required=True, metavar="LPC_RUN",
                   help="the run of this protocol on which Labware Position Check was done in the App")
    s.add_argument("--go", action="store_true", help="really start (required)")
    s.add_argument("--operator-ok", metavar="SHA12", help="the code on the deck sheet, once the deck matches it")
    s.add_argument("--note", help="3 or more words of your own: what you checked")
    s.add_argument("--expect-mount", choices=("left", "right"), help="real mode without a main run log: the mount")
    s.add_argument("--expect-lift-mm", type=float, help="real mode: the main run's lift, if not 0")
    s = sub.add_parser("reconcile", parents=[d, net], help="GET only: list the candidate runs; confirm one, or none")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--confirm-run", metavar="PREFIX", help=f"the first {PREFIX_MIN}+ characters of the run id")
    g.add_argument("--confirm-none", action="store_true", help="robot start made no run")
    sub.add_parser("pull", parents=[d, net], help="save the reconciled run's log into step-01/runs/")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "status":
            return status(a.dir)
        net_args = (a.dir, a.host, a.port, a.timeout)
        if a.cmd == "upload":
            return upload(*net_args, a.mode, a.wait)
        if a.cmd == "dispatch":
            return dispatch(*net_args, a.mode, a.go, a.offsets_from_run, a.operator_ok, a.note, a.expect_mount,
                            a.expect_lift_mm)
        if a.cmd == "reconcile":
            return reconcile(*net_args, a.confirm_run, a.confirm_none)
        return pull(*net_args)
    except Refusal as e:
        return refused(e)
    except KeyboardInterrupt:
        print(f"\ninterrupted. If robot start was sent, the dispatch stays OPEN: python -m flexbench.followup_run "
              f"status --dir {shlex.quote(a.dir)}, then reconcile.", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
