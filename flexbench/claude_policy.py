"""Claude Opus 5.5 as a benchmark policy: one case packet in, one decision out.

    python -m flexbench.claude_policy [--model claude-opus-5-5] [--dry-run] [--max-tokens N]
    python -m flexbench bench --model "opus-5.5=.venv/bin/python -m flexbench.claude_policy"

The packet arrives as JSON on stdin (the contract of policies.external). The last
line of stdout is one JSON decision with the fields score.score reads (call,
suspect_wells, exclude_wells, next, rationale) plus model (the model that
answered), latency_s (wall time of the API exchange, retries and waits included),
cost_usd, input_tokens (cached prompt tokens included) and output_tokens (thinking
included). Any failure prints a decision with call "invalid" and the reason in
rationale. A packet with a key named hidden, truth(s), affected or is_fault at any
depth is refused before a request is built. The API key is read from
ANTHROPIC_API_KEY and is never printed or logged.

One Messages API request through urllib (no SDK), retried as below. The settings follow
the claude-api skill reference (model table cached 2026-11-03), which mirrors the
public pages under https://platform.claude.com/docs/en/ (api/messages/create,
api/versioning, build-with-claude/effort, build-with-claude/structured-outputs,
api/errors, about-claude/pricing):
- model "claude-opus-5-5"; headers x-api-key, anthropic-version 2026-10-21 and
  content-type application/json.
- thinking {"type": "adaptive"}: always on for this model ("disabled" and
  budget_tokens return 400). Effort is the only depth control. The model's
  default is "medium"; this policy sends "high" (--effort to change).
- no temperature, top_p or top_k: this model and API version reject all three
  (400), so answers are not deterministic. Repeat a case to see the spread.
- output_config.format (json_schema) holds the reply to DECISION_SCHEMA. The same
  schema is written in the prompt, and the reply is validated here anyway. The
  first request with a new schema pays a one-time compile delay (cached 24 h).
- price per million tokens for claude-opus-5-5: input $4, output $20 (thinking
  tokens bill as output), cache read $0.20, cache write $5 (5 min) or $8 (1 h).
- retries: at most 2, only on HTTP 429 or 5xx, with backoff (the API's
  retry-after when sent, at most 60 s, else 2 s then 4 s). Network errors and
  timeouts are not retried. Everything fits in --timeout seconds (default 540),
  under the 600 s bench.run gives each command.
- no server-side fallback by default: a benchmark row must be answered by the
  model it names. --fallback opts in (beta server-side-fallback-2026-07-01,
  fallbacks "default"). The decision's model field is read from the response
  (the model that answered); with no response it is the requested model.
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_MAX_TOKENS = 16000      # one non-streaming request; thinking and reply share this cap
DEFAULT_EFFORT = "high"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_RETRIES = 2
DEFAULT_TIMEOUT_S = 540.0       # all attempts together; bench.run stops the command at 600 s
FALLBACK_BETA = "server-side-fallback-2026-07-01"
CALLS = ("genuine", "handling_error")

# USD per million tokens. Cache writes cost 1.25x input (5 min TTL) or 2x (1 h TTL).
PRICES_PER_MTOK = {
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20,
                        "cache_write_5m": 5.00, "cache_write_1h": 8.00},
}

# keys only the hidden answer carries (cases.make_case); a packet holding any is refused
FORBIDDEN_KEYS = ("hidden", "truth", "truths", "affected", "is_fault")

SYSTEM_PROMPT = """\
You review one simulated run of a cell-based GPCR assay that an Opentrons Flex liquid handler \
prepared. The focal compound's dose response looks unexpected. Decide, from the case packet alone, \
whether that response is genuine or was caused by a liquid-handling error.

The case packet is JSON. It holds the plate map (compound, series, column and final concentration of \
every assay well), the expected and the camera-measured volume of each well on the assay plate and \
the dilution plate, a summary of the robot's run log, the plate reader export, and the derived \
responses with curve fits. Its layout field explains how the plates are laid out.

Answer three things:
1. call: "handling_error" if a liquid-handling error caused the unexpected response, otherwise \
"genuine".
2. suspect_wells: the assay-plate wells whose readings the error changed (an empty list when the call \
is genuine). exclude_wells: the wells to leave out when the focal compound's curve is refit (often the \
same wells).
3. next: the one extra experiment that would be most informative. The budget is exactly one \
experiment: repeat one assay-plate well with a fresh preparation at that well's concentration, \
written {"type": "repeat", "well": "B11"}, or test the focal compound at one new final concentration \
in uM, written {"type": "new_concentration", "final_uM": 30.0}. Write {"type": "none"} only if no \
extra experiment would help.

