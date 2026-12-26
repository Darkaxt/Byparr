"""One proxy precedence rule for both transports."""

from src.consts import PROXY_PASSWORD, PROXY_SERVER, PROXY_USERNAME


def select_proxy(
    server: str | None = None, username: str | None = None, password: str | None = None
) -> dict[str, str | None] | None:
    """A per-request server overrides the complete configured proxy identity."""
    if server:
        return {"server": server, "username": username, "password": password}
    if PROXY_SERVER:
        return {
            "server": PROXY_SERVER,
            "username": PROXY_USERNAME,
            "password": PROXY_PASSWORD,
        }
    return None
