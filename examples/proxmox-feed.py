#!/usr/bin/env python3
"""Proxmox VE -> Homelab Topologie live feed.

Runs on any Proxmox node (it reads the whole cluster with `pvesh`, read-only) and every
INTERVAL seconds POSTs to /api/metrics:
  * every node and every VM/LXC: CPU, RAM, disk, a status colour and a short status line
  * traffic per guest (on the link <node>--<guest>) and per node (on the link <switch>--<node>)
Status colours:
  ok   = running              warn = RAM > 92 % (guest) / 90 % (node), or a storage > 85 % full
  bad  = node offline, or a guest that is stopped although it has "start at boot"
  off  = a guest that is stopped and is not meant to run (no "start at boot", or listed in IGNORE)

Optional (MOVE_FIX=1, needs the ADMIN_TOKEN): when a guest has migrated to another node, the
feed updates its "host" and its vm/ct link in the topology, so the map follows the migration.

Your topology must use these ids:
  node   -> the Proxmox node name           e.g. "pve1"
  guest  -> ID_FMT with the VMID filled in  default "pve-{vmid}", e.g. "pve-105"
  switch -> SWITCH                          default "switch"
Devices that are not in your topology are simply ignored by the map.

Settings (environment variables):
  TOPO_URL      http://topologie:8080             (required)
  TOPO_TOKEN    METRICS_TOKEN, or ADMIN_TOKEN when MOVE_FIX=1   (or TOPO_TOKEN_FILE=/path)
  INTERVAL      seconds between updates           (default 20)
  ID_FMT        device id for a guest             (default "pve-{vmid}")
  SWITCH        device id of the switch           (default "switch")
  IGNORE        VMIDs that may be stopped without turning red, e.g. "106,117"
  MOVE_FIX      1 = follow migrations (default 0)

Run:   TOPO_URL=http://topologie:8080 TOPO_TOKEN=... python3 proxmox-feed.py
As a service: see the systemd unit at the end of this file.
"""
import json
import os
import subprocess
import time
import urllib.request

URL = os.environ["TOPO_URL"].rstrip("/")
TOKEN = (open(os.environ["TOPO_TOKEN_FILE"]).read() if os.environ.get("TOPO_TOKEN_FILE")
         else os.environ["TOPO_TOKEN"]).strip()
INTERVAL = float(os.environ.get("INTERVAL", "20"))
ID_FMT = os.environ.get("ID_FMT", "pve-{vmid}")
SWITCH = os.environ.get("SWITCH", "switch")
IGNORE = {int(v) for v in os.environ.get("IGNORE", "").replace(" ", "").split(",") if v}
MOVE_FIX = os.environ.get("MOVE_FIX") == "1"


