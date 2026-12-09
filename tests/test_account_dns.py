"""Public account invariants and DNS-01 hook behavior without production credentials."""

from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor_dns as dns_hook
from monitor_auth import Account, AuthError
from monitor_access_common import setup_code


class AccountTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        self.account = Account(self.directory)
        self.secret = "test-only-secret"
        self.host = "monitor.example.test"
        self.password = "fixture monitor password"

    def request(self, action, data=None, session=""):
        return self.account.request(action, data or {}, self.host, session, "", self.secret)

    def claim(self):
        return self.request("setup", {"code": setup_code(self.secret), "password": self.password})[
            1
        ]

    def test_owner_claim_and_persistence(self):
        with self.assertRaises(AuthError):
            self.request("setup", {"code": "unknown", "password": self.password})
        session = self.claim()
        self.assertTrue(self.request("state", session=session)[0]["signedIn"])
        with self.assertRaises(AuthError):
            self.claim()
        self.account = Account(self.directory)
        self.assertFalse(self.request("state", session=session)[0]["signedIn"])
        self.assertTrue(self.request("login", {"password": self.password})[1])

    def test_change_and_token_revocation(self):
        old = self.claim()
        created = self.request("token-create", {"name": "External reader"}, old)[0]["token"]
        self.assertTrue(self.account.api_reader("Bearer " + created))
        state = self.request("state", session=old)[0]
        self.assertNotIn(created, str(state))
        session = self.request("password", {"password": "another test password"}, old)[1]
        self.assertFalse(self.request("state", session=old)[0]["signedIn"])
        self.request("token-revoke", {"id": state["tokens"][0]["id"]}, session)
        self.assertFalse(self.account.api_reader("Bearer " + created))
        with self.assertRaises(AuthError):
            self.request("password-off", session=session)

    def test_version_contract(self):
        import json

        root = Path(__file__).resolve().parents[1]
        self.assertEqual(
            (root / "VERSION").read_text().strip(),
            json.loads((root / "web/openapi.json").read_text())["info"]["version"],
        )


class DnsTests(unittest.TestCase):
    cfg = {"zone": "example.org", "resolvers": ["1.1.1.1", "8.8.8.8"], "timeout": 5}
    value = "test-challenge-string"
    name = "_acme-challenge.monitor.example.org"
    zone = "a" * 32
    record = "b" * 32

    def test_external_confirmation_and_cleanup(self):
        calls = []

        def query(ip, name, kind):
            calls.append((ip, name, kind))
            return [] if kind == "CNAME" else [self.value.encode()]

        with patch.object(dns_hook, "query", side_effect=query), patch.object(
            dns_hook, "cloudflare"
        ) as cf:
            cf.side_effect = [
                [{"name": "example.org", "id": self.zone}],
                {"id": self.record},
                {"type": "TXT", "name": self.name, "content": self.value},
                {},
            ]
            receipt = dns_hook.authenticate(self.cfg, "monitor.example.org", self.value)
            self.assertEqual([x[0] for x in calls if x[2] == "TXT"], self.cfg["resolvers"])
            dns_hook.cleanup(self.cfg, receipt, self.value)
            self.assertEqual(
                cf.call_args.args[1:3], ("DELETE", f"/zones/{self.zone}/dns_records/{self.record}")
            )

    def test_visibility_failure_cleans_own_record(self):
        with patch.object(dns_hook, "target", return_value=self.name), patch.object(
            dns_hook, "visible", side_effect=ValueError("timeout")
        ), patch.object(dns_hook, "cloudflare") as cf:
            cf.side_effect = [
                [{"name": "example.org", "id": self.zone}],
                {"id": self.record},
                {"type": "TXT", "name": self.name, "content": self.value},
                {},
            ]
            with self.assertRaisesRegex(ValueError, "timeout"):
                dns_hook.authenticate(self.cfg, "monitor.example.org", self.value)
            self.assertEqual(cf.call_args.args[1], "DELETE")

    def test_refuses_changed_challenge_and_invalid_resolvers(self):
        receipt = {"zone": self.zone, "id": self.record, "name": self.name}
        with patch.object(
            dns_hook,
            "cloudflare",
            return_value={"type": "TXT", "name": self.name, "content": "other"},
        ) as cf:
            with self.assertRaises(ValueError):
                dns_hook.cleanup(self.cfg, receipt, self.value)
            self.assertEqual(cf.call_count, 1)
        for value in ("1.1.1.1", "1.1.1.1 1.1.1.1", "1.1.1.1 192.168.1.1"):
            with self.assertRaises(ValueError):
                dns_hook.resolvers(value)
