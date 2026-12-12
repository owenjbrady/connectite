"""Tests for Connectite for Linux."""

from __future__ import annotations

import os
import re
import shutil
import socket
import sys
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backend
import connectite
import ipv6dhcp
import qr


class ConnectiteTests(unittest.TestCase):
    def test_ipv6dhcp_self_test(self):
        ipv6dhcp.self_test()

    @unittest.skipUnless(os.name == "posix", "POSIX signal/process helpers require Linux/POSIX")
    def test_backend_self_test(self):
        backend._self_test()

    @unittest.skipUnless(shutil.which("dpkg-deb") is not None, "dpkg-deb is required for deb packaging tests")
    def test_update_self_test(self):
        connectite._update_self_test()

    def test_polkit_requires_admin_authentication(self):
        tree = ET.parse(ROOT / "com.owenbrady.connectite.policy")
        allow_active = [el.text.strip() for el in tree.findall(".//allow_active") if el.text]
        self.assertTrue(allow_active)
        for value in allow_active:
            self.assertIn(value, {"auth_admin", "auth_admin_keep"})

    def test_build_deb_reads_app_version(self):
        script = (ROOT / "build-deb.sh").read_text(encoding="utf-8")
        self.assertIn("APP_VERSION", script)
        self.assertNotIn(f"VERSION={connectite.APP_VERSION}", script)
        match = re.search(r'^APP_VERSION = "([^"]+)"', (ROOT / "connectite.py").read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), connectite.APP_VERSION)

    def test_router_lock_separate_from_pid_and_async_http(self):
        self.assertNotEqual(ipv6dhcp.ROUTER_LOCK, ipv6dhcp.ROUTER_PID)
        router = ipv6dhcp.Router("127.0.0.1", stay_awake=False, foreground=True)
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(2)
        port = server.getsockname()[1]
        try:
            # Verify _on_http spawns a background thread rather than blocking the caller.
            slow_client = socket.create_connection(("127.0.0.1", port), timeout=2)
            t0 = time.monotonic()
            router._on_http(server)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
            slow_client.close()
        finally:
            server.close()

    def test_install_script_no_duplicate_libexec_target(self):
        script = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("/usr/local/libexec/connectite-ipv6-dhcp", script)

    def test_router_inhibit_closes_fds_and_quit_always_exits(self):
        import inspect

        inhibit_src = inspect.getsource(ipv6dhcp.Router._inhibit)
        self.assertIn("stdin=subprocess.DEVNULL", inhibit_src)
        self.assertIn("stdout=subprocess.DEVNULL", inhibit_src)
        self.assertIn("stderr=subprocess.DEVNULL", inhibit_src)
        self.assertIn("close_fds=True", inhibit_src)
        serve_src = inspect.getsource(ipv6dhcp.Router.serve)
        self.assertLess(serve_src.index("self._detach()"), serve_src.index("self._inhibit()"))

        quit_src = inspect.getsource(connectite.ShareWindow._quit_finished)
        self.assertIn("app.quit()", quit_src)
        self.assertNotIn("self._quitting = False", quit_src)
        self.assertIn("--stop-all", (ROOT / "ipv6dhcp.py").read_text(encoding="utf-8"))
        self.assertIn("stop_helpers", inspect.getsource(backend.Backend._stop_locked))

    def test_status_page_uses_53902_not_port_80(self):
        router = ipv6dhcp.Router("127.0.0.1", stay_awake=False, foreground=True)
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            blocker.bind(("127.0.0.1", 53902))
            blocker.listen(1)
            router._bind()
            self.assertTrue(router.page_ok)
            self.assertNotIn(router.http_port, (80, 53902))
            html = ipv6dhcp.router_page("10.42.0.1", port=router.http_port).decode()
            self.assertIn(f"http://connectite.lan:{router.http_port}/", html)
        except OSError:
            router._bind()
            self.assertTrue(router.page_ok)
            self.assertNotEqual(router.http_port, 80)
        finally:
            if router.http:
                router.http.close()
            if router.ntp:
                router.ntp.close()
            blocker.close()

    def test_qr_and_live_rates(self):
        payload = qr.wifi_payload("My;Net", "pass:1234", "wpa2")
        self.assertEqual(payload, r"WIFI:T:WPA;S:My\;Net;P:pass\:1234;;")
        matrix = qr.encode_matrix(payload)
        size = len(matrix)
        self.assertGreaterEqual(size, 21)
        self.assertTrue(all(len(row) == size for row in matrix))
        # Top-left finder corners and dark module check
        self.assertTrue(matrix[0][0] and matrix[0][6] and matrix[6][0] and matrix[6][6])
        self.assertEqual(qr._rs_remainder([1, 2, 3, 4] + qr._rs_remainder([1, 2, 3, 4], 7), 7), [0] * 7)
        rate = backend.Backend._live_rate((10.0, 1000, 500), 12.0, 251_000, 100_500)
        self.assertIn("1.0 Mbps", rate)
        self.assertIn("400.0 Kbps", rate)
        src = (ROOT / "connectite.py").read_text(encoding="utf-8")
        self.assertNotIn('LinkButton.new_with_label("",', src)
        self.assertIn("except ImportError:", src)

    def test_system_install_and_deb_clear_stale_user_install(self):
        install_src = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("$target_home/.local/bin/connectite", install_src)
        self.assertIn("$target_home/.local/share/connectite", install_src)
        deb_src = (ROOT / "build-deb.sh").read_text(encoding="utf-8")
        self.assertIn("$TARGET_HOME/.local/bin/connectite", deb_src)
        self.assertIn("$TARGET_HOME/.local/share/connectite", deb_src)
        self.assertIn("$TARGET_HOME/Desktop/Connectite.desktop", deb_src)


if __name__ == "__main__":
    unittest.main()

