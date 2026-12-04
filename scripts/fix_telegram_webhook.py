#!/usr/bin/env python3
"""StreamX Telegram Bot Permanent Auto-Heal & Webhook Doctor.

Diagnoses and permanently configures the Telegram Bot to route updates 24/7
through the Cloudflare Worker autonomous edge gateway.
"""

import json
import os
import sys
import urllib.request
import urllib.error
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"

DEFAULT_WEBHOOK_URL = "https://streamx-worker.siddiqsiddiq00012.workers.dev/telegram/webhook"


def load_env() -> dict:
    env = {}
    if not ENV_PATH.exists():
        return env
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\"").strip("'")
    return env


def main():
    print("==================================================")
    print("StreamX Telegram Bot Health & Webhook Doctor")
    print("==================================================")

    env = load_env()
    bot_token = env.get("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        print("[FAIL] TELEGRAM_BOT_TOKEN is missing in .env")
        sys.exit(1)

    secret = env.get("TELEGRAM_WEBHOOK_SECRET", "")
    webhook_url = env.get("TELEGRAM_WEBHOOK_URL") or DEFAULT_WEBHOOK_URL
    base_url = f"https://api.telegram.org/bot{bot_token}"

    # 1. Test Bot Token via getMe
    print("\n1. Verifying Telegram Bot identity...")
    try:
        req = urllib.request.Request(f"{base_url}/getMe")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("ok"):
                res = data.get("result", {})
                username = res.get("username", "Unknown")
                first_name = res.get("first_name", "")
                bot_id = res.get("id")
                print(f"   [OK] Bot Identity: @{username} (ID: {bot_id}, Name: '{first_name}')")
            else:
                print(f"   [FAIL] getMe returned error: {data}")
                sys.exit(1)
    except Exception as e:
        print(f"   [FAIL] Could not reach Telegram Bot API: {e}")
        sys.exit(1)

    # 2. Check Cloudflare Worker Edge Gateway
    print(f"\n2. Verifying 24/7 Cloudflare Worker Edge Gateway...")
    print(f"   Target: {webhook_url}")
    try:
        req = urllib.request.Request(
            webhook_url,
            data=b"{}",
            headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"   [OK] Edge Worker is reachable (HTTP {resp.status})")
    except urllib.error.HTTPError as e:
        if e.code in (200, 400):
            print(f"   [OK] Edge Worker responded (HTTP {e.code})")
        else:
            print(f"   [WARN] Edge Worker returned HTTP {e.code}")
    except Exception as e:
        print(f"   [WARN] Could not reach Edge Worker directly: {e}")

    # 3. Register Telegram Menu Commands
    print("\n3. Registering Telegram Menu Commands...")
    commands = [
        {"command": "status", "description": "Live transfer progress & queue"},
        {"command": "queue", "description": "Active transfers currently running"},
        {"command": "library", "description": "Google Drive library overview"},
        {"command": "rename", "description": "Rename series folder & update episodes"},
        {"command": "retry", "description": "Resume/retry any failed transfers"},
        {"command": "cancel", "description": "Cancel a transfer by ID"},
        {"command": "ping", "description": "24/7 server latency & health"},
        {"command": "help", "description": "Instructions, tips & guide"},
        {"command": "start", "description": "Main menu & introduction"},
    ]
    try:
        req = urllib.request.Request(
            f"{base_url}/setMyCommands",
            data=json.dumps({"commands": commands}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("ok"):
                print(f"   [OK] Registered {len(commands)} commands with Telegram Menu button")
            else:
                print(f"   [WARN] setMyCommands failed: {data}")
    except Exception as e:
        print(f"   [WARN] Failed to register bot commands: {e}")

    # 4. Check Current Webhook Status
    print("\n4. Checking current Telegram webhook status...")
    current_wh_url = ""
    try:
        req = urllib.request.Request(f"{base_url}/getWebhookInfo")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("ok"):
                info = data.get("result", {})
                current_wh_url = info.get("url", "")
                last_error = info.get("last_error_message", "")
                pending = info.get("pending_update_count", 0)
                print(f"   Current Webhook URL: '{current_wh_url}'")
                print(f"   Pending Updates: {pending}")
                if last_error:
                    print(f"   Last Error: '{last_error}'")
    except Exception as e:
        print(f"   [FAIL] Could not query getWebhookInfo: {e}")
        sys.exit(1)

    # 5. Set / Re-register Webhook if needed
    if current_wh_url != webhook_url or not current_wh_url:
        print(f"\n5. Activating 24/7 Webhook to Cloudflare Edge...")
        payload = {
            "url": webhook_url,
            "allowed_updates": ["message", "edited_message", "channel_post"],
            "drop_pending_updates": False,
        }
        if secret:
            payload["secret_token"] = secret

        try:
            req = urllib.request.Request(
                f"{base_url}/setWebhook",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode())
                if data.get("ok"):
                    print(f"   [SUCCESS] Telegram Webhook permanently set to: {webhook_url}")
                else:
                    print(f"   [FAIL] setWebhook failed: {data}")
                    sys.exit(1)
        except Exception as e:
            print(f"   [FAIL] Exception during setWebhook: {e}")
            sys.exit(1)
    else:
        print("\n5. Webhook is already correctly configured to Cloudflare Edge!")

    # 6. Final verification
    print("\n6. Final verification...")
    try:
        req = urllib.request.Request(f"{base_url}/getWebhookInfo")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            info = data.get("result", {})
            if info.get("url") == webhook_url:
                print("   [ALL SYSTEMS OPERATIONAL]")
                print("   The Telegram Bot will respond 24/7, even when local PC is offline.")
                print(f"   Allowed users configured: {env.get('TELEGRAM_ALLOWED_USER_IDS', 'All')}")
            else:
                print(f"   [WARN] Webhook URL mismatch: {info.get('url')}")
    except Exception as e:
        print(f"   Verification error: {e}")

    print("\n==================================================")


if __name__ == "__main__":
    main()
