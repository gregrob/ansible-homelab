#!/usr/bin/env python3
# =============================================================================
# technitium_export.py - human readable summary of all Technitium DNS zones
# Read-only against the API. Standard library only.
#
#   TECHNITIUM_TOKEN=xxxx ./technitium_export.py --url http://10.24.19.30:5380 --out ./dns-export
# =============================================================================
import argparse
import ipaddress
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime

SKIP_TYPES = {"SOA", "RRSIG", "DNSKEY", "NSEC", "NSEC3", "NSEC3PARAM"}
SUMMARY = "dns-summary.md"
STAMP = "Generated: "
CHANGE_STAMP = "Last DNS change: "


def call(base, token, path, params=None, raw=False, timeout=30):
    # Header auth is for v15+; the token form field covers older versions.
    # POST keeps the token out of URLs and logs.
    body = urllib.parse.urlencode({**(params or {}), "token": token}).encode()
    req = urllib.request.Request(base.rstrip("/") + path, data=body,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8")
    if raw and not text.lstrip().startswith('{"'):
        return text
    data = json.loads(text)
    if data.get("status") != "ok":
        raise RuntimeError(f"{path}: {data.get('status')} {data.get('errorMessage', '')}")
    return data["response"]


def norm(name):
    return (name or "").rstrip(".").lower()


def value_of(rec):
    t, d = rec["type"], rec.get("rData", {})
    if t in ("A", "AAAA"):
        return d.get("ipAddress", "")
    single = {"CNAME": "cname", "NS": "nameServer", "PTR": "ptrName",
              "ANAME": "aname", "DNAME": "dname", "TXT": "text"}
    if t in single:
        return str(d.get(single[t], ""))
    if t == "MX":
        return f"{d.get('preference')} {d.get('exchange')}"
    if t == "SRV":
        return f"{d.get('priority')} {d.get('weight')} {d.get('port')} {d.get('target')}"
    if t == "FWD":
        return f"{d.get('forwarder')} ({d.get('protocol')})"
    # Anything else: show every field except credentials
    return ", ".join(f"{k}={v}" for k, v in d.items() if "password" not in k.lower())


def cell(text):
    return str(text).replace("|", "\\|").replace("\r", "").replace("\n", " ")


def table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]
    return out + [""]


def name_key(name):
    # Sort by reversed labels so subdomains group under their parent
    return list(reversed(norm(name).split(".")))


def ip_key(ip):
    try:
        a = ipaddress.ip_address(ip)
        return (a.version, int(a))
    except ValueError:
        return (9, 0)


def resolve(name, index, seen=()):
    """Follow CNAME/ANAME using only local zone data. Returns [(chain, ip|None)]."""
    key = norm(name)
    if key in seen or len(seen) > 10:
        return [([key], None)]
    recs = index.get(key)
    if recs is None:
        # Closest wildcard, if any
        labels = key.split(".")
        for i in range(1, len(labels)):
            recs = index.get("*." + ".".join(labels[i:]))
            if recs is not None:
                break
    results = []
    for r in recs or []:
        if r["type"] in ("A", "AAAA"):
            results.append(([key], value_of(r)))
        elif r["type"] in ("CNAME", "ANAME"):
            for chain, ip in resolve(value_of(r), index, seen + (key,)):
                results.append(([key] + chain, ip))
    return results or [([key], None)]


def free_space(ips):
    """Unused host addresses in every private /24 that has at least one record."""
    nets = {}
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.version == 4 and a.is_private and not (a.is_loopback or a.is_unspecified):
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
            nets.setdefault(net, set()).add(int(a) - int(net.network_address))
    rows = []
    for net in sorted(nets):
        used = nets[net] - {0, 255}
        ranges, start = [], None
        for host in range(1, 256):
            if host < 255 and host not in used:
                start = host if start is None else start
            elif start is not None:
                end = host - 1
                ranges.append(f".{start}" if start == end else f".{start}-.{end}")
                start = None
        rows.append((net, len(used), 254 - len(used), ", ".join(ranges) or "none"))
    return rows


