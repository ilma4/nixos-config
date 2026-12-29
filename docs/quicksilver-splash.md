# Splash inference on Quicksilver

Splash runs in `malakhov`'s macOS login session. It loads Unsloth's
Muse Glimmer 1.5 30B UD-Q4_K_XL and Meta's packed INT4 DFlash2 assistant
offline from `/Users/malakhov/models`. The service is text-only with a
131,072-token context, bf16 KV, and up to 4 concurrent requests.

No `--max-memory` is set: Splash's automatic budget on the 64 GiB M3 Max
is 50.8 GiB. Fixed runtime (target and draft weights, ANE FFN, reserves)
is 18.3 GiB and four bf16 KV caches at 131,072 tokens need 6.5 GiB, for
~24.8 GiB total, leaving ~26 GiB for the shared KV/prefix-cache pool.
A small Rust proxy starts Splash on demand
and stops the entire Splash process after 10 minutes without active requests.
The first request after idle waits for model warm-up, which can take around
100 seconds. `/health`, `/ready`, `/status`, and `/metrics` do not wake Splash
or reset the timer. While Splash is down, `/health` reports the proxy is up
and the other three return HTTP 503.

Set `i4.splash.idle-unload = false` in the Home Manager config to skip the
idle proxy: Splash then serves directly on `127.0.0.1:8080` and stays
resident, with `--idle-release off` keeping its weights loaded. The default
is `true`.

| Client | OpenAI-compatible base URL |
| --- | --- |
| On Quicksilver | `http://127.0.0.1:8080/v1` |
| On msi-modern or another tailnet client | `http://quicksilver.tail09544e.ts.net:8080/v1` |

Use `Muse-Glimmer-1.5` as the model ID. Check `GET /v1/models` at either address.
On Quicksilver and msi-modern, Home Manager installs [a Pi extension](../dotfiles/pi/extensions/splash-provider.ts)
that registers `quicksilver-splash` at startup using the endpoint above. The
extension rejects unrecognized fields in that definition and does not edit
`models.json`. After deployment, verify the provider with
`pi --list-models quicksilver-splash`, then remove any old `quicksilver-splash`
entry from mutable `models.json` so its model overrides don't carry over.

On other tailnet clients, merge the `quicksilver-splash` provider from
[`hosts/quicksilver/pi/models.json`](../hosts/quicksilver/pi/models.json) into
`~/.pi/agent/models.json` and set its `baseUrl` to the tailnet URL above. Select
`quicksilver-splash/Muse-Glimmer-1.5` with `/model`. This does not require
changing Pi's default model.
The proxy listens only on loopback, and Splash listens on a private Unix
socket; Tailscale Serve forwards port 8080 within
the tailnet. There is no public or LAN listener. The API has no separate
API-key check, so remote access follows the tailnet policy.

Splash keeps up to 32 GiB of persistent prefix cache on the local SSD under
`~/Library/Caches/Splash/prefix-cache/`. Cached prefixes can be reused after
the idle shutdown; inspect `/status` while the model is loaded. The cache
stores inference state from prompts; requests without a cache salt can share
matching prefixes across clients.

Logs are in `~/Library/Logs/splash.log` and
`~/Library/Logs/splash-tailscale.log`. Run `tailscale serve status --json` on
Quicksilver to check the forwarder.
