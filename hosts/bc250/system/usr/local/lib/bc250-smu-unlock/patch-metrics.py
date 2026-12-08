#!/usr/bin/python3
"""Guarded, volatile SMU telemetry patch for BC-250 BIOS P3.00."""
import json
import sys
from pathlib import Path
ROOT = Path('/usr/local/lib/bc250-smu-unlock')
sys.path.insert(0, str(ROOT))
from bc250_smu import Bc250Smu
from patcher import read_hex
from unlock import unlock

def main():
    check = sys.argv[1:] == ['--check']
    if sys.argv[1:] not in ([], ['--check']):
        raise RuntimeError('usage: bc250-smu-metrics-patch [--check]')
    bios = Path('/sys/class/dmi/id/bios_version').read_text().strip()
    if bios != 'P3.00':
        raise RuntimeError(f'unsupported BIOS {bios}; expected P3.00')
    patches = read_hex(ROOT / 'metrics-8core.hex')
    stock = json.loads((ROOT / 'stock-metrics-sites.json').read_text())
    smu = Bc250Smu()
    try:
        if not smu.alive() or smu._get_smu_version() != (1, 0x580600):
            raise RuntimeError('SMU unavailable or unsupported version; expected 88.6.0')
        current = [(a, smu.smu_read_bytes(a, len(new)), new) for a, new in patches]
        for a, old, new in current:
            if old not in (bytes.fromhex(stock[hex(a)]), new):
                raise RuntimeError(f'unexpected firmware bytes at 0x{a:05x}: {old.hex()}; refusing writes')
        pending = [(a, new) for a, old, new in current if old != new]
        if check:
            print(f'{len(current)-len(pending)}/{len(current)} telemetry patch sites verified')
            return 1 if pending else 0
        if pending:
            unlock(smu)
            for a, new in pending:
                smu.smu_write_bytes(a, new)
                if smu.smu_read_bytes(a, len(new)) != new:
                    raise RuntimeError(f'patch verification failed at 0x{a:05x}')
        for a, new in patches:
            if smu.smu_read_bytes(a, len(new)) != new:
                raise RuntimeError(f'final verification failed at 0x{a:05x}')
        if not smu.alive():
            raise RuntimeError('SMU alive check failed')
        print(f'All {len(patches)} eight-core telemetry patch sites verified; SMU alive. No flash writes.')
        return 0
    finally:
        smu.close()

if __name__ == '__main__':
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
