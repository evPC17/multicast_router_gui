"""
Talking to Evertz IPX / NATX boxes for multicast routing.

Three device models, two varid sets, two transports.  Which one a box uses is read
from its own WebEASY-Productinfo meta tag -- never assumed, because reading the wrong
family returns empty strings that look exactly like an idle port.

Verified against hardware 2026-09-24; see
~/.claude/skills/evertz-lab/references/multicast-routing-tool.md
"""
import base64
import copy
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests

TIMEOUT = 30
RPC_RETRIES = 3

# Background slot-table reads for the later hops of a path (Box.prefetch_slots).
_PREFETCH = ThreadPoolExecutor(max_workers=8, thread_name_prefix="slots")
# g3 Filter Mode values, as read on 123.5: 0 = IGMPv3 Include (what the web UI's
# manual Add writes), 2 = Off (IGMP disabled; the default for API-created slots).
FILTER_INCLUDE = 0
FILTER_NAMES = {0: "include", 1: "exclude", 2: "off"}


class DeviceError(RuntimeError):
    pass


# "g3"   3080IPX-32-G3 / -64-G6 and friends
# "exe"  3080IPX-128 and NATX-xx-100G  (same varids, different transport)
VARIDS = {
    "g3": dict(
        mcast="50", ingress="52", filtermode="53", srcip="54",
        vlan="57", bwmon="60", state="62", bw="64",
        discovery="172", xpoint="71",
        speed="251", link="252", rx="32", tx="33", label="303",
        count="46", max_sources=2048,
        speed_unit_kbps=True, link_up_value=0,
        # params per GET request.  MEASURED 2026-12-09 on 123.5: cost is ~4 ms
        # per param whatever the batching (256: 1.2 s, 2048 in one: 8.0 s) and
        # parallel requests gain nothing -- the box is CPU-bound -- so keep 256.
        batch=256,
    ),
    "exe": dict(
        mcast="950", ingress="52", filtermode=None, srcip="54",
        vlan="57", bwmon=None, state="62", bw="64",
        discovery="96", xpoint="71",
        speed="920", link="921", rx="932", tx="933", label="344",
        count="946", max_sources=8192,
        speed_unit_kbps=False, link_up_value=0,
        # MEASURED 2026-12-09 on 154.39: 256 per request 0.16 s, 1024 in one
        # 0.61 s, 2048 in one 1.15 s (all returned) -- per-request overhead
        # dominates, so fewer, bigger requests.
        batch=1024,
    ),
}

_PRODUCTINFO = re.compile(r'WebEASY-Productinfo"\s+content="([^"]+)"')


def _decode_productinfo(html):
    m = _PRODUCTINFO.search(html)
    if not m:
        return {}
    try:
        return json.loads(base64.b64decode(m.group(1)))
    except Exception:
        return {}


