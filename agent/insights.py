"""Terse, thesis-style account insights for the panel's Insights /
Errors & warnings frames (user request: "тезисно какие-то важные моменты
подсветить (к примеру половина ресурсов не используется)").

Every item is one line: a finding plus the chat prompt that digs into it -
clicking an item in the UI starts that conversation. Computed from the same
tool paths the agent uses (envs_list + env_stats), so the numbers shown here
and in the chat can never disagree.
"""

from __future__ import annotations

from .tools import execute_tool

#: one snapshot is enough for the headline ratios
UNUSED_RATIO = 0.5      # >= 50% unused -> an insight worth showing
BUSY_CPU = 85.0         # % -> warning
BUSY_DISK = 70.0        # % -> warning
FULL_DISK = 85.0        # % -> error
MAX_ENVS = 8            # keep the fetch cheap and the frame scannable


def _avg(values: list) -> float:
    values = [v for v in values if isinstance(v, (int, float))]
    return sum(values) / len(values) if values else 0.0


async def compute_insights(auth, *, transport=None, timeout=30.0,
                           poll_interval=0.25) -> list:
    """Return ``[{"kind", "text", "env", "prompt"}, ...]``.

    kinds: ``insight`` (optimization), ``warning`` (act soon), ``error``
    (act now). An empty list means nothing is worth flagging.
    """
    payload, is_error = await execute_tool(
        "envs_list", {}, auth, transport=transport, timeout=timeout,
        poll_interval=poll_interval)
    if is_error:
        return [{"kind": "error",
                 "text": "Could not load your environments to analyse them.",
                 "env": "",
                 "prompt": "Why can't you list my environments? Diagnose it."}]
    environments = [e for e in (payload.get("environments") or [])
                    if isinstance(e, dict)][:MAX_ENVS]

    items: list = []
    sleeping = []
    for env in environments:
        name = str(env.get("envName") or env.get("name") or "")
        if not name:
            continue
        status = str(env.get("statusName") or env.get("status") or "").lower()
        raw_status = env.get("status")
        failed = (status in ("failed", "error", "status_5")
                  or (isinstance(raw_status, int) and raw_status < 0))
        if failed:
            items.append({
                "kind": "error",
                "text": f"`{name}` is in a failed state.",
                "env": name,
                "prompt": f"Diagnose why environment {name} failed and fix it.",
            })
            continue
        if status == "sleeping":
            sleeping.append(name)
            continue

        stats, stats_error = await execute_tool(
            "env_stats", {"env_name": name}, auth, transport=transport,
            timeout=timeout, poll_interval=poll_interval)
        if stats_error:
            continue
        rows = [r for r in (stats.get("nodes") or []) if isinstance(r, dict)]
        if not rows:
            continue
        cpu = _avg([r.get("cpu") for r in rows])
        mem = _avg([r.get("ram") if r.get("ram") is not None
                    else r.get("mem") for r in rows])
        disk = _avg([r.get("disk") for r in rows])
        cloudlets = sum(int(r.get("capacity") or r.get("cloudletsused") or 0)
                        for r in rows)
        unused = 100.0 - max(cpu, mem)
        if disk >= FULL_DISK:
            items.append({
                "kind": "error",
                "text": f"`{name}`: disk is {disk:.0f}% full.",
                "env": name,
                "prompt": f"The disk of {name} is almost full - free up space "
                          f"or resize it.",
            })
        elif disk >= BUSY_DISK:
            items.append({
                "kind": "warning",
                "text": f"`{name}`: disk is {disk:.0f}% full.",
                "env": name,
                "prompt": f"How do I free up disk space on {name}?",
            })
        if cpu >= BUSY_CPU:
            items.append({
                "kind": "warning",
                "text": f"`{name}`: CPU is at {cpu:.0f}%.",
                "env": name,
                "prompt": f"CPU on {name} is high - should I scale it up?",
            })
        if unused >= UNUSED_RATIO * 100 and (cloudlets == 0 or cloudlets >= 4):
            items.append({
                "kind": "insight",
                "text": f"`{name}`: ~{unused:.0f}% of its resources sit "
                        f"idle ({cloudlets} cloudlets).",
                "env": name,
                "prompt": f"Half of the resources on {name} are unused - "
                          f"how much would I save by shrinking it?",
            })

    if sleeping:
        shown = ", ".join(f"`{n}`" for n in sleeping[:3])
        more = f" and {len(sleeping) - 3} more" if len(sleeping) > 3 else ""
        items.append({
            "kind": "insight",
            "text": f"{len(sleeping)} environment(s) sleeping: "
                    f"{shown}{more}.",
            "env": sleeping[0],
            "prompt": "Which of my sleeping environments should I wake up "
                      "or delete?",
        })
    return items
