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

"""Run BB84 scenario using the SeQUeNCe simulator for cross-validation.

Requires SeQUeNCe. **Pin to the 3.11-compatible line** (`pip install 'sequence>=0.8.1,<1.0'`):
SeQUeNCe 1.0 requires Python >=3.12, but NetSquid only supports 3.10/3.11 — so to
run both simulators in one environment, use Python 3.11 with sequence 0.8.x.

This adapter drives SeQUeNCe's *actual* discrete-event QKD stack, following the
canonical BB84 example (sequence-toolbox/SeQUeNCe, example/qkd): two QKDNodes
paired with `pair_bb84_protocols`, real QuantumChannels carrying
`polarization_fidelity` (which is the QBER source), Alice's light source and
Bob's two detectors configured, and key generation kicked off by scheduling the
protocol's `push` as a timeline Event. The adapter limits that target-key API to
one pulse train and computes QBER from the resulting matched sifted bits.

Unit note: SeQUeNCe distances are in metres and attenuation in dB/m, so we pass
`distance_km*1000` and `attenuation_db_per_km/1000`.

If the installed version renames an API, the adapter fails cleanly and the backend
is reported SKIPPED with the error — it never fakes a pass.

Usage:
    python -m validation.run_sequence validation/scenarios/baseline_1km.yml
"""

from __future__ import annotations

from pathlib import Path

from validation.scenario import ValidationResult, ValidationScenario


class _KeyConsumer:
    """Minimal upper-layer protocol that records delivered keys (BB84 test pattern)."""

    def __init__(self, timeline):
        self.timeline = timeline
        self.lower_protocols = []
        self.upper_protocols = []
        self.keys = []

    def pop(self, info):  # SeQUeNCe BB84 calls pop(info) per generated key
        self.keys.append(info)

    def push(self, *args, **kwargs):
        pass

    def received_message(self, *args, **kwargs):
        pass

    def init(self):
        pass


def sequence_detector_parameters(scenario: ValidationScenario,
                                 frequency_hz: float = 80e6) -> dict[str, float]:
    """Translate QFabric's one-dark-draw-per-gate model to SeQUeNCe.

    SeQUeNCe runs independent continuous Poisson processes on two detectors, so
    each detector gets rate = (dark_rate * gate_window) * pulse_frequency / 2.
    """
    probability = scenario.dark_count_rate_hz * scenario.detection_window_seconds
    return {
        "dark_probability_per_gate": probability,
        "dark_rate_per_detector_hz": probability * frequency_hz / 2.0,
    }


