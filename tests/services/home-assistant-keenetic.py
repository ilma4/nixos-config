#!/usr/bin/env python3
"""Check the restricted local protocol and preservation of the HA config entry."""

import io
import json
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / "hosts/nas/docker-services/keenetic-adapter"
ADAPTER = runpy.run_path(str(DIR / "adapter.py"))


class AdapterTest(unittest.TestCase):
    def test_telnet_negotiation_and_line_limits(self):
        telnet_line = ADAPTER["telnet_line"]
        wire = io.BytesIO(b"\xff\xfa\x1f\x0a\xff\xff\xff\xf0show ip hotspot\r\n")
        self.assertEqual(telnet_line(wire), b"show ip hotspot")
        self.assertIsNone(telnet_line(io.BytesIO(b"a" * 512 + b"\n")))

    def test_authentication_and_command_allowlist(self):
        commands = []

        def query(command):
            commands.append(command)
            return b"\r\nmodel: Keenetic\r\n\x1b[K"

        patterns = ["show version", "show interface WifiMaster[01]/AccessPoint[0-9]"]
        with ADAPTER["Server"](("127.0.0.1", 0), b"test", patterns, query) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                for password in (b"incorrect", b"test"):
                    with socket.create_connection(server.server_address, timeout=2) as client:
                        with client.makefile("rb") as reader:
                            self.assertEqual(reader.read(7), b"Login: ")
                            client.sendall(b"home-assistant\n")
                            self.assertEqual(reader.read(10), b"Password: ")
                            client.sendall(password + b"\n")
                            if password != b"test":
                                self.assertEqual(reader.read(), b"")
                                self.assertEqual(commands, [])
                                continue
                            self.assertEqual(reader.read(10), b"\n(config)>")
                            client.sendall(b"\xff\xfa\x1f\x01\x02\x03\x04\xff\xf0show version\n")
                            expected = b"show version\nmodel: Keenetic\n(config)>"
                            self.assertEqual(reader.read(len(expected)), expected)
                            ap = b"show interface WifiMaster0/AccessPoint1"
                            client.sendall(ap + b"\n")
                            expected = ap + b"\nmodel: Keenetic\n(config)>"
                            self.assertEqual(reader.read(len(expected)), expected)
                            client.sendall(b"show version; show log\n")
                            self.assertEqual(reader.read(), b"")
                            self.assertEqual(commands, ["show version", ap.decode()])
            finally:
                server.shutdown()
                worker.join()


class CutoverTest(unittest.TestCase):
    def test_round_trip_preserves_entry_id_and_options(self):
        original = {
            "data": {"entries": [{
                "domain": "keenetic_ndms2", "entry_id": "keep-this-id",
                "unique_id": None, "options": {"interfaces": ["Home"]},
                "data": {"host": "192.168.1.1", "port": 23, "username": "admin", "password": "old"},
            }, {"domain": "unrelated", "data": {"opaque": True}}]},
        }
        with tempfile.TemporaryDirectory() as directory:
            entries = Path(directory) / "core.config_entries"
            password = Path(directory) / "secret"
            entries.write_text(json.dumps(original))
            password.write_text("test-only\n")
            cmd = [sys.executable, str(DIR / "cutover.py"), str(entries), str(password), "192.168.1.1", "2323"]
            subprocess.run([*cmd, "enable"], check=True, capture_output=True)
            after = json.loads(entries.read_text())
            entry = after["data"]["entries"][0]
            self.assertEqual(entry["data"], {
                "host": "127.0.0.1", "port": 2323, "username": "home-assistant", "password": "test-only",
            })
            self.assertEqual(entry["entry_id"], "keep-this-id")
            self.assertEqual(entry["options"], {"interfaces": ["Home"]})
            saved = entries.with_name(".keenetic-telnet-rollback.json")
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
            subprocess.run([*cmd, "rollback"], check=True, capture_output=True)
            self.assertEqual(json.loads(entries.read_text()), original)
            self.assertFalse(saved.exists())


if __name__ == "__main__":
    unittest.main()
