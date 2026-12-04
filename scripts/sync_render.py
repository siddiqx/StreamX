#!/usr/bin/env python3
"""Syncs environment variables from .env to Render and triggers a production deploy.

Reads RENDER_API_KEY from environment (never printing or logging secrets).
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"

SYNC_KEYS = [
    "STREAMX_SECRET_KEY",
    "STREAMX_API_KEY",
    "LOG_LEVEL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USER_IDS",
    "TELEGRAM_OWNER_USER_ID",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "TELEGRAM_SESSION_STRING",
    "TELEGRAM_WEBHOOK_SECRET",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "GOOGLE_DRIVE_ROOT_FOLDER_ID",
    "TMDB_API_KEY",
    "CHUNK_BUFFER_SIZE_BYTES",
    "MAX_RETRIES",
]


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def render_api(method: str, path: str, api_key: str, payload=None):
    url = f"https://api.render.com/v1{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw}


def main() -> None:
    api_key = os.environ.get("RENDER_API_KEY", "").strip()
    if not api_key:
        print("Error: RENDER_API_KEY environment variable is required.")
        sys.exit(1)

    env_vars = load_env()

    print("1. Finding streamx-backend service on Render...")
    status, services = render_api("GET", "/services?limit=20", api_key)
    if status != 200 or not isinstance(services, list):
        print(f"   [FAIL] Could not list Render services (HTTP {status}): {services}")
        sys.exit(1)

    target_svc = None
    for item in services:
        svc = item.get("service", item)
        name = svc.get("name", "")
        url = svc.get("serviceDetails", {}).get("url", "")
        if "streamx" in name.lower() or "streamx-backend" in url.lower():
            target_svc = svc
            break

    if not target_svc:
        print("   [FAIL] No streamx service found in Render account.")
        sys.exit(1)

    svc_id = target_svc["id"]
    svc_name = target_svc["name"]
    svc_url = target_svc.get("serviceDetails", {}).get("url", "https://streamx-backend-cqm0.onrender.com")
    print(f"   [OK] Found service: {svc_name} ({svc_id}) -> {svc_url}")

    # 2. Build env vars list
    print("\n2. Syncing environment variables from .env to Render...")
    render_env_payload = [
        {"key": "STREAMX_ENV", "value": "production"},
        {"key": "DATABASE_URL", "value": "sqlite+aiosqlite:///./streamx.db"},
        {"key": "KEEP_ALIVE_ENABLED", "value": "true"},
        {"key": "RENDER_EXTERNAL_URL", "value": svc_url},
        {"key": "TELEGRAM_SERVICE_CHANNEL", "value": ""},
    ]
    for k in SYNC_KEYS:
        val = env_vars.get(k, "").strip()
        if val:
            render_env_payload.append({"key": k, "value": val})

    status, res = render_api("PUT", f"/services/{svc_id}/env-vars", api_key, render_env_payload)
    if status not in (200, 201):
        print(f"   [FAIL] Failed to update env vars (HTTP {status}): {res}")
        sys.exit(1)
    print(f"   [OK] Updated {len(render_env_payload)} environment variables on Render.")

    # 3. Trigger deploy
    print("\n3. Triggering Render deploy from latest commit...")
    status, dep = render_api("POST", f"/services/{svc_id}/deploys", api_key, {"clearCache": "do_not_clear"})
    if status not in (200, 201, 202):
        print(f"   [FAIL] Failed to trigger deploy (HTTP {status}): {dep}")
        sys.exit(1)

    dep_id = dep.get("id")
    print(f"   [OK] Deploy triggered: {dep_id}")

    # 4. Poll deploy status
    print("\n4. Waiting for Render deploy to go live...")
    for _ in range(45):
        time.sleep(10)
        st_code, st_data = render_api("GET", f"/services/{svc_id}/deploys/{dep_id}", api_key)
        dep_status = st_data.get("status", "unknown")
        print(f"   Deploy status: {dep_status}")
        if dep_status == "live":
            print("   [OK] Render deploy is LIVE!")
            break
        if dep_status in ("build_failed", "update_failed", "canceled", "deactivated"):
            print(f"   [FAIL] Deploy ended with status: {dep_status}")
            sys.exit(1)
    else:
        print("   [WARN] Timed out waiting for deploy to finish; check Render dashboard.")


if __name__ == "__main__":
    main()
