"""Send Alertmanager notifications to a private, unencrypted Matrix room."""

import hashlib
import json
import os
import sqlite3
import ssl
import sys
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def digest(*values):
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def messages(alert):
    labels = alert["labels"]
    annotations = alert.get("annotations", {})
    title = labels.get("alertname", "Alert")
    heading = f"{alert['status'].upper()}: {title}"
    label_lines = [f"{key}={value}" for key, value in sorted(labels.items()) if key != "alertname"]
    details = [
        heading,
        *label_lines,
        *(annotations[key] for key in ("summary", "description", "runbook_url") if annotations.get(key)),
        f"Started: {alert['startsAt']}",
    ]
    if alert["status"] == "resolved":
        details.append(f"Resolved: {alert['endsAt']}")
    return "\n".join([heading, ", ".join(label_lines)]).strip()[:1000], "\n".join(details)[:8000]


class Bridge:
    def __init__(self, database, send, room):
        self.db = sqlite3.connect(database)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS threads ("
            "occurrence TEXT PRIMARY KEY, root TEXT NOT NULL, latest TEXT NOT NULL, body TEXT NOT NULL)"
        )
        self.send = send
        self.room = room

    def notify(self, alert):
        # A later firing of the same label set gets its own thread.
        key = digest(self.room, alert["fingerprint"], alert["startsAt"])
        heading, body = messages(alert)
        row = self.db.execute(
            "SELECT root, latest, body FROM threads WHERE occurrence = ?", (key,)
        ).fetchone()
        if row is None:
            # Reuse the transaction ID if Matrix accepted the event but we missed its response.
            root = latest = self.send(digest("root", key), {"msgtype": "m.text", "body": heading})
        else:
            root, latest, previous = row
            if body == previous:
                return
        # A Matrix thread exists only after its first reply. Post the details
        # there immediately, then keep updates and the resolution in that thread.
        content = {
            "msgtype": "m.text",
            "body": body,
            "m.relates_to": {
                "rel_type": "m.thread",
                "event_id": root,
                "is_falling_back": True,
                "m.in_reply_to": {"event_id": latest},
            },
        }
        latest = self.send(digest("reply", key, latest, body), content)
        with self.db:
            self.db.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?) "
                "ON CONFLICT(occurrence) DO UPDATE SET latest = excluded.latest, body = excluded.body",
                (key, root, latest, body),
            )


class Webhook(BaseHTTPRequestHandler):
    def __init__(self, *args, bridge, **kwargs):
        self.bridge = bridge
        super().__init__(*args, **kwargs)

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def do_POST(self):
        if self.path != "/alerts":
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4 * 1024 * 1024:
                self.send_error(413)
                return
            alerts = json.loads(self.rfile.read(size))["alerts"]
            if not isinstance(alerts, list):
                raise ValueError("alerts is not a list")
            for alert in alerts:
                if alert["status"] not in ("firing", "resolved"):
                    raise ValueError("unknown alert status")
                self.bridge.notify(alert)
        except (ValueError, KeyError, TypeError, AttributeError):
            self.send_error(400, "Invalid Alertmanager notification")
            return
        except (URLError, OSError, sqlite3.Error) as error:
            self.log_error("Delivery failed: %s", error)
            self.send_error(503, "Delivery failed; retry")
            return
        self.send_response(204)
        self.end_headers()


def main(homeserver, room, port, ca_file):
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (credentials / "matrix-token").read_text().strip()
    context = ssl.create_default_context(cafile=ca_file)
    endpoint = f"{homeserver}/_matrix/client/v3/rooms/{quote(room, safe='')}/send/m.room.message"

    def send(transaction, content):
        request = Request(
            f"{endpoint}/{transaction}",
            data=json.dumps(content).encode(),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="PUT",
        )
        try:
            with urlopen(request, context=context, timeout=10) as response:
                return json.load(response)["event_id"]
        except (ValueError, KeyError, TypeError) as error:
            raise OSError("Invalid Matrix send response") from error

    state = Path(os.environ["STATE_DIRECTORY"])
    bridge = Bridge(state / "threads.sqlite", send, room)
    with HTTPServer(("127.0.0.1", int(port)), partial(Webhook, bridge=bridge)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main(*sys.argv[1:])
