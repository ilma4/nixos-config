# Deployment and status

Run from the deployment checkout with Python 3.11+, Jujutsu, Nix, and the same
SSH access used for the previous Bash script:

```sh
./utils/deploy-all.py status           # show cached results without connecting to targets
./utils/deploy-all.py status --refresh # check live state without deploying
./utils/deploy-all.py deploy   # check targets, ask what to deploy, then apply (also the default)
./utils/deploy-all.py deploy --refresh # force a fresh Tailscale check during preflight
./utils/deploy-all.py deploy nas.config         # check and deploy only the NAS configuration
./utils/deploy-all.py deploy nas.config tailscale # check and deploy only these targets
./utils/deploy-all.py deploy hosts              # host configurations only (like `hosts`)
./utils/deploy-all.py deploy keys               # SSH keys only, no Nix hosts or push
./utils/deploy-all.py deploy bc250.recovery     # always rebuild, even if nothing changed
./utils/deploy-all.py status msi-modern         # cached configuration, Zed, and Pi status for this laptop
./utils/deploy-all.py status msi-modern.zed     # just this laptop's Zed inventory
./utils/deploy-all.py status keys --refresh     # live status for a group
./utils/deploy-all.py status zed --refresh      # live Zed inventory only
./utils/deploy-all.py hosts    # check and approve host updates only
./utils/deploy-all.py hosts --yes  # deploy pending hosts without asking
./utils/deploy-all.py hosts --host nas  # check and approve NAS updates only
./utils/deploy-all.py hosts --host nas --host quicksilver --yes  # deploy pending updates on these two hosts
./utils/deploy-all.py bc250.config # deploy CachyOS files without a Nix rebuild
./utils/deploy-all.py status --refresh --revision main@origin
./utils/deploy-all.py github.keys --parent
./utils/deploy-all.py zed             # list unmanaged Zed extensions and downloads
./utils/deploy-all.py pi              # list unmanaged global Pi extensions and packages
```

Zsh completion for targets, flags, and Jujutsu bookmarks is installed when
`i4.dev.nix.enable` is enabled. To try it without rebuilding, run this from
the repository root in Zsh:

```zsh
fpath=("$PWD/scripts/completions" "${fpath[@]}")
autoload -Uz compinit && compinit -D
```

After `deploy` or `status`, each argument selects a target (`nas.config`,
`nas.zed`, `bc250.keys`, `tailscale`, …) or a group (`nas`, `all`, `hosts`,
`keys`, `keys-remove-extra`, `zed`, `pi`, …). A host group selects all its
available targets, including read-only Zed and Pi inventories where applicable.
For example, `status nas` selects `nas.config`, `nas.zed`, and `nas.pi`.
`bc250` selects its configuration, SSH key deployment and cleanup, and
recovery ISO; use `bc250.config` to select only the configuration.

Groups expand recursively in place and duplicate targets are checked only once.
For example, `all` includes the `hosts`, `zed`, and `pi` groups. `hosts` remains
configuration-only; `local` selects the local machine's group and `local.config`
selects just its configuration. With no targets, all targets are used. Run
`./utils/deploy-all.py --list-targets` to see which selectors are available.

Selections with a Nix host or an audit
target go through the live preflight and only offer pending targets;
selections of extras only (`deploy tailscale`, `deploy keys`) deploy
directly, as a bare target did. Bare targets without a mode still work
(`./utils/deploy-all.py bc250.keys`, `./utils/deploy-all.py zed`). Existing
job IDs such as `bc250-keys` and `recovery` also remain accepted aliases.

By default, deployments require a clean, empty working change on top of the
revision to roll out. Use `--revision REVSET` (which must select one commit),
or `--parent` as shorthand for `--revision '@-'`, to use a temporary Jujutsu
workspace without cleaning your current checkout. These flags work for both
status and deployment. The workspace is colocated with a Git worktree and
removed after use. Nix reads the worktree's committed `HEAD` via
`git+file:…?ref=HEAD`, without including uncommitted changes.
Tailscale uses the existing Terraform state from the original checkout (for
revision snapshots with a wrapper that supports it).

