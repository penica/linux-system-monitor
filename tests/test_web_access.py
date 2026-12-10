"""Regression cases for the managed HTTPS front end."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor_access_caddy as caddy
import monitor_access_common as common
import monitor_access_nginx as nginx


class HTTPSAccess(unittest.TestCase):
    def test_domain_and_subpath(self):
        for url in [
            "http://a.example.test/",
            "https://a.example.test:8443/",
            "https://a.example.test///../",
            "https://owner@a.example.test/",
            "https://a.example.test/a?b",
            "https://127.0.0.1/",
        ]:
            with self.subTest(url=url), self.assertRaises((common.SetupError, ValueError)):
                common.url_parts(url)
        self.assertEqual(
            common.url_parts("https://SERVER.example.test:443/tools/monitor"),
            ("server.example.test", "/tools/monitor/"),
        )

    def test_wildcard_one_label_only(self):
        for domain, expected in [
            ("server.example.test", True),
            ("example.test", False),
            ("x.server.example.test", False),
            ("x.badexample.test", False),
        ]:
            self.assertEqual(common.matches("*.example.test", domain), expected)

    def test_suggest_from_sibling_site(self):
        with patch("socket.gethostname", return_value="server"), patch(
            "socket.getfqdn", return_value="server"
        ):
            self.assertEqual(
                common.suggested(["app.server.example.org"]), "https://server.example.org/monitor/"
            )

    def test_caddy_ownership(self):
        plan = {
            "host": "server.example.test",
            "path": "/monitor/",
            "networks": common.networks("10.0.0.0/8"),
        }
        route = caddy.route(plan)
        self.assertTrue(caddy.claims([route], plan["host"], "/monitor/history/"))
        self.assertFalse(caddy.claims([route], "other.example.test", "/monitor/"))
        self.assertFalse(caddy.claims([route], plan["host"], "/monitor2/"))
        self.assertTrue(caddy.claims([route], plan["host"], "/"))
        self.assertEqual(route["@id"], common.ROUTE_ID)

    def test_mounted_cert_translation(self):
        mounts = [(Path("/srv/caddy"), Path("/data")), (Path("/srv/tls"), Path("/data/shared"))]
        self.assertEqual(caddy.translate("/data/shared/key", mounts), Path("/srv/tls/key"))
        self.assertEqual(caddy.translate("/srv/tls/key", mounts, False), Path("/data/shared/key"))
        self.assertIsNone(caddy.translate("/etc/ssl/private/key", mounts, False))

    def test_nginx_header_and_restricted_networks(self):
        text = nginx.location("/tools/monitor/", common.networks("192.0.2.0/24"))
        self.assertIn("deny all;", text)
        self.assertIn("proxy_set_header X-Monitor-Proxy managed;", text)
        self.assertIn("allow 192.0.2.0/24;", text)
        self.assertNotIn("allow all;", text)
        self.assertEqual(nginx.parse(text)[0].args, ["location", "=", "/tools/monitor"])
