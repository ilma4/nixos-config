#!/usr/bin/env python3
"""Patch the stock KN-3012 5.02.C.2.0-1 firmware with the custom build's features.

The matching 5.02 SDK is not published, so this script takes the stock 5.02.C.2.0-1
image, overlays the userspace payloads from the 5.01.C.8.0-2 custom build and the
matching 5.02.C.2.0-1 KN-1912 donor, adds UBI/UBIFS kernel modules built against
the 5.02 kernel configuration, patches the KN-3012 kernel's static Storage_A
partition entry to enable the extended-storage partitions, and rebuilds the legacy
image header/trailer and SquashFS filesystem.
"""
import argparse
import hashlib
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path

STOCK_VERSION = b"KN-3012 5.02.C.2.0-1"
CUSTOM_VERSION = b"KN-3012 5.01.C.8.0-2"
DONOR_VERSION = b"KN-1912 5.02.C.2.0-1"
DEVICE_ID = 0x12308000
DONOR_DEVICE_ID = 0x12198000
KERNEL_BASE = 0x80020000
KERNEL_RELEASE = "4.9-ndm-6"
SQUASHFS_OFFSET = 0x1C0000
FIRMWARE_ALIGN = 0x20000
MAX_IMAGE = 0x1CE0000
# In the stock 5.2.2 KN-3012 kernel, `static struct part_dsc parts[]` starts at
# virtual 0x8049bfc4 (file offset 0x47bfc4 from the 0x80020000 load address).
# Index 9 is PART_STORAGE_A: name pointer, offset, size, skip, read_only, padding.
PARTS_STORAGE_A_OFF = 0x47C054
FLASH_SIZE_LIMIT = 0x02000000
SQUASHFS_REGEX = r'^([^d].*$)|(d([^e].*$|$))|(de([^v].*$|$))|(dev.+$)'

