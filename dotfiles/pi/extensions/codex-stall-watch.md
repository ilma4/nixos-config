# Report a Pi Codex prompt stall

Home Manager loads `codex-stall-watch.ts` on hosts with Pi enabled. To try it without switching configurations, run this from the checkout:

```sh
pi -e "$PWD/dotfiles/pi/extensions/codex-stall-watch.ts"
```

1. In Pi, select VM Code in `/pcc` and your usual Codex model. Enable **Codex diagnostics → Status + log** in `/openai-codex openai` to include WebSocket evidence. Do not change the transport or keepalive just for the test.
2. Use Pi normally. For each new Codex run, the extension watches for the first assistant text or tool call. It saves a report if neither appears within 30 seconds. It also saves on abort or final error after at least five seconds without that progress. A slow but healthy response can trigger this; the report distinguishes provider events and thinking from visible text.
3. If it stalls, wait for the notification if practical, then press Escape, rewind as usual, and resend. The extension adds settlement, tree navigation, and the next completed Codex run to the same report. It does not retry or restart anything itself.
4. Run `/codex-stall-watch` to see the report path. `/codex-stall-watch save` captures the active or most recent Codex run on demand.

Reports are JSON files under `~/.pi/agent/codex-stall-reports/` (or the equivalent under your Pi agent directory). They contain timestamps, a Linux suspend estimate where available, model/runtime metadata, and selected provider trace fields such as socket age, reuse, close code, and retry timings. Without provider logging, the local Pi milestones are still recorded but cannot establish whether a socket was reused. No prompts, responses, tool arguments, headers, raw provider events, paths from the provider log, or credentials are copied. Review the report before attaching it to an issue. Nothing is uploaded automatically.

The watchdog targets the first response to an idle prompt, not slow tools or stalls after useful output has started. Prompts queued during an existing run are counted rather than timed as separate runs.
