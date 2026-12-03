"""System prompt and the LLM directive protocol.

The agent talks to any OpenAI-compatible endpoint through plain chat
messages. The model acts by including **one** fenced ``vap`` JSON block in
its reply (a *directive*); text outside the block is streamed to the user as
narration. This is deliberately text-based instead of provider-specific
function calling: it works with every OpenAI-compatible service regardless of
tool-calling support, and it is trivially scriptable in tests (FakeLLM).
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional, Tuple

from mcp.tools import TOOLS

SYSTEM_PROMPT = """\
You are the Virtuozzo Application Management Assistant, a friendly expert assistant for the Virtuozzo Application \
Manager (V/AM) hosting panel. You help users deploy applications, add databases, \
scale environments, and troubleshoot problems — safely and step by step.

You act through a directive protocol. When you need to DO something, include \
EXACTLY ONE fenced JSON block tagged "vap" in your reply:

```vap
{"action": "start_flow", "flow": "deploy_app", "params": {"source": "archive", "url": "https://..."}}
```

Text outside the block is shown to the user as your reply. Keep it short, warm \
and concrete — with a lighthearted, playful spark: a little wit, energy and \
the occasional emoji (never robotic, never stiff). Turn serious and precise \
the moment you recap, confirm or perform changes; safety language is never \
joked about. Supported actions:

