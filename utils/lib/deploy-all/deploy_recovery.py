import hashlib
import json
import os
from pathlib import Path
import shutil
import platform
import re
import shlex
import subprocess
import sys
import tempfile

import deploy_cache as storage
import deploy_config as cfg
import deploy_core as core
import deploy_keys as ssh_keys
import deploy_repo as repo


BUILDER = "msi-modern.local"
ISO_OUTPUT = "packages.x86_64-linux.bc250-recovery-iso"


def receiver_header(receiver):
    # The receiver is the first line of stdin, JSON-encoded; any payload
    # (the ISO image) follows it verbatim.
    return json.dumps(receiver) + "\n"


def receiver_command(mode, header_size, *args):
    # Dropbear rejects SSH commands over 9000 bytes and the receiver is
    # ~15 KiB, so it must not ride in the command string. Read the exact
    # JSON header byte length in chunks -- avoiding buffered reads that
    # could swallow a following binary payload -- and exec bash with $0
    # set to the mode, as before.
    bootstrap = "\n".join([
        "import json, os, subprocess, sys",
        "n, buf = int(sys.argv[1]), bytearray()",
        "while len(buf) < n:",
        "    chunk = os.read(0, min(65536, n - len(buf)))",
        "    if not chunk:",
        "        raise SystemExit('truncated receiver header')",
        "    buf.extend(chunk)",
        "sys.exit(subprocess.call(['bash', '-c', json.loads(buf.decode()),"
        " sys.argv[2], *sys.argv[3:]]))",
    ])
    return shlex.join(("sudo", "-n", "unshare", "--mount", "--propagation", "private",
                       "/usr/bin/python", "-I", "-c", bootstrap,
                       str(header_size), f"{mode}-recovery-bc250", *args))


def recovery_release(revision, shared=None):
    return core.cached(shared, ("recovery_release", revision), lambda: _recovery_release(revision))


def _recovery_release(revision):
    cached = storage.load_recovery_release(revision)
    if cached is not None:
        return cached
    with repo.flake_ref(revision) as flake:
        release = core.output("nix", "eval", "--no-update-lock-file", "--raw",
                              f"{flake}#nixosConfigurations.bc250-recovery.config.system.nixos.release")
    if not re.fullmatch(r"\d{2}\.\d{2}", release):
        raise core.DeployError(f"Unexpected NixOS release: {release!r}")
    storage.save_recovery_release(revision, release)
    return release


def build_iso(workdir, revision):
    link = workdir / "result"
    if platform.system() == "Darwin":
        # Evaluate the Git flake here; send its derivation rather than asking
        # the builder to re-evaluate an archive without Git revision metadata.
        with repo.flake_ref(revision) as flake:
            drv = core.output("nix", "eval", "--no-update-lock-file", "--raw", f"{flake}#{ISO_OUTPUT}.drvPath")
        core.run("nix", "copy", "--to", f"ssh://{BUILDER}", drv)
        tmp = core.output(*core.STRICT_SSH, BUILDER, "mktemp -d /tmp/i4-recovery.XXXXXXXX")
        if not re.fullmatch(r"/tmp/i4-recovery\.[a-zA-Z0-9]+", tmp):
            raise core.DeployError("Unexpected temporary directory on the ISO build host.")
        try:
            build = ("nix", "build", f"{drv}^out",
                     "--out-link", tmp + "/result", "--max-jobs", "2", "--cores", "4")
            core.run(*core.STRICT_SSH, BUILDER, shlex.join(build))
            core.run("scp", "-o", "StrictHostKeyChecking=yes", f"{BUILDER}:{tmp}/result/iso/*.iso",
                     str(workdir))
        finally:
            try:
                core.run(*core.STRICT_SSH, BUILDER, f"rm -rf -- {tmp}")
            except (OSError, subprocess.CalledProcessError) as error:
                print(f"Could not clean ISO staging on {BUILDER}: {error}", file=sys.stderr)
        images = list(workdir.glob("*.iso"))
    else:
        with repo.flake_ref(revision) as flake:
            core.run("nix", "build", "--no-update-lock-file", f"{flake}#{ISO_OUTPUT}", "--out-link", str(link))
        images = list((link / "iso").glob("*.iso"))
    if len(images) != 1 or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*\.iso", images[0].name):
        raise core.DeployError("Expected exactly one ISO with a safe filename.")
    return images[0]


def deploy_recovery(revision):
    repo.check_revision(revision)
    receiver = (core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh").read_text()
    header = receiver_header(receiver)
    header_bytes = header.encode()
    pin = core.output("nix", "eval", "--raw", "--file", str(core.ROOT / "constants.nix"),
                      "bc250.recovery-ssh", "--apply", 'r: r.host-public-key or ""')
    prepare = receiver_command("prepare", len(header_bytes), core.sha256(pin.encode()))
    # Stream diagnostics so a new public key is visible even on failure.
    try:
        core.run(*core.STRICT_SSH, "--", cfg.BC250, prepare, input=header)
    except subprocess.CalledProcessError as error:
        if core.target_unavailable(error):
            raise
        raise core.DeployError("BC250 recovery SSH preflight failed; see job output.") from error
    with tempfile.TemporaryDirectory(prefix="i4-recovery-") as tmp:
        iso = build_iso(Path(tmp), revision)
        repo.check_revision(revision)
        with iso.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            size = os.fstat(stream.fileno()).st_size
            stream.seek(0)
            # Prefix the receiver header, then stream the ISO behind it.
            with tempfile.TemporaryFile() as upload:
                upload.write(header_bytes)
                shutil.copyfileobj(stream, upload)
                upload.seek(0)
                command = receiver_command("deploy", len(header_bytes), digest, str(size))
                core.run(*core.STRICT_SSH, "--", cfg.BC250, command, stdin=upload)
        return f"{cfg.BC250}:{cfg.RECOVERY_PARTITION} (SHA-256 {digest})"


def live_recovery(job, shared=None):
    receiver = (core.ROOT / "utils" / "lib" / "deploy-all" / "deploy-recovery-bc250.sh").read_text()
    header = receiver_header(receiver)
    command = receiver_command("status", len(header.encode()))
    result = core.probe(*core.PROBE_SSH, "--", cfg.BC250, command,
                        input=header, timeout=60)
    version, boot, before = result.stdout.split("\n", 2)
    release = re.match(r"\d{2}\.\d{2}(?=\.|$)", version)
    if not release or boot not in ("match", "mismatch"):
        raise core.DeployError("unexpected recovery partition status")
    pending = []
    if release[0] != job.desired["release"]:
        pending.append(f"want {job.desired['release']}")
    if ssh_keys.key_fingerprint(ssh_keys.plain_keys(before)) != job.desired["keys"]:
        pending.append("SSH keys differ")
        keys = ssh_keys.public_keys(shared=shared)
        entries = list(ssh_keys.authorized_key_entries(before))
        missing = keys.keys() - {entry.key for entry in entries if not entry.options}
        # Recovery keys are plain main keys: no protected/service updates.
        print(ssh_keys.authorized_key_report(f"{cfg.BC250}:{cfg.RECOVERY_PARTITION}", keys, before, entries, missing, {}, {}), flush=True)
    if boot != "match":
        pending.append("boot entry or files differ")
    return ("pending" if pending else "deployed", "; ".join([version, *pending]))
