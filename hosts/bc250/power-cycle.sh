#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || ( $1 != --status && $1 != --yes ) ]]; then
  echo "Usage: $0 --status | --yes" >&2
  echo "WARNING: --yes cuts BC250's power without shutting it down." >&2
  exit 2
fi

# Run the entire cycle on the NAS so losing the client connection doesn't
# interrupt the delay or leave the socket off. Use the same HA-MCP as ha-pi.
exec ssh -T nas "python3 - $1" <<'PY'
import fcntl
import json
import signal
import sys
import time
import urllib.request
from pathlib import Path

socket = "switch.0xa4c1388eed2da327"
url = "http://127.0.0.1:9584/mcp"


def call(name, **args):
    params = {"name": name, "arguments": {"entity_id": socket, **args}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        if response.headers.get_content_type() == "application/json":
            reply = json.load(response)
        else:
            reply = next(json.loads(line[5:]) for line in response if line.startswith(b"data:"))
    if "error" in reply or reply["result"].get("isError"):
        raise RuntimeError(reply.get("error") or reply["result"]["content"])
    return reply["result"]


def state():
    data = call("ha_get_state")["structuredContent"]["data"]
    if data["entity_id"] != socket:
        raise RuntimeError("Unexpected socket returned by Home Assistant")
    return data["state"]


def switch(target):
    call("ha_call_service", domain="switch", service="turn_" + target)
    for _ in range(10):
        if state() == target:
            print(f"BC250 socket: {target}", flush=True)
            return
        time.sleep(1)
    raise RuntimeError(f"Socket did not report {target}")


if sys.argv[1] == "--status":
    print(f"BC250 socket: {state()}")
    sys.exit(0)

lock = (Path.home() / ".bc250-power-cycle.lock").open("a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("Another BC250 power cycle is running")

if state() != "on":
    sys.exit("BC250 socket is not on; refusing to cycle it")
print("Cutting BC250 power in 5 seconds...", flush=True)
time.sleep(5)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
try:
    switch("off")
finally:
    # Even a timed-out off request may have reached the plug.
    time.sleep(5)
    switch("on")
PY
