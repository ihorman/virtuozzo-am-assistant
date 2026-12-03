"""Cloudlet counts are always shown with their RAM size (user: "там где
пишешь количество клаудлет сразу считать сколько это RAM и показывать в
скобках"). The labels stay parseable: the cloudlet count is the first number."""

from agent.flows import _parse_cloudlets
from agent.tools_util import ram_label


def test_ram_label_sizes():
    assert ram_label(4) == "512 MB RAM"
    assert ram_label(8) == "1 GB RAM"
    assert ram_label(12) == "1.5 GB RAM"
    assert ram_label(24) == "3 GB RAM"
    assert ram_label(6) == "768 MB RAM"
    assert ram_label("not-a-number") == ""


def test_choice_labels_with_ram_still_parse():
    assert _parse_cloudlets("Dev - 4 cloudlets (512 MB RAM)") == 4
    assert _parse_cloudlets("Prod - 12 cloudlets (1.5 GB RAM)") == 12
    assert _parse_cloudlets(
        "Scale to 24 cloudlets (High load \u00b7 3 GB RAM)") == 24


def test_cost_label_formats():
    from agent.tools_util import cost_label
    assert cost_label(8, 3.5) == "\u2248 $28/mo"
    assert cost_label(4, 0.02) == "\u2248 $0.08/mo"
    assert cost_label(8, None) == "\u2248 $4.78/mo (est.)"  # default tariff
    assert cost_label(8, 0) == "\u2248 $4.78/mo (est.)"  # cached unknown rate


def test_rate_from_usage_rows():
    from agent.tools_util import rate_from_usage_rows
    rows = [{"cloudlets": 10, "cost": 5}, {"cloudlets": 30, "cost": 10}]
    assert abs(rate_from_usage_rows(rows) - 15 / 40) < 1e-9
    assert rate_from_usage_rows([]) is None
    assert rate_from_usage_rows([{"cloudlets": 0, "cost": 0}]) is None
    assert rate_from_usage_rows(None) is None
