#!/usr/bin/env python3
"""Counts this machine's coding-agent tokens per day, agent and model, and writes them to
site/data/hosts/<key>.json. Standard library only (Python 3.9 or later); it reads agent transcripts
and never changes them.

It follows T3 Code's usage reader (apps/server/src/usage in pingdotgg/t3code): the same transcript
locations, the same deduplication of copied records, and the same day boundaries. It records tokens
and not dollars. Each bucket keeps its tokens split by what decides the price of a request (rate
name, speed tier, prompt-size band, a cost the agent reported itself), and merge-usage.mjs prices
them with LiteLLM's table when the page is built.

The file holds no paths, hostnames or session ids. Days before the scan keep what the file already
says, so history survives an agent pruning its old transcripts.

    python3 collect.py                 # rescan from two days before the file's last day
    python3 collect.py --since 2026-11-01
    python3 collect.py --since all     # every transcript on disk
"""

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

# Fed over ssh on stdin (collect.py --remote), the script has no file of its own.
HERE = os.path.dirname(os.path.abspath(globals().get("__file__", "collect.py")))
HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "ai-usage")
# T3 Code's own state folder, where it keeps Antigravity profiles and sampled Codex usage.
T3_STATE = os.environ.get("T3_STATE_DIR") or os.path.join(HOME, ".t3", "userdata")

MTIME_SLACK_MS = 36 * 3600 * 1000  # T3's slack between a file's mtime and its records' days
RESCAN_DAYS = 2
# Prompt-size band edges, in thousands of tokens: every context-tier threshold in LiteLLM's table.
# A request is put in the highest band its prompt (per model call) is above; merge-usage.mjs warns
# when LiteLLM adds a threshold that is not one of these.
BAND_EDGES = (32, 100, 128, 200, 256, 272, 512, 1000)
MAX_DATE_MS = 8.64e15


# ---------------------------------------------------------------- records

class Rec:
    """One billed model request, as T3's UsageRecord."""

    __slots__ = ("provider", "ts", "model", "rate", "sid", "t", "c1h", "rep", "speed", "calls", "key")

    def __init__(self, provider, ts, model, sid, t, rep=None, speed="standard", key=None,
                 rate=None, c1h=0, calls=0):
        self.provider = provider
        self.ts = ts  # epoch milliseconds
        self.model = model
        self.rate = rate  # T3's rateModel: the rate-table name when it differs from model
        self.sid = sid
        self.t = t  # [uncachedInput, cachedInput, cacheCreation, output, reasoning]
        self.c1h = c1h  # part of cacheCreation written with a 1-hour TTL
        self.rep = rep  # cost the agent reported, or None
        self.speed = speed
        self.calls = calls  # model calls summed into this record; 0 means not given
        self.key = key  # dedupe key, or None

    def copy(self, **changes):
        r = Rec.__new__(Rec)
        for name in Rec.__slots__:
            setattr(r, name, changes.get(name, getattr(self, name)))
        return r


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def token_count(v):
    return int(v) if is_num(v) and math.isfinite(v) and v > 0 else 0


def finite(v):
    return is_num(v) and math.isfinite(v)


def total_tokens(t):
    return t[0] + t[1] + t[2] + t[3]


_ISO = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.(\d+))?)?)?\s*(Z|[+-]\d\d:?\d\d)?$")


def parse_ts(v):
    """Date.parse for the ISO timestamps transcripts carry; None when unparseable."""
    if not isinstance(v, str):
        return None
    m = _ISO.match(v.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, frac, zone = m.groups()
    try:
        base = dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0))
    except ValueError:
        return None
    ms = int((frac or "0")[:3].ljust(3, "0"))
    if zone is None and h is not None:
        stamp = base.timestamp()  # a date-time without offset is local time, as in JavaScript
    else:
        off = 0
        if zone and zone != "Z":
            sign = -1 if zone[0] == "-" else 1
            digits = zone[1:].replace(":", "")
            off = sign * (int(digits[:2]) * 60 + int(digits[2:]))
        stamp = (base - dt.datetime(1970, 1, 1)).total_seconds() - off * 60
    return stamp * 1000 + ms


def loads(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def obj(v):
    return v if isinstance(v, dict) else None


# ---------------------------------------------------------------- Claude Code

def _claude_totals(usage):
    out = token_count(usage.get("output_tokens"))
    details = usage.get("output_tokens_details")
    thinking = token_count(details.get("thinking_tokens")) if isinstance(details, dict) and is_num(details.get("thinking_tokens")) else 0
    return [token_count(usage.get("input_tokens")), token_count(usage.get("cache_read_input_tokens")),
            token_count(usage.get("cache_creation_input_tokens")), out, min(out, thinking)]


def _claude_c1h(usage):
    split = usage.get("cache_creation")
    return token_count(split.get("ephemeral_1h_input_tokens")) if isinstance(split, dict) else 0


def parse_claude(o, _state):
    if not isinstance(o, dict) or o.get("type") != "assistant":
        return ()
    msg = obj(o.get("message"))
    if msg is None:
        return ()
    usage = obj(msg.get("usage"))
    if usage is None:
        return ()
    ts = parse_ts(o.get("timestamp"))
    if ts is None:
        return ()
    model = msg.get("model") if isinstance(msg.get("model"), str) else ""
    if not model or model == "<synthetic>":
        return ()
    mid = msg.get("id") if isinstance(msg.get("id"), str) else None
    rid = o.get("requestId") if isinstance(o.get("requestId"), str) else None
    key = None if mid is None and rid is None else "%s:%s" % (mid or "", rid or "")
    cost = o.get("costUSD")
    sid = o.get("sessionId") if isinstance(o.get("sessionId"), str) else ""
    speed = "fast" if usage.get("speed") == "fast" else "standard"
    out = [Rec("claude", ts, model, sid, _claude_totals(usage), cost if finite(cost) else None,
               speed, key, c1h=_claude_c1h(usage))]
    iterations = usage.get("iterations")
    for i, it in enumerate(iterations if isinstance(iterations, list) else ()):
        if not isinstance(it, dict) or it.get("type") != "advisor_message":
            continue
        am = it.get("model") if isinstance(it.get("model"), str) else ""
        if not am or am == "<synthetic>":
            continue
        out.append(Rec("claude", ts, am, sid, _claude_totals(it), None, speed,
                       None if key is None else "%s:advisor:%d" % (key, i), c1h=_claude_c1h(it)))
    return out


# ---------------------------------------------------------------- Codex

CODEX_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                "output_tokens", "reasoning_output_tokens", "total_tokens")


def _int(v):
    return is_num(v) and math.isfinite(v) and float(v).is_integer() and v >= 0


def codex_usage(v):
    """readCodexTokenUsage: a tuple in CODEX_FIELDS order, or None when invalid."""
    if not isinstance(v, dict):
        return None
    inp, out = v.get("input_tokens"), v.get("output_tokens")
    if not is_num(inp) or not is_num(out):
        return None
    u = (inp,
         v["cached_input_tokens"] if "cached_input_tokens" in v else 0,
         v["cache_write_input_tokens"] if "cache_write_input_tokens" in v else 0,
         out,
         v["reasoning_output_tokens"] if "reasoning_output_tokens" in v else 0,
         v["total_tokens"] if "total_tokens" in v else inp + out)
    if not all(_int(x) for x in u):
        return None
    if u[1] + u[2] <= u[0] and u[4] <= u[3] and u[5] >= u[0] + u[3]:
        return u
    return None


def _add(a, b):
    return codex_usage(dict(zip(CODEX_FIELDS, ((a[i] if a else 0) + b[i] for i in range(6)))))


def _sub(a, b):
    return codex_usage(dict(zip(CODEX_FIELDS, (a[i] - b[i] for i in range(6)))))


def codex_state():
    return {"model": "", "speed": "standard", "sessionId": "", "lastUsageSignature": None,
            "lastCumulativeUsage": None, "malformedRecords": 0, "sawSessionMeta": False,
            "modelProvider": "", "turnId": "", "sawThreadSettings": False,
            "suppressingForkCopies": False, "forkCopyAnchorMs": 0}