The default command checks all targets live and
saves the results. It then asks about pending targets individually, with
**Yes** as the default for hosts, key additions and Tailscale. Recovery,
key cleanup targets, and individual key removals default to **No**. Target
selection, per-key removal review, and approval of the exact saved Terraform
plan all happen before pushing or deploying anything. Up-to-date and
unreachable targets are skipped. A reachable Nix host that reports no
valid revision is considered pending. A local host whose revision check
fails can still be selected to establish a deployment baseline.
Without a terminal, use `hosts --yes` for
an unattended host rollout. Repeat `--host` with `hosts` to limit both checks
and deployment to specific hosts. Use `local.config` for only a local rebuild;
`nas.config` on the NAS or `quicksilver.config` on Quicksilver also rebuilds
locally rather than connecting over SSH.

If GitHub key deployment was selected, the script attempts it before pushing
so the new keys can be used for authentication and signature verification.
If any Nix hosts were selected, the script reconciles with `origin/main` and
pushes `@-` before deploying them. If a rebase is needed and approved, rerun
the command to review the plan for the new revision. A revision selected via
`--revision` or `--parent` is never automatically rebased onto `origin/main`.
For approved Nix hosts it runs `nixos-rebuild` or `darwin-rebuild` directly on the
caller with the Git flake at `HEAD`. It uses the signed updater on NAS (LAN first)
and Quicksilver (Tailscale SSH). If Jujutsu signs on push, deploy uses the new commit ID
after verifying that the change and its contents are unchanged and match
what was pushed. After this revision barrier, independent targets run in
parallel. If both laptop and NAS are selected, the script probes the laptop's
configured SSH Nix store **from the NAS**. When reachable, NAS waits for a
successful laptop deployment; otherwise both can build at once. A selected
Tailscale apply also precedes NAS route advertisement. Failed prerequisites
block dependents, not unrelated jobs. Nix hosts retry failures and report their active revision via
`i4-revision`, which is checked against the requested revision. The standalone
`nix-rebuild` command still uses a temporary snapshot.

Explicit extra commands below don't run the full preflight or push or switch
hosts. Terraform plans are held in a private temporary directory until the run ends.
All deployments end with a summary of completed, declined, or failed actions,
including how many keys were added, removed, or kept.

### Agents and CI

If either stdin or stdout is not a terminal, the script automatically streams
target-prefixed logs without prompts or a dashboard. This includes redirecting
or piping stdout. If your runner allocates a terminal, pass `--non-interactive`
to force the same behavior.

```sh
./utils/deploy-all.py status --refresh nas > status.log
./utils/deploy-all.py deploy --yes --revision main@origin nas.config > deploy.log 2>&1
```

Every non-interactive deployment requires `--yes`, including when deploying
only an extra. This approves normal changes, including applying the exact
saved Terraform plan if Tailscale is selected. Prefer naming only the targets
you intend to deploy. Broad selections omit key cleanup; explicitly requesting
key removal is an error. Cached and live status do not require `--yes`.

Configure credentials, SSH host trust, and any required passwordless commands
before running in CI. The script will not rebase or open a browser to sign in.
GitHub key changes that need a one-time login still require an interactive
run. A failed or unavailable target returns nonzero unless it recovers during
the run. Unrelated jobs can still succeed, so check the summary before retrying.

### Watching a rollout

`deploy` (the default) and `hosts` first open the dashboard to check targets
in parallel. Five seconds after the checks finish, the dashboard closes so
you can review and approve the plan.
Approved jobs then run in a second dashboard, in parallel except where one
job depends on another. `status --refresh` uses the same checks without
deploying. Plain `status` prints cached results without opening the dashboard.
Both status summaries use the same colors on a terminal. Set `NO_COLOR=1`
to disable colors.

The dashboard opens on **Overview** with live tiles and job tabs on the left.
Related jobs share an Overview tile and a sidebar heading (for example,
BC250 configuration, deploy keys, remove extra, and recovery). Status and
deployment summaries use the same groups. Each job runs and reports its own result.
The progress bar counts finished jobs; running jobs show a
spinner and elapsed time. Green means success, red means failed, orange
means unavailable (for example, an SSH connection failed), cyan means
running, and yellow means a live check found changes to deploy. Terminals
with limited colors may show unavailable in yellow too.
Click an Overview job tile or a sidebar tab to view that job's output.
You can also use arrow keys or `j`/`k` to select a job, and Page Up/Down to
browse tiles or scroll the log. Type directly into the job to answer a
prompt. When the selected job is waiting for typed input, `j` and `k` go
to the job; the arrow keys still navigate.
`INPUT?` flags common password, login and confirmation prompts, including
terminals that turn echo off. This is a hint, not a guarantee: any running
tab can accept input, and focus never jumps while you type. Ctrl-C interrupts
the rollout; it does not undo changes already made. Each finished dashboard
closes after a five-second countdown. Press Enter or `q` to continue sooner.
Without an interactive terminal, workers run in parallel with combined output
and no countdown or terminal input.

