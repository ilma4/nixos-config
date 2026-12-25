/**
 * jj-workspace extension - work in a throwaway jj workspace, apply back on demand.
 *
 * /workspace [name]
 *   Creates a sibling jj workspace `../<repo-basename>-<name>` whose working-copy
 *   commit starts from the parent of the current `@` (so it shares the current
 *   parent), records where it came from in the session, then moves this session
 *   into it by spawning `pi --fork <session>` in the new workspace and shutting
 *   the old pi down. Pi has no in-process chdir: `ctx.newSession()` keeps the old
 *   runtime cwd, so tools would still edit the original workspace. `--fork`
 *   creates a new session file whose header cwd is the new workspace and copies
 *   the whole history, including the marker recorded below.
 *
 * /apply
 *   Only registered (and only effective) in a workspace spawned by /workspace.
 *   Duplicates the spawned workspace's `@` onto the original workspace's `@`
 *   (`jj duplicate @ --onto <original change id>`), then starts a fresh empty
 *   `@` in the spawned workspace so a second /apply does not re-duplicate the
 *   same changes. The spawned workspace and session are left in place.
 *
 * The child pi must not start while this pi is still shutting down: both
 * processes share one TTY, and shutdown drains input for up to a second
 * then restores the terminal (cooked mode, alt-screen off, Kitty/mouse
 * modes off) - starting the child first lets that restore clobber the
 * child's just-initialized terminal state, so the first keystrokes are
 * lost or kill it. So /workspace spawns a launcher that waits for this
 * process to exit and only then starts the child pi.
 *
 * The launcher must also own the TTY's foreground process group. When pi
 * runs from a shell it shares the shell's foreground group; a detached
 * (setsid) child sits in a background group, and tty reads from a
 * background group fail with EAGAIN (the SIGTTIN rule), so the child
 * pi would spin on an always-readable but unreadable stdin and never
 * see a keystroke. The launcher therefore stays in this process's
 * session, remembers the foreground group, steals it with tcsetpgrp
 * once this process exits, runs the child pi as its child (not exec,
 * so it can hand the foreground group back and wake the shell with
 * SIGCONT when pi quits), and restores the previous foreground group.
 * The shell is stopped (SIGSTOP) for the duration: an interactive shell
 * blocked in read() re-steals the foreground as soon as tcsetpgrp
 * interrupts it, which would put the child back in a background group.
 *
 * The "spawned by /workspace" state is a `jj-workspace` custom session entry
 * appended before the fork, so it survives in the forked session and is found
 * again on session_start by scanning the active branch. It is only honoured
 * when the entry's workspaceRoot is the current cwd, so resuming the original
 * session does not expose /apply.
 *
 * Pi only writes a session file once it holds a user/assistant message, so an
 * empty session's file does not exist yet when /workspace runs; the marker
 * append alone stays in memory. `materializeSessionFile` writes the header and
 * in-memory entries out first, or `pi --fork` fails on the missing file.
 *
 * direnv allows are keyed by absolute .envrc path, so the sibling workspace's
 * .envrc is unallowed even when the origin's is. When (and only when) the
 * origin's .envrc is already allowed, `allowDirenvInWorkspace` allows the
 * workspace's copy too.
 *
 * Project trust is keyed by directory in trust.json, so the sibling workspace
 * would prompt again even when the origin is trusted. `carryProjectTrust`
 * copies a saved trust for the origin root onto the workspace, and the child
 * is spawned with `--approve` when this session is trusted, so session-only
 * trust carries over too.
 */

