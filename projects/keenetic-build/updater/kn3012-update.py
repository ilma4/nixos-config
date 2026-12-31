#!/opt/bin/python3
"""KN-3012 4.9-ndm-5/4.9-ndm-6 dual-slot updater. Default is read-only preflight.
Hardware flashing has NOT been validated. See README.md before use.

Use --remote [SSH_HOST] to run the same checks and writes from a host over SSH
without installing Python on the router.
"""
import argparse
import dataclasses
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib

CHUNK = 128 * 1024
MAX_IMAGE = 0x1ce0000
AUDITED_KERNEL_RELEASES = {'4.9-ndm-5', '4.9-ndm-6'}
GEOMETRY = {'Firmware_1': (0x60000, 0x1ee0000),
            'Config_1': (0x1f40000, 0x80000),
            'U-State': (0x3ae0000, 0x20000),
            'Firmware_2': (0x3b40000, 0x1ee0000),
            'Config_2': (0x5a20000, 0x80000),
            'Storage_A': (0x2000000, 0x1ae0000),
            'Storage_B': (0x5aa0000, 0x1b40000)}

class Refused(RuntimeError):
    pass

def require(condition, message):
    if not condition:
        raise Refused(message)

@dataclasses.dataclass(frozen=True)
class Partition:
    name: str
    index: int
    offset: int
    size: int
    erase: int
    flags: int
    kind: str

@dataclasses.dataclass(frozen=True)
class Plan:
    current: int
    target: int
    state: dict
    parts: dict
    image_size: int
    image_hash: str

def digest(f, length):
    f.seek(0)
    h = hashlib.sha256()
    left = length
    while left:
        chunk = f.read(min(CHUNK, left))
        require(bool(chunk), 'Unexpected end of input during verification')
        h.update(chunk)
        left -= len(chunk)
    return h.hexdigest()

def verify_image(f, expected_hash):
    require(re.fullmatch(r'[0-9a-fA-F]{64}', expected_hash), 'Supply an explicit 64-digit SHA-256')
    size = os.fstat(f.fileno()).st_size
    require(4096 < size <= MAX_IMAGE, 'Image size outside the supported KN-3012 limit')
    require(digest(f, size) == expected_hash.lower(), 'Image SHA-256 mismatch')
    f.seek(0)
    header = f.read(64)
    fields = struct.unpack('>7I4B32s', header)
    magic, hcrc, _, kernel_size, _, _, dcrc, osid, arch, itype, comp, name = fields
    require(magic == 0x27051956 and name.split(b'\0', 1)[0] == b'KN-3012', 'Not a KN-3012 uImage')
    require((osid, arch, itype, comp) == (5, 5, 2, 3), 'Unexpected kernel image format')
    masked = header[:4] + b'\0' * 4 + header[8:]
    require(zlib.crc32(masked) == hcrc, 'Kernel header checksum mismatch')
    require(0 < kernel_size < size - 124, 'Invalid kernel length')
    crc = 0
    left = kernel_size
    while left:
        chunk = f.read(min(left, CHUNK))
        require(bool(chunk), 'Truncated kernel')
        crc = zlib.crc32(chunk, crc)
        left -= len(chunk)
    require(crc == dcrc, 'Kernel payload checksum mismatch')
    f.seek(-60, os.SEEK_END)
    tail_magic, device, version, tail_crc = struct.unpack('>4sI48s4s', f.read(60))
    require(tail_magic == b'ZNBG' and device == 0x12308000, 'Wrong SDK trailer/device ID')
    require(version.split(b'\0', 1)[0].startswith(b'KN-3012 '), 'Wrong trailer board')
    f.seek(0)
    crc = 0
    left = size - 60
    while left:
        chunk = f.read(min(left, CHUNK))
        require(bool(chunk), 'Truncated image')
        crc = zlib.crc32(chunk, crc)
        left -= len(chunk)
    require((crc ^ 0xffffffff) == int.from_bytes(tail_crc, 'little'), 'Firmware trailer checksum mismatch')
    return size, expected_hash.lower()