If Quicksilver shows **Tailscale login**, select its tab and click the
underlined URL in the job log or press Enter. If the browser doesn't open,
copy the URL from the log (hold Shift while selecting in most terminals).
The check continues after you sign in.
Without a terminal, the check reports that login is required and tells you
which command to run before retrying.

## What the status means

The cache is `${XDG_CACHE_HOME:-$HOME/.cache}/i4-deploy/status.json`. It records
the last successful deployment per target, with its UTC date and deployment
inputs. A failure or a declined offer does not clear a previous success.
`status` uses the last observation if it was checked against the current
inputs. Otherwise it compares the recorded deployment, if any, with the
desired inputs. Status compares Nix hosts, the recovery release, and the
Zed/Pi inventories with `@-` by default, and uses the working copy for other
inputs. Older revisions that don't expose the inventory settings cannot be
audited against those settings.
It may need locally missing Nix inputs to evaluate the desired recovery release.

### Zed inventory

`zed` runs only the read-only inventory. The same checks run in
`status --refresh` and the default deployment preflight (not `hosts`).
They evaluate the selected revision's Home Manager profiles on the
workstations and NAS, and connect only if Zed is enabled for the deployment
user. Plain `status` displays the cached report for that revision.

The inventory compares installed extension IDs with the effective
`auto_install_extensions` settings (including host overrides and filters)
and Home Manager's Zed extension list. It also lists Zed's own downloaded
language servers, formatters, other tools, Node/npm runtime and direct npm
packages. A downloaded copy is reported even if Nix provides its own copy of
the tool. The scan covers Zed's standard per-user data directory, not project
dependencies, npm caches, or tool installations elsewhere in the user's PATH.
Findings are informational: the script does not propose or perform changes.

### Pi inventory

`pi` runs only the read-only Pi inventory. Like Zed, it is included in
`status --refresh` and the default deployment preflight. It checks profiles
with `i4.pi.enable` set. Global package registrations (including npm and Git)
are compared with the sources installed by `i4-update-pi`. The report also
lists unmanaged global extension files, directories and explicit paths from
Pi settings. It does not scan project-local extensions, temporary caches,
or run Pi, npm, or extension code.

The cache does not detect drift on its own. Use `status --refresh` to check
the running Nix host revisions and BC250's managed files, read installed SSH
keys (port 23 on Hetzner and both key types on GitHub), run a Terraform plan
without applying, and inspect the
live recovery partition's release, embedded keys, and systemd-boot files.
The recovery check uses read-only mounts in a private namespace; it does not
reboot or test booting the image.

When keys differ, select the target's dashboard tile or tab to see present,
missing, and extra keys by fingerprint, with comments, SSH options, and
separate authentication and signing statuses for GitHub. The summary and
cache keep only the short result.

Refresh saves the result and its UTC check time. `unavailable` means the
SSH connection could not be established or was lost (including access
failures); `unknown` means the check failed for another reason. Refresh exits
with status 1 in either case, but still checks and saves the other targets.
It does not change the last deployment date or invent one for an unrecorded
target. A successful deployment supersedes the previous observation.

The local system may not report a Git revision if it was built from a
temporary snapshot. After a successful recorded rollout, refresh can still
verify that the active generation matches the one that was deployed.

## Public SSH keys

```sh
./utils/deploy-all.py keys
./utils/deploy-all.py bc250-keys
./utils/deploy-all.py keenetic-keys
./utils/deploy-all.py hetzner-keys
./utils/deploy-all.py github-keys
./utils/deploy-all.py keys-remove-extra       # review extras on all key targets
./utils/deploy-all.py bc250-keys-remove-extra # review extras on one target (same suffix for the others)
```

BC250, Keenetic, and Hetzner use `constants.nix:main-pub-keys` plus any
service keys under `constants.nix:protected-ssh-keys.<target>`.
BC250 uses `ilma4@bc250`;
Keenetic uses `admin@192.168.1.1` on port `2222` and
`~/.ssh/authorized_keys`. To override the router destination, set
`DEPLOY_KEENETIC_SSH` to an SSH alias specifying the hostname, user, and port.
Set up and verify known host keys before the first run; the tool does not
accept unknown host keys automatically.

