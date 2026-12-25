#!/usr/bin/env python3
"""
Fetch free open-source nodes from zhuhaiuk/free-nodes, test connectivity
(Google 204 + Cloudflare real country + Gemini 200/301/302), and generate
two Android sing-box (1.12~1.14+) configs:
  1. android-google-only.json  (Home-screen Google apps + Chrome + Google suite via proxy; other apps/system browser direct)
  2. android-global.json       (Global proxy, private LAN IPs direct)
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

SOURCE_URLS = [
    "https://api.github.com/repos/zhuhaiuk/free-nodes/contents/nodes.txt",
    "https://api.github.com/repos/zhuhaiuk/free-nodes/contents/extra_nodes.txt",
]

RAW_US_URLS = ["https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/US/data.txt"]
MONOSANS_SOCKS5_URL = "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt"

BLOCKED_COUNTRIES = {"CN", "HK", "MO", "RU", "BY", "IR", "KP", "SY", "CU", "XX", ""}
MAX_WORKERS = 64
CURL_TIMEOUT = "4"
MAX_NODES_KEEP = 20

# 全量适配桌面 5 个谷歌 App（Play 商店、Chrome、Gemini、Google One、Google App）及常用谷歌全家桶与底层登录框架
# 底部系统自带浏览器、应用商店、微信等国内 App 不在此列，保持境内直连
GOOGLE_ANDROID_PACKAGES = [
    "com.android.vending",                       # Google Play Store
    "com.android.chrome",                        # Google Chrome
    "com.google.android.apps.bard",              # Gemini
    "com.google.android.apps.subscriptions.red", # Google One
    "com.google.android.googlequicksearchbox",   # Google App
    "com.google.android.youtube",                # YouTube
    "com.google.android.apps.youtube.music",     # YouTube Music
    "com.google.android.gm",                     # Gmail
    "com.google.android.apps.docs",              # Google Drive
    "com.google.android.apps.photos",            # Google Photos
    "com.google.android.gms",                    # Google Play Services
    "com.google.android.gsf",                    # Google Services Framework
    "com.google.android.gsf.login",              # Google Account Login
    "com.google.android.partnersetup",           # Google Partner Setup
    "com.google.android.backuptransport",        # Google Backup Transport
]

EXTRA_GOOGLE_DOMAINS = [
    "antigravity.google",
    "gemini.google.com",
    "aistudio.google.com",
    "generativelanguage.googleapis.com",
    "one.google.com",
]


def fetch_github_file(api_url: str) -> str:
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": "sing-box-android-updater",
            "Accept": "application/vnd.github+json",
        },
    )
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("content", "")
        if data.get("encoding") == "base64":
            return base64.b64decode(content).decode("utf-8", errors="ignore")
        return content
    except Exception as exc:
        print(f"[WARN] Failed to fetch {api_url}: {exc}", file=sys.stderr)
        return ""


def fetch_plain_text(url: str) -> str:
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except Exception as exc:
        print(f"[WARN] Failed to fetch {url}: {exc}", file=sys.stderr)
        return ""


def decode_subscription_lines(raw_text: str) -> list[str]:
    text = raw_text.strip()
    if not text:
        return []
    if "://" not in text:
        try:
            padded = text + "=" * (-len(text) % 4)
            decoded = base64.b64decode(padded).decode("utf-8", errors="ignore")
            if "://" in decoded:
                text = decoded
        except Exception:
            pass
    return [line.strip() for line in text.splitlines() if line.strip()]


def parse_proxy_uri(uri: str) -> dict | None:
    try:
        parsed = urllib.parse.urlparse(uri)
    except Exception:
        return None

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https", "socks5", "socks5h"}:
        return None

    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return None

    username = urllib.parse.unquote(parsed.username) if parsed.username else None
    password = urllib.parse.unquote(parsed.password) if parsed.password else None

    if scheme in {"socks5", "socks5h"}:
        curl_scheme = "socks5h"
        sb_type = "socks"
    else:
        curl_scheme = scheme
        sb_type = "http"

    auth = ""
    if username is not None:
        u = urllib.parse.quote(username, safe="")
        p = urllib.parse.quote(password or "", safe="")
        auth = f"{u}:{p}@"
    host_fmt = f"[{host}]" if ":" in host else host
    curl_proxy = f"{curl_scheme}://{auth}{host_fmt}:{port}"

    outbound: dict = {
        "type": sb_type,
        "server": host,
        "server_port": int(port),
    }
    if sb_type == "socks":
        outbound["version"] = "5"
    if scheme == "https":
        outbound["tls"] = {"enabled": True, "insecure": True}
    if username is not None:
        outbound["username"] = username
    if password is not None:
        outbound["password"] = password

    return {
        "key": f"{scheme}://{host}:{port}:{username or ''}",
        "curl_proxy": curl_proxy,
        "outbound": outbound,
    }


def run_curl(proxy: str, url: str, write_out: str) -> tuple[bool, str]:
    cmd = [
        "curl",
        "-sS",
        "-L",
        "--max-time",
        CURL_TIMEOUT,
        "-x",
        proxy,
        "-o",
        "/dev/null" if write_out != "BODY" else "-",
    ]
    if write_out != "BODY":
        cmd.extend(["-w", write_out])
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        if proc.returncode != 0:
            return False, ""
        return True, proc.stdout.strip()
    except Exception:
        return False, ""


def test_node(node: dict) -> dict | None:
    proxy = node["curl_proxy"]

    # 1. Google generate_204 + 真实延迟
    ok, out = run_curl(proxy, "https://www.google.com/generate_204", "%{http_code} %{time_total}")
    if not ok:
        return None
    parts = out.split()
    if len(parts) != 2 or parts[0] != "204":
        return None
    try:
        latency_ms = int(float(parts[1]) * 1000)
    except ValueError:
        return None

    # 2. Cloudflare trace 核实真实出口国
    ok, body = run_curl(proxy, "https://www.cloudflare.com/cdn-cgi/trace", "BODY")
    if not ok:
        return None
    match = re.search(r"^loc=([A-Z]{2})\s*$", body, re.MULTILINE)
    country = match.group(1) if match else ""
    if country in BLOCKED_COUNTRIES:
        return None

    # 3. Gemini 连通性验证
    ok, code = run_curl(proxy, "https://gemini.google.com/", "%{http_code}")
    if not ok or code not in {"200", "301", "302"}:
        return None

    return {
        "country": country,
        "latency_ms": latency_ms,
        "outbound": node["outbound"],
    }


def prepare_outbounds(valid_nodes: list[dict]) -> tuple[list[dict], list[str]]:
    valid_nodes.sort(key=lambda item: item["latency_ms"])
    kept = valid_nodes[:MAX_NODES_KEEP]

    country_counters: dict[str, int] = {}
    node_outbounds: list[dict] = []
    all_tags: list[str] = []
    us_tags: list[str] = []

    for item in kept:
        cc = item["country"]
        country_counters[cc] = country_counters.get(cc, 0) + 1
        tag = f"auto-{cc}-{country_counters[cc]:02d}"
        ob = dict(item["outbound"])
        ob["tag"] = tag
        node_outbounds.append(ob)
        all_tags.append(tag)
        if cc == "US":
            us_tags.append(tag)

    select_outbounds = ["auto", "auto-US"] + all_tags if us_tags else ["auto"] + all_tags
    extra_groups = [{"type": "urltest", "tag": "auto-US", "outbounds": us_tags, "url": "https://www.gstatic.com/generate_204", "interval": "5m", "tolerance": 200, "idle_timeout": "30m"}] if us_tags else []

    outbounds = [
        {
            "type": "selector",
            "tag": "select",
            "outbounds": select_outbounds,
            "default": "auto",
        },
        {
            "type": "urltest",
            "tag": "auto",
            "outbounds": all_tags,
            "url": "https://www.gstatic.com/generate_204",
            "interval": "5m",
            "tolerance": 200,
            "idle_timeout": "30m",
        },
        {
            "type": "direct",
            "tag": "direct",
        },
        *extra_groups,
        *node_outbounds,
    ]
    return outbounds, all_tags


def build_google_only_config(outbounds: list[dict], pages_base_url: str) -> dict:
    base = pages_base_url.rstrip("/")
    return {
        "log": {
            "level": "warn",
            "timestamp": True,
        },
        "dns": {
            "servers": [
                {
                    "type": "udp",
                    "tag": "local-dns",
                    "server": "223.5.5.5",
                },
                {
                    "type": "https",
                    "tag": "remote-dns",
                    "server": "1.1.1.1",
                    "detour": "select",
                },
            ],
            "rules": [
                {
                    "package_name": GOOGLE_ANDROID_PACKAGES,
                    "server": "remote-dns",
                },
                {
                    "rule_set": [
                        "geosite-google",
                        "geosite-youtube",
                        "geosite-google-gemini",
                    ],
                    "server": "remote-dns",
                },
                {
                    "domain_suffix": EXTRA_GOOGLE_DOMAINS,
                    "server": "remote-dns",
                },
            ],
            "final": "local-dns",
            "strategy": "ipv4_only",
        },
        "inbounds": [
            {
                "type": "tun",
                "tag": "tun-in",
                "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
                "auto_route": True,
                "strict_route": True,
                "stack": "system",
            }
        ],
        "outbounds": outbounds,
        "route": {
            "default_domain_resolver": "local-dns",
            "auto_detect_interface": True,
            "final": "direct",
            "rule_set": [
                {
                    "tag": "geosite-google",
                    "type": "remote",
                    "format": "binary",
                    "url": f"{base}/rules/geosite-google.srs",
                    "update_interval": "7d",
                },
                {
                    "tag": "geosite-youtube",
                    "type": "remote",
                    "format": "binary",
                    "url": f"{base}/rules/geosite-youtube.srs",
                    "update_interval": "7d",
                },
                {
                    "tag": "geosite-google-gemini",
                    "type": "remote",
                    "format": "binary",
                    "url": f"{base}/rules/geosite-google-gemini.srs",
                    "update_interval": "7d",
                },
            ],
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "outbound": "direct"},
                {"ip_version": 6, "package_name": GOOGLE_ANDROID_PACKAGES, "action": "reject"},
                {"ip_version": 6, "rule_set": ["geosite-google", "geosite-youtube", "geosite-google-gemini"], "action": "reject"},
                {
                    "network": "udp",
                    "port": 443,
                    "rule_set": [
                        "geosite-google",
                        "geosite-youtube",
                        "geosite-google-gemini",
                    ],
                    "action": "reject",
                },
                {
                    "network": "udp",
                    "port": 443,
                    "package_name": GOOGLE_ANDROID_PACKAGES,
                    "action": "reject",
                },
                {
                    "rule_set": [
                        "geosite-google",
                        "geosite-youtube",
                        "geosite-google-gemini",
                    ],
                    "outbound": "select",
                },
                {
                    "domain_suffix": EXTRA_GOOGLE_DOMAINS,
                    "outbound": "select",
                },
                {
                    "package_name": GOOGLE_ANDROID_PACKAGES,
                    "outbound": "select",
                },
            ],
        },
        "experimental": {
            "cache_file": {
                "enabled": True,
            }
        },
    }


def build_global_config(outbounds: list[dict]) -> dict:
    return {
        "log": {
            "level": "warn",
            "timestamp": True,
        },
        "dns": {
            "servers": [
                {
                    "type": "udp",
                    "tag": "local-dns",
                    "server": "223.5.5.5",
                },
                {
                    "type": "https",
                    "tag": "remote-dns",
                    "server": "1.1.1.1",
                    "detour": "select",
                },
            ],
            "final": "remote-dns",
            "strategy": "ipv4_only",
        },
        "inbounds": [
            {
                "type": "tun",
                "tag": "tun-in",
                "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
                "auto_route": True,
                "strict_route": True,
                "stack": "system",
            }
        ],
        "outbounds": outbounds,
        "route": {
            "default_domain_resolver": "local-dns",
            "auto_detect_interface": True,
            "final": "select",
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "outbound": "direct"},
                {"ip_version": 6, "action": "reject"},
                {"network": "udp", "port": 443, "action": "reject"},
            ],
        },
        "experimental": {
            "cache_file": {
                "enabled": True,
            }
        },
    }


def main() -> int:
    pages_base_url = os.environ.get("PAGES_BASE_URL", "").strip()
    if not pages_base_url:
        print("[ERROR] PAGES_BASE_URL env var is required.", file=sys.stderr)
        return 1

    out_dir = Path(os.environ.get("OUTPUT_DIR", "dist"))
    out_dir.mkdir(parents=True, exist_ok=True)

    candidates: dict[str, dict] = {}
    for url in SOURCE_URLS:
        raw = fetch_github_file(url)
        for line in decode_subscription_lines(raw):
            parsed = parse_proxy_uri(line)
            if parsed:
                candidates[parsed["key"]] = parsed

    for url in RAW_US_URLS:
        raw = fetch_plain_text(url)
        for line in [line for line in decode_subscription_lines(raw) if not line.lower().startswith("socks4://")][:500]:
            parsed = parse_proxy_uri(line)
            if parsed:
                candidates[parsed["key"]] = parsed
    monosans_raw = fetch_plain_text(MONOSANS_SOCKS5_URL)
    for line in decode_subscription_lines(monosans_raw)[:150]:
        uri = line if "://" in line else f"socks5://{line}"
        parsed = parse_proxy_uri(uri)
        if parsed:
            candidates[parsed["key"]] = parsed  
    print(f"[INFO] Parsed {len(candidates)} HTTP/SOCKS candidates. Testing...")
    if not candidates:
        print("[ERROR] No candidate nodes found. Keeping previous config.", file=sys.stderr)
        return 1

    valid: list[dict] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(test_node, node) for node in candidates.values()]
        for fut in as_completed(futures):
            res = fut.result()
            if res:
                valid.append(res)

    print(f"[INFO] {len(valid)} nodes passed Google 204 + CF country + Gemini check.")
    if not valid:
        print("[ERROR] 0 usable nodes. Aborting so previous config is preserved.", file=sys.stderr)
        return 1

    outbounds, kept_tags = prepare_outbounds(valid)

    google_cfg = build_google_only_config(outbounds, pages_base_url)
    global_cfg = build_global_config(outbounds)

    google_path = out_dir / "android-google-only.json"
    global_path = out_dir / "android-global.json"
    google_path.write_text(json.dumps(google_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    global_path.write_text(json.dumps(global_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    bjt = timezone(timedelta(hours=8))
    summary = {
        "updated_at_bjt": datetime.now(bjt).strftime("%Y-%m-%d %H:%M:%S"),
        "total_valid": len(valid),
        "us_count": sum(1 for n in valid if n["country"] == "US"),
        "kept_tags": kept_tags,
    }
    (out_dir / "last-update.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[OK] Wrote {google_path} and {global_path} ({summary['total_valid']} valid, {summary['us_count']} US).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
