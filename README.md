# mcast_router

Routes a multicast across however many IPX / NATx hops sit between where it enters
the fabric and where you want it.

```bash
# dry run -- the default, nothing is written
python mcroute.py --mcast 239.123.10.8 --srcip 10.10.81.10 \
    --from 172.16.123.6 --in-port 1 --to 172.16.154.39

# apply
python mcroute.py ... --live

# put it back exactly as it was
python mcroute.py ... --live --undo
```

## Groups (2110 sources)

A 2110 source is one video, several audio groups and ANC, and it only works if they
all land. Route them together:

```bash
python mcroute.py --mcast 239.154.156.1 --mcast 239.154.156.11 --mcast 239.154.156.12 ... \
    --srcip 10.10.80.28 --from 172.16.123.5 --in-port 1 --to 172.16.154.39 --out-port 97
python mcroute.py --flows source.csv ...       # label,mcast[,srcip[,in_port[,out_port[,src_idx]]]] per line
```

- **Hop by hop, not flow by flow.** At each box every flow is mapped, the crosspoints
  are written back to back, then the box is settled and diffed once, and all bitrates
  are confirmed in one polling loop. Flow by flow, an 18-flow source over 4 hops was
  ~17 min of settles and waits. This way it is one of each per hop.
- **All or nothing by default.** If any flow fails, every flow's writes are rolled back.
  A source with its audio missing is a broken source that looks routed.
  `--best-effort` unwinds only the failed flow and reports the source as incomplete.
- **Per flow:** its own source IP (from the CSV or the GUI row; `--srcip` is the
  default), its own mapping slot at each hop, and the VLAN copied from its port.
- **Per hop:** one preflight sized for the whole group's measured rate.

## GUI

```bash
python mcroute_gui.py          # then open http://127.0.0.1:5050
```

**Side menu (2026-11-16):** laid out like the IPX's own web UI -- a left menu opens one
page at a time: **Route** (the form + Path), **Find a port**, **Source discovery**,
**Route list** (its run progress shows under the list). The page is in the URL
(`#route`, `#find`, `#disc`, `#list`); the menu box below shows what the Route form holds.

**Page layout (2026-11-09):** one form for one stream or many.
- **Route line:** **From** box + port → **To** box + port.
- **Stream table:** Multicast | Source | In | Out.
  - **In** takes a port (`126`) or an existing mapping (`idx 165`).
  - Blank cells show the From / To port they will use.
- **Port picker:** clicking any port field lists that box's ports with their labels,
  UP / DOWN and speed; type to filter.
- **Paste list:** takes `mcast, source, in, out` lines or the `--flows` CSV.
- **Options:** VLAN, expected rate and all-or-nothing, behind one collapsed line.
- **Buttons:** **Dry run**, **Route**, **Remove**. Route and Remove confirm first.
  While a run is going, the first button stops it:
  - **Dry run:** Stop.
  - **Route:** **Cancel + revert** (2026-11-10, `POST /api/cancel`). The engine stops
    at its next safe point (each hop, each stream, just before the crosspoint writes,
    every bandwidth poll, or a pending question) and rolls back the run's journal.
    That covers routes, added mappings, copies taken off by Replace (re-routed), and
    every out-port set that had already finished. It never stops inside a write, so
    nothing is left un-journaled. It lands within one bandwidth poll (~5 s); a 4 s
    crosspoint settle in progress finishes first. On FAKE boxes, a cancel mid hop 2
    reverted 4 writes in 2.8 s. **Not yet run on hardware.**
  - **Remove:** **Stop removing**. Stops at the next safe point. What was already
    removed stays removed; there is nothing to revert.
  - **Engine:** `route_group(cancel=, keep=)` and `route_sets(cancel=)`. The CLI does
    not use it (Ctrl+C there is still unsafe mid-run).
- **Log:** collapsed, and opens on a failure.
- **One page only:** the classic page (`/classic`) was removed on 2026-11-10; it is in git history.

