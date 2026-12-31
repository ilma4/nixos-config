# Storage kernel modules

`4.9-ndm-6/ubi.ko` and `4.9-ndm-6/ubifs.ko` are the storage modules used by the
patched KN-3012 `5.02.C.2.0-1` image. They are built from Keenetic's
`kernel-49` source tag `4.9.337-181-5` with the KN-3012 (`en7528`) kernel
configuration from the `5.01.C.8.0-2` SDK, `CONFIG_LOCALVERSION` left empty
and `localversion-ndm` set to `-ndm-6`. The UBI/UBIFS module options match
`package/kernel/modules/ndm/fs.mk` from that SDK.

The stock `5.02.C.2.0-1` kernel is built with `CONFIG_STRIP_KERNEL_EXPORTS=y`.
Symbols that are not exported by that kernel but are still present in its
symbol table are bound to their absolute addresses from the running kernel's
`/proc/kallsyms`; the small unavailable helpers are replaced with stubs:

- `ubi.ko`: `mtd_get_device_size` returns the 64-bit `mtd->size`.
- `ubifs.ko`: `current_fs_time` calls `current_kernel_time64` (0x800a2e30)
  followed by `timespec_trunc` (0x80099bd8) with `sb->s_time_gran` at offset
  0x294; `empty_aops` points to 0x80436e00.

The modules are verified against the stock 5.02 kernel's struct layout
(`struct inode` state offset 0x60, `struct dentry` inode offset 0x28,
`struct super_block` `s_fs_info` offset 0x288) before committing. The stock
5.2.2 kernel does not include the JFFS2 helpers after export stripping, so
JFFS2 is not included in the patched image; the internal storage is UBIFS.

SHA-256:

    332478dbd588e403603f91d26b0cbc0d1112a67a1460731b785e367c58cbda03  ubi.ko
    d2c567937abed47297b763e6b45a5453a4592a66b924c567bbf9a7d7433450  ubifs.ko
