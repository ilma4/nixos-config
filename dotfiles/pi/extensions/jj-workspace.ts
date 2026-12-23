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
 * The "spawned by /workspace" state is a `jj-workspace` custom session entry
 * appended before the fork, so it survives in the forked session and is found
 * again on session_start by scanning the active branch. It is only honoured
 * when the entry's workspaceRoot is the current cwd, so resuming the original
 * session does not expose /apply.
 */

import { spawn } from "node:child_process";
import { existsSync, realpathSync } from "node:fs";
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
			// A persisted session's file may not exist yet (it is written on the
			// first appendEntry); the marker append below creates it before forking.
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

			const child = spawn(resolvePiBinary(), ["--fork", sessionFile], {
				cwd: destination,
				detached: true,
				stdio: "inherit",
				env: process.env,
			});
			child.on("error", () => {});
			child.unref();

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
