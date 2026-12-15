# Run a lane with supervisor notifications

Set `DF_DOCS` and `DF_WT` as you would for [df-flow](df-flow.md). Run one
`df-supervise` per manifest group. If the lane already has a controller, stop
it cleanly before starting `df-supervise`. The command takes over as `df-flow
MANIFEST --watch` in the same process, using the existing group lock and flow
state. Keep the invocation in your controller's launch configuration and use
it again on restart. Workers continue to run their assigned tasks.

For your authorized local Codex supervisor, run this with its thread UUID.
The bundled `df-refill-codex` delivers a turn when that thread is idle. Use a
`python3` on `PATH` with websockets 15 or newer and a running local Codex
daemon. The control socket is `app-server-control/app-server-control.sock`
under `CODEX_HOME`, which defaults to `~/.codex`. Startup checks the UUID,
socket and dependency locally. The hook checks the thread on delivery.

```sh
/absolute/dark-factory/integrations/roadside/df-supervise /absolute/flow.json \
  --codex-thread "$CODEX_THREAD_ID"
```

For Pi, Claude or another receiver, select a trusted executable using its
absolute path. For a draining or shared lane, add `--escalations-only` to
either invocation to suppress refill delivery, including an inherited refill
hook. The lane can still record refill requests in its journal.

```sh
/absolute/dark-factory/integrations/roadside/df-supervise /absolute/flow.json \
  --hook /absolute/bin/supervisor-notify --escalations-only
```

The handler reads one JSON object from stdin. With both notices enabled,
route by `event` (`escalation` or `refill`) and deduplicate by `id`. Return `0`
after acceptance or `75` if busy before accepting. A busy notice retries after
60 seconds. Other exits and timeouts leave delivery uncertain. Look up the
request ID with the receiver before acting on an uncertain delivery. The
flow journal retains notice status across restarts. [Escalation payload and
delivery rules](df-escalation.md) · [Refill policy](df-flow.md#request-the-next-batch)

Use `--require-relay` to require a live project channel listener at startup.
Start the authorized `df-channel relay` first. The controller checks the
manifest's project and lane, then reports later disconnects in its heartbeat.
A refill or escalation hook alone does not subscribe to project messages.
