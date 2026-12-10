#!/usr/bin/env python
"""
Browser GUI for mcroute: pick the multicast, where it enters and where it should
leave, then watch each IPX / NATX hop get mapped, routed and bitrate-verified.

    python mcroute_gui.py            # http://127.0.0.1:5050

All the routing and every check is mcroute.route_one -- this file only runs it on
a worker thread and relays its progress events to the page.  Same rules as the
CLI: dry run unless Live is chosen, one run at a time, failures roll back.

Listens on 127.0.0.1 only: it writes to shared routers, so it is not offered to
the rest of the network unless --host says so.
"""
import argparse
import functools
import ipaddress
import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, render_template, request

import mcroute
from mcast_lib import Box
from topology import Topology

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True      # page edits show without a restart

_lock = threading.Lock()
JOB = {"id": 0, "running": False, "ok": None, "events": [], "params": None}
# Update in progress (update_mcroute.ps1): no new runs or writes start, so the app
# can be stopped once the run in progress and any one-off writes have finished.
# Stopping mid-run would leave half a route on shared boxes.
DRAIN = {"on": False, "since": None}
WRITES = {"n": 0}                       # one-off writes (remove, port speed / label) in flight


# Built as mcroute.exe (PyInstaller) the code unpacks to a temp dir on every start,
# so run history must live next to the .exe, not next to the code.
RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(
    sys.executable if getattr(sys, "frozen", False) else __file__)), "runs")


def _add(kind, **data):
    with _lock:
        ev = dict(seq=len(JOB["events"]), t=time.time(), kind=kind, **data)
        JOB["events"].append(ev)
        path = JOB.get("logfile")
    # Every run is kept on disk: the page only holds the latest one, and a
    # failure was once lost because the next run (an undo) replaced it.
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev) + "\n")
        except OSError:
            pass


def _client():
    """Who is asking: the PC's address.  Good enough on the lab network to tell
    people apart; there are no user accounts."""
    return request.remote_addr or "?"


def _busy_error():
    """409 body for a second person who tries to start a run."""
    who, t0 = JOB.get("owner") or "someone", JOB.get("started")
    when = time.strftime(" at %H:%M", time.localtime(t0)) if t0 else ""
    return jsonify(success=False, error="a run is already in progress (started by %s%s); "
                   "wait for it to finish" % (who, when), owner=who), 409


def _draining():
    """503 body while an update is waiting to restart the app, else None.
    Called with _lock held."""
    if DRAIN["on"]:
        return jsonify(success=False, error="the app is being updated and restarts in "
                       "a moment -- nothing new can start until then; try again in a "
                       "minute", updating=True), 503
    return None


def _one_off_write(fn):
    """Wrap a POST handler that writes to a box outside a run: refused while an
    update is draining, and counted so the update waits for it to finish."""
    @functools.wraps(fn)
    def wrapped(*a, **kw):
        if request.method != "POST":
            return fn(*a, **kw)
        with _lock:
            refused = _draining()
            if refused:
                return refused
            WRITES["n"] += 1
        try:
            return fn(*a, **kw)
        finally:
            with _lock:
                WRITES["n"] -= 1
    return wrapped


def _not_owner():
    """403 when someone other than the run's owner tries to steer it, else None.
    Called with _lock held."""
    owner = JOB.get("owner")
    if owner and owner != _client():
        return jsonify(success=False, error="only %s, who started this run, can stop it "
                       "or answer its questions" % owner), 403
    return None


class StopRun(BaseException):
    """Raised from the log/event callbacks when the user stops a dry run.
    BaseException so the engine's `except Exception` handlers don't swallow it."""


def _check_stop():
    if JOB.get("stop"):
        raise StopRun()


ASK_TIMEOUT_S = 600
CHOICES = ("replace", "keep", "abort")


