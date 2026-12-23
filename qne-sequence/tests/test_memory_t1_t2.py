"""Anisotropic memory noise: separate T1 (relaxation) and T2 (dephasing)."""

from __future__ import annotations

import math

import pytest

from qne_sequence.quantum_state_service import QuantumStateService, memory_predictions

Z, X = 0.0, math.pi / 2


def _qber(svc, n, w, dt, angle):
    pairs = svc.create_pairs(n, fidelity=w, current_time=0.0)
    err = 0
    for a, b in zip(pairs["a_ids"], pairs["b_ids"]):
        abit = svc.measure(int(a), angle, current_time=0.0)
        bbit = svc.measure(int(b), angle, current_time=dt)
        err += (abit != bbit)
    return err / n


def _within_3sigma(q_obs, q_pred, n):
    sigma = math.sqrt(max(q_pred * (1.0 - q_pred), 1e-12) / n)
    return abs(q_obs - q_pred) <= 3.0 * sigma


def test_t1_equal_t2_is_draw_for_draw_identical_to_isotropic_model():
    for angle in (Z, X, math.pi / 4):
        legacy = QuantumStateService(seed=5, memory_t2=0.2)
        explicit = QuantumStateService(seed=5, memory_t2=0.2, memory_t1=0.2)
        out_l = [_qber(legacy, 2000, 0.95, 0.05, angle)]
        out_e = [_qber(explicit, 2000, 0.95, 0.05, angle)]
        assert out_l == out_e


@pytest.mark.parametrize("t1,t2", [(math.inf, 0.3), (0.5, 0.3), (0.3, 0.3), (0.2, 0.4)])
def test_per_basis_qber_follows_t1_on_z_and_t2_on_x(t1, t2):
    w, dt, n = 0.96, 0.08, 20000
    for angle, t in ((Z, t1), (X, t2)):
        svc = QuantumStateService(seed=31, memory_t2=t2, memory_t1=t1)
        q_pred = (1.0 - w * math.exp(-dt / t)) / 2.0
        assert _within_3sigma(_qber(svc, n, w, dt, angle), q_pred, n), (angle, t1, t2)


def test_pure_dephasing_leaves_z_basis_untouched():
    w, dt, n = 0.97, 0.5, 20000
    svc = QuantumStateService(seed=2, memory_t2=0.1, memory_t1=math.inf)
    q_z = _qber(svc, n, w, dt, Z)
    assert _within_3sigma(q_z, (1.0 - w) / 2.0, n)
    q_x = _qber(QuantumStateService(seed=2, memory_t2=0.1, memory_t1=math.inf), n, w, dt, X)
    assert q_x > 0.45          # exp(-5) leaves X nearly random


def test_swap_composes_correlators_per_basis():
    """One-station chain inside the service: both link pairs wait, then a BSM and
    the heralded correction. <ZZ> and <XX> must each multiply along the chain."""
    w, n, t1, t2 = 0.97, 16000, 0.4, 0.15
    d_swap, d_bob = 0.03, 0.06
    for angle, key in ((Z, "qber_z_pred_eff"), (X, "qber_x_pred_eff")):
        svc = QuantumStateService(seed=77, memory_t2=t2, memory_t1=t1)
        err = 0
        waits = []
        for _ in range(n):
            made = svc.create_pairs(2, fidelity=w, current_time=0.0)
            (a1, b1), (a2, b2) = zip(made["a_ids"], made["b_ids"])
            abit = svc.measure(int(a1), angle, current_time=0.0)
            m1, m2 = svc.bell_measure(int(b1), int(a2), current_time=d_swap)
            if m1 or m2:
                svc.apply_correction(int(b2), x=int(m2), z=int(m1))
            bbit = svc.measure(int(b2), angle, current_time=d_bob)
            err += (abit != bbit)
            waits.append(2 * d_swap + d_bob)
        pred = memory_predictions(svc, w * w, waits, "bbm92")[key]
        assert _within_3sigma(err / n, pred, n), (angle, err / n, pred)


def test_predictions_reduce_to_single_t_model():
    svc = QuantumStateService(seed=0, memory_t2=1.0)
    w, waits = 0.95 ** 2, [0.12, 0.16]
    p = memory_predictions(svc, w, waits, "bbm92")
    w_eff = sum(w * math.exp(-t) for t in waits) / len(waits)
    assert p["werner_w_eff"] == pytest.approx(w_eff)
    assert p["qber_pred_eff"] == pytest.approx((1.0 - w_eff) / 2.0)
    assert p["chsh_pred_eff"] == pytest.approx(2.0 * math.sqrt(2.0) * w_eff)
    assert p["corr_zz_eff"] == pytest.approx(p["corr_xx_eff"])


