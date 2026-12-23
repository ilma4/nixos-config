from datetime import timedelta
import re
import socket


GITHUB_KEY_JOB = "github-keys"
KEY_JOBS = ("bc250-keys", "keenetic-keys", "hetzner-keys", GITHUB_KEY_JOB)
KEY_CLEANUP_SUFFIX = "-remove-extra"
KEY_CLEANUP_JOBS = {name + KEY_CLEANUP_SUFFIX: name for name in KEY_JOBS}
ALL_KEY_JOBS = tuple(job for cleanup, add in KEY_CLEANUP_JOBS.items() for job in (add, cleanup))
KEY_SELECTIONS = {"keys": KEY_JOBS, "keys-remove-extra": tuple(KEY_CLEANUP_JOBS)}
EXTRAS = (*ALL_KEY_JOBS, "tailscale", "kindle", "recovery")
LOCAL = "local:" + socket.gethostname()
BC250_JOB = "bc250"
NIX_HOSTS = (LOCAL, "nas", "quicksilver")
HOSTS = (*NIX_HOSTS, BC250_JOB)
AUDIT_HOSTS = ("msi-modern", "quicksilver", "nas")
AUDIT_CONFIGS = {"zed": AUDIT_HOSTS, "pi": (*AUDIT_HOSTS, "android-vm")}
AUDIT_APPS = tuple(AUDIT_CONFIGS)
TARGET_GROUPS = {
    BC250_JOB: ("bc250", "config"),
    "kindle": ("kindle", "config"),
    "recovery": ("bc250", "recovery"),
}
BC250 = "ilma4@bc250"
KINDLE = "root@192.168.1.78"
KINDLE_PORT = "2222"
KINDLE_SSH_DIR = "/mnt/us/koreader/settings/SSH"
KEENETIC = "admin@192.168.1.1"
RECOVERY_PARTITION = "/dev/nvme0n1p3"
HETZNER = "u478838@u478838.your-storagebox.de"
REV_RE = re.compile(r"[0-9a-f]{40}")
STATUS_ERRORS = ("unknown", "unavailable")
TAILSCALE_STATUS_TTL = timedelta(days=30)
