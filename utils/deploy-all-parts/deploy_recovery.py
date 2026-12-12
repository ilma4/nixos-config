import hashlib
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import sys
import tempfile

import deploy_config as cfg
import deploy_core as core
import deploy_keys as ssh_keys
import deploy_repo as repo


BUILDER = "msi-modern.local"
ISO_OUTPUT = "packages.x86_64-linux.bc250-recovery-iso"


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
    with tempfile.TemporaryDirectory(prefix="i4-recovery-") as tmp:
        iso = build_iso(Path(tmp), revision)
        repo.check_revision(revision)
        receiver = (core.ROOT / "utils" / "deploy-recovery-bc250.sh").read_text()
        with iso.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            size = os.fstat(stream.fileno()).st_size
            command = shlex.join(("sudo", "-n", "bash", "-c", receiver,
                                  "deploy-recovery-bc250", digest, str(size)))
            core.run(*core.STRICT_SSH, "--", cfg.BC250, command, stdin=stream)
        return f"{cfg.BC250}:{cfg.RECOVERY_PARTITION} (SHA-256 {digest})"


def live_recovery(job):
    receiver = (core.ROOT / "utils" / "deploy-recovery-bc250.sh").read_text()
    command = shlex.join(("sudo", "-n", "unshare", "--mount", "--propagation", "private",
                          "bash", "-c", receiver, "status-recovery-bc250"))
    version, boot, before = core.probe(*core.PROBE_SSH, "--", cfg.BC250, command, timeout=60).stdout.split("\n", 2)
    release = re.match(r"\d{2}\.\d{2}(?=\.|$)", version)
    if not release or boot not in ("match", "mismatch"):
        raise core.DeployError("unexpected recovery partition status")
    pending = []
    if release[0] != job.desired["release"]:
        pending.append(f"want {job.desired['release']}")
    if ssh_keys.key_fingerprint(ssh_keys.plain_keys(before)) != job.desired["keys"]:
        pending.append("SSH keys differ")
        keys = ssh_keys.public_keys()
        entries = list(ssh_keys.authorized_key_entries(before))
        missing = keys.keys() - {entry.key for entry in entries if not entry.options}
        print(ssh_keys.authorized_key_report(f"{cfg.BC250}:{cfg.RECOVERY_PARTITION}", keys, before, entries, missing), flush=True)
    if boot != "match":
        pending.append("boot entry or files differ")
    return ("pending" if pending else "deployed", "; ".join([version, *pending]))
