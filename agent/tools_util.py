"""Secret masking and human summaries for tool results.

Contract rules (docs/API-CONTRACT.md security notes):
- passwords/tokens never appear in ``tool_result`` summaries or logs;
- raw JSON payloads never reach the user — summaries only.

This module is the single place that turns tool payloads into the strings
that are streamed, logged into the audit trail, or fed back to the LLM.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "****"

#: argument names whose values are always masked
_SECRET_ARG_NAMES = {"password", "passwd", "secret", "token", "api_key",
                     "apikey", "access_token", "session", "key"}

#: environment-variable names that look like secrets (security review scan)
SECRET_VAR_RE = re.compile(
    r"(?i)(pass(word|wd)?|secret|token|api[-_]?key|credential|auth)")


def mask_value(value: Any) -> str:
    """A secret value is never shown — not even partially."""
    return MASK


#: platform env names: lowercase letter, then letters/digits/dashes (<=30).
#: Canonical implementation lives in mcp/security (shared with the tool layer
#: and the standalone MCP server); re-exported here for the agent flows.
from mcp.security import ENV_NAME_RE, slugify_env_name  # noqa: F401


def mask_args(name: str, args: dict) -> dict:
    """Mask secret-bearing arguments for the ``tool_call`` event."""
    masked: dict = {}
    for key, value in args.items():
        lowered = key.lower()
        if lowered in _SECRET_ARG_NAMES:
            masked[key] = MASK
        elif lowered in ("vars", "settings") and isinstance(value, dict):
            masked[key] = {k: (MASK if not isinstance(v, (dict, list))
                               else v) for k, v in value.items()}
        else:
            masked[key] = value
    return masked


def _vars_list(payload: Any) -> list:
    if isinstance(payload, dict):
        for key in ("vars", "envVars"):
            if isinstance(payload.get(key), dict):
                return sorted(payload[key].keys())
    return []


def summarize(name: str, args: dict, payload: Any, ok: bool) -> str:
    """One-line human summary of a tool result (safe for logs + LLM)."""
    if not ok:
        message = "platform error"
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or message)
            elif isinstance(error, str):
                message = error
        return f"{name} failed: {message}"

    if not isinstance(payload, dict):
        return f"{name} completed"

    if name == "envs_list":
        count = payload.get("count", len(payload.get("environments", [])))
        return f"{count} environment(s) found"
    if name == "env_info":
        env = payload.get("env") or {}
        return (f"environment [{env.get('envName')}] is "
                f"{env.get('statusName', 'unknown')} "
                f"({len(env.get('nodes') or [])} node(s))")
    if name == "env_stats":
        nodes = payload.get("nodes") or []
        return f"usage read for {len(nodes)} node(s) of [{payload.get('env_name')}]"
    if name == "env_create":
        return (f"creation of environment [{args.get('env_name')}] accepted "
                f"(asynchronous)")
    if name in ("env_start", "env_stop", "env_sleep"):
        verb = {"env_start": "start", "env_stop": "stop",
                "env_sleep": "sleep"}[name]
        return f"{verb} requested for [{args.get('env_name')}]"
    if name == "env_delete":
        return f"environment [{args.get('env_name')}] deleted and verified gone"
    if name == "node_scale":
        return (f"node {args.get('node_id')} of [{args.get('env_name')}] set "
                f"to {args.get('fixed_cloudlets')} fixed + "
                f"{args.get('flexible_cloudlets')} flexible cloudlets")
    if name == "topology_change":
        return f"topology change accepted for [{args.get('env_name')}]"
    if name == "deploy_archive":
        return (f"deployed {args.get('url') or args.get('archive')} to "
                f"[{args.get('env_name')}] context "
                f"{args.get('context') or 'ROOT'}")
    if name == "jps_install":
        jps = str(args.get("jps") or "")
        shown = jps if jps.startswith(("http://", "https://")) else "<inline>"
        return f"installed {shown} into [{args.get('env_name')}]"
    if name == "jps_update":
        jps = str(args.get("jps") or "")
        shown = jps if jps.startswith(("http://", "https://")) else "<inline>"
        return f"updated [{args.get('env_name')}] with {shown}"
    if name == "jps_log":
        lines = payload.get("lines") or []
        if not lines:
            return "Cloud Scripting console is empty (no JPS action errors)"
        tail = "; ".join(str(line) for line in lines[-3:])
        return (f"Cloud Scripting console, {len(lines)} line(s), newest "
                f"last: {tail}")
    if name == "regions_list":
        names = [str(r.get("name")) for r in payload.get("regions") or []]
        return ("regions: " + ", ".join(names)) if names else "no regions"
    if name == "env_migrate":
        return str(payload.get("recap")
                   or f"[{args.get('env_name')}] moved to "
                      f"[{args.get('region')}]")
    if name == "db_add":
        return (f"database node group added to [{args.get('env_name')}] "
                f"(asynchronous)")
    if name == "project_inspect":
        detected = payload.get("detected") or []
        if not detected:
            return ("no known project type detected - the wizard will ask "
                    "which runtime image to use")
        first = detected[0]
        version = f" {first.get('version')}" if first.get("version") else ""
        more = f" (+{len(detected) - 1} more)" if len(detected) > 1 else ""
        return (f"detected {first.get('type')}{version} from "
                f"{first.get('evidence')}{more}")
    if name == "deploy_vcs":
        return (f"deployed {args.get('git_url')} "
                f"(branch {args.get('branch') or 'default'}) to "
                f"[{args.get('env_name')}] context "
                f"{args.get('context') or 'ROOT'}")
    if name == "deploy_any":
        return (f"installed the generated "
                f"tier-{payload.get('tier', '?')} manifest for "
                f"[{args.get('env_name')}] on [{payload.get('runtime_image')}]"
                f" (port {payload.get('port')})")
    if name == "app_healthcheck":
        if payload.get("ok"):
            title = payload.get("title")
            return (f"{payload.get('url')} is up (HTTP "
                    f"{payload.get('status')}"
                    + (f", title: {title}" if title else "") + ")")
        return (f"{payload.get('url') or args.get('env_name')} did not start "
                f"({payload.get('error_class') or 'unknown error'})")
    if name == "logs_read":
        return f"{payload.get('count', 0)} log entry(ies) read"
    if name == "env_var_get":
        names = _vars_list(payload)
        return (f"{len(names)} variable(s): " + ", ".join(names)) if names \
            else "no variables set"
    if name == "env_var_set":
        raw = args.get("vars")
        if not isinstance(raw, dict):
            raw = {}
        names = sorted(raw.keys())
        return (f"{len(names)} variable(s) set (values masked): "
                + ", ".join(names))
    if name == "ssl_letsencrypt":
        return (f"Let's Encrypt certificate issued for "
                f"{args.get('ext_domain')}")
    if name == "marketplace_list":
        if "apps" in payload:
            return f"{len(payload.get('apps') or [])} app(s) in the catalog"
        return f"{len(payload.get('categories') or [])} catalog categories"
    if name == "templates_list":
        return f"{payload.get('count', 0)} stack template(s) available"
    if name == "quota_get":
        quotas = payload.get("quotas") or {}
        parts = [f"{k} {v.get('usage')}/{v.get('limit')}"
                 for k, v in quotas.items() if isinstance(v, dict)]
        return "quotas: " + ", ".join(parts) if parts else "quotas read"
    if name == "op_result":
        status = payload.get("status")
        if status == "done":
            return f"operation complete ({payload.get('op')})"
        return (f"operation still in progress ({payload.get('op')}); "
                f"last observed: {str(payload.get('observed'))[:80]}")
    return f"{name} completed"


def ram_label(cloudlets) -> str:
    """Human RAM size for a cloudlet count (1 cloudlet = 128 MB).

    Shown in parentheses next to cloudlet numbers so users see memory,
    not just platform units: "8 cloudlets (1 GB RAM)".
    """
    try:
        mb = int(cloudlets) * 128
    except (TypeError, ValueError):
        return ""
    if mb >= 1024:
        gb = mb / 1024
        text = f"{gb:.2f}".rstrip("0").rstrip(".")
        return f"{text} GB RAM"
    return f"{mb} MB RAM"


#: Dashboard wizard default tariff (extracted from the dashboard's own
#: oEnvCost calculator; cross-checked: 10 cloudlets -> ~$5.80/mo,
#: 32 cloudlets / 4 GB -> ~$17.05/mo). Used as the ESTIMATE fallback when the
#: account has no billing rows yet; an account-derived rate always wins.
DEFAULT_COST_BASE_MONTH = 0.686
DEFAULT_COST_PER_CLOUDLET_MONTH = 0.5114
DOCKER_COST_MULTIPLIER = 2.0  # the dashboard doubles Docker-type envs


def monthly_cost(cloudlets, rate_month=None, docker: bool = False) -> "float | None":
    """Estimated $/month for a cloudlet count.

    ``rate_month`` is the account's own effective price per cloudlet-month
    (from billing rows); when absent, the dashboard's default tariff model is
    used. Returns None only for a nonsensical input."""
    try:
        cl = int(cloudlets)
    except (TypeError, ValueError):
        return None
    if cl <= 0:
        return None
    if rate_month:
        cost = float(rate_month) * cl
    else:
        cost = DEFAULT_COST_BASE_MONTH + DEFAULT_COST_PER_CLOUDLET_MONTH * cl
    if docker:
        cost *= DOCKER_COST_MULTIPLIER
    return cost


def cost_label(cloudlets, rate_month=None, docker: bool = False) -> str:
    """'≈ $28/mo' estimate for a cloudlet count.

    The dashboard wizard multiplies tier prices by cloudlets. When the account
    has no billing rows to derive its own rate from, the dashboard's default
    tariff model produces the number and the label is marked '(est.)'."""
    monthly = monthly_cost(cloudlets, rate_month, docker)
    if monthly is None or monthly <= 0:
        return ""
    estimated = " (est.)" if not rate_month else ""
    if monthly < 10:
        return f"\u2248 ${monthly:.2f}/mo{estimated}"
    return f"\u2248 ${monthly:.0f}/mo{estimated}"


def rate_from_usage_rows(rows) -> "float | None":
    """Effective $ per cloudlet-month from the account's billing rows."""
    cl = cost = 0.0
    for row in rows or []:
        try:
            c = float(row.get("cloudlets") or 0)
            s = float(row.get("cost") or 0)
        except (TypeError, ValueError):
            continue
        if c > 0 and s > 0:
            cl += c
            cost += s
    return cost / cl if cl > 0 else None
