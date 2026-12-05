"""MCP tool surface for Virtuozzo Application Management Assistant: specs, safety gates, execution.

The tool list follows docs/PLAN.md section 2 (``envs_list`` .. ``op_result``).
Every tool runs with the *caller's own* platform session (auth passthrough:
the server never stores credentials), and every mutating tool is gated:

- **``confirm=true``** (JSON boolean) is required on every mutating tool.
  Anything else (missing, ``"true"``, ``1``) is refused *before* any platform
  call happens.
- **``env_delete``** additionally requires the account ``password``, which is
  forwarded once to ``deleteenv`` and never stored or echoed.

Execution errors come back as MCP tool results with ``isError: true`` (per the
MCP spec, tool failures are in-band results, not JSON-RPC errors); a deadline
hit is *not* an error — Jelastic operations are fire-and-forget, so a timeout
returns ``status: "in_progress"`` with the last observed state.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from . import deploy_templates, security
from .jelastic_client import (
    AccessDeniedError,
    AuthFailedError,
    DeleteInProgressError,
    DomainUnavailableError,
    EnvironmentNotFoundError,
    InvalidParameterError,
    JelasticClient,
    JelasticError,
    MalformedResponseError,
    ManifestError,
    MarketplaceAppNotFoundError,
    MethodNotAvailableError,
    MigrationNotPossibleError,
    NodeNotFoundError,
    NotInstalledError,
    OperationFailedError,
    OperationTimeout,
    PortConflictError,
    RedirectBlockedError,
    SessionExpiredError,
)

# --- auth passthrough -------------------------------------------------------


class NoCredentialsError(Exception):
    """Neither the HTTP headers nor the stdio env vars carry platform auth."""


@dataclass(frozen=True)
class AuthConfig:
    """Where and as whom to call the platform. Held per request, never stored."""

    host: str
    session: str

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> "AuthConfig":
        """HTTP mode: X-Jelastic-Host + X-Jelastic-Session (case-insensitive)."""
        lowered = {str(k).lower(): v for k, v in headers.items()}
        host = lowered.get("x-jelastic-host")
        session = lowered.get("x-jelastic-session")
        if not host or not session:
            raise NoCredentialsError(
                "X-Jelastic-Host and X-Jelastic-Session headers are required")
        return cls(host=host, session=session)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "AuthConfig":
        """stdio mode: JELASTIC_HOST + JELASTIC_SESSION environment variables."""
        env = os.environ if env is None else env
        host = env.get("JELASTIC_HOST")
        session = env.get("JELASTIC_SESSION")
        if not host or not session:
            raise NoCredentialsError(
                "JELASTIC_HOST and JELASTIC_SESSION environment variables "
                "are required")
        return cls(host=host, session=session)


# --- input helpers ----------------------------------------------------------


class ToolInputError(Exception):
    """Tool arguments are missing or malformed (maps to an in-band error)."""


def _req_str(args: dict, name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"argument [{name}] must be a non-empty string")
    return value.strip()


def _opt_str(args: dict, name: str) -> Optional[str]:
    value = args.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"argument [{name}] must be a string")
    return value.strip() or None


def _req_int(args: dict, name: str) -> int:
    value = args.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"argument [{name}] must be an integer")
    return int(value)


def _opt_int(args: dict, name: str) -> Optional[int]:
    if args.get(name) is None:
        return None
    return _req_int(args, name)


def _cloudlet_split(total: int) -> dict:
    """Wizard cloudlet preset -> fixed/flexible split (fixed 1, rest flexible)."""
    if total < 2:
        raise ToolInputError(
            "argument [cloudlets] must be at least 2 (1 fixed + flexible)")
    return {"fixedCloudlets": 1, "flexibleCloudlets": total - 1}


def _stack_node(stack: str, node_group: str,
                cloudlets: Optional[int], *,
                framework: Optional[str] = None,
                database: bool = False) -> dict:
    """'php:8.3' -> nodeType 'php'; 'docker:nginx:alpine' -> docker node.

    Docker form: ``docker:<image>[:<tag>]`` builds the ``nodeType: docker``
    shape with ``customitem`` dockerName/dockerTag - the docker-centric
    platforms (VHC) require this (verified live).

    Native stacks map to the platform's REAL template ids (``tomcat``,
    ``nodejs``, ``mysql``... via :data:`deploy_templates.TEMPLATE_CANDIDATES`)
    - a made-up nodeType makes the platform fall back to its default (nginx)
    topology (user: "почему был выбран nginx?").
    """
    stack = stack.strip()
    if not stack:
        raise ToolInputError("empty stack/db spec")
    if stack.startswith("docker:"):
        rest = stack[len("docker:"):].strip()
        if ":" in rest:
            image, tag = rest.rsplit(":", 1)
        else:
            image, tag = rest, "latest"
        image, tag = image.strip(), tag.strip()
        if (not image or not tag or any(c.isspace() for c in image + tag)
                or "/" == image[:1]):
            raise ToolInputError(f"invalid docker spec [{stack}]")
        spec = {"nodeType": "docker", "nodeGroup": node_group,
                "displayName": f"{image}:{tag}", "count": 1,
                # Write shape is 'metadata' (verified live: createenvironment
                # rejects 'customitem', demanding "metadata.dockerName or
                # image"); customitem is only the read shape.
                "metadata": {"dockerName": image, "dockerTag": tag}}
        if cloudlets is not None:
            spec.update(_cloudlet_split(cloudlets))
        return spec
    base = stack.split(":", 1)[0].strip()
    if not base:
        raise ToolInputError(f"invalid stack/db spec [{stack}]")
    from .deploy_templates import template_candidates
    candidates = template_candidates(base, framework, database=database)
    node_type = candidates[0]
    spec = {"nodeType": node_type, "nodeGroup": node_group,
            "displayName": stack, "count": 1}
    if cloudlets is not None:
        spec.update(_cloudlet_split(cloudlets))
    return spec


# --- tool specs -------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    handler: Callable  # async (JelasticClient, dict) -> payload dict

    @property
    def mutating(self) -> bool:
        """Single source of truth: a mutating tool requires ``confirm``."""
        return "confirm" in self.input_schema.get("required", [])

    @property
    def annotations(self) -> dict:
        return {
            "title": self.name.replace("_", " ").title(),
            "readOnlyHint": not self.mutating,
            "destructiveHint": self.mutating,
            "idempotentHint": self.name in ("env_stop", "env_sleep", "env_delete",
                                            "env_var_set", "topology_change"),
            "openWorldHint": False,
        }

    def to_mcp(self) -> dict:
        return {"name": self.name, "description": self.description,
                "inputSchema": self.input_schema, "annotations": self.annotations}


def _schema(properties: dict, required=(), *, mutating: bool) -> dict:
    properties = dict(properties)
    required_l: list = list(required)
    if mutating:
        properties["confirm"] = {
            "type": "boolean",
            "description": (
                "Safety gate. Must be the JSON boolean true, and ONLY after "
                "the user has explicitly confirmed this action. Any other "
                "value is refused and nothing is executed."),
        }
        required_l.append("confirm")
    return {"type": "object", "properties": properties,
            "required": required_l, "additionalProperties": False}


_ENV_NAME = {
    "type": "string",
    "description": "Environment name (its subdomain label, e.g. 'my-app').",
    "pattern": r"^[a-z0-9][a-z0-9-]{2,62}$",
    "maxLength": 63,
}

# Anchored validation patterns (docs/SECURITY.md mitigation 4).
NODE_GROUP = {"type": "string", "pattern": r"^[a-z0-9][a-z0-9-]{0,15}$",
              "maxLength": 16}
CONTEXT = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
           "maxLength": 64}
STACK = {"type": "string", "pattern": r"^[a-z0-9][a-z0-9.:+_-]{0,31}$",
         "maxLength": 32}
#: stack spec OR a user-supplied registry image (deploy-anything, tier 3):
#: 'docker:registry.example.com/app:1.0' must fit.
STACK_OR_IMAGE = {"type": "string",
                  "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,199}$",
                  "maxLength": 200}
VERSION = {"type": "string", "pattern": r"^[A-Za-z0-9.]{1,16}$",
           "maxLength": 16}
TEXT = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._:-]{0,63}$",
        "maxLength": 64}
# Marketplace shapes (live VHC 8.15.1): category slugs carry '/', catalog
# app ids may carry _/+, install ids are appUniqueName ('app@env'), and a
# search query is free text - a pattern there would refuse real searches.
MP_QUERY = {"type": "string", "minLength": 1, "maxLength": 100}
MP_CATEGORY = {"type": "string", "maxLength": 64,
               "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,63}$"}
MP_APP_ID = {"type": "string", "maxLength": 128,
             "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._:@+-]{0,127}$"}
MP_INSTALL_ID = {"type": "string", "maxLength": 254,
                 "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._:@+-]{0,253}$"}
DOMAIN = {"type": "string", "maxLength": 253,
          "pattern": r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
                     r"(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"}
REGION = {"type": "string", "maxLength": 64,
          "pattern": r"^[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,63}$",
          "description": "Target region name exactly as returned by "
                         "regions_list (passed through unchanged)."}
ARCHIVE = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
           "maxLength": 128}
STATUS = {"type": "string", "pattern": r"^[a-z_]{1,32}$", "maxLength": 32}
SOURCE_URL = {"type": "string", "maxLength": 2048,
              "description": "Public http(s) source URL: a git repository "
                             "(https://github.com/org/repo[.git]) or a source "
                             "archive (.zip/.tar.gz). SSH-style "
                             "git@host:org/repo is accepted and normalized. "
                             "SSRF-guarded: private targets are refused."}
BRANCH = {"type": "string", "maxLength": 128,
          "pattern": r"^[A-Za-z0-9._/-]{1,128}$",
          "description": "Git branch (default: the repository's default "
                         "branch)."}
RUNTIME_IMAGE = {"type": "string", "maxLength": 256,
                 "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,255}$",
                 "description": "Docker runtime image, e.g. 'rust:1.80-slim' "
                                "or your own registry image. The special "
                                "value 'vps' generates the Tier 4 VPS-node "
                                "bootstrap instead of a container."}
APP_PORT = {"type": "integer", "minimum": 1, "maximum": 65535,
            "description": "App listen port (also exported as PORT; the app "
                           "must bind 0.0.0.0). Default: the detected "
                           "language/framework convention."}

# --- T13 coverage parameter shapes -----------------------------------------
# Every pattern is anchored (docs/SECURITY.md mitigation 4) and re-checked in
# the handlers where semantics cannot be expressed as a regex.

NODE_ID = {"type": "integer", "minimum": 1, "maximum": 10000000,
           "description": "Node id from env_info."}
ENTITY_ID = {"type": "integer", "minimum": 1, "maximum": 10000000,
             "description": "Numeric id of the target record (endpoint, "
                            "firewall rule, trigger or task)."}
PORT = {"type": "integer", "minimum": 1, "maximum": 65535,
        "description": "TCP/UDP port number."}
PROTOCOL = {"type": "string", "enum": ["TCP", "UDP", "tcp", "udp"],
            "description": "Protocol: TCP or UDP."}
DIRECTION = {"type": "string", "enum": ["ACCEPT", "DROP", "accept", "drop"],
             "description": "Firewall rule action (the platform's rule "
                            "'action'): ACCEPT allows the traffic, DROP "
                            "blocks it."}
SUBNET = {"type": "string", "maxLength": 18,
          "pattern": r"^([0-9]{1,3}\.){3}[0-9]{1,3}(/(3[0-2]|[12]?[0-9]))?$",
          "description": "Source IPv4 subnet (CIDR), e.g. '0.0.0.0/0' "
                         "(the whole Internet) or '203.0.113.5/32'."}
FILE_PATH = {"type": "string", "maxLength": 256,
             "pattern": r"^/[A-Za-z0-9._/+-]*$",
             "description": "Absolute file path inside the node, e.g. "
                            "'/var/www/webroot/ROOT/index.html'. Traversal "
                            "segments ('..') are refused."}
FILE_CONTENT = {"type": "string", "maxLength": 524288,
                "description": "Base64 of the UTF-8 text file content "
                               "(decoded size cap 256 KB). The content is "
                               "never echoed back in results."}
FILE_TEXT = {"type": "string", "maxLength": 65536,
             "description": "Text to write (max 64 KB). Never echoed back "
                            "in results."}
FILE_FIND = {"type": "string", "maxLength": 4096,
             "description": "Text to find (find/replace mode)."}
METRIC = {"type": "string",
          "enum": ["CPU", "RAM", "DISK", "NET", "REQUESTS"],
          "description": "Scaling metric: CPU, RAM, DISK, NET or REQUESTS."}
THRESHOLD = {"type": "number", "minimum": 0, "maximum": 100,
             "description": "Metric percent threshold (0-100)."}
CRON = {"type": "string", "maxLength": 64,
        "pattern": r"^[0-9*/, \-]+$",
        "description": "Five-field cron expression (minute hour day-of-month "
                       "month day-of-week), e.g. '0 2 * * *'."}

# Wave 2 shapes: PEM material (multiline, never echoed back), free-form
# command text, property names and export ids.
PEM_TEXT_CERT = {
    "type": "string", "minLength": 1, "maxLength": 65536,
    "description": "PEM certificate text (starts '-----BEGIN "
                   "CERTIFICATE-----'). Forwarded once, never echoed back."}
PEM_TEXT_KEY = {
    "type": "string", "minLength": 1, "maxLength": 65536,
    "description": "PEM private key text (starts '-----BEGIN ... PRIVATE "
                   "KEY-----'). Forwarded once, never echoed back."}
PEM_TEXT_CHAIN = {
    "type": "string", "maxLength": 65536,
    "description": "Optional PEM intermediate chain. Forwarded once, never "
                   "echoed back."}
CMD_TEXT = {"type": "string", "minLength": 1, "maxLength": 4096,
            "description": "Free-form command/entrypoint text."}
PROP_NAME = {"type": "string", "minLength": 1, "maxLength": 128,
             "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
             "description": "Environment property name (key)."}
EXPORT_ID = {"type": ["integer", "string"],
             "description": "Export id exactly as listed by env_getexports.",
             "minimum": 0, "maximum": 1000000000000,
             "maxLength": 128,
             "pattern": r"^[A-Za-z0-9._-]{1,128}$"}
COMMAND = {"type": "string", "maxLength": 256,
           "pattern": r"^[A-Za-z0-9 ._/:,@%+=,-]+$",
           "description": "What the scheduled task runs, e.g. "
                          "'restart' or '/opt/backup.sh'."}
EMAIL = {"type": "string", "maxLength": 254,
         "pattern": r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$",
         "description": "Teammate's account email."}
ROLE = {"type": "string", "enum": ["admin", "user", "viewer"],
        "description": "Access role: admin (full control), user (deploy and "
                       "manage), viewer (read-only)."}
TIME_POINT = {"type": "string", "maxLength": 32,
              "pattern": r"^([0-9]{4}-[0-9]{2}-[0-9]{2}"
                         r"([T ][0-9]{2}:[0-9]{2}(:[0-9]{2})?Z?)?"
                         r"|[0-9]{1,13})$",
              "description": "Date/time: 'YYYY-MM-DD' (ISO date) or epoch "
                             "seconds."}

_CONFIRM_NOTE = ("Changes the platform state. Requires confirm=true after "
                 "explicit user confirmation.")


# --- handlers ---------------------------------------------------------------


async def _h_envs_list(client: JelasticClient, args: dict) -> dict:
    envs = await client.list_envs()
    return {"environments": envs, "count": len(envs)}


async def _h_env_info(client: JelasticClient, args: dict) -> dict:
    return {"env": await client.env_info(_req_str(args, "env_name"))}


async def _h_env_stats(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    rows = await client.env_stats(env_name)
    return {"env_name": env_name,
            "nodes": [_stat_row(row) for row in rows]}


def _stat_row(row: dict) -> dict:
    """Normalize a getsumstat row to the tool contract.

    Live rows carry lowercase ``nodeid`` (string) and ``mem``/``memTotal``
    (KB) instead of the id/ram fields consumers expect - bridge the names
    here so every stand yields the same shape.
    """
    row = dict(row)
    node_id = row.get("id", row.get("nodeId"))
    if node_id is None and row.get("nodeid") is not None:
        try:
            node_id = int(row["nodeid"])
        except (TypeError, ValueError):
            node_id = row["nodeid"]
    if node_id is not None:
        row.setdefault("id", node_id)
        row.setdefault("nodeId", node_id)
    if "ram" not in row:
        mem, total = row.get("mem"), row.get("memTotal")
        if total:
            try:
                row["ram"] = round(float(mem or 0) / float(total) * 100, 1)
            except (TypeError, ValueError):
                pass
        elif mem is not None:
            row["ram"] = mem
    return row


async def _h_env_create(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    stack = _opt_str(args, "stack") or "php:8.3"
    framework = _opt_str(args, "framework") or None
    db = _opt_str(args, "db")
    cloudlets = _opt_int(args, "cloudlets")
    nodes = [_stack_node(stack, "cp", cloudlets, framework=framework)]
    if db:
        nodes.append(_stack_node(db, "db", cloudlets, database=True))
    result = await client.create_env(
        env_name, nodes=nodes, engine=stack,
        region=_opt_str(args, "region"),
        display_name=_opt_str(args, "display_name"))
    result["detail"] = ("environment creation accepted (asynchronous); poll "
                        "with op_result(env_name, op='status') or env_info")
    return result


async def _h_env_start(client: JelasticClient, args: dict) -> dict:
    return await client.start_env(_req_str(args, "env_name"))


async def _h_env_stop(client: JelasticClient, args: dict) -> dict:
    return await client.stop_env(_req_str(args, "env_name"))


async def _h_env_sleep(client: JelasticClient, args: dict) -> dict:
    return await client.sleep_env(_req_str(args, "env_name"))


async def _h_env_delete(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    password = args.get("password")
    if not isinstance(password, str) or not password:
        # Reached only when the schema is bypassed; kept defensive.
        raise ToolInputError("argument [password] is required for env_delete")
    result = await client.delete_env(env_name, password, wait=True)
    result["detail"] = "environment deleted and verified gone"
    return result


async def _h_node_scale(client: JelasticClient, args: dict) -> dict:
    return await client.scale_node(
        _req_str(args, "env_name"), _req_int(args, "node_id"),
        _req_int(args, "fixed_cloudlets"), _req_int(args, "flexible_cloudlets"))


def _group_specs(nodes: list) -> dict:
    """Collapse a node list to per-group {count, fixed, flexible} specs."""
    groups: dict = {}
    for node in nodes:
        group = str(node.get("nodeGroup") or node.get("nodeType") or "cp")
        entry = groups.setdefault(group, {"count": 0,
                                          "fixedCloudlets":
                                              node.get("fixedCloudlets"),
                                          "flexibleCloudlets":
                                              node.get("flexibleCloudlets")})
        entry["count"] += 1
    return groups


async def _h_topology_change(client: JelasticClient, args: dict) -> dict:
    """Route by what actually changes (verified live shapes):

    - scaling EXISTING groups -> ``applynodegroupdata`` per group
      (``editnodegroup`` answers 1102 for adds);
    - adding/removing groups -> ``changetopology`` with the full node list
      (the verified add path; the ``env`` descriptor is added by the client).
    """
    env_name = _req_str(args, "env_name")
    nodes = args.get("nodes")
    if not isinstance(nodes, list) or not nodes or \
            not all(isinstance(n, dict) for n in nodes):
        raise ToolInputError("argument [nodes] must be a non-empty array of "
                             "node specs")
    requested = {}
    for spec in nodes:
        group = str(spec.get("nodeGroup") or spec.get("nodeType") or "cp")
        requested[group] = spec
    info = await client.env_info(env_name)
    current = _group_specs(info.get("nodes") or [])
    if requested and set(requested) == set(current):
        changed = {}
        for group, spec in requested.items():
            want_count = spec.get("count")
            changes = {}
            if want_count is not None and int(want_count) != \
                    current[group]["count"]:
                changes["count"] = int(want_count)
            for key in ("fixedCloudlets", "flexibleCloudlets"):
                if spec.get(key) is not None and int(spec[key]) != \
                        current[group].get(key):
                    changes[key] = int(spec[key])
            if changes:
                changed[group] = await client.apply_node_group_data(
                    env_name, group,
                    count=changes.get("count"),
                    fixed_cloudlets=changes.get("fixedCloudlets"),
                    flexible_cloudlets=changes.get("flexibleCloudlets"))
        return {"env_name": env_name, "scaled_groups": sorted(changed),
                "detail": ("node group scaling applied via applynodegroupdata "
                           "(asynchronous); poll with op_result(env_name, "
                           "op='nodes_ready')") if changed else
                          "topology already matches the request"}
    result = await client.change_topology(env_name, nodes)
    result["detail"] = ("topology change accepted (asynchronous); poll with "
                        "op_result(env_name, op='nodes_ready')")
    return result


async def _h_deploy_archive(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    url = _opt_str(args, "url")
    archive = _opt_str(args, "archive")
    if bool(url) == bool(archive):
        raise ToolInputError("exactly one of [url] or [archive] is required")
    if url:
        security.validate_url(url)  # SSRF guard: refuse private/metadata targets
    return await client.deploy_archive(
        env_name, context=_opt_str(args, "context") or "ROOT",
        url=url, archive=archive, node_group=_opt_str(args, "node_group"))


def _check_jps_settings(settings: Any) -> Optional[dict]:
    """Validate the ``settings`` JSON for a JPS install/update.

    Accepts an object or a JSON string of one; the result is always a plain
    ``{name: value}`` dict with scalar or list-of-scalar values (same caps as
    marketplace install settings). Anything else is a named refusal BEFORE
    any platform call.
    """
    if settings is None:
        return None
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except ValueError:
            raise ToolInputError(
                "argument [settings] must be valid JSON (an object of "
                "{name: value} pairs)")
    if not isinstance(settings, dict):
        raise ToolInputError(
            "argument [settings] must be an object of {name: value} pairs")
    if len(settings) > 40:
        raise ToolInputError("argument [settings] must have at most 40 keys")
    for key, value in settings.items():
        if not isinstance(key, str) or not key or len(key) > 128:
            raise ToolInputError("argument [settings] has an invalid key")
        items = value if isinstance(value, list) else [value]
        if isinstance(value, list) and len(value) > 25:
            raise ToolInputError(
                f"setting [{key}] accepts at most 25 list values")
        for item in items:
            if isinstance(item, bool) or isinstance(item, (str, int, float)):
                if isinstance(item, str) and len(item) > 4096:
                    raise ToolInputError(
                        f"setting [{key}] value is too long (max 4096)")
                continue
            raise ToolInputError(
                f"setting [{key}] must be a scalar or a list of scalars")
    return settings


def _jps_target(args: dict) -> Tuple[str, str, Optional[dict]]:
    """(env_name, jps manifest, validated settings) for JPS install/update."""
    env_name = _req_str(args, "env_name")
    jps = _req_str(args, "jps")
    if security.looks_like_url(jps):
        security.validate_url(jps)  # SSRF guard on manifest URLs
    return env_name, jps, _check_jps_settings(args.get("settings"))


async def _h_jps_install(client: JelasticClient, args: dict) -> dict:
    """Install a JPS manifest (URL or inline YAML) into an environment."""
    env_name, jps, settings = _jps_target(args)
    result = await client.jps_install(env_name, jps, settings=settings,
                                      skip_node_emails=True)
    for field in ("successText", "message", "text"):
        if isinstance(result.get(field), str):
            result[field] = _frame_platform_text(result[field])
    shown = jps if security.looks_like_url(jps) else "<inline manifest>"
    result["detail"] = (f"JPS package [{shown}] install started in "
                        f"[{env_name}] (asynchronous); on failure read the "
                        f"Cloud Scripting console with jps_log")
    return result


async def _h_jps_update(client: JelasticClient, args: dict) -> dict:
    """Apply a type:update JPS manifest to an existing environment."""
    env_name, jps, _ignored = _jps_target(args)
    result = await client.jps_update(env_name, jps)
    for field in ("successText", "message", "text"):
        if isinstance(result.get(field), str):
            result[field] = _frame_platform_text(result[field])
    shown = jps if security.looks_like_url(jps) else "<inline manifest>"
    result["detail"] = (f"JPS update [{shown}] applied to [{env_name}] "
                        f"(asynchronous); on failure read the Cloud Scripting "
                        f"console with jps_log")
    return result


async def _h_jps_log(client: JelasticClient, args: dict) -> dict:
    """Cloud Scripting console: where JPS install/update errors surface."""
    result = await client.jps_log()
    lines = [_frame_platform_text(line) for line in result["lines"]]
    shown = lines[-100:]
    return {"lines": shown, "count": len(shown),
            "total": len(lines),
            "truncated": len(lines) > len(shown),
            "detail": ("Cloud Scripting console (newest last); JPS install "
                       "failures report the exact action error here")}


async def _h_regions_list(client: JelasticClient, args: dict) -> dict:
    regions = await client.regions_list()
    return {"regions": regions, "count": len(regions)}


async def _h_env_migrate(client: JelasticClient, args: dict) -> dict:
    """Move an environment to another region: pre-flight check then migrate.

    The result always carries the from -> to recap so the confirm card and
    the history show exactly what moved where.
    """
    env_name = _req_str(args, "env_name")
    region = _req_str(args, "region")
    info = await client.env_info(env_name)
    current = str(info.get("region") or "") or None
    if current is not None and region == current:
        raise ToolInputError(
            f"environment [{env_name}] is already in region [{region}]; "
            f"pick a different destination region")
    known = await client.regions_list()
    names = [r["name"] for r in known]
    if names and region not in names:
        raise ToolInputError(
            f"unknown region [{region}]; available regions: "
            + ", ".join(names))
    check = await client.check_migration(env_name)
    if not check.get("possible", True):
        raise MigrationNotPossibleError(
            None,
            check.get("reason")
            or ("the platform reports migration is not possible for this "
                "environment right now"),
            {"envName": env_name, "region": region})
    result = await client.migrate_env(env_name, region)
    recap = (f"[{env_name}] moved from [{current or 'unknown'}] "
             f"to [{region}]")
    return {"env_name": env_name, "from": current, "to": region,
            "recap": recap, "migration": result,
            "detail": (f"migration of [{env_name}] from [{current or 'unknown'}] "
                       f"to [{region}] accepted (asynchronous); poll with "
                       f"env_info and verify the region field")}


async def _h_db_add(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    engine = _req_str(args, "engine")
    version = _opt_str(args, "version")
    cloudlets = _opt_int(args, "cloudlets")
    info = await client.env_info(env_name)
    existing = info.get("nodes", [])
    if any(n.get("nodeGroup") == "db" for n in existing):
        raise ToolInputError(
            f"environment [{env_name}] already has a database node group")
    # Rebuild current group specs (counts preserved) and append the db group.
    specs = []
    seen = set()
    for node in existing:
        group = node.get("nodeGroup", "cp")
        if group in seen:
            continue
        seen.add(group)
        specs.append({
            "nodeType": node.get("nodeType", group), "nodeGroup": group,
            "count": sum(1 for n in existing if n.get("nodeGroup") == group),
            "fixedCloudlets": node.get("fixedCloudlets", 1),
            "flexibleCloudlets": node.get("flexibleCloudlets", 7),
        })
    db_display = f"{engine}:{version}" if version else engine
    db_spec = {"nodeType": engine, "nodeGroup": "db",
               "displayName": db_display, "count": 1}
    if cloudlets is not None:
        db_spec.update(_cloudlet_split(cloudlets))
    specs.append(db_spec)
    result = await client.change_topology(env_name, specs)
    result["detail"] = (f"database node group [{db_display}] added "
                        "(asynchronous); poll with op_result(env_name, "
                        "op='nodes_ready')")
    return result


def _frame_platform_text(value: Any) -> Any:
    """Frame platform-returned text fields as untrusted data (T4)."""
    if isinstance(value, str):
        return security.frame_untrusted(value)
    return value


def _frame_logs_value(value: Any, key: str = "") -> Any:
    """Recursively frame prose fields of platform log payloads (T4)."""
    if isinstance(value, dict):
        return {k: _frame_logs_value(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_frame_logs_value(v, key) for v in value]
    if isinstance(value, str) and key in ("message", "text", "body"):
        return _frame_platform_text(value)
    return value


async def _h_logs_read(client: JelasticClient, args: dict) -> dict:
    """Three live shapes behind one tool: the log-file listing (``getlogs``),
    one file's content (``readlog`` -> ``{linescount, body}``), or the log
    directory tree (``getlogslist``). All are per-node; ``node_id`` defaults
    to the environment's master node."""
    env_name = _req_str(args, "env_name")
    node_id = _opt_int(args, "node_id")
    path = _opt_str(args, "path")
    if args.get("list_dirs") is True:
        entries = await client.get_logs_list(env_name, node_id=node_id)
        return {"env_name": env_name, "dirs": _frame_logs_value(entries),
                "count": len(entries)}
    if path:
        result = await client.read_log(
            env_name, path, node_id=node_id, line=_opt_int(args, "line"))
        return {"env_name": env_name,
                "path": result["path"],
                "linescount": result["linescount"],
                "body": _frame_logs_value(result.get("body", ""), "body")}
    logs = await client.get_logs(env_name, node_id=node_id,
                                 limit=_opt_int(args, "limit"))
    return {"env_name": env_name, "logs": _frame_logs_value(logs),
            "count": len(logs)}


