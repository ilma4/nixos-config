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

## Why stock wlroots is sufficient for fullscreen Sekiro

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
Check swapchain slot retention and Vulkan read_pixels_cache in wlroots
before attributing that memory to the game.
