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

"""Tests for the cross-validation framework and reference BB84 model."""

import json
import subprocess
from unittest.mock import Mock

import pytest

from qne.config import ChannelConfig, ScenarioConfig
from scripts import deploy_fabric
from validation import compare
from validation.compare import backend_status, compare_results
from validation.reference_bb84 import reference_bb84
from validation.run_qfabric import run_qfabric_bb84_simulated
from validation.run_sequence import sequence_detector_parameters
from validation.scenario import ValidationResult, ValidationScenario


def _scenario(**kw):
    base = dict(name="t", distance_km=1.0, attenuation_db_per_km=0.2,
                detector_efficiency=0.8, dark_count_rate_hz=10.0,
                polarization_fidelity=0.98, num_photons=50_000, seed=7)
    base.update(kw)
    return ValidationScenario(**base)


class TestReferenceModel:
    def test_qber_matches_misalignment(self):
        """Reference QBER ≈ (1 - fidelity)/2."""
        r = reference_bb84(_scenario(polarization_fidelity=0.96), platform="ref")
        assert r.sifted_bits > 0
        assert abs(r.qber - 0.02) < 0.005  # expected 0.02

    def test_ideal_fidelity_zero_qber(self):
        r = reference_bb84(_scenario(polarization_fidelity=1.0), platform="ref")
        assert r.qber < 0.002


class TestQFabricAgreesWithReference:
    def test_qfabric_matches_reference_qber(self):
        """The QFabric emulator and the independent reference agree on QBER."""
        sc = _scenario()
        qf = run_qfabric_bb84_simulated(sc)
        ref = reference_bb84(sc, platform="ref")
        # Two independently-written codepaths, same physics → close QBER.
        assert abs(qf.qber - ref.qber) < 0.01


class TestBackendStatus:
    def test_unavailable_is_skipped(self):
        r = ValidationResult(platform="sequence", scenario_name="t",
                             extra={"error": "not installed"})
        assert backend_status(r)[0] == "unavailable"

    def test_zero_sifted_is_no_data(self):
        r = ValidationResult(platform="sequence", scenario_name="t", sifted_bits=0)
        assert backend_status(r)[0] == "no_data"

    def test_real_result_is_ok(self):
        r = ValidationResult(platform="qfabric", scenario_name="t",
                             sifted_bits=100, qber=0.01)
        assert backend_status(r)[0] == "ok"

    def test_timeout_status(self):
        r = ValidationResult(platform="sequence", scenario_name="t", status="TIMEOUT",
                             extra={"reason": "deadline"})
        assert backend_status(r) == ("timeout", "deadline")


class TestBackendExecutionBounds:
    def test_subprocess_timeout_returns_timeout_status(self, monkeypatch):
        monkeypatch.setattr(compare.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired(
            cmd=["python"], timeout=3,
        )))
        result = compare.run_backend_subprocess(
            "python", "validation.run_sequence", "sequence", _scenario(), timeout=3,
        )
        assert result.status == "TIMEOUT"
        assert "3s" in result.extra["reason"]

    def test_missing_node_venv_is_skipped_quickly(self):
        node = Mock()
        node.execute.return_value = (
            "___QFABRIC_BACKEND_MISSING___.venv-nsq/bin/python\n", "",
        )
        result = compare.run_backend_on_node(
            node, ".venv-nsq/bin/python", "validation.run_netsquid", "netsquid",
            timeout=12,
        )
        assert result.status == "SKIPPED"
        assert "does not exist" in result.extra["reason"]
        command = node.execute.call_args.args[0]
        assert "timeout --kill-after=10s 12s" in command
        assert node.execute.call_args.kwargs["timeout"] == 32

    def test_measured_pulse_budget_is_passed_to_all_references(self, monkeypatch):
        seen = []

        def fake_backend(_python, _module, platform, scenario, timeout=900.0):
            seen.append((platform, scenario.num_photons))
            return ValidationResult(platform=platform, scenario_name=scenario.name,
                                    photons_sent=scenario.num_photons, sifted_bits=1)

        monkeypatch.setattr(compare, "SEQUENCE_PYTHON", "/seq/python")
        monkeypatch.setattr(compare, "NETSQUID_PYTHON", "/nsq/python")
        monkeypatch.setattr(compare, "run_backend_subprocess", fake_backend)
        measured = ValidationResult(platform="qfabric", scenario_name="t",
                                    photons_sent=12_345, sifted_bits=10)
        results = compare.run_all_platforms(_scenario(num_photons=99), measured)
        assert [r.photons_sent for r in results] == [12_345, 12_345, 12_345]
        assert seen == [("sequence", 12_345), ("netsquid", 12_345)]