**Find a port (2026-11-10):** pick one router, or **All routers** (every box in
`boxes.csv`, read in parallel, ~7-14 s the first time after a restart), to list every
port. Up ports are green and down ports red, with the speed, rx / tx, label and the
`links.csv` peer. Filter by text (words ANDed across router IP, port, label and peer)
or by All / Up / Down. **From** / **To** on a row puts that box and port on the route line.
- **Speed column:** the actual link speed, plus `set X` when the configured speed
  differs (Auto, or a down port). g3 settings come from a slow json read (~10 s for
  32 ports), done once per box in the background and kept; the list fills them in
  a few seconds later.
- **Sources** on a row opens that port on the Source discovery page.
- **Speed ▾** opens that port's speed options. The page asks first; the server
  refuses while a run is going and logs each change to `runs/*_portspeed_*.jsonl`.
- **g3:** varid 307 (json, `{"state": {"value": v}}`), options read from the port.
  A change to or from **Auto** is written, but only after a confirm warning that it
  takes effect after a card reboot (catalog). The reboot is left to the user.
- **Labels:** click a label to rename the port (g3 varid 303, exe 344, at most 64
  characters). Each rename is logged to `runs/*_portlabel_*.jsonl`.

**Source discovery page (2026-11-10):** pick a router and an ingress port to list
every stream the box sees arriving there (`/api/discovery`, read-only): multicast,
source IP, VLAN, mapped index, and the mapping's bandwidth (64) when it has one.
- **Duplicates:** the g3 table lists some streams twice (168.41 p3: 6 rows, 3 streams);
  they are merged.
- **Loading streams:** tick streams, pick **Send to** (any router, any port), then
  **Load into route** or **Load + dry run**. This fills From = that port, To = the
  destination, and one stream row each, replacing the stream list. Nothing is
  written until you press Route.
- **Mapped streams** go in as `idx N`, so Remove un-routes them but never clears the
  existing mapping.
- **VLAN:** the loader does not touch the VLAN option. On auto each hop copies its
  own port's VLAN, and they differ along a path (239.168.253.1: VLAN 1 on 154.39,
  0 on 168.41, 1 on 192.179).
- **Not listed does not mean absent.** A stream can arrive without appearing in
  discovery (239.123.10.8, 2026-09-24).
- **+ Add to list** puts the ticked streams in the Route list (below), with the
  Send-to destination if one is set.

**History page (2026-12-03):** every live route run read back from `runs/`
(`GET /api/history`), newest first, each stream marked ROUTED, FAILED (rolled
back) or REMOVED (a later live Remove took it out). Tick streams and **Load
ticked into list**; from the Route list they can be removed or routed again.
Only what this tool did is known -- changes made elsewhere are not seen.
**Clear** on the path card clears the last result from the screen (log, list
statuses); nothing on the routers or in `runs/` changes.

**Find a source page (2026-11-19):** type a multicast (or part of one, e.g.
`239.16.242.`) and pick a router or **All routers**: every source mapping that
matches -- idx, source IP, the port it comes in on (with its label), VLAN, detected
bandwidth and every port it is routed out of (`GET /api/sources`, read-only; the
slot table is read fresh, ~5-7 s per router, all routers in parallel). Only
mapped sources are listed; **Port sources** opens that ingress port in Source
discovery, **+ List** adds the mapping to the Route list. **Remove** (2026-11-26)
deletes a mapping (`POST /api/source/remove`): refused during a run, rechecks the
slot still holds that multicast, un-routes it from every port (diffed), clears the
slot and reads it back; a stream with detected bandwidth must be confirmed by
typing its multicast. Each removal is saved to `runs/*_srcremove_*.jsonl` with
the source IP, ingress, VLAN and ports needed to recreate it.

**Route list page (2026-11-11):** collect streams from any router and port, give each
its own To (any router, any port, the same router included), and run them as one job.
- **Adding:** in Source discovery, tick streams and press **+ Add to list**, then repeat
  on other ports or routers. Duplicates are skipped. The list is kept in this browser
  (localStorage `mcroute-list`).
- **To:** set on each row (router + port, with the port search); **Same** in the To
  header copies row 1's To to every row. Only ticked rows run.
