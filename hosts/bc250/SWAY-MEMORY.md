# Sway memory during fullscreen Sekiro

## Why Wine keeps a white window behind the game

**The Wine-side experiment avoided two 33.75 MiB allocations during
loaded gameplay.** One is a shared CPU buffer, the other a private
GPU texture. This is not a measured 67.5 MiB increase in MemAvailable.
The [driver package](sources/winewayland-solid-window/PKGBUILD) builds
only the [patched Wayland library](sources/winewayland-solid-window/solid-window.patch).
It leaves system Wine untouched. [sekiro.sh](home/.local/bin/sekiro.sh)
uses a private bind mount when `wine --version` matches the packaged
directory (currently `wine-11.23`). After a Wine upgrade it falls back
to stock until the package is updated and retested. For an A/B test,
set `SEKIRO_SOLID_WINDOW=0` to bypass the override.

### Two surfaces, not two copies of the game

1. Wine maps the Windows top-level window as an xdg-toplevel. Its
   ordinary Windows painting (GDI) needs a backing bitmap. Wine's
   [Wayland window driver](https://github.com/wine-mirror/wine/blob/wine-11.23/dlls/winewayland.drv/window_surface.c)
   copies damaged pixels into a shared-memory buffer and keeps the
   latest contents for later partial updates. Here the visible area
   was **opaque white**: XRGB8888 ignores the high byte of 0x00ffffff.
   The trace identifies the paint path, not who chose white.
2. [Vulkan](https://github.com/wine-mirror/wine/blob/wine-11.23/dlls/winewayland.drv/vulkan.c)
   presents on a separate [desynchronized subsurface](https://github.com/wine-mirror/wine/blob/wine-11.23/dlls/winewayland.drv/wayland_surface.c#L1412-L1456).
   It can update independently but needs its parent mapped. Detaching
   the parent's buffer would also hide the child. This is **not**
   Wine's transparent ARGB dummy in `wayland_surface_ensure_contents`:
   the trace shows the normal XRGB window flush.
3. [wlroots imports the committed buffer](https://gitlab.freedesktop.org/wlroots/wlroots/-/blob/0.20.3/types/wlr_compositor.c#L407-446)
   before deciding what needs to be drawn. Occlusion avoids drawing
   the parent but doesn't discard its texture. A later frame can expose
   the parent without a new paint. This is unrelated to Sway's wallpaper.

Why 2304 rows? Wine [rounds the window bitmap](https://github.com/wine-mirror/wine/blob/wine-11.23/dlls/win32u/window.c#L2199-L2206)
to 128-pixel boundaries to reuse it across resizes. 1440 becomes 1536.
The [driver bitmap](https://github.com/wine-mirror/wine/blob/wine-11.23/dlls/win32u/dce.c#L265-L285)
is sized after mapping to monitor coordinates: 1536 × 1.5 = 2304.
Only 2160 rows are displayed. At 3840 × 2304 × 4 bytes, each full
allocation is 33.75 MiB. The SHM copy is separate from Wine's own
GDI bitmap, which the patch leaves intact.

### Test at the Sculptor's Idol

Repeated with Wine 11.23, a disposable prefix and private headless Sway
as below, this time with one XR30 output buffer. Compared the installed
driver and a locally built winewayland.so visible only inside the test
mount namespace. With `WINEDEBUG=-all,+waylanddrv`, the stock driver
flushed the same 3840×2304 XRGB buffer twice. In gameplay its memfd
was resident in Sway (34,560 KiB RSS) and Sekiro (32,400 KiB RSS);
count the inode **once**. Sway also held a 35,389,440-byte private GEM
object.

The prototype checks all visible pixels on full repaints of large
opaque windows **before** acquiring a full SHM buffer. It attached a
1×1 white buffer twice, retaining the viewport destination and logical
content size. No 3840×2304 SHM buffer or corresponding GEM object
remained. Both runs retained four 1440p game buffers, 4K FSR, 10-bit
ICC and no idle blend image. Screenshots confirmed the loaded scene.

To reproduce, apply with `patch -p1` to Wine tag `wine-11.23`, configure
with `./configure --enable-win64 --without-x --without-mingw` and build
`make -j4 dlls/winewayland.drv/winewayland.so`. Use a matching Wine
installation. In the private session only, with the disposable prefix
and test driver absolute path in `driver`, run from the game directory:

```sh
WINEDEBUG=-all,+waylanddrv MANGOHUD=1 bwrap --dev-bind / / \
  --ro-bind "$driver" /usr/lib/wine/x86_64-unix/winewayland.so wine ./sekiro.exe
```

This scopes the library override, not filesystem access. Check for
`solid committed 3840x2160 pixel 0xffffff` and compare smaps and GEM
after staging and screenshot buffers expire. Still unverified:
partial painting after a solid frame, nonuniform content, resize,
window transitions, buffer release and physical gameplay. Scanning
large repaints under the window lock can be expensive in other apps.
Do not enable this experiment globally.

## Earlier client-protocol experiment (GPU texture only)

**A 33.75 MiB GPU allocation can be avoided without lowering the output
resolution or disabling FSR or ICC.** This is a feasibility test, not a
deployed change. The earlier image totals below omit this window.

Compared two launches from a disposable prefix in the same private
headless Sway 1.12 session on BC250 (wlroots 0.20.3-6, Wine 11.23,
DXVK 3.2, MangoHud, null ALSA output). Loaded the save and verified the
scene at the Sculptor's Idol in both runs. Used 4K60, scale 1, 10-bit
Dell ICC and all three managed Vulkan flags. Sampled after the screenshot
readback and large staging buffers disappeared. Count exported GEM inodes
once, including across Sway's own DRM clients.

| Persistent allocation (MiB) | Normal | One-pixel experiment |
|---|---:|---:|
| Two XR30 outputs | 63.75 | 63.75 |
| EASU scratch | 31.88 | 31.88 |
| FP16 blend | 0 | 0 |
| Large Wine window texture in Sway | 33.75 | absent |
| Four 1440p Immediate images shared with Sekiro | 60.23 | 60.23 |
| Sway anonymous PSS | 14.28 | 14.28 |

With `WAYLAND_DEBUG=1` on Wine, look for a separate XRGB8888
`wl_shm_pool.create_buffer` (3840×2304, stride 15360), cropped by
`wp_viewport.set_source` to 3840×2160. This isn't the Vulkan swapchain.
Matched the 35,389,440-byte wine-mapping memfd in Sway and Sekiro by
inode. All 8,294,400 visible pixels were identical (ff ff ff 00).
The mapping and matching private VRAM allocation disappeared on game
exit. Launching at scale 1.5 still produced both.

For the experiment only, a private build of libwayland-client 1.26.0
loaded into Wine changed that SHM buffer description to 1×1, stride 4,
and its viewport source to 1×1, leaving the destination, pool and game
images alone. Sway's 35,389,440-byte GEM object disappeared. The log
still showed EASU + RCAS and release of the idle blend image.

**Don't add the Sway PSS drop to the GPU saving.** The mapping's PSS
in Sway fell from 18,360 to 32 KiB, but in Sekiro it rose from 16,200
to 32,368 KiB. Combined, that's only 2,160 KiB less resident padding.
Wine still wrote the visible pixels. This is not a MemAvailable test.

Do not ship a dimension-based protocol rewrite: it could replace real
window content. The Wine-side experiment above checks the pixels instead
and also avoids the large SHM copy. Compacting uniform uploads in wlroots
alone would still leave Wine writing that copy.

## Native Wayland and Sway FSR 1 (0.20.3-6)

[sekiro.sh](home/.local/bin/sekiro.sh) clears `DISPLAY` for Wine and uses
`WAYLAND_DISPLAY` from the session or systemd user environment. No prefix
registry change is needed. Set Sekiro to fullscreen 2560×1440 on the 4K
output. With Wine 11.23 the Wayland viewport maps the 1440p game buffer
to the entire 4K surface. Sway still samples the original buffer. Unlike
Xwayland, this needs no temporary desktop scale change.

On BC250, DXVK chose RGBA8 instead of Xwayland's BGRA8. Version 0.20.3-5
skipped FSR for that format. The updated eligibility check accepts both:
Vulkan exposes the same logical color channels to the shader. The direct
path checks the physical destination rectangle, not the desktop scale.
Damage expansion already uses the combined viewport and output scale.

**Native gameplay check (0.20.3-6):** With Xwayland disabled in private
headless Sway, Sekiro loaded `winewayland.drv` and appeared as a fullscreen
`xdg_shell` window at 3840×2160, scale 1.0. At the Sculptor's Idol the
four Immediate 1440p images had matching GEM inodes in Sekiro and Sway.
FSR was active and the 64 MiB blend image was absent. Showing Swaybar
restored it; after a hide/show/hide it was released 3.02 seconds after
the last hide. Khronos synchronization validation reported no errors.

The managed tty1 login sets `WLR_VK_FSR=1` for the
[patched Vulkan renderer](sources/wlroots-shared-blend/wlroots-fsr.patch).
Restart Sway after installing; reloading the config isn't enough. The
patch selects by geometry and format, not process name: any opaque,
unrotated BGRA8 or RGBA8 SDR DMA-BUF filling 3840×2160 from an uncropped 2560×1440
source qualifies. Other draws use normal scaling. Unset the variable
before starting Sway to compare with normal filtering at the same scale.

- AMD FSR 1.0.2 EASU runs after the DMA-BUF acquire and fence waits.
  RCAS (0.2 stops) runs in the texture shader before linearization,
  blending and the existing Dell ICC output transform. This uses FP32,
  not necessarily bit-identical to Gamescope's FP16 path.
- One 33,423,360-byte RGBA8 scratch image is reused across frames. It
  replaces Gamescope's FSR intermediate. After two seconds idle it is
  reclaimed on command buffer acquisition once the GPU timeline permits.
  Look for `FSR 1: 2560x1440 -> 3840x2160 EASU + RCAS` in Sway's verbose log.
- On BC250 in private headless Sway, four 15,790,080-byte images shared
  the same GEM inodes between Sekiro and Sway. DXVK reported Immediate.
  This removes the three separate 4K Gamescope outputs (**95.6 MiB**)
  compared with the previous FSR launcher. Sway still needs scanout;
  only the direct path below skips FP16 blending. This is a buffer comparison, not
  a whole-system RAM measurement. Physical VRR, latency, cursor capture
  and combat frame times still need testing.

The original Xwayland path was verified with the extracted 0.20.3-4 package and
a disposable copy of the Wine prefix. A capture confirmed gameplay at
the Sculptor's Idol. The Khronos validation layer reported no Vulkan
errors. After stopping Wine, the logical desktop returned to 3840×2160
at scale 1.0 and the scratch allocation disappeared after a later redraw.

## Fullscreen FSR with the ICC lookup in the texture shader (0.20.3-5)

The managed tty1 login sets `WLR_VK_FSR_DIRECT=1` in addition to
`WLR_VK_SHARED_BLEND=1` and `WLR_VK_FSR=1`. Omit just the direct flag
before starting Sway to keep FSR but always use normal composition.
The [direct patch](sources/wlroots-shared-blend/wlroots-fsr-direct.patch)
performs RCAS, linearization, the input color matrix, FP16 rounding and
the existing 33³ Dell ICC lookup in the texture shader, writing directly
to XR30. This is GPU composition, not DRM direct scanout. EASU still
needs its own scratch image.

The scene checks eligibility before each render pass. It requires one
visible opaque surface covering the output, the usual FSR
input checks, an initialized FSR pipeline and a cached output LUT.
Swaybar, notifications, visible software cursors, debug highlights or
unsupported content automatically use normal composition. Hardware
cursors and MangoHud drawn into the game image need no additional draw.

Two-pass framebuffers are created on demand. After three seconds of
direct rendering, a successful direct submission drops idle framebuffer
references for that output if no pass is recording on those buffers and
the Vulkan timeline has passed the last blend submission. No queue-idle
wait or timer is needed. A two-pass frame resets the grace period.
Look for `FSR direct: releasing idle blend image` in Sway's log.

**Package check:** In a private headless BC250 session using the extracted
0.20.3-5 library without the benchmark patch, Sekiro gameplay retained
four Immediate 1440p images and no 67,141,632-byte FP16 image. Showing
Swaybar allocated it. Hiding, showing and hiding again reused that image;
it was still present two seconds after the last hide and released at
3.02 seconds. Exiting Wine restored normal desktop composition and scale
1.0. Khronos synchronization validation reported no errors in this run.
Physical display timing and VRR remain untested.

### Prototype measurements

Tested with the same save in private headless Sway on BC250, 4K60 SDR,
scale 1.5, 10-bit ICC and the benchmark patch forcing two output buffers.
Measured before screenshots. DXVK reported four 1440p Immediate images
in both runs.

| Image storage (MiB) | 0.20.3-4 | Prototype |
|---|---:|---:|
| Four game images | 60.2 | 60.2 |
| EASU scratch | 31.9 | 31.9 |
| Shared FP16 blend | 64.0 | 0 |
| Two XR30 outputs | 63.8 | 63.8 |
| Total, counting shared objects once | 219.9 | 155.9 |

The 67,141,632-byte allocation disappeared from Sway's AMDGPU GEM list.
Showing Swaybar in overlay mode brought it back; hiding the bar freed it
again after 12 eligible frames. The desktop used normal composition on
game exit. No Vulkan validation errors were reported. In single 12-second
windows Sway committed 58.6 vs 59.3 frames/s, with p95 intervals of 17.6
vs 17.3 ms. These are not unique frames or proof of a performance gain.

**Color check:** Hold one EASU result fixed, force full redraws and capture
the raw 3840×2160 XR30 readback (15,360 bytes per row), not an 8-bit PNG.
On the same game frame, removing the FP16 store/load changed 6.35% of RGB
channel values, all by one 10-bit code. Repeating the fused capture gave
the same pixels. Rounding the linear RGB values to half precision in the
shader with `packHalf2x16` / `unpackHalf2x16` before the LUT matched
**all 24,883,200 channels** of the two-pass reference. No FP16 image was
needed. This is one SDR frame, not a guarantee for other drivers or HDR.

**Overlay cost:** In a separate run without validation or captures during
the test, toggle Swaybar six times with fusion disabled, then six times
with it enabled. The commit interval containing the first overlay draw
was 16.6–16.8 ms with the image resident vs 22.8–26.3 ms after freeing it.
That is a repeatable hitch risk. A separate 524 ms gap began while the
last overlay was still visible, before the hide command; cause unknown.
In-game MangoHud draws into the game image, not a separate Sway surface.

The prototype used a queue-idle wait on transition. The packaged grace
period avoids repeated reallocation for short overlay toggles, not the
first allocation after a long fullscreen stretch.

## Previous Gamescope launcher measurements

Tested Sway 1.12 / wlroots 0.20.3 (stock Vulkan renderer), Dell DP-1
3840×2160 at 60 Hz, XR30, SDR with the existing ICC configuration. Both
runs used the former launcher with Gamescope Wayland,
2560×1440 input, 4K FSR output, adaptive sync and MangoApp. No saved game
was loaded. HDR switching and gameplay latency were not tested.

Disabling preemptive upscaling kept FSR enabled but saved 95.6 MiB of
shared buffers. The Gamescope variables below apply only to that launcher.

| Allocation before any screenshots | Preemptive on | Preemptive off |
|---|---:|---:|
| Sway anonymous PSS | 16.5 MiB | 16.5 MiB |
| Sway XR30 output pair | 63.8 MiB | 63.8 MiB |
| Sway FP16 blend pair | 128.1 MiB | 128.1 MiB |
| 4K DMA-BUFs shared with Gamescope | 191.3 MiB | 95.6 MiB |

Match exported inode numbers across Sway and Gamescope in
`/sys/kernel/debug/dri/1/amdgpu_gem_info` (card index may vary). Count
each inode once, including across Sway's own DRM clients. Six 33,423,360-byte
buffers became three. The saving is one pool, not separate savings in both
processes. These are allocation sizes, not a prediction of MemAvailable.
Use /proc/PID/smaps_rollup for CPU memory and /proc/PID/fdinfo for per-client
GPU counters, deduplicating by drm-client-id.

## Fullscreen Sekiro after loading a save

Tested on BC250 with a private copy of the Wine prefix, continuing at
the same Sculptor's Idol. The character stood still in the live scene,
not a menu. Used headless Sway with the 0.20.3-3 patches and benchmark
buffer rotation, Dell ICC, 4K60 10-bit output, Gamescope 3.17.1,
1440p FSR, preemptive upscaling off and DXVK 3.2. No launcher changes.

**First candidate:** set
`GAMESCOPE_WSI_MIN_IMAGE_COUNT=2` for Gamescope. Gamescope
advertised a minimum of two instead of three. DXVK still requested
**three** mailbox images, down from four. Verified in the WSI log and
Sekiro's exported GEM objects: one fewer 15,790,080-byte allocation
(**15.1 MiB**) throughout the loaded scene. This is the game's input
pool, not Gamescope's three 4K outputs or Sway's two scanout buffers.
Do not set the override globally: other clients may pick different counts.

**Second candidate:** replace `--mangoapp -- wine` with
`-- env MANGOHUD=1 wine` in the Gamescope command. Shift_R+F12 showed
and hid the overlay in the game. It now measures the game instead of
Gamescope and scales with the 1440p input. Standalone MangoApp used
14.1 MiB anonymous PSS and 14.4 MiB of GEM, but the in-process overlay
also costs memory. Compare totals, not the standalone process alone.

| Hidden HUD configuration | GEM MiB | Anonymous PSS MiB |
|---|---:|---:|
| Current MangoApp | 3607.7 | 1844.0 |
| No overlay | 3591.7 | 1836.3 |
| In-game MangoHud | 3595.3 | 1843.1 |
| MangoApp, WSI minimum 2 | 3590.2 | 1843.3 |
| In-game MangoHud, WSI minimum 2 | 3575.1 | 1839.8 |

These are single-run snapshots of Sekiro, test Sway, Gamescope, its
reapers, Xwayland and MangoApp when present. Count exported inodes once.
Allow the screenshot cache to expire before measuring. The combined
32.6 MiB GEM difference includes run-to-run variation; only the 15.1 MiB
image reduction was isolated by object size and count.

In settled 20-second windows, current / minimum 2 / combined gave
60.00 / 59.99 / 60.01 Sway commits/s and 18.00 / 18.10 / 18.06 ms p95
intervals. These are not unique frames or input latency. Test physical
VRR and combat before making a default change.

**Sway itself:** about 133 MiB VRAM and 3 MiB GTT in all cases. No
third output buffer was needed. In wlroots 0.20.3, wlr_scene.c skips
direct scanout when a color transform is supplied, and Vulkan pass.c
uses two passes for the ICC LUT. These Gamescope measurements predate
the fullscreen ICC shader experiment above.

### Immediate presentation and sharing the game's buffers

These are independent choices. Tested the installed Gamescope 3.17.1
and DXVK 3.2 under isolated headless Sway on BC250 with the same save,
4K ICC output, 1440p input, adaptive sync requested, MangoApp hidden
and preemptive upscaling off. No minimum image count override. Read
DXVK's presenter log and matched DMA-BUF inodes before screenshots.

| Filter | Change from launcher | DXVK mode | Game + separate Gamescope outputs |
|---|---|---|---|
| FSR | Add `--immediate-flips` | Mailbox | 4 × 1440p + 3 × 4K |
| FSR | Disable Gamescope WSI | Immediate | 4 × 1440p + 3 × 4K |
| Linear | Filter only | Mailbox | 4 × 1440p, forwarded |
| Linear | Disable Gamescope WSI | Immediate | 4 × 1440p, forwarded |

For the last row, replace `-F fsr` with `-F linear` and change the
launcher tail to `-- env DISABLE_GAMESCOPE_WSI=1 wine ./sekiro.exe "$@"`.
This uses Gamescope's Xwayland instead of its Vulkan bypass layer.
The layer's minimum-image-count override no longer applies.

With FSR, Gamescope must write upscaled pixels somewhere other than
the 1440p source. Its Wayland backend forces composition and allocates
three 4K outputs plus a private 4K intermediate. Linear scaling let Sway
sample the same four game images. That removes 95.6 MiB of outputs and
31.9 MiB of intermediate allocation, not necessarily that much net RAM.
It trades away FSR. Effects requiring composition may recreate the pool.
These counts exclude Xwayland's other buffers and Sway's own rendering
and display buffers; forwarding is not direct scanout.

DXVK's mode describes game presentation, not monitor flips. Gamescope's
WSI layer sends mailbox to the driver and communicates the original
mode separately. Its Wayland backend reports SupportsTearing() false,
and Sway has allow_tearing off. No physical latency or VRR comparison
was made. Immediate at the game does not imply immediate scanout.

## Idle desktop with the deployed shared-blend package

**Decision:** Keep Vulkan, native 4K, 10-bit output and the Dell ICC
profile. Do not switch to GLES2, lower the output resolution or color
depth, disable ICC, or reintroduce the staging-buffer patch to save
memory. The comparisons below document rejected alternatives.

On the physical 4K60 Dell (SDR, 10-bit, ICC, no Steam or Gamescope),
Sway 1.12 with wlroots0.20-shared-blend 0.20.3-1 had **67.1 MiB PSS**:
16.5 anonymous, 50.4 file-backed and 0.2 shared memory. Swaybar was
another 13.4 MiB PSS (4.5 anonymous). No swaybg process was running.

Separately, Sway's deduplicated GEM allocations were 136.4 MiB VRAM
and 64.4 MiB GTT. The largest were two 31.9 MiB outputs, **one** 64.0 MiB
blend image and a 60.7 MiB GTT upload buffer. The latter was still there
two minutes later. Don't add GEM sizes to process PSS as unique RAM.

Compared fresh headless sessions on the same GPU with the installed
Sway binary, Xwayland disabled, the managed status command and one
output buffer, before taking screenshots:

| Renderer and mode | VRAM + GTT (MiB) | Anonymous PSS (MiB) |
|---|---:|---:|
| Vulkan 4K, 10-bit, ICC | 106.1 | 11.3 |
| GLES2 4K, 10-bit | 45.9 | 20.0 |
| Vulkan 1440p, 10-bit, ICC | 58.0 | not sampled |

GLES2 avoided the blend image but increased anonymous PSS. The installed
sway-output(5) says ICC requires Vulkan, even though Sway accepted the
command with GLES2. Keep Vulkan for the Dell profile. Requesting 8-bit
or omitting ICC on Vulkan did not remove the 4K blend image. Reducing
the **output** to 1440p would save about 69 MiB with two output buffers
and one blend image (estimate from measured sizes), but gives up native
4K. Lowering just the game's input resolution doesn't do this.

To reproduce transient staging use, open foot in the headless session
for two seconds, then sample GEM after it closes. A tiled terminal left
a 61.6 MiB GTT buffer at 20 seconds from launch, gone by 36 seconds;
with foot -F the 63.3 MiB buffer was gone by 22 seconds. The desktop
can retain large uploads, but these tests and the fullscreen results
below don't establish a lasting gaming benefit from patching staging.

## Swaybar and tray icons (Sway 1.12)

Keep the tray unless losing all tray icons is acceptable. On the live
desktop with an empty tray, Swaybar used 13.5 MiB PSS: 4.7 anonymous,
8.7 file-backed and 0.2 shared (rounded). The separate
[status script](home/.config/sway/status.sh) shell used 1.2 MiB PSS,
0.36 anonymous, excluding its children.

To isolate the tray cost, run fresh 3840×2160 headless Sway sessions
with Pixman, Xwayland disabled, a private D-Bus session and the managed
[bar block](home/.config/sway/config). Register a temporary KDE
StatusNotifierItem with `IconName=steam`, then disconnect it. This
exercises PNG loading without running Steam. Sample Swaybar's
`/proc/PID/smaps_rollup` in KiB:

| Bar configuration | PSS | Anonymous PSS |
|---|---:|---:|
| Default, before first icon | 7,442 | 3,808 |
| Default, after icon removed | 10,086 | 4,428 |
| Then set `mode invisible` | 10,102 | 4,444 |
| `tray_output none` from startup | 7,341 | 3,680 |

Disabling the tray prevented icon registration. It saved only 128 KiB
anonymous before the first icon and about 0.7 MiB after one. Most of
the remaining difference was reclaimable file-backed memory: the
`libglycin` image loader's RSS grew from 312 to 3,652 KiB. Compare
within the experiment, not against live PSS, since the test and live
processes share library pages. Hiding an already drawn bar stopped
the status script but did not release Swaybar's allocations. This is
separate from the compositor's 64 MiB blend image discussed above.

## Patched Gamescope on CachyOS

The [Gamescope PKGBUILD](sources/gamescope-dmabuf-extent/PKGBUILD) packages
3.17.3 with the two code changes from BC250's `~/gamescope` (8455369 and
93ed873). Both composed output and preemptive upscale buffers skip DRM
modifiers that cannot be sampled at the requested dimensions. This fixes
black 4K frames without disabling DCC globally.

The [BC250 deploy](README.md#applying-and-restoring) installs both patched
packages. For a manual build, copy the package directory to BC250 and run `makepkg -s` as a
regular user with base-devel installed. The package includes the matching
64-bit Vulkan WSI layer, uses system wlroots0.20 (stock or patched) and
omits OpenVR like the local build. Install with
`sudo pacman -U ./gamescope-dmabuf-extent-3.17.3-1-x86_64.pkg.tar.zst`.
To revert, install the repository package with `sudo pacman -S gamescope`.

The package is still available for other uses; Sekiro no longer invokes it.

Tested the previous 3.17.1 package with vkcube on headless Vulkan Sway with
shared blending, 4K ICC output and 1440p FSR input. With preemptive
upscaling both on and off, Gamescope skipped the 2560×2560-limited
modifier, captures showed rendered content and Sway logged no import errors.

## Why the staging-buffer patch was removed

The experimental staging-buffer patch prevented small swaybar updates
from keeping a large upload buffer alive in a headless desktop test.
In fullscreen Sekiro, stock wlroots released the idle desktop's 60.7 MiB
GTT upload buffer within about 20 seconds of launch. The patch was
removed because it offered no lasting saving for this workload.

## Profiling caveats

Wait for startup to settle and take measurements before screenshots.
During run two, a 4K grim capture coincided
with a third output buffer, another FP16 image and a 31.6 MiB readback
allocation (~128 MiB total). All three remained after exiting the game.

### Screenshot readback cache

Starting with 0.20.3-2, the package applies the
[readback cache patch](sources/wlroots-shared-blend/wlroots-readback-cache.patch)
automatically for Vulkan, independently of shared blending.

This is separate from the rejected upload staging patch. In wlroots
0.20.3, Vulkan's read_pixels_cache keeps the last image for reuse until
the requested size or format changes or the renderer is destroyed.
On BC250, grim left a 33,177,600-byte GTT allocation (3840×2160×4).
Following up with grim -s 0.5 did not shrink it.

Compared two temporary shared-blend builds in isolated 4K headless
sessions with the Dell ICC profile, 10-bit output and a static bar.
The prototype marked the cache busy before recording the copy, marked
it idle after successful synchronous readback and unmap, and destroyed
the image and freed its memory on the next command buffer acquisition
after 10 seconds idle. This needs rendering activity, not just time.

| Sway GTT (MiB) | Baseline | Prototype |
|---|---:|---:|
| Before capture | 4.53 | 4.53 |
| After two grim captures | 36.27 | 36.27 |
| After 12 seconds and a workspace change | 36.27 | 4.62 |
| After capturing again | 36.27 | 36.27 |

All PPM hashes matched, including after reallocation. Repeated with
the headless benchmark patch and ten consecutive captures: same saving,
two output buffers throughout, no third slot reproduced. No swapchain
saving is included. This saves **31.6 MiB only after capture**, not on
a fresh desktop. Neither build was installed. Physical gameplay,
continuous recording, Vulkan validation and error paths remain untested.

### Excess output buffers: logging only

Starting with 0.20.3-3, the package includes
[swapchain diagnostics](sources/wlroots-shared-blend/wlroots-swapchain-log.patch).
The [experimental trim patch](sources/wlroots-swapchain-trim.patch) is
saved separately. It is **not packaged or deployed**. Test it against
0.20.3-2, not on top of the logging patch.

After starting Sway with the new library, check the journal during and
after a game. The tty1 session doesn't need verbose Sway logging:

```sh
sudo journalctl -b _COMM=sway -g wlroots-swapchain
```

- `grew`: the swapchain allocated a third or fourth buffer.
- `retained`: a released slot has been passed over for at least 10 seconds.
  Logged once per idle period, on a later acquisition, not by a timer.
- `reused`: a previously reported slot was selected again.

Look for 3840x2160 entries. Multiple idle slots do not imply that all
could be freed: keep at least two buffers per chain. A growth event
alone doesn't establish waste, and a completely idle output may not
trigger a retention check.

The live desktop had two unique XR30 outputs. Four concurrent grim
captures and 20 workspace switches also left only two in the headless
benchmark. **No saving was demonstrated for normal use.**

To reproduce temporary pressure, build the 0.20.3-2 sources with the
headless benchmark patch below. At output commit 15, take an extra
lock on the previously held buffer before releasing it, then drop the
extra lock at commit 16. This forces a third slot without permanently
requiring triple buffering. Run vkcube --wsi wayland --c 850 at 4K60
with ICC. Measure before taking screenshots.

By default, render/swapchain.c keeps the third slot after release.
A temporary prototype tracked consecutive idle time per slot during
acquisition, resetting it on reuse. It dropped only released buffers
idle for over 10 seconds, keeping at least two allocated. After vkcube
exited, Sway VRAM was 165.30 MiB versus 133.43 MiB with trimming:
**31.9 MiB** for one 33,423,360-byte buffer. The desktop captures matched.

In a 1,500-frame run, forcing pressure again at commits 755–756
reallocated the third buffer and both trims succeeded. The two commit
intervals spanning trims were 16.62 ms each. This does not rule out
stutter under load: Vulkan render-buffer teardown calls vkQueueWaitIdle.
Before packaging, check for persistent extra slots in physical gameplay
and measure frame times under GPU saturation. Do not cap the swapchain
at two buffers or ship the artificial pressure changes.

## Shared FP16 intermediate

On BC250, sharing a Vulkan blend image reduced two 67,141,632-byte
allocations to one (**64.0 MiB saved**). Both XR30 output buffers stayed
allocated. The same reduction was measured in fullscreen Sekiro under
headless Sway. Direct scanout would bypass this rendering work.

[wlroots-shared-blend.patch](sources/wlroots-shared-blend/wlroots-shared-blend.patch) targets
wlroots 0.20.3. Apply with `patch -p1 --fuzz=0` from its source directory.
Enable with `WLR_RENDERER=vulkan WLR_VK_SHARED_BLEND=1` in Sway's environment
at startup. Unset the second variable to disable sharing. This is a local
wlroots patch, **not** a stock Sway option. The managed tty1 Fish login
sets both variables. Do not replace the live system library for testing.

- FP16 images are reference-counted per renderer, scene output and extent.
  The existing framebuffer teardown waits for queued work; no new
  per-frame queue idle is needed. A destroy listener invalidates the
  scene identity, and buffers that change purpose rebuild their attachments.
- Only scene passes discard and clear the intermediate to opaque black.
  Generic passes retain their private images and LOAD/STORE semantics.
  The XR30 output still preserves undamaged pixels. ICC/PQ shaders are unchanged.
- The output subpass borrows the scene's exact buffer-space damage through
  submission instead of allocating a redundant rectangle union. A failed
  clip copy fails the pass. On begin/submit failure, invalidate the damage
  ring and schedule at most one retry until a submission succeeds.

### Building on CachyOS

Copy the entire [package directory](sources/wlroots-shared-blend/) to
BC250. On an up-to-date system, run `makepkg -s` as a regular user with
base-devel installed. The [PKGBUILD](sources/wlroots-shared-blend/PKGBUILD)
includes Arch's libinput 1.33 compatibility patch, shared blending,
readback cache expiry, swapchain logging and FSR 1, **not** trimming or the
headless benchmark changes.

To install on an up-to-date system, run `sudo pacman -U` with the built
archive and accept replacing wlroots0.20. Keep the packaged Sway binary for its
GPU priority. Set the renderer, shared-blend and FSR variables **before** starting
a new Sway session; a config reload won't replace the library.
To revert on an up-to-date system, run `sudo pacman -S wlroots0.20` and restart Sway.

If pacman reports a `libdisplay-info` SONAME conflict during an upgrade,
build the custom package in a clean environment with the target repository
versions. Release `0.20.3-7` requires `libdisplay-info` 0.4.0 or later at
build time. Check that the archive's dependency and the library's ELF
`NEEDED` entry both match the new SONAME (`.so.4` for 0.4.0). Put the
rebuilt archive in a local pacman repository and include it in the full
system upgrade so the library and wlroots change in the same transaction.
Do not skip dependency checks or upgrade just `libdisplay-info`.

### Physical display: VRR and Sekiro gameplay

Tested both renderers on a separate VT with the Dell on DP-1, 4K60,
10-bit ICC SDR, adaptive sync on and tearing off. No headless patch.
Used a disposable reflink copy of the Wine prefix, restored the same save
before each run and verified the original save's SHA-256 afterward.
Each run replayed ~20 s of forward/backward movement at the idol near the
tunnel, not combat. Native 4K changed both the game's resolution and
Gamescope's input size. The normal launcher uses 1440p with FSR.

**These first runs used a copied Sway without CAP_SYS_NICE.** This
changes Vulkan queue priority. See the controlled native 4K retest below
before interpreting the low flip rates as a limitation of the patch.

| Input | Renderer | GPU busy | 4K buffers/s | DRM flips/s | Median / p95 flip ms |
|---|---|---:|---:|---:|---:|
| 1440p FSR | Stock | 78.7% | 59.40 | 58.94 | 16.67 / 16.67 |
| 1440p FSR | Shared | 79.0% | 59.50 | 59.35 | 16.67 / 16.67 |
| Native 4K | Stock | 100.0% | 45.27 | 18.58 | 50.00 / 66.67 |
| Native 4K | Shared | 99.9% | 45.45 | 18.28 | 50.00 / 66.67 |

Both builds logged monotonic times for large Wayland surface buffer
commits in surface_commit_state and kernel timestamps/sequence numbers in
handle_page_flip. GPU busy was sampled every 100 ms. Buffer submissions
aren't necessarily unique game frames or completed flips. At 1440p, 13
stock and 9 shared flip intervals were ~37.5 ms. At native 4K, Gamescope
continued submitting far faster than the output flipped on both builds.
One run per combination cannot resolve small differences.

**VRR control:** The driver reports a 48–120 Hz range; at 60 Hz the
usable window is about 16.67–20.83 ms. Verified VRR_ENABLED on/off on
the active CRTC. With the patched compositor, a paced fullscreen Wayland
client changed a small region of a 4K buffer over 300 submissions per
pattern. Excluding startup and shutdown, DRM flip intervals were:

| Submitted interval | VRR on | VRR off |
|---|---|---|
| 18.519 ms (54 Hz) | 18.518 ms median | 16.67 / 33.33 ms |
| Repeating 17.5, 20.2, 17.9, 19.4 ms | 17.25–20.32 ms, no skipped refresh | 16.67 / 33.33 ms |
| 23 ms (~43.5 Hz) | 16.67 / 33.33 ms | 16.67 / 33.33 ms |

VRR followed uneven arrivals inside its window. Below 48 Hz, this
60 Hz mode cannot double 43.5 Hz to 87 Hz. The controlled 23 ms test
did **not** reproduce the 50–67 ms native-game stalls: falling below
the VRR floor alone does not explain that result. Sharing waits on GPU
dependencies, not a 16.67 ms timer, so late frames do not authorize
early reuse of FP16. Physical HDR switching and hotplug remain untested.

### Native 4K retest: compositor GPU starvation

The copied Sway logged “Failed to obtain a high-priority device queue”
and fell back to normal priority. BC250's installed `/usr/bin/sway` has
`cap_sys_nice=ep`. With it, wlroots successfully created a Vulkan queue
with `VK_QUEUE_GLOBAL_PRIORITY_HIGH_EXT`. The sharing patch doesn't
change device creation.

Repeated the physical gameplay test using the installed Sway on an
isolated VT. A transient systemd unit mounted each instrumented library
read-only over `/usr/lib/libwlroots-0.20.so` **only inside that unit**.
Verified the mapped inode and effective capability. Logged the selected
priority after successful device creation. For the normal-priority
control, skipped the global priority request in render/vulkan/vulkan.c,
keeping Sway's CPU scheduling permissions and the shared image unchanged.

| Renderer | Vulkan queue | GPU busy | Buffers/s | Flips/s | Submit → fence ms, median / p95 | Flip interval ms, median / p95 |
|---|---|---:|---:|---:|---:|---:|
| Shared | High | 99.8% | 44.62 | 44.67 | 10.12 / 15.59 | 16.67 / 33.33 |
| Shared | Normal | 99.8% | 45.02 | 18.07 | 47.69 / 57.36 | 50.00 / 66.67 |
| Stock | High | 99.6% | 44.28 | 44.23 | 10.18 / 16.03 | 16.67 / 33.33 |
| Shared repeat | High | 99.8% | 44.47 | 44.52 | 10.30 / 15.70 | 16.67 / 33.33 |

Timestamped immediately before vkQueueSubmit2KHR with CLOCK_MONOTONIC.
Duplicated the exported render sync file and read its kernel fence
timestamp via SYNC_IOC_FILE_INFO on the next submission, without a CPU
wait. This measures time to completion **including queueing**, not shader
execution time. At normal priority 98% of submissions took longer than
16.67 ms to signal, versus 2.7% in the first shared high-priority run.
Most of the delay was before the render fence, not waiting for scanout.
Sway's drm-engine-gfx counter advanced by about 0.50 ms per submission
at normal priority and 0.49 ms in the high-priority repeat (10 s and
16 s subsamples respectively). The large change in completion latency
without a comparable change in engine time points to GPU scheduling.

Keep the packaged Sway's queue priority when testing or deploying
wlroots. No extra priority for Gamescope or the game is needed. The
64 MiB saving survives at high priority. Native 4K still runs below the
display's 48 Hz VRR floor on average; 1440p FSR remains preferable for
steady 60 Hz. Similar flip and submission rates don't prove every
game frame was displayed.

### Headless Sekiro benchmark on BC250

Four fullscreen title-screen runs with the same sekiro.sh, Gamescope FSR,
MangoApp, preemptive upscaling off and 4K ICC output. No save loaded.
Each run measured seconds 40–85 from the first headless output commit
(2,699 intervals), with validation disabled. Run 2 preceded the final
recording-lifetime guard and error-path cleanup; run 3 used the final patch.

| Run | FP16 MiB | Commits/s | Median ms | p95 ms | p99 ms | Worst ms |
|---|---:|---:|---:|---:|---:|---:|
| 1 stock | 128.1 | 60.00 | 16.642 | 17.226 | 17.663 | 18.234 |
| 2 shared | 64.0 | 60.00 | 16.646 | 17.252 | 17.658 | 19.087 |
| 3 shared | 64.0 | 60.00 | 16.667 | 16.908 | 17.265 | 17.755 |
| 4 stock | 128.1 | 60.00 | 16.657 | 17.292 | 17.707 | 18.400 |

Runs 3 and 4 also sampled Sway's drm-engine-gfx counters by client ID.
Graphics engine time per commit was approximately 2.16 ms in both.
There was no clear regression here, but these intervals measure compositor
submissions, not unique game frames or input latency. The 60 Hz cap and
light title-screen load can hide costs. See the physical tests above.

### Reproducing the headless test

For benchmarking only, apply
[wlroots-headless-benchmark.patch](sources/wlroots-headless-benchmark.patch)
to **both** source trees. It holds the previous frame to force swapchain
rotation, logs monotonic output commit timestamps and advertises simulated
BT.2020/PQ. Apply the sharing patch only to the candidate. Never ship
the benchmark changes. Build each tree with:

```sh
meson setup build -Dexamples=false -Dbuildtype=release -Dwerror=false
ninja -C build
cp /usr/bin/sway build/test-sway
LD_LIBRARY_PATH="$PWD/build" WLR_BACKENDS=headless WLR_HEADLESS_OUTPUTS=1 \
  WLR_RENDER_DRM_DEVICE=/dev/dri/renderD128 WLR_RENDERER=vulkan \
  WLR_VK_SHARED_BLEND=1 build/test-sway -c "$PWD/test.conf" 2>commits.log
```

Use a private working directory. The copied binary avoids the system
binary's file capabilities, which prevent LD_LIBRARY_PATH overrides.
This is suitable for allocation checks, not saturated GPU benchmarks.
Verify the mapped library in /proc/PID/maps. For test.conf use:

```sway
xwayland disable
output * mode 3840x2160@60Hz
output * render_bit_depth 10
output * color_profile icc /home/ilma4/.local/share/color/icc/Dell_U2725QE_DisplayP3_v2.icm
```

Point WAYLAND_DISPLAY and SWAYSOCK at the **test** session and clear DISPLAY
for native Wayland. Start test Sway with `WLR_VK_FSR=1 WLR_VK_FSR_DIRECT=1`
in addition to shared blending. Use a disposable copy of the Wine prefix.
Check the game is on HEADLESS-1. Compare
COMMIT intervals before screenshots; take captures only after sampling.
For the separate simulated HDR check replace the ICC line with
`output * hdr on`. Sway rejected HDR with an active ICC profile.

### Final patch checks

- Khronos synchronization validation reported no hazards in the patched
  ICC and simulated HDR runs. Eight PPM hashes per mode matched stock:
  six disjoint moves of a translucent foot window and a round trip from
  4K to 1080p and back. The ICC comparison also passed without the
  benchmark backend patch. Captures don't check all 10 bits or HDR signaling.
- With sharing off, two FP16 allocations remained on one rotating output.
  With sharing on, two equal-size outputs retained one allocation each.
- A one-shot injected submit failure on the final move recovered with
  the stock capture hash. A persistent failure produced two attempts
  (initial plus one retry), then waited for external damage.

### Why the first prototype needed changes

Ran Khronos validation 1.4.370 with VK_LAYER_VALIDATE_SYNC=1, including
grim captures and a 4K → 1080p → 4K mode change. The stock renderer
reported read-after-write on FP16 load and write-after-write on store.
The first sharing prototype still reported the latter: DONT_CARE is
not a guarantee that the store performs no write. Adding
COLOR_ATTACHMENT_OUTPUT / COLOR_ATTACHMENT_WRITE to the destination
of the subpass 0 → 1 dependency alongside FRAGMENT_SHADER /
INPUT_ATTACHMENT_READ eliminated the reported hazards. Captures matched
stock in both ICC and simulated HDR tests. This is not proof of correct
synchronization under all workloads.

Forced the rectangle-union bounding-box fallback while moving a translucent
window between disjoint positions. With normal discard on this driver the
capture still matched. With a diagnostic magenta clear of FP16 before each
pass, **890,600 pixels differed** from stock with the fallback, zero without.
This demonstrates reads outside the repainted region, not spontaneous
corruption on BC250. Avoid sharing across outputs or capture targets:
stale pixels could come from unrelated content.

Injected one rectangle allocation failure on the last move. Rejecting
the pass marked the whole output damaged but did not schedule a repaint:
grim waited about 25 seconds until another move was sent. Explicitly
scheduling a frame after invalidation recovered without further input
and matched stock in both modes. Bound retries to avoid a busy loop on
persistent failure. Prefer reusing exact scene damage over allocating
a second region that can fail.
