#!/usr/bin/env python3
"""xcrun shim for vphone-cli — installed as <shim-dir>/xcrun by
argent-vphone-bridge --install-shim.

Argent shells out to `xcrun simctl ...` for every lifecycle tool
(launch-app, restart-app, open-url, reinstall-app, settings-permissions,
boot-device) and never consults a provider for those. This shim answers the
verbs that matter by calling vphoned on the machine's vphone.sock, and hands
every other invocation to the real xcrun untouched.

Config lives beside this file in shim-config.json so nothing has to be
templated into it:
    {"sock": "...vphone.sock", "udid": "0000FE01-...", "synth": "AAAAAAAA-...",
     "log": "/tmp/...", "host_sqlite": "/usr/bin/sqlite3"}
"""
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import zipfile
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "shim-config.json")))

REAL_XCRUN = CFG["real_xcrun"]
SOCK = CFG["sock"]
UDID = CFG["udid"]
SYNTH = CFG.get("synth") or "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
LOG = CFG.get("log") or "/tmp/argent-vphone-bridge.log"
HOST_SQLITE = CFG.get("host_sqlite") or "/usr/bin/sqlite3"
TCC_DB = "/private/var/mobile/Library/TCC/TCC.db"

# simctl privacy service -> TCC service names (what a real sim writes)
TCC_SERVICE = {
    "camera": ["kTCCServiceCamera"],
    "microphone": ["kTCCServiceMicrophone"],
    "photos": ["kTCCServicePhotos", "kTCCServicePhotosAdd"],
    "photos-add": ["kTCCServicePhotosAdd"],
    "contacts": ["kTCCServiceAddressBook"],
    "calendar": ["kTCCServiceCalendar"],
    "reminders": ["kTCCServiceReminders"],
    "media-library": ["kTCCServiceMediaLibrary"],
    "motion": ["kTCCServiceMotion"],
    "bluetooth": ["kTCCServiceBluetoothAlways"],
}


def log(obj):
    try:
        with open(LOG, "a") as f:
            f.write(json.dumps({"xcrun_shim": obj}) + "\n")
    except OSError:
        pass