async def _h_env_var_get(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_group = _opt_str(args, "node_group") or "cp"
    return {"env_name": env_name, "node_group": node_group,
            "vars": await client.get_env_variables(env_name,
                                                   node_group=node_group)}


async def _h_env_var_set(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_group = _opt_str(args, "node_group") or "cp"
    variables = args.get("vars")
    if not isinstance(variables, dict) or not variables:
        raise ToolInputError("argument [vars] must be a non-empty object")
    return {"env_name": env_name, "node_group": node_group,
            "vars": await client.set_env_variables(env_name, variables,
                                                   node_group=node_group)}


async def _h_ssl_letsencrypt(client: JelasticClient, args: dict) -> dict:
    return await client.bind_ssl(_req_str(args, "env_name"),
                                 _req_str(args, "ext_domain"))


async def _h_marketplace_list(client: JelasticClient, args: dict) -> dict:
    category = args.get("category")
    if category is None:
        return {"categories": await client.marketplace_categories()}
    if isinstance(category, bool) or not isinstance(category, (str, int)):
        raise ToolInputError("argument [category] must be a category name")
    if isinstance(category, int):
        # Legacy numeric categories (classic catalogs). The live catalog is
        # slug-based, so a number can only mean "list everything".
        apps = await client.marketplace_apps()
    else:
        apps = await client.marketplace_apps(category=str(category))
    return {"category": category, "apps": apps, "count": len(apps)}


# --- marketplace install questions (JPS settings.fields) ---------------------
#
# Live VHC 8.15.1 (verified): ``getappinfo?id=<app_id>`` returns the manifest
# at ``app.jps.settings.fields``. Field kinds seen live: list, checkbox,
# string, envname, regionlist (inside ``showIf`` conditional groups) and the
# non-interactive displayfield. Checkboxes carry their default in ``value``;
# lists carry ``default`` + ``values[{value, caption}]``.

_MP_SECRET_RE = re.compile(r"pass|secret|token|api[-_]?key|credential", re.I)


def _mp_secret_field(field: dict) -> bool:
    if str(field.get("type", "")).lower() == "password":
        return True
    return bool(_MP_SECRET_RE.search(str(field.get("name", ""))))


def _mp_values(field: dict) -> Optional[list]:
    values = field.get("values")
    if not isinstance(values, list):
        return None
    out = []
    for item in values:
        if isinstance(item, dict):
            value = item.get("value")
            out.append({"value": value,
                        "caption": item.get("caption") or str(value)})
        else:
            out.append({"value": item, "caption": str(item)})
    return out or None


def _mp_question(field: dict) -> Optional[dict]:
    """One JPS settings field -> an install question with a default.

    ``displayfield`` rows are captions, not questions - dropped. ``showIf``
    conditional groups survive as ``{value: [question, ...]}`` so flows can
    ask them exactly when the condition holds (cross-region packages ask
    regions this way).
    """
    typ = str(field.get("type") or "string")
    name = field.get("name")
    if not name or typ == "displayfield":
        return None
    default = field.get("default")
    if default is None and typ == "checkbox":
        default = bool(field.get("value"))
    question = {"name": name, "type": typ,
                "caption": field.get("caption") or name,
                "default": default,
                "required": bool(field.get("required"))}
    values = _mp_values(field)
    if values:
        question["values"] = values
    if field.get("regex"):
        question["regex"] = str(field["regex"])
    if field.get("placeholder"):
        question["placeholder"] = str(field["placeholder"])
    if field.get("randomName"):
        question["randomName"] = True
    if field.get("multiSelect"):
        question["multiSelect"] = True
    for bound in ("min", "max"):
        if isinstance(field.get(bound), int):
            question[bound] = field[bound]
    if field.get("hidden"):
        question["hidden"] = True
    if field.get("disabled"):
        question["disabled"] = True
    if _mp_secret_field(field):
        question["secret"] = True
    tooltip = field.get("tooltip")
    if isinstance(tooltip, str) and tooltip:
        question["tooltip"] = tooltip[:300]
    show_if = field.get("showIf")
    if isinstance(show_if, dict):
        groups = {}
        for value, variants in show_if.items():
            if isinstance(variants, list):
                qs = [q for q in (_mp_question(f2) for f2 in variants) if q]
                if qs:
                    groups[str(value)] = qs
        if groups:
            question["showIf"] = groups
    return question


def _mp_questions(body: dict) -> Tuple[dict, list]:
    """getappinfo body -> (compact app meta, install questions)."""
    app = body.get("app") or {}
    fields = (((app.get("jps") or {}).get("settings") or {}).get("fields")
              or (body.get("settings") or {}).get("fields") or [])
    questions = [q for q in (_mp_question(f) for f in fields
                             if isinstance(f, dict)) if q]
    return JelasticClient.normalize_mp_app(app), questions


def _mp_question_index(questions: list) -> dict:
    """Flat name -> question map, including conditional (showIf) fields."""
    index = {}
    for question in questions:
        index[question["name"]] = question
        for variants in (question.get("showIf") or {}).values():
            for sub in variants:
                index.setdefault(sub["name"], sub)
    return index


def _mp_mask_questions(questions: list) -> list:
    """Copy of install questions with secret DEFAULTS masked.

    Details output only: password-type fields are masked everywhere, so a
    generated default never reaches the model. Install fills the real
    defaults from the raw manifest (never masked) invisibly.
    """
    out = []
    for question in questions:
        q = dict(question)
        if q.get("secret") and q.get("default"):
            q["default"] = security.MASK
        if isinstance(q.get("showIf"), dict):
            q["showIf"] = {key: (_mp_mask_questions(variants)
                                 if isinstance(variants, list) else variants)
                           for key, variants in q["showIf"].items()}
        out.append(q)
    return out


def _coerce_setting(question: dict, name: str, value):
    """Validate + coerce one setting value against its manifest question."""
    typ = question.get("type")
    if typ == "checkbox":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in (
                "true", "false", "1", "0", "yes", "no"):
            return value.lower() in ("true", "1", "yes")
        raise ToolInputError(
            f"setting [{name}] is a checkbox (yes/no): pass true or false")
    if typ in ("list", "regionlist"):
        items = value
        if isinstance(items, str):
            items = ([p for p in (s.strip() for s in items.split(",")) if p]
                     if question.get("multiSelect") else [items])
        if not isinstance(items, list) or not items or not all(
                isinstance(i, str) for i in items):
            raise ToolInputError(
                f"setting [{name}] must be "
                + ("a list of values" if question.get("multiSelect")
                   else "one value"))
        allowed = {str(v.get("value")) for v in question.get("values") or []}
        if typ == "list" and allowed:
            bad = [i for i in items if i not in allowed]
            if bad:
                raise ToolInputError(
                    f"setting [{name}] value(s) [{', '.join(bad)}] are not "
                    f"offered by the package; choose from: "
                    + ", ".join(sorted(allowed)))
        min_n, max_n = question.get("min"), question.get("max")
        if min_n is not None and len(items) < min_n:
            raise ToolInputError(
                f"setting [{name}] needs at least {min_n} value(s)")
        if max_n is not None and len(items) > max_n:
            raise ToolInputError(
                f"setting [{name}] accepts at most {max_n} value(s)")
        return items if question.get("multiSelect") else items[0]
    # string-like: string, text, envname, spinner, unknown types
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ToolInputError(f"setting [{name}] must be a string value")
    text = str(value)
    pattern = question.get("regex")
    if pattern and re.search(pattern, text) is None:
        shown = "***" if question.get("secret") else text
        raise ToolInputError(
            f"setting [{name}] value [{shown}] does not match the package "
            f"pattern [{pattern}]")
    return text


def _mp_build_settings(questions: list, settings: Optional[dict],
                       env_name: str) -> dict:
    """Validate caller settings against the manifest and fill the defaults.

    Doctrine: every question comes with a default. Missing settings are
    filled from the manifest (``envname`` questions are answered with the
    tool's ``env_name``); a required question with NO default at all is the
    only refusal - and it names the missing setting.
    """
    if settings is None:
        settings = {}
    if not isinstance(settings, dict):
        raise ToolInputError("argument [settings] must be an object")
    index = _mp_question_index(questions)
    final: dict = {}
    for key, value in settings.items():
        question = index.get(key)
        if question is None:
            names = ", ".join(sorted(index)) or "(this package has no settings)"
            raise ToolInputError(
                f"unknown setting [{key}] for this package; available "
                f"settings: {names}")
        final[key] = _coerce_setting(question, key, value)
    for question in questions:
        name = question["name"]
        if name in final:
            continue
        if question.get("type") == "envname" and not question.get("default"):
            final[name] = env_name
        elif question.get("default") is not None:
            final[name] = question["default"]
        elif question.get("required"):
            raise ToolInputError(
                f"missing required setting [{name}]; the package asks it at "
                f"install time and defines no default - pass it explicitly "
                f"(see marketplace_details)")
    # conditional (showIf) questions: validated when provided, required only
    # while their group is active
    for question in questions:
        name = question["name"]
        for value_key, variants in (question.get("showIf") or {}).items():
            active = str(final.get(name)) == value_key
            for sub in variants:
                sub_name = sub["name"]
                if sub_name in final or not active:
                    continue
                if sub.get("default") is not None:
                    final[sub_name] = sub["default"]
                elif sub.get("required"):
                    raise ToolInputError(
                        f"missing required setting [{sub_name}] (it applies "
                        f"when [{name}] is [{value_key}]; see "
                        f"marketplace_details)")
    return final


async def _mp_app_miss_message(client: JelasticClient, app) -> str:
    """App-not-found error text carrying a did-you-mean package list."""
    try:
        rows = await client.marketplace_apps()
        names = "; ".join(f"{r['name']} ({r['app_id']})" for r in rows[:25])
        return (f"marketplace app [{app}] not found; available packages: "
                f"{names}")
    except JelasticError:
        return f"marketplace app [{app}] not found"


async def _h_marketplace_search(client: JelasticClient, args: dict) -> dict:
    query = _opt_str(args, "query")
    category = _opt_str(args, "category")
    rows = await client.marketplace_apps(search=query, category=category)
    total = len(rows)
    return {"query": query, "category": category, "total": total,
            "apps": rows[:30],
            "detail": (f"{total} package(s) match; variants of one product "
                       f"(All-in-One / Cluster / Cross-Region) appear as "
                       f"separate packages - see marketplace_details for "
                       f"each")}


async def _h_marketplace_details(client: JelasticClient, args: dict) -> dict:
    app = _req_str(args, "app")
    try:
        body = await client.marketplace_app_info(app)
    except MarketplaceAppNotFoundError:
        raise ToolInputError(await _mp_app_miss_message(client, app))
    meta, questions = _mp_questions(body)
    return {"app": meta, "questions": _mp_mask_questions(questions),
            "detail": ("ask the user each question ONE BY ONE showing its "
                       "default; offer to use all defaults; then call "
                       "marketplace_install with the chosen settings")}


async def _h_marketplace_addons(client: JelasticClient, args: dict) -> dict:
    app = _req_str(args, "app")
    try:
        addons = await client.marketplace_addons(app)
    except MarketplaceAppNotFoundError:
        raise ToolInputError(await _mp_app_miss_message(client, app))
    return {"app": app, "addons": addons, "count": len(addons)}


async def _h_marketplace_install(client: JelasticClient, args: dict) -> dict:
    app = _req_str(args, "app")
    env_name = _req_str(args, "env_name")
    settings = args.get("settings")
    if settings is not None and not isinstance(settings, dict):
        raise ToolInputError(
            "argument [settings] must be an object of {name: value} pairs "
            "from marketplace_details")
    try:
        body = await client.marketplace_app_info(app)
    except MarketplaceAppNotFoundError:
        raise ToolInputError(await _mp_app_miss_message(client, app))
    meta, questions = _mp_questions(body)
    final = _mp_build_settings(questions, settings, env_name)
    index = _mp_question_index(questions)
    masked: dict = {}
    for key, value in final.items():
        question = index.get(key) or {}
        masked[key] = security.MASK if question.get("secret") else value
    masked = security.mask_secrets(masked)
    result = await client.marketplace_install(meta["app_id"] or app, env_name,
                                              settings=final)
    for field in ("successText", "message", "text"):
        if isinstance(result.get(field), str):
            result[field] = _frame_platform_text(result[field])
    return {"app": meta, "env_name": env_name, "settings": masked,
            "install": result,
            "detail": (f"package [{meta['name'] or app}] install started in "
                       f"[{env_name}] (asynchronous); verify with "
                       f"marketplace_installed / env_info")}


async def _h_marketplace_installed(client: JelasticClient, args: dict) -> dict:
    return await client.marketplace_installed(_req_str(args, "env_name"))


async def _h_marketplace_uninstall(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    install_id = _req_str(args, "id")
    result = await client.marketplace_uninstall(env_name, install_id)
    return {"env_name": env_name, "id": install_id, "uninstall": result,
            "detail": (f"installed package [{install_id}] removed from "
                       f"[{env_name}] (its resources are deleted per the "
                       f"package manifest)")}


async def _h_templates_list(client: JelasticClient, args: dict) -> dict:
    templates = await client.list_templates(_opt_str(args, "node_group"))
    return {"templates": templates, "count": len(templates)}


async def _h_quota_get(client: JelasticClient, args: dict) -> dict:
    return {"quotas": await client.get_quotas()}


async def _h_op_result(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    op = _opt_str(args, "op") or "status"
    timeout = args.get("timeout")
    timeout = float(timeout) if timeout is not None else 30.0
    if timeout <= 0:
        raise ToolInputError("argument [timeout] must be > 0")
    try:
        if op == "status":
            target = args.get("target") or ["running"]
            if not isinstance(target, list) or not all(
                    isinstance(t, str) for t in target):
                raise ToolInputError("argument [target] must be an array of "
                                     "status names")
            observed = await client.wait_env_status(
                env_name, *target, timeout=timeout)
        elif op == "gone":
            await client.wait_env_gone(env_name, timeout=timeout)
            return {"status": "done", "op": op, "env_name": env_name,
                    "detail": "environment no longer exists"}
        elif op == "nodes_ready":
            observed = await client.wait_nodes_ready(env_name, timeout=timeout)
        else:
            raise ToolInputError(
                "argument [op] must be one of: status, gone, nodes_ready")
    except OperationTimeout as exc:
        # Never conclude failure from a timeout: report what was observed.
        return {"status": "in_progress", "op": op, "env_name": env_name,
                "message": str(exc), "observed": exc.observed}
    return {"status": "done", "op": op, "env_name": env_name,
            "observed": observed}


# --- T13 coverage handlers (domains, clone, restart, endpoints, firewall,
#     files, triggers, scheduler, share, usage) ------------------------------

FILE_READ_MAX_BYTES = 64 * 1024      # file_read is size-capped and text-only
FILE_UPLOAD_MAX_BYTES = 256 * 1024   # decoded content_b64 cap

_CRON_FIELD_RE = re.compile(
    r"^(\*|\d{1,2}(-\d{1,2})?)(/\d{1,2})?(,(\*|\d{1,2}(-\d{1,2})?)(/\d{1,2})?)*$")
_CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _check_file_path(path: str) -> str:
    """Absolute normalized path only - traversal is refused before any call."""
    if not path.startswith("/") or "\x00" in path or "//" in path:
        raise ToolInputError(
            "argument [path] must be an absolute normalized path")
    if any(seg == ".." for seg in path.split("/")):
        raise ToolInputError(
            "argument [path] must not contain '..' traversal segments")
    return path


def _check_cron(cron: str) -> str:
    """Five-field cron with per-field range checks (minute..day-of-week)."""
    fields = cron.split()
    if len(fields) != 5:
        raise ToolInputError(
            "argument [cron] must have exactly 5 fields "
            "(minute hour day-of-month month day-of-week)")
    for crontab_field, (lo, hi) in zip(fields, _CRON_RANGES):
        if _CRON_FIELD_RE.fullmatch(crontab_field) is None:
            raise ToolInputError("argument [cron] has an invalid field")
        for part in crontab_field.split(","):
            base, _, step = part.partition("/")
            if step and (not step.isdigit() or int(step) < 1):
                raise ToolInputError("argument [cron] has an invalid step")
            if base == "*":
                continue
            try:
                values = [int(n) for n in base.split("-")]
            except ValueError:
                raise ToolInputError("argument [cron] has an invalid field")
            if any(v < lo or v > hi for v in values) or (
                    len(values) == 2 and values[0] > values[1]):
                raise ToolInputError(
                    f"argument [cron] field [{crontab_field}] is out of "
                    f"range [{lo}-{hi}]")
    return cron


def _check_subnet(value: str) -> str:
    """IPv4 CIDR subnet with real octet/prefix checks."""
    import ipaddress
    try:
        ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        raise ToolInputError(
            f"argument [subnet] is not a valid IPv4 CIDR: {value}") from exc
    if ":" in value:
        raise ToolInputError("argument [subnet] must be an IPv4 CIDR")
    return value


def _check_number(args: dict, name: str) -> float:
    value = args.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"argument [{name}] must be a number")
    return float(value)


def _exposure_warning(protocol: str, port: int, node_id: int) -> str:
    return (f"INTERNET EXPOSURE: this opens {protocol}/{port} on node "
            f"[{node_id}] to the ENTIRE INTERNET (0.0.0.0/0). Anyone can "
            f"reach that port. Only proceed if the service is meant to be "
            f"public and is itself authenticated; close it with "
            f"endpoint_close when it is no longer needed.")


def _endpoint_close_warning(protocol: str, port: int, node_id: int) -> str:
    return (f"SERVICE INTERRUPTION: closing {protocol}/{port} on node "
            f"[{node_id}] cuts off every external client using it. Traffic "
            f"already flowing through the endpoint will drop.")


def _firewall_warning(action: str, protocol: str, port: int, subnet: str,
                      node_id: int) -> str:
    verb = ("ALLOWS" if action == "ACCEPT" else "BLOCKS")
    exposure = ""
    if action == "ACCEPT" and subnet == "0.0.0.0/0":
        exposure = (" This exposes the port to the ENTIRE INTERNET "
                    "(0.0.0.0/0).")
    return (f"FIREWALL CHANGE: this rule {verb} {protocol}/{port} from "
            f"{subnet} on node [{node_id}].{exposure} A wrong rule can lock "
            f"you out or expose a service; verify before confirming.")


def _firewall_remove_warning(rule_id: int, node_id: int) -> str:
    return (f"FIREWALL CHANGE: removing rule [{rule_id}] changes what "
            f"traffic reaches node [{node_id}] - traffic previously blocked "
            f"may become reachable (or allowed traffic may drop).")


def _file_result(env_name: str, path: str, result: dict, *, mode: str) -> dict:
    """Mutation summary - content is masked, never echoed (like secrets)."""
    return {"env_name": env_name, "path": path, "mode": mode,
            "size_bytes": result.get("size"), "content": security.MASK,
            "detail": f"file [{path}] {mode} applied; content is masked and "
                      f"never echoed back"}


async def _h_domain_bind(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    ext_domain = _req_str(args, "ext_domain").lower()
    await client.bind_ext_domain(env_name, ext_domain)
    out = {"env_name": env_name, "ext_domain": ext_domain, "bound": True,
           "ssl": None}
    if args.get("ssl") is True:
        await client.bind_ssl(env_name, ext_domain)
        out["ssl"] = {"issuer": "Let's Encrypt", "status": "issued"}
    out["detail"] = (f"domain [{ext_domain}] is bound to [{env_name}]"
                     + (" with a Let's Encrypt certificate" if out["ssl"]
                        else "") + ("; DNS must point the domain at the "
                                    "platform for it to resolve"))
    return out


async def _h_domain_unbind(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    ext_domain = _req_str(args, "ext_domain").lower()
    await client.unbind_ext_domain(env_name, ext_domain)
    return {"env_name": env_name, "ext_domain": ext_domain, "bound": False,
            "detail": f"domain [{ext_domain}] unbound from [{env_name}]"}


async def _h_env_clone(client: JelasticClient, args: dict) -> dict:
    src = _req_str(args, "env_name")
    dst = _req_str(args, "new_name")
    result = await client.clone_env(src, dst)
    result["detail"] = (f"clone of [{src}] accepted as [{dst}] "
                        f"(asynchronous); poll with op_result(env_name="
                        f"'{dst}', op='status')")
    return result


async def _h_env_restart(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    result = await client.restart_env(env_name)
    result["detail"] = ("environment restart requested (all node groups); "
                        "services are briefly unavailable")
    return result


async def _h_node_restart(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _req_int(args, "node_id")
    result = await client.restart_node(env_name, node_id)
    result["detail"] = (f"restart requested for node [{node_id}]; the node "
                        f"is briefly unavailable")
    return result


async def _h_endpoint_open(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _req_int(args, "node_id")
    port = _req_int(args, "port")
    protocol = _req_str(args, "protocol").upper()
    result = await client.add_endpoint(env_name, node_id,
                                       f"{protocol}-{port}", port, protocol)
    return {"env_name": env_name,
            "endpoint": result.get("endpoint") or result,
            "warning": _exposure_warning(protocol, port, node_id),
            "detail": (f"{protocol}/{port} on node [{node_id}] is now "
                       f"reachable from the Internet")}


async def _h_endpoint_close(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _req_int(args, "node_id")
    port = _req_int(args, "port")
    protocol = _req_str(args, "protocol").upper()
    endpoints = await client.get_endpoints(env_name)
    match = next((e for e in endpoints
                  if int(e.get("nodeId") or 0) == node_id
                  and int(e.get("privatePort") or 0) == port
                  and str(e.get("protocol") or "").upper() == protocol), None)
    if match is None or match.get("id") is None:
        raise ToolInputError(
            f"no {protocol}/{port} endpoint found on node [{node_id}] of "
            f"[{env_name}]")
    await client.remove_endpoint(env_name, int(match["id"]))
    return {"env_name": env_name, "endpoint_id": match["id"],
            "node_id": node_id, "port": port, "protocol": protocol,
            "warning": _endpoint_close_warning(protocol, port, node_id),
            "detail": f"{protocol}/{port} on node [{node_id}] is closed"}


async def _h_firewall_rule_add(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _req_int(args, "node_id")
    direction = _req_str(args, "direction").upper()
    protocol = _req_str(args, "protocol").upper()
    port = _req_int(args, "port")
    subnet = _check_subnet(_req_str(args, "subnet"))
    result = await client.add_firewall_rule(
        env_name, node_id, protocol=protocol, ports=str(port), src=subnet,
        action=direction)
    return {"env_name": env_name,
            "rule": result.get("rule") or result,
            "warning": _firewall_warning(direction, protocol, port, subnet,
                                         node_id),
            "detail": (f"firewall rule [{direction} {protocol}/{port} from "
                       f"{subnet}] added on node [{node_id}]" )}


async def _h_firewall_rule_remove(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _req_int(args, "node_id")
    direction = _req_str(args, "direction").upper()
    protocol = _req_str(args, "protocol").upper()
    port = _req_int(args, "port")
    subnet = _check_subnet(_req_str(args, "subnet"))
    rules = await client.get_firewall_rules(env_name, node_id)
    match = next((r for r in rules
                  if int(r.get("nodeId") or 0) == node_id
                  and str(r.get("protocol") or "").upper() == protocol
                  and str(r.get("ports") or "") == str(port)
                  and str(r.get("src") or "") == subnet
                  and str(r.get("action") or "").upper() == direction), None)
    if match is None or match.get("id") is None:
        raise ToolInputError(
            f"no [{direction} {protocol}/{port} from {subnet}] rule found on "
            f"node [{node_id}] of [{env_name}]")
    rule_id = int(match["id"])
    await client.remove_firewall_rule(env_name, rule_id)
    return {"env_name": env_name, "rule_id": rule_id, "node_id": node_id,
            "warning": _firewall_remove_warning(rule_id, node_id),
            "detail": f"firewall rule [{rule_id}] removed from node "
                      f"[{node_id}]"}


async def _h_file_list(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    path = _check_file_path(_req_str(args, "path"))
    entries = await client.file_list(env_name, path,
                                     node_id=_opt_int(args, "node_id"))
    return {"env_name": env_name, "path": path, "entries": entries,
            "count": len(entries)}


async def _h_file_read(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    path = _check_file_path(_req_str(args, "path"))
    result = await client.file_read(env_name, path,
                                    node_id=_opt_int(args, "node_id"))
    body = result.get("body") or ""
    if "\x00" in body:
        raise ToolInputError(
            f"file [{path}] is not text (binary content); only text files "
            f"can be read")
    raw = body.encode("utf-8")
    truncated = len(raw) > FILE_READ_MAX_BYTES
    if truncated:
        body = raw[:FILE_READ_MAX_BYTES].decode("utf-8", errors="replace")
    return {"env_name": env_name, "path": path, "size": result.get("size"),
            "truncated": truncated, "bytes_read": min(len(raw),
                                                      FILE_READ_MAX_BYTES),
            "body": _frame_logs_value(body, "body")}


async def _h_file_upload(client: JelasticClient, args: dict) -> dict:
    import base64
    import binascii
    env_name = _req_str(args, "env_name")
    path = _check_file_path(_req_str(args, "path"))
    encoded = _req_str(args, "content_b64")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ToolInputError(
            "argument [content_b64] is not valid base64") from exc
    if len(raw) > FILE_UPLOAD_MAX_BYTES:
        raise ToolInputError(
            f"decoded content exceeds the "
            f"{FILE_UPLOAD_MAX_BYTES // 1024} KB cap")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolInputError(
            "only UTF-8 text content is supported") from exc
    result = await client.file_upload(env_name, path, text,
                                      node_id=_opt_int(args, "node_id"))
    return _file_result(env_name, path, result, mode="upload")


async def _h_file_edit(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    path = _check_file_path(_req_str(args, "path"))
    node_id = _opt_int(args, "node_id")
    find = args.get("find")
    replace = args.get("replace")
    content = args.get("content")
    if content is not None:
        if find is not None or replace is not None:
            raise ToolInputError(
                "pass either [content] or [find]/[replace], not both")
        if not isinstance(content, str):
            raise ToolInputError("argument [content] must be a string")
        result = await client.file_write(env_name, path, content,
                                         node_id=node_id)
        return _file_result(env_name, path, result, mode="write")
    if find is None:
        raise ToolInputError(
            "file_edit requires either [content] (full replacement) or "
            "[find] + [replace]")
    if not isinstance(find, str) or not find:
        raise ToolInputError("argument [find] must be a non-empty string")
    if replace is not None and not isinstance(replace, str):
        raise ToolInputError("argument [replace] must be a string")
    result = await client.file_replace(env_name, path, find, replace or "",
                                       node_id=node_id)
    return {"env_name": env_name, "path": path, "mode": "replace",
            "replacements": result.get("replacements"),
            "size_bytes": result.get("size"), "content": security.MASK,
            "detail": f"file [{path}]: {result.get('replacements')} "
                      f"replacement(s) applied; content is masked and never "
                      f"echoed back"}


async def _h_trigger_list(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    triggers = await client.get_triggers(env_name)
    return {"env_name": env_name, "triggers": triggers,
            "count": len(triggers)}


async def _h_trigger_create(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_group = _opt_str(args, "node_group") or "cp"
    metric = _req_str(args, "metric").upper()
    scale_up = _check_number(args, "scale_up_threshold")
    scale_down = args.get("scale_down_threshold")
    period = _opt_int(args, "period") or 5
    step = _req_int(args, "step")
    # Validate everything BEFORE any platform call: a rejected request must
    # never leave half a trigger pair behind.
    if scale_down is not None:
        scale_down = _check_number(args, "scale_down_threshold")
        if scale_down >= scale_up:
            raise ToolInputError(
                "[scale_down_threshold] must be below [scale_up_threshold]")
    triggers = []
    up = await client.add_trigger(
        env_name, node_group, trigger_type=metric, condition=">",
        value=scale_up, period=period, amount=step, action="ADD")
    triggers.append(up.get("trigger") or up)
    detail = (f"when {metric} on [{node_group}] stays above {scale_up}% for "
              f"{period} min, add {step} node(s)")
    if scale_down is not None:
        down = await client.add_trigger(
            env_name, node_group, trigger_type=metric, condition="<",
            value=scale_down, period=period, amount=step, action="REMOVE")
        triggers.append(down.get("trigger") or down)
        detail += (f"; when {metric} stays below {scale_down}% for {period} "
                   f"min, remove {step} node(s)")
    return {"env_name": env_name, "node_group": node_group, "metric": metric,
            "triggers": triggers, "count": len(triggers),
            "detail": detail + " (asynchronous; verify with trigger_list)"}


async def _h_trigger_delete(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    trigger_id = _req_int(args, "trigger_id")
    await client.delete_trigger(env_name, trigger_id)
    return {"env_name": env_name, "trigger_id": trigger_id,
            "detail": f"autoscaling trigger [{trigger_id}] removed"}


async def _h_task_list(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    tasks = await client.get_tasks(env_name)
    return {"env_name": env_name, "tasks": tasks, "count": len(tasks)}


async def _h_task_create(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    cron = _check_cron(_req_str(args, "cron"))
    action = _req_str(args, "action")
    result = await client.create_env_task(env_name, cron, action)
    return {"env_name": env_name, "task": result.get("task") or result,
            "detail": (f"scheduled task created: [{action}] on cron "
                       f"[{cron}] (server time); verify with task_list")}


async def _h_task_delete(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    task_id = _req_int(args, "task_id")
    await client.delete_tasks(env_name, [task_id])
    return {"env_name": env_name, "task_ids": [task_id],
            "detail": f"scheduled task [{task_id}] removed"}


async def _h_env_share(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    email = _req_str(args, "email").lower()
    role = _req_str(args, "role").lower()
    result = await client.invite_member(env_name, email, role)
    return {"env_name": env_name, "member": result.get("member") or result,
            "detail": (f"invitation sent to [{email}] as [{role}]; the "
                       f"teammate must accept it before access starts")}


async def _h_env_share_list(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    members = await client.get_members(env_name)
    return {"env_name": env_name, "members": members, "count": len(members)}


async def _h_usage_list(client: JelasticClient, args: dict) -> dict:
    start = _opt_str(args, "start_time")
    end = _opt_str(args, "end_time")
    history = await client.get_billing_history(start, end)
    rows = list(history.get("rows") or [])
    env_name = _opt_str(args, "env_name")
    if env_name:
        rows = [r for r in rows if r.get("envName") == env_name]
    total = round(sum(float(r.get("cost") or 0) for r in rows), 2)
    return {"rows": rows, "count": len(rows), "total_cost": total,
            "start_time": start, "end_time": end,
            "detail": "usage rows are per environment and period"}


# --- deployment source fetching (T12) ---------------------------------------


async def http_fetch(url: str, *, timeout: float = 10.0,
                     max_bytes: int = deploy_templates.MAX_SOURCE_BYTES
                     ) -> dict:
    """Single-hop HTTP GET seam (redirects are NEVER followed here).

    Returns ``{status, headers, body, url, truncated}``. Callers re-validate
    every redirect hop (SSRF: a public URL must not bounce the fetch onto a
    private/metadata target). Monkeypatched in tests - nothing else in the
    tool layer opens sockets.
    """
    return await _real_http_fetch(url, timeout=timeout, max_bytes=max_bytes)


async def _real_http_fetch(url: str, *, timeout: float,
                           max_bytes: int) -> dict:
    import httpx

    async with httpx.AsyncClient(follow_redirects=False,
                                 timeout=timeout) as client:
        async with client.stream("GET", url) as response:
            declared = response.headers.get("content-length") or ""
            truncated = declared.isdigit() and int(declared) > max_bytes
            chunks: list = []
            total = 0
            if not truncated:
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        truncated = True
                        break
                    chunks.append(chunk)
            return {"status": response.status_code,
                    "headers": dict(response.headers),
                    "body": b"".join(chunks) if not truncated else b"",
                    "url": str(response.url), "truncated": truncated}


async def _fetch_source(source_url: str) -> Tuple[dict, str]:
    """Fetch a source archive with full redirect re-validation.

    Git URLs map to their host's default-branch archive endpoint (the deploy
    path clones inside the runtime container; inspection only needs the
    manifests). Returns ``(detection, fetched_url)``.
    """
    is_git = deploy_templates.looks_like_git_url(source_url)
    archive_url = source_url
    if is_git:
        derived = deploy_templates.git_archive_url(source_url)
        if derived is None:
            raise ToolInputError(
                "a source archive cannot be derived from this git host - "
                "pass an archive URL (zip/tar.gz) instead")
        archive_url = derived
    final = {"url": archive_url}
    truncated = {"flag": False}

    async def _hop(url: str):
        result = await http_fetch(url)
        final["url"] = str(result.get("url") or url)
        truncated["flag"] = truncated["flag"] or bool(result.get("truncated"))
        return (result.get("status") or 0, result.get("headers") or {},
                result.get("body") or b"")

    guard = security.SsrfGuard()
    status, _headers, body = await guard.safe_fetch(_hop, archive_url)
    if truncated["flag"]:
        raise ToolInputError(
            f"source exceeds the "
            f"{deploy_templates.MAX_SOURCE_BYTES // (1024 * 1024)} MB cap")
    if status >= 400:
        raise OperationFailedError(
            None, f"source fetch returned HTTP {status}",
            {"url": archive_url})
    if len(body) > deploy_templates.MAX_SOURCE_BYTES:
        raise ToolInputError(
            f"source exceeds the "
            f"{deploy_templates.MAX_SOURCE_BYTES // (1024 * 1024)} MB cap")
    try:
        detection = deploy_templates.inspect_archive(body, archive_url)
    except deploy_templates.SourceTooLargeError as exc:
        raise ToolInputError(f"source archive too large: {exc}") from exc
    except ValueError as exc:
        raise ToolInputError(
            f"source is not a recognized zip/tar archive: {exc}") from exc
    detection["default_branch"] = (
        deploy_templates.git_default_branch(final["url"]) if is_git else None)
    return detection, final["url"]


# --- deploy-anything handlers (T12) -----------------------------------------

HEALTHCHECK_TIMEOUT = 10.0
HEALTHCHECK_MAX_BYTES = 64 * 1024
HEALTHCHECK_REDIRECTS = 3


def _page_title(body: bytes) -> Optional[str]:
    text = body.decode("utf-8", errors="replace")
    match = re.search(r"<title[^>]*>(.*?)</title>", text,
                      re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    title = " ".join(match.group(1).split())[:200]
    return title or None


#: the model sometimes guesses friendlier parameter names than a tool's
#: schema declares ("url" for "source_url"); map them instead of failing the
#: whole call (user report: a hello-world deploy died on this).
ARG_ALIASES: dict = {
    "project_inspect": {"url": "source_url", "repo": "source_url",
                        "repository": "source_url", "link": "source_url"},
    "deploy_vcs": {"url": "source_url", "repo": "source_url",
                   "repository": "source_url"},
    "deploy_archive": {"link": "url"},
}
GENERIC_ARG_ALIASES = {"env": "env_name", "environment": "env_name",
                       "nodeid": "node_id", "nodeids": "node_ids"}


def _normalize_args(name: str, args: dict) -> dict:
    """Rewrite guessed parameter names to the tool's declared ones."""
    if not isinstance(args, dict):
        return args
    mapping = dict(GENERIC_ARG_ALIASES)
    mapping.update(ARG_ALIASES.get(name, {}))
    normalized = dict(args)
    for key in list(normalized):
        real = mapping.get(key)
        if real and real not in normalized:
            normalized[real] = normalized.pop(key)
        elif real:
            normalized.pop(key)  # duplicate guess: the declared name wins
    return normalized


async def _h_project_inspect(client: JelasticClient, args: dict) -> dict:
    source_url = deploy_templates.normalize_git_url(_req_str(args, "source_url"))
    security.validate_url(source_url)  # SSRF guard: public targets only
    detection, fetched = await _fetch_source(source_url)
    return {"source_url": source_url,
            "source_kind": ("git"
                            if deploy_templates.looks_like_git_url(source_url)
                            else "archive"),
            "archive_url": fetched,
            "detected": detection.get("detected") or [],
            "suggested_stack": detection.get("suggested_stack"),
            "suggested_runtime_image": detection.get("suggested_runtime_image"),
            "suggested_port": detection.get("suggested_port"),
            "default_branch": detection.get("default_branch"),
            "confidence": detection.get("confidence")}


async def _h_deploy_vcs(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    git_url = deploy_templates.normalize_git_url(_req_str(args, "git_url"))
    security.validate_url(git_url)  # SSRF guard
    branch = _opt_str(args, "branch")
    context = _opt_str(args, "context") or "ROOT"
    await client.vcs_add_repo(env_name, git_url, branch=branch,
                              context=context)
    await client.vcs_deploy(env_name, context=context)
    changes = await client.vcs_update(env_name, context=context)
    return {"env_name": env_name, "git_url": git_url, "branch": branch,
            "context": context,
            "steps": ["addrepo", "deploy", "update"],
            "changes": (changes or {}).get("changes"),
            "detail": ("VCS repo registered, deployed and synced to the "
                       "latest revision (asynchronous); verify with "
                       "app_healthcheck")}


async def _h_app_healthcheck(client: JelasticClient, args: dict) -> dict:
    """Did it start? GET the app URL and classify the verdict.

    Same-host redirects only (a redirect to another host is refused - the
    goal is probing THIS environment's app), one 10 s fetch per hop.
    """
    env_name = _req_str(args, "env_name")
    context = _opt_str(args, "context") or "ROOT"
    info = await client.env_info(env_name)
    env = info.get("env") or {}
    domain = str(env.get("domain") or info.get("domain") or "").strip().lower()
    path = "/" if context.upper() == "ROOT" else "/" + context.strip("/")
    result = {"env_name": env_name, "context": context, "url": "",
              "status": None, "title": None, "ok": False,
              "error_class": None, "detail": ""}
    if not domain:
        result["error_class"] = "no_domain"
        result["detail"] = "the environment has no bound domain"
        return result
    current = "http://" + domain + path
    result["url"] = current
    for _hop in range(HEALTHCHECK_REDIRECTS + 1):
        security.validate_url(current)  # SSRF: never probe private targets
        try:
            response = await http_fetch(current, timeout=HEALTHCHECK_TIMEOUT,
                                        max_bytes=HEALTHCHECK_MAX_BYTES)
        except Exception as exc:  # fetch seam failures are data, not crashes
            name = type(exc).__name__.lower()
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) \
                    or "timeout" in name:
                result["error_class"] = "timeout"
                result["detail"] = "the app did not answer within 10 s"
            else:
                result["error_class"] = "unreachable"
                result["detail"] = f"connection failed: {str(exc)[:120]}"
            return result
        status = int(response.get("status") or 0)
        result["status"] = status
        result["url"] = current
        if 300 <= status < 400:
            location = (response.get("headers") or {}).get("location") or \
                (response.get("headers") or {}).get("Location")
            if not location:
                result["error_class"] = "redirect_blocked"
                result["detail"] = "redirect without a Location target"
                return result
            target = urljoin(current, str(location))
            if (urlsplit(target).hostname or "").lower() != domain:
                result["error_class"] = "redirect_blocked"
                result["detail"] = ("redirect left the environment host "
                                    "(same-host redirects only)")
                return result
            current = target
            continue
        if status >= 400:
            result["error_class"] = "http_error"
            result["detail"] = f"the app answered HTTP {status}"
            return result
        result["ok"] = True
        result["title"] = _page_title(response.get("body") or b"")
        result["detail"] = "the app is up and answering"
        return result
    result["error_class"] = "redirect_blocked"
    result["detail"] = "too many redirects"
    return result


async def _h_deploy_any(client: JelasticClient, args: dict) -> dict:
    """Tier 2/3/4: generate the manifest and install it via the JPS path."""
    env_name = _req_str(args, "env_name")
    source_url = deploy_templates.normalize_git_url(_req_str(args, "source_url"))
    security.validate_url(source_url)  # SSRF guard
    runtime_image = _opt_str(args, "runtime_image")
    port = _opt_int(args, "port")
    node_type = _opt_str(args, "node_type") or None
    framework = _opt_str(args, "framework") or None

    if node_type and node_type != "docker":
        # Native middleware deploy (springboot/tomcat/...): the app is BUILT
        # inside the node and deployed to the platform's middleware - never
        # raw sources, never a wrong fallback stack.
        language = None
        detection = None
        try:
            detection, _fetched = await _fetch_source(source_url)
        except (ToolInputError, OperationFailedError,
                security.SecurityViolation):
            detection = None
        if detection:
            language = ((detection.get("detected") or [{}]) or [{}])[
                0].get("type")
            framework = framework or detection.get("framework")
        if port is None:
            port = deploy_templates.language_port(language) \
                if language else 8080
        source = ({"git_url": source_url}
                  if deploy_templates.looks_like_git_url(source_url)
                  else {"archive_url": source_url})
        manifest = deploy_templates.build_native_manifest(
            name=env_name, node_type=node_type, language=language or "java",
            source=source, port=port,
            cloudlets=_opt_int(args, "cloudlets") or 8,
            framework=framework)
        result = await client.install_jps(env_name, manifest,
                                          skip_node_emails=True)
        return {"env_name": env_name, "tier": 1, "node_type": node_type,
                "framework": framework, "language": language,
                "port": port, "manifest": manifest, "jps": result,
                "detail": (f"native [{node_type}] deploy installed: the app "
                           f"builds in the node and deploys to the platform "
                           f"middleware (asynchronous); verify with "
                           f"app_healthcheck")}

    language = None
    detection = None
    if runtime_image and runtime_image.lower() == "vps":
        tier = 4
        runtime_image = "vps"
    else:
        if runtime_image:
            language = deploy_templates.image_language(runtime_image)
        if language is None:
            # No language from the image name: inspect the source for its
            # toolchain files (best-effort; a bare registry image with an
            # uninspectable source still deploys on the generic template).
            try:
                detection, _fetched = await _fetch_source(source_url)
            except (ToolInputError, OperationFailedError,
                    security.SecurityViolation):
                detection = None
            if detection:
                language = ((detection.get("detected") or [{}]) or [{}])[
                    0].get("type")
        if not runtime_image:
            runtime_image = (detection or {}).get("suggested_runtime_image")
            if not runtime_image and language:
                runtime_image = deploy_templates.runtime_image(language)
            if not runtime_image:
                raise ToolInputError(
                    "no runtime image could be inferred for this source - "
                    "pass [runtime_image] (for example your own registry "
                    "image) or 'vps' for a VPS-node bootstrap")
        tier = 2 if ((detection or {}).get("detected")
                     or deploy_templates.image_language(runtime_image)) else 3
    if port is None:
        port = deploy_templates.language_port(language) \
            if language else 8080
    source = ({"git_url": source_url}
              if deploy_templates.looks_like_git_url(source_url)
              else {"archive_url": source_url})
    if tier == 4:
        manifest = deploy_templates.build_vps_manifest(
            name=env_name, port=port, source=source, language=language)
    else:
        manifest = deploy_templates.build_runtime_manifest(
            name=env_name, image=runtime_image, port=port, source=source,
            language=language)
    result = await client.install_jps(env_name, manifest,
                                      skip_node_emails=True)
    return {"env_name": env_name, "tier": tier,
            "runtime_image": runtime_image, "language": language,
            "port": port, "manifest": manifest, "jps": result,
            "detail": (f"generated tier-{tier} manifest and installed it: "
                       f"the app builds and starts inside "
                       f"[{runtime_image}] on port {port} (asynchronous); "
                       f"verify with app_healthcheck")}


# --- wave 2 coverage: VCS manage, SSL certs, ext IPs, container config -------
# (docs/WORKPLAN-SCENARIOS.md A6, C2, C3, C7, D4, D5, E5, E7)

def _node_target(args: dict) -> Tuple[Optional[int], Optional[str]]:
    """One node selector: [node_id] XOR [node_group] (both is ambiguous)."""
    node_id = _opt_int(args, "node_id")
    node_group = _opt_str(args, "node_group")
    if node_id is not None and node_group:
        raise ToolInputError("pass either [node_id] or [node_group], not both")
    return node_id, node_group


async def _env_group_names(client: JelasticClient, env_name: str) -> list:
    info = await client.env_info(env_name)
    names = {str(g.get("name")) for g in (info.get("nodeGroups") or [])
             if isinstance(g, dict) and g.get("name")}
    names.update(str(n.get("nodeGroup")) for n in (info.get("nodes") or [])
                 if isinstance(n, dict) and n.get("nodeGroup"))
    return sorted(names)


async def _require_node_group(client: JelasticClient, env_name: str,
                              node_group: str) -> str:
    """Exact-target doctrine (D5): a node group must exist before we touch it,
    and a miss lists the available groups (did-you-mean)."""
    names = await _env_group_names(client, env_name)
    if node_group not in names:
        raise ToolInputError(
            f"node group [{node_group}] does not exist in [{env_name}]; "
            f"available node groups: {', '.join(names) or 'none'}")
    return node_group


async def _require_env(client: JelasticClient, env_name: str) -> None:
    """Exact-target doctrine: confirm the environment exists before acting,
    and a miss lists the account's environments."""
    try:
        await client.env_info(env_name)
    except EnvironmentNotFoundError:
        listed = await client.list_envs()
        names = [str(e.get("envName")) for e in listed]
        raise ToolInputError(
            f"environment [{env_name}] does not exist; available "
            f"environments: {', '.join(names) or 'none'}") from None


# -- VCS manage (A6) ----------------------------------------------------------

async def _h_vcs_projects(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    projects = await client.vcs_projects(env_name)
    detail = ("registered VCS projects with their branch and context"
              if projects else
              "no VCS project is registered in this environment - "
              "deploy_vcs registers one")
    return {"env_name": env_name, "projects": projects,
            "count": len(projects), "detail": detail}


async def _h_vcs_update(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    context = _opt_str(args, "context") or "ROOT"
    changes = await client.vcs_update(env_name, context=context)
    return {"env_name": env_name, "context": context,
            "changes": (changes or {}).get("changes"),
            "steps": ["update"],
            "detail": ("pulled the latest revision and redeployed context "
                       f"[{context}] (asynchronous); verify with "
                       "app_healthcheck")}


async def _h_vcs_remove(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    project = _req_str(args, "project")
    projects = await client.vcs_projects(env_name)
    known = [str(p.get("context") or p.get("project") or p.get("name") or "")
             for p in projects if isinstance(p, dict)]
    known = [k for k in known if k]
    if known and project not in known:
        raise ToolInputError(
            f"VCS project [{project}] is not registered in [{env_name}]; "
            f"available projects: {', '.join(known)}")
    await client.vcs_remove(env_name, project)
    return {"env_name": env_name, "project": project, "steps": ["removeproject"],
            "detail": (f"VCS project [{project}] removed from [{env_name}]; "
                       f"deployed files stay in place until overwritten")}


# -- custom SSL certificates (D4) ---------------------------------------------

def _check_pem(cert: str, key: str) -> None:
    if "-----BEGIN" not in cert or "CERTIFICATE" not in cert:
        raise ToolInputError(
            "[cert] must be a PEM certificate (text starting with "
            "'-----BEGIN CERTIFICATE-----')")
    if "-----BEGIN" not in key or "PRIVATE KEY" not in key:
        raise ToolInputError(
            "[key] must be a PEM private key (text starting with "
            "'-----BEGIN ... PRIVATE KEY-----')")


async def _h_ssl_cert_list(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    certs = await client.get_ssl_certs(env_name)
    ssl = await client.get_ssl(env_name)
    return {"env_name": env_name, "certs": certs, "count": len(certs),
            "ssl": ssl,
            "detail": ("custom certificates stored on the environment and "
                       "their bindings" if certs else
                       "no custom certificate is stored - ssl_cert_set adds "
                       "one (ssl_letsencrypt issues Let's Encrypt)")}


async def _h_ssl_cert_set(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    ext_domain = _req_str(args, "ext_domain")
    cert = _req_str(args, "cert")
    key = _req_str(args, "key")
    intermediate = _opt_str(args, "intermediate")
    _check_pem(cert, key)
    await client.add_ssl_cert(env_name, cert, key,
                              intermediate=intermediate)
    await client.bind_ssl_cert(env_name, ext_domain, cert=cert, key=key,
                               intermediate=intermediate)
    return {"env_name": env_name, "ext_domain": ext_domain,
            "steps": ["addsslcert", "bindsslcert"], "has_intermediate":
                bool(intermediate),
            "detail": (f"custom certificate stored and bound to "
                       f"[{ext_domain}] on [{env_name}]; the PEM material "
                       f"was forwarded once and is never echoed")}


async def _h_ssl_cert_remove(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    ext_domain = _req_str(args, "ext_domain")
    await client.unbind_ssl_cert(env_name, ext_domain)
    return {"env_name": env_name, "ext_domain": ext_domain,
            "steps": ["unbindsslcert"],
            "detail": (f"custom certificate unbound from [{ext_domain}] on "
                       f"[{env_name}]; the stored certificate itself stays "
                       f"until removed in the dashboard")}


# -- external IPs (D5) --------------------------------------------------------

async def _h_ext_ip_set(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_group = _req_str(args, "node_group")
    count = _req_int(args, "count")
    await _require_env(client, env_name)
    await _require_node_group(client, env_name, node_group)
    result = await client.set_ext_ip_count(env_name, node_group, count)
    return {"env_name": env_name, "node_group": node_group, "count": count,
            "result": result,
            "detail": (f"external IP count of node group [{node_group}] in "
                       f"[{env_name}] set to {count} (asynchronous)")}


async def _h_ext_ip_attach(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_group = _req_str(args, "node_group")
    await _require_env(client, env_name)
    await _require_node_group(client, env_name, node_group)
    result = await client.attach_ext_ip(env_name, node_group)
    return {"env_name": env_name, "node_group": node_group, "result": result,
            "detail": (f"one external IP attached to node group "
                       f"[{node_group}] in [{env_name}] (asynchronous)")}


async def _h_ext_ip_detach(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_group = _req_str(args, "node_group")
    await _require_env(client, env_name)
    await _require_node_group(client, env_name, node_group)
    result = await client.detach_ext_ip(env_name, node_group)
    return {"env_name": env_name, "node_group": node_group, "result": result,
            "detail": (f"one external IP detached from node group "
                       f"[{node_group}] in [{env_name}] (asynchronous)")}


async def _h_ext_ip_swap(client: JelasticClient, args: dict) -> dict:
    src_env_name = _req_str(args, "src_env_name")
    dst_env_name = _req_str(args, "dst_env_name")
    if src_env_name == dst_env_name:
        raise ToolInputError(
            "[src_env_name] and [dst_env_name] must be two different "
            "environments")
    await _require_env(client, src_env_name)
    await _require_env(client, dst_env_name)
    result = await client.swap_ext_ips(src_env_name, dst_env_name)
    return {"src_env_name": src_env_name, "dst_env_name": dst_env_name,
            "result": result,
            "detail": (f"external IPs swapped between [{src_env_name}] and "
                       f"[{dst_env_name}] (asynchronous); this is the "
                       f"blue/green traffic switch")}


# -- container run config (C2, C3) --------------------------------------------

async def _h_container_env_get(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id, node_group = _node_target(args)
    variables = await client.get_container_env_vars(
        env_name, node_id=node_id, node_group=node_group)
    return {"env_name": env_name, "node_id": node_id,
            "node_group": node_group, "variables": variables,
            "count": len(variables)}


async def _h_container_env_set(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id, node_group = _node_target(args)
    variables = args.get("variables")
    remove = args.get("remove") or []
    if variables is not None and (not isinstance(variables, dict)
                                  or not variables):
        raise ToolInputError("argument [variables] must be a non-empty object")
    if not variables and not remove:
        raise ToolInputError(
            "pass [variables] to set, [remove] to delete, or both")
    if variables:
        await client.set_container_env_vars(env_name, variables,
                                            node_id=node_id,
                                            node_group=node_group)
    for name in remove:
        await client.remove_container_env_var(env_name, str(name),
                                              node_id=node_id,
                                              node_group=node_group)
    current = await client.get_container_env_vars(
        env_name, node_id=node_id, node_group=node_group)
    return {"env_name": env_name, "node_id": node_id,
            "node_group": node_group,
            "set": sorted(variables or {}), "removed": list(remove),
            "variables": current, "count": len(current),
            "detail": (f"container environment variables updated "
                       f"({len(variables or {})} set, {len(remove)} "
                       f"removed); the container restarts to pick them up")}


async def _h_container_volumes_list(client: JelasticClient, args: dict
                                    ) -> dict:
    env_name = _req_str(args, "env_name")
    node_id, node_group = _node_target(args)
    volumes = await client.get_container_volumes(env_name, node_id=node_id,
                                                 node_group=node_group)
    return {"env_name": env_name, "node_id": node_id,
            "node_group": node_group, "volumes": volumes,
            "count": len(volumes)}


async def _h_container_volumes_add(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id, node_group = _node_target(args)
    path = _req_str(args, "path")
    read_only = args.get("read_only") is True
    await client.add_container_volume(env_name, path, read_only=read_only,
                                      node_id=node_id, node_group=node_group)
    volumes = await client.get_container_volumes(env_name, node_id=node_id,
                                                 node_group=node_group)
    return {"env_name": env_name, "node_id": node_id,
            "node_group": node_group, "path": path, "read_only": read_only,
            "volumes": volumes, "count": len(volumes),
            "detail": (f"volume [{path}] added"
                       + (" (read-only)" if read_only else "")
                       + "; persisted data lives outside the container")}


async def _h_container_volumes_remove(client: JelasticClient, args: dict
                                      ) -> dict:
    env_name = _req_str(args, "env_name")
    node_id, node_group = _node_target(args)
    path = _req_str(args, "path")
    await client.remove_container_volume(env_name, path, node_id=node_id,
                                         node_group=node_group)
    volumes = await client.get_container_volumes(env_name, node_id=node_id,
                                                 node_group=node_group)
    return {"env_name": env_name, "node_id": node_id,
            "node_group": node_group, "path": path,
            "volumes": volumes, "count": len(volumes),
            "detail": (f"volume [{path}] removed; files already written to "
                       f"it stay on the node's persistent storage")}


async def _h_container_config_get(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _opt_int(args, "node_id")
    config = await client.get_container_run_config(env_name,
                                                   node_id=node_id)
    entrypoint = (config.get("entryPoint") or config.get("entrypoint"))
    cmd = (config.get("cmd") or config.get("runCmd")
           or config.get("command"))
    return {"env_name": env_name, "node_id": node_id,
            "entrypoint": entrypoint, "cmd": cmd,
            "config": config}


async def _h_container_entrypoint_set(client: JelasticClient, args: dict
                                      ) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _opt_int(args, "node_id")
    entrypoint = _req_str(args, "entrypoint")
    result = await client.set_container_entrypoint(env_name, entrypoint,
                                                   node_id=node_id)
    return {"env_name": env_name, "node_id": node_id,
            "entrypoint": entrypoint, "result": result,
            "detail": ("container entrypoint set; the container restarts "
                       "with the new entrypoint")}


async def _h_container_cmd_set(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    node_id = _opt_int(args, "node_id")
    cmd = _req_str(args, "cmd")
    result = await client.set_container_run_cmd(env_name, cmd,
                                                node_id=node_id)
    return {"env_name": env_name, "node_id": node_id, "cmd": cmd,
            "result": result,
            "detail": ("container run command set; the container restarts "
                       "to run it")}


# -- environment properties (C7) ----------------------------------------------

async def _h_env_property_get(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    name = _opt_str(args, "name")
    body = await client.get_env_property(env_name, name)
    if name:
        value = body.get("value") if isinstance(body, dict) else body
        return {"env_name": env_name, "name": name, "value": value,
                "property": body}
    return {"env_name": env_name, "properties": body}


async def _h_env_property_set(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    name = _req_str(args, "name")
    value = _req_str(args, "value")
    await client.set_env_property(env_name, name, value)
    return {"env_name": env_name, "name": name, "value": value,
            "steps": ["addenvproperty", "applyenvproperty"],
            "detail": (f"property [{name}] stored and applied on "
                       f"[{env_name}]")}


async def _h_env_property_remove(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    name = _req_str(args, "name")
    await client.remove_env_property(env_name, name)
    return {"env_name": env_name, "name": name,
            "steps": ["removeenvproperty"],
            "detail": f"property [{name}] removed from [{env_name}]"}


# -- environment export (E5) --------------------------------------------------

async def _h_env_export(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    result = await client.export_env(env_name)
    return {"env_name": env_name, "export": result,
            "detail": ("export started (asynchronous); watch env_getexports "
                       "for the finished file, then env_download for the "
                       "link")}


async def _h_env_getexports(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    exports = await client.get_exports(env_name)
    return {"env_name": env_name, "exports": exports,
            "count": len(exports),
            "detail": ("export files with their status and size"
                       if exports else
                       "no export exists yet - env_export creates one")}


async def _h_env_download(client: JelasticClient, args: dict) -> dict:
    env_name = _req_str(args, "env_name")
    export_id = args.get("export_id")
    if isinstance(export_id, bool) or not isinstance(export_id, (str, int)):
        raise ToolInputError("argument [export_id] must be an export id")
    exports = await client.get_exports(env_name)
    known = [str(e.get("id") or e.get("exportId") or e.get("name") or "")
             for e in exports if isinstance(e, dict)]
    known = [k for k in known if k]
    if known and str(export_id) not in known:
        raise ToolInputError(
            f"export [{export_id}] not found in [{env_name}]; available "
            f"exports: {', '.join(known)}")
    record = await client.download_export(env_name, export_id)
    return {"env_name": env_name, "export_id": str(export_id),
            "url": record.get("url"), "size": record.get("size"),
            "detail": ("download link resolved; open the URL to save the "
                       "export archive")}


# -- API tokens & sessions (E7, read-only) ------------------------------------

def _scrub_secret_rows(rows: list) -> list:
    """Token/session rows are metadata only - any value under a secret-ish
    key is masked (mask_secrets catches most; this covers bare 'value')."""
    out = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(row)
            continue
        clean = {}
        for key, value in row.items():
            lowered = str(key).lower()
            if (lowered in ("value", "token", "session", "key", "secret",
                            "password", "credential")
                    or "token" in lowered or "secret" in lowered):
                clean[key] = (value if isinstance(value, bool)
                              else security.MASK)
            else:
                clean[key] = value
        out.append(clean)
    return out


async def _h_token_list(client: JelasticClient, args: dict) -> dict:
    tokens = _scrub_secret_rows(await client.get_tokens())
    return {"tokens": tokens, "count": len(tokens),
            "detail": ("API tokens of the account - metadata only, token "
                       "values are masked (read-only; create/revoke stays "
                       "in the dashboard)")}


async def _h_session_list(client: JelasticClient, args: dict) -> dict:
    sessions = _scrub_secret_rows(await client.get_sessions())
    return {"sessions": sessions, "count": len(sessions),
            "detail": ("active sessions of the account - metadata only, "
                       "session values are masked (read-only)")}


# --- registry ---------------------------------------------------------------

TOOLS: dict[str, ToolSpec] = {spec.name: spec for spec in [
    ToolSpec(
        "envs_list", "List the caller's environments (name, status, domain).",
        _schema({}, mutating=False), _h_envs_list),
    ToolSpec(
        "env_info",
        "Environment details: status, nodes, domains, app, variables, SSL.",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_env_info),
    ToolSpec(
        "env_stats", "CPU/RAM/disk usage per node of an environment.",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_env_stats),
    ToolSpec(
        "env_create",
        "Create an environment (wizard-shaped: stack, optional database, "
        "cloudlet preset). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "stack": {**STACK_OR_IMAGE,
                      "description": "App stack: 'php:8.3', 'java:21', "
                                     "'nodejs:20', or 'docker:<image>[:<tag>]' "
                                     "(docker-centric platforms), e.g. "
                                     "'docker:nginx:alpine'. Default 'php:8.3'."},
            "framework": {"type": "string",
                          "enum": ["springboot", "servlet"],
                          "description": "Java middleware hint: 'springboot' "
                                         "for Spring Boot apps, 'servlet' for "
                                         "WAR/servlet apps - picks the "
                                         "platform's matching template "
                                         "(springboot/tomcat)."},
            "db": {**STACK,
                   "description": "Optional database node, e.g. 'mysql:8.0', "
                                  "'postgres:16', 'redis:7.2'."},
            "cloudlets": {"type": "integer", "minimum": 1, "maximum": 128,
                          "description": "Cloudlets per node (1 fixed + the "
                                         "rest flexible), e.g. 4 (Dev) or 12 "
                                         "(Prod). Default 8."},
            "region": {**TEXT, "description": "Region hint."},
            "display_name": {**TEXT,
                             "description": "Human-readable name."},
        }, ("env_name",), mutating=True), _h_env_create),
    ToolSpec(
        "env_start", "Start a stopped/sleeping environment. " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=True),
        _h_env_start),
    ToolSpec(
        "env_stop", "Stop a running environment (keeps it, frees resources). "
        + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=True),
        _h_env_stop),
    ToolSpec(
        "env_sleep", "Put a running environment to sleep (stopped but "
        "quickly resumable). " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=True),
        _h_env_sleep),
    ToolSpec(
        "env_delete",
        "PERMANENTLY delete an environment and all its data. DESTRUCTIVE: "
        "requires confirm=true AND the account password (forwarded once, "
        "never stored).",
        _schema({
            "env_name": _ENV_NAME,
            "password": {"type": "string", "minLength": 1, "maxLength": 256,
                         "description": "The platform account password. "
                                        "Forwarded once to deleteenv and "
                                        "never stored."},
        }, ("env_name", "password"), mutating=True), _h_env_delete),
    ToolSpec(
        "node_scale",
        "Vertically scale one node (set fixed+flexible cloudlets). "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {"type": "integer", "minimum": 1, "maximum": 10000000,
                        "description": "Node id from env_info."},
            "fixed_cloudlets": {"type": "integer", "minimum": 0,
                                "maximum": 128, "description": "Fixed "
                                "cloudlets (>= 0)."},
            "flexible_cloudlets": {"type": "integer", "minimum": 0,
                                   "maximum": 128, "description":
                                   "Flexible cloudlets (>= 0)."},
        }, ("env_name", "node_id", "fixed_cloudlets", "flexible_cloudlets"),
            mutating=True), _h_node_scale),
    ToolSpec(
        "topology_change",
        "Change the full topology (horizontal scaling, add/remove node "
        "groups). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "nodes": {"type": "array", "maxItems": 20,
                      "items": {"type": "object",
                                "allowedKeys": ["nodeType", "nodeGroup",
                                                "count", "fixedCloudlets",
                                                "flexibleCloudlets",
                                                "displayName"],
                                "valueMaxLength": 64},
                      "description":
                      "Node group specs: {nodeType?, nodeGroup?, count?, "
                      "fixedCloudlets?, flexibleCloudlets?}."},
        }, ("env_name", "nodes"), mutating=True), _h_topology_change),
    ToolSpec(
        "deploy_archive",
        "Deploy an application archive (URL or archive name) to an "
        "environment context. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "url": {"type": "string", "maxLength": 2048,
                    "description": "Public archive URL (SSRF-guarded: only "
                                   "public http(s) targets are accepted)."},
            "archive": {**ARCHIVE, "description": "Archive name "
                        "(pre-uploaded). Exactly one of url/archive."},
            "context": {**CONTEXT, "description": "Deployment context "
                        "path. Default 'ROOT'."},
            "node_group": {**NODE_GROUP, "description": "Target node "
                           "group (e.g. 'cp')."},
        }, ("env_name",), mutating=True), _h_deploy_archive),
    ToolSpec(
        "jps_install",
        "Install a JPS package (manifest URL or inline YAML/JSON) into an "
        "environment - the custom-install path for packages that are not in "
        "the marketplace. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "jps": {"type": "string", "maxLength": 65536,
                    "description": "JPS manifest URL (SSRF-guarded) or "
                                   "inline YAML/JSON text."},
            "settings": {"description": "Installation settings (object or "
                         "JSON string)."},
        }, ("env_name", "jps"), mutating=True), _h_jps_install),
    ToolSpec(
        "jps_update",
        "Apply a type:update JPS manifest to an existing environment "
        "(app upgrade/patch from its vendor). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "jps": {"type": "string", "maxLength": 65536,
                    "description": "JPS update manifest URL "
                                   "(SSRF-guarded) or inline YAML/JSON "
                                   "text."},
        }, ("env_name", "jps"), mutating=True), _h_jps_update),
    ToolSpec(
        "jps_log",
        "Cloud Scripting console: the exact errors JPS install/update "
        "actions report (newest last). Read this whenever a JPS install "
        "or update fails - the console carries the failing action's error.",
        _schema({}, mutating=False), _h_jps_log),
    ToolSpec(
        "regions_list",
        "Platform regions available for environments and migration.",
        _schema({}, mutating=False), _h_regions_list),
    ToolSpec(
        "env_migrate",
        "Move an environment to another region (pre-flight "
        "checkmigrationpossibility + migrate). Confirm ONLY after showing "
        "the user the from -> to recap (current region -> target region). "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "region": REGION,
        }, ("env_name", "region"), mutating=True), _h_env_migrate),
    ToolSpec(
        "project_inspect",
        "Detect what a source project is (language, version, evidence) from "
        "its manifests/toolchain files - package.json, requirements.txt, "
        "pom.xml, composer.json, Gemfile, go.mod, *.csproj, Cargo.toml, "
        "mix.exs, build.zig, CMakeLists.txt, Makefile, Dockerfile, ... - and "
        "suggest the stack, runtime image and app port. Accepts a git URL or "
        "a zip/tar.gz archive URL; fetches in memory (SSRF-guarded, 25 MB "
        "cap, nothing is executed).",
        _schema({"source_url": SOURCE_URL}, ("source_url",),
                mutating=False), _h_project_inspect),
    ToolSpec(
        "deploy_vcs",
        "Deploy an application from a Git repository through the platform "
        "VCS endpoints (addrepo + deploy + update = fetch recent changes). "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "git_url": SOURCE_URL,
            "branch": BRANCH,
            "context": {**CONTEXT, "description": "Deployment context "
                        "path. Default 'ROOT'."},
        }, ("env_name", "git_url"), mutating=True), _h_deploy_vcs),
    ToolSpec(
        "app_healthcheck",
        "Verify the deployed application actually started: resolve the "
        "environment domain and GET the app URL (same-host redirects only, "
        "10 s per hop). Returns {status, title, ok, error_class} with "
        "error_class one of: no_domain, unreachable, timeout, "
        "redirect_blocked, http_error. Powers the deploy verify step and "
        "auto-repair.",
        _schema({"env_name": _ENV_NAME,
                 "context": {**CONTEXT, "description": "Deployment "
                             "context path probed (default 'ROOT' -> /)."}},
                ("env_name",), mutating=False), _h_app_healthcheck),
    ToolSpec(
        "deploy_any",
        "Deploy ANY application in ANY language: generate the tiered-deploy "
        "JPS manifest (docker node from the official runtime image + fetch, "
        "build and start cmd actions that build INSIDE the container - no "
        "image build) and install it. With runtime_image='vps' generates the "
        "Tier 4 VPS-node bootstrap instead. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "source_url": SOURCE_URL,
            "runtime_image": RUNTIME_IMAGE,
            "port": APP_PORT,
            "node_type": {"type": "string",
                          "description": "Deploy onto a NATIVE platform "
                                         "middleware template instead of a "
                                         "docker image: 'springboot', "
                                         "'tomcat', 'nodejs'... The app is "
                                         "BUILT in the node (mvn/gradle) and "
                                         "deployed to the middleware."},
            "framework": {"type": "string",
                          "enum": ["springboot", "servlet"],
                          "description": "Java middleware hint for the "
                                         "native path."},
            "cloudlets": {"type": "integer", "minimum": 1, "maximum": 128,
                          "description": "Cloudlets for the native node. "
                                         "Default 8."},
        }, ("env_name", "source_url"), mutating=True), _h_deploy_any),
    ToolSpec(
        "db_add",
        "Add a database node group to an existing environment (engine, "
        "version, cloudlets). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "engine": {**STACK, "description": "Database engine: "
                       "'mysql', 'mariadb', 'postgres', 'mongodb', 'redis', "
                       "'etc.'"},
            "version": {**VERSION, "description": "Engine version, "
                        "e.g. '8.0'."},
            "cloudlets": {"type": "integer", "minimum": 1, "maximum": 128,
                          "description": "Cloudlets for "
                          "the database node. Default 8."},
        }, ("env_name", "engine"), mutating=True), _h_db_add),
    ToolSpec(
        "logs_read",
        "Read a node's logs: the log-file listing (default), one file's "
        "content (path=...), or the log directory tree (list_dirs=true). "
        "node_id defaults to the environment's master node.",
        _schema({"env_name": _ENV_NAME,
                 "node_id": {"type": "integer", "minimum": 1,
                             "maximum": 10000000, "description": "Node id "
                             "from env_info (default: master node)."},
                 "path": {"type": "string", "maxLength": 256,
                          "pattern": r"^/[A-Za-z0-9._/+-]+$",
                          "description": "Log file path from the listing, "
                                         "e.g. '/var/log/cron' — reads its "
                                         "content (readlog)."},
                 "line": {"type": "integer", "minimum": 1, "maximum": 5000,
                          "description": "How many lines to read from the "
                                         "file head (default: whole file)."},
                 "list_dirs": {"type": "boolean",
                               "description": "Return the log directory "
                                              "tree (getlogslist) instead "
                                              "of the file listing."},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                           "description": "Max listing entries."}},
                ("env_name",), mutating=False), _h_logs_read),
    ToolSpec(
        "env_var_get", "Read a node group's container environment variables.",
        _schema({"env_name": _ENV_NAME,
                 "node_group": {**NODE_GROUP,
                                "description": "Node group to read "
                                               "(default 'cp')."}},
                ("env_name",), mutating=False), _h_env_var_get),
    ToolSpec(
        "env_var_set",
        "Replace a node group's container environment variables. "
        + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME,
                 "node_group": {**NODE_GROUP,
                                "description": "Node group to write "
                                               "(default 'cp')."},
                 "vars": {"type": "object", "maxProperties": 100,
                          "keyPattern": r"^[A-Za-z_][A-Za-z0-9_]{0,63}$",
                          "valueMaxLength": 4096,
                          "description": "Full variable "
                          "map to set (replaces the existing set)."}},
                ("env_name", "vars"), mutating=True), _h_env_var_set),
    ToolSpec(
        "ssl_letsencrypt",
        "Issue a Let's Encrypt SSL certificate for a custom external domain. "
        + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME,
                 "ext_domain": {**DOMAIN, "description": "External "
                                "domain bound to the environment."}},
                ("env_name", "ext_domain"), mutating=True), _h_ssl_letsencrypt),
    ToolSpec(
        "marketplace_list",
        "Browse the app catalog: categories, or apps in a category.",
        _schema({"category": {"type": ["string", "number"],
                              "pattern": MP_CATEGORY["pattern"],
                              "maxLength": 64,
                              "description": "Category name (e.g. "
                                             "'apps/clusters'); omit for the "
                                             "category list. Numbers are "
                                             "legacy and list everything."}},
                mutating=False), _h_marketplace_list),
    ToolSpec(
        "marketplace_search",
        "Search the marketplace for installable packages (WordPress, "
        "clusters, databases, add-ons). Variants of one product (All-in-One "
        "vs Cluster vs Cross-Region) are separate packages - present them "
        "as choices before installing.",
        _schema({
            "query": {**MP_QUERY, "description": "Search words, e.g. "
                                                 "'wordpress' or 'mysql "
                                                 "cluster'."},
            "category": {**MP_CATEGORY, "description": "Category name "
                                                       "filter, e.g. "
                                                       "'apps/clusters'."},
        }, (), mutating=False), _h_marketplace_search),
    ToolSpec(
        "marketplace_details",
        "Package detail: description AND its install questions (the JPS "
        "settings block: list/checkbox/text/region fields) each WITH its "
        "DEFAULT. Ask the questions one by one with defaults before "
        "installing; checkbox and select fields carry ready defaults.",
        _schema({"app": {**MP_APP_ID, "description": "Package id: the "
                                                     "app_id string (e.g. "
                                                     "'wordpress') or the "
                                                     "numeric catalog id."}},
                ("app",), mutating=False), _h_marketplace_details),
    ToolSpec(
        "marketplace_addons",
        "Add-on packages offered for a marketplace package (backups, SSL, "
        "monitoring add-ons).",
        _schema({"app": {**MP_APP_ID, "description": "Package id (app_id "
                                                     "string or numeric "
                                                     "catalog id)."}},
                ("app",), mutating=False), _h_marketplace_addons),
    ToolSpec(
        "marketplace_install",
        "Install a marketplace package into a NEW environment. Settings are "
        "validated against the package manifest (regex/choices) and "
        "defaults are filled in for anything left out; password-type values "
        "are masked in the result. " + _CONFIRM_NOTE,
        _schema({
            "app": {**MP_APP_ID, "description": "Package id (app_id string "
                                               "or numeric catalog id)."},
            "env_name": _ENV_NAME,
            "settings": {"type": "object", "maxProperties": 40,
                         "valueMaxLength": 4096, "listValues": True,
                         "maxListItems": 25,
                         "description": "Install answers as {name: value} "
                                        "from marketplace_details. Omit "
                                        "answers to use the package "
                                        "defaults."},
        }, ("app", "env_name"), mutating=True), _h_marketplace_install),
    ToolSpec(
        "marketplace_installed",
        "List the marketplace packages installed in an environment "
        "(name, app, status).",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_marketplace_installed),
    ToolSpec(
        "marketplace_uninstall",
        "Uninstall a marketplace package from an environment (removes the "
        "resources its manifest created). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "id": {**MP_INSTALL_ID, "description": "Installed package id "
                                                   "(appUniqueName, "
                                                   "'app@env', from "
                                                   "marketplace_installed)."},
        }, ("env_name", "id"), mutating=True), _h_marketplace_uninstall),
    ToolSpec(
        "templates_list",
        "Available stacks/engines (node types, versions, node groups).",
        _schema({"node_group": {**NODE_GROUP, "description": "Filter by "
                               "node group ('cp', 'db', 'balancer')."}},
                mutating=False), _h_templates_list),
    ToolSpec(
        "quota_get", "Account quotas and usage (environments, nodes, "
        "cloudlets).",
        _schema({}, mutating=False), _h_quota_get),
    ToolSpec(
        "op_result",
        "Poll an asynchronous operation (Jelastic ops are fire-and-forget): "
        "wait for an environment status, deletion, or node readiness. Never "
        "concludes failure from a timeout — returns status 'in_progress' "
        "with the last observed state.",
        _schema({
            "env_name": _ENV_NAME,
            "op": {"type": "string", "enum": ["status", "gone", "nodes_ready"],
                   "description": "What to wait for."},
            "target": {"type": "array", "items": STATUS, "maxItems": 10,
                       "description": "For op='status': wanted status names "
                       "(default ['running'])."},
            "timeout": {"type": "number", "minimum": 0.001, "maximum": 600,
                        "description": "Seconds to wait "
                        "(default 30, capped at 600)."},
        }, ("env_name",), mutating=False), _h_op_result),

    # --- T13 coverage tools -------------------------------------------------
    ToolSpec(
        "domain_bind",
        "Bind a custom external domain to an environment (bindextdomain); "
        "with ssl=true also issues a Let's Encrypt certificate (bindssl). "
        "DNS must point the domain at the platform. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "ext_domain": {**DOMAIN, "description": "Custom domain to bind, "
                           "e.g. 'app.example.com'."},
            "ssl": {"type": "boolean",
                    "description": "Also issue a Let's Encrypt certificate "
                                   "for the domain (default false)."},
        }, ("env_name", "ext_domain"), mutating=True), _h_domain_bind),
    ToolSpec(
        "domain_unbind",
        "Unbind a custom external domain from an environment "
        "(removeextdomain). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "ext_domain": {**DOMAIN, "description": "Bound domain to "
                           "detach."},
        }, ("env_name", "ext_domain"), mutating=True), _h_domain_unbind),
    ToolSpec(
        "env_clone",
        "Clone an environment (cloneenv): full copy of the topology, data "
        "and configuration under a new environment name. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "new_name": {**_ENV_NAME,
                         "description": "Name of the clone (same name rules "
                                        "as env_create)."},
        }, ("env_name", "new_name"), mutating=True), _h_env_clone),
    ToolSpec(
        "env_restart",
        "Restart every node of a running environment (restartnodes). "
        "Services are briefly unavailable. " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=True),
        _h_env_restart),
    ToolSpec(
        "node_restart",
        "Restart a single node (restartnodebyid). The node is briefly "
        "unavailable. " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME, "node_id": NODE_ID},
                ("env_name", "node_id"), mutating=True), _h_node_restart),
    ToolSpec(
        "endpoint_open",
        "Open a public TCP/UDP endpoint (addendpoint): the port becomes "
        "reachable from the INTERNET. Returns a warning field the agent "
        "MUST surface to the user. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": NODE_ID,
            "port": PORT,
            "protocol": PROTOCOL,
        }, ("env_name", "node_id", "port", "protocol"), mutating=True),
        _h_endpoint_open),
    ToolSpec(
        "endpoint_close",
        "Close a public TCP/UDP endpoint (removeendpoint). Returns a "
        "warning field the agent MUST surface to the user. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": NODE_ID,
            "port": PORT,
            "protocol": PROTOCOL,
        }, ("env_name", "node_id", "port", "protocol"), mutating=True),
        _h_endpoint_close),
    ToolSpec(
        "firewall_rule_add",
        "Add a container firewall rule (addrule): ACCEPT (allow) or DROP "
        "(block) traffic to a port from a source subnet. Returns a warning "
        "field the agent MUST surface to the user. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": NODE_ID,
            "direction": DIRECTION,
            "protocol": PROTOCOL,
            "port": PORT,
            "subnet": SUBNET,
        }, ("env_name", "node_id", "direction", "protocol", "port", "subnet"),
            mutating=True), _h_firewall_rule_add),
    ToolSpec(
        "firewall_rule_remove",
        "Remove the matching container firewall rule (removerule) by its "
        "direction/protocol/port/subnet tuple. Returns a warning field the "
        "agent MUST surface to the user. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": NODE_ID,
            "direction": DIRECTION,
            "protocol": PROTOCOL,
            "port": PORT,
            "subnet": SUBNET,
        }, ("env_name", "node_id", "direction", "protocol", "port", "subnet"),
            mutating=True), _h_firewall_rule_remove),
    ToolSpec(
        "file_list",
        "List files and directories at a node path (getlist). node_id "
        "defaults to the environment's master node.",
        _schema({
            "env_name": _ENV_NAME,
            "path": FILE_PATH,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
        }, ("env_name", "path"), mutating=False), _h_file_list),
    ToolSpec(
        "file_read",
        "Read a text file from a node (read): size-capped (64 KB head, "
        "text-only). Traversal paths are refused.",
        _schema({
            "env_name": _ENV_NAME,
            "path": FILE_PATH,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
        }, ("env_name", "path"), mutating=False), _h_file_read),
    ToolSpec(
        "file_upload",
        "Upload/create a text file on a node (upload), content as base64. "
        "Size-capped (256 KB decoded); content is NEVER echoed back in the "
        "result (masked like secrets). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "path": FILE_PATH,
            "content_b64": FILE_CONTENT,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
        }, ("env_name", "path", "content_b64"), mutating=True),
        _h_file_upload),
    ToolSpec(
        "file_edit",
        "Edit a text file on a node: find/replace (replaceinbody) or full "
        "content replacement (write). Exactly one mode. Content is NEVER "
        "echoed back in the result (masked like secrets). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "path": FILE_PATH,
            "find": FILE_FIND,
            "replace": {**FILE_FIND, "description": "Replacement text "
                        "(default: empty = delete the matches)."},
            "content": FILE_TEXT,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
        }, ("env_name", "path"), mutating=True), _h_file_edit),
    ToolSpec(
        "trigger_list",
        "List auto horizontal scaling triggers of an environment "
        "(gettriggers).",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_trigger_list),
    ToolSpec(
        "trigger_create",
        "Create auto-scaling triggers (addtrigger): scale UP when the metric "
        "stays above scale_up_threshold, optionally scale DOWN below "
        "scale_down_threshold. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_group": {**NODE_GROUP, "description": "Node group that "
                           "scales (default 'cp')."},
            "metric": METRIC,
            "scale_up_threshold": THRESHOLD,
            "scale_down_threshold": THRESHOLD,
            "period": {"type": "integer", "minimum": 1, "maximum": 1440,
                       "description": "Sustained minutes before scaling "
                                      "(default 5)."},
            "step": {"type": "integer", "minimum": 1, "maximum": 10,
                     "description": "Nodes added/removed per scaling "
                                    "action."},
        }, ("env_name", "metric", "scale_up_threshold", "step"),
            mutating=True), _h_trigger_create),
    ToolSpec(
        "trigger_delete",
        "Remove an auto-scaling trigger (deletetrigger). " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME, "trigger_id": ENTITY_ID},
                ("env_name", "trigger_id"), mutating=True), _h_trigger_delete),
    ToolSpec(
        "task_list",
        "List scheduled tasks (cron jobs) of an environment (gettasks).",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_task_list),
    ToolSpec(
        "task_create",
        "Create a scheduled task (createenvtask): run an action on a cron "
        "schedule (server time). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "cron": CRON,
            "action": COMMAND,
        }, ("env_name", "cron", "action"), mutating=True), _h_task_create),
    ToolSpec(
        "task_delete",
        "Remove a scheduled task (deletetasks). " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME, "task_id": ENTITY_ID},
                ("env_name", "task_id"), mutating=True), _h_task_delete),
    ToolSpec(
        "env_share",
        "Share an environment with a teammate (invitemember): email + role "
        "(admin/user/viewer). The teammate must accept the invitation. "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "email": EMAIL,
            "role": ROLE,
        }, ("env_name", "email", "role"), mutating=True), _h_env_share),
    ToolSpec(
        "env_share_list",
        "List who an environment is shared with (getmembers): email, role, "
        "status.",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_env_share_list),
    ToolSpec(
        "usage_list",
        "Billing usage history (getextendedaccountbillinghistorybyperiod): "
        "per-environment usage rows and cost for a period.",
        _schema({
            "env_name": {**_ENV_NAME, "description": "Filter by environment "
                        "(optional)."},
            "start_time": TIME_POINT,
            "end_time": TIME_POINT,
        }, (), mutating=False), _h_usage_list),

    # -- wave 2: VCS manage (A6) --
    ToolSpec(
        "vcs_projects",
        "VCS (Git) projects registered on an environment: context, repository "
        "URL, branch. The manage loop's read side.",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_vcs_projects),
    ToolSpec(
        "vcs_update",
        "Pull the latest revision of a VCS project and redeploy it "
        "(update = pull + redeploy). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "context": {**CONTEXT, "description": "Deployment context of the "
                        "project. Default 'ROOT'."},
        }, ("env_name",), mutating=True), _h_vcs_update),
    ToolSpec(
        "vcs_remove",
        "Remove a VCS project from an environment context (the deployed files "
        "stay until overwritten). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "project": {**CONTEXT, "description": "Project context exactly "
                        "as listed by vcs_projects (e.g. 'ROOT')."},
        }, ("env_name", "project"), mutating=True), _h_vcs_remove),

    # -- wave 2: custom SSL certificates (D4) --
    ToolSpec(
        "ssl_cert_list",
        "Custom SSL certificates stored on an environment and their domain "
        "bindings.",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_ssl_cert_list),
    ToolSpec(
        "ssl_cert_set",
        "Store a custom SSL certificate (PEM cert + private key + optional "
        "intermediate chain) and bind it to an external domain "
        "(addsslcert + bindsslcert). The PEM material is forwarded once and "
        "never echoed back. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "ext_domain": {**DOMAIN, "description": "External domain to bind "
                           "the certificate to (must be bound to the "
                           "environment)."},
            "cert": PEM_TEXT_CERT,
            "key": PEM_TEXT_KEY,
            "intermediate": PEM_TEXT_CHAIN,
        }, ("env_name", "ext_domain", "cert", "key"), mutating=True),
        _h_ssl_cert_set),
    ToolSpec(
        "ssl_cert_remove",
        "Unbind the custom SSL certificate from an external domain "
        "(unbindsslcert). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "ext_domain": {**DOMAIN, "description": "External domain to "
                           "unbind."},
        }, ("env_name", "ext_domain"), mutating=True), _h_ssl_cert_remove),

    # -- wave 2: external IPs (D5, confirm-heavy, exact targets) --
    ToolSpec(
        "ext_ip_set",
        "Set how many external (public) IPs a node group holds. Exact "
        "targets only: the environment and node group must exist. "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_group": {**NODE_GROUP, "description": "Node group exactly "
                           "as listed by env_info (e.g. 'cp')."},
            "count": {"type": "integer", "minimum": 0, "maximum": 16,
                      "description": "How many external IPs the group should "
                                     "hold (0 detaches all)."},
        }, ("env_name", "node_group", "count"), mutating=True), _h_ext_ip_set),
    ToolSpec(
        "ext_ip_attach",
        "Attach one external (public) IP to a node group. Exact targets "
        "only: the environment and node group must exist. " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_group": {**NODE_GROUP, "description": "Node group exactly "
                           "as listed by env_info."},
        }, ("env_name", "node_group"), mutating=True), _h_ext_ip_attach),
    ToolSpec(
        "ext_ip_detach",
        "Detach one external (public) IP from a node group (services on that "
        "IP stop being reachable from the Internet). Exact targets only. "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_group": {**NODE_GROUP, "description": "Node group exactly "
                           "as listed by env_info."},
        }, ("env_name", "node_group"), mutating=True), _h_ext_ip_detach),
    ToolSpec(
        "ext_ip_swap",
        "Swap the external (public) IPs of two environments - the blue/green "
        "traffic switch. Both environments are named explicitly. "
        + _CONFIRM_NOTE,
        _schema({
            "src_env_name": {**_ENV_NAME, "description": "Environment that "
                             "gives its IPs away."},
            "dst_env_name": {**_ENV_NAME, "description": "Environment that "
                             "receives those IPs (must differ from "
                             "src_env_name)."},
        }, ("src_env_name", "dst_env_name"), mutating=True), _h_ext_ip_swap),

    # -- wave 2: container run config (C2, C3) --
    ToolSpec(
        "container_env_get",
        "Read a container's environment variables (by node id or by node "
        "group).",
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: the environment's master node)."},
            "node_group": {**NODE_GROUP, "description": "Node group to read "
                           "(instead of node_id)."},
        }, ("env_name",), mutating=False), _h_container_env_get),
    ToolSpec(
        "container_env_set",
        "Set and/or remove a container's environment variables (by node id "
        "or by node group). The container restarts to pick them up. "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: the environment's master node)."},
            "node_group": {**NODE_GROUP, "description": "Node group to write "
                           "(instead of node_id)."},
            "variables": {"type": "object", "maxProperties": 100,
                          "keyPattern": r"^[A-Za-z_][A-Za-z0-9_]{0,63}$",
                          "valueMaxLength": 4096,
                          "description": "Variables to set/merge "
                                         "({\"KEY\": \"value\"})."},
            "remove": {"type": "array", "maxItems": 100,
                       "items": {"type": "string", "maxLength": 64,
                                 "pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"},
                       "description": "Variable names to delete."},
        }, ("env_name",), mutating=True), _h_container_env_set),
    ToolSpec(
        "container_volumes_list",
        "List a container's persistent volume mounts (by node id or node "
        "group).",
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
            "node_group": {**NODE_GROUP, "description": "Node group to read "
                           "(instead of node_id)."},
        }, ("env_name",), mutating=False), _h_container_volumes_list),
    ToolSpec(
        "container_volumes_add",
        "Mount a persistent volume path into a container (data written there "
        "survives container restarts). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
            "node_group": {**NODE_GROUP, "description": "Node group to write "
                           "(instead of node_id)."},
            "path": {**FILE_PATH, "description": "Absolute path to mount, "
                     "e.g. '/data'."},
            "read_only": {"type": "boolean",
                          "description": "Mount read-only (default false)."},
        }, ("env_name", "path"), mutating=True), _h_container_volumes_add),
    ToolSpec(
        "container_volumes_remove",
        "Remove a persistent volume mount from a container (files already "
        "written stay on the node). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
            "node_group": {**NODE_GROUP, "description": "Node group to write "
                           "(instead of node_id)."},
            "path": {**FILE_PATH, "description": "Mounted path to remove."},
        }, ("env_name", "path"), mutating=True), _h_container_volumes_remove),
    ToolSpec(
        "container_config_get",
        "Read a container's Docker run config: entrypoint, run command, "
        "volumes.",
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
        }, ("env_name",), mutating=False), _h_container_config_get),
    ToolSpec(
        "container_entrypoint_set",
        "Set a container's entrypoint (the container restarts with it). "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
            "entrypoint": {**CMD_TEXT, "description": "Entrypoint, e.g. "
                           "'/entrypoint.sh'."},
        }, ("env_name", "entrypoint"), mutating=True),
        _h_container_entrypoint_set),
    ToolSpec(
        "container_cmd_set",
        "Set a container's run command (the container restarts to run it). "
        + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "node_id": {**NODE_ID, "description": "Node id from env_info "
                        "(default: master node)."},
            "cmd": {**CMD_TEXT, "description": "Run command, e.g. "
                    "'sleep infinity'."},
        }, ("env_name", "cmd"), mutating=True), _h_container_cmd_set),

    # -- wave 2: environment properties (C7) --
    ToolSpec(
        "env_property_get",
        "Read environment properties (custom key=value metadata); with [name] "
        "one property, without it the list where the platform returns it.",
        _schema({
            "env_name": _ENV_NAME,
            "name": {**PROP_NAME, "description": "Property name (omit for "
                     "the list)."},
        }, ("env_name",), mutating=False), _h_env_property_get),
    ToolSpec(
        "env_property_set",
        "Set and apply an environment property (key=value). " + _CONFIRM_NOTE,
        _schema({
            "env_name": _ENV_NAME,
            "name": PROP_NAME,
            "value": {**CMD_TEXT, "description": "Property value."},
        }, ("env_name", "name", "value"), mutating=True), _h_env_property_set),
    ToolSpec(
        "env_property_remove",
        "Remove an environment property. " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME, "name": PROP_NAME},
                ("env_name", "name"), mutating=True), _h_env_property_remove),

    # -- wave 2: environment export (E5) --
    ToolSpec(
        "env_export",
        "Start an environment export (a downloadable archive of the "
        "environment). Asynchronous: watch env_getexports, then "
        "env_download. " + _CONFIRM_NOTE,
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=True),
        _h_env_export),
    ToolSpec(
        "env_getexports",
        "List the export archives of an environment (id, status, size).",
        _schema({"env_name": _ENV_NAME}, ("env_name",), mutating=False),
        _h_env_getexports),
    ToolSpec(
        "env_download",
        "Resolve the download link for one export archive.",
        _schema({
            "env_name": _ENV_NAME,
            "export_id": EXPORT_ID,
        }, ("env_name", "export_id"), mutating=False), _h_env_download),

    # -- wave 2: API tokens & sessions (E7, read-only) --
    ToolSpec(
        "token_list",
        "API tokens of the account - metadata only (id, name, scopes, "
        "dates); token VALUES are masked. Read-only: create/revoke stays in "
        "the dashboard.",
        _schema({}, mutating=False), _h_token_list),
    ToolSpec(
        "session_list",
        "Active sessions of the account - metadata only; session values are "
        "masked. Read-only.",
        _schema({}, mutating=False), _h_session_list),
]}


