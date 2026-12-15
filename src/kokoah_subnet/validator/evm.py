"""A small JSON-RPC reader for EVM chains and Bittensor (specification section 17).

Free public endpoints only: each chain's own endpoint first, then community ones as fallbacks. Calls are paced per
endpoint and retried with a growing pause on limits, timeouts and server errors; another endpoint is tried when one
keeps failing. A lookup that every endpoint answers with nothing (an unknown transaction) is an answer, not a
failure, but one endpoint's nothing is checked against the others first, so a lagging endpoint cannot hide a
transaction.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Sequence
from typing import Any

import httpx

log = logging.getLogger("kokoah_subnet.validator")


class ReadError(RuntimeError):
    """No endpoint gave an answer: the read is tried again later, never taken as a fact about the chain."""


class Rpc:
    """JSON-RPC over HTTP to a list of endpoints, paced and retried."""

    def __init__(
        self,
        name: str,
        urls: Sequence[str],
        http: httpx.AsyncClient | None = None,
        min_interval_s: float = 0.25,
        attempts: int = 3,
        backoff_s: float = 1.0,
        timeout_s: float = 20.0,
    ) -> None:
        if not urls:
            raise ValueError(f"no endpoint for {name}")
        self.name = name
        self.urls = list(urls)
        self._http = http
        self._own_http = http is None
        self.min_interval_s = min_interval_s
        self.attempts = attempts
        self.backoff_s = backoff_s
        self.timeout_s = timeout_s
        self._last: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)

    async def aclose(self) -> None:
        if self._own_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.timeout_s)
        return self._http

    async def _pace(self, url: str) -> None:
        async with self._lock:
            wait = self._last.get(url, 0.0) + self.min_interval_s - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last[url] = time.monotonic()

    async def _once(self, url: str, method: str, params: list[Any]) -> Any:
        """The result from one endpoint, retried on limits and transient failures; ReadError when it gives up."""
        last: Exception | None = None
        for attempt in range(self.attempts):
            if attempt:
                await asyncio.sleep(self.backoff_s * 2 ** (attempt - 1))
            await self._pace(url)
            try:
                r = await self._client().post(
                    url,
                    json={"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params},
                    timeout=self.timeout_s,
                )
            except httpx.HTTPError as exc:
                last = exc
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = ReadError(f"HTTP {r.status_code}")
                continue
            try:
                body = r.json()
            except ValueError as exc:
                last = exc
                continue
            if not isinstance(body, dict):
                last = ReadError("not a JSON-RPC answer")
                continue
            if body.get("error") is not None:
                err = body["error"]
                message = str(err.get("message", err) if isinstance(err, dict) else err)
                if _reverted(message, err):
                    raise Reverted(message)
                last = ReadError(message[:200])
                continue
            return body.get("result")
        raise ReadError(f"{self.name} {url}: {method} failed: {last}")

    async def call(self, method: str, params: list[Any], confirm_null: bool = False) -> Any:
        """The first endpoint's answer, the next endpoint when one gives up. With `confirm_null`, a null answer is
        asked of every other endpoint too, and is returned only when none has more (at least one answered)."""
        errors: list[str] = []
        answered = False
        for url in self.urls:
            try:
                result = await self._once(url, method, params)
            except ReadError as exc:
                errors.append(str(exc))
                continue
            answered = True
            if result is None and confirm_null:
                continue
            return result
        if answered:
            return None
        raise ReadError("; ".join(errors)[-600:] or f"{self.name}: no endpoint")


class Reverted(RuntimeError):
    """The node ran the call and it reverted: an answer about the chain, not a read failure."""


def _reverted(message: str, err: Any) -> bool:
    code = err.get("code") if isinstance(err, dict) else None
    return code == 3 or "revert" in message.lower()