import { spawn } from "node:child_process";
import {
	existsSync,
	mkdirSync,
	readFileSync,
	realpathSync,
	renameSync,
	writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import type {
	ExtensionAPI,
	ExtensionCommandContext,
	ExtensionContext,
} from "@earendil-works/pi-coding-agent";

const SPAWN_CUSTOM_TYPE = "jj-workspace";
const APPLY_CUSTOM_TYPE = "jj-workspace-apply";
const STATUS_KEY = "jj-workspace";
const NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

interface SpawnRecord {
	version: 1;
	originRoot: string;
	originChangeId: string;
	workspaceName: string;
	workspaceRoot: string;
	createdAt: string;
}

interface ApplyRecord {
	version: 1;
	workspaceRoot: string;
	workspaceName: string;
	originChangeId: string;
	sourceCommitId: string;
	duplicatedChangeId?: string;
	at: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null;
}

function parseSpawnRecord(data: unknown): SpawnRecord | undefined {
	if (!isRecord(data) || data.version !== 1) return undefined;
	const { originRoot, originChangeId, workspaceName, workspaceRoot, createdAt } = data;
	if (
		typeof originRoot !== "string" ||
		typeof originChangeId !== "string" ||
		typeof workspaceName !== "string" ||
		typeof workspaceRoot !== "string" ||
		typeof createdAt !== "string" ||
		!originRoot ||
		!originChangeId ||
		!workspaceName ||
		!workspaceRoot
	) {
		return undefined;
	}
	return { version: 1, originRoot, originChangeId, workspaceName, workspaceRoot, createdAt };
}

function parseApplyRecord(data: unknown): ApplyRecord | undefined {
	if (!isRecord(data) || data.version !== 1) return undefined;
	const { workspaceRoot, workspaceName, originChangeId, sourceCommitId, duplicatedChangeId, at } = data;
	if (
		typeof workspaceRoot !== "string" ||
		typeof workspaceName !== "string" ||
		typeof originChangeId !== "string" ||
		typeof sourceCommitId !== "string" ||
		typeof at !== "string" ||
		!workspaceRoot ||
		!workspaceName ||
		!originChangeId ||
		!sourceCommitId ||
		(duplicatedChangeId !== undefined && typeof duplicatedChangeId !== "string")
	) {
		return undefined;
	}
	return {
		version: 1,
		workspaceRoot,
		workspaceName,
		originChangeId,
		sourceCommitId,
		...(duplicatedChangeId ? { duplicatedChangeId } : {}),
		at,
	};
}

/** Last custom entry of `customType` on the active branch, if it parses. */
function lastCustomEntry<T>(
	ctx: ExtensionContext,
	customType: string,
	parse: (data: unknown) => T | undefined,
): T | undefined {
	let found: T | undefined;
	for (const entry of ctx.sessionManager.getBranch()) {
		if (entry.type === "custom" && entry.customType === customType) {
			const parsed = parse(entry.data);
			if (parsed) found = parsed;
		}
	}
	return found;
}

function samePath(a: string, b: string): boolean {
	const normalize = (p: string) => {
		try {
			return existsSync(p) ? realpathSync(p) : resolve(p);
		} catch {
			return resolve(p);
		}
	};
	return normalize(a) === normalize(b);
}

/** The spawn record for the current cwd, or undefined outside a /workspace workspace. */
function findSpawnRecord(ctx: ExtensionContext): SpawnRecord | undefined {
	const record = lastCustomEntry(ctx, SPAWN_CUSTOM_TYPE, parseSpawnRecord);
	return record && samePath(record.workspaceRoot, ctx.cwd) ? record : undefined;
}

function findLastApply(ctx: ExtensionContext, workspaceRoot: string): ApplyRecord | undefined {
	const record = lastCustomEntry(ctx, APPLY_CUSTOM_TYPE, parseApplyRecord);
	return record && samePath(record.workspaceRoot, workspaceRoot) ? record : undefined;
}

async function runJj(
	pi: ExtensionAPI,
	args: string[],
	cwd: string,
): Promise<string> {
	const result = await pi.exec("jj", args, { cwd, timeout: 30_000 });
	if (result.code !== 0) {
		const detail = (result.stderr || result.stdout || "").trim();
		throw new Error(`jj ${args.join(" ")} failed${detail ? `:\n${detail}` : ""}`);
	}
	return result.stdout.trim();
}

/**
 * Write the in-memory session to its file if pi has not done so yet.
 * Pi defers creating the file until a user/assistant message exists, so on a
 * fresh empty session appending the spawn marker (a custom entry) leaves
 * `getSessionFile()` pointing at a file that does not exist and `pi --fork`
 * fails. The header plus `getEntries()` are exactly what pi itself writes,
 * in the same order, so writing them out here makes the fork work without
 * injecting a fake message to trigger pi's own persistence.
 */
function materializeSessionFile(ctx: ExtensionContext, sessionFile: string): void {
	if (existsSync(sessionFile)) return;
	const header = ctx.sessionManager.getHeader();
	if (!header) {
		throw new Error("cannot materialize session file: no session header");
	}
	mkdirSync(dirname(sessionFile), { recursive: true });
	writeFileSync(
		sessionFile,
		[header, ...ctx.sessionManager.getEntries()]
			.map((entry) => JSON.stringify(entry))
			.join("\n") + "\n",
		{ flag: "wx" },
	);
}

/**
 * Carry a direnv allow over from the origin workspace to the new one.
 * direnv allows are keyed by absolute .envrc path, so the sibling workspace's
 * .envrc (checked out from the same parent, hence the same content) is a
 * different, unallowed file. Only propagate when the origin's .envrc is
 * already allowed: `direnv exec <originRoot> true` exits 0 exactly when
 * direnv loads it. A missing direnv, a blocked/unloadable origin .envrc, or
 * no .envrc in the destination all leave the destination untouched, and a
 * failed `allow` only warns - the workspace move itself still succeeds.
 */
async function allowDirenvInWorkspace(
	pi: ExtensionAPI,
	ctx: ExtensionContext,
	originRoot: string,
	destination: string,
): Promise<void> {
	const destinationEnvrc = join(destination, ".envrc");
	if (!existsSync(destinationEnvrc)) return;
	try {
		const probe = await pi.exec("direnv", ["exec", originRoot, "true"], {
			cwd: originRoot,
			timeout: 30_000,
		});
		if (probe.code !== 0) return;
		const allowed = await pi.exec("direnv", ["allow", destinationEnvrc], {
			cwd: destination,
			timeout: 30_000,
		});
		if (allowed.code !== 0) {
			const detail = (allowed.stderr || allowed.stdout || "").trim();
			ctx.ui.notify(
				`jj-workspace: direnv allow for ${destination} failed${detail ? `: ${detail}` : ""} - run \`direnv allow\` there manually`,
				"warning",
			);
		}
	} catch {
		// direnv missing or unusable: leave the workspace for a manual `direnv allow`.
		return;
	}
}

/** The agent directory pi uses: $PI_CODING_AGENT_DIR (--agent-dir) or ~/.pi/agent. */
function resolveAgentDir(): string {
	const envDir = process.env.PI_CODING_AGENT_DIR;
	if (envDir) {
		return envDir.startsWith("~/") ? join(homedir(), envDir.slice(2)) : resolve(envDir);
	}
	return join(homedir(), ".pi", "agent");
}

/**
 * Carry a saved project trust over from the origin root to the new workspace.
 * trust.json is a flat `{ path: true | false | null }` map resolved by
 * nearest-ancestor lookup, so a decision recorded for an ancestor of the
 * origin root already covers the sibling workspace - only a `true` recorded
 * for the origin root itself needs copying. A `false`/missing decision is
 * left alone (the child will prompt as usual), and any failure only warns:
 * the workspace move itself still succeeds.
 */
function carryProjectTrust(ctx: ExtensionContext, originRoot: string, destination: string): void {
	const trustFile = join(resolveAgentDir(), "trust.json");
	if (!existsSync(trustFile)) return;
	try {
		const parsed: unknown = JSON.parse(readFileSync(trustFile, "utf-8"));
		if (!isRecord(parsed)) {
			throw new Error("expected a JSON object");
		}
		const data: Record<string, unknown> = { ...parsed };
		for (const value of Object.values(data)) {
			if (value !== true && value !== false && value !== null) {
				throw new Error("values must be true, false, or null");
			}
		}
		const originKey = Object.keys(data).find((key) => samePath(key, originRoot));
		if (originKey === undefined || data[originKey] !== true) return;
		if (Object.keys(data).some((key) => samePath(key, destination) && data[key] === true)) return;
		for (const key of Object.keys(data)) {
			if (samePath(key, destination)) delete data[key];
		}
		data[existsSync(destination) ? realpathSync(destination) : resolve(destination)] = true;
		const sorted: Record<string, unknown> = {};
		for (const key of Object.keys(data).sort()) sorted[key] = data[key];
		// Write atomically so a concurrent pi process never reads a torn file.
		const tmpFile = `${trustFile}.${process.pid}.tmp`;
		writeFileSync(tmpFile, `${JSON.stringify(sorted, null, 2)}\n`, "utf-8");
		renameSync(tmpFile, trustFile);
	} catch (error) {
		const message = error instanceof Error ? error.message : String(error);
		ctx.ui.notify(`jj-workspace: could not carry project trust to ${destination} (${message})`, "warning");
	}
}

function notifyError(ctx: ExtensionContext, error: unknown): void {
	const message = error instanceof Error ? error.message : String(error);
	ctx.ui.notify(`jj-workspace: ${message}`, "error");
}

function resolvePiBinary(): string {
	const managed = join(homedir(), ".pi", "agent", "bin", "pi");
	return existsSync(managed) ? managed : "pi";
}

export default function jjWorkspaceExtension(pi: ExtensionAPI) {
	let applyRegistered = false;

	pi.on("session_start", async (_event, ctx) => {
		const record = findSpawnRecord(ctx);
		if (!record) {
			ctx.ui.setStatus(STATUS_KEY, undefined);
			return;
		}
		ctx.ui.setStatus(STATUS_KEY, `jj: ${record.workspaceName} -> ${basename(record.originRoot)}`);
		// Register lazily so /apply only exists in /workspace-spawned workspaces.
		// The handler re-validates, so a stale registration after /tree cannot
		// apply from a branch that lost the marker.
		if (!applyRegistered) {
			applyRegistered = true;
			pi.registerCommand("apply", {
				description:
					"Duplicate this workspace's @ onto the original workspace's @ (only in /workspace workspaces)",
				handler: applyHandler,
			});
		}
	});

	pi.on("session_shutdown", async (_event, ctx) => {
		ctx.ui.setStatus(STATUS_KEY, undefined);
	});

	pi.registerCommand("workspace", {
		description: "Create a sibling jj workspace and move this session into it: /workspace [name]",
		handler: workspaceHandler,
	});

	async function workspaceHandler(args: string, ctx: ExtensionCommandContext): Promise<void> {
		try {
			if (ctx.mode !== "tui") {
				ctx.ui.notify("jj-workspace: /workspace requires interactive (TUI) mode", "error");
				return;
			}
			await ctx.waitForIdle();

			if (findSpawnRecord(ctx)) {
				ctx.ui.notify(
					"jj-workspace: already in a /workspace-spawned workspace; use /apply to bring changes back",
					"error",
				);
				return;
			}

			const sessionFile = ctx.sessionManager.getSessionFile();
			// A persisted session's path is known from the start, but its file
			// may not exist yet (pi writes it only after the first message);
			// materializeSessionFile() below writes it before forking.
			if (!sessionFile) {
				ctx.ui.notify(
					"jj-workspace: /workspace needs a persisted session to fork (not --no-session)",
					"error",
				);
				return;
			}

			const tokens = args.trim().split(/\s+/).filter(Boolean);
			if (tokens.length > 1) {
				ctx.ui.notify("Usage: /workspace [name]", "error");
				return;
			}
			const name =
				tokens[0] ??
				`pi-${ctx.sessionManager.getSessionId()?.slice(0, 8) || Date.now().toString(36)}`;
			if (!NAME_PATTERN.test(name)) {
				ctx.ui.notify(
					`jj-workspace: invalid workspace name "${name}" (letters, digits, '-' or '_', starting with a letter or digit)`,
					"error",
				);
				return;
			}

			const originRoot = await runJj(pi, ["root"], ctx.cwd);
			const originChangeId = await runJj(pi, ["log", "--no-graph", "-r", "@", "-T", "change_id"], ctx.cwd);
			const destination = join(dirname(originRoot), `${basename(originRoot)}-${name}`);
			if (existsSync(destination)) {
				ctx.ui.notify(`jj-workspace: destination already exists: ${destination}`, "error");
				return;
			}

			// Parent = current @'s parent (the `jj workspace add` default), so the
			// new workspace shares it with the original working-copy commit.
			await runJj(pi, ["workspace", "add", destination, "--name", name, "-r", "@-"], ctx.cwd);

			// Append before spawning so `pi --fork` copies the marker into the new
			// session file (pi.appendEntry writes synchronously).
			pi.appendEntry(SPAWN_CUSTOM_TYPE, {
				version: 1,
				originRoot,
				originChangeId,
				workspaceName: name,
				workspaceRoot: destination,
				createdAt: new Date().toISOString(),
			} satisfies SpawnRecord);

			// pi has not written the file yet if this session is still empty;
			// --fork reads the file, so materialize it (marker included) first.
			materializeSessionFile(ctx, sessionFile);

			await allowDirenvInWorkspace(pi, ctx, originRoot, destination);

			carryProjectTrust(ctx, originRoot, destination);

			// --approve carries session-only/CLI trust into the child; a saved
			// trust carried above covers future sessions in this workspace.
			// Hand off through a launcher instead of spawning pi directly:
			// the launcher waits until this process exits (the shutdown below
			// restores the terminal, which must finish before the child
			// initializes its own TUI on the same TTY), then steals the
			// foreground process group and runs pi in the new workspace.
			// The 10s bound only fires if shutdown somehow never completes,
			// so the child still starts.
			const launcherScript = `
# tcsetpgrp from a background group generates SIGTTOU to the caller, so
# block SIGTTOU/SIGTTIN around it or the helper stops instead of stealing.
set_fg_self() {
	python3 -c 'import os, signal; signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTTOU, signal.SIGTTIN]); os.tcsetpgrp(0, os.getpgrp()); signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTTOU, signal.SIGTTIN])' 2>/dev/null && return 0
	perl -e 'local $SIG{TTOU} = "IGNORE"; local $SIG{TTIN} = "IGNORE"; ioctl(STDIN, 0x540E, pack("i", getpgrp()))' 2>/dev/null && return 0
	return 1
}
set_fg() {
	python3 -c 'import os, signal, sys; signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTTOU, signal.SIGTTIN]); os.tcsetpgrp(0, int(sys.argv[1])); signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGTTOU, signal.SIGTTIN])' "$1" 2>/dev/null && return 0
	perl -e 'local $SIG{TTOU} = "IGNORE"; local $SIG{TTIN} = "IGNORE"; ioctl(STDIN, 0x540E, pack("i", $ARGV[0]))' "$1" 2>/dev/null && return 0
	return 1
}
get_fg() {
	python3 -c 'import os; print(os.tcgetpgrp(0))' 2>/dev/null && return 0
	perl -e 'my $b = pack("i", 0); ioctl(STDIN, 0x540F, $b) and print unpack("i", $b)' 2>/dev/null
}
parent=$PPID
i=0; while kill -0 "$parent" 2>/dev/null && [ "$i" -lt 200 ]; do sleep 0.05; i=$((i + 1)); done
cd "$3" || exit 1
# The parent has exited, so the shell owns the foreground again. Stop it
# (SIGSTOP cannot be ignored or fought over) and take the foreground:
# left running, the shell re-steals it on the next read, and tty reads
# from a background group fail, so the child pi would never see input.
fg_pgrp=$(get_fg)
kill -STOP "-$fg_pgrp" 2>/dev/null || true
set_fg_self
if [ "$4" = "1" ]; then
	"$1" --fork "$2" --approve
else
	"$1" --fork "$2"
fi
status=$?
if [ -n "$fg_pgrp" ]; then
	set_fg "$fg_pgrp"
	kill -CONT "-$fg_pgrp" 2>/dev/null || true
fi
exit $status
`;
			const launcher = spawn(
				"sh",
				[
					"-c",
					launcherScript,
					"sh",
					resolvePiBinary(),
					sessionFile,
					destination,
					ctx.isProjectTrusted() ? "1" : "0",
				],
				{
					// Not detached: the launcher must stay in this process's
					// session so it can take over the TTY's foreground group.
					detached: false,
					stdio: "inherit",
					env: process.env,
				},
			);
			launcher.on("error", () => {});
			launcher.unref();

			ctx.ui.notify(`jj-workspace: moving session to ${destination}`, "info");
			ctx.shutdown();
		} catch (error) {
			notifyError(ctx, error);
		}
	}

	async function applyHandler(_args: string, ctx: ExtensionCommandContext): Promise<void> {
		try {
			const record = findSpawnRecord(ctx);
			if (!record) {
				ctx.ui.notify(
					"jj-workspace: /apply is only available in a workspace spawned by /workspace",
					"error",
				);
				return;
			}
			await ctx.waitForIdle();

			const [commitId, empty] = await Promise.all([
				runJj(pi, ["log", "--no-graph", "-r", "@", "-T", "commit_id"], ctx.cwd),
				runJj(pi, ["log", "--no-graph", "-r", "@", "-T", "if(empty, \"true\", \"false\")"], ctx.cwd),
			]);
			if (empty === "true") {
				ctx.ui.notify("jj-workspace: nothing to apply - the current @ is empty", "info");
				return;
			}
			const lastApply = findLastApply(ctx, record.workspaceRoot);
			if (lastApply?.sourceCommitId === commitId) {
				ctx.ui.notify("jj-workspace: this @ was already applied", "info");
				return;
			}

			if (ctx.hasUI) {
				const ok = await ctx.ui.confirm(
					"Apply to original workspace?",
					`Duplicate @ (${commitId.slice(0, 12)}) onto the original workspace's @ (${record.originChangeId.slice(0, 12)})?`,
				);
				if (!ok) {
					ctx.ui.notify("jj-workspace: apply cancelled", "info");
					return;
				}
			}

			const output = await runJj(pi, ["duplicate", "@", "--onto", record.originChangeId], ctx.cwd);
			const duplicatedChangeId = output.match(/Duplicated\s+\S+\s+as\s+(\S+)/)?.[1];

			pi.appendEntry(APPLY_CUSTOM_TYPE, {
				version: 1,
				workspaceRoot: record.workspaceRoot,
				workspaceName: record.workspaceName,
				originChangeId: record.originChangeId,
				sourceCommitId: commitId,
				...(duplicatedChangeId ? { duplicatedChangeId } : {}),
				at: new Date().toISOString(),
			} satisfies ApplyRecord);

			// Fresh empty @ so re-running /apply does not duplicate the same changes.
			let freshNote = "";
			try {
				await runJj(pi, ["new"], ctx.cwd);
				freshNote = " Started a fresh empty @ here.";
			} catch (error) {
				const message = error instanceof Error ? error.message : String(error);
				freshNote = ` Applied, but starting a fresh @ failed: ${message}`;
			}

			ctx.ui.notify(
				`jj-workspace: applied ${commitId.slice(0, 12)} to ${basename(record.originRoot)}` +
					(duplicatedChangeId ? ` as ${duplicatedChangeId.slice(0, 12)}` : "") +
					freshNote,
				"info",
			);
		} catch (error) {
			notifyError(ctx, error);
		}
	}
}