- **Run:** **Dry run list**, **Route list**, **Remove list** (`POST /api/batch`).
  - Items are grouped by (From router, To router). Each group is a normal
    `route_sets` run, so out ports may differ within a group. Groups run one after
    another as one job, and the page shows each group's path as it runs.
  - Every group is validated before anything starts. The usual multi-stream rule
    applies: one multicast cannot enter on two ports within one From → To pair.
  - Best effort across groups; **All or nothing** (from the route form) applies
    within a group's out-port set. VLAN and expected rate also come from the form.
  - Mapped streams are sent as `idx N` (Remove keeps that mapping).
  - Each row shows its status: QUEUED, RUNNING, ROUTED / DRY OK / REMOVED, FAILED,
    REVERTED, STOPPED.
- **Cancel + revert:** covers the whole list. The groups share one journal list
  (`route_sets(keep=)`), so a cancel in group N also reverts groups 1..N-1. Checked
  on FAKE boxes: 2 groups, cancel in group 2 while it was asking about a copy,
  9 writes reverted, all boxes back to the start. **Not yet run on hardware.**
- **Speed of the port lists (2026-11-09):** the 303 / 344 labels read 32–260 ports in
  ~0.1 s, against 1–6 s for the crosspoint table. The server keeps each box logged
  in and reads its port numbers once. The page prefetches the From / To boxes, so
  the picker opens instantly.
- **exe:** varid 236, codes 0 = 10G, 2 = 25G, 3 = 100G. This map was inferred from
  236 against the actual rate (920) on 1,048 ports; code 1 was never seen and is not
  offered.
- **Not yet tested:** the speed write has not been run against hardware.

Earlier page (removed 2026-11-10); the engine behaviour below still holds:
- **Two modes:**
  - **Single multicast:** one address and a source IP.
  - **Multiple streams:** any number of independent multicasts in one run, one row
    each: multicast, source IP, **In p**, **Idx**, **Out p**. Blank cells take the
    form's defaults. All rows share the entry box and exit box, but each can enter on
    its own port and leave by its own port (1 -> 1).
    - **Idx:** the stream's existing mapping on the entry box (e.g. one already added
      from discovery). The port is read from it, and undo un-routes it but never
      clears it.
    - **Sets:** a hop writes one egress port at a time, so each out port is routed as
      its own set, one after another, and shown as one run.
    - **Same multicast out several ports:** allowed. It shares its mappings, and undo
      leaves those for the last set to clear.
    - **Best effort by default:** a stream that fails is rolled back and the others
      stay routed. "All or nothing" holds within one out port's set, not across sets.
    - **CLI equivalent:** `--flows` CSV `label,mcast,srcip,in_port,out_port,src_idx`.
    - **2110 source:** there is no separate mode (removed 2026-11-05). Add one row
      per essence and tick **All or nothing**, so a source with an essence missing is
      rolled back as a whole.
    - **Progress:** a stream-by-hop grid under the box chain; each box card shows
      "n / N streams".
- **Other inputs:** entry box and port, exit box and port.
- **Advanced:** existing source index, VLAN, expected Kbps.
- **Buttons:** Preview (reads `links.csv` only), Dry run (reads the boxes, writes nothing),
  Live (asks you to confirm the exact path first), and an Undo option.
- **Live progress:** each hop card goes CONNECTING, CHECKING, MAPPED, VERIFYING BITRATE,
  then ROUTED with the measured Mbps. A hop with no traffic turns amber. A failure turns
  red, and earlier hops are marked ROLLED BACK.
- **Run logs:** every run is saved to `runs/<time>_<mcast>_<route|undo>_<live|dry>.jsonl`.
  The page shows only the latest run.
- **Manual add at any hop:** a hop where the stream is missing from discovery gets the
  source added by hand. It uses the source IP you gave, or one learned from an earlier
  hop's mapping, and the VLAN the other sources on that port use (IPX edge ports: 0,
  NATX inter-box links: 1).
