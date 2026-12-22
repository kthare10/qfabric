"""Memory decoherence on entanglement paths."""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
from dataclasses import asdict

import pytest

from qne_sequence.e91 import run_session
from qne_sequence.quantum_state_service import QuantumStateService

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _socket_listen_allowed() -> bool:
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
        return True
    except PermissionError:
        return False


def test_memory_t2_none_matches_legacy_exactly_for_fixed_seed():
    kwargs = dict(num_pairs=3000, fidelity=0.97, mode="bbm92",
                  sample_fraction=0.2, alice_seed=11, bob_seed=22)
    legacy = asdict(run_session(QuantumStateService(seed=7), **kwargs))
    none_t2 = asdict(run_session(QuantumStateService(seed=7, memory_t2=None), **kwargs))
    zero_t2 = asdict(run_session(QuantumStateService(seed=7, memory_t2=0.0), **kwargs))
    assert none_t2 == legacy == zero_t2


def test_fixed_wait_qber_matches_werner_decay_law_within_3sigma():
    w = 0.94
    dt = 0.040
    t_mem = 0.30
    n = 24000

    svc = QuantumStateService(seed=101, memory_t2=t_mem)
    pairs = svc.create_pairs(n, fidelity=w, current_time=0.0)
    a_ids, b_ids = pairs["a_ids"], pairs["b_ids"]

    err = 0
    for a, b in zip(a_ids, b_ids):
        abit = svc.measure(int(a), 0.0, current_time=0.0)
        bbit = svc.measure(int(b), 0.0, current_time=dt)
        err += (abit != bbit)

    q_obs = err / n
    q_pred = (1.0 - w * math.exp(-dt / t_mem)) / 2.0
    sigma = math.sqrt(max(q_pred * (1.0 - q_pred), 1e-12) / n)
    assert abs(q_obs - q_pred) <= 3.0 * sigma


def _spawn(role: str, port: int, *, pairs: int, fidelity: float,
           delay_ps: int, memory_t2: float, seed: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = PKG_DIR + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.Popen(
        [sys.executable, "-m", "qne_sequence.node_runner",
         "--role", role, "--name", role, "--protocol", "repeater",
         "--host", "127.0.0.1", "--port", str(port),
         "--num-pairs", str(pairs), "--fidelity", str(fidelity),
         "--sample-fraction", "0.2", "--seed", str(seed),
         "--channel-delay", str(delay_ps),
         "--memory-t2", str(memory_t2),
         "--time-authority", "unused:1"],
        cwd=PKG_DIR, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _run_three_node_chain(port: int, *, pairs: int, fidelity: float,
                          delay_ps: int, memory_t2: float) -> dict[str, dict]:
    seeds = {"alice": 1, "bob": 2, "repeater": 3}
    procs = {
        r: _spawn(r, port, pairs=pairs, fidelity=fidelity, delay_ps=delay_ps,
                  memory_t2=memory_t2, seed=seeds[r])
        for r in ("bob", "repeater", "alice")
    }
    out = {}
    try:
        for who, proc in procs.items():
            stdout, stderr = proc.communicate(timeout=120)
            line = next((ln for ln in stdout.strip().splitlines() if ln.startswith("{")), "")
            assert line, f"no JSON from {who}.\nstdout:\n{stdout}\nstderr:\n{stderr}"
            out[who] = json.loads(line)
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                proc.kill()
    return out


def test_three_node_chain_qber_rises_with_herald_delay_and_crosses_abort_threshold():
    if not _socket_listen_allowed():
        pytest.skip("loopback sockets are not permitted in this environment")

    fidelity = 0.97
    t_mem = 0.50
    delays = [0, 8_000_000_000, 40_000_000_000]   # 0, 8 ms, 40 ms
    ports = [57681, 57701, 57721]

    results = [
        _run_three_node_chain(port, pairs=5000, fidelity=fidelity,
                              delay_ps=delay, memory_t2=t_mem)
        for port, delay in zip(ports, delays)
    ]
    alice = [r["alice"] for r in results]
    qbers = [float(r["qber"]) for r in alice]
    assert qbers[0] < qbers[1] < qbers[2]

    pred = []
    for r, delay_ps in zip(alice, delays):
        # One station, Alice measures at creation (wait 0). Register accesses
        # (BSM, Bob's measurement) are untimed modeled-quantum operations, so only
        # classical messages cost delay: each station qubit waits for the swap
        # plan (d); Bob's qubit waits for plan (d) + herald (d). Total 4d.
        wait_expected = 4.0 * delay_ps * 1e-12
        assert abs(float(r["mean_modeled_wait_s"]) - wait_expected) < 1e-9
        q_theory = (1.0 - (fidelity ** 2) * math.exp(-wait_expected / t_mem)) / 2.0
        pred.append(q_theory)
        assert abs(float(r["qber_pred_eff"]) - q_theory) < 5e-4
        assert abs(float(r["qber"]) - q_theory) < 0.04

    assert pred[0] < pred[1] < pred[2]
    cross = next(i for i, q in enumerate(pred) if q > 0.11)
    assert cross > 0 and pred[cross - 1] < 0.11
    assert qbers[cross] > 0.11
