# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Komal Thareja
#
# Author: Komal Thareja (kthare10@renci.org)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Eavesdropper models for BB84 — demonstrating the security claim.

BB84's whole point is that eavesdropping is *detectable*: an attacker who measures
photons in transit disturbs them, raising the QBER. Nothing in the protocol path
exercised that until now — measured QBER only reflected channel noise. This module
adds a configurable Eve so a run can show QBER climb and the secure key rate
collapse past the ~11% threshold.

Intercept-resend attack: for a fraction f of photons, Eve measures in a randomly
chosen basis (she doesn't know Alice's) and resends a fresh photon prepared from her
result. On the *sifted* key (where Alice's and Bob's bases agree):

  * Eve guessed the right basis (prob 1/2): she learns and resends the bit correctly
    → no error.
  * Eve guessed wrong (prob 1/2): she resends in the wrong basis, so Bob's outcome is
    random → error with prob 1/2.

So a fully-tapped channel (f = 1) adds QBER = 1/2 · 1/2 = 0.25 — far above the ~11%
security threshold — and tapping a fraction f adds QBER ≈ 0.25·f (on top of the
channel's intrinsic QBER). ``expected_sifted_qber`` returns that prediction.

Eve is a per-photon transform on the *physical* (basis, bit) the receiver sees;
sifting still uses Alice's separately-announced basis, so the disturbance shows up
exactly as the theory predicts.

The module also provides ``PNSEve`` for decoy-state simulations. It performs a
photon-number-splitting gain-matching attack: split one photon from n>=2 pulses,
forward the rest losslessly, and probabilistically block n=1 (and, if needed,
n>=2) pulses so Bob's *signal-state* gain matches an honest lossy channel.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


def expected_sifted_qber(intercept_fraction: float) -> float:
    """QBER an intercept-resend Eve adds to the sifted key: 0.25 · f."""
    return 0.25 * max(0.0, min(1.0, intercept_fraction))


class InterceptResendEve:
    """Intercept-resend eavesdropper on the quantum channel.

    Args:
        intercept_fraction: probability f in [0, 1] that any given photon is tapped.
        seed: RNG seed for reproducible basis/bit choices.
    """

    def __init__(self, intercept_fraction: float = 1.0, seed: int = 0):
        self.f = max(0.0, min(1.0, float(intercept_fraction)))
        self.rng = np.random.default_rng(seed)
        self.photons_seen = 0
        self.photons_intercepted = 0
        self.eve_basis_match = 0     # times Eve's random basis matched Alice's

    def intercept(self, basis: int, bit: int) -> tuple[int, int]:
        """Return the (basis, bit) of the photon that actually reaches Bob.

        With prob f, Eve measures in a random basis and resends her outcome; with
        prob 1−f the photon passes through untouched.
        """
        self.photons_seen += 1
        if self.f <= 0.0 or self.rng.random() >= self.f:
            return int(basis), int(bit)
        self.photons_intercepted += 1
        e_basis = int(self.rng.integers(0, 2))
        if e_basis == int(basis):
            self.eve_basis_match += 1
            e_bit = int(bit)                       # right basis → learns the bit
        else:
            e_bit = int(self.rng.integers(0, 2))   # wrong basis → random resend
        return e_basis, e_bit

    def intercept_pulses(self, pulses):
        """Transform a list of [seq, basis, bit, ...] pulses; returns a new list.

        Trailing fields (e.g. the decoy-mode photon count) pass through untouched —
        an intercept-resend Eve re-prepares the state but can't hide the pulse.
        """
        return [[seq, *self.intercept(basis, bit), *rest]
                for seq, basis, bit, *rest in pulses]

    @property
    def stats(self) -> dict:
        return {
            "eve_intercept_fraction": self.f,
            "eve_photons_seen": self.photons_seen,
            "eve_photons_intercepted": self.photons_intercepted,
            "eve_basis_match": self.eve_basis_match,
        }


@dataclass(frozen=True)
class PNSAttackPlan:
    """Gain-matching PNS blocking parameters.

    ``keep_single`` is the forwarding probability for n=1 pulses; ``keep_multi``
    is the forwarding probability for n>=2 pulses after splitting one photon.
    """

    mu_signal: float
    target_gain: float
    keep_single: float
    keep_multi: float
    p_single: float
    p_multi: float
    nonempty_probability: float
    requires_multi_drop: bool


def pns_gain_feasibility_eta(mu_signal: float) -> float:
    """Heuristic gain-matching threshold η* ≈ 1 − e^(−μ).

    In common decoy-state discussions this marks the attenuation regime where a PNS
    attacker can hide inside expected detection statistics.
    """
    mu = max(0.0, float(mu_signal))
    return float(1.0 - np.exp(-mu))


def pns_gain_feasibility_distance(
    mu_signal: float,
    alpha_db_per_km: float,
    detector_efficiency: float = 1.0,
) -> float:
    """Distance where η = detector_efficiency·10^(−αL/10) crosses 1−e^(−μ)."""
    alpha = max(0.0, float(alpha_db_per_km))
    det_eff = max(0.0, min(1.0, float(detector_efficiency)))
    if alpha <= 0.0 or det_eff <= 0.0:
        return float("inf")
    threshold = pns_gain_feasibility_eta(mu_signal)
    if threshold <= 0.0:
        return 0.0
    if det_eff <= threshold:
        return 0.0
    return float((10.0 / alpha) * np.log10(det_eff / threshold))


class PNSEve:
    """Photon-number-splitting Eve with signal-gain matching.

    The attack is applied per emitted pulse photon count ``n`` and identically to
    signal/decoy/vacuum intensities (Eve cannot distinguish intensity labels).
    """

    def __init__(
        self,
        signal_mu: float,
        target_signal_gain: float,
        p_dc: float = 1e-6,
        seed: int = 0,
    ):
        self.mu_signal = max(0.0, float(signal_mu))
        self.target_signal_gain = max(0.0, min(1.0, float(target_signal_gain)))
        self.p_dc = max(0.0, min(1.0, float(p_dc)))
        self.rng = np.random.default_rng(seed)

        self.plan = self._build_plan()

        self.pulses_seen = 0
        self.pulses_blocked_single = 0
        self.pulses_forwarded_single = 0
        self.pulses_blocked_multi = 0
        self.pulses_forwarded_multi = 0

    def _build_plan(self) -> PNSAttackPlan:
        mu = self.mu_signal
        p0 = float(np.exp(-mu))
        p1 = float(mu * np.exp(-mu))
        pm = max(0.0, 1.0 - p0 - p1)

        # Remove dark-count floor: Eve can only shape the non-dark contribution.
        target_non_dark = (self.target_signal_gain - self.p_dc) / max(1e-15, 1.0 - self.p_dc)
        target_non_dark = float(np.clip(target_non_dark, 0.0, 1.0 - p0))

        if pm > 0.0 and target_non_dark < pm:
            # Multi-photon detections alone would overshoot the honest gain:
            # drop some multi-photon pulses, block all singles.
            keep_multi = target_non_dark / pm
            keep_single = 0.0
            requires_multi_drop = True
        else:
            # Keep all multi-photon pulses and throttle singles to match gain.
            keep_multi = 1.0 if pm > 0.0 else 0.0
            keep_single = ((target_non_dark - pm) / p1) if p1 > 0.0 else 0.0
            requires_multi_drop = False

        keep_single = float(np.clip(keep_single, 0.0, 1.0))
        keep_multi = float(np.clip(keep_multi, 0.0, 1.0))

        return PNSAttackPlan(
            mu_signal=mu,
            target_gain=self.target_signal_gain,
            keep_single=keep_single,
            keep_multi=keep_multi,
            p_single=p1,
            p_multi=pm,
            nonempty_probability=1.0 - p0,
            requires_multi_drop=requires_multi_drop,
        )

    def intercept_photon_number(self, n: int) -> tuple[int, bool]:
        """Return forwarded photon count and whether Eve learns the sifted bit.

        For n>=2: split one photon and (probabilistically) forward n-1 to Bob; Eve
        stores the split photon and learns the bit after basis reconciliation.
        For n=1: probabilistically forward or block the pulse for gain matching.
        """
        self.pulses_seen += 1
        n = int(max(0, n))
        if n <= 0:
            return 0, False
        if n == 1:
            if self.rng.random() < self.plan.keep_single:
                self.pulses_forwarded_single += 1
                return 1, False
            self.pulses_blocked_single += 1
            return 0, False

        if self.rng.random() < self.plan.keep_multi:
            self.pulses_forwarded_multi += 1
            return n - 1, True
        self.pulses_blocked_multi += 1
        return 0, False

    @property
    def stats(self) -> dict:
        return {
            "eve_model": "pns",
            "target_signal_gain": self.plan.target_gain,
            "p_single": self.plan.p_single,
            "p_multi": self.plan.p_multi,
            "keep_single": self.plan.keep_single,
            "keep_multi": self.plan.keep_multi,
            "requires_multi_drop": self.plan.requires_multi_drop,
            "pulses_seen": self.pulses_seen,
            "pulses_forwarded_single": self.pulses_forwarded_single,
            "pulses_blocked_single": self.pulses_blocked_single,
            "pulses_forwarded_multi": self.pulses_forwarded_multi,
            "pulses_blocked_multi": self.pulses_blocked_multi,
        }
