# Home Assistant → Keenetic over SSH

The built-in `keenetic_ndms2` integration still speaks Telnet, but only to
`127.0.0.1:2323` on the NAS. The adapter checks a separate local password and
runs only the integration's read-only queries over SSH to the router on
port 2222. The NAS firewall rejects connections to the loopback port from
outside the Home Assistant container's systemd slice. Home Assistant keeps
host networking for discovery, and the router SSH private key is not mounted
in the container.

The P-384 key and the adapter password are in
`secrets/home-assistant-keenetic.yaml`. The router entry is managed by
`protected-ssh-keys.keenetic-keys` in `constants.nix`: it pins the NAS source
address, disables SSH forwarding/PTYs, and permits only the known commands.
The adapter pins the router's SSH host key; verify any replacement out of band.

## Rollout

From the repository, install the router key and deploy the NAS configuration:

```sh
./utils/deploy-all.py keenetic-keys
./utils/deploy-all.py nas.config
```

Make sure the NAS deploy selects the revision containing these changes:
`deploy-all.py` uses `@-` for Nix hosts while the working copy is dirty.

Leave Telnet enabled on the router for now. On the NAS, check the adapter and
confirm the HA container is in the dedicated slice:

```sh
systemctl is-active home-assistant-keenetic-guard home-assistant-keenetic
pid=$(sudo podman inspect home-assistant --format '{{.State.Pid}}')
cat "/proc/$pid/cgroup"
```

The cgroup path should start with `/homeassistant.slice/`. Check that the
adapter can fetch the router version from inside the container, without
printing either credential:

```sh
sudo podman exec -i home-assistant python -c '
import sys
from ndms2_client import Client, TelnetConnection
conn = TelnetConnection("127.0.0.1", 2323, "home-assistant", sys.stdin.read().strip(), timeout=10)
try:
    info = Client(conn).get_router_info()
    print(info.model, info.fw_version)
finally:
    conn.disconnect()
' < <(sudo cat /run/secrets/home-assistant-keenetic/adapter-password)
```

To keep existing tracker entities and automations, migrate the existing entry
while Home Assistant is stopped. Its **Reconfigure** UI can change credentials
and port, but not the host.

```sh
sudo systemctl stop home-assistant
sudo home-assistant-keenetic-cutover enable
sudo systemctl start home-assistant
```

Verify the existing tracker entities update before disabling Telnet on the
router. The cutover leaves a root-only copy of the old entry data at
`/srv/homeassistant/.storage/.keenetic-telnet-rollback.json`. To roll back,
ensure router Telnet is enabled, then stop Home Assistant, run
`sudo home-assistant-keenetic-cutover rollback`, and start Home Assistant.
After accepting the migration, delete the rollback file so the old Telnet
credential is not retained there.