# --- execution --------------------------------------------------------------


def _friendly_error(exc: JelasticError) -> Tuple[str, str]:
    """Map a typed platform error to (code, human message). Never includes
    credentials."""
    mapping = {
        SessionExpiredError: ("session_expired",
                              "platform session expired or invalid — re-open "
                              "the dashboard to get a fresh session"),
        AuthFailedError: ("auth_failed",
                          "authentication failed — the platform rejected the "
                          "account password"),
        DeleteInProgressError: ("delete_in_progress",
                                "the environment is already being deleted"),
        DomainUnavailableError: ("domain_unavailable",
                                 "environment name/domain not available — "
                                 "choose another name"),
        EnvironmentNotFoundError: ("env_not_found",
                                   "environment not found"),
        NodeNotFoundError: ("node_not_found", "node not found"),
        PortConflictError: ("port_conflict",
                            "the port is already exposed on this node — "
                            "close the existing endpoint first or choose "
                            "another port"),
        InvalidParameterError: ("invalid_parameter",
                                "missing or invalid parameter"),
        ManifestError: ("manifest_corrupted",
                        "JPS manifest corrupted / not parsed"),
        MarketplaceAppNotFoundError: ("marketplace_app_not_found",
                                      "marketplace package not found"),
        NotInstalledError: ("not_installed",
                            "no such installed marketplace package in this "
                            "environment"),
        MethodNotAvailableError: ("method_not_available",
                                  "this platform does not expose this "
                                  "operation"),
        MigrationNotPossibleError: (
            "migration_not_possible",
            "the platform reports migration is not possible for this "
            "environment right now"),
        AccessDeniedError: ("access_denied",
                            "the platform refused: this session has no "
                            "rights for this operation"),
        OperationFailedError: ("operation_failed",
                               "operation failed on the platform"),
        MalformedResponseError: ("malformed_response",
                                 "unexpected response from the platform "
                                 "(proxy/WAF page?)"),
        RedirectBlockedError: ("redirect_refused",
                               "the platform answered with a redirect; "
                               "refused so the session token cannot leave "
                               "the platform origin"),
    }
    for exc_type, (code, message) in mapping.items():
        if isinstance(exc, exc_type):
            if exc.message and code in ("invalid_parameter", "env_not_found",
                                        "node_not_found",
                                        "migration_not_possible"):
                message = exc.message
            return code, message
    return "platform_error", exc.message or "platform error"


