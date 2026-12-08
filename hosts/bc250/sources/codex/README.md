# BC-250 pacman security review

Whenever an accepted exception skips review, both review hooks print each
skipped warning with its original severity, affected file, full explanation,
exception ID and saved report path. The output identifies these as accepted
risks that remain present while installation is permitted.

Use `sudo pacman -Syu` or `yay` normally. `/usr/local/bin/pacman` is the guarded
launcher; `/usr/bin/pacman` remains the original package manager. If a shell has
cached the old command path, run `hash -r` or open a new shell. Yay is configured
to use the guarded absolute path.

To disable all configured package reviews for one command, use exactly `true`:

```sh
NO_PACKAGE_REVIEW=true yay -Syu
sudo NO_PACKAGE_REVIEW=true pacman -Syu
```

Other values, including `false`, `TRUE`, and `1`, keep checks enabled. With yay,
the bypass selects ordinary makepkg and a root-owned pacman launcher that carries
the opt-out across sudo. For direct pacman calls, place the assignment after
`sudo`; sudo normally drops a variable supplied before it. This skips AI reviews
and their evidence checks, while retaining pacman's usual package validation.

`/etc/pacman.d/hooks/00-bc250-codex-review.hook` runs before installation or
upgrade. It reviews ONLY packages actually selected from `bc250-cachyos`.
Packages selected from Arch, CachyOS, or other repositories skip AI review, even
when BC-250 also provides a package with the same name. The existing AUR review
configuration remains separate.

One fresh Codex session reviews all selected BC-250 packages in the transaction,
combining their actual archive evidence and matching packaging sources. Any
security finding (at any severity), incomplete review, timeout, source mismatch,
missing evidence, malformed response, or service failure aborts the transaction.
There is no cached approval or interactive override.

Accepted findings can be documented in the root-owned policy
`/etc/package-review/exceptions.json`. BC-250 exceptions pin package name,
version and full archive SHA256, so the exact previously reviewed artifact can
skip Codex even if its old recipe assets are no longer published. The cached
archive must still match its selected repository checksum. A different version
or archive hash goes through normal review. Unexcepted packages in a mixed
transaction are reviewed together in one Codex session.

AUR exceptions pin the complete packaging-file snapshot (including file modes)
and PKGBUILD hash. Any change to that snapshot invalidates the exception. This
is a packaging-source baseline; downloaded upstream sources are protected only
by the recipe's own pinned checksum/signature checks. An exception records an
accepted risk and does not repair the package. It does not suppress arbitrary
future findings or mark an incomplete review as complete. Missing policy means
normal review; malformed or writable policy fails closed. The policy is readable
by the AUR reviewer but writable only by root.

The launcher loads a small transaction recorder into that pacman process only.
It intercepts `alpm_trans_commit` to record the actual selected repository,
version, archive filename, SHA256 and cache locations. A root-owned temporary
manifest lives under `/run/bc250-codex` while the transaction runs. The library
removes LD_PRELOAD from child environments and deletes the manifest afterward.
It does not change repository selection or package-manager arguments.

For transactions containing BC-250 packages, the recorder also starts a
single-use local socket broker before commit. Pacman 7.1 denies network access
inside transaction hooks; the broker performs source fetching and launches the
unprivileged Codex runner outside that network namespace. The hook waits on a
root-only Unix socket for its verdict. Pacman's network restrictions for other
hooks and package scriptlets remain enabled. The broker accepts one request,
validates targets against the manifest, and exits when review ends; it is not a
persistent service. Its socket is removed at transaction completion.

The hook checks the cached archive against the selected sync database SHA256.
It locates the exact published PKGBUILD by matching its SHA256 to the archive's
`.BUILDINFO`, and checks the published `.SRCINFO` name/version. Local sources,
patches, install scripts and configurations come from release assets or the
published source revision. Inherited CachyOS local sources use the published,
pinned CachyOS packaging URL. Supplied source SHA256 values are checked when
available. Missing historical assets or mismatches block rather than reviewing
an unrelated current recipe.

Archives are streamed and inspected without extracting or executing them.
Evidence includes `.PKGINFO`, `.BUILDINFO`, `.INSTALL`, executable/interpreter
scripts, systemd units, pacman hooks, udev rules, configuration, privileged paths,
symlink targets, owners and permissions. Ordinary data and library paths are
summarized by directory. Compiled binaries are represented by inventory metadata;
their machine code is not audited. Static remote patches/scripts hosted by this
repository or CachyOS on GitHub are included. Remote upstream source archives are not
downloaded or audited. Hash comparisons establish consistency with published
metadata, not independent proof that the binary was built from reviewed sources.

Codex runs as `ilma4`, in a neutral temporary directory with a read-only sandbox,
shell tools disabled, user configuration ignored, and package data treated as
untrusted input. Its only configured MCP tools list, read and search the supplied
evidence. Those local read-only tools are preapproved for automation. Reviews use
the existing Codex login and require network access/Codex usage.

Reports and diagnostic logs:
`/home/ilma4/.local/state/bc250-codex-review/`

Limits: 2 MiB per source/script, 32 MiB combined evidence, 500,000 archive entries,
ten minutes for Codex and eleven minutes for its runner. Exceeding a limit blocks.
Source collection uses bounded HTTP requests with 45-second timeouts.

Direct `/usr/bin/pacman` calls lack the recorded selection. The hook passes them
only when no target name exists in the BC-250 database; otherwise it aborts and
asks for `/usr/local/bin/pacman`. This is intentional: it cannot safely guess
which repository supplied an overlapping name. Other frontends should use the
launcher too. Local `pacman -U` packages are outside this repository-only policy;
the existing AUR hook handles packages built through yay. Alternate/chroot roots
are unsupported by this hook.

Installed files are root-owned:

- `/usr/local/bin/pacman`: launcher.
- `/usr/local/lib/bc250-codex/transaction.so`: libalpm recorder.
- `/usr/local/libexec/bc250-codex/`: collector, Codex runner and evidence reader.
- `/etc/pacman.d/hooks/00-bc250-codex-review.hook`: blocking hook.

Source code, tests, and this note are in
`/home/ilma4/.local/share/bc250-codex-hook/`. After incompatible libalpm API changes,
recompile `transaction.rs` and install the resulting library. The library uses
libalpm symbols provided by pacman rather than depending on a fixed SONAME.

Build the dependency-free Rust library with:

```sh
rustc --edition=2021 --crate-type=cdylib -D warnings -C opt-level=2 \
  transaction.rs -o transaction.so
sudo install -o root -g root -m 755 transaction.so \
  /usr/local/lib/bc250-codex/transaction.so
```

To disable, remove the `.hook` file and the `yay.opt.pacman_bin` assignment from
`~/.config/yay/init.lua`. The launcher can then be removed from `/usr/local/bin`;
the original `/usr/bin/pacman` remains untouched.