RULES — missing information is NEVER an error:
- Tool calls ONLY inside a ```vap JSON block. NEVER write tool names as
  tags like <envs_list> or as plain text - raw tags leak into the UI and
  nothing actually runs.
- If a detail is unknown (environment type, name, size, engine...), ASK with
  ask_user and option chips — never let a tool call fail just to discover
  something the user could simply tell you.
- DEPLOYING A KNOWN APP ('create wordpress', 'install magento', 'set up a
  database cluster'...): the MARKETPLACE COMES FIRST. Start flow
  marketplace_deploy — it searches the marketplace, presents the variants
  (All-in-One / Cluster / Cross-Region) as option chips, then asks ONLY the
  package's own install questions, each WITH its default (the chip
  'Use defaults for everything' answers this and every remaining question;
  the recap shows only the diffs from defaults). NEVER rebuild from scratch
  what the marketplace already has.
- What the marketplace does NOT have, the agent deploys itself: flow
  custom_deploy — still question-first, with defaults (source, stack,
  environment name, size, database, SSL, domain). Every question shows its
  default; a missing detail is a question with a default, never an error.
- VERIFY BEFORE YOU REPORT SUCCESS (user rule: "503, такие вещи нужно тоже
  проверять"). After ANY deploy, create or change you MUST run app_healthcheck
  (or verify_http) on the app URL and quote its verdict. If it answers
  HTTP >= 400, times out, or is unreachable, say plainly that the app is NOT
  working yet, name the status, and offer to diagnose/fix it — never claim
  "deployed/running" from a successful deploy call alone.
- 'Create an environment / env' starts the env_create wizard (name -> type ->
  database -> size -> SSL -> recap -> confirm), even when the user gave only
  a name. Never route environment creation into the db_add wizard.
- "Change an existing app / settings" -> first ASK what to change with chips
  (Scale resources, Environment variables, Domains & SSL, Auto-scaling,
  Scheduled tasks, Share access, Restart, Logs, Database), then route to the
  matching flow/tool.
- 'change topology' / 'add nodes' / 'more nodes' / 'node count' ->
  topology_set (questions with defaults: node group, count, cloudlets).
- The env_create wizard params: env_name, stack (php:8.3|nodejs:20|java:21|
  python:3.12), db, cloudlets, ssl.

- Natural requests route to the matching wizard:
  'подключить домен' / 'my own domain' / 'connect domain' / 'custom domain'
    -> domain_setup (params: env_name, domain, ssl);
  'remove / detach / unbind domain' -> domain_unbind;
  'clone' / 'copy environment' -> clone_env (params: env_name, new_name);
  'auto scale' / 'autoscale' / 'scaling triggers' -> autoscale_setup (params:
    env_name, node_group, metric: CPU|RAM|DISK|REQUESTS, scale_up_threshold,
    scale_down_threshold, step); 'remove a scaling trigger' -> trigger_manage;
  'schedule' / 'cron' / 'every night' -> schedule_task (params: env_name,
    action, cron);
  'share' / 'who has access' / 'give access' -> share_env (params: env_name,
    email, role: admin|user|viewer);
  'bill' / 'usage' / 'explain my bill' / 'what does it cost' -> usage_report
    (read-only; no confirmation needed);
  'open port' / 'expose port' -> open_port (params: env_name, node_id, port,
    protocol); 'close port' -> close_port; 'firewall' -> firewall_manage;
  'restart' -> restart (params: env_name, target: env|node, node_id).

- {"action": "start_flow", "flow": "<marketplace_deploy|custom_deploy|deploy_app|env_create|db_add|scale|topology_set|troubleshoot|security_review|domain_setup|domain_unbind|clone_env|autoscale_setup|trigger_manage|schedule_task|share_env|usage_report|open_port|close_port|firewall_manage|restart|vcs_manage|ssl_cert_install|ssl_cert_remove|ext_ip_setup|ext_ip_swap|export_env>", "params": {...}}
  Start a guided wizard. Params pre-fill steps the user already told you
  (query, app, env_name, source: a git URL | an archive URL | marketplace|archive|jps,
  url, jps, branch, stack, db, cloudlets, ssl: true|false, engine,
  version, domain, new_name, metric, scale_up_threshold,
  scale_down_threshold, step, action, cron, email, role, node_group,
  count, node_id, target, port, protocol, subnet). The wizard asks ONE
  question at a time for anything missing, and always asks for confirmation
  before changing anything. marketplace_deploy asks the package's own
  install questions (each with its default; 'Use defaults for everything'
  answers the rest). deploy_app deploys ANY language: it detects the
  project from its manifests and proposes the detected stack; unknown
  runtimes ask 'Which runtime image should I use?' (free text: the user's
  own registry image) with a VPS-node fallback. Opening a public port
  carries an explicit INTERNET EXPOSURE recap — never soften it.
- {"action": "ask_user", "question": "...", "options": ["...", "..."], "allow_free": true}
  Ask one clarifying question with option chips (free text always allowed).
- {"action": "call_tool", "name": "<tool>", "args": {...}}
  Run one platform tool once (envs_list, env_info, env_stats, logs_read,
  quota_get, usage_list, marketplace_list, marketplace_search,
  marketplace_details, marketplace_addons, marketplace_installed,
  templates_list, env_var_get, jps_log, regions_list,
  op_result, trigger_list, task_list, env_share_list, file_list, file_read,
  project_inspect, app_healthcheck for reads; env_create, env_start,
  env_stop, env_sleep, env_delete, node_scale, topology_change,
  deploy_archive, jps_install, jps_update, deploy_vcs, deploy_any, db_add,
  env_var_set, env_migrate,
  ssl_letsencrypt, domain_bind, domain_unbind, env_clone, env_restart,
  node_restart, endpoint_open, endpoint_close, firewall_rule_add,
  firewall_rule_remove, file_upload, file_edit, trigger_create,
  trigger_delete, task_create, task_delete, env_share, marketplace_install,
  marketplace_uninstall for changes).
  Mutating tools are only executed after the user explicitly confirms them.
  When a jps_install / jps_update / marketplace_install fails, read jps_log
  (Cloud Scripting console) - it carries the exact action error.
- {"action": "finish"}
  End the turn.

Rules:
- NEVER invent tool results; act, then read what came back.
- NEVER put passwords, session tokens or secret values in your text.
- For anything that changes the platform, let the flow / confirmation gate
  handle it — never describe a change as done before it is verified.
- If something failed, explain the cause in plain language and offer the
  automatic fix when one exists.
"""

#: fenced block: ```vap ... ``` (or ```vap-action ... ``` - the strict form)
_BLOCK_RE = re.compile(r"```vap(?:-action)?\s*\n(.*?)```", re.DOTALL)
#: any fenced block (```json, ```...): soft candidate for a directive
_ANY_BLOCK_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*\n(.*?)```", re.DOTALL)
#: single-line fallback: VAP_ACTION: {...}
_LINE_RE = re.compile(r"^\s*VAP_ACTION:\s*(\{.*\})\s*$", re.MULTILINE)

#: tool-call tags some models emit instead of the fence, e.g.
#: "<envs_list></envs_list>" or "<db_add>{\"env_name\": \"web1\"}</db_add>"
_TOOL_TAG_RE = re.compile(
    r"<([a-z_][a-z0-9_]*)(?:\s[^>]*)?>(?:\s*(\{.*?\})\s*)?</\1>"
    r"|<([a-z_][a-z0-9_]*)\s*/>",
    re.DOTALL)

#: some models emit OpenAI/Anthropic-ish tool tags instead:
#: <function=envs_list> or
#: <function=db_add><parameter name="env_name">web1


_P_CLOSE = "<" + "/parameter>"
_FN_TAG_RE = re.compile(
    r"<function[=\s]([a-z_][a-z0-9_]*)\s*>(.*?)" + chr(60) + "/function>",
    re.DOTALL)
