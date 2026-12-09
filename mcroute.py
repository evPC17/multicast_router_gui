#!/usr/bin/env python
"""
Route one multicast -- or a whole group, e.g. a 2110 source's video, audio groups
and ANC -- across however many IPX / NATx hops sit between a source port and a
destination box.

    # see what it would do -- this is the default, nothing is written
    python mcroute.py --mcast 239.123.10.89 --srcip 10.10.81.10 \
        --from 172.16.123.6 --in-port 1 --to 172.16.154.39

    # a 2110 group: repeat --mcast, or list the flows in a file
    python mcroute.py --mcast 239.1.1.1 --mcast 239.1.1.2 --mcast 239.1.1.3 ...
    python mcroute.py --flows flows.csv ...          # label,mcast[,srcip]

    # several streams, each with its own in port / out port (1 -> 1) and,
    # if it is already mapped on the first box, its index
    python mcroute.py --flows streams.csv --from A --to B --best-effort
        # label,mcast,srcip,in_port,out_port,src_idx  (blank = the CLI default)

    # actually do it / put it back
    python mcroute.py ... --live
    python mcroute.py ... --live --undo

Per hop: discover -> map (add if absent) -> route out the port facing the next box
-> verify by bitrate.  Indexes are local to a box and are re-resolved every hop;
carrying one forward routes somebody else's stream.

A group is routed HOP BY HOP, not flow by flow: at each box every flow is mapped,
the crosspoints are written back to back, the box is settled and diffed once, and
all bitrates are confirmed in one polling loop.  Flow by flow, an 18-flow 2110
source over 4 hops took ~17 minutes; this way it is one settle and one bitrate
wait per hop.

A route is a transaction.  If anything fails, every write already made is unwound
in reverse.  For a group that means ALL flows by default -- a source with its
audio missing is a broken source that looks routed.  --best-effort unwinds only
the flow that failed and carries on with the rest.
"""
import argparse
import csv
import sys

from mcast_lib import Box, DeviceError, FILTER_NAMES
from topology import Topology

HEADROOM = 0.80          # a link at 100% is already dropping
# How long a freshly mapped + routed hop may read 0 before it is declared dead.
# Long enough for the upstream switch to act on the join (see wait_for_bandwidth).
BW_WAIT_S = 60
BAR = "-" * 78


class UnreachableError(DeviceError):
    """One or more boxes on the path did not answer before anything was written."""

    def __init__(self, failures):
        self.failures = failures            # [(hop index, ip, reason)]
        super().__init__("cannot reach %s -- nothing was written"
                         % "; ".join("%s (%s)" % (ip, why) for _, ip, why in failures))


def _why(exc):
    """Short, readable reason for a failed connection."""
    text = str(exc)
    if "timed out" in text.lower() or "timeout" in type(exc).__name__.lower():
        return "no answer from its web interface -- timed out"
    if "refused" in text.lower():
        return "connection refused"
    if "Name or service" in text or "getaddrinfo" in text:
        return "address does not resolve"
    return text[:160]


def connect_all(hops, boxes, log, emit):
    """Log in to every box on the path at once, before any write.

    MEASURED 2026-10-02: a 4-essence 2110 group was routed on hops 1-2, then the
    IPX-128 at 123.40 (hop 3) never answered its login -- so 12 writes had to be
    rolled back. Connecting first turns that into a clean stop with nothing
    written, naming the box that is down. Done in parallel so a dead box costs
    one timeout, not one per hop."""
    from concurrent.futures import ThreadPoolExecutor
    todo = []
    for n, (ip, _, _) in enumerate(hops):
        if ip not in boxes and ip not in [t[1] for t in todo]:
            todo.append((n, ip))
    log("connecting to %d box(es) on the path ..." % len(todo))
    failures = []
    with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
        futs = {ip: (n, pool.submit(Box, ip)) for n, ip in todo}
        for ip, (n, fut) in futs.items():
            try:
                boxes[ip] = fut.result()
            except Exception as exc:
                failures.append((n, ip, _why(exc)))
    for n, (ip, _, _) in enumerate(hops):
        if ip in boxes:
            b = boxes[ip]
            log("    hop %d  %-15s  %s  (%s)" % (n + 1, ip, b.model, b.family))
            emit("hop_info", hop=n, flow=None, ip=ip, model=b.model, family=b.family)
    for n, ip, why in failures:
        log("    !! hop %d  %-15s  UNREACHABLE: %s" % (n + 1, ip, why))
        for m, (hip, _, _) in enumerate(hops):
            if hip == ip:
                emit("hop_fail", hop=m, flow=None, ip=ip, error="unreachable: %s" % why)
    if failures:
        raise UnreachableError(failures)


class FlowError(DeviceError):
    """A failure that belongs to one flow of a group, not to the whole hop."""

    def __init__(self, flow, msg):
        super().__init__(msg)
        self.flow = flow


class Cancelled(DeviceError):
    """The user cancelled the run.  Raised only at checkpoints where every write
    so far is journaled, so the rollback reverts all of it."""


