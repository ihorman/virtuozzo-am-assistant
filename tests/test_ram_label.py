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
