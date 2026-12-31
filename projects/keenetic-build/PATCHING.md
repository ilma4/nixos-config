# Patching KeeneticOS 5.02.C.2.0-1 for the KN-3012

This document records how the stock Keenetic Speedster KN-3012 image
`5.02.C.2.0-1` was turned into an unsigned image carrying the features of the
custom `5.01.C.8.0-2` build: the admin CLI `exec sh` root shell, BusyBox and
network tools, OPKG integration, and internal UBIFS storage. It also explains
why the original storage modules could not be reused and how the deployed image
was validated on the router.

The tooling lives in `container/patch-firmware.py`, `container/Containerfile`,
and `firmware.sh`; the short module notes are in `container/modules/README.md`.

## Starting point

The two input images were:

- Stock KN-3012 `5.02.C.2.0-1` (`KN-3012_stable_5.2.2_5_02.C.2.0-1.bin`,
  SHA-256 `5d218624a442e19efec82d635d3e799df616ae06192235842c7ce7af97ecd479`),
  running kernel `4.9-ndm-6` (gcc 14.4.0, crosstool-NG `1.27.0_ndm_8`).
- Custom KN-3012 `5.01.C.8.0-2` firmware dump used as the userspace payload
  source. Its kernel was `4.9-ndm-5` (gcc 14.3.0, crosstool-NG
  `1.27.0_ndm_7`).
- The Keenetic KN-1912 `5.02.C.2.0-1` image was used as the 5.02 donor for
  storage libraries and modules, plus the `storage` component XML.

Keenetic had not published a `5.02.C.2.0-1` SDK tag when this was built, so the
image is produced by patching the stock image rather than building a new SDK
tree. The router board identity and KN-3012 metadata are preserved in the
uImage header and the `ZNBG` trailer.

## Firmware image format

The KN-3012 image is a legacy uImage-style container:

- 64-byte big-endian uImage header: load address `0x80020000`, entry
  `0x803ce680`, OS/arch/type/compression `5/5/2/3`, image name `KN-3012`.
- LZMA-alone compressed kernel immediately after the header, followed by
  `0xff` padding up to the SquashFS offset `0x1c0000`.
- SquashFS (xz, 128 KiB blocks, xattrs, exports, no tailends) at `0x1c0000`.
- Body padded to `0x20000`, followed by a 60-byte trailer:
  `ZNBG`, device ID `0x12308000`, version string `KN-3012 5.02.C.2.0-1`, and
  `crc32(body) ^ 0xffffffff` stored little-endian.

The stock image contains a signed TLV block (`TLV.NDM.e`) before the SquashFS.
The patched image removes that block and replaces its space with `0xff`
padding, matching the unsigned custom builds. Because the stock web UI rejects
unsigned images, the final image is installed with the SSH updater instead of
the web interface.

## What was patched

### 1. Kernel partition table: enable Storage_A and merged Storage

The stock KN-3012 kernel has a static `parts[]` table at virtual address
`0x8049bfc4` (`0x47bfc4` bytes from the `0x80020000` kernel load offset).
Index 9 is `PART_STORAGE_A` at raw kernel offset `0x47c054`. In the stock image
its fields are zero/disabled (`offset=0`, `size=0`, `skip=1`).

Only two fields were patched:

| Field | Stock | Patched |
| --- | --- | --- |
| `offset` at `parts[9] + 4` | `0x00000000` | `0x02000000` |
| `skip` byte at `parts[9] + 12` | `1` | `0` |

This exposes the extended storage partition map already present in the
kernel/NAND layout:

- `Storage_A` (`mtd8`): offset `0x02000000`, size `0x1ae0000`
- `Storage_B` (`mtd12`): offset `0x03b40000`, size `0x1ee0000`
- merged `Storage` (`mtd16`): offset `0`, size `0x3620000`, used for UBI

The patcher verifies that exactly those kernel bytes changed, then
recompresses the kernel with LZMA-alone, updates the uImage size/data CRC and
header CRC, preserves the `0x1c0000` SquashFS offset, rebuilds the SquashFS,
pads the body to `0x20000`, and recalculates the trailer CRC.

### 2. Userspace payload overlay and SquashFS rebuild