def api(path, data=None, method=None):
    req = urllib.request.Request(
        URL + path, method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def pvesh(path):
    out = subprocess.run(["pvesh", "get", path, "--output-format", "json"],
                         capture_output=True, text=True, timeout=30).stdout
    return json.loads(out or "[]")


_onboot = {}


def starts_at_boot(node, typ, vmid):
    """Cached: is the guest meant to run? (onboot=1). Unknown -> True, so problems still show."""
    key = (node, vmid)
    if key not in _onboot:
        try:
            _onboot[key] = pvesh(f"/nodes/{node}/{typ}/{vmid}/config").get("onboot", 0) == 1
        except Exception:
            _onboot[key] = True
    return _onboot[key]


def ratio(used, total):
    return used / total if total else 0


_prev = {}   # vmid -> (time, netin, netout) for the traffic rate


def tick():
    res = pvesh("/cluster/resources")
    now = time.time()
    devices, links, node_rate, guest_node = {}, {}, {}, {}

    for r in res:                                   # guests
        if r["type"] not in ("lxc", "qemu") or r.get("template"):
            continue
        vmid, node = r["vmid"], r["node"]
        did = ID_FMT.format(vmid=vmid)
        rx = tx = 0.0
        if vmid in _prev and r.get("netin") is not None:
            t0, in0, out0 = _prev[vmid]
            dt = max(1e-3, now - t0)
            rx, tx = max(0, (r["netin"] - in0) / dt), max(0, (r["netout"] - out0) / dt)
        _prev[vmid] = (now, r.get("netin", 0), r.get("netout", 0))

        if r["status"] == "running":
            mem = ratio(r.get("mem", 0), r.get("maxmem"))
            status = "warn" if mem > 0.92 else "ok"
            gb = r.get('maxmem', 0) / 2**30
            sub = f"running · {r.get('mem', 0) / 2**30:.1f}/{gb:.{0 if gb >= 10 else 1}f} GB"
        else:
            meant = starts_at_boot(node, r["type"], vmid) and vmid not in IGNORE
            mem, status = 0, ("bad" if meant else "off")
            sub = "STOPPED" if meant else "off"
        devices[did] = {"cpu": min(1, r.get("cpu", 0)), "mem": mem,
                        "disk": ratio(r.get("disk", 0), r.get("maxdisk")), "status": status, "sub": sub[:80]}
        guest_node[did] = node
        links[f"{node}--{did}"] = {"rx": rx, "tx": tx}
        acc = node_rate.setdefault(node, [0.0, 0.0])
        acc[0] += rx
        acc[1] += tx

    for r in res:                                   # nodes
        if r["type"] != "node":
            continue
        n = r["node"]
        if r.get("status") != "online":
            status, sub = "bad", "NOT ANSWERING"
        else:
            status = "warn" if ratio(r.get("mem", 0), r.get("maxmem")) > 0.9 else "ok"
            running = sum(1 for d, h in guest_node.items() if h == n and devices[d]["status"] in ("ok", "warn"))
            sub = f"{running} running · up {r.get('uptime', 0) // 86400} d"
        devices[n] = {"cpu": r.get("cpu", 0), "load": r.get("cpu", 0), "mem": ratio(r.get("mem", 0), r.get("maxmem")),
                      "disk": ratio(r.get("disk", 0), r.get("maxdisk")), "status": status, "sub": sub}
        rx, tx = node_rate.get(n, (0, 0))
        links[f"{SWITCH}--{n}"] = {"rx": tx, "tx": rx}     # seen from the switch side

    for s in res:                                   # a nearly full storage warns its node
        if (s["type"] == "storage" and s.get("maxdisk") and ratio(s["disk"], s["maxdisk"]) > 0.85
                and devices.get(s["node"], {}).get("status") == "ok"):
            devices[s["node"]].update(status="warn", sub=f"{s['storage']} {100 * ratio(s['disk'], s['maxdisk']):.0f}% full")

    if MOVE_FIX:                                    # follow migrations in the topology
        state = api("/api/state")
        topo = state.get("topology", state)
        changed = False
        for d in topo.get("devices", []):
            n = guest_node.get(d["id"])
            if n and d.get("host") and d["host"] != n:
                d["host"] = n
                changed = True
                for link in topo.get("links", []):
                    if link.get("to") == d["id"] and link.get("type") in ("ct", "vm"):
                        link["from"] = n
        if changed:
            api("/api/topology", {k: topo[k] for k in ("title", "devices", "links") if k in topo}, "PUT")

    api("/api/metrics", {"devices": devices, "links": links})


if __name__ == "__main__":
    while True:
        try:
            tick()
        except Exception as e:                      # keep running; the map just shows old values
            print("proxmox-feed:", e, flush=True)
        time.sleep(INTERVAL)

# systemd unit (/etc/systemd/system/topologie-feed.service), then: systemctl enable --now topologie-feed
#   [Unit]
#   Description=Proxmox -> Homelab Topologie live feed
#   After=network-online.target pve-cluster.service
#   [Service]
#   Environment=TOPO_URL=http://topologie:8080 TOPO_TOKEN_FILE=/root/.topologie-token IGNORE=
#   ExecStart=/usr/bin/python3 /opt/homelab-topologie/examples/proxmox-feed.py
#   Restart=always
#   RestartSec=30
#   [Install]
#   WantedBy=multi-user.target
