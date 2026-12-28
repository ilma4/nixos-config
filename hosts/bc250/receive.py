"""One-shot SSH receiver for BC250 files and packages. No remote checkout needed."""

import base64
import hashlib
import json
import os
from pathlib import Path
import grp
import pwd
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile


BUILDS = {
    "keep.rs": ("usr/local/libexec/bc250-hibernate", ("--edition=2024", "-O")),
    "transaction.rs": ("usr/local/lib/bc250-codex/transaction.so",
                       ("--edition=2021", "--crate-type=cdylib", "-C", "opt-level=2")),
}
SYSTEM_STATE = "var/lib/i4-deploy/bc250"
HOME_STATE = ".local/state/bc250-deploy"
BUILDER = "ilma4"
RUSTUP = "/usr/bin/rustup"
RUST_TOOLCHAIN = "1.100.1"
TT_GOVERNOR = "cyan-skillfish-governor.service"
TT_ENABLEMENT = f"etc/systemd/system/default.target.wants/{TT_GOVERNOR}"
TT_VENDOR_UNIT = f"/usr/lib/systemd/system/{TT_GOVERNOR}"
SYSTEMCTL = "/usr/bin/systemctl"
PACMAN = "/usr/local/bin/pacman"
PACKAGES = {"wlroots0.20-shared-blend", "gamescope-dmabuf-extent", "winewayland-solid-window"}
# Q36 Muse Glimmer 1.5 inference server (upstream source downloaded from GitHub at deploy time,
# BC-250 Vulkan build). Recommended pair from q36's download_model.sh: glimmer15 (IQ3_XXS) +
# muse-dflash2 (DFlash2 Q2-600M).
# The upstream source is not vendored. On rebuild, receive.py verifies the
# pinned GitHub tarball and applies the socket activation/idle exit patch.
Q36_REPO = "Ninnix/q36"
Q36_REVISION = "a18f173842c6f807b3256ddc313ffebba5e69617"
Q36_SOURCE_URL = f"https://github.com/{Q36_REPO}/archive/{Q36_REVISION}.tar.gz"
Q36_SOURCE_SIZE = 4631215
Q36_SOURCE_SHA256 = "ca4b93754e492fd5d73f7024056a1a7c5a1e760483bfbe633ef43a87bfec0a58"
Q36_INSTALL = "usr/local/lib/q36"
Q36_STAMP = f"{SYSTEM_STATE}/q36.sha256"
Q36_MANIFEST = f"{SYSTEM_STATE}/q36-artifacts.txt"
Q36_MAKE = ("-B", "q36-server", "VULKAN_CFLAGS=-DQ36_VULKAN_REQUIRE_BC250")
Q36_MODEL_DIR = "var/lib/q36/models"
Q36_USER = "q36"
Q36_ENABLEMENT = "etc/systemd/system/multi-user.target.wants/q36-muse.service"
# Only q36-muse.socket is enabled at boot. Remove any legacy link that
# directly starts the model service (managed files are not otherwise pruned).
DISABLED_ENABLEMENTS = (Q36_ENABLEMENT,)
Q36_MODELS = (
    {
        "name": "Muse-Glimmer-1.5-30B-UD-IQ3_XXS.gguf",
        "url": "https://huggingface.co/unsloth/Muse-Glimmer-1.5-30B-GGUF/resolve/main/Muse-Glimmer-1.5-30B-UD-IQ3_XXS.gguf",
        "size": 13124419872,
        "sha256": "918bf98a2073289dae48e07bfcd3de764140a68ae1fda41e472cc99328ad4de1",
    },
    {
        "name": "Muse-Glimmer-1.5-30B-DFlash2-Q2-600M.gguf",
        "url": "https://huggingface.co/Ninnix96/Muse-Glimmer-1.5-30B-DFlash2-GGUF/resolve/main/Muse-Glimmer-1.5-30B-DFlash2-Q2-600M.gguf",
        "size": 596810112,
        "sha256": "f74d02d90ab892954f92b9aa76715c256cf0886e8dba617a7bf04e0af0a6120e",
    },
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def metadata(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def destination(root, name):
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe path: {name!r}")
    path = root
    for part in parts[:-1]:
        path /= part
        if (info := metadata(path)) is not None:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"not a real directory: {path}")
            if root == Path("/") and (info.st_uid != 0 or info.st_mode & 0o022):
                raise ValueError(f"unsafe system directory: {path}")
    return path / parts[-1]


def owned(info):
    return (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid())


def read_current(path, mode):
    info = metadata(path)
    if (info is not None and stat.S_ISREG(info.st_mode)
            and owned(info) and stat.S_IMODE(info.st_mode) == mode):
        return path.read_bytes()
    return None


def changed(path, value):
    info = metadata(path)
    if info is not None and not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        raise ValueError(f"refusing to replace non-file: {path}")
    if isinstance(value, str):
        return not (info and stat.S_ISLNK(info.st_mode) and owned(info) and os.readlink(path) == value)
    data, mode = value
    return read_current(path, mode) != data


def payload_files(root, scope, files):
    prefixes = ("etc/", "usr/local/") if scope == "system" else (".config/", ".local/")
    result = {}
    generated = {path for path, _ in BUILDS.values()} if scope == "system" else set()
    for name, spec in files.items():
        if name in DISABLED_ENABLEMENTS:
            raise ValueError(f"autostart is disabled for {name}")
        if not name.startswith(prefixes) or name in generated or name.startswith(HOME_STATE + "/"):
            raise ValueError(f"path outside the managed {scope} tree: {name!r}")
        path = destination(root, name)
        if set(spec) == {"link"} and isinstance(spec["link"], str):
            if name == "etc/pacman.conf":
                raise ValueError("pacman.conf must be a regular file")
            value = spec["link"]
        else:
            mode = spec["mode"]
            if mode not in (0o600, 0o644, 0o755):
                raise ValueError(f"unsupported mode for {path}")
            value = (base64.b64decode(spec["data"], validate=True), mode)
        if changed(path, value):
            result[path] = value
    return result


def plan_builds(root, sources):
    if sources.keys() != BUILDS.keys():
        raise ValueError("expected both BC250 Rust helper sources")
    pending = []
    for name, encoded in sources.items():
        data = base64.b64decode(encoded, validate=True)
        output, flags = BUILDS[name]
        binary = destination(root, output)
        stamp = destination(root, f"{SYSTEM_STATE}/{name}.sha256")
        key = sha256(repr((RUST_TOOLCHAIN, flags)).encode() + b"\0" + data)
        current = read_current(binary, 0o755)
        if current is None or read_current(stamp, 0o644) != build_stamp(key, current):
            pending.append((name, data, flags, binary, stamp, key))
    return pending


def build_stamp(key, binary):
    return f"{key} {sha256(binary)}\n".encode()


def compile_helpers(stage, builds):
    if not builds:
        return {}
    builder = pwd.getpwnam(BUILDER)
    home = Path(builder.pw_dir)
    rustup_home = home / HOME_STATE / "rustup"
    env = {"HOME": str(home), "USER": BUILDER, "LOGNAME": BUILDER,
           "RUSTUP_HOME": str(rustup_home), "PATH": "/usr/bin"}
    stage.chmod(0o755)
    output = stage / "output"
    output.mkdir(mode=0o700)
    os.chown(output, builder.pw_uid, builder.pw_gid)
    build_user = dict(user=builder.pw_uid, group=builder.pw_gid, extra_groups=[],
                      env=env, cwd=stage, check=True)
    try:
        subprocess.run([RUSTUP, "toolchain", "install", RUST_TOOLCHAIN, "--profile", "minimal",
                        "--no-update", "--no-self-update"],
                       **build_user, stdout=sys.stderr)
    except FileNotFoundError as error:
        raise ValueError(f"{RUSTUP} is missing; install the CachyOS rustup package") from error
    result = {}
    for name, source, flags, binary, stamp, key in builds:
        source_path = stage / name
        source_path.write_bytes(source)
        source_path.chmod(0o644)
        artifact = output / binary.name
        subprocess.run([RUSTUP, "run", RUST_TOOLCHAIN, "rustc", *flags,
                        "-D", "warnings", "-o", str(artifact), name],
                       **build_user, stdout=sys.stderr)
        # Read under the builder's uid too: the output directory is user-writable.
        data = subprocess.run(["/usr/bin/cat", "--", str(artifact)],
                              **build_user, stdout=subprocess.PIPE).stdout
        for path, value in ((binary, (data, 0o755)), (stamp, (build_stamp(key, data), 0o644))):
            if changed(path, value):
                result[path] = value
    return result


def replace(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".bc250-", dir=path.parent) as tmp:
        staged = Path(tmp) / "new"
        if isinstance(value, str):
            staged.symlink_to(value)
        else:
            data, mode = value
            staged.write_bytes(data)
            staged.chmod(mode)
        staged.replace(path)


def package_identity(*args):
    return subprocess.check_output(["/usr/bin/pacman", *args], text=True, stderr=subprocess.PIPE).strip()


def plan_packages(root, packages):
    if packages.keys() != PACKAGES:
        raise ValueError("expected all BC250 graphics packages")
    # Load the local package database once. pacman still prints installed
    # targets to stdout when an absent target makes the query exit nonzero.
    result = subprocess.run(["/usr/bin/pacman", "-Q", *sorted(packages)],
                            text=True, capture_output=True)
    identities = {line.partition(" ")[0]: line for line in result.stdout.splitlines()}
    pending = {}
    for name, files in packages.items():
        if "PKGBUILD" not in files or any(Path(f).name != f or f in ("", "..") for f in files):
            raise ValueError(f"invalid build inputs for {name}")
        stamp = destination(root, f"{SYSTEM_STATE}/{name}.sha256")
        key = sha256(json.dumps(files, sort_keys=True).encode())
        installed = identities.get(name)
        if not installed or read_current(stamp, 0o644) != build_stamp(key, installed.encode()):
            pending[name] = (files, stamp, key)
    return pending


def build_package(stage, name, files):
    builder = pwd.getpwnam(BUILDER)
    work = stage / name
    work.mkdir(mode=0o700)
    for filename, encoded in files.items():
        path = work / filename
        path.write_bytes(base64.b64decode(encoded, validate=True))
        path.chmod(0o644)
    os.chown(work, builder.pw_uid, builder.pw_gid)
    # Isolate makepkg from personal configuration and old build outputs.
    user = dict(user=builder.pw_uid, group=builder.pw_gid, extra_groups=[], cwd=work,
                env={"HOME": str(work), "USER": BUILDER, "LOGNAME": BUILDER,
                     "PATH": "/usr/bin", "PACMAN": PACMAN}, check=True)
    subprocess.run(["/usr/bin/makepkg", "--syncdeps", "--noconfirm"],
                   **user, stdout=sys.stderr)
    # Copy out as the builder, then inspect and install the same root-owned bytes.
    outputs = list(work.glob(f"{name}-[0-9]*.pkg.tar.zst"))
    if len(outputs) != 1:
        raise ValueError(f"expected a single package archive for {name}")
    archive = stage / outputs[0].name
    with archive.open("wb") as output:
        subprocess.run(["/usr/bin/cat", "--", str(outputs[0])], **user, stdout=output)
    identity = package_identity("-Qp", str(archive))
    if not identity.startswith(name + " "):
        raise ValueError(f"expected {name}, built {identity}")
    return archive, identity


def install_packages(pending):
    if not pending:
        return []
    with tempfile.TemporaryDirectory(prefix="bc250-pkgs-", dir="/var/tmp") as tmp:
        stage = Path(tmp)
        stage.chmod(0o755)
        built = {name: build_package(stage, name, files)
                 for name, (files, _, _) in pending.items()}
        # ALPM_QUESTION_CONFLICT_PKG: replace the stock providers in one transaction.
        subprocess.run([PACMAN, "-U", "--noconfirm", "--ask=4",
                        *(str(path) for path, _ in built.values())], check=True, stdout=sys.stderr)
        for name, (_, identity) in built.items():
            if package_identity("-Q", name) != identity:
                raise ValueError(f"pacman did not install {identity}")
        for name, (_, identity) in built.items():
            _, stamp, key = pending[name]
            replace(stamp, (build_stamp(key, identity.encode()), 0o644))
    return list(built)


def save_backup(state, root, changes):
    state.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="backup-", dir=state))
    for path in changes:
        info = metadata(path)
        if info is not None:
            saved = backup / path.relative_to(root)
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, saved, follow_symlinks=False)
            if root == Path("/"):
                os.chown(saved, info.st_uid, info.st_gid, follow_symlinks=False)
    # This includes new destinations, which have no previous file in the backup.
    (backup / "paths.json").write_text(json.dumps([str(p) for p in changes], indent=2) + "\n")
    return backup


