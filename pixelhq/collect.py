#!/usr/bin/env python3
"""Pixel HQ collector — READ-ONLY. Builds one JSON snapshot of the fleet.

Sources
  - Kanban outcomes + reviews (JSONL) → XP / level / HP / attributes
  - profile YAML + gateway.pid     → model + gateway state per profile
  - <profile>/state.db (mode=ro)    → last activity, sub-agent sessions
  - ~/.hermes/kanban/boards/*/kanban.db → quests (open cards), blocked cards, event log
  - Prometheus (DCGM + vLLM-style serving metrics) + an OpenAI-compatible /v1/models → "reactor"

Sub-agents / helpers are credited to the bot that spawned them (review field ``parent``; otherwise the
configured orchestrator profile). All free text coming from cards or reviews is clipped here and escaped
in the UI.
"""
from __future__ import annotations

import collections
import colorsys
import contextlib
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

if __name__ == "__main__" and not __package__:  # run as a script: python3 pixelhq/collect.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "pixelhq"
from . import config as cfgmod
from . import dbutil, remote, remote_merge, scoring
from . import profiles as profilemod
from .blockers import ALLOWED as ALLOWED  # re-exported: actions.py and demo.py read the policy from here
from .blockers import read_blockers
from .common import boards, clip, state_db

ACTIVE_WINDOW_S = 10 * 60
EVENT_WINDOW_S = 7 * 24 * 3600

# ---------------------------------------------------------------- profiles
def context() -> tuple[dict, dict]:
    """Read configuration once per request, never while importing a module."""
    return cfgmod.load(), cfgmod.load_roster()


def read_profiles(warnings: list[str] | None = None, cfg: dict | None = None) -> dict:
    cfg = cfgmod.load() if cfg is None else cfg
    return profilemod.list_profiles(Path(cfg["hermes_home"]), warnings)


def read_state(profile: str, cfg: dict | None = None) -> dict:
    cfg = cfgmod.load() if cfg is None else cfg
    db = state_db(profile, cfg)
    res = {"last_activity": None, "last_title": None, "subagent_sessions": 0, "sessions_7d": 0,
           "active": 0, "warnings": []}
    if not db.exists():
        return res
    try:
        with contextlib.closing(dbutil.ro(db)) as con:
            sessions = dbutil.rows(con, "sessions", ["title", "source", "started_at", "last_activity_at",
                                                    "last_activity_description", "ended_at"],
                                   warnings=res["warnings"], source=profile)
        now = time.time()
        mains = [session for session in sessions if session[1] != "subagent"]
        if mains:
            last = max(mains, key=lambda row: row[3] or row[2] or 0)
            res["last_activity"], res["last_title"] = last[3] or last[2], last[0] or last[4]
        res["subagent_sessions"] = sum(source == "subagent" or (title or "").lower().startswith("subagent:")
                                       for title, source, *_ in sessions)
        res["sessions_7d"] = sum((row[2] or 0) > now - 7 * 86400 for row in sessions)
        res["active"] = sum(row[5] is None and (row[3] or row[2] or 0) > now - ACTIVE_WINDOW_S for row in sessions)
    except Exception as exc:  # a failing profile stays visible without activity
        res["error"] = clip(str(exc), 120)
    return res


# ---------------------------------------------------------------- kanban

def read_kanban(cfg: dict | None = None) -> scoring.KanbanIndex:
    cfg = cfgmod.load() if cfg is None else cfg
    return scoring.KanbanIndex.from_boards(boards(cfg), cfg)


# ---------------------------------------------------------------- reactor (GPU + LLM serving)
HTTP_SCHEMES = ("http", "https")
MAX_HTTP_BYTES = 4 << 20  # one Prometheus or model-list answer; a larger one is refused, never buffered


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect may not leave http(s): the default handler would also follow one to ``ftp:``."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme not in HTTP_SCHEMES:
            raise urllib.error.HTTPError(newurl, code, "redirect to an unsupported scheme", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpOnlyRedirects)


def http_json(url: str, timeout: float = 4.0):
    """GET one JSON document over http(s). Other schemes (``file:``, ``ftp:``) and answers over 4 MiB are refused."""
    if urllib.parse.urlsplit(url).scheme not in HTTP_SCHEMES:
        raise ValueError("unsupported URL scheme")
    with _OPENER.open(url, timeout=timeout) as r:
        raw = r.read(MAX_HTTP_BYTES + 1)
    if len(raw) > MAX_HTTP_BYTES:
        raise ValueError("answer too large")
    return json.loads(raw.decode())


