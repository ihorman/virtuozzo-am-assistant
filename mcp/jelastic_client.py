"""Async Jelastic/VAP REST client (httpx) with session passthrough.

Design rules (from docs/PLAN.md):

- **Session passthrough**: every request carries the caller's ``session``
  token (query/form, exactly like the real API). The client never stores
  passwords; :meth:`JelasticClient.delete_env` forwards the typed
  confirmation ``passphrase=<envName>`` (required on VHC 8.15.1) and the
  account password once to ``deleteenv`` and keeps nothing.
- **Result-code mapping**: the platform answers HTTP 200 with
  ``{"result": <code>, ...}``; non-zero codes are raised as typed exceptions
  (:data:`RESULT_CODE_MAP`).
- **Fire-and-forget + observable-state polling**: mutations return as soon as
  the platform acknowledges them (create/start/stop/sleep/delete/deploy are
  async there). Completion is verified by polling ``getenvinfo``/``getenvs``
  (:meth:`wait_env_status`, :meth:`wait_env_gone`, :meth:`wait_nodes_ready`).
  A deadline hit raises :class:`OperationTimeout` carrying the last observed
  state — it never concludes the operation failed.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

# --- exceptions ------------------------------------------------------------


class JelasticError(Exception):
    """Base error: a non-zero platform result code (or transport failure)."""

    def __init__(self, code: Optional[int], message: str,
                 body: Optional[dict] = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.body = body or {}


class SessionExpiredError(JelasticError):
    """Session missing/unknown/expired (result 501 or 9) — re-authenticate."""


class AuthFailedError(JelasticError):
    """Authentication failed (result 701) — wrong login/password."""


class DeleteInProgressError(JelasticError):
    """Environment is already being deleted (result 2212)."""


class DomainUnavailableError(JelasticError):
    """Environment name / domain not available (result 2314)."""


class OperationFailedError(JelasticError):
    """Installation/operation failed on the platform (result 4109)."""


class JpsTimeoutError(OperationFailedError):
    """JPS cmd action exceeded the platform time limit (result 4132)."""


class ManifestError(JelasticError):
    """JPS manifest corrupted / not parsed (result 11001)."""


class EnvironmentNotFoundError(JelasticError):
    """Environment does not exist (live VHC result 11; legacy stands 2024)."""


class NodeNotFoundError(JelasticError):
    """Node does not exist (mock code 2025)."""


class PortConflictError(JelasticError):
    """Endpoint port already exposed on the node (mock code 2027)."""


class InvalidParameterError(JelasticError):
    """Missing or invalid parameter (live result 3 / 'invalid parameter')."""


class MalformedResponseError(JelasticError):
    """Response was not the expected {result: ...} envelope (WAF page, proxy)."""


class RedirectBlockedError(JelasticError):
    """The platform answered with a redirect; refused (token pinning).

    Redirects are never followed: the session token must not leave the
    pinned platform origin (docs/SECURITY.md T2).
    """


class MarketplaceAppNotFoundError(JelasticError):
    """The marketplace package id/app_id does not exist (live 11000)."""


class NotInstalledError(JelasticError):
    """No such installed marketplace package (live 11033)."""


class MethodNotAvailableError(JelasticError):
    """The platform has no such API script (live 1702, e.g. the
    InstallationService lister on VHC 8.15.1)."""

class MigrationNotPossibleError(JelasticError):
    """checkmigrationpossibility refuses the move (in-flight operation,
    unsupported topology, no target capacity). Not an input error: the
    request is well-formed, the platform just will not migrate right now."""


class AccessDeniedError(JelasticError):
    """The session has no rights for this operation (live 705)."""


class OperationTimeout(Exception):
    """A polling deadline or HTTP timeout elapsed.

    Deliberately NOT a :class:`JelasticError`: the operation may still be
    running on the platform. ``observed`` carries the last observed state so
    callers can report "still <status> after Ns" instead of concluding failure.
    """

    def __init__(self, message: str, *, env_name: Optional[str] = None,
                 target: Optional[list] = None, observed: Any = None):
        super().__init__(message)
        self.env_name = env_name
        self.target = target
        self.observed = observed


#: result code -> exception class (codes not listed raise :class:`JelasticError`)
#:
#: Codes verified live on VHC 8.15.1: 0 ok, 3 invalid parameter, 11 not found
#: (ghost env), 702 "not authenticated" (bad/expired session), 705 no rights,
#: 724 "Confirmation failed" (deleteenv without passphrase), 1102, 2002,
#: 2314 domain taken, 2391, 4099 deploy failed.
RESULT_CODE_MAP: dict[int, type] = {
    3: InvalidParameterError,
    9: SessionExpiredError,
    11: EnvironmentNotFoundError,
    501: SessionExpiredError,
    701: AuthFailedError,
    702: SessionExpiredError,
    705: AccessDeniedError,
    724: InvalidParameterError,
    1702: MethodNotAvailableError,
    2212: DeleteInProgressError,
    2314: DomainUnavailableError,
    4099: OperationFailedError,
    4109: OperationFailedError,
    4132: JpsTimeoutError,
    11000: MarketplaceAppNotFoundError,
    11001: ManifestError,
    11033: NotInstalledError,
    2024: EnvironmentNotFoundError,
    2025: NodeNotFoundError,
    2026: InvalidParameterError,
    2027: PortConflictError,
}

#: Numeric env ``status`` -> status name (the classic stable-state catalog).
#: Verified live on VHC 8.15.1: ``status: 1`` = running, ``status: 4`` =
#: sleeping (the dashboard shows those envs as "Sleeping"), and there is NO
#: ``statusName`` field at all - so the client synthesizes one. Any code
#: outside this map becomes ``status_<n>``: it can never match a wait target,
#: which is exactly "treat unknown values as not running".
STATUS_BY_CODE: dict[int, str] = {0: "stopped", 1: "running", 2: "sleeping",
                                  4: "sleeping"}


def _normalize_env(env: dict) -> dict:
    """Return a copy of an env object with a usable ``statusName`` present."""
    env = dict(env)
    if not env.get("statusName"):
        status = env.get("status")
        if isinstance(status, bool) or not isinstance(status, int):
            env["statusName"] = None
        else:
            env["statusName"] = STATUS_BY_CODE.get(status, f"status_{status}")
    return env


_MONTH_MS = 30 * 24 * 3600 * 1000


def _billing_millis(value) -> "int | None":
    """ISO date or epoch (seconds/milliseconds) -> epoch milliseconds."""
    if value in (None, ""):
        return None
    try:
        number = int(str(value).strip())
        return number if number > 10 ** 12 else number * 1000
    except ValueError:
        pass
    try:
        from datetime import datetime
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return int(parsed.timestamp() * 1000)
    except ValueError:
        return None

# --- client ----------------------------------------------------------------

_ARCHIVE_SUFFIXES = (".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z",
                     ".war", ".jar", ".ear")


def _plain(body: dict) -> dict:
    """Response body without the ``result`` envelope (payload passthrough)."""
    return {k: v for k, v in body.items() if k != "result"}


def _archive_file_name(url: str) -> str:
    """Derive a safe ``fileName`` for a deploy URL (the live API wants one)."""
    name = urlparse(url).path.rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "", name)
    if not name:
        name = "archive.zip"
    if not name.lower().endswith(_ARCHIVE_SUFFIXES):
        name += ".zip"
    return name


class JelasticClient:
    """Async client for the Jelastic REST subset used by Virtuozzo Application Management Assistant.

    ``host`` is the platform base URL (e.g. ``https://app.example.com``);
    requests go to ``<host>/1.0/<service>/rest/<method>``. Pass ``transport``
    to run against an ASGI app in tests (no real network).
    """

    def __init__(self, host: str, session: Optional[str] = None, *,
                 timeout: float = 30.0, transport: Optional[httpx.AsyncBaseTransport] = None,
                 poll_interval: float = 0.25):
        host = host.rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = "https://" + host
        self.host = host
        self.session = session
        self.poll_interval = poll_interval
        self._http = httpx.AsyncClient(
            base_url=f"{host}/1.0/",
            timeout=timeout,
            transport=transport,
            follow_redirects=False,  # token pinning: never leave self.host
        )

    # -- lifecycle ----------------------------------------------------------

    @classmethod
    def from_headers(cls, headers: dict, **kwargs) -> "JelasticClient":
        """Build from the extension contract headers (X-Jelastic-*)."""
        host = headers.get("X-Jelastic-Host") or headers.get("x-jelastic-host")
        session = headers.get("X-Jelastic-Session") or headers.get("x-jelastic-session")
        if not host or not session:
            raise InvalidParameterError(
                None, "X-Jelastic-Host and X-Jelastic-Session headers are required")
        return cls(host, session, **kwargs)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "JelasticClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    # -- transport ----------------------------------------------------------

    def _raise_for_result(self, body: dict) -> dict:
        code = body.get("result")
        if code is None:
            raise MalformedResponseError(
                None, "response has no 'result' field", body)
        if code != 0:
            message = body.get("error") or body.get("errorText") or "platform error"
            exc_cls = RESULT_CODE_MAP.get(code, JelasticError)
            raise exc_cls(code, message, body)
        # VHC/hx-core nests operation errors under 'response' chains even when
        # the outer result is 0 (verified live: {result:0, response:{result:3,
        # error:...}}). Walk the chain and fail on the first nested error.
        node: Any = body
        for _ in range(5):
            if isinstance(node, dict):
                node = node.get("response")
            elif isinstance(node, list):
                nested = next((n for n in node if isinstance(n, dict)
                               and n.get("result") not in (None, 0)), None)
                node = nested if nested is not None else None
            else:
                node = None
            if isinstance(node, dict) and node.get("result") not in (None, 0):
                ncode = node.get("result")
                message = (node.get("error") or node.get("errorText")
                           or "platform error")
                exc_cls = (RESULT_CODE_MAP.get(ncode, JelasticError)
                           if isinstance(ncode, int) else JelasticError)
                if "invalid parameter" in str(message).lower():
                    exc_cls = InvalidParameterError
                raise exc_cls(ncode, message, node)
            if node is None:
                break
        return body

    async def _request(self, path: str, params: Optional[dict] = None, *,
                       json_body: Optional[dict] = None) -> dict:
        """One platform call. GET with query params, or POST with JSON body.

        ``session`` is injected into whichever channel carries the params.
        """
        params = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            if json_body is not None:
                # VHC/hx-core reads POST parameters from the form channel only
                # (verified live: a JSON body yields "invalid parameter
                # [session]"). Nested values (env, nodes, vars) travel as JSON
                # strings inside form fields - the classic Jelastic shape.
                form = {k: v for k, v in dict(json_body).items()
                        if v is not None}
                if self.session is not None:
                    form.setdefault("session", self.session)
                data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                        for k, v in form.items()}
                response = await self._http.post(path, data=data)
            else:
                if self.session is not None:
                    params.setdefault("session", self.session)
                response = await self._http.get(path, params=params)
        except httpx.TimeoutException as exc:
            # Never conclude failure from a client-side timeout.
            raise OperationTimeout(
                f"HTTP request to {path} timed out; the operation may still "
                f"be running on the platform") from exc
        if 300 <= response.status_code < 400:
            # Token pinning: a redirect would move the session token to
            # another origin. Refuse and surface it plainly.
            raise RedirectBlockedError(
                None,
                f"the platform answered HTTP {response.status_code} with a "
                f"redirect; redirects are refused so the session token "
                f"cannot leave the platform origin")
        try:
            body = response.json()
        except ValueError as exc:
            raise MalformedResponseError(
                None,
                f"non-JSON response (HTTP {response.status_code}) from {path}",
                {"text": response.text[:500]}) from exc
        if not isinstance(body, dict):
            raise MalformedResponseError(None, "response is not a JSON object",
                                         {"text": str(body)[:500]})
        return self._raise_for_result(body)

    @staticmethod
    def _bool(value: Optional[bool]) -> Optional[str]:
        if value is None:
            return None
        return "true" if value else "false"

    # -- auth ---------------------------------------------------------------

    async def signin(self, login: str, password: str) -> dict:
        """Authenticate and adopt the returned session token (stateless use
        stays possible: pass ``session=`` to the constructor instead)."""
        body = await self._request(
            "users/authentication/rest/signin",
            params={"login": login, "password": password})
        self.session = body["session"]
        return body

    async def signout(self) -> dict:
        body = await self._request("users/authentication/rest/signout")
        self.session = None
        return body

    # -- read tools ---------------------------------------------------------

    async def list_envs(self) -> list:
        """All environments as plain env dicts (status normalized).

        Classic Jelastic nests each env under ``infos[].env``; VHC 8.15.1
        returns flat summaries - both are unwrapped to the same shape.
        """
        body = await self._request("environment/control/rest/getenvs")
        envs = []
        for entry in body.get("infos", []) or []:
            if not isinstance(entry, dict):
                continue
            nested = entry.get("env")
            envs.append(_normalize_env(nested if isinstance(nested, dict)
                                       else entry))
        return envs

    async def env_info(self, env_name: str) -> dict:
        """Full environment info as one dict: the env object with ``nodes``
        and ``nodeGroups`` attached (``statusName`` normalized).

        Accepts every shape in the family: VHC 8.15.1 returns the objects
        FLAT at the top level, classic Jelastic nests them under ``info``,
        and some stands embed ``nodes`` inside the env object itself.
        """
        body = await self._request("environment/control/rest/getenvinfo",
                                   params={"envName": env_name})
        nested = body.get("info")
        info: dict = nested if isinstance(nested, dict) else body
        env_obj = info.get("env")
        if isinstance(env_obj, dict):
            env: dict = env_obj
        else:
            env = {k: v for k, v in info.items()
                   if k not in ("result", "nodes", "nodeGroups")}
        nodes = info.get("nodes") or env.get("nodes") or []
        node_groups = info.get("nodeGroups") or env.get("nodeGroups") or []
        merged = {k: v for k, v in env.items()
                  if k not in ("nodes", "nodeGroups")}
        merged["nodes"] = list(nodes)
        merged["nodeGroups"] = list(node_groups)
        return _normalize_env(merged)

    async def env_stats(self, env_name: str) -> list:
        """Per-node resource stats (``getsumstat`` - ``getenvstat`` 404s live).

        The live envelope carries one entry per node plus an aggregate row
        with ``nodeid == "sum"``; the aggregate is not a node and is dropped.
        """
        body = await self._request("environment/control/rest/getsumstat",
                                   params={"envName": env_name})
        stats = body.get("stats") or body.get("nodes") or []
        return [s for s in stats
                if str(s.get("nodeid", s.get("nodeId", ""))) != "sum"]

    async def _resolve_node_id(self, env_name: str,
                               node_id: Optional[int]) -> int:
        """Log APIs require a ``nodeId`` live; default to the master node."""
        if node_id is not None:
            return node_id
        info = await self.env_info(env_name)
        nodes = info.get("nodes") or []
        node = next((n for n in nodes if n.get("ismaster")), None) \
            or (nodes[0] if nodes else None)
        if node is None or node.get("id") is None:
            raise NodeNotFoundError(
                None, f"environment [{env_name}] has no nodes to read logs "
                      f"from", {"envName": env_name})
        return node["id"]

    async def get_logs(self, env_name: str, *, node_id: Optional[int] = None,
                       limit: Optional[int] = None) -> list:
        """Log-file listing for a node (``getlogs``; requires ``nodeId`` live).

        Returns the keyword/file groups (``keywords`` on VHC 8.15.1). The
        content of one file comes from :meth:`read_log`.
        """
        body = await self._request(
            "environment/control/rest/getlogs",
            params={"envName": env_name,
                    "nodeId": await self._resolve_node_id(env_name, node_id)})
        groups = body.get("keywords") or body.get("logs") or []
        if limit is not None:
            groups = groups[:max(0, int(limit))]
        return groups

    async def read_log(self, env_name: str, path: str, *,
                       node_id: Optional[int] = None,
                       line: Optional[int] = None) -> dict:
        """Read the head of one log file (``readlog``).

        Live shape: ``path=/var/log/...&line=N`` -> ``{linescount, body}``.
        """
        body = await self._request(
            "environment/control/rest/readlog",
            params={"envName": env_name,
                    "nodeId": await self._resolve_node_id(env_name, node_id),
                    "path": path, "line": line})
        return {"path": path, "linescount": body.get("linescount"),
                "body": body.get("body", "")}

    async def get_logs_list(self, env_name: str, *,
                            node_id: Optional[int] = None) -> list:
        """Log directories and file groups for a node (``getlogslist``)."""
        body = await self._request(
            "environment/control/rest/getlogslist",
            params={"envName": env_name,
                    "nodeId": await self._resolve_node_id(env_name, node_id)})
        return body.get("array") or []

    async def get_env_variables(self, env_name: str, *,
                                node_group: str = "cp",
                                node_id: Optional[int] = None) -> dict:
        """Container env vars: ``getcontainerenvvars`` by node id, or
        ``getcontainerenvvarsbygroup`` by node group (live: ``{"object":
        {...}}``). ``getenvvariables`` does not exist on VHC 8.15.1."""
        if node_id is not None:
            body = await self._request(
                "environment/control/rest/getcontainerenvvars",
                params={"envName": env_name, "nodeId": node_id})
        else:
            body = await self._request(
                "environment/control/rest/getcontainerenvvarsbygroup",
                params={"envName": env_name, "nodeGroup": node_group})
        return body.get("object") or body.get("vars") or {}

    # -- catalogs / quotas / SSL (deploy wizard awareness) -------------------

    # -- marketplace (live VHC 8.15.1 wire, see docs/live-api-notes.md) ------

    @staticmethod
    def normalize_mp_app(app: dict) -> dict:
        """One marketplace app row -> the compact tool shape.

        Live getlist rows carry ``shortDescription`` as a string; getappinfo
        wraps it as ``{"text": ...}`` - normalize both. Older catalogs use
        ``description`` and a numeric ``category``.
        """
        description = app.get("shortDescription") or app.get("description") \
            or ""
        if isinstance(description, dict):
            description = description.get("text") or ""
        categories = app.get("categories") or []
        if isinstance(categories, (str, int)):
            categories = [categories]
        return {
            "id": app.get("id"),
            "app_id": app.get("app_id") or app.get("appId") or "",
            "name": app.get("name") or "",
            "description": description,
            "categories": [str(c) for c in categories],
            "logo": app.get("logo") or "",
            "is_installed": bool(app.get("isInstalled")),
            "type": app.get("jpsType") or app.get("type") or "install",
        }

    async def marketplace_categories(self) -> list:
        """Catalog categories. Live VHC returns them as ``objects``
        (``{name: 'apps/clusters', index, title: {en: ...}}``); older
        platforms return ``categories``. Both are normalized to
        ``{name, title, index}``."""
        body = await self._request("marketplace/app/rest/getcategories")
        raw = body.get("objects") or body.get("categories") or []
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or item.get("name") or ""
            if isinstance(title, dict):
                title = title.get("en") or next(iter(title.values()), "")
            out.append({"name": item.get("name") or str(title),
                        "title": title, "index": item.get("index")})
        return out

    async def marketplace_apps(self, *, search: Optional[str] = None,
                               category: Optional[str] = None) -> list:
        """Marketplace catalog (``getlist``) as compact rows.

        Live VHC IGNORES the server-side ``search``/``category`` parameters
        (verified: even nonsense searches return the full 82-app catalog),
        so matching happens here - deterministic on every platform.
        """
        body = await self._request("marketplace/app/rest/getlist",
                                   params={"search": search,
                                           "category": category})
        rows = [self.normalize_mp_app(a) for a in body.get("apps", [])
                if isinstance(a, dict)]
        tokens = [t for t in re.split(r"\s+", (search or "").lower()) if t]
        if tokens:
            def matches(row: dict) -> bool:
                haystack = " ".join([
                    row["name"], row["app_id"], row["description"],
                    " ".join(row["categories"])]).lower()
                return all(t in haystack for t in tokens)
            rows = [r for r in rows if matches(r)]
        if category is not None and not isinstance(category, bool):
            cat = str(category).lower()
            rows = [r for r in rows
                    if any(cat in str(c).lower() for c in r["categories"])
                    or str(r.get("id")) == cat]
        return rows

    async def resolve_marketplace_app(self, app) -> str:
        """Accept the numeric catalog id OR the ``app_id`` string and return
        the ``app_id`` string - live getappinfo/install look packages up by
        the app_id STRING only (``id=103`` answers 11000 "Application [103]
        not found")."""
        text = str(app).strip()
        if not text:
            raise InvalidParameterError(None, "empty marketplace app id")
        if text.isdigit():
            for row in await self.marketplace_apps():
                if str(row.get("id")) == text and row.get("app_id"):
                    return row["app_id"]
            raise MarketplaceAppNotFoundError(
                None, f"marketplace app [{text}] not found", {})
        return text

    async def marketplace_app_info(self, app) -> dict:
        """Package detail incl. the JPS manifest with its ``settings``
        (install questions). The live form is ``getappinfo?id=<app_id>``
        (discovered on VHC 8.15.1: the parameter is ``id``, not ``app``,
        and the lookup key is the app_id string)."""
        app_id = await self.resolve_marketplace_app(app)
        return await self._request(
            "marketplace/app/rest/getappinfo",
            params={"id": app_id, "app": app_id})

    async def marketplace_addons(self, app) -> list:
        """Add-on packages offered for a marketplace package
        (``getaddonlist``)."""
        app_id = await self.resolve_marketplace_app(app)
        body = await self._request("marketplace/app/rest/getaddonlist",
                                   params={"app": app_id, "id": app_id})
        return (body.get("addons") or body.get("apps")
                or body.get("objects") or [])

    async def marketplace_install(self, app, env_name: str, *,
                                  settings: Optional[Any] = None) -> dict:
        """Install a marketplace package (MUTATING, confirm-gated at the
        tool layer). Live form: POST ``install`` with ``id=<app_id>``,
        ``envName`` and ``settings`` as a JSON string. The package creates
        the environment (WordPress-style installs)."""
        app_id = await self.resolve_marketplace_app(app)
        form: dict = {"id": app_id, "app": app_id, "envName": env_name}
        if settings is not None:
            form["settings"] = (settings if isinstance(settings, str)
                                else json.dumps(settings))
        return await self._request("marketplace/app/rest/install",
                                   json_body=form)

    async def marketplace_installed(self, env_name: str) -> dict:
        """Installed marketplace packages of an environment.

        Live VHC 8.15.1 has NO installation lister (``installation/rest/
        getlist`` answers 1702 "script = api.installation.GetList not
        found"), so fall back to the catalog's per-app ``isInstalled``
        flag. The response says which source produced the rows.
        """
        try:
            body = await self._request(
                "marketplace/installation/rest/getlist",
                params={"envName": env_name})
            rows = (body.get("installations") or body.get("apps")
                    or body.get("objects") or [])
            return {"env_name": env_name, "source": "installation_list",
                    "installations": rows}
        except (MethodNotAvailableError, MalformedResponseError):
            rows = [r for r in await self.marketplace_apps()
                    if r.get("is_installed")]
            return {"env_name": env_name, "source": "catalog_isinstalled",
                    "installations": rows,
                    "note": ("the platform has no installation lister; rows "
                             "are account-level installed packages and env "
                             "scoping is best-effort")}

    async def marketplace_uninstall(self, env_name: str, install_id) -> dict:
        """Uninstall an installed marketplace package (MUTATING,
        confirm-gated at the tool layer). Live form: ``installation/rest/
        uninstall`` keyed by ``appUniqueName`` (``id``/``envName`` are
        ignored extras kept for classic platforms)."""
        key = str(install_id).strip()
        return await self._request(
            "marketplace/installation/rest/uninstall",
            json_body={"appUniqueName": key, "id": key,
                       "envName": env_name})

    async def list_templates(self, node_group: Optional[str] = None) -> list:
        body = await self._request("environment/control/rest/gettemplates",
                                   params={"nodeGroup": node_group})
        return body.get("templates", [])

    async def get_quotas(self) -> dict:
        body = await self._request("billing/account/rest/getquotas")
        return body.get("quotas", {})

    async def bind_ssl(self, env_name: str, ext_domain: str) -> dict:
        """Let's Encrypt flow (environment/binder/rest/bindssl)."""
        return await self._request("environment/binder/rest/bindssl",
                                   params={"envName": env_name,
                                           "extDomain": ext_domain})

    # -- mutating tools (fire-and-forget: return on acknowledgement) --------

    async def create_env(self, env_name: str, *, nodes: Optional[list] = None,
                         engine: Optional[str] = None,
                         region: Optional[str] = None,
                         display_name: Optional[str] = None) -> dict:
        env = {"shortdomain": env_name}
        # Region names are platform-specific (verified live: VHC rejects
        # "default"); only send one when the caller explicitly has a region.
        if region is not None:
            env["region"] = region
        if engine is not None:
            env["engine"] = engine
        if display_name is not None:
            env["displayName"] = display_name
        return await self._request(
            "environment/control/rest/createenvironment",
            json_body={"env": env, "nodes": nodes or [
                {"nodeType": "cp", "nodeGroup": "cp",
                 "fixedCloudlets": 1, "flexibleCloudlets": 7}]})

    async def start_env(self, env_name: str) -> dict:
        return await self._request("environment/control/rest/startenv",
                                   params={"envName": env_name})

    async def stop_env(self, env_name: str) -> dict:
        return await self._request("environment/control/rest/stopenv",
                                   params={"envName": env_name})

    async def sleep_env(self, env_name: str) -> dict:
        return await self._request("environment/control/rest/sleepenv",
                                   params={"envName": env_name})

    async def delete_env(self, env_name: str, password: Optional[str] = None,
                         *, wait: bool = True, timeout: float = 120.0) -> dict:
        """Delete an environment (POST ``deleteenv``).

        VHC 8.15.1 requires the typed confirmation ``passphrase=<envName>``
        (result 724 "Confirmation failed" without it); the account password is
        sent along when the caller has one. Neither is stored. A ``2212``
        (deletion already in progress) is tolerated: it means the environment
        is on its way out, which is the goal. With ``wait=True`` the call
        returns only once the environment is gone."""
        form: dict = {"envName": env_name, "passphrase": env_name}
        if password:
            form["password"] = password
        try:
            body = await self._request(
                "environment/control/rest/deleteenv", json_body=form)
        except DeleteInProgressError:
            body = {"result": 0, "envName": env_name, "statusName": "deleting",
                    "alreadyInProgress": True}
        if wait:
            await self.wait_env_gone(env_name, timeout=timeout)
        return body

    async def scale_node(self, env_name: str, node_id: int,
                         fixed_cloudlets: int, flexible_cloudlets: int) -> dict:
        return await self._request(
            "environment/control/rest/setcloudletscountbyid",
            json_body={"envName": env_name, "nodeId": node_id,
                       "fixedCloudlets": fixed_cloudlets,
                       "flexibleCloudlets": flexible_cloudlets})

    async def change_topology(self, env_name: str, nodes: list, *,
                              region: str = "", sslstate: bool = False) -> dict:
        """Change the topology (add/remove node groups, resize).

        Verified live shape: form-encoded POST with the ``env`` descriptor
        ``{"region": "", "sslstate": false}`` + the ``nodes`` specs as a JSON
        string; a bare ``envName`` yields "invalid parameter [env]".
        """
        return await self._request(
            "environment/control/rest/changetopology",
            json_body={"envName": env_name,
                       "env": {"region": region, "sslstate": sslstate},
                       "nodes": nodes})

    async def apply_node_group_data(self, env_name: str, node_group: str,
                                    *, count: Optional[int] = None,
                                    fixed_cloudlets: Optional[int] = None,
                                    flexible_cloudlets: Optional[int] = None
                                    ) -> dict:
        """Scale an EXISTING node group (verified live shape: ``nodeGroup`` +
        form ``data={"count","fixedCloudlets","flexibleCloudlets"}``).

        Adding nodes is not this method's job (``editnodegroup`` answers 1102
        for adds) - use :meth:`change_topology` to add nodes.
        """
        data: dict = {}
        if count is not None:
            data["count"] = count
        if fixed_cloudlets is not None:
            data["fixedCloudlets"] = fixed_cloudlets
        if flexible_cloudlets is not None:
            data["flexibleCloudlets"] = flexible_cloudlets
        return await self._request(
            "environment/control/rest/applynodegroupdata",
            json_body={"envName": env_name, "nodeGroup": node_group,
                       "data": data})

    async def deploy_archive(self, env_name: str, *, context: str = "ROOT",
                             url: Optional[str] = None,
                             archive: Optional[str] = None,
                             node_group: Optional[str] = None) -> dict:
        """Deploy an archive into an environment context.

        The live wire shape is ``fileUrl`` + ``fileName`` (VHC 8.15.1 rejects
        ``url``/``archive``): a ``url`` maps to ``fileUrl`` with a derived
        ``fileName``, and a pre-uploaded ``archive`` name maps to ``fileName``.
        """
        form: dict = {"envName": env_name, "context": context,
                      "nodeGroup": node_group}
        if url:
            form["fileUrl"] = url
            form["fileName"] = _archive_file_name(url)
        elif archive:
            form["fileName"] = archive
        return await self._request(
            "environment/deployment/rest/deployarchive", json_body=form)

    async def vcs_add_repo(self, env_name: str, git_url: str, *,
                           branch: Optional[str] = None,
                           context: str = "ROOT") -> dict:
        """Register a VCS (Git) repo on an environment context.

        Catalog: ``/environment/deployment/rest/addrepo`` (the deployment
        family is the one carrying addrepo/deploy; the VCS family's
        ``createproject`` takes the same type/context/url/branch params).
        """
        return await self._request(
            "environment/deployment/rest/addrepo",
            json_body={"envName": env_name, "context": context,
                       "url": git_url, "branch": branch, "type": "git"})

    async def vcs_deploy(self, env_name: str, *, context: str = "ROOT") -> dict:
        """Deploy the registered VCS project into the context
        (``/environment/deployment/rest/deploy``)."""
        return await self._request(
            "environment/deployment/rest/deploy",
            json_body={"envName": env_name, "context": context})

    async def vcs_update(self, env_name: str, *, context: str = "ROOT") -> dict:
        """Fetch recent changes and redeploy the VCS project.

        Catalog: ``/environment/deployment/rest/update`` - the "pull latest
        changes" helper behind the deploy-anything wizard's fetchrecentchanges
        step.
        """
        return await self._request(
            "environment/deployment/rest/update",
            json_body={"envName": env_name, "context": context})

    async def jps_install(self, env_name: str, jps: str, *,
                          settings: Optional[Any] = None,
                          skip_node_emails: bool = True) -> dict:
        """Install a JPS manifest (URL or inline YAML) into an environment.

        Wire (docs §4.12): POST ``marketplace/jps/rest/install`` with
        form-encoded fields (``--data-urlencode``): ``jps`` is the manifest
        URL OR the raw YAML/JSON text, ``settings`` travels as a JSON string.
        """
        if settings is not None and not isinstance(settings, str):
            settings = json.dumps(settings)
        return await self._request(
            "marketplace/jps/rest/install",
            json_body={"envName": env_name, "jps": jps, "settings": settings,
                       "skipNodeEmails": self._bool(skip_node_emails)})

    async def install_jps(self, env_name: str, jps: str, *,
                          settings: Optional[Any] = None,
                          skip_node_emails: bool = True) -> dict:
        """Alias of :meth:`jps_install` (older name kept for the flows)."""
        return await self.jps_install(env_name, jps, settings=settings,
                                      skip_node_emails=skip_node_emails)

    async def jps_update(self, env_name: str, jps: str) -> dict:
        """Apply a ``type:update`` JPS manifest to an existing environment
        (POST ``marketplace/jps/rest/update``, same form shape as install)."""
        return await self._request(
            "marketplace/jps/rest/update",
            json_body={"envName": env_name, "jps": jps})

    async def jps_log(self) -> dict:
        """Cloud Scripting console (``marketplace/console/rest/readlog``) —
        where JPS action errors surface (A9).

        The live response shape is not pinned down (``body`` text on some
        stands, ``lines``/``array`` lists on others), so all are accepted and
        normalized to ``{"lines": [...], "count": n}``.
        """
        body = await self._request("marketplace/console/rest/readlog")
        lines = body.get("lines") or body.get("array") or []
        text = body.get("body") or body.get("log") or body.get("text") or ""
        if not lines and isinstance(text, str):
            lines = text.splitlines()
        return {"lines": [str(line) for line in lines if str(line).strip()],
                "count": sum(1 for line in lines if str(line).strip())}

    # -- regions & migration ------------------------------------------------

    async def regions_list(self) -> list:
        """Platform regions (``getregions``) as ``{name, display_name}``.
        Accepts ``array`` (classic) / ``regions`` / ``objects`` envelopes."""
        body = await self._request("environment/control/rest/getregions")
        rows = (body.get("array") or body.get("regions")
                or body.get("objects") or [])
        out = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("region") or item.get("id")
            if name is None:
                continue
            title = item.get("displayName") or item.get("title") or name
            if isinstance(title, dict):
                title = (title.get("en") or next(iter(title.values()), ""))
            out.append({"name": str(name), "display_name": str(title)})
        return out

    async def check_migration(self, env_name: str) -> dict:
        """Pre-flight for a region move (``checkmigrationpossibility``).

        Returns ``{env_name, possible, reason}``. Platforms answer either a
        result 0 with a boolean flag or plain result 0 = possible; a non-zero
        result raises (mapped per :data:`RESULT_CODE_MAP`).
        """
        body = await self._request(
            "environment/control/rest/checkmigrationpossibility",
            params={"envName": env_name})
        possible = True
        for key in ("possible", "isPossible", "isMigrationAllowed", "allowed"):
            if isinstance(body.get(key), bool):
                possible = body[key]
                break
        reason = str(body.get("reason") or body.get("message") or "")
        return {"env_name": env_name, "possible": possible, "reason": reason}

    async def migrate_env(self, env_name: str, region: str) -> dict:
        """Move an environment to another region (POST ``migrate``)."""
        return await self._request(
            "environment/control/rest/migrate",
            json_body={"envName": env_name, "region": region})

    async def set_env_variables(self, env_name: str, variables: dict, *,
                                node_group: str = "cp") -> dict:
        """Replace a node group's container env vars (verified live shape:
        ``setcontainerenvvarsbygroup`` with form ``data={"vars": {...}}``;
        ``setenvvariables`` does not exist on VHC 8.15.1)."""
        body = await self._request(
            "environment/control/rest/setcontainerenvvarsbygroup",
            json_body={"envName": env_name, "nodeGroup": node_group,
                       "data": {"vars": dict(variables)}})
        return body.get("object") or body.get("vars") or {}

    async def add_env_variable(self, env_name: str, name: str,
                               value: str, *, node_group: str = "cp") -> dict:
        """Add one container env var (verified live shape:
        ``addcontainerenvvars`` with form ``vars={"K":"V"}``)."""
        body = await self._request(
            "environment/control/rest/addcontainerenvvars",
            json_body={"envName": env_name, "nodeGroup": node_group,
                       "vars": {name: value}})
        return body.get("object") or body.get("vars") or {}

    async def remove_env_variable(self, env_name: str, name: str, *,
                                  node_group: str = "cp") -> dict:
        """Remove one container env var (``removecontainerenvvars``)."""
        body = await self._request(
            "environment/control/rest/removecontainerenvvars",
            params={"envName": env_name, "nodeGroup": node_group,
                    "name": name})
        return body.get("object") or body.get("vars") or {}

    # -- T13 coverage: domains, clone, restart, endpoints, firewall, files,
    #    triggers, scheduler, collaboration, billing (catalog sections
    #    4.6/4.7/4.10/4.11/4.13/4.14/4.15 + the per-service lists of section 5)
    #    ---------------------------------------------------------------

    # -- domains (environment/binder/rest/*) --

    async def bind_ext_domain(self, env_name: str, ext_domain: str) -> dict:
        """Bind a custom external domain (``bindextdomain``)."""
        return await self._request(
            "environment/binder/rest/bindextdomain",
            json_body={"envName": env_name, "extDomain": ext_domain})

    async def unbind_ext_domain(self, env_name: str, ext_domain: str) -> dict:
        """Unbind a custom external domain.

        The exact catalog name is ``removeextdomain`` (section 5 list; there
        is no "unbindextdomain" method in the 310-method catalog).
        """
        return await self._request(
            "environment/binder/rest/removeextdomain",
            json_body={"envName": env_name, "extDomain": ext_domain})

    # -- clone / restart (environment/control/rest/*) --

    async def clone_env(self, src_env_name: str, dst_env_name: str) -> dict:
        """Clone an environment (``cloneenv``): srcEnvName -> dstEnvName."""
        return await self._request(
            "environment/control/rest/cloneenv",
            json_body={"srcEnvName": src_env_name, "dstEnvName": dst_env_name})

    async def restart_env(self, env_name: str,
                          node_group: Optional[str] = None) -> dict:
        """Restart every node of an environment (``restartnodes``).

        Section 5 names the restart family restartnodes / restartnodebyid /
        restartcontainerbyid / restartservices - a whole-environment restart
        is ``restartnodes`` without a nodeGroup.
        """
        return await self._request(
            "environment/control/rest/restartnodes",
            json_body={"envName": env_name, "nodeGroup": node_group})

    async def restart_node(self, env_name: str, node_id: int) -> dict:
        """Restart one node (``restartnodebyid``)."""
        return await self._request(
            "environment/control/rest/restartnodebyid",
            json_body={"envName": env_name, "nodeId": node_id})

    # -- ports & endpoints (environment/control/rest/*) --

    async def get_endpoints(self, env_name: str) -> list:
        body = await self._request("environment/control/rest/getendpoints",
                                   params={"envName": env_name})
        return body.get("array") or body.get("endpoints") or []

    async def add_endpoint(self, env_name: str, node_id: int, name: str,
                           private_port: int, protocol: str) -> dict:
        return await self._request(
            "environment/control/rest/addendpoint",
            json_body={"envName": env_name, "nodeId": node_id, "name": name,
                       "privatePort": private_port, "protocol": protocol})

    async def remove_endpoint(self, env_name: str, endpoint_id: int) -> dict:
        return await self._request(
            "environment/control/rest/removeendpoint",
            json_body={"envName": env_name, "id": endpoint_id})

    # -- container firewall (environment/security/rest/*) --
    # Section 5 lists the 9 security methods (addrule/addrules/editrule/
    # getrules/removerule/...); section 4.11's curl block shows the older
    # addfirewallrule/getfirewallrules spelling - the section-5 names are the
    # catalog contract used here.

    async def get_firewall_rules(self, env_name: str,
                                 node_id: Optional[int] = None) -> list:
        body = await self._request("environment/security/rest/getrules",
                                   params={"envName": env_name,
                                           "nodeId": node_id})
        return body.get("array") or body.get("rules") or []

    async def add_firewall_rule(self, env_name: str, node_id: int, *,
                                protocol: str, ports: str, src: str,
                                action: str,
                                priority: Optional[int] = None) -> dict:
        return await self._request(
            "environment/security/rest/addrule",
            json_body={"envName": env_name, "nodeId": node_id,
                       "protocol": protocol, "ports": ports, "src": src,
                       "action": action, "priority": priority})

    async def remove_firewall_rule(self, env_name: str, rule_id: int) -> dict:
        return await self._request(
            "environment/security/rest/removerule",
            json_body={"envName": env_name, "id": rule_id})

    # -- file manager (environment/file/rest/*) --
    # Section 5's 23-method list is the wire contract (getlist/read/upload/
    # write/replaceinbody); section 4.10's prose block shows the older
    # getfiles/getfile/createfile spelling for the same surface.

    async def file_list(self, env_name: str, path: str, *,
                        node_id: Optional[int] = None) -> list:
        body = await self._request(
            "environment/file/rest/getlist",
            params={"envName": env_name,
                    "nodeId": await self._resolve_node_id(env_name, node_id),
                    "path": path})
        return body.get("array") or []

    async def file_read(self, env_name: str, path: str, *,
                        node_id: Optional[int] = None) -> dict:
        body = await self._request(
            "environment/file/rest/read",
            params={"envName": env_name,
                    "nodeId": await self._resolve_node_id(env_name, node_id),
                    "path": path})
        return {"path": path, "size": body.get("size"),
                "body": body.get("body", "")}

    async def file_upload(self, env_name: str, path: str, content: str, *,
                          node_id: Optional[int] = None) -> dict:
        """Upload/create a file (``upload``). Text content travels as the
        form field ``body`` (the tool layer accepts base64 of UTF-8 text)."""
        return await self._request(
            "environment/file/rest/upload",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name, node_id),
                       "path": path, "body": content})

    async def file_write(self, env_name: str, path: str, content: str, *,
                         node_id: Optional[int] = None) -> dict:
        """Replace a file's full content (``write``)."""
        return await self._request(
            "environment/file/rest/write",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name, node_id),
                       "path": path, "body": content})

    async def file_replace(self, env_name: str, path: str, search: str,
                           replace: str, *, node_id: Optional[int] = None
                           ) -> dict:
        """Find/replace inside a file (``replaceinbody``)."""
        return await self._request(
            "environment/file/rest/replaceinbody",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name, node_id),
                       "path": path, "search": search, "replace": replace})

    # -- autoscaling triggers (environment/trigger/rest/*) --

    async def get_triggers(self, env_name: str) -> list:
        body = await self._request("environment/trigger/rest/gettriggers",
                                   params={"envName": env_name})
        return body.get("array") or body.get("triggers") or []

    async def add_trigger(self, env_name: str, node_group: str, *,
                          trigger_type: str, condition: str, value: float,
                          period: int, amount: int, action: str) -> dict:
        """Create one trigger (``addtrigger``): type/condition/value/period/
        amount/action is the catalog's per-direction trigger shape."""
        return await self._request(
            "environment/trigger/rest/addtrigger",
            json_body={"envName": env_name, "nodeGroup": node_group,
                       "type": trigger_type, "condition": condition,
                       "value": value, "period": period, "amount": amount,
                       "action": action})

    async def delete_trigger(self, env_name: str, trigger_id: int) -> dict:
        return await self._request(
            "environment/trigger/rest/deletetrigger",
            json_body={"envName": env_name, "id": trigger_id})

    # -- task scheduler (utils/scheduler/rest/*) --
    # Section 5's 5-method list (gettasks/createaccounttask/createenvtask/
    # edittask/deletetasks) is the wire contract; section 4.15's block shows
    # the older addtask/removetask spelling for the same surface.

    async def get_tasks(self, env_name: str) -> list:
        body = await self._request("utils/scheduler/rest/gettasks",
                                   params={"envName": env_name})
        return body.get("array") or body.get("tasks") or []

    async def create_env_task(self, env_name: str, cron: str, command: str
                              ) -> dict:
        return await self._request(
            "utils/scheduler/rest/createenvtask",
            json_body={"envName": env_name, "cron": cron, "command": command})

    async def delete_tasks(self, env_name: str, task_ids: list) -> dict:
        return await self._request(
            "utils/scheduler/rest/deletetasks",
            json_body={"envName": env_name, "ids": list(task_ids)})

    # -- collaboration (users/collaboration/rest/*) --

    async def invite_member(self, env_name: str, email: str, role: str) -> dict:
        """Share an environment (``invitemember``): email + role."""
        return await self._request(
            "users/collaboration/rest/invitemember",
            json_body={"envName": env_name, "email": email, "role": role})

    async def get_members(self, env_name: str) -> list:
        body = await self._request("users/collaboration/rest/getmembers",
                                   params={"envName": env_name})
        return body.get("array") or body.get("members") or []

    # -- billing history (billing/account/rest/*) --

    async def get_billing_history(self, start_time: Optional[str] = None,
                                  end_time: Optional[str] = None) -> dict:
        """Billing rows for a period.

        VHC REQUIRES the period (live error: "invalid parameter [starttime]"
        when it is absent), spells the params lowercase, and takes epoch
        milliseconds - so the period always has a default (last 30 days)."""
        now = int(time.time() * 1000)
        body = await self._request(
            "billing/account/rest/getextendedaccountbillinghistorybyperiod",
            params={"starttime": _billing_millis(start_time) or now - _MONTH_MS,
                    "endtime": _billing_millis(end_time) or now})
        return {"rows": body.get("array") or body.get("history") or [],
                "total": body.get("total")}

    # -- VCS projects (environment/deployment/rest/*) -------------------------
    # The deployment family is the VCS surface used end to end (addrepo/
    # deploy/update above); getprojects/getprojectinfo/removeproject complete
    # the manage loop (A6). The /environment/vcs/rest/* family carries the
    # same wire shape for these three calls on some stands.

    async def vcs_projects(self, env_name: str) -> list:
        """Registered VCS projects of an environment (``getprojects``)."""
        body = await self._request("environment/deployment/rest/getprojects",
                                   params={"envName": env_name})
        return body.get("array") or body.get("projects") or []

    async def vcs_project_info(self, env_name: str, project: str) -> dict:
        """One VCS project's details (``getprojectinfo``)."""
        return await self._request(
            "environment/deployment/rest/getprojectinfo",
            params={"envName": env_name, "project": project})

    async def vcs_remove(self, env_name: str, project: str) -> dict:
        """Remove a VCS project from its context (``removeproject``)."""
        return await self._request(
            "environment/deployment/rest/removeproject",
            json_body={"envName": env_name, "project": project})

    # -- custom SSL certificates (environment/binder/rest/*) ------------------

    async def get_ssl(self, env_name: str) -> dict:
        """Current SSL binding state of an environment (``getssl``)."""
        body = await self._request("environment/binder/rest/getssl",
                                   params={"envName": env_name})
        node = body.get("object")
        return node if isinstance(node, dict) else \
            {k: v for k, v in body.items() if k != "result"}

    async def get_ssl_certs(self, env_name: str) -> list:
        """Custom certificates stored on the environment (``getsslcerts``)."""
        body = await self._request("environment/binder/rest/getsslcerts",
                                   params={"envName": env_name})
        return body.get("array") or body.get("certificates") or \
            body.get("certs") or []

    async def add_ssl_cert(self, env_name: str, cert: str, key: str,
                           intermediate: Optional[str] = None) -> dict:
        """Store a custom certificate (``addsslcert``).

        PEM material travels once, per call - it is never echoed back by the
        tool layer.
        """
        return await self._request(
            "environment/binder/rest/addsslcert",
            json_body={"envName": env_name, "cert": cert, "key": key,
                       "intermediate": intermediate})

    async def bind_ssl_cert(self, env_name: str, ext_domain: str,
                            cert: Optional[str] = None,
                            key: Optional[str] = None,
                            intermediate: Optional[str] = None) -> dict:
        """Bind a custom certificate to an external domain (``bindsslcert``).

        With ``cert``/``key`` the certificate is bound inline (the guide's
        JSON form); without them the stored certificate for the domain is
        bound.
        """
        return await self._request(
            "environment/binder/rest/bindsslcert",
            json_body={"envName": env_name, "extDomain": ext_domain,
                       "cert": cert, "key": key,
                       "intermediate": intermediate})

    async def unbind_ssl_cert(self, env_name: str, ext_domain: str) -> dict:
        """Unbind the custom certificate from a domain (``unbindsslcert``)."""
        return await self._request(
            "environment/binder/rest/unbindsslcert",
            json_body={"envName": env_name, "extDomain": ext_domain})

    # -- external IPs (environment/binder/rest/*) -----------------------------

    async def attach_ext_ip(self, env_name: str, node_group: str) -> dict:
        """Attach one external IP to a node group (``attachextip``)."""
        body = await self._request(
            "environment/binder/rest/attachextip",
            json_body={"envName": env_name, "nodeGroup": node_group})
        return _plain(body)

    async def detach_ext_ip(self, env_name: str, node_group: str) -> dict:
        """Detach one external IP from a node group (``detachextip``)."""
        body = await self._request(
            "environment/binder/rest/detachextip",
            json_body={"envName": env_name, "nodeGroup": node_group})
        return _plain(body)

    async def set_ext_ip_count(self, env_name: str, node_group: str,
                               count: int) -> dict:
        """Set how many external IPs a node group holds (``setextipcount``)."""
        body = await self._request(
            "environment/binder/rest/setextipcount",
            json_body={"envName": env_name, "nodeGroup": node_group,
                       "count": count})
        return _plain(body)

    async def swap_ext_ips(self, src_env_name: str, dst_env_name: str) -> dict:
        """Swap the external IPs of two environments (``swapextips``)."""
        body = await self._request(
            "environment/binder/rest/swapextips",
            json_body={"srcEnvName": src_env_name,
                       "dstEnvName": dst_env_name})
        return _plain(body)

    # -- container run config (environment/control/rest/*) --------------------
    # Docker run config: env vars, volumes, entrypoint and run command - by
    # node id or by node group (C2/C3). The *byid / *bygroup wire variants
    # pick the target.

    async def get_container_env_vars(self, env_name: str, *,
                                     node_id: Optional[int] = None,
                                     node_group: Optional[str] = None) -> dict:
        if node_group:
            body = await self._request(
                "environment/control/rest/getcontainerenvvarsbygroup",
                params={"envName": env_name, "nodeGroup": node_group})
        else:
            body = await self._request(
                "environment/control/rest/getcontainerenvvars",
                params={"envName": env_name,
                        "nodeId": await self._resolve_node_id(env_name,
                                                              node_id)})
        return body.get("object") or body.get("vars") or {}

    async def set_container_env_vars(self, env_name: str, variables: dict, *,
                                     node_id: Optional[int] = None,
                                     node_group: Optional[str] = None) -> dict:
        """Replace/merge container env vars (``setcontainerenvvars[bygroup]``).

        Verified live shape for the group form: ``data={"vars": {...}}``.
        """
        if node_group:
            body = await self._request(
                "environment/control/rest/setcontainerenvvarsbygroup",
                json_body={"envName": env_name, "nodeGroup": node_group,
                           "data": {"vars": variables}})
        else:
            body = await self._request(
                "environment/control/rest/setcontainerenvvars",
                json_body={"envName": env_name,
                           "nodeId": await self._resolve_node_id(env_name,
                                                                 node_id),
                           "vars": variables})
        return body.get("object") or body.get("vars") or {}

    async def remove_container_env_var(self, env_name: str, name: str, *,
                                       node_id: Optional[int] = None,
                                       node_group: Optional[str] = None
                                       ) -> dict:
        body = await self._request(
            "environment/control/rest/removecontainerenvvars",
            json_body={"envName": env_name, "name": name,
                       "nodeId": node_id, "nodeGroup": node_group})
        return body.get("object") or body.get("vars") or {}

    async def get_container_volumes(self, env_name: str, *,
                                    node_id: Optional[int] = None,
                                    node_group: Optional[str] = None) -> list:
        if node_group:
            body = await self._request(
                "environment/control/rest/getcontainervolumesbygroup",
                params={"envName": env_name, "nodeGroup": node_group})
        else:
            body = await self._request(
                "environment/control/rest/getcontainervolumesbyid",
                params={"envName": env_name,
                        "nodeId": await self._resolve_node_id(env_name,
                                                              node_id)})
        return body.get("array") or body.get("volumes") or []

    async def add_container_volume(self, env_name: str, path: str, *,
                                   read_only: bool = False,
                                   node_id: Optional[int] = None,
                                   node_group: Optional[str] = None) -> dict:
        if node_group:
            return await self._request(
                "environment/control/rest/addcontainervolumebygroup",
                json_body={"envName": env_name, "nodeGroup": node_group,
                           "path": path,
                           "readOnly": self._bool(read_only)})
        return await self._request(
            "environment/control/rest/addcontainervolume",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name,
                                                             node_id),
                       "path": path, "readOnly": self._bool(read_only)})

    async def remove_container_volume(self, env_name: str, path: str, *,
                                      node_id: Optional[int] = None,
                                      node_group: Optional[str] = None
                                      ) -> dict:
        if node_group:
            return await self._request(
                "environment/control/rest/removecontainervolumebygroup",
                json_body={"envName": env_name, "nodeGroup": node_group,
                           "path": path})
        return await self._request(
            "environment/control/rest/removecontainervolume",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name,
                                                             node_id),
                       "path": path})

    async def get_container_run_config(self, env_name: str, *,
                                       node_id: Optional[int] = None) -> dict:
        """Full Docker run config of one node (``getcontainerrunconfig``)."""
        body = await self._request(
            "environment/control/rest/getcontainerrunconfig",
            params={"envName": env_name,
                    "nodeId": await self._resolve_node_id(env_name, node_id)})
        node = body.get("object")
        return node if isinstance(node, dict) else \
            {k: v for k, v in body.items() if k != "result"}

    async def set_container_entrypoint(self, env_name: str, entrypoint: str, *,
                                       node_id: Optional[int] = None) -> dict:
        body = await self._request(
            "environment/control/rest/setcontainerentrypoint",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name,
                                                             node_id),
                       "entryPoint": entrypoint})
        return _plain(body)

    async def set_container_run_cmd(self, env_name: str, cmd: str, *,
                                    node_id: Optional[int] = None) -> dict:
        body = await self._request(
            "environment/control/rest/setcontainerruncmd",
            json_body={"envName": env_name,
                       "nodeId": await self._resolve_node_id(env_name,
                                                             node_id),
                       "cmd": cmd})
        return _plain(body)

    # -- environment properties (environment/control/rest/*) ------------------

    async def get_env_property(self, env_name: str,
                               name: Optional[str] = None) -> dict:
        """One env property (``getenvproperty``); without ``name`` the
        platform's property list (where the stand supports it)."""
        body = await self._request("environment/control/rest/getenvproperty",
                                   params={"envName": env_name, "name": name})
        node = body.get("object")
        return node if isinstance(node, dict) else \
            {k: v for k, v in body.items() if k != "result"}

    async def set_env_property(self, env_name: str, name: str, value: str
                               ) -> dict:
        """Set then apply an env property (``addenvproperty`` +
        ``applyenvproperty`` - add stores it, apply takes it live)."""
        added = await self._request(
            "environment/control/rest/addenvproperty",
            json_body={"envName": env_name, "name": name, "value": value})
        applied = await self._request(
            "environment/control/rest/applyenvproperty",
            json_body={"envName": env_name, "name": name, "value": value})
        return {"added": _plain(added), "applied": _plain(applied)}

    async def remove_env_property(self, env_name: str, name: str) -> dict:
        return await self._request(
            "environment/control/rest/removeenvproperty",
            json_body={"envName": env_name, "name": name})

    # -- environment export (environment/export/rest/*) -----------------------

    async def export_env(self, env_name: str) -> dict:
        """Start an environment export (``exportenv``) - asynchronous."""
        body = await self._request("environment/export/rest/exportenv",
                                   params={"envName": env_name})
        node = body.get("object")
        return node if isinstance(node, dict) else \
            {k: v for k, v in body.items() if k != "result"}

    async def get_exports(self, env_name: str) -> list:
        body = await self._request("environment/export/rest/getexports",
                                   params={"envName": env_name})
        return body.get("array") or body.get("exports") or []

    async def download_export(self, env_name: str, export_id) -> dict:
        """Download record for one export (``downloadexport``): the platform
        answers with a file URL / size - never the bytes through JSON."""
        body = await self._request(
            "environment/export/rest/downloadexport",
            params={"envName": env_name, "id": export_id})
        return {"id": export_id,
                "url": (body.get("fileUrl") or body.get("url")
                        or body.get("downloadUrl") or body.get("href")),
                "size": body.get("size"),
                "raw": body}

    # -- sessions & API tokens (users/authentication/rest/*) ------------------

    async def get_sessions(self) -> list:
        """Active sessions of the account (``getsessions``), read-only."""
        body = await self._request("users/authentication/rest/getsessions")
        return body.get("array") or body.get("sessions") or []

    async def get_tokens(self) -> list:
        """API tokens of the account (``gettokens``), read-only.

        Token VALUES are secrets: the tool layer masks them, only metadata
        (id, name, scopes, dates) is surfaced.
        """
        body = await self._request("users/authentication/rest/gettokens")
        return body.get("array") or body.get("tokens") or []

    # -- observable-state polling -------------------------------------------

    async def wait_env_status(self, env_name: str, *statuses: str,
                              timeout: float = 120.0,
                              poll_interval: Optional[float] = None) -> dict:
        """Poll ``getenvinfo`` until ``statusName`` is one of ``statuses``.

        On deadline raises :class:`OperationTimeout` with the last observed
        environment info — the operation is NOT declared failed.
        """
        interval = poll_interval if poll_interval is not None else self.poll_interval
        deadline = time.monotonic() + timeout
        observed: Any = None
        while True:
            observed = await self.env_info(env_name)  # EnvironmentNotFound re-raises
            word = observed.get("statusName")
            # exact match, or vocabulary drift between whole words
            # ("sleep" <-> "sleeping"): one being a prefix of the other
            if word in statuses or any(
                    isinstance(word, str) and word and s and
                    (word.startswith(s) or s.startswith(word))
                    for s in statuses if isinstance(s, str)):
                return observed
            if time.monotonic() >= deadline:
                raise OperationTimeout(
                    f"environment [{env_name}] still "
                    f"[{observed.get('statusName')}] after {timeout}s "
                    f"(wanted {sorted(statuses)}); the operation may still "
                    f"be running on the platform",
                    env_name=env_name, target=list(statuses), observed=observed)
            await asyncio.sleep(interval)

    async def wait_env_gone(self, env_name: str, *, timeout: float = 120.0,
                            poll_interval: Optional[float] = None) -> None:
        """Poll until the environment no longer exists (delete verification)."""
        interval = poll_interval if poll_interval is not None else self.poll_interval
        deadline = time.monotonic() + timeout
        observed: Any = None
        while True:
            try:
                observed = await self.env_info(env_name)
            except EnvironmentNotFoundError:
                return
            if time.monotonic() >= deadline:
                raise OperationTimeout(
                    f"environment [{env_name}] still exists after {timeout}s "
                    f"(status [{observed.get('statusName')}]); deletion may "
                    f"still be running on the platform",
                    env_name=env_name, target=["gone"], observed=observed)
            await asyncio.sleep(interval)

    async def wait_nodes_ready(self, env_name: str, *, timeout: float = 120.0,
                               poll_interval: Optional[float] = None) -> dict:
        """Poll until every node reports ready (topology/scaling done).

        Node status is string ``"ok"`` on classic stands and numeric ``1`` on
        VHC 8.15.1 - both count as ready.
        """
        interval = poll_interval if poll_interval is not None else self.poll_interval
        deadline = time.monotonic() + timeout
        observed: Any = None
        while True:
            observed = await self.env_info(env_name)
            nodes = observed.get("nodes", [])
            if nodes and all(n.get("status") in ("ok", "running", 1)
                             for n in nodes):
                return observed
            if time.monotonic() >= deadline:
                raise OperationTimeout(
                    f"nodes of [{env_name}] not ready after {timeout}s; "
                    f"topology work may still be running on the platform",
                    env_name=env_name, target=["nodes_ok"], observed=observed)
            await asyncio.sleep(interval)