PACKAGE_DIRS = [
    "busybox", "ip", "ip6tables", "ip6tables-mod-nat", "ipset", "iptables",
    "iptables-mod-conntrack-extra", "iptables-mod-ipopt", "iptables-mod-ipsec",
    "iptables-mod-ndm-extra", "libip4tc", "libip6tc", "libipset", "libmnl",
    "libnl-tiny", "libuuid", "libxtables", "ubi-utils", "wireless-tools",
]
CUSTOM_PATHS = [
    "bin/busybox",
    "usr/bin/tcpdump",
    "usr/lib/iptables",
    "usr/lib/libip4tc.so", "usr/lib/libip4tc.so.0", "usr/lib/libip4tc.so.0.1.0",
    "usr/lib/libip6tc.so", "usr/lib/libip6tc.so.0", "usr/lib/libip6tc.so.0.1.0",
    "usr/lib/libipset.so", "usr/lib/libipset.so.13", "usr/lib/libipset.so.13.1.0",
    "usr/lib/libiptext.so", "usr/lib/libiptext4.so", "usr/lib/libiptext6.so",
    "usr/lib/libmnl.so.0", "usr/lib/libmnl.so.0.2.0", "usr/lib/libnl-tiny.so",
    "usr/lib/libxtables.so", "usr/lib/libxtables.so.12", "usr/lib/libxtables.so.12.2.0",
    "usr/sbin/ip", "usr/sbin/ipset",
    "usr/sbin/iptables", "usr/sbin/iptables-restore", "usr/sbin/iptables-save",
    "usr/sbin/ip6tables", "usr/sbin/ip6tables-restore", "usr/sbin/ip6tables-save",
    "usr/sbin/xtables-legacy-multi",
    "usr/sbin/iwconfig", "usr/sbin/iwgetid", "usr/sbin/iwlist", "usr/sbin/iwpriv", "usr/sbin/iwspy",
    "usr/sbin/ubiattach", "usr/sbin/ubiblock", "usr/sbin/ubicrc32", "usr/sbin/ubidetach",
    "usr/sbin/ubiformat", "usr/sbin/ubihealthd", "usr/sbin/ubimkvol", "usr/sbin/ubinfo",
    "usr/sbin/ubinize", "usr/sbin/ubirename", "usr/sbin/ubirmvol", "usr/sbin/ubirsvol",
    "usr/sbin/ubiupdatevol",
    "etc/inittab",
] + [f"usr/share/packages/{d}" for d in PACKAGE_DIRS]
DONOR_PATHS = [
    "lib/libndmStorageBase.so",
    "lib/libndmStorageMtd.so",
    "lib/modules/4.9-ndm-6/crc16.ko",
    "lib/modules/4.9-ndm-6/ndm_storage.ko",
    "lib/modules/4.9-ndm-6/nls_base.ko",
    "lib/modules/4.9-ndm-6/nls_cp1251.ko",
    "lib/modules/4.9-ndm-6/nls_cp437.ko",
    "lib/modules/4.9-ndm-6/nls_cp866.ko",
    "lib/modules/4.9-ndm-6/nls_utf8.ko",
    "lib/modules/4.9-ndm-6/xxhash.ko",
    "lib/modules/4.9-ndm-6/zstd.ko",
    "lib/modules/4.9-ndm-6/zstd_compress.ko",
    "lib/modules/4.9-ndm-6/zstd_decompress.ko",
]
PATCH_MODULES = ["ubi.ko", "ubifs.ko"]
PATCH_MODULES_DIR = Path(__file__).with_name("modules") / KERNEL_RELEASE
AUTOLOAD_ADD = [
    "ndm_storage", "crc16", "nls_base", "nls_cp1251", "nls_cp437", "nls_cp866",
    "nls_utf8", "xxhash", "zstd_compress", "zstd_decompress", "zstd",
    "ubi", "ubifs",
]
REQUIRED_OUTPUT = [
    "bin/busybox", "bin/ash", "bin/wget", "sbin/ifconfig",
    "usr/sbin/ip", "usr/sbin/ip6tables", "usr/sbin/iptables", "usr/sbin/ipset",
    "usr/sbin/ubiformat", "usr/sbin/ubinfo", "usr/bin/tcpdump", "usr/sbin/iwconfig",
    "lib/libndmStorageBase.so", "lib/libndmStorageMtd.so",
    "lib/modules/4.9-ndm-6/ubi.ko", "lib/modules/4.9-ndm-6/ubifs.ko",
    "lib/modules/4.9-ndm-6/ndm_storage.ko",
    "lib/modules/4.9-ndm-6/zstd.ko", "etc/inittab", "storage",
]
REQUIRED_MODULES = [
    "crc16.ko", "ndm_storage.ko", "nls_base.ko",
    "nls_cp1251.ko", "nls_cp437.ko", "nls_cp866.ko", "nls_utf8.ko",
    "xxhash.ko", "zstd.ko", "zstd_compress.ko", "zstd_decompress.ko",
    "ubi.ko", "ubifs.ko",
]
CHANGED_PATHS = {"etc/components.xml", "etc/modules.autoload"}


def run(cmd, **kwargs):
    return subprocess.run(cmd, check=True, **kwargs)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def trim_image_data(data):
    """Return the firmware image bytes, tolerating a trailing 0xff-padded MTD dump."""
    def trailer_ok(blob):
        if len(blob) < 124:
            return False
        tail, device, version, tcrc = struct.unpack(">4sI48s4s", blob[-60:])
        if tail != b"ZNBG":
            return False
        return (zlib.crc32(blob[:-60]) ^ 0xFFFFFFFF) == int.from_bytes(tcrc, "little")

    if trailer_ok(data):
        return data
    # A raw MTD partition dump has 0xff padding after the image trailer.
    for match in reversed(list(re.finditer(b"ZNBG", data))):
        end = match.start() + 60
        if end > len(data):
            continue
        candidate = data[:end]
        if trailer_ok(candidate):
            return candidate
    raise ValueError("No valid ZNBG firmware trailer found")