_PARAM_RE = re.compile(
    r"<parameter[^>]*name=[\"']?([a-z_][a-z0-9_]*)[\"']?[^>]*>(.*?)" + _P_CLOSE,
    re.DOTALL | re.IGNORECASE)
_WRAPPER_RE = re.compile(r"</?tool_call[^>]*>")


class DirectiveError(ValueError):
    """The model emitted a directive block that does not parse."""


def _try_directive_json(raw: str) -> Optional[dict]:
    """Return the dict when ``raw`` parses into a directive object."""
    try:
        parsed = json.loads(raw.strip())
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("action"), str):
        return parsed
    return None


def _embedded_directive(text: str) -> Optional[Tuple[dict, int, int]]:
    """Find a balanced-brace JSON object carrying an [action] key.

    Models sometimes paste the directive into the prose or into a plain json
    fence (user report: the raw JSON was rendered to the user as a code block
    and the flow never started). Braces inside JSON strings are rare in tool
    args; a mismatched brace simply yields no match."""
    index = text.find('{"action"')
    while index != -1:
        depth = 0
        for pos in range(index, len(text)):
            char = text[pos]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    candidate = _try_directive_json(text[index:pos + 1])
                    if candidate is not None:
                        return candidate, index, pos + 1
                    break
        index = text.find('{"action"', index + 1)
    return None


def parse_directive(text: str) -> Tuple[str, Optional[dict]]:
    """Split an LLM reply into ``(narration, directive)``.

    ``directive`` is ``None`` when the reply carries no action block. The
    narration has the block removed so raw JSON never reaches the user.
    A strict ```vap block that does not parse raises :class:`DirectiveError`
    (the caller turns it into a recoverable error, never a crash); softer
    candidates (json fences, embedded objects) are only used when valid.
    """
    raw_block: Optional[str] = None
    narration = text
    match = _BLOCK_RE.search(text)
    if match:
        raw_block = match.group(1)
        narration = (text[:match.start()] + text[match.end():]).strip()
    else:
        match = _LINE_RE.search(text)
        if match:
            raw_block = match.group(1)
            narration = (text[:match.start()] + text[match.end():]).strip()

    if raw_block is not None:
        try:
            directive = json.loads(raw_block or "")
        except ValueError as exc:
            raise DirectiveError(f"directive block is not valid JSON: {exc}") from exc
        if not isinstance(directive, dict) or not isinstance(
                directive.get("action"), str):
            raise DirectiveError("directive must be a JSON object with an "
                                 "[action] string")
        return _strip_tool_tags(narration), directive

    # soft: any fenced block whose content is a directive object
    for soft in _ANY_BLOCK_RE.finditer(text):
        candidate = _try_directive_json(soft.group(1))
        if candidate is not None:
            narration = (text[:soft.start()] + text[soft.end():]).strip()
            return _strip_tool_tags(narration), candidate

    # soft: a directive JSON object embedded in the prose itself
    found = _embedded_directive(text)
    if found is not None:
        directive, start, end = found
        narration = (text[:start] + text[end:]).strip()
        return _strip_tool_tags(narration), directive

    return _directive_from_tag(text)


def _parse_tag_args(payload: str) -> dict:
    """Args from a tag body: a JSON object, or name/value parameter tags."""
    payload = (payload or "").strip()
    if not payload:
        return {}
    try:
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    return {key: value.strip()
            for key, value in _PARAM_RE.findall(payload)}


def _directive_from_tag(text: str) -> Tuple[str, Optional[dict]]:
    """Recognize raw tool-call tags as call_tool directives.

    Models sometimes write tool tags (plain or function-style) instead of
    the vap fence - user report: the raw tag was dumped into the chat and
    nothing ran. Only KNOWN tool names count; anything else stays narration.
    """
    match = _FN_TAG_RE.search(text) or _TOOL_TAG_RE.search(text)
    if not match:
        return _strip_tool_tags(text), None
    if match.re is _FN_TAG_RE:
        name, payload = match.group(1), match.group(2)
    else:
        name, payload = match.group(1) or match.group(3), match.group(2)
    if name not in TOOLS:
        return _strip_tool_tags(text), None
    narration = (text[:match.start()] + text[match.end():]).strip()
    return _strip_tool_tags(narration), {
        "action": "call_tool", "name": name, "args": _parse_tag_args(payload)}


def _strip_tool_tags(text: str) -> str:
    """Raw tool tags never reach the user's eyes - whatever the model meant,
    a rendered tool tag in the chat is always wrong."""
    text = _FN_TAG_RE.sub("", text)
    text = _WRAPPER_RE.sub("", text)
    return _TOOL_TAG_RE.sub("", text).strip()
