# vphone-argent-mcp

Drive a [vphone-cli](https://github.com/Lakr233/vphone-cli) virtual iPhone from an
agent that speaks [Argent](https://github.com/software-mansion/argent)'s MCP surface.

Argent cannot see a vphone VM on its own. This repo is the missing adapter: a
device-provider bridge plus two impersonation shims that make Argent's iOS tools
work against a virtual device, and honest documentation of what still cannot work.

```
Argent tool-server ──► provider descriptor ──► bridge ──► vphone.sock ──► vphoned (guest)
        │                        │                          (VPhone.bundle)
        ├── simctl shim ──► vphoned RPC
        └── ax-service impersonation ──► vphoned ui.tree
```

## Status

Verified against **argent 0.29.0 and 0.37.1**, **vphone 2.17.1**, **iOS 26.0.1**,
device iPhone17,3.

| # | Tool | Works | Path |
|---|---|---|---|
| 1 | `list-devices` | ✅ | provider descriptor |
| 2 | `screenshot` | ✅ | simulator-server → `screen.screenshot` |
| 3 | `gesture-tap` | ✅ | WS `touch` → `input.tap` |
| 4 | `gesture-swipe` | ✅ | WS `touch` → `input.drag` |
| 5 | `keyboard` | ✅ | WS `key` (HID usage) → `input.key` |
| 6 | `paste` | ✅ | `/api/clipboard/text` → `clipboard.set` + ⌘V |
| 7 | `button` | ✅ | WS `button` → `input.button` |
| 8 | `rotate` | ✅ | WS `rotate` → `display.rotation` |
| 9 | `describe` | ✅ | native-devtools socket → `ui.tree` |
| 10 | `native-describe-screen` | ✅ | native-devtools socket |
| 11 | `native-find-views` | ✅ | native-devtools socket |
| 12 | `native-full-hierarchy` | ✅ | native-devtools socket |
| 13 | `await-ui-element` | ✅ | native-devtools socket |
| 14 | `await-screen-idle` | ✅ | native-devtools socket |
| 15 | `foreground-app` | ✅ | ax-service impersonation |
| 16 | `launch-app` | ✅ | `xcrun` shim → `apps.launch` |
| 17 | `restart-app` | ✅ | `xcrun` shim |
| 18 | `open-url` | ✅ | `xcrun` shim → `apps.open_url` |
| 19 | `reinstall-app` | ⚠️ | shim zips the `.app` into an `.ipa` and streams it in; needs a signed build |
| 20 | `settings-permissions` | ⚠️ | TCC services only (camera, mic, photos, contacts, calendar, reminders, media-library, motion, bluetooth) |

Not possible, by design:

- JS debugger, React profiler, native profiler (`xctrace`), network capture —
  these need Argent's own in-process agents or Instruments inside the guest.
- `fold`, `network-conditions`, `shake`, `motion` — vphoned has no equivalent.
- `location` / `location-always` permissions — not TCC-backed on iOS. Argent
  refuses them before the shim is reached.
- Argent's native tools on `com.apple.*` apps — Argent rejects system apps itself.

If you want element-targeted automation rather than Argent's ergonomics, call
vphoned directly (`ui.tree`, `ui.ocr`, `ui.tap_element`). It is strictly more
capable than anything a provider can hand Argent, and needs no bridge.

## Why a bridge is needed at all

Three separate refusals, each with a different cause:

1. **The VM is invisible.** Argent lists iOS devices through `xcrun devicectl`
   and drops anything whose `hardwareProperties.reality != "physical"`. A vphone
   VM reports `reality: virtual`.
2. **Argent's own provider contract rejects it.** The loader refuses a device
   whose `nativeId` matches `/^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$/` — which is
   exactly vphone's udid shape — with *"argent cannot yet attach to a physical
   iPhone offered by a provider"*.
3. **The `simctl` tools ignore providers.** `launch-app`, `open-url`,
   `reinstall-app` and `settings-permissions` hard-code
   `execFile("xcrun", ["simctl", ...])`. No provider hook exists, so the only fix
   is a `xcrun` earlier on `PATH`.

## Install

Requirements: macOS on Apple Silicon, [vphone-cli](https://github.com/Lakr233/vphone-cli)
with a running machine, Node 22.18+ (not 23.0–23.7), and Argent.

```bash
git clone https://github.com/<you>/vphone-argent-mcp.git
cd vphone-argent-mcp
./install.sh
```

`install.sh` copies the two scripts to `~/.local/bin` and prints the command to
start the bridge. To do it by hand:

```bash
cp argent-vphone-bridge.py      ~/.local/bin/argent-vphone-bridge
cp argent-vphone-xcrun-shim.py  ~/.local/bin/argent-vphone-xcrun-shim.py
chmod +x ~/.local/bin/argent-vphone-bridge ~/.local/bin/argent-vphone-xcrun-shim.py
```

## Run

```bash
vphone-launchpad-cli status                     # is the machine up?
vphone-launchpad-cli vm list                    # udid + controlSocket

# full capability set
HOME="$HOME" BRIDGE_LIVE=1 argent-vphone-bridge \
  --machine myphone --native-devtools --install-shim --restart-server &

argent providers check                          # must say: conformant
argent run list-devices                         # look for ext:vphone-myphone:<uuid>
```

Then drive it like any other device:

```bash
UDID=ext:vphone-myphone:AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE

argent run describe       --udid $UDID
argent run screenshot     --udid $UDID --out /tmp/shot.png
argent run gesture-tap    --udid $UDID --x 0.26 --y 0.57
argent run launch-app     --udid $UDID --bundleId com.apple.Preferences
argent run foreground-app --udid $UDID
```

Flags:

| Flag | Effect |
|---|---|
| *(none)* | descriptor + simulator-server: screenshot and gestures only |
| `--native-devtools` | adds the native-devtools socket: `describe` and the native family |
| `--install-shim` | writes `<shim-dir>/xcrun` + `shim-config.json` |
| `--restart-server` | stops and restarts `argent server` with the shim dir first on `PATH` |
| `--machine` | vphone machine name (default `myphone`) |

Without `BRIDGE_LIVE=1` the bridge is a **dry run**: it logs the input it would
have sent and touches nothing. Use that to confirm the wiring before you let an
agent loose on a device.

Stop it with `pkill -f argent-vphone-bridge`; it removes its descriptor on a
clean exit. If it was killed hard, `rm ~/.argent/providers/vphone-*.json`.

## How it works

### Provider descriptor

`~/.argent/providers/vphone-<machine>.json`, one device, capabilities
`simulator-server`, `simctl`, `ax-service`, `native-devtools`.

- The published `nativeId` is a synthetic 8-4-4-4-12 uuid, because the real
  vphone udid trips refusal #2 above.
- Argent probes `GET <apiUrl>/api/display` to decide the device is alive.
- `simctl` must be declared even though nothing runs against a CoreSimulator
  device set: it is Argent's **gate** for every xcrun-backed tool, and removing
  it makes those tools fail before the shim is ever consulted.

### simulator-server

Argent's HTTP+WS input protocol, proxied onto `vphone.sock`:

| Argent | Bridge |
|---|---|
| `GET /api/display` | `device.screen` |
| `POST /api/screenshot` | `screen.screenshot` |
| `POST /api/clipboard/text` | `clipboard.set` |
| WS `touch` / `touch2` | `input.tap` / `input.drag` / `input.touch2` |
| WS `key` | `input.key` |
| WS `button` | `input.button` |
| WS `rotate` | `display.rotation` |

### native-devtools socket

Argent dials the socket and then **waits**: the first newline-delimited frame must
be `{"type":"Control","payload":{"bundleId":"..."}}` or every native tool reports
*"no connected apps"*. After that it sends
`{"type":"ViewInspector","payload":{"id","method","params"}}` and expects
`{id, result}` or `{id, error}`. Implemented methods: `Application.getState`,
`ViewHierarchy.describeScreen|getFullHierarchy|findViews|viewAtPoint`.

Argent keys the connection to the first `bundleId` it sees and refuses requests
for any other app, so the bridge announces **the app under test** and closes the
connection when the foreground app changes; Argent re-dials with the new
identity.

### ax-service impersonation

Argent starts its accessibility daemon as
`xcrun simctl spawn <udid> <bin>/ax-service --socket <path> --timeout <n>`.
The shim intercepts that spawn and speaks the daemon's protocol
(`ping`, `describe`, `foreground_app`, `alert_check`, `live_panel`, `fill`)
against `ui.tree`.

## Gotchas worth knowing

- WS `touch` coordinates are normalized 0..1 of the panel; vphoned's `input.*`
  takes **points**. The bridge multiplies by `device.screen` (393×852 on iPhone17,3).
- Argent sends HID **usage codes**, vphoned wants names. Modifiers arrive as
  separate key Down/Up pairs, so the bridge buffers them and emits one chord
  (`cmd+v`) on release.
- Argent's docs say `display.orientation`; the real name is `display.rotation`.
- `screen.screenshot` returns `{mime_type, data, ...}` — there is no `image` key.
- Do **not** restart `tccd` after editing the TCC database: killing it drops
  vphoned's connection and the call hangs. Bounce the app instead.
- Verify a TCC write by reading `TCC.db` **back from the guest**. A silently failed
  push otherwise looks exactly like success.
- `ui.tree` returns `AX element query failed (-25216)` while a modal owns the
  screen, and on the Home Screen. The bridge degrades to an empty tree.
- The guest's AX engine can wedge for every app. Recovery:
  `apps.terminate <bundle>` then `apps.launch <bundle>`.
- After switching apps, the first native call fails with
  `Native devtools not connected for bundleId X` and the retry succeeds.
- `apps.launch` answers `launch refused` for an app that is already running;
  `simctl launch` is idempotent, so the shim maps that to the running pid.

## Security notes

This bridge lends an automation surface to whatever process can read
`~/.argent/providers/`, and the shim can write the guest's TCC database. Treat it
like a debug build tool:

- The simulator-server binds `127.0.0.1` only. Do not expose it.
- The native-devtools socket is created `0600`; it carries no authentication of
  its own.
- The shim is only on `PATH` for a tool-server you started with
  `--restart-server`. Do not install it into a system-wide PATH.
- Screenshots of a real app can contain live OTPs, tokens and personal data.
  Delete them as soon as the agent has read them.
- Nothing in this repo proxies network traffic. Use Burp (or the guest's own
  capture) for that.

## Files

```
argent-vphone-bridge.py       provider descriptor + simulator-server + native-devtools socket
argent-vphone-xcrun-shim.py   xcrun/simctl shim + ax-service impersonation
install.sh                    copy the two scripts into ~/.local/bin
SKILL.md                      the same knowledge as an agent skill (Claude Code / Hermes / Codex)
```

## License

MIT. See [LICENSE](LICENSE).

Argent itself is Apache-2.0 with proprietary binaries, and vphone-cli is MIT;
this repo contains neither, only code that talks to them.