class Journal:
    """Every write, tagged with its flow, so a failure can be unwound in reverse."""

    def __init__(self):
        self.entries = []

    def routed(self, box, port, idx, flow=0):
        self.entries.append((flow, "route", box, port, idx))

    def mapped(self, box, idx, flow=0):
        self.entries.append((flow, "map", box, idx))

    def replaced(self, box, idx, old, flow=0):
        """Someone else's idle mapping taken over (reuse): put back on rollback."""
        self.entries.append((flow, "replace", box, idx, old))

    def unrouted(self, box, port, idxs, flow=0):
        """Someone else's copies taken off `port` to make room: re-routed on rollback."""
        self.entries.append((flow, "unroute", box, port, list(idxs)))

    def count(self, flows=None):
        return sum(1 for e in self.entries if flows is None or e[0] in flows)

    def rollback(self, log, flows=None):
        """Unwind the writes of `flows` (all when None): routes first -- batched
        per box and port, so a group costs one settle per port, not per flow --
        then the mappings."""
        mine = [e for e in self.entries if flows is None or e[0] in flows]
        if not mine:
            return 0
        self.entries = [e for e in self.entries if e not in mine]
        log("")
        log("ROLLING BACK %d write(s)" % len(mine))
        batches = {}
        for flow, kind, box, *rest in reversed(mine):
            if kind == "route":
                batches.setdefault((id(box), rest[0]), (box, rest[0], []))[2].append(rest[1])
        for box, port, idxs in batches.values():
            try:
                box.unroute_many(port, idxs)
                for idx in idxs:
                    log("  un-routed %s idx %s from port %s" % (box.ip, idx, port))
                if getattr(box, "churn_note", None):
                    log("  note: %s" % box.churn_note)
            except Exception as exc:
                # A silent orphan is worse than a failed rollback -- say it loudly.
                log("  !! ROLLBACK FAILED on %s: %s" % (box.ip, exc))
                log("     un-route by hand: %s port %s inputs %s" % (box.ip, port, idxs))
        for flow, kind, box, *rest in reversed(mine):
            if kind != "unroute":
                continue
            port, idxs = rest
            try:
                box.route_many(port, idxs, dry_run=False)
                log("  re-routed %s idx %s to port %s (copies this run had taken off)"
                    % (box.ip, ", ".join(map(str, idxs)), port))
            except Exception as exc:
                log("  !! ROLLBACK FAILED on %s: %s" % (box.ip, exc))
                log("     re-route by hand: %s port %s inputs %s" % (box.ip, port, idxs))
        for flow, kind, box, *rest in reversed(mine):
            if kind == "replace":
                idx, old = rest
                try:
                    box.restore_source(idx, old)
                    log("  put back %s idx %s as it was (%s src %s port %s)"
                        % (box.ip, idx, old["mcast"], old["srcip"], old["ingress"]))
                except Exception as exc:
                    log("  !! ROLLBACK FAILED on %s: %s" % (box.ip, exc))
                    log("     restore by hand: %s idx %s = %s src %s port %s vlan %s"
                        % (box.ip, idx, old["mcast"], old["srcip"], old["ingress"], old["vlan"]))
                continue
            if kind != "map":
                continue
            idx = rest[0]
            try:
                if box.clear_source(idx):
                    log("  cleared %s source slot %s" % (box.ip, idx))
                else:
                    log("  %s source slot %s already empty" % (box.ip, idx))
            except Exception as exc:
                log("  !! ROLLBACK FAILED on %s: %s" % (box.ip, exc))
                log("     clear by hand: %s source slot %s" % (box.ip, idx))
        return len(mine)


def preflight(box, ports, stream_kbps, log, egress=None):
    """Report the whole hop's port state at once rather than failing mid-write.
    Headroom is checked on the egress port only: the stream adds to that port's
    tx.  On an ingress port it is already in rx and adds nothing to tx -- checking
    it there failed a 6.3 Gbps pair on 168.41 p31 (2026-10-28), whose tx was
    traffic going the other way."""
    problems = []
    for p in ports:
        if p is None:
            continue
        st = box.port_state(p)
        tag = (" %s" % st["label"]) if st["label"] else ""
        log("    port %-4s %-7s %-5s rx %9s tx %9s Kbps%s"
            % (p, _speed(st["speed_kbps"]), "UP" if st["up"] else "DOWN",
               st["rx_kbps"], st["tx_kbps"], tag))
        if not st["up"]:
            problems.append("PORT DOWN: %s port %s" % (box.ip, p))
        elif p == egress and stream_kbps and st["speed_kbps"]:
            if st["tx_kbps"] + stream_kbps > st["speed_kbps"] * HEADROOM:
                problems.append("NO HEADROOM: %s port %s (tx %d + %d > %d%% of %d)"
                                % (box.ip, p, st["tx_kbps"], stream_kbps,
                                   HEADROOM * 100, st["speed_kbps"]))
    return problems


def _infos(box, idxs):
    """{idx: source_info} for several slots -- one batched read where the box can."""
    if hasattr(box, "source_infos"):
        return box.source_infos(idxs)
    return {i: box.source_info(i) for i in idxs}


def describe_mapping(si):
    s = "idx %s  port %s  src %s  vlan %s" % (si["idx"], si["ingress"], si["srcip"], si["vlan"])
    if si.get("filter") is not None:
        s += "  filter %s(%s)" % (FILTER_NAMES.get(si["filter"], "?"), si["filter"])
    return s


def report_added(box, idx, log):
    """Read the new slot back, so the log shows what the box stored rather than
    what was asked for."""
    log("    ADDED, read back: " + describe_mapping(box.source_info(idx)))
    note = getattr(box, "filter_note", None)
    if note:
        log("    !! %s" % note)


def infer_vlan(box, ingress, log):
    """VLAN for a source that is not in discovery: whatever the other sources on
    the same ingress port use, else 0 (untagged).

    This used to be a hard-coded 1. Every box surveyed on 2026-10-01 maps its
    sources on VLAN 0, and a VLAN-1 mapping on 123.5 port 1 matched nothing --
    the hop read 0 bandwidth and was rolled back as "not arriving"."""
    seen = box.port_vlans(ingress)
    if not seen:
        log("    vlan 0 (no other sources on port %s to copy)" % ingress)
        return 0
    common, count = seen.most_common(1)[0]
    total = sum(seen.values())
    log("    vlan %s (used by %d of %d sources on port %s%s)"
        % (common, count, total, ingress,
           "" if count == total else "; others: %s -- pass --vlan if this stream differs"
           % dict(seen)))
    return common


