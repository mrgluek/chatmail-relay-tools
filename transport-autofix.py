#!/usr/bin/env python3
"""transport-autofix: send mail for destinations that filtermail cannot deliver to
through plain postfix smtp for a while.

Why: on chatmail relays filtermail delivers outgoing mail (default_transport =
lmtp-filtermail). It runs one worker per destination domain and postfix hands it a
whole message in one LMTP transaction. One bad destination (invalid TLS certificate,
a permanent rejection, a hanging server) then stalls every group message that has a
recipient there: "421 Transport busy", "timed out while sending end of data" after
600 s, deferred recipients on healthy relays, duplicates. A "<domain> smtp:" line in
a transport map isolates that domain: postfix smtp bounces 5xx at once and defers
only that recipient on TLS errors, the rest of the message goes on through filtermail.

How: every run reads the new postfix/lmtp-filtermail/lmtp journal lines (cursor kept
in the state file), keeps per-domain delivery results for WINDOW_MIN minutes and
routes a domain when it has at least MIN_FAILURES failed deliveries and a success
rate of at most MAX_SUCCESS_RATE. A "timed out" group message also counts against
healthy domains, but those have successful deliveries in other messages and stay
above the rate. Routes expire after ROUTE_HOURS; if the domain is still broken it is
detected and routed again. Domains with a manual entry in /etc/postfix/transport or
the discard list, and the relay's own domain, are never touched.

Postfix: add the map last, so manual routes win:
  transport_maps = hash:/etc/postfix/transport, ..., hash:/etc/postfix/transport_auto

Config: /etc/transport-autofix.env (KEY=VALUE, all optional)
  MODE=dry-run            dry-run (default): only notify what would be done; apply: change postfix
  WINDOW_MIN=30  MIN_FAILURES=20  MAX_SUCCESS_RATE=0.1  ROUTE_HOURS=24  MAX_ROUTES=20
  EXCLUDE=example.org,example.net
  NTFY_TOPIC=https://ntfy.example.org/chatmail-status   NTFY_TOKEN=tk_...   NTFY_TITLE=my.relay

Usage: transport-autofix [--dry-run] [--status] [--remove DOMAIN]
Run by transport-autofix.timer every 2 minutes (the chatmail journal is kept in RAM
and may hold only a few minutes, so do not run it less often than every ~4 minutes).
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

ENV_FILE = os.environ.get("TRANSPORT_AUTOFIX_ENV", "/etc/transport-autofix.env")
STATE_FILE = "/var/lib/transport-autofix/state.json"
MAP_FILE = "/etc/postfix/transport_auto"
MANUAL_MAPS = ["/etc/postfix/transport", "/etc/postfix/transport_discard_shared"]
CHATMAIL_INI = "/usr/local/lib/chatmaild/chatmail.ini"
JOURNAL_TAG = "postfix/lmtp-filtermail/lmtp"

DEFAULTS = {"MODE": "dry-run", "WINDOW_MIN": "30", "MIN_FAILURES": "20", "MAX_SUCCESS_RATE": "0.1",
            "ROUTE_HOURS": "24", "MAX_ROUTES": "20", "EXCLUDE": "", "NTFY_TOPIC": "", "NTFY_TOKEN": "",
            "NTFY_TITLE": ""}

# "1795033203.123456 chatmail.uk postfix/lmtp-filtermail/lmtp[19633]: 67AD621F98: to=<a@b.org>,
#  relay=127.0.0.1[127.0.0.1]:10083, ..., status=deferred (host ... said: 421 Transport busy ...)"
LINE_RE = re.compile(r"^(\d+(?:\.\d+)?) \S+ \S+: [0-9A-Za-z]+: to=<[^>@]*@([^>]+)>, .*?"
                     r"status=(sent|deferred|bounced|expired)(?: \((.*)\))?$")


def load_config(path=ENV_FILE):
    cfg = dict(DEFAULTS)
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    cfg[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return cfg


def short_reason(text):
    """Comparable failure reason: no IPs, no host names in brackets, at most 120 chars."""
    text = re.sub(r"\[[0-9a-fA-F:.]+\](:\d+)?", "", text or "")
    text = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "IP", text)
    return re.sub(r"\s+", " ", text).strip()[:120]


def parse_lines(lines):
    """Delivery results from journal lines: list of (ts, domain, ok, reason)."""
    out = []
    for line in lines:
        m = LINE_RE.match(line.strip())
        if not m:
            continue
        ts, domain, status, detail = m.groups()
        ok = status == "sent"
        out.append((float(ts), domain.lower().rstrip("."), ok, "" if ok else short_reason(detail)))
    return out


def read_journal(cursor):
    """New lines since cursor. Returns (lines, new_cursor). Falls back to the last 10 minutes
    when there is no cursor yet or journald no longer has it."""
    base = ["journalctl", "-t", JOURNAL_TAG, "-o", "short-unix", "--no-pager", "--show-cursor", "-q"]
    for extra in ((["--after-cursor", cursor]) if cursor else None, ["--since", "-10min"]):
        if extra is None:
            continue
        res = subprocess.run(base + extra, capture_output=True, text=True)
        if res.returncode == 0:
            break
    lines = res.stdout.splitlines()
    new_cursor = cursor
    if lines and lines[-1].startswith("-- cursor: "):
        new_cursor = lines.pop()[len("-- cursor: "):]
    return lines, new_cursor


def map_domains(path):
    """First column of a postfix lookup table (comments and blank lines skipped)."""
    domains = set()
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    domains.add(line.split()[0].lower().rstrip("."))
    except FileNotFoundError:
        pass
    return domains


def own_domain(path=CHATMAIL_INI):
    try:
        with open(path) as f:
            for line in f:
                m = re.match(r"\s*mail_domain\s*=\s*(\S+)", line)
                if m:
                    return m.group(1).lower()
    except FileNotFoundError:
        pass
    return ""


def update_events(state, results, now, window_s):
    """Adds new results and drops the ones older than the window."""
    events = state.setdefault("events", {})
    for ts, domain, ok, reason in results:
        events.setdefault(domain, []).append([ts, 1 if ok else 0, reason])
    for domain in list(events):
        kept = [e for e in events[domain] if e[0] >= now - window_s][-5000:]
        if kept:
            events[domain] = kept
        else:
            del events[domain]


def top_reason(entries):
    counts = {}
    for _, ok, reason in entries:
        if not ok and reason:
            counts[reason] = counts.get(reason, 0) + 1
    return max(counts, key=counts.get) if counts else ""


def find_bad(state, cfg, excluded):
    """Domains over the threshold, worst first: list of (domain, failures, sent, reason)."""
    min_fail = int(cfg["MIN_FAILURES"])
    max_rate = float(cfg["MAX_SUCCESS_RATE"])
    bad = []
    for domain, entries in state.get("events", {}).items():
        if domain in excluded or domain in state.get("routes", {}):
            continue
        sent = sum(1 for e in entries if e[1])
        failed = len(entries) - sent
        if failed >= min_fail and sent / (sent + failed) <= max_rate:
            bad.append((domain, failed, sent, top_reason(entries)))
    return sorted(bad, key=lambda b: -b[1])


def write_map(routes, path=MAP_FILE):
    """Writes the map atomically. Returns True if the content changed."""
    lines = ["# Managed by transport-autofix, do not edit (expires in the state file).\n"]
    for domain in sorted(routes):
        lines.append(f"{domain} smtp:\n")
    content = "".join(lines)
    try:
        with open(path) as f:
            if f.read() == content:
                return False
    except FileNotFoundError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
    os.replace(tmp, path)
    return True


def reload_postfix(path=MAP_FILE):
    subprocess.run(["postmap", path], check=True)
    subprocess.run(["postfix", "reload"], check=True, capture_output=True)


def notify(cfg, title, message, priority="default"):
    print(f"{title}: {message}")
    if not cfg.get("NTFY_TOPIC"):
        return
    head = cfg.get("NTFY_TITLE") or own_domain() or os.uname().nodename
    req = urllib.request.Request(cfg["NTFY_TOPIC"], data=message.encode(), method="POST",
                                 headers={"Title": f"{head}: {title}", "Priority": priority, "Tags": "email"})
    if cfg.get("NTFY_TOKEN"):
        req.add_header("Authorization", f"Bearer {cfg['NTFY_TOKEN']}")
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as exc:
        print(f"ntfy failed: {exc}", file=sys.stderr)


def load_state(path=STATE_FILE):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state, path=STATE_FILE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def run(cfg, state, results, now, excluded, apply_changes):
    """One decision step (no I/O besides notify). Returns True if routes changed."""
    update_events(state, results, now, int(cfg["WINDOW_MIN"]) * 60)
    routes = state.setdefault("routes", {})
    dry = state.setdefault("dry_notified", {})
    route_s = float(cfg["ROUTE_HOURS"]) * 3600
    changed = False

    for domain, info in list(routes.items()):
        if info["until"] <= now:
            del routes[domain]
            changed = True
            notify(cfg, "route expired", f"{domain}: back to filtermail after {cfg['ROUTE_HOURS']} h")
    for domain, ts in list(dry.items()):
        if ts <= now - route_s:
            del dry[domain]

    for domain, failed, sent, reason in find_bad(state, cfg, excluded):
        detail = f"{failed} failed, {sent} sent in {cfg['WINDOW_MIN']} min. {reason}"
        if not apply_changes:
            if domain not in dry:
                dry[domain] = now
                notify(cfg, "would route via smtp (dry-run)", f"{domain}: {detail}")
            continue
        if len(routes) >= int(cfg["MAX_ROUTES"]):
            notify(cfg, "route limit reached", f"{domain} not routed ({cfg['MAX_ROUTES']} routes active): {detail}",
                   "high")
            break
        routes[domain] = {"since": now, "until": now + route_s, "reason": reason}
        changed = True
        notify(cfg, "routed via smtp", f"{domain} for {cfg['ROUTE_HOURS']} h: {detail}", "high")
    return changed


def print_status(state, now):
    routes = state.get("routes", {})
    print(f"{len(routes)} active route(s)")
    for domain, info in sorted(routes.items()):
        print(f"  {domain}: {(info['until'] - now) / 3600:.1f} h left, {info.get('reason', '')}")
    print("domains with failures in the window:")
    rows = []
    for domain, entries in state.get("events", {}).items():
        sent = sum(1 for e in entries if e[1])
        if len(entries) - sent:
            rows.append((len(entries) - sent, sent, domain, top_reason(entries)))
    for failed, sent, domain, reason in sorted(rows, reverse=True)[:15]:
        print(f"  {domain}: {failed} failed / {sent} sent  {reason}")


def main(argv):
    cfg = load_config()
    state = load_state()
    now = time.time()
    if "--status" in argv:
        print_status(state, now)
        return 0
    if "--remove" in argv:
        domain = argv[argv.index("--remove") + 1].lower()
        if state.get("routes", {}).pop(domain, None) is not None:
            write_map(state["routes"]) and reload_postfix()
            notify(cfg, "route removed by hand", domain)
        save_state(state)
        return 0

    apply_changes = cfg["MODE"] == "apply" and "--dry-run" not in argv
    lines, state["cursor"] = read_journal(state.get("cursor"))
    excluded = set().union(*(map_domains(p) for p in MANUAL_MAPS))
    excluded |= {d.strip().lower() for d in cfg["EXCLUDE"].split(",") if d.strip()}
    if own_domain():
        excluded.add(own_domain())
    changed = run(cfg, state, parse_lines(lines), now, excluded, apply_changes)
    if apply_changes and (changed or not os.path.exists(MAP_FILE + ".db")):
        if write_map(state.get("routes", {})) or not os.path.exists(MAP_FILE + ".db"):
            reload_postfix()
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