def install_order(path):
    # Put helper programs in place before their hooks; enablement links follow units.
    name = str(path)
    if name.startswith("/etc/pacman"):
        return 2
    if ".wants/" in name:
        return 1
    return 0


def manages_tt_governor(scope, files):
    return scope == "system" and files.get(TT_ENABLEMENT) == {"link": TT_VENDOR_UNIT}


def service_active(unit):
    result = subprocess.run([SYSTEMCTL, "is-active", "--quiet", unit], stdout=sys.stderr)
    if result.returncode in (3, 4):  # Inactive or unknown unit.
        return False
    result.check_returncode()
    return True


def planned_removals(root, scope):
    if scope != "system":
        return []
    removals = []
    for name in DISABLED_ENABLEMENTS:
        path = destination(root, name)
        if (info := metadata(path)) is not None:
            if not (stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(f"refusing to remove non-file: {path}")
            removals.append(path)
    return removals


def inactive_services(start_tt):
    # q36 runs on demand; the boot-enabled socket can wait for the next boot.
    return [TT_GOVERNOR] if start_tt and not service_active(TT_GOVERNOR) else []


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def q36_key(idle_patch):
    pin = {"repo": Q36_REPO, "revision": Q36_REVISION, "url": Q36_SOURCE_URL,
           "size": Q36_SOURCE_SIZE, "sha256": Q36_SOURCE_SHA256, "idle_patch": sha256(idle_patch)}
    return sha256(json.dumps(pin, sort_keys=True).encode() + b"\0" + " ".join(Q36_MAKE).encode())


def q36_model_ready(root, model):
    # Plain paths: /var/lib/q36 is q36-owned, so destination()'s root-owned
    # parent guard (for payload files) does not apply here.
    path = Path("/") / Q36_MODEL_DIR / model["name"]
    stamp = Path("/") / SYSTEM_STATE / "q36-models" / (model["name"] + ".sha256")
    info = metadata(path)
    return (info is not None and stat.S_ISREG(info.st_mode) and info.st_size == model["size"]
            and read_current(stamp, 0o644) == (model["sha256"] + "\n").encode())


def q36_plan(root, idle_patch):
    """Return (key, build_pending, models_pending, user_pending) for the q36 server.

    The source tarball is downloaded only when build_pending is set, so a
    check never touches the network for q36.
    """
    key = q36_key(idle_patch)
    build_pending = read_current(destination(root, Q36_STAMP), 0o644) != (key + "\n").encode()
    if not build_pending:
        try:
            manifest = destination(root, Q36_MANIFEST).read_text().splitlines()
        except OSError:
            manifest = []
        build_pending = not manifest
        for line in manifest:
            digest, _, rel = line.partition("  ")
            path = destination(root, rel) if rel.startswith(Q36_INSTALL + "/") else None
            if path is None or metadata(path) is None or not stat.S_ISREG(metadata(path).st_mode) or file_sha256(path) != digest:
                build_pending = True
                break
    try:
        pwd.getpwnam(Q36_USER)
        user_pending = False
    except KeyError:
        user_pending = True
    return key, build_pending, any(not q36_model_ready(root, model) for model in Q36_MODELS), user_pending


def download_q36_source(stage):
    """Download the pinned q36 tarball from GitHub and verify size + SHA-256."""
    archive = stage / "q36.tar.gz"
    subprocess.run(["/usr/bin/curl", "-fL", "--retry", "5", "--retry-delay", "5",
                    "-o", str(archive), Q36_SOURCE_URL], check=True, stdout=sys.stderr)
    if (metadata(archive) is None or metadata(archive).st_size != Q36_SOURCE_SIZE
            or file_sha256(archive) != Q36_SOURCE_SHA256):
        archive.unlink(missing_ok=True)
        raise ValueError("downloaded q36 source failed size/SHA-256 verification")
    return archive


def extract_q36_source(archive, src):
    """Extract the pinned q36 tarball, stripping its single top-level directory."""
    top = f"q36-{Q36_REVISION}"
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle.getmembers():
            if member.name in (top, top + "/"):
                continue  # The top directory itself; src already exists.
            parts = member.name.split("/")
            if len(parts) < 2 or parts[0] != top:
                raise ValueError(f"unexpected q36 source archive entry: {member.name!r}")
            rel = parts[1:]
            if any(part in ("", ".", "..") for part in rel):
                raise ValueError(f"unsafe q36 source archive entry: {member.name!r}")
            path = src.joinpath(*rel)
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
                path.chmod(0o755)
            elif member.isfile():
                handle = bundle.extractfile(member)
                if handle is None:
                    raise ValueError(f"cannot read q36 source archive entry: {member.name!r}")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(handle.read())
                path.chmod(0o755 if member.mode & 0o111 else 0o644)
            else:
                raise ValueError(f"unsupported q36 source archive entry: {member.name!r}")
    if not (src / "glslc").is_file() or not (src / "Makefile").is_file():
        raise ValueError("downloaded q36 source is missing glslc or Makefile")
    (src / "glslc").chmod(0o755)


def build_q36(stage, idle_patch):
    """Download, extract, and build q36-server as ilma4; return ({install path: (data, mode)}, manifest bytes)."""
    builder = pwd.getpwnam(BUILDER)
    stage.chmod(0o755)  # The builder must traverse into the stage to read and write the source tree.
    src = stage / "q36-src"
    src.mkdir(mode=0o700)
    extract_q36_source(download_q36_source(stage), src)
    subprocess.run(["/usr/bin/chown", "-R", f"{builder.pw_uid}:{builder.pw_gid}", str(src)], check=True, stdout=sys.stderr)
    user = dict(user=builder.pw_uid, group=builder.pw_gid, extra_groups=[], cwd=src,
                env={"HOME": str(src), "USER": BUILDER, "LOGNAME": BUILDER, "PATH": "/usr/bin"}, check=True)
    subprocess.run(["/usr/bin/patch", "--batch", "--forward", "--fuzz=0", "-p1"],
                   input=idle_patch, **user, stdout=sys.stderr)
    subprocess.run(["/usr/bin/make", *Q36_MAKE, f"-j{os.cpu_count() or 1}"], **user, stdout=sys.stderr)
    rels = ["q36-server"] + sorted(p.relative_to(src).as_posix() for p in (src / "vulkan").glob("*.spv"))
    artifacts = {}
    for rel in rels:
        data = subprocess.run(["/usr/bin/cat", "--", str(src / rel)], **user, stdout=subprocess.PIPE).stdout
        artifacts[f"{Q36_INSTALL}/{rel}"] = (data, 0o755 if rel == "q36-server" else 0o644)
    manifest = "".join(f"{sha256(data)}  {rel}\n" for rel, (data, _) in sorted(artifacts.items())).encode()
    return artifacts, manifest


def ensure_q36_user_and_dirs():
    try:
        grp.getgrnam(Q36_USER)
    except KeyError:
        subprocess.run(["/usr/bin/groupadd", "-r", Q36_USER], check=True, stdout=sys.stderr)
    try:
        pwd.getpwnam(Q36_USER)
    except KeyError:
        subprocess.run(["/usr/bin/useradd", "-r", "-g", Q36_USER, "-d", "/var/lib/q36",
                        "-s", "/usr/sbin/nologin", "-M", Q36_USER], check=True, stdout=sys.stderr)
    entry = pwd.getpwnam(Q36_USER)
    for rel, (uid, gid, mode) in (
            ("/var/lib/q36", (entry.pw_uid, entry.pw_gid, 0o750)),
            ("/var/lib/q36/models", (0, entry.pw_gid, 0o750)),
            ("/var/lib/q36/kv", (entry.pw_uid, entry.pw_gid, 0o750))):
        path = Path(rel)
        path.mkdir(parents=True, exist_ok=True)
        os.chown(path, uid, gid)
        path.chmod(mode)


def download_q36_models(root):
    """Download missing/wrong q36 models and verify size + SHA-256 before installing."""
    ensure_q36_user_and_dirs()
    entry = pwd.getpwnam(Q36_USER)
    for model in Q36_MODELS:
        final = Path("/") / Q36_MODEL_DIR / model["name"]
        stamp = Path("/") / SYSTEM_STATE / "q36-models" / (model["name"] + ".sha256")
        if q36_model_ready(root, model):
            continue
        info = metadata(final)
        if info is None or info.st_size != model["size"] or file_sha256(final) != model["sha256"]:
            partial = final.with_name(final.name + ".part")
            command = ["/usr/bin/curl", "-fL", "--retry", "5", "--retry-delay", "5"]
            if (info := metadata(partial)) is not None and info.st_size < model["size"]:
                command += ["-C", "-"]
            subprocess.run([*command, "-o", str(partial), model["url"]], check=True, stdout=sys.stderr)
            if metadata(partial).st_size != model["size"] or file_sha256(partial) != model["sha256"]:
                partial.unlink(missing_ok=True)
                raise ValueError(f"downloaded {model['name']} failed size/SHA-256 verification")
            partial.replace(final)
        final.chmod(0o644)
        os.chown(final, 0, entry.pw_gid)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        replace(stamp, ((model["sha256"] + "\n").encode(), 0o644))


def apply(root, scope, changes, builds, *, start_tt=False, q36=None, idle_patch=None, removals=()):
    system = scope == "system"
    state = destination(root, (SYSTEM_STATE if system else HOME_STATE) + "/backup").parent
    if system and Path("/var/lib/pacman/db.lck").exists():
        raise ValueError("pacman is busy; retry after the package transaction finishes")
    with tempfile.TemporaryDirectory(prefix="bc250-stage-") as tmp:
        stage = Path(tmp)
        if system and (conf := changes.get(Path("/etc/pacman.conf"))) is not None:
            (stage / "pacman.conf").write_bytes(conf[0])
            subprocess.run(["/usr/bin/pacman-conf", "--config", str(stage / "pacman.conf"),
                            "--repo-list"], check=True, stdout=subprocess.DEVNULL)
        changes.update(compile_helpers(stage, builds))
        if q36 is not None and q36[1]:  # build_pending
            artifacts, manifest = build_q36(stage, idle_patch)
            for rel, value in artifacts.items():
                path = destination(root, rel)
                if changed(path, value):
                    changes[path] = value
            for rel, value in ((Q36_STAMP, ((q36[0] + "\n").encode(), 0o644)),
                               (Q36_MANIFEST, (manifest, 0o644))):
                path = destination(root, rel)
                if changed(path, value):
                    changes[path] = value
    backup = save_backup(state, root, {**changes, **dict.fromkeys(removals)}) if changes or removals else None
    try:
        for path in sorted(changes, key=install_order):
            replace(path, changes[path])
        removed = []
        for path in removals:
            if (info := metadata(path)) is not None and (stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode)):
                path.unlink()
                removed.append(path)
        runtime = Path(f"/run/user/{os.getuid()}")
        if system or (runtime / "bus").exists():
            command = [SYSTEMCTL]
            if not system:
                os.environ.setdefault("XDG_RUNTIME_DIR", str(runtime))
                command.append("--user")
            subprocess.run([*command, "daemon-reload"], check=True, stdout=sys.stderr)
        if system and start_tt and not service_active(TT_GOVERNOR):
            subprocess.run([SYSTEMCTL, "start", TT_GOVERNOR], check=True, stdout=sys.stderr)
        if system and any(str(path).endswith(Q36_ENABLEMENT) for path in removed) and service_active("q36-muse.service"):
            subprocess.run([SYSTEMCTL, "stop", "q36-muse.service"], check=True, stdout=sys.stderr)
        if q36 is not None:
            # Provision the model without starting the listener or server.
            download_q36_models(root)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"{error}; backup: {backup}") from error
    return {"updated": len(changes) + len(removed), "backup": str(backup) if backup else None}


