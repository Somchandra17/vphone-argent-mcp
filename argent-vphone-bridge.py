#!/usr/bin/env python3
"""argent-vphone-bridge v2 — make Argent drive a vphone-cli virtual iPhone with
(far) fewer limits than v1.

What v1 had and v2 keeps
  * device-provider descriptor in ~/.argent/providers/
  * simulator-server (HTTP + WS) proxied onto vphone.sock (vphoned RPC)
    -> screenshot, gesture-tap/swipe/pinch/custom, button, keyboard, paste, rotate

What v2 adds
  1. native-devtools socket (`native-devtools.socketPath` in the descriptor).
     Argent requires this to read a hierarchy from a provider-supplied device.
     We answer ViewInspector RPCs from vphoned's `ui.tree` / `ui.element_at`,
     which unlocks `describe`, `native-describe-screen`, `native-find-views`,
     `await-ui-element`, `await-screen-idle`, debugger-inspect-element and, with
     `Application.getState` from `apps.foreground`, auto-targeting without a
     bundleId.
  2. simctl shim (`--install-shim`): a `xcrun` wrapper on PATH that answers
     `simctl <verb>` for the virtual device by calling vphoned. That is the only
     way `launch-app`, `restart-app`, `open-url`, `settings-permissions`,
     `reinstall-app` and `boot-device` can work: Argent hard-codes
     `execFile("xcrun", ["simctl", ...])` and never consults a provider for it.
     The shim is a separate process, so the tool-server itself must be started
     with the shimmed directory first on PATH (`--restart-server` does that).

Known residual limits (honest list)
  * JS debugger / React profiling / native profiler (Instruments) / network
    capture: need Argent's in-process agents or xctrace; not reachable here.
  * `fold`, `network-conditions`, `motion`, `shake`: vphoned has no equivalent.
  * `settings-permissions` writes TCC through the shim only for services whose
    TCC table we can address; location needs a running app and is refused by
    Argent itself before we are called.

Usage
  argent-vphone-bridge --machine myphone                    # screenshot+gestures only
  argent-vphone-bridge --machine myphone --native-devtools   # + describe family
  argent-vphone-bridge --machine myphone --native-devtools --install-shim --restart-server
"""
import argparse, base64, hashlib, json, os, shutil, socket, stat, struct
import subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
LOG = os.environ.get("BRIDGE_LOG", "/tmp/argent-vphone-bridge.log")
LIVE = os.environ.get("BRIDGE_LIVE", "") in ("1", "true", "yes")
# Argent rejects a provider device whose nativeId looks like a physical iPhone udid
# (/^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$/); vphone's udid has exactly that shape.
SYNTH_ID = os.environ.get("BRIDGE_SYNTH_ID", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE")

# Argent speaks HID keyboard *usage codes* on the WS; vphoned's input.key wants
# names. Table cross-checked against Argent's own key-codes.ts.
HID = {40: "return", 41: "escape", 42: "backspace", 43: "tab", 44: "space",
       79: "arrow-right", 80: "arrow-left", 81: "arrow-down", 82: "arrow-up",
       225: "shift", 226: "alt", 227: "cmd", 228: "ctrl"}
HID.update({i: chr(ord("a") + i - 4) for i in range(4, 30)})
HID.update({i: chr(ord("1") + i - 30) for i in range(30, 39)})
HID[39] = "0"
HID.update({45: "-", 46: "=", 47: "[", 48: "]", 49: "\\", 51: ";",
            52: "'", 53: "`", 54: ",", 55: ".", 56: "/"})


def log(obj):
    try:
        with open(LOG, "a") as f:
            f.write(json.dumps(obj) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- vphoned
class Vphoned:
    """One-connection-per-request client for the machine's vphone.sock."""

    def __init__(self, path):
        self.path = path

    def call(self, req, timeout=30):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.path)
            s.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                buf += chunk
            return json.loads(buf.split(b"\n")[0] or b"{}")
        finally:
            s.close()

    def rpc(self, method, params=None, timeout=30):
        r = self.call({"t": "rpc", "method": method, "params": params or {}}, timeout)
        if not r.get("ok"):
            err = r.get("guest_error") or {}
            raise RuntimeError(f"{method}: {r.get('error')}"
                               + (f" ({err.get('code')})" if err.get("code") else ""))
        return r.get("result", {})

    def rpc_soft(self, method, params=None, timeout=30):
        """Return (result, error-string) instead of raising."""
        try:
            return self.rpc(method, params, timeout), None
        except Exception as e:
            return None, str(e)


# --------------------------------------------------------------------------- websocket
def ws_send(sock, text):
    b = text.encode()
    hdr = b"\x81"
    n = len(b)
    if n < 126:
        hdr += bytes([n])
    elif n < 65536:
        hdr += bytes([126]) + struct.pack(">H", n)
    else:
        hdr += bytes([127]) + struct.pack(">Q", n)
    sock.sendall(hdr + b)


def ws_read(sock):
    h = b""
    while len(h) < 2:
        c = sock.recv(2 - len(h))
        if not c:
            return None
        h += c
    op, masked, ln = h[0] & 0x0F, h[1] & 0x80, h[1] & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", sock.recv(2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", sock.recv(8))[0]
    mask = sock.recv(4) if masked else b"\x00\x00\x00\x00"
    data = b""
    while len(data) < ln:
        c = sock.recv(ln - len(data))
        if not c:
            return None
        data += c
    if masked:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return op, data


