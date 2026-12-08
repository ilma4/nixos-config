#!/usr/bin/env python3
"""Read-only RAM snapshots; run as root for slab and oomd PSS details."""
import argparse
import datetime
import json
import os
from pathlib import Path
import statistics
import subprocess
import time

DEFAULT = Path('/var/lib/kernel-memory-audit')


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError as exc:
        return {'error': str(exc)}


def fields(path):
    text = read(path)
    if not isinstance(text, str):
        return text
    result = {}
    for line in text.splitlines():
        parts = line.replace(':', '').split()
        if len(parts) > 1 and parts[1].isdigit():
            result[parts[0]] = int(parts[1])
    return result


def command(*args):
    p = subprocess.run(args, text=True, capture_output=True)
    return p.stdout.strip() or p.stderr.strip()


def sample():
    mem = fields('/proc/meminfo')
    slabs = {}
    text = read('/proc/slabinfo')
    if isinstance(text, str):
        for line in text.splitlines()[2:]:
            f = line.split()
            if len(f) >= 6:
                slabs[f[0]] = dict(active=int(f[1]), objects=int(f[2]),
                                    object_bytes=int(f[3]), pages_per_slab=int(f[5]))
    pid = command('systemctl', 'show', 'systemd-oomd.service', '-p', 'MainPID', '--value')
    return dict(uptime_seconds=float(Path('/proc/uptime').read_text().split()[0]),
                meminfo_kib=mem, slabs=slabs,
                oomd_pss_kib=fields(f'/proc/{pid}/smaps_rollup').get('Pss', 0),
                oomd_memory_current=read('/sys/fs/cgroup/system.slice/systemd-oomd.service/memory.current'))


def capture(directory, label):
    directory.mkdir(parents=True, exist_ok=True)
    out = directory / (label + '.json')
    if out.exists():
        raise SystemExit(f'Refusing to overwrite {out}')
    boot_id = read('/proc/sys/kernel/random/boot_id')
    if label == 'after-reboot':
        before = json.loads((directory / 'before.json').read_text())
        if before['boot_id'] == boot_id:
            raise SystemExit('Reboot required before after-reboot capture')
        args = Path('/proc/cmdline').read_text().split()
        if not {'cgroup_disable=memory', 'psi=0'}.issubset(args):
            raise SystemExit('Required boot parameters are missing')
        if 'memory' in str(read('/sys/fs/cgroup/cgroup.controllers')).split():
            raise SystemExit('Memory controller is still available')
        if command('systemctl', 'is-active', 'systemd-oomd.service') == 'active':
            raise SystemExit('systemd-oomd is still active')
        # PSI files can remain present but return EOPNOTSUPP when disabled.
        if isinstance(read('/proc/pressure/memory'), str):
            raise SystemExit('PSI remains readable; check disablement')
    samples = []
    for i in range(15):
        samples.append(sample())
        if i < 14:
            time.sleep(1)
    keys = samples[0]['meminfo_kib']
    medians = {k: statistics.median(s['meminfo_kib'][k] for s in samples) for k in keys}
    data = dict(timestamp=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                boot_id=boot_id, kernel=os.uname().release,
                cmdline=read('/proc/cmdline'), controllers=read('/sys/fs/cgroup/cgroup.controllers'),
                psi=read('/proc/pressure/memory'),
                oomd_status=command('systemctl', 'show', 'systemd-oomd.service',
                                    '-p', 'ActiveState', '-p', 'UnitFileState'),
                medians_kib=medians, samples=samples)
    with out.open('x') as f:
        json.dump(data, f, indent=2)
        f.write('\n')
    print(out)
    if label == 'after-reboot':
        compare(directory)


def compare(directory):
    before = json.loads((directory / 'before.json').read_text())
    after = json.loads((directory / 'after-reboot.json').read_text())
    lines = ['Memory comparison: 15 samples per snapshot, one second apart.',
             'Positive delta means lower usage after reboot (except MemTotal/MemAvailable).',
             'Observed deltas are not isolated causal savings: workload and cache differ.',
             'VmallocUsed overlaps other categories; do not add the rows.',
             'For a controlled result, repeat equivalent workloads across both boot configurations.',
             f"Before kernel: {before['kernel']}; after kernel: {after['kernel']}",
             f"Before uptime: {before['samples'][0]['uptime_seconds']:.0f}s; "
             f"after uptime: {after['samples'][0]['uptime_seconds']:.0f}s", '',
             f"{'Metric':<20} {'Before MiB':>12} {'After MiB':>12} {'Delta MiB':>12}"]
    for k in ['MemTotal', 'MemAvailable', 'Slab', 'SReclaimable', 'SUnreclaim',
              'KernelStack', 'PageTables', 'SecPageTables', 'Percpu', 'VmallocUsed',
              'AnonPages', 'Cached', 'Buffers', 'Shmem', 'Zswap', 'GPUActive']:
        b = before['medians_kib'].get(k, 0) / 1024
        a = after['medians_kib'].get(k, 0) / 1024
        delta = a-b if k in ['MemTotal', 'MemAvailable'] else b-a
        lines.append(f'{k:<20} {b:12.3f} {a:12.3f} {delta:12.3f}')
    pss = statistics.median(s['oomd_pss_kib'] for s in before['samples']) / 1024
    lines += ['', f'Before oomd proportional process memory: {pss:.3f} MiB.',
              'This is process memory, not an exact measure of RAM returned to the system.']
    if before['kernel'] != after['kernel']:
        lines.append('WARNING: Kernel versions differ; comparison is confounded.')
    result = '\n'.join(lines) + '\n'
    (directory / 'comparison.txt').write_text(result)
    print(result)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['before', 'after-oomd', 'after-reboot', 'compare'])
    p.add_argument('--directory', type=Path, default=DEFAULT)
    args = p.parse_args()
    if args.action == 'compare':
        compare(args.directory)
    else:
        capture(args.directory, args.action)
