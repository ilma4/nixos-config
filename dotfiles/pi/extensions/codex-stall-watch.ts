import { getAgentDir, VERSION, type ExtensionAPI, type ExtensionContext } from "@earendil-works/pi-coding-agent";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { mkdir, open, readdir, readFile, rename, rm, stat, writeFile } from "node:fs/promises";
import { arch, platform, release } from "node:os";
import { basename, join } from "node:path";

const STALL_MS = 30_000;
const EARLY_ABORT_MS = 5_000;
const TRACE_BYTES = 128 * 1024;
const TRACE_FIELDS = new Set([
	"event", "phase", "initiator", "cause", "close_code", "lane", "transport", "attempt",
	"socket", "socket_id", "socket_age_ms", "socket_request_ordinal", "session_request_ordinal",
	"continuation", "prewarm_kind", "keepalive_strategy", "outcome", "failure", "from", "to", "status",
	"delay_ms", "request_elapsed_ms", "attempt_elapsed_ms", "send_ms", "first_event_ms",
	"first_visible_text_ms", "completion_ms",
]);

function clock() {
	const wall = Date.now();
	const mono = performance.now();
	let boot: number | undefined;
	if (process.platform === "linux") {
		try {
			// Includes time suspended, unlike Linux CLOCK_MONOTONIC backing performance.now().
			const seconds = Number.parseFloat(readFileSync("/proc/uptime", "utf8"));
			if (Number.isFinite(seconds)) boot = seconds * 1000;
		} catch { /* /proc may not be available */ }
	}
	return { wall, mono, boot };
}

function idleSince(previous: ReturnType<typeof clock>, now: ReturnType<typeof clock>) {
	const activeMs = Math.round(now.mono - previous.mono);
	return {
		wallMs: now.wall - previous.wall,
		activeMs,
		// Subsecond differences can be clock resolution or sampling jitter.
		linuxSuspendEstimateMs: previous.boot === undefined || now.boot === undefined
			? undefined : Math.max(0, Math.round(now.boot - previous.boot - activeMs)),
	};
}

function codex(ctx: ExtensionContext) {
	return ctx.model?.api === "openai-codex-responses" || ctx.model?.provider === "openai-codex";
}

function traceRow(line: string) {
	const time = line.match(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z /)?.[0];
	if (!time) return;
	const row: Record<string, string> = { utc: time.trimEnd() };
	// Consume entire quoted values, including fields we omit. Never copy a raw line.
	for (const match of line.slice(time.length).matchAll(/(?:^| )(\w+)=("(?:[^"\\]|\\.)*"|[^ ]+)/g)) {
		const [, key, encoded] = match;
		if (!TRACE_FIELDS.has(key)) continue;
		const value = encoded.replace(/^"|"$/g, "");
		if (/^[\w.:-]{1,80}$/.test(value)) row[key] = value;
	}
	if (row.event) return row;
}

async function traceTail(agentDir: string, sessionId: string, sessionFile?: string) {
	try {
		const dir = join(agentDir, "pi-codex-logs");
		const candidates = [sessionFile && basename(sessionFile, ".jsonl"), sessionId]
			.filter((stem): stem is string => !!stem && /^[\w.-]+$/.test(stem));
		const files = (await readdir(dir, { withFileTypes: true }))
			.filter((f) => f.isFile() && candidates.some((stem) => f.name === stem + ".log" ||
				f.name.endsWith("--" + stem + ".log")));
		const paths = await Promise.all(files.map(async (f) => {
			const path = join(dir, f.name);
			return { path, mtime: (await stat(path)).mtimeMs };
		}));
		const latest = paths.sort((a, b) => b.mtime - a.mtime)[0];
		if (latest) {
			const handle = await open(latest.path, "r");
			try {
				const { size } = await handle.stat();
				const offset = Math.max(0, size - TRACE_BYTES);
				const buffer = Buffer.alloc(size - offset);
				const { bytesRead } = await handle.read(buffer, 0, buffer.length, offset);
				const lines = buffer.subarray(0, bytesRead).toString("utf8").split("\n");
				lines.pop(); // Don't consume a possibly incomplete final write.
				if (offset > 0) lines.shift();
				return { status: "found", rows: lines.map(traceRow).filter(Boolean).slice(-60) };
			} finally {
				await handle.close();
			}
		}
	} catch (error) {
		if ((error as NodeJS.ErrnoException).code !== "ENOENT") return { status: "read-failed" };
	}
	return { status: "missing", hint: "Enable Codex diagnostics → Status + log in /openai-codex openai." };
}