def prom(q: str, cfg: dict, state: dict | None = None) -> list:
    """Result vector of one instant query; ``[]`` on any error.

    With ``state``, a connection failure (refused, unreachable, timed out) marks the server as down and the
    remaining queries of that snapshot are skipped instead of each waiting for its own timeout.
    """
    base = cfg["prometheus_url"].rstrip("/")
    if not base or (state is not None and state.get("down")):
        return []
    try:
        d = http_json(f"{base}/api/v1/query?" + urllib.parse.urlencode({"query": q}))
        result = d.get("data", {}).get("result", [])
        return result if isinstance(result, list) else []
    except urllib.error.HTTPError:
        return []  # the server answered: only this query failed
    except OSError:
        if state is not None:
            state["down"] = True
        return []
    except Exception:
        return []


def _sample(result) -> float | None:
    """The value of one Prometheus sample; None when missing, malformed, NaN or infinite.

    Prometheus reports "NaN" for an idle server (0/0 ratios, empty histograms); such values are not valid JSON
    and ``round()`` refuses them, so they must never reach the snapshot.
    """
    try:
        value = float(result["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _instance(result) -> str | None:
    """The ``instance`` label when it is text; anything else (a list or object is no dictionary key) counts as missing."""
    metric = result.get("metric") if isinstance(result, dict) else None
    value = metric.get("instance") if isinstance(metric, dict) else None
    return value if isinstance(value, str) else None


def read_reactor(cfg: dict | None = None) -> dict | None:
    cfg = cfgmod.load() if cfg is None else cfg
    if not cfg["prometheus_url"] and not cfg["model_endpoint"]:
        return None
    state: dict = {}
    nodes: dict[str, dict] = {}
    for key, metric in (("util", "DCGM_FI_DEV_GPU_UTIL"), ("power", "DCGM_FI_DEV_POWER_USAGE")):
        for r in prom(f"avg by (instance)({metric})", cfg, state):
            value = _sample(r)
            if value is not None:
                nodes.setdefault(_instance(r), {})[key] = round(value)
    model = None
    if cfg["model_endpoint"]:
        try:
            model = http_json(cfg["model_endpoint"].rstrip("/") + "/v1/models")["data"][0]["id"]
            model = clip(model, 120, collapse_whitespace=True) if isinstance(model, str) else None
        except Exception:
            model = None

    def one(q: str):
        r = prom(q, cfg, state)
        return _sample(r[0]) if r else None

    p = re.sub(r"[^a-zA-Z0-9_]", "", cfg["metrics_prefix"]) or "vllm"
    srv = {
        "decodeTps": one(f"sum(rate({p}:generation_tokens_total[5m]))"),
        "prefillTps": one(f"sum(rate({p}:prompt_tokens_total[5m]))"),
        "running": one(f"sum({p}:num_requests_running)"),
        "waiting": one(f"sum({p}:num_requests_waiting)"),
        "kv": one(f"max({p}:kv_cache_usage_ratio)"),
        "specAccept": one(f"sum(rate({p}:mtp_accepted_total[15m])) / sum(rate({p}:mtp_drafted_total[15m]))"),
        "ttftP50": one(f"histogram_quantile(0.5, sum by (le)(rate({p}:time_to_first_token_seconds_bucket[15m])))"),
        "pairBroken": one(f"max({p}:pair_broken)"),      # multi-node pair health (TensorFold); None elsewhere
        "pairStalled": one(f"max({p}:pair_stalled)"),
    }
    if srv["kv"] is None:
        srv["kv"] = one(f"max({p}:kv_cache_usage_perc)")
    if srv["kv"] is None:  # 0.0 is a valid reading of an idle cache, so no `or` chain here
        srv["kv"] = one(f"max({p}:gpu_cache_usage_perc)")
    if srv["kv"] is not None and srv["kv"] > 1:
        srv["kv"] = srv["kv"] / 100
    if srv["specAccept"] is None:
        srv["specAccept"] = one(f"sum(rate({p}:spec_decode_num_accepted_tokens_total[15m])) / "
                                f"sum(rate({p}:spec_decode_num_draft_tokens_total[15m]))")
    alias = cfg["node_aliases"] or {}
    return {"nodes": [{"id": alias.get(k, k), **v} for k, v in sorted(nodes.items(), key=lambda kv: str(kv[0]))],
            "model": model, "engine": p, "srv": srv if any(v is not None for v in srv.values()) else None}


def reactor_or_none(cfg: dict, warnings: list[str]) -> dict | None:
    """The reactor panel never takes the snapshot down: an answer of an unexpected shape is one warning."""
    try:
        return read_reactor(cfg)
    except Exception as exc:
        warnings.append(clip(f"reactor: unavailable ({type(exc).__name__})", 120))
        return None


# ---------------------------------------------------------------- assemble
def achievements(b: dict) -> list:
    a = []
    tot = b["p"] + b["r"] + b["f"]
    if b["p"] >= 100:
        a.append(["Centurion", "100+ passed reviews", "good"])
    if b["p"] >= 5 and b["r"] == 0 and b["f"] == 0:
        a.append(["Clean record", f"{b['p']} pass, no revise/fail", "good"])
    if b["summons"] >= 50:
        a.append(["Summoner", f"{b['summons']} sub-agents/helpers reviewed", "good"])
    if b["hallu7d"]:
        a.append(["Mirage", f"{b['hallu7d']}× hallucinated references (7 d)", "bad"])
    if b["blocked"] >= 5:
        a.append(["Gridlock", f"{b['blocked']} blocked quests", "bad"])
    if tot and b["hp"] is not None and b["hp"] < 60:
        a.append(["Battered", f"HP {b['hp']} %", "bad"])
    return a


def _color_for(name: str) -> str:
    h = sum(ord(c) * (i + 7) for i, c in enumerate(name)) % 360
    r, g, b = colorsys.hls_to_rgb(h / 360, 0.55, 0.28)
    return "#%02X%02X%02X" % (int(r * 255), int(g * 255), int(b * 255))


def default_department(rooms: list) -> str | None:
    """Department for a profile that is not in the roster (R3-D1): the first one of the main room, else the first
    in file order (rooms in order, departments in order). Never an id that does not exist; None without departments."""
    found = cfgmod.departments(rooms)
    in_main = [zone for room, zone in found if room.get("main")]
    ordered = in_main or [zone for _room, zone in found]
    return ordered[0]["id"] if ordered else None


def recruit_entry(name: str, role: str, roster: dict, cfg: dict, warnings: list[str]) -> dict | None:
    """Roster entry for a bot that has none (R3-D1): the first department of the main room, flagged ``auto``.

    ``None`` (with a warning) when the roster is a file without any department to put the bot in.
    """
    zone = default_department(roster["rooms"])
    generated = roster.get("rosterSource") == "generated"
    if not generated and zone is None:
        warnings.append(clip(f"roster: no department for new profile {name}", 120))
        return None
    leader = generated and name == cfg["orchestrator_profile"]
    role = "".join(ch for ch in " ".join(str(role or "").split()) if not cfgmod.text_rejected(ch))
    return {"id": name, "cls": clip(role, 40) or "Hermes profile",
            "title": "Recruit", "zone": ("command" if leader else "crew") if generated else zone,
            **({"leader": True} if leader else {}),
            "loc": "", "color": _color_for(name), "auto": True}


def roster_bots(profiles: dict, warnings: list[str] | None = None, *,
                roster: dict | None = None, cfg: dict | None = None) -> list:
    """Keep real/remote entries and auto-recruit local profiles missing from the roster.

    Entries that name a ``source`` belong to another host's bots: ``remote_merge`` places them, never this list.
    """
    roster = cfgmod.load_roster() if roster is None else roster
    cfg = cfgmod.load() if cfg is None else cfg
    warnings = warnings if warnings is not None else []
    bots = []
    for bot in roster["bots"]:
        if bot.get("source"):
            continue
        if bot["id"] in profiles or bot.get("remote"):
            bots.append(dict(bot))
        else:
            warnings.append(clip(f"roster: dropped nonexistent profile {bot['id']}", 120))
    known = {b["id"] for b in bots}
    for name in sorted(profiles):
        if name not in known:
            entry = recruit_entry(name, profiles[name].get("description"), roster, cfg, warnings)
            if entry:
                bots.append(entry)
    return bots


def read_remote(cfg: dict, roster_data: dict, local: list, warnings: list[str]) -> dict:
    """Other hosts' bots, cards and boards (round 5). Their failure never takes the local snapshot down."""
    try:
        sources = remote.fetch_all(cfg.get("remote_sources", []), timeout=cfg.get("remote_timeout_s", 8),
                                   root=cfg["hermes_home"])
        return remote_merge.merge(
            sources, roster_data, local, stale_days=cfg["stale_days"], stale_after=cfg.get("remote_stale_after_s", 300),
            now=time.time(), warnings=warnings,
            recruit=lambda key, role, notes: recruit_entry(key, role, roster_data, cfg, notes))
    except Exception as exc:
        warnings.append(clip(f"remote sources: unavailable ({type(exc).__name__})", 120))
        return {"bots": [], "blockers": [], "boards": [], "sources": [], "consumed": set()}


def collect() -> dict:
    t0 = time.time()
    cfg, roster_data = context()
    reviews, warnings = scoring.parse_reviews([cfg["reviews_path"], cfg["legacy_ledger_path"]])
    warnings.extend(cfg.get("warnings", []))
    warnings.extend(roster_data.get("warnings", []))
    qc_recent = scoring.review_events(reviews, cfg)
    last_qc = {}
    for event in qc_recent:
        if not event["selfReview"]:
            last_qc[event["bot"]] = max(last_qc.get(event["bot"], 0), event["ts"])
    profiles = read_profiles(warnings, cfg)
    kanban = read_kanban(cfg)
    quests = kanban.quests
    since = time.time() - EVENT_WINDOW_S
    kevents = kanban.events
    warnings.extend(kanban.warnings)
    roster = roster_bots(profiles, warnings, roster=roster_data, cfg=cfg)
    merged = read_remote(cfg, roster_data, roster, warnings)
    roster = [bot for bot in roster if bot["id"] not in merged["consumed"]]
    scores = scoring.compute([bot["id"] for bot in roster], kanban, reviews, cfg)
    hallu = collections.Counter(e["bot"] for e in kevents
                                if e["kind"] == "suspected_hallucinated_references" and e["ts"] > since)
    now = time.time()
    bots = []
    for r in roster:
        bid = r["id"]
        score = scores[bid]
        prof = {} if r.get("remote") else profiles.get(bid, {})
        st = read_state(bid, cfg) if not r.get("remote") else {}
        warnings.extend(st.get("warnings", []))
        if st.get("error"):
            warnings.append(clip(f"{bid}: {st['error']}", 120))
        qs = sorted(quests.get(bid, []),
                    key=lambda q: ({"running": 0, "review": 1, "blocked": 2}.get(q["status"], 3), -q["prio"]))
        running = [q for q in qs if q["status"] == "running"]
        blocked = [q for q in qs if q["status"] == "blocked"]
        last = st.get("last_activity")
        active = bool(st.get("active")) or bool(last and now - last < ACTIVE_WINDOW_S)
        if running or active:
            status = "running"
        elif blocked:
            status = "blocked"
        elif prof.get("gateway") and prof["gateway"] != "running":
            status = "offline"
        else:
            status = "idle"
        if running:
            quest = running[0]["title"]
        elif active and st.get("last_title"):
            quest = clip(st["last_title"], 140)
        elif blocked:
            quest = blocked[0]["title"]
        else:
            quest = ""
        b = dict(r, model=prof.get("model") or ("remote" if r.get("remote") else "?"),
                 gateway=prof.get("gateway"), status=status, quest=quest,
                 quests=qs[:12], openQuests=len(qs), blocked=len(blocked),
                 **score, summons=sum(score["summ"]), subSessions=st.get("subagent_sessions", 0),
                 sessions7d=st.get("sessions_7d"),
                 lastActivity=last, lastQc=last_qc.get(bid) or None, hallu7d=hallu.get(bid, 0))
        b["achievements"] = achievements(b)
        bots.append(b)
    bots.extend(merged["bots"])
    blockers, berrs = read_blockers(cfg, roster_data)
    warnings.extend(clip(error, 120) for error in berrs)
    known = {b["id"] for b in bots}
    events = [e for e in (qc_recent + kevents) if e["bot"] in known]
    events.sort(key=lambda e: e["ts"], reverse=True)
    return {"generated": now, "bots": bots, "reactor": reactor_or_none(cfg, warnings), "events": events[:40],
            "blockers": blockers, "boardErrors": berrs, "warnings": warnings,
            "remoteSources": merged["sources"], "remoteBlockers": merged["blockers"], "remoteBoards": merged["boards"],
            "unassigned": {k: len(v) for k, v in quests.items() if k not in known},
            "cfg": cfgmod.public(cfg, roster_data), "collectMs": round(1000 * (time.time() - t0))}


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=1))
