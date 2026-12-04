"""StreamX Configuration System.

Environment-based settings using Pydantic Settings.
Never prints or logs secret credentials.
"""

from pathlib import Path
from typing import List, Optional
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    # App
    STREAMX_ENV: str = Field(default="development", description="Environment mode")
    STREAMX_SECRET_KEY: str = Field(default="insecure-dev-secret-replace-in-prod", description="App secret key")
    STREAMX_API_KEY: Optional[str] = Field(default=None, description="Optional API key to protect sensitive endpoints")
    ALLOWED_ORIGINS: Optional[str] = Field(
        default="https://streamx7.vercel.app,http://localhost:5173,http://localhost:8000,http://127.0.0.1:5173,http://127.0.0.1:8000,capacitor://localhost,http://localhost",
        description="Comma-separated allowed CORS origins",
    )
    DATABASE_URL: str = Field(default=f"sqlite+aiosqlite:///{(_REPO_ROOT / 'streamx.db').as_posix()}", description="Database connection URL")
    LOG_LEVEL: str = Field(default="INFO", description="Logging verbosity")

    # Telegram
    TELEGRAM_BOT_TOKEN: Optional[str] = Field(default=None, description="Telegram Bot Token")
    TELEGRAM_API_ID: Optional[int] = Field(default=None, description="Telegram MTProto API ID")
    TELEGRAM_API_HASH: Optional[str] = Field(default=None, description="Telegram MTProto API Hash")
    TELEGRAM_SESSION_STRING: Optional[str] = Field(default=None, description="Telegram MTProto Session String")
    TELEGRAM_ALLOWED_USER_IDS: Optional[str] = Field(
        default=None,
        description="Comma-separated user IDs allowed to interact with the bot",
    )
    # Telegram Media Relay: the MTProto worker runs under ONE user account (owner)
    # and cannot read messages sent to the bot by OTHER users. The bot must
    # forward every accepted file into a shared location the MTProto account can
    # read. Preferred = a channel/group both the bot and MTProto account join.
    # Fallback = the owner's user ID (bot DMs the owner; MTProto reads its DMs).
    TELEGRAM_SERVICE_CHANNEL: Optional[str] = Field(
        default=None, description="Channel/group (username or ID) for bot->MTProto media relay"
    )
    TELEGRAM_OWNER_USER_ID: Optional[int] = Field(
        default=None, description="Owner Telegram user ID (MTProto session owner). Forward fallback target."
    )
    TELEGRAM_WEBHOOK_SECRET: Optional[str] = Field(
        default=None, description="Secret token to authenticate incoming Telegram webhook requests"
    )
    TELEGRAM_WEBHOOK_URL: str = Field(
        default="https://streamx-worker.siddiqsiddiq00012.workers.dev/telegram/webhook",
        description="Public 24/7 Cloudflare Worker edge webhook URL for Telegram Bot",
    )
    TELEGRAM_FORCE_POLLING: bool = Field(
        default=False,
        description="If True, forces long-polling getUpdates instead of 24/7 Cloudflare Worker webhook mode",
    )

    # Google Drive
    GOOGLE_CLIENT_ID: Optional[str] = Field(default=None, description="Google OAuth Client ID")
    GOOGLE_CLIENT_SECRET: Optional[str] = Field(default=None, description="Google OAuth Client Secret")
    GOOGLE_REFRESH_TOKEN: Optional[str] = Field(default=None, description="Google OAuth Refresh Token")
    GOOGLE_DRIVE_ROOT_FOLDER_ID: Optional[str] = Field(default=None, description="Target Drive Root Folder ID")

    # Streaming & Worker
    CHUNK_BUFFER_SIZE_BYTES: int = Field(default=8 * 1024 * 1024, description="In-memory chunk buffer (8MB)")
    TRANSFER_MAX_CONCURRENT: int = Field(default=1, description="Max concurrent transfers (1 = sequential queue)")
    MAX_RETRIES: int = Field(default=3, description="Bounded retry attempts")

    # TMDB Metadata Provider
    TMDB_API_KEY: Optional[str] = Field(
        default=None, description="The Movie Database (TMDB) API key or v4 read token"
    )

    # 24/7 Hosting Keep-Alive
    RENDER_EXTERNAL_URL: Optional[str] = Field(
        default="https://streamx-backend-cqm0.onrender.com",
        description="Public backend URL for 24/7 keep-alive self-ping on cloud platforms",
    )
    KEEP_ALIVE_ENABLED: bool = Field(
        default=False,
        description="Enable periodic self-ping to prevent free-tier cloud containers from sleeping",
    )

    model_config = SettingsConfigDict(
        env_file=(
            str(_BACKEND_DIR / ".env"),
            str(_REPO_ROOT / ".env"),
            ".env",
            "../.env",
        ),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def allowed_telegram_users(self) -> List[int]:
        users: List[int] = []
        if self.TELEGRAM_OWNER_USER_ID and self.TELEGRAM_OWNER_USER_ID not in users:
            users.append(self.TELEGRAM_OWNER_USER_ID)
        if self.TELEGRAM_ALLOWED_USER_IDS:
            for item in self.TELEGRAM_ALLOWED_USER_IDS.split(","):
                item = item.strip()
                if item.isdigit():
                    uid = int(item)
                    if uid not in users:
                        users.append(uid)
        return users


    @property
    def allowed_origins_list(self) -> List[str]:
        if not self.ALLOWED_ORIGINS:
            return ["*"] if self.STREAMX_ENV == "development" else ["https://streamx7.vercel.app"]
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]


settings = Settings()
