#!/usr/bin/python3
"""Single-use root-owned review broker in pacman's original network namespace."""
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys


def main():
    parent = int(sys.argv[1])
    path = Path("/run/bc250-codex") / (str(parent) + ".sock")
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen(1)
        server.settimeout(1800)
        try:
            client, _ = server.accept()
            with client:
                _, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != 0:
                    raise RuntimeError("review request must come from the root hook")
                with client.makefile("r") as request_stream:
                    request = json.loads(request_stream.readline(65537))
                targets = request["targets"]
                if not isinstance(targets, list) or not all(isinstance(name, str) and "\n" not in name for name in targets):
                    raise RuntimeError("invalid hook targets")
                # Worker validates targets against the recorded real transaction.
                with subprocess.Popen(
                    ["/usr/bin/python3", "/usr/local/libexec/bc250-codex/hook.py", "--worker", str(parent)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True) as worker:
                    worker.stdin.write("\n".join(targets) + "\n")
                    worker.stdin.close()
                    for line in worker.stdout:
                        client.sendall((json.dumps({"output": line}) + "\n").encode())
                    status = worker.wait()
                client.sendall((json.dumps({"exit_code": status}) + "\n").encode())
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