async function readJson(path: string) {
	try { return JSON.parse(await readFile(path, "utf8")); } catch { return undefined; }
}

function model(ctx: ExtensionContext) {
	return { provider: ctx.model?.provider, model: ctx.model?.id, api: ctx.model?.api, thinkingLevel: ctx.thinkingLevel };
}

type Run = {
	start: ReturnType<typeof clock>;
	metadata: ReturnType<typeof model>;
	idle: ReturnType<typeof idleSince>;
	source: string;
	firstMs: Record<string, number>;
	queued: number;
	uiWaiting: boolean;
	assistantStopReason?: string;
	execActive?: boolean;
};

type Incident = {
	path: string;
	trigger: string;
	capturedAfterMs: number;
	run: Run;
	recovery?: Run;
	treeChangedUtc?: string;
	traceAtCapture?: Awaited<ReturnType<typeof traceTail>>;
};

function elapsed(run: Run) {
	return Math.round(performance.now() - run.start.mono);
}

function summary(run: Run) {
	return {
		promptUtc: new Date(run.start.wall).toISOString(),
		idleBeforePrompt: run.idle,
		source: run.source,
		...run.metadata,
		firstMs: run.firstMs,
		queuedInputs: run.queued,
		uiWaiting: run.uiWaiting,
		assistantStopReason: run.assistantStopReason,
		execActive: run.execActive,
	};
}

