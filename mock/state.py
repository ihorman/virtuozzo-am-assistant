"""In-memory state machine for the mock Jelastic platform.

No HTTP here: every method takes plain params and returns a
``(result_code, payload)`` tuple; ``mock.server`` wraps that into the real
envelope ``{"result": <code>, ...}`` / ``{"result": <code>, "error": "..."}``.

Async semantics are modeled with lazy, timestamp-based transitions: an
operation schedules a pending target state at ``now + transition_seconds``;
the transition is applied on the next state read (or explicit ``advance()``).
This gives fire-and-forget behavior with observable status transitions and
needs no background timers, so it is deterministic under test.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .codes import (
    APP_NOT_FOUND,
    APP_NOT_INSTALLED,
    AUTH_FAILED,
    CONFIRMATION_FAILED,
    DELETE_IN_PROGRESS,
    DOMAIN_UNAVAILABLE,
    ENV_NOT_FOUND,
    INVALID_PARAMETER,
    MANIFEST_CORRUPTED,
    NODE_NOT_FOUND,
    OK,
    PORT_CONFLICT,
    SESSION_INVALID,
    STATUS_CODES,
    TRANSIENT_STATES,
)

ENV_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,29}$")
DOMAIN_RE = re.compile(
    r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
SUBNET_RE = re.compile(r"^([0-9]{1,3}\.){3}[0-9]{1,3}(/(3[0-2]|[12]?[0-9]))?$")
PORTS_RE = re.compile(r"^[0-9]{1,5}(-[0-9]{1,5})?$")
BILLING_TIME_RE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2}([T ][0-9]{2}:[0-9]{2}(:[0-9]{2})?Z?)?"
    r"|[0-9]{1,13})$")


def _valid_subnet(value: Any) -> bool:
    if not value or not SUBNET_RE.match(str(value)):
        return False
    return all(int(o) <= 255 for o in str(value).split("/", 1)[0].split("."))


def _valid_ports(value: Any) -> bool:
    if not value or not PORTS_RE.match(str(value)):
        return False
    lo, _, hi = str(value).partition("-")
    hi = hi or lo
    return 1 <= int(lo) <= int(hi) <= 65535


CRON_FIELD_RE = re.compile(
    r"^(\*|\d{1,2}(-\d{1,2})?)(/\d{1,2})?(,(\*|\d{1,2}(-\d{1,2})?)(/\d{1,2})?)*$")
CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _valid_cron(value: Any) -> bool:
    """Five-field cron: minute hour dom month dow, ranges checked per field."""
    if not value:
        return False
    fields = str(value).split()
    if len(fields) != 5:
        return False
    for crontab_field, (lo, hi) in zip(fields, CRON_RANGES):
        if CRON_FIELD_RE.fullmatch(crontab_field) is None:
            return False
        for part in crontab_field.split(","):
            base, _, step = part.partition("/")
            if step and (not step.isdigit() or int(step) < 1):
                return False
            if base == "*":
                continue
            try:
                values = [int(n) for n in base.split("-")]
            except ValueError:
                return False
            if any(v < lo or v > hi for v in values):
                return False
            if len(values) == 2 and values[0] > values[1]:
                return False
    return True

# --- static catalog data (marketplace / templates) -------------------------
#
# Marketplace shapes mirror the LIVE VHC 8.15.1 wire (verified against
# app.vhc.virtuozzo.com; see docs/live-api-notes.md):
# - getcategories -> {"objects": [{name: "apps/<slug>", index, title: {en}}]}
# - getlist -> {"apps": [...], "total": N}; server-side search/category are
#   IGNORED (every probe, incl. nonsense searches, returned the full catalog)
# - getappinfo -> {"app": {..., "jps": {"settings": {"fields": [...]}}},
#                  "settings": {}}; looked up by the app_id STRING (numeric
#   ids answer 11000 "Application [103] not found")
# - install -> POST id=<app_id> + envName (+ settings JSON string); the
#   missing-envName error is "invalid parameter, param [env.shortdomain] is
#   required"
# - installation/uninstall -> appUniqueName (11033 "application is not
#   installed!" on a miss); installation/getlist is NOT deployed on VHC
#   (1702 "script = api.installation.GetList not found")

MARKETPLACE_CATEGORIES = [
    {"name": "apps/clusters", "index": 20000, "title": {"en": "Clusters"}},
    {"name": "apps/content-management", "index": 40000,
     "title": {"en": "Content Management"}},
    {"name": "apps/databases", "index": 60000, "title": {"en": "Databases"}},
    {"name": "apps/other", "index": 90000, "title": {"en": "Other"}},
]

MARKETPLACE_APPS = [
    {"id": 57, "app_id": "wordpress", "name": "WordPress Standalone Kit",
     "shortDescription": "Standalone WordPress with MySQL and one-click "
                        "add-ons",
     "logo": "https://example.com/logos/wordpress.svg", "jpsType": "install",
     "categories": ["apps/content-management"],
     "jps": {"settings": {"fields": [
         {"name": "php_engine", "type": "list", "caption": "PHP version",
          "default": "php8.5", "required": True,
          "values": [{"caption": "PHP 8.5", "value": "php8.5"},
                     {"caption": "PHP 8.4", "value": "php8.4"},
                     {"caption": "PHP 8.3", "value": "php8.3"}]},
         {"name": "displayfield", "type": "displayfield",
          "caption": "Advanced Features"},
         {"name": "ls-addon", "type": "checkbox",
          "caption": "Install LiteSpeed High-Performance Web Server",
          "value": True},
         {"name": "mu-addon", "type": "checkbox",
          "caption": "Install WordPress Multisite Network", "value": False},
         {"name": "woocommerce", "type": "checkbox",
          "caption": "Install WooCommerce", "value": False},
     ]}}},
    {"id": 68, "app_id": "wordpress-cluster",
     "name": "WordPress Cluster Kit v2",
     "shortDescription": "Highly-available WordPress cluster",
     "logo": "https://example.com/logos/wordpress-cluster.svg",
     "jpsType": "install",
     "categories": ["apps/clusters", "apps/content-management"],
     "jps": {"settings": {"fields": [
         {"name": "envName", "type": "envname", "caption": "Environment",
          "required": True, "randomName": True},
         {"name": "wp_protect", "type": "checkbox",
          "caption": "WordPress Brute Force Attack Protection", "value": True},
     ]}}},
    {"id": 103, "app_id": "wordpress-cluster-multiregions-v1",
     "name": "Multi-Region WordPress Cluster v1 (Alpha)",
     "shortDescription": "Enterprise-grade WordPress Cluster with automatic "
                        "distribution across several regions.",
     "logo": "https://example.com/logos/wp-multiregion.svg",
     "jpsType": "install",
     "categories": ["apps/clusters", "apps/content-management"],
     "jps": {"settings": {"fields": [
         {"name": "db_async_topology", "type": "list",
          "caption": "Database Topology", "default": "async",
          "required": True,
          "values": [{"value": "async",
                      "caption": "Primary Replication with Extra Replicas"},
                     {"value": "sync",
                      "caption": "Galera Synchronous Replication"}],
          "showIf": {
              "async": [{"name": "regions", "type": "regionlist",
                         "caption": "Regions", "required": True,
                         "multiSelect": True, "min": 2, "max": 5,
                         "tooltip": "Select the destination regions. The "
                                    "first selected region hosts the primary "
                                    "cluster."}],
              "sync": [{"name": "regions", "type": "regionlist",
                        "caption": "Regions", "required": True,
                        "multiSelect": True, "min": 3, "max": 5}]}},
         {"name": "loadGrowth", "type": "list", "caption": "Scaling Strategy",
          "default": "slow", "required": True,
          "values": [{"value": "slow", "caption": "Slow growth"},
                     {"value": "medium", "caption": "Medium growth"},
                     {"value": "fast", "caption": "Fast growth"}]},
         {"name": "envName", "type": "envname", "caption": "Environment",
          "required": True, "randomName": True},
         {"name": "waf", "type": "checkbox",
          "caption": "Web Application Firewall", "value": True},
     ]}}},
    {"id": 27, "app_id": "mysql-cluster-main",
     "name": "MySQL/MariaDB/Percona Cluster",
     "shortDescription": "A set of MySQL/MariaDB/Percona cluster topologies",
     "logo": "https://example.com/logos/mysql-cluster.svg",
     "jpsType": "install",
     "categories": ["apps/clusters", "apps/databases"],
     "jps": {"settings": {"fields": [
         {"name": "db_type", "type": "list", "caption": "Database Engine",
          "default": "mysql", "required": True,
          "values": [{"value": "mysql", "caption": "MySQL"},
                     {"value": "mariadb", "caption": "MariaDB"},
                     {"value": "percona", "caption": "Percona"}]},
         {"name": "replication_type", "type": "list",
          "caption": "Replication Type", "default": "async", "required": True,
          "values": [{"value": "async", "caption": "Asynchronous replication"},
                     {"value": "sync", "caption": "Galera synchronous "
                                                  "replication"}]},
         {"name": "db_user", "type": "string", "caption": "Database User",
          "default": "jelastic", "required": True,
          "regex": "^[a-zA-Z_][a-zA-Z0-9_]{0,29}$"},
         {"name": "db_pass", "type": "string",
          "caption": "Database Password", "required": True,
          "default": "autogenerated-pa55",
          "regex": "^.{6,64}$"},
     ]}}},
    {"id": 59, "app_id": "letsencrypt-ssl-addon",
     "name": "Let's Encrypt Free SSL",
     "shortDescription": "Free SSL certificates for custom domains",
     "logo": "https://example.com/logos/letsencrypt.svg",
     "jpsType": "install",
     "categories": ["apps/other"],
     "jps": {"settings": {"fields": [
         {"name": "customDomains", "type": "string",
          "caption": "External Domain(s)",
          "placeholder": "leave blank to use this environment domain",
          "required": False,
          "regex": "^$|^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(,"
                   "[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?)*$"},
     ]}}},
]

#: Add-on packages offered per installed app (getaddonlist).
MARKETPLACE_ADDONS = {
    "wordpress": [
        {"id": 117, "app_id": "wp-backup",
         "name": "WordPress Backup/Restore",
         "shortDescription": "Backup add-on for the WordPress application "
                             "root directory"},
        {"id": 112, "app_id": "wp-restore", "name": "Backup Storage",
         "shortDescription": "Centralized storage repository for backups"},
    ],
    "mysql-cluster-main": [
        {"id": 115, "app_id": "db-backup",
         "name": "Database Backup/Restore",
         "shortDescription": "Backup add-on for databases"},
    ],
}

TEMPLATES = [
    {"nodeType": "php", "name": "PHP", "versions": ["8.3", "8.2", "8.1"],
     "nodeGroups": ["cp"]},
    {"nodeType": "java", "name": "Java", "versions": ["21", "17", "11"],
     "nodeGroups": ["cp"]},
    {"nodeType": "nodejs", "name": "Node.js", "versions": ["20", "18"],
     "nodeGroups": ["cp"]},
    {"nodeType": "golang", "name": "Go", "versions": ["1.22", "1.21"],
     "nodeGroups": ["cp"]},
    {"nodeType": "ruby", "name": "Ruby", "versions": ["3.3", "3.2"],
     "nodeGroups": ["cp"]},
    {"nodeType": "python", "name": "Python", "versions": ["3.12", "3.11"],
     "nodeGroups": ["cp"]},
    {"nodeType": "mysql", "name": "MySQL", "versions": ["8.0", "5.7"],
     "nodeGroups": ["db"]},
    {"nodeType": "mariadb", "name": "MariaDB", "versions": ["10.11", "10.6"],
     "nodeGroups": ["db"]},
    {"nodeType": "postgres", "name": "PostgreSQL", "versions": ["16", "15"],
     "nodeGroups": ["db"]},
    {"nodeType": "mongodb", "name": "MongoDB", "versions": ["7.0", "6.0"],
     "nodeGroups": ["db"]},
    {"nodeType": "redis", "name": "Redis", "versions": ["7.2", "7.0"],
     "nodeGroups": ["db", "cache"]},
    {"nodeType": "nginx", "name": "NGINX", "versions": ["1.25"],
     "nodeGroups": ["balancer"]},
]


#: Platform regions (``getregions``). The dict displayName exercises the
#: client's localized-displayName normalization (``{"en": ...}`` forms exist
#: on live stands).
REGIONS: list = [
    {"name": "default", "displayName": "Default"},
    {"name": "eu-1", "displayName": "Europe"},
    {"name": "us-1", "displayName": {"en": "USA"}},
]


@dataclass
class MockConfig:
    """Knobs for the mock platform (tests shrink the timings)."""

    login: str = "demo"
    password: str = "demo"
    session_ttl: float = 1800.0
    transition_seconds: float = 0.5
    domain_suffix: str = "mock.jelastic.local"
    clock: Callable[[], float] = time.monotonic


@dataclass
class Node:
    id: int
    node_type: str
    node_group: str
    display_name: str = ""
    fixed_cloudlets: int = 1
    flexible_cloudlets: int = 7
    status: str = "ok"  # "ok" | "updating" (async topology/scaling work)
    pending: Optional[tuple[float, str]] = None
    stats: dict = field(
        default_factory=lambda: {"cpu": 12.5, "ram": 34.0, "disk": 21.0}
    )
    # Docker run config (wave 2): entrypoint, run command, volume mounts.
    entrypoint: Optional[str] = None
    cmd: Optional[str] = None
    volumes: list = field(default_factory=list)

    def advance(self, now: float) -> None:
        if self.pending and now >= self.pending[0]:
            self.status = self.pending[1]
            self.pending = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "nodeType": self.node_type,
            "nodeGroup": self.node_group,
            "displayName": self.display_name or self.node_type,
            "status": self.status,
            "fixedCloudlets": self.fixed_cloudlets,
            "flexibleCloudlets": self.flexible_cloudlets,
        }


@dataclass
class Env:
    name: str
    domain: str
    region: str
    engine: Optional[str]
    display_name: str
    owner: str
    created: float
    status: str = "creating"
    # (ready_at, target_status); target "__remove__" deletes the env.
    pending: Optional[tuple[float, str]] = None
    nodes: list = field(default_factory=list)
    env_vars: dict = field(default_factory=dict)
    logs: list = field(default_factory=list)
    app: Optional[dict] = None
    vcs: Optional[dict] = None
    installations: list = field(default_factory=list)
    ssl: Optional[dict] = None
    # T13 coverage state: bound external domains, public endpoints, container
    # firewall rules, the node file tree, autoscaling triggers, scheduled
    # tasks and collaboration shares.
    ext_domains: list = field(default_factory=list)
    endpoints: list = field(default_factory=list)
    firewall_rules: list = field(default_factory=list)
    files: dict = field(default_factory=dict)
    triggers: list = field(default_factory=list)
    tasks: list = field(default_factory=list)
    shares: list = field(default_factory=list)
    # Wave 2 coverage state: custom SSL certificates, external IPs,
    # environment properties and export archives.
    ssl_certs: list = field(default_factory=list)
    ext_ips: dict = field(default_factory=dict)   # node_group -> [ip, ...]
    properties: dict = field(default_factory=dict)  # name -> {value, applied}
    exports: list = field(default_factory=list)

    def advance(self, now: float) -> None:
        if self.pending and now >= self.pending[0]:
            target = self.pending[1]
            self.pending = None
            if target == "__remove__":
                self.status = "__removed__"
            else:
                self.status = target
        for node in self.nodes:
            node.advance(now)

    @property
    def removed(self) -> bool:
        return self.status == "__removed__"

    def to_summary(self) -> dict:
        # Live shape (VHC 8.15.1): numeric status only - there is NO
        # statusName field; the client synthesizes one.
        return {
            "envName": self.name,
            "displayName": self.display_name or self.name,
            "domain": self.domain,
            "status": STATUS_CODES.get(self.status, -1),
            "region": self.region,
            "engine": self.engine,
            "created": self.created,
        }

    def to_env(self) -> dict:
        """The env object incl. mock extension fields (vars/app/installs/ssl)."""
        env = self.to_summary()
        env["envVars"] = dict(self.env_vars)
        env["app"] = dict(self.app) if self.app else None
        env["installations"] = [dict(i) for i in self.installations]
        env["ssl"] = dict(self.ssl) if self.ssl else None
        env["extDomains"] = [dict(d) for d in self.ext_domains]
        return env

    def to_node_groups(self) -> list:
        groups = []
        seen = set()
        for node in self.nodes:
            if node.node_group not in seen:
                seen.add(node.node_group)
                groups.append({"name": node.node_group,
                               "displayName": node.node_group,
                               "templateType": "NATIVE",
                               "scalingMode": "STATELESS"})
        return groups


class MockJelastic:
    """The mock platform: accounts, sessions, environments."""

    def __init__(self, config: Optional[MockConfig] = None):
        self.config = config or MockConfig()
        self.sessions: dict[str, float] = {}  # token -> expiry (clock)
        self.envs: dict[str, Env] = {}
        self._next_node_id = 1001
        self._next_entity_id = 4001  # endpoint/rule/trigger/task ids
        self._next_ip_octet = 10     # fake external IPs: 203.0.113.x
        #: Account API tokens (gettokens): metadata + the token value (the
        #: tool layer masks values; only metadata reaches the user).
        self.tokens: list = [{
            "id": 1, "name": "ci-token",
            "token": "mock-api-" + secrets.token_hex(8),
            "created": 1767225600, "expires": None,
            "scopes": ["read", "write"], "expired": False,
        }]
        #: Cloud Scripting console (marketplace/console/rest/readlog): where
        #: JPS install/update actions report their exact errors (A9).
        self.console: list = []
        #: REST method names seen by the server (for routing assertions).
        self.calls: list = []

    # -- helpers ------------------------------------------------------------

    def _now(self) -> float:
        return self.config.clock()

    def advance_all(self) -> None:
        """Apply any due transitions (also happens lazily on every call)."""
        now = self._now()
        for env in list(self.envs.values()):
            env.advance(now)
            if env.removed:
                del self.envs[env.name]

    def expire_sessions(self) -> None:
        """Test helper: force every session to be invalid."""
        self.sessions.clear()

    def _auth(self, session: Optional[str]) -> int:
        if not session:
            return SESSION_INVALID
        expiry = self.sessions.get(session)
        if expiry is None:
            return SESSION_INVALID
        if self._now() >= expiry:
            del self.sessions[session]
            return SESSION_INVALID
        return OK

    def _get_env(self, env_name: Optional[str]) -> tuple[int, Optional[Env]]:
        self.advance_all()
        env = self.envs.get(env_name or "")
        if env is None:
            return ENV_NOT_FOUND, None
        return OK, env

    def _new_node_id(self) -> int:
        self._next_node_id += 1
        return self._next_node_id

    def _new_id(self) -> int:
        self._next_entity_id += 1
        return self._next_entity_id

    @staticmethod
    def _default_files(name: str) -> dict:
        """A tiny seeded file tree so the file manager has something real."""
        return {
            "/var/www/webroot/ROOT/index.html":
                f"<html><head><title>{name}</title></head>"
                f"<body>hello from {name}</body></html>\n",
        }

    def _log(self, env: Env, message: str) -> None:
        env.logs.append(f"[{self._now():.3f}] {message}")

    def _make_nodes(self, specs: list) -> list:
        nodes = []
        for spec in specs:
            count = int(spec.get("count", 1) or 1)
            for _ in range(count):
                nodes.append(
                    Node(
                        id=self._new_node_id(),
                        node_type=str(spec.get("nodeType", "cp")),
                        node_group=str(spec.get("nodeGroup", spec.get("nodeType", "cp"))),
                        display_name=str(spec.get("displayName", "")),
                        fixed_cloudlets=int(spec.get("fixedCloudlets", 1) or 1),
                        flexible_cloudlets=int(spec.get("flexibleCloudlets", 7) or 7),
                    )
                )
        return nodes

    # -- auth ---------------------------------------------------------------

    def signin(self, login: Optional[str], password: Optional[str]):
        if login != self.config.login or password != self.config.password:
            return AUTH_FAILED, {"error": "authentication failed"}
        token = "mock-sess-" + secrets.token_hex(16)
        self.sessions[token] = self._now() + self.config.session_ttl
        return OK, {"session": token}

    def signout(self, session: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if session:
            self.sessions.pop(session, None)
        return OK, {}

    # -- environments -------------------------------------------------------

    def getenvs(self, session: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        self.advance_all()
        return OK, {"infos": [e.to_summary() for e in self.envs.values()]}

    def getenvinfo(self, session: Optional[str], env_name: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        # Live shape (VHC 8.15.1): env/nodes/nodeGroups flat at top level.
        return OK, {"env": env.to_env(),
                    "nodes": [n.to_dict() for n in env.nodes],
                    "nodeGroups": env.to_node_groups()}

    def getsumstat(self, session: Optional[str], env_name: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        # Live shape: one stats row per node plus an aggregate "sum" row
        # (lowercase "nodeid"), and appid/status on the envelope.
        stats = []
        for n in env.nodes:
            stats.append({
                "nodeid": str(n.id), "nodeGroup": n.node_group,
                "cpu": n.stats["cpu"], "mem": n.stats["ram"],
                "memTotal": 100.0, "disk": n.stats["disk"],
                "capacity": n.fixed_cloudlets + n.flexible_cloudlets,
                "cloudletsused": n.fixed_cloudlets + n.flexible_cloudlets,
                "net": {"in_ext": 0, "in_int": 0, "out_int": 0, "out_ext": 0},
                "vType": "CT",
            })
        if stats:
            stats.append({
                "nodeid": "sum",
                "cpu": sum(s["cpu"] for s in stats) / len(stats),
                "mem": sum(s["mem"] for s in stats),
                "memTotal": sum(s["memTotal"] for s in stats),
                "disk": sum(s["disk"] for s in stats),
                "capacity": sum(s["capacity"] for s in stats),
            })
        return OK, {"stats": stats, "appid": f"mock-{env.name}",
                    "status": STATUS_CODES.get(env.status, -1)}

    def createenvironment(self, session: Optional[str], env: Optional[dict],
                          nodes: Optional[list]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        env = env or {}
        name = env.get("shortdomain") or env.get("envName")
        if not name or not ENV_NAME_RE.match(str(name)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [shortdomain] for method [CreateEnv]"
            }
        name = str(name)
        self.advance_all()
        if name in self.envs:
            return DOMAIN_UNAVAILABLE, {"error": "domain not available"}
        now = self._now()
        created = Env(
            name=name,
            domain=f"{name}.{self.config.domain_suffix}",
            region=str(env.get("region", "default")),
            engine=env.get("engine"),
            display_name=str(env.get("displayName", "")),
            owner=self.config.login,
            created=now,
            status="creating",
            pending=(now + self.config.transition_seconds, "running"),
            nodes=self._make_nodes(nodes or [
                {"nodeType": "cp", "nodeGroup": "cp",
                 "fixedCloudlets": 1, "flexibleCloudlets": 7}
            ]),
            files=self._default_files(name),
        )
        for node in created.nodes:
            node.status = "updating"
            node.pending = (now + self.config.transition_seconds, "ok")
        self._log(created, f"environment {name} creation requested")
        self.envs[name] = created
        return OK, {"envName": name, "domain": created.domain,
                    "statusName": created.status}

    # -- lifecycle (fire-and-forget with async transitions) ------------------

    def _lifecycle(self, session: Optional[str], env_name: Optional[str],
                   op: str, from_states: tuple, transient: str, target: str):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        if env.status == target:
            return OK, {"envName": env.name, "statusName": env.status}  # idempotent
        if env.pending:
            if env.pending[1] == target:
                return OK, {"envName": env.name, "statusName": env.status}
            return INVALID_PARAMETER, {
                "error": f"another operation is in progress for [{env_name}]"
            }
        if env.status not in from_states:
            return INVALID_PARAMETER, {
                "error": f"method [{op}] is not allowed in status [{env.status}]"
            }
        now = self._now()
        env.status = transient
        env.pending = (now + self.config.transition_seconds, target)
        self._log(env, f"{op} requested")
        return OK, {"envName": env.name, "statusName": env.status}

    def startenv(self, session, env_name):
        return self._lifecycle(session, env_name, "StartEnv",
                               ("stopped", "sleep"), "starting", "running")

    def stopenv(self, session, env_name):
        return self._lifecycle(session, env_name, "StopEnv",
                               ("running", "sleep"), "stopping", "stopped")

    def sleepenv(self, session, env_name):
        return self._lifecycle(session, env_name, "SleepEnv",
                               ("running",), "sleeping", "sleep")

    def deleteenv(self, session, env_name, password, passphrase=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        # Verified live: deleteenv needs the typed confirmation
        # passphrase=<envName> - result 724 "Confirmation failed" without it.
        if passphrase != env_name:
            return CONFIRMATION_FAILED, {"error": "Confirmation failed"}
        # The real API rejects a missing password parameter before anything else.
        if password is None or password == "":
            return INVALID_PARAMETER, {
                "error": "invalid parameter [password] for method [DeleteEnv]"
            }
        if password != self.config.password:
            return AUTH_FAILED, {"error": "authentication failed"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            # 2212 semantics: a delete retry while deletion is running.
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        now = self._now()
        env.status = "deleting"
        env.pending = (now + self.config.transition_seconds, "__remove__")
        self._log(env, "delete requested")
        return OK, {"envName": env.name, "statusName": env.status}

    # -- topology & scaling --------------------------------------------------

    def changetopology(self, session, env_name, nodes, env=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        # Verified live: changetopology requires the env descriptor
        # {"region": "", "sslstate": false} - "invalid parameter [env]" without.
        if not isinstance(env, dict):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [env] for method [ChangeTopology]"
            }
        code, env_obj = self._get_env(env_name)
        if env_obj is None:
            return code, {"error": f"environment [{env_name}] not found"}
        env = env_obj
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        if env.status in TRANSIENT_STATES:
            return INVALID_PARAMETER, {
                "error": f"another operation is in progress for [{env_name}]"
            }
        if not nodes:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [nodes] for method [ChangeTopology]"
            }
        now = self._now()
        ready_at = now + self.config.transition_seconds
        for spec in nodes:
            group = str(spec.get("nodeGroup", spec.get("nodeType", "cp")))
            count = int(spec.get("count", 1) or 1)
            in_group = [n for n in env.nodes if n.node_group == group]
            while len(in_group) > count:
                env.nodes.remove(in_group.pop())
            while len(in_group) < count:
                node = Node(
                    id=self._new_node_id(),
                    node_type=str(spec.get("nodeType", group)),
                    node_group=group,
                    display_name=str(spec.get("displayName", "")),
                    fixed_cloudlets=int(spec.get("fixedCloudlets", 1) or 1),
                    flexible_cloudlets=int(spec.get("flexibleCloudlets", 7) or 7),
                    status="updating",
                    pending=(ready_at, "ok"),
                )
                env.nodes.append(node)
                in_group.append(node)
            for node in in_group:
                node.fixed_cloudlets = int(spec.get("fixedCloudlets",
                                                   node.fixed_cloudlets) or 1)
                node.flexible_cloudlets = int(spec.get("flexibleCloudlets",
                                                       node.flexible_cloudlets) or 7)
                node.status = "updating"
                node.pending = (ready_at, "ok")
        self._log(env, f"topology change requested ({len(nodes)} group spec(s))")
        return OK, {"envName": env.name, "nodes": [n.to_dict() for n in env.nodes]}

    def setcloudletscountbyid(self, session, env_name, node_id,
                              fixed_cloudlets, flexible_cloudlets):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        try:
            node_id = int(node_id)
            fixed = int(fixed_cloudlets)
            flexible = int(flexible_cloudlets)
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [cloudlets] for method [SetCloudletsCountById]"
            }
        node = next((n for n in env.nodes if n.id == node_id), None)
        if node is None:
            return NODE_NOT_FOUND, {"error": f"node [{node_id}] not found"}
        now = self._now()
        node.fixed_cloudlets = fixed
        node.flexible_cloudlets = flexible
        node.status = "updating"
        node.pending = (now + self.config.transition_seconds, "ok")
        self._log(env, f"node {node_id} cloudlets set to {fixed}/{flexible}")
        return OK, {"envName": env.name, "node": node.to_dict()}

    def applynodegroupdata(self, session, env_name, node_group, data=None):
        # Verified live shape: nodeGroup + data={"count","fixedCloudlets",
        # "flexibleCloudlets"}. Existing groups only (editnodegroup answers
        # 1102 for adds - use changetopology to add nodes).
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        if not isinstance(data, dict):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [data] for method [ApplyNodeGroupData]"
            }
        group = str(node_group or "")
        in_group = [n for n in env.nodes if n.node_group == group]
        if not in_group:
            return INVALID_PARAMETER, {
                "error": f"invalid parameter [nodeGroup] for method "
                         f"[ApplyNodeGroupData]"
            }
        try:
            count = int(data.get("count", len(in_group)) or len(in_group))
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [count] for method "
                         "[ApplyNodeGroupData]"
            }
        now = self._now()
        ready_at = now + self.config.transition_seconds
        while len(in_group) > count:
            env.nodes.remove(in_group.pop())
        while len(in_group) < count:
            node = Node(
                id=self._new_node_id(),
                node_type=in_group[0].node_type,
                node_group=group,
                display_name=in_group[0].display_name,
                fixed_cloudlets=int(data.get("fixedCloudlets",
                                             in_group[0].fixed_cloudlets) or 1),
                flexible_cloudlets=int(data.get("flexibleCloudlets",
                                                in_group[0].flexible_cloudlets)
                                       or 7),
                status="updating",
                pending=(ready_at, "ok"),
            )
            env.nodes.append(node)
            in_group.append(node)
        for node in in_group:
            node.fixed_cloudlets = int(data.get("fixedCloudlets",
                                                node.fixed_cloudlets) or 1)
            node.flexible_cloudlets = int(data.get("flexibleCloudlets",
                                                   node.flexible_cloudlets) or 7)
            node.status = "updating"
            node.pending = (ready_at, "ok")
        self._log(env, f"node group {group} scaled to count={count}")
        return OK, {"envName": env.name, "nodeGroup": group,
                    "nodes": [n.to_dict() for n in in_group]}

    # -- deployment ----------------------------------------------------------

    def deployarchive(self, session, env_name, context=None, fileUrl=None,
                      fileName=None, node_group=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        # Verified live shape: fileUrl + fileName (url/archive are rejected).
        if not fileUrl and not fileName:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [fileUrl] for method [DeployApp]"
            }
        if env.status != "running":
            return INVALID_PARAMETER, {
                "error": f"environment [{env_name}] is not running"
            }
        context = context or "ROOT"
        env.app = {
            "context": context,
            "fileUrl": fileUrl,
            "fileName": fileName,
            "nodeGroup": node_group,
            "deployedAt": self._now(),
        }
        self._log(env, f"deployed {fileUrl or fileName} to context {context}")
        return OK, {"domain": env.domain, "context": context}

    # -- VCS deployment (environment/deployment/rest/*) ---------------------
    # addrepo + deploy + update: the deploy-anything wizard's git path
    # (update = fetch recent changes and redeploy).

    def _vcs_ready(self, session, env_name, op):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}, None
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}, None
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"}, None
        if env.status != "running":
            return INVALID_PARAMETER, {
                "error": f"environment [{env_name}] is not running"}, None
        if not env.vcs and op != "addrepo":
            return INVALID_PARAMETER, {
                "error": f"no VCS project registered for [{env_name}]"}, None
        return OK, {}, env

    def addrepo(self, session, env_name, context=None, url=None, branch=None,
                **_ignored):
        code, err, env = self._vcs_ready(session, env_name, "addrepo")
        if env is None:
            return code, err
        if not url:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [url] for method [AddRepo]"}
        context = context or "ROOT"
        env.vcs = {"url": str(url), "branch": branch or None,
                   "context": context, "addedAt": self._now()}
        self._log(env, f"VCS repo {url} registered on context {context}")
        return OK, {"envName": env.name, "context": context, "url": str(url),
                    "branch": branch or None}

    def vcsdeploy(self, session, env_name, context=None, **_ignored):
        code, err, env = self._vcs_ready(session, env_name, "deploy")
        if env is None:
            return code, err
        context = context or "ROOT"
        env.app = {"context": context, "fileUrl": (env.vcs or {}).get("url"),
                   "fileName": None, "nodeGroup": "cp",
                   "deployedAt": self._now()}
        self._log(env, f"deployed VCS project to context {context}")
        return OK, {"envName": env.name, "context": context,
                    "domain": env.domain}

    def vcsupdate(self, session, env_name, context=None, **_ignored):
        code, err, env = self._vcs_ready(session, env_name, "update")
        if env is None:
            return code, err
        context = context or "ROOT"
        self._log(env, f"fetched recent VCS changes for context {context}")
        return OK, {"envName": env.name, "context": context,
                    "changes": 0, "domain": env.domain}

    def _console_line(self, line: str) -> None:
        """Record one Cloud Scripting console line (JPS action log)."""
        self.console.append(line)

    def install_jps(self, session, jps, env_name=None, settings=None,
                    skip_node_emails=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not jps or not str(jps).strip():
            self._console_line(
                "[error] [install] invalid parameter [jps] for method [Install]")
            return INVALID_PARAMETER, {
                "error": "invalid parameter [jps] for method [Install]"
            }
        jps = str(jps)
        # Faithful pitfall: non-ASCII or tab indentation breaks manifest parsing.
        if not jps.startswith(("http://", "https://")):
            if any(ord(c) > 127 for c in jps) or "\t" in jps:
                self._console_line(
                    "[error] [install] JPS manifest corrupted / not parsed")
                return MANIFEST_CORRUPTED, {
                    "error": "JPS manifest corrupted / not parsed"
                }
        if settings is not None:
            import json

            try:
                json.loads(settings) if isinstance(settings, str) else settings
            except ValueError:
                self._console_line(
                    "[error] [install] invalid parameter [settings] for "
                    "method [Install]")
                return INVALID_PARAMETER, {
                    "error": "invalid parameter [settings] for method [Install]"
                }
        code, env = self._get_env(env_name)
        if env is None:
            self._console_line(f"[error] [install] environment [{env_name}] "
                               f"not found")
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            self._console_line(f"[error] [install] environment [{env_name}] "
                               f"is being deleted")
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        record = {
            "id": len(env.installations) + 1,
            "jps": jps if jps.startswith(("http://", "https://")) else "<inline>",
            "settings": settings,
            "skipNodeEmails": bool(skip_node_emails),
        }
        env.installations.append(record)
        self._log(env, f"JPS install #{record['id']} completed")
        self._console_line(f"[info] [install] JPS install #{record['id']} "
                           f"completed")
        return OK, {
            "successText": "Application installed successfully",
            "response": {"domain": env.domain, "responses": []},
        }

    def jps_update(self, session, jps, env_name=None):
        """``type:update`` manifest applied to an existing environment."""
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not jps or not str(jps).strip():
            self._console_line(
                "[error] [update] invalid parameter [jps] for method [Update]")
            return INVALID_PARAMETER, {
                "error": "invalid parameter [jps] for method [Update]"
            }
        jps = str(jps)
        if not jps.startswith(("http://", "https://")):
            if any(ord(c) > 127 for c in jps) or "\t" in jps:
                self._console_line(
                    "[error] [update] JPS manifest corrupted / not parsed")
                return MANIFEST_CORRUPTED, {
                    "error": "JPS manifest corrupted / not parsed"
                }
        code, env = self._get_env(env_name)
        if env is None:
            self._console_line(f"[error] [update] environment [{env_name}] "
                               f"not found")
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            self._console_line(f"[error] [update] environment [{env_name}] "
                               f"is being deleted")
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        record = {
            "id": len(env.installations) + 1,
            "jps": jps if jps.startswith(("http://", "https://")) else "<inline>",
            "action": "update",
        }
        env.installations.append(record)
        self._log(env, f"JPS update #{record['id']} completed")
        self._console_line(f"[info] [update] JPS update #{record['id']} "
                           f"completed")
        return OK, {"successText": "Application updated successfully"}

    def console_readlog(self, session):
        """Cloud Scripting console (live-ish shape: {linescount, body})."""
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        lines = self.console[-200:]
        return OK, {"linescount": len(lines), "body": "\n".join(lines)}

    def getregions(self, session):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        return OK, {"array": [dict(r) for r in REGIONS]}

    def checkmigrationpossibility(self, session, env_name=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.pending is not None:
            return OK, {
                "possible": False,
                "reason": "another operation is in progress for this "
                          "environment",
            }
        return OK, {"possible": True}

    def migrate(self, session, env_name=None, region=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        known = [r["name"] for r in REGIONS]
        if region not in known:
            return INVALID_PARAMETER, {
                "error": f"invalid parameter [region] for method [Migrate]"
            }
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        env.region = str(region)
        self._log(env, f"migrated to region [{region}]")
        return OK, {"response": {"envName": env.name, "region": env.region}}

    # -- logs (live shapes: getlogs listing, readlog content, getlogslist) ---

    def _log_files(self, env: "Env") -> list:
        return [
            {"path": f"/var/log/{env.name}.log", "name": f"{env.name}.log",
             "size": sum(len(line) for line in env.logs), "isExported": False,
             "permission": "rwd", "lastModified": "", "isdir": False,
             "fileType": "-"},
            {"path": "/var/log/cron", "name": "cron", "size": 200,
             "isExported": False, "permission": "rwd", "lastModified": "",
             "isdir": False, "fileType": "-"},
        ]

    def _log_lines(self, env: "Env", path: str) -> Optional[list]:
        if path == f"/var/log/{env.name}.log":
            return list(env.logs)
        if path == "/var/log/cron":
            return ["(CRON) STARTUP (1.5.7)",
                    "(CRON) INFO (running with inotify support)"]
        return None

    def _node_for_logs(self, env: "Env", node_id):
        if node_id in (None, ""):
            return None, (INVALID_PARAMETER, {
                "error": "Parameter 'nodeid' is required."})
        try:
            node_id = int(node_id)
        except (TypeError, ValueError):
            return None, (INVALID_PARAMETER, {
                "error": "Parameter 'nodeid' is required."})
        node = next((n for n in env.nodes if n.id == node_id), None)
        if node is None:
            return None, (NODE_NOT_FOUND, {"error": f"node [{node_id}] not found"})
        return node, None

    def getlogs(self, session, env_name, node_id=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        _, error = self._node_for_logs(env, node_id)
        if error:
            return error
        # Live shape: keyword groups, each with its file entries.
        files = self._log_files(env)
        return OK, {"keywords": [{"keyword": name, "path": "/var/log",
                                  "sourceNodeId": 0, "permission": "",
                                  "files": [f]} for name, f in
                                 ((f["name"], f) for f in files)]}

    def readlog(self, session, env_name, node_id=None, path=None, line=None,
                **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        _, error = self._node_for_logs(env, node_id)
        if error:
            return error
        if not path:
            return INVALID_PARAMETER, {
                "error": "Parameter 'path' is required."}
        lines = self._log_lines(env, str(path))
        if lines is None:
            return INVALID_PARAMETER, {
                "error": f"invalid parameter [path] for method [ReadLog]"}
        try:
            take = int(line) if line not in (None, "") else len(lines)
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [line] for method [ReadLog]"}
        lines = lines[:max(0, take)]
        body = "".join(f"{l}\n" for l in lines)
        return OK, {"linescount": len(lines), "body": body}

    def getlogslist(self, session, env_name, node_id=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        _, error = self._node_for_logs(env, node_id)
        if error:
            return error
        # Live shape: directory entries and file groups with items.
        items = [{"path": f["path"], "size": f["size"], "name": f["name"],
                  "permission": f["permission"], "type": "FILE"}
                 for f in self._log_files(env)]
        return OK, {"array": [{"path": "/var/log", "name": "app",
                               "permission": "", "type": "GROUP",
                               "items": items}]}

    # -- container environment variables (live shapes) ----------------------

    def getcontainerenvvars(self, session, env_name, node_id=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if node_id not in (None, ""):
            _, error = self._node_for_logs(env, node_id)
            if error:
                return error
        return OK, {"object": dict(env.env_vars)}

    def getcontainerenvvarsbygroup(self, session, env_name, node_group=None,
                                   **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"object": dict(env.env_vars)}

    def setcontainerenvvarsbygroup(self, session, env_name, node_group=None,
                                   data=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        # Verified live shape: form data={"vars": {...}}.
        variables = data.get("vars") if isinstance(data, dict) else None
        if not isinstance(variables, dict):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [data] for method "
                         "[SetContainerEnvVarsByGroup]"}
        env.env_vars = {str(k): str(v) for k, v in variables.items()}
        self._log(env, f"environment variables replaced "
                       f"({len(env.env_vars)} keys)")
        return OK, {"object": dict(env.env_vars)}

    def addcontainerenvvars(self, session, env_name, node_group=None,
                            vars=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        # Verified live shape: vars={"K":"V"}.
        if not isinstance(vars, dict) or not vars:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [vars] for method "
                         "[AddContainerEnvVars]"}
        env.env_vars.update({str(k): "" if v is None else str(v)
                             for k, v in vars.items()})
        return OK, {"object": dict(env.env_vars)}

    def removecontainerenvvars(self, session, env_name, name=None,
                               node_group=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if not name or name not in env.env_vars:
            return INVALID_PARAMETER, {
                "error": f"variable [{name}] not found"
            }
        del env.env_vars[str(name)]
        return OK, {"object": dict(env.env_vars)}

    # -- catalogs, quotas, SSL ----------------------------------------------

    # -- marketplace (live VHC 8.15.1 shapes) -------------------------------

    @staticmethod
    def _mp_row(app: dict, *, installed: bool = False) -> dict:
        """Catalog row as getlist returns it (manifest excluded)."""
        row = {k: v for k, v in app.items() if k != "jps"}
        row["isInstalled"] = installed
        return row

    @staticmethod
    def _mp_find(app_key: Optional[str]) -> Optional[dict]:
        """Look a package up by its app_id STRING (live rejects numeric ids)."""
        for app in MARKETPLACE_APPS:
            if app["app_id"] == app_key:
                return app
        return None

    def _installed_app_ids(self) -> set:
        installed = set()
        for env in self.envs.values():
            for rec in env.installations:
                if rec.get("appUniqueName"):
                    installed.add(rec.get("app_id"))
        return installed

    def getcategories(self, session: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        # Live shape: "objects" with slug names and localized titles.
        return OK, {"objects": [dict(c) for c in MARKETPLACE_CATEGORIES]}

    def getapplist(self, session: Optional[str], category: Optional[str] = None,
                   search: Optional[str] = None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        # Live behavior (verified): search/category are IGNORED - the full
        # catalog comes back on every request. Filtering is the client's job.
        installed = self._installed_app_ids()
        apps = [self._mp_row(a, installed=a["app_id"] in installed)
                for a in MARKETPLACE_APPS]
        return OK, {"apps": apps, "total": len(apps)}

    def getappinfo(self, session: Optional[str], app_id: Optional[str] = None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        app = self._mp_find(app_id)
        if app is None:
            # Live exact shape: 11000 "Application [x] not found".
            return APP_NOT_FOUND, {
                "error": f"Application [{app_id}] not found",
                "methodName": "eval", "source": "marketplace",
            }
        detail = self._mp_row(app, installed=app["app_id"] in
                              self._installed_app_ids())
        detail["jps"] = json.loads(json.dumps(app.get("jps") or {}))
        detail["description"] = app.get("shortDescription", "")
        return OK, {"app": detail, "settings": {}}

    def getaddonlist(self, session: Optional[str], app_id: Optional[str] = None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if self._mp_find(app_id) is None:
            return APP_NOT_FOUND, {
                "error": f"Application [{app_id}] not found",
                "methodName": "eval", "source": "marketplace",
            }
        return OK, {"addons": [dict(a)
                               for a in MARKETPLACE_ADDONS.get(app_id or "",
                                                               [])]}

    def installapp(self, session: Optional[str], app_id: Optional[str] = None,
                   env_name: Optional[str] = None,
                   settings: Optional[Any] = None):
        """Marketplace install (AppService.Install): id=<app_id> + envName.

        The install CREATES a new environment (WordPress-style packages), so
        an occupied name answers like createenvironment.
        """
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        app = self._mp_find(app_id)
        if app is None:
            return APP_NOT_FOUND, {
                "error": f"Application [{app_id}] not found",
                "methodName": "eval", "source": "marketplace",
            }
        if not env_name:
            # Live exact error (verified): missing envName.
            return INVALID_PARAMETER, {
                "error": "invalid parameter, param [env.shortdomain] is "
                         "required for method [Install]"
            }
        if not ENV_NAME_RE.match(str(env_name)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [env.shortdomain] for method "
                         "[Install]"
            }
        if settings is not None:
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings)
                except ValueError:
                    return INVALID_PARAMETER, {
                        "error": "invalid parameter [settings] for method "
                                 "[Install]"
                    }
            if not isinstance(settings, dict):
                return INVALID_PARAMETER, {
                    "error": "invalid parameter [settings] for method [Install]"
                }
        self.advance_all()
        code, created = self.createenvironment(
            session, {"shortdomain": str(env_name)}, None)
        if code != OK:
            return code, created
        env = self.envs[str(env_name)]
        record = {
            "id": len(env.installations) + 1,
            "appUniqueName": f"{app['app_id']}@{env.name}",
            "app_id": app["app_id"],
            "name": app["name"],
            "envName": env.name,
            "installedOn": self._now(),
            "status": "success",
            "settings": dict(settings or {}),
        }
        env.installations.append(record)
        self._log(env, f"marketplace app [{app['app_id']}] installed")
        return OK, {
            "successText": f"Application [{app['name']}] has been "
                           f"successfully installed",
            "response": {"domain": env.domain,
                         "appUniqueName": record["appUniqueName"],
                         "responses": []},
        }

    def installation_getlist(self, session: Optional[str],
                             env_name: Optional[str] = None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        rows = [dict(r) for r in env.installations if r.get("appUniqueName")]
        return OK, {"installations": rows}

    def installation_uninstall(self, session: Optional[str],
                               app_unique_name: Optional[str] = None,
                               env_name: Optional[str] = None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not app_unique_name:
            # Live exact error (verified).
            return INVALID_PARAMETER, {
                "error": "invalid parameter [appUniqueName] for method "
                         "[Uninstall] in service [InstallationService]"
            }
        self.advance_all()
        targets = ([self.envs[env_name]] if env_name in self.envs
                   else list(self.envs.values()))
        for env in targets:
            for rec in list(env.installations):
                if (rec.get("appUniqueName") == app_unique_name
                        or str(rec.get("id")) == str(app_unique_name)):
                    env.installations.remove(rec)
                    self._log(env, f"marketplace app [{rec.get('app_id')}] "
                                   f"uninstalled")
                    return OK, {"appUniqueName": app_unique_name,
                                "uninstalled": rec.get("name")}
        # Live exact shape: 11033 "application is not installed!".
        return APP_NOT_INSTALLED, {"error": "application is not installed!"}

    def gettemplates(self, session: Optional[str],
                     node_group: Optional[str] = None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        templates = [dict(t) for t in TEMPLATES]
        if node_group:
            templates = [t for t in templates
                         if node_group in t.get("nodeGroups", [])]
        return OK, {"templates": templates}

    def getquotas(self, session: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        self.advance_all()
        envs = [e for e in self.envs.values() if not e.removed]
        node_count = sum(len(e.nodes) for e in envs)
        cloudlets = sum(
            n.fixed_cloudlets + n.flexible_cloudlets
            for e in envs for n in e.nodes)
        return OK, {"quotas": {
            "environments": {"usage": len(envs), "limit": 10},
            "nodes": {"usage": node_count, "limit": 50},
            "cloudlets": {"usage": cloudlets, "limit": 400},
        }}

    def bindssl(self, session: Optional[str], env_name: Optional[str],
                ext_domain: Optional[str]):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not ext_domain or not DOMAIN_RE.match(str(ext_domain)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [extDomain] for method [BindSsl]"
            }
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"
            }
        if env.status in TRANSIENT_STATES:
            return INVALID_PARAMETER, {
                "error": f"another operation is in progress for [{env_name}]"
            }
        if env.status != "running":
            return INVALID_PARAMETER, {
                "error": f"environment [{env_name}] is not running"
            }
        env.ssl = {
            "extDomain": str(ext_domain),
            "issuer": "Let's Encrypt",
            "issuedAt": self._now(),
        }
        self._log(env, f"Let's Encrypt SSL issued for {ext_domain}")
        return OK, {"envName": env.name, "extDomain": str(ext_domain),
                    "issuer": "Let's Encrypt", "status": "issued"}

    # -- domains (environment/binder/rest/*) --------------------------------

    def bindextdomain(self, session, env_name=None, ext_domain=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not ext_domain or not DOMAIN_RE.match(str(ext_domain)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [extDomain] for method "
                         "[BindExtDomain]"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        domain = str(ext_domain)
        for other in self.envs.values():
            if other is not env and any(d["extDomain"] == domain
                                       for d in other.ext_domains):
                return DOMAIN_UNAVAILABLE, {"error": "domain not available"}
        if not any(d["extDomain"] == domain for d in env.ext_domains):
            env.ext_domains.append({"extDomain": domain,
                                    "boundAt": self._now()})
        self._log(env, f"external domain {domain} bound")
        return OK, {"envName": env.name, "extDomain": domain}

    def removeextdomain(self, session, env_name=None, ext_domain=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        entry = next((d for d in env.ext_domains
                      if d["extDomain"] == str(ext_domain)), None)
        if entry is None:
            return INVALID_PARAMETER, {
                "error": f"external domain [{ext_domain}] is not bound to "
                         f"[{env_name}]"}
        env.ext_domains.remove(entry)
        self._log(env, f"external domain {ext_domain} unbound")
        return OK, {"envName": env.name, "extDomain": str(ext_domain)}

    # -- clone / restart (environment/control/rest/*) -----------------------

    def cloneenv(self, session, src_env_name=None, dst_env_name=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not dst_env_name or not ENV_NAME_RE.match(str(dst_env_name)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [dstEnvName] for method [CloneEnv]"}
        code, src = self._get_env(src_env_name)
        if src is None:
            return code, {"error": f"environment [{src_env_name}] not found"}
        if src.status == "deleting" or src.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{src_env_name}] is being deleted"}
        self.advance_all()
        dst_name = str(dst_env_name)
        if dst_name in self.envs:
            return DOMAIN_UNAVAILABLE, {"error": "domain not available"}
        now = self._now()
        ready_at = now + self.config.transition_seconds
        clone = Env(
            name=dst_name,
            domain=f"{dst_name}.{self.config.domain_suffix}",
            region=src.region, engine=src.engine,
            display_name=src.display_name, owner=self.config.login,
            created=now, status="creating", pending=(ready_at, "running"),
            nodes=[], env_vars=dict(src.env_vars), files=dict(src.files),
            app=dict(src.app) if src.app else None,
        )
        for node in src.nodes:
            clone.nodes.append(Node(
                id=self._new_node_id(), node_type=node.node_type,
                node_group=node.node_group, display_name=node.display_name,
                fixed_cloudlets=node.fixed_cloudlets,
                flexible_cloudlets=node.flexible_cloudlets,
                status="updating", pending=(ready_at, "ok")))
        clone.triggers = [{**t, "id": self._new_id()} for t in src.triggers]
        clone.tasks = [{**t, "id": self._new_id()} for t in src.tasks]
        self._log(clone, f"cloned from [{src.name}]")
        self.envs[dst_name] = clone
        return OK, {"envName": dst_name, "domain": clone.domain,
                    "statusName": clone.status}

    def restartnodes(self, session, env_name=None, node_group=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"}
        if env.status != "running":
            return INVALID_PARAMETER, {
                "error": f"method [RestartNodes] is not allowed in status "
                         f"[{env.status}]"}
        targets = [n for n in env.nodes
                   if node_group in (None, "")
                   or n.node_group == str(node_group)]
        if not targets:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [nodeGroup] for method "
                         "[RestartNodes]"}
        now = self._now()
        for node in targets:
            node.status = "updating"
            node.pending = (now + self.config.transition_seconds, "ok")
        self._log(env, f"restart requested for {len(targets)} node(s)")
        return OK, {"envName": env.name,
                    "nodes": [n.to_dict() for n in targets]}

    def restartnodebyid(self, session, env_name=None, node_id=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if env.status == "deleting" or env.removed:
            return DELETE_IN_PROGRESS, {
                "error": f"environment [{env_name}] is being deleted"}
        if env.status != "running":
            return INVALID_PARAMETER, {
                "error": f"method [RestartNodeById] is not allowed in status "
                         f"[{env.status}]"}
        try:
            node_id = int(node_id)
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [nodeId] for method "
                         "[RestartNodeById]"}
        node = next((n for n in env.nodes if n.id == node_id), None)
        if node is None:
            return NODE_NOT_FOUND, {"error": f"node [{node_id}] not found"}
        now = self._now()
        node.status = "updating"
        node.pending = (now + self.config.transition_seconds, "ok")
        self._log(env, f"restart requested for node {node_id}")
        return OK, {"envName": env.name, "node": node.to_dict()}

    # -- ports & endpoints (environment/control/rest/*) ---------------------

    def getendpoints(self, session, env_name=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"array": [dict(e) for e in env.endpoints]}

    def addendpoint(self, session, env_name=None, node_id=None, name=None,
                    private_port=None, protocol=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        node, error = self._node_for_logs(env, node_id)
        if error:
            return error
        protocol = str(protocol or "").upper()
        if protocol not in ("TCP", "UDP"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [protocol] for method [AddEndpoint]"}
        try:
            port = int(private_port)
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [privatePort] for method "
                         "[AddEndpoint]"}
        if not name:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [name] for method [AddEndpoint]"}
        clash = next((e for e in env.endpoints
                      if e["nodeId"] == node.id
                      and e["privatePort"] == port
                      and e["protocol"] == protocol), None)
        if clash is not None:
            return PORT_CONFLICT, {
                "error": f"endpoint port conflict: [{protocol}/{port}] is "
                         f"already exposed on node [{node.id}]"}
        endpoint = {"id": self._new_id(), "name": str(name)[:64],
                    "nodeId": node.id, "protocol": protocol,
                    "privatePort": port,
                    "publicPort": 10000 + (self._next_entity_id % 20000),
                    "createdAt": self._now()}
        env.endpoints.append(endpoint)
        self._log(env, f"endpoint {protocol}/{port} opened on node {node.id}")
        return OK, {"endpoint": dict(endpoint)}

    def removeendpoint(self, session, env_name=None, id=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        try:
            endpoint_id = int(id)
        except (TypeError, ValueError):
            endpoint_id = 0
        entry = next((e for e in env.endpoints if e["id"] == endpoint_id), None)
        if entry is None:
            return INVALID_PARAMETER, {
                "error": f"endpoint [{id}] not found"}
        env.endpoints.remove(entry)
        self._log(env, f"endpoint {entry['protocol']}/"
                       f"{entry['privatePort']} closed")
        return OK, {"envName": env.name, "id": endpoint_id}

    # -- container firewall (environment/security/rest/*) -------------------

    def getrules(self, session, env_name=None, node_id=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        rules = env.firewall_rules
        if node_id not in (None, ""):
            node, error = self._node_for_logs(env, node_id)
            if error:
                return error
            rules = [r for r in rules if r["nodeId"] == node.id]
        return OK, {"array": [dict(r) for r in rules]}

    def addrule(self, session, env_name=None, node_id=None, protocol=None,
                ports=None, src=None, action=None, priority=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        node, error = self._node_for_logs(env, node_id)
        if error:
            return error
        protocol = str(protocol or "").upper()
        if protocol not in ("TCP", "UDP"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [protocol] for method [AddRule]"}
        action = str(action or "").upper()
        if action not in ("ACCEPT", "DROP"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [action] for method [AddRule]"}
        if not _valid_ports(ports):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [ports] for method [AddRule]"}
        if not _valid_subnet(src):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [src] for method [AddRule]"}
        duplicate = any(r["nodeId"] == node.id and r["protocol"] == protocol
                        and r["ports"] == str(ports) and r["src"] == str(src)
                        and r["action"] == action
                        for r in env.firewall_rules)
        if duplicate:
            return INVALID_PARAMETER, {
                "error": "duplicate firewall rule"}
        try:
            priority = int(priority if priority not in (None, "") else 1)
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [priority] for method [AddRule]"}
        rule = {"id": self._new_id(), "nodeId": node.id, "protocol": protocol,
                "ports": str(ports), "src": str(src), "action": action,
                "priority": priority, "enabled": True}
        env.firewall_rules.append(rule)
        self._log(env, f"firewall rule {action} {protocol}/{ports} from {src} "
                       f"added on node {node.id}")
        return OK, {"rule": dict(rule)}

    def removerule(self, session, env_name=None, id=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        try:
            rule_id = int(id)
        except (TypeError, ValueError):
            rule_id = 0
        rule = next((r for r in env.firewall_rules if r["id"] == rule_id), None)
        if rule is None:
            return INVALID_PARAMETER, {
                "error": f"firewall rule [{id}] not found"}
        env.firewall_rules.remove(rule)
        self._log(env, f"firewall rule [{rule_id}] removed from node "
                       f"{rule['nodeId']}")
        return OK, {"envName": env.name, "id": rule_id}

    # -- file manager (environment/file/rest/*) -----------------------------

    def _file_gate(self, session, env_name, node_id):
        code = self._auth(session)
        if code != OK:
            return None, (code, {"error": "session expired or invalid"})
        code, env = self._get_env(env_name)
        if env is None:
            return None, (code, {"error": f"environment [{env_name}] not found"})
        node, error = self._node_for_logs(env, node_id)
        if error:
            return None, error
        return (env, node), None

    @staticmethod
    def _safe_path(path):
        """Absolute normalized path only - traversal is refused outright."""
        path = str(path or "")
        if (not path.startswith("/") or "\x00" in path or "//" in path
                or any(seg == ".." for seg in path.split("/"))):
            return None
        return path

    @staticmethod
    def _fs_dirs(env) -> set:
        dirs = {"/"}
        for path in env.files:
            parts = path.strip("/").split("/")[:-1]
            for i in range(len(parts)):
                dirs.add("/" + "/".join(parts[:i + 1]))
        return dirs

    @staticmethod
    def _fs_children(env, path) -> list:
        prefix = "/" if path == "/" else path.rstrip("/") + "/"
        entries = []
        seen_dirs = set()
        for file_path, content in sorted(env.files.items()):
            if not file_path.startswith(prefix):
                continue
            rest = file_path[len(prefix):]
            if "/" in rest:
                name = rest.split("/", 1)[0]
                if name not in seen_dirs:
                    seen_dirs.add(name)
                    entries.append({"name": name, "path": prefix + name,
                                    "size": 0, "type": "DIR",
                                    "lastModified": "", "permission": "rwd"})
            else:
                entries.append({"name": rest, "path": file_path,
                                "size": len(content.encode("utf-8")),
                                "type": "FILE", "lastModified": "",
                                "permission": "rwd"})
        return entries

    def getlist(self, session, env_name=None, node_id=None, path=None):
        gate, error = self._file_gate(session, env_name, node_id)
        if gate is None:
            return error
        env, _node = gate
        path = self._safe_path(path)
        if path is None:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [path] for method [GetList]"}
        if path not in self._fs_dirs(env):
            return INVALID_PARAMETER, {
                "error": f"path [{path}] not found"}
        return OK, {"array": self._fs_children(env, path)}

    def read(self, session, env_name=None, node_id=None, path=None):
        gate, error = self._file_gate(session, env_name, node_id)
        if gate is None:
            return error
        env, _node = gate
        path = self._safe_path(path)
        if path is None:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [path] for method [Read]"}
        content = env.files.get(path)
        if content is None:
            return INVALID_PARAMETER, {
                "error": f"file [{path}] not found"}
        return OK, {"path": path, "size": len(content.encode("utf-8")),
                    "body": content}

    def _store_file(self, session, env_name, node_id, path, body, op):
        gate, error = self._file_gate(session, env_name, node_id)
        if gate is None:
            return error
        env, _node = gate
        path = self._safe_path(path)
        if path is None:
            return INVALID_PARAMETER, {
                "error": f"invalid parameter [path] for method [{op}]"}
        if not isinstance(body, str):
            return INVALID_PARAMETER, {
                "error": f"invalid parameter [body] for method [{op}]"}
        parent = "/" if "/" not in path[1:] else path.rsplit("/", 1)[0]
        if parent not in self._fs_dirs(env):
            return INVALID_PARAMETER, {
                "error": f"directory [{parent}] not found"}
        env.files[path] = body
        self._log(env, f"file {path} written ({len(body)} chars)")
        return OK, {"path": path, "size": len(body.encode("utf-8"))}

    def upload(self, session, env_name=None, node_id=None, path=None,
               body=None):
        return self._store_file(session, env_name, node_id, path, body,
                               "Upload")

    def write(self, session, env_name=None, node_id=None, path=None,
              body=None):
        return self._store_file(session, env_name, node_id, path, body,
                               "Write")

    def replaceinbody(self, session, env_name=None, node_id=None, path=None,
                      search=None, replace=None):
        gate, error = self._file_gate(session, env_name, node_id)
        if gate is None:
            return error
        env, _node = gate
        path = self._safe_path(path)
        if path is None:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [path] for method [ReplaceInBody]"}
        content = env.files.get(path)
        if content is None:
            return INVALID_PARAMETER, {
                "error": f"file [{path}] not found"}
        if not isinstance(search, str) or not search:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [search] for method "
                         "[ReplaceInBody]"}
        if search not in content:
            return INVALID_PARAMETER, {
                "error": f"nothing to replace in [{path}]"}
        replacement = "" if replace is None else str(replace)
        count = content.count(search)
        env.files[path] = content.replace(search, replacement)
        self._log(env, f"file {path}: {count} replacement(s)")
        return OK, {"path": path, "replacements": count,
                    "size": len(env.files[path].encode("utf-8"))}

    # -- autoscaling triggers (environment/trigger/rest/*) ------------------

    TRIGGER_TYPES = ("CPU", "RAM", "DISK", "NET", "REQUESTS")

    def gettriggers(self, session, env_name=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"array": [dict(t) for t in env.triggers]}

    def addtrigger(self, session, env_name=None, node_group=None, type=None,
                   condition=None, value=None, period=None, amount=None,
                   action=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        group = str(node_group or "")
        if not any(n.node_group == group for n in env.nodes):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [nodeGroup] for method "
                         "[AddTrigger]"}
        trigger_type = str(type or "").upper()
        if trigger_type not in self.TRIGGER_TYPES:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [type] for method [AddTrigger]"}
        if str(condition or "") not in ("<", ">"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [condition] for method "
                         "[AddTrigger]"}
        action = str(action or "").upper()
        if action not in ("ADD", "REMOVE"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [action] for method [AddTrigger]"}
        try:
            value = float(value)
            period = int(period)
            amount = int(amount)
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [value] for method [AddTrigger]"}
        if not 0 <= value <= 100 or not 1 <= period <= 1440 \
                or not 1 <= amount <= 10:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [value] for method [AddTrigger]"}
        trigger = {"id": self._new_id(), "nodeGroup": group,
                   "type": trigger_type, "condition": str(condition),
                   "value": value, "period": period, "amount": amount,
                   "action": action, "enabled": True}
        env.triggers.append(trigger)
        self._log(env, f"autoscaling trigger added: {trigger_type} "
                       f"{condition} {value} -> {action} {amount}")
        return OK, {"trigger": dict(trigger)}

    def deletetrigger(self, session, env_name=None, id=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        try:
            trigger_id = int(id)
        except (TypeError, ValueError):
            trigger_id = 0
        trigger = next((t for t in env.triggers if t["id"] == trigger_id), None)
        if trigger is None:
            return INVALID_PARAMETER, {
                "error": f"trigger [{id}] not found"}
        env.triggers.remove(trigger)
        self._log(env, f"autoscaling trigger [{trigger_id}] removed")
        return OK, {"envName": env.name, "id": trigger_id}

    # -- task scheduler (utils/scheduler/rest/*) ----------------------------

    def gettasks(self, session, env_name=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"array": [dict(t) for t in env.tasks]}

    def createenvtask(self, session, env_name=None, cron=None, command=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if not _valid_cron(cron):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [cron] for method [CreateEnvTask]"}
        if not command or not str(command).strip() or len(str(command)) > 256:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [command] for method "
                         "[CreateEnvTask]"}
        task = {"id": self._new_id(), "cron": str(cron),
                "command": str(command), "nodeId": None,
                "createdAt": self._now()}
        env.tasks.append(task)
        self._log(env, f"scheduled task [{task['id']}] created: {cron} "
                       f"{command}")
        return OK, {"task": dict(task)}

    def deletetasks(self, session, env_name=None, ids=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if isinstance(ids, str):
            try:
                ids = json.loads(ids)
            except ValueError:
                ids = None
        if not isinstance(ids, list) or not ids:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [ids] for method [DeleteTasks]"}
        wanted = []
        for raw in ids:
            try:
                wanted.append(int(raw))
            except (TypeError, ValueError):
                return INVALID_PARAMETER, {
                    "error": "invalid parameter [ids] for method "
                             "[DeleteTasks]"}
        missing = next((i for i in wanted
                        if not any(t["id"] == i for t in env.tasks)), None)
        if missing is not None:
            return INVALID_PARAMETER, {"error": f"task [{missing}] not found"}
        env.tasks = [t for t in env.tasks if t["id"] not in set(wanted)]
        self._log(env, f"scheduled task(s) removed: {wanted}")
        return OK, {"envName": env.name, "removed": wanted}

    # -- collaboration (users/collaboration/rest/*) -------------------------

    def invitemember(self, session, env_name=None, email=None, role=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if not email or not EMAIL_RE.match(str(email)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [email] for method [InviteMember]"}
        role = str(role or "").lower()
        if role not in ("admin", "user", "viewer"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [role] for method [InviteMember]"}
        if any(s["email"] == str(email) for s in env.shares):
            return INVALID_PARAMETER, {
                "error": f"[{email}] is already a member of [{env_name}]"}
        member = {"email": str(email), "role": role, "status": "invited",
                  "invitedAt": self._now()}
        env.shares.append(member)
        self._log(env, f"environment shared with [{email}] as [{role}]")
        return OK, {"member": dict(member)}

    def getmembers(self, session, env_name=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"array": [dict(s) for s in env.shares]}

    # -- billing history (billing/account/rest/*) ---------------------------

    def getextendedaccountbillinghistorybyperiod(self, session,
                                                 start_time=None,
                                                 end_time=None):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        for raw, name in ((start_time, "starttime"), (end_time, "endtime")):
            if raw in (None, ""):
                return INVALID_PARAMETER, {
                    "error": f"invalid parameter [{name}] for method "
                             f"[GetExtendedAccountBillingHistoryByPeriod] "
                             f"in service [AccountService]"}
            if not BILLING_TIME_RE.match(str(raw)):
                return INVALID_PARAMETER, {
                    "error": f"invalid parameter [{name}] for method "
                             f"[GetExtendedAccountBillingHistoryByPeriod]"}
        self.advance_all()
        rows = []
        total = 0.0
        for env in self.envs.values():
            if env.removed:
                continue
            cloudlets = sum(n.fixed_cloudlets + n.flexible_cloudlets
                            for n in env.nodes)
            cost = round(cloudlets * 0.02 * 24, 2)
            total = round(total + cost, 2)
            rows.append({"date": "2026-01-01", "envName": env.name,
                         "nodes": len(env.nodes), "cloudlets": cloudlets,
                         "hours": 24, "cost": cost})
        return OK, {"array": rows, "total": total}

    # -- VCS projects: manage (environment/deployment/rest/*) ----------------
    # One project per context (the mock keeps the addrepo registration on
    # ``env.vcs``); getprojects/getprojectinfo/removeproject complete the
    # A6 manage loop.

    def getprojects(self, session, env_name=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        rows = []
        if env.vcs:
            rows.append({"context": env.vcs.get("context", "ROOT"),
                         "url": env.vcs.get("url"),
                         "branch": env.vcs.get("branch"),
                         "type": "git",
                         "addedAt": env.vcs.get("addedAt")})
        return OK, {"array": rows}

    def _vcs_project(self, env, project):
        if not env.vcs:
            return {}, (INVALID_PARAMETER, {
                "error": f"no VCS project registered for [{env.name}]"})
        if str(project) != str(env.vcs.get("context", "ROOT")):
            return {}, (INVALID_PARAMETER, {
                "error": f"VCS project [{project}] is not registered in "
                         f"[{env.name}]"})
        return dict(env.vcs), None

    def getprojectinfo(self, session, env_name=None, project=None,
                       **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        record, error = self._vcs_project(env, project or "ROOT")
        if error:
            return error
        return OK, {"object": {"context": record.get("context", "ROOT"),
                               "url": record.get("url"),
                               "branch": record.get("branch"),
                               "type": "git",
                               "addedAt": record.get("addedAt")}}

    def removeproject(self, session, env_name=None, project=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        record, error = self._vcs_project(env, project or "ROOT")
        if error:
            return error
        env.vcs = None
        self._log(env, f"VCS project [{project or 'ROOT'}] removed")
        return OK, {"envName": env.name, "project": project or "ROOT"}

    # -- custom SSL certificates (environment/binder/rest/*) -----------------
    # addsslcert stores a certificate, bindsslcert binds it to an external
    # domain (inline PEM), unbindsslcert detaches it (D4).

    def getssl(self, session, env_name=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"object": dict(env.ssl) if env.ssl else {}}

    def getsslcerts(self, session, env_name=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"array": [dict(c) for c in env.ssl_certs]}

    def addsslcert(self, session, env_name=None, cert=None, key=None,
                   intermediate=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not cert or "BEGIN" not in str(cert) or \
                "CERTIFICATE" not in str(cert):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [cert] for method [AddSslCert]"}
        if not key or "BEGIN" not in str(key) or \
                "PRIVATE KEY" not in str(key):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [key] for method [AddSslCert]"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        row = {"id": self._new_id(), "issuer": "custom",
               "intermediate": bool(intermediate),
               "issuedOn": "2026-01-01", "expiresOn": "2027-01-01",
               "extDomain": None}
        env.ssl_certs.append(row)
        self._log(env, f"custom SSL certificate [{row['id']}] stored")
        return OK, {"object": dict(row)}

    def bindsslcert(self, session, env_name=None, ext_domain=None, cert=None,
                    key=None, intermediate=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not ext_domain or not DOMAIN_RE.match(str(ext_domain)):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [extDomain] for method "
                         "[BindSslCert]"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        domain = str(ext_domain)
        if not any(d["extDomain"] == domain for d in env.ext_domains):
            return INVALID_PARAMETER, {
                "error": f"external domain [{domain}] is not bound to "
                         f"[{env_name}]"}
        if not env.ssl_certs and not (cert and key):
            return INVALID_PARAMETER, {
                "error": "no certificate to bind (addsslcert first or pass "
                         "cert/key inline)"}
        for row in env.ssl_certs:
            row["extDomain"] = domain
        env.ssl = {"extDomain": domain, "issuer": "custom",
                   "status": "issued", "boundAt": self._now()}
        self._log(env, f"custom SSL certificate bound to {domain}")
        return OK, {"envName": env.name, "extDomain": domain,
                    "ssl": dict(env.ssl)}

    def unbindsslcert(self, session, env_name=None, ext_domain=None,
                      **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        domain = str(ext_domain)
        if not env.ssl or env.ssl.get("extDomain") != domain:
            return INVALID_PARAMETER, {
                "error": f"no custom certificate is bound to [{domain}] on "
                         f"[{env_name}]"}
        for row in env.ssl_certs:
            if row.get("extDomain") == domain:
                row["extDomain"] = None
        env.ssl = None
        self._log(env, f"custom SSL certificate unbound from {domain}")
        return OK, {"envName": env.name, "extDomain": domain}

    # -- external IPs (environment/binder/rest/*) ----------------------------

    def _next_ip(self) -> str:
        self._next_ip_octet += 1
        return f"203.0.113.{self._next_ip_octet % 250 + 2}"

    def _ext_ip_group(self, env, node_group):
        groups = sorted({n.node_group for n in env.nodes})
        if str(node_group) not in groups:
            return [], (INVALID_PARAMETER, {
                "error": f"node group [{node_group}] not found in "
                         f"[{env.name}]; available node groups: "
                         f"{', '.join(groups) or 'none'}"})
        return env.ext_ips.setdefault(str(node_group), []), None

    def attachextip(self, session, env_name=None, node_group=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        ips, error = self._ext_ip_group(env, node_group)
        if error:
            return error
        ips.append(self._next_ip())
        self._log(env, f"external IP attached to node group [{node_group}]")
        return OK, {"envName": env.name, "nodeGroup": str(node_group),
                    "extIPs": list(ips)}

    def detachextip(self, session, env_name=None, node_group=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        ips, error = self._ext_ip_group(env, node_group)
        if error:
            return error
        if not ips:
            return INVALID_PARAMETER, {
                "error": f"node group [{node_group}] of [{env_name}] has no "
                         f"external IP to detach"}
        ips.pop()
        self._log(env, f"external IP detached from node group [{node_group}]")
        return OK, {"envName": env.name, "nodeGroup": str(node_group),
                    "extIPs": list(ips)}

    def setextipcount(self, session, env_name=None, node_group=None,
                      count=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        try:
            count = int(count)
        except (TypeError, ValueError):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [count] for method "
                         "[SetExtIpCount]"}
        if count < 0:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [count] for method "
                         "[SetExtIpCount]"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        ips, error = self._ext_ip_group(env, node_group)
        if error:
            return error
        while len(ips) < count:
            ips.append(self._next_ip())
        del ips[count:]
        self._log(env, f"external IP count of node group [{node_group}] "
                       f"set to {count}")
        return OK, {"envName": env.name, "nodeGroup": str(node_group),
                    "extIPs": list(ips)}

    def swapextips(self, session, src_env_name=None, dst_env_name=None,
                   **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, src = self._get_env(src_env_name)
        if src is None:
            return code, {"error": f"environment [{src_env_name}] not found"}
        code, dst = self._get_env(dst_env_name)
        if dst is None:
            return code, {"error": f"environment [{dst_env_name}] not found"}
        if src is dst:
            return INVALID_PARAMETER, {
                "error": "srcEnvName and dstEnvName must be two different "
                         "environments"}
        src.ext_ips, dst.ext_ips = dst.ext_ips, src.ext_ips
        self._log(src, f"external IPs swapped with [{dst.name}]")
        self._log(dst, f"external IPs swapped with [{src.name}]")
        return OK, {"srcEnvName": src.name, "dstEnvName": dst.name}

    # -- container run config (environment/control/rest/*) -------------------

    def _container_targets(self, env, node_id=None, node_group=None):
        if node_group:
            nodes = [n for n in env.nodes if n.node_group == str(node_group)]
            if not nodes:
                return [], (INVALID_PARAMETER, {
                    "error": f"node group [{node_group}] not found in "
                             f"[{env.name}]"})
            return nodes, None
        if node_id not in (None, ""):
            _, error = self._node_for_logs(env, node_id)
            if error:
                return [], error
            return [n for n in env.nodes if str(n.id) == str(node_id)], None
        return list(env.nodes[:1]), None

    def getcontainerrunconfig(self, session, env_name=None, node_id=None,
                              **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        nodes, error = self._container_targets(env, node_id=node_id)
        if error:
            return error
        if not nodes:
            return INVALID_PARAMETER, {"error": "no target node"}
        node = nodes[0]
        return OK, {"object": {
            "nodeId": node.id, "entryPoint": node.entrypoint,
            "cmd": node.cmd,
            "volumes": [dict(v) for v in node.volumes],
            "envVars": dict(env.env_vars)}}

    def setcontainerentrypoint(self, session, env_name=None, node_id=None,
                               entry_point=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        nodes, error = self._container_targets(env, node_id=node_id)
        if error:
            return error
        if not nodes:
            return INVALID_PARAMETER, {"error": "no target node"}
        for node in nodes:
            node.entrypoint = entry_point
        self._log(env, f"container entrypoint set to [{entry_point}]")
        return OK, {"object": {"entryPoint": entry_point}}

    def setcontainerruncmd(self, session, env_name=None, node_id=None,
                           cmd=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        nodes, error = self._container_targets(env, node_id=node_id)
        if error:
            return error
        if not nodes:
            return INVALID_PARAMETER, {"error": "no target node"}
        for node in nodes:
            node.cmd = cmd
        self._log(env, f"container run command set to [{cmd}]")
        return OK, {"object": {"cmd": cmd}}

    def setcontainerenvvars(self, session, env_name=None, node_id=None,
                            vars=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if node_id not in (None, ""):
            _, error = self._node_for_logs(env, node_id)
            if error:
                return error
        if not isinstance(vars, dict) or not vars:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [vars] for method "
                         "[SetContainerEnvVars]"}
        env.env_vars = {str(k): str(v) for k, v in vars.items()}
        self._log(env, f"environment variables replaced "
                       f"({len(env.env_vars)} keys)")
        return OK, {"object": dict(env.env_vars)}

    def _volumes(self, env, node_id=None, node_group=None):
        nodes, error = self._container_targets(env, node_id=node_id,
                                               node_group=node_group)
        if error:
            return [], error
        rows = []
        for node in nodes:
            rows.extend(dict(v) for v in node.volumes)
        return rows, None

    def getcontainervolumesbyid(self, session, env_name=None, node_id=None,
                                **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        rows, error = self._volumes(env, node_id=node_id)
        if error:
            return error
        return OK, {"array": rows}

    def getcontainervolumesbygroup(self, session, env_name=None,
                                   node_group=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        rows, error = self._volumes(env, node_group=node_group)
        if error:
            return error
        return OK, {"array": rows}

    def _add_volume(self, env, path, read_only, node_id=None,
                    node_group=None):
        if not path or not str(path).startswith("/"):
            return INVALID_PARAMETER, {
                "error": "invalid parameter [path] for method "
                         "[AddContainerVolume]"}
        nodes, error = self._container_targets(env, node_id=node_id,
                                               node_group=node_group)
        if error:
            return error
        read_only = str(read_only).lower() == "true" if isinstance(
            read_only, str) else bool(read_only)
        for node in nodes:
            if not any(v.get("path") == str(path) for v in node.volumes):
                node.volumes.append({"path": str(path),
                                     "readOnly": read_only,
                                     "nodeId": node.id})
        self._log(env, f"container volume [{path}] added")
        rows, _ = self._volumes(env, node_id=node_id, node_group=node_group)
        return OK, {"array": rows}

    def addcontainervolume(self, session, env_name=None, node_id=None,
                           path=None, read_only=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return self._add_volume(env, path, read_only, node_id=node_id)

    def addcontainervolumebygroup(self, session, env_name=None,
                                  node_group=None, path=None, read_only=None,
                                  **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return self._add_volume(env, path, read_only, node_group=node_group)

    def _remove_volume(self, env, path, node_id=None, node_group=None):
        nodes, error = self._container_targets(env, node_id=node_id,
                                               node_group=node_group)
        if error:
            return error
        removed = False
        for node in nodes:
            before = len(node.volumes)
            node.volumes = [v for v in node.volumes
                            if v.get("path") != str(path)]
            removed = removed or len(node.volumes) != before
        if not removed:
            return INVALID_PARAMETER, {
                "error": f"volume [{path}] is not mounted on the target"}
        self._log(env, f"container volume [{path}] removed")
        rows, _ = self._volumes(env, node_id=node_id, node_group=node_group)
        return OK, {"array": rows}

    def removecontainervolume(self, session, env_name=None, node_id=None,
                              path=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return self._remove_volume(env, path, node_id=node_id)

    def removecontainervolumebygroup(self, session, env_name=None,
                                     node_group=None, path=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return self._remove_volume(env, path, node_group=node_group)

    # -- environment properties (environment/control/rest/*) -----------------

    PROP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

    def getenvproperty(self, session, env_name=None, name=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if name in (None, ""):
            return OK, {"object": {k: dict(v)
                                   for k, v in env.properties.items()}}
        if str(name) not in env.properties:
            return INVALID_PARAMETER, {
                "error": f"property [{name}] not found on [{env_name}]"}
        return OK, {"object": {"name": str(name),
                               **dict(env.properties[str(name)])}}

    def addenvproperty(self, session, env_name=None, name=None, value=None,
                       **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        if not name or self.PROP_NAME_RE.fullmatch(str(name)) is None:
            return INVALID_PARAMETER, {
                "error": "invalid parameter [name] for method "
                         "[AddEnvProperty]"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        env.properties[str(name)] = {"value": "" if value is None
                                     else str(value), "applied": False}
        self._log(env, f"property [{name}] stored")
        return OK, {"object": {"name": str(name),
                               **dict(env.properties[str(name)])}}

    def applyenvproperty(self, session, env_name=None, name=None, value=None,
                         **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if str(name) not in env.properties:
            return INVALID_PARAMETER, {
                "error": f"property [{name}] not found on [{env_name}]"}
        record = env.properties[str(name)]
        if value is not None:
            record["value"] = str(value)
        record["applied"] = True
        self._log(env, f"property [{name}] applied")
        return OK, {"object": {"name": str(name), **dict(record)}}

    def removeenvproperty(self, session, env_name=None, name=None,
                          **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        if str(name) not in env.properties:
            return INVALID_PARAMETER, {
                "error": f"property [{name}] not found on [{env_name}]"}
        del env.properties[str(name)]
        self._log(env, f"property [{name}] removed")
        return OK, {"envName": env.name, "name": str(name)}

    # -- environment export (environment/export/rest/*) ----------------------

    def exportenv(self, session, env_name=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        record = {"id": self._new_id(), "status": "ready",
                  "size": 1024 * len(env.files or {"x": 1}),
                  "createdAt": self._now(),
                  "fileUrl": f"https://mock.local/export/{env.name}/"
                             f"{self._next_entity_id}.jca"}
        env.exports.append(record)
        self._log(env, f"environment export [{record['id']}] created")
        return OK, {"object": dict(record)}

    def getexports(self, session, env_name=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        return OK, {"array": [dict(e) for e in env.exports]}

    def downloadexport(self, session, env_name=None, id=None, **_ignored):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        code, env = self._get_env(env_name)
        if env is None:
            return code, {"error": f"environment [{env_name}] not found"}
        record = next((e for e in env.exports if str(e.get("id")) == str(id)),
                      None)
        if record is None:
            return INVALID_PARAMETER, {
                "error": f"export [{id}] not found on [{env_name}]"}
        return OK, {"id": record["id"], "fileUrl": record["fileUrl"],
                    "size": record["size"]}

    # -- sessions & API tokens (users/authentication/rest/*) -----------------

    def getsessions(self, session):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        now = self._now()
        rows = [{"session": token, "expiresAt": expiry, "current":
                 token == session, "userAgent": "mock-client"}
                for token, expiry in self.sessions.items()
                if expiry > now]
        return OK, {"array": rows}

    def gettokens(self, session):
        code = self._auth(session)
        if code != OK:
            return code, {"error": "session expired or invalid"}
        return OK, {"array": [dict(t) for t in self.tokens]}