The patched filesystem starts from the stock `5.02.C.2.0-1` SquashFS and adds:

- From the custom `5.01.C.8.0-2` image:
  - BusyBox (`/bin/busybox`) and its 107 applet symlinks (`ash`, `wget`,
    `ifconfig`, `ubidetach`, etc.);
  - `ip`, `iptables`, `ip6tables`, `ipset`, `iw*`, `tcpdump`, `ubi-utils`;
  - their shared libraries and package metadata under `usr/share/packages/`;
  - `etc/inittab`.
- From the KN-1912 `5.02.C.2.0-1` donor:
  - `lib/libndmStorageBase.so` and `lib/libndmStorageMtd.so`;
  - storage modules: `crc16.ko`, `ndm_storage.ko`, `nls_base.ko`,
    `nls_cp1251.ko`, `nls_cp437.ko`, `nls_cp866.ko`, `nls_utf8.ko`,
    `xxhash.ko`, `zstd.ko`, `zstd_compress.ko`, `zstd_decompress.ko`;
  - the `storage` component definition and group in `etc/components.xml`.
- A `/storage` mount point directory.

The donor `storage` component depends on `usb` because of the KN-1912
hardware/USB layout. On the KN-3012 the `<depend>usb</depend>` line is removed,
so internal storage works without USB.

The rebuilt SquashFS preserves stock payloads, device nodes, xattrs, and the
stock filesystem timestamp. The patcher records/validates all of those before
publishing the image.

### 3. Storage module autoload order

NDM loads `etc/modules.autoload` in file order. The patcher appends the added
modules in dependency order:

```text
ndm_storage
crc16
nls_base
nls_cp1251
nls_cp437
nls_cp866
nls_utf8
xxhash
zstd_compress
zstd_decompress
zstd
ubi
ubifs
```

`nls_cp*`/`nls_utf8` depend on `nls_base`; `zstd_compress` and
`zstd_decompress` depend on `xxhash`, and `zstd` depends on both; `ubifs`
depends on `ubi`. The validation step reads each module's `depends=` string
and rejects an autoload order where a dependency appears after its user.

Two modules present in older/custom images are deliberately not included:

- `jffs2.ko`: the stock KN-3012 kernel is built with
  `CONFIG_STRIP_KERNEL_EXPORTS=y`, and because JFFS2 was not included in the
  stock modules, helpers such as `mount_mtd`, `mtd_point`, and
  `d_instantiate_new` were stripped from the kernel. Internal storage is UBIFS,
  so JFFS2 is not needed.
- `crc32c_generic.ko`: the donor module requires `__crc32c_le`, which is not
  exported/present in the stock KN-3012 kernel. The other storage modules do
  not depend on it, so it was omitted to avoid a failed boot-time load.

## Storage kernel modules

Carrying over modules from the custom image or the KN-1912 donor did not work:

1. **Custom `4.9-ndm-5` modules**: rewriting `vermagic` to `4.9-ndm-6` allowed
   the module loader to inspect them, but they referenced symbols not exported
   by the stripped stock 5.02 kernel (`yield`, `dev_set_name`, and others).
   They also had an incompatible struct layout.
2. **KN-1912 `4.9-ndm-6` donor modules**: these matched the kernel version
   string, but their build configuration produced different `struct inode` /
   `struct ubifs_inode` layouts (for example, inode state offsets differed).
   UBI attached, but mounting UBIFS crashed with an unaligned access during
   inode eviction.

The fix was to rebuild `ubi.ko` and `ubifs.ko` from Keenetic's `kernel-49`
source using the KN-3012 configuration that matches the stock 5.02 kernel:

- **Source**: Keenetic `kernel-49`, tag `4.9.337-181-5`, with
  `localversion-ndm` set to `-ndm-6` (and `CONFIG_LOCALVERSION` empty).