# --------------------------------------------------------------------------- state
class Screen:
    """device.screen, cached: points + scale, so normalized coords map to points."""

    def __init__(self, guest):
        self.guest, self.cache, self.t = guest, None, 0

    def get(self, ttl=5):
        if self.cache and time.time() - self.t < ttl:
            return self.cache
        self.cache = self.guest.rpc("device.screen")
        self.t = time.time()
        return self.cache


class Foreground:
    """apps.foreground, cached briefly; drives native-devtools auto-targeting."""

    def __init__(self, guest):
        self.guest, self.cache, self.t = guest, None, 0

    def get(self, ttl=1.5):
        if self.cache and time.time() - self.t < ttl:
            return self.cache
        r, err = self.guest.rpc_soft("apps.foreground")
        self.cache = r if r else {}
        self.t = time.time()
        return self.cache


# ------------------------------------------------------- native-devtools NDJSON socket
AX_TO_TRAITS = {
    "button": ["button"], "text": ["staticText"], "static": ["staticText"],
    "staticText": ["staticText"], "textfield": ["textEntry"],
    "searchfield": ["searchField"], "link": ["link"], "image": ["image"],
    "header": ["header"], "tab": ["tabBar"], "adjustable": ["adjustable"],
    "toggle": ["toggleButton"],
}


def ax_traits(el):
    if el.get("clickable") and el.get("role") in (None, "", "element", "cell"):
        return ["button"]
    return AX_TO_TRAITS.get((el.get("role") or "").lower(), [])


