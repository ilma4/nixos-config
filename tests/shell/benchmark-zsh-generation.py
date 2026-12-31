#!/usr/bin/env python3
"""Benchmark warm, unchanged-generation Zsh prompt checks (no shell restarts)."""

import argparse
from pathlib import Path
import platform
import random
import statistics
import subprocess


ZSH = r"""
emulate zsh
zmodload -F zsh/stat b:zstat || exit 1
zmodload zsh/datetime || exit 1
typeset -r link=$1 mode=$2
typeset -ri iterations=$3
typeset -a initial
[[ -L $link ]] && zstat -A initial +link "$link" || exit 2
typeset -r known=$initial[1]

function baseline { return 1 }
function current {
  local -a gen
  [[ -n $known && -L $link ]] &&
    zstat -A gen +link "$link" &&
    [[ $known != $gen[1] ]]
}
function single {
  local -a gen
  [[ -n $known ]] &&
    zstat -A gen +link "$link" 2>/dev/null &&
    [[ -n $gen[1] && $known != $gen[1] ]]
}
typeset -i next_check=0
function throttled {
  (( EPOCHSECONDS >= next_check )) || return 1
  next_check=$(( EPOCHSECONDS + 2 ))
  single
}
function external {
  local gen
  gen=$(command readlink "$link") && [[ $known != $gen ]]
}

# Keep loop, function dispatch, and branch overhead identical in every case.
repeat 10; do
  if "$mode"; then exit 3; fi
done
typeset -F 9 start=$EPOCHREALTIME
repeat $iterations; do
  if "$mode"; then exit 3; fi
done
printf '%.6f\n' "$(( (EPOCHREALTIME - start) * 1e6 / iterations ))"
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--link", type=Path, default=Path("/run/current-system"))
    parser.add_argument("--zsh", default="zsh")
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--iterations", type=int, default=30_000)
    parser.add_argument("--external-iterations", type=int, default=250)
    args = parser.parse_args()
    if min(args.rounds, args.iterations, args.external_iterations) < 1:
        parser.error("rounds and iteration counts must be positive")
    if not args.link.is_symlink():
        parser.error(f"{args.link} must be a symlink")

    version = subprocess.check_output([args.zsh, "--version"], text=True).strip()
    print(f"{platform.node()} ({platform.system()} {platform.machine()}), {version}")
    print(f"{args.link}; {args.rounds} rounds; {args.iterations} calls/round "
          f"({args.external_iterations} for external)", flush=True)

    samples = {mode: [] for mode in ("baseline", "current", "single", "throttled", "external")}
    rng = random.Random(42)
    for _ in range(args.rounds):
        order = list(samples)
        rng.shuffle(order)
        for mode in order:
            iterations = args.external_iterations if mode == "external" else args.iterations
            result = subprocess.check_output(
                [args.zsh, "-fc", ZSH, "benchmark", str(args.link), mode, str(iterations)],
                text=True,
            )
            samples[mode].append(float(result))

    print(f"{'check':<12} {'median µs':>12} {'added µs':>12} {'range µs (raw)':>20}")
    for mode, times in samples.items():
        delta = statistics.median(t - b for t, b in zip(times, samples["baseline"]))
        print(f"{mode:<12} {statistics.median(times):12.3f} {delta:12.3f} "
              f"{min(times):9.3f}–{max(times):.3f}")


if __name__ == "__main__":
    main()