def rci_get(path):
    # Do not consult proxy settings for the local NDM endpoint.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:79/rci/' + path, timeout=10) as response:
        value = json.load(response)
    require(isinstance(value, dict), 'Unexpected RCI response')
    return value

class Device:
    def __init__(self):
        require(os.geteuid() == 0, 'Run from the router root shell')
        require(platform.system() == 'Linux' and platform.machine().startswith('mips'), 'Only a MIPS Linux router is supported')
        require(platform.release() in AUDITED_KERNEL_RELEASES, 'Kernel release not audited by this updater')
        require(rci_get('show/version').get('hw_id') == 'KN-3012', 'Router is not KN-3012')
        require(rci_get('components/auto-update').get('disable') is True,
                'Disable automatic firmware updates in the router UI first')
        require(Path('/lib/libndmOpkg.so').is_file(), 'Custom OPKG integration is not present')
        lock_dir = Path('/var/lock')
        lock_dir.mkdir(parents=True, exist_ok=True)
        self.lock = open(lock_dir / 'kn3012-update.lock', 'a')
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def state(self):
        return {key: int((Path('/proc/dual_image') / key).read_text().strip())
                for key in ('boot_current', 'boot_active', 'boot_backup', 'boot_fails')}

    def partitions(self):
        result = {}
        for line in Path('/proc/mtd').read_text().splitlines():
            m = re.fullmatch(r'mtd(\d+): ([0-9a-fA-F]+) ([0-9a-fA-F]+) "([^"]+)"', line)
            if not m:
                continue
            index, size, erase, name = m.groups()
            require(name not in result, 'Duplicate partition name')
            base = Path('/sys/class/mtd') / ('mtd' + index)
            result[name] = Partition(name, int(index), int((base/'offset').read_text()),
                                     int(size, 16), int(erase, 16),
                                     int((base/'flags').read_text().strip(), 0),
                                     (base/'type').read_text().strip())
        return result

    def open_partition(self, p, write=False):
        node = Path('/dev') / (('mtdblock' if write else 'mtd') + str(p.index))
        fd = os.open(node, (os.O_RDWR | os.O_EXCL if write else os.O_RDONLY) | os.O_NOFOLLOW)
        info = os.fstat(fd)
        valid = (stat.S_ISBLK(info.st_mode) and os.major(info.st_rdev) == 31
                 and os.minor(info.st_rdev) == p.index) if write else (
                 stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) == 90
                 and os.minor(info.st_rdev) == 2 * p.index)
        if not valid:
            os.close(fd)
            raise Refused('Unexpected MTD device')
        return os.fdopen(fd, 'r+b' if write else 'rb', buffering=0)

    def write_partition(self, p, source, length):
        source.seek(0)
        with self.open_partition(p, True) as target:
            left = length
            while left:
                chunk = source.read(min(left, CHUNK))
                require(bool(chunk), 'Short source read')
                view = memoryview(chunk)
                while view:
                    written = target.write(view)
                    require(written and written > 0, 'Short flash write')
                    view = view[written:]
                left -= len(chunk)
            os.fsync(target.fileno())

    def verify_partition(self, p, length, expected):
        with self.open_partition(p) as f:
            require(digest(f, length) == expected, 'Flash readback verification failed: ' + p.name)

    def verify_persistent_state(self, parts, expected):
        with self.open_partition(parts['U-State']) as f:
            data = f.read(8)
        require(len(data) == 8, 'Short U-State read')
        magic, version, active, backup, fails = struct.unpack('>4s4B', data)
        require(magic == b'USTA' and version == 1, 'Unknown persistent boot-state format')
        require((active, backup, fails) == (expected['boot_active'], expected['boot_backup'], expected['boot_fails']),
                'Persistent boot-state readback mismatch')

    def set_state(self, key, value):
        require(key in ('boot_active', 'boot_backup', 'boot_fails'), 'Invalid boot-state field')
        with open(Path('/proc/dual_image') / key, 'w') as f:
            f.write(str(value) + '\n')
        require(self.state()[key] == value, 'Boot-state readback mismatch: ' + key)

    def commit(self):
        with open('/proc/dual_image/commit', 'w') as f:
            f.write('1\n')

    def sync(self):
        os.sync()