# Default policy for direct execute_tool calls (the server passes its own).
_DEFAULT_POLICY = security.SecurityPolicy.from_env()


async def execute_tool(name: str, arguments: Optional[dict],
                       auth: Optional[AuthConfig], *,
                       transport=None, timeout: float = 30.0,
                       poll_interval: float = 0.25,
                       policy: Optional[security.SecurityPolicy] = None,
                       audit: Optional[security.AuditLog] = None) -> Tuple[dict, bool]:
    """Run one tool. Returns ``(payload, is_error)``.

    Security gates run before anything touches the platform (docs/SECURITY.md):
    host allowlist (token pinning), read-only mode, the ``confirm`` gate,
    strict input validation, then per-session rate limits. Every result is
    secret-masked; the ``env_delete`` password is forwarded once and never
    appears in any payload or audit entry.
    """
    policy = policy or _DEFAULT_POLICY

    def _fail(code: str, message: str) -> Tuple[dict, bool]:
        payload = {"error": {"code": code, "message": message}}
        if audit is not None:
            audit.record({"tool": name, "ok": False, "code": code,
                          "args": args})
        return security.mask_secrets(payload), True

    spec = TOOLS.get(name)
    args = arguments or {}
    if spec is None:
        return _fail("unknown_tool", f"unknown tool [{name}]")
    if not isinstance(args, dict):
        return _fail("invalid_parameter", "arguments must be an object")

    if auth is None:
        return _fail("no_credentials",
                     "platform credentials required: X-Jelastic-Host and "
                     "X-Jelastic-Session headers (HTTP) or JELASTIC_HOST / "
                     "JELASTIC_SESSION (stdio)")

    try:
        policy.check_host(auth.host)
    except security.HostNotAllowedError as exc:
        return _fail(exc.code, str(exc))

    if spec.mutating and policy.readonly_now():
        return _fail("read_only_mode",
                     f"[{name}] was refused: the server is in read-only mode "
                     f"(VAM_MCP_READONLY=1); mutating tools are disabled")

    if spec.mutating and args.get("confirm") is not True:
        return _fail("confirm_required",
                     f"[{name}] changes the platform state and was refused: "
                     f"re-call with confirm=true ONLY after the user has "
                     f"explicitly confirmed this exact action")

    if name == "env_delete":
        password = args.get("password")
        if not isinstance(password, str) or not password:
            return _fail("password_required",
                         "[env_delete] requires the account password "
                         "(argument [password]); it is forwarded once to "
                         "the platform and never stored")

    try:
        args = _normalize_args(name, args)
        security.validate_args(spec.input_schema, args, name)
    except security.ParamRejected as exc:
        return _fail(exc.code, str(exc))

    try:
        policy.limiter.check(
            policy.limiter.session_key(auth.session), mutating=spec.mutating)
    except security.RateLimitExceeded as exc:
        return _fail(exc.code, str(exc))

    client = JelasticClient(auth.host, auth.session, timeout=timeout,
                            transport=transport, poll_interval=poll_interval)
    try:
        payload = await spec.handler(client, args)
        is_error = False
    except ToolInputError as exc:
        payload, is_error = ({"error": {"code": "invalid_parameter",
                                        "message": str(exc)}}, True)
    except security.SecurityViolation as exc:
        payload, is_error = ({"error": {"code": exc.code,
                                        "message": str(exc)}}, True)
    except OperationTimeout as exc:
        # A timeout is NOT a failure: the operation may still be running.
        payload, is_error = ({"status": "in_progress", "message": str(exc),
                              "observed": exc.observed}, False)
    except JelasticError as exc:
        code, message = _friendly_error(exc)
        payload, is_error = ({"error": {"code": code, "message": message}},
                             True)
    finally:
        await client.aclose()

    payload = security.mask_secrets(payload)
    if audit is not None:
        audit.record({"tool": name, "mutating": spec.mutating,
                      "ok": not is_error, "args": args})
    return payload, is_error