def main():
    action, scope = sys.argv[1:]
    system = scope == "system"
    if action not in ("check", "apply") or scope not in ("system", "home"):
        raise ValueError("expected check/apply and system/home")
    if (os.geteuid() == 0) != system:
        raise ValueError("system files require root; home files require a non-root session")
    if "ID=cachyos" not in Path("/etc/os-release").read_text().splitlines():
        raise ValueError("refusing to manage a host that is not running CachyOS")
    home = Path.home()
    if not system and home != Path("/home") / BUILDER:
        raise ValueError(f"unexpected BC250 home: {home}")
    root = Path("/") if system else home
    request = json.load(sys.stdin)
    changes = payload_files(root, scope, request["files"])
    builds = plan_builds(root, request["sources"]) if system else []
    packages = plan_packages(root, request["packages"]) if system else {}
    start_tt = manages_tt_governor(scope, request["files"])
    removals = planned_removals(root, scope)
    idle_patch = base64.b64decode(request["q36_idle_patch"], validate=True) if system else None
    q36 = q36_plan(root, idle_patch) if system else None
    if action == "check":
        result = {
            "drift": [str(path) for path in changes] + [str(build[3]) for build in builds]
                     + [str(path) for path in removals],
            "inactive": inactive_services(start_tt),
            "packages": list(packages),
        }
        if q36 is not None and (q36[1] or q36[2] or q36[3]):
            pending = []
            if q36[1]:
                pending.append("build")
            if q36[2]:
                pending.append("models")
            if q36[3]:
                pending.append("user")
            result["drift"].append(f"q36 ({', '.join(pending)} pending)")
    else:
        result = apply(root, scope, changes, builds, start_tt=start_tt, q36=q36,
                       idle_patch=idle_patch, removals=removals)
        # The managed pacman wrapper and review hook must be in place first.
        result["installed"] = install_packages(packages)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        sys.exit(f"error: {error}")