Key deployment targets only add missing keys. The separate `-remove-extra`
targets only remove approved extras. Live status reports missing keys on
the deploy target and extras on the removal target; both show key details
by OpenSSH fingerprint. Run `status --refresh` to replace cached checks
from before the split.

Extra means installed but not listed as a main or protected key for the device
in the selected revision (or as a GitHub key for GitHub). Key deployment
installs missing service keys only on their designated target. An existing
unrestricted copy is replaced with the configured restricted entry; a copy
that already has different SSH options requires manual review. On Hetzner,
service entries are written via SFTP instead of `install-ssh-key`, which
would add an unrestricted RFC4716 copy. The NAS relay key can only run the
append-only restic endpoint on the Storage Box.
The [Home Assistant Keenetic adapter](../hosts/nas/docker-services/keenetic-adapter/README.md)
key is restricted to the NAS LAN address and the read-only tracker queries.
Each extra entry requires its own confirmation, with **No** as the default. Neither
`--yes` nor a noninteractive run can approve removals. When both actions
are selected, cleanup waits for successful deployment on that target.
Cleanup verifies that all configured keys are present before removing any.

The device targets display any SSH options (such as `from=` or `command=`)
before asking to remove an extra entry. The script refuses to add an
unrestricted copy of a key that has only restricted entries. Comments,
unrecognized lines, and unapproved entries are preserved. Hetzner uses
its [`install-ssh-key` command][hetzner] for additions and SFTP for approved
removals on port 23.
The script rechecks the file before replacing it; don't edit it concurrently.
Existing credentials are required to log in. Verify logins with a configured
key before retiring an old one; the deployment does not test your private keys.

[hetzner]: https://docs.hetzner.com/storage/storage-box/backup-space-ssh-keys/

### GitHub

The `github-keys` target (also included in `keys`) reads
`constants.nix:github-pub-keys` and registers each key separately for SSH
authentication and SSH signing on the `ilma4` account. It checks which
registrations are present, missing, or extra. Authentication and signing
registrations are reviewed separately.

From a terminal, run:

```sh
./utils/deploy-all.py github-keys              # add missing registrations
./utils/deploy-all.py github-keys-remove-extra # review and remove extra registrations
```

Both commands first read GitHub's public key lists without a token. They only
ask for a one-time browser login as `ilma4` when a registration is missing
or you approve removal of an extra registration, respectively. If both
jobs make changes, they use separate logins. When the dashboard shows
**GitHub login**, select the corresponding job under GitHub, note the
one-time code in the log, and click the underlined URL or press Enter to
open the sign-in page.

This requires a version of `gh` whose `auth logout` revokes OAuth tokens (its help
shows `--no-revoke`). The script requests the key-write scopes only for that
login. It ignores token environment overrides, leaves your normal `gh` login
untouched, and revokes the temporary token even if a key change fails.

The temporary credentials are stored in a private `github-auth` directory
next to the deployment cache. If revocation cannot be confirmed, the script
keeps that directory and prints an isolated logout command to retry. If the
process is killed before cleanup, rerun `github-keys` for the same recovery
instructions. Do not delete the directory as a substitute for revoking the
token.

Test SSH with `ssh -T git@github.com` and check that a commit signed locally
with a registered key shows as **Verified** on GitHub.

## Kindle

```sh
./utils/deploy-all.py kindle
```

Deploys to `root@192.168.1.78` on port `2222` (the `kindle` SSH entry in
[`hosts/msi-modern/home.nix`](../hosts/msi-modern/home.nix)):

- the `main-pub-keys` from `constants.nix` to KOReader's
  `/mnt/us/koreader/settings/SSH/authorized_keys` (missing keys only,
  existing entries are preserved);
- the `foot` terminfo entry, recompiled on the Kindle. The local entry is
  exported with `infocmp -1 foot` and rebuilt with the Kindle's own `tic`
  into `/usr/share/terminfo/f/foot`, because the Kindle's ncurses 5.6
  cannot read the ncurses 6.6 extended-number format. The root filesystem
  is temporarily remounted read-write for the install and remounted
  read-only afterwards.

The live check recompiles the source into a private `/tmp` directory and
compares its SHA-256 with the installed entry, and verifies that all main
keys are present. Like other extras, `kindle` is part of the default
`deploy` plan and is only offered when the live check finds drift.

## Tailscale

```sh
./utils/deploy-all.py tailscale
```

