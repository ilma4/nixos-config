#!/usr/bin/env python3
"""Rebuild only the compressed DXE volume of the pinned BC250 CHIPSETMENU image."""

import argparse
import hashlib
import lzma
from pathlib import Path
import subprocess
import tarfile
import tempfile


def check(data, digest, what):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"{what}: unexpected SHA-256")


def compressor(archive, work):
    # UEFITool 0.28.0's encoder, not the newer SDK. Require a bit-exact
    # round trip of the original stream before compressing any changes.
    check(archive.read_bytes(),
          "453cc817e17cf9aa5c5306df1994828c4f6cf9180e67bede2bbaca1135b43d3c",
          "UEFITool archive")
    with tarfile.open(archive, "r:gz") as source:
        source.extractall(work, filter="data")
    src = work / "UEFITool-0.28.0/LZMA"
    exe = work / "compress"
    subprocess.run(
        ["gcc", "-O2", "-I", src, "-o", exe, "-xc", "-", src / "LzmaCompress.c",
         src / "SDK/C/LzFind.c", src / "SDK/C/LzmaEnc.c"],
        input=b"""
#include <stdio.h>
#include "LzmaCompress.h"
int main(void) {
    static UINT8 in[0x418011], out[0x600000];
    UINT32 n = fread(in, 1, sizeof(in), stdin), size = sizeof(out);
    if (n != 0x418010 || LzmaCompress(in, n, out, &size, 1 << 24))
        return 1;
    return fwrite(out, 1, size, stdout) != size;
}
""", check=True)
    return exe


def build(stock, archive, work):
    check(stock, "48fbe5d366e6a56e2fdffdca848426216ba1f083610dab63db89d2f4e6c940b5",
          "BC250_3.00_CHIPSETMENU.ROM")
    ffs, section, payload, end = 0xAE0078, 0xAE0090, 0xAE00A8, 0xC20EBB
    stream = stock[payload:end]
    original = lzma.decompress(stream, format=lzma.FORMAT_ALONE)
    exe = compressor(archive, work)
    if subprocess.check_output([exe], input=original) != stream:
        raise ValueError("stock LZMA round trip failed")

    obj, raw = work / "order.o", work / "order.bin"
    subprocess.run(["as", "--64", "-o", obj, Path(__file__).with_name("ap-order.S")],
                   check=True)
    subprocess.run(["objcopy", "-O", "binary", "-j", ".text", obj, raw], check=True)
    order = raw.read_bytes()
    check(order, "67c6dfd0f25ebaf97051e6b8a021d2bdfd73cba45b1e349c70ed902660599b7e",
          "assembled candidate")
    pe = 0x303368
    edited = bytearray(original)
    edited[pe + 0x1475:pe + 0x14ED] = order
    check(edited[pe:pe + 0x5E00],
          "54ca62eb033034ac0dd980e9836fd7ad57aebed8d4414e46e42837011c94dfde",
          "candidate AmdPspSmmV2")
    packed = subprocess.check_output([exe], input=edited)
    if packed[:13] != stream[:13] or lzma.decompress(packed) != edited:
        raise ValueError("candidate LZMA round trip failed")

    # Both FFS files have fixed data checksum AA. The outer file changes
    # length, so update its header checksum, excluding State and File checksum.
    new_end = payload + len(packed)
    if new_end > 0xE00000 or stock[end:0xE00000].strip(b"\xff"):
        raise ValueError("unexpected outer FV free space")
    rom = bytearray(stock)
    rom[payload:end] = b"\xff" * len(stream)
    rom[payload:new_end] = packed
    rom[section:section + 3] = (new_end - section).to_bytes(3, "little")
    rom[ffs + 20:ffs + 23] = (new_end - ffs).to_bytes(3, "little")
    rom[ffs + 16] = (-sum(rom[ffs:ffs + 16] + rom[ffs + 18:ffs + 23])) & 255
    return rom


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("stock", "uefitool_archive", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        data = build(args.stock.read_bytes(), args.uefitool_archive, Path(tmp))
    with args.output.open("xb") as out:
        out.write(data)
    print(hashlib.sha256(data).hexdigest(), args.output)