def _ask(**question):
    """mcroute's on_copy callback: put the question to the page and wait for the
    answer (POST /api/answer).  No answer in ASK_TIMEOUT_S = abort."""
    _check_stop()
    with _lock:
        JOB["ask_seq"] = JOB.get("ask_seq", 0) + 1
        JOB["answer"] = None
        JOB["answered"] = threading.Event()
        done, seq = JOB["answered"], JOB["ask_seq"]
    _add("ask", ask=seq, **question)
    if not done.wait(ASK_TIMEOUT_S):
        _add("log", line="    no answer in %d min -- aborting this stream" % (ASK_TIMEOUT_S // 60))
    with _lock:
        choice = JOB.get("answer") or "abort"
        JOB["answered"] = None
    _check_stop()
    if JOB.get("cancel"):                   # Cancel + revert pressed while asking
        _add("answered", ask=seq, choice="cancel")
        raise mcroute.Cancelled("cancelled by user")
    _add("answered", ask=seq, choice=choice)
    _add("log", line="    you chose: %s" % choice.upper())
    return choice


def _worker(p):
    def log(line):
        _check_stop()
        _add("log", line=line)

    def event(kind, **data):
        _check_stop()
        _add(kind, **data)

    try:
        ok, _, flow_ok = mcroute.route_sets(
            Topology(), p["flows"], p["src_box"], p["in_port"],
            p["dst_box"], p["vlan"], p["live"], p["undo"], p["bitrate"],
            log=log, out_port=p["out_port"], event=event, atomic=p["atomic"],
            on_copy=_ask, cancel=lambda: bool(JOB.get("cancel")))
        _add("summary", flow_ok=flow_ok)
        if JOB.get("cancel"):
            _add("log", line="")
            _add("log", line="CANCELLED by user" + (
                " -- the Remove stopped part-way; what it had removed stays removed"
                if p["undo"] else " -- everything this run wrote was reverted (see above)"))
            _add("cancelled", undo=p["undo"])
    except StopRun:
        _add("log", line="STOPPED by user (dry run, nothing was written)")
        _add("stopped")
        ok = False
    except Exception as exc:                       # topology / login failures
        _add("log", line="ERROR: %s" % exc)
        _add("log", line=traceback.format_exc())
        _add("hop_fail", hop=None, ip=None, error=str(exc))
        ok = False
    with _lock:
        JOB["ok"] = ok
        JOB["running"] = False
    _add("done", ok=ok)


def _batch_worker(P):
    """A route list: groups of streams, each with its own From / To pair, run one
    after the other as one job.  Best effort across groups (within a group the
    usual rules hold).  Cancel + revert reverts every group, finished or not:
    their journals are shared through `keep`."""
    def log(line):
        _check_stop()
        _add("log", line=line)

    def event(kind, **data):
        _check_stop()
        _add(kind, **data)

    keep, items = [], P["items"]
    item_ok = [False] * len(items)
    cancel = lambda: bool(JOB.get("cancel"))
    try:
        for g, grp in enumerate(P["groups"]):
            if cancel():
                break
            p = grp["params"]
            _add("log", line="")
            _add("log", line="#" * 72)
            _add("log", line="GROUP %d of %d: %s -> %s, %d stream(s)" % (
                g + 1, len(P["groups"]), p["src_box"], p["dst_box"], len(p["flows"])))
            _add("group_start", group=g, groups=len(P["groups"]), items=grp["items"],
                 src_box=p["src_box"], dst_box=p["dst_box"])
            try:
                _, _, flow_ok = mcroute.route_sets(
                    Topology(), p["flows"], p["src_box"], p["in_port"], p["dst_box"],
                    P["vlan"], P["live"], P["undo"], P["bitrate"], log=log,
                    out_port=None, event=event, atomic=P["atomic"], on_copy=_ask,
                    cancel=cancel, keep=keep)
            except StopRun:
                raise
            except Exception as exc:               # topology / login: this group only
                _add("log", line="ERROR (group %d): %s" % (g + 1, exc))
                _add("hop_fail", hop=None, ip=None, error=str(exc))
                flow_ok = [False] * len(grp["items"])
            for j, i in enumerate(grp["items"]):
                item_ok[i] = flow_ok[j]
            _add("group_done", group=g, items=grp["items"], flow_ok=flow_ok)
        if cancel():
            n = sum(j.count() for j in keep)
            if n:                                  # cancelled between two groups
                _add("log", line="")
                _add("log", line="CANCELLED by user -- reverting %d write(s) of the groups already routed" % n)
                for j in reversed(keep):
                    j.rollback(log)
            item_ok = [False] * len(items)
            _add("log", line="")
            _add("log", line="CANCELLED by user" + (
                " -- the Remove stopped part-way; what it had removed stays removed"
                if P["undo"] else " -- everything this run wrote was reverted (see above)"))
            _add("cancelled", undo=P["undo"])
        _add("batch_done", item_ok=item_ok)
        ok = all(item_ok)
    except StopRun:
        _add("log", line="STOPPED by user (dry run, nothing was written)")
        _add("stopped")
        ok = False
    except Exception as exc:
        _add("log", line="ERROR: %s" % exc)
        _add("log", line=traceback.format_exc())
        ok = False
    with _lock:
        JOB["ok"] = ok
        JOB["running"] = False
    _add("done", ok=ok)


def _batch_params(body):
    """Route list -> groups by (From box, To box), each validated like a normal
    multi-stream run before anything starts."""
    items = body.get("items") or []
    if not items:
        raise ValueError("the route list is empty")
    if len(items) > MAX_FLOWS:
        raise ValueError("at most %d streams per run" % MAX_FLOWS)
    common = dict(atomic=body.get("atomic", False) is True,
                  vlan=_int_or_none(body.get("vlan"), "VLAN"),
                  bitrate=_int_or_none(body.get("bitrate"), "expected bitrate") or 0,
                  live=bool(body.get("live")), undo=bool(body.get("undo")))
    t = Topology()
    by = {}
    for i, it in enumerate(items):
        src, dst = (it.get("src_box") or "").strip(), (it.get("dst_box") or "").strip()
        name = "%s (item %d)" % (it.get("mcast") or "?", i + 1)
        for box in (src, dst):
            if box not in t.boxes:
                raise ValueError("%s: %s is not in boxes.csv" % (name, box or "no router"))
        if _int_or_none(it.get("out_port"), "%s To port" % name) is None:
            raise ValueError("%s: pick its To port" % name)
        if it.get("in_port") in (None, "") and it.get("src_idx") in (None, ""):
            raise ValueError("%s: needs its From port or an index" % name)
        by.setdefault((src, dst), []).append(i)
    groups = []
    for (src, dst), ii in by.items():
        try:
            p = _params(dict(kind="multi", src_box=src, dst_box=dst, flows=[
                dict(mcast=items[i].get("mcast"), srcip=items[i].get("srcip"),
                     in_port=items[i].get("in_port"), src_idx=items[i].get("src_idx"),
                     out_port=items[i].get("out_port"), reuse_idx=items[i].get("reuse_idx"),
                     reuse_mcast=items[i].get("reuse_mcast")) for i in ii], **common))
        except ValueError as exc:
            raise ValueError("%s -> %s: %s" % (src, dst, exc))
        groups.append(dict(items=ii, params=p))
    flows = [dict(mcast=it.get("mcast")) for it in items]
    return dict(kind="batch", groups=groups, items=items, flows=flows,
                mcast=items[0].get("mcast"), **common)


# ------------------------------------------------------------------ helpers
def _int_or_none(v, name):
    if v in (None, ""):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number" % name)


MAX_FLOWS = 64


def _ip(value, what):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        raise ValueError("%s %r is not an IPv4 address" % (what, value))


KINDS = ("single", "multi")


def _flows(body, default_src):
    """Single multicast -> one flow.  Multiple streams -> independent multicasts,
    each labelled by its own address, each optionally with its own in port, out
    port and existing index (row -> flow keys in_port / out_port / src_idx;
    _params fills in the defaults).  A 2110 source is just multiple streams with
    "all or nothing" on; the CLI's --flows still takes essence labels."""
    kind = body.get("kind") or ("multi" if len(body.get("flows") or []) > 1 else "single")
    if kind not in KINDS:
        raise ValueError("unknown mode %r" % kind)
    raw = body.get("flows") or [dict(mcast=body.get("mcast"))]
    if kind == "single" and len(raw) != 1:
        raise ValueError("single multicast mode routes exactly one multicast")
    flows, seen = [], set()
    for n, f in enumerate(raw, 1):
        what = "multicast" if kind == "single" else "row %d" % n
        mc = _ip(f.get("mcast"), what)
        if not mc or not ipaddress.IPv4Address(mc).is_multicast:
            raise ValueError("%s: multicast must be an IPv4 address in 224.0.0.0/4" % what)
        ports = {}
        if kind == "multi":
            for key, name in (("in_port", "in port"), ("out_port", "out port"),
                              ("src_idx", "index"), ("reuse_idx", "slot to take over")):
                v = _int_or_none(f.get(key), "%s %s" % (what, name))
                if v is not None:
                    ports[key] = v
        # one multicast may go out several ports, but only once per port
        key = (mc, ports.get("out_port"))
        if key in seen:
            raise ValueError("%s is listed twice%s" % (
                mc, " for out port %s" % key[1] if key[1] is not None else ""))
        seen.add(key)
        if f.get("reuse_mcast"):
            ports["reuse_mcast"] = _ip(f.get("reuse_mcast"), "%s slot's old multicast" % what)
        flows.append(dict(label=mc if kind == "multi" else None, mcast=mc,
                          srcip=_ip(f.get("srcip"), "%s source IP" % what) or default_src,
                          **ports))
    if not flows:
        raise ValueError("enter a multicast")
    if len(flows) > MAX_FLOWS:
        raise ValueError("at most %d multicasts per run" % MAX_FLOWS)
    return kind, flows


def _params(body):
    srcip = _ip(body.get("srcip"), "source IP")
    kind, flows = _flows(body, srcip)
    p = dict(
        kind=kind, flows=flows, mcast=flows[0]["mcast"], srcip=srcip,
        # Multiple streams: best effort unless "all or nothing" is ticked (tick
        # it for a 2110 source -- one with an essence missing is broken).
        atomic=(kind == "single" or body.get("atomic", False) is True),
        src_box=(body.get("src_box") or "").strip(),
        dst_box=(body.get("dst_box") or "").strip(),
        in_port=_int_or_none(body.get("in_port"), "in port"),
        out_port=_int_or_none(body.get("out_port"), "out port"),
        src_idx=_int_or_none(body.get("src_idx"), "existing source index"),
        reuse_idx=_int_or_none(body.get("reuse_idx"), "slot to take over"),
        vlan=_int_or_none(body.get("vlan"), "VLAN"),
        bitrate=_int_or_none(body.get("bitrate"), "expected bitrate") or 0,
        live=bool(body.get("live")), undo=bool(body.get("undo")),
    )
    if not p["src_box"] or not p["dst_box"]:
        raise ValueError("source and destination boxes are required")
    if kind == "multi":
        # Per row: own in port, else read from its own index, else the default.
        # Own out port, else the default (None = end of path).
        for f in flows:
            if "in_port" not in f:
                f["in_port"] = None if "src_idx" in f else p["in_port"]
            f.setdefault("out_port", p["out_port"])
            if f["in_port"] is None and "src_idx" not in f:
                raise ValueError("%s: needs an in port (its own or the default) or an index" % f["mcast"])
        by_mc = {}
        for f in flows:
            if by_mc.setdefault(f["mcast"], f["in_port"]) != f["in_port"]:
                raise ValueError("%s: one multicast cannot enter on two ports in one run" % f["mcast"])
        if len({f["mcast"] for f in flows}) < len(flows):
            for f in flows:                     # same address twice: tell the rows apart
                f["label"] = "%s>p%s" % (f["mcast"], f["out_port"])
    elif p["in_port"] is None and p["src_idx"] is None:
        raise ValueError("in port is required unless an existing source index is given")
    if p["src_idx"] is not None:
        if kind != "single":
            raise ValueError("an existing source index only applies to a single multicast")
        flows[0]["src_idx"] = p["src_idx"]
    if p["reuse_idx"] is not None:
        if kind != "single":
            raise ValueError("a slot to take over is given per row for multiple streams")
        if p["undo"]:
            raise ValueError("a slot to take over only applies to Route")
        flows[0]["reuse_idx"] = p["reuse_idx"]
        flows[0]["reuse_mcast"] = _ip(body.get("reuse_mcast"), "slot's old multicast")
    return p


# ------------------------------------------------------------------ routes
@app.route("/")
def index():
    return render_template("mcroute_gui.html")


@app.route("/api/topology")
def topology():
    t = Topology()
    return jsonify(success=True, boxes=sorted(t.boxes.values(), key=lambda b: b["ip"]),
                   links=[dict(a=a, pa=pa, b=b, pb=pb) for a, pa, b, pb in t.links])


@app.route("/api/path")
def path():
    """Topology-only preview: no device is contacted."""
    try:
        t = Topology()
        src, dst = request.args.get("from", ""), request.args.get("to", "")
        in_port = _int_or_none(request.args.get("in_port"), "in port")
        out_port = _int_or_none(request.args.get("out_port"), "out port")
        hops = t.path(src, dst)
        out = []
        for n, (ip, i, o) in enumerate(hops):
            if n == 0 and i is None:
                i = in_port
            if n == len(hops) - 1 and out_port is not None:
                o = out_port
            out.append(dict(ip=ip, in_port=i, out_port=o,
                            model=t.boxes.get(ip, {}).get("model", "")))
        return jsonify(success=True, hops=out)
    except Exception as exc:
        return jsonify(success=False, error=str(exc))


# ------------------------------------------------------------------ ports
# One logged-in Box per router, kept between requests (a g3 login is ~1.6 s), and
# its port numbers read once (that needs the crosspoint table, 1-6 s); labels and
# states are then batched GETs of ~0.1 s (2026-11-09).  A failed call drops the
# Box and retries once with a fresh login.
_pool, _pool_lock = {}, threading.Lock()


def _with_box(ip, fn):
    with _pool_lock:
        ent = _pool.setdefault(ip, {"box": None, "ports": None, "lock": threading.Lock()})
    with ent["lock"]:
        for attempt in (0, 1):
            try:
                if ent["box"] is None:
                    ent["box"] = Box(ip)
                if ent["ports"] is None:
                    ent["ports"] = ent["box"].port_numbers()
                return fn(ent["box"], ent["ports"])
            except Exception:
                ent["box"] = ent["ports"] = None
                if attempt:
                    raise


def _box_arg(ip):
    ip = (ip or "").strip()
    if ip not in Topology().boxes:
        raise ValueError("%s is not in boxes.csv" % (ip or "no box"))
    return ip


def _peers():
    peers = {}
    for a, pa, b, pb in Topology().links:
        peers.setdefault(a, {})[pa] = "%s p%s" % (b, pb)
        peers.setdefault(b, {})[pb] = "%s p%s" % (a, pa)
    return peers


# g3 keeps each port's configured speed in a json varid (307) that the box serves
# slowly: ~10 s for 32 ports in one batched read (168.41, 2026-11-09).  It is read
# once per box in the background on a session of its own (so the pool is not held)
# and kept; a speed change from this page updates it.  Until it lands, g3 rows have
# no "set" speed and the reply says cfg_pending.
_cfg, _cfg_lock = {}, threading.Lock()


def _g3_cfg(ip, ports):
    with _cfg_lock:
        c = _cfg.get(ip)
        if c is None:
            c = _cfg[ip] = {"ports": {}, "busy": True}
            threading.Thread(target=_fill_g3_cfg, args=(ip, list(ports), c), daemon=True).start()
        return c


def _fill_g3_cfg(ip, ports, c):
    try:
        b = Box(ip)
        vid = Box.SPEED_VARID["g3"]
        r = b.get([("%s.%d@j" % (vid, p - 1), "json") for p in ports])
        for p in ports:
            j = r.get("%s.%d@j" % (vid, p - 1)) or {}
            c["ports"][p] = (str((j.get("state") or {}).get("value", "")),
                             [(str(x.get("value")), x.get("label", "")) for x in j.get("options", [])])
    except Exception:
        with _cfg_lock:                      # try again on the next read
            _cfg.pop(ip, None)
    finally:
        c["busy"] = False


def _overview(ip, peers):
    """Every port of one box: label, links.csv peer, up/down, actual speed, the
    speed it is set to, rx/tx.  Batched read-only GETs, ~0.1-0.5 s once the
    box's session and port list are pooled."""
    try:
        model, family, ps = _with_box(ip, lambda b, ports: (
            b.model, b.family, b.ports_overview(speed_cfg=b.family == "exe", ports=ports)))
        pending = False
        if family == "g3":
            c = _g3_cfg(ip, [p["port"] for p in ps])
            pending = c["busy"]
            for p in ps:
                got = c["ports"].get(p["port"])
                if got:
                    p["speed_cfg"] = got[0]
                    p["speed_options"] = [dict(value=v, label=l) for v, l in got[1]]
        for p in ps:
            opts = {o["value"]: o["label"] for o in p["speed_options"]}
            p["speed_set"] = opts.get(p["speed_cfg"]) if p["speed_cfg"] is not None else None
            p["peer"] = peers.get(p["port"], "")
        return dict(ip=ip, model=model, family=family, error=None, t=time.time(),
                    ports=ps, cfg_pending=pending)
    except Exception as exc:
        return dict(ip=ip, model="", family="", ports=[], error=str(exc), t=time.time(),
                    cfg_pending=False)


@app.route("/api/ports")
def ports():
    """?box=<ip>: that box's ports; no box (or *): every box in parallel.
    Read live on every call, read-only."""
    t = Topology()
    box = (request.args.get("box") or "").strip()
    if box and box != "*" and box not in t.boxes:
        return jsonify(success=False, error="%s is not in boxes.csv" % box), 400
    ips = [box] if box and box != "*" else sorted(t.boxes)
    peers = _peers()
    with ThreadPoolExecutor(max_workers=len(ips)) as ex:
        res = list(ex.map(lambda ip: _overview(ip, peers.get(ip, {})), ips))
    return jsonify(success=True, boxes=res)


@app.route("/api/discovery")
def discovery():
    """?box=&port=: the source discovery table of one ingress port -- every
    (multicast, source IP, VLAN) the box sees arriving there, its mapped index if
    one exists, and that mapping's detected bandwidth.  Read-only.  Not being
    listed here does not prove a stream is absent (239.123.10.8, 2026-09-24)."""
    try:
        ip, port = _box_arg(request.args.get("box")), int(request.args.get("port"))

        def read(b, ports):
            if port not in ports:
                raise ValueError("%s has no port %d" % (ip, port))
            seen = {}                       # the g3 table can list a stream twice
            for r in b.discovery(port):
                k = (r["mcast"], r["srcip"], r["vlan"])
                if k not in seen or (r["mapped"] and not seen[k]["mapped"]):
                    seen[k] = r
            rows = list(seen.values())
            idxs = sorted({r["mapped"] for r in rows if r["mapped"]})
            bw = b.get([("%s.%d@i" % (b.v["bw"], i - 1), "integer") for i in idxs]) if idxs else {}
            for r in rows:
                r["bw_kbps"] = bw.get("%s.%d@i" % (b.v["bw"], r["mapped"] - 1)) if r["mapped"] else None
            return b.model, b.port_labels([port])[port], rows
        model, label, rows = _with_box(ip, read)
        return jsonify(success=True, ip=ip, port=port, model=model, label=label,
                       t=time.time(), sources=rows)
    except Exception as exc:
        return jsonify(success=False, error=str(exc))


def _parse_idxs(q):
    """ "1320", "1320-1330", "1320, 1325, 1400-1402" -> sorted displayed indexes."""
    out = set()
    for part in q.replace(" ", "").split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        if not a.isdigit() or (b and not b.isdigit()):
            raise ValueError("index search: use numbers, ranges and commas, e.g. 1320 or 1320-1330, 1400")
        lo, hi = int(a), int(b or a)
        if lo < 1 or hi < lo:
            raise ValueError("index search: %s is not a valid index or range (indexes start at 1)" % part)
        out.update(range(lo, hi + 1))
        if len(out) > MAX_SRC_HITS:
            raise ValueError("index search: at most %d indexes at a time" % MAX_SRC_HITS)
    if not out:
        raise ValueError("type an index, a range or a list, e.g. 1320 or 1320-1330")
    return sorted(out)


def _find_sources(ip, q, peers, idxs=None):
    """Every source mapping on one box whose multicast matches q (a full address
    = exact, else a substring such as "239.16.242."), or -- with idxs -- the
    mappings at those displayed indexes (empty ones listed as empty), with its
    source IP, ingress port, VLAN, detected bandwidth and every port it is routed
    out of.  Read-only: the slot table (fresh, 8-32 batched GETs; by index just
    the asked slots), one batched read of the matches and one crosspoint read
    (the whole box on both families)."""
    try:
        def read(b, ports):
            v, rows, empty = b.v, [], []
            if idxs is not None:
                ok = [i for i in idxs if i <= v["max_sources"]]
                # just the asked slots, not the whole table
                r = b.get([("%s.%d@s" % (v["mcast"], i - 1), "string") for i in ok])
                slots = {i: (r.get("%s.%d@s" % (v["mcast"], i - 1)) or "").strip() for i in ok}
                empty = [i for i in ok if not slots[i]]
                hits = [i for i in ok if slots[i]]
            else:
                b._slots = None              # pooled box: never search a stale table
                full = q.count(".") == 3 and all(q.split("."))   # "239.16.242." is a prefix
                table = b.slot_table()
                hits = sorted(i for i, m in table.items()
                              if m and (m == q if full else q in m))[:MAX_SRC_HITS]
                slots = {i: table[i] for i in hits}
            if hits:
                keys = lambda i: [("%s.%d@s" % (v["srcip"], i - 1), "string"),
                                  ("%s.%d@i" % (v["ingress"], i - 1), "integer"),
                                  ("%s.%d@i" % (v["vlan"], i - 1), "integer"),
                                  ("%s.%d@i" % (v["bw"], i - 1), "integer")]
                r = b.get([k for i in hits for k in keys(i)])
                state = b.crosspoints(1).get("state", {})
                out = {}
                for port, ins in state.items():
                    for i in ins:
                        out.setdefault(str(i), []).append(int(port))
                for i in hits:
                    k = keys(i)
                    rows.append(dict(idx=i, mcast=slots[i], srcip=r.get(k[0][0]),
                                     ingress=r.get(k[1][0]), vlan=r.get(k[2][0]),
                                     bw_kbps=r.get(k[3][0]) or 0,
                                     routed=sorted(out.get(str(i), []))))
            used = sorted({x["ingress"] for x in rows if x["ingress"]} |
                          {p for x in rows for p in x["routed"]})
            labels = b.port_labels(used) if used else {}
            return (b.model, rows, {p: dict(label=labels.get(p, ""), peer=peers.get(p, "")) for p in used},
                    empty, v["max_sources"])
        model, rows, pinfo, empty, mx = _with_box(ip, read)
        return dict(ip=ip, model=model, error=None, sources=rows, empty=empty, max_sources=mx,
                    ports={str(p): x for p, x in pinfo.items()},
                    truncated=idxs is None and len(rows) >= MAX_SRC_HITS)
    except Exception as exc:
        return dict(ip=ip, model="", error=str(exc), sources=[], empty=[], ports={}, truncated=False)


MAX_SRC_HITS = 400


@app.route("/api/sources")
def sources():
    """?box=<ip>|*&q=<multicast or part of one>: matching source mappings and where
    each is routed, on one box or every box in parallel.  &by=idx: q is displayed
    indexes instead ("1320", "1320-1330", "1320,1400").  Read-only."""
    t = Topology()
    q = (request.args.get("q") or "").strip()
    by_idx = request.args.get("by") == "idx"
    idxs = None
    if by_idx:
        try:
            idxs = _parse_idxs(q)
        except ValueError as exc:
            return jsonify(success=False, error=str(exc))
    elif len(q) < 3 or not all(c.isdigit() or c == "." for c in q):
        return jsonify(success=False, error="type a multicast address, or at least 3 characters of one (e.g. 239.16.242.)")
    box = (request.args.get("box") or "").strip()
    if box and box != "*" and box not in t.boxes:
        return jsonify(success=False, error="%s is not in boxes.csv" % box)
    ips = [box] if box and box != "*" else sorted(t.boxes)
    peers = _peers()
    with ThreadPoolExecutor(max_workers=len(ips)) as ex:
        res = list(ex.map(lambda ip: _find_sources(ip, q, peers.get(ip, {}), idxs), ips))
    return jsonify(success=True, q=q, by="idx" if by_idx else "mcast", t=time.time(), boxes=res)


def _run_items(path):
    """One live route/remove run log -> (params, [item]), each item with its
    own outcome.  List runs carry it in batch_done; a Route-page run is read per
    stream: it finished on the last hop and was not rolled back."""
    ev = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                ev.append(json.loads(line))
            except ValueError:
                pass
    if not ev or ev[0].get("kind") != "params":
        return None, []
    p = ev[0]["params"]
    p["_finished"] = any(e["kind"] == "done" for e in ev)
    if p.get("kind") == "batch":
        ok = next((e["item_ok"] for e in ev if e["kind"] == "batch_done"), [])
        items = [dict(src_box=i.get("src_box"), in_port=str(i.get("in_port") or ""),
                      src_idx=str(i.get("src_idx") or ""), mcast=i.get("mcast"),
                      srcip=i.get("srcip") or "", dst_box=i.get("dst_box"),
                      out_port=str(i.get("out_port") or ""),
                      ok=bool(ok[n]) if n < len(ok) else False)
                 for n, i in enumerate(p.get("items", []))]
        return p, items
    flows = p.get("flows") or []
    path_ev = next((e for e in ev if e["kind"] == "path"), None)
    last = len(path_ev["hops"]) - 1 if path_ev else -1
    rolled = {k for e in ev if e["kind"] == "rollback_done" for k in e.get("flows", [])}
    finished = {e.get("flow") for e in ev if e["kind"] == "hop_done" and e.get("hop") == last}
    done_ok = any(e["kind"] == "done" and e.get("ok") for e in ev)
    items = []
    for k, f in enumerate(flows):
        idx = f.get("src_idx") if f.get("src_idx") is not None else p.get("src_idx")
        inp = f.get("in_port") if f.get("in_port") is not None else p.get("in_port")
        outp = f.get("out_port") if f.get("out_port") is not None else p.get("out_port")
        ok = k not in rolled and (k in finished or (done_ok and p.get("undo")))
        items.append(dict(src_box=p.get("src_box"), in_port=str(inp or "") if idx is None else "",
                          src_idx=str(idx or ""), mcast=f.get("mcast"),
                          srcip=f.get("srcip") or p.get("srcip") or "", dst_box=p.get("dst_box"),
                          out_port=str(outp or ""), ok=bool(ok)))
    return p, items


@app.route("/api/history")
def history():
    """Live route runs from runs/, newest first, each stream with its outcome and
    whether a later live Remove took it out again.  Read-only (log files only)."""
    limit = min(int(request.args.get("limit", 100)), 500)
    names = sorted((n for n in os.listdir(RUNS_DIR) if n.endswith(("_route_live.jsonl", "_undo_live.jsonl"))),
                   reverse=True) if os.path.isdir(RUNS_DIR) else []
    key = lambda i: (i["src_box"], i["mcast"], i["srcip"], i["dst_box"], i["out_port"])
    removed, newest, routes = {}, set(), []
    for n in names:                          # newest first
        try:
            p, items = _run_items(os.path.join(RUNS_DIR, n))
        except Exception:
            continue
        if p is None:
            continue
        stamp = n[:15]
        if n.endswith("_undo_live.jsonl"):
            for i in items:
                if i["ok"]:
                    removed.setdefault(key(i), stamp)    # newest removal wins
            continue
        for i in items:
            r = removed.get(key(i))
            i["removed"] = r if r and r > stamp else ""
            i["pending"] = not p["_finished"]
            i["newer"] = key(i) in newest       # routed again by a later run
            if i["ok"]:
                newest.add(key(i))
        if len(routes) < limit:
            routes.append(dict(file=n, stamp=stamp, kind="list" if p.get("kind") == "batch" else "route",
                               items=items))
    return jsonify(success=True, runs=routes)


@app.route("/api/reuse")
def reuse():
    """GET ?box=&limit=: idle mappings on `box` that could be taken over when its
    IGMP table is full (see Box.reuse_candidates).  Read-only."""
    try:
        ip = _box_arg(request.args.get("box"))
        limit = max(1, min(100, int(request.args.get("limit", 30))))
        r = _with_box(ip, lambda b, _: b.reuse_candidates(limit))
        return jsonify(success=True, box=ip, **r)
    except Exception as exc:
        return jsonify(success=False, error=str(exc))


@app.route("/api/source/remove", methods=["POST"])
@_one_off_write
def source_remove():
    """POST {box, idx, mcast, live_ok}: delete one source mapping.  Shared
    equipment, so: refused while a route run is going; the slot must still hold
    the multicast the page showed (a stale table never deletes the wrong entry);
    a stream with detected bandwidth needs live_ok (the page makes the user type
    it); every port it is routed out of is un-routed first, one diffed write per
    port, then the slot is cleared and read back.  Everything needed to recreate
    the mapping by hand goes to runs/ -- also when it fails halfway."""
    body = request.json or {}
    rec = {}
    try:
        ip, idx = _box_arg(body.get("box")), int(body.get("idx"))
        want = (body.get("mcast") or "").strip()
        with _lock:
            if JOB["running"]:
                return jsonify(success=False, error="a route run is in progress"), 409

        def remove(b, _):
            v, i = b.v, idx - 1
            b._slots = None
            k = {"mcast": "%s.%d@s" % (v["mcast"], i), "srcip": "%s.%d@s" % (v["srcip"], i),
                 "ingress": "%s.%d@i" % (v["ingress"], i), "vlan": "%s.%d@i" % (v["vlan"], i),
                 "bw": "%s.%d@i" % (v["bw"], i)}
            r = b.get([(x, "string" if x.endswith("@s") else "integer") for x in k.values()])
            cur = {n: r.get(x) for n, x in k.items()}
            if not cur["mcast"]:
                raise ValueError("idx %d on %s is already empty" % (idx, ip))
            if cur["mcast"] != want:
                raise ValueError("idx %d on %s now holds %s, not %s -- search again"
                                 % (idx, ip, cur["mcast"], want))
            state = b.crosspoints(1).get("state", {})
            routed = sorted(int(p) for p, xs in state.items() if str(idx) in [str(x) for x in xs])
            rec.update(idx=idx, before=cur, routed=routed, unrouted=[], cleared=False)
            if (cur["bw"] or 0) > 0 and not body.get("live_ok"):
                raise ValueError("idx %d carries %s Kbps -- not removed" % (idx, cur["bw"]))
            for p in routed:
                b.unroute_many(p, [idx])
                rec["unrouted"].append(p)
            b.clear_source(idx)
            after = b.get([(k["mcast"], "string")]).get(k["mcast"])
            if after:
                raise RuntimeError("%s: idx %d still reads %s after clearing" % (ip, idx, after))
            rec["cleared"] = True
            return rec
        _with_box(ip, remove)
        _audit("srcremove", ip, 0, rec, tag="idx%d" % idx)
        return jsonify(success=True, **rec)
    except Exception as exc:
        if rec:
            _audit("srcremove", body.get("box", ""), 0, dict(rec, error=str(exc)), tag="idx%s" % body.get("idx"))
        return jsonify(success=False, error=str(exc), **rec)



def _audit(kind, ip, port, rec, tag=None):
    """Every change made from the ports panel is kept in runs/."""
    os.makedirs(RUNS_DIR, exist_ok=True)
    with open(os.path.join(RUNS_DIR, "%s_%s_%s_%s.jsonl" % (
            time.strftime("%Y%m%d_%H%M%S"), kind, ip, tag or "p%d" % port)), "w", encoding="utf-8") as f:
        f.write(json.dumps(dict(rec, t=time.time(), box=ip, port=port)) + "\n")


@app.route("/api/portspeed", methods=["GET", "POST"])
@_one_off_write
def portspeed():
    """GET: one port's configured speed and its options.  POST {box, port, value}:
    change it.  Shared equipment -- the page confirms first; refused while a route
    run is going.  To or from Auto (g3) is written but takes effect only after a
    card reboot, which is left to the user (needs_reboot in the reply)."""
    try:
        if request.method == "GET":
            ip, port = _box_arg(request.args.get("box")), int(request.args.get("port"))
            cur, opts = _with_box(ip, lambda b, _: b.port_speed_setting(port))
            return jsonify(success=True, current=cur, options=[dict(value=v, label=l) for v, l in opts])
        body = request.json or {}
        ip, port, value = _box_arg(body.get("box")), int(body.get("port")), str(body.get("value"))
        with _lock:
            if JOB["running"]:
                return jsonify(success=False, error="a route run is in progress"), 409

        def change(b, _):
            before_cfg, opts = b.port_speed_setting(port)
            if value == before_cfg:
                raise ValueError("p%s is already set to that speed" % port)
            before = b.port_state(port)
            after = b.set_port_speed(port, value)
            return dict(opts), before_cfg, before, after
        opts, before_cfg, before, after = _with_box(ip, change)
        with _cfg_lock:
            c = _cfg.get(ip)
        if c and port in c["ports"]:
            c["ports"][port] = (after, c["ports"][port][1])
        frm, to = opts.get(before_cfg, before_cfg), opts.get(value, value)
        reboot = "auto" in (frm + to).lower()
        _audit("portspeed", ip, port, dict(label=before.get("label"), speed_from=frm, speed_to=to,
                                           read_back=after, needs_reboot=reboot, before=before))
        return jsonify(success=True, current=after, ok=after == value, needs_reboot=reboot)
    except Exception as exc:
        return jsonify(success=False, error=str(exc))


@app.route("/api/portlabel", methods=["POST"])
@_one_off_write
def portlabel():
    """POST {box, port, label}: rename a port (g3 varid 303, exe 344)."""
    try:
        body = request.json or {}
        ip, port = _box_arg(body.get("box")), int(body.get("port"))
        text = (body.get("label") or "").strip()
        if len(text) > 64:
            raise ValueError("a label is at most 64 characters")

        def change(b, _):
            before = b.port_labels([port])[port]
            return before, b.set_port_label(port, text)
        before, after = _with_box(ip, change)
        _audit("portlabel", ip, port, dict(label_from=before, label_to=text, read_back=after))
        return jsonify(success=True, label=after, ok=after == text)
    except Exception as exc:
        return jsonify(success=False, error=str(exc))


@app.route("/api/run", methods=["POST"])
def run():
    try:
        p = _params(request.json or {})
    except Exception as exc:
        return jsonify(success=False, error=str(exc)), 400
    with _lock:
        refused = _draining()
        if refused:
            return refused
        if JOB["running"]:
            return _busy_error()
        os.makedirs(RUNS_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        kind = ("undo" if p["undo"] else "route") + ("_live" if p["live"] else "_dry")
        name = ("multi_%s+%d" % (p["mcast"], len(p["flows"]) - 1)
                if p["kind"] == "multi" else p["mcast"])
        logfile = os.path.join(RUNS_DIR, "%s_%s_%s.jsonl" % (stamp, name, kind))
        JOB.update(id=JOB["id"] + 1, running=True, ok=None, events=[], params=p,
                   logfile=logfile, stop=False, cancel=False,
                   owner=_client(), started=time.time())
        job_id = JOB["id"]
    try:
        # nested, not **p: p has its own "kind" (single / multi), which would
        # collide with the event kind
        _add("params", params=p, client=JOB["owner"])
        threading.Thread(target=_worker, args=(p,), daemon=True).start()
    except Exception:
        # never leave the server believing a run is in progress when none is
        with _lock:
            JOB["running"] = False
        raise
    return jsonify(success=True, id=job_id)


@app.route("/api/stop", methods=["POST"])
def stop():
    """Stop a dry run.  Live runs are refused: stopping between writes would
    skip the rollback and leave half a route on shared boxes."""
    with _lock:
        if not JOB["running"]:
            return jsonify(success=False, error="no run in progress"), 409
        refused = _not_owner()
        if refused:
            return refused
        if JOB["params"]["live"]:
            return jsonify(success=False, error="a live run cannot be stopped"), 409
        JOB["stop"] = True
        if JOB.get("answered"):             # waiting on a question: let it go
            JOB["answered"].set()
    return jsonify(success=True)


@app.route("/api/batch", methods=["POST"])
def batch():
    """Run a route list: POST {items: [{src_box, in_port | src_idx, mcast, srcip,
    dst_box, out_port}], live, undo, atomic, vlan, bitrate}."""
    try:
        P = _batch_params(request.json or {})
    except Exception as exc:
        return jsonify(success=False, error=str(exc)), 400
    with _lock:
        refused = _draining()
        if refused:
            return refused
        if JOB["running"]:
            return _busy_error()
        os.makedirs(RUNS_DIR, exist_ok=True)
        kind = ("undo" if P["undo"] else "route") + ("_live" if P["live"] else "_dry")
        logfile = os.path.join(RUNS_DIR, "%s_list_%d-streams_%s.jsonl" % (
            time.strftime("%Y%m%d_%H%M%S"), len(P["items"]), kind))
        JOB.update(id=JOB["id"] + 1, running=True, ok=None, events=[], params=P,
                   logfile=logfile, stop=False, cancel=False,
                   owner=_client(), started=time.time())
        job_id = JOB["id"]
    try:
        _add("params", params=P, client=JOB["owner"])
        threading.Thread(target=_batch_worker, args=(P,), daemon=True).start()
    except Exception:
        with _lock:
            JOB["running"] = False
        raise
    return jsonify(success=True, id=job_id, groups=len(P["groups"]))


@app.route("/api/cancel", methods=["POST"])
def cancel():
    """Cancel a live run and revert what it wrote.  The engine stops at its next
    safe point (each hop, each stream, before the crosspoint writes, every
    bandwidth poll -- within ~5 s) and rolls back its journal, including sets
    that already finished.  A Remove run just stops there: nothing to revert.
    A dry run is simply stopped."""
    with _lock:
        if not JOB["running"]:
            return jsonify(success=False, error="no run in progress"), 409
        refused = _not_owner()
        if refused:
            return refused
        if JOB["params"]["live"]:
            JOB["cancel"] = True
        else:
            JOB["stop"] = True
        if JOB.get("answered"):             # waiting on a question: let it go
            JOB["answered"].set()
    _add("log", line="")
    _add("log", line="CANCEL requested -- stopping at the next safe point")
    return jsonify(success=True)


@app.route("/api/answer", methods=["POST"])
def answer():
    """The user's answer to the run's open question (another copy on the egress)."""
    body = request.json or {}
    choice = body.get("choice")
    if choice not in CHOICES:
        return jsonify(success=False, error="choice must be one of %s" % ", ".join(CHOICES)), 400
    with _lock:
        refused = _not_owner()
        if refused:
            return refused
        if not JOB.get("answered") or body.get("ask") != JOB.get("ask_seq"):
            return jsonify(success=False, error="no question is waiting"), 409
        JOB["answer"] = choice
        JOB["answered"].set()
    return jsonify(success=True)


@app.route("/api/run")
def run_status():
    since = int(request.args.get("since", 0))
    with _lock:
        owner = JOB.get("owner")
        # the latest log line, for the "busy" bar other people see
        last = next((e["line"] for e in reversed(JOB["events"][-200:])
                     if e["kind"] == "log" and e.get("line", "").strip()), "")
        return jsonify(success=True, id=JOB["id"], running=JOB["running"],
                       ok=JOB["ok"], params=JOB["params"],
                       owner=owner, started=JOB.get("started"),
                       mine=not owner or owner == _client(), last=last.strip(),
                       updating=DRAIN["on"], writes=WRITES["n"],
                       events=JOB["events"][since:])


@app.route("/api/drain", methods=["POST"])
def drain():
    """POST {on: true|false}, from this PC only (update_mcroute.ps1).  On: no new
    run or one-off write may start; the caller polls GET /api/run until running
    is false and writes is 0, then stops the app.  Off: back to normal (an
    update that was abandoned)."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify(success=False, error="only from the PC the app runs on"), 403
    on = bool((request.json or {}).get("on", True))
    with _lock:
        DRAIN.update(on=on, since=time.time() if on else None)
        return jsonify(success=True, updating=on, running=JOB["running"],
                       writes=WRITES["n"], owner=JOB.get("owner"),
                       started=JOB.get("started"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    frozen = getattr(sys, "frozen", False)
    # Shared tool: listen on every interface so other PCs can open it
    # (--host 127.0.0.1 keeps it to this PC).
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=5050)
    ap.add_argument("--no-browser", action="store_true",
                    help="as mcroute.exe, do not open the page in a browser on start")
    a = ap.parse_args()
    print("mcroute GUI on http://%s:%d" % (a.host, a.port))
    if a.host == "0.0.0.0":
        import socket
        try:
            ips = sorted({i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)})
        except OSError:
            ips = []
        for ip in ips:
            if not ip.startswith("127."):
                print("  others open: http://%s:%d" % (ip, a.port))
    if frozen and not a.no_browser:
        # mcroute.exe is started by double-click: open the page for the user
        import webbrowser
        threading.Timer(1.5, webbrowser.open, ["http://127.0.0.1:%d" % a.port]).start()
        print("Keep this window open while you use the page; close it to stop.")
    # No reloader: a code reload mid-run would kill the worker between writes.
    app.run(host=a.host, port=a.port, debug=False, threaded=True)
