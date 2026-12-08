"""Fake Opentrons robot-server for offline tests and the demo, on 127.0.0.1 only: never a robot.

What it is: the routes robot.py upload, start and pull and followup_run use, shaped like the fake in
tests/test_robot.py ({data, links, meta}; JSON:API errors): GET /health (name FAKE_MARK), GET /instruments (the
analysis pipettes, for robot status), GET and POST /runs, GET /runs/<id> and /runs/<id>/commands, POST
/runs/<id>/actions, POST /protocols, GET /protocols/<id> and its analysis. Each request needs the Opentrons-Version
header and is recorded in .requests. Every upload gets the constructor's analysis (opentrons analyze output).
hold_play_s and drop_next_create lose an answer the way a network can; lpc_run, touchscreen and finish stand in for the
operator at the App and at the touchscreen.
What it is not: a motion or timing simulator (a started run shows the setup commands up to its first step comment,
a finished run every analysis command, all stamped with the real clock), and not a robot: followup_run reads
FAKE_MARK on /health as the fake, which only demo folders accept.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import email.parser
import email.policy
import json
import re
import threading
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .followup_io import FAKE_MARK
from .robot import TERMINAL, step_message


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def _err(eid: str, detail: str) -> dict:
    return {"errors": [{"id": eid, "title": eid, "detail": detail, "errorCode": "4000"}]}


def _data(body: bytes) -> dict:
    return json.loads(body or b"{}").get("data") or {}


class FakeFlex:
    """In-memory robot-server; serve() puts it on 127.0.0.1 and sets .host. Runs are kept oldest first."""

    def __init__(self, analysis: dict | None = None, serial: str = "FAKE-0001", max_runs: int = 20):
        self.analysis = analysis or {"labware": [], "runTimeParameters": [], "commands": [], "errors": []}
        self.serial, self.max_runs, self.host = serial, max_runs, ""
        self.lock, self.play_seen, self._release = threading.Lock(), threading.Event(), threading.Event()
        self.requests: list[dict] = []
        self.protocols: dict[str, dict] = {}
        self.runs: dict[str, dict] = {}
        self.commands: dict[str, list] = {}
        self.hold_play_s = 0.0              # the next play is applied, then its answer is held this long
        self.drop_next_create = False       # the next POST /runs makes the run, then closes with no answer
        self._by_content: dict[bytes, str] = {}
        self._n = {"run": 0, "proto": 0}

    def posts(self, prefix: str = "") -> list[dict]:
        return [r for r in self.requests if r["method"] == "POST" and r["path"].startswith(prefix)]

    # -------------------------------------------------- state
    def _id(self, kind: str) -> str:
        self._n[kind] += 1
        return f"fake-{kind}-{self._n[kind]:03d}-{uuid.uuid4().hex[:8]}"

    def _create(self, pid, offsets: list, values: dict) -> tuple[int, dict]:
        cur = next((r for r in self.runs.values() if r["current"]), None)
        if cur and cur["status"] not in ("idle", *TERMINAL):
            return 409, _err("RunAlreadyActive", f"Run {cur['id']} is active.")
        if pid not in self.protocols:
            return 404, _err("ProtocolNotFound", f"Protocol {pid} not found.")
        if cur:                             # robot-server: a current run never played is replaced and ends stopped
            cur["current"] = False
            if cur["status"] == "idle":
                cur.update(status="stopped", completedAt=_now())
        rid, t = self._id("run"), _now()
        params = [dict(p, value=values.get(p.get("variableName"), p.get("default")))
                  for p in self.analysis.get("runTimeParameters") or []]
        offs = [dict(o, id=f"{rid}-offset-{i}", createdAt=t) for i, o in enumerate(offsets)]
        self.runs[rid] = {"id": rid, "ok": True, "protocolId": pid, "status": "idle", "current": True, "createdAt": t,
                          "startedAt": None, "completedAt": None, "errors": [], "labware": [], "pipettes": [],
                          "labwareOffsets": offs, "runTimeParameters": params}
        self.commands[rid] = []
        while len(self.runs) > self.max_runs:           # the robot keeps the newest runs only
            self.commands.pop(self.runs.pop(next(iter(self.runs)))["id"], None)
        return 201, {"data": self.runs[rid], "links": {}}

    def _stamp(self, rid: str, cmds: list) -> list[dict]:
        return [{**{k: v for k, v in c.items() if k != "result"}, "id": f"{rid}-command-{i:04d}", "status": "succeeded",
                 "createdAt": _now(), "startedAt": _now(), "completedAt": _now(), "error": None}
                for i, c in enumerate(cmds)]

    def _start(self, run: dict) -> None:
        """Play: running; the first start loads the labware and shows the setup commands up to the first step."""
        run["status"] = "running"
        if not run["startedAt"]:
            cmds = self.analysis.get("commands") or []
            k = next((i + 1 for i, c in enumerate(cmds) if step_message(c)), len(cmds))
            run.update(startedAt=_now(), labware=[dict(lw) for lw in self.analysis.get("labware") or []])
            self.commands[run["id"]] = self._stamp(run["id"], cmds[:k])

    # -------------------------------------------------- routes
    def route(self, method: str, path: str, q: dict, body: bytes, headers) -> tuple:
        """(status, payload, after): after is None, a hold in seconds, or "drop" for no answer at all."""
        if (method, path) == ("GET", "/health"):
            return 200, {"name": FAKE_MARK, "robot_serial": self.serial, "robot_model": "OT-3 Standard",
                         "api_version": "fake", "fw_version": "fake", "system_version": "fake"}, None
        if (method, path) == ("GET", "/instruments"):         # robot status reads it (the sheet's interrupted step 2)
            pips = self.analysis.get("pipettes") or [{"pipetteName": "fake_pipette", "mount": "left"}]
            data = [{"mount": p.get("mount"), "instrumentType": "pipette", "instrumentName": p.get("pipetteName"),
                     "instrumentModel": "fake", "serialNumber": f"FAKE-P{i + 1:04d}",
                     "subsystem": f"pipette_{p.get('mount')}", "ok": True} for i, p in enumerate(pips)]
            return 200, {"data": data, "meta": {"cursor": 0, "totalLength": len(data)}}, None
        if (method, path) == ("GET", "/runs"):
            runs = list(self.runs.values())
            data, cur = runs[-int(q["pageLength"]):] if q.get("pageLength") else runs, [r for r in runs if r["current"]]
            return 200, {"data": data, "links": {"current": {"href": f"/runs/{cur[0]['id']}"}} if cur else {},
                         "meta": {"cursor": max(0, len(runs) - len(data)), "totalLength": len(runs)}}, None
        if (method, path) == ("POST", "/runs"):
            d = _data(body)
            status, payload = self._create(d.get("protocolId"), d.get("labwareOffsets") or [],
                                           d.get("runTimeParameterValues") or {})
            drop = status == 201 and self.drop_next_create
            self.drop_next_create = self.drop_next_create and not drop
            return status, payload, "drop" if drop else None
        m = re.fullmatch(r"/runs/([^/]+)(/commands|/actions)?", path)
        if m:
            run, tail = self.runs.get(m.group(1)), m.group(2)
            if run is None:
                return 404, _err("RunNotFound", f"Run {m.group(1)} not found."), None
            if (method, tail) == ("POST", "/actions"):
                return self._action(run, _data(body).get("actionType"))
            if (method, tail) == ("GET", "/commands"):
                cmds, n = self.commands[run["id"]], int(q.get("pageLength", 20))
                cur = max(0, min(int(q.get("cursor", len(cmds) - n)), len(cmds) - 1))   # clamped, as robot-server
                meta = {"cursor": cur, "totalLength": len(cmds)}
                return 200, {"data": cmds[cur:cur + n], "links": {}, "meta": meta}, None
            if (method, tail) == ("GET", None):
                return 200, {"data": run, "links": {}}, None
        if (method, path) == ("POST", "/protocols"):
            return (*self._upload(body, headers), None)
        m = re.fullmatch(r"/protocols/([^/]+)(?:/analyses/([^/]+))?", path)
        if m and method == "GET":
            p, aid = self.protocols.get(m.group(1)), m.group(2)
            if p is None or aid not in (None, p["analysisSummaries"][-1]["id"]):
                return 404, _err("ProtocolNotFound" if p is None else "AnalysisNotFound", f"{path} not found."), None
            if aid is None:
                return 200, {"data": p, "links": {"referencingRuns": []}}, None
            result = "not-ok" if self.analysis.get("errors") else "ok"
            return 200, {"data": {**self.analysis, "id": aid, "status": "completed", "result": result}}, None
        return 404, _err("RouteNotFound", f"{method} {path}"), None

    def _action(self, run: dict, act) -> tuple:
        if not run["current"] or run["status"] in TERMINAL:
            return 409, _err("RunStopped", f"Run {run['id']} is not the current run"), None
        if act not in ("play", "pause", "stop"):
            return 422, _err("InvalidRequest", f"actionType {act}"), None
        after = None
        if act == "play":
            self._start(run)
            self.play_seen.set()
            after, self.hold_play_s = self.hold_play_s or None, 0.0
        elif act == "pause":
            run["status"] = "paused"
        else:
            run.update(status="stopped", completedAt=_now())
        return 201, {"data": {"id": f"{run['id']}-action-{uuid.uuid4().hex[:8]}", "actionType": act}}, after

    def _upload(self, body: bytes, headers) -> tuple[int, dict]:
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        parts = [p for p in msg.iter_parts() if p.get_param("name", header="content-disposition") == "files"]
        if len(parts) != 1:
            return 422, _err("InvalidRequest", "one file in the 'files' field")
        name, data = parts[0].get_filename(), parts[0].get_payload(decode=True)
        if data in self._by_content:        # the same bytes: 200 and the same protocol, as robot-server
            return 200, {"data": self.protocols[self._by_content[data]]}
        pid = self._id("proto")
        title = re.search(rb'"protocolName":\s*("(?:[^"\\\r\n]|\\.)*")', data)
        self.protocols[pid] = {"id": pid, "createdAt": _now(), "files": [{"name": name, "role": "main"}],
                               "protocolType": "python", "robotType": "OT-3 Standard",
                               "metadata": {"protocolName": json.loads(title.group(1)) if title else name},
                               "analysisSummaries": [{"id": pid.replace("proto", "analysis"), "status": "completed"}]}
        self._by_content[data] = pid
        return 201, {"data": self.protocols[pid]}

    # -------------------------------------------------- HTTP
    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self._answer("GET")

            def do_POST(self):
                self._answer("POST")

            def _answer(self, method):
                url = urllib.parse.urlsplit(self.path)
                q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with fake.lock:
                    rec = {"method": method, "path": url.path, "query": q}
                    if method == "POST" and url.path.endswith("/actions"):
                        rec["action"] = _data(body).get("actionType")
                    fake.requests.append(rec)
                    if self.headers.get("Opentrons-Version"):
                        status, payload, after = fake.route(method, url.path, q, body, self.headers)
                    else:
                        status, payload, after = 422, _err("InvalidRequest", "Opentrons-Version header required"), None
                    raw = json.dumps(payload).encode()
                if after == "drop":         # the run exists; its answer never arrives
                    self.close_connection = True
                    return
                if after:                   # the robot acted; its answer comes too late for the client
                    fake._release.wait(after)
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:             # the client is gone (a broken pipe or a reset)
                    pass

        return Handler

    @contextlib.contextmanager
    def serve(self):
        """Serve on 127.0.0.1 at a free port from a daemon thread; .host is "127.0.0.1:<port>" inside the block."""
        self._release.clear()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        srv.daemon_threads, srv.block_on_close = True, False
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.host = f"127.0.0.1:{srv.server_address[1]}"
        try:
            yield self
        finally:
            self._release.set()             # a held answer goes out at once, to nobody
            srv.shutdown()
            srv.server_close()

    # -------------------------------------------------- the operator at the App and the touchscreen
    def lpc_run(self, protocol_id: str, params: dict | None = None) -> str:
        """Labware Position Check in the App: a run of the protocol with an offset for every labware on a deck slot
        (trash excepted) and the parameter defaults updated by params; never played. Returns its id."""
        slots = [(lw, lw["location"]["slotName"]) for lw in self.analysis.get("labware") or []
                 if (lw.get("location") or {}).get("slotName") and "trash" not in str(lw.get("loadName"))]
        offsets = [{"definitionUri": lw.get("definitionUri"), "location": {"slotName": s},
                    "locationSequence": [{"kind": "onAddressableArea", "addressableAreaName": s}],
                    "vector": {"x": 0.1, "y": -0.2, "z": 0.3}} for lw, s in slots]
        with self.lock:
            status, payload = self._create(protocol_id, offsets, dict(params or {}))
        if status != 201:
            raise RuntimeError(f"lpc_run: {payload['errors'][0]['detail']}")
        return payload["data"]["id"]

    def touchscreen(self, run_id: str, action: str) -> None:
        """"start" plays the current run; "cancel" stops it (a run never started keeps no startedAt)."""
        with self.lock:
            run = self.runs[run_id]
            if action not in ("start", "cancel") or not run["current"] or run["status"] in TERMINAL:
                raise ValueError(f"touchscreen {action}: run {run_id} is {run['status']}, current {run['current']}")
            if action == "start":
                self._start(run)
            else:
                run.update(status="stopped", completedAt=_now())

    def finish(self, run_id: str, status: str = "succeeded") -> None:
        """The run ends: its commands are every analysis command, stamped with the clock and succeeded."""
        with self.lock:
            run = self.runs[run_id]
            self._start(run)
            self.commands[run_id] = self._stamp(run_id, self.analysis.get("commands") or [])
            run.update(status=status, completedAt=_now())
