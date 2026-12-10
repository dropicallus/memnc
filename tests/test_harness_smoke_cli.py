"""Regression tests for the `meshctl harness-smoke` subcommand wiring.

Pins the argparse contract in memnc.cli: the subparser exists, exposes
--harness (required), --model (str, default ''), --timeout (float, default
300.0), and dispatches to cmd_harness_smoke. No harness execution happens
here; only parser wiring is verified.
"""

import pytest

from memnc import cli


def test_harness_smoke_subparser_registered():
    parser = cli.build_parser()
    args = parser.parse_args(["harness-smoke", "--harness", "codex"])
    assert args.func is cli.cmd_harness_smoke


def test_harness_smoke_defaults():
    parser = cli.build_parser()
    args = parser.parse_args(["harness-smoke", "--harness", "opencode"])
    assert args.harness == "opencode"
    assert args.model == ""
    assert args.timeout == 300.0


def test_harness_smoke_explicit_flags():
    parser = cli.build_parser()
    args = parser.parse_args(
        ["harness-smoke", "--harness", "claude", "--model", "qwen3.6", "--timeout", "42.5"]
    )
    assert args.harness == "claude"
    assert args.model == "qwen3.6"
    assert args.timeout == pytest.approx(42.5)


def test_harness_smoke_requires_harness():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["harness-smoke"])