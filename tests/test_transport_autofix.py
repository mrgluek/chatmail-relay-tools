"""Tests for transport-autofix: log parsing and the routing decision (no postfix needed)."""
import importlib.util
import os
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("autofix", os.path.join(HERE, "..", "transport-autofix.py"))
autofix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(autofix)

SENT = ("1000.5 chatmail.uk postfix/lmtp-filtermail/lmtp[19633]: 67AD621F98: to=<a@nine.testrun.org>, "
        "relay=127.0.0.1[127.0.0.1]:10083, conn_use=3, delay=1.7, delays=0.07/0.02/0/1.6, dsn=2.0.0, "
        "status=sent (250 OK (HTTPS))")
BUSY = ("1001 chatmail.uk postfix/lmtp-filtermail/lmtp[1]: 5C1602B6E4: to=<b@e2e.sus.fr>, "
        "relay=127.0.0.1[127.0.0.1]:10083, conn_use=3, delay=79, delays=74/0/0/4.4, dsn=4.0.0, "
        "status=deferred (host 127.0.0.1[127.0.0.1] said: 421 Transport busy (in reply to DATA command))")
TIMEOUT = ("1002 chatmail.uk postfix/lmtp-filtermail/lmtp[2]: D96A12D4EF: to=<c@arcanechat.me>, "
           "relay=127.0.0.1[127.0.0.1]:10083, delay=600, delays=0/0/0/600, dsn=4.4.2, status=deferred "
           "(conversation with 127.0.0.1[127.0.0.1] timed out while sending end of data -- message may be "
           "sent more than once)")


def cfg(**over):
    c = dict(autofix.DEFAULTS)
    c.update({k: str(v) for k, v in over.items()})
    return c


class TestParse(unittest.TestCase):
    def test_formats(self):
        res = autofix.parse_lines([SENT, BUSY, TIMEOUT, "garbage", "-- cursor: x"])
        self.assertEqual([(r[1], r[2]) for r in res],
                         [("nine.testrun.org", True), ("e2e.sus.fr", False), ("arcanechat.me", False)])
        self.assertEqual(res[1][3], "host IP said: 421 Transport busy (in reply to DATA command)")
        self.assertNotIn("127.0.0.1", res[2][3])

    def test_map_domains_and_own_domain(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "transport")
            with open(p, "w") as f:
                f.write("# comment\n\ne2e.sus.fr  smtp:\nMail.RU. smtp:\n")
            self.assertEqual(autofix.map_domains(p), {"e2e.sus.fr", "mail.ru"})
            ini = os.path.join(d, "chatmail.ini")
            with open(ini, "w") as f:
                f.write("[params]\nmail_domain = chatmail.uk\n")
            self.assertEqual(autofix.own_domain(ini), "chatmail.uk")


class TestDecision(unittest.TestCase):
    def setUp(self):
        self.notes = []
        p = patch.object(autofix, "notify", lambda c, t, m, prio="default": self.notes.append((t, m)))
        p.start()
        self.addCleanup(p.stop)

    def results(self, domain, failed, sent, ts=1000.0):
        return ([(ts, domain, False, "421 Transport busy")] * failed + [(ts, domain, True, "")] * sent)

    def test_bad_domain_is_routed_healthy_one_is_not(self):
        state = {}
        # e2e: all failing; arcanechat: same timeouts but many successful deliveries
        res = self.results("e2e.sus.fr", 25, 0) + self.results("arcanechat.me", 25, 300)
        changed = autofix.run(cfg(), state, res, 1000.0, set(), apply_changes=True)
        self.assertTrue(changed)
        self.assertEqual(list(state["routes"]), ["e2e.sus.fr"])
        self.assertEqual(state["routes"]["e2e.sus.fr"]["until"], 1000.0 + 24 * 3600)

    def test_below_threshold_and_excluded(self):
        state = {}
        res = self.results("few.example", 19, 0) + self.results("manual.example", 50, 0)
        autofix.run(cfg(), state, res, 1000.0, {"manual.example"}, apply_changes=True)
        self.assertEqual(state.get("routes"), {})

    def test_dry_run_notifies_once_and_changes_nothing(self):
        state = {}
        res = self.results("e2e.sus.fr", 30, 0)
        self.assertFalse(autofix.run(cfg(), state, res, 1000.0, set(), apply_changes=False))
        self.assertFalse(autofix.run(cfg(), state, [], 1060.0, set(), apply_changes=False))
        self.assertEqual(state["routes"], {})
        self.assertEqual(len([n for n in self.notes if "dry-run" in n[0]]), 1)

    def test_window_drops_old_events(self):
        state = {}
        autofix.run(cfg(), state, self.results("old.example", 15, 0, ts=0.0), 0.0, set(), True)
        # 15 old failures fall out of the 30 min window, 10 new ones are not enough
        autofix.run(cfg(), state, self.results("old.example", 10, 0, ts=4000.0), 4000.0, set(), True)
        self.assertEqual(state["routes"], {})
        self.assertEqual(len(state["events"]["old.example"]), 10)

    def test_route_expires(self):
        state = {"routes": {"e2e.sus.fr": {"since": 0, "until": 100.0, "reason": "x"}}}
        self.assertTrue(autofix.run(cfg(), state, [], 101.0, set(), True))
        self.assertEqual(state["routes"], {})

    def test_route_limit(self):
        state = {}
        res = self.results("a.example", 30, 0) + self.results("b.example", 40, 0)
        autofix.run(cfg(MAX_ROUTES=1), state, res, 1000.0, set(), True)
        self.assertEqual(list(state["routes"]), ["b.example"])  # worst first
        self.assertTrue(any("limit" in n[0] for n in self.notes))

    def test_write_map_is_atomic_and_detects_changes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "transport_auto")
            self.assertTrue(autofix.write_map({"b.example": {}, "a.example": {}}, p))
            self.assertFalse(autofix.write_map({"a.example": {}, "b.example": {}}, p))
            with open(p) as f:
                self.assertEqual(f.read().splitlines()[1:], ["a.example smtp:", "b.example smtp:"])


if __name__ == "__main__":
    unittest.main()