def run_sequence_bb84(scenario: ValidationScenario) -> ValidationResult:
    """Execute BB84 on SeQUeNCe's native QKD stack."""
    try:
        import sequence
        from sequence.kernel.timeline import Timeline
        from sequence.kernel.event import Event
        from sequence.kernel.process import Process
        from sequence.topology.node import QKDNode
        from sequence.components.optical_channel import QuantumChannel, ClassicalChannel
        from sequence.qkd.BB84 import pair_bb84_protocols
    except ImportError as e:
        print("SeQUeNCe not installed. Install with: pip install 'sequence>=0.8.1,<1.0'")
        return ValidationResult(
            platform="sequence", scenario_name=scenario.name, status="SKIPPED",
            extra={"reason": f"sequence import failed ({e})"},
        )

    try:
        import numpy as np

        distance_m = scenario.distance_km * 1000.0
        attenuation_db_m = scenario.attenuation_db_per_km / 1000.0  # SeQUeNCe uses dB/m
        pulse_budget = scenario.num_photons
        mean_photon_num = scenario.mean_photon_num
        frequency_hz = 80e6
        # BB84 chooses a pulse-train length as keysize / mu.  Give it one train
        # whose length is the requested budget, then suppress the follow-up train
        # that its target-key API would otherwise schedule after a lossy batch.
        keysize = max(1, round(pulse_budget * mean_photon_num))
        pulse_seconds = pulse_budget / frequency_hz
        propagation_seconds = scenario.distance_km * 1000.0 / 2e8
        stop_time_ps = int((pulse_seconds + 8 * propagation_seconds + 1e-3) * 1e12)

        tl = Timeline(stop_time_ps)
        tl.show_progress = False

        alice = QKDNode("alice", tl, stack_size=1)
        bob = QKDNode("bob", tl, stack_size=1)
        alice.set_seed(scenario.seed)
        bob.set_seed(scenario.seed + 1)
        # sequence's BB84 draws basis/bit lists from the numpy GLOBAL rng
        # (BB84.py: numpy.random.choice), which node set_seed does not touch —
        # seed it too, or every run produces a different QBER.
        np.random.seed(scenario.seed)
        pair_bb84_protocols(alice.protocol_stack[0], bob.protocol_stack[0])

        # polarization_fidelity F drives the intrinsic QBER (~(1-F)/2), matching
        # QFabric's depolarizing model.
        qc0 = QuantumChannel("qc0", tl, distance=distance_m,
                             polarization_fidelity=scenario.polarization_fidelity,
                             attenuation=attenuation_db_m)
        qc1 = QuantumChannel("qc1", tl, distance=distance_m,
                             polarization_fidelity=scenario.polarization_fidelity,
                             attenuation=attenuation_db_m)
        qc0.set_ends(alice, bob.name)
        qc1.set_ends(bob, alice.name)
        # Channel polarization-noise draws go through Entity.get_generator(),
        # which falls back to a fresh UNSEEDED default_rng (sequence
        # kernel/entity.py) — node set_seed never reaches it. Give the channels
        # a seeded generator so the run is actually reproducible.
        chan_rng = np.random.default_rng(scenario.seed + 2)
        qc0.get_generator = lambda: chan_rng
        qc1.get_generator = lambda: chan_rng
        cc0 = ClassicalChannel("cc0", tl, distance=distance_m)
        cc1 = ClassicalChannel("cc1", tl, distance=distance_m)
        cc0.set_ends(alice, bob.name)
        cc1.set_ends(bob, alice.name)

        # Alice's light source (without this, no photons are emitted!).
        alice.update_lightsource_params("frequency", frequency_hz)
        alice.update_lightsource_params("mean_photon_num", mean_photon_num)
        # Bob's two detectors.
        # SeQUeNCe schedules dark counts continuously on TWO detectors. QFabric
        # instead draws one random-bit dark click per configured gate. Translate
        # Y0 = rate * gate into two continuous Poisson rates so the total expected
        # dark clicks per pulse is the same: 2*r_seq/f = Y0.
        dark_mapping = sequence_detector_parameters(scenario, frequency_hz)
        dark_probability = dark_mapping["dark_probability_per_gate"]
        sequence_dark_rate = dark_mapping["dark_rate_per_detector_hz"]
        det = {"efficiency": scenario.detector_efficiency,
               "dark_count": sequence_dark_rate,
               "time_resolution": 10, "count_rate": 50e6}
        for i in range(2):
            for name, val in det.items():
                bob.update_detector_params(i, name, val)

        # Record keys so we can count sifted material.
        consumer = _KeyConsumer(tl)
        consumer.lower_protocols.append(alice.protocol_stack[0])
        alice.protocol_stack[0].upper_protocols.append(consumer)

        # SeQUeNCe's BB84 API is target-key based. Limit both sides to one optical
        # train; the rest of the timeline remains available for basis exchange.
        alice_bb84 = alice.protocol_stack[0]
        bob_bb84 = bob.protocol_stack[0]
        original_begin = alice_bb84.begin_photon_pulse
        original_end = bob_bb84.end_photon_pulse
        calls = {"begin": 0, "end": 0}

        def begin_once():
            calls["begin"] += 1
            if calls["begin"] == 1:
                original_begin()

        def end_once():
            calls["end"] += 1
            if calls["end"] == 1:
                original_end()

        alice_bb84.begin_photon_pulse = begin_once
        bob_bb84.end_photon_pulse = end_once
        process = Process(alice_bb84, "push", [keysize, 1, stop_time_ps])
        tl.schedule(Event(0, process))

        tl.init()
        tl.run()

        alice_bits = list(getattr(alice_bb84, "key_bits", []) or [])
        bob_bits = list(getattr(bob_bb84, "key_bits", []) or [])
        sifted_bits = min(len(alice_bits), len(bob_bits))
        errors = sum(a != b for a, b in zip(alice_bits[:sifted_bits],
                                            bob_bits[:sifted_bits]))
        qber = errors / sifted_bits if sifted_bits else 0.0

        from qne.bb84 import BB84Protocol
        secure_fraction = BB84Protocol.secure_key_fraction(qber)

        light_source = alice.components[alice.protocol_stack[0].ls_name]
        emitted_photons = int(light_source.photon_counter)
        sift_yield = sifted_bits / pulse_budget if pulse_budget > 0 else 0.0
        return ValidationResult(
            platform="sequence",
            scenario_name=scenario.name,
            photons_sent=pulse_budget,
            sifted_bits=sifted_bits,
            qber=qber,
            raw_key_rate=sift_yield,                    # sifted bits per photon sent (yield)
            secure_key_rate=sift_yield * secure_fraction,
            extra={"sequence_version": getattr(sequence, "__version__", "unknown"),
                   "pulse_budget": pulse_budget,
                   "emitted_photons": emitted_photons,
                   "mean_photon_num": mean_photon_num,
                   "mean_photon_num_applied": True,
                   "source_model": "weak_coherent_poisson",
                   "detector_efficiency": scenario.detector_efficiency,
                   "polarization_fidelity": scenario.polarization_fidelity,
                   "detection_window_seconds": scenario.detection_window_seconds,
                   "configured_dark_count_rate_hz": scenario.dark_count_rate_hz,
                   "sequence_dark_count_rate_hz_per_detector": sequence_dark_rate,
                   "dark_count_probability_per_gate": dark_probability,
                   # Expected gated-model QBER:
                   # e=(0.5*Y0 + e_det*(1-exp(-eta*mu))) / (Y0+signal).
                   # Before this translation SeQUeNCe used mu=0.1 and continuous
                   # 100 kHz darks on both detectors, so it intentionally did NOT
                   # represent the same physical point as QFabric.
                   "expected_gate_qber": scenario.expected_gate_qber,
                   "sift_yield": sift_yield,
                   "qber_sample_bits": sifted_bits},  # QBER over the full key
        )
    except Exception as e:  # API drift / runtime issue → honest ERROR, never fake pass
        import traceback
        return ValidationResult(
            platform="sequence",
            scenario_name=scenario.name,
            status="ERROR",
            extra={"error": f"sequence run failed: {e}",
                   "traceback": traceback.format_exc()},
        )


def main():
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Run BB84 on SeQUeNCe for one scenario")
    parser.add_argument("scenario", help="Path to a scenario YAML (single scenario)")
    parser.add_argument("--json", dest="json_out", default=None,
                        help="Write the ValidationResult as JSON to this path ('-' for stdout). "
                             "Used by validation.compare to call this backend in its own Python env.")
    args = parser.parse_args()

    scenario = ValidationScenario.from_yaml(Path(args.scenario))
    result = run_sequence_bb84(scenario)

    if args.json_out is not None:
        payload = json.dumps(result.to_payload())
        if args.json_out == "-":
            # Sentinel-wrapped so the caller can extract it cleanly from stdout.
            print("___QFABRIC_RESULT___" + payload)
        else:
            Path(args.json_out).write_text(payload)
    else:
        print(f"=== SeQUeNCe: {scenario.name} ===")
        print(f"  QBER: {result.qber:.4f}")
        print(f"  Sifted bits: {result.sifted_bits}")
        if result.extra.get("error"):
            print(f"  ERROR: {result.extra['error']}")


if __name__ == "__main__":
    main()
