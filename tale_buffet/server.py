"""FastAPI app: a thin HTTP layer over Session, plus the static UI.

Run with:  python -m tale_buffet   (serves on http://127.0.0.1:8000)
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from pydantic import BaseModel

from .client import ApiError
from .config import CONNECTION_TEMPLATES
from . import __version__
from .paths import resource
from .session import Session, SessionError

STATIC_DIR = resource("tale_buffet", "static")  # a packaged build: its internal folder (paths.resource_root)
# The UI files change between versions: the browser must revalidate them on
# every load (cheap, via ETag / Last-Modified) instead of using a stale copy.
NO_CACHE = {"Cache-Control": "no-cache"}


# Host names the app answers to (the `Host` header, without the port). The app
# holds API keys and has no login, so it must not answer a web page that reaches
# it under another name (DNS rebinding) or from another site.
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")

# The largest request body the app reads (an import, a library file): bodies
# are read whole into memory, several copies while parsing.
MAX_BODY_BYTES = 100 * 1024 * 1024
TOO_LARGE = "This file is larger than 100 MB, the most Tale Buffet accepts"


def _host_name(netloc: str) -> str:
    """`host:port` -> `host`, lower case (an IPv6 address keeps its brackets)."""
    netloc = netloc.strip().lower()
    if netloc.startswith("["):
        return netloc[: netloc.find("]") + 1]
    return netloc.rsplit(":", 1)[0] if ":" in netloc else netloc


class LocalOnly:
    """Refuses requests that do not come from the app's own page.

    - `Host` must be one of the allowed names. A page on another domain whose
      name was re-pointed at 127.0.0.1 still sends its own name here.
    - `Origin`, when the browser sends one (every POST, and cross-site GETs),
      must be this app's own address: other sites cannot post to the API.
    Requests without an Origin (curl, scripts, plain page loads) pass.
    Plain ASGI, so streaming responses are not wrapped or buffered.
    """

    def __init__(self, app: Any, allowed_hosts: tuple[str, ...]):
        self.app = app
        self.allowed = {h.lower() for h in allowed_hosts}

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k: v for k, v in scope.get("headers") or []}
        host = headers.get(b"host", b"").decode("latin-1").strip().lower()
        origin = headers.get(b"origin")
        problem = None
        if _host_name(host) not in self.allowed:
            problem = f"this app does not answer to the host name {host!r}"
        elif origin is not None:
            netloc = origin.decode("latin-1").strip().lower().partition("://")[2]
            if netloc != host:
                problem = "requests from other sites are not accepted"
        if problem is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "http":
            await JSONResponse({"error": problem}, status_code=403)(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})


class ReadOnlyWrites:
    """Refuses a POST to a route in `WRITES` with HTTP 409 while the document
    it writes is read-only (newer format, SPEC section 4.5), before any
    endpoint runs. Plain ASGI and inside `LocalOnly`, like `BodyLimit`, so
    another site's request is refused there first and streams pass unwrapped."""

    def __init__(self, app: Any, session: Session):
        self.app = app
        self.session = session

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        what = WRITES.get(scope["path"]) if scope["type"] == "http" and scope["method"] == "POST" else None
        reason = self.session.read_only_refusal(what) if what else None
        if reason:
            await JSONResponse({"error": reason}, status_code=409)(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class BodyLimit:
    """Refuses request bodies over `limit` bytes with HTTP 413, before any
    endpoint runs (so nothing is changed, principle 5).

    `Content-Length` is checked when present; the body is also counted while
    it is read, because a chunked body has no length. The body is read here
    first and then handed on unchanged; later messages (the client
    disconnecting during a stream) pass straight through."""

    def __init__(self, app: Any, limit: int | None = None):
        self.app = app
        self._limit = limit

    @property
    def limit(self) -> int:
        return MAX_BODY_BYTES if self._limit is None else self._limit

    async def _refuse(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        await JSONResponse({"error": TOO_LARGE}, status_code=413)(scope, receive, send)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for k, v in scope.get("headers") or []:
            if k == b"content-length":
                try:
                    declared = int(v)
                except ValueError:
                    declared = 0
                if declared > self.limit:
                    await self._refuse(scope, receive, send)
                    return
        messages: list[dict[str, Any]] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break  # disconnected: the app sees that too
            size += len(message.get("body", b""))
            if size > self.limit:
                await self._refuse(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        buffered = iter(messages)

        async def replay() -> dict[str, Any]:
            for message in buffered:
                return message
            return await receive()

        await self.app(scope, replay, send)


class UIStaticFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.update(NO_CACHE)
        return response


class ConfigureBody(BaseModel):
    connection: str | None = None
    mode: str | None = None
    model: str | None = None
    max_tokens: int | None = None
    context_size: int | None = None


class GenerateBody(BaseModel):
    action: str = "send"
    input: str = ""
    critique: str = ""  # guided_retry
    notes: str = ""  # guided_retry: knowledge notes
    template: str | None = None  # guided_retry: this request only (None: the session's)
    direction: str = ""  # the direction box (section 5): this reply only
    node_id: str | None = None  # end_scene: the turn where the scene ends (default: the cursor); redo_summary: the ending; summarize: the range's last turn
    scene: str | None = None  # redo_summary: the scene of the ending (default: the open one)
    pov: dict[str, Any] | None = None  # pov_convert: {mode, name, card_id}; `template` is its template
    # One-off requests: Change for this request ({model, thinking, effort}; section 21).
    run: dict[str, Any] | None = None


class ImportBody(BaseModel):
    filename: str | None = None
    data: Any


class AppendBody(BaseModel):
    field: str
    text: str
    guard: str | None = None  # the tale the page shows (state.tale.guard)


class ScriptsBody(BaseModel):
    scripts: dict[str, Any]
    guard: str | None = None  # the tale the page shows (state.tale.guard)


class CardIdBody(BaseModel):
    id: str


class PackagePreviewBody(BaseModel):
    location: str
    ref: str = ""


class PackageInstallBody(BaseModel):
    location: str
    ref: str = ""
    commit: str = ""
    hooks: dict[str, dict[str, str]] | None = None
    name: str = ""
    script_id: str | None = None  # use it for this script once installed
    add_script: bool = False  # or: a new script at the end of the list runs it (Install and use)
    guard: str | None = None  # with add_script: the tale (or chronicle) the page shows


class BuiltinInstallBody(BaseModel):
    id: str
    commit: str
    script_id: str | None = None  # use it for this script once installed
    add_script: bool = False  # or: a new script at the end of the list runs it (Install and use)
    guard: str | None = None


class AddScriptBody(BaseModel):
    id: str  # an installed package commit (Manage scripts › Use script)
    commit: str
    guard: str | None = None


class MissingBuiltinBody(BaseModel):
    script_id: str


class FromCodeBody(BaseModel):
    name: str
    library: str = ""
    input: str = ""
    context: str = ""
    output: str = ""
    based_on: str = ""
    notes: str = ""
    add_script: bool = False  # Add script from code…: a new script in the open tale runs it
    guard: str | None = None  # the tale the page shows (state.tale.guard)


class UsePackageBody(BaseModel):
    script_id: str
    id: str
    commit: str


class ScriptIdBody(BaseModel):
    script_id: str


class UpdateBody(BaseModel):
    script_id: str
    commit: str


class ExportLiteBody(BaseModel):
    instructions: str = "omit"  # "omit" | "system" (section 15)


class ExportCardsBody(BaseModel):
    script_cards: bool = False


class ExportTextBody(BaseModel):
    scope: dict[str, Any] | None = None
    options: dict[str, Any] | None = None  # None: the remembered ones
    remember: bool = False  # keep these options for next time (Download / Copy)


class RemovePackagesBody(BaseModel):
    refs: list[dict[str, str]] | None = None  # None: every unused one


class WorldInfoAddBody(BaseModel):
    content: str
    title: str = ""
    guard: str | None = None  # the tale the page shows (state.tale.guard)


class ViewBody(BaseModel):
    view: str


class NewChatBody(BaseModel):
    attach: bool = True


class ChatIdBody(BaseModel):
    id: str


class ChatUpdateBody(BaseModel):
    title: str | None = None
    system_prompt: str | None = None
    reference: dict[str, Any] | None = None
    attached: str | dict[str, Any] | None = None  # a tale name, or {kind, name, scene} (2026-11-30)
    detach: bool = False
    guard: str | None = None  # the chat the page shows (state.chat.guard)


class ChatCopyBody(BaseModel):
    field: str  # plot_essentials | authors_note | summary | world_info | outline
    text: str
    guard: str | None = None  # the chat the page shows
    # {kind, name, scene?}: the picker's choice; None: the chat's attachment
    # (refused for an unattached chat, section 16, 2026-12-13).
    target: dict[str, Any] | None = None


class PovCardsAcceptBody(BaseModel):
    entries: list[dict[str, Any]]  # [{id, content}]
    guard: str | None = None  # the tale's or the chronicle's (the view's document)


class ChatGuardBody(BaseModel):
    guard: str | None = None
    target: dict[str, Any] | None = None  # → Story input to a chronicle (as in ChatCopyBody)


class ChronicleNameBody(BaseModel):
    name: str


class ChronicleNewBody(BaseModel):
    title: str = ""


class ChronicleUpdateBody(BaseModel):
    title: str | None = None
    instructions: str | None = None
    planning_prompt: str | None = None
    continuity_turns: int | None = None
    notes: str | None = None
    guard: str | None = None


class ChronicleImportBody(BaseModel):
    data: Any
    filename: str | None = None


class TitleOptBody(BaseModel):
    title: str | None = None


class PlanningPromptBody(BaseModel):
    prompt: str | None = None  # None: the built-in one


class ExportChronicleBody(BaseModel):
    scope: dict[str, Any] | None = None
    options: dict[str, Any] | None = None
    remember: bool = False


class SceneIdBody(BaseModel):
    id: str


class SceneTabBody(BaseModel):
    tab: str


class SceneUpdateBody(BaseModel):
    id: str
    mode: str | None = None
    context: dict[str, Any] | None = None
    guard: str | None = None
    at: str | None = None  # the story turn the page's copy of the context shows the values at (summary layer)


class SceneRenameBody(BaseModel):
    id: str
    title: str


class SummarizeRangeBody(BaseModel):
    end: str | None = None  # the range's last turn (None: the default, about half of the sent history)


class SummaryAcceptBody(BaseModel):
    first: str
    last: str
    summary: str = ""
    wi_edits: list[dict[str, Any]] = []  # the checked World Info edits, applied to the story's World Info
    plot_essentials: str | None = None  # the new Plot Essentials (None: unchanged)
    guard: str | None = None


class SummaryEditBody(BaseModel):
    node: str
    text: str = ""
    guard: str | None = None


class SummaryRemoveBody(BaseModel):
    node: str
    guard: str | None = None


class SummaryLayerBody(BaseModel):
    action: str  # "permanent" | "drop"
    what: str  # "plot_essentials" or a card id
    at: str | None = None
    guard: str | None = None


class SceneEndBody(BaseModel):
    scene: str
    leaf: str
    summary: str = ""
    wi_suggestions: str = ""
    next_title: str = ""
    wi_edits: list[dict[str, Any]] = []  # the checked World Info edits, applied to the next scene
    guard: str | None = None


class SceneNextBody(BaseModel):
    scene: str
    leaf: str
    title: str = ""
    wi_edits: list[dict[str, Any]] = []  # the ending's stored edits the user kept checked


class SceneRedoBody(BaseModel):
    scene: str
    leaf: str
    summary: str = ""
    wi_suggestions: str = ""
    wi_edits: list[dict[str, Any]] = []
    next_title: str = ""  # the new next scene's title, when next scenes already started from the ending
    guard: str | None = None


class SceneStartBody(BaseModel):
    scene: str


class SceneRestoreBody(BaseModel):
    scene: str
    fields: list[str] = []
    restore: list[str] = []  # card ids changed or deleted since the scene start
    remove: list[str] = []  # card ids added since
    guard: str | None = None


class SceneOutlineBody(BaseModel):
    scene: str
    beats: list[dict[str, Any]] | None = None  # the edited list
    text: str | None = None  # or a text made into beats (→ Outline)
    how: str = "replace"  # with text: replace / append
    guard: str | None = None


class SceneBeatBody(BaseModel):
    scene: str
    n: int
    status: str = "done"
    up_to: bool = False  # Done up to here: this beat done, earlier ones not done skipped
    node_id: str | None = None  # default: the story's cursor
    guard: str | None = None


class MeterBody(BaseModel):
    input: str = ""
    direction: str = ""  # the direction box, counted like a Send would send it


class PovSetBody(BaseModel):
    pov: dict[str, Any]
    guard: str | None = None


class PovAcceptBody(BaseModel):
    accepted: dict[str, Any]  # {mode, name, card_id, fields: {...}, card: {title, keys, content} | null}
    guard: str | None = None


class CreatorNewBody(BaseModel):
    kind: str  # tale | chronicle
    title: str = ""


class CreatorOpenBody(BaseModel):
    kind: str  # tale (the open one) | chronicle (a scene of the open one)
    scene: str | None = None  # default: the open scene


class SampleBody(BaseModel):
    kind: str  # tale | chronicle


class CreatorAcceptBody(BaseModel):
    accepted: dict[str, Any]  # {fields: {key: text}, wi_edits: [...], pov: {mode, name} | null, outline: [...] | null}
    guard: str | None = None  # the chat the page shows


class GuidedTemplateBody(BaseModel):
    template: str | None = None  # None: the built-in template
    save_default: bool = False


class SettingBody(BaseModel):
    key: str
    value: Any = None


class SettingKeyBody(BaseModel):
    key: str


class RequestRunBody(BaseModel):
    action: str
    run: dict[str, Any] | None = None  # Change for this request (None: Settings' values)


class BranchNewBody(BaseModel):
    name: str = ""
    node_id: str | None = None


class BranchIdBody(BaseModel):
    id: str


class BranchRenameBody(BaseModel):
    id: str
    name: str


class ConnectionSaveBody(BaseModel):
    connection: dict[str, Any]
    replace_id: str | None = None
    api_key: str | None = None  # None: leave the key as it is; "": remove it


class ConnectionIdBody(BaseModel):
    id: str


class ConnectionTestBody(BaseModel):
    id: str
    model: str | None = None  # also check thinking with this model (one short request)


class LibraryBody(BaseModel):
    data: Any


class NodeBody(BaseModel):
    node_id: str


class SiblingBody(BaseModel):
    node_id: str
    index: int


class EditBody(BaseModel):
    node_id: str
    content: str


class PartialBody(BaseModel):
    keep: bool


class NewBody(BaseModel):
    title: str = ""


class NameBody(BaseModel):
    name: str


class TitleBody(BaseModel):
    title: str
    guard: str | None = None  # the tale the page shows (state.tale.guard)


class DuplicateBody(BaseModel):
    title: str | None = None


class ThinkingBody(BaseModel):
    on: bool | None = None
    effort: str | None = None  # "" clears it


class PresetSaveBody(BaseModel):
    preset: dict[str, Any]
    replace_id: str | None = None


class PresetIdBody(BaseModel):
    id: str


class PresetMoveBody(BaseModel):
    id: str
    delta: int


class LoggingBody(BaseModel):
    on: bool


class OverrideBody(BaseModel):
    id: str | None = None


class RerunBody(BaseModel):
    model: str | None = None  # None: Keep retrying (the same model)


def _sse(event: dict[str, Any]) -> str:
    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"


async def sse_stream(first: dict[str, Any], events: AsyncIterator[dict[str, Any]]) -> AsyncIterator[str]:
    """The generation events as SSE.

    If the browser goes away (reload, closed tab), the server stops iterating
    this stream; closing `events` explicitly runs the session's cleanup (abort
    the request, clear `generating`). Otherwise the generation would stay
    paused, and "running", until the app is restarted.
    """
    try:
        yield _sse(first)
        async for ev in events:
            yield _sse(ev)
    finally:
        await events.aclose()  # type: ignore[attr-defined]


# Routes that change a document, and which one: "view" is the current view's
# (story: the tale, chat, chronicle). Refused with 409 while that document is
# read-only, a file of a newer format version (SPEC section 4.5). Viewing
# (Undo/Redo, versions, branch and scene switches, the top bar) stays allowed:
# it changes nothing on disk.
WRITES: dict[str, str] = {
    **dict.fromkeys((
        "/api/generate", "/api/rerun", "/api/partial", "/api/edit", "/api/delete", "/api/trim_runaway",
        "/api/branch/new", "/api/branch/rename", "/api/branch/delete",
        "/api/scripts", "/api/scripts/add", "/api/scripts/package", "/api/scripts/update", "/api/world_info/adopt",
        "/api/summarize/accept", "/api/summary/edit", "/api/summary/remove", "/api/summary/layer",
        "/api/pov/cards/accept",
    ), "view"),
    **dict.fromkeys((
        "/api/context", "/api/context/append", "/api/world_info/add", "/api/title", "/api/tale/save",
        "/api/pov/set", "/api/pov/convert/accept", "/api/tale/convert",
    ), "tale"),
    "/api/chat/update": "chat",
    **dict.fromkeys((
        "/api/chronicle/update", "/api/scene/update", "/api/scene/rename", "/api/scene/delete", "/api/scene/end",
        "/api/scene/next", "/api/scene/redo_summary", "/api/scene/start/restore", "/api/scene/outline",
        "/api/scene/beat", "/api/scene/hint_dismiss",
    ), "chronicle"),
}
# Not listed: /api/chat/copy writes into the tale or chronicle it names (or
# the chat is about), open or not: `chat_copy` checks that one.


def create_app(session: Session, *, allowed_hosts: tuple[str, ...] | None = None) -> FastAPI:
    """`allowed_hosts`: the host names the app answers to (default: LOCAL_HOSTS)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await session.close()

    app = FastAPI(title="Tale Buffet", lifespan=lifespan)
    app.state.session = session
    app.add_middleware(ReadOnlyWrites, session=session)  # added first: the innermost
    app.add_middleware(BodyLimit)
    app.add_middleware(LocalOnly, allowed_hosts=tuple(allowed_hosts or LOCAL_HOSTS))

    @app.exception_handler(SessionError)
    async def session_error(request: Request, exc: SessionError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=502)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)

    @app.get("/api/ping")
    async def ping() -> dict[str, Any]:
        # A second start asks whoever holds the port whether it is Tale Buffet (__main__.port_status).
        return {"app": "tale-buffet", "version": __version__}

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        return session.view()

    @app.post("/api/configure")
    async def configure(body: ConfigureBody) -> dict[str, Any]:
        session.configure(**body.model_dump())
        return session.view()

    @app.get("/api/models")
    async def models(q: str = "", refresh: bool = False) -> dict[str, Any]:
        return await session.models(q, refresh=refresh)

    @app.post("/api/generate")
    async def generate(body: GenerateBody) -> StreamingResponse:
        events = session.generate(
            body.action, body.input, critique=body.critique, notes=body.notes, template=body.template,
            direction=body.direction, node_id=body.node_id, scene_id=body.scene, pov=body.pov, run=body.run,
        )
        return await _stream_events(events)

    @app.post("/api/rerun")
    async def rerun(body: RerunBody) -> StreamingResponse:
        """Keep retrying / Switch model after the provider stayed busy (section 7)."""
        return await _stream_events(session.rerun_failed(body.model))

    async def _stream_events(events: AsyncIterator[dict[str, Any]]) -> StreamingResponse:
        first = await events.__anext__()  # raises SessionError before streaming starts

        return StreamingResponse(
            sse_stream(first, events),
            media_type="text/event-stream",
            # nosniff: Chromium otherwise holds back the first ~1 KB of the
            # response (MIME sniffing), so the "start" event would only arrive
            # together with the model's first tokens.
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff"},
        )

    @app.post("/api/tale/import")
    async def import_tale(body: ImportBody) -> dict[str, Any]:
        result = session.import_tale(body.data, body.filename)
        return {"import": result, "state": session.view()}

    @app.post("/api/context/append")
    async def append_context(body: AppendBody) -> dict[str, Any]:
        session.append_to_context(body.field, body.text, guard=body.guard)
        return {"state": session.view(), "context": session.context_dict()}

    @app.post("/api/world_info/add")
    async def add_world_info(body: WorldInfoAddBody) -> dict[str, Any]:
        entry = session.add_world_info(body.content, body.title, guard=body.guard)
        return {"state": session.view(), "context": session.context_dict(), "entry": entry.to_dict()}

    @app.get("/api/scripts")
    async def get_scripts() -> dict[str, Any]:
        return session.scripts_view()

    @app.post("/api/scripts")
    async def set_scripts(body: ScriptsBody) -> dict[str, Any]:
        session.set_scripts(body.scripts, guard=body.guard)
        return {"state": session.view(), "scripts": session.scripts_view()}

    # Script packages (section 18). Looking up and installing use the network
    # or git: they run in a thread so the page stays responsive.

    @app.get("/api/packages")
    async def get_packages() -> dict[str, Any]:
        return session.packages_view()

    @app.post("/api/packages/preview")
    async def package_preview(body: PackagePreviewBody) -> dict[str, Any]:
        return await asyncio.to_thread(session.package_preview, body.location, body.ref)

    @app.post("/api/packages/install")
    async def package_install(body: PackageInstallBody) -> dict[str, Any]:
        pkg = await asyncio.to_thread(session.install_package, body.location, body.ref, body.hooks, body.name, body.commit)
        if body.script_id:
            session.use_package(body.script_id, pkg["id"], pkg["source"]["commit"])
        elif body.add_script:
            pkg = {**pkg, "script_id": session.add_package_script(pkg["id"], pkg["source"]["commit"], body.guard)}
        return {"package": pkg, "packages": session.packages_view(), "state": session.view(),
                "scripts": session.scripts_view()}

    @app.post("/api/packages/install_builtin")
    async def package_install_builtin(body: BuiltinInstallBody) -> dict[str, Any]:
        pkg = await asyncio.to_thread(session.install_builtin, body.id, body.commit)
        if body.script_id:
            session.use_package(body.script_id, pkg["id"], pkg["source"]["commit"])
        elif body.add_script:
            pkg = {**pkg, "script_id": session.add_package_script(pkg["id"], pkg["source"]["commit"], body.guard)}
        return {"package": pkg, "packages": session.packages_view(), "state": session.view(),
                "scripts": session.scripts_view()}

    @app.post("/api/scripts/install_builtin")
    async def script_install_builtin(body: MissingBuiltinBody) -> dict[str, Any]:
        pkg = session.install_missing_builtin(body.script_id)
        return {"package": pkg, "state": session.view(), "scripts": session.scripts_view()}

    @app.post("/api/packages/from_code")
    async def package_from_code(body: FromCodeBody) -> dict[str, Any]:
        code = {"library": body.library, "input": body.input, "context": body.context, "output": body.output}
        pkg = session.package_from_code(body.name, code, body.based_on, body.notes, add_script=body.add_script,
                                         guard=body.guard)
        return {"package": pkg, "packages": session.packages_view(), "state": session.view(),
                "scripts": session.scripts_view()}

    @app.post("/api/packages/remove")
    async def packages_remove(body: RemovePackagesBody) -> dict[str, Any]:
        removed = session.remove_packages(body.refs)
        cache = session.remove_unused_cache() if body.refs is None else []  # Remove unused only
        return {"removed": removed, "cache_removed": len(cache), "packages": session.packages_view()}

    @app.post("/api/scripts/add")
    async def add_script(body: AddScriptBody) -> dict[str, Any]:
        script_id = session.add_package_script(body.id, body.commit, body.guard)
        return {"script_id": script_id, "state": session.view(), "scripts": session.scripts_view()}

    @app.post("/api/scripts/package")
    async def use_package(body: UsePackageBody) -> dict[str, Any]:
        session.use_package(body.script_id, body.id, body.commit)
        return {"state": session.view(), "scripts": session.scripts_view()}

    @app.post("/api/scripts/updates")
    async def script_updates(body: ScriptIdBody) -> dict[str, Any]:
        return await asyncio.to_thread(session.package_updates, body.script_id)

    @app.post("/api/scripts/update")
    async def script_update(body: UpdateBody) -> dict[str, Any]:
        pkg = await asyncio.to_thread(session.install_update, body.script_id, body.commit)
        session.use_package(body.script_id, pkg["id"], pkg["source"]["commit"])
        return {"package": pkg, "state": session.view(), "scripts": session.scripts_view()}

    @app.post("/api/world_info/adopt")
    async def adopt_card(body: CardIdBody) -> dict[str, Any]:
        entry = session.adopt_script_card(body.id)
        # In the Chronicles view the card went into the open scene's World Info.
        context = session.scene.context.to_dict() if session.view_mode == "chronicle" else session.context_dict()
        return {"state": session.view(), "context": context, "scripts": session.scripts_view(),
                "entry": entry.to_dict()}

    @app.post("/api/view")
    async def set_view(body: ViewBody) -> dict[str, Any]:
        session.set_view(body.view)
        return session.view()

    @app.get("/api/chats")
    async def chats() -> dict[str, Any]:
        return {"chats": session.list_chats(), "current": session.chat_id, "tale": session.tale_name,
                "tale_title": session.tale.title, "chronicle": session.chronicle_name,
                "chronicle_title": session.chronicle.title}

    @app.post("/api/chat/new")
    async def new_chat(body: NewChatBody) -> dict[str, Any]:
        session.new_chat(attach=body.attach)
        return session.view()

    @app.post("/api/chat/open")
    async def open_chat(body: ChatIdBody) -> dict[str, Any]:
        session.open_chat(body.id)
        return session.view()

    @app.post("/api/chat/delete")
    async def delete_chat(body: ChatIdBody) -> dict[str, Any]:
        session.delete_chat(body.id)
        return session.view()

    @app.post("/api/chat/duplicate")
    async def duplicate_chat() -> dict[str, Any]:
        """A copy of the open chat (a newer one's, in this version's format: section 4.5)."""
        session.duplicate_chat()
        return session.view()

    @app.post("/api/chat/update")
    async def update_chat(body: ChatUpdateBody) -> dict[str, Any]:
        session.update_chat(**body.model_dump())
        return session.view()

    @app.get("/api/chat/copy_targets")
    async def chat_copy_targets() -> dict[str, Any]:
        """The picker of an unattached chat's copies: every tale and chronicle (section 16)."""
        return session.copy_targets()

    @app.post("/api/chat/copy")
    async def chat_copy(body: ChatCopyBody) -> dict[str, Any]:
        """Copy chat text into a tale or chronicle scene: the target, else the chat's attachment (section 16)."""
        result = session.chat_copy(body.field, body.text, target=body.target, guard=body.guard)
        out = {**result, "state": session.view()}
        if result["kind"] == "tale" and result["open"]:
            out["context"] = session.context_dict()  # the values at the open tale's cursor now
        return out

    @app.post("/api/chat/to_scene")
    async def chat_to_scene(body: ChatGuardBody) -> dict[str, Any]:
        """→ Story input to a chronicle: the scene's Play tab."""
        result = session.chat_to_scene_input(target=body.target, guard=body.guard)
        return {**result, "state": session.view()}

    # ---- the Creator (SPEC section 22) ---------------------------------- #

    @app.post("/api/creator/new")
    async def creator_new(body: CreatorNewBody) -> dict[str, Any]:
        """+ New ▾ › With the Creator…: a new tale or chronicle and its Creator chat."""
        session.new_with_creator(body.kind, body.title)
        return session.view()

    @app.post("/api/creator/open")
    async def creator_open(body: CreatorOpenBody) -> dict[str, Any]:
        """Creator… in the Context / Scene tab: its latest Creator chat, or a new one."""
        session.open_creator(body.kind, body.scene)
        return session.view()

    @app.post("/api/sample/open")
    async def sample_open(body: SampleBody) -> dict[str, Any]:
        """Open sample…: a copy of Still Water in the data folder, opened."""
        name = session.open_sample(body.kind)
        return {"saved_as": name, "state": session.view()}

    @app.post("/api/creator/accept")
    async def creator_accept(body: CreatorAcceptBody) -> dict[str, Any]:
        """Accept the reviewed Propose changes rows (one save)."""
        result = session.accept_creator(body.accepted, guard=body.guard)
        return {**result, "state": session.view()}

    # ---- chronicles (SPEC section 20) ----------------------------------- #

    @app.get("/api/chronicles")
    async def chronicles() -> dict[str, Any]:
        return {"chronicles": session.list_chronicles(), "current": session.chronicle_name}

    @app.post("/api/chronicle/new")
    async def new_chronicle(body: ChronicleNewBody) -> dict[str, Any]:
        session.new_chronicle(body.title)
        return session.view()

    @app.post("/api/chronicle/open")
    async def open_chronicle(body: ChronicleNameBody) -> dict[str, Any]:
        session.open_chronicle(body.name)
        return session.view()

    @app.post("/api/chronicle/delete")
    async def delete_chronicle(body: ChronicleNameBody) -> dict[str, Any]:
        session.delete_chronicle(body.name)
        return session.view()

    @app.post("/api/chronicle/update")
    async def update_chronicle(body: ChronicleUpdateBody) -> dict[str, Any]:
        session.update_chronicle(**body.model_dump())
        return session.view()

    @app.get("/api/chronicle/export")
    async def export_chronicle() -> dict[str, Any]:
        return session.export_chronicle()

    @app.post("/api/chronicle/export_story_cards")
    async def chronicle_export_story_cards(body: ExportCardsBody) -> dict[str, Any]:
        return session.export_chronicle_story_cards(body.script_cards)

    @app.post("/api/chronicle/import")
    async def import_chronicle(body: ChronicleImportBody) -> dict[str, Any]:
        result = session.import_chronicle(body.data, body.filename)
        return {"state": session.view(), "import": result}

    @app.post("/api/chronicle/duplicate")
    async def duplicate_chronicle(body: TitleOptBody) -> dict[str, Any]:
        session.duplicate_chronicle(body.title)
        return session.view()

    @app.post("/api/tale/convert")
    async def convert_tale(body: TitleOptBody) -> dict[str, Any]:
        result = session.convert_tale_to_chronicle(body.title)
        return {"state": session.view(), "convert": result}

    @app.post("/api/planning_prompt")
    async def planning_prompt(body: PlanningPromptBody) -> dict[str, Any]:
        session.set_planning_prompt(body.prompt)
        return session.view()

    @app.post("/api/export_chronicle_text")
    async def export_chronicle_text(body: ExportChronicleBody) -> dict[str, Any]:
        return session.export_chronicle_text(body.scope, body.options, remember=body.remember)

    @app.post("/api/scene/open")
    async def open_scene(body: SceneIdBody) -> dict[str, Any]:
        session.open_scene(body.id)
        return session.view()

    @app.post("/api/scene/tab")
    async def scene_tab(body: SceneTabBody) -> dict[str, Any]:
        session.set_scene_tab(body.tab)
        return session.view()

    @app.post("/api/scene/update")
    async def update_scene(body: SceneUpdateBody) -> dict[str, Any]:
        session.update_scene(body.id, mode=body.mode, context=body.context, guard=body.guard, at=body.at)
        return session.view()

    @app.post("/api/scene/rename")
    async def rename_scene(body: SceneRenameBody) -> dict[str, Any]:
        session.rename_scene(body.id, body.title)
        return session.view()

    @app.post("/api/scene/delete")
    async def delete_scene(body: SceneIdBody) -> dict[str, Any]:
        session.delete_scene(body.id)
        return session.view()

    @app.post("/api/scene/end")
    async def end_scene(body: SceneEndBody) -> dict[str, Any]:
        session.accept_end_scene(body.scene, body.leaf, body.summary, body.wi_suggestions, body.next_title,
                                 wi_edits=body.wi_edits, guard=body.guard)
        return session.view()

    @app.post("/api/scene/next")
    async def next_scene(body: SceneNextBody) -> dict[str, Any]:
        session.new_next_scene(body.scene, body.leaf, body.title, body.wi_edits)
        return session.view()

    @app.post("/api/scene/redo_summary")
    async def redo_summary(body: SceneRedoBody) -> dict[str, Any]:
        # An ending with next scenes: a new version and a new next scene (`scene`, opened); else replaced in place.
        new = session.accept_redo_summary(body.scene, body.leaf, body.summary, body.wi_suggestions, body.wi_edits,
                                          body.next_title, guard=body.guard)
        return {"state": session.view(), "scene": new}

    @app.post("/api/scene/start")
    async def scene_start(body: SceneStartBody) -> dict[str, Any]:
        # Scene start…: the differences between the start snapshot and the scene now.
        return session.scene_start_view(body.scene)

    @app.post("/api/scene/start/restore")
    async def scene_start_restore(body: SceneRestoreBody) -> dict[str, Any]:
        session.restore_scene_start(body.scene, body.fields, body.restore, body.remove, guard=body.guard)
        return session.view()

    @app.post("/api/scene/outline")
    async def scene_outline(body: SceneOutlineBody) -> dict[str, Any]:
        session.set_scene_outline(body.scene, body.beats, text=body.text, how=body.how, guard=body.guard)
        return session.view()

    @app.post("/api/scene/beat")
    async def scene_beat(body: SceneBeatBody) -> dict[str, Any]:
        session.mark_beat(body.scene, body.n, body.status, body.node_id, up_to=body.up_to, guard=body.guard)
        return session.view()

    @app.post("/api/scene/hint_dismiss")
    async def scene_hint_dismiss(body: SceneIdBody) -> dict[str, Any]:
        session.dismiss_upkeep_hint(body.id)
        return session.view()

    # ---- Summarize older turns (2026-11-27) ---------------------------- #

    @app.post("/api/summarize/range")
    async def summarize_range(body: SummarizeRangeBody) -> dict[str, Any]:
        return session.summarize_info(body.end)

    @app.post("/api/summarize/accept")
    async def summarize_accept(body: SummaryAcceptBody) -> dict[str, Any]:
        session.accept_summary(body.first, body.last, body.summary, body.wi_edits, plot_essentials=body.plot_essentials,
                               guard=body.guard)
        return session.view()

    @app.post("/api/summarize/dismiss")
    async def summarize_dismiss() -> dict[str, Any]:
        session.dismiss_summarize()
        return session.view()

    @app.post("/api/summary/edit")
    async def summary_edit(body: SummaryEditBody) -> dict[str, Any]:
        session.edit_summary(body.node, body.text, guard=body.guard)
        return session.view()

    @app.post("/api/summary/remove")
    async def summary_remove(body: SummaryRemoveBody) -> dict[str, Any]:
        branch = session.remove_summary(body.node, guard=body.guard)
        return {"state": session.view(), "branch": branch}

    @app.post("/api/summary/layer")
    async def summary_layer(body: SummaryLayerBody) -> dict[str, Any]:
        # Make permanent / Drop the summary's version (Context, Scene and World Info tabs).
        session.summary_layer(body.action, body.what, at=body.at, guard=body.guard)
        return session.view()

    @app.post("/api/meter")
    async def meter(body: MeterBody) -> dict[str, Any]:
        return session.preview(body.input, body.direction)

    # Point of view on import (2026-11-30, section 15).
    @app.post("/api/pov/cards/accept")
    async def pov_cards_accept(body: PovCardsAcceptBody) -> dict[str, Any]:
        """Accept the second-person card run (section 15): the ticked entries' text."""
        changed = session.accept_pov_cards(body.entries, guard=body.guard)
        return {"changed": changed, "state": session.view()}

    @app.get("/api/pov/convert")
    async def pov_convert_info() -> dict[str, Any]:
        return session.pov_convert_info()

    @app.post("/api/pov/convert/template")
    async def pov_convert_template(body: GuidedTemplateBody) -> dict[str, Any]:
        session.set_pov_convert_template(body.template, save_default=body.save_default)
        return session.pov_convert_info()

    @app.post("/api/pov/set")
    async def pov_set(body: PovSetBody) -> dict[str, Any]:
        # Set without converting.
        session.set_pov_only(body.pov, guard=body.guard)
        return {"state": session.view(), "context": session.context_dict()}

    @app.post("/api/pov/convert/accept")
    async def pov_convert_accept(body: PovAcceptBody) -> dict[str, Any]:
        session.accept_pov_convert(body.accepted, guard=body.guard)
        return {"state": session.view(), "context": session.context_dict()}

    @app.post("/api/guided_retry/template")
    async def guided_template(body: GuidedTemplateBody) -> dict[str, Any]:
        session.set_guided_template(body.template, save_default=body.save_default)
        return session.view()

    # The field guide (section 22).
    @app.get("/api/guide")
    async def guide_view() -> dict[str, Any]:
        return session.guide.view()

    # Settings (section 21).
    @app.get("/api/settings")
    async def settings_view() -> dict[str, Any]:
        return session.settings_view()

    @app.post("/api/settings/set")
    async def settings_set(body: SettingBody) -> dict[str, Any]:
        session.set_setting(body.key, body.value)
        return session.settings_view()

    @app.post("/api/settings/reset")
    async def settings_reset(body: SettingKeyBody) -> dict[str, Any]:
        session.set_setting(body.key, None)
        return session.settings_view()

    @app.post("/api/settings/reset_formats")
    async def settings_reset_formats() -> dict[str, Any]:
        """Reset to this version's format: settings, presets, config.json of a newer version (section 4.5)."""
        copies = session.reset_formats()
        return {**session.settings_view(), "copies": copies}

    @app.post("/api/request_run")
    async def request_run(body: RequestRunBody) -> dict[str, Any]:
        return session.request_run_info(body.action, body.run)

    @app.post("/api/request_run/save")
    async def request_run_save(body: RequestRunBody) -> dict[str, Any]:
        session.save_request_default(body.action, body.run or {})
        return session.request_run_info(body.action)

    @app.post("/api/abort")
    async def abort() -> dict[str, Any]:
        return {"aborted": session.abort()}

    @app.post("/api/partial")
    async def partial(body: PartialBody) -> dict[str, Any]:
        session.resolve_partial(body.keep)
        return session.view()

    @app.post("/api/undo")
    async def undo() -> dict[str, Any]:
        session.undo()
        return session.view()

    @app.post("/api/redo")
    async def redo() -> dict[str, Any]:
        session.redo()
        return session.view()

    @app.post("/api/sibling")
    async def sibling(body: SiblingBody) -> dict[str, Any]:
        session.select_sibling(body.node_id, body.index)
        return session.view()

    @app.post("/api/version_preview")
    async def version_preview(body: NodeBody) -> dict[str, Any]:
        # Versions (section 4.2): the path through another version; changes nothing.
        return session.version_preview(body.node_id)

    @app.post("/api/branch/new")
    async def branch_new(body: BranchNewBody) -> dict[str, Any]:
        session.new_branch(body.name, body.node_id)
        return session.view()

    @app.post("/api/branch/switch")
    async def branch_switch(body: BranchIdBody) -> dict[str, Any]:
        session.switch_branch(body.id)
        return session.view()

    @app.post("/api/branch/rename")
    async def branch_rename(body: BranchRenameBody) -> dict[str, Any]:
        session.rename_branch(body.id, body.name)
        return session.view()

    @app.post("/api/branch/delete")
    async def branch_delete(body: BranchIdBody) -> dict[str, Any]:
        session.delete_branch(body.id)
        return session.view()

    @app.get("/api/connections")
    async def connections() -> dict[str, Any]:
        return {"connections": session.connections_view(), "data_folder": session.data_folder_view(),
                "templates": CONNECTION_TEMPLATES, "version": __version__}

    @app.post("/api/connections/save")
    async def connection_save(body: ConnectionSaveBody) -> dict[str, Any]:
        profile = await session.save_connection(body.connection, replace_id=body.replace_id)
        if body.api_key is not None:
            await session.set_api_key(profile.id, body.api_key)
        return {"connections": session.connections_view(), "saved": profile.id, "state": session.view()}

    @app.post("/api/connections/delete")
    async def connection_delete(body: ConnectionIdBody) -> dict[str, Any]:
        await session.delete_connection(body.id)
        return {"connections": session.connections_view(), "state": session.view()}

    @app.post("/api/connections/test")
    async def connection_test(body: ConnectionTestBody) -> dict[str, Any]:
        return await session.test_connection(body.id, model=body.model or None)

    @app.post("/api/tale/duplicate")
    async def tale_duplicate(body: DuplicateBody) -> dict[str, Any]:
        session.duplicate_tale(body.title)
        return session.view()

    @app.get("/api/tale/export")
    async def tale_export() -> dict[str, Any]:
        return session.export_tale()

    @app.post("/api/tale/export_lite")
    async def tale_export_lite(body: ExportLiteBody) -> dict[str, Any]:
        return session.export_lite(body.instructions)

    @app.post("/api/tale/export_story_cards")
    async def tale_export_story_cards(body: ExportCardsBody) -> dict[str, Any]:
        return session.export_story_cards(body.script_cards)

    @app.post("/api/export_text")
    async def export_text(body: ExportTextBody) -> dict[str, Any]:
        return session.export_text(body.scope, body.options, remember=body.remember)

    @app.get("/api/library/export")
    async def library_export() -> dict[str, Any]:
        return session.export_library()

    @app.post("/api/library/import")
    async def library_import(body: LibraryBody) -> dict[str, Any]:
        return {"import": session.import_library(body.data), "state": session.view()}

    @app.post("/api/edit")
    async def edit(body: EditBody) -> dict[str, Any]:
        session.edit(body.node_id, body.content)
        return session.view()

    @app.post("/api/delete")
    async def delete(body: NodeBody) -> dict[str, Any]:
        session.delete(body.node_id)
        return session.view()

    @app.post("/api/trim_runaway")
    async def trim_runaway() -> dict[str, Any]:
        session.trim_runaway()
        return session.view()

    @app.get("/api/context")
    async def get_context() -> dict[str, Any]:
        # The values in effect at the cursor, and what the summaries set there
        # (`layer`; its `at` goes back with saves).
        return {**session.context_dict(), "layer": session.context_layer()}

    @app.post("/api/context")
    async def set_context(body: dict[str, Any], guard: str | None = None, at: str | None = None) -> dict[str, Any]:
        # `?guard=`: the tale the page shows (state.tale.guard); `?at=`: the turn
        # whose values (summary layer) the page's copy shows.
        session.update_context(body, guard=guard, at=at)
        return session.view()

    @app.post("/api/title")
    async def title(body: TitleBody) -> dict[str, Any]:
        session.set_title(body.title, guard=body.guard)
        return session.view()

    @app.get("/api/tales")
    async def tales() -> dict[str, Any]:
        return {"tales": session.list_tales(), "current": session.tale_name}

    @app.post("/api/tale/new")
    async def tale_new(body: NewBody) -> dict[str, Any]:
        session.new_tale(body.title)
        return session.view()

    @app.post("/api/tale/open")
    async def tale_open(body: NameBody) -> dict[str, Any]:
        session.open_tale(body.name)
        return session.view()

    @app.post("/api/tale/save")
    async def tale_save() -> dict[str, Any]:
        """Retry save: write the open tale to its own file again (after a failed autosave)."""
        session.save_tale()
        return session.view()

    @app.post("/api/tale/delete")
    async def tale_delete(body: NameBody) -> dict[str, Any]:
        session.delete_tale(body.name)
        return session.view()

    @app.post("/api/thinking")
    async def thinking(body: ThinkingBody) -> dict[str, Any]:
        session.set_thinking(body.on, body.effort)
        return session.view()

    @app.get("/api/presets")
    async def presets() -> dict[str, Any]:
        return session.presets_view()

    @app.post("/api/presets/save")
    async def preset_save(body: PresetSaveBody) -> dict[str, Any]:
        saved = session.save_preset(body.preset, replace_id=body.replace_id)
        return {"saved": saved["id"], **session.presets_view(), "state": session.view()}

    @app.post("/api/presets/delete")
    async def preset_delete(body: PresetIdBody) -> dict[str, Any]:
        session.delete_preset(body.id)
        return {**session.presets_view(), "state": session.view()}

    @app.post("/api/presets/copy_to_builtin")
    async def preset_copy_to_builtin(body: PresetIdBody) -> dict[str, Any]:
        session.copy_preset_to_builtin(body.id)
        return {**session.presets_view(), "state": session.view()}

    @app.post("/api/presets/move")
    async def preset_move(body: PresetMoveBody) -> dict[str, Any]:
        session.move_preset(body.id, body.delta)
        return {**session.presets_view(), "state": session.view()}

    @app.post("/api/presets/reload")
    async def preset_reload() -> dict[str, Any]:
        session.reload_presets()
        return {**session.presets_view(), "state": session.view()}

    @app.post("/api/preset_override")
    async def preset_override(body: OverrideBody) -> dict[str, Any]:
        session.set_preset_override(body.id)
        return session.view()

    @app.post("/api/logging")
    async def set_logging(body: LoggingBody) -> dict[str, Any]:
        session.set_write_logs(body.on)
        return session.view()

    @app.get("/api/inspector")
    async def inspector() -> dict[str, Any]:
        return {"record": session.last_record, "scripts": session.last_scripts}

    app.mount("/static", UIStaticFiles(directory=STATIC_DIR), name="static")
    return app