def test_predictions_split_by_basis_for_dephasing():
    svc = QuantumStateService(seed=0, memory_t2=0.5, memory_t1=math.inf)
    p = memory_predictions(svc, 0.9, [0.25], "bbm92")
    cx = 0.9 * math.exp(-0.5)
    assert p["qber_z_pred_eff"] == pytest.approx(0.05)
    assert p["qber_x_pred_eff"] == pytest.approx((1.0 - cx) / 2.0)
    assert p["qber_pred_eff"] == pytest.approx((0.05 + (1.0 - cx) / 2.0) / 2.0)
    e91 = memory_predictions(svc, 0.9, [0.25], "e91")
    e_diag = (0.9 + cx) / 2.0
    assert e91["qber_pred_eff"] == pytest.approx(((1 - e_diag) / 2 + (1 - cx) / 2) / 2)
    assert e91["chsh_pred_eff"] == pytest.approx(math.sqrt(2.0) * (0.9 + cx))


def test_unphysical_and_invalid_t1_rejected():
    with pytest.raises(ValueError):
        QuantumStateService(memory_t2=1.0, memory_t1=0.4)      # T2 > 2 T1
    with pytest.raises(ValueError):
        QuantumStateService(memory_t2=1.0, memory_t1=-1.0)
    with pytest.raises(ValueError):
        QuantumStateService(memory_t2=1.0, memory_t1=0.0)
    with pytest.raises(ValueError):
        QuantumStateService(memory_t2=1.0, memory_t1=float("nan"))
    with pytest.raises(ValueError):
        QuantumStateService(memory_t1=0.5)                   # T1 without T2


def test_cli_rejects_invalid_t1_instead_of_falling_back():
    import os
    import subprocess
    import sys
    pkg = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg + os.pathsep + env.get("PYTHONPATH", "")
    for t1 in ("-1", "0"):
        proc = subprocess.run(
            [sys.executable, "-m", "qne_sequence.node_runner", "--role", "alice",
             "--name", "alice", "--protocol", "repeater", "--host", "127.0.0.1",
             "--port", "1", "--memory-t2", "1.0", "--memory-t1", t1,
             "--time-authority", "unused:1"],
            cwd=pkg, env=env, capture_output=True, text=True, timeout=60)
        assert proc.returncode != 0 and "memory_t1 must be > 0" in proc.stderr, proc.stderr


def test_three_node_chain_pure_dephasing_splits_qber_by_basis():
    """Real processes: --memory-t1 inf keeps the Z basis at (1-w^2)/2 while the
    X basis follows exp(-4d/T2); the summary carries both predictions."""
    import json
    import os
    import subprocess
    import sys

    import socket
    PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
    except PermissionError:
        pytest.skip("loopback sockets are not permitted in this environment")

    w, t2, delay_ps, port = 0.97, 0.2, 20_000_000_000, 57741     # d = 20 ms
    env = dict(os.environ)
    env["PYTHONPATH"] = PKG_DIR + os.pathsep + env.get("PYTHONPATH", "")
    procs = {}
    for role, seed in (("bob", 2), ("repeater", 3), ("alice", 1)):
        procs[role] = subprocess.Popen(
            [sys.executable, "-m", "qne_sequence.node_runner", "--role", role,
             "--name", role, "--protocol", "repeater", "--host", "127.0.0.1",
             "--port", str(port), "--num-pairs", "8000", "--fidelity", str(w),
             "--sample-fraction", "0.5", "--seed", str(seed),
             "--channel-delay", str(delay_ps), "--memory-t2", str(t2),
             "--memory-t1", "inf", "--time-authority", "unused:1"],
            cwd=PKG_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out = {}
    try:
        for who, proc in procs.items():
            stdout, stderr = proc.communicate(timeout=120)
            line = next((ln for ln in stdout.strip().splitlines() if ln.startswith("{")), "")
            assert line, f"no JSON from {who}.\nstderr:\n{stderr}"
            out[who] = json.loads(line)
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.kill()

    a = out["alice"]
    wait = 4.0 * delay_ps * 1e-12
    assert a["mean_modeled_wait_s"] == pytest.approx(wait, abs=1e-9)
    assert a["t1_mem"] == math.inf
    q_z, q_x = (1.0 - w * w) / 2.0, (1.0 - w * w * math.exp(-wait / t2)) / 2.0
    assert a["qber_z_pred_eff"] == pytest.approx(q_z)
    assert a["qber_x_pred_eff"] == pytest.approx(q_x)
    by = a["qber_by_basis"]
    for code, q in (("0", q_z), ("2", q_x)):
        assert _within_3sigma(by[code]["qber"], q, by[code]["n"]), (code, by[code], q)
    assert out["bob"]["qber_by_basis"] == by          # the summary reaches Bob
