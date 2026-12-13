#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["unicorn==2.1.4"]
# ///
"""Compare BC250 PSP AP selection with the candidate. Never write a firmware file."""

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

from unicorn import UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64, Uc
from unicorn import x86_const as x

PSP, CPU, STACK = 0x10000, 0x20000, 0x40008
INVALID_PARAMETER = (1 << 63) | 2
ORIGINAL = list(range(1, 16, 2)) + list(range(2, 16, 2))


def module(root, name, digest):
    (path,) = root.glob(f"**/{name}/*PE32*/body.bin")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"unrecognized {name} in {root}")
    return data


def assemble():
    with tempfile.TemporaryDirectory() as tmp:
        obj = Path(tmp) / "order.o"
        src = Path(__file__).with_name("ap-order.S")
        subprocess.run(["as", "--64", "-o", obj, src], check=True)
        raw = Path(tmp) / "order.bin"
        subprocess.run(["objcopy", "-O", "binary", "-j", ".text", obj, raw], check=True)
        code = raw.read_bytes()
    assert len(code) == 0x14ED - 0x1475
    return code


def replay(psp, cpu, ids, candidate=None, target=None, scenario=None):
    n = len(ids)
    assert 1 <= n <= 16 and ids[0] == 0
    u = Uc(UC_ARCH_X86, UC_MODE_64)
    u.mem_map(PSP, 0x70000)
    u.mem_write(PSP, psp)
    u.mem_write(CPU, cpu)
    if candidate is not None:
        u.mem_write(PSP + 0x1475, candidate)
    # Suppress logging and checkpoints. WRMSR and WBINVD are intercepted below.
    u.mem_write(PSP + 0x194C, b"\xc3")
    u.mem_write(PSP + 0x182C, b"\xc3")
    u.mem_write(STACK - 0x100, b"\xa5" * 0x120)
    read, write = u.reg_read, u.reg_write

    def put(addr, value, size=8):
        u.mem_write(addr, value.to_bytes(size, "little"))

    # SMST: AllocatePool, StartupThisAp, NumberOfCpus, LocateProtocol.
    smst, pool, alloc, locate = 0x30000, 0x31000, 0x34000, 0x34010
    put(PSP + 0x5838, smst)
    put(smst + 0x50, alloc)
    u.mem_write(alloc, b"\xc3")
    put(smst + 0x70, CPU + 0xDC0)
    put(smst + 0x80, n)
    put(smst + 0xD0, locate)
    u.mem_write(locate, b"\xc3")
    put(0x35000, 0x60000)
    put(0x35008, 0x20000)
    put(CPU + 0x22A0, n, 4)
    # Model all participants already in this SMI, except an absent target.
    put(CPU + 0x22A8, n - int(scenario == "absent"), 4)
    bases = [0x60000 + i * 0x400 for i in range(n)]
    for i, apic in enumerate(ids):
        put(CPU + 0x2120 + 24 * i, apic, 4)
        u.mem_write(bases[i] + 0xFE00, bytes([apic + 1]) * 512)

    requests, statuses, vectors = [], [], []
    events = {PSP + r for r in (0xDC0, 0xE7D, 0x14ED, 0x150D, 0x1510, 0x1545, 0x306B, 0x4430)}
    events.update((alloc, locate, CPU + 0xDE8, CPU + 0xD6E, CPU + 0xD94, CPU + 0xDA5))

    def stop(emu, pc, size, data):
        nonlocal first
        if not first and pc in events:
            emu.emu_stop()
        first = False

    first = True
    u.hook_add(UC_HOOK_CODE, stop)

    def run(start, end=PSP + 0x4430):
        nonlocal first
        first = True
        u.emu_start(start, end, count=10000)
        pc = read(x.UC_X86_REG_RIP)
        assert pc == end or pc in events, f"execution stalled at {pc:#x}"
        return pc

    def vector(index, target):
        assert read(x.UC_X86_REG_ECX) == 0xC00110E0
        value = (read(x.UC_X86_REG_EDX) << 32) | read(x.UC_X86_REG_EAX)
        assert value == PSP + target
        assert ids[index] not in vectors, "duplicate per-thread resume MSR write"
        vectors.append(ids[index])

    def wait_for_slot():
        for _ in range(1000):
            assert run(CPU + 0xDE8) == CPU + 0xDE8
        assert 0 not in vectors

    def smbase(index):
        assert read(x.UC_X86_REG_ECX) == 0xC0010111
        write(x.UC_X86_REG_EAX, bases[index])
        write(x.UC_X86_REG_EDX, 0)

    workers = {}

    def capture(index):
        # A separate AP context shares the same memory with the waiting BSP.
        bsp = u.context_save()
        write(x.UC_X86_REG_RSP, 0x50000 + index * 0x1000)
        write(x.UC_X86_REG_EAX, ids[index])
        assert run(CPU + 0xAD3, CPU + 0xB15) == CPU + 0xB15
        assert read(x.UC_X86_REG_EDI) == index
        # Skip the rendezvous delay, not the work-slot lookup or callback.
        assert run(CPU + 0xBC5, CPU + 0xC20) == PSP + 0xDC0
        smbase(index)
        assert run(PSP + 0xDC2, CPU + 0xC20) == CPU + 0xC20
        workers[index] = u.context_save()
        u.context_restore(bsp)

    def worker(index):
        bsp = u.context_save()
        u.context_restore(workers[index])
        # Resume at the release check following the *previous* callback.
        assert run(CPU + 0xC20) == PSP + 0x306B
        if ids[index] == target and scenario == "fault":
            # Model #GP delivery at WRMSR. Stop before the POST port write.
            sp = read(x.UC_X86_REG_RSP) - 48
            put(sp, 0)
            put(sp + 8, PSP + 0x306B)
            write(x.UC_X86_REG_RSP, sp)
            assert run(CPU + 0x1764, CPU + 0x17D7) == CPU + 0x17D7
            assert read(x.UC_X86_REG_AL) == 13
            assert cpu[0x17D9:0x17DB] == b"\xeb\xfe"
            u.context_restore(bsp)
            return
        vector(index, 0x11E8)
        assert run(PSP + 0x306D, CPU + 0xC20) == PSP + 0x4430
        assert run(PSP + 0x4432, CPU + 0xC20) == CPU + 0xC20
        assert not any(u.mem_read(CPU + 0x2020 + index * 16, 8))
        workers[index] = u.context_save()
        u.context_restore(bsp)

    def release(stuck=None):
        # Also test the best case for a hypothetical poster timeout: the
        # dispatcher immediately returns and every other worker leaves.
        write(x.UC_X86_REG_EDI, 0)
        write(x.UC_X86_REG_R15, CPU)
        assert run(CPU + 0xD4C) == CPU + 0xD6E
        bsp = u.context_save()
        for index, context in workers.items():
            if index != stuck:
                u.context_restore(context)
                assert run(CPU + 0xC20) == CPU + 0xD94
        u.context_restore(bsp)
        remaining = int.from_bytes(u.mem_read(CPU + 0x22A8, 4), "little")
        if stuck is None:
            assert remaining == 1
            assert run(CPU + 0xD6E) == CPU + 0xDA5
        else:
            assert remaining == 2
            for _ in range(1000):
                assert run(CPU + 0xD6E) == CPU + 0xD6E

    preserved = (x.UC_X86_REG_RBX, x.UC_X86_REG_RBP, x.UC_X86_REG_RDI, x.UC_X86_REG_R12)
    for reg in preserved:
        write(reg, 0xABCD0000 + reg)
    # Test the real guard around capture and vector installation. An allocation
    # failure should allow a retry, but a completed call must suppress repeats.
    entry_sp = STACK + 0x40
    write(x.UC_X86_REG_RSP, entry_sp)

    def begin():
        assert run(PSP + 0x54C, PSP + 0x61A) == locate
        put(read(x.UC_X86_REG_R8), 0x35000)
        write(x.UC_X86_REG_RAX, 0)
        assert run(locate) == alloc

    begin()
    write(x.UC_X86_REG_RAX, (1 << 63) | 9)  # EFI_OUT_OF_RESOURCES
    assert run(alloc, PSP + 0x61A) == PSP + 0x61A
    assert read(x.UC_X86_REG_RAX) == (1 << 63) | 14
    assert not u.mem_read(PSP + 0x5800, 1)[0]
    begin()
    assert read(x.UC_X86_REG_RDX) == n * 0x208
    put(read(x.UC_X86_REG_R8), pool)
    write(x.UC_X86_REG_RAX, 0)
    assert run(alloc) == PSP + 0xE7D
    smbase(0)
    pc = run(PSP + 0xE7F, PSP + 0x1428)
    for index in range(1, n):
        assert pc == CPU + 0xDE8
        assert read(x.UC_X86_REG_RDX) == 2 * index
        if ids[index] == target and scenario == "absent":
            wait_for_slot()
            return "capture blocked"
        capture(index)
        pc = run(pc, PSP + 0x1428)
    assert pc == PSP + 0x1428
    for i, base in enumerate(bases):
        record = pool + 0x208 * i
        assert int.from_bytes(u.mem_read(record, 8), "little") == base + 0xFE00
        assert u.mem_read(record + 8, 512) == bytes([ids[i] + 1]) * 512
    u.mem_write(STACK - 0x80, b"\xa5" * 0x78)
    assert run(PSP + 0x1428, PSP + 0x1475) == PSP + 0x1475
    saved = u.context_save()
    assert run(PSP + 0x1475, PSP + 0x14ED) == PSP + 0x14ED
    for arg in (x.UC_X86_REG_RCX, x.UC_X86_REG_RDX, x.UC_X86_REG_R8, x.UC_X86_REG_R9):
        assert read(arg) == saved.reg_read(arg)
    assert int.from_bytes(u.mem_read(STACK - 8, 8), "little") == 0xABCD0000 + x.UC_X86_REG_R12
    if candidate is not None:
        unused = (16 - n) * 8
        if unused:
            assert u.mem_read(STACK - 8 - unused, unused) == b"\xa5" * unused

    pc = run(PSP + 0x14ED)
    while pc == PSP + 0x150D:
        index = read(x.UC_X86_REG_RDX)
        requests.append(index)
        pc = run(pc)
        if pc == CPU + 0xDE8:
            assert 0 < index < n
            if ids[index] == target and scenario == "late":
                wait_for_slot()
            worker(index)
            if ids[index] == target and scenario == "fault":
                wait_for_slot()
                release(stuck=index)
                return "vector blocked"
            pc = run(pc)
        assert pc == PSP + 0x1510
        statuses.append(read(x.UC_X86_REG_RAX))
        pc = run(pc)
    assert pc == PSP + 0x1545
    vector(0, 0x1258)
    assert run(PSP + 0x1547, PSP + 0x4430) == PSP + 0x4430
    assert read(x.UC_X86_REG_RSP) == STACK
    assert run(PSP + 0x4432, PSP + 0x61A) == PSP + 0x61A
    assert u.mem_read(PSP + 0x5800, 1)[0] == 1
    assert read(x.UC_X86_REG_RSP) == entry_sp
    assert all(read(reg) == 0xABCD0000 + reg for reg in preserved)
    for _ in range(2):
        assert run(PSP + 0x54C, PSP + 0x61A) == PSP + 0x61A
        assert read(x.UC_X86_REG_RAX) == 0
        assert read(x.UC_X86_REG_RSP) == entry_sp
    expected = [i for i in ORIGINAL if i < n] if candidate else ORIGINAL[: n - 1]
    assert requests == expected
    assert statuses == [0 if i < n else INVALID_PARAMETER for i in expected]
    assert vectors == [ids[i] for i in expected if i < n] + [0]
    release()
    return requests, statuses, vectors