The focal compound's curve is then refit without your excluded wells and with the result of your \
extra experiment. Use well names exactly as the plate map writes them. Give a short rationale (one or \
two sentences) that names the evidence. Reply with a single JSON object that matches the schema given \
after the packet, and nothing else."""

_WELLS = {"type": "array", "items": {"type": "string"}}


def _next_option(kind: str, **fields) -> dict:
    props = {"type": {"type": "string", "enum": [kind]}, **fields}
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "call": {"type": "string", "enum": list(CALLS)},
        "suspect_wells": _WELLS,
        "exclude_wells": _WELLS,
        "next": {"anyOf": [_next_option("repeat", well={"type": "string"}),
                           _next_option("new_concentration", final_uM={"type": "number"}),
                           _next_option("none")]},
        "rationale": {"type": "string"},
    },
    "required": ["call", "suspect_wells", "exclude_wells", "next", "rationale"],
    "additionalProperties": False,
}
SCHEMA_TEXT = json.dumps(DECISION_SCHEMA, indent=1)


class PolicyError(Exception):
    """A failure that becomes a decision with call "invalid". Messages carry no secrets."""


class HiddenFieldError(PolicyError):
    """The packet carries a key that only the hidden answer should have."""


# ----------------------------------------------------------------------------- request

def hidden_keys(obj, path: str = "packet") -> list[str]:
    """Paths of every key named like the hidden answer, at any depth."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}"
            if str(k).strip().lower() in FORBIDDEN_KEYS:
                out.append(p)
            out.extend(hidden_keys(v, p))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            out.extend(hidden_keys(v, f"{path}[{i}]"))
    return out


def assert_no_hidden(packet) -> None:
    """Refuse a packet that is not a JSON object or holds hidden, truth, affected or is_fault."""
    if not isinstance(packet, dict):
        raise PolicyError("the packet is not a JSON object; nothing sent")
    bad = hidden_keys(packet)
    if bad:
        raise HiddenFieldError("the packet carries hidden-answer keys, nothing sent: " + ", ".join(bad[:8]))


def user_text(packet: dict) -> str:
    """The packet as JSON, then the exact decision schema."""
    return ("Case packet (JSON):\n" + json.dumps(packet, separators=(",", ":"))
            + "\n\nReply with one JSON object and nothing else. It must match this JSON schema exactly:\n"
            + SCHEMA_TEXT)


def build_request(packet: dict, model: str = DEFAULT_MODEL, max_tokens: int = DEFAULT_MAX_TOKENS,
                  effort: str = DEFAULT_EFFORT, fallback: bool = False) -> dict:
    """Messages API body. The packet is checked first, so hidden keys never leave."""
    assert_no_hidden(packet)
    body = {
        "model": model,
        "max_tokens": int(max_tokens),
        # no cache_control: the fixed prompt (~440 tokens) is under the 512-token cache minimum
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_text(packet)}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": DECISION_SCHEMA}},
    }
    if fallback:
        body["fallbacks"] = "default"
    return body


def request_headers(api_key: str, fallback: bool = False) -> dict:
    h = {"content-type": "application/json", "x-api-key": api_key, "anthropic-version": API_VERSION}
    if fallback:
        h["anthropic-beta"] = FALLBACK_BETA
    return h


# ----------------------------------------------------------------------------- transport

def _retry_wait(attempt: int, retry_after) -> float:
    """Seconds before retry number `attempt` (1-based): retry-after if sent (at most 60), else 2, 4."""
    if retry_after is not None:
        try:
            return min(max(float(retry_after), 0.0), 60.0)
        except (TypeError, ValueError):
            pass
    return 2.0 * 2 ** (attempt - 1)


def _error_text(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read(4000) or b""
    except Exception:  # noqa: BLE001
        raw = b""
    try:
        err = json.loads(raw)["error"]
        return f"{err.get('type', 'error')}: {err.get('message', '')}".strip()
    except Exception:  # noqa: BLE001
        return raw.decode("utf-8", "replace")[:200].strip() or (e.reason or "")


def call_api(body: dict, api_key: str, *, fallback: bool = False, retries: int = MAX_RETRIES,
             timeout_s: float = DEFAULT_TIMEOUT_S, sleep=time.sleep, url: str = API_URL) -> tuple[dict, int]:
    """POST the body; retry at most `retries` times, only on 429 or 5xx. Returns (response, attempts)."""
    data = json.dumps(body).encode("utf-8")
    t0 = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        left = timeout_s - (time.monotonic() - t0)
        if left < 1.0:
            raise PolicyError(f"no time left for attempt {attempt} ({timeout_s:g} s budget)")
        req = urllib.request.Request(url, data=data, headers=request_headers(api_key, fallback), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=left) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            msg = f"HTTP {e.code} {_error_text(e)}"
            if (e.code == 429 or 500 <= e.code <= 599) and attempt <= retries:
                wait = _retry_wait(attempt, e.headers.get("retry-after") if e.headers else None)
                if wait < timeout_s - (time.monotonic() - t0) - 1.0:
                    sleep(wait)
                    continue
            raise PolicyError(msg + (f" (after {attempt} attempts)" if attempt > 1 else "")) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            raise PolicyError(f"network error: {type(e).__name__}: {getattr(e, 'reason', e)}") from None
        try:
            return json.loads(raw), attempt
        except ValueError:
            raise PolicyError("the API response body is not JSON") from None


# ----------------------------------------------------------------------------- response

def cost_usd(usage: dict, model: str = DEFAULT_MODEL) -> float | None:
    """Dollars for one response from its usage block; None for a model without a price here."""
    p = PRICES_PER_MTOK.get(model)
    if p is None:
        return None
    u = usage or {}
    cc = u.get("cache_creation") or {}
    w5, w1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:                    # no TTL breakdown: count every write as 5 min
        w5, w1 = u.get("cache_creation_input_tokens"), 0
    total = ((u.get("input_tokens") or 0) * p["input"] + (u.get("output_tokens") or 0) * p["output"]
             + (u.get("cache_read_input_tokens") or 0) * p["cache_read"]
             + (w5 or 0) * p["cache_write_5m"] + (w1 or 0) * p["cache_write_1h"])
    return round(total / 1e6, 6)


def usage_meta(resp: dict, requested_model: str) -> dict:
    """Model that answered, token counts and cost. input_tokens counts cached prompt tokens too."""
    served = resp.get("model") or requested_model
    usage = resp.get("usage") or {}
    ints = {k: v for k, v in usage.items() if isinstance(v, int) and not isinstance(v, bool)}
    out = {"model": served,
           "input_tokens": sum(ints.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                         "cache_read_input_tokens")),
           "output_tokens": ints.get("output_tokens", 0),
           "cost_usd": cost_usd(usage, served), "stop_reason": resp.get("stop_reason"), "usage": ints}
    thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
    if isinstance(thinking, int):
        out["thinking_tokens"] = thinking
    return out


def _last_json_object(text: str):
    """The last top-level JSON object inside text (tolerates prose or code fences around it)."""
    dec, i, last = json.JSONDecoder(), 0, None
    while True:
        i = text.find("{", i)
        if i < 0:
            return last
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            last = obj
        i = end


def _is_number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def validate_decision(obj) -> dict:
    """The five scored fields, in the shapes score.score reads; PolicyError otherwise."""
    if not isinstance(obj, dict):
        raise PolicyError("the decision is not a JSON object")
    call = obj.get("call")
    if call not in CALLS:
        raise PolicyError(f"call must be 'genuine' or 'handling_error', got {call!r}"[:200])
    wells = {}
    for k in ("suspect_wells", "exclude_wells"):
        v = obj.get(k) or []
        if not isinstance(v, list) or not all(isinstance(w, str) for w in v):
            raise PolicyError(f"{k} must be a list of well names")
        wells[k] = list(dict.fromkeys(w.strip().upper() for w in v if w.strip()))
    nxt = obj.get("next")
    kind = nxt.get("type") if isinstance(nxt, dict) else None
    if kind == "repeat" and isinstance(nxt.get("well"), str) and nxt["well"].strip():
        nxt = {"type": "repeat", "well": nxt["well"].strip().upper()}
    elif kind == "new_concentration" and _is_number(nxt.get("final_uM")):
        nxt = {"type": "new_concentration", "final_uM": float(nxt["final_uM"])}
    elif kind == "none":
        nxt = {"type": "none"}
    else:
        raise PolicyError(f"next must be a repeat, new_concentration or none object, got {nxt!r}"[:200])
    why = obj.get("rationale", "")
    return {"call": call, **wells, "next": nxt, "rationale": why if isinstance(why, str) else json.dumps(why)}


def parse_response(resp: dict) -> dict:
    """The decision inside a Messages API response, validated; PolicyError otherwise."""
    stop = resp.get("stop_reason")
    if stop == "refusal":
        category = (resp.get("stop_details") or {}).get("category")
        raise PolicyError(f"the model declined (stop_reason refusal, category {category})")
    text = "".join(b.get("text") or "" for b in resp.get("content") or []
                   if isinstance(b, dict) and b.get("type") == "text").strip()
    if not text:
        raise PolicyError(f"no text in the reply (stop_reason {stop})")
    try:
        obj = json.loads(text)
    except ValueError:
        obj = _last_json_object(text)
        if obj is None:
            hint = "; raise --max-tokens" if stop == "max_tokens" else ""
            raise PolicyError(f"the reply is not JSON (stop_reason {stop}{hint}): {text[:160]!r}") from None
    return validate_decision(obj)


# ----------------------------------------------------------------------------- policy

_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


def _scrub(text: str, api_key: str | None) -> str:
    """One line, at most 400 characters, with the key (or anything shaped like a key) removed."""
    if api_key:
        text = text.replace(api_key, "<redacted>")
    return " ".join(_KEY_RE.sub("<redacted>", text).split())[:400]


def invalid(rationale: str, **meta) -> dict:
    """The decision printed on any failure."""
    return {"call": "invalid", "suspect_wells": [], "exclude_wells": [], "next": {"type": "none"},
            "rationale": rationale, **meta}


def _meta(model: str, effort: str) -> dict:
    return {"model": model, "latency_s": 0.0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
            "effort": effort}


def decide(packet, api_key: str | None, *, model: str = DEFAULT_MODEL, max_tokens: int = DEFAULT_MAX_TOKENS,
           effort: str = DEFAULT_EFFORT, fallback: bool = False, timeout_s: float = DEFAULT_TIMEOUT_S,
           sleep=time.sleep) -> dict:
    """Ask the model for one decision. Policy failures come back as call "invalid", never raised."""
    t0 = time.monotonic()
    meta = _meta(model, effort)
    try:
        body = build_request(packet, model, max_tokens, effort, fallback)
        if not api_key:
            raise PolicyError("ANTHROPIC_API_KEY is not set; no request sent")
        resp, attempts = call_api(body, api_key, fallback=fallback, timeout_s=timeout_s, sleep=sleep)
        meta.update(usage_meta(resp, model), attempts=attempts)   # billed even if the reply is unusable
        meta["latency_s"] = round(time.monotonic() - t0, 2)
        return {**parse_response(resp), **meta}
    except PolicyError as e:
        meta["latency_s"] = round(time.monotonic() - t0, 2)
        return invalid(_scrub(str(e), api_key), **meta)


def _emit(d: dict) -> int:
    print(json.dumps(d))
    return 0 if d.get("call") in CALLS else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m flexbench.claude_policy",
                                 description="Read a case packet on stdin; print one decision as JSON.")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"model id (default {DEFAULT_MODEL})")
    ap.add_argument("--dry-run", action="store_true",
                    help="send nothing: write the request (key redacted) to stderr, print a 'dry run' decision")
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS,
                    help=f"cap on thinking plus reply tokens (default {DEFAULT_MAX_TOKENS})")
    ap.add_argument("--effort", choices=EFFORTS, default=DEFAULT_EFFORT,
                    help=f"output_config.effort (default {DEFAULT_EFFORT}; the model's own default is medium)")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                    help=f"seconds for all attempts together (default {DEFAULT_TIMEOUT_S:g})")
    ap.add_argument("--fallback", action="store_true",
                    help="opt in to server-side fallback models (off: every answer comes from --model)")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        if not e.code:
            return 0                                  # --help
        return _emit(invalid("bad command line (see stderr)", **_meta(DEFAULT_MODEL, DEFAULT_EFFORT)))
    meta = _meta(a.model, a.effort)
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip() or None
    try:
        if a.max_tokens < 1 or not a.timeout > 0:
            raise PolicyError("--max-tokens and --timeout must be positive")
        try:
            packet = json.loads(sys.stdin.read())
        except ValueError as e:
            raise PolicyError(f"could not read a JSON packet on stdin: {e}") from None
        if a.dry_run:
            body = build_request(packet, a.model, a.max_tokens, a.effort, a.fallback)
            shown = request_headers("<redacted>" if key else "<not set>", a.fallback)
            sys.stderr.write(json.dumps({"dry_run": True, "url": API_URL, "headers": shown, "body": body},
                                        indent=1) + "\n")
            _emit(invalid("dry run", **meta))
            return 0
        return _emit(decide(packet, key, model=a.model, max_tokens=a.max_tokens, effort=a.effort,
                            fallback=a.fallback, timeout_s=a.timeout))
    except PolicyError as e:
        return _emit(invalid(_scrub(str(e), key), **meta))
    except Exception as e:  # noqa: BLE001  the bench needs a decision line whatever happens
        return _emit(invalid(_scrub(f"internal error: {type(e).__name__}: {e}", key), **meta))


if __name__ == "__main__":
    sys.exit(main())
