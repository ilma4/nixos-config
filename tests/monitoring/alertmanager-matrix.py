#!/usr/bin/env python3
import runpy
import tempfile
import unittest
from pathlib import Path
from urllib.error import URLError


Bridge = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "hosts/nas/prometheus/matrix-webhook.py")
)["Bridge"]


class BridgeTest(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.database = Path(state.name) / "threads.sqlite"
        self.events = {}
        self.bridge = Bridge(self.database, self.send, "!alerts")
        self.alert = {
            "status": "firing",
            "fingerprint": "up",
            "labels": {"alertname": "TargetDown", "host": "nas"},
            "annotations": {"summary": "Target is down"},
            "startsAt": "2026-01-01T00:00:00Z",
            "endsAt": "2026-01-01T00:05:00Z",
        }

    def send(self, txn, content):
        event = f"$event{len(self.events) + 1}"
        return self.events.setdefault(txn, (event, content))[0]

    def test_separate_occurrences_and_resolution_after_restart(self):
        self.bridge.notify(self.alert)
        self.bridge.notify(self.alert)
        self.assertEqual(len(self.events), 2)

        self.bridge.db.close()
        restarted = Bridge(self.database, self.send, "!alerts")
        restarted.notify({**self.alert, "annotations": {"summary": "Still down"}})
        restarted.notify({**self.alert, "status": "resolved"})
        restarted.notify({**self.alert, "startsAt": "2026-01-02T00:00:00Z"})
        restarted.db.close()

        root, details, update, resolution, next_root, next_details = [
            content for _, content in self.events.values()
        ]
        self.assertNotIn("m.relates_to", root)
        self.assertEqual(details["m.relates_to"]["event_id"], "$event1")
        self.assertEqual(update["m.relates_to"]["event_id"], "$event1")
        self.assertEqual(resolution["m.relates_to"]["rel_type"], "m.thread")
        self.assertEqual(resolution["m.relates_to"]["event_id"], "$event1")
        self.assertEqual(resolution["m.relates_to"]["m.in_reply_to"]["event_id"], "$event3")
        self.assertTrue(resolution["body"].startswith("RESOLVED:"))
        self.assertNotIn("m.relates_to", next_root)
        self.assertEqual(next_details["m.relates_to"]["event_id"], "$event5")

    def test_replacement_room_gets_its_own_thread(self):
        self.bridge.notify(self.alert)
        replacement = Bridge(self.database, self.send, "!new-alerts")
        replacement.notify(self.alert)
        replacement.db.close()

        self.assertEqual(len(self.events), 4)
        _, _, (new_root, _), (_, details) = self.events.values()
        self.assertEqual(details["m.relates_to"]["event_id"], new_root)

    def test_lost_matrix_response_retries_same_transaction(self):
        def drop_response(txn, content):
            self.send(txn, content)
            raise URLError("response lost")

        self.bridge.send = drop_response
        with self.assertRaises(URLError):
            self.bridge.notify(self.alert)

        self.bridge.send = self.send
        self.bridge.notify({**self.alert, "annotations": {"summary": "Retry content differed"}})
        self.assertEqual(len(self.events), 2)


if __name__ == "__main__":
    unittest.main()
