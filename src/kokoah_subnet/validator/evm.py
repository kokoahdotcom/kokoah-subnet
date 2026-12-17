"""A small JSON-RPC reader for EVM chains and Bittensor (specification section 17).

Free public endpoints only: each chain's own endpoint first, then community ones as fallbacks. Calls are paced per
endpoint and retried with a growing pause on limits, timeouts and server errors; another endpoint is tried when one
keeps failing. A lookup that every endpoint answers with nothing (an unknown transaction) is an answer, not a
failure: one endpoint's nothing is checked against every other, and is taken only when all of them say so, so a
lagging or failing endpoint cannot hide a transaction. Each endpoint's chain id is checked once before it is used,
and an endpoint of another chain is skipped (logged), never counted. Every request has a hard deadline (the whole
request, not each network read) and every answer a size limit: an answer over `MAX_ANSWER_BYTES` from one endpoint is
that endpoint's failure, and from every endpoint of the chain it is an answer about the chain (`Oversized`).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

log = logging.getLogger("kokoah_subnet.validator")

MAX_ANSWER_BYTES = 2_000_000  # a JSON-RPC answer larger than this is never read whole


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
        chain_id: int | None = None,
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
        self.chain_id = chain_id
        self._chain_ok: set[str] = set()
        self._chain_wrong: dict[str, str] = {}
        self._quiet: set[str] = set()  # endpoints whose last read got no answer at all: asked last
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
        """The result from one endpoint, retried on limits and transient failures; ReadError when it gives up, and
        WrongChain when the endpoint serves another chain than the configured one (it is then never asked again)."""
        if self.chain_id is not None and url not in self._chain_ok:
            if url in self._chain_wrong:
                raise WrongChain(self._chain_wrong[url])
            served = await self._raw(url, "eth_chainId", [])
            try:
                ok = isinstance(served, str) and int(served, 16) == self.chain_id
            except ValueError:
                ok = False
            if not ok:
                self._chain_wrong[url] = f"{self.name} {url}: serves chain {served}, not {self.chain_id}"
                log.warning("%s: skipped", self._chain_wrong[url])
                raise WrongChain(self._chain_wrong[url])
            self._chain_ok.add(url)
        return await self._raw(url, method, params)

    async def _post(self, url: str, payload: dict[str, Any]) -> tuple[int, bytes]:
        """One request's status and body, read up to `MAX_ANSWER_BYTES` (TooLarge past it)."""
        async with self._client().stream("POST", url, json=payload, timeout=self.timeout_s) as r:
            size, chunks = 0, []
            async for chunk in r.aiter_bytes():
                size += len(chunk)
                if size > MAX_ANSWER_BYTES:
                    raise TooLarge(f"{self.name} {url}: an answer over {MAX_ANSWER_BYTES} bytes")
                chunks.append(chunk)
            return r.status_code, b"".join(chunks)

    async def _raw(self, url: str, method: str, params: list[Any]) -> Any:
        last: Exception | None = None
        silent = True  # every attempt failed without any answer from the endpoint (no connection, a timeout)
        for attempt in range(self.attempts):
            if attempt:
                await asyncio.sleep(self.backoff_s * 2 ** (attempt - 1))
            await self._pace(url)
            payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
            try:
                # the whole request within the deadline: httpx's timeout bounds each network read, not the request
                status, content = await asyncio.wait_for(self._post(url, payload), self.timeout_s)
            except (httpx.HTTPError, TimeoutError) as exc:
                last = exc
                continue
            silent = False
            if status == 429 or status >= 500:
                last = ReadError(f"HTTP {status}")
                continue
            try:
                body = json.loads(content)
            except (ValueError, RecursionError) as exc:
                last = ReadError(f"not JSON: {type(exc).__name__}")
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
        if silent:
            raise NoResponse(f"{self.name} {url}: {method}: no answer: {last}")
        raise ReadError(f"{self.name} {url}: {method} failed: {last}")

    async def call(
        self, method: str, params: list[Any], confirm_null: bool = False, valid: Callable[[Any], bool] | None = None
    ) -> Any:
        """The first endpoint's answer, the next endpoint when one gives up or (with `valid`) gives a malformed
        answer. With `confirm_null`, a null answer is asked of every other endpoint too, and is returned only when
        every endpoint of the right chain answered null: a null beside an endpoint that failed is a ReadError (tried
        again later). An endpoint of another chain is not one of the chain's endpoints. An endpoint whose last read
        got no answer at all is asked after the others (still asked when they fail), so a dead endpoint costs its
        retries once, not on every read; the order never changes what is returned. Nor is it asked to confirm a null:
        the null stays unconfirmed, as beside any endpoint that failed."""
        errors: list[str] = []
        skipped: list[str] = []
        nulls = failed = large = 0
        order = [u for u in self.urls if u not in self._quiet] + [u for u in self.urls if u in self._quiet]
        for url in order:
            if confirm_null and nulls and url in self._quiet:
                # a null so far, and an endpoint that gave no answer earlier in the run: not asked again for it (its
                # retries would be spent on every unknown transaction); the null stays unconfirmed (a ReadError)
                errors.append(f"{self.name} {url}: no answer earlier in this run")
                continue
            try:
                result = await self._once(url, method, params)
            except WrongChain as exc:
                skipped.append(str(exc))
                continue
            except NoResponse as exc:
                errors.append(str(exc))
                failed += 1
                self._quiet.add(url)
                continue
            except TooLarge as exc:
                errors.append(str(exc))
                large += 1
                self._quiet.discard(url)
                continue
            except ReadError as exc:
                errors.append(str(exc))
                self._quiet.discard(url)
                continue
            except Reverted:
                self._quiet.discard(url)
                raise
            self._quiet.discard(url)
            if result is None and confirm_null:
                nulls += 1
                continue
            if valid is not None and not valid(result):
                errors.append(f"{self.name} {url}: a malformed answer to {method}")
                continue
            return result
        if nulls and not errors:
            return None
        message = "; ".join(errors + skipped)[-600:] or f"{self.name}: no endpoint"
        if large and large == len(self.urls) - len(skipped):  # every endpoint of the chain: the answer itself is
            raise Oversized(message)
        if failed and failed == len(self.urls) - len(skipped):  # not one endpoint of the chain answered at all
            raise Unreachable(message)
        raise ReadError(message)


class TooLarge(ReadError):
    """One endpoint's answer was over `MAX_ANSWER_BYTES`: not read, and not retried at that endpoint."""


class Oversized(RuntimeError):
    """Every endpoint of the chain answered with more than `MAX_ANSWER_BYTES`: an answer about the chain (a huge
    receipt or block), the same for every validator, never a read failure."""


class NoResponse(ReadError):
    """The endpoint gave no answer at all (no connection, timeouts), after every retry."""


class Unreachable(ReadError):
    """No endpoint of the chain answered at all, after every retry: a limit or an error answer is an answer."""


class WrongChain(ReadError):
    """The endpoint serves another chain than the configured one."""


class Reverted(RuntimeError):
    """The node ran the call and it reverted or failed in the EVM (a precompile's error included): an answer about
    the chain, not a read failure."""


def _reverted(message: str, err: Any) -> bool:
    code = err.get("code") if isinstance(err, dict) else None
    text = message.lower()
    return code == 3 or "revert" in text or text.startswith("evm error") or "vm execution error" in text
