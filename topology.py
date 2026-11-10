"""
Topology: which port on which box faces which port on which neighbour.

This is the only thing the tool cannot discover for itself.  Speed, link state,
bandwidth and port labels are all read live, because a declared value goes stale
silently -- which is the worst failure mode, since it makes the headroom check
confidently wrong.
"""
import csv
import os
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))


def _rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(r for r in f if not r.lstrip().startswith("#")):
            if row and any((v or "").strip() for v in row.values()):
                yield {k: (v or "").strip() for k, v in row.items() if k}


class Topology:
    def __init__(self, boxes_csv=None, links_csv=None):
        boxes_csv = boxes_csv or os.path.join(HERE, "boxes.csv")
        links_csv = links_csv or os.path.join(HERE, "links.csv")

        self.boxes = {}
        for r in _rows(boxes_csv):
            ip = r.get("ip")
            if not ip:
                continue
            self.boxes[ip] = dict(
                ip=ip, kind=r.get("kind", ""), model=r.get("model", ""),
                ports=int(r["ports"]) if r.get("ports", "").isdigit() else None,
                scratch=int(r["scratch"]) if r.get("scratch", "").isdigit() else None,
            )

        # adjacency[a][b] = (port_on_a, port_on_b); links are bidirectional
        self.adj = {ip: {} for ip in self.boxes}
        self.links = []
        for r in _rows(links_csv):
            a, b = r.get("box_a"), r.get("box_b")
            if not a or not b:
                continue
            pa, pb = int(r["port_a"]), int(r["port_b"])
            self.links.append((a, pa, b, pb))
            self.adj.setdefault(a, {})[b] = (pa, pb)
            self.adj.setdefault(b, {})[a] = (pb, pa)

    def path(self, src_ip, dst_ip):
        """Fewest hops.  Returns [(box, in_port_or_None, out_port_or_None), ...].

        Fewest hops is simpler and usually right; capacity-aware path choice only
        matters on a congested fabric and can be added here without touching
        anything else.
        """
        if src_ip not in self.adj or dst_ip not in self.adj:
            raise KeyError("box not in topology: %s" %
                           (src_ip if src_ip not in self.adj else dst_ip))
        prev = {src_ip: None}
        q = deque([src_ip])
        while q:
            cur = q.popleft()
            if cur == dst_ip:
                break
            for nxt in self.adj.get(cur, {}):
                if nxt not in prev:
                    prev[nxt] = cur
                    q.append(nxt)
        if dst_ip not in prev:
            raise ValueError("no path from %s to %s in links.csv" % (src_ip, dst_ip))

        chain = []
        node = dst_ip
        while node is not None:
            chain.append(node)
            node = prev[node]
        chain.reverse()

        hops = []
        for n, box in enumerate(chain):
            in_port = out_port = None
            if n > 0:
                in_port = self.adj[box][chain[n - 1]][0]
            if n < len(chain) - 1:
                out_port = self.adj[box][chain[n + 1]][0]
            hops.append((box, in_port, out_port))
        return hops

    def scratch_port(self, ip):
        return self.boxes.get(ip, {}).get("scratch")
