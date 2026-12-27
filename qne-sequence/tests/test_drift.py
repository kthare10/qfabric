"""Polarization drift with a compensation loop that crosses the link."""

from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys

import numpy as np
import pytest

from qne_sequence.drift import DriftChannel, DriftConfig, estimate_residual
from qne_sequence.e91 import _ANGLE
from qne_sequence.quantum_state_service import QuantumStateService
from qne_sequence.remote_qm import LogicalClock, RpcChannel

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ------------------------------------------------------------------ unit pieces

def test_linear_drift_is_exact_and_walk_variance_grows_as_sigma_squared_t():
    ch = DriftChannel(DriftConfig(omega=2.0), seed=0)
    assert ch.theta(0.0) == 0.0 and ch.theta(0.25) == pytest.approx(0.5)
    finals = []
    for seed in range(400):
        ch = DriftChannel(DriftConfig(sigma=1.5), seed=seed)
        for k in range(1, 21):
            th = ch.theta(k * 0.01)
        finals.append(th)
    var = float(np.var(finals))
    assert var == pytest.approx(1.5 ** 2 * 0.2, rel=0.2)
    with pytest.raises(ValueError):
        ch.theta(0.0)                                   # time runs forward only


@pytest.mark.parametrize("phi", [-0.6, 0.0, 0.35, 1.2])
def test_estimator_recovers_residual_from_mixed_bases(phi):
    svc = QuantumStateService(seed=3)
    rng = np.random.default_rng(1)
    made = svc.create_pairs(6000, fidelity=0.95)
    ac, ab, bc, bb = [], [], [], []
    for a, b in zip(made["a_ids"], made["b_ids"]):
        ca, cb = int(rng.choice([0, 2])), int(rng.choice([0, 2]))
        ab.append(svc.measure(int(a), _ANGLE[ca]))
        bb.append(svc.measure(int(b), _ANGLE[cb] - phi))  # channel rotation by phi
        ac.append(ca)
        bc.append(cb)
    est, n, var = estimate_residual(ac, ab, bc, bb)
    assert n == 6000 and est == pytest.approx(phi, abs=0.06)
    assert var is not None and abs(est - phi) <= 4.0 * math.sqrt(var)


def test_estimator_variance_matches_spread_over_repeats():
    """The reported var_phi must match the empirical spread of phi_hat for a
    tracking-sized sample, since the loop prediction adds it to the residual."""
    phi, w, n_pairs = 0.3, 0.9, 200
    ests, vars_ = [], []
    for rep in range(300):
        svc = QuantumStateService(seed=1000 + rep)
        rng = np.random.default_rng(rep)
        made = svc.create_pairs(n_pairs, fidelity=w)
        ac, ab, bc, bb = [], [], [], []
        for a, b in zip(made["a_ids"], made["b_ids"]):
            ca, cb = int(rng.choice([0, 2])), int(rng.choice([0, 2]))
            ab.append(svc.measure(int(a), _ANGLE[ca]))
            bb.append(svc.measure(int(b), _ANGLE[cb] - phi))
            ac.append(ca)
            bc.append(cb)
        est, _, var = estimate_residual(ac, ab, bc, bb)
        ests.append(est)
        vars_.append(var)
    assert float(np.var(ests)) == pytest.approx(float(np.mean(vars_)), rel=0.25)


def test_estimator_needs_data():
    assert estimate_residual([0], [0], [0], [0]) == (None, 1, None)


@pytest.mark.parametrize("kw", [dict(sigma=-1.0), dict(pair_rate_hz=0.0), dict(block_pairs=0),
                                dict(track_fraction=0.0), dict(track_fraction=1.0),
                                dict(omega=float("nan"))])
def test_bad_drift_config_rejected(kw):
    with pytest.raises(ValueError):
        DriftConfig(**kw)


class _Loop:
    """In-memory link pair for RpcChannel."""

    def __init__(self):
        self.peer = None
        self.on_frame = None

    def send(self, payload: bytes) -> None:
        self.peer.on_frame(payload)


def _pair(delay_ps):
    a, b = _Loop(), _Loop()
    a.peer, b.peer = b, a
    ra = RpcChannel(a, delay_ps=delay_ps, clock=LogicalClock())
    rb = RpcChannel(b, delay_ps=delay_ps, clock=LogicalClock())
    return ra, rb


def test_recv_by_holds_a_frame_still_in_flight_without_moving_the_clock():
    ra, rb = _pair(delay_ps=5_000)
    ra.clock.advance_to(10_000)
    ra.send("TRACK", {"k": 0})                         # arrives at 15_000
    ra.send("RESP", {"x": 1}, timed=False)
    assert rb.recv_by("TRACK", 14_999) is None
    assert rb.clock.ps == 0                            # no peek into the future
    assert rb.recv_kind("RESP") == {"x": 1}            # other kinds still flow, in order
    body, arr = rb.recv_by("TRACK", 15_000)
    assert body == {"k": 0} and arr == 15_000 and rb.clock.ps == 15_000


def test_recv_by_uses_named_send_time_at_zero_delay():
    ra, rb = _pair(delay_ps=0)
    ra.send("TRACK", {"t_send_ps": 7_000})
    assert rb.recv_by("TRACK", 6_999) is None
    body, arr = rb.recv_by("TRACK", 7_000)
    assert arr == 7_000 and rb.clock.ps == 7_000


