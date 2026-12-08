"""FlareSolverr HTTP client and optional cookie loader."""

from __future__ import annotations

import html
import json
import logging
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PRE_WRAP_RE = re.compile(
    r"^\s*<html[^>]*>.*?<pre[^>]*>(.*?)</pre>.*?</html>\s*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_BOT_BLOCK_MARKERS = (
    "bot servers are currently overloaded",
    "systems think you may be a robot",
)


class FetchError(RuntimeError):
    """Raised when FlareSolverr returns an error, empty body, or AO3 bot block."""


def load_cookies(path: Path | None) -> list[dict[str, Any]] | None:
    """Load an optional JSON cookie array; warn and return ``None`` if unusable."""
    if path is None:
        return None
    cookie_path = Path(path)
    if not cookie_path.is_file():
        logger.warning("Cookies file does not exist; continuing without cookies: %s", cookie_path)
        return None
    try:
        data = json.loads(cookie_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Failed to read cookies file %s; continuing without cookies: %s", cookie_path, exc)
        return None
    if not isinstance(data, list):
        logger.warning("Cookies file %s must contain a JSON array; ignoring", cookie_path)
        return None
    return [item for item in data if isinstance(item, dict)]


def _unwrap_pre_xml(body: str) -> str:
    match = _PRE_WRAP_RE.match(body)
    if match:
        candidate = html.unescape(match.group(1)).strip()
        if candidate.startswith("<"):
            return candidate
    return body


def flare_get(
    url: str,
    flare_url: str,
    *,
    max_timeout_ms: int = 60000,
    cookies: list[dict[str, Any]] | None = None,
) -> str:
    """Fetch ``url`` via FlareSolverr ``POST /v1`` and return the response body."""
    endpoint = f"{flare_url.rstrip('/')}/v1"
    payload: dict[str, Any] = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": int(max_timeout_ms),
    }
    if cookies:
        payload["cookies"] = cookies

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    timeout_sec = max(5.0, (max_timeout_ms / 1000.0) + 15.0)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            http_status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise FetchError(f"FlareSolverr HTTP {exc.code} for {url}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FetchError(f"FlareSolverr request error for {url}: {exc}") from exc

    if http_status >= 400:
        raise FetchError(f"FlareSolverr HTTP {http_status} for {url}")

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise FetchError(f"Invalid JSON from FlareSolverr for {url}: {exc}") from exc

    if not isinstance(parsed, dict) or parsed.get("status") != "ok":
        msg = parsed.get("message") if isinstance(parsed, dict) else "unknown error"
        raise FetchError(f"FlareSolverr status error for {url}: {msg}")

    solution = parsed.get("solution")
    if not isinstance(solution, dict):
        raise FetchError(f"FlareSolverr missing solution for {url}")

    sol_status = int(solution.get("status") or 200)
    if sol_status >= 400:
        raise FetchError(f"Upstream HTTP {sol_status} via FlareSolverr for {url}")

    body = str(solution.get("response") or "")
    if not body.strip():
        raise FetchError(f"Empty response body from FlareSolverr for {url}")

    body = _unwrap_pre_xml(body)
    lower = body.lower()
    for marker in _BOT_BLOCK_MARKERS:
        if marker in lower:
            raise FetchError(f"AO3 anti-bot page detected for {url}: {marker}")

    return body
