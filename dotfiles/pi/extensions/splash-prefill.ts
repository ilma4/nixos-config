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
 * Correlation: Splash's `active_requests` has no session id, so on
 * `before_provider_request` we snapshot the ids already on the server; the
 * new id that appears afterwards is our request (ids increase with arrival).
 * If the snapshot fails, we fall back to the youngest active request, preferring
 * one whose `max_new_tokens` matches the outgoing payload.
 *
 * Polling `/status` is passive through the idle proxy (it does not wake
 * Splash or reset its idle timer). Override the origin with
 * `PI_SPLASH_BASE_URL` if the model's baseUrl should not be used.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const WIDGET_KEY = "splash-prefill";
const POLL_INTERVAL_MS = 400;
const STATUS_TIMEOUT_MS = 2000;
const BASELINE_TIMEOUT_MS = 800;
const HEALTH_CHECK_INTERVAL_MS = 2000;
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

const originOf = (baseUrl: string): string | undefined => {
	try {
		return new URL(baseUrl).origin;
	} catch {
		return undefined;
	}
};

const fetchJson = async <T,>(url: string, timeoutMs: number): Promise<{ status: number; body?: T }> => {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeoutMs);
	try {
		const response = await fetch(url, { signal: controller.signal, cache: "no-store" });
		if (!response.ok) return { status: response.status };
		return { status: response.status, body: (await response.json()) as T };
	} finally {
		clearTimeout(timer);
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
	let splashOriginConfirmed = false;
	let probing: Promise<void> | undefined;
	let timer: ReturnType<typeof setInterval> | undefined;
	let expectation: RequestExpectation | undefined;
	let baselineIds: ReadonlySet<number> | undefined;
	let trackedId: number | undefined;
	let lastRendered: string | undefined;
	let consecutiveFailures = 0;
	let lastHealthCheckAt = 0;
	let backendReady: boolean | undefined;
	let lastProgressAt = 0;
	let lastProgressValue = -1;

	const clearWidget = (ui: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]["ui"]) => {
		if (lastRendered !== undefined) {
			ui.setWidget(WIDGET_KEY, undefined);
			lastRendered = undefined;
		}
	};

	const render = (ui: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]["ui"], lines: string[] | undefined) => {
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
	};

	const currentOrigin = (ctx: { model?: { baseUrl?: string } }): string | undefined => {
		return process.env.PI_SPLASH_BASE_URL ? originOf(process.env.PI_SPLASH_BASE_URL) : originOf(ctx.model?.baseUrl ?? "");
	};

	const confirmSplash = async (target: string) => {
		if (probing) return probing;
		probing = (async () => {
			try {
				const result = await fetchJson<SplashStatus>(`${target}/status`, STATUS_TIMEOUT_MS);
				splashOriginConfirmed = result.status === 200 && Array.isArray(result.body?.active_requests);
			} catch {
				splashOriginConfirmed = false;
			} finally {
				probing = undefined;
			}
		})();
		return probing;
	};

	const pickRequest = (requests: SplashActiveRequest[]): { request: SplashActiveRequest; index: number } | undefined => {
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
		const exp = expectation;
		const byAge = [...all].sort((a, b) => a.request.age_ms - b.request.age_ms);
		if (exp?.maxTokens !== undefined) {
			const matching = byAge.filter(({ request }) => request.max_new_tokens === exp.maxTokens);
			if (matching.length > 0) return matching[0];
		}
		return byAge[0];
	};

	const pollOnce = async (ui: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]["ui"]) => {
		if (!origin || !expectation || !splashOriginConfirmed) return;
		let result: { status: number; body?: SplashStatus };
		try {
			result = await fetchJson<SplashStatus>(`${origin}/status`, STATUS_TIMEOUT_MS);
		} catch {
			// Network error: keep the last render for one failed poll, then warn.
			if (++consecutiveFailures >= 2) {
				render(ui, [`⚠ Splash unreachable at ${origin} · retrying…`, `waiting ${formatElapsed(expectation.startedAt)}`]);
			}
			return;
		}
		consecutiveFailures = 0;

		if (result.status !== 200 || !result.body) {
			// The idle proxy answers 503 (and /health reports backend_ready:
			// false) while Splash is stopped and loading after an idle period.
			if (Date.now() - lastHealthCheckAt >= HEALTH_CHECK_INTERVAL_MS) {
				lastHealthCheckAt = Date.now();
				try {
					const health = await fetchJson<{ status?: string; backend_ready?: boolean }>(`${origin}/health`, 1000);
					if (health.status === 200 && health.body) {
						backendReady = health.body.backend_ready ?? true;
					}
				} catch {
					backendReady = undefined;
				}
			}
			if (backendReady === false) {
				render(ui, [
					`⏳ Splash waking up — loading model…`,
					`backend not ready · waiting ${formatElapsed(expectation.startedAt)}`,
				]);
			} else if (result.status === 503) {
				render(ui, [`⏳ Splash starting…`, `waiting ${formatElapsed(expectation.startedAt)}`]);
			} else {
				render(ui, [`⚠ Splash status unavailable (HTTP ${result.status}) · retrying…`]);
			}
			return;
		}

		backendReady = true;
		const requests = result.body.active_requests ?? [];
		const picked = trackedId !== undefined
			? requests.map((request, index) => ({ request, index })).find(({ request }) => request.id === trackedId)
			: pickRequest(requests);
		if (!picked) {
			trackedId = undefined;
			if ((result.body.admission?.waiting ?? 0) > 0) {
				render(ui, [`⏳ Splash: request admitted, waiting for capacity…`, `waiting ${formatElapsed(expectation.startedAt)}`]);
			} else {
				render(ui, [
					`⏳ Splash: waiting for the server to accept the request…`,
					`waiting ${formatElapsed(expectation.startedAt)}`,
				]);
			}
			return;
		}

		const { request, index } = picked;
		trackedId = request.id;

		// First token out: the built-in working indicator takes over.
		if (request.generated_tokens > 0 || request.phase === "decode") {
			render(ui, undefined);
			return;
		}

		const waitingPhase =
			request.phase === "queued" ||
			request.phase === "waiting_resources" ||
			request.phase === "waiting_prefix" ||
			request.phase === "waiting_mask";
		if (waitingPhase || (request.prompt_processed === 0 && index > 0)) {
			render(ui, [
				`⏳ Splash queue #${index + 1} of ${requests.length} — waiting behind ${index} request${index === 1 ? "" : "s"}`,
				`prompt ${formatCount(request.prompt_tokens)} tok · waiting ${formatElapsed(expectation.startedAt)}`,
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
			`waiting ${formatElapsed(expectation.startedAt)}`,
		];
		if (stalledFor >= STALL_AFTER_MS) detail.push(`no progress for ${Math.floor(stalledFor / 1000)}s`);
		render(ui, [`⚙ Splash prefill ${progressBar(request.prompt_processed, request.prompt_tokens)} ${percent}%`, detail.join(" · ")]);
	};

	const startPolling = (ui: Parameters<Parameters<ExtensionAPI["on"]>[1]>[1]["ui"]) => {
		if (timer !== undefined) return;
		timer = setInterval(() => void pollOnce(ui), POLL_INTERVAL_MS);
		void pollOnce(ui);
	};

	pi.on("session_start", async (_event, ctx) => {
		if (!ctx.hasUI) return;
		origin = currentOrigin(ctx);
		splashOriginConfirmed = false;
		if (origin) await confirmSplash(origin);
	});

	pi.on("model_select", async (_event, ctx) => {
		if (!ctx.hasUI) return;
		stopPolling();
		origin = currentOrigin(ctx);
		splashOriginConfirmed = false;
		lastRendered = undefined;
		ctx.ui.setWidget(WIDGET_KEY, undefined);
		if (origin) await confirmSplash(origin);
	});

	pi.on("before_provider_request", async (event, ctx) => {
		if (!ctx.hasUI || !origin || !splashOriginConfirmed) return;
		expectation = describeExpectation(event.payload);
		trackedId = undefined;
		backendReady = undefined;
		lastProgressValue = -1;
		lastProgressAt = Date.now();
		consecutiveFailures = 0;
		// Snapshot the requests already on the server *before* this request is
		// sent, so the new id that appears is identifiable as ours. Bounded by
		// BASELINE_TIMEOUT_MS: if the snapshot is slow, proceed without one and
		// fall back to prompt-size/max-tokens matching.
		baselineIds = undefined;
		try {
			const result = await fetchJson<SplashStatus>(`${origin}/status`, BASELINE_TIMEOUT_MS);
			if (result.status === 200 && result.body) {
				baselineIds = new Set((result.body.active_requests ?? []).map((request) => request.id));
			}
		} catch {
			baselineIds = undefined;
		}
		render(ctx.ui, [`⏳ Splash: sending request…`]);
		startPolling(ctx.ui);
	});

	pi.on("message_start", (_event, ctx) => {
		if (!ctx.hasUI) return;
		// First assistant message means prefill finished and tokens are flowing.
		if ((_event as { message?: { role?: string } }).message?.role === "assistant") {
			render(ctx.ui, undefined);
		}
	});

	pi.on("agent_settled", (_event, ctx) => {
		if (!ctx.hasUI) return;
		stopPolling();
		clearWidget(ctx.ui);
		expectation = undefined;
		trackedId = undefined;
		baselineIds = undefined;
	});

	pi.on("session_shutdown", (_event, ctx) => {
		if (!ctx.hasUI) return;
		stopPolling();
		clearWidget(ctx.ui);
	});
}