def test_logical_frame_behind_the_receiver_clock_is_counted_late():
    """A frame whose modeled arrival is already behind the receiver's clock means
    the receiver executed past it: the certificate must record it, not absorb it."""
    ra, rb = _pair(delay_ps=10)
    rb.clock.advance_to(100)
    ra.send("PING", {})                                # _ts = 0, due at 10
    rb.recv("PING")
    assert rb.late_events == 1 and rb.on_time_events == 0
    assert rb.max_lateness_ps == 90 and rb.max_lateness_ns == 1
    assert rb.clock.ps == 100                          # never moves backward
    ra.clock.advance_to(200)
    ra.send("PING", {})                                # due at 210, on time
    rb.recv("PING")
    assert rb.on_time_events == 1 and rb.late_events == 1 and rb.clock.ps == 210


def test_recv_by_buffered_frame_is_not_late():
    """recv_by reads a frame that arrived by the query time and waited in the
    inbox; that is the modeled behavior, not a schedule violation."""
    ra, rb = _pair(delay_ps=5_000)
    ra.send("TRACK", {"k": 0})                         # arrives at 5_000
    rb.clock.advance_to(20_000)                        # receiver polls later
    body, _ = rb.recv_by("TRACK", 20_000)
    assert body == {"k": 0} and rb.late_events == 0 and rb.on_time_events == 1


# ------------------------------------------------------------- real processes

def _listen_ok() -> bool:
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
        return True
    except PermissionError:
        return False


def _run(port, extra, n=20000, seed=7, mode="bbm92"):
    env = dict(os.environ)
    env["PYTHONPATH"] = PKG_DIR + os.pathsep + env.get("PYTHONPATH", "")
    procs = []
    for role, peer in (("bob", "alice"), ("alice", "bob")):
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "qne_sequence.node_runner", "--role", role, "--name", role,
             "--peer", peer, "--protocol", mode, "--host", "127.0.0.1", "--port", str(port),
             "--num-pairs", str(n), "--fidelity", "0.98", "--sample-fraction", "0.3",
             "--seed", str(seed), "--reconcile", "--time-authority", "unused:1",
             "--drift", *extra],
            cwd=PKG_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    out = []
    try:
        for p in procs:
            o, e = p.communicate(timeout=240)
            line = next((ln for ln in o.splitlines() if ln.startswith("{")), "")
            assert line, f"no JSON.\nstderr:\n{e}"
            out.append(json.loads(line))
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    return out[1], out[0]                               # alice, bob


def _within(q_obs, q_pred, n, k=3.0):
    return abs(q_obs - q_pred) <= k * math.sqrt(max(q_pred * (1 - q_pred), 1e-12) / n)


def test_loop_tracks_drift_latency_costs_qber_and_never_uses_unarrived_estimates():
    if not _listen_ok():
        pytest.skip("loopback sockets are not permitted in this environment")
    sig = ["--drift-sigma", "3.0"]
    a0, b0 = _run(57951, sig + ["--channel-delay", "0"])
    a3, b3 = _run(57952, sig + ["--channel-delay", str(30_000_000_000)])   # d = 30 ms
    off, _ = _run(57953, sig + ["--channel-delay", "0", "--no-compensation"])

    for a in (a0, a3, off):                            # measured QBER follows the true residual
        assert _within(a["qber"], a["qber_pred_drift_oracle"], a["num_sampled"])
    assert a0["qber"] < a3["qber"] < off["qber"]        # latency costs fidelity; no loop is worst
    assert off["qber"] > 0.11 and off["final_key_bits"] == 0
    assert a0["key"] == b0["key"] and b0["secure_key_bits"] > 0

    for a in (a0, a3):
        dr = a["drift"]
        arr = {r["block"]: r["arrival_s"] for r in dr["arrivals"]}
        used = [t for t in dr["trace"] if t["used_block"] is not None]
        assert used and all(arr[t["used_block"]] <= t["t_start"] + 1e-12 for t in used)
        assert all(arr[r["block"]] == pytest.approx(
            (r["block"] + 1) * dr["block_s"] + a["channel_delay_ps"] * 1e-12) for r in dr["arrivals"])
    # with d = 30 ms and 10 ms blocks, block j can use at best block j-4
    lag3 = [t["block"] - t["used_block"] for t in a3["drift"]["trace"] if t["used_block"] is not None]
    assert min(lag3) == 4
    lag0 = [t["block"] - t["used_block"] for t in a0["drift"]["trace"] if t["used_block"] is not None]
    assert min(lag0) == 1


def test_tracked_positions_never_enter_the_key():
    if not _listen_ok():
        pytest.skip("loopback sockets are not permitted in this environment")
    a, b = _run(57954, ["--drift-omega", "0.0", "--track-fraction", "0.5"], n=8000)
    tracked = a["drift"]["tracked_pairs"]
    assert 3600 < tracked < 4400
    # half the bases match; half of those are tracked away
    assert a["sifted_bits"] == pytest.approx(8000 * 0.5 * 0.5, rel=0.1)
    assert a["key"] == b["key"] and a["qber"] < 0.03


def test_cli_rejects_drift_without_time_authority():
    proc = subprocess.run(
        [sys.executable, "-m", "qne_sequence.node_runner", "--role", "alice", "--name", "alice",
         "--peer", "bob", "--protocol", "bbm92", "--host", "127.0.0.1", "--port", "1", "--drift"],
        cwd=PKG_DIR, env={**os.environ, "PYTHONPATH": PKG_DIR + os.pathsep + os.environ.get("PYTHONPATH", "")},
        capture_output=True, text=True,
        timeout=60)
    assert proc.returncode != 0 and "--time-authority" in proc.stderr


def test_campaign_size_run_prints_parseable_json():
    """100k pairs (the slice campaign size) gives a key above Python's 4300-digit
    int<->str default; node_runner must still print its result."""
    if not _listen_ok():
        pytest.skip("loopback sockets are not permitted in this environment")
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)                   # this process parses the result
    a, b = _run(57955, ["--drift-sigma", "3.0", "--channel-delay", "0"], n=100_000)
    assert a["key"] == b["key"] and len(str(a["key"])) > 4300