def _date_baseline(s, ts):
    prev = s.get("latestCumulativeAtMs")
    s["latestCumulativeAtMs"] = max(ts if prev is None else prev, ts)


def _rebase(s, cum, ts):
    s["lastCumulativeUsage"] = cum
    _date_baseline(s, ts)
    s.pop("unreportedRequests", None)
    if cum[0] + cum[3] == 0:
        s.pop("sequenceStartSignature", None)


def _unreported(prev, cum, last, pending):
    if prev is None or pending is None or any(
            cum[i] - prev[i] != sum(r["usage"][i] for r in pending) for i in range(6)):
        return None
    final = pending[-1]
    rem = _sub(final["usage"], last)
    if rem is None:
        return None
    out = pending[:-1] + [dict(final, usage=rem)]
    return [r for r in out if r["usage"][0] + r["usage"][3] > 0]


def _discarded(pending, last):
    if not pending:
        return 0
    return len(pending) - (1 if tuple(pending[-1]["usage"]) == tuple(last) else 0)


def _speed(tier):
    if tier in ("priority", "fast"):
        return "fast"
    return "ultrafast" if tier == "ultrafast" else "standard"


def _forked(payload):
    if isinstance(payload.get("forked_from_id"), str):
        return True
    src = obj(payload.get("source")) or {}
    sub = obj(src.get("subagent")) or {}
    spawn = obj(sub.get("thread_spawn")) or {}
    return isinstance(spawn.get("parent_thread_id"), str)


def _fork_copy(s, ts):
    if not s["suppressingForkCopies"]:
        return False
    if ts - s["forkCopyAnchorMs"] < 1000:
        s["forkCopyAnchorMs"] = ts
        return True
    s["suppressingForkCopies"] = False
    s["lastUsageSignature"] = None
    return False


def _malformed(s, ts, n=1):
    s["malformedRecords"] += n


def _attr(s, ts):
    return {"timestampMs": ts, "model": s["model"], "turnId": s["turnId"], "speed": s["speed"],
            "sawThreadSettings": s["sawThreadSettings"]}


def _codex_rec(s, u, a):
    # Codex reports input_tokens inclusive of the cached portion.
    t = [int(u[0] - u[1] - u[2]), int(u[1]), int(u[2]), int(u[3]), int(u[4])]
    return Rec("codex", a["timestampMs"], a["model"], s["sessionId"], t, None, a["speed"], None)


def parse_codex(o, s):
    if not isinstance(o, dict):
        return ()
    p = obj(o.get("payload"))
    if p is None:
        return ()
    rtype, ptype = o.get("type"), p.get("type")

    if rtype == "session_meta":
        if s["sawSessionMeta"]:
            return ()
        s["sawSessionMeta"] = True
        sid = p["id"] if "id" in p and p["id"] is not None else p.get("session_id")
        if isinstance(sid, str):
            s["sessionId"] = sid
        if isinstance(p.get("model_provider"), str):
            s["modelProvider"] = p["model_provider"]
        mts = parse_ts(o.get("timestamp"))
        if mts is not None and _forked(p):
            s["suppressingForkCopies"] = True
            s["forkCopyAnchorMs"] = mts
        return ()

    if rtype == "turn_context":
        s["requestLedgerActive"] = False
        if isinstance(p.get("model"), str):
            s["model"] = p["model"]
        s["turnId"] = p["turn_id"] if isinstance(p.get("turn_id"), str) and isinstance(p.get("model"), str) and p["model"] else ""
        return ()

    if rtype == "token_usage_record":
        ts = parse_ts(o.get("timestamp"))
        u = codex_usage(p.get("usage"))
        if ts is None or u is None or not s["model"]:
            return ()
        if _fork_copy(s, ts):
            return ()
        rid = p.get("response_id")
        if isinstance(rid, str) and rid:
            pending = s.get("unreportedRequests") or []
            s["requestLedgerActive"] = True
            for r in pending:
                s["lastCumulativeUsage"] = _add(s["lastCumulativeUsage"], r["usage"])
            s["lastCumulativeUsage"] = _add(s["lastCumulativeUsage"], u)
            _date_baseline(s, ts)
            s.pop("unreportedRequests", None)
            out = [_codex_rec(s, r["usage"], r) for r in pending]
            rec = _codex_rec(s, u, _attr(s, ts))
            rec.key = ("codex", s["sessionId"], rid)
            return out + [rec]
        s["requestLedgerActive"] = False
        s.setdefault("unreportedRequests", []).append(dict(_attr(s, ts), usage=u))
        return ()

    if ptype == "thread_settings_applied":
        s["sawThreadSettings"] = True
        settings = obj(p.get("thread_settings"))
        if settings is not None:
            s["speed"] = _speed(settings.get("service_tier"))
        return ()

    if ptype != "token_count":
        return ()
    info = obj(p.get("info"))
    if info is None:
        return ()
    ts = parse_ts(o.get("timestamp"))
    if ts is None or not s["model"]:
        return ()
    last = codex_usage(info.get("last_token_usage"))
    raw_cum = info.get("total_token_usage")
    has_cum = raw_cum is not None
    cum = codex_usage(raw_cum) if has_cum else None

    if _fork_copy(s, ts):
        sig = None if last is None else last
        if cum is not None:
            _rebase(s, cum, ts)
        elif not has_cum and last is not None and sig != s["lastUsageSignature"]:
            s["lastCumulativeUsage"] = _add(s["lastCumulativeUsage"], last)
            _date_baseline(s, ts)
        s["lastUsageSignature"] = sig
        return ()

    if s.get("requestLedgerActive"):
        if cum is not None:
            _rebase(s, cum, ts)
        return ()

    prev = s["lastCumulativeUsage"]
    latest = s.get("latestCumulativeAtMs")
    pending = s.get("unreportedRequests")
    if cum is not None:
        _rebase(s, cum, ts)
    if last is None or (has_cum and cum is None):
        _malformed(s, ts)
        return ()
    if last[0] + last[3] == 0:
        s["lastUsageSignature"] = None
        return ()
    if cum is not None and prev is not None and all(cum[i] == prev[i] for i in range(6)):
        return ()
    if last[5] != last[0] + last[3]:
        _malformed(s, ts)
        return ()

    sig = last
    unreported = []
    if cum is not None:
        restarted = all(cum[i] == last[i] for i in range(6))
        seq_start = (ts, last)
        if restarted and seq_start == s.get("sequenceStartSignature"):
            s["lastCumulativeUsage"] = prev
            if latest is None:
                s.pop("latestCumulativeAtMs", None)
            return ()
        lowered = prev is not None and any(cum[i] < prev[i] for i in range(6))
        rewound = lowered and latest is not None and ts > latest
        if prev is None or rewound:
            reconciled = _sub(cum, last) is not None
        else:
            reconciled = all(cum[i] - prev[i] == last[i] for i in range(6))
        if not restarted and not reconciled:
            bridged = _unreported(prev, cum, last, pending)
            if bridged is None:
                replayed = latest is not None and (
                    ts < latest or (ts == latest and lowered and cum[0] + cum[3] > 0))
                if replayed:
                    s["lastCumulativeUsage"] = prev
                    if pending is not None:
                        s["unreportedRequests"] = pending
                _malformed(s, ts)
                return ()
            unreported = bridged
        elif not restarted and rewound:
            _malformed(s, ts, _discarded(pending, last))
        if restarted:
            s["sequenceStartSignature"] = seq_start
    else:
        if sig == s["lastUsageSignature"]:
            return ()
        adv = _add(prev, last)
        if adv is None:
            _malformed(s, ts)
            return ()
        s["lastCumulativeUsage"] = adv
        _date_baseline(s, ts)
    s["lastUsageSignature"] = sig
    return [_codex_rec(s, r["usage"], r) for r in unreported] + [_codex_rec(s, last, _attr(s, ts))]


# ---------------------------------------------------------------- Grok Build