def parse_image(path, expected_hash=None):
    raw = Path(path).read_bytes()
    data = trim_image_data(raw)
    digest = sha256_bytes(data)
    if expected_hash is not None and digest != expected_hash:
        raise ValueError(f"SHA-256 mismatch for {path}: {digest}")
    if len(data) < 124:
        raise ValueError(f"Image too small: {path}")
    magic, hcrc, ts, ksize, load, entry, dcrc, osid, arch, kind, comp, name = struct.unpack(
        ">7I4B32s", data[:64]
    )
    if magic != 0x27051956:
        raise ValueError(f"Bad uImage magic in {path}")
    if zlib.crc32(data[:4] + b"\0" * 4 + data[8:64]) != hcrc:
        raise ValueError(f"Bad uImage header CRC in {path}")
    if zlib.crc32(data[64:64 + ksize]) != dcrc:
        raise ValueError(f"Bad uImage data CRC in {path}")
    if (osid, arch, kind, comp) != (5, 5, 2, 3):
        raise ValueError(f"Unexpected uImage format in {path}")
    tail, device, version, tcrc = struct.unpack(">4sI48s4s", data[-60:])
    if tail != b"ZNBG":
        raise ValueError(f"Bad firmware trailer magic in {path}")
    if (zlib.crc32(data[:-60]) ^ 0xFFFFFFFF) != int.from_bytes(tcrc, "little"):
        raise ValueError(f"Bad firmware trailer CRC in {path}")
    off = data.find(b"hsqs")
    if off < 0 or off + 56 > len(data):
        raise ValueError(f"Missing SquashFS magic in {path}")
    sq = struct.unpack("<4sIIIIHHHHHHQQQ", data[off:off + 56])
    bytes_used = sq[12]
    if off + bytes_used > len(data) - 60:
        raise ValueError(f"Invalid SquashFS size in {path}")
    return {
        "data": data,
        "sha256": digest,
        "size": len(data),
        "kernel_size": ksize,
        "load": load,
        "entry": entry,
        "name": name.split(b"\0", 1)[0],
        "device": device,
        "version": version.split(b"\0", 1)[0],
        "squashfs_offset": off,
        "bytes_used": bytes_used,
        "mtime": sq[2],
        "block_size": sq[3],
    }


def load_manifest(path):
    stock_sha = donor_sha = None
    donor_name = donor_url = None
    for line in Path(path).read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        role, sha, name, url = line.split()
        if role == "stock":
            stock_sha = sha
        elif role == "donor":
            donor_sha, donor_name, donor_url = sha, name, url
    if not stock_sha or not donor_sha:
        raise ValueError("patch-sources.tsv is incomplete")
    return stock_sha, donor_sha, donor_name, donor_url


def check_hash(path, expected):
    digest = sha256_bytes(Path(path).read_bytes())
    if digest != expected:
        raise ValueError(f"SHA-256 mismatch for {path}: {digest}")


def fetch_donor(cache_dir, name, sha, url):
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / name
    if dest.is_file():
        check_hash(dest, sha)
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_error = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response, open(tmp, "wb") as f:
                shutil.copyfileobj(response, f)
            check_hash(tmp, sha)
            tmp.replace(dest)
            return dest
        except Exception as error:  # noqa: BLE001
            last_error = error
            tmp.unlink(missing_ok=True)
    raise RuntimeError(f"Could not download donor image {url}: {last_error}")


def unsquashfs(image, offset, dest):
    run(["unsquashfs", "-f", "-o", str(offset), "-d", str(dest),
         "-regex", str(image), SQUASHFS_REGEX], stdout=subprocess.DEVNULL)


