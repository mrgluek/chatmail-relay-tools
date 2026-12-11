#!/usr/bin/env python3
"""chatmail-relays-map: refresh the static relay map page (https://chatmail.uk/relays/).

The page holds one line `const RELAYS = [...];` and a footer sentence "both read on <date>".
Everything else (stats, map) is computed in the browser, so this script only rewrites those two.

Sources
  public list   relay links in the "How to select" list on https://chatmail.at/relays
                (the "is hosted in ..." text is the listed location)
  default list  DEFAULT_RELAY_CANDIDATES in chatmail/core src/autorelay.rs
  cat           public, default, or both

State is the existing page. A host whose A record is unchanged keeps its ip/country/isp/sites/note
(no geolocation flapping, manual fixes survive). A new host or changed IP is resolved, geolocated
with the ip-api.com batch endpoint and cross-checked with ipinfo.io. Hosts with several sites
(anycast, e.g. chat.sus.fr) are never re-geolocated.

Usage
  chatmail-relays-map.py --from-ssh uk3                 # dry run: report + ./relays-index.new.html
  chatmail-relays-map.py --page index.html --out new.html
  chatmail-relays-map.py --from-ssh uk3 --ping uk3,de2  # + average RTT to new/changed IPs
  chatmail-relays-map.py --from-ssh uk3 --deploy uk3    # print report, back up, upload, install

Dry run touches nothing remote. Python 3 stdlib only.
"""
import argparse
import datetime
import html
import json
import re
import socket
import subprocess
import sys
import urllib.request

AT_URL = "https://chatmail.at/relays"
RS_URL = "https://raw.githubusercontent.com/chatmail/core/main/src/autorelay.rs"
IPAPI_URL = "http://ip-api.com/batch?fields=status,message,country,countryCode,city,lat,lon,isp,query"
IPINFO_URL = "https://ipinfo.io/%s/json"
REMOTE_PATH = "/var/www/html/relays/index.html"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MIN_PER_LIST = 10  # a parse that finds fewer hosts than this is treated as a broken source

RELAYS_RE = re.compile(r"^const RELAYS = (\[.*\]);$", re.M)
FOOTER_RE = re.compile(r"(both read on )\d{1,2} [A-Z][a-z]{2} \d{4}")
COUNTRY_ALIASES = {"us": "united states", "usa": "united states", "uk": "united kingdom",
                   "czech republic": "czechia", "russian federation": "russia"}


class Error(Exception):
    pass


# ---------------------------------------------------------------- network (injectable)

