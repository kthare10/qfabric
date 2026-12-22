"""Aggregation tests for the BMv2 photon-frame throughput benchmark."""

from scripts import bmv2_throughput
from scripts.bmv2_throughput import summarize_trials, sustainable_rate


def test_sustainable_rate_uses_achieved_rate_and_strict_loss_limit():
    trials = [
        {
            "target_rate_fps": 5_000,
            "achieved_send_rate_fps": 4_980.0,
            "loss_percent": 0.0,
        },
        {
            "target_rate_fps": 10_000,
            "achieved_send_rate_fps": 9_950.0,
            "loss_percent": 0.099,
        },
        {
            "target_rate_fps": 20_000,
            "achieved_send_rate_fps": 19_800.0,
            "loss_percent": 0.1,
        },
        {
            "target_rate_fps": "max",
            "achieved_send_rate_fps": 42_000.0,
            "loss_percent": 1.2,
        },
    ]

    assert sustainable_rate(trials, 0.1) == 9_950.0
    assert summarize_trials(trials, 0.1) == {
        "loss_limit_percent": 0.1,
        "sustainable_rate_fps": 9_950.0,
        "passing_target_rates_fps": [5_000, 10_000],
    }


def test_parse_counter_real_bmv2_cli_output():
    """simple_switch_CLI prints packets_and_bytes counters as '(B bytes, P packets)'."""
    out = ("Obtaining JSON from switch...\nDone\nControl utility for runtime P4 table manipulation\n"
           "RuntimeCmd: photon_tx_counter[0]= (204707940 bytes, 3411799 packets)\nRuntimeCmd: \n")
    assert bmv2_throughput._parse_counter(out, "photon_tx_counter", 0) == 3411799
