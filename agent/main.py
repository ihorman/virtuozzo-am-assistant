"""FastAPI app for the Virtuozzo Application Management Assistant agent backend (docs/API-CONTRACT.md).

Routes:
- ``POST /api/chat``   — SSE stream (events exactly per the frozen contract)
- ``POST /api/answer`` — resolves a paused ``ask_user`` / ``confirm_action``
  or a clicked card action (additive v1.2 answer shape, see agent/README.md)
- ``GET /api/envs``    — proactive environment list for the panel env strip
  (compact ``env_name``/``domain``/``status``/``display_name`` rows)
- ``GET /api/context`` — echo of the last ``X-Vap-Context``
- ``GET /api/audit``   — mutation audit trail for the conversation
- ``GET /healthz``     — liveness + LLM configured (never echoes secrets)

The LLM endpoint is deployment-time configuration (``VAP_LLM_*`` env vars,
any OpenAI-compatible service) — nothing about a provider is hardcoded.

Wiring points for tests: ``create_app(llm_factory=..., transport=...,
verifier=...)`` injects a FakeLLM, the mock platform's ASGI transport and a
fake URL verifier, so the whole stack runs network-free.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from mcp.jelastic_client import (AuthFailedError, JelasticClient,
                                 JelasticError, SessionExpiredError)
from mcp.tools import AuthConfig, NoCredentialsError, execute_tool

from .config import Settings
from .conversation import AnswerMismatch, ConversationRegistry
from .events import END_OF_TURN, EventEmitter
from .insights import compute_insights
from .llm import LLMClient, LLMNotConfigured
from .loop import run_turn
from .tools import AgentTools

#: async (url) -> {"ok": bool, "status": Optional[int], "detail": str}
Verifier = Callable[[str], Awaitable[dict]]


async def default_verifier(url: str, timeout: float = 10.0) -> dict:
    """Fetch the deployed URL ('curl the env URL') and report reachability."""
    try:
        async with httpx.AsyncClient(timeout=timeout,
                                     follow_redirects=True) as client:
            response = await client.get(url)
    except httpx.TimeoutException:
        return {"ok": False, "status": None, "detail": "timed out"}
    except httpx.HTTPError as exc:
        return {"ok": False, "status": None, "detail": str(exc)[:200]}
    ok = 200 <= response.status_code < 400
    return {"ok": ok, "status": response.status_code,
            "detail": "" if ok else f"HTTP {response.status_code}"}


def _error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status)


#: numeric platform status codes -> stable lowercase words (live wire shapes
#: carry either a ``statusName`` or a numeric ``status``).
#: Verified empirically on VHC 8.15.1 (2026-12-01): 1 = running, 4 = sleeping
#: (the dashboard shows these envs as "Sleeping"). Codes 5/6/7 were invented
#: once and mislabeled a sleeping env as "deleting" - only verified codes
#: live here; anything else falls through as-is.
_STATUS_WORDS = {0: "stopped", 1: "running", 2: "sleeping", 4: "sleeping"}


def _status_word(env: dict) -> str:
    """One lowercase status word per env (``running``/``sleep``/``stopped``…)."""
    name = env.get("statusName")
    if isinstance(name, str) and name and not name.startswith("status_"):
        return name.lower()
    status = env.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        return _STATUS_WORDS.get(status, f"status_{status}")
    return "unknown"


def create_app(settings: Optional[Settings] = None, *,
               llm_factory: Optional[Callable[[], Any]] = None,
               transport: Optional[httpx.AsyncBaseTransport] = None,
               verifier: Optional[Verifier] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(title="Virtuozzo Application Management Assistant agent", version="0.1.0",
                  docs_url=None, redoc_url=None)
    registry = ConversationRegistry()
    app.state.settings = settings
    app.state.registry = registry
    app.state.llm_factory = llm_factory
    app.state.transport = transport
    app.state.verifier = verifier

    # -- global error handling -------------------------------------------
    # Every failure leaves this service as contract JSON (or an SSE error
    # event) — never a raw 500/traceback, never silence.

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_request: Request, exc: StarletteHTTPException):
        return _error("http_error", str(exc.detail or "request failed"),
                      exc.status_code)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        logging.getLogger("vam.agent").exception(
            "unhandled error on %s", request.url.path)
        return _error("internal_error", "internal assistant error", 500)

    # -- session preflight -------------------------------------------------
    # The platform session is validated BEFORE the turn starts so an expired
    # or invalid token gets one clear 401 instead of failing mid-flow.

    _session_cache: dict = {}   # (host, sha256(token)) -> (checked_at, result)
    _SESSION_TTL = 60.0

    async def _check_session(auth: AuthConfig) -> Optional[tuple]:
        """None when the session is good; else (code, message, http_status)."""
        import hashlib
        key = (auth.host, hashlib.sha256(auth.session.encode()).hexdigest())
        now = time.monotonic()
        cached = _session_cache.get(key)
        if cached and now - cached[0] < _SESSION_TTL:
            return cached[1]
        client = JelasticClient(auth.host, auth.session,
                                timeout=settings.tool_timeout,
                                transport=transport)
        try:
            await client.list_envs()
            result = None
        except SessionExpiredError:
            result = ("session_expired",
                      "your platform session has expired — re-open the "
                      "dashboard and sign in again", 401)
        except AuthFailedError:
            result = ("auth_failed",
                      "the platform rejected this session — re-open the "
                      "dashboard and sign in again", 401)
        except httpx.TimeoutException:
            result = ("platform_unreachable",
                      "the platform did not answer in time — try again in "
                      "a moment", 502)
        except httpx.HTTPError:
            result = ("platform_unreachable",
                      "the platform could not be reached — try again in "
                      "a moment", 502)
        except JelasticError as exc:
            # Unmapped platform codes still must not let a dead session
            # through: auth-shaped failures are rejected, the rest pass.
            if any(w in str(exc).lower()
                   for w in ("auth", "session", "not authenticated")):
                result = ("auth_failed",
                          "the platform rejected this session — re-open the "
                          "dashboard and sign in again", 401)
            else:
                result = None   # platform quirk, not auth: let the turn proceed
        finally:
            try:
                await client.aclose()
            except Exception:
                pass
        _session_cache[key] = (now, result)
        return result

    def _make_llm() -> Any:
        if llm_factory is not None:
            return llm_factory()
        return LLMClient.from_settings(settings)

    async def _make_verifier() -> Verifier:
        if verifier is not None:
            return verifier
        async def _verify(url: str) -> dict:
            return await default_verifier(url, settings.verify_timeout)
        return _verify

    # -- SSE turn machinery ------------------------------------------------

    async def _event_stream(queue: "asyncio.Queue") -> AsyncIterator[str]:
        while True:
            try:
                item = await asyncio.wait_for(
                    queue.get(), timeout=settings.keepalive_seconds)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            if item is END_OF_TURN:
                break
            yield item.encode()

    @app.post("/api/chat")
    async def chat(request: Request):
        try:
            auth = AuthConfig.from_headers(request.headers)
        except NoCredentialsError as exc:
            return _error("no_credentials", str(exc), 401)
        if not settings.llm_configured and llm_factory is None:
            return _error("llm_not_configured",
                          "no LLM endpoint configured: set VAP_LLM_BASE_URL "
                          "and VAP_LLM_MODEL", 503)
        session_issue = await _check_session(auth)
        if session_issue is not None:
            code, message, status = session_issue
            return _error(code, message, status)

        try:
            body = await request.json()
        except ValueError:
            return _error("bad_request", "request body must be JSON", 400)
        message = body.get("message") if isinstance(body, dict) else None
        if not isinstance(message, str) or not message.strip():
            return _error("bad_request",
                          "field [message] must be a non-empty string", 400)
        conversation_id = body.get("conversation_id")
        if conversation_id is not None and not isinstance(conversation_id,
                                                          str):
            return _error("bad_request",
                          "field [conversation_id] must be a string or null",
                          400)

        context = {}
        raw_context = request.headers.get("x-vap-context")
        if raw_context:
            try:
                parsed = json.loads(raw_context)
            except ValueError:
                return _error("bad_request",
                              "header X-Vap-Context must be JSON", 400)
            if not isinstance(parsed, dict):
                return _error("bad_request",
                              "header X-Vap-Context must be a JSON object",
                              400)
            context = parsed

        conv = registry.get_or_create(conversation_id)
        conv.supersede()               # a new message takes over the turn
        if context:
            conv.context = context

        queue: asyncio.Queue = asyncio.Queue()
        conv.begin_turn(queue)
        emitter = EventEmitter(queue)
        tools = AgentTools(auth, emitter, conv,
                           transport=transport,
                           timeout=settings.tool_timeout,
                           poll_interval=settings.poll_interval,
                           verifier=await _make_verifier())

        async def _run() -> None:
            llm = None
            try:
                llm = _make_llm()
                await run_turn(conversation=conv, emitter=emitter,
                               tools=tools, llm=llm,
                               user_message=message.strip(),
                               settings=settings)
            except LLMNotConfigured as exc:
                await emitter.error("llm_not_configured", str(exc))
            finally:
                if llm is not None and hasattr(llm, "aclose"):
                    try:
                        await llm.aclose()
                    except Exception:
                        pass
                await queue.put(END_OF_TURN)

        conv.turn_task = asyncio.create_task(_run())
        return StreamingResponse(
            _event_stream(queue),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache",
                     "X-Accel-Buffering": "no",
                     "X-Conversation-Id": conv.id})

    @app.post("/api/session/exchange")
    async def session_exchange(request: Request):
        """Trade an SSO authorization code for a platform session.

        The web UI signs in through the platform's own Keycloak realm (PKCE);
        no token is ever typed by hand. The code exchange and the
        signin-by-token call both happen here, server-side."""
        try:
            body = await request.json()
        except ValueError:
            return _error("bad_request", "request body must be JSON", 400)
        code = str(body.get("code") or "")
        verifier = str(body.get("code_verifier") or "")
        redirect_uri = str(body.get("redirect_uri") or "")
        platform_host = str(body.get("host") or "https://app.vhc.virtuozzo.com")
        auth_host = str(body.get("auth_host") or "https://auth.vhc.virtuozzo.com")
        realm = str(body.get("realm") or "platform")
        client_id = str(body.get("client_id") or "platform-public-client")
        if not code or not verifier or not redirect_uri:
            return _error("bad_request",
                          "code, code_verifier and redirect_uri are required",
                          400)
        async with httpx.AsyncClient(timeout=settings.tool_timeout,
                                     transport=transport) as client:
            token_resp = await client.post(
                f"{auth_host}/realms/{realm}/protocol/openid-connect/token",
                data={"grant_type": "authorization_code", "code": code,
                      "redirect_uri": redirect_uri,
                      "client_id": client_id, "code_verifier": verifier})
            if token_resp.status_code != 200:
                return _error("sso_exchange_failed",
                              "the identity provider refused the code "
                              "(expired?) - sign in again", 401)
            access = (token_resp.json() or {}).get("access_token") or ""
            if not access:
                return _error("sso_exchange_failed",
                              "no access token from the identity provider",
                              401)
            sign_resp = await client.post(
                f"{platform_host}/1.0/users/sso/rest/signinbytoken",
                data={"token": access})
            payload = sign_resp.json() if sign_resp.status_code == 200 else {}
            session = payload.get("session") or ""
            if not session:
                return _error("sso_exchange_failed",
                              "the platform did not accept the SSO token",
                              401)
        return JSONResponse({"session": session, "host": platform_host})

    @app.post("/api/answer")
    async def answer(request: Request):
        try:
            AuthConfig.from_headers(request.headers)
        except NoCredentialsError as exc:
            return _error("no_credentials", str(exc), 401)
        try:
            body = await request.json()
        except ValueError:
            return _error("bad_request", "request body must be JSON", 400)
        if not isinstance(body, dict):
            return _error("bad_request", "request body must be an object",
                          400)
        conv = registry.get(body.get("conversation_id"))
        if conv is None:
            return _error("bad_request",
                          "unknown conversation_id (or turn already ended)",
                          400)
        try:
            if "ask_id" in body:
                kind = conv.resolve(ask_id=body.get("ask_id"),
                                    answer=str(body.get("answer") or ""))
            elif "confirm_id" in body:
                kind = conv.resolve(confirm_id=body.get("confirm_id"),
                                    approved=bool(body.get("approved")))
            elif "action" in body:
                kind = conv.resolve(action=str(body.get("action") or ""),
                                    payload=body.get("payload")
                                    if isinstance(body.get("payload"), dict)
                                    else None)
            else:
                return _error("bad_request",
                              "body must carry [ask_id], [confirm_id] or "
                              "[action]", 400)
        except AnswerMismatch as exc:
            return _error("bad_request", str(exc), 400)
        return {"ok": True, "kind": kind}

    @app.get("/api/envs")
    async def get_envs(request: Request):
        """Proactive environment list for the panel env status strip.

        Same auth preflight as ``POST /api/chat`` (credentials -> session),
        then the ``envs_list`` tool path. Compact rows only; every failure
        leaves as contract JSON — never silent.
        """
        try:
            auth = AuthConfig.from_headers(request.headers)
        except NoCredentialsError as exc:
            return _error("no_credentials", str(exc), 401)
        session_issue = await _check_session(auth)
        if session_issue is not None:
            code, message, status = session_issue
            return _error(code, message, status)

        payload, is_error = await execute_tool(
            "envs_list", {}, auth, transport=transport,
            timeout=settings.tool_timeout,
            poll_interval=settings.poll_interval)
        if is_error:
            message = "the platform did not return your environment list"
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict) and error.get("message"):
                message = str(error["message"])
            elif isinstance(error, str) and error:
                message = error
            return _error("platform_error", message, 502)

        environments = []
        for env in (payload.get("environments") or []):
            if not isinstance(env, dict):
                continue
            env_name = str(env.get("envName") or env.get("name") or "")
            if not env_name:
                continue
            environments.append({
                "env_name": env_name,
                "domain": str(env.get("domain") or ""),
                "status": _status_word(env),
                "display_name": str(env.get("displayName") or env_name),
            })
        return {"environments": environments, "count": len(environments)}

    @app.get("/api/insights")
    async def get_insights(request: Request):
        """Insights + errors/warnings frames data (same auth as /api/envs).

        Thesis-style one-liners with the chat prompt that digs into each -
        clicking an item in the panel starts that conversation."""
        try:
            auth = AuthConfig.from_headers(request.headers)
        except NoCredentialsError as exc:
            return _error("no_credentials", str(exc), 401)
        session_issue = await _check_session(auth)
        if session_issue is not None:
            code, message, status = session_issue
            return _error(code, message, status)

        items = await compute_insights(
            auth, transport=transport, timeout=settings.tool_timeout,
            poll_interval=settings.poll_interval)
        return {"items": items, "count": len(items)}

    @app.get("/api/context")
    async def get_context(request: Request):
        conv = registry.get(request.query_params.get("conversation_id"))
        context = dict(conv.context) if conv is not None else {}
        return {"conversation_id": conv.id if conv is not None else None,
                "context": context}

    @app.get("/api/audit")
    async def get_audit(request: Request):
        conv = registry.get(request.query_params.get("conversation_id"))
        if conv is None:
            return []
        return conv.audit_entries()

    @app.get("/healthz")
    async def healthz():
        return settings.healthz()

    return app


#: ASGI entry point (uvicorn / deploy/serve.py)
app = create_app()
