#!/usr/bin/env python3
"""Publish server.json to the official MCP Registry as ``org.signals-llc/onca`` (#183; owner
2026-12-15: directories credit the company, not the owner's personal GitHub — same move as
Outage.Me on 12-06, script ported from Cyber-Monitor-Intelligence).

Auth = DNS: signals-llc.org carries a TXT record ``v=MCPv1; k=ed25519; p=<public key>``;
the matching Ed25519 seed lives ONLY in SSM ``/tarantula/mcp-registry/signals-llc-ed25519``
(SecureString, shared by every org.signals-llc server). This script signs a timestamp with it
in memory, exchanges the signature for a short-lived registry token, and publishes. Nothing
secret is printed or written.

  AWS_PROFILE=my2027 .venv/bin/python scripts/publish_mcp_registry.py --check          # TXT + validate
  AWS_PROFILE=my2027 .venv/bin/python scripts/publish_mcp_registry.py                  # publish
  AWS_PROFILE=my2027 .venv/bin/python scripts/publish_mcp_registry.py --deprecate-old  # + deprecate
                                         # io.github.marcioyoshida/onca
  MCP_GITHUB_TOKEN=… .venv/bin/python scripts/publish_mcp_registry.py --deprecate-only

Deprecating the personal entry is a GitHub-authenticated call. Since 12-2026 the registry refuses
the `gh` CLI's OAuth token (gho_…); it wants a personal access token (ghp_… / github_pat_…) in
MCP_GITHUB_TOKEN, typed by the owner in their own shell. The token is never printed or stored.

Registry versions are immutable: a republish needs a new ``discovery.VERSION`` (then
``scripts/build_discovery.py``, which rewrites server.json).
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import pathlib
import subprocess
import sys
import urllib.request

REGISTRY = "https://registry.modelcontextprotocol.io/v0.1"
DOMAIN = "signals-llc.org"
SSM_KEY = "/tarantula/mcp-registry/signals-llc-ed25519"
OLD_NAME = "io.github.marcioyoshida/onca"
FILES = ("server.json",)
ROOT = pathlib.Path(__file__).resolve().parents[1]


def _call(method: str, path: str, body=None, token: str | None = None):
    req = urllib.request.Request(REGISTRY + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _key():
    import boto3
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    seed = boto3.client("ssm", region_name="us-east-1").get_parameter(
        Name=SSM_KEY, WithDecryption=True)["Parameter"]["Value"]
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed))


def txt_matches(key) -> bool:
    from cryptography.hazmat.primitives import serialization as s
    pub = base64.b64encode(key.public_key().public_bytes(s.Encoding.Raw, s.PublicFormat.Raw)).decode()
    url = f"https://cloudflare-dns.com/dns-query?name={DOMAIN}&type=TXT"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"accept": "application/dns-json"}),
                                timeout=15) as r:
        answers = [a.get("data", "") for a in json.loads(r.read()).get("Answer", [])]
    return any(f"p={pub}" in a.replace('" "', "").replace('"', "") for a in answers)


def dns_token(key) -> str:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    code, out = _call("POST", "/auth/dns", {"domain": DOMAIN, "timestamp": ts,
                                            "signed_timestamp": key.sign(ts.encode()).hex()})
    if code != 200 or "registry_token" not in out:
        sys.exit(f"DNS auth refused ({code}): {out.get('detail') or out.get('title') or out}")
    return out["registry_token"]


def deprecate_old(new_name: str) -> int:
    import os
    gh = os.environ.get("MCP_GITHUB_TOKEN") or subprocess.run(
        ["gh", "auth", "token"], capture_output=True, text=True).stdout.strip()
    c, o = _call("POST", "/auth/github-at", {"github_token": gh})
    if c != 200:
        print(f"GitHub auth refused ({c}): {str(o.get('detail') or '')[:160]}")
        return 1
    c, o = _call("PATCH", "/servers/" + urllib.request.quote(OLD_NAME, safe="") + "/status",
                 {"status": "deprecated", "statusMessage": f"Moved to {new_name} (publisher: Smart Signals)."},
                 o["registry_token"])
    print("deprecate old:", c, "" if c == 200 else o)
    return 0 if c == 200 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--deprecate-old", action="store_true")
    ap.add_argument("--deprecate-only", action="store_true",
                    help="skip publishing; only deprecate the personal entry")
    ap.add_argument("--file", action="append", choices=FILES,
                    help="publish only this file (repeatable); default: all")
    a = ap.parse_args()
    servers = [json.loads((ROOT / f).read_text()) for f in (a.file or FILES)]
    for server in servers:
        if not server["name"].startswith("org.signals-llc/"):
            sys.exit(f"{server['name']} is not in the org.signals-llc namespace")
    if a.deprecate_only:
        return deprecate_old(servers[0]["name"])
    key = _key()
    if not txt_matches(key):
        sys.exit(f"{DOMAIN} has no TXT record carrying this key's public half yet")
    print(f"TXT on {DOMAIN}: OK")
    bad = False
    for server in servers:
        code, out = _call("POST", "/validate", server)
        print("validate", server["name"], code, "" if code == 200 else out)
        bad |= code != 200
    if a.check or bad:
        return 1 if bad else 0
    token = dns_token(key)
    for server in servers:
        code, out = _call("POST", "/publish", server, token)
        print("publish:", code, out.get("server", {}).get("name") if code == 200 else out)
        if code != 200:
            return 1
    if a.deprecate_old:
        return deprecate_old(servers[0]["name"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
