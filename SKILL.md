---
name: vphone-argent-mcp
description: "Drive a vphone-cli virtual iPhone through Argent's MCP tools."
version: 1.0.0
license: MIT
metadata:
  hermes:
    tags: [ios, simulator, argent, vphone-cli, mcp, agent-automation]
---

# Driving a vphone-cli virtual iPhone through Argent

## When to use this
- You want an agent (Claude Code, Codex, Cursor, Hermes) to tap, type, screenshot
  or read the accessibility tree of a **vphone-cli virtual iPhone**, and Argent
  is the MCP surface it speaks.
- Or you hit one of Argent's refusals on a virtual device and need to know which
  of the three causes applies before you start changing things.

Not needed if you only want element-targeted automation: call vphoned directly
(`ui.tree`, `ui.ocr`, `ui.tap_element`). That path is strictly more capable and
needs no bridge.

## Setup
```bash
./install.sh
vphone-launchpad-cli status                  # machine running?
vphone-launchpad-cli vm list                 # udid + controlSocket

HOME=$USER BRIDGE_LIVE=1 argent-vphone-bridge \
  --machine <name> --native-devtools --install-shim --restart-server &

argent providers check                       # expect: conformant
argent run list-devices                      # expect ext:vphone-<machine>:<uuid>
```
`--restart-server` matters: the shim only works for a tool-server process that
inherited the shim directory on `PATH`. Omit `BRIDGE_LIVE` for a dry run.

## The three causes of failure

| Symptom | Cause | Fix |
|---|---|---|
| device absent from `list-devices` | Argent drops `reality != physical`, and its provider loader rejects the 8-16 hex udid shape vphone uses | provider descriptor with a synthetic 8-4-4-4-12 id, `kind: "simulator"` |
| `describe` returns an empty tree | Argent will not inject its own agent into a provider device | publish a `native-devtools` socket and answer its protocol |
| `launch-app` / `open-url` / `reinstall-app` / `settings-permissions` fail with "did not grant the 'simctl' capability" | Argent hard-codes `execFile("xcrun", ["simctl", ...])`; there is no provider hook | `xcrun` shim earlier on `PATH`, plus ax-service impersonation |

`simctl` must be **declared** in `capabilities` even though nothing runs against a
CoreSimulator device set: it is Argent's gate for those tools. `providers check`
warns "no deviceSet"; the warning is correct and harmless.

## Protocol facts (verified: argent 0.29.0/0.37.1, vphone 2.17.1, iOS 26.0.1)
- Liveness probe is `GET {apiUrl}/api/display`. Anything else drops the device
  silently.
- native-devtools: Argent **dials** your socket and waits. The FIRST frame must
  be `{"type":"Control","payload":{"bundleId":"..."}}` or every native tool says
  "no connected apps". Then it sends
  `{"type":"ViewInspector","payload":{"id","method","params"}}`.
- Argent keys a connection to that first bundleId permanently. One connection =
  one app. When the app under test changes you must close the connection; Argent
  re-dials with the new identity and the call succeeds on retry.
- ax-service is started as `xcrun simctl spawn <udid> <bin>/ax-service --socket
  <path> --timeout <n>`. Answering that spawn gets you `foreground-app`, `fill`,
  `alert_check` and the ax fallback of `describe`.
- WS `touch` coordinates are normalized 0..1 of the panel; vphoned `input.*`
  takes **points**.
- Argent sends HID usage codes; vphoned wants key names. Modifiers arrive as
  separate Down/Up, so buffer them into one chord (`cmd+v`) on release.
- Argent's docs say `display.orientation`; the real method is `display.rotation`.
- `screen.screenshot` returns `{mime_type, data, ...}` — there is no `image` key.

## Pitfalls that each cost a debugging cycle
- Do not restart `tccd` after editing the TCC database: it drops vphoned's
  connection and the call hangs. Bounce the app instead.
- Verify a TCC write by reading `TCC.db` back **from the guest**. A silently
  failed push otherwise looks identical to success.
- `ui.tree` answers `AX element query failed (-25216)` while a modal owns the
  screen, and on the Home Screen. Degrade to an empty tree.
- The guest's AX engine can wedge for every app. Recovery is
  `apps.terminate <bundle>` then `apps.launch <bundle>` — relaunching alone
  fails because `apps.launch` says `launch refused` for a running app.
- `simctl launch` is idempotent on a real simulator; vphoned is not. Map
  `launch refused` to the running pid.
- `simctl install` takes a host `.app`; vphoned's `apps.install` wants a guest
  `.ipa` and deletes it afterwards. Zip `Payload/<name>.app`, stream it in.

## Never
- Do not claim a tool worked from its exit code alone. Confirm with a screenshot,
  `ui.tree`, or a read-back from the guest — several Argent tools report success
  while doing nothing on a virtual device.
- Do not leave screenshots in `/tmp`: they routinely contain live OTPs, tokens
  and personal data. Delete them once read.
- Do not proxy app traffic through the bridge. It does not capture traffic; use a
  proxy in the guest or against the app under test.
