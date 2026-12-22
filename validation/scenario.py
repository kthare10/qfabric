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

"""Shared validation scenario definition.

Provides a platform-neutral scenario description that can be mapped
to QFabric, SeQUeNCe, and NetSquid parameter spaces.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
from typing import Any

import yaml

from qne.config import ChannelConfig, ScenarioConfig


@dataclass
class ValidationScenario:
    """Platform-independent scenario for cross-validation.

    This maps to equivalent configurations in QFabric (P4 + Python),
    SeQUeNCe, and NetSquid.
    """
    name: str
    distance_km: float
    attenuation_db_per_km: float = 0.2
    detector_efficiency: float = 0.8
    dark_count_rate_hz: float = 10.0
    detection_window_seconds: float = 1e-9
    polarization_fidelity: float = 1.0
    mean_photon_num: float = 1.0
    num_photons: int = 100_000
    sample_fraction: float = 0.1
    seed: int = 42

    @property
    def expected_loss_probability(self) -> float:
        """Fiber loss: P(loss) = 1 - 10^(-alpha*L/10)."""
        return ScenarioConfig(channel=ChannelConfig(
            distance_km=self.distance_km,
            attenuation_db_per_km=self.attenuation_db_per_km,
        )).loss_probability

    @property
    def expected_signal_click_probability(self) -> float:
        """Weak-coherent signal yield for one pulse: 1-exp(-eta*mu)."""
        transmission = 1.0 - self.expected_loss_probability
        eta_mu = self.detector_efficiency * transmission * self.mean_photon_num
        return 1.0 - math.exp(-eta_mu)

    @property
    def expected_gate_qber(self) -> float:
        """Analytical gated-detector QBER used to diagnose backend mappings.

        e = (e0*Y0 + e_det*(1-exp(-eta*mu))) / Q, with e0=1/2,
        e_det=(1-F)/2, Y0=dark_rate*window, and Q=Y0+signal.
        """
        y0 = self.dark_count_rate_hz * self.detection_window_seconds
        signal = self.expected_signal_click_probability
        gain = y0 + signal
        if gain <= 0:
            return 0.0
        e_det = (1.0 - self.polarization_fidelity) / 2.0
        return (0.5 * y0 + e_det * signal) / gain

    def to_flat_dict(self) -> dict[str, Any]:
        """Flat dict (keys == field names) so it round-trips through from_yaml().

        Used to hand a scenario to a backend running in a separate Python env.
        """
        return {
            "name": self.name,
            "distance_km": self.distance_km,
            "attenuation_db_per_km": self.attenuation_db_per_km,
            "detector_efficiency": self.detector_efficiency,
            "dark_count_rate_hz": self.dark_count_rate_hz,
            "detection_window_seconds": self.detection_window_seconds,
            "polarization_fidelity": self.polarization_fidelity,
            "mean_photon_num": self.mean_photon_num,
            "num_photons": self.num_photons,
            "sample_fraction": self.sample_fraction,
            "seed": self.seed,
        }

    @classmethod
    def from_yaml(cls, path: str | Path) -> ValidationScenario:
        """Load from a YAML file.

        Supports both flat format (ValidationScenario fields directly)
        and nested format (ScenarioConfig-style with channel/detector/protocol sections).
        """
        with open(path) as f:
            data = yaml.safe_load(f)

        # Detect nested ScenarioConfig format
        if "channel" in data or "detector" in data or "protocol" in data:
            channel = data.get("channel", {})
            detector = data.get("detector", {})
            protocol = data.get("protocol", {})
            return cls(
                name=data.get("name", "default"),
                distance_km=channel.get("distance_km", 1.0),
                attenuation_db_per_km=channel.get("attenuation_db_per_km", 0.2),
                polarization_fidelity=channel.get("polarization_fidelity", 1.0),
                detector_efficiency=detector.get("efficiency", 0.8),
                dark_count_rate_hz=detector.get("dark_count_rate", 10.0),
                detection_window_seconds=detector.get("detection_window", 1e-9),
                mean_photon_num=protocol.get("mean_photon_num", 1.0),
                num_photons=protocol.get("num_photons", 100_000),
                sample_fraction=protocol.get("sample_fraction", 0.1),
                seed=data.get("seed", 42),
            )

        return cls(**data)

    @classmethod
    def load_sweep(cls, path: str | Path) -> list[ValidationScenario]:
        """Load a sweep YAML that defines multiple scenarios.

        Expected format:
            sweep:
                parameter: distance_km
                values: [1, 5, 10, 20, 50, 100]
            base:
                attenuation_db_per_km: 0.2
                detector_efficiency: 0.8
                ...
        """
        with open(path) as f:
            data = yaml.safe_load(f)

        sweep_cfg = data["sweep"]
        param = sweep_cfg["parameter"]
        values = sweep_cfg["values"]
        base = data.get("base", {})

        scenarios = []
        for val in values:
            kwargs = dict(base)
            kwargs[param] = val
            kwargs.setdefault("name", f"{param}={val}")
            scenarios.append(cls(**kwargs))
        return scenarios


@dataclass
class ValidationResult:
    """Results from running a scenario on one platform."""
    platform: str  # "qfabric", "sequence", or "netsquid"
    scenario_name: str
    status: str = "OK"
    photons_sent: int = 0
    photons_received: int = 0
    sifted_bits: int = 0
    qber: float = 0.0
    raw_key_rate: float = 0.0
    secure_key_rate: float = 0.0
    elapsed_seconds: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "scenario_name": self.scenario_name,
            "status": self.status,
            "photons_sent": self.photons_sent,
            "photons_received": self.photons_received,
            "sifted_bits": self.sifted_bits,
            "qber": self.qber,
            "raw_key_rate": self.raw_key_rate,
            "secure_key_rate": self.secure_key_rate,
            "elapsed_seconds": self.elapsed_seconds,
            **self.extra,
        }

    def to_payload(self) -> dict[str, Any]:
        """JSON-safe dict that keeps `extra` nested, for cross-process transfer."""
        return {
            "platform": self.platform,
            "scenario_name": self.scenario_name,
            "status": self.status,
            "photons_sent": self.photons_sent,
            "photons_received": self.photons_received,
            "sifted_bits": self.sifted_bits,
            "qber": self.qber,
            "raw_key_rate": self.raw_key_rate,
            "secure_key_rate": self.secure_key_rate,
            "elapsed_seconds": self.elapsed_seconds,
            "extra": self.extra,
        }

    @classmethod
    def from_payload(cls, d: dict[str, Any]) -> ValidationResult:
        """Reconstruct from a to_payload() dict (e.g. a subprocess backend's output)."""
        d = dict(d)
        known = {
            "platform", "scenario_name", "status", "photons_sent", "photons_received",
            "sifted_bits", "qber", "raw_key_rate", "secure_key_rate",
            "elapsed_seconds", "extra",
        }
        return cls(**{k: v for k, v in d.items() if k in known})