export default function codexStallWatch(pi: ExtensionAPI) {
	const agentDir = getAgentDir();
	const reportsDir = join(agentDir, "codex-stall-reports");
	let idleFrom = clock();
	let run: Run | undefined;
	let lastRun: Run | undefined;
	let incident: Incident | undefined;
	let timer: ReturnType<typeof setTimeout> | undefined;
	let writes = Promise.resolve();

	function disarm() {
		clearTimeout(timer);
		timer = undefined;
	}

	function mark(phase: string, isProgress = false) {
		if (!run) return;
		run.firstMs[phase] ??= elapsed(run);
		if (isProgress) {
			run.firstMs.assistantProgress ??= elapsed(run);
			disarm();
		}
	}

	function save(current: Incident, ctx: ExtensionContext, announce = false) {
		const { path, trigger, capturedAfterMs, treeChangedUtc } = current;
		const sessionId = ctx.sessionManager.getSessionId();
		const sessionFile = ctx.sessionManager.getSessionFile();
		const snapshot = structuredClone({
			schemaVersion: 1, savedUtc: new Date().toISOString(), trigger, stallThresholdMs: STALL_MS,
			capturedAfterMs, prompt: summary(current.run), treeChangedUtc,
			nextPrompt: current.recovery && summary(current.recovery),
		});
		writes = writes.then(async () => {
			const [transportTrace, conversion, provider, settings] = await Promise.all([
				traceTail(agentDir, sessionId, sessionFile),
				readJson(join(agentDir, "npm/node_modules/@howaboua/pi-codex-conversion/package.json")),
				readJson(join(agentDir, "npm/node_modules/@howaboua/pi-codex-provider/package.json")),
				readJson(join(agentDir, "pi-codex-conversion.json")),
			]);
			const version = (pkg: { version?: unknown } | undefined) =>
				typeof pkg?.version === "string" && /^[\w.+-]{1,64}$/.test(pkg.version) ? pkg.version : undefined;
			const traceAtCapture = current.traceAtCapture ??= transportTrace;
			const data = {
				...snapshot,
				runtime: { pi: VERSION, node: process.version, os: platform(), kernel: release(), arch: arch(),
					npmConversion: version(conversion), npmProvider: version(provider) },
				globalConversionExecutionMode: ["vm", "js", "ts", "code", "notebook", "classic"].includes(settings?.executionMode)
					? settings.executionMode : undefined,
				transportTrace,
				transportTraceAtCapture: traceAtCapture === transportTrace ? undefined : traceAtCapture,
			};
			await mkdir(reportsDir, { recursive: true, mode: 0o700 });
			const temporary = path + ".tmp";
			try {
				await writeFile(temporary, JSON.stringify(data, null, 2) + "\n", { flag: "wx", mode: 0o600 });
				await rename(temporary, path);
			} finally {
				await rm(temporary, { force: true });
			}
			if (announce && ctx.hasUI) ctx.ui.notify(`Codex stall report: ${path}`, "info");
		}).catch(() => {
			if (ctx.hasUI) ctx.ui.notify("Could not save Codex stall report.", "warning");
		});
		return writes;
	}

	function capture(target: Run, trigger: string, ctx: ExtensionContext) {
		if (incident?.run !== target) {
			incident = { path: join(reportsDir, new Date().toISOString().replaceAll(":", "-") + "-" +
				randomUUID().slice(0, 8) + ".json"), run: target, trigger, capturedAfterMs: elapsed(target) };
		}
		return save(incident, ctx, true);
	}

	function arm(target: Run, ctx: ExtensionContext) {
		disarm();
		timer = setTimeout(() => {
			if (run !== target || target.uiWaiting || ctx.isIdle()) return;
			mark("watchdog");
			void capture(target, "no-assistant-progress", ctx);
		}, STALL_MS);
		timer.unref();
	}

	function begin(source: string, ctx: ExtensionContext) {
		const start = clock();
		run = { start, source, idle: idleSince(idleFrom, start), metadata: model(ctx),
			firstMs: {}, queued: 0, uiWaiting: false };
		arm(run, ctx);
	}

	pi.on("session_start", () => { idleFrom = clock(); });
	pi.on("input", (event, ctx) => {
		if (ctx.isIdle() && codex(ctx)) begin(event.source, ctx);
		else if (run && !ctx.isIdle()) run.queued++;
	});
	pi.on("before_agent_start", (event, ctx) => {
		if (event.messageType !== "user" || !codex(ctx)) {
			disarm();
			run = undefined;
			return;
		}
		if (!run) begin("before-agent-start", ctx);
		mark("beforeAgentStart");
	});
	pi.on("agent_start", () => {
		mark("agentStart");
		if (run) run.execActive = pi.getActiveTools().includes("exec");
	});
	pi.on("turn_start", () => mark("turnStart"));
	pi.on("before_provider_headers", () => { mark("providerHeaders"); });
	pi.on("before_provider_request", () => { mark("providerPayload"); });
	pi.on("after_provider_response", () => { mark("httpResponse"); });
	pi.on("provider_stream_event", () => { mark("providerEvent"); });
	pi.on("message_update", ({ assistantMessageEvent: event }) => {
		switch (event.type) {
			case "thinking_delta": mark("thinking"); break;
			case "text_delta": if (event.delta) mark("text", true); break;
			case "toolcall_start": mark("toolCall", true); break;
		}
	});
	pi.on("tool_execution_start", ({ toolName }) => {
		mark("toolExecution", true);
		if (toolName === "exec") mark("exec");
	});
	pi.on("message_end", ({ message }) => {
		if (!run || message.role !== "assistant") return;
		run.assistantStopReason = message.stopReason;
		mark("assistantEnd");
		if (message.stopReason === "stop" || message.stopReason === "length") disarm();
	});
	pi.on("ui_prompt_start", () => {
		if (run) run.uiWaiting = true;
		mark("uiPrompt");
		disarm();
	});
	pi.on("ui_prompt_end", (_event, ctx) => {
		if (!run) return;
		run.uiWaiting = false;
		if (run.firstMs.assistantProgress === undefined && run.firstMs.watchdog === undefined) arm(run, ctx);
	});
	pi.on("agent_settled", ({ aborted }, ctx) => {
		disarm();
		idleFrom = clock();
		if (!run) return;
		mark("settled");
		if (aborted) mark("aborted");
		const finished = run;
		lastRun = run;
		run = undefined;
		if (incident?.run === finished) void save(incident, ctx);
		else if (finished.firstMs.assistantProgress === undefined && elapsed(finished) >= EARLY_ABORT_MS &&
			(aborted || finished.assistantStopReason === "error")) {
			void capture(finished, aborted ? "aborted-before-progress" : "error-before-progress", ctx);
		} else if (incident && !incident.recovery) {
			incident.recovery = finished;
			void save(incident, ctx);
		}
	});
	pi.on("session_tree", (_event, ctx) => {
		if (!incident || incident.recovery) return;
		incident.treeChangedUtc = new Date().toISOString();
		void save(incident, ctx);
	});
	pi.on("session_shutdown", async (_event, ctx) => {
		disarm();
		if (run && incident?.run === run) {
			mark("shutdown");
			void save(incident, ctx);
		}
		await writes;
	});

	pi.registerCommand("codex-stall-watch", {
		description: "Show Codex stall report status, or save the active/last prompt with /codex-stall-watch save",
		handler: async (args, ctx) => {
			if (args.trim() === "save") {
				const target = run ?? lastRun;
				if (target) await capture(target, "manual", ctx);
				else ctx.ui.notify("No Codex prompt observed yet.", "info");
			} else {
				ctx.ui.notify(incident ? `Codex stall report: ${incident.path}` :
					`Codex stall watch enabled (${STALL_MS / 1000}s). Reports: ${reportsDir}`, "info");
			}
		},
	});
}
