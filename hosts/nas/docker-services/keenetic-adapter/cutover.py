"""Move the existing HA config entry without changing its ID or tracker entities."""

import json
import os
from pathlib import Path
import sys
import tempfile


def save_entries(path, document):
    original = path.stat()
    fd, tmp = tempfile.mkstemp(prefix=".keenetic-cutover-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchown(stream.fileno(), original.st_uid, original.st_gid)
            json.dump(document, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def main():
    entries, password, router, port, action = sys.argv[1:]
    entries = Path(entries)
    rollback = entries.with_name(".keenetic-telnet-rollback.json")
    document = json.loads(entries.read_text())
    port = int(port)
    candidates = [
        entry for entry in document["data"]["entries"]
        if entry["domain"] == "keenetic_ndms2"
    ]
    if action == "enable":
        matches = [
            entry for entry in candidates
            if entry["data"]["host"] == router and entry["data"]["port"] == 23
        ]
        if len(matches) != 1 or rollback.exists():
            sys.exit("Expected exactly one router Telnet entry and no pending rollback.")
        entry = matches[0]
        if entry.get("unique_id") is not None:
            sys.exit("This entry is linked to discovery; it needs a manual migration.")
        credential = Path(password).read_text().strip()
        if not credential:
            sys.exit("The adapter password is empty.")
        with rollback.open("x", encoding="utf-8") as stream:
            json.dump({"entry_id": entry["entry_id"], "data": entry["data"]}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        entry["data"].update(
            host="127.0.0.1", port=port, username="home-assistant", password=credential
        )
    elif action == "rollback":
        old = json.loads(rollback.read_text())
        matches = [
            entry for entry in candidates
            if entry["entry_id"] == old["entry_id"]
            and entry["data"]["host"] == "127.0.0.1" and entry["data"]["port"] == port
        ]
        if len(matches) != 1:
            sys.exit("Expected the same config entry still pointed at the local adapter.")
        matches[0]["data"] = old["data"]
    else:
        sys.exit("Expected enable or rollback.")
    save_entries(entries, document)
    if action == "rollback":
        rollback.unlink()
    print("Keenetic config entry updated. Start Home Assistant to apply it.")


if __name__ == "__main__":
    os.umask(0o077)
    main()