class RemoteStreamReader:
    """File-like reader for a length-limited SSH stdout stream."""
    def __init__(self, proc, length, description):
        self.proc = proc
        self.length = length
        self.description = description
        self.position = 0
        self.closed = False

    def read(self, size=-1):
        if self.closed:
            raise ValueError('I/O operation on closed file')
        remaining = self.length - self.position
        if remaining <= 0:
            return b''
        if size is None or size < 0 or size > remaining:
            size = remaining
        chunk = self.proc.stdout.read(size)
        if not chunk:
            return b''
        self.position += len(chunk)
        return chunk

    def seek(self, offset, whence=0):
        if whence == 0 and offset == 0 and self.position == 0:
            return 0
        raise OSError('Remote stream is not seekable: ' + self.description)

    def _close_streams(self):
        try:
            self.proc.stdout.close()
        except (AttributeError, OSError):
            pass
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except (AttributeError, OSError):
            pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.position < self.length:
            try:
                self.proc.kill()
            except OSError:
                pass
        self._close_streams()
        try:
            returncode = self.proc.wait()
        except OSError as error:
            raise Refused('Remote read failed: ' + self.description + ': ' + str(error)) from error
        try:
            stderr = self.proc.stderr.read().decode('utf-8', 'replace').strip()
            self.proc.stderr.close()
        except (AttributeError, OSError):
            stderr = ''
        if self.position == self.length and returncode != 0:
            raise Refused('Remote read failed (%d): %s: %s' % (returncode, self.description, stderr))

    def _close_quietly(self):
        self.closed = True
        try:
            self.proc.kill()
        except (AttributeError, OSError):
            pass
        self._close_streams()
        try:
            if self.proc.stderr is not None:
                self.proc.stderr.close()
            self.proc.wait()
        except (AttributeError, OSError):
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close()
        else:
            self._close_quietly()
        return False


