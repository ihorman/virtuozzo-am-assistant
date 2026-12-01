# Scenario Coverage Workplan — Jelastic/VAP user journeys

Source of truth: `jelastic-complete-guide.md` (22 services, 310 methods,
cookbook §4.1–4.16). Goal: cover the maximum of real user journeys with
guided flows (questions with defaults), marketplace-first deploys, and a
custom-deploy fallback.

Legend: ✅ covered by tools+flow · 🟡 tools exist, flow/questions thin · ❌ gap

## A. Deployment journeys (priority P0)

| # | Scenario | Status | Work |
|---|----------|--------|------|
| A1 | Deploy known app (WordPress etc.) via Marketplace | ✅ | `marketplace_deploy` flow + `marketplace_search` / `marketplace_details` / `marketplace_install` tools |
| A2 | Marketplace variants choice: All-in-One vs Cluster vs Cross-Region | ✅ | flow presents matching packages as variant chips |
| A3 | Package install questions (JPS `settings`: checkboxes, selects, regions, DB replication) with DEFAULTS | ✅ | per-field questions with defaults, "Use defaults for everything" chip, showIf groups asked when active |
| A4 | Custom JPS install (URL or inline manifest) | ❌ | `jps_install` tool (marketplace/jps/rest/install) — M4 in progress |
| A5 | Deploy custom app not in marketplace (git/archive/URL/Dockerfile/unknown language) | ✅ | `custom_deploy` flow: question-first (source, stack, name, size, DB, SSL, domain) with defaults |
| A6 | VCS project manage: pull/update, branch, creds, remove | ✅ | `vcs_projects`, `vcs_update` (pull+redeploy), `vcs_remove` + `vcs_manage` flow |
| A7 | Maven build-node projects | 🟡 | extend deploy flow with build step (`build/*` methods) |
| A8 | Marketplace: addons, installed packages list, uninstall | 🟡 | tools landed (M1): `marketplace_addons`, `marketplace_installed`, `marketplace_uninstall`; install + verify covered by the `marketplace_deploy` wizard, addons/uninstall are direct tool calls |
| A9 | JPS install failures → read Cloud Scripting console log | ❌ | `jps_log` (marketplace/console/rest/readlog) wired into diagnose — M4 in progress |

## B. Environments & topology (P0–P1)

| # | Scenario | Status | Work |
|---|----------|--------|------|
| B1 | List environments — shown PROACTIVELY on panel open | ✅ | delivered M3: `GET /api/envs` + env status strip in panel empty state (no button); hide-fix 1e9356e |
| B2 | Env lifecycle: create/start/stop/sleep/delete/clone/rename | ✅ | env_create wizard; delete keeps password gate |
| B3 | Topology change wizard (add/remove nodes, groups, counts) | ✅ | `topology_set` guided flow: node group / count / cloudlets with defaults |
| B4 | Vertical scaling one node / whole group | ✅ | scale flows |
| B5 | Auto horizontal scaling triggers (add/list/remove) | ✅ | autoscale_setup wizard |
| B6 | Regions: list, migrate, migration check | ❌ | `regions_list`, `env_migrate` tools + flow (cross-region lives here too) — M4 in progress |
| B7 | Node/group display names | ❌ | small `name_set` tool |
| B8 | Restart nodes/services, redeploy containers | ✅ | restart tools |

## C. Runtime & data (P1)

| # | Scenario | Status | Work |
|---|----------|--------|------|
| C1 | DB provisioning + replication type choice | 🟡 | db_add wizard; add replication-type question (cluster packages) |
| C2 | Docker run config: entrypoint/cmd/env vars/volumes/tags | ✅ | `container_config_get`, `container_entrypoint_set`, `container_cmd_set`, `container_env_get/set`, `container_volumes_*` |
| C3 | Env variables by node/group | ✅ | `container_env_get/set` target `node_id` XOR `node_group` |
| C4 | Logs read/clear/remove | ✅ | logs tools |
| C5 | Stats/usage, quotas, billing history | 🟡 | usage tools; add `quotas` (`billing/account/*`) |
| C6 | File manager: list/read/upload/extract/archive | 🟡 | file_list/read exist; upload/extract need multipart handling |
| C7 | Env properties key=value | ✅ | `env_property_get/set/remove` (addenvproperty + applyenvproperty) |
| C8 | Execute command on node (where supported) | ❌ | `node_exec` (guarded, confirm) |

