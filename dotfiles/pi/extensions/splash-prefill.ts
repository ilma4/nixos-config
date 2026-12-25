/**
 * Splash prefill progress above the editor.
 *
 * When the active model is served by Splash (e.g. the `quicksilver-splash`
 * provider in hosts/quicksilver/splash.nix), Pi gets no progress information
 * from the streaming response, so a long prefill looks like a hang. This
 * extension polls the server's passive `GET {origin}/status` endpoint while a
 * provider request is in flight and shows, above the prompt:
 *
 *   - "waking" while the idle proxy has Splash stopped (HTTP 503 from /status)
 *   - queue position while our request waits behind earlier requests
 *   - a prefill progress bar (`prompt_processed / prompt_tokens`)
 *
 * The widget is cleared as soon as the first token arrives.
 *
 * Compaction is handled the same way, with one difference: compaction
 * summary requests go through `agent.streamFunction` directly and bypass
 * `before_provider_request` (no `onPayload`), so polling is armed from
 * `session_before_compact` and cleared on `session_compact` /
 * `session_compact_failed` instead. During compaction the widget also
 * stays up while the summary generates, showing a decode progress bar
 * (`generated_tokens / max_new_tokens`), since the first token is not
 * the end of the work there — and a split turn makes two summary
 * requests in sequence, so a finished request is re-picked from the
 * baseline snapshot rather than treated as done.
 *
 * Correlation: Splash's `active_requests` has no session id, so on
 * `before_provider_request` we snapshot the ids already on the server; the
 * new id that appears afterwards is our request (ids increase with arrival).
 * If the snapshot fails, we fall back to the youngest active request, preferring
 * one whose `max_new_tokens` matches the outgoing payload.
 *
 * Polling `/status` is passive through the idle proxy (it does not wake
 * Splash or reset its idle timer). Override the origin with
 * `PI_SPLASH_BASE_URL` if the model's baseUrl should not be used.
 *
 * Splash detection is lazy, not one-shot: a 200 with `active_requests` or a
 * 503 (the idle proxy's signature while Splash is stopped) means Splash;
 * other statuses (e.g. 404 from another OpenAI-compatible server) mean not
 * Splash. While the state is still unknown — notably when Splash is cold at
 * `session_start`/`model_select` — polling starts anyway and the first
 * definitive `/status` response resolves it, so the first request after an
 * idle period shows "waking" instead of disabling the extension.
 */

import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const WIDGET_KEY = "splash-prefill";
const POLL_INTERVAL_MS = 400;
const STATUS_TIMEOUT_MS = 2000;
const BASELINE_TIMEOUT_MS = 800;
const STALL_AFTER_MS = 8000;

type SplashPhase =
	| "queued"
	| "waiting_resources"
	| "waiting_prefix"
	| "prefill"
	| "decode"
	| "waiting_mask"
	| (string & {});

interface SplashActiveRequest {
	id: number;
	phase: SplashPhase;
	prompt_tokens: number;
	prompt_processed: number;
	generated_tokens: number;
	max_new_tokens: number;
	age_ms: number;
}

interface SplashStatus {
	active_requests?: SplashActiveRequest[];
	admission?: { waiting?: number };
	ready?: boolean;
}

interface RequestExpectation {
	maxTokens: number | undefined;
	startedAt: number;
}

type SplashState = "unknown" | "splash" | "not-splash";

const originOf = (baseUrl: string): string | undefined => {
	try {
		return new URL(baseUrl).origin;
	} catch {
		return undefined;
	}
};

const fetchJson = async <T,>(url: string, timeoutMs: number, externalSignal?: AbortSignal): Promise<{ status: number; body?: T }> => {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeoutMs);
	const onExternalAbort = () => controller.abort();
	if (externalSignal) {
		if (externalSignal.aborted) controller.abort();
		else externalSignal.addEventListener("abort", onExternalAbort, { once: true });
	}
	try {
		const response = await fetch(url, { signal: controller.signal, cache: "no-store" });
		if (!response.ok) return { status: response.status };
		return { status: response.status, body: (await response.json()) as T };
	} finally {
		clearTimeout(timer);
		externalSignal?.removeEventListener("abort", onExternalAbort);
	}
};