class TestThreeWayComparison:
    @pytest.mark.parametrize("results", [
        [],
        [ValidationResult(platform="qfabric", scenario_name="t", sifted_bits=100)],
    ])
    def test_no_pairs_is_inconclusive(self, results):
        comp = compare_results(results)
        assert comp["comparisons"] == []
        assert comp["inconclusive"]
        assert not comp["all_passed"]

    def test_three_ok_backends_produce_three_pairs(self):
        results = [
            ValidationResult(platform="qfabric", scenario_name="t", sifted_bits=1000, qber=0.010),
            ValidationResult(platform="sequence", scenario_name="t", sifted_bits=1000, qber=0.011),
            ValidationResult(platform="netsquid", scenario_name="t", sifted_bits=1000, qber=0.009),
        ]
        comp = compare_results(results)
        assert len(comp["comparisons"]) == 3
        assert not comp["inconclusive"]
        assert comp["all_passed"]

    @pytest.mark.parametrize("scenarios", [[], [_scenario()]])
    def test_inconclusive_sweep_exits_nonzero(self, scenarios, monkeypatch, capsys):
        monkeypatch.setattr(compare.sys, "argv", ["compare", "sweep_distance.yml"])
        monkeypatch.setattr(ValidationScenario, "load_sweep", Mock(return_value=scenarios))
        monkeypatch.setattr(compare, "run_all_platforms", Mock(return_value=[]))
        with pytest.raises(SystemExit) as error:
            compare.main()
        assert error.value.code == 1
        assert "INCONCLUSIVE" in capsys.readouterr().out


class TestSharedLossModel:
    @pytest.mark.parametrize("distance_km", [0, 0.01, 1, 5, 10, 100, 10_000])
    def test_helpers_match_config(self, distance_km):
        config = ScenarioConfig(channel=ChannelConfig(
            distance_km=distance_km, attenuation_db_per_km=0.2,
        ))
        assert deploy_fabric.loss_probability(distance_km, 0.2) == config.loss_probability
        assert _scenario(distance_km=distance_km).expected_loss_probability == config.loss_probability

    def test_sequence_dark_counts_are_translated_to_the_gate_window(self):
        scenario = _scenario(distance_km=100, dark_count_rate_hz=100_000,
                             detection_window_seconds=1e-9, mean_photon_num=1.0)
        mapping = sequence_detector_parameters(scenario, frequency_hz=80e6)
        assert mapping["dark_probability_per_gate"] == pytest.approx(1e-4)
        assert mapping["dark_rate_per_detector_hz"] == pytest.approx(4000.0)
        assert scenario.expected_gate_qber == pytest.approx(0.016073, abs=1e-5)