class SSHTransport:
    """Transport that executes shell commands on the router over OpenSSH."""
    def __init__(self, host):
        ssh = shutil.which('ssh')
        require(ssh is not None, 'ssh executable not found on this host')
        require(bool(host), 'SSH host must not be empty')
        self.host = host
        self.ssh = ssh

    def _argv(self, script):
        return [self.ssh, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                '-o', 'LogLevel=ERROR', '--', self.host, script]

    def _run(self, script, input_data=None):
        try:
            result = subprocess.run(self._argv(script), input=input_data,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as error:
            raise Refused('SSH connection failed: ' + str(error)) from error
        if result.returncode != 0:
            message = result.stderr.decode('utf-8', 'replace').strip()
            raise Refused('Remote command failed (%d): %s' % (result.returncode, message or script))
        return result.stdout

    def _popen(self, script, *, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL):
        try:
            return subprocess.Popen(self._argv(script), stdin=stdin, stdout=stdout,
                                    stderr=subprocess.PIPE)
        except OSError as error:
            raise Refused('SSH command failed: ' + str(error)) from error

    def read_text(self, path):
        return self._run('exec /bin/cat ' + shlex.quote(path)).decode('utf-8', 'replace')

    def rci_get(self, path):
        url = 'http://127.0.0.1:79/rci/' + path
        data = self._run('exec /bin/wget -qO- ' + shlex.quote(url))
        try:
            value = json.loads(data.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise Refused('Unexpected RCI response') from error
        require(isinstance(value, dict), 'Unexpected RCI response')
        return value

    def file_exists(self, path):
        out = self._run('if [ -f ' + shlex.quote(path) + ' ]; then printf yes; fi')
        return out == b'yes'

    def list_mtd(self):
        return self._run('exec /bin/cat /proc/mtd').decode('utf-8', 'replace')

    def read_mtd_attrs(self):
        script = (
            'for d in /sys/class/mtd/mtd*; do '
            'n=${d##*mtd}; '
            'case "$n" in ""|*[!0-9]*) continue;; esac; '
            'o=$(/bin/cat "$d/offset") || exit 1; '
            's=$(/bin/cat "$d/size") || exit 1; '
            'e=$(/bin/cat "$d/erasesize") || exit 1; '
            'f=$(/bin/cat "$d/flags") || exit 1; '
            't=$(/bin/cat "$d/type") || exit 1; '
            'printf "%s|%s|%s|%s|%s|%s\\n" "$n" "$o" "$s" "$e" "$f" "$t"; '
            'done'
        )
        out = self._run(script).decode('utf-8', 'replace')
        attrs = {}
        for line in out.splitlines():
            parts = line.split('|')
            if len(parts) != 6:
                raise Refused('Unexpected MTD sysfs output')
            index, offset, size, erase, flags, kind = parts
            try:
                attrs[int(index)] = {
                    'offset': int(offset), 'size': int(size), 'erasesize': int(erase),
                    'flags': int(flags, 0), 'type': kind,
                }
            except ValueError as error:
                raise Refused('Unexpected MTD sysfs output') from error
        return attrs

    def check_device_node(self, path, block, major, minor):
        out = self._run('exec /bin/ls -l ' + shlex.quote(path)).decode('utf-8', 'replace').strip()
        match = re.match(r'^([bc])[-rwxstST]{9}\s+\d+\s+\S+\s+\S+\s+(\d+),\s*(\d+)\s+', out)
        require(match is not None, 'Unexpected MTD device node: ' + path)
        expected_type = 'b' if block else 'c'
        require(match.group(1) == expected_type and int(match.group(2)) == major
                and int(match.group(3)) == minor, 'Unexpected MTD device')

    def open_read(self, path, length):
        script = 'exec /bin/head -c %d %s' % (length, shlex.quote(path))
        proc = self._popen(script, stdout=subprocess.PIPE)
        return RemoteStreamReader(proc, length, path)

    def write_stream(self, path, source, length):
        script = 'exec /bin/dd of=%s bs=131072 conv=fsync' % shlex.quote(path)
        proc = self._popen(script, stdin=subprocess.PIPE)
        returncode = None
        try:
            source.seek(0)
            left = length
            while left:
                chunk = source.read(min(CHUNK, left))
                require(bool(chunk), 'Short source read')
                proc.stdin.write(chunk)
                left -= len(chunk)
            proc.stdin.close()
            returncode = proc.wait()
        except BrokenPipeError as error:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                returncode = proc.wait()
            except OSError:
                returncode = -1
            stderr = proc.stderr.read().decode('utf-8', 'replace').strip()
            raise OSError('Remote flash write failed: ' + (stderr or str(error))) from error
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
            raise
        stderr = proc.stderr.read().decode('utf-8', 'replace').strip()
        proc.stderr.close()
        if returncode != 0:
            raise OSError('Remote flash write failed (%d): %s' % (returncode, stderr))

    def write_text(self, path, text):
        self._run('exec /bin/cat > ' + shlex.quote(path), input_data=text.encode('utf-8'))

    def sync(self):
        self._run('exec /bin/sync')


class RemoteDevice:
    """Router device interface used over SSH; API-compatible with Device."""
    def __init__(self, transport):
        self.transport = transport
        self._verified_nodes = set()
        status = transport.read_text('/proc/self/status')
        uid_match = re.search(r'^Uid:\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$', status, re.M)
        require(uid_match is not None and all(int(v) == 0 for v in uid_match.groups()),
                'Run from the router root shell')
        version_text = transport.read_text('/proc/version')
        release_match = re.search(r'Linux version (\S+)', version_text)
        require(release_match is not None and release_match.group(1) in AUDITED_KERNEL_RELEASES,
                'Kernel release not audited by this updater')
        require('mips' in transport.read_text('/proc/cpuinfo').lower(),
                'Only a MIPS Linux router is supported')
        require(transport.rci_get('show/version').get('hw_id') == 'KN-3012', 'Router is not KN-3012')
        require(transport.rci_get('components/auto-update').get('disable') is True,
                'Disable automatic firmware updates in the router UI first')
        require(transport.file_exists('/lib/libndmOpkg.so'), 'Custom OPKG integration is not present')

    def check_storage(self):
        mounts = self.transport.read_text('/proc/mounts').splitlines()
        require(any(len(v := line.split()) > 2 and v[1] == '/storage' and v[2] == 'ubifs'
                    for line in mounts), 'Expected UBIFS at /storage')

    def _ensure_node(self, p, write):
        key = (p.index, write)
        if key in self._verified_nodes:
            return
        if write:
            self.transport.check_device_node('/dev/mtdblock%d' % p.index, True, 31, p.index)
        else:
            self.transport.check_device_node('/dev/mtd%d' % p.index, False, 90, 2 * p.index)
        self._verified_nodes.add(key)

    def state(self):
        result = {}
        for key in ('boot_current', 'boot_active', 'boot_backup', 'boot_fails'):
            value = self.transport.read_text('/proc/dual_image/' + key).strip()
            try:
                result[key] = int(value)
            except ValueError as error:
                raise Refused('Invalid boot state value: ' + key) from error
        return result

    def partitions(self):
        result = {}
        attrs = self.transport.read_mtd_attrs()
        for line in self.transport.list_mtd().splitlines():
            match = re.fullmatch(r'mtd(\d+): ([0-9a-fA-F]+) ([0-9a-fA-F]+) "([^"]+)"', line)
            if not match:
                continue
            index, size, erase, name = match.groups()
            index = int(index)
            require(name not in result, 'Duplicate partition name')
            require(index in attrs, 'Missing MTD attributes: mtd%d' % index)
            attr = attrs[index]
            require(int(size, 16) == attr['size'] and int(erase, 16) == attr['erasesize'],
                    'MTD table/sysfs mismatch: ' + name)
            result[name] = Partition(name, index, attr['offset'], attr['size'],
                                     attr['erasesize'], attr['flags'], attr['type'])
        return result

    def open_partition(self, p, write=False):
        require(not write, 'Remote write uses write_partition')
        self._ensure_node(p, False)
        return self.transport.open_read('/dev/mtd%d' % p.index, p.size)

    def write_partition(self, p, source, length):
        require(length <= p.size, 'Write exceeds partition size')
        self._ensure_node(p, True)
        self.transport.write_stream('/dev/mtdblock%d' % p.index, source, length)

    def verify_partition(self, p, length, expected):
        self._ensure_node(p, False)
        with self.transport.open_read('/dev/mtd%d' % p.index, length) as f:
            actual = digest(f, length)
        require(actual == expected, 'Flash readback verification failed: ' + p.name)

    def verify_persistent_state(self, parts, expected):
        p = parts['U-State']
        self._ensure_node(p, False)
        with self.transport.open_read('/dev/mtd%d' % p.index, 8) as f:
            data = f.read(8)
        require(len(data) == 8, 'Short U-State read')
        magic, version, active, backup, fails = struct.unpack('>4s4B', data)
        require(magic == b'USTA' and version == 1, 'Unknown persistent boot-state format')
        require((active, backup, fails) == (expected['boot_active'], expected['boot_backup'], expected['boot_fails']),
                'Persistent boot-state readback mismatch')

    def set_state(self, key, value):
        require(key in ('boot_active', 'boot_backup', 'boot_fails'), 'Invalid boot-state field')
        self.transport.write_text('/proc/dual_image/' + key, str(value) + '\n')
        require(self.state()[key] == value, 'Boot-state readback mismatch: ' + key)

    def commit(self):
        self.transport.write_text('/proc/dual_image/commit', '1\n')

    def sync(self):
        self.transport.sync()


def plan_update(device, size, sha):
    state = device.state()
    current = state['boot_current']
    require(current in (1, 2), 'Invalid current slot')
    target = 3 - current
    # boot_active must acknowledge the running slot. boot_backup is the
    # fallback/previous slot and is valid as either slot number; the kernel
    # only uses it to derive the current slot when boot_active is 0.
    require(state['boot_active'] == current and state['boot_backup'] in (current, target)
            and state['boot_fails'] == 0,
            'Boot state is not a settled, healthy dual-slot state')
    parts = device.partitions()
    for name, geometry in GEOMETRY.items():
        require(name in parts, 'Required partition missing: ' + name)
        p = parts[name]
        require((p.offset, p.size) == geometry and p.erase == 0x20000 and p.kind == 'nand',
                'Unaudited geometry: ' + name)
        require(p.flags & 0x400, 'Partition not writable: ' + name)
    require('Storage' in parts, 'Merged internal storage partition missing')
    require(parts['Storage'].size == parts['Storage_A'].size + parts['Storage_B'].size,
            'Unexpected merged storage size')
    device.verify_persistent_state(parts, state)
    require(size <= parts['Firmware_' + str(target)].size, 'Image does not fit inactive slot')
    return Plan(current, target, state, parts, size, sha)


def backup_configs(device, plan, directory):
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    (directory/'plan.json').write_text(json.dumps(dataclasses.asdict(plan), indent=2) + '\n')
    hashes = {}
    for slot in (1, 2):
        p = plan.parts['Config_' + str(slot)]
        path = directory / ('Config_' + str(slot) + '.bin')
        with device.open_partition(p) as source, open(path, 'xb') as dest:
            left = p.size
            while left:
                chunk = source.read(min(left, CHUNK))
                require(bool(chunk), 'Short configuration backup')
                dest.write(chunk)
                left -= len(chunk)
            dest.flush()
            os.fsync(dest.fileno())
        with open(path, 'rb') as f:
            hashes[slot] = digest(f, p.size)
        device.verify_partition(p, p.size, hashes[slot])
    (directory/'config-hashes.json').write_text(json.dumps(hashes, indent=2) + '\n')
    os.sync()
    return hashes


def apply_update(device, plan, image, backup_dir):
    """No slot mutation until firmware AND config readback succeed."""
    require(plan_update(device, plan.image_size, plan.image_hash) == plan, 'Layout/state changed')
    hashes = backup_configs(device, plan, backup_dir)
    fw = plan.parts['Firmware_' + str(plan.target)]
    cfg = plan.parts['Config_' + str(plan.target)]
    device.write_partition(fw, image, plan.image_size)
    device.verify_partition(fw, plan.image_size, plan.image_hash)
    # Detect changes to the input and active settings during the long write.
    require(digest(image, plan.image_size) == plan.image_hash, 'Input image changed')
    active_cfg = plan.parts['Config_' + str(plan.current)]
    device.verify_partition(active_cfg, active_cfg.size, hashes[plan.current])
    with open(backup_dir / ('Config_' + str(plan.current) + '.bin'), 'rb') as snapshot:
        device.write_partition(cfg, snapshot, cfg.size)
    device.verify_partition(cfg, cfg.size, hashes[plan.current])
    require(plan_update(device, plan.image_size, plan.image_hash) == plan, 'Layout/state changed before commit')
    state_changed = False
    commit_started = False
    try:
        state_changed = True
        device.set_state('boot_backup', plan.current)
        device.set_state('boot_active', 0)
        expected = dict(boot_current=plan.current, boot_active=0,
                        boot_backup=plan.current, boot_fails=0)
        require(device.state() == expected, 'Staged boot state mismatch')
        device.sync()
        commit_started = True
        device.commit()
        require(device.state() == expected, 'Committed boot-state readback mismatch')
        device.verify_persistent_state(plan.parts, expected)
    except Exception as e:
        if state_changed and not commit_started:
            try:
                for key in ('boot_active', 'boot_backup', 'boot_fails'):
                    device.set_state(key, plan.state[key])
            except Exception:
                raise Refused('Could not restore in-memory boot state; do not reboot') from e
        if commit_started:
            raise Refused('Boot-state commit failed or is uncertain; do not reboot. Keep the router powered and inspect state.') from e
        raise
    return plan.target


def storage_path(path):
    storage = Path('/storage')
    require(storage.is_dir() and os.path.ismount(storage), '/storage is not mounted')
    path = path.resolve(strict=True)
    require(path.is_relative_to(storage.resolve()), 'Image must be on internal /storage')
    # Reject tmpfs/RAM storage and unexpected mount arrangements.
    mounts = Path('/proc/mounts').read_text().splitlines()
    require(any(len(v := line.split()) > 2 and v[1] == '/storage' and v[2] == 'ubifs'
                for line in mounts), 'Expected UBIFS at /storage')
    require(path.stat().st_dev == storage.stat().st_dev, 'Image is on a different filesystem')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('--sha256', required=True, help='Trusted SHA-256 of the intended firmware image')
    parser.add_argument('--apply', action='store_true', help='WRITE the inactive slot; never reboots automatically')
    parser.add_argument('--remote', '--remote-host', nargs='?', const='keenetic',
                        metavar='SSH_HOST', dest='remote',
                        help='Run device operations over SSH (default SSH host: keenetic)')
    parser.add_argument('--backup-dir', type=Path,
                        help='Local parent directory for remote-mode backups (default: ~/.local/state/kn3012-updater)')
    args = parser.parse_args()
    if args.backup_dir is not None and args.remote is None:
        parser.error('--backup-dir requires --remote')
    os.umask(0o077)
    if args.remote is not None:
        device = RemoteDevice(SSHTransport(args.remote))
        device.check_storage()
        image_path = args.image.resolve(strict=True)
    else:
        device = Device()
        image_path = storage_path(args.image)
    fd = os.open(image_path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), 'Image must be a regular file')
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, 'rb', buffering=0) as image:
        fcntl.flock(image, fcntl.LOCK_EX | fcntl.LOCK_NB)
        size, sha = verify_image(image, args.sha256)
        plan = plan_update(device, size, sha)
        report = {'mode': 'apply' if args.apply else 'check-only',
                  'current_slot': plan.current, 'target_slot': plan.target,
                  'image_size': size, 'sha256': sha,
                  'firmware_target': plan.parts['Firmware_' + str(plan.target)].name}
        if args.remote is not None:
            report['remote'] = args.remote
        print(json.dumps(report, indent=2), flush=True)
        if not args.apply:
            print('Preflight passed. No flash writes or boot-state changes were made.')
            return
        if args.remote is not None:
            backup_root = args.backup_dir or (Path.home() / '.local' / 'state' / 'kn3012-updater')
            backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            backups = backup_root / ('kn3012-backup-' + str(time.time_ns()))
        else:
            # Config backups need 1 MiB plus a reserve; firmware source remains in place.
            vfs = os.statvfs('/storage')
            require(vfs.f_bavail * vfs.f_frsize >= 4 * 1024 * 1024, 'At least 4 MiB free on /storage is required')
            backups = Path('/storage') / ('kn3012-backup-' + str(time.time_ns()))
        target = apply_update(device, plan, image, backups)
        print('Verified firmware and configuration. Slot %d selected for next boot.' % target)
        print('Backups: ' + str(backups))
        print('No reboot performed. Reboot manually when ready.')

if __name__ == '__main__':
    try:
        main()
    except (Refused, OSError, ValueError, urllib.error.URLError) as e:
        print('STOPPED: ' + str(e), file=sys.stderr)
        sys.exit(1)