- **IGMP table full -> take over an idle slot (2026-12-04):** when a manual add on the
  first router cannot switch IGMP on (see the trap below) and no traffic arrives, the
  failure banner offers **Take over an idle slot**. It lists that router's mappings
  that already have IGMP on, are routed out of no port and show no traffic, lowest
  index first (about 20 s to read). Pick one and the same route runs again with
  your multicast written into that slot; if it fails, the slot is put back exactly as
  it was. It is someone else's mapping, so the choice is yours. CLI: `--reuse-idx N`.
- **Safety:** one run at a time. Listens on 127.0.0.1 only, so it is not exposed to the
  network unless you pass `--host`. Reloading the page mid-run picks the run back up.

Extra flags: `--out-port` (egress on the destination box), `--vlan`, `--bitrate`
(expected Kbps, so the headroom check has a number to work with before anything is
measurable), `--mcast` repeated or `--flows` for a group, `--best-effort`,
`--src-idx` (start from an existing mapping on `--from`; `--in-port` is then read
from it, and `--undo` only un-routes it, never clears it).

## Hairpin through the Packet Twister

The twister hangs off 192.179: p2 -> twister SFP1 (`sfp[0]`), SFP2 (`sfp[1]`) -> p12.
Two runs per stream -- into the twister on one box, then the return leg onward:

```bash
# existing source idx 1287 on 192.179, out p2 into the twister
python mcroute.py --mcast 239.16.232.1 --src-idx 1287 \
    --from 172.16.192.179 --to 172.16.192.179 --out-port 2

# back in on p12, on to 154.39 p11
python mcroute.py --mcast 239.16.232.1 --srcip <src> \
    --from 172.16.192.179 --in-port 12 --to 172.16.154.39 --out-port 11
```

192.179 then holds the same address twice (original + p12 return). Sources are
resolved by **(multicast, ingress port)** at every hop, so the return leg carries
the impaired copy, never the original. Other copies are logged and left alone.
The twister filter must be programmed first or nothing comes back on p12 and hop 1
stops at bandwidth 0.

Refused before any write: routing out the port a stream arrives on.

**An egress port that already carries another copy of the same address** (the far
end would get both, e.g. the unimpaired stream too) stops and shows each copy's idx,
ingress port, source IP, VLAN and bandwidth detected. The GUI asks; the CLI takes
`--copies abort|replace|keep` (default abort):
- **Replace:** un-routes the copies from that port (mappings left alone) and routes
  ours. If the run then rolls back, the copies are routed back.
- **Keep both:** routes ours alongside.
- **Abort:** fails the stream and rolls back.

**Same address, same port, different sender = a different stream.** MEASURED
2026-11-09: 168.41 p31 held 239.168.254.1 from 10.10.246.50 (idx 365) and
10.10.245.50 (idx 385), both routed to p11; the stream came from 10.10.20.254. The
tool took idx 365 as "ours" and failed on 385. Now a mapping on the right port is
only ours if its source IP matches one seen on a box (discovery, or an earlier hop's
mapping). A source IP that was only typed still just picks among them, since a typo
must not rule out the real mapping (2026-10-22).

## Files

| file | what |
|---|---|
| `mcroute.py` | CLI, per-hop orchestration, pre-flight, rollback |
| `mcast_lib.py` | `Box` — one device; family detection, discovery, mappings, crosspoints |
| `topology.py` | loads the CSVs, finds the path (fewest hops) |
| `boxes.csv` | every box, its model and port count |
| `links.csv` | the wiring — the only thing that cannot be read live |
| `ipx128_172.16.123.40_varids.csv` | full varid dump for the IPX-128, with SNMP object names |

## What it does per hop

1. **Pre-flight** both ports: link up, and `tx + stream <= 80% of line rate`. The
   whole hop is reported at once rather than failing mid-write.
2. **Resolve the source on this box.** Indexes are local — carrying one forward from
   the previous hop routes somebody else's stream.
   - **Discovery first:** the ingress port's discovery table names the slot a stream
     is mapped to (`Present [idx]` on g3, `Mapping Index` on exe — both the
     displayed index, checked 2026-11-05). One request; the slot is then confirmed by
     reading it.
   - **Otherwise every slot is read** (no lookup by address exists: 8 requests on g3,
     32 on exe) — **once per box per run**, cached, and reused for every stream and
     for the free-slot search. A free slot is re-read live before use, since the
     box is shared.