class TestFabricLossUpdates:
    @pytest.mark.parametrize("action_data, threshold", [
        ("0x0, 0x1", 0),
        ("0xabc, 0x1", 0xABC),
        ("0XABC, 0x1", 0xABC),
        ("193273528, 1", 193273528),
        ("0xffffffff, 0x1", 2**32 - 1),
    ])
    def test_verify_numeric_action_data(self, action_data, threshold):
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        switch.get_interface.return_value.get_mac.return_value = "02:00:00:00:00:02"
        switch.execute.side_effect = [
            ("bmv2\n", ""),
            ("", ""),
            (f"Action entry: Ingress.set_channel_params - {action_data}\n", ""),
        ]
        deploy_fabric.set_channel_loss(slice_obj, threshold)
        assert "table_modify" in switch.execute.call_args_list[1].args[0]
        assert "sudo docker exec -i bmv2 simple_switch_CLI" in switch.execute.call_args.args[0]

    @pytest.mark.parametrize("dump", [
        "Action entry: port_forward - 0xabc\n",
        "Action entry: set_channel_params - 0x1abc, 1\n",
        "Entry handle: 2748\nAction entry: set_channel_params - 0, 1\n",
        "",
    ])
    def test_missing_threshold_fails(self, dump):
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        switch.get_interface.return_value.get_mac.return_value = "02:00:00:00:00:02"
        switch.execute.side_effect = [("", ""), ("", ""), (dump, "")]
        with pytest.raises(RuntimeError, match="did not take"):
            deploy_fabric.set_channel_loss(slice_obj, 0xABC)

    def test_running_container_is_reused(self, monkeypatch):
        monkeypatch.delenv("QFABRIC_BMV2_IMAGE", raising=False)
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        switch.get_interface.return_value.get_mac.return_value = "02:00:00:00:00:02"
        def fake_execute(command, **kwargs):
            if "docker ps" in command:
                return "bmv2\n", ""
            if "table_dump" in command:       # the add landed: dump shows 123 = 0x7b
                return "Action entry: PhotonIngress.set_channel_params - 0x7b, 0x1\n", ""
            return "/home/test\n", ""
        switch.execute.side_effect = fake_execute
        deploy_fabric.configure_switch(slice_obj, 123)
        commands = [call.args[0] for call in switch.execute.call_args_list]
        assert not any(
            forbidden in command for command in commands
            for forbidden in ("docker run", "pkill", "p4c-bm2-ss", "systemctl")
        )
        table_commands = [command for command in commands if "table_add" in command]
        assert len(table_commands) == 5
        assert all("sudo docker exec -i bmv2 simple_switch_CLI" in cmd for cmd in table_commands)

    def test_running_container_is_rebuilt_when_p4_sources_are_newer(self, monkeypatch):
        """upload_project refreshed p4/bmv2 after the container started: reusing it
        would keep the old data plane, so configure_switch recompiles and restarts
        with the container's own image (no QFABRIC_BMV2_IMAGE needed)."""
        monkeypatch.delenv("QFABRIC_BMV2_IMAGE", raising=False)
        monkeypatch.setattr(deploy_fabric.time, "sleep", lambda *_: None)
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        switch.get_interface.return_value.get_mac.return_value = "02:00:00:00:00:02"

        def fake_execute(command, **kwargs):
            if "docker ps" in command:
                return "bmv2\n", ""
            if "echo STALE" in command:
                return "STALE\n", ""
            if "docker inspect" in command:
                return "ghcr.io/kthare10/qfabric-bmv2:latest\n", ""
            if "pgrep -a simple_switch" in command:
                return "1 simple_switch --interface 0@eth0\n", ""
            if "table_dump" in command:
                return "Action entry: PhotonIngress.set_channel_params - 0x7b, 0x1\n", ""
            return "/home/test\n", ""
        switch.execute.side_effect = fake_execute
        deploy_fabric.configure_switch(slice_obj, 123)
        commands = [call.args[0] for call in switch.execute.call_args_list]
        assert any("p4c-bm2-ss" in c and "qfabric-bmv2:latest" in c for c in commands)
        assert any("docker run -d --name bmv2" in c and "ip link del br-qne" in c for c in commands)
        assert not any("systemctl" in c for c in commands)      # never the source-build path

    def test_reused_container_gets_the_new_threshold_by_modify(self, monkeypatch):
        """On a reused container the photon entry exists, so table_add is rejected;
        configure_switch must notice the stale dump and table_modify the threshold."""
        monkeypatch.delenv("QFABRIC_BMV2_IMAGE", raising=False)
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        switch.get_interface.return_value.get_mac.return_value = "02:00:00:00:00:02"
        state = {"thr": "0xabc"}                       # what the switch currently holds

        def fake_execute(command, **kwargs):
            if "docker ps" in command:
                return "bmv2\n", ""
            if "table_modify quantum_channel_params" in command:
                state["thr"] = "0x7b"
            if "table_dump" in command:
                return f"Action entry: PhotonIngress.set_channel_params - {state['thr']}, 0x1\n", ""
            return "/home/test\n", ""
        switch.execute.side_effect = fake_execute
        deploy_fabric.configure_switch(slice_obj, 123)
        commands = [call.args[0] for call in switch.execute.call_args_list]
        assert any("table_modify quantum_channel_params set_channel_params 0 123" in c for c in commands)
        assert state["thr"] == "0x7b"

    def test_get_channel_loss_reads_the_installed_threshold(self):
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        real_dump = (
            "TABLE ENTRIES\n**********\nDumping entry 0x0\nMatch key:\n"
            "* photon.wavelength   : EXACT     00\n"
            "Action entry: PhotonIngress.set_channel_params - 0b859b1b, 01, 1e987c47c42d, 2226555ee928\n"
            "==========\nDumping default entry\nAction entry: PhotonIngress.drop_photon - \n")
        switch.execute.side_effect = lambda command, **kwargs: (
            "bmv2\n" if "docker ps" in command else real_dump, "")
        assert deploy_fabric.get_channel_loss(slice_obj) == 0x0B859B1B
        switch.execute.side_effect = lambda command, **kwargs: ("Dumping default entry\n", "")
        with pytest.raises(RuntimeError, match="configure_switch first"):
            deploy_fabric.get_channel_loss(slice_obj)

    def test_threshold_readback_is_hex_when_the_line_proves_it_and_refuses_to_guess(self):
        """The CLI prints unprefixed hex; an all-digit threshold token must not be
        read as decimal when the MACs on the same line show the line is hex, and
        must be refused (not guessed) when nothing disambiguates it."""
        hex_line = ("Dumping entry 0x0\nMatch key:\n* photon.wavelength : EXACT 00\n"
                    "Action entry: PhotonIngress.set_channel_params - 10000000, 01, 1e987c47c42d, 2226555ee928\n")
        assert deploy_fabric._entry_thresholds(hex_line) == [(0, 0x10000000)]
        digits_only = ("Dumping entry 0x0\nMatch key:\n* photon.wavelength : EXACT 00\n"
                       "Action entry: PhotonIngress.set_channel_params - 10000000, 01, 020000000011, 020000000002\n")
        with pytest.raises(deploy_fabric.AmbiguousThresholdError):
            deploy_fabric._entry_thresholds(digits_only)
        # two wavelengths: the requested one is returned, not the first listed
        two = ("Dumping entry 0x0\nMatch key:\n* photon.wavelength : EXACT 01\n"
               "Action entry: PhotonIngress.set_channel_params - 0000abcd, 01, 1e987c47c42d, 2226555ee928\n"
               "Dumping entry 0x1\nMatch key:\n* photon.wavelength : EXACT 00\n"
               "Action entry: PhotonIngress.set_channel_params - 0b859b1b, 01, 1e987c47c42d, 2226555ee928\n")
        assert deploy_fabric._entry_thresholds(two) == [(1, 0xABCD), (0, 0x0B859B1B)]
        # several entries without match keys cannot be attributed: refuse, do not pick one
        slice_obj = Mock()
        switch = slice_obj.get_node.return_value
        switch.execute.side_effect = lambda command, **kwargs: (
            "bmv2\n" if "docker ps" in command else
            "Dumping entry 0x0\nAction entry: PhotonIngress.set_channel_params - 0000abcd, 01, 1e987c47c42d, 2226555ee928\n"
            "Dumping entry 0x1\nAction entry: PhotonIngress.set_channel_params - 0b859b1b, 01, 1e987c47c42d, 2226555ee928\n", "")
        with pytest.raises(RuntimeError, match="configure_switch first"):
            deploy_fabric.get_channel_loss(slice_obj)

    def test_sweep_configures_once_and_records_failures(self, tmp_path, monkeypatch):
        scenarios_dir = tmp_path / "validation" / "scenarios"
        scenarios_dir.mkdir(parents=True)
        (scenarios_dir / "sweep_distance.yml").write_text(
            "sweep:\n  parameter: distance_km\n  values: [1, 10]\n",
        )
        monkeypatch.setattr(deploy_fabric, "PROJECT_DIR", tmp_path)
        calls = Mock()
        calls.configure.return_value = ("alice", "bob", "switch_a", "switch_b", "eth0", "eth1")
        calls.run.side_effect = [RuntimeError("BB84 failed"), None]
        monkeypatch.setattr(deploy_fabric, "configure_switch", calls.configure)
        monkeypatch.setattr(deploy_fabric, "set_channel_loss", calls.loss)
        monkeypatch.setattr(deploy_fabric, "run_bb84", calls.run)
        rows = deploy_fabric.run_all_scenarios_on_fabric(
            Mock(), cross_validate=False, reps=1,
        )

        assert [call[0] for call in calls.mock_calls] == [
            "configure", "loss", "run", "loss", "run",
        ]
        thresholds = [ScenarioConfig(channel=ChannelConfig(distance_km=distance)).loss_threshold_u32
                      for distance in (1, 10)]
        assert calls.configure.call_args.args[1] == thresholds[0]
        assert [call.args[1] for call in calls.loss.call_args_list] == thresholds
        assert rows[0]["error"] == "BB84 failed"
        assert "Traceback (most recent call last)" in rows[0]["traceback"]
        assert "RuntimeError: BB84 failed" in rows[0]["traceback"]
        assert "error" not in rows[1]
        assert "traceback" not in rows[1]
        assert json.loads((tmp_path / "results" / "all_scenarios.json").read_text()) == rows

    def test_resume_skips_completed_point(self, tmp_path, monkeypatch):
        scenarios_dir = tmp_path / "validation" / "scenarios"
        scenarios_dir.mkdir(parents=True)
        (scenarios_dir / "sweep_distance.yml").write_text(
            "sweep:\n  parameter: distance_km\n  values: [1]\n",
        )
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        done = {"key": "sweep_distance:distance_km=1:rep=0",
                "group": "sweep_distance", "scenario": "distance_km=1", "rep": 0,
                "distance_km": 1, "attenuation_db_per_km": 0.2,
                "polarization_fidelity": 1.0, "backends": []}
        (results_dir / "all_scenarios.json").write_text(json.dumps([done]))
        monkeypatch.setattr(deploy_fabric, "PROJECT_DIR", tmp_path)
        configure = Mock()
        run = Mock()
        monkeypatch.setattr(deploy_fabric, "configure_switch", configure)
        monkeypatch.setattr(deploy_fabric, "run_bb84", run)

        rows = deploy_fabric.run_all_scenarios_on_fabric(
            Mock(), cross_validate=False, reps=1,
        )

        assert rows == [done]
        configure.assert_not_called()
        run.assert_not_called()