def _grok_totals(r):
    if not isinstance(r, dict):
        return None
    ticks = r.get("costUsdTicks")
    return {"in": token_count(r.get("inputTokens")), "out": token_count(r.get("outputTokens")),
            "cr": token_count(r.get("cachedReadTokens")), "cw": token_count(r.get("cacheCreationTokens")),
            "rs": token_count(r.get("reasoningTokens")), "calls": token_count(r.get("modelCalls")),
            "ticks": ticks if finite(ticks) and ticks >= 0 else None}


def _grok_usage(g):
    # Grok reports inputTokens inclusive of the cached portion, as Codex does.
    return [max(0, g["in"] - g["cr"] - g["cw"]), g["cr"], g["cw"], g["out"], min(g["out"], g["rs"])]


def _usd(ticks):
    return None if ticks is None else ticks / 10_000_000_000


def parse_grok(o, _state):
    if not isinstance(o, dict):
        return ()
    params = obj(o.get("params"))
    if params is None:
        return ()
    upd = obj(params.get("update"))
    if upd is None or upd.get("sessionUpdate") != "turn_completed":
        return ()
    usage = obj(upd.get("usage"))
    if usage is None:
        return ()
    sid = params.get("sessionId") if isinstance(params.get("sessionId"), str) else ""
    prompt = upd.get("prompt_id") if isinstance(upd.get("prompt_id"), str) else None
    ts = None
    meta = params.get("_meta")
    if isinstance(meta, dict) and finite(meta.get("agentTimestampMs")):
        ts = meta["agentTimestampMs"]
    if ts is None and finite(o.get("timestamp")):
        ts = o["timestamp"] if o["timestamp"] > 1e12 else o["timestamp"] * 1000
    if ts is None:
        return ()
    top = _grok_totals(usage)
    entries = []
    mu = usage.get("modelUsage")
    if isinstance(mu, dict):
        for model, raw in mu.items():
            if not model:
                continue
            g = _grok_totals(raw)
            if g is None or total_tokens(_grok_usage(g)) == 0:
                continue
            entries.append((model, g))
    ts_key = _js_num(ts)
    if not entries:
        t = _grok_usage(top)
        if total_tokens(t) == 0:
            return ()
        return [Rec("grok", ts, "grok", sid, t, _usd(top["ticks"]), "standard",
                    None if prompt is None else "%s:%s:%s:grok" % (sid, prompt, ts_key),
                    calls=top["calls"] if top["calls"] > 1 else 0)]
    top_usd = _usd(top["ticks"])
    used, denom = 0.0, 0
    for _, g in entries:
        if g["ticks"] is not None:
            used += _usd(g["ticks"]) or 0
        else:
            denom += total_tokens(_grok_usage(g))
    remaining = None if top_usd is None else max(0, top_usd - used)
    out = []
    for model, g in entries:
        t = _grok_usage(g)
        rep = _usd(g["ticks"])
        if rep is None and remaining is not None and denom > 0:
            rep = remaining * (total_tokens(t) / denom)
        calls = g["calls"] if g["calls"] > 0 else (top["calls"] if len(entries) == 1 else 1)
        out.append(Rec("grok", ts, model, sid, t, rep, "standard",
                       None if prompt is None else "%s:%s:%s:%s" % (sid, prompt, ts_key, model),
                       calls=calls if calls > 1 else 0))
    return out


def _js_num(x):
    """A number as JavaScript prints it in a template string, for keys built from timestamps."""
    if isinstance(x, float) and x.is_integer() and abs(x) < 1e21:
        return str(int(x))
    return repr(x)


# ---------------------------------------------------------------- Pi

def _pi_usage(u):
    if not isinstance(u, dict):
        return False
    return "cost" not in u or (isinstance(u["cost"], dict) and "total" in u["cost"])


def _nonempty(v):
    return isinstance(v, str) and len(v) > 0


def _pi_entry(o):
    """Pi's entry schema: (kind, source) or None, where source holds the usage and model fields."""
    if not isinstance(o, dict):
        return None
    t = o.get("type")
    if t == "session":
        return ("session", o) if _nonempty(o.get("id")) else None
    if not (_nonempty(o.get("id")) and isinstance(o.get("timestamp"), str)):
        return None
    if t == "message":
        m = o.get("message")
        if not isinstance(m, dict):
            return None
        role = m.get("role")
        if role == "assistant" and _nonempty(m.get("provider")) and _nonempty(m.get("model")) \
                and ("responseModel" not in m or _nonempty(m["responseModel"])) \
                and _pi_usage(m.get("usage")):
            return ("model", m)
        if role == "toolResult" and _pi_usage(m.get("usage")):
            return ("tool", m)
        return None
    if t == "usage":
        if _nonempty(o.get("provider")) and _nonempty(o.get("model")) and _pi_usage(o.get("usage")):
            return ("model", o)
        return None
    if t in ("compaction", "branch_summary"):
        return ("tool", o) if _pi_usage(o.get("usage")) else None
    return None


def parse_pi(o, s):
    e = _pi_entry(o)
    if e is None:
        return ()
    kind, src = e
    if kind == "session":
        s["sessionId"] = o["id"]
        return ()
    ts = parse_ts(o.get("timestamp"))
    if ts is None:
        return ()
    u = src["usage"]
    if kind == "model":
        rate = src["responseModel"] if _nonempty(src.get("responseModel")) else src["model"]
        model = "%s/%s" % (src["provider"], rate)
    else:
        rate, model = None, "Tools/summaries"
    out = token_count(u.get("output"))
    t = [token_count(u.get("input")), token_count(u.get("cacheRead")), token_count(u.get("cacheWrite")),
         out, min(out, token_count(u.get("reasoning")))]
    cost = (u.get("cost") or {}).get("total") if isinstance(u.get("cost"), dict) else None
    rep = cost if finite(cost) and cost > 0 else None
    if total_tokens(t) == 0 and rep is None:
        return ()
    key = json.dumps(["pi", o["id"], o["timestamp"], model], separators=(",", ":"), ensure_ascii=False)
    return [Rec("pi", ts, model, s["sessionId"], t, rep, "standard", key, rate=rate)]


# ---------------------------------------------------------------- Muse Code