- **Configuration**: merged KN-3012 SDK config fragments from the
  `5.01.C.8.0-2` SDK (`target/linux/generic/config-4.9`,
  `target/linux/en7528/config-4.9`, and
  `target/linux/en7528/KN-3012/config-4.9`), applied the
  `CONFIG_KERNEL_*` overrides from `KN-3012/ndwrt.config` as normal kernel
  options, and enabled the module options from
  `package/kernel/modules/ndm/fs.mk`:

  ```text
  CONFIG_MTD_UBI=m
  CONFIG_MTD_UBI_WL_THRESHOLD=2048
  CONFIG_MTD_UBI_BEB_LIMIT=24
  CONFIG_MTD_UBI_BEB_RESERVE=2
  CONFIG_MTD_UBI_FASTMAP=n
  CONFIG_MTD_UBI_BLOCK=n
  CONFIG_MTD_UBI_GLUEBI=n
  CONFIG_MTD_UBI_DEBUG=n
  CONFIG_UBIFS_FS=m
  CONFIG_UBIFS_FS_ADVANCED_COMPR=y
  CONFIG_UBIFS_ATIME_SUPPORT=n
  CONFIG_UBIFS_FS_LZO=n
  CONFIG_UBIFS_FS_ZLIB=y
  CONFIG_UBIFS_FS_ZSTD=y
  ```

- **Build**: `olddefconfig`, `prepare`, `modules_prepare`, then cross-compiled
  the MIPS little-endian modules:
  `drivers/mtd/ubi/ubi.ko` and `fs/ubifs/ubifs.ko`.
- **ABI verification**: the resulting module layout was checked against the
  stock kernel disassembly before deployment: `struct inode` state offset
  `0x60`, `i_sb` `0x14`, `i_size` `0x28`, `i_dentry` `0xa4`; `struct dentry`
  inode offset `0x28`; `struct super_block` `s_fs_info` `0x288` and
  `s_time_gran` `0x294`.

### Symbol binding for stripped kernel exports

The stock kernel is built with `CONFIG_STRIP_KERNEL_EXPORTS=y`. Its build
strips `___ksymtab` entries except those used by modules shipped in the stock
image. Since the stock image does not ship UBI/UBIFS, the kernel still
contains symbols in its own symbol table but does not export them to modules.
The module loader therefore rejects the freshly built modules unless those
references are resolved inside the ELF files.

The module ELF32 relocatable files were patched as follows:

- Undefined symbols that are exported by the stock kernel are left for the
  kernel module loader.
- Undefined symbols that exist in the stock kernel's `/proc/kallsyms` are
  bound as absolute ELF symbols (`st_shndx = 0xfff1`, `SHN_ABS`) to their
  stock kernel addresses.
- Inter-module symbols are left unresolved as normal (`ubi_*` from `ubi.ko`,
  `crc16` from `crc16.ko`).
- Helpers that are not present/exported in the stock kernel get small stubs
  appended to the module's `.text` section:
  - `ubi.ko` / `mtd_get_device_size`: returns the 64-bit `mtd->size` from
    offsets 8 and 12 of `struct mtd_info`.
  - `ubifs.ko` / `current_fs_time`: uses the MIPS O32 hidden return pointer
    ABI; reads `sb->s_time_gran` at `0x294`, calls
    `current_kernel_time64` at `0x800a2e30`, truncates with
    `timespec_trunc` at `0x80099bd8`, and returns the timespec pointer.
  - `ubifs.ko` / `empty_aops`: bound to `0x80436e00`, the address referenced by
    the stock `inode_init_always` disassembly.

The `ubi.ko` and `ubifs.ko` files in `container/modules/4.9-ndm-6/` are these
patched modules; their `vermagic` is already
`4.9-ndm-6 SMP mod_unload MIPS32_R2 32BIT`.

For reference, the earlier experimental custom `4.9-ndm-5` module path also
needed debugfs/simple-open stubs because that custom kernel enabled
`CONFIG_DEBUG_FS`. The rebuilt stock-config modules have `CONFIG_DEBUG_FS=n`,
so those references are no longer present.

## Installing the image

The web UI rejects unsigned images, so `updater/kn3012-update.py` is used in
remote mode from the host over SSH:

```sh
python3 updater/kn3012-update.py path/to/patched.bin \
  --sha256 <sha256> --remote keenetic --apply
```

The remote updater:

1. Runs the same checks as the on-router version over SSH:
   - root UID, MIPS Linux, audited kernel release (`4.9-ndm-5` or
     `4.9-ndm-6`);
   - KN-3012 `hw_id` from the local RCI API, automatic updates disabled,
     `/lib/libndmOpkg.so` present, UBIFS mounted at `/storage`;
   - exact MTD partition names/geometry/erase size/write flags/device nodes;
   - dual-slot state and persistent `U-State` header consistency;
   - image header/trailer CRC, SHA-256, size limit and `KN-3012` identity.
2. Backs up `Config_1` and `Config_2` and the update plan to the host under
   `~/.local/state/kn3012-updater/`.
3. Streams the image to the inactive `/dev/mtdblockN` using `/bin/dd`, reads it
   back through the raw `/dev/mtdN` character device and verifies its hash.
4. Copies the active configuration snapshot to the inactive configuration slot
   and verifies it via raw MTD.
5. Stages and commits the next-boot selection through `/proc/dual_image`,
   reads back the persistent `U-State` header, and never reboots automatically.
   No bootloader, EEPROM, or `U-Config` partition is written.

For the 5.02 work the updater was also updated to accept kernel release
`4.9-ndm-6` alongside `4.9-ndm-5`, and the boot-state check was adjusted to
the actual `ndmpart.c` semantics: `boot_active` must equal the running slot,
`boot_backup` may be either slot, and `boot_fails` must be zero.

## Validation and result

### Offline validation

`container/patch-firmware.py` validates the generated image and writes
`validation.json` and `SHA256SUMS` beside it:

- image identity (`KN-3012`, `5.02.C.2.0-1`, device ID `0x12308000`);
- uImage header CRC, kernel data CRC, trailer CRC;
- decompressed kernel matches the stock kernel except for the allowed
  `Storage_A` bytes;
- SquashFS extraction, stock payload preservation, device node preservation;
- `components.xml` has the `storage` component without the USB dependency;
- required payloads and modules exist and have `vermagic` containing
  `4.9-ndm-6`;
- `modules.autoload` contains the expected modules in dependency order;
- QEMU runs BusyBox `ash` and `ip6tables --version` from the image.

The updater offline suite passes all 28 tests, including both slot directions,
remote mode, bad geometry, readback failures, boot-state rollback/uncertainty,
and rejection of unsupported kernel releases.

### On-router verification

The final image was built under `output/patch.AicuR91t/`:

- SHA-256:
  `d95f71e1cfa6f9ade98e3bc859e8f6ec90237990f40b01d2fbfb5aad39fd7b33`
- Size: `25,034,812` bytes

It was installed to the inactive slot with the remote updater and the router
was rebooted manually. After boot:

- kernel `4.9-ndm-6`, stock `5.02.C.2.0-1` boot slot active
  (`boot_current=2`, `boot_active=2`, `boot_backup=1`, `boot_fails=0`);
- `ubi`, `ubifs`, `ndm_storage`, `crc16`, `nls_*`, `xxhash`, and `zstd*`
  loaded at boot;
- `/dev/ubi0_0` mounted read-write on both `/storage` and `/opt`
  (`ubifs rw,relatime,compr=zlib`);
- `dmesg` had no unknown-symbol errors or UBIFS warnings;
- SSH on port 2222 started automatically from `/opt/etc/initrc`;
- the admin CLI `exec sh` root shell worked over SSH;
- a fresh updater preflight against the booted system passed.

## Repository status and remaining caveats

Tracked tooling and assets:

- `container/patch-firmware.py`, `container/patch-sources.tsv`
- `container/modules/4.9-ndm-6/ubi.ko`, `ubifs.ko`
- `container/modules/README.md`
- `container/Containerfile`, `firmware.sh`
- `updater/kn3012-update.py`, `updater/test_updater.py`, `updater/README.md`

The kernel build configuration, the module ELF symbol patcher, the stub source,
and the stock kernel symbol address map are not tracked in the repository
(they live in ignored/scratch locations). `firmware.sh patch` is reproducible
from the committed module binaries plus the stock/custom input images, but
rebuilding the modules from source requires those additional build inputs.

The patched image is unsigned by design; keep using the SSH updater rather than
the web UI. JFFS2 support is omitted on this stock kernel due to stripped
kernel helpers; internal storage uses UBIFS.