def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "chatmail-relays-map"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def http_post_json(url, payload, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"User-Agent": "chatmail-relays-map",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def resolve_a(host):
    """All IPv4 addresses of host, [] when it does not resolve."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return []
    return sorted({i[4][0] for i in infos})


def run(cmd, timeout=30, input_bytes=None):
    """Run a command, return (returncode, stdout). Timeouts count as failure (255)."""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, input=input_bytes)
    except subprocess.TimeoutExpired:
        return 255, b""
    return p.returncode, p.stdout


class Net:
    """Everything that touches the outside world; tests substitute a fake."""
    get = staticmethod(http_get)
    post_json = staticmethod(http_post_json)
    resolve = staticmethod(resolve_a)
    run = staticmethod(run)


# ---------------------------------------------------------------- sources

def parse_public(page):
    """[(host, listed_location_or_None)] from the chatmail.at relays page, in page order."""
    out = []
    for li in re.findall(r"<li>(.*?)</li>", page, re.S):
        hosts = []
        for m in re.finditer(r'<a\s[^>]*href="([^"]+)"[^>]*class="hilite"|<a\s[^>]*class="hilite"[^>]*href="([^"]+)"', li):
            url = m.group(1) or m.group(2)
            host = re.sub(r"^[a-z]+://", "", url).split("/")[0].split(":")[0].lower()
            if host and host not in hosts:
                hosts.append(host)
        if not hosts:
            continue
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", li)).split())
        loc = None
        m = re.search(r"\b(?:is|are) hosted in (.+)$", text)
        if m:
            loc = re.split(r"\s+and (?:is|are)\b", m.group(1))[0].strip().rstrip(".").strip()
            loc = re.sub(r"(?<=[a-z]) US$", ", US", loc)  # "Santa Clara, California US"
            loc = loc.replace(", and ", " and ")
        for h in hosts:
            out.append((h, loc if len(hosts) == 1 else None))
    return out


def parse_defaults(src):
    m = re.search(r"DEFAULT_RELAY_CANDIDATES[^=]*=\s*&\[(.*?)\];", src, re.S)
    if not m:
        raise Error("DEFAULT_RELAY_CANDIDATES not found in autorelay.rs")
    body = re.sub(r"//[^\n]*", "", m.group(1))
    return [h.lower() for h in re.findall(r'"([^"]+)"', body)]


def build_wanted(public, defaults):
    """Ordered {host: {"cat", "listed"}}: public list order first, then default-only hosts."""
    wanted = {}
    for host, loc in public:
        wanted.setdefault(host, {"cat": "public", "listed": loc})
    for host in defaults:
        if host in wanted:
            wanted[host]["cat"] = "both"
        else:
            wanted[host] = {"cat": "default", "listed": None}
    return wanted


# ---------------------------------------------------------------- page

def read_relays(page):
    m = RELAYS_RE.search(page)
    if not m:
        raise Error("no `const RELAYS = [...];` line in the page")
    return json.loads(m.group(1))


def render_page(page, relays, today):
    line = "const RELAYS = " + json.dumps(relays, separators=(",", ":"), ensure_ascii=False) + ";"
    new, n = RELAYS_RE.subn(lambda m: line, page, count=1)
    if not n:
        raise Error("no `const RELAYS = [...];` line in the page")
    date = "%d %s %d" % (today.day, MONTHS[today.month - 1], today.year)
    new, n = FOOTER_RE.subn(lambda m: m.group(1) + date, new, count=1)
    if not n:
        raise Error('footer text "both read on <date>" not found')
    return new


# ---------------------------------------------------------------- geolocation

def norm_country(name):
    n = (name or "").strip().lower()
    n = re.sub(r"^the ", "", n)
    return COUNTRY_ALIASES.get(n, n)


def listed_country(listed):
    return listed.split(",")[-1].strip() if listed else None


def country_mismatch(listed, measured):
    lc = listed_country(listed)
    return bool(lc) and norm_country(lc) != norm_country(measured)


def geolocate(net, ips):
    """{ip: ip-api record} for ips that located successfully (batches of 100)."""
    res = {}
    for i in range(0, len(ips), 100):
        for rec in net.post_json(IPAPI_URL, ips[i:i + 100]):
            if rec.get("status") == "success":
                res[rec.get("query")] = rec
    return res


def ipinfo_country(net, ip):
    try:
        data = json.loads(net.get(IPINFO_URL % ip))
    except (OSError, ValueError):
        return None
    return data.get("country")


def new_entry(host, cat, ip, rec, listed, previous_note=""):
    note = previous_note or (("Listed as " + listed) if listed else "")
    return {"host": host, "cat": cat, "ip": ip, "country": rec["country"], "isp": rec.get("isp", ""),
            "note": note,
            "sites": [{"city": rec.get("city", ""), "cc": rec.get("countryCode", ""),
                       "lat": rec.get("lat"), "lon": rec.get("lon")}]}


def sync(current, wanted, net):
    """Return (new relay list, report dict). Pure apart from `net` calls."""
    by_host = {e["host"]: e for e in current}
    rep = {"added": [], "removed": [], "recat": [], "ip_changed": [], "ip_differs": [], "location_changed": [],
           "mismatch": [], "ipinfo_disagree": [], "unresolved": [], "geo_failed": [], "ping_ips": {}}
    work = []  # (host, existing entry or None, ip)
    for host, info in wanted.items():
        old = by_host.get(host)
        ips = net.resolve(host)
        if not ips:
            rep["unresolved"].append(host)
            work.append((host, old, None))
        elif old and old["ip"] in ips:
            work.append((host, old, old["ip"]))
        else:
            work.append((host, old, ips[0]))

    need = sorted({ip for host, old, ip in work
                   if ip and not (old and (old["ip"] == ip or len(old["sites"]) > 1))})
    located = geolocate(net, need) if need else {}

    out = []
    for host, old, ip in work:
        info = wanted[host]
        if old is not None and ip in (None, old["ip"]):
            e = dict(old)
            e["cat"] = info["cat"]
            if old["cat"] != info["cat"]:
                rep["recat"].append((host, old["cat"], info["cat"]))
        elif old is not None and len(old["sites"]) > 1:
            e = dict(old)  # anycast / manual sites: left alone, a moved address is only reported
            e["cat"] = info["cat"]
            rep["ip_differs"].append((host, old["ip"], ip))
            if old["cat"] != info["cat"]:
                rep["recat"].append((host, old["cat"], info["cat"]))
        elif ip is None:
            continue  # new host that does not resolve: reported, not added
        else:
            rec = located.get(ip)
            if rec is None:
                rep["geo_failed"].append(host)
                if old is not None:
                    e = dict(old)
                    e["cat"] = info["cat"]
                    out.append(e)
                continue
            e = new_entry(host, info["cat"], ip, rec, info["listed"], old["note"] if old else "")
            rep["ping_ips"][ip] = host
            other = ipinfo_country(net, ip)
            if other and rec.get("countryCode") and other.upper() != rec["countryCode"].upper():
                rep["ipinfo_disagree"].append((host, ip, rec["country"], rec["countryCode"], other))
            if old is None:
                rep["added"].append((host, info["cat"], ip, rec["country"], e["sites"][0]["city"]))
            else:
                rep["ip_changed"].append((host, old["ip"], ip))
                s_old, s_new = old["sites"][0], e["sites"][0]
                if (old["country"], s_old["city"]) != (e["country"], s_new["city"]):
                    rep["location_changed"].append((host, "%s, %s" % (s_old["city"], old["country"]),
                                                    "%s, %s" % (s_new["city"], e["country"])))
        out.append(e)
        if len(e["sites"]) == 1 and country_mismatch(info["listed"], e["country"]):
            rep["mismatch"].append((host, info["listed"], e["country"]))
    for host in by_host:
        if host not in wanted:
            rep["removed"].append(host)
    order = {e["host"]: i for i, e in enumerate(current)}
    out.sort(key=lambda e: order.get(e["host"], len(order)))  # stable: page order, new hosts last
    return out, rep


# ---------------------------------------------------------------- ping

def ping_avg(net, via, ip):
    """Average RTT in ms of 3 pings from ssh host `via` to ip, None when no reply."""
    rc, out = net.run(["ssh"] + SSH_OPTS + [via, "ping", "-c", "3", "-W", "2", ip], timeout=30)
    m = re.search(rb"= [\d.]+/([\d.]+)/[\d.]+", out)
    return float(m.group(1)) if m else None


def do_pings(net, vantage, ips):
    return {ip: {via: ping_avg(net, via, ip) for via in vantage} for ip in ips}


# ---------------------------------------------------------------- report

def format_report(rep, pings=None, today=None):
    L = ["chatmail-relays-map report" + (" (%s)" % today.isoformat() if today else "")]

    def section(title, rows):
        L.append("")
        L.append("%s: %s" % (title, len(rows) or "none"))
        L.extend("  " + r for r in rows)

    section("Added", ["%s  [%s]  %s  %s, %s" % r for r in rep["added"]])
    section("Removed (in neither list any more)", rep["removed"])
    section("Category changed", ["%s: %s -> %s" % r for r in rep["recat"]])
    section("IP changed", ["%s: %s -> %s" % r for r in rep["ip_changed"]])
    section("Location changed", ["%s: %s -> %s" % r for r in rep["location_changed"]])
    if rep["ip_differs"]:
        section("A record differs for multi-site host (kept as is, check by hand)",
                ["%s: page %s, DNS %s" % r for r in rep["ip_differs"]])
    section("Listed vs measured country mismatch (informational)",
            ['%s: listed "%s", measured %s' % r for r in rep["mismatch"]])
    section("ip-api.com vs ipinfo.io disagree on country (check by hand)",
            ["%s %s: ip-api %s (%s), ipinfo %s" % r for r in rep["ipinfo_disagree"]])
    if rep["unresolved"]:
        section("No A record (kept as is / not added)", rep["unresolved"])
    if rep["geo_failed"]:
        section("Geolocation failed (kept as is / not added)", rep["geo_failed"])
    if pings is not None:
        L.append("")
        L.append("Ping, average RTT (informational; ICMP may be blocked, 'no reply' proves nothing)")
        if not pings:
            L.append("  no new or changed IPs")
        for ip, per in pings.items():
            host = rep["ping_ips"].get(ip, "")
            cells = ", ".join("%s %s" % (v, ("%.1f ms" % r) if r is not None else "no reply")
                              for v, r in per.items())
            L.append("  %s (%s): %s" % (ip, host, cells))
    changed = any(rep[k] for k in ("added", "removed", "recat", "ip_changed", "location_changed"))
    L.append("")
    L.append("Relay changes: " + ("yes" if changed else "none (only the footer date is refreshed)"))
    return "\n".join(L)


# ---------------------------------------------------------------- ssh in/out

def read_from_ssh(net, host):
    rc, out = net.run(["ssh"] + SSH_OPTS + [host, "cat", REMOTE_PATH], timeout=30)
    if rc != 0 or not out:
        raise Error("could not read %s:%s over ssh" % (host, REMOTE_PATH))
    return out.decode("utf-8")


def deploy(net, host, path, now):
    stamp = now.strftime("%Y-%m-%d-%H%M")
    backup = "/root/relays-index.html.bak-" + stamp
    tmp = "/tmp/relays-index.%s.new" % stamp
    steps = [
        ("backup", ["ssh"] + SSH_OPTS + [host, "cp", "-p", REMOTE_PATH, backup]),
        ("upload", ["scp"] + SSH_OPTS + [path, "%s:%s" % (host, tmp)]),
        ("install", ["ssh"] + SSH_OPTS + [host, "install", "-o", "www-data", "-g", "root", "-m", "644",
                                           tmp, REMOTE_PATH]),
        ("cleanup", ["ssh"] + SSH_OPTS + [host, "rm", "-f", tmp]),
    ]
    for name, cmd in steps:
        rc, _ = net.run(cmd, timeout=60)
        if rc != 0 and name != "cleanup":
            raise Error("deploy step '%s' failed (rc %s); live page left as it was or restore from %s"
                        % (name, rc, backup))
    return backup


# ---------------------------------------------------------------- main

def main(argv=None, net=Net, now=None):
    ap = argparse.ArgumentParser(description="Refresh the chatmail relays map page (dry run by default).")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--page", metavar="PATH", help="current page from a local file")
    src.add_argument("--from-ssh", metavar="HOST", help="current page read from HOST over ssh")
    ap.add_argument("--out", default="./relays-index.new.html", help="where to write the new page")
    ap.add_argument("--ping", metavar="HOSTS", help="comma-separated ssh hosts to ping new/changed IPs from")
    ap.add_argument("--deploy", metavar="HOST", help="after the report, install the new page on HOST")
    args = ap.parse_args(argv)
    now = now or datetime.datetime.now()

    try:
        if args.page:
            with open(args.page, encoding="utf-8") as f:
                page = f.read()
        else:
            page = read_from_ssh(net, args.from_ssh)
        current = read_relays(page)
        public = parse_public(net.get(AT_URL))
        defaults = parse_defaults(net.get(RS_URL))
        if len(public) < MIN_PER_LIST or len(defaults) < MIN_PER_LIST:
            raise Error("sources look broken: %d public, %d default hosts" % (len(public), len(defaults)))
        relays, rep = sync(current, build_wanted(public, defaults), net)
        pings = None
        if args.ping:
            vantage = [h.strip() for h in args.ping.split(",") if h.strip()]
            pings = do_pings(net, vantage, sorted(rep["ping_ips"]))
        new_page = render_page(page, relays, now.date())
        print(format_report(rep, pings, now.date()))
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(new_page)
        print("\nNew page written to %s" % args.out)
        if args.deploy:
            backup = deploy(net, args.deploy, args.out, now)
            print("Deployed to %s:%s (backup %s:%s)" % (args.deploy, REMOTE_PATH, args.deploy, backup))
        else:
            print("Dry run: nothing remote was touched.")
    except (Error, OSError, ValueError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