def parse_muse(o, _state):
    if not isinstance(o, dict):
        return ()
    if not (o.get("schema_version") == 1 and o.get("record_type") == "event"
            and o.get("payload_type") == "runtime.session" and o.get("payload_schema_version") in (1, 3)
            and _nonempty(o.get("id")) and is_num(o.get("recorded_at"))):
        return ()
    stream = obj(o.get("stream")) or {}
    payload = obj(o.get("payload")) or {}
    event = obj(payload.get("event")) or {}
    usage = obj(event.get("usage"))
    model = event.get("model")
    if isinstance(model, dict):
        model = model.get("model_id")
    if not (stream.get("kind") == "session" and _nonempty(stream.get("id"))
            and event.get("kind") in ("model_completed", "automated_review_completed")
            and _nonempty(model) and usage is not None):
        return ()
    src_id = payload.get("source_run_record_id")
    if src_id is not None and not _nonempty(src_id):
        return ()
    rec_at = o["recorded_at"]
    if not (float(rec_at).is_integer() and 0 <= rec_at <= 2 ** 53 - 1):
        return ()
    inp = token_count(usage.get("input_tokens"))
    cached_raw = usage.get("cache_read_tokens")
    if cached_raw is None:
        cached_raw = usage.get("cached_input_tokens")
    if cached_raw is None:
        cached_raw = usage.get("cached_tokens")
    cached = min(inp, token_count(cached_raw))
    write = min(inp - cached, token_count(usage.get("cache_write_tokens")))
    out = token_count(usage.get("output_tokens"))
    t = [inp - cached - write, cached, write, out, min(out, token_count(usage.get("reasoning_tokens")))]
    if total_tokens(t) == 0:
        return ()
    key = json.dumps(["muse", src_id or o["id"]], separators=(",", ":"), ensure_ascii=False)
    return [Rec("muse", int(rec_at // 1000), model, stream["id"], t, None, "standard", key)]


# ---------------------------------------------------------------- transcript files

TRANSCRIPT_FORMATS = {
    # provider: (parser, initial state, line markers, sessions shared across files)
    "claude": (parse_claude, None, (b'"usage"',), False),
    "codex": (parse_codex, codex_state, (b'"token_count"', b'"token_usage_record"', b'"turn_context"',
                                         b'"thread_settings_applied"', b'"session_meta"'), True),
    "pi": (parse_pi, lambda: {"sessionId": ""}, (b'"usage"', b'"session"'), False),
    "grok": (parse_grok, None, (b'"turn_completed"',), False),
    "muse": (parse_muse, None, (b'"model_completed"', b'"automated_review_completed"'), False),
}


def _realpath(p):
    real = os.path.realpath(p)
    return real if os.path.exists(real) else None


def list_transcripts(roots, since_ms, file_name=None):
    """listTranscriptFiles: walk the roots in directory order (Node sorts entries by name), then the
    directories symlinks point to, and keep regular files modified since since_ms."""
    walked, candidates, pending = set(), [], list(roots)

    def walk(d, real):
        if real in walked:
            return [], []
        walked.add(real)
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
        except OSError:
            return [], []
        files, links = [], []
        for e in entries:
            child = os.path.join(d, e.name)
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if is_dir:
                f, l = walk(child, os.path.join(real, e.name))
                files += f
                links += l
            elif (e.name == file_name) if file_name else (e.name.endswith(".jsonl") or e.name.endswith(".jsonl.zst")):
                files.append(child)
            elif e.is_symlink():
                try:
                    if os.path.isdir(child):
                        links.append(child)
                except OSError:
                    pass
        return files, links

    i = 0
    while i < len(pending):
        d = pending[i]
        i += 1
        real = _realpath(d)
        if real is None:
            continue
        files, links = walk(d, real)
        candidates += files
        pending += links
    out = []
    for path in candidates:
        try:
            st = os.stat(path)
        except OSError:
            continue
        if os.path.isfile(path) and st.st_mtime * 1000 >= since_ms:
            out.append(path)
    return out


def _open_lines(path):
    if path.endswith(".zst"):
        try:
            from compression import zstd  # Python 3.14 and later
        except ImportError:
            return None
        return zstd.open(path, "rb")
    return open(path, "rb")


def read_transcript(path, provider):
    """Parses one file's records, then merges copies that share a key within it (dedupeWithinFile)."""
    parse, initial, markers, _ = TRANSCRIPT_FORMATS[provider]
    state = initial() if initial else None
    fh = _open_lines(path)
    if fh is None:
        return None
    records = []
    gate_assistant = provider == "claude"
    with fh:
        for line in fh:
            if not any(m in line for m in markers):
                continue
            # A Claude record must be "type":"assistant", so a line without that word holds none.
            if gate_assistant and b'"assistant"' not in line:
                continue
            o = loads(line)
            if o is None:
                continue
            records.extend(parse(o, state))
    kept, first = [], {}
    for r in records:
        if r.key is not None:
            idx = first.get(r.key)
            if idx is not None:
                kept[idx] = merge_copies(kept[idx], r)
                continue
            first[r.key] = len(kept)
        kept.append(r)
    return kept


# ---------------------------------------------------------------- OpenCode

OPENCODE_DB = re.compile(r"^opencode(?:-[a-zA-Z0-9_-]+)?\.db$")


def _text(v):
    return v if isinstance(v, str) else ""


def parse_opencode(m, fid="", fsid="", fts=None):
    if not isinstance(m, dict):
        return None
    if "role" in m and m["role"] != "assistant":
        return None
    usage = obj(m.get("tokens")) or {}
    cache = obj(usage.get("cache")) or {}
    ref = obj(m.get("model")) or {}
    model = _text(ref.get("id")) or _text(ref.get("modelID")) or _text(m.get("modelID"))
    provider_id = _text(ref.get("providerID")) or _text(m.get("providerID"))
    time_ = obj(m.get("time")) or {}
    ts = time_["created"] if time_.get("created") is not None else fts
    if not model or not finite(ts):
        return None
    rs = token_count(usage.get("reasoning"))
    t = [token_count(usage.get("input")), token_count(cache.get("read")), token_count(cache.get("write")),
         token_count(usage.get("output")) + rs, rs]
    if total_tokens(t) == 0:
        return None
    rid = fid or _text(m.get("id"))
    cost = m.get("cost")
    prefix = {"opencode-go": "opencode_go"}.get(provider_id)
    free = provider_id in ("opencode", "opencode-go") and model.endswith("-free")
    rep = cost if finite(cost) and (cost > 0 or (free and cost == 0)) else None
    return Rec("opencode", ts, model, fsid or _text(m.get("sessionID")), t, rep, "standard",
               "opencode:%s" % rid if rid else None,
               rate="%s/%s" % (prefix, model) if prefix and "/" not in model else None)


def _sqlite_ro(path):
    uri = "file:%s?mode=ro" % path.replace("?", "%3f").replace("#", "%23")
    db = sqlite3.connect(uri, uri=True, timeout=0.1)
    db.execute("PRAGMA busy_timeout = 100")
    return db


def read_opencode(root, since_ms):
    """One record list per database and one for the legacy JSON message tree, in T3's order."""
    files, seen = [], set()

    def append(out, rec):
        if rec is None or rec.ts < since_ms:
            return
        if rec.key is not None:
            if rec.key in seen:
                return
            seen.add(rec.key)
        out.append(rec)

    try:
        names = [n for n in os.listdir(root) if OPENCODE_DB.match(n) and os.path.isfile(os.path.join(root, n))
                 and not os.path.islink(os.path.join(root, n))]
    except OSError:
        names = []
    names.sort(key=lambda n: (n != "opencode.db", n.lower(), n))
    for name in names:
        out = []
        files.append(out)
        try:
            db = _sqlite_ro(os.path.join(root, name))
        except sqlite3.Error:
            continue
        try:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

            def cols(table):
                return {r[1] for r in db.execute("PRAGMA table_info(%s)" % table)}

            forks = {}
            if {"session_v2", "session_message"} <= tables and "seq" in cols("session_message") \
                    and "fork_boundary" in cols("session_v2"):
                forks = _opencode_forks(db)

            def original(sid, seq, created):
                visited = set()
                fork = forks.get(sid)
                while fork is not None and seq <= fork[1] and created < fork[2] and sid not in visited:
                    visited.add(sid)
                    sid = fork[0]
                    fork = forks.get(sid)
                return (sid, seq)

            originals = set()
            for table in ("message", "session_message"):
                if table not in tables:
                    continue
                c = cols(table)
                created_col = "time_created" if "time_created" in c else "NULL"
                lineage = "seq" if table == "session_message" and forks and "seq" in c else "NULL"
                preds = ["type IN ('assistant', 'compaction')"] if table == "session_message" else []
                args = []
                if created_col != "NULL":
                    preds.append("time_created >= ?")
                    args.append(since_ms)
                sql = "SELECT id, session_id, %s, %s, data FROM %s %s ORDER BY rowid" % (
                    created_col, lineage, table, ("WHERE " + " AND ".join(preds)) if preds else "")
                for rid, rsid, created, seq, data in db.execute(sql, args):
                    rec = None
                    if isinstance(data, str):
                        m = loads(data)
                        if isinstance(m, dict) and ("role" not in m or m["role"] == "assistant"):
                            rec = parse_opencode(m, _text(rid), _text(rsid), created if finite(created) else None)
                    if rec is not None and finite(seq):
                        k = original(rec.sid, seq, rec.ts)
                        if k in originals:
                            continue
                        originals.add(k)
                    append(out, rec)
        except sqlite3.Error:
            pass
        finally:
            db.close()

    out = []
    stack = [os.path.join(root, "storage", "message")]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                stack.append(e.path)
            elif e.is_file(follow_symlinks=False) and e.name.endswith(".json"):
                mid = e.name[:-5]
                if "opencode:%s" % mid in seen:
                    continue
                try:
                    if e.stat(follow_symlinks=False).st_mtime * 1000 < since_ms:
                        continue
                    with open(e.path, encoding="utf-8") as fh:
                        append(out, parse_opencode(loads(fh.read()), mid))
                except OSError:
                    continue
    files.append(out)
    return files


def _opencode_forks(db):
    """Each fork's parent, last copied seq and creation time, from its fork boundary."""
    boundaries = {}
    for fid, parent, created, boundary in db.execute(
            "SELECT id, fork_session_id, time_created, fork_boundary FROM session_v2 WHERE fork_session_id IS NOT NULL"):
        b = loads(boundary) if isinstance(boundary, str) else None
        if isinstance(b, dict):
            boundaries[fid] = (parent, created, b)
    forks = {}
    for fid, (parent, created, b) in boundaries.items():
        row = db.execute("SELECT seq FROM session_message WHERE session_id = ? AND id = ?",
                         (parent, b.get("messageID"))).fetchone()
        if row is None:
            continue
        op = {"through": "<=", "before": "<"}.get(b.get("type"))
        if op is None:
            continue
        last = db.execute("SELECT MAX(seq) FROM session_message WHERE session_id = ? AND seq %s ?" % op,
                          (parent, row[0])).fetchone()[0]
        if not finite(last) or not finite(created):
            continue
        forks[_text(fid)] = (_text(parent), last, created)
    return forks


# ---------------------------------------------------------------- Antigravity

ROOT_F, GEN_F, STEP_F = {1}, {3, 4, 9, 17, 19, 21}, {1, 8, 9, 24, 28}
STEP_MODEL_F, USAGE_F, RETRY_F = {1, 8, 12}, {1, 2, 3, 4, 5, 7, 9, 10, 11, 12}, {2}
TIME_WRAP_F, TIME_F, TRAJ_F = {4}, {1, 2}, {2}
MAX_SAFE = 2 ** 53 - 1


class Big(int):
    """A varint above 2^53, which T3 keeps as a bigint and so never reads as a number."""


def pb_fields(b, wanted=None):
    off, n, res = 0, len(b), {}

    def varint():
        nonlocal off
        if off >= n:
            raise ValueError("varint")
        first = b[off]
        off += 1
        if first < 128:
            return first
        value = first & 127
        for shift in range(7, 70, 7):
            if off >= n:
                raise ValueError("varint")
            byte = b[off]
            off += 1
            if shift == 63 and byte > 1:
                raise ValueError("varint")
            value |= (byte & 127) << shift
            if byte < 128:
                return Big(value) if value > MAX_SAFE else value
        raise ValueError("varint")

    while off < n:
        tag = varint()
        if isinstance(tag, Big):
            raise ValueError("field")
        num, wire = tag // 8, tag % 8
        if num == 0:
            raise ValueError("field")
        if wire == 0:
            value = varint()
        elif wire in (1, 5, 2):
            length = varint() if wire == 2 else (8 if wire == 1 else 4)
            if isinstance(length, Big) or length > n - off:
                raise ValueError("length")
            if wire != 2 or (wanted is not None and num not in wanted):
                off += length
                continue
            value = bytes(b[off:off + length])
            off += length
        else:
            raise ValueError("wire")
        if wanted is not None and num not in wanted:
            continue
        res.setdefault(num, []).append(value)
    return res


def _num(f, k):
    v = f.get(k, [None])[0]
    return v if isinstance(v, int) and not isinstance(v, (Big, bytes)) else 0


def _bytes(f, k):
    v = f.get(k, [None])[0]
    return v if isinstance(v, bytes) else None


def _nested(f, k, wanted=None):
    b = _bytes(f, k)
    return {} if b is None else pb_fields(b, wanted)


def _pb_text(f, k):
    b = _bytes(f, k)
    return "" if b is None else b.decode("utf-8").strip()  # strict, as T3's fatal decoder


def _pb_time(f):
    sec = _num(f, 1)
    return sec * 1000 + _num(f, 2) // 1_000_000 if sec > 0 else None


AG_MODEL_IDS = {
    246: "gemini-2.5-pro", 312: "gemini-2.5-flash", 313: "gemini-2.5-flash-thinking",
    329: "gemini-2.5-flash-thinking", 330: "gemini-2.5-flash-lite", 281: "claude-sonnet-4",
    282: "claude-sonnet-4", 290: "claude-opus-4", 291: "claude-opus-4", 333: "claude-sonnet-4-5",
    334: "claude-sonnet-4-5", 340: "claude-haiku-4-5", 341: "claude-haiku-4-5",
    342: "gpt-oss-120b-medium", 1026: "claude-opus-4-6", 1035: "claude-sonnet-4-6",
    1016: "gemini-3.1-pro", 1036: "gemini-3.1-pro", 1037: "gemini-3.1-pro",
    1018: "gemini-3-flash-preview", 1084: "gemini-3-flash-preview", 1047: "gemini-3-flash-preview",
    1020: "gemini-3.5-flash-medium", 1021: "gemini-3.1-flash-image", 1050: "gemini-3.1-flash-lite",
    1071: "gemini-3.6-flash-high", 1072: "gemini-3.6-flash-medium", 1073: "gemini-3.6-flash-low",
    1132: "gemini-3.5-flash-high", 1133: "gemini-3.5-flash-high", 1187: "gemini-3.5-flash-extra-low",
    1196: "gemini-3.6-flash", 1266: "gemini-3.6-flash", 1298: "gemini-3.7-flash-high",
    1299: "gemini-3.7-flash-medium", 1300: "gemini-3.7-flash-low", 1301: "gemini-3.7-flash-tiered",
    1318: "gemini-3.8-flash-high", 1319: "gemini-3.8-flash-medium", 1320: "gemini-3.8-flash-low",
    1322: "gemini-3.8-flash-tiered", 1402: "claude-opus-5-5", 1417: "gemini-4-argon",
    1418: "gemini-4-argon", 1419: "gemini-4-argon", 1427: "gemini-4-carbon", 1437: "gemini-4-carbon",
    1525: "gemini-4-hydrogen", 1526: "gemini-4-hydrogen", 1527: "gemini-4-hydrogen",
    1532: "gemini-4-neon", 1533: "gemini-4-neon", 1537: "gemini-pro-orchestrator-neon",
    1667: "gemini-pro-orchestrator", 1669: "gemini-4-hydrogen-orchestrator",
    1681: "gemini-pro-orchestrator-argon",
}
_AG_SUFFIX = re.compile(r"-(?:extra-low|low|medium|high|tiered|control|thinking|agent|orchestrator|trial|n|r)$")
_AG_FLASH = re.compile(r"^gemini-3-flash-(?:agent(?:-[ab])?|[ab])$")
_AG_CONCRETE = re.compile(r"^(?:gemini-\d|claude-(?:sonnet|opus|haiku)-\d|gpt-)")


def ag_rate_model(model):
    """Effort and routing variants share the base model's price."""
    if model.startswith("gemini-") and model.endswith("-h"):
        base = model[:-2]
    else:
        base = _AG_SUFFIX.sub("", model, count=1)
    if _AG_FLASH.match(model):
        return "gemini-3.5-flash"
    if model == "gemini-3.7-flash-safety-le":
        return "gemini-3.7-flash"
    if model == "gemini-pro-orchestrator-neon":
        return "gemini-4-neon"
    if model in ("gemini-pro-orchestrator-argon", "gemini-pro-orchestrator-g1-pro"):
        return "gemini-4-argon"
    if model == "gemini-pro-orchestrator":
        return "gemini-4-carbon"
    return "gemini-3-flash-preview" if base == "gemini-3-flash" else base


def _ag_name(name):
    if not name:
        return ""
    n = re.sub(r"\s*\(([^)]*)\)\s*$", r"-\1", name.lower(), count=1)
    n = re.sub(r"\s+", "-", n)
    if n.startswith("claude-"):
        n = re.sub(r"^claude-(\d+(?:\.\d+)?)-(sonnet|opus|haiku)", r"claude-\2-\1", n, count=1).replace(".", "-")
    return n


def _ag_concrete(m):
    return bool(_AG_CONCRETE.match(m)) and not _AG_FLASH.match(m)


def _ag_remember(models, mid, model):
    if mid not in models:
        models[mid] = model
        return
    prev = models[mid]
    if prev != model and (prev is None or model is None or ag_rate_model(prev) != ag_rate_model(model)):
        models[mid] = None


def _ag_metadata(b, step):
    root = pb_fields(b, STEP_F if step else ROOT_F)
    if not step and _bytes(root, 1) is None:
        raise ValueError("generation metadata")
    data = root if step else _nested(root, 1, GEN_F)
    model = _nested(data, 24, STEP_MODEL_F) if step else data
    usage = _bytes(data, 9 if step else 4)
    primary = None if usage is None else pb_fields(usage, USAGE_F)
    usages = [] if primary is None else [primary]
    for retry in data.get(28 if step else 17, []):
        if not isinstance(retry, bytes):
            raise ValueError("retry")
        ru = _bytes(pb_fields(retry, RETRY_F), 2)
        if ru is not None:
            usages.append(pb_fields(ru, USAGE_F))
    names = [_ag_name(_pb_text(model, 12 if step else 19)), _ag_name(_pb_text(model, 8 if step else 21))]
    chosen = next((x for x in names if _ag_concrete(x)), None)
    if chosen is None:
        chosen = next((x for x in names if x and not re.match(r"^model[_-]", x)), "")
    mid = _num(model, 1 if step else 3) or (0 if primary is None else _num(primary, 1))
    if step:
        ts = _pb_time(_nested(data, 8, TIME_F))
        if ts is None:
            ts = _pb_time(_nested(data, 1, TIME_F))
    else:
        ts = _pb_time(_nested(_nested(data, 9, TIME_WRAP_F), 4, TIME_F))
    return {"model": chosen, "modelId": mid, "ts": ts, "usages": usages}


def _ag_read_db(path, sid, fallback_ts):
    db = _sqlite_ro(path)
    try:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "gen_metadata" not in tables and "steps" not in tables:
            return None

        def read(table, column, step):
            entries = []
            for idx, data in db.execute("SELECT idx, %s FROM %s ORDER BY rowid" % (column, table)):
                if step and data is None:
                    continue
                if not is_num(idx):
                    raise ValueError("idx")
                if not isinstance(data, bytes):
                    raise ValueError("blob")
                entries.append((idx, _ag_metadata(data, step)))
            entries.sort(key=lambda e: e[0])
            return entries

        gens = read("gen_metadata", "data", False) if "gen_metadata" in tables else []
        traj = None
        if "trajectory_metadata_blob" in tables:
            for (data,) in db.execute("SELECT data FROM trajectory_metadata_blob"):
                if traj is None:
                    if not isinstance(data, bytes):
                        raise ValueError("blob")
                    traj = _pb_time(_nested(pb_fields(data, TRAJ_F), 2, TIME_F))
        steps = read("steps", "metadata", True) if "steps" in tables else []
    finally:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
        db.close()
    models = {}
    for _, e in gens + steps:
        if e["modelId"] > 0 and _ag_concrete(e["model"]):
            _ag_remember(models, e["modelId"], e["model"])
    gen_by_idx = {idx: e for idx, e in gens}
    cands = []
    for source, entries in (("step", steps), ("generation", gens)):
        for index, (idx, e) in enumerate(entries):
            for ui, u in enumerate(e["usages"]):
                mid = _num(u, 1) or e["modelId"]
                gen = gen_by_idx.get(idx) if source == "step" else None

                def matches(md):
                    return mid == 0 or md["modelId"] == mid
                if matches(e) and e["model"]:
                    model = e["model"]
                elif gen is not None and matches(gen):
                    model = gen["model"]
                else:
                    model = ""
                out = max(_num(u, 3), _num(u, 9) + _num(u, 10))
                t = [_num(u, 2), _num(u, 5), _num(u, 4), out, min(out, _num(u, 9))]
                if total_tokens(t) == 0:
                    continue
                keys = ["antigravity:%d:%s" % (k, _pb_text(u, k)) for k in (11, 12, 7) if _pb_text(u, k)]
                ts = e["ts"] if e["ts"] is not None else (traj if traj is not None else fallback_ts)
                rec = Rec("antigravity", ts, model, sid, t, None, "standard",
                          keys[0] if keys else "antigravity:%s:%s:%d:%d" % (sid, source, index, ui))
                cands.append({"rec": rec, "modelId": mid, "mq": 4 if _ag_concrete(model) else (1 if model else 0),
                              "keys": keys, "tq": 2 if e["ts"] is not None else (1 if traj is not None else 0)})
    return {"cands": cands, "models": models}


def ag_roots():
    env = os.environ.get("ANTIGRAVITY_DATA_DIR")
    configured = [x.strip() for x in env.split(",") if x.strip()] if env else []
    defaults = [os.path.join(HOME, ".gemini", n) for n in
                ("antigravity", "antigravity-cli", "antigravity-ide", "antigravity-backup")]
    defaults.append(os.path.join(HOME, ".config", "antigravity"))
    roots = []
    for r in configured or defaults:
        r = os.path.realpath(os.path.expanduser(r))
        if r not in roots:
            roots.append(r)
    # T3 Code runs Antigravity with a profile of its own per provider instance.
    profiles = os.path.join(T3_STATE, "providers", "antigravity")
    try:
        for p in sorted(os.listdir(profiles)):
            if os.path.isdir(os.path.join(profiles, p)):
                roots.append(os.path.join(profiles, p, "antigravity-acp"))
    except OSError:
        pass
    dirs = []
    for root in roots:
        root = os.path.realpath(root)
        nested = os.path.join(root, "conversations")
        d = os.path.realpath(nested if os.path.exists(nested) else root)
        if d not in dirs:
            dirs.append(d)
    return dirs


def read_antigravity(dirs, since_ms):
    """readAntigravityUsage: every conversation database, records merged across databases by id."""
    visited, found = set(), []

    def walk(d, root, canonical):
        try:
            entries = sorted(os.scandir(d), key=lambda e: (e.name.lower(), e.name))
        except OSError:
            return
        for e in entries:
            if e.is_symlink():
                continue
            if e.is_dir(follow_symlinks=False):
                walk(e.path, root, os.path.join(canonical, e.name))
            elif e.name.endswith(".db") and e.is_file(follow_symlinks=False):
                c = os.path.join(canonical, e.name)
                if c not in visited:
                    visited.add(c)
                    found.append(e.path)

    for root in dirs:
        walk(root, root, os.path.realpath(root))
    pending = []
    for path in found:
        try:
            mtime_ms = os.stat(path).st_mtime * 1000
            data = _ag_read_db(path, os.path.basename(path)[:-3], mtime_ms)
        except (OSError, sqlite3.Error, ValueError, UnicodeDecodeError):
            continue
        if data is not None:
            pending.append(data)
    files = ag_resolve(pending)
    return [[r for r in f if r.ts >= since_ms] for f in files]


def ag_resolve(pending):
    models = {}
    for data in pending:
        for mid, model in data["models"].items():
            _ag_remember(models, mid, model)
    files = [[] for _ in pending]
    identities, groups = {}, []

    def find(i):
        root = i
        while groups[root]["parent"] != root:
            root = groups[root]["parent"]
        while i != root:
            nxt = groups[i]["parent"]
            groups[i]["parent"] = root
            i = nxt
        return root

    def merge(left, right):
        a, b = find(left), find(right)
        if a == b:
            return a
        if groups[a]["size"] < groups[b]["size"]:
            a, b = b, a
        tgt, src = groups[a], groups[b]
        first = tgt if tgt["owner"] < src["owner"] else src
        if src["mq"] == tgt["mq"]:
            best_model = first
        else:
            best_model = src if src["mq"] > tgt["mq"] else tgt
        if src["tq"] > tgt["tq"] or (src["tq"] == tgt["tq"] and src["rec"].ts < tgt["rec"].ts):
            best_time = src
        else:
            best_time = tgt
        x, y = tgt["rec"].t, src["rec"].t
        tgt["rec"] = first["rec"].copy(model=best_model["rec"].model, ts=best_time["rec"].ts,
                                       t=[max(x[i], y[i]) for i in range(5)])
        tgt["tq"], tgt["mq"] = best_time["tq"], best_model["mq"]
        tgt["owner"], tgt["file"] = first["owner"], first["file"]
        tgt["size"] += src["size"]
        src["parent"] = a
        return a

    for fi, data in enumerate(pending):
        for c in data["cands"]:
            mid = c["modelId"]
            learned = models.get(mid)
            fallback = None if (mid in models and learned is None) else AG_MODEL_IDS.get(mid)
            model = (c["rec"].model if c["mq"] == 4 else "") or learned or fallback or c["rec"].model or (
                "antigravity-model-%d" % mid if mid > 0 else "antigravity-unknown")
            idx = len(groups)
            groups.append({"rec": c["rec"].copy(model=model), "modelId": mid, "keys": c["keys"],
                           "mq": 4 if c["mq"] == 4 else 3 if learned else 2 if fallback else c["mq"],
                           "tq": c["tq"], "parent": idx, "size": 1, "owner": idx, "file": fi})
            for k in c["keys"]:
                if k in identities:
                    merge(idx, identities[k])
                identities[k] = idx
    for i, g in enumerate(groups):
        if g["parent"] == i:
            r = g["rec"]
            rate = ag_rate_model(r.model)
            files[g["file"]].append(r.copy(rate=rate) if rate != r.model else r)
    return files


# ---------------------------------------------------------------- sources

def sources(since_ms):
    """(provider, files) in T3's order; files are lists of records, one per transcript or database."""
    def env_dir(name, default):
        v = (os.environ.get(name) or "").strip()
        return os.path.expanduser(v) if v else default

    claude = os.path.join(env_dir("CLAUDE_CONFIG_DIR", os.path.join(HOME, ".claude")), "projects")
    codex_home = env_dir("CODEX_HOME", os.path.join(HOME, ".codex"))
    codex = [os.path.join(codex_home, "sessions"), os.path.join(codex_home, "archived_sessions")]
    samples = os.path.join(T3_STATE, "usage", "codex-samples")
    if os.path.isdir(samples):
        codex += [os.path.join(samples, d) for d in sorted(os.listdir(samples))]
    transcript_sources = [("claude", [claude], None), ("codex", codex, None), ("pi", [pi_dir()], None)]
    muse = env_dir("MUSE_HOME", os.path.join(HOME, ".muse"))
    transcript_sources.append(("muse", [os.path.join(muse, "sessions")], "session.jsonl"))
    grok = os.path.join(env_dir("GROK_HOME", os.path.join(HOME, ".grok")), "sessions")
    transcript_sources.append(("grok", [grok], "updates.jsonl"))
    for provider, roots, file_name in transcript_sources:
        roots = [r for r in roots if os.path.isdir(r)]
        if not roots:
            continue
        files = []
        for path in list_transcripts(roots, since_ms, file_name):
            records = read_transcript(path, provider)
            if records:
                files.append(records)
        yield provider, files
    for root in opencode_roots():
        yield "opencode", read_opencode(root, since_ms)
    yield "antigravity", read_antigravity(ag_roots(), since_ms)


def pi_dir():
    v = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if v:
        return os.path.abspath(os.path.expanduser(v))
    agent = os.path.abspath(os.path.expanduser(os.environ.get("PI_CODING_AGENT_DIR") or os.path.join(HOME, ".pi", "agent")))
    try:
        with open(os.path.join(agent, "settings.json"), encoding="utf-8") as fh:
            configured = (json.load(fh) or {}).get("sessionDir")
        if isinstance(configured, str) and configured:
            configured = os.path.expanduser(configured)
            if os.path.isabs(configured):
                return os.path.abspath(configured)
    except (OSError, ValueError, AttributeError):
        pass
    return os.path.join(agent, "sessions")


def opencode_roots():
    env = os.environ.get("OPENCODE_DATA_DIR")
    roots = [x.strip() for x in env.split(",") if x.strip()] if env else []
    data_home = (os.environ.get("XDG_DATA_HOME") or "").strip()
    default = os.path.join(data_home if data_home and os.path.isabs(data_home) else os.path.join(HOME, ".local", "share"), "opencode")
    out = []
    for r in roots or [default]:
        r = os.path.realpath(os.path.expanduser(r))
        if r not in out and os.path.isdir(r):
            out.append(r)
    return out


# ---------------------------------------------------------------- deduplication and buckets

def merge_copies(held, copy):
    """mergeUsageCopies: each token channel's maximum, the first copy's time, model and session."""
    a, b = held.t, copy.t
    if held.rep is None or copy.rep is None:
        rep = held.rep if held.rep is not None else copy.rep
    else:
        rep = max(held.rep, copy.rep)
    calls = max(held.calls, copy.calls)
    if all(b[i] <= a[i] for i in range(5)) and copy.c1h <= held.c1h and copy.calls <= held.calls and rep == held.rep:
        return held
    c1h = max(held.c1h, copy.c1h)
    return held.copy(t=[max(a[i], b[i]) for i in range(5)], rep=rep,
                     c1h=c1h if c1h > 0 else held.c1h, calls=calls if calls > 1 else held.calls)


def smallest_grok_copy(held, copy):
    a, b = held.t, copy.t
    if held.rep is None or copy.rep is None:
        rep = held.rep if held.rep is not None else copy.rep
    else:
        rep = min(held.rep, copy.rep)
    if held.calls and copy.calls:
        calls = min(held.calls, copy.calls)
    else:
        calls = held.calls or copy.calls
    return held.copy(t=[min(a[i], b[i]) for i in range(5)], rep=rep,
                     calls=calls if calls > 1 else held.calls)


def make_day(tz):
    cache = {}

    def fmt(ms):
        return dt.datetime.fromtimestamp(ms / 1000, tz).date().isoformat()

    def day(ms):
        if not finite(ms) or abs(ms) > MAX_DATE_MS:
            return None
        slot = math.floor(ms / 900_000)
        d = cache.get(slot, False)
        if d is False:
            try:
                a, b = fmt(slot * 900_000), fmt((slot + 1) * 900_000 - 1)
            except (OverflowError, OSError, ValueError):
                return None
            d = a if a == b else None
            cache[slot] = d
        if d is None:
            try:
                return fmt(ms)
            except (OverflowError, OSError, ValueError):
                return None
        return d
    return day


def band(rec):
    prompt = (rec.t[0] + rec.t[1] + rec.t[2]) / max(1, rec.calls)
    for edge in reversed(BAND_EDGES):
        if prompt > edge * 1000:
            return edge
    return 0


def aggregate(scanned, tz, until_ms=None):
    """UsageAggregator over every source: deduplicate across files, then bucket by day."""
    files = [(provider, records) for provider, fs in scanned for records in fs]
    if until_ms is not None:
        files = [(p, [r for r in rs if r.ts <= until_ms]) for p, rs in files]
    shared_providers = {p for p, f in TRANSCRIPT_FORMATS.items() if f[3]}
    # Sessions whose records appear in more than one file (a Codex rollout that moved, or a fork).
    first_file, shared = {}, set()
    for i, (provider, records) in enumerate(files):
        prev = ""
        for r in records:
            if r.provider not in shared_providers or r.sid == prev or not r.sid:
                continue
            prev = r.sid
            f = first_file.setdefault(r.sid, i)
            if f != i:
                shared.add(r.sid)
    to_day = make_day(tz)
    seen = {}  # key -> [record, day or None]
    order = []  # [record holder] in the order counted
    sessions = {}
    for provider, records in files:
        occurrences = {}
        for r in records:
            if r.provider in shared_providers and r.sid in shared:
                # Moved copies share content; repeated equal events within one file still count.
                k = (r.provider, r.sid, r.ts, r.model, tuple(r.t))
                n = occurrences.get(k, 0) + 1
                occurrences[k] = n
                r = r.copy(key=k + (n,))
            if r.key is not None and r.key in seen:
                held = seen[r.key]
                if held[1] is not None:
                    held[0] = smallest_grok_copy(held[0], r) if r.provider == "grok" else merge_copies(held[0], r)
                continue
            day = to_day(r.ts)
            holder = [r, day]
            if r.key is not None:
                seen[r.key] = holder
            if day is None:
                continue
            order.append(holder)
            if r.sid:
                sessions.setdefault((day, r.provider, r.model), set()).add(r.sid)
    buckets = {}
    for r, day in order:
        k = (day, r.provider, r.model)
        b = buckets.get(k)
        if b is None:
            b = buckets[k] = {"day": day, "provider": r.provider, "model": r.model,
                              "totals": [0] * 5, "records": 0, "parts": {}}
        for i in range(5):
            b["totals"][i] += r.t[i]
        b["records"] += 1
        reported = r.rep is not None and r.rep >= 0 and math.isfinite(r.rep)
        pk = (r.rate, r.speed, band(r), reported)
        part = b["parts"].get(pk)
        if part is None:
            part = b["parts"][pk] = {"t": [0] * 5, "n": 0, "c1h": 0, "usd": 0.0}
        for i in range(5):
            part["t"][i] += r.t[i]
        part["n"] += 1
        part["c1h"] += min(r.c1h, r.t[2])
        if reported:
            part["usd"] += r.rep
    out = []
    for (day, provider, model), b in buckets.items():
        parts = []
        for (rate, speed, bnd, reported), p in b["parts"].items():
            part = {"t": p["t"], "n": p["n"]}
            if rate is not None:
                part["rate"] = rate
            if speed != "standard":
                part["speed"] = speed
            if bnd:
                part["band"] = bnd
            if p["c1h"]:
                part["c1h"] = p["c1h"]
            if reported:
                part["usd"] = round(p["usd"], 9)
            parts.append(part)
        t = b["totals"]
        out.append({"day": day, "provider": provider, "model": model,
                    "totals": {"uncachedInputTokens": t[0], "cachedInputTokens": t[1],
                               "cacheCreationTokens": t[2], "outputTokens": t[3], "reasoningTokens": t[4]},
                    "records": b["records"], "sessions": len(sessions.get((day, provider, model), ())),
                    "parts": parts})
    out.sort(key=lambda b: (b["day"], b["provider"], b["model"]))
    return out


# ---------------------------------------------------------------- this machine

CONFIG = os.path.join(CONFIG_DIR, "config")


def read_config():
    cfg = {}
    try:
        with open(CONFIG, encoding="utf-8") as fh:
            for line in fh:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
    except OSError:
        pass
    return cfg


def write_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG, "w", encoding="utf-8") as fh:
        fh.write("# ai-usage: this machine's file name (key) and the name the page shows for it (alias).\n")
        for k in ("key", "alias"):
            if cfg.get(k):
                fh.write("%s=%s\n" % (k, cfg[k]))


def machine(alias=None, save=True):
    """This machine's key and alias. The key is kept from the T3-based exporter when its host id is
    still on disk (state/usage-host-id), else random, and saved so the file keeps its name."""
    cfg = read_config()
    changed = False
    if not cfg.get("key"):
        legacy = os.path.join(HERE, "state", "usage-host-id")
        if os.path.exists(legacy):
            with open(legacy, encoding="utf-8") as fh:
                cfg["key"] = hashlib.sha256(fh.read().strip().encode()).hexdigest()[:8]
        else:
            cfg["key"] = secrets.token_hex(4)
        changed = True
    if alias and cfg.get("alias") != alias:
        cfg["alias"] = alias
        changed = True
    if changed and save:
        write_config(cfg)
    key = os.environ.get("AI_USAGE_KEY") or cfg["key"]
    return key, os.environ.get("AI_USAGE_ALIAS") or cfg.get("alias") or key


def remote_buckets(target, python, since_day, tz_name):
    """Runs this script on another machine over ssh and returns its fresh buckets. Nothing is
    installed there and nothing is written: the script goes in on stdin, the counts come out on stdout."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", target,
           python, "-", "--out", "-", "--tz", tz_name, "--since", since_day or "all"]
    with open(os.path.join(HERE, "collect.py"), "rb") as script:
        run = subprocess.run(cmd, stdin=script, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if run.returncode:
        sys.exit("%s: %s" % (target, run.stderr.decode(errors="replace").strip()[-400:]))
    return json.loads(run.stdout)["buckets"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", help="first day to rescan (YYYY-MM-DD), or 'all'")
    ap.add_argument("--tz", default=os.environ.get("USAGE_TZ", "Australia/Sydney"))
    ap.add_argument("--alias", help="save the name the page shows for this machine, then exit")
    ap.add_argument("--out", help="write here, or to stdout with '-', instead of site/data/hosts/<key>.json, without merging")
    ap.add_argument("--until-ms", type=float, help="ignore records after this time (for comparisons)")
    ap.add_argument("--remote", metavar="SSH_TARGET", help="count another machine's usage over ssh instead of this one's")
    ap.add_argument("--name", help="with --remote: the name the page shows for that machine")
    ap.add_argument("--python", default="python3", help="with --remote: its Python, 3.9 or later")
    args = ap.parse_args(argv)

    if args.remote:
        if not args.name:
            sys.exit("--remote needs --name")
        # A machine counted over ssh keeps no config; its file's name follows from its name.
        key, alias = hashlib.sha256(("remote:" + args.name).encode()).hexdigest()[:8], args.name
    else:
        # A run that writes elsewhere (--out) is a comparison, and leaves the config alone.
        key, alias = machine(args.alias, save=not args.out)
    if args.alias:
        print("%s is shown as %s (%s)" % (key, alias, CONFIG), file=sys.stderr)
        return
    tz = ZoneInfo(args.tz)
    path = os.path.join(HERE, "site", "data", "hosts", "%s.json" % key)
    previous = None
    if not args.out and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            previous = json.load(fh)
        if previous.get("timeZone") and previous["timeZone"] != args.tz:
            sys.exit("%s buckets days in %s, not %s" % (path, previous["timeZone"], args.tz))

    if args.since == "all":
        since_day = None
    elif args.since:
        since_day = args.since
    elif previous and previous.get("buckets"):
        last = max(b["day"] for b in previous["buckets"])
        since_day = (dt.date.fromisoformat(last) - dt.timedelta(days=RESCAN_DAYS)).isoformat()
    else:
        since_day = None
    if since_day:
        midnight = dt.datetime.combine(dt.date.fromisoformat(since_day), dt.time(), tz)
        since_ms = midnight.timestamp() * 1000 - MTIME_SLACK_MS
    else:
        since_ms = 0

    if args.remote:
        fresh = remote_buckets(args.remote, args.python, since_day, args.tz)
    else:
        fresh = aggregate(list(sources(since_ms)), tz, args.until_ms)
    if since_day:
        fresh = [b for b in fresh if b["day"] >= since_day]
    kept = [b for b in (previous or {}).get("buckets", []) if since_day and b["day"] < since_day]
    buckets = sorted(kept + fresh, key=lambda b: (b["day"], b["provider"], b["model"]))
    doc = {"version": 2, "alias": alias,
           "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
           "timeZone": args.tz, "buckets": buckets}
    if args.out == "-":
        json.dump(doc, sys.stdout, separators=(",", ":"), ensure_ascii=False)
        return
    out = args.out or path
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, separators=(",", ":"), ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, out)
    print("%s: %d fresh + %d kept buckets since %s" % (alias, len(fresh), len(kept), since_day or "the start"), file=sys.stderr)
    print(out)


if __name__ == "__main__":
    main()
