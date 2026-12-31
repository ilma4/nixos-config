"""Minimal NDMS2 Telnet endpoint for Home Assistant, not an interactive shell."""

import fnmatch
import hmac
import json
import logging
import os
from pathlib import Path
import re
import socketserver
import subprocess
import sys
import threading


USER = b"home-assistant"
PROMPT = b"\n(config)>"
ANSI_CSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")


def telnet_line(stream):
    """Read one bounded line, ignoring IAC negotiation (including HA's NAWS)."""
    data = bytearray()
    state = "data"
    for _ in range(512):
        byte = stream.read(1)
        if not byte:
            return None
        if state == "data":
            if byte == b"\xff":
                state = "iac"
            elif byte == b"\n":
                return bytes(data).removesuffix(b"\r")
            else:
                data += byte
        elif state == "iac":
            if byte == b"\xfa":
                state = "subnegotiation"
            elif byte in (b"\xfb", b"\xfc", b"\xfd", b"\xfe"):
                state = "option"
            else:
                if byte == b"\xff":
                    data += byte
                state = "data"
        elif state == "option":
            state = "data"
        elif state == "subnegotiation":
            if byte == b"\xff":
                state = "subnegotiation-iac"
        elif state == "subnegotiation-iac":
            state = "data" if byte == b"\xf0" else "subnegotiation"
    return None


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            self.wfile.write(b"Login: ")
            user = telnet_line(self.rfile)
            self.wfile.write(b"Password: ")
            password = telnet_line(self.rfile)
            if user != USER or password is None or not hmac.compare_digest(
                password, self.server.password
            ):
                return

            self.request.settimeout(120)
            self.wfile.write(PROMPT)
            while line := telnet_line(self.rfile):
                if line == b"exit":
                    return
                command = line.decode("ascii")
                if not any(fnmatch.fnmatchcase(command, p) for p in self.server.patterns):
                    return
                output = self.server.query(command)
                # ndms2-client expects an echoed line, payload, and a prompt.
                output = ANSI_CSI.sub(b"", output).replace(b"\r\n", b"\n")
                self.wfile.write(
                    line + b"\n" + output.strip(b"\r\n").replace(b"\xff", b"\xff\xff") + PROMPT
                )
        except (OSError, UnicodeError):
            return
        except subprocess.SubprocessError as error:
            logging.warning("Keenetic SSH query failed: %s", type(error).__name__)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, password, patterns, query):
        self.password = password
        self.patterns = patterns
        self.query = query
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    config = json.loads(Path(sys.argv[1]).read_text())
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    password = (credentials / "adapter-password").read_bytes().strip()
    if not password:
        raise ValueError("Empty adapter credential")
    ssh = [
        config["ssh"], "-F", "/dev/null", "-T",
        "-p", str(config["router_port"]),
        "-i", str(credentials / "ssh-key"),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no",
        "-o", "UserKnownHostsFile=" + config["known_hosts"],
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=3",
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=30s",
        "-o", "ControlPath=" + os.environ["RUNTIME_DIRECTORY"] + "/ssh",
        "-o", "LogLevel=ERROR",
        "--", config["destination"],
    ]

    def query(command):
        return subprocess.run(
            [*ssh, command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            check=True, timeout=8,
        ).stdout

    with Server(("127.0.0.1", config["port"]), password, config["patterns"], query) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
