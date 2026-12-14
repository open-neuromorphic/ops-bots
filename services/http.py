import os
import socket
import aiohttp

_session = None


async def get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        allow_ipv6 = os.getenv("ONM_ALLOW_IPV6", "").lower() in ("1", "true", "yes")
        family = socket.AF_UNSPEC if allow_ipv6 else socket.AF_INET
        connector = aiohttp.TCPConnector(family=family)
        timeout = aiohttp.ClientTimeout(total=180, connect=15, sock_connect=15)
        _session = aiohttp.ClientSession(connector=connector, timeout=timeout)
    return _session


async def close_session():
    """Closes the global aiohttp session to prevent unclosed socket warnings on exit."""
    global _session
    if _session and not _session.closed:
        await _session.close()
