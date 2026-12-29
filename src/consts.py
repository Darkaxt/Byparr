import logging
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"
    version: str = "unknown"

    proxy_server: str | None = None
    proxy_username: str | None = None
    proxy_password: str | None = None

    host: str = "0.0.0.0"  # noqa: S104
    port: int = 8191

    block_media: bool = False
    return_only_cookies: bool = False
    owui_api_key: str | None = None
    browser_locale: str | None = None
    browser_queue_limit: int = Field(default=16, ge=1, le=64)
    shutdown_grace_seconds: int = Field(default=90, ge=1, le=120)
    shutdown_cleanup_seconds: int = Field(default=45, ge=1, le=120)
    shutdown_hard_seconds: int = Field(default=150, ge=1, le=300)

    recognition_backend: Literal["off", "mock", "worker"] = "off"
    recognition_queue: int = Field(default=4, ge=0, le=16)
    recognition_address: str = "unix:/run/byparr-recognition/worker.sock"
    recognition_mock: str | None = None


settings = Settings()

LOG_LEVEL = logging.getLevelNamesMapping()[settings.log_level.upper()]
VERSION = settings.version.removeprefix("v")

PROXY_SERVER = settings.proxy_server
PROXY_USERNAME = settings.proxy_username
PROXY_PASSWORD = settings.proxy_password

HOST = settings.host
PORT = settings.port

BLOCK_MEDIA = settings.block_media
RETURN_ONLY_COOKIES = settings.return_only_cookies

OWUI_API_KEY = settings.owui_api_key
BROWSER_LOCALE = settings.browser_locale
BROWSER_QUEUE_LIMIT = settings.browser_queue_limit
SHUTDOWN_GRACE_SECONDS = settings.shutdown_grace_seconds
SHUTDOWN_CLEANUP_SECONDS = settings.shutdown_cleanup_seconds
SHUTDOWN_HARD_SECONDS = settings.shutdown_hard_seconds

RECOGNITION_BACKEND = settings.recognition_backend
RECOGNITION_QUEUE = settings.recognition_queue
RECOGNITION_ADDRESS = settings.recognition_address
RECOGNITION_MOCK = settings.recognition_mock
