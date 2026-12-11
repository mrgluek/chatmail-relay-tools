"""Tests for chatmail-relays-map: parsing, state merge, report, deploy commands. No network, no ssh."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("relaymap", os.path.join(HERE, "..", "chatmail-relays-map.py"))
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)

AT_HTML = open(os.path.join(HERE, "fixtures", "chatmail_at_relays.html"), encoding="utf-8").read()
RS_SRC = open(os.path.join(HERE, "fixtures", "autorelay_snippet.rs"), encoding="utf-8").read()
NOW = datetime.datetime(2026, 12, 14, 9, 5)


def site(city, cc, lat=1.0, lon=2.0):
    return {"city": city, "cc": cc, "lat": lat, "lon": lon}


def entry(host, cat, ip, country, city, cc, note="", sites=None, isp="ISP"):
    return {"host": host, "cat": cat, "ip": ip, "country": country, "isp": isp, "note": note,
            "sites": sites or [site(city, cc)]}


def make_page(relays, date="11 Dec 2026"):
    return ("<html>\n<script>\nconst RELAYS = " + json.dumps(relays, separators=(",", ":"), ensure_ascii=False)
            + ";\nconst X = 1;\n</script>\n<footer><p>Sources: both read on " + date
            + "; locations re-checked the same day.</p></footer>\n</html>\n")


class FakeNet:
    def __init__(self, dns=None, geo=None, ipinfo=None, ping_out=b"", run_rc=0):
        self.dns, self.geo, self.ipinfo = dns or {}, geo or {}, ipinfo or {}
        self.ping_out, self.run_rc = ping_out, run_rc
        self.calls, self.cmds = [], []

    def get(self, url, timeout=20):
        self.calls.append(url)
        if url == rm.AT_URL:
            return AT_HTML
        if url == rm.RS_URL:
            return RS_SRC
        if url.startswith("https://ipinfo.io/"):
            ip = url.split("/")[3]
            if ip not in self.ipinfo:
                raise OSError("no ipinfo")
            return json.dumps({"ip": ip, "country": self.ipinfo[ip]})
        raise AssertionError("unexpected url " + url)

    def post_json(self, url, payload, timeout=30):
        self.calls.append((url, list(payload)))
        return [self.geo.get(ip, {"status": "fail", "query": ip}) for ip in payload]

    def resolve(self, host):
        return self.dns.get(host, [])

    def run(self, cmd, timeout=30, input_bytes=None):
        self.cmds.append(cmd)
        if "ping" in cmd:
            return 0, self.ping_out
        return self.run_rc, b"page" if "cat" in cmd else b""


def rec(country, cc, city, ip, lat=10.5, lon=20.5, isp="NewISP"):
    return {"status": "success", "country": country, "countryCode": cc, "city": city, "lat": lat,
            "lon": lon, "isp": isp, "query": ip}


class ParseTests(unittest.TestCase):
    def test_public_parse(self):
        pub = dict(rm.parse_public(AT_HTML))
        self.assertEqual(len(pub), 25)
        self.assertEqual(pub["chat.adminforge.de"], "Falkenstein, Germany")
        self.assertEqual(pub["chika.aangat.lahat.computer"], "Santa Clara, California, US")
        self.assertEqual(pub["toque.im"], "Quebec, Canada")
        self.assertEqual(pub["delta.firx.org"], "Denmark")
        self.assertEqual(pub["chat.sus.fr"], "Iceland, Japan, Kenya and South Africa")
        self.assertIsNone(pub["mailchat.pl"])
        # two links in one item: hosts found, no location attributed
        self.assertIn("chatmail.woodpeckersnest.space", pub)
        self.assertIsNone(pub["chatmail.culturanerd.it"])

    def test_defaults_parse_ignores_comments(self):
        d = rm.parse_defaults(RS_SRC)
        self.assertEqual(len(d), 18)
        self.assertIn("chat.adminforge.de", d)
        self.assertNotIn("iroh", " ".join(d))

    def test_defaults_missing_raises(self):
        with self.assertRaises(rm.Error):
            rm.parse_defaults("fn main() {}")

    def test_wanted_cat(self):
        w = rm.build_wanted(rm.parse_public(AT_HTML), rm.parse_defaults(RS_SRC))
        self.assertEqual(w["nine.testrun.org"]["cat"], "both")
        self.assertEqual(w["toque.im"]["cat"], "public")
        self.assertEqual(w["chatmail.cc"]["cat"], "default")
        self.assertEqual(len(w), 33)


class PageTests(unittest.TestCase):
    def test_roundtrip_and_footer(self):
        relays = [entry("a.example", "public", "1.1.1.1", "Orăştie", "X", "RO")]
        page = make_page(relays)
        self.assertEqual(rm.read_relays(page), relays)
        out = rm.render_page(page, relays, datetime.date(2026, 12, 4))
        self.assertIn("both read on 4 Dec 2026; locations re-checked the same day.", out)
        self.assertIn("Orăştie", out)  # not escaped
        self.assertEqual(rm.render_page(out, relays, datetime.date(2026, 12, 11)), page)

    def test_missing_pieces(self):
        with self.assertRaises(rm.Error):
            rm.read_relays("<html></html>")
        with self.assertRaises(rm.Error):
            rm.render_page("const RELAYS = [];\nno footer", [], datetime.date(2026, 1, 1))


class SyncTests(unittest.TestCase):
    def wanted(self, **hosts):
        return {h: {"cat": c, "listed": l} for h, (c, l) in hosts.items()}

    def test_unchanged_keeps_everything_and_does_not_geolocate(self):
        old = entry("a.example", "public", "1.1.1.1", "Germany", "Nuremberg", "DE", note="manual fix")
        net = FakeNet(dns={"a.example": ["1.1.1.1"]})
        out, rep = rm.sync([old], self.wanted(**{"a.example": ("public", "Falkenstein, Germany")}), net)
        self.assertEqual(out, [old])
        self.assertEqual(net.calls, [])
        self.assertFalse(rep["added"] or rep["ip_changed"] or rep["removed"])

    def test_new_host_added_with_listed_note_and_ipinfo_flag(self):
        net = FakeNet(dns={"new.example": ["9.9.9.9"]},
                      geo={"9.9.9.9": rec("France", "FR", "Roubaix", "9.9.9.9")}, ipinfo={"9.9.9.9": "DE"})
        out, rep = rm.sync([], self.wanted(**{"new.example": ("public", "Gravelines, France")}), net)
        self.assertEqual(out[0], {"host": "new.example", "cat": "public", "ip": "9.9.9.9", "country": "France",
                                  "isp": "NewISP", "note": "Listed as Gravelines, France",
                                  "sites": [{"city": "Roubaix", "cc": "FR", "lat": 10.5, "lon": 20.5}]})
        self.assertEqual(rep["added"][0][0], "new.example")
        self.assertEqual(rep["ipinfo_disagree"], [("new.example", "9.9.9.9", "France", "FR", "DE")])
        self.assertEqual(rep["mismatch"], [])  # listed France == measured France

    def test_default_only_new_host_has_empty_note_and_mismatch_reported(self):
        net = FakeNet(dns={"d.example": ["8.8.8.8"]}, geo={"8.8.8.8": rec("Germany", "DE", "Berlin", "8.8.8.8")})
        out, rep = rm.sync([], self.wanted(**{"d.example": ("default", "Paris, France")}), net)
        self.assertEqual(out[0]["note"], "Listed as Paris, France")
        self.assertEqual(rep["mismatch"], [("d.example", "Paris, France", "Germany")])
        out, rep = rm.sync([], self.wanted(**{"d.example": ("default", None)}), net)
        self.assertEqual(out[0]["note"], "")

    def test_changed_ip_regeolocates_keeps_note(self):
        old = entry("a.example", "public", "1.1.1.1", "Germany", "Nuremberg", "DE", note="my note")
        net = FakeNet(dns={"a.example": ["2.2.2.2"]}, geo={"2.2.2.2": rec("Finland", "FI", "Helsinki", "2.2.2.2")})
        out, rep = rm.sync([old], self.wanted(**{"a.example": ("public", None)}), net)
        self.assertEqual((out[0]["ip"], out[0]["country"], out[0]["note"]), ("2.2.2.2", "Finland", "my note"))
        self.assertEqual(rep["ip_changed"], [("a.example", "1.1.1.1", "2.2.2.2")])
        self.assertEqual(rep["location_changed"], [("a.example", "Nuremberg, Germany", "Helsinki, Finland")])

    def test_multiple_a_records_including_old_ip_is_unchanged(self):
        old = entry("a.example", "public", "1.1.1.1", "Germany", "N", "DE")
        net = FakeNet(dns={"a.example": ["0.0.0.1", "1.1.1.1"]})
        out, rep = rm.sync([old], self.wanted(**{"a.example": ("public", None)}), net)
        self.assertEqual(out, [old])
        self.assertEqual(net.calls, [])

    def test_multi_site_host_never_regeolocated(self):
        sites = [site("Reykjavik", "IS"), site("Tokyo", "JP")]
        old = entry("any.example", "public", "1.1.1.1", "United Kingdom", "", "", sites=sites, note="Listed as X")
        net = FakeNet(dns={"any.example": ["3.3.3.3"]})
        out, rep = rm.sync([old], self.wanted(**{"any.example": ("public", "Iceland and Japan")}), net)
        self.assertEqual(out[0], old)
        self.assertEqual(rep["ip_differs"], [("any.example", "1.1.1.1", "3.3.3.3")])
        self.assertEqual(rep["ip_changed"], [])
        self.assertEqual(net.calls, [])
        self.assertEqual(rep["mismatch"], [])

    def test_removed_recat_and_unresolved(self):
        gone = entry("gone.example", "public", "1.1.1.1", "Germany", "N", "DE")
        keep = entry("keep.example", "public", "2.2.2.2", "Germany", "N", "DE")
        flaky = entry("flaky.example", "default", "4.4.4.4", "Germany", "N", "DE")
        net = FakeNet(dns={"keep.example": ["2.2.2.2"], "newbad.example": []})
        w = self.wanted(**{"keep.example": ("both", None), "flaky.example": ("default", None),
                           "newbad.example": ("public", None)})
        out, rep = rm.sync([gone, keep, flaky], w, net)
        self.assertEqual([e["host"] for e in out], ["keep.example", "flaky.example"])
        self.assertEqual(out[0]["cat"], "both")
        self.assertEqual(rep["removed"], ["gone.example"])
        self.assertEqual(rep["recat"], [("keep.example", "public", "both")])
        self.assertEqual(sorted(rep["unresolved"]), ["flaky.example", "newbad.example"])

    def test_page_order_kept_new_hosts_last(self):
        a = entry("a.example", "default", "1.1.1.1", "Germany", "N", "DE")
        b = entry("b.example", "public", "2.2.2.2", "Germany", "N", "DE")
        net = FakeNet(dns={"a.example": ["1.1.1.1"], "b.example": ["2.2.2.2"], "n.example": ["3.3.3.3"]},
                      geo={"3.3.3.3": rec("Germany", "DE", "Berlin", "3.3.3.3")})
        w = self.wanted(**{"n.example": ("public", None), "b.example": ("public", None),
                           "a.example": ("default", None)})
        out, _ = rm.sync([a, b], w, net)
        self.assertEqual([e["host"] for e in out], ["a.example", "b.example", "n.example"])

    def test_geo_failure_keeps_old_entry_skips_new(self):
        old = entry("a.example", "public", "1.1.1.1", "Germany", "N", "DE")
        net = FakeNet(dns={"a.example": ["2.2.2.2"], "b.example": ["5.5.5.5"]})
        out, rep = rm.sync([old], self.wanted(**{"a.example": ("public", None), "b.example": ("public", None)}), net)
        self.assertEqual(out, [old])
        self.assertEqual(sorted(rep["geo_failed"]), ["a.example", "b.example"])

    def test_country_alias_matching(self):
        self.assertFalse(rm.country_mismatch("Roon, Netherlands", "The Netherlands"))
        self.assertFalse(rm.country_mismatch("Santa Clara, California, US", "United States"))
        self.assertTrue(rm.country_mismatch("Gravelines, France", "Germany"))
        self.assertFalse(rm.country_mismatch(None, "Germany"))

    def test_batches_geolocation_in_one_request_per_100(self):
        dns = {"h%d.example" % i: ["10.0.0.%d" % i] for i in range(5)}
        geo = {ip[0]: rec("Germany", "DE", "B", ip[0]) for ip in dns.values()}
        net = FakeNet(dns=dns, geo=geo)
        rm.sync([], self.wanted(**{h: ("public", None) for h in dns}), net)
        posts = [c for c in net.calls if isinstance(c, tuple)]
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(posts[0][1]), 5)


class MainTests(unittest.TestCase):
    def setUp(self):
        out = contextlib.redirect_stdout(io.StringIO())
        err = contextlib.redirect_stderr(io.StringIO())
        out.__enter__()
        err.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.addCleanup(err.__exit__, None, None, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.page_path = os.path.join(self.tmp.name, "index.html")
        self.out_path = os.path.join(self.tmp.name, "new.html")

    def write_page(self, relays):
        with open(self.page_path, "w", encoding="utf-8") as f:
            f.write(make_page(relays))

    def full_state(self):
        """A page that already matches both fixture lists, with fake IPs."""
        w = rm.build_wanted(rm.parse_public(AT_HTML), rm.parse_defaults(RS_SRC))
        relays = [entry(h, i["cat"], "10.1.%d.1" % n, "Germany", "Berlin", "DE")
                  for n, (h, i) in enumerate(w.items())]
        dns = {e["host"]: [e["ip"]] for e in relays}
        return relays, dns

    def test_dry_run_no_changes_only_footer(self):
        relays, dns = self.full_state()
        self.write_page(relays)
        net = FakeNet(dns=dns)
        rc = rm.main(["--page", self.page_path, "--out", self.out_path], net=net, now=NOW)
        self.assertEqual(rc, 0)
        new = open(self.out_path, encoding="utf-8").read()
        self.assertEqual(new, make_page(relays, "14 Dec 2026"))
        self.assertFalse([c for c in net.cmds])  # nothing remote in a dry run
        self.assertFalse([c for c in net.calls if isinstance(c, tuple)])  # no geolocation needed

    def test_deploy_commands_and_order(self):
        relays, dns = self.full_state()
        self.write_page(relays)
        net = FakeNet(dns=dns)
        rc = rm.main(["--page", self.page_path, "--out", self.out_path, "--deploy", "uk3"], net=net, now=NOW)
        self.assertEqual(rc, 0)
        c = net.cmds
        self.assertEqual(c[0][0], "ssh")
        self.assertIn("BatchMode=yes", c[0])
        self.assertEqual(c[0][-4:], ["cp", "-p", rm.REMOTE_PATH, "/root/relays-index.html.bak-2026-12-14-0905"])
        self.assertEqual(c[1][0], "scp")
        self.assertEqual(c[1][-2], self.out_path)
        self.assertEqual(c[2][-9:-2], ["install", "-o", "www-data", "-g", "root", "-m", "644"])
        self.assertEqual(c[2][-1], rm.REMOTE_PATH)
        self.assertEqual(c[2][-2], c[1][-1].split(":", 1)[1])

    def test_deploy_stops_when_backup_fails(self):
        relays, dns = self.full_state()
        self.write_page(relays)
        net = FakeNet(dns=dns, run_rc=1)
        rc = rm.main(["--page", self.page_path, "--out", self.out_path, "--deploy", "uk3"], net=net, now=NOW)
        self.assertEqual(rc, 1)
        self.assertEqual(len(net.cmds), 1)

    def test_from_ssh_reads_remote_file(self):
        net = FakeNet()
        net.run = lambda cmd, timeout=30, input_bytes=None: (0, make_page([]).encode()) if "cat" in cmd else (0, b"")
        # sources are fine but state is empty: everything is "new" and fails to resolve, so no entries
        rc = rm.main(["--from-ssh", "uk3", "--out", self.out_path], net=net, now=NOW)
        self.assertEqual(rc, 0)

    def test_broken_source_aborts_without_writing(self):
        relays, dns = self.full_state()
        self.write_page(relays)
        net = FakeNet(dns=dns)
        net.get = lambda url, timeout=20: "<html></html>" if url == rm.AT_URL else RS_SRC
        rc = rm.main(["--page", self.page_path, "--out", self.out_path], net=net, now=NOW)
        self.assertEqual(rc, 1)
        self.assertFalse(os.path.exists(self.out_path))

    def test_ping_report(self):
        relays, dns = self.full_state()
        relays[0]["ip"] = "10.9.9.9"  # changed IP vs DNS
        self.write_page(relays)
        geo = {dns[relays[0]["host"]][0]: rec("Germany", "DE", "Berlin", dns[relays[0]["host"]][0])}
        net = FakeNet(dns=dns, geo=geo, ping_out=b"rtt min/avg/max/mdev = 0.5/1.25/2.0/0.1 ms\n")
        rm.main(["--page", self.page_path, "--out", self.out_path, "--ping", "uk3,de2"], net=net, now=NOW)
        pings = [c for c in net.cmds if "ping" in c]
        self.assertEqual([c[-7] for c in pings], ["uk3", "de2"])
        rep = rm.format_report({"added": [], "removed": [], "recat": [], "ip_changed": [], "ip_differs": [], "location_changed": [],
                                "mismatch": [], "ipinfo_disagree": [], "unresolved": [], "geo_failed": [],
                                "ping_ips": {"1.2.3.4": "h"}},
                               {"1.2.3.4": {"uk3": 1.2, "de2": None}})
        self.assertIn("uk3 1.2 ms", rep)
        self.assertIn("de2 no reply", rep)
        self.assertIn("ICMP may be blocked", rep)


if __name__ == "__main__":
    unittest.main()
