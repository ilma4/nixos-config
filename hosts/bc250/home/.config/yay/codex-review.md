# Codex AUR security review

When an exception skips review, the hook prints each accepted warning's
severity, affected file and explanation, along with the exception and report.

Enabled by `init.lua`. Use yay normally: `yay -S package` or `yay -Syu`.

To skip AUR and BC-250 reviews for one command:
`NO_PACKAGE_REVIEW=true yay -Syu`.
For direct pacman: `sudo NO_PACKAGE_REVIEW=true pacman -Syu`.
Only the exact value `true` disables reviews; unset/other values keep them enabled.

Documented accepted findings are stored in `/etc/package-review/exceptions.json`.
An AUR exception skips review only when the complete packaging snapshot and
PKGBUILD hash match the manually reviewed baseline. A changed file or recipe
returns to normal review. Accepted risks are recorded explicitly and remain
present in the software. BC-250 exceptions also require the exact name/version
and archive hash. The policy is root-owned; new versions are not auto-approved.

`AURPreInstall` runs a fresh Codex review for every AUR package base in the
operation. The hook stops the AUR operation on any security finding, incomplete
review, invalid response, Codex failure, or timeout. Findings of every severity
block; ordinary packaging practices alone should not be classified as findings.
No interactive override is provided by the hook; the environment opt-out above
bypasses it explicitly.

The configured makepkg wrapper verifies file fingerprints before invoking
`/usr/bin/makepkg`. Unchanged files can reuse that operation's approval for up to
one hour. Changes trigger another review. The next AURPreInstall always discards
that approval and performs a fresh review, even for unchanged packages.

The reviewer passes PKGBUILD, .SRCINFO, all git-tracked packaging files, and local
top-level `.install`, `.patch`, `.diff`, `.sh`, `.hook`, `.service`, and `.desktop`
files as data to Codex. Symlink/non-regular inputs are blocked. Binary files are
represented by their size and hash rather than their contents. Limits are 512 KiB
per file, 2 MiB total, and five minutes per review; exceeding a limit blocks.
The reviewer constants and security prompt can be adjusted in
`~/.local/bin/yay-codex-review`.

Codex runs in a neutral temporary directory with read-only sandboxing, shell
tools disabled, user configuration ignored, and package instructions treated as
untrusted data. It reuses your existing Codex login. Reviews consume Codex usage
and require service access. Reports are saved under
`${XDG_STATE_HOME:-~/.local/state}/yay-codex-review/`; failed CLI runs also save a
diagnostic log there.

This is a static packaging-file review, not an audit of upstream downloaded
source or a guarantee of safety. Official repository binary packages have no
PKGBUILD in the normal yay installation workflow and are not reviewed. The hook
does not roll back repository packages installed earlier in a combined upgrade.

Direct `makepkg`/`pacman` calls bypass this configuration. Explicit yay
`--makepkg` flags can override the guard. Local `yay -B` builds also use the
configured guard and require a git repository for collecting review inputs.

Files:

- `~/.config/yay/init.lua`: hook and makepkg guard configuration.
- `~/.local/bin/yay-codex-review`: static review and verdict validation.
- `~/.local/bin/yay-codex-makepkg`: guard before real makepkg.

To disable, remove the Codex autocmd and `yay.opt.makepkg_bin` assignment from
`init.lua`. This file currently contains only those additions.