def parse_dev_listing(image, offset):
    out = run(["unsquashfs", "-ll", "-o", str(offset), str(image)],
              stdout=subprocess.PIPE, text=True, stderr=subprocess.DEVNULL).stdout
    pattern = re.compile(
        r'^(?P<type>[dcb])(?P<perm>[rwx-]{9})\s+\S+\s+'
        r'(?:(?P<maj>\d+),\s*(?P<min>\d+)|(?P<size>\d+))\s+'
        r'(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{2}:\d{2})\s+'
        r'squashfs-root/(?P<path>dev(?:/\S+)?)$'
    )
    result = []
    for line in out.splitlines():
        if "squashfs-root/dev" not in line:
            continue
        m = pattern.match(line)
        if not m:
            raise ValueError(f"Cannot parse device listing line: {line}")
        g = m.groupdict()
        mode = 0
        for i, ch in enumerate(g["perm"]):
            if ch != "-":
                mode |= {"r": 4, "w": 2, "x": 1}[ch] << (6 - 3 * (i // 3))
        mtime = int(time.mktime(time.strptime(g["date"] + " " + g["time"], "%Y-%m-%d %H:%M")))
        result.append({
            "type": g["type"],
            "mode": mode,
            "mtime": mtime,
            "path": g["path"],
            "maj": int(g["maj"]) if g.get("maj") is not None else None,
            "min": int(g["min"]) if g.get("min") is not None else None,
        })
    if not result:
        raise ValueError("No device nodes parsed from stock image")
    return result


def dev_pseudo_text(entries):
    lines = []
    for e in entries:
        if e["type"] == "d":
            lines.append(f"{e['path']} D {e['mtime']} {e['mode']:o} 0 0")
        else:
            lines.append(
                f"{e['path']} {e['type'].upper()} {e['mtime']} {e['mode']:o} 0 0 "
                f"{e['maj']} {e['min']}"
            )
    return "\n".join(lines) + "\n"


def copy_xattrs(src, dst):
    try:
        names = os.listxattr(src, follow_symlinks=False)
    except OSError:
        return
    for name in names:
        try:
            value = os.getxattr(src, name, follow_symlinks=False)
            os.setxattr(dst, name, value, follow_symlinks=False)
        except OSError:
            pass


def copy_path(src, dst):
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        if dst.exists() or dst.is_symlink():
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        os.symlink(os.readlink(src), dst)
        try:
            shutil.copystat(src, dst, follow_symlinks=False)
        except OSError:
            pass
        return
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copystat(src, dst, follow_symlinks=False)
        copy_xattrs(src, dst)
        for child in src.iterdir():
            copy_path(child, dst / child.name)
        return
    if dst.exists() or dst.is_symlink():
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    shutil.copy2(src, dst)
    copy_xattrs(src, dst)


def add_storage_xml(stock_xml, donor_xml):
    groups = re.findall(r"<group>.*?</group>", donor_xml, re.S)
    storage_group = next(g for g in groups if "<name>Storage</name>" in g)
    components = re.findall(r"<component>.*?</component>", donor_xml, re.S)
    storage_component = next(c for c in components if "<name>storage</name>" in c)
    storage_component = re.sub(r"^\s*<depend>usb</depend>\n?", "", storage_component, flags=re.M)
    first_component = stock_xml.index("<component>")
    out = stock_xml[:first_component] + storage_group + "\n" + stock_xml[first_component:]
    end = out.rindex("</components>")
    return out[:end] + storage_component + "\n" + out[end:]


def compress_kernel(raw):
    filters = [{
        "id": lzma.FILTER_LZMA1, "dict_size": 8 * 1024 * 1024,
        "lc": 1, "lp": 2, "pb": 2, "mode": lzma.MODE_NORMAL,
        "nice_len": 64, "mf": lzma.MF_BT4, "depth": 0,
    }]
    compressed = lzma.compress(raw, format=lzma.FORMAT_ALONE, filters=filters)
    if (len(compressed) < 13 or compressed[0] != 0x6D
            or struct.unpack("<I", compressed[1:5])[0] != 8 * 1024 * 1024):
        raise ValueError("Unexpected LZMA-alone header")
    # The stock xz/lzma output stores the exact uncompressed size in the LZMA header.
    compressed = compressed[:5] + struct.pack("<Q", len(raw)) + compressed[13:]
    if lzma.decompress(compressed, format=lzma.FORMAT_ALONE) != raw:
        raise ValueError("LZMA round-trip verification failed")
    return compressed


def snapshot_tree(root):
    root = Path(root)
    result = {}
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        if current == root and "dev" in dirnames:
            dirnames.remove("dev")
        for name in filenames + list(dirnames):
            path = current / name
            if path.is_dir() and not path.is_symlink():
                continue
            rel = str(path.relative_to(root))
            if path.is_symlink():
                result[rel] = ("link", os.readlink(path))
            else:
                result[rel] = ("file", sha256_bytes(path.read_bytes()))
    return result


def qemu_run(root, executable, *args):
    qemu = shutil.which("qemu-mipsel")
    if not qemu:
        raise RuntimeError("qemu-mipsel is required for offline validation")
    return run([qemu, "-L", str(root), str(executable), *args],
               stdout=subprocess.PIPE, text=True).stdout.strip()


def validate_output(out, stock, donor, stock_root_tree, stock_dev_entries,
                    expected_raw_before, patched_raw):
    image = parse_image(out)
    if image["version"] != STOCK_VERSION or image["name"] != b"KN-3012":
        raise ValueError("Patched image has wrong identity")
    if image["device"] != DEVICE_ID or image["load"] != stock["load"] or image["entry"] != stock["entry"]:
        raise ValueError("Patched image changed board/load metadata")
    if image["size"] > MAX_IMAGE:
        raise ValueError("Patched image exceeds the supported KN-3012 size")
    raw = lzma.decompress(image["data"][64:64 + image["kernel_size"]], format=lzma.FORMAT_ALONE)
    if raw != patched_raw:
        raise ValueError("Kernel payload does not match the patched raw kernel")
    diff = [i for i, (a, b) in enumerate(zip(raw, expected_raw_before)) if a != b]
    allowed = set(range(PARTS_STORAGE_A_OFF + 4, PARTS_STORAGE_A_OFF + 8)) | {PARTS_STORAGE_A_OFF + 12}
    if len(raw) != len(expected_raw_before) or not set(diff) <= allowed:
        raise ValueError("Unexpected kernel bytes changed by the patch")
    if raw[PARTS_STORAGE_A_OFF + 4:PARTS_STORAGE_A_OFF + 8] != struct.pack("<I", FLASH_SIZE_LIMIT):
        raise ValueError("Kernel Storage_A offset patch missing")
    if raw[PARTS_STORAGE_A_OFF + 12] != 0:
        raise ValueError("Kernel Storage_A skip patch missing")

    with tempfile.TemporaryDirectory(prefix="kn-verify-") as td:
        root = Path(td) / "rootfs"
        unsquashfs(out, image["squashfs_offset"], root)
        out_tree = snapshot_tree(root)
        for rel, value in stock_root_tree.items():
            if rel in CHANGED_PATHS:
                continue
            if out_tree.get(rel) != value:
                raise ValueError(f"Stock payload changed or missing: {rel}")
        for rel in REQUIRED_OUTPUT:
            path = root / rel
            if not (path.exists() or path.is_symlink()):
                raise ValueError(f"Required patched payload missing: {rel}")
        for rel in DONOR_PATHS:
            if rel not in out_tree:
                raise ValueError(f"Missing donor payload: {rel}")
        out_dev = parse_dev_listing(out, image["squashfs_offset"])
        def dev_key(entries):
            return {(e["path"], e["type"], e["mode"], e["maj"], e["min"]) for e in entries}
        if dev_key(out_dev) != dev_key(stock_dev_entries):
            raise ValueError("Device nodes were not preserved from the stock image")
        # components.xml and modules.autoload checks.
        stock_names = re.findall(r"<component>\s*<name>([^<]+)</name>", (Path(root) / "etc/components.xml").read_text())
        if "storage" not in stock_names or "usb" in stock_names:
            raise ValueError("components.xml storage patch is invalid")
        xml_text = (root / "etc/components.xml").read_text()
        storage_block = next(c for c in re.findall(r"<component>.*?</component>", xml_text, re.S)
                             if "<name>storage</name>" in c)
        if "<depend>usb</depend>" in storage_block:
            raise ValueError("storage component still depends on USB")
        autoload = (root / "etc/modules.autoload").read_text().splitlines()
        for module in AUTOLOAD_ADD:
            if module not in autoload:
                raise ValueError(f"modules.autoload missing {module}")
        # NDM loads modules in list order, so dependencies must precede users.
        positions = {name: i for i, name in enumerate(autoload)}
        for name in AUTOLOAD_ADD:
            data = (root / "lib/modules" / KERNEL_RELEASE / (name + ".ko")).read_bytes()
            match = re.search(rb"depends=([^\0\n]*)", data)
            deps = [d for d in match.group(1).decode().split(",") if d] if match else []
            for dep in deps:
                if dep in positions and positions[dep] >= positions[name]:
                    raise ValueError(f"modules.autoload order violates dependency: {name} needs {dep}")
        for module in REQUIRED_MODULES:
            path = root / "lib/modules" / KERNEL_RELEASE / module
            if not path.is_file():
                raise ValueError(f"Missing module: {module}")
            if KERNEL_RELEASE.encode() not in path.read_bytes():
                raise ValueError(f"Module vermagic missing {KERNEL_RELEASE}: {module}")
            if b"vermagic=" + KERNEL_RELEASE.encode() not in path.read_bytes():
                raise ValueError(f"Module has wrong vermagic: {module}")
        shell = qemu_run(root, root / "bin/busybox", "ash", "-c",
                         "printf 'BusyBox ash executes successfully\\n'")
        iptables = qemu_run(root, root / "usr/sbin/ip6tables", "--version")
        return {
            "file": Path(out).name,
            "sha256": image["sha256"],
            "size": image["size"],
            "board": "KN-3012",
            "firmware_version": STOCK_VERSION.decode(),
            "uimage_header_crc": "passed",
            "kernel_crc": "passed",
            "firmware_trailer_crc": "passed",
            "squashfs": "extracted successfully",
            "stock_payloads": "preserved",
            "device_nodes": "preserved",
            "kernel_extended_storage": "patched Storage_A offset/skip (flash limit 0x02000000)",
            "storage_library": "matches 5.02.C.2.0-1 donor",
            "storage_modules": REQUIRED_MODULES,
            "module_vermagic": KERNEL_RELEASE,
            "components_xml": "storage component added without USB dependency",
            "modules_autoload": "storage modules appended",
            "emulated_shell": shell,
            "emulated_ip6tables": iptables,
            "physical_boot": "not tested",
            "router_flashed": False,
        }


def main():
    os.environ.pop("SOURCE_DATE_EPOCH", None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stock", type=Path)
    parser.add_argument("custom", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--sources", type=Path, default=Path(__file__).with_name("patch-sources.tsv"))
    parser.add_argument("--cache-dir", type=Path, default=Path("/work/cache"))
    args = parser.parse_args()

    stock_sha, donor_sha, donor_name, donor_url = load_manifest(args.sources)
    stock = parse_image(args.stock, stock_sha)
    if stock["version"] != STOCK_VERSION or stock["name"] != b"KN-3012" or stock["device"] != DEVICE_ID:
        raise ValueError("Wrong stock KN-3012 5.02.C.2.0-1 image identity")
    custom = parse_image(args.custom)
    if custom["version"] != CUSTOM_VERSION or custom["name"] != b"KN-3012" or custom["device"] != DEVICE_ID:
        raise ValueError("Wrong custom KN-3012 5.01.C.8.0-2 image identity")
    donor_path = fetch_donor(args.cache_dir, donor_name, donor_sha, donor_url)
    donor = parse_image(donor_path, donor_sha)
    if donor["version"] != DONOR_VERSION or donor["name"] != b"KN-1912" or donor["device"] != DONOR_DEVICE_ID:
        raise ValueError("Wrong donor KN-1912 5.02.C.2.0-1 image identity")
    if stock["load"] != KERNEL_BASE:
        raise ValueError("Unexpected stock kernel load address")
    stock_raw = lzma.decompress(stock["data"][64:64 + stock["kernel_size"]], format=lzma.FORMAT_ALONE)
    if len(stock_raw) < PARTS_STORAGE_A_OFF + 16:
        raise ValueError("Unexpected stock kernel length")
    entry = stock_raw[PARTS_STORAGE_A_OFF:PARTS_STORAGE_A_OFF + 16]
    if entry[4:8] != b"\0\0\0\0" or entry[8:12] != b"\0\0\0\0" or entry[12] != 1 or entry[13] != 0:
        raise ValueError("Unexpected stock parts[PART_STORAGE_A] entry: " + entry.hex())

    with tempfile.TemporaryDirectory(prefix="kn-patch-") as temp:
        temp = Path(temp)
        stock_root = temp / "stock-root"
        root = temp / "rootfs"
        donor_root = temp / "donor-root"
        custom_root = temp / "custom-root"
        unsquashfs(args.stock, stock["squashfs_offset"], stock_root)
        # Also keep a fresh stock extraction to build from.
        unsquashfs(args.stock, stock["squashfs_offset"], root)
        unsquashfs(donor_path, donor["squashfs_offset"], donor_root)
        unsquashfs(args.custom, custom["squashfs_offset"], custom_root)
        stock_tree = snapshot_tree(stock_root)
        stock_dev = parse_dev_listing(args.stock, stock["squashfs_offset"])

        for rel in CUSTOM_PATHS:
            src = custom_root / rel
            if not (src.exists() or src.is_symlink()):
                raise ValueError(f"Missing custom payload: {rel}")
            copy_path(src, root / rel)
        busybox_links = 0
        for directory in ("bin", "sbin"):
            for path in (custom_root / directory).iterdir():
                if path.is_symlink() and os.readlink(path).split("/")[-1] == "busybox":
                    copy_path(path, root / directory / path.name)
                    busybox_links += 1
        for rel in DONOR_PATHS:
            src = donor_root / rel
            if not (src.exists() or src.is_symlink()):
                raise ValueError(f"Missing donor payload: {rel}")
            copy_path(src, root / rel)
        for name in PATCH_MODULES:
            src = PATCH_MODULES_DIR / name
            if not src.is_file():
                raise ValueError(f"Missing patched storage module: {name}")
            dst = root / "lib/modules" / KERNEL_RELEASE / name
            copy_path(src, dst)
            os.utime(dst, (stock["mtime"], stock["mtime"]))
        stock_xml = (root / "etc/components.xml").read_text()
        donor_xml = (donor_root / "etc/components.xml").read_text()
        (root / "etc/components.xml").write_text(add_storage_xml(stock_xml, donor_xml))
        autoload_path = root / "etc/modules.autoload"
        existing = autoload_path.read_text().splitlines()
        missing_auto = [module for module in AUTOLOAD_ADD if module not in existing]
        if missing_auto:
            autoload_path.write_text("\n".join(existing + missing_auto) + "\n")
        (root / "storage").mkdir(exist_ok=True)

        dev_pseudo = temp / "dev.pseudo"
        dev_pseudo.write_text(dev_pseudo_text(stock_dev))
        squashfs = temp / "root.squashfs"
        run(["mksquashfs", str(root), str(squashfs), "-noappend", "-comp", "xz",
             "-b", "131072", "-all-root", "-xattrs", "-exports", "-no-tailends",
             "-mkfs-time", str(stock["mtime"]), "-pf", str(dev_pseudo),
             "-quiet", "-no-progress"])

        patched_raw = bytearray(stock_raw)
        patched_raw[PARTS_STORAGE_A_OFF + 4:PARTS_STORAGE_A_OFF + 8] = struct.pack("<I", FLASH_SIZE_LIMIT)
        patched_raw[PARTS_STORAGE_A_OFF + 12] = 0
        patched_raw = bytes(patched_raw)
        compressed = compress_kernel(patched_raw)
        if 64 + len(compressed) > SQUASHFS_OFFSET:
            raise ValueError(f"Compressed kernel too large: {len(compressed)}")

        header = bytearray(stock["data"][:64])
        header[12:16] = struct.pack(">I", len(compressed))
        header[24:28] = struct.pack(">I", zlib.crc32(compressed) & 0xFFFFFFFF)
        header[4:8] = b"\0\0\0\0"
        header[4:8] = struct.pack(">I", zlib.crc32(header) & 0xFFFFFFFF)

        sq_data = squashfs.read_bytes()
        body = bytearray(header + compressed)
        body.extend(b"\xff" * (SQUASHFS_OFFSET - len(body)))
        body.extend(sq_data)
        body.extend(b"\xff" * ((-len(body)) % FIRMWARE_ALIGN))
        trailer_crc = struct.pack("<I", (zlib.crc32(body) ^ 0xFFFFFFFF) & 0xFFFFFFFF)
        image = bytes(body) + stock["data"][-60:-4] + trailer_crc
        if len(image) > MAX_IMAGE:
            raise ValueError(f"Patched image too large: {len(image)} > {MAX_IMAGE}")

        args.output_dir.mkdir(parents=True, exist_ok=True)
        if args.output_dir.is_dir():
            output_file = args.output_dir / "KN-3012_stable_5.2.2_5.02.C.2.0-1-patched.bin"
        else:
            output_file = args.output_dir
        output_file.write_bytes(image)
        try:
            report = validate_output(output_file, stock, donor, stock_tree, stock_dev,
                                     stock_raw, patched_raw)
        except Exception:
            output_file.unlink(missing_ok=True)
            raise
        report.update({
            "source_image_sha256": stock_sha,
            "custom_image_sha256": custom["sha256"],
            "donor_image_sha256": donor_sha,
            "kernel_compressed_size": len(compressed),
            "squashfs_size": len(sq_data),
            "busybox_applet_links": busybox_links,
            "storage_autoload_added": missing_auto,
        })
        (args.output_dir / "validation.json").write_text(json.dumps(report, indent=2) + "\n")
        (args.output_dir / "SHA256SUMS").write_text(f'{report["sha256"]}  {output_file.name}\n')
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Patch failed: {error}", file=sys.stderr)
        sys.exit(1)