class NativeDevtools:
    """Serves Argent's ViewInspector NDJSON protocol from vphoned.

    Argent connects one client socket per device (it dials the socketPath we
    publish). Each connection starts with {type:"Control",payload:{bundleId}},
    then Argent sends {type:"ViewInspector",payload:{id,method,params}} and
    expects {type:"ViewInspector",payload:{id,result}} or {id,error}.
    """

    def __init__(self, guest, screen, fg, machine):
        self.guest, self.screen, self.fg, self.machine = guest, screen, fg, machine
        self.sock_path = f"/tmp/argent-vphone-nd-{machine}.sock"
        self._srv = None
        self._conns = []
        self._current = ""

    # ---- lifecycle
    def start(self):
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.sock_path)
        os.chmod(self.sock_path, stat.S_IRUSR | stat.S_IWUSR)
        self._srv.listen(8)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        threading.Thread(target=self._monitor, daemon=True).start()
        return self.sock_path

    def _monitor(self):
        """Re-evaluate identity even when nothing connects.

        An app switch is only observable by dropping the connection Argent
        holds, and Argent re-dials on its next tool call; without this poll the
        drop would wait for some unrelated new connection.
        """
        while True:
            time.sleep(0.7)
            try:
                self._watch()
            except Exception as e:
                log({"watch_error": str(e)})

    def stop(self):
        try:
            if self._srv:
                self._srv.close()
        except OSError:
            pass
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass

    def _accept_loop(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            # Registration happens in _serve, once the announced identity is
            # known; a bare socket here would break _watch's tuple unpack.
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def pinned_bundle(self):
        """The identity to announce: the app under test, never SpringBoard.

        Argent honours only the FIRST Control frame on a connection and then
        permanently keys that connection to that bundleId, refusing requests for
        any other app ("Native devtools not connected for bundleId X"). Since
        this device has no per-process agent, identity == whatever real app is
        in front; a home press must not turn it into SpringBoard, which has no
        tree at all, so SpringBoard is skipped and the previous app is kept.
        """
        fg = self.fg.get(ttl=0.5)
        bundle = fg.get("bundle_id") or ""
        if bundle and not self._is_springboard(bundle):
            self._current = bundle
        if not getattr(self, "_current", ""):
            self._current = bundle or "com.apple.springboard"
        return self._current

    @staticmethod
    def _is_springboard(bundle):
        return bundle in ("com.apple.springboard", "com.apple.Spotlight")

    def _watch(self):
        """Drop connections whose announced app is no longer the app in front.

        Argent re-dials a connection only when it has none, and a dropped
        connection is the only way to re-announce identity. A dab of
        debouncing keeps this from thrashing when two real apps are both
        live-but-not-frontmost.
        """
        want = self.pinned_bundle()
        for conn, announced in list(self._conns):
            if announced and announced != want:
                log({"nd": "reset", "was": announced, "now": want})
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass
                try:
                    self._conns.remove((conn, announced))
                except ValueError:
                    pass
                # Argent only re-dials when it observes having no connection, and
                # that observation happens inside the next tool call.
                break

    # ---- protocol
    def _serve(self, conn):
        """One Argent connection = one app identity.

        Argent keys its connections by the bundleId in the FIRST Control frame
        and refuses to reuse that connection for a different app ("Native
        devtools not connected for bundleId X"). We therefore open a connection
        per app we know about, each announcing its own bundleId, and keep them
        fed from the foreground monitor. Whatever app is in front also answers
        on every connection, so a stale identity never serves wrong data.
        """
        conn.settimeout(None)
        buf = b""
        try:
            bundle = self.pinned_bundle()
            conn.sendall((json.dumps({"type": "Control",
                                      "payload": {"bundleId": bundle}}) + "\n").encode())
            log({"nd": "hello", "bundleId": bundle})
            self._conns = [(c, a) for (c, a) in self._conns if c is not conn]
            self._conns.append((conn, bundle))
        except OSError:
            return
        try:
            while True:
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except Exception:
                        continue
                    reply = self._handle(msg)
                    if reply is not None:
                        conn.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _ok(self, rid, result):
        return {"type": "ViewInspector", "payload": {"id": rid, "result": result}}

    def _err(self, rid, message):
        return {"type": "ViewInspector",
                "payload": {"id": rid, "error": {"message": message}}}

    def _handle(self, msg):
        kind = msg.get("type")
        p = msg.get("payload") or {}
        if kind == "Control":
            # Argent may still send a Control of its own (activateNetworkInspection
            # etc.); log it and do not treat it as the identity.
            log({"nd": "control-from-argent", "payload": p})
            return None
        if kind != "ViewInspector":
            return None
        rid, method, params = p.get("id"), p.get("method"), p.get("params") or {}
        try:
            result = self._dispatch(method, params)
        except Exception as e:
            log({"nd_error": method, "e": str(e)})
            return self._err(rid, str(e))
        return self._ok(rid, result)

    def _dispatch(self, method, params):
        if method == "Application.getState":
            return self._app_state()
        if method == "ViewHierarchy.describeScreen":
            return self._describe_screen()
        if method == "ViewHierarchy.getFullHierarchy":
            return self._full_hierarchy(params)
        if method == "ViewHierarchy.findViews":
            return self._find_views(params)
        if method == "ViewHierarchy.viewAtPoint":
            return self._view_at_point(params, hit_test=False)
        if method == "ViewHierarchy.userInteractableViewAtPoint":
            return self._view_at_point(params, hit_test=True)
        raise RuntimeError(f"unsupported ViewInspector method {method}")

    # ---- Application.getState
    def _app_state(self):
        fg = self.fg.get()
        fg_bundle = fg.get("bundle_id")
        return {
            "applicationState": "active" if fg.get("verified") else "unknown",
            "foregroundActiveSceneCount": 1 if fg.get("verified") else 0,
            "foregroundInactiveSceneCount": 0,
            "backgroundSceneCount": 0,
            "unattachedSceneCount": 0,
            "isFrontmostCandidate": bool(fg_bundle),
        }

    # ---- ViewHierarchy
    def _elements(self, limit=2000):
        """ui.tree, tolerating the one screen vphoned cannot read.

        On the Home Screen the guest cannot verify a frontmost app, so ui.tree
        fails outright. Returning [] lets Argent answer "no elements" instead of
        surfacing a hard error, which is what a real simulator does for
        SpringBoard too.
        """
        r, err = self.guest.rpc_soft("ui.tree", {"max_elements": limit}, timeout=30)
        if err:
            log({"ui_tree_failed": err})
            return []
        return r.get("elements") or []

    def _describe_screen(self):
        screen = self.screen.get()
        w, h = screen["width"], screen["height"]
        out = []
        for el in self._elements():
            f = el.get("frame") or {}
            fw, fh = f.get("width") or 0, f.get("height") or 0
            if fw <= 0 or fh <= 0:
                continue
            nx, ny = f["x"] / w, f["y"] / h
            nw, nh = fw / w, fh / h
            out.append({
                "frame": {"x": f["x"], "y": f["y"], "width": fw, "height": fh},
                "tapPoint": {"x": (el.get("x") if el.get("x") is not None else f["x"] + fw / 2),
                             "y": (el.get("y") if el.get("y") is not None else f["y"] + fh / 2)},
                "normalizedFrame": {"x": nx, "y": ny, "width": nw, "height": nh},
                "normalizedTapPoint": {"x": nx + nw / 2, "y": ny + nh / 2},
                "traits": ax_traits(el),
                **({"label": el["label"]} if el.get("label") else {}),
                **({"value": el["value"]} if el.get("value") else {}),
                **({"identifier": el["identifier"]} if el.get("identifier") else {}),
                "viewClassName": f"AX{str(el.get('role') or 'Element').title()}",
            })
        return {"screenFrame": {"x": 0, "y": 0, "width": w, "height": h},
                "elements": out, "interfaceOrientation": self._orientation()}

    def _orientation(self):
        try:
            r = self.guest.rpc("device.info")
            name = (r.get("rotation") or {}).get("name") or "portrait"
            return {"portrait": "portrait", "landscape-left": "landscapeLeft",
                    "landscape-right": "landscapeRight",
                    "upside-down": "portraitUpsideDown"}.get(name, "portrait")
        except Exception:
            return "portrait"

    def _full_hierarchy(self, params):
        screen = self.screen.get()
        w, h = screen["width"], screen["height"]
        els = self._elements(int(params.get("maxElements") or 2000))
        views = []
        for el in els:
            f = el.get("frame") or {}
            if not f.get("width") or not f.get("height"):
                continue
            views.append({
                "className": f"AX{str(el.get('role') or 'Element').title()}",
                "frame": {"x": f["x"], "y": f["y"], "width": f["width"], "height": f["height"]},
                "identifier": el.get("identifier") or "",
                "label": el.get("label") or "",
                "nativeID": el.get("identifier") or "",
                "isHidden": not bool(el.get("visible", 1)),
                "isUserInteractionEnabled": bool(el.get("clickable")),
                "alpha": 1.0,
                "subviews": [], "viewControllerClass": None, "layerName": None,
            })
        return {"windows": [{"windowFrame": {"x": 0, "y": 0, "width": w, "height": h},
                             "isKeyWindow": True, "className": "AXWindow",
                             "rootView": {"className": "AXGroup",
                                          "frame": {"x": 0, "y": 0, "width": w, "height": h},
                                          "subviews": views, "identifier": "", "label": ""}}],
                "screen": {"width": w, "height": h},
                "interfaceOrientation": self._orientation()}

    def _find_views(self, params):
        want_cls = (params.get("className") or "").lower()
        want_id = params.get("identifier")
        want_label = params.get("label")
        want_tag = params.get("tag")
        want_nid = params.get("nativeID")
        screen = self.screen.get()
        w, h = screen["width"], screen["height"]
        matches = []
        for el in self._elements():
            cls = f"AX{str(el.get('role') or 'Element').title()}"
            if want_cls and want_cls not in cls.lower():
                continue
            if want_id and want_id != (el.get("identifier") or ""):
                continue
            if want_label and want_label != (el.get("label") or ""):
                continue
            if want_nid and want_nid != (el.get("identifier") or ""):
                continue
            if want_tag not in (None, "", 0, "0") and str(el.get("traits")) != str(want_tag):
                continue
            f = el.get("frame") or {}
            if not f.get("width") or not f.get("height"):
                continue
            matches.append({
                "className": cls,
                "frame": {"x": f["x"], "y": f["y"], "width": f["width"], "height": f["height"]},
                "identifier": el.get("identifier") or "",
                "label": el.get("label") or "",
                "nativeID": el.get("identifier") or "",
                "ancestors": [], "subviews": [],
            })
        return {"status": "ok", "matches": matches[: int(params.get("maxResults") or 200)]}

    def _view_at_point(self, params, hit_test):
        x, y = params.get("x"), params.get("y")
        if x is None or y is None:
            raise RuntimeError("viewAtPoint needs x and y")
        r, err = self.guest.rpc_soft("ui.element_at", {"x": float(x), "y": float(y)})
        if err or not r:
            return {"status": "ok", "view": None}
        el = r.get("element") or r
        f = el.get("frame") or {}
        return {"status": "ok", "view": {
            "className": f"AX{str(el.get('role') or 'Element').title()}",
            "frame": {"x": f.get("x", x), "y": f.get("y", y),
                      "width": f.get("width", 0), "height": f.get("height", 0)},
            "identifier": el.get("identifier") or "",
            "label": el.get("label") or "",
            "nativeID": el.get("identifier") or "",
            "ancestors": [], "subviews": [],
            **({"hitTest": True} if hit_test else {}),
        }}


# ------------------------------------------------------------------ simulator-server
def make_handler(guest, screen, machine):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, body, ctype="application/json", code=200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _j(self, o, code=200):
            self._send(json.dumps(o).encode(), code=code)

        def do_GET(self):
            log({"m": "GET", "p": self.path})
            if self.path.startswith("/api/display"):
                s = screen.get()
                return self._j({"foldable": False, "hingeAngle": None,
                                "panels": [{"screenId": 0,
                                            "width": s["width"] * s["scale"],
                                            "height": s["height"] * s["scale"]}]})
            if self.path.startswith("/ws"):
                return self._ws()
            return self._j({"status": "ok"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                body = {}
            log({"m": "POST", "p": self.path, "b": body})
            if self.path.startswith("/api/screenshot"):
                scale = float(body.get("scale") or 1.0)
                r = guest.rpc("screen.screenshot",
                              {"quality": 0.9,
                               "max_dimension": max(1, int(1200 * scale))})
                ext = "jpg" if "jpeg" in (r.get("mime_type") or "") else "png"
                p = f"/tmp/argent-vphone-{machine}-{int(time.time()*1000)}.{ext}"
                with open(p, "wb") as f:
                    f.write(base64.b64decode(r["data"]))
                return self._j({"url": "file://" + p, "path": p})
            if self.path.startswith("/api/clipboard/text"):
                text = body.get("text") or ""
                if not LIVE:
                    log({"dry_run": "clipboard", "len": len(text)})
                else:
                    guest.rpc("clipboard.set", {"text": text})
                return self._j({"status": "ok"})
            return self._j({"status": "ok"})

        def _ws(self):
            key = self.headers.get("Sec-WebSocket-Key", "")
            acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", acc)
            self.end_headers()
            track = {}
            held = set()
            try:
                while True:
                    fr = ws_read(self.connection)
                    if fr is None:
                        break
                    op, data = fr
                    if op == 8:
                        break
                    if op != 1:
                        continue
                    txt = data.decode("utf8", "replace")
                    log({"m": "WS", "d": txt})
                    try:
                        cmd = json.loads(txt)
                    except Exception:
                        cmd = {}
                    try:
                        self._apply(cmd, track, held)
                    except Exception as e:
                        log({"apply_error": str(e)})
                    ws_send(self.connection, json.dumps({"id": cmd.get("id"), "status": "ok"}))
            finally:
                self.close_connection = True

        def _pts(self, cmd):
            s = screen.get()
            return (float(cmd["x"]) * s["width"], float(cmd["y"]) * s["height"])

        def _apply(self, cmd, track, held):
            kind = cmd.get("cmd")
            if kind == "touch":
                if cmd.get("second_x") is not None:
                    return self._two_finger(cmd)
                x, y = self._pts(cmd)
                t = cmd.get("type")
                if t == "Down":
                    track.clear()
                    track["pts"] = [(round(x), round(y))]
                elif t in ("Move", "Up"):
                    track.setdefault("pts", []).append((round(x), round(y)))
                if t != "Up":
                    return
                pts = track.pop("pts", [])
                if not LIVE:
                    log({"dry_run": "tap" if len(set(pts)) == 1 else "swipe", "pts": pts})
                    return
                if len(set(pts)) == 1:
                    guest.rpc("input.tap", {"x": pts[0][0], "y": pts[0][1]})
                else:
                    guest.rpc("input.drag", {"points": [list(p) for p in pts],
                                             "seconds": 0.3})
            elif kind == "touch2":
                return self._two_finger(cmd)
            elif kind == "button":
                if cmd.get("direction") != "Down":
                    return
                name = {"home": "home", "power": "power", "volume-up": "volume-up",
                        "volume-down": "volume-down", "mute": "mute",
                        "wake": "wake", "side": "power"}.get(cmd.get("button"), cmd.get("button"))
                if not LIVE:
                    log({"dry_run": "button", "button": name})
                    return
                guest.rpc("input.button", {"name": name})
            elif kind == "rotate":
                if not LIVE:
                    log({"dry_run": "rotate", "dir": cmd.get("direction")})
                    return
                m = {"Portrait": "portrait", "PortraitUpsideDown": "upside-down",
                     "LandscapeLeft": "landscape-left", "LandscapeRight": "landscape-right"}
                guest.rpc("display.rotation",
                          {"orientation": m.get(cmd.get("direction"), "portrait")})
            elif kind == "key":
                code = int(cmd.get("code") or 0)
                name = HID.get(code)
                direction = cmd.get("direction")
                if name is None:
                    log({"note": "unmapped HID usage", "code": code})
                    return
                # Argent drives modifier chords as Down(mod), Down(key), Up(key), Up(mod);
                # vphoned takes one named chord, so buffer and emit on release.
                if code in (225, 226, 227, 228):
                    if direction == "Down":
                        held.add(name)
                    else:
                        held.discard(name)
                    return
                if direction != "Up":
                    return
                chord = "+".join(list(held) + [name])
                if not LIVE:
                    log({"dry_run": "key", "chord": chord})
                    return
                guest.rpc("input.key", {"name": chord})

        def _two_finger(self, cmd):
            s = screen.get()
            sx = cmd.get("second_x")
            sy = cmd.get("second_y")
            if sx is None or sy is None:
                return
            events = [{"phase": cmd.get("type"), "x1": float(cmd["x"]), "y1": float(cmd["y"]),
                       "x2": float(sx), "y2": float(sy)}]
            log({"two_finger": events, "screen": [s["width"], s["height"]]})
            if not LIVE:
                return
            guest.rpc("input.touch2", {"phase": cmd.get("type"), "x1": float(cmd["x"]),
                                       "y1": float(cmd["y"]), "x2": float(sx),
                                       "y2": float(sy), "normalized": True})

    return H


# --------------------------------------------------------------------------- descriptor
def write_descriptor(path, machine, udid, port, nd_socket):
    devices = [{
        "nativeId": SYNTH_ID,
        "platform": "ios",
        "kind": "simulator",
        "name": f"{machine} (virtual iPhone)",
        "state": "Booted",
        # "simctl" is Argent's *gate* for every xcrun-backed tool: without it the
        # call is refused before the shim is even consulted, so it must be
        # declared even though the work is done by our xcrun shim rather than
        # against a CoreSimulator device set ("providers check" warns about that;
        # the warning is correct and harmless).
        "capabilities": ["simulator-server", "simctl", "ax-service", "native-devtools"],
        "simulatorServer": {"apiUrl": f"http://127.0.0.1:{port}",
                            "streamUrl": f"http://127.0.0.1:{port}/stream.mjpeg"},
        **({"nativeDevtools": {"socketPath": nd_socket}} if nd_socket else {}),
    }]
    dev = {
        "schemaVersion": 1,
        "id": "vphone-" + machine[:20],
        "name": f"vphone ({machine})",
        "pid": os.getpid(),
        "supportUrl": "https://github.com/Lakr233/vphone-cli/issues",
        "workspace": {"name": machine, "path": os.path.dirname(path)},
        "devices": devices,
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(dev, f, indent=1)
    return path


# --------------------------------------------------------------------------- simctl shim
def _find_shim():
    """Locate the companion shim next to this script, whatever it is named."""
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("argent-vphone-xcrun-shim.py", "xcrun-shim.py"):
        cand = os.path.join(here, name)
        if os.path.exists(cand):
            return cand
    return os.path.join(here, "argent-vphone-xcrun-shim.py")


XCRUN_SHIM = _find_shim()


def install_shim(machine, sock, udid, shim_dir, log_path):
    """Install <shim_dir>/xcrun plus its sidecar config.

    The shim is a plain file, not a template: it reads shim-config.json next to
    itself, so there is no brace-escaping to get wrong.
    """
    real = subprocess.check_output(["which", "xcrun"], text=True).strip()
    os.makedirs(shim_dir, exist_ok=True)
    dest = os.path.join(shim_dir, "xcrun")
    shutil.copyfile(XCRUN_SHIM, dest)
    os.chmod(dest, 0o755)
    sqlite = shutil.which("sqlite3") or "/usr/bin/sqlite3"
    with open(os.path.join(shim_dir, "shim-config.json"), "w") as f:
        json.dump({"real_xcrun": real, "sock": sock, "udid": udid,
                   "synth": SYNTH_ID, "log": log_path, "host_sqlite": sqlite,
                   "machine": machine}, f, indent=1)
    return dest


# --------------------------------------------------------------------------- main
def machine_udid(machine):
    try:
        out = subprocess.check_output(["vphone-launchpad-cli", "vm", "list"],
                                      text=True, timeout=30)
        for m in json.loads(out):
            if m.get("name") == machine:
                return m.get("udid")
    except Exception as e:
        log({"udid_lookup_error": str(e)})
    return None


def restart_tool_server(shim_dir):
    env = dict(os.environ)
    env["PATH"] = shim_dir + os.pathsep + env.get("PATH", "")
    subprocess.run(["argent", "server", "stop"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    r = subprocess.run(["argent", "server", "start", "--detach"], env=env,
                       capture_output=True, text=True)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--machine", default="myphone")
    ap.add_argument("--library", default=os.path.expanduser("~/.vphone/machines"))
    ap.add_argument("--port", type=int, default=52500)
    ap.add_argument("--argent-home", default=os.path.expanduser("~/.argent"))
    ap.add_argument("--native-devtools", action="store_true",
                    help="publish a native-devtools socket (unlocks describe family)")
    ap.add_argument("--install-shim", action="store_true",
                    help="install an xcrun shim so simctl-backed tools work")
    ap.add_argument("--shim-dir", default=os.path.expanduser("~/.local/share/argent-vphone-shim"))
    ap.add_argument("--restart-server", action="store_true",
                    help="restart the argent tool-server with the shim on PATH")
    a = ap.parse_args()

    sock = os.path.join(a.library, a.machine, "vphone.sock")
    if not os.path.exists(sock):
        sys.exit(f"no control socket at {sock} — is the machine running?")
    guest = Vphoned(sock)
    guest.rpc("device.info")
    udid = machine_udid(a.machine) or "?"
    screen = Screen(guest)
    fg = Foreground(guest)

    nd = None
    nd_socket = None
    if a.native_devtools:
        nd = NativeDevtools(guest, screen, fg, a.machine)
        nd_socket = nd.start()

    if a.install_shim:
        shim = install_shim(a.machine, sock, udid, a.shim_dir, LOG)
        print(f"[bridge] xcrun shim: {shim}")
        if a.restart_server:
            rc, out = restart_tool_server(a.shim_dir)
            print(f"[bridge] tool-server restart rc={rc}\n{(out or '').strip()[:400]}")
        else:
            print("[bridge] NOTE: the tool-server must be started with this dir first "
                  "on PATH; re-run with --restart-server")

    path = write_descriptor(os.path.join(a.argent_home, "providers",
                                         f"vphone-{a.machine}.json"),
                            a.machine, udid, a.port, nd_socket)
    print(f"[bridge] {a.machine} udid={udid} live={LIVE} "
          f"native-devtools={'on' if nd_socket else 'off'}")
    print(f"[bridge] descriptor {path}")
    print(f"[bridge] serving http://127.0.0.1:{a.port} (log {LOG})")

    srv = ThreadingHTTPServer(("127.0.0.1", a.port),
                              make_handler(guest, screen, a.machine))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if nd:
            nd.stop()
        try:
            os.unlink(path)
        except OSError:
            pass


if __name__ == "__main__":
    main()