## D. Network & security (P1)

| # | Scenario | Status | Work |
|---|----------|--------|------|
| D1 | Built-in domains add/remove | ✅ | domain_setup wizard |
| D2 | Custom external domains bind/unbind | ✅ | domain_setup |
| D3 | SSL: Let's Encrypt bind | ✅ | ssl wizard |
| D4 | SSL: custom cert add/edit/delete/unbind | ✅ | `ssl_cert_list/set/remove` + `ssl_cert_install`/`ssl_cert_remove` flows (PEM never echoed) |
| D5 | External IPs attach/detach/swap/move/count | ✅ | `ext_ip_set/attach/detach/swap` (confirm-heavy, exact targets) + `ext_ip_setup`/`ext_ip_swap` flows |
| D6 | Ports & endpoints add/edit/remove, port redirects | ✅ | endpoints tools (warn + confirm) |
| D7 | Container firewall rules + audit | ✅ | firewall tools + security flow |
| D8 | Blue/green: swap domains/IPs between envs | 🟡 | `swap_domains` exists; add `swap_ips` + flow |

## E. Account & teamwork (P2)

| # | Scenario | Status | Work |
|---|----------|--------|------|
| E1 | Share env with teammate (collaboration) | ✅ | share_env wizard |
| E2 | Collaboration roles/policies deep management | ❌ | `collab_roles`, `collab_policies` |
| E3 | SSH access info, passwords reset | ✅ | access tools |
| E4 | Task scheduler (cron) | ✅ | schedule_task wizard |
| E5 | Export env / backup pattern (export+clone) | ✅ | `env_export`, `env_getexports`, `env_download` + `export_env` flow |
| E6 | Tracking/audit history | 🟡 | `tracking_list` |
| E7 | API tokens / sessions management | ✅ | `token_list`, `session_list` (read-only; values masked) |

## Cross-cutting doctrine (applies to every flow)

1. **Marketplace first**: any known-app request searches the marketplace
   before building from scratch; the custom path is a fallback that still
   asks questions.
2. **Missing information = question, never an error.** Every wizard question
   carries a DEFAULT and a "use defaults" fast path; recap shows only what
   differs from defaults.
3. **Confirm before mutations**; destructive actions list exact targets.
4. **Proactive context**: env list, statuses and alerts are shown without the
   user asking (B1); the assistant offers next steps.

## Work plan (kanban cards)

| Card | Scope | Parents | Status |
|------|-------|---------|--------|
| M1 | Marketplace client + tools (A1–A3, A8) + tests | — | ✅ done (8cbbfe1) |
| M2 | `marketplace_deploy` flow + custom fallback questions (A5, B3) + prompts doctrine | M1 | ✅ done (d2ba2ef) |
| M3 | Proactive env list: `/api/envs` + panel strip (B1) | — | ✅ done (edd11c4; strip-hide fix 1e9356e) |
| M4 | JPS extras: custom install, addons, console log in diagnose (A4, A8, A9) + regions/migrate (B6) | M1 | ⏳ in progress |
| M5 | Docs: SCENARIOS.md + USAGE update, push early | M2, M3 | ✅ done (this change) |
| M6 | Integration QA: full pytest, live e2e on throwaway env, fixes, push | M2, M3, M4, M5 | ⏳ queued |
| M7 (wave 2) | P1/P2 gaps: VCS manage, SSL certs, ext IPs, container config, export, tokens (A6, D4, D5, C2, E5, E7) | M6 | ⏳ queued (wave 2) |