def main(root):
    psp = module(root, "139 AmdPspSmmV2",
                 "0228ebbd214ddd5afa3a0a62f3cee8554704558b68fc51fbfc3c59cc0de2b0db")
    cpu = module(root, "146 CpuSmm",
                 "60ac586e563192e6101a71b41e27ea1987a4124002f18702771b0a018d0e59f0")
    code = assemble()
    for n in range(1, 17):
        ids = list(range(n))
        if n == 12:
            ids = [*range(6), *range(8, 14)]
        before = replay(psp, cpu, ids)
        after = replay(psp, cpu, ids, code)
        assert sorted(after[2]) == ids and not any(after[1])
        if n == 12:
            assert set(ids) - set(before[2]) == {10, 12}
            stock_ids, stock_writes = ids, after[2]
            assert [i for i in stock_writes if i not in (10, 12)] == before[2]
            for missing in (10, 12):
                for order in (None, code):
                    assert replay(psp, cpu, ids, order, missing, "absent") == "capture blocked"
                assert replay(psp, cpu, ids, code, missing, "late") == after
                assert replay(psp, cpu, ids, code, missing, "fault") == "vector blocked"
                assert replay(psp, cpu, ids, None, missing, "fault") == before
                print(f"APIC {missing}: absence blocks both; delay recovers; #GP blocks candidate")
        if n == 16:
            assert before == after
            assert [i for i in before[2] if i in stock_ids] == stock_writes
            print(f"Unlocked writes restricted to stock APIC IDs: {stock_writes}")
        print(f"{n:2} threads: vectors {len(before[2])} -> {len(after[2])}; "
              f"candidate AP order {after[0]}")


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 2:
        sys.exit("usage: uv run replay-ap-order.py BOOTOPT.ROM.dump (no -O)")
    main(Path(sys.argv[1]))
