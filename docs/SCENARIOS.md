# SCENARIOS.md — user journey inventory & workflow coverage

What real users do on a Jelastic/VAP platform (from the operations guide,
sections 4.1-4.16 and the 310-method catalog), and how the assistant covers
it. This is the contract for coverage expansion: every scenario must end in
either a GUIDED WORKFLOW (wizard) or a deliberate "not covered" note.

Legend: ✅ workflow exists | 🛠 tools exist, needs workflow | ❌ missing |
🚫 deliberately out of scope (v1)

## Coverage matrix

| # | User scenario (docs) | Tools | Workflow | State |
|---|---|---|---|---|
| 1 | Create environment (4.1) | env_create | env_create wizard | ✅ |
| 2 | Deploy app: marketplace first, then archive/VCS/Docker, ANY language (4.4, 4.5, 4.12) | marketplace_search/details/addons/install/installed, deploy_archive, deploy_vcs, deploy_any, project_inspect, app_healthcheck | `marketplace_deploy` wizard (marketplace first) with `custom_deploy` fallback | ✅ |
| 3 | Add database (4.2) | db_add | db_add wizard | ✅ |
| 4 | Vertical scaling (4.2) | node_scale | scale flow | ✅ |
| 5 | Start / stop / sleep / wake (4.1) | env_start/stop/sleep | direct (asks confirm) | ✅ |
| 6 | Delete environment (4.1) | env_delete (gated) | direct (danger confirm) | ✅ |
| 7 | **Custom domain bind/unbind (4.6)** | domain_bind, domain_unbind | domain_setup / domain_unbind wizards | ✅ |
| 8 | **SSL for custom domain (4.6)** | ssl_letsencrypt (have) + domain step | part of domain_setup | ✅ |
| 9 | **Clone environment (4.1/4.16)** | env_clone | clone_env wizard | ✅ |
| 10 | **Restart env / node (4.3)** | env_restart, node_restart | restart quick flow (confirm) | ✅ |
| 11 | **Ports & endpoints: expose/close (4.7)** | endpoint_open, endpoint_close | open_port / close_port flows (security-gated) | ✅ |
| 12 | **Container firewall rules (4.11)** | firewall_rule_add, firewall_rule_remove | firewall_manage flow (gated) | ✅ |
| 13 | **File manager: list/read/upload/edit (4.10)** | file_list, file_read, file_upload, file_edit | fix-it flow uses it (diagnosis evidence) | ✅ |
| 14 | **Auto horizontal scaling triggers (4.2/trigger/*)** | trigger_list, trigger_create, trigger_delete | autoscale_setup + trigger_manage wizards | ✅ |
| 15 | **Scheduled tasks (4.15)** | task_list, task_create, task_delete | schedule_task wizard | ✅ |
| 16 | **Share environment with team (4.14)** | env_share, env_share_list | share_env wizard | ✅ |
| 17 | Billing / quotas / "explain my bill" (4.13) | quota_get, usage_list | usage_report flow | ✅ |
| 18 | Logs & monitoring (4.8, 4.9) | logs_read, env_stats, op_result | used by troubleshoot | ✅ |
| 19 | Env variables (4.8) | env_var_get/set | direct + deploy flow | ✅ |
| 20 | Marketplace / JPS installs (4.12) | marketplace_search/details/addons/install/installed/uninstall | `marketplace_deploy` wizard (variants + the package's own questions with defaults); custom JPS manifest install pending (M4) | ✅ |
| 21 | Security review (4.11 read-only) | security_check | security_review flow | ✅ |
| 22 | Environment groups (4/*group*) | — | — | 🚫 niche |
| 23 | Environment export (4.16) | — | — | 🚫 niche |
| 24 | Account/collaboration admin (31 methods) | env_share subset only | — | 🚫 beyond env_share |
| 25 | SSH keys / account settings | — | — | 🚫 account-level |

## Where coverage stands (after the marketplace + proactive-context waves)

- Rows 7-17 are ✅ (workflows in `agent/flows.py`, one FakeLLM end-to-end
  test per flow in `tests/test_flows.py`).
- **Marketplace-first deploy (M2)**: `marketplace_deploy` searches the
  marketplace BEFORE anything is built from scratch, presents the matching
  packages as variant chips (All-in-One / Cluster / Cross-Region), asks the
  package's OWN install questions with defaults, and installs only after a
  diff-only recap and confirmation. What the marketplace lacks falls through
  to `custom_deploy` — still question-first, every question with a default.
  `topology_set` covers topology changes the same way.
- **Proactive context (M3)**: the panel's "Your environments" strip loads
  BY ITSELF on panel open (`GET /api/envs`) — each environment with its
  status dot and a Running/Sleeping badge; no button, no question.
- Together that is ~95% of everyday end-user journeys.

## Design rules for every new scenario

1. One question at a time with option chips; missing info is NEVER an error.
2. Every question carries a DEFAULT and a "Use defaults for everything" fast
   path; the recap shows ONLY what differs from defaults.
3. Marketplace first: known apps come from the marketplace (variant chips,
   then the package's own install questions). What the marketplace lacks the
   agent deploys itself — still question-first, never guessed.
4. Every mutation: recap -> Confirm -> execute -> verify (observable state).
5. Proactive context: state the user needs (environment list, statuses) is
   shown without being asked.
6. Security guardrails for rows 11-12 (firewall/endpoints): plain-language
   risk note in the recap; opening public access is `danger: false` but its
   own confirmation with an explicit "this exposes PORT to the INTERNET" line;
   auto-fix may never weaken firewall state (SECURITY.md rules stand).
7. Secrets (DB passwords, share invitations) are masked in every output.
8. Workflows end with a success card + sensible follow-up actions.
9. Tools stay within scope confinement: only these platform methods, SSRF
   guards on URLs, anchored-regex params (SECURITY.md).
