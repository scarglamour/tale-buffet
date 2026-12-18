"""OpenAI-compatible API client (CLAUDE.md section 7): model list, streaming, abort.

Works with Featherless, KoboldCpp and LM Studio. Streams via SSE and feeds
the deltas through the thinking parser. Never touches the story: a
generation returns a GenerationResult whose `status` says whether it
completed, was aborted or failed, and the caller decides what to keep.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Mapping

import httpx

from .config import ConnectionProfile, key_env_allowed
from .errors import ProviderError, classify_provider_error
from .presets import thinking_body  # noqa: F401 - the request side of a connection's thinking style (section 7)
from .thinking import ParsedOutput, ParseEvent, ThinkingConfig, ThinkingParser

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
REDACTED = "<redacted>"


class ApiError(Exception):
    """`provider`: what the provider's error was (errors.classify_provider_error),
    for an HTTP error or an error object in the stream; None for a broken
    connection or an error of our own."""

    def __init__(self, message: str, *, status: int | None = None, body: str | None = None,
                 provider: ProviderError | None = None):
        super().__init__(message)
        self.status = status
        self.body = body
        self.provider = provider


def clean_body(value: Any) -> Any:
    """Recursively drop None values: we never send fields set to null."""
    if isinstance(value, dict):
        return {k: clean_body(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [clean_body(v) for v in value if v is not None]
    return value


@dataclass
class ModelInfo:
    id: str
    context_length: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class StreamChunk:
    """One parsed SSE `data:` payload."""

    data: dict[str, Any]
    raw: str

    @property
    def choice(self) -> dict[str, Any]:
        choices = self.data.get("choices") or []
        return choices[0] if choices else {}

    @property
    def delta(self) -> dict[str, Any]:
        """Chat: choices[0].delta. A server that answers with a whole message
        (no streaming): choices[0].message, with its `reasoning` /
        `reasoning_content`. Text completions: {"content": choices[0].text},
        plus the reasoning field if the server split the reasoning out (Featherless
        does this on /completions too when the prompt opens a thinking section)."""
        c = self.choice
        if "delta" in c:
            return c.get("delta") or {}
        if isinstance(c.get("message"), dict):
            return c["message"]
        out: dict[str, Any] = {}
        for key in ("reasoning_content", "reasoning"):
            if isinstance(c.get(key), str):
                out[key] = c[key]
        if "text" in c:
            out["content"] = c.get("text")
        return out

    @property
    def finish_reason(self) -> str | None:
        return self.choice.get("finish_reason")

    @property
    def usage(self) -> dict[str, Any] | None:
        return self.data.get("usage")


@dataclass
class GenerationResult:
    status: str  # "completed" | "aborted" | "error"
    parsed: ParsedOutput
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    error: str | None = None
    error_status: int | None = None
    # The connection broke (network / transport error), as opposed to an
    # error the server reported: the generation may still run on its side.
    connection_lost: bool = False
    # What the provider's error was (section 7, Busy provider); None when no
    # provider error (completed, aborted, a broken connection).
    provider_error: ProviderError | None = None
    raw_chunks: list[str] = field(default_factory=list)
    started: float = 0.0
    first_token_s: float | None = None
    total_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    @property
    def nothing_arrived(self) -> bool:
        """No reply or reasoning text came before the request ended."""
        return self.first_token_s is None and not self.parsed.content and not self.parsed.reasoning


class ApiClient:
    def __init__(self, profile: ConnectionProfile, *, http: httpx.AsyncClient | None = None):
        self.profile = profile
        self._http = http or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
        self._owns_http = http is None

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> ApiClient:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ #

    def headers(self, *, redact: bool = False) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
        if self.profile.api_key_env:
            if self.profile.key_env_problem and not redact:
                raise ApiError(f"{self.profile.name}: {self.profile.key_env_problem}")
            key = self.profile.api_key()
            if key is None and not redact:
                # No variable names: a new user types the key in the page, not in .env.
                raise ApiError(f"{self.profile.name} has no API key yet: add it in Settings › Connections "
                               f"(Edit, then API key)")
            h["Authorization"] = f"Bearer {REDACTED if redact else key}"
        return h

    def url(self, path: str) -> str:
        return f"{self.profile.base_url}/{path.lstrip('/')}"

    async def list_models(self) -> list[ModelInfo]:
        """Every model the server offers.

        `all=true`: Featherless returns only the 50 most trending models without it
        (the whole catalogue with it). Other servers ignore the parameter; one that
        rejects it is asked again without it.
        """
        try:
            resp = await self._http.get(self.url("models"), params={"all": "true"}, headers=self.headers())
            if resp.status_code in (400, 404, 422):
                resp = await self._http.get(self.url("models"), headers=self.headers())
        except httpx.HTTPError as e:
            raise ApiError(f"{self.profile.name}: {type(e).__name__}: {e}") from e
        if resp.status_code >= 400:
            raise ApiError(_error_message(resp.status_code, resp.text), status=resp.status_code, body=resp.text)
        data = resp.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        models = []
        for m in items or []:
            if isinstance(m, dict) and m.get("id"):
                ctx = m.get("context_length") or m.get("max_context_length") or m.get("max_model_len")
                models.append(ModelInfo(id=m["id"], context_length=ctx if isinstance(ctx, int) else None, raw=m))
        return models

    async def stream(self, endpoint: str, body: Mapping[str, Any]) -> AsyncIterator[StreamChunk]:
        """POST with stream=true and yield parsed SSE chunks until [DONE].

        Closing the iterator (or cancelling the task) closes the connection,
        which is how Abort works.
        """
        payload = clean_body({**body, "stream": True})
        try:
            async with self._http.stream(
                "POST", self.url(endpoint), headers=self.headers(), json=payload
            ) as resp:
                if resp.status_code >= 400:
                    text = (await resp.aread()).decode("utf-8", "replace")
                    raise ApiError(_error_message(resp.status_code, text), status=resp.status_code, body=text,
                                   provider=classify_provider_error(resp.status_code, resp.headers, text))
                if resp.headers.get("content-type", "").split(";")[0].strip() == "application/json":
                    # Not streamed after all: one whole response (choices[0].message).
                    text = (await resp.aread()).decode("utf-8", "replace")
                    chunk = _json_chunk(text)
                    if chunk is not None:
                        yield chunk
                    return
                async for chunk in _iter_sse(resp.aiter_lines()):
                    yield chunk
        except httpx.HTTPError as e:
            raise ApiError(f"{self.profile.name}: {type(e).__name__}: {e}") from e

    def stream_chat(self, body: Mapping[str, Any]) -> AsyncIterator[StreamChunk]:
        return self.stream("chat/completions", body)

    def stream_completion(self, body: Mapping[str, Any]) -> AsyncIterator[StreamChunk]:
        return self.stream("completions", body)

    def curl(self, endpoint: str, body: Mapping[str, Any]) -> str:
        """`curl` command reproducing a request, with the API key redacted."""
        payload = json.dumps(clean_body({**body, "stream": True}), ensure_ascii=False)
        parts = [f"curl -N {_sh_quote(self.url(endpoint))}"]
        for k, v in self.headers(redact=True).items():
            if k == "Authorization" and key_env_allowed(self.profile.api_key_env):
                # Double quotes: the shell must expand the variable (in single
                # quotes curl would send the text "$NAME" as the key).
                parts.append(f'-H "Authorization: Bearer ${self.profile.api_key_env}"')
                continue
            parts.append(f"-H {_sh_quote(f'{k}: {v}')}")
        parts.append(f"-d {_sh_quote(payload)}")
        return " \\\n  ".join(parts)


async def _iter_sse(lines: AsyncIterator[str]) -> AsyncIterator[StreamChunk]:
    """Parse an SSE stream of OpenAI-style chunks.

    Handles multi-line `data:` events, comments (": keep-alive"), `[DONE]`,
    and error objects sent inside the stream.
    """
    data_lines: list[str] = []

    def flush() -> StreamChunk | None | bool:
        if not data_lines:
            return None
        raw = "\n".join(data_lines)
        data_lines.clear()
        if raw.strip() == "[DONE]":
            return True
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ApiError(f"malformed stream chunk: {raw[:200]!r}") from e
        if isinstance(data, dict) and data.get("error"):
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ApiError(f"error in stream: {msg}", body=raw, provider=classify_provider_error(None, None, data))
        return StreamChunk(data=data, raw=raw)

    async for line in lines:
        line = line.rstrip("\r")
        if line == "":
            out = flush()
            if out is True:
                return
            if isinstance(out, StreamChunk):
                yield out
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" ") if line.startswith("data: ") else line[5:])
        # other fields (event:, id:, retry:) are ignored
    out = flush()
    if isinstance(out, StreamChunk):
        yield out


def _json_chunk(raw: str) -> StreamChunk | None:
    """A whole (non-streamed) JSON response as one chunk; an error object raises."""
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ApiError(f"malformed response: {raw[:200]!r}") from e
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise ApiError(f"error in response: {msg}", body=raw, provider=classify_provider_error(None, None, data))
    return StreamChunk(data=data if isinstance(data, dict) else {}, raw=raw)


def _error_message(status: int, text: str) -> str:
    detail = text.strip()
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            detail = err.get("message") or err.get("detail") or json.dumps(err)
        elif isinstance(err, str):
            detail = err
    except (json.JSONDecodeError, AttributeError):
        pass
    return f"HTTP {status}: {detail[:500]}"


def _sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


# --------------------------------------------------------------------------- #
# Generation runner: stream + thinking parser + abort
# --------------------------------------------------------------------------- #


async def run_generation(
    client: ApiClient,
    body: Mapping[str, Any],
    *,
    endpoint: str = "chat/completions",
    thinking: ThinkingConfig | None = None,
    on_event: Callable[[ParseEvent], Any] | None = None,
    abort: asyncio.Event | None = None,
    resume: str | None = None,
) -> GenerationResult:
    """Run one streamed generation. Never raises for API/network errors.

    `abort.set()` stops the stream; the result has status "aborted" and the
    partial text in `parsed` (the caller keeps it only if the user asks).
    `resume` is passed to the thinking parser (Generate More, see thinking.py).
    """
    parser = ThinkingParser(thinking, resume=resume)
    result = GenerationResult(status="completed", parsed=ParsedOutput("", None), started=time.time())
    t0 = time.perf_counter()

    def handle(events: list[ParseEvent]) -> None:
        if events and result.first_token_s is None:
            result.first_token_s = time.perf_counter() - t0
        if on_event:
            for ev in events:
                on_event(ev)

    stream = client.stream(endpoint, body)
    next_chunk: asyncio.Task | None = None
    abort_wait: asyncio.Task | None = asyncio.create_task(abort.wait()) if abort else None
    try:
        while True:
            next_chunk = asyncio.ensure_future(stream.__anext__())
            if abort_wait is not None:
                done, _ = await asyncio.wait({next_chunk, abort_wait}, return_when=asyncio.FIRST_COMPLETED)
                if abort_wait in done:
                    result.status = "aborted"
                    break
            try:
                chunk = await next_chunk
            except StopAsyncIteration:
                break
            result.raw_chunks.append(chunk.raw)
            handle(parser.feed_delta(chunk.delta))
            if chunk.finish_reason:
                result.finish_reason = chunk.finish_reason
            if chunk.usage:
                result.usage = chunk.usage
    except ApiError as e:
        result.status = "error"
        result.error = str(e)
        result.error_status = e.status
        result.connection_lost = isinstance(e.__cause__, httpx.TransportError)
        result.provider_error = e.provider
    finally:
        if next_chunk is not None and not next_chunk.done():
            next_chunk.cancel()
            try:
                await next_chunk
            except (asyncio.CancelledError, StopAsyncIteration, ApiError):
                pass
        if abort_wait is not None and not abort_wait.done():
            abort_wait.cancel()
        await stream.aclose()

    handle(parser.finish())
    result.parsed = parser.result()
    result.total_s = time.perf_counter() - t0
    return result