class Box:
    """One IPX or NATX.  Detects its own family and transport on construction."""

    def __init__(self, ip, user="root", pw="evertz"):
        self.ip = ip
        self.s = requests.Session()
        self.sid = None

        login = self.s.get("http://%s/login.php" % ip, timeout=TIMEOUT).text
        info = _decode_productinfo(login)
        self.model = info.get("name", "?")
        self.options = info.get("options", "")

        if "NATX" in self.model.upper():
            self.family, self.kind = "exe", "natx"
            self.url = "http://%s/v.1.5/php/datas/cfgjsonrpc.php" % ip
        elif "128" in self.model:
            self.family, self.kind = "exe", "ipx"
            self.url = "http://%s/cgi-bin/cfgjsonrpc" % ip
        else:
            self.family, self.kind = "g3", "ipx"
            self.url = "http://%s/cgi-bin/cfgjsonrpc" % ip

        self.v = VARIDS[self.family]
        self._slots = None                  # slot_table() cache: {idx: multicast}

        self._creds = (user, pw)
        self._login()

    def _login(self):
        # A session is required on the IPX-128 and the NATX, harmless elsewhere.
        # "CGIAuth Request not permitted" means no session -- not bad credentials.
        user, pw = self._creds
        self.user = user
        for u, p in ((user, pw), ("admin", "admin")):
            self.s.post("http://%s/login.php" % self.ip,
                        data={"user": u, "password": p,
                              "SubmitPassword": "Login", "location": "index.php"},
                        timeout=TIMEOUT, allow_redirects=False)
            if self.s.cookies.get("webeasy-loggedin") == "true":
                self.user = u
                break
        self.sid = self.s.cookies.get("PHPSESSID")

    def __repr__(self):
        return "<%s %s family=%s>" % (self.ip, self.model, self.family)

    # ---- transport --------------------------------------------------------- #
    def rpc(self, method, parameters):
        body = json.dumps({"jsonrpc": "2.0", "method": method,
                           "params": {"parameters": parameters},
                           "id": 1, "username": self.user})
        # MEASURED 2026-10-01 on 123.5: the web server sometimes drops a request
        # mid-poll ("RemoteDisconnected"). Failing the hop on that rolled back a
        # route that was fine. Retry with a fresh session instead. Every call
        # here is safe to repeat: GETs, value SETs, and crosspoint route/un-route
        # of one index all land in the same state if sent twice.
        for attempt in range(RPC_RETRIES + 1):
            headers = {"X-Requested-With": "XMLHttpRequest",
                       "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
            if self.sid:
                headers["Authorization"] = "Session %s" % self.sid
            try:
                r = self.s.post(self.url, data=body, timeout=TIMEOUT, headers=headers)
                break
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt == RPC_RETRIES:
                    raise DeviceError("%s %s: no response after %d attempts (%s)"
                                      % (self.ip, method, attempt + 1, exc))
                time.sleep(1.5 * (attempt + 1))
                self.s = requests.Session()
                try:
                    self._login()
                except requests.RequestException:
                    pass                    # next attempt reports it if it persists
        if r.status_code != 200:
            raise DeviceError("%s %s HTTP %s" % (self.ip, method, r.status_code))
        try:
            return r.json()
        except ValueError:
            raise DeviceError("%s %s non-JSON: %s" % (self.ip, method, r.text[:120]))

    def get(self, ids):
        ids = list(ids)
        out = {}
        n = self.v.get("batch", 256)
        for i in range(0, len(ids), n):
            res = self.rpc("get", [{"id": a, "type": b} for a, b in ids[i:i + n]])
            for p in res["result"]["parameters"]:
                out[p["id"]] = p.get("value", None)
        return out

    def get1(self, varid, typ="integer"):
        sfx = {"integer": "@i", "string": "@s", "json": "@j"}[typ]
        return self.get([(varid + sfx, typ)]).get(varid + sfx)

    def set(self, parameters):
        res = self.rpc("set", parameters)
        bad = [p for p in res.get("result", {}).get("parameters", [])
               if p.get("status") != "success" or "error" in p]
        if bad:
            raise DeviceError("%s set rejected: %s" % (self.ip, json.dumps(bad)[:200]))
        return res

    def set1(self, varid, value, typ="integer"):
        sfx = {"integer": "@i", "string": "@s"}[typ]
        p = {"id": varid + sfx, "type": typ, "value": value}
        if typ == "string":
            p["value-length"] = len(value)
        return self.set([p])

    # ---- ports ------------------------------------------------------------- #
    def port_state(self, ui_port):
        """UI port N is varid index N-1 on every family."""
        i, v = ui_port - 1, self.v
        ids = [("%s.%d@i" % (v["speed"], i), "integer"),
               ("%s.%d@i" % (v["link"], i), "integer"),
               ("%s.%d@i" % (v["rx"], i), "integer"),
               ("%s.%d@i" % (v["tx"], i), "integer")]
        if v["label"]:
            ids.append(("%s.%d@s" % (v["label"], i), "string"))
        r = self.get(ids)
        speed = r.get("%s.%d@i" % (v["speed"], i)) or 0
        if not v["speed_unit_kbps"]:
            speed *= 1000                    # 920 reports Mbps; 251 reports Kbps
        return dict(port=ui_port, speed_kbps=speed,
                    up=(r.get("%s.%d@i" % (v["link"], i)) == v["link_up_value"]),
                    rx_kbps=r.get("%s.%d@i" % (v["rx"], i)) or 0,
                    tx_kbps=r.get("%s.%d@i" % (v["tx"], i)) or 0,
                    label=(r.get("%s.%d@s" % (v["label"], i)) or "")
                    if v["label"] else "")

    # Configured port speed.  g3: varid 307, json {"options": [...], "state":
    # {"value": "2"}} per port, written as {"state": {"value": ...}} (the web UI's
    # ControlCombos.set).  The catalog: "Must reboot card after change to or from
    # Auto" -- written anyway, the GUI warns.  exe: varid 236, an integer code; the map
    # below was inferred 2026-11-09 from 236 vs actual rate (920) on all 1,048
    # ports of 154.39, 151.150 and 123.40.  Code 1 was never seen (40G?): left out.
    EXE_SPEEDS = [("0", "10G"), ("2", "25G"), ("3", "100G")]
    SPEED_VARID = {"g3": "307", "exe": "236"}

    # Port labels are their own RW varid -- g3 303 "Port Name" (equal to the
    # crosspoint output label on all 64 ports of 168.41 / 192.179), exe 344 -- and
    # a batched GET reads 32-260 of them in ~0.1 s, against 1-6 s for the
    # crosspoint table (2026-11-09).  Only the port NUMBERS come from that table.
    def port_numbers(self):
        outs = self.crosspoints(1).get("outputs", {})
        return sorted(int(p) for p in outs if str(p).isdigit())

    def port_labels(self, ports):
        """{port: label}; a label that is just the port number counts as none."""
        key = lambda p: "%s.%d@s" % (self.v["label"], p - 1)
        got = self.get([(key(p), "string") for p in ports])
        return {p: ("" if (got.get(key(p)) or "") == str(p) else got.get(key(p)) or "") for p in ports}

    def set_port_label(self, ui_port, text):
        """Write a port's label; returns what the box read back."""
        key = "%s.%d" % (self.v["label"], ui_port - 1)
        self.set1(key, text, "string")
        return self.get1(key, "string")

    def port_speed_setting(self, ui_port):
        """(current value, [(value, label), ...]) of one port's configured speed."""
        i = ui_port - 1
        if self.family == "g3":
            key = "%s.%d@j" % (self.SPEED_VARID["g3"], i)
            j = self.get([(key, "json")]).get(key) or {}
            return (str((j.get("state") or {}).get("value", "")),
                    [(str(x.get("value")), x.get("label", "")) for x in j.get("options", [])])
        key = "%s.%d" % (self.SPEED_VARID["exe"], i)
        return str(self.get1(key, "integer")), list(self.EXE_SPEEDS)

    def ports_overview(self, speed_cfg=True, ports=None):
        """Every port: label, link, actual and configured speed, rx/tx.  Read-only,
        batched GETs (`ports` = port_numbers(), passed in when cached).  On g3 the
        configured speed is one json read per port (~10 s for 32 on 168.41,
        2026-11-09): speed_cfg=False skips it (speed_cfg None, no options)."""
        v = self.v
        ports = ports or self.port_numbers()
        labels = self.port_labels(ports)
        ids = []
        for p in ports:
            i = p - 1
            ids += [("%s.%d@i" % (v[k], i), "integer") for k in ("speed", "link", "rx", "tx")]
            if self.family == "exe":
                ids.append(("%s.%d@i" % (self.SPEED_VARID["exe"], i), "integer"))
        r = self.get(ids)
        cfg = {}
        if self.family == "g3" and speed_cfg:
            cfg = self.get([("%s.%d@j" % (self.SPEED_VARID["g3"], p - 1), "json") for p in ports])
        out = []
        for p in ports:
            i = p - 1
            label = labels[p]
            speed = r.get("%s.%d@i" % (v["speed"], i)) or 0
            if not v["speed_unit_kbps"]:
                speed *= 1000
            if self.family == "g3" and not speed_cfg:
                options, current = [], None
            elif self.family == "g3":
                j = cfg.get("%s.%d@j" % (self.SPEED_VARID["g3"], i)) or {}
                options = [(str(x.get("value")), x.get("label", "")) for x in j.get("options", [])]
                current = str((j.get("state") or {}).get("value", ""))
            else:
                options = list(self.EXE_SPEEDS)
                current = str(r.get("%s.%d@i" % (self.SPEED_VARID["exe"], i)))
            out.append(dict(port=p, label=label,
                            up=r.get("%s.%d@i" % (v["link"], i)) == v["link_up_value"],
                            speed_kbps=speed, rx_kbps=r.get("%s.%d@i" % (v["rx"], i)) or 0,
                            tx_kbps=r.get("%s.%d@i" % (v["tx"], i)) or 0,
                            speed_cfg=current,
                            speed_options=[dict(value=a, label=b) for a, b in options]))
        return out

    def set_port_speed(self, ui_port, value):
        """Set a port's configured speed to one of its own options (see above).
        Returns the value read back.  Shared equipment: the link drops and
        renegotiates -- the caller confirms with the user first."""
        i, value = ui_port - 1, str(value)
        if self.family == "g3":
            key = "%s.%d@j" % (self.SPEED_VARID["g3"], i)
            current, options = self.port_speed_setting(ui_port)
            options = dict(options)
            if value not in options:
                raise DeviceError("%s p%s: speed %r is not one of %s" % (self.ip, ui_port, value, options))
            # To or from Auto takes effect only after a card reboot (catalog);
            # the caller warns -- the reboot itself is left to the user.
            self.set([{"id": key, "type": "json", "value": {"state": {"value": value}}}])
            return str(((self.get([(key, "json")]).get(key) or {}).get("state") or {}).get("value"))
        if value not in dict(self.EXE_SPEEDS):
            raise DeviceError("%s p%s: speed code %r is not one of %s" % (self.ip, ui_port, value, self.EXE_SPEEDS))
        key = "%s.%d" % (self.SPEED_VARID["exe"], i)
        self.set1(key, int(value), "integer")
        return str(self.get1(key, "integer"))

    # ---- discovery --------------------------------------------------------- #
    @staticmethod
    def _strip(cell):
        return re.sub("<[^>]+>", "", str(cell)).strip()

    def discovery(self, ui_port):
        """[{mcast, srcip, vlan, mapped}] for one ingress port."""
        raw = self.get1("%s.%d" % (self.v["discovery"], ui_port - 1), "json")
        if not isinstance(raw, dict):
            return []
        rows = []
        for row in raw.get("aaData", []):
            c = [self._strip(x) for x in row]
            if self.family == "g3":
                # Action | Mapping [Index] | MultiCast IP | Source IP | VLAN
                m = re.search(r"Present \[(\d+)\]", c[1])
                mapped = int(m.group(1)) if m and int(m.group(1)) > 0 else None
                rows.append(dict(mcast=c[2], srcip=c[3],
                                 vlan=int(c[4] or 0), mapped=mapped))
            else:
                # Index | Destination IP | Source IP | Vlan | Mapping Index | Operation
                try:
                    mi = int(c[4])
                except (ValueError, IndexError):
                    mi = -1
                rows.append(dict(mcast=c[1], srcip=c[2], vlan=int(c[3] or 0),
                                 mapped=mi if mi > 0 else None))
        return rows

    # ---- source mappings --------------------------------------------------- #
    def slot_table(self):
        """{displayed idx: multicast} for every slot; "" = free.

        There is no lookup by address on any family, so finding a mapping means
        reading every slot: 8 requests on g3 (2048), 32 on exe (8192).  Read once
        per Box and kept current by add_source / clear_source, so a group of N
        flows plus the free-slot search costs one read, not N + 1."""
        fut = self.__dict__.pop("_slots_fut", None)
        if fut is not None and self._slots is None:
            try:
                self._slots = fut.result()
            except Exception:
                pass                        # read it here instead; errors surface then
        if self._slots is None:
            self._slots = self._read_slots()
        return self._slots

    def _read_slots(self):
        v = self.v
        got = self.get([("%s.%d@s" % (v["mcast"], i), "string") for i in range(v["max_sources"])])
        return {i + 1: got.get("%s.%d@s" % (v["mcast"], i)) for i in range(v["max_sources"])}

    def prefetch_slots(self):
        """Start reading the slot table in the background; slot_table() waits for
        it instead of reading again.  For the later hops of a path: their tables
        (8 s on a g3, 5 s on an exe box) are read while earlier hops route.  Uses
        its own HTTP session, so it never shares one with the caller's thread."""
        if self._slots is not None or "_slots_fut" in self.__dict__:
            return
        clone = copy.copy(self)
        clone.__dict__.pop("_port_vlans", None)
        clone.s = requests.Session()
        clone.s.cookies.update(self.s.cookies)
        self._slots_fut = _PREFETCH.submit(clone._read_slots)

    def slot_mcasts(self, display_idxs):
        """{idx: multicast} for a few slots -- one batched read, or the cache."""
        if self._slots is not None:
            return {i: self._slots.get(i) for i in display_idxs}
        v = self.v
        got = self.get([("%s.%d@s" % (v["mcast"], i - 1), "string") for i in display_idxs])
        return {i: got.get("%s.%d@s" % (v["mcast"], i - 1)) for i in display_idxs}

    def find_sources(self, mcast):
        """Displayed indexes of EVERY mapping for this multicast.

        One address can legitimately be mapped more than once on a box -- a
        hairpin through the Packet Twister brings the same multicast back in on a
        second port, and a destination may already hold a copy arriving from
        elsewhere.  Taking the first hit routes whichever copy happens to sit at
        the lower index, which on a twister hairpin is the UNIMPAIRED original.
        """
        return sorted(i for i, m in self.slot_table().items() if m == mcast)

    def find_source(self, mcast, ingress=None):
        """Displayed index of the mapping for this multicast arriving on
        `ingress` (UI port), or None.  Without `ingress`, the first mapping."""
        for idx in self.find_sources(mcast):
            if ingress is None or self.source_info(idx)["ingress"] == ingress:
                return idx
        return None

    def port_vlans(self, ui_port):
        """Counter of the VLAN used by every existing mapping on one ingress port.

        The only evidence of which VLAN a port's traffic carries when a stream
        is missing from discovery. MEASURED 2026-10-01: VLAN 0 on 123.5 (1362 of
        1427 sources, and all 44 on port 1), 123.6 (425/472) and 192.179
        (1341/1350); a mapping written with VLAN 1 on 123.5 port 1 passed nothing."""
        cache = self.__dict__.setdefault("_port_vlans", {})
        if ui_port in cache:            # a group asks once per flow; scan once
            return cache[ui_port]
        # Only the slots in use, and the VLAN only of those on this port.  It used
        # to read address + port + VLAN of every slot: 24.6 s on 123.5 and 25.4 s
        # on 154.39 (2026-12-09).  The address column is usually cached already
        # (find_sources read it on this hop).
        v = self.v
        used = [i for i, m in self.slot_table().items() if m]
        ing = self._read_col(v["ingress"], used)
        here = [i for i in used if ing[i] == ui_port]
        vl = self._read_col(v["vlan"], here) if here else {}
        out = Counter(vl[i] for i in here)
        cache[ui_port] = out
        return out

    def lowest_free_index(self):
        """Displayed index of the lowest unpopulated source slot.

        The cached table can be minutes old and the box is shared, so the
        candidate is re-read live before it is offered."""
        slots = self.slot_table()
        for idx in sorted(i for i, m in slots.items() if m == ""):
            key = "%s.%d@s" % (self.v["mcast"], idx - 1)
            slots[idx] = self.get([(key, "string")]).get(key)
            if slots[idx] == "":
                return idx
        raise DeviceError("%s: no free source slot" % self.ip)

    def source_infos(self, display_idxs):
        """{idx: source_info(idx)} for several slots in one batched read."""
        idxs = list(dict.fromkeys(display_idxs))
        if not idxs:
            return {}
        r = self.get([k for d in idxs for k in self._info_ids(d - 1)])
        return {d: self._info(d, r) for d in idxs}

    def _info_ids(self, i):
        v = self.v
        ids = [("%s.%d@s" % (v["mcast"], i), "string"),
               ("%s.%d@s" % (v["srcip"], i), "string"),
               ("%s.%d@i" % (v["ingress"], i), "integer"),
               ("%s.%d@i" % (v["vlan"], i), "integer"),
               ("%s.%d@i" % (v["state"], i), "integer"),
               ("%s.%d@i" % (v["bw"], i), "integer")]
        if v["filtermode"]:
            ids.append(("%s.%d@i" % (v["filtermode"], i), "integer"))
        return ids

    def source_info(self, display_idx):
        return self._info(display_idx, self.get(self._info_ids(display_idx - 1)))

    def _info(self, display_idx, r):
        i, v = display_idx - 1, self.v
        return dict(idx=display_idx,
                    mcast=r.get("%s.%d@s" % (v["mcast"], i)),
                    srcip=r.get("%s.%d@s" % (v["srcip"], i)),
                    ingress=r.get("%s.%d@i" % (v["ingress"], i)),
                    vlan=r.get("%s.%d@i" % (v["vlan"], i)),
                    state=r.get("%s.%d@i" % (v["state"], i)),
                    bw_kbps=r.get("%s.%d@i" % (v["bw"], i)) or 0,
                    filter=r.get("%s.%d@i" % (v["filtermode"], i))
                    if v["filtermode"] else None)

    def add_source(self, mcast, srcip, ui_port, vlan=None, display_idx=None):
        """Create a source mapping; returns its displayed index.

        Used both for a discovered source and for one that never appeared in
        discovery.  Absence from discovery is common and is NOT evidence the
        traffic is missing, so this is the normal path, not a fallback.
        """
        v = self.v
        if display_idx is None:
            display_idx = self.lowest_free_index()
        i = display_idx - 1

        key = "%s.%d@s" % (v["mcast"], i)
        occupied = self.get([(key, "string")]).get(key)
        if occupied:
            raise DeviceError("%s: slot %d already holds %s"
                              % (self.ip, display_idx, occupied))

        # Writing the multicast address is what CREATES the entry, and creation is
        # not instant.  Batching the other fields alongside it races: they are
        # rejected with "IPC Set error" when they land before the entry exists.
        # So write the address, wait for it to read back, then fill in the rest.
        self.set([{"id": key, "type": "string",
                   "value": mcast, "value-length": len(mcast)}])
        for _ in range(10):
            if self.get([(key, "string")]).get(key) == mcast:
                break
            time.sleep(0.5)
        else:
            raise DeviceError("%s: slot %d did not accept %s"
                              % (self.ip, display_idx, mcast))
        if self._slots is not None:
            self._slots[display_idx] = mcast

        params = [{"id": "%s.%d@s" % (v["srcip"], i), "type": "string",
                   "value": srcip, "value-length": len(srcip)},
                  {"id": "%s.%d@i" % (v["ingress"], i), "type": "integer",
                   "value": ui_port}]
        if vlan is not None:
            params.append({"id": "%s.%d@i" % (v["vlan"], i), "type": "integer",
                           "value": vlan})
        if v["bwmon"]:
            # Without this, Bandwidth Detected reads 0 forever on a live stream.
            params.append({"id": "%s.%d@i" % (v["bwmon"], i),
                           "type": "integer", "value": 2})
        self.set(params)

        # IGMPv3 filter mode (g3 varid 53): "Off means IGMP is disabled".  A slot
        # created over the API defaults to Off (2), so the IPX never joins the
        # stream and an IGMP-snooping switch in front (ARISTA-1 on 123.5 port 1)
        # never forwards it -- 0 Kbps forever.  The web UI's manual Add sets
        # Include (0), and that entry passed 25.4 Mbps (2026-10-01).  Written on
        # its own so a model that rejects it cannot take srcip/port/vlan down too.
        self.filter_note = None
        if v["filtermode"]:
            try:
                self.set1("%s.%d" % (v["filtermode"], i), FILTER_INCLUDE, "integer")
            except DeviceError as exc:
                self.filter_note = "filter mode not set (%s)" % exc
        return display_idx

    # ---- reusing an idle slot when the IGMP table is full ------------------ #
    # MEASURED 2026-12-04, 123.5 (3080IPX-64-G6): exactly 1024 of its 2048 slots
    # have IGMP on (filter 0 Include / 1 Exclude) -- the box's limit.  A new slot
    # then cannot be switched on ("IPC Set error" on 53.<i>), stays Off, never
    # joins, and a switch-fed port passes 0 Kbps.  An existing slot that already
    # has IGMP on keeps it when its fields are overwritten, so the way in is to
    # take over an idle one.  Picking which is the user's call: it is someone
    # else's mapping (the old values are put back if the run rolls back).

    def _read_col(self, varid, idxs, typ="integer"):
        sfx = {"integer": "@i", "string": "@s"}[typ]
        r = self.get([("%s.%d%s" % (varid, i - 1, sfx), typ) for i in idxs])
        return {i: r.get("%s.%d%s" % (varid, i - 1, sfx)) for i in idxs}

    def routed_anywhere(self):
        """Displayed idxs routed out of any port (one crosspoint read covers the box)."""
        state = self.crosspoints(1).get("state", {})
        return {int(i) for xs in state.values() for i in xs}

    def reuse_candidates(self, limit=30):
        """Mappings that could be taken over: IGMP on, routed out of no port, and
        not carrying traffic as far as the box can tell.  Lowest index first.
        Bandwidth is only known where monitoring is on (bw_known); elsewhere it
        reads 0 whatever arrives -- 'routed nowhere' is the stronger sign."""
        v = self.v
        if not v["filtermode"]:
            raise DeviceError("%s (%s) has no IGMP filter setting -- reuse does not apply"
                              % (self.ip, self.model))
        self._slots = None                          # fresh: the box is shared
        used = sorted(i for i, m in self.slot_table().items() if m)
        fm = self._read_col(v["filtermode"], used)
        on = [i for i in used if fm[i] in (0, 1)]
        routed = self.routed_anywhere()
        out, idle = [], [i for i in on if i not in routed]
        # details in batches (one request per 40), not two requests per slot
        for start in range(0, len(idle), 40):
            if len(out) >= limit:
                break
            chunk = idle[start:start + 40]
            info = self.source_infos(chunk)
            mon = self._read_col(v["bwmon"], chunk) if v["bwmon"] else {}
            for i in chunk:
                s = info[i]
                if len(out) >= limit:
                    break
                if s["bw_kbps"] or s["filter"] not in (0, 1):
                    continue
                out.append(dict(s, bw_known=mon.get(i) == 2))
        return dict(candidates=out, igmp_on=len(on), slots_used=len(used),
                    routed_nowhere=len([i for i in on if i not in routed]))

    def replace_source(self, display_idx, mcast, srcip, ui_port, vlan, expect=None):
        """Take over an existing mapping that has IGMP on: overwrite address,
        source, port and vlan in place.  Refuses if it is routed anywhere, carries
        traffic, has IGMP off, or no longer holds `expect`.  Returns the old values
        for restore_source."""
        v, i = self.v, display_idx - 1
        old = self.source_info(display_idx)
        old["bwmon"] = self.get1("%s.%d" % (v["bwmon"], i)) if v["bwmon"] else None
        if not old["mcast"]:
            raise DeviceError("%s: idx %d is empty now -- pick again" % (self.ip, display_idx))
        if expect and old["mcast"] != expect:
            raise DeviceError("%s: idx %d now holds %s, not %s -- pick again"
                              % (self.ip, display_idx, old["mcast"], expect))
        if v["filtermode"] and old["filter"] not in (0, 1):
            raise DeviceError("%s: idx %d has IGMP off -- taking it over would not help"
                              % (self.ip, display_idx))
        if display_idx in self.routed_anywhere():
            raise DeviceError("%s: idx %d (%s) is routed out of a port now -- not idle"
                              % (self.ip, display_idx, old["mcast"]))
        if old["bw_kbps"]:
            raise DeviceError("%s: idx %d (%s) carries %s Kbps -- not idle"
                              % (self.ip, display_idx, old["mcast"], old["bw_kbps"]))
        self._write_mapping(display_idx, mcast, srcip, ui_port, vlan, 2)
        self.filter_note = None
        if v["filtermode"]:
            f = self.get1("%s.%d" % (v["filtermode"], i))
            if f not in (0, 1):
                try:
                    self.set1("%s.%d" % (v["filtermode"], i), FILTER_INCLUDE, "integer")
                except DeviceError as exc:
                    self.filter_note = "filter mode reset to %s and not set back (%s)" % (f, exc)
        return old

    def restore_source(self, display_idx, old):
        """Put back what replace_source overwrote (rollback)."""
        self._write_mapping(display_idx, old["mcast"], old["srcip"], old["ingress"],
                            old["vlan"], old["bwmon"])
        if self.v["filtermode"] and old.get("filter") is not None:
            cur = self.get1("%s.%d" % (self.v["filtermode"], display_idx - 1))
            if cur != old["filter"]:
                self.set1("%s.%d" % (self.v["filtermode"], display_idx - 1), old["filter"], "integer")

    def _write_mapping(self, display_idx, mcast, srcip, ui_port, vlan, bwmon):
        """Overwrite an EXISTING entry: address first (read back), then the rest."""
        v, i = self.v, display_idx - 1
        key = "%s.%d@s" % (v["mcast"], i)
        self.set([{"id": key, "type": "string", "value": mcast, "value-length": len(mcast)}])
        for _ in range(10):
            if self.get([(key, "string")]).get(key) == mcast:
                break
            time.sleep(0.5)
        else:
            raise DeviceError("%s: slot %d did not take %s" % (self.ip, display_idx, mcast))
        if self._slots is not None:
            self._slots[display_idx] = mcast
        params = [{"id": "%s.%d@s" % (v["srcip"], i), "type": "string",
                   "value": srcip or "", "value-length": len(srcip or "")},
                  {"id": "%s.%d@i" % (v["ingress"], i), "type": "integer", "value": ui_port}]
        if vlan is not None:
            params.append({"id": "%s.%d@i" % (v["vlan"], i), "type": "integer", "value": vlan})
        if v["bwmon"] and bwmon is not None:
            params.append({"id": "%s.%d@i" % (v["bwmon"], i), "type": "integer", "value": bwmon})
        self.set(params)

    def enable_bw_monitor(self, display_idx):
        if self.v["bwmon"]:
            self.set1("%s.%d" % (self.v["bwmon"], display_idx - 1), 2, "integer")

    def clear_source(self, display_idx):
        """Blanking the multicast address deletes the whole entry -- source IP,
        ingress port and vlan all go with it.  Writing any other field afterwards
        is rejected, because by then there is no entry to write to."""
        i, v = display_idx - 1, self.v
        key = "%s.%d@s" % (v["mcast"], i)
        if not self.get([(key, "string")]).get(key):
            return False                    # already empty; writing again errors
        self.set([{"id": key, "type": "string", "value": "", "value-length": 0}])
        if self._slots is not None:
            self._slots[display_idx] = ""
        return True

    def wait_for_bandwidth(self, display_idx, timeout=60, poll=5, progress=None):
        """Poll Bandwidth Detected until two consecutive NON-ZERO samples agree,
        or the timeout passes.  Returns 0 only after the whole timeout.

        Zero is not a verdict until the end.  This used to return 0 on the first
        two zero samples -- about 10 s in, despite timeout=35 -- and that is too
        early for a stream the IPX has only just started asking for: the switch
        in front (e.g. ARISTA-1 on 123.5 port 1) only forwards a multicast after
        the join, so a fresh map + route reads 0 for a while.  Rolling back at
        10 s withdrew the join, so the stream never got the chance to arrive
        (239.154.156.158, 2026-10-01).

        A freshly created source reports a garbage first value -- a slot that had
        just been written read 47,163 Kbps for a stream that was not arriving at
        all, and settled to 0 a minute later.  Accepting the first non-zero
        reading therefore certifies dead streams as healthy, which is the one
        failure this check exists to prevent.  So: throw the first sample away,
        and require two in a row within 25% of each other.

        Bandwidth only appears once a source is both mapped AND routed, on every
        family -- call this after routing, not before.

        Never use Monitor State instead: it reads 2 ("routed") for a source at
        zero traffic and 1 only when traffic is actually present, so it looks
        like a health flag while reporting something else entirely.
        """
        start = time.time()
        deadline = start + timeout
        prev = None
        first = True
        while time.time() < deadline:
            cur = self.source_info(display_idx)["bw_kbps"]
            if progress:
                progress(int(time.time() - start), timeout, cur)
            if first:                       # settling sample, always discarded
                first, prev = False, None
                time.sleep(poll)
                continue
            if prev and cur and abs(cur - prev) <= 0.25 * max(cur, prev):
                return (cur + prev) // 2
            prev = cur
            time.sleep(poll)
        return 0

    def wait_for_bandwidth_many(self, display_idxs, timeout=60, poll=5, progress=None):
        """wait_for_bandwidth for a group, in one polling loop: {idx: kbps}.

        Same rule per slot -- first sample discarded, two agreeing non-zero
        samples to pass, 0 only after the full timeout -- but every slot is read
        in a single request per poll and the wait ends as soon as all have
        passed, so a 2110 group costs one wait per hop instead of one per flow."""
        idxs = list(dict.fromkeys(display_idxs))
        start = time.time()
        deadline = start + timeout
        prev = {i: None for i in idxs}
        done = {}
        first = True
        while time.time() < deadline and len(done) < len(idxs):
            key = lambda i: "%s.%d@i" % (self.v["bw"], i - 1)
            got = self.get([(key(i), "integer") for i in idxs if i not in done])
            cur = {i: got.get(key(i)) or 0 for i in idxs if i not in done}
            if progress:
                progress(int(time.time() - start), timeout, {**cur, **done})
            if not first:
                for i, c in cur.items():
                    p = prev[i]
                    if p and c and abs(c - p) <= 0.25 * max(c, p):
                        done[i] = (c + p) // 2
            first = False
            prev.update(cur)
            if len(done) < len(idxs):
                time.sleep(poll)
        return {i: done.get(i, 0) for i in idxs}

    # ---- crosspoints ------------------------------------------------------- #
    def crosspoints(self, ui_port=1):
        # g3 wants an index; exe wants a bare 71 and 500s if given one.
        varid = ("%s.%d" % (self.v["xpoint"], ui_port - 1)) if self.family == "g3" \
            else self.v["xpoint"]
        obj = self.get1(varid, "json")
        if not isinstance(obj, dict):
            raise DeviceError("%s: crosspoint read failed" % self.ip)
        return obj

    def routed_inputs(self, ui_port):
        return list(self.crosspoints(ui_port).get("state", {}).get(str(ui_port), []))

    def output_label(self, ui_port):
        o = self.crosspoints(ui_port).get("outputs", {}).get(str(ui_port), {})
        return o.get("label", "") if isinstance(o, dict) else ""

    def input_label(self, display_idx):
        o = self.crosspoints(1).get("inputs", {}).get(str(display_idx), {})
        return o.get("label", "") if isinstance(o, dict) else ""

    def _xp_write(self, ui_port, route, unroute):
        port = str(ui_port)
        value = {"route": route, "un-route": unroute}
        if route:
            # state-type is mandatory on the exe family: omit it and the CGI
            # returns HTTP 500, which reads like a dead API rather than a bad
            # request.  Harmless on g3, so it is always sent.
            value["state-type"] = {port: ["%s-M" % i for i in route[port]]}
        if self.family == "g3":
            param = {"id": "%s.%d@j" % (self.v["xpoint"], ui_port - 1),
                     "type": "json", "value": value}
        else:
            param = {"id": "%s@s" % self.v["xpoint"], "type": "json",
                     "name": "Crosspoints", "value": value}
        # The value must stay a JSON object.  Sent as a string the device replies
        # "status": "success" and silently does nothing.
        self.set([param])

    def route(self, ui_port, display_idx, dry_run=True):
        """Route one input out one port.  Diffs the whole box and refuses to leave
        anything else changed -- these ports carry other people's traffic."""
        idx = str(display_idx)
        before = self.crosspoints(ui_port).get("state", {})
        if idx in before.get(str(ui_port), []):
            return "ALREADY", []
        if dry_run:
            return "WOULD ROUTE", []
        self._xp_write(ui_port, {str(ui_port): [idx]}, {})
        time.sleep(4)
        after = self.crosspoints(ui_port).get("state", {})
        return self._diff(before, after, ui_port, idx, True)

    def unroute(self, ui_port, display_idx):
        idx = str(display_idx)
        before = self.crosspoints(ui_port).get("state", {})
        self._xp_write(ui_port, {}, {str(ui_port): [idx]})
        time.sleep(4)
        after = self.crosspoints(ui_port).get("state", {})
        return self._diff(before, after, ui_port, idx, False)

    def route_many(self, ui_port, display_idxs, dry_run=True):
        """Route several inputs out one port: {idx: ALREADY|WOULD ROUTE|ROUTED}.

        One crosspoint write per input (the single-index payload is the only one
        verified on hardware), sent back to back, then ONE settle and ONE diff of
        the whole box: exactly these inputs added on this port, nothing else
        anywhere moved."""
        before = self.crosspoints(ui_port).get("state", {})
        have = set(before.get(str(ui_port), []))
        out = {i: "ALREADY" for i in display_idxs if str(i) in have}
        want = [str(i) for i in dict.fromkeys(display_idxs) if str(i) not in have]
        if not want:
            return out
        if dry_run:
            out.update({int(i): "WOULD ROUTE" for i in want})
            return out
        written = []
        try:
            for i in want:
                self._xp_write(ui_port, {str(ui_port): [i]}, {})
                written.append(int(i))
            time.sleep(4)
            after = self.crosspoints(ui_port).get("state", {})
            self._diff_set(before, after, ui_port, set(want), True)
        except DeviceError as exc:
            # The writes landed even though the check failed: the caller must
            # journal them or a rollback leaves them routed (2026-10-02).
            exc.written = written
            raise
        out.update({int(i): "ROUTED" for i in want})
        return out

    def unroute_many(self, ui_port, display_idxs):
        before = self.crosspoints(ui_port).get("state", {})
        have = set(before.get(str(ui_port), []))
        drop = [str(i) for i in dict.fromkeys(display_idxs) if str(i) in have]
        if not drop:
            return []
        for i in drop:
            self._xp_write(ui_port, {}, {str(ui_port): [i]})
        time.sleep(4)
        after = self.crosspoints(ui_port).get("state", {})
        self._diff_set(before, after, ui_port, set(drop), False)
        return [int(i) for i in drop]

    # Most foreign entries that may change on other ports during a settle before
    # it is treated as caused by us rather than as somebody else's churn.
    CHURN_MAX = 4

    def _check_others(self, before, after, ui_port, ours):
        """Changes on ports other than ui_port.

        MEASURED 2026-10-02: on 168.41, VMware ports 30 and 27 drop and re-add
        inputs 1505-1520 every 4-16 s by themselves.  The strict 'nothing else
        may move' rule failed two live runs in a row on that churn.  So a small
        change to foreign inputs on foreign ports is recorded in churn_note and
        ignored.  It still aborts if one of OUR inputs appears on another port,
        if a port is emptied, or if more than CHURN_MAX entries moved."""
        port, ours = str(ui_port), {str(i) for i in ours}
        coll = {}
        for p in set(before) | set(after):
            if p == port:
                continue
            b, a = set(before.get(p, [])), set(after.get(p, []))
            if a != b:
                coll[p] = (sorted(a - b, key=int), sorted(b - a, key=int), b and not a)
        self.churn_note = None
        if not coll:
            return
        moved = sum(len(ad) + len(rm) for ad, rm, _ in coll.values())
        text = ", ".join("port %s %s" % (p, " ".join(["+" + i for i in ad] + ["-" + i for i in rm]))
                         for p, (ad, rm, _) in sorted(coll.items(), key=lambda kv: int(kv[0])))
        mine = any(ours & set(ad + rm) for ad, rm, _ in coll.values())
        emptied = any(e for _, _, e in coll.values())
        if mine or emptied or moved > self.CHURN_MAX:
            raise DeviceError("%s port %s: write displaced other routes: %s%s"
                              % (self.ip, ui_port, text,
                                 " (our input moved)" if mine else
                                 " (a port was emptied)" if emptied else
                                 " (%d entries moved)" % moved))
        self.churn_note = "other ports changed meanwhile (not our inputs, ignored): " + text

    def _diff_set(self, before, after, ui_port, expected, adding):
        port = str(ui_port)
        self._check_others(before, after, ui_port, expected)
        b, a = set(before.get(port, [])), set(after.get(port, []))
        added, removed = a - b, b - a
        got, other = (added, removed) if adding else (removed, added)
        if got != expected or other:
            raise DeviceError("%s port %s: expected %s%s, got +%s -%s"
                              % (self.ip, ui_port, "+" if adding else "-",
                                 sorted(expected, key=int), sorted(added, key=int),
                                 sorted(removed, key=int)))

    def _diff(self, before, after, ui_port, idx, expect_added):
        port = str(ui_port)
        self._check_others(before, after, ui_port, {idx})
        b, a = set(before.get(port, [])), set(after.get(port, []))
        added, removed = sorted(a - b, key=int), sorted(b - a, key=int)
        if expect_added:
            if added != [idx] or removed:
                raise DeviceError("%s port %s: expected +%s, got +%s -%s"
                                  % (self.ip, ui_port, idx, added, removed))
            return "ROUTED", added
        if removed != [idx] or added:
            raise DeviceError("%s port %s: expected -%s, got +%s -%s"
                              % (self.ip, ui_port, idx, added, removed))
        return "UNROUTED", removed