def _speed(kbps):
    if not kbps:
        return "?"
    if kbps >= 1000000:
        return "%dG" % (kbps // 1000000)
    return "%dM" % (kbps // 1000)


def route_group(topo, flows, src_ip_box, in_port, dst_ip, vlan, live, undo,
                stream_kbps, log, out_port=None, event=None, atomic=True,
                on_copy="abort", cancel=None, keep=None):
    """Route a group of flows hop by hop.

    flows: [dict(mcast=, srcip=None, label=None, src_idx=None)].
    Returns (ok, results, flow_ok) -- results[k] = [(ip, status), ...] per flow.

    `on_copy`: what to do when the egress port already carries another copy of
    the same multicast -- "abort" (fail the flow), "replace" (un-route the copy;
    re-routed if the run rolls back), "keep" (route ours alongside), or a
    callable(**question) returning one of those (the GUI asks the user).

    `event(kind, **data)`, if given, receives structured progress for a GUI:
    path, hop_start, hop_info, bw_wait, hop_done, hop_fail, rollback_done.
    Per-flow events carry flow=k; hop-wide ones carry flow=None.

    `cancel()`, if given, is polled at safe points -- each hop, each flow, just
    before the crosspoint writes, every bandwidth poll -- and a True raises
    Cancelled there, which rolls back everything this group wrote.  Never from
    inside a write, so nothing is left un-journaled.  `keep`, if given (a list),
    receives this group's Journal when it finishes, so route_sets can revert
    sets that already completed.
    """
    emit = event or (lambda kind, **data: None)

    def checkpoint():
        if cancel and cancel():
            raise Cancelled("cancelled by user")
    F = len(flows)
    multi = F > 1
    hops = topo.path(src_ip_box, dst_ip)
    if out_port is not None:
        # --from == --to gives a single hop, so this also covers "route an
        # existing source out one port of one box" (e.g. into the twister).
        ip, hop_in, _ = hops[-1]
        hops[-1] = (ip, hop_in, out_port)
    for f in flows:
        f.setdefault("srcip", None)
        f.setdefault("src_idx", None)
        f["label"] = f.get("label") or f["mcast"]

    journal = Journal()
    boxes = {}
    results = {k: [] for k in range(F)}
    alive = list(range(F))                  # flows still being routed
    failed = {}                             # flow -> error
    # Any hop may need the source added by hand (missing from discovery is the
    # norm, not the exception), and a manual add needs the source IP. Learn it
    # from the first mapping or discovery row that shows it, so a run started
    # from an existing mapping (--src-idx, or already mapped) without --srcip
    # still adds downstream hops instead of failing on them.
    known_src = {k: flows[k]["srcip"] for k in range(F)}
    # True once known_src was seen on a box (discovery or a mapping), not just typed:
    # only then may it rule out a mapping on the right port from another sender.
    src_seen = {k: False for k in range(F)}
    measured = {k: 0 for k in range(F)}
    added = {}          # flow -> idx added on hop 1 whose IGMP could not be switched on

    # A flow may carry its own ingress port on the first box ("in_port" key,
    # None = read it from its src_idx); the group's in_port is the default.
    ins = {f.get("in_port", in_port) for f in flows}
    emit("path", hops=[dict(ip=b, in_port=i if i is not None else
                            (next(iter(ins)) if n == 0 and len(ins) == 1 else None),
                            out_port=o)
                       for n, (b, i, o) in enumerate(hops)],
         flows=[dict(label=f["label"], mcast=f["mcast"], in_port=f.get("in_port", in_port),
                     out_port=hops[-1][2], src_idx=f["src_idx"]) for f in flows])

    def flog(k):
        """Logger for one flow: tags lines with the flow when there are several."""
        if not multi:
            return log
        tag = "[%s]" % flows[k]["label"]
        return lambda line: log(line if not line.startswith("    ")
                                else "    %s %s" % (tag, line[4:]))

    def finish(n, k, ip, status, **extra):
        results[k].append((ip, status))
        emit("hop_done", hop=n, flow=k, ip=ip, status=status, **extra)

    def drop_flow(k, n, exc):
        """Best-effort: unwind one flow and carry on with the rest."""
        failed[k] = str(exc)
        alive.remove(k)
        flog(k)("    FAILED: %s" % exc)
        emit("hop_fail", hop=n, flow=k, ip=hops[n][0], error=str(exc))
        undone = journal.rollback(flog(k), flows={k})
        emit("rollback_done", writes=undone, flows=[k])

    def place(k, n, box, mc, src, ingress, use_vlan, L):
        """Map a flow that is not mapped yet: the lowest free slot, or -- first hop,
        when the user picked one (reuse_idx) -- an idle mapping that already has
        IGMP on, taken over and put back on rollback."""
        r = flows[k].get("reuse_idx") if n == 0 else None
        if r is None:
            idx = box.lowest_free_index()
            journal.mapped(box, idx, k)
            box.add_source(mc, src, ingress, use_vlan, display_idx=idx)
            report_added(box, idx, L)
            if n == 0 and getattr(box, "filter_note", None):
                added[k] = idx
            return idx
        old = box.replace_source(r, mc, src, ingress, use_vlan,
                                 expect=flows[k].get("reuse_mcast"))
        journal.replaced(box, r, old, k)
        L("    TOOK OVER idx %s (was %s src %s port %s, routed nowhere, IGMP %s) -- put back "
          "if this run rolls back" % (r, old["mcast"], old["srcip"], old["ingress"],
                                      "include" if old["filter"] == 0 else "exclude"))
        report_added(box, r, L)
        return r

    def settle_copies(k, n, box, port, mc, clash):
        """Other copies of `mc` already routed out `port`: show them (source IP,
        bandwidth) and do what on_copy says.  Two copies on one port means the far
        end receives both -- for a twister hairpin the unimpaired one masks the test."""
        L = flog(k)
        info = []
        for i in sorted(clash):
            s = box.source_info(i)
            info.append(dict(idx=i, ingress=s["ingress"], srcip=s["srcip"], vlan=s["vlan"],
                             bw_kbps=s["bw_kbps"]))
            L("    !! port %s already carries another copy of %s: idx %s from port %s "
              "src %s vlan %s, bandwidth detected %s Kbps" % (port, mc, i, s["ingress"],
                                                            s["srcip"], s["vlan"], s["bw_kbps"]))
        choice = on_copy(hop=n, flow=k, ip=box.ip, port=port, mcast=mc, label=flows[k]["label"],
                         srcip=known_src[k], copies=info, live=live) \
            if callable(on_copy) else on_copy
        idxs = [c["idx"] for c in info]
        if choice == "keep":
            L("    keeping idx %s on port %s as chosen -- the far end receives both copies"
              % (", ".join(map(str, idxs)), port))
        elif choice == "replace":
            if live:
                box.unroute_many(port, idxs)
                journal.unrouted(box, port, idxs, k)
                L("    un-routed idx %s from port %s as chosen (put back if this run rolls back)"
                  % (", ".join(map(str, idxs)), port))
            else:
                L("    would un-route idx %s from port %s" % (", ".join(map(str, idxs)), port))
        else:
            raise FlowError(k,
                "%s port %s already carries another copy of %s (idx %s from port %s, src %s). "
                "Un-route it first, or choose Replace." % (box.ip, port, mc, idxs[0],
                                                          info[0]["ingress"], info[0]["srcip"]))

    log(BAR)
    if multi:
        log("group of %d flows  from %s  %s" % (F, src_ip_box,
            "ALL-OR-NOTHING" if atomic else "best effort"))
        for k, f in enumerate(flows):
            log("  %-12s %-16s src %s%s%s" % (
                f["label"], f["mcast"], f["srcip"],
                "  in p%s" % f["in_port"] if f.get("in_port") is not None else "",
                "  idx %s" % f["src_idx"] if f["src_idx"] is not None else ""))
    else:
        log("%s  from %s  src %s" % (flows[0]["mcast"], src_ip_box, flows[0]["srcip"]))
    log("path: " + "  ->  ".join(
        "%s(%s/%s)" % (b, i or "in", o or "end") for b, i, o in hops))
    log(BAR)

    cur = 0
    try:
        connect_all(hops, boxes, log, emit)
        # The later hops' slot tables (needed to find or add a mapping that
        # discovery doesn't name) are read in the background while earlier hops
        # route, instead of one after another.  Not the first box: it is used
        # straight away.
        for ip in dict.fromkeys(h[0] for h in hops[1:]):
            if ip != hops[0][0] and ip in boxes and hasattr(boxes[ip], "prefetch_slots"):
                boxes[ip].prefetch_slots()
        for n, (ip, hop_in, hop_out) in enumerate(hops):
            if not alive:
                break
            cur = n
            checkpoint()
            emit("hop_start", hop=n, flow=None, ip=ip)
            if ip not in boxes:
                boxes[ip] = Box(ip)
            box = boxes[ip]
            log("")
            log("hop %d  %s  %s  (%s)" % (n + 1, ip, box.model, box.family))
            emit("hop_info", hop=n, flow=None, ip=ip, model=box.model, family=box.family)
            nxt = hops[n + 1][0] if n + 1 < len(hops) else "end of path"

            # ---- resolve every flow's source on THIS box --------------------- #
            # By (multicast, ingress port), never by address alone: the same
            # address can be mapped several times on one box, and only the copy
            # arriving from the previous hop is the one being carried.
            ctx = {}
            disc = {}

            def discovery(p):
                if p not in disc:
                    disc[p] = box.discovery(p) if p is not None else []
                return disc[p]

            for k in list(alive):
                f, L = flows[k], flog(k)
                try:
                    ingress = hop_in if hop_in is not None else f.get("in_port", in_port)
                    given = n == 0 and f["src_idx"] is not None
                    mc = f["mcast"]
                    copies = None           # every mapping of mc; read only if needed
                    if given:
                        si = box.source_info(f["src_idx"])
                        if si["mcast"] != mc:
                            raise FlowError(k, "%s: idx %s holds %r, not %s"
                                            % (ip, f["src_idx"], si["mcast"], mc))
                        if ingress is None:
                            ingress = si["ingress"]
                        elif si["ingress"] != ingress:
                            raise FlowError(k, "%s: idx %s arrives on port %s, not "
                                            "--in-port %s" % (ip, f["src_idx"],
                                                              si["ingress"], ingress))
                        idx = f["src_idx"]
                    else:
                        # Discovery first: one request, and it names the slot the
                        # stream is already mapped to (verified on g3 and exe,
                        # 2026-11-05).  Only when it doesn't is every slot read.
                        idx = None
                        rows = [r for r in discovery(ingress) if r["mcast"] == mc and r.get("mapped")]
                        for r in sorted(rows, key=lambda r: r["srcip"] != known_src[k]):
                            s = box.source_info(r["mapped"])
                            if s["mcast"] == mc and s["ingress"] == ingress:
                                idx = r["mapped"]
                                L("    found via discovery on port %s: idx %s" % (ingress, idx))
                                break
                        if idx is None:
                            copies = _infos(box, box.find_sources(mc))
                            here = sorted(i for i, s in copies.items() if s["ingress"] == ingress)
                            # Same address and port from another sender is another
                            # stream: a mapping passes traffic only if its source IP
                            # matches (2026-10-22).  MEASURED 2026-11-09: 168.41 p31
                            # held 239.168.254.1 from .246.50 (idx 365) and .245.50
                            # (idx 385); the stream came from 10.10.20.254, and taking
                            # the first one as ours made the other look like a clash.
                            # A typed source IP can be wrong (2026-10-22), so it only
                            # picks among them; one seen on a box also rules them out.
                            srcs = [r["srcip"] for r in discovery(ingress)
                                    if r["mcast"] == mc and r["srcip"]]
                            if srcs:
                                want, strict = (known_src[k] if known_src[k] in srcs
                                                else srcs[0]), True
                            else:
                                want, strict = known_src[k], src_seen[k]
                            idx = next((i for i in here if want and copies[i]["srcip"] == want), None)
                            if idx is None and here:
                                if strict:
                                    L("    %s is mapped on port %s only from other sources "
                                      "(%s) -- not ours, adding one from %s" % (
                                          mc, ingress, ", ".join("idx %s src %s" % (
                                              i, copies[i]["srcip"]) for i in here), want))
                                else:
                                    idx = here[0]
                    others = None if copies is None else \
                        {i: s for i, s in copies.items() if i != idx}
                    for i, s in sorted((others or {}).items()):
                        L("    other copy of %s: idx %s from port %s src %s -- not ours, "
                          "left alone" % (mc, i, s["ingress"], s["srcip"]))
                    if hop_out is not None and hop_out == ingress:
                        raise FlowError(k, "%s: egress port %s is the port it arrives "
                                        "on -- that is a loop" % (ip, hop_out))
                    ctx[k] = dict(idx=idx, ingress=ingress, given=given, others=others)
                except FlowError as exc:
                    if atomic:
                        raise
                    drop_flow(k, n, exc)
            if not alive:
                break

            # ---- one preflight for the hop, sized for the whole group --------- #
            ports = sorted({c["ingress"] for c in ctx.values()} - {None})
            group_kbps = sum(measured[k] for k in alive) or stream_kbps
            issues = preflight(box, ports + [hop_out], group_kbps, log, egress=hop_out)
            if issues:
                for i in issues:
                    log("    %s" % i)
                raise DeviceError("; ".join(issues))

            routed_mc = []                  # [{idx: multicast} of hop_out's inputs]

            def routed_copies(mc, ours):
                """Other slots of `mc` already routed out hop_out: {idx: ingress}.
                One read of hop_out's inputs per hop, not a scan of every slot."""
                if not routed_mc:
                    now = [int(i) for i in box.routed_inputs(hop_out) if str(i).isdigit()]
                    routed_mc.append(box.slot_mcasts(now) if now else {})
                return {i: box.source_info(i)["ingress"] for i, m in routed_mc[0].items()
                        if i != ours and m == mc}

            # ---- per flow: undo, or make sure it is mapped -------------------- #
            to_route, to_unroute = [], []
            for k in list(alive):
                checkpoint()
                f, L, c = flows[k], flog(k), ctx[k]
                mc, idx, ingress = f["mcast"], c["idx"], c["ingress"]
                try:
                    seen = [r for r in discovery(ingress) if r["mcast"] == mc]
                    # What the box sees beats what was typed. MEASURED 2026-10-22: a
                    # typed 10.10.153.52 (real source .152) was used for the add on
                    # 168.41 although discovery showed .152 -- the mapping matched
                    # nothing and every hop after it read 0 Kbps.  Discovery first
                    # (the wire), then an existing mapping, then the typed IP.
                    if seen:
                        srcs = [r["srcip"] for r in seen if r["srcip"]]
                        pick = known_src[k] if known_src[k] in srcs else (srcs[0] if srcs else None)
                        observed, where = pick, "discovery on port %s" % ingress
                    elif idx is not None:
                        observed, where = box.source_info(idx)["srcip"] or None, "mapping idx %s" % idx
                    else:
                        observed = where = None
                    if observed and observed != known_src[k]:
                        if known_src[k]:
                            L("    !! source IP %s does not match %s (%s) -- using %s "
                              "from here on" % (known_src[k], where, observed, observed))
                        else:
                            L("    source IP %s learned from %s -- used for any manual "
                              "add further on" % (observed, where))
                        known_src[k] = observed
                    if observed:
                        src_seen[k] = True

                    if undo:
                        if idx is None:
                            L("    no mapping for %s from port %s -- nothing to undo"
                              % (mc, ingress))
                            finish(n, k, ip, "ABSENT")
                            continue
                        if hop_out is not None and str(idx) in box.routed_inputs(hop_out):
                            if live:
                                to_unroute.append(k)
                            else:
                                L("    would un-route idx %s from port %s" % (idx, hop_out))
                        c["undo"] = True
                        continue

                    # Another copy of the same address already on our egress port
                    # means the far end receives two streams -- for a twister
                    # hairpin, the unimpaired one masks the test.  Settle it first.
                    if hop_out is not None:
                        if c["others"] is None:
                            # found via discovery: check only what hop_out carries
                            clash = routed_copies(mc, idx)
                        else:
                            routed_now = box.routed_inputs(hop_out)
                            clash = {i: s["ingress"] for i, s in c["others"].items()
                                     if str(i) in routed_now}
                        if clash:
                            settle_copies(k, n, box, hop_out, mc, clash)

                    if idx is not None:
                        si = box.source_info(idx)
                        L("    mapped already: " + describe_mapping(si))
                        wire = [r["srcip"] for r in seen if r["srcip"]]
                        if wire and si["srcip"] and si["srcip"] not in wire:
                            L("    !! this mapping's source IP %s is not what the port "
                              "sees (%s) -- it will carry nothing. Undo it (or fix its "
                              "source IP) and run again." % (si["srcip"], ", ".join(wire)))
                        if si.get("filter") == 2:
                            # Not ours to change -- but say why it may carry nothing.
                            L("    !! filter mode is OFF on this existing mapping: the "
                              "IPX sends no IGMP join, so a switch-fed port gets no "
                              "traffic")
                    elif seen:
                        L("    discovered on port %s (src %s, vlan %s), not mapped"
                          % (ingress, seen[0]["srcip"], seen[0]["vlan"]))
                        if not live:
                            L("    would map at %s" % _where(f, n))
                            finish(n, k, ip, "WOULD ADD", discovered=True)
                            continue
                        # place() journals the slot BEFORE writing it: the address
                        # write is what creates the entry, so a failure part-way
                        # through still leaves one behind for rollback to find.
                        row = next((r for r in seen if r["srcip"] == known_src[k]), seen[0])
                        idx = place(k, n, box, mc, known_src[k] or row["srcip"], ingress,
                                    vlan if vlan is not None else row["vlan"], L)
                    else:
                        # Absence from discovery is NOT absence of traffic -- we
                        # routed a stream on 2026-09-24 that was arriving at 25 Mbps
                        # and never once appeared in its ingress port's discovery.
                        if not known_src[k]:
                            raise FlowError(k,
                                "%s: %s not in discovery on port %s, and no source IP "
                                "is known (none given, none on an earlier hop) -- give "
                                "--srcip so it can be added" % (ip, mc, ingress))
                        L("    NOT in discovery on port %s -- adding manually" % ingress)
                        use_vlan = vlan if vlan is not None else infer_vlan(box, ingress, L)
                        if not live:
                            L("    would map at %s (vlan %s)" % (_where(f, n), use_vlan))
                            finish(n, k, ip, "WOULD ADD", discovered=False, vlan=use_vlan)
                            continue
                        idx = place(k, n, box, mc, known_src[k], ingress, use_vlan, L)
                    c["idx"] = idx
                    to_route.append(k)
                except FlowError as exc:
                    if atomic:
                        raise
                    drop_flow(k, n, exc)

            # ---- undo: un-route the group in one go, then clear --------------- #
            if undo:
                if to_unroute:
                    box.unroute_many(hop_out, [ctx[k]["idx"] for k in to_unroute])
                    for k in to_unroute:
                        flog(k)("    un-routed idx %s from port %s" % (ctx[k]["idx"], hop_out))
                for k in alive:
                    c, L = ctx[k], flog(k)
                    if not c.get("undo"):
                        continue
                    if c["given"] or flows[k].get("keep_mappings"):
                        # --src-idx names a mapping this tool did not create; a
                        # keep_mappings flow shares its mappings with a later set.
                        L("    idx %s %s -- mapping kept" % (c["idx"], "was given with --src-idx"
                          if c["given"] else "also carries this multicast out another port"))
                        finish(n, k, ip, "UNROUTED" if live else "WOULD UNROUTE",
                               idx=c["idx"])
                        continue
                    if live:
                        box.clear_source(c["idx"])
                        L("    cleared source slot %s" % c["idx"])
                    else:
                        L("    would clear source slot %s" % c["idx"])
                    finish(n, k, ip, "REMOVED" if live else "WOULD REMOVE", idx=c["idx"])
                continue

            # ---- route the group out: back-to-back writes, one settle + diff --- #
            checkpoint()
            status = {}
            for k in to_route:
                box.enable_bw_monitor(ctx[k]["idx"])
            if hop_out is not None and to_route:
                label = box.output_label(hop_out)
                try:
                    by_idx = box.route_many(hop_out, [ctx[k]["idx"] for k in to_route],
                                            dry_run=not live)
                except DeviceError as exc:
                    # Journal what was written before re-raising, so the rollback
                    # un-routes it instead of leaving it on a shared port.
                    for k in to_route:
                        if ctx[k]["idx"] in getattr(exc, "written", []):
                            journal.routed(box, hop_out, ctx[k]["idx"], k)
                    raise
                if getattr(box, "churn_note", None):
                    log("    note: %s" % box.churn_note)
                for k in to_route:
                    st = by_idx[ctx[k]["idx"]]
                    status[k] = st
                    flog(k)("    crosspoint idx %s -> port %s (toward %s) : %s%s"
                            % (ctx[k]["idx"], hop_out, nxt, st,
                               "   [port label: %s]" % label if label else ""))
                    if st == "ROUTED":
                        journal.routed(box, hop_out, ctx[k]["idx"], k)
            else:
                for k in to_route:
                    status[k] = "DELIVERED"
                    flog(k)("    destination box: mapped, no egress port requested")

            # ---- is it actually carrying traffic? ---------------------------- #
            # One polling loop for the whole group; only meaningful once mapped
            # AND routed, so it happens here rather than before the route.
            bw = {}
            if live and to_route:
                idx_of = {ctx[k]["idx"]: k for k in to_route}

                def progress(el, tot, kbps, n=n):
                    checkpoint()            # routes are journaled by now
                    waiting = [i for i, v in kbps.items() if not v]
                    log("    waiting for bitrate %d/%d s (%s)"
                        % (el, tot, ("%s Kbps" % kbps[next(iter(kbps))]) if not multi
                           else "%d of %d flows seen" % (len(kbps) - len(waiting), len(kbps))))
                    for i, v in kbps.items():
                        emit("bw_wait", hop=n, flow=idx_of[i], elapsed=el, timeout=tot,
                             kbps=v)

                got = box.wait_for_bandwidth_many(list(idx_of), timeout=BW_WAIT_S,
                                                  progress=progress)
                for i, v in got.items():
                    bw[idx_of[i]] = v

            for k in to_route:
                L, c = flog(k), ctx[k]
                if live:
                    if bw.get(k):
                        measured[k] = max(measured[k], bw[k])
                        L("    bandwidth %s Kbps" % bw[k])
                    else:
                        L("    bandwidth 0  <-- NO TRAFFIC")
                        if n == 0:
                            # Nothing downstream can work, so stop here rather than
                            # building more hops that carry nothing.
                            si = box.source_info(c["idx"])
                            if added.get(k) == c["idx"]:
                                # IGMP could not be switched on for the new slot (the
                                # box's IGMP table is full): offer to take over an idle
                                # mapping that has it.  The user picks; the GUI re-runs.
                                emit("reuse_offer", hop=n, flow=k, ip=ip, port=c["ingress"],
                                     mcast=flows[k]["mcast"])
                                exc = FlowError(k,
                                    "%s is not arriving on %s port %s -- IGMP could not be "
                                    "switched on for the new slot (idx %s): this router's "
                                    "IGMP table is full, so it never joined the stream. "
                                    "Take over an idle slot that already has IGMP on, or "
                                    "check source IP / port / vlan (src %s, vlan %s)."
                                    % (flows[k]["mcast"], ip, c["ingress"], c["idx"],
                                       si["srcip"], si["vlan"]))
                            else:
                                exc = FlowError(k,
                                    "%s is not arriving on %s port %s -- mapped it (idx %s, "
                                    "src %s, vlan %s) and routed it, but the source reports "
                                    "no traffic. A mapping matches only if source IP, port "
                                    "AND vlan are right -- check those, then the playout "
                                    "(or, on a twister return port, its filter and ethroute)."
                                    % (flows[k]["mcast"], ip, c["ingress"], c["idx"],
                                       si["srcip"], si["vlan"]))
                            if atomic:
                                raise exc
                            drop_flow(k, n, exc)
                            continue
                        L("    (upstream hop measured %s Kbps; this hop sees none)"
                          % (measured[k] or 0))
                finish(n, k, ip, status[k], idx=c["idx"], bw_kbps=bw.get(k) if live else None,
                       ingress=c["ingress"], egress=hop_out)

    except Exception as exc:
        flow = getattr(exc, "flow", None)
        log("")
        if isinstance(exc, Cancelled):
            log("CANCELLED by user -- reverting everything this run wrote")
        else:
            log("FAILED%s: %s" % (" [%s]" % flows[flow]["label"] if multi and flow is not None
                                   else "", exc))
        if not isinstance(exc, UnreachableError):   # that one already marked its hops
            emit("hop_fail", hop=cur, flow=flow, ip=hops[cur][0], error=str(exc))
        if multi and journal.count():
            log("rolling back the whole group (%s)" % ("all-or-nothing" if atomic
                                                       else "hop-wide failure"))
        for k in alive:
            failed.setdefault(k, str(exc) if (flow is None or k == flow)
                              else "rolled back with the group")
        undone = journal.rollback(log)
        emit("rollback_done", writes=undone, flows=list(range(F)))
        return False, results, [False] * F

    if keep is not None:
        keep.append(journal)
    flow_ok = [k not in failed for k in range(F)]
    return all(flow_ok), results, flow_ok


def _where(f, n):
    r = f.get("reuse_idx") if n == 0 else None
    return "lowest free slot" if r is None else "idx %s (taking it over, as chosen)" % r


def route_one(topo, mcast, srcip, src_ip_box, in_port, dst_ip, vlan,
              live, undo, stream_kbps, log, out_port=None, src_idx=None,
              event=None, reuse_idx=None):
    """One multicast: a group of one.  Returns (ok, [(ip, status), ...])."""
    ok, results, _ = route_group(
        topo, [dict(mcast=mcast, srcip=srcip, src_idx=src_idx, reuse_idx=reuse_idx)],
        src_ip_box, in_port,
        dst_ip, vlan, live, undo, stream_kbps, log, out_port=out_port, event=event)
    return ok, results[0]


def route_sets(topo, flows, src_ip_box, in_port, dst_ip, vlan, live, undo,
               stream_kbps, log, out_port=None, event=None, atomic=True, on_copy="abort",
               cancel=None, keep=None):
    """Flows that leave by different ports of the last box, one to one.

    A flow's own "out_port" overrides out_port.  A hop routes one egress port at
    a time, so each egress port is its own route_group, run one after the other;
    events are renumbered to the caller's flow order so it reads as one run.
    All-or-nothing holds within one egress port's set, not across sets.
    Same return as route_group.

    `cancel()` (see route_group) reverts the whole run: the set in progress rolls
    itself back, then every set that already finished is reverted too, and no
    further set starts.  A Remove run has nothing to revert -- it just stops.
    `keep`, if given, is shared across calls (a batch of several From / To
    pairs): a cancel then also reverts the earlier calls' writes.
    """
    emit = event or (lambda kind, **data: None)
    sets = {}
    for k, f in enumerate(flows):
        sets.setdefault(f.get("out_port", out_port), []).append(k)
    done = keep if keep is not None else []     # journals of finished sets

    def revert_finished():
        if not (cancel and cancel()):
            return False
        n = sum(j.count() for j in done)
        if n:
            log("")
            log("CANCELLED by user -- reverting %d write(s) of the set(s) already routed" % n)
            for j in reversed(done):
                j.rollback(log)
            emit("rollback_done", writes=n, flows=list(range(len(flows))))
        return True

    if len(sets) == 1:
        res = route_group(topo, flows, src_ip_box, in_port, dst_ip, vlan, live, undo,
                          stream_kbps, log, out_port=next(iter(sets)), event=event,
                          atomic=atomic, on_copy=on_copy, cancel=cancel, keep=done)
        if revert_finished():               # cancelled after its last checkpoint
            return False, res[1], [False] * len(flows)
        return res

    log(BAR)
    log("%d streams leave %s by %d ports, routed one set after another:" % (
        len(flows), dst_ip, len(sets)))
    for op, ks in sets.items():
        log("  out %-6s %s" % ("p%s" % op if op is not None else "(end)",
                               ", ".join(flows[k].get("label") or flows[k]["mcast"] for k in ks)))
    results, flow_ok, first = {}, [False] * len(flows), [True]
    for op, ks in sets.items():
        def ev(kind, _ks=ks, _op=op, **d):
            if kind == "path":
                if not first[0]:
                    return
                first[0] = False
                d["hops"][-1]["out_port"] = None        # differs per stream
                ins = {f.get("in_port", in_port) for f in flows}
                d["hops"][0]["in_port"] = next(iter(ins)) if len(ins) == 1 else None
                d["flows"] = [dict(label=f.get("label") or f["mcast"], mcast=f["mcast"],
                                   in_port=f.get("in_port", in_port),
                                   out_port=f.get("out_port", out_port),
                                   src_idx=f.get("src_idx")) for f in flows]
            elif d.get("flow") is not None:
                d["flow"] = _ks[d["flow"]]
            elif kind in ("hop_start", "hop_fail"):
                d["flows"] = list(_ks)                  # only this set's rows
            if kind == "rollback_done":
                d["flows"] = [_ks[k] for k in (d.get("flows") or range(len(_ks)))]
            emit(kind, **d)

        sub = [flows[k] for k in ks]
        if undo:
            # The same multicast out several ports shares its mappings: only the
            # last set to use them may clear them, or the later sets find nothing
            # to un-route and leave their crosspoints pointing at empty slots.
            later = {flows[j]["mcast"] for o, js in sets.items()
                     if list(sets).index(o) > list(sets).index(op) for j in js}
            sub = [dict(f, keep_mappings=True) if f["mcast"] in later else f for f in sub]
        if cancel and cancel():
            break
        try:
            _, res, ok = route_group(topo, sub, src_ip_box, in_port, dst_ip, vlan, live,
                                     undo, stream_kbps, log, out_port=op, event=ev,
                                     atomic=atomic, on_copy=on_copy, cancel=cancel, keep=done)
        except Exception as exc:                # topology / login: this set only
            log("ERROR (out p%s): %s" % (op, exc))
            ev("hop_fail", hop=None, flow=None, ip=None, error=str(exc))
            res, ok = {}, [False] * len(ks)
        for j, k in enumerate(ks):
            results[k] = res.get(j, [])
            flow_ok[k] = ok[j]
    if revert_finished():
        return False, results, [False] * len(flows)
    return all(flow_ok), results, flow_ok


def read_flows(path):
    """label,mcast[,srcip[,in_port[,out_port[,src_idx]]]] per line; '#' comments
    and a header row are skipped.  Blank optional cells take the CLI defaults."""
    flows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.reader(l for l in fh if l.strip() and not l.lstrip().startswith("#")):
            row = [c.strip() for c in row]
            if not row or row[0].lower() in ("label", "name"):
                continue
            if len(row) == 1:
                row = [row[0], row[0]]
            row += [""] * (6 - len(row))
            f = dict(label=row[0], mcast=row[1], srcip=row[2] or None)
            if row[3]:
                f["in_port"] = int(row[3])
            if row[4]:
                f["out_port"] = int(row[4])
            if row[5]:
                f["src_idx"] = int(row[5])
            flows.append(f)
    return flows


def main():
    ap = argparse.ArgumentParser(
        description="Route multicasts across IPX / NATx hops.")
    ap.add_argument("--mcast", action="append",
                    help="multicast address; repeat for a group that must all land")
    ap.add_argument("--flows", help="CSV of label,mcast[,srcip[,in_port[,out_port[,src_idx]]]] -- e.g. a "
                                       "2110 source, or streams each with its own ports")
    ap.add_argument("--srcip", help="source IP, required to add a source manually "
                                    "(default for every flow)")
    ap.add_argument("--from", dest="src_box", required=True,
                    help="box where the stream enters the fabric")
    ap.add_argument("--in-port", type=int,
                    help="UI port number it arrives on (read from --src-idx if "
                         "omitted)")
    ap.add_argument("--src-idx", type=int, action="append",
                    help="existing mapping on --from to start from (displayed "
                         "index); once per --mcast, same order. --undo only "
                         "un-routes it, never clears it")
    ap.add_argument("--reuse-idx", type=int,
                    help="single flow, --from box: take over this idle mapping (IGMP on, "
                         "routed nowhere) instead of adding a new slot -- for a router "
                         "whose IGMP table is full. Put back if the run rolls back")
    ap.add_argument("--to", dest="dst_box", required=True, help="destination box")
    ap.add_argument("--out-port", type=int,
                    help="egress port on the destination box; with --to equal to "
                         "--from, routes out of that one box")
    ap.add_argument("--vlan", type=int, help="override the discovered VLAN")
    ap.add_argument("--bitrate", type=int, default=0,
                    help="expected Kbps (whole group), for the headroom check before "
                         "anything is measurable")
    ap.add_argument("--best-effort", action="store_true",
                    help="for a group: on a flow failure unwind only that flow and "
                         "keep the rest (default: all or nothing)")
    ap.add_argument("--copies", choices=("abort", "replace", "keep"), default="abort",
                    help="egress port already carries another copy of the multicast: "
                         "abort (default), replace (un-route the copy; put back on "
                         "rollback) or keep (route ours alongside)")
    ap.add_argument("--live", action="store_true",
                    help="actually write; without it nothing is changed")
    ap.add_argument("--undo", action="store_true",
                    help="un-route and clear the mappings this tool would create")
    ap.add_argument("--boxes"), ap.add_argument("--links")
    a = ap.parse_args()

    flows = read_flows(a.flows) if a.flows else []
    flows += [dict(mcast=m) for m in (a.mcast or [])]
    if not flows:
        ap.error("give --mcast (repeatable) or --flows")
    for f in flows:
        f["srcip"] = f.get("srcip") or a.srcip
    if a.src_idx:
        if len(a.src_idx) != len(flows):
            ap.error("--src-idx must be given once per flow")
        for f, i in zip(flows, a.src_idx):
            f["src_idx"] = i
    if a.reuse_idx is not None:
        if len(flows) != 1:
            ap.error("--reuse-idx applies to a single flow")
        flows[0]["reuse_idx"] = a.reuse_idx
    for f in flows:
        if f.get("src_idx") is not None and "in_port" not in f and a.in_port is None:
            f["in_port"] = None                 # read from its index
        if f.get("in_port", a.in_port) is None and f.get("src_idx") is None:
            ap.error("%s: give --in-port (or an in_port / src_idx in --flows)" % f["mcast"])
    if len({(f["mcast"], f.get("out_port", a.out_port)) for f in flows}) != len(flows):
        ap.error("the same multicast is listed twice for one out port")

    topo = Topology(a.boxes, a.links)
    log = print
    if not a.live:
        log("DRY RUN -- nothing will be written.  Add --live to apply.")

    ok, results, flow_ok = route_sets(
        topo, flows, a.src_box, a.in_port, a.dst_box, a.vlan, a.live, a.undo,
        a.bitrate, log, out_port=a.out_port, atomic=not a.best_effort, on_copy=a.copies)

    log("")
    log(BAR)
    for k, f in enumerate(flows):
        log("%-12s %-18s %s" % (f.get("label") or "", f["mcast"],
                                "OK" if flow_ok[k] else "FAILED"))
        for ip, status in results[k]:
            log("    %-18s %s" % (ip, status))
    log(BAR)
    if len(flows) > 1 and a.live and any(flow_ok) and not all(flow_ok):
        # Only possible with --best-effort: say plainly the source is incomplete.
        log("WARNING: %d of %d flows landed -- the source is INCOMPLETE. Re-run the "
            "failed ones, or --undo the group." % (sum(flow_ok), len(flows)))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
