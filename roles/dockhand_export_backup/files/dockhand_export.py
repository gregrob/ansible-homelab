#!/usr/bin/env python3
# =============================================================================
# dockhand_export.py - summary of hosts, running containers and exposed ports
# Read-only against the Dockhand API. Standard library only.
#
#   DOCKHAND_TOKEN=dh_xxx ./dockhand_export.py --url http://10.24.2.61:3000 --out ./dockhand-export
# =============================================================================
import argparse
import ipaddress
import json
import os
import re
import socket
import sys
import urllib.request
from datetime import datetime
from urllib.parse import urlsplit

SUMMARY = "dockhand-summary.md"
STATE = "last-known.json"          # latest good data per host, not a history
STAMP = "Generated: "
CHANGE_STAMP = "Last container change: "
HTTPS_PORTS = {443, 8443, 9443}
NOT_WEB = {21, 22, 25, 53, 123, 1883, 3306, 3478, 5432, 6379, 8883, 27017}
HEADERS = ["Container", "Image", "Exposed port", "Link", "Notes"]


def call(base, token, path, timeout=30):
    req = urllib.request.Request(base.rstrip("/") + path,
                                 headers={"Authorization": "Bearer " + token,
                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def host_address(env):
    """Same priority as the Dockhand UI: Public IP, then the connection host.
    Returns (ip_or_name, original_name_if_it_was_resolved)."""
    raw = env.get("publicIp")
    if not raw and env.get("connectionType") in ("direct", "hawser-standard"):
        raw = env.get("host")
    if not raw:
        return None, None
    raw = raw.strip()
    try:
        return str(ipaddress.ip_address(raw.strip("[]"))), None
    except ValueError:
        pass
    name = urlsplit(raw if "//" in raw else "//" + raw).hostname
    try:
        ip = str(ipaddress.ip_address(name))
        return ip, None
    except ValueError:
        pass
    try:                      # store the IP so links still work with DNS down
        return socket.getaddrinfo(name, None, socket.AF_INET)[0][4][0], name
    except OSError:
        return name, None


def link(address, port, private, proto):
    if not address:
        return "no host address (set Public IP in Dockhand)"
    host = f"[{address}]" if ":" in address else address
    if proto != "tcp" or private in NOT_WEB:
        return f"{host}:{port} ({'not a web port' if proto == 'tcp' else proto})"
    return f"{'https' if private in HTTPS_PORTS else 'http'}://{host}:{port}"


def published_rows(c, address):
    labels = c.get("labels") or {}
    seen, rows = set(), []
    for p in sorted(c.get("ports") or [], key=lambda p: (p.get("PublicPort") or 0, p.get("Type", ""))):
        public, private, proto = p.get("PublicPort"), p.get("PrivatePort"), p.get("Type", "tcp")
        if not public:
            continue                      # internal only
        bind = p.get("IP", "")
        if bind.startswith("127.") or bind == "::1":
            continue                      # loopback only, not reachable remotely
        specific = bind not in ("", "0.0.0.0", "::")
        key = (public, private, proto, bind if specific else "")
        if key in seen:
            continue                      # IPv4 + IPv6 duplicates
        seen.add(key)
        url = link(bind if specific else address, public, private, proto)
        custom = labels.get(f"dockhand.port.{public}.url")
        rows.append([f"{public} -> {private}/{proto}", custom or url, ""])
    return rows


def unpublished_rows(base, token, env_id, c, drivers, names, address):
    """Containers with nothing published may still be reachable: host network,
    own LAN IP (macvlan/ipvlan), or sharing another container's network."""
    try:
        info = call(base, token, f"/api/containers/{c['id']}?env={env_id}")
    except Exception:
        return [["unknown", "", "could not inspect"]]
    mode = (info.get("HostConfig") or {}).get("NetworkMode", "")
    exposed = []
    for spec in ((info.get("Config") or {}).get("ExposedPorts") or {}):
        num, _, proto = spec.partition("/")
        if num.isdigit():
            exposed.append((int(num), proto or "tcp"))
    exposed.sort()

    if mode.startswith("container:"):
        other = mode.split(":", 1)[1]
        owner = next((n for i, n in names.items() if i.startswith(other) or n == other), other[:12])
        return [["-", "", f"shares network of {owner}: see its ports"]]
    if mode == "host":
        targets, note = [address], "host network, port declared by image"
    else:
        targets = [n["ipAddress"] for net, n in (c.get("networks") or {}).items()
                   if drivers.get(net) in ("macvlan", "ipvlan") and n.get("ipAddress")]
        note = "own LAN IP, port declared by image"
    if not targets:
        return [["none", "", "internal only"]]
    rows = []
    for t in targets:
        for num, proto in exposed:
            rows.append([f"{num}/{proto}", link(t, num, num, proto), note])
        if not exposed:
            where = t or "no host address (set Public IP in Dockhand)"
            rows.append(["unknown", where, note.split(",")[0] + ", no ports declared"])
    return rows


def collect(base, token, env):
    eid = env["id"]
    # The container list returns [] for an unreachable host; the network list
    # returns an error, so it is called first as the reachability check.
    networks = call(base, token, f"/api/networks?env={eid}")
    drivers = {n.get("name") or n.get("Name"): n.get("driver") or n.get("Driver") for n in networks}
    containers = call(base, token, f"/api/containers?env={eid}&all=false")
    names = {c["id"]: c["name"] for c in containers}
    address, name = host_address(env)
    rows, published = [], 0
    for c in sorted(containers, key=lambda c: c["name"].lower()):
        found = published_rows(c, address)
        published += len(found)
        if not found:
            found = unpublished_rows(base, token, eid, c, drivers, names, address)
        custom = (c.get("labels") or {}).get("dockhand.url")
        if custom:
            found.append(["custom", custom, "dockhand.url label"])
        rows += [[c["name"], c.get("image", "")] + r for r in found]
    return {"address": address, "name": name, "running": len(containers),
            "published": published, "rows": rows}


def cell(text):
    return str(text).replace("|", "\\|").replace("\r", "").replace("\n", " ")


def table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]
    return out + [""]


def build_summary(server, results, now):
    out = ["# Docker summary", "", STAMP + now, f"Source: {server}", "", "## Hosts", ""]
    overview = []
    for name, r in results:
        d = r["data"]
        where = "-" if not d else (d["address"] or "-") + (f" ({d['name']})" if d["name"] else "")
        status = "OK" if r["ok"] else ("UNREACHABLE, showing last known" if d else "UNREACHABLE, no data")
        overview.append([name, where, status, d["running"] if d else "-", d["published"] if d else "-"])
    out += table(["Host", "Address", "Status", "Running", "Published ports"], overview)
    for name, r in results:
        d = r["data"]
        out += [f"## {name}" + (f" - {d['address']}" if d and d["address"] else ""), ""]
        if not r["ok"]:
            out += [f"**Unreachable at export time.** " +
                    (f"Data below was collected {d['collected']}." if d else "No earlier data."), ""]
        if d:
            out += table(HEADERS, d["rows"]) if d["rows"] else ["No running containers.", ""]
    return "\n".join(out)


def write_file(path, text):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def write_summary(path, text):
    """Always rewrite so 'Generated' is current; report changed only if the data moved."""
    def data(s):
        return [l for l in s.splitlines() if not l.startswith((STAMP, CHANGE_STAMP))]

    def stamp(s, prefix):
        return next((l[len(prefix):] for l in s.splitlines() if l.startswith(prefix)), None)

    now = stamp(text, STAMP)
    old = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = f.read()
    changed = old is None or data(old) != data(text)
    since = now if changed else stamp(old, CHANGE_STAMP) or now
    lines = text.split("\n")
    at = next(i for i, l in enumerate(lines) if l.startswith(STAMP))
    lines.insert(at + 1, CHANGE_STAMP + since)
    write_file(path, "\n".join(lines))
    return changed


def main():
    p = argparse.ArgumentParser(description="Summarise containers and ports from Dockhand")
    p.add_argument("--url", required=True, help="e.g. http://10.24.2.61:3000 (use an IP)")
    p.add_argument("--out", required=True, help="output directory")
    args = p.parse_args()
    token = os.environ.get("DOCKHAND_TOKEN")
    if not token:
        sys.exit("DOCKHAND_TOKEN environment variable is not set")

    envs = call(args.url, token, "/api/environments")
    if not envs:
        sys.exit("No environments visible - check the token. Nothing written.")

    state_path = os.path.join(args.out, STATE)
    try:
        with open(state_path, encoding="utf-8") as f:
            previous = json.load(f)
    except (OSError, ValueError):
        previous = {}

    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    results, state, failed = [], {}, []
    for env in sorted(envs, key=lambda e: e["name"].lower()):
        key = str(env["id"])
        try:
            data = collect(args.url, token, env)
            data["collected"] = now
            ok = True
        except Exception as e:
            print(f"WARNING: {env['name']}: {e}", file=sys.stderr)
            data, ok = previous.get(key), False
            failed.append(env["name"])
        if data:
            state[key] = data
        results.append((env["name"], {"ok": ok, "data": data}))

    if len(failed) == len(envs):
        sys.exit("No environment could be read. Nothing written.")

    os.makedirs(args.out, exist_ok=True)
    changed = write_summary(os.path.join(args.out, SUMMARY), build_summary(args.url, results, now))
    write_file(state_path, json.dumps(state))
    running = sum(r["data"]["running"] for _, r in results if r["ok"])
    print(f"{'CHANGED' if changed else 'UNCHANGED'}: {len(envs)} hosts, {running} running containers -> {args.out}")
    if failed:
        print("UNREACHABLE: " + ", ".join(failed))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        sys.exit(f"Export failed: {e}")