const describeExpectation = (payload: unknown): RequestExpectation => {
	const record = (payload ?? {}) as Record<string, unknown>;
	return {
		maxTokens:
			typeof record.max_tokens === "number"
				? record.max_tokens
				: typeof record.max_completion_tokens === "number"
					? record.max_completion_tokens
					: undefined,
		startedAt: Date.now(),
	};
};

const formatElapsed = (startedAt: number): string => {
	const seconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
	if (seconds < 60) return `${seconds}s`;
	return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
};

const formatCount = (value: number): string => value.toLocaleString("en-US");

const progressBar = (processed: number, total: number, width = 20): string => {
	const ratio = total > 0 ? Math.min(1, Math.max(0, processed / total)) : 0;
	const filled = Math.round(ratio * width);
	return "█".repeat(filled) + "░".repeat(width - filled);
};

export default function (pi: ExtensionAPI) {
	let origin: string | undefined;
	let splashState: SplashState = "unknown";
	let probing: { target: string; promise: Promise<void> } | undefined;
	let timer: ReturnType<typeof setInterval> | undefined;
	let pollInFlight = false;
	let pollController: AbortController | undefined;
	let expectation: RequestExpectation | undefined;
	let baselineIds: ReadonlySet<number> | undefined;
	let trackedId: number | undefined;
	let lastRendered: string | undefined;
	let consecutiveFailures = 0;
	let lastProgressAt = 0;
	let lastProgressValue = -1;
	let compacting = false;
	let lastGeneratedAt = 0;
	let lastGeneratedValue = -1;

	const clearWidget = (ui: ExtensionContext["ui"]) => {
		if (lastRendered !== undefined) {
			ui.setWidget(WIDGET_KEY, undefined);
			lastRendered = undefined;
		}
	};

	const render = (ui: ExtensionContext["ui"], lines: string[] | undefined) => {
		const next = lines?.join("\n");
		if (next === lastRendered) return;
		lastRendered = next;
		ui.setWidget(WIDGET_KEY, lines, { placement: "aboveEditor" });
	};

	const stopPolling = () => {
		if (timer !== undefined) {
			clearInterval(timer);
			timer = undefined;
		}
		// Cancel a poll fetch still in flight so it cannot render (or
		// count a failure) for a request that has already settled. The
		// poll's own `finally` clears `pollController` once it resumes.
		pollController?.abort();
	};

	const currentOrigin = (ctx: { model?: { baseUrl?: string } }): string | undefined => {
		return process.env.PI_SPLASH_BASE_URL ? originOf(process.env.PI_SPLASH_BASE_URL) : originOf(ctx.model?.baseUrl ?? "");
	};

	// Best-effort identification of the origin. Fire-and-forget: a cold Splash
	// (503) or a slow network must not block startup or model selection, and
	// `before_provider_request` polls regardless while the state is unknown.
	const probe = (target: string): Promise<void> => {
		if (probing?.target === target) return probing.promise;
		const promise = (async () => {
			try {
				const result = await fetchJson<SplashStatus>(`${target}/status`, STATUS_TIMEOUT_MS);
				if (origin !== target) return; // Origin moved on while probing.
				if (result.status === 200 && Array.isArray(result.body?.active_requests)) {
					splashState = "splash";
				} else if (result.status === 503) {
					// The idle proxy answers 503 for passive endpoints while Splash is stopped.
					splashState = "splash";
				} else if (result.status !== 200) {
					splashState = "not-splash";
				}
				// A 200 without active_requests is ambiguous; leave the state unknown.
			} catch {
				// Network error or timeout: leave the state unknown; polling retries.
			}
		})();
		probing = { target, promise };
		void promise.finally(() => {
			if (probing?.promise === promise) probing = undefined;
		});
		return promise;
	};

	// Snapshot the requests already on the server *before* the next provider
	// request is sent, so the new id that appears is identifiable as ours.
	// Bounded by BASELINE_TIMEOUT_MS: if the snapshot is slow or Splash is
	// still waking (503), proceed without one and fall back to
	// prompt-size/max-tokens matching in pickRequest.
	const snapshotBaseline = async (): Promise<void> => {
		baselineIds = undefined;
		try {
			const result = await fetchJson<SplashStatus>(`${origin}/status`, BASELINE_TIMEOUT_MS);
			if (result.status === 200 && result.body && Array.isArray(result.body.active_requests)) {
				splashState = "splash";
				baselineIds = new Set(result.body.active_requests.map((request) => request.id));
			} else if (result.status === 503) {
				splashState = "splash";
			}
		} catch {
			baselineIds = undefined;
		}
	};

	const pickRequest = (requests: SplashActiveRequest[], exp = expectation): { request: SplashActiveRequest; index: number } | undefined => {
		const all = requests.map((request, index) => ({ request, index }));
		if (all.length === 0) return undefined;
		const base = baselineIds;
		if (base) {
			// Snapshot was taken before our request was sent, so the new id
			// with the smallest id (ids increase with arrival) is ours; any
			// later new ids belong to other sessions.
			const fresh = all.filter(({ request }) => !base.has(request.id));
			return fresh.sort((a, b) => a.request.id - b.request.id)[0];
		}
		// No baseline (snapshot failed): our request is the youngest one.
		// Prefer candidates whose max_new_tokens match the payload's, since
		// Pi requests share a maxTokens; fall back to the youngest overall.
		const byAge = [...all].sort((a, b) => a.request.age_ms - b.request.age_ms);
		if (exp?.maxTokens !== undefined) {
			const matching = byAge.filter(({ request }) => request.max_new_tokens === exp.maxTokens);
			if (matching.length > 0) return matching[0];
		}
		return byAge[0];
	};

	const pollOnce = async (ui: ExtensionContext["ui"]) => {
		if (pollInFlight) return;
		pollInFlight = true;
		try {
			await poll(ui);
		} catch {
			// Polling is a best-effort progress display: never let a bad
			// `/status` response surface as an unhandled rejection that
			// kills pi.
		} finally {
			pollInFlight = false;
		}
	};

	const poll = async (ui: ExtensionContext["ui"]) => {
		// Snapshot the request this poll belongs to. `agent_settled`,
		// `model_select`, or `session_shutdown` can clear `expectation`
		// (or move `origin`) while the fetch below is in flight, so
		// re-reading the module-level variables after the `await` would
		// dereference `undefined`.
		const pollOrigin = origin;
		const current = expectation;
		if (!pollOrigin || !current || splashState === "not-splash") return;
		const controller = new AbortController();
		pollController = controller;
		let result: { status: number; body?: SplashStatus };
		try {
			result = await fetchJson<SplashStatus>(`${pollOrigin}/status`, STATUS_TIMEOUT_MS, controller.signal);
		} catch {
			// Stale poll: its request settled or the origin changed while
			// fetching. Do not count a failure or render for it.
			if (expectation !== current || origin !== pollOrigin) return;
			// Network error: keep the last render for one failed poll, then warn.
			// Only warn once we know this is Splash (or the user pointed us at it
			// explicitly), so other providers stay quiet.
			if (++consecutiveFailures >= 2 && (splashState === "splash" || process.env.PI_SPLASH_BASE_URL)) {
				render(ui, [`⚠ Splash unreachable at ${pollOrigin} · retrying…`, `${compacting ? "compacting" : "waiting"} ${formatElapsed(current.startedAt)}`]);
			}
			return;
		} finally {
			if (pollController === controller) pollController = undefined;
		}
		// Same staleness check on the success path: every render below
		// uses `current`, and a settled request's widget is already gone.
		if (expectation !== current || origin !== pollOrigin) return;
		consecutiveFailures = 0;

		if (result.status === 200 && Array.isArray(result.body?.active_requests)) {
			splashState = "splash";
		} else if (result.status === 503) {
			// Idle proxy with Splash stopped or still loading: the first request
			// after idle wakes it, which can take around 100 seconds.
			splashState = "splash";
			render(ui, [
				`⏳ Splash waking up — loading model…`,
				`backend not ready · ${compacting ? "compacting" : "waiting"} ${formatElapsed(current.startedAt)}`,
			]);
			return;
		} else if (splashState === "splash") {
			render(ui, [`⚠ Splash status unavailable (HTTP ${result.status}) · retrying…`]);
			return;
		} else {
			// Still unknown and not a Splash-shaped response (e.g. 404 from a
			// non-Splash server): stop watching this origin.
			splashState = "not-splash";
			stopPolling();
			clearWidget(ui);
			return;
		}

		const requests = result.body!.active_requests!;
		const wasTracked = trackedId !== undefined;
		let picked = trackedId !== undefined
			? requests.map((request, index) => ({ request, index })).find(({ request }) => request.id === trackedId)
			: pickRequest(requests, current);
		// During compaction a split turn makes two summary requests in
		// sequence: once the first finishes, re-pick from the baseline
		// snapshot so the second request is tracked instead of reporting
		// "waiting" until it happens to be the only fresh request.
		if (!picked && compacting && wasTracked) {
			trackedId = undefined;
			picked = pickRequest(requests, current);
		}
		if (!picked) {
			trackedId = undefined;
			const elapsed = `${compacting ? "compacting" : "waiting"} ${formatElapsed(current.startedAt)}`;
			if ((result.body!.admission?.waiting ?? 0) > 0) {
				render(ui, [`⏳ Splash${compacting ? ": compacting" : ""}: request admitted, waiting for capacity…`, elapsed]);
			} else {
				render(ui, [
					`⏳ Splash${compacting ? ": compacting" : ""}: waiting for the server to accept the request…`,
					elapsed,
				]);
			}
			return;
		}

		const { request, index } = picked;
		trackedId = request.id;

		// First token out: the built-in working indicator takes over. Stop
		// polling once the request was already tracked, so a first-poll decode
		// sighting (possibly a fallback pick) gets one more confirming poll.
		// During compaction there is no such handoff for the summary request,
		// so keep polling and show token generation instead.
		if (request.generated_tokens > 0 || request.phase === "decode") {
			if (!compacting) {
				if (wasTracked) stopPolling();
				render(ui, undefined);
				return;
			}
			if (request.generated_tokens !== lastGeneratedValue) {
				lastGeneratedValue = request.generated_tokens;
				lastGeneratedAt = Date.now();
			}
			const percent = request.max_new_tokens > 0 ? Math.floor((request.generated_tokens / request.max_new_tokens) * 100) : 0;
			const stalledFor = Date.now() - lastGeneratedAt;
			const detail = [
				request.max_new_tokens > 0
					? `${formatCount(request.generated_tokens)} / ${formatCount(request.max_new_tokens)} generated tok`
					: `${formatCount(request.generated_tokens)} generated tok`,
				`compacting ${formatElapsed(current.startedAt)}`,
			];
			if (stalledFor >= STALL_AFTER_MS) detail.push(`no progress for ${Math.floor(stalledFor / 1000)}s`);
			render(ui, [`⚙ Splash compacting — generating ${progressBar(request.generated_tokens, request.max_new_tokens)} ${percent}%`, detail.join(" · ")]);
			return;
		}

		const waitingPhase =
			request.phase === "queued" ||
			request.phase === "waiting_resources" ||
			request.phase === "waiting_prefix" ||
			request.phase === "waiting_mask";
		if (waitingPhase || (request.prompt_processed === 0 && index > 0)) {
			render(ui, [
				`⏳ Splash${compacting ? " compacting —" : ""} queue #${index + 1} of ${requests.length} — waiting behind ${index} request${index === 1 ? "" : "s"}`,
				`prompt ${formatCount(request.prompt_tokens)} tok · ${compacting ? "compacting" : "waiting"} ${formatElapsed(current.startedAt)}`,
			]);
			return;
		}

		if (request.prompt_processed !== lastProgressValue) {
			lastProgressValue = request.prompt_processed;
			lastProgressAt = Date.now();
		}
		const percent = request.prompt_tokens > 0 ? Math.floor((request.prompt_processed / request.prompt_tokens) * 100) : 0;
		const stalledFor = Date.now() - lastProgressAt;
		const detail = [
			`${formatCount(request.prompt_processed)} / ${formatCount(request.prompt_tokens)} tok`,
			`${compacting ? "compacting" : "waiting"} ${formatElapsed(current.startedAt)}`,
		];
		if (stalledFor >= STALL_AFTER_MS) detail.push(`no progress for ${Math.floor(stalledFor / 1000)}s`);
		render(ui, [`⚙ Splash${compacting ? " compacting — prefill" : " prefill"} ${progressBar(request.prompt_processed, request.prompt_tokens)} ${percent}%`, detail.join(" · ")]);
	};

	const startPolling = (ui: ExtensionContext["ui"]) => {
		if (timer !== undefined) return;
		timer = setInterval(() => void pollOnce(ui), POLL_INTERVAL_MS);
		void pollOnce(ui);
	};

	pi.on("session_start", (_event, ctx) => {
		if (!ctx.hasUI) return;
		origin = currentOrigin(ctx);
		splashState = "unknown";
		if (origin) void probe(origin);
	});

	pi.on("model_select", (_event, ctx) => {
		if (!ctx.hasUI) return;
		stopPolling();
		origin = currentOrigin(ctx);
		splashState = "unknown";
		expectation = undefined;
		trackedId = undefined;
		baselineIds = undefined;
		consecutiveFailures = 0;
		compacting = false;
		lastGeneratedValue = -1;
		lastRendered = undefined;
		ctx.ui.setWidget(WIDGET_KEY, undefined);
		if (origin) void probe(origin);
	});

	pi.on("before_provider_request", async (event, ctx) => {
		if (!ctx.hasUI) return;
		// Re-derive the origin from the current model instead of trusting the
		// one captured at session_start/model_select.
		const nextOrigin = currentOrigin(ctx);
		if (nextOrigin && nextOrigin !== origin) {
			origin = nextOrigin;
			splashState = "unknown";
		}
		if (!origin || splashState === "not-splash") return;
		compacting = false;
		expectation = describeExpectation(event.payload);
		trackedId = undefined;
		lastProgressValue = -1;
		lastProgressAt = Date.now();
		lastGeneratedValue = -1;
		lastGeneratedAt = Date.now();
		consecutiveFailures = 0;
		await snapshotBaseline();
		// Only announce once Splash is identified; while the state is unknown
		// the first poll resolves it and renders the proper state instead.
		if (splashState === "splash") render(ctx.ui, [`⏳ Splash: sending request…`]);
		startPolling(ctx.ui);
	});

	// Compaction summary requests bypass `before_provider_request` (they go
	// through `agent.streamFunction` directly, without `onPayload`), so arm
	// the same polling here. `event.preparation.tokensBefore` is an estimate,
	// not the serialized prompt size, so — like a request with no payload
	// maxTokens — only the baseline snapshot correlates our request.
	pi.on("session_before_compact", async (_event, ctx) => {
		if (!ctx.hasUI) return;
		const nextOrigin = currentOrigin(ctx);
		if (nextOrigin && nextOrigin !== origin) {
			origin = nextOrigin;
			splashState = "unknown";
		}
		if (!origin || splashState === "not-splash") return;
		compacting = true;
		expectation = describeExpectation(undefined);
		trackedId = undefined;
		lastProgressValue = -1;
		lastProgressAt = Date.now();
		lastGeneratedValue = -1;
		lastGeneratedAt = Date.now();
		consecutiveFailures = 0;
		await snapshotBaseline();
		if (splashState === "splash") render(ctx.ui, [`⏳ Splash: compacting…`]);
		startPolling(ctx.ui);
	});

	const endCompaction = (ctx: ExtensionContext) => {
		if (!ctx.hasUI) return;
		stopPolling();
		clearWidget(ctx.ui);
		compacting = false;
		expectation = undefined;
		trackedId = undefined;
		baselineIds = undefined;
		lastGeneratedValue = -1;
	};

	pi.on("session_compact", (_event, ctx) => endCompaction(ctx));
	pi.on("session_compact_failed", (_event, ctx) => endCompaction(ctx));

	pi.on("agent_settled", (_event, ctx) => {
		if (!ctx.hasUI) return;
		stopPolling();
		clearWidget(ctx.ui);
		compacting = false;
		expectation = undefined;
		trackedId = undefined;
		baselineIds = undefined;
		lastGeneratedValue = -1;
	});

	pi.on("session_shutdown", (_event, ctx) => {
		if (!ctx.hasUI) return;
		stopPolling();
		clearWidget(ctx.ui);
		expectation = undefined;
		trackedId = undefined;
		baselineIds = undefined;
	});
}