Deployment preflight reuses the last successful Tailscale check or apply for
30 days if the Terraform inputs still match. If the result is missing, expired,
failed, or for different inputs, preflight runs a fresh Terraform plan. Use
`deploy --refresh` (or just `--refresh`) to bypass the cache, or
`status --refresh` to check without deploying.

Live checks and deployments use the Terraform and SOPS already on
`PATH` rather than starting Nix on each call. The default development shell
provides both: reload direnv or run `nix develop` before using them. The first
shell load may still need to build Terraform.

The [Terraform wrapper](../infra/tailscale/README.md) requires the existing
local state and SOPS credentials. If the age key is root-only, use a terminal
for fresh checks and deployments so sudo can prompt. For unattended checks, point
`SOPS_AGE_KEY_FILE` at a readable identity authorized to decrypt these
credentials. Deployment asks for approval after showing
Terraform's plan. To see the details behind a pending live status, run the
wrapper's `plan` command. For a coordinated rollout, select both Tailscale
and NAS to apply Terraform **before** switching NAS.

## CachyOS configuration on BC250

`./utils/deploy-all.py bc250.config` copies the managed files in
[`hosts/bc250/`](../hosts/bc250/README.md) to `ilma4@bc250` over SSH, with
noninteractive sudo for system files. It doesn't require Nix or write to the
recovery partitions. In addition to the managed files, the system apply
downloads the pinned [q36](https://github.com/Ninnix/q36) source tarball
from GitHub and SHA-256-verifies it before building the server, downloads
and SHA-256-verifies the Muse Glimmer 1.5 model pair, creates the `q36`
system user. `q36-muse.service` autostart is disabled (its enablement link
is removed on deploy), so deployment provisions it without starting it.
This target is also part of the default and `hosts`
plans; unlike the Nix hosts, it doesn't need a push.

## Recovery ISO on BC250

This workflow targets the machine reachable as `ilma4@bc250`. It overwrites
the **existing 4 GiB NixOS recovery partition** `/dev/nvme0n1p3`, not a
directory or the whole disk. The script checks the partition UUID, label, size,
and mount state, and requires the expected EFI partition and existing recovery
entry under `/boot`. It needs non-interactive sudo on that machine.

```sh
./utils/deploy-all.py bc250.recovery
```

The recovery command builds `.#bc250-recovery-iso`, the BC250 variant of the
[troubleshooting ISO](troubleshooting-iso.md), from the Git flake at `HEAD`.
On macOS it evaluates the derivation locally and
copies it to `msi-modern.local` for the x86_64 Linux build. It verifies the
uploaded ISO's SHA-256 before writing and compares the written bytes to the
image. It then replaces the **NixOS emergency recovery** systemd-boot entry
with one that uses the new ISO's matching kernel, initrd, and boot options.
It doesn't resize or move existing partitions, change the normal boot default,
or reboot. To use it, choose **NixOS emergency recovery** in the systemd-boot menu.

The BC250 ISO mounts the separate ext4 host-key partition (`/dev/nvme0n1p4`)
read-only at `/var/lib/bc250-recovery-ssh`. CachyOS does not mount it during
normal operation. Before building, the recovery deployment creates a missing
64 MiB partition in the free gap immediately before the ISO partition and
formats it only if blank. It temporarily mounts the partition in a private
namespace to provision a missing ECDSA P-384 key. It leaves existing private
keys in place.

If the generated or existing public key differs from the pin, deployment
prints a warning and the public key, and leaves the ISO unchanged. Review
the key, update `bc250.recovery-ssh.host-public-key` in `constants.nix`,
commit the change and rerun recovery deployment. Apply the updated Home
Manager config on SSH clients before using `ssh bc250-recovery`. Deployment
still refuses the portable ISO or an image that pins a different key. The
private key never goes into the repository or the image. Read-only mounting
prevents accidental changes, not copying by someone with disk access.

Writing the recovery partition is not atomic; keep a separate bootable copy
in case the write is interrupted. When the partition layout changes, review
the device checks in `utils/lib/deploy-all/deploy-recovery-bc250.sh` before using this command.

Run `recovery` explicitly to establish the first deployment baseline. After
that, the default rollout only offers another image when the set of main public keys or
the NixOS major release (e.g. `26.05` → `26.11`) changes. Ordinary lock-file
updates and other ISO edits don't trigger a prompt. An explicit `recovery`
always rebuilds and installs, including after an ISO edit.
