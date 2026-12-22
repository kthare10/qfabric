# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Komal Thareja
#
# Author: Komal Thareja (kthare10@renci.org)

"""PNS Eve against decoy-state BB84.

These tests pin the attack narrative used in the paper: signal gain can be matched,
the decoy gain betrays the attack, naive analysis stays positive, and decoy+GLLP
aborts.
"""

from __future__ import annotations

import numpy as np

from qne.decoy import analytic_gain, channel_efficiency, run_decoy_experiment

INTENSITIES = {"signal": 0.6, "decoy": 0.1, "vacuum": 0.001}


def test_pns_signal_gain_matches_honest_channel():
    eta = channel_efficiency(distance_km=50.0, alpha_db_per_km=0.2, detector_efficiency=1.0)
    r = run_decoy_experiment(
        eta=eta,
        noise=0.02,
        intensities=INTENSITIES,
        num_pulses=120000,
        seed=77,
        eve="pns",
    )
    honest = analytic_gain(INTENSITIES["signal"], eta)
    # 3 sigma binomial tolerance around the expected gain.
    sigma = np.sqrt(honest * (1.0 - honest) / 120000)
    assert abs(r.gains["signal"] - honest) <= 3.5 * sigma


def test_pns_decoy_gain_deviates_from_honest_model():
    eta = channel_efficiency(distance_km=50.0, alpha_db_per_km=0.2, detector_efficiency=1.0)
    r = run_decoy_experiment(
        eta=eta,
        noise=0.02,
        intensities=INTENSITIES,
        num_pulses=120000,
        seed=91,
        eve="pns",
    )
    honest_decoy = analytic_gain(INTENSITIES["decoy"], eta)
    sigma = np.sqrt(honest_decoy * (1.0 - honest_decoy) / 120000)
    # Same signal gain, but weak-decoy gain should collapse under a fixed per-n attack.
    assert honest_decoy - r.gains["decoy"] > 8.0 * sigma


def test_pns_breaks_decoy_key_but_not_naive_key():
    eta = channel_efficiency(distance_km=50.0, alpha_db_per_km=0.2, detector_efficiency=1.0)
    r = run_decoy_experiment(
        eta=eta,
        noise=0.02,
        intensities=INTENSITIES,
        num_pulses=120000,
        seed=123,
        eve="pns",
    )
    assert r.naive_key_rate > 0.0
    assert r.secure_key_rate == 0.0
    assert r.Y1_lower == 0.0
    assert r.eve_known_fraction > 0.95


def test_no_eve_seed_path_unchanged():
    base = run_decoy_experiment(eta=0.2, noise=0.02, num_pulses=40000, seed=11)
    explicit = run_decoy_experiment(eta=0.2, noise=0.02, num_pulses=40000, seed=11, eve="none")
    assert base.gains == explicit.gains
    assert base.qbers == explicit.qbers
    assert base.secure_key_rate == explicit.secure_key_rate
    assert base.Y1_lower == explicit.Y1_lower
    assert base.e1_upper == explicit.e1_upper
    assert base.naive_key_rate == explicit.naive_key_rate