3. **Map it** if it isn't already: at the lowest unpopulated slot, from
   `(ingress port, source IP)`.
4. **Route** it out the port facing the next box, diffing the entire crosspoint
   table before and after.
5. **Verify by bitrate**, not by the write returning OK.

## Things that will bite you

**A multicast missing from discovery is not a multicast that is missing.**
`239.123.10.8` was arriving at 25 Mbps on 123.6 port 1 and never once appeared in
that port's discovery table. Map it manually and read the bandwidth before
concluding anything.

**g3 routers allow 1024 sources with IGMP on, and 123.5 is at the limit.** MEASURED
2026-12-04: 930 Include + 94 Exclude = exactly 1024 of 2048 slots; every other slot is
Off. A new slot cannot be switched on (`IPC Set error` on `53.<i>`), so the IPX never
joins and a switch-fed port reads 0 Kbps -- the log line to look for is
`!! filter mode not set (... IPC Set error ...)`. Not an index limit: Include slots go
up to 1603. A slot that already has IGMP on keeps it when its fields are overwritten,
which is what "use a lower index" was really doing. 815 of the 1024 are routed out of
no port.

**A freshly created source reports a garbage first bandwidth reading.** A slot that
had just been written read 47,163 Kbps for a stream that was not arriving at all,
then settled to 0. `wait_for_bandwidth` therefore discards the first sample and
requires two consecutive readings within 25% of each other. Taking the first
non-zero value certifies dead streams as healthy — the one thing the check exists
to prevent.

**Read bandwidth after routing, and give it time.** On the 09-24 path it only appeared
once a source was mapped AND routed. On 123.5 (IPX-64-G6), a mapped but un-routed source
read 25.4 Mbps. Either way a fresh mapping can read 0 for a while, so the tool waits the
full 60 s before calling a hop dead.

**The IPX web server drops requests now and then** (`RemoteDisconnected`). `Box.rpc`
retries with a fresh login instead of failing the hop.

**`Monitor State` is not a health flag.** It reads 2 for a source that is merely
routed at zero traffic, and 1 when traffic is present. Use `Bandwidth Detected`.

**Blanking the multicast address deletes the whole entry.** Source IP, ingress port
and vlan go with it, and any further write to that slot is rejected because there is
no longer an entry to write to. `clear_source` writes only the address.

**Creating a source is not instant.** The address write is what creates the entry;
batching the other fields alongside it races and they come back `IPC Set error`.
Write the address, wait for it to read back, then fill in the rest.

**A mapping matches only if source IP, ingress port AND VLAN are all right.**
For a stream missing from discovery, the tool used to write VLAN 1. Every box surveyed
on 2026-10-01 maps its sources on VLAN 0 (123.5: 1362/1427, 123.6: 425/472,
192.179: 1341/1350). A VLAN-1 mapping of `239.154.156.158` on 123.5 port 1 read 0 Kbps
and was rolled back as "not arriving", which looked like "high indexes don't work".
They do: slots 1030 to 1505 on that box carry traffic. The tool now copies the VLAN the
other sources on the same port use (0 if there are none) and logs the choice; `--vlan`
overrides it.

**Displayed index = varid index + 1.** Every method here takes the *displayed*
index and converts internally. Ad-hoc scripts that pass raw varid indexes read and
report the wrong stream — this bit twice during development, both times producing a
confident but completely wrong reading about a neighbouring tenant's traffic.

**Crosspoint writes are additive and shared.** Every write diffs the full table and
aborts if anything other than the intended index moved.

## Verified

`239.123.10.8`, 25.2 Mbps, `10.10.81.10` → five hops
`123.6 → 123.5 → 123.40 → 151.150 → 154.39`, measured at every hop.

`239.123.10.89` was then built and torn down over the same path to exercise
`--undo`; it is not being played out, which is what the bitrate check now catches.