def rpc(method, params=None, timeout=120):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCK)
        s.sendall((json.dumps({"t": "rpc", "method": method,
                               "params": params or {}}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            c = s.recv(1 << 20)
            if not c:
                break
            buf += c
        return json.loads(buf.split(b"\n")[0] or b"{}")
    finally:
        s.close()


def _push(local, guest_path):
    """Stream a host file into the guest over the socket's `push` request."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(300)
    try:
        s.connect(SOCK)
        s.sendall((json.dumps({"t": "push", "local": local,
                               "path": guest_path}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            c = s.recv(1 << 20)
            if not c:
                break
            buf += c
        r = json.loads(buf.split(b"\n")[0] or b"{}")
    finally:
        s.close()
    if not r.get("ok"):
        raise ShimError(r.get("error") or "push failed")
    return r.get("result", {})


def call(method, params=None, timeout=120):
    r = rpc(method, params, timeout)
    if not r.get("ok"):
        ge = r.get("guest_error") or {}
        sys.stderr.write(json.dumps({"error": r.get("error"),
                                     "guest_error": ge}) + "\n")
        raise ShimError(r.get("error") or "vphoned failed")
    return r.get("result", {})


class ShimError(Exception):
    pass


# ------------------------------------------------------------------ privacy / TCC
def privacy(rest):
    """simctl privacy <grant|revoke|reset> <service> <bundle>.

    Real simctl rewrites the simulator's TCC.db. The virtual device's TCC.db
    lives in the guest, so: pull it, edit with the host sqlite3, push it back,
    bounce tccd, restart the app. Never returns success without a read-back.
    """
    if len(rest) < 3:
        sys.stderr.write("usage: simctl privacy <grant|revoke|reset> <service> "
                         "<bundle-id>\n")
        return 1
    action, service, bundle = rest[0], rest[1], rest[-1]
    services = TCC_SERVICE.get(service)
    if not services:
        sys.stderr.write("vphone shim: no TCC service mapped for %r; "
                         "edit TCC_SERVICE in the shim\n" % service)
        return 1

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", bundle):
        sys.stderr.write("vphone shim: refusing odd bundle id %r\n" % bundle)
        return 1

    def q(s):
        # single-quote literal; the bundle id is already charset-checked above
        return "'" + s.replace("'", "''") + "'"

    raw = base64.b64decode(call("files.read", {"path": TCC_DB, "binary": True,
                                               "limit": 4000000})["content"])
    tmp = tempfile.mkdtemp(prefix="vphone-tcc-")
    dbp = os.path.join(tmp, "TCC.db")
    try:
        with open(dbp, "wb") as f:
            f.write(raw)
        stmts = []
        if action == "reset":
            stmts.append("DELETE FROM access WHERE client = %s AND service IN (%s);"
                         % (q(bundle), ",".join(q(s) for s in services)))
        else:
            auth = 2 if action == "grant" else 0
            for svc in services:
                stmts.append(
                    "INSERT INTO access (service, client, client_type, auth_value,"
                    " auth_reason, auth_version, indirect_object_identifier, flags,"
                    " last_modified) VALUES (%s,%s,0,%d,4,1,'UNUSED',0,"
                    " CAST(strftime('%%s','now') AS INTEGER))"
                    " ON CONFLICT(service, client, client_type,"
                    " indirect_object_identifier) DO UPDATE SET"
                    " auth_value=excluded.auth_value,"
                    " last_modified=excluded.last_modified;"
                    % (q(svc), q(bundle), auth))
        for stmt in stmts:
            rc = subprocess.run([HOST_SQLITE, dbp, stmt], capture_output=True, text=True)
            if rc.returncode != 0:
                sys.stderr.write((rc.stderr or "").strip() + "\n")
                return 1

        chk = subprocess.run([HOST_SQLITE, dbp,
                              "SELECT service,auth_value FROM access WHERE client='%s';"
                              % bundle], capture_output=True, text=True)
        log({"after": chk.stdout.strip().splitlines()})
        want = None if action == "reset" else (2 if action == "grant" else 0)
        if want is not None:
            seen = chk.stdout
            if not all(any(line.startswith(s + "|" + str(want)) for line in
                           seen.splitlines()) for s in services):
                sys.stderr.write("vphone shim: TCC write did not stick for %s\n"
                                 % service)
                return 1

        with open(dbp, "rb") as f:
            payload = f.read()
        call("files.write", {"path": TCC_DB,
                             "content": base64.b64encode(payload).decode(),
                             "encoding": "base64"})

        # Verify by reading the file BACK FROM THE GUEST, not from our copy: a
        # silently failed push would otherwise be reported as success.
        back = base64.b64decode(call("files.read",
                                     {"path": TCC_DB, "binary": True,
                                      "limit": 4000000})["content"])
        tmp2 = tempfile.mkdtemp(prefix="vphone-tcc-chk-")
        try:
            dbp2 = os.path.join(tmp2, "TCC.db")
            with open(dbp2, "wb") as f:
                f.write(back)
            chk2 = subprocess.run(
                [HOST_SQLITE, dbp2,
                 "SELECT service,auth_value FROM access WHERE client='%s';" % bundle],
                capture_output=True, text=True)
            log({"guest_readback": chk2.stdout.strip().splitlines()})
            if want is not None:
                for svc in services:
                    if not any(ln.startswith(svc + "|" + str(want))
                               for ln in chk2.stdout.splitlines()):
                        sys.stderr.write(
                            "vphone shim: guest TCC.db does not show %s=%s after "
                            "the write\n" % (svc, want))
                        return 1
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

        # tccd caches per client process, so bounce the app; do NOT restart tccd
        # (killing it drops vphoned's connection and hangs the call).
        try:
            call("apps.terminate", {"bundle_id": bundle})
        except ShimError:
            pass
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ ax-service daemon
def ax_events():
    """vphoned ui.tree -> the element list ax-service's describe returns.

    Argent reads `frame` as normalized [0,1]; vphoned reports points, so divide
    by the panel size. `traits` are Apple AX trait names (button/staticText/...).
    """
    screen = call("device.screen")
    w, h = float(screen["width"]), float(screen["height"])
    try:
        tree = call("ui.tree", {"max_elements": 2000})
    except ShimError:
        # Home Screen: the guest cannot verify a frontmost app, so ui.tree fails.
        # An empty tree is the honest answer there.
        return {"elements": []}
    els = []
    for el in tree.get("elements") or []:
        f = el.get("frame") or {}
        fw, fh = float(f.get("width") or 0), float(f.get("height") or 0)
        if fw <= 0 or fh <= 0:
            continue
        traits = []
        role = (el.get("role") or "").lower()
        if el.get("clickable"):
            traits.append("button")
        elif role in ("text", "static", "statictext"):
            traits.append("staticText")
        elif role in ("textfield", "searchfield"):
            traits.append("textEntry")
        els.append({
            "label": el.get("label") or "",
            "value": el.get("value") or "",
            "identifier": el.get("identifier") or "",
            "frame": {"x": f["x"] / w, "y": f["y"] / h,
                      "width": fw / w, "height": fh / h},
            "traits": traits,
        })
    return {"elements": els}


def ax_daemon(cmd):
    """Run the ax-service the tool-server spawned, answering its protocol.

    argv: --socket <path> --timeout <ms>   (or --port <n> for the TCP transport)
    Protocol: one JSON object per line, {id, command[, params]} ->
              {id, result} or {id, error}. The daemon must connect to Argent's
              listener itself, so we dial the socket Argent created.
    """
    import socket as _socket
    import threading as _threading
    import time as _time

    sock_path = None
    port = None
    i = 0
    while i < len(cmd):
        if cmd[i] == "--socket" and i + 1 < len(cmd):
            sock_path = cmd[i + 1]
            i += 2
            continue
        if cmd[i] == "--port" and i + 1 < len(cmd):
            port = int(cmd[i + 1])
            i += 2
            continue
        i += 1
    log({"ax": {"socket": sock_path, "port": port}})

    deadline = _time.time() + 300
    conn = None
    while _time.time() < deadline:
        try:
            if sock_path:
                conn = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                conn.connect(sock_path)
            else:
                conn = _socket.create_connection(("127.0.0.1", port), timeout=10)
            break
        except OSError:
            conn = None
            _time.sleep(0.2)
    if conn is None:
        sys.stderr.write("vphone shim: could not reach Argent's ax listener\n")
        return 1

    def answer(msg):
        rid = msg.get("id")
        cmd_name = msg.get("command")
        try:
            if cmd_name == "ping":
                res = {"status": "ok"}
            elif cmd_name == "describe":
                res = ax_events()
            elif cmd_name == "foreground_app":
                fg = call("apps.foreground")
                res = {"bundleId": fg.get("bundle_id"),
                       "name": fg.get("name"),
                       "alertVisible": False}
            elif cmd_name == "alert_check":
                res = {"alertVisible": False}
            elif cmd_name == "live_panel":
                res = {"displayId": 1}
            elif cmd_name == "fill":
                text = (msg.get("params") or {}).get("text") or ""
                call("input.paste", {"text": text})
                res = {"verified": False, "cleared": False}
            else:
                res = {"error": "unsupported ax command %r" % cmd_name}
            out = {"id": rid, "result": res}
        except ShimError as e:
            out = {"id": rid, "error": str(e)}
        except Exception as e:  # never kill the daemon on one bad query
            out = {"id": rid, "error": str(e)}
        try:
            conn.sendall((json.dumps(out) + "\n").encode())
        except OSError:
            raise SystemExit(0)

    buf = b""
    try:
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    answer(json.loads(line))
                except SystemExit:
                    return 0
                except Exception as e:
                    log({"ax_bad_line": str(e)})
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass
    return 0


# ------------------------------------------------------------------ verbs
def handle(args):
    """Return an exit code for a simctl verb we own, or None to defer to xcrun."""
    while len(args) >= 2 and args[0] == "--set":
        args = args[2:]
    if not args or args[0] != "simctl":
        return None
    verb, rest = (args[1], args[2:]) if len(args) > 1 else ("", [])
    mine = [UDID, SYNTH, "booted", "current"]
    while rest and rest[0] in mine:
        rest = rest[1:]
    log({"verb": verb, "rest": rest})

    if verb == "list":
        print(json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-26-0": [{
            "udid": UDID, "name": "myphone", "state": "Booted",
            "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro",
            "isAvailable": True}]}, "runtimes": {}}))
        return 0

    if verb == "listapps":
        r = call("apps.list", {"filter": "all", "limit": 1000})
        out = {}
        for a in r.get("apps") or r.get("entries") or []:
            bid = a.get("bundle_id") or a.get("identifier")
            if not bid:
                continue
            out[bid] = {"ApplicationType": a.get("type") or "User",
                        "Bundle": a.get("bundle_path"),
                        "CFBundleIdentifier": bid,
                        "CFBundleShortVersionString": a.get("version"),
                        "CFBundleName": a.get("name"),
                        "Path": a.get("bundle_path")}
        print(json.dumps({"apps": out}))
        return 0

    if verb == "get_app_container":
        print(call("apps.data_dir", {"bundle_id": rest[-1]}).get("data_path"))
        return 0

    if verb == "launch":
        bid = rest[0]
        try:
            call("apps.launch", {"bundle_id": bid})
        except ShimError as e:
            # vphoned refuses to launch an app that is already running; `simctl
            # launch` is idempotent and just reports the existing pid, so mirror
            # that instead of failing the tool.
            if "launch refused" not in str(e):
                raise
            fg = call("apps.foreground")
            if fg.get("bundle_id") != bid:
                raise
            print("%s: %s" % (bid, fg.get("pid")))
            return 0
        print("%s: %d" % (bid, os.getpid()))
        return 0

    if verb == "terminate":
        call("apps.terminate", {"bundle_id": rest[-1]})
        return 0

    if verb == "openurl":
        call("apps.open_url", {"url": rest[-1]})
        return 0

    if verb == "install":
        # Real simctl takes a HOST .app path. vphoned's apps.install wants a
        # GUEST .ipa and deletes it afterwards, so: zip the bundle with
        # Payload/<name>.app, stream the ipa into the guest, then install.
        src = rest[-1].rstrip("/")
        if not os.path.isdir(src):
            sys.stderr.write("vphone shim: %s is not an .app bundle\n" % src)
            return 1
        work = tempfile.mkdtemp(prefix="vphone-ipa-")
        try:
            ipa = os.path.join(work, os.path.basename(src) + ".ipa")
            with zipfile.ZipFile(ipa, "w", zipfile.ZIP_DEFLATED) as z:
                for root, _d, files in os.walk(src):
                    rel = os.path.relpath(root, src)
                    base = "Payload/" + os.path.basename(src)
                    if rel != ".":
                        base = os.path.join(base, rel)
                    for name in files:
                        z.write(os.path.join(root, name),
                                os.path.join(base, name))
            guest_ipa = "/private/var/tmp/" + os.path.basename(ipa)
            _push(ipa, guest_ipa)
            call("apps.install", {"path": guest_ipa})
            return 0
        finally:
            shutil.rmtree(work, ignore_errors=True)

    if verb == "uninstall":
        call("apps.uninstall", {"bundle_id": rest[-1], "force": True})
        return 0

    if verb == "pbcopy":
        call("clipboard.set", {"text": sys.stdin.read()})
        return 0

    if verb in ("boot", "bootstatus"):
        call("screen.unlock")
        return 0

    if verb == "shutdown":
        sys.stderr.write("vphone owns this machine's lifecycle: "
                         "use `vphone-launchpad-cli vm stop <machine>`\n")
        return 1

    if verb == "privacy":
        return privacy(rest)

    if verb == "spawn":
        # Argent spawns two daemons this way:
        #   spawn <udid> /path/to/ax-service --socket <p> --timeout <n>
        #   spawn <udid> launchctl getenv|setenv ...
        # The launchctl calls only matter for Argent's own injection, which we
        # replace, so they succeed as no-ops. The ax-service spawn is our chance
        # to answer the accessibility protocol ourselves; it must keep running.
        log({"spawn": rest})
        if rest and rest[0].endswith("ax-service"):
            return ax_daemon(rest)
        if rest and rest[0] == "launchctl" and len(rest) > 1 and rest[1] == "getenv":
            print("")
        return 0

    if verb == "status_bar":
        return 0

    log({"unhandled": verb, "rest": rest})
    sys.stderr.write("vphone shim: unhandled simctl verb %r\n" % verb)
    return 1


def main():
    try:
        rc = handle(sys.argv[1:])
    except ShimError:
        return 1
    if rc is None:
        os.execv(REAL_XCRUN, [REAL_XCRUN] + sys.argv[1:])
    return rc


if __name__ == "__main__":
    sys.exit(main())
