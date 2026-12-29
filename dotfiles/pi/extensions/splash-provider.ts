import type { ExtensionAPI, ProviderConfig } from "@earendil-works/pi-coding-agent";

const providerId = "quicksilver-splash";

// Home Manager fills in the endpoint. Keep the model settings in sync with
// hosts/quicksilver/pi/models.json (the template for other tailnet clients).
const provider = {
	name: "Quicksilver (Splash)",
	baseUrl: "@splashBaseUrl@",
	apiKey: "local",
	api: "openai-completions",
	models: [
		{
			id: "Muse-Glimmer-1.5",
			name: "Muse Glimmer 1.5 30B (Splash)",
			reasoning: true,
			input: ["text"],
			thinkingLevelMap: { off: "none", minimal: null, xhigh: "xhigh" },
			cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
			contextWindow: 131072,
			maxTokens: 32768,
			compat: {
				supportsStore: false,
				supportsDeveloperRole: false,
				supportsReasoningEffort: true,
				maxTokensField: "max_tokens",
				promptCacheKeyMode: "disabled",
			},
		},
	],
} satisfies ProviderConfig;

function assertAllowedFields(value: object, fields: readonly string[], path: string) {
	const unsupported = Object.keys(value).filter((key) => !fields.includes(key));
	if (unsupported.length > 0) {
		throw new Error(`Unsupported Splash configuration field(s): ${unsupported.map((key) => `${path}.${key}`).join(", ")}`);
	}
}

export default function (pi: ExtensionAPI) {
	// Deliberately allow only the fields this static provider uses. Pi executes
	// extensions without type-checking, so run this before registering anything.
	assertAllowedFields(provider, ["name", "baseUrl", "apiKey", "api", "models"], providerId);
	for (const [index, model] of provider.models.entries()) {
		const path = `${providerId}.models[${index}]`;
		assertAllowedFields(model, [
			"id", "name", "reasoning", "input", "thinkingLevelMap", "cost",
			"contextWindow", "maxTokens", "compat",
		], path);
		assertAllowedFields(model.thinkingLevelMap, ["off", "minimal", "xhigh"], `${path}.thinkingLevelMap`);
		assertAllowedFields(model.cost, ["input", "output", "cacheRead", "cacheWrite"], `${path}.cost`);
		assertAllowedFields(model.compat, [
			"supportsStore", "supportsDeveloperRole", "supportsReasoningEffort",
			"maxTokensField", "promptCacheKeyMode",
		], `${path}.compat`);
	}
	pi.registerProvider(providerId, provider);
}
