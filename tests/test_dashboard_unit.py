"""Regression: dashboard unit must not use PrivateTmp.

The dashboard spawns coding agents as children. With PrivateTmp=yes their
/tmp (and /var/tmp) writes land in a service-private namespace, invisible
from the operator's shell and deleted on dashboard restart — agent
artefacts silently vanish. Pin PrivateTmp=no in the shipped unit.
"""
from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "dashboard" / "deploy" / "atlas-dashboard.service"


def test_dashboard_unit_disables_private_tmp():
    lines = [l.strip() for l in UNIT.read_text().splitlines()
             if l.strip().startswith("PrivateTmp=")]
    assert lines == ["PrivateTmp=no"], lines
