import logging
import re
from ipaddress import ip_address
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ORIGIN = re.compile(r"(https?)://([a-z0-9.-]+|\[[0-9a-f:.]+\])(?::([0-9]{1,5}))?")
MAX_PORT = 65535


def is_loopback(host: str) -> bool:
    """Recognize this machine's own names and addresses."""
    if host == "localhost":
        return True
    try:
        return ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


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

    challenge_report: bool = False
    assist_origin: str | None = None

    @field_validator("assist_origin")
    @classmethod
    def one_origin(cls, value: str | None) -> str | None:
        """Accept one safe address and write it as browsers do in Origin."""
        if not value:
            return None
        match = ORIGIN.fullmatch(value.lower())
        if match is None or not 0 < int(match[3] or 1) <= MAX_PORT:
            message = (
                "ASSIST_ORIGIN must be scheme://host or scheme://host:port, "
                "without user, path or query"
            )
            raise ValueError(message)
        scheme, host, port = match.groups()
        if scheme == "http" and not is_loopback(host):
            message = "ASSIST_ORIGIN must use https, or http for a loopback address"
            raise ValueError(message)
        if host.startswith("["):
            host = f"[{ip_address(host.strip('[]')).compressed}]"
        default = 443 if scheme == "https" else 80
        suffix = f":{int(port)}" if port and int(port) != default else ""
        return f"{scheme}://{host}{suffix}"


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

CHALLENGE_REPORT = settings.challenge_report
ASSIST_ORIGIN = settings.assist_origin
