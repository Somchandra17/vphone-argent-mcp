#!/usr/bin/env python3
"""Tiny vphone.sock RPC helper — byte-loops until the JSON line parses, because
replies in the 8-16 KiB band can be lost when read once.

Usage:
    python3 vp.py <method> ['<json params>'] [--machine NAME]

The socket is $VPHONE_SOCK if set, else ~/.vphone/machines/<machine>/vphone.sock.
"""
import argparse
import json
import os
import socket
import sys


def sock_path(machine):
    if os.environ.get("VPHONE_SOCK"):
        return os.environ["VPHONE_SOCK"]
    return os.path.expanduser(f"~/.vphone/machines/{machine}/vphone.sock")


def rpc(path, method, params=None):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60)
    s.connect(path)
    s.sendall((json.dumps({"t": "rpc", "method": method,
                           "params": params or {}}) + "\n").encode())
    buf = b""
    try:
        while True:
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
            try:
                return json.loads(buf.split(b"\n")[0])
            except Exception:
                continue
    finally:
        s.close()
    return json.loads(buf.split(b"\n")[0])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("method")
    ap.add_argument("params", nargs="?", default="{}")
    ap.add_argument("--machine", default=os.environ.get("VPHONE_MACHINE", "myphone"))
    a = ap.parse_args()
    path = sock_path(a.machine)
    if not os.path.exists(path):
        sys.exit(f"no control socket at {path} — is the machine running?")
    print(json.dumps(rpc(path, a.method, json.loads(a.params)))[:4000])


if __name__ == "__main__":
    main()
