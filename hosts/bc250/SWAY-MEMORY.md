# Sway memory during fullscreen Sekiro

Tested Sway 1.12 / wlroots 0.20.3 (stock Vulkan renderer), Dell DP-1
3840×2160 at 60 Hz, XR30, SDR with the existing ICC configuration. Both
runs used [sekiro.sh](home/.local/bin/sekiro.sh) with Gamescope Wayland,
2560×1440 input, 4K FSR output, adaptive sync and MangoApp. No saved game
was loaded. HDR switching and gameplay latency were not tested.

The launcher disables preemptive upscaling by default. This keeps FSR
enabled but saves 95.6 MiB of shared buffers. To compare frame times
with the previous behavior in the same gameplay scene, run:

```sh
gamescope_upscale_preemptive=true ~/.local/bin/sekiro.sh
```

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

## Patched Gamescope on CachyOS

The [Gamescope PKGBUILD](sources/gamescope-dmabuf-extent/PKGBUILD) packages
3.17.1 with the two code changes from BC250's `~/gamescope` (8455369 and
93ed873). Both composed output and preemptive upscale buffers skip DRM
modifiers that cannot be sampled at the requested dimensions. This fixes
black 4K frames without disabling DCC globally. The launcher's separate
memory optimization is still optional.

The [BC250 deploy](README.md#applying-and-restoring) installs both patched
packages. For a manual build, copy the package directory to BC250 and run `makepkg -s` as a
regular user with base-devel installed. The package includes the matching
64-bit Vulkan WSI layer, uses system wlroots0.20 (stock or patched) and
omits OpenVR like the local build. Install with
`sudo pacman -U ./gamescope-dmabuf-extent-3.17.1-1-x86_64.pkg.tar.zst`.
To revert, install the repository package with `sudo pacman -S gamescope`.

**Launcher:** sekiro.sh uses `/usr/bin/gamescope` and leaves Vulkan layer
discovery to the system loader. No local Gamescope checkout is needed.

Tested the extracted package with vkcube on headless Vulkan Sway with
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
BC250. From that directory, run `makepkg -s` as a regular user with
base-devel installed. The [PKGBUILD](sources/wlroots-shared-blend/PKGBUILD)
includes Arch's libinput 1.33 compatibility patch, shared blending,
readback cache expiry and swapchain logging, **not** trimming or the
headless benchmark changes.

To install, run `sudo pacman -U ./wlroots0.20-shared-blend-0.20.3-3-x86_64.pkg.tar.zst`
and accept replacing wlroots0.20. Keep the packaged Sway binary for its
GPU priority. Set the two environment variables above **before** starting
a new Sway session; a config reload won't replace the library.
To revert, run `sudo pacman -S wlroots0.20` and restart Sway. This local
package needs manual updates when upstream wlroots or its dependencies change.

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
when launching sekiro.sh. Check the game window is on HEADLESS-1. Compare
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