def build_summary(server, zones, records):
    index = {}
    for z in zones:
        if z.get("disabled"):
            continue
        for r in records[z["name"]]:
            if not r.get("disabled"):
                index.setdefault(norm(r["name"]), []).append(r)

    by_ip, aliases = {}, []
    for name, recs in index.items():
        kinds = {r["type"] for r in recs}
        if not kinds & {"A", "AAAA", "CNAME", "ANAME"}:
            continue
        is_alias = bool(kinds & {"CNAME", "ANAME"})
        for chain, ip in resolve(name, index):
            if ip:
                by_ip.setdefault(ip, {"direct": set(), "alias": set()})[
                    "alias" if is_alias else "direct"].add(name)
            if is_alias:
                aliases.append((name, " -> ".join(chain[1:]), ip or "not in local zones"))

    out = ["# DNS summary", "", STAMP + datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
           f"Source: {server}", "", "## Zones", ""]
    out += table(["Zone", "Type", "Status", "Records"],
                 [(z["name"] or ".", z["type"], "DISABLED" if z.get("disabled") else "enabled",
                   len(records[z["name"]])) for z in zones])

    out += ["## Where everything sits (by IP)", ""]
    out += table(["IP", "A / AAAA names", "Aliases landing here"],
                 [(ip, ", ".join(sorted(by_ip[ip]["direct"], key=name_key)),
                   ", ".join(sorted(by_ip[ip]["alias"], key=name_key)))
                  for ip in sorted(by_ip, key=ip_key)])

    # Disabled records and zones still count as used, so their addresses stay reserved
    all_ips = [value_of(r) for z in zones for r in records[z["name"]] if r["type"] == "A"]
    out += ["## Free address space (by /24)", "",
            "Free means no A record in the exported zones. Check DHCP ranges and "
            "static devices before using an address.", ""]
    out += table(["Subnet", "Used", "Free", "Free addresses"], free_space(all_ips))

    out += ["## Alias chains", ""]
    out += table(["Alias", "Points to", "Final IP"],
                 sorted(set(aliases), key=lambda a: name_key(a[0])))

    out += ["## Records by zone", ""]
    for z in zones:
        out += [f"### {z['name'] or '.'} ({z['type']}{', DISABLED' if z.get('disabled') else ''})", ""]
        rows = sorted(records[z["name"]],
                      key=lambda r: (name_key(r["name"]), r["type"], value_of(r)))
        out += table(["Name", "Type", "Value", "TTL", "Notes"],
                     [(r["name"] or ".", r["type"], value_of(r), r.get("ttl", ""),
                       " ".join(filter(None, ["DISABLED" if r.get("disabled") else "",
                                              r.get("comments", "")])))
                      for r in rows]) if rows else ["No records.", ""]
    return "\n".join(out)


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
    since = now if changed else stamp(old, CHANGE_STAMP) or stamp(old, STAMP) or now
    lines = text.split("\n")
    at = next(i for i, l in enumerate(lines) if l.startswith(STAMP))
    lines.insert(at + 1, CHANGE_STAMP + since)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.replace(path + ".tmp", path)
    return changed


def write_if_changed(path, text):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(path + ".tmp", path)
    return True


def main():
    p = argparse.ArgumentParser(description="Export a summary of all Technitium zones")
    p.add_argument("--url", required=True, help="e.g. http://10.24.19.30:5380 (use an IP)")
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument("--include-internal", action="store_true", help="include built-in zones")
    p.add_argument("--no-zone-files", action="store_true", help="skip raw zone file export")
    args = p.parse_args()

    token = os.environ.get("TECHNITIUM_TOKEN")
    if not token:
        sys.exit("TECHNITIUM_TOKEN environment variable is not set")

    # Fetch everything first: any failure leaves the previous export untouched
    zones = call(args.url, token, "/api/zones/list")["zones"]
    if not args.include_internal:
        zones = [z for z in zones if not z.get("internal")]
    if not zones:
        sys.exit("No zones visible - check the token user's permissions. Nothing written.")
    zones.sort(key=lambda z: name_key(z["name"]))

    records, files = {}, {}
    for z in zones:
        n = z["name"] or "."
        resp = call(args.url, token, "/api/zones/records/get",
                    {"domain": n, "zone": n, "listZone": "true"})
        records[z["name"]] = [r for r in resp["records"] if r["type"] not in SKIP_TYPES]
        if not args.no_zone_files:
            fname = re.sub(r"[^A-Za-z0-9._-]", "_", z["name"] or "root") + ".zone"
            files[fname] = call(args.url, token, "/api/zones/export", {"zone": n}, raw=True)

    os.makedirs(args.out, exist_ok=True)
    changed = write_summary(os.path.join(args.out, SUMMARY),
                            build_summary(args.url, zones, records))

    if not args.no_zone_files:
        zdir = os.path.join(args.out, "zones")
        os.makedirs(zdir, exist_ok=True)
        for fname, text in files.items():
            changed |= write_if_changed(os.path.join(zdir, fname), text)
        for old in os.listdir(zdir):          # drop files for deleted zones
            if old.endswith(".zone") and old not in files:
                os.remove(os.path.join(zdir, old))
                changed = True

    print(f"{'CHANGED' if changed else 'UNCHANGED'}: {len(zones)} zones, "
          f"{sum(map(len, records.values()))} records -> {args.out}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        sys.exit(f"Export failed: {e}")
