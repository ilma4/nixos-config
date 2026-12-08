# BC-250 eight-core SMU telemetry runtime fix

Installed 2026-10-08 on BIOS P3.00, SMU firmware 88.6.0, with eight CPU cores visible.
Upstream: https://github.com/rw-r-r-0644/bc250-smu-unlock
Pinned upstream commit: f5886d015af9019a30bd402c35e011beded07b61
Kernel guidance: https://github.com/MastaG/linux-cachyos-bc250#5-running-8-cpu-cores

Only the 54 metrics-8core patch sites are applied. The upstream arbitrary-function
RPC patch is excluded. Original bytes are saved in stock-metrics-sites.json.
The script rejects a different BIOS, SMU version, or unknown patch-site bytes.
It unlocks SMU debug access when necessary and verifies every changed site.
This modifies volatile SMU SRAM, never BIOS flash. The enabled oneshot systemd
service reapplies the fix at boot after the existing CPU core unlock and before
the GPU governors and display manager. A boot after installation has not been tested.
No reboot was performed during installation; the patch is already active.

Files:
- /usr/local/lib/bc250-smu-unlock/: root-owned pinned runtime code and original bytes
- /usr/local/bin/bc250-smu-metrics-patch: serializes against the core unlock and
  pauses active local GPU governors during SMU access, then restarts them
- /etc/systemd/system/bc250-smu-metrics-patch.service: enabled boot service

Verify:
    sudo bc250-smu-metrics-patch --check
    systemctl status bc250-smu-metrics-patch.service

Apply again if the SMU has reset during the session:
    sudo systemctl restart bc250-smu-metrics-patch.service

Disable automatic application:
    sudo systemctl disable bc250-smu-metrics-patch.service
Disabling the service does not undo an already-applied SRAM patch. A full power
cycle restores stock firmware; the existing core-unlock service remains separate.
Running eight visible cores with stock SMU firmware produces invalid telemetry.
