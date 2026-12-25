"""Distributed E91 / BBM92 over a real link (Phase E2).

Two processes run entanglement-based QKD across a TCP link:

  * Alice (role 0) hosts the QuantumStateService (the entangled register) and
    generates the Bell pairs. She measures her own halves locally and answers
    Bob's measurement RPCs.
  * Bob (role 1) has no local quantum state; he picks his bases independently and
    measures his halves through a RemoteQuantumManager (MEASURE_REQ/RESP over the
    Link). All classical coordination — basis announcement, QBER sample disclosure,
    CHSH bit disclosure — rides the real WAN, which is the research lever.

Only public data crosses the wire: Alice announces her bases; Bob discloses the
QBER *sample* and the CHSH-basis bits. Each side derives the key from its own bits
at the shared un-sampled key positions, so the raw key never transits the link
(parity with the BB84 emulator's sample-disclosure model).
"""

from __future__ import annotations

import numpy as np

from qne.bb84 import BB84Protocol
from .quantum_state_service import QuantumStateService, memory_predictions
from .remote_qm import LogicalClock, RpcChannel, RemoteQuantumManager
from .reconcile_link import (KeyVerificationError, bits_to_int, drive_cascade,
                             serve_parities)
from .e91 import _ANGLE, _MODES, _CHSH, chsh_value
from .listener import Link, lookahead_report
from .drift import DriftConfig, alice_blocks, alice_predictions, bob_blocks


def _modeled_time_s(rpc) -> float | None:
    """Current modeled node time (seconds), or ``None`` outside logical mode."""
    if not getattr(rpc, "logical", False):
        return None
    return float(rpc.logical_ps) * 1e-12


def _key_positions(a_codes, b_codes, surviving, key_codes):
    """Detected pairs measured in the same key basis on both sides."""
    return [i for i in range(len(a_codes))
            if surviving[i] and int(a_codes[i]) == int(b_codes[i])
            and int(a_codes[i]) in key_codes]


def run_e91_node(role: int, name: str, peer: str, host: str, port: int, *,
                 num_pairs: int = 20000, fidelity: float = 0.98,
                 loss_probability: float = 0.0, mode: str = "e91",
                 sample_fraction: float = 0.1, seed: int = 0,
                 do_reconcile: bool = True, cascade_passes: int = 4,
                 finite_key: bool = False, eps_sec: float = 1e-9,
                 eps_cor: float = 1e-15, auth_key: str | None = None,
                 channel_delay: int = 0, classical_transport: str = "tcp",
                 classical_iface: str | None = None,
                 src_mac: str | None = None,
                 dst_mac: str | None = None,
                 logical_clock: bool = False,
                 memory_t2: float | None = None,
                 memory_t1: float | None = None,
                 drift: DriftConfig | None = None) -> dict:
    """Run one side of a distributed E91/BBM92 session; return the result dict.

    ``channel_delay`` (ps) turns on lookahead pacing: every classical message is
    delivered at exactly t_send + delay in shared clock terms (see RpcChannel).

    ``logical_clock`` puts the run on the **global timeline**: timestamps are
    simulation time and the receiver's clock jumps to the arrival time, so nothing
    sleeps and nothing can be late whatever the wire does. E91 needs no LBTS grants
    from the time authority, unlike BB84's protocol phase: every action here is
    gated by a blocking receive (Alice: PLAN -> MEASURE_REQ -> RECONCILE -> serve
    parities; Bob the mirror image), so the two sides strictly alternate and the
    message order *is* the schedule. The result reports ``sim_elapsed_ps``.
    """
    spec = _MODES[mode]
    key_codes = set(spec["key"])
    fk_eps = {"eps_sec": eps_sec, "eps_cor": eps_cor} if finite_key else None
    if classical_transport == "l2":
        from .l2_link import ReliableLink
        c_iface = classical_iface or ("veth1" if role == 0 else "veth3")
        link = ReliableLink(auth_key=auth_key, interface=c_iface,
                            src_mac=src_mac, dst_mac=dst_mac)
    else:
        link = Link(auth_key=auth_key)
    if role == 1:                       # Bob listens; Alice connects (as in BB84)
        link.serve(host, port)
    else:
        link.connect(host, port)
    from .timesync import sync_link
    peer_offset_ns, rtt_ns = sync_link(link, serving=(role == 1))
    clock = LogicalClock() if logical_clock else None
    rpc = RpcChannel(link, delay_ps=channel_delay, peer_offset_ns=peer_offset_ns,
                     clock=clock)
    link.start_rx()

    try:
        if role == 0:
            result = _run_alice(rpc, spec, key_codes, num_pairs, fidelity,
                                loss_probability, mode, sample_fraction, seed,
                                do_reconcile, fk_eps, memory_t2, memory_t1,
                                drift)
        else:
            result = _run_bob(rpc, spec, key_codes, num_pairs, mode,
                              sample_fraction, seed, do_reconcile, cascade_passes,
                              fk_eps, drift)
    finally:
        link.close()

    result.update({"role": role, "name": name, "mode": mode,
                   "timeline": ("logical" if logical_clock else "wall-clock"),
                   # simulation time the session consumed (logical mode): every
                   # message costs exactly one channel_delay
                   "sim_elapsed_ps": rpc.sim_elapsed_ps,
                   "quantum_transport": "entangled-state-service",
                   "classical_transport": classical_transport,
                   "tx_frames": link.tx_count, "rx_frames": link.rx_count,
                   "authenticated": auth_key is not None,
                   "auth_failures": link.auth_failures,
                   # raw 0x7102 frames dropped as truncated in flight (0 on TCP)
                   "short_frames": link.short_frames,
                   "channel_delay_ps": channel_delay,
                   "timesync": {"offset_ns": peer_offset_ns, "rtt_ns": rtt_ns},
                   "lookahead": lookahead_report(rpc.on_time_events, rpc.late_events,
                                                 rpc.max_lateness_ns * 1000,
                                                 channel_delay),
                   # the ``fidelity`` knob is the Werner weight w; the Bell-state
                   # fidelity <Phi+|rho|Phi+> = (3w+1)/4 is what an experiment quotes
                   "werner_w": fidelity,
                   "t_mem": (float(memory_t2) if memory_t2 and memory_t2 > 0.0 else None),
                   "t1_mem": ((float(memory_t1) if memory_t1 else float(memory_t2))
                              if memory_t2 and memory_t2 > 0.0 else None),
                   "bell_fidelity": (3.0 * fidelity + 1.0) / 4.0})
    return result


def _qber_by_basis(a_codes, a_bits, sample_idx, b_sample_bits) -> dict:
    """Measured sample QBER split by key basis code: {code: {"qber", "n"}}.

    Sampled positions are matched-basis key positions, so Alice's code is the
    basis. Dephasing memories leave Z clean and degrade X; this exposes that.
    """
    err: dict[int, int] = {}
    cnt: dict[int, int] = {}
    for k, b in zip(sample_idx, b_sample_bits):
        c = int(a_codes[int(k)])
        cnt[c] = cnt.get(c, 0) + 1
        err[c] = err.get(c, 0) + int(a_bits[int(k)] != b)
    return {str(c): {"qber": err[c] / cnt[c], "n": cnt[c]} for c in sorted(cnt)}


def _run_alice(rpc, spec, key_codes, num_pairs, fidelity, loss_probability,
               mode, sample_fraction, seed, do_reconcile, fk_eps=None,
               memory_t2: float | None = None, memory_t1: float | None = None,
               drift: DriftConfig | None = None):
    svc = QuantumStateService(seed=seed, memory_t2=memory_t2, memory_t1=memory_t1)
    a_rng = np.random.default_rng(seed + 101)
    drift_log = None
    if drift is not None:
        if svc.memory_enabled:
            raise ValueError("polarization drift does not combine with memory decoherence")
        if not rpc.logical:
            raise ValueError("polarization drift needs the logical clock (time authority)")
        a_codes, a_bits, surviving, track_idx, drift_log = alice_blocks(
            rpc, svc, drift, spec, num_pairs, fidelity, loss_probability, a_rng, seed)
        pair_waits = [0.0] * num_pairs
    else:
        t_create = _modeled_time_s(rpc)
        pairs = svc.create_pairs(num_pairs, fidelity=fidelity,
                                 loss_probability=loss_probability,
                                 current_time=t_create)
        a_ids, b_ids, surviving = pairs["a_ids"], pairs["b_ids"], pairs["surviving"]
        b_to_idx = {int(q): i for i, q in enumerate(b_ids)}
        pair_waits = [0.0] * num_pairs

        a_codes = a_rng.choice(np.array(spec["alice"]), size=num_pairs)
        t_alice_meas = _modeled_time_s(rpc)
        a_bits = []
        for i in range(num_pairs):
            wait_s = svc.modeled_wait(int(a_ids[i]), t_alice_meas)
            if wait_s is not None:
                pair_waits[i] += wait_s
            a_bits.append(svc.measure(a_ids[i], _ANGLE[int(a_codes[i])],
                                      current_time=t_alice_meas))

        # announce bases + which pairs to measure (public info)
        rpc.send("PLAN", {"surviving": [bool(s) for s in surviving],
                          "b_ids": [int(x) for x in b_ids],
                          "a_codes": [int(c) for c in a_codes]})

        # answer Bob's measurement RPC against the shared register
        req = rpc.recv("MEASURE_REQ")
        t_bob_meas = req.get("current_time")
        outcomes = []
        for bid, code in req["reqs"]:
            idx = b_to_idx[int(bid)]
            wait_s = svc.modeled_wait(int(bid), t_bob_meas)
            if wait_s is not None:
                pair_waits[idx] += wait_s
            outcomes.append(svc.measure(int(bid), _ANGLE[int(code)],
                                        current_time=t_bob_meas))
        rpc.send("MEASURE_RESP", {"outcomes": outcomes}, timed=False)

    rec = rpc.recv("RECONCILE")
    b_codes = rec["b_codes"]                      # len num_pairs, -1 where not measured
    if drift_log is not None:
        for i in track_idx:                       # sacrificed for tracking: never key
            b_codes[i] = -1
    sample_idx = rec["sample_idx"]
    b_sample_bits = rec["b_sample_bits"]
    chsh_bits = {int(k): v for k, v in rec["chsh_bits"].items()}

    # QBER from the disclosed sample (Alice has her own bits at those positions)
    qest = BB84Protocol.qber_from_disclosed(
        [a_bits[i] for i in sample_idx], b_sample_bits)

    # CHSH from the cross-basis disclosed bits (e91 only)
    chsh_s = chsh_n = None
    if mode == "e91":
        merged = [b_codes[i] if i in chsh_bits else -1 for i in range(num_pairs)]
        b_bit_arr = [chsh_bits.get(i) for i in range(num_pairs)]
        det = [i in chsh_bits for i in range(num_pairs)]
        chsh_s, chsh_n = chsh_value(a_codes, merged, a_bits, b_bit_arr, det)

    key_pos = _key_positions(a_codes, b_codes, surviving, key_codes)
    sample_set = set(sample_idx)
    key_only = [i for i in key_pos if i not in sample_set]
    alice_key = bits_to_int([a_bits[i] for i in key_only])
    secure_fraction = BB84Protocol.secure_key_fraction(qest.qber)

    detected_waits = [pair_waits[i] for i in range(num_pairs) if surviving[i]]
    mean_wait = float(np.mean(detected_waits)) if detected_waits else 0.0
    max_wait = float(max(detected_waits)) if detected_waits else 0.0
    pred = memory_predictions(svc, fidelity, detected_waits, mode)
    if mode != "e91":
        pred["chsh_pred_eff"] = None
    qber_basis = _qber_by_basis(a_codes, a_bits, sample_idx, b_sample_bits)

    summary = {"qber": qest.qber, "qber_ci": list(qest.confidence_interval),
               "num_sampled": qest.num_sampled, "chsh_s": chsh_s,
               "chsh_pairs": chsh_n, "sifted_bits": len(key_pos),
               "key_bits": len(key_only), "secure_fraction": secure_fraction,
               "final_key_bits": int(len(key_only) * secure_fraction),
               "mean_modeled_wait_s": mean_wait,
               "max_modeled_wait_s": max_wait,
               "qber_by_basis": qber_basis,
               **pred}
    if drift_log is not None:
        summary.update(alice_predictions(drift, fidelity, rec.get("drift_trace", []),
                                         drift_log["theta_mid"], key_pos, num_pairs,
                                         drift_log["residual"],
                                         rec.get("drift_arrivals", [])))
        summary["drift"]["arrivals"] = rec.get("drift_arrivals", [])
        summary["drift"]["tracked_pairs"] = len(track_idx)
    rpc.send("SUMMARY", summary)

    # Cascade reconciliation: Bob drives, Alice answers parity queries over her
    # key bits (in the shared key_only order) until Bob signals done.
    reconciled = False
    corrections = bits_leaked = 0
    secure_len = 0
    if do_reconcile and key_only and secure_fraction > 0:   # abort above ~11% QBER
        try:
            final, corrections, bits_leaked = serve_parities(
                rpc, [a_bits[i] for i in key_only])
            alice_key = bits_to_int(final)                   # extracted secret key
            secure_len = len(final)
            reconciled = True
        except KeyVerificationError as e:                    # residual error: no key
            corrections, bits_leaked = e.corrections, e.bits_leaked
            alice_key = None

    finite_info = None
    if fk_eps is not None and reconciled:
        from qne.finite_key import finite_key_length
        fk = finite_key_length(len(key_only), qest.num_sampled, qest.qber,
                               bits_leaked, **fk_eps)
        finite_info = {"secret_bits": fk.secret_bits,
                       "asymptotic_bits": fk.asymptotic_bits,
                       "qber_upper": fk.qber_upper, "mu": fk.mu, **fk_eps}

    return {"key": alice_key, "detected_pairs": int(sum(surviving)),
            "num_pairs": num_pairs, "reconciled": reconciled,
            "corrections": corrections, "bits_leaked": bits_leaked,
            "secure_key_bits": secure_len, "finite_key": finite_info,
            **summary}


def _run_bob(rpc, spec, key_codes, num_pairs, mode, sample_fraction, seed,
             do_reconcile, cascade_passes, fk_eps=None, drift: DriftConfig | None = None):
    qm = RemoteQuantumManager(rpc)
    b_rng = np.random.default_rng(seed + 202)

    drift_info = None
    if drift is not None:
        a_codes, b_codes, b_bits, surviving, track_set, drift_info = bob_blocks(
            rpc, drift, spec, num_pairs, b_rng)
        for i in track_set:                       # sacrificed for tracking: never key
            b_codes[i] = -1
    else:
        plan = rpc.recv("PLAN")
        surviving = plan["surviving"]
        b_ids = plan["b_ids"]
        a_codes = plan["a_codes"]

        b_codes = [-1] * num_pairs
        reqs = []
        for i in range(num_pairs):
            if surviving[i]:
                b_codes[i] = int(b_rng.choice(np.array(spec["bob"])))
                reqs.append((b_ids[i], b_codes[i]))
        outcomes = qm.measure_batch(reqs, current_time=_modeled_time_s(rpc))
        b_bits = [None] * num_pairs
        k = 0
        for i in range(num_pairs):
            if surviving[i]:
                b_bits[i] = outcomes[k]
                k += 1

    # key positions both sides can compute (Alice announced a_codes)
    key_pos = _key_positions(a_codes, b_codes, surviving, key_codes)
    n_sample = BB84Protocol.sample_size(len(key_pos), sample_fraction)
    sample_idx = sorted(b_rng.choice(key_pos, size=n_sample, replace=False).tolist()) \
        if n_sample else []

    # disclose: QBER sample bits + CHSH-basis bits (public); keep the rest as key
    chsh_bits = {}
    if mode == "e91":
        for i in range(num_pairs):
            if surviving[i] and (int(a_codes[i]), b_codes[i]) in _CHSH["signs"]:
                chsh_bits[i] = b_bits[i]
    rec_body = {"b_codes": b_codes, "sample_idx": sample_idx,
                "b_sample_bits": [b_bits[i] for i in sample_idx],
                "chsh_bits": {str(k): v for k, v in chsh_bits.items()}}
    if drift_info is not None:
        rec_body["drift_trace"] = drift_info["blocks"]
        rec_body["drift_arrivals"] = drift_info["arrivals"]
    rpc.send("RECONCILE", rec_body)

    summary = rpc.recv("SUMMARY")
    sample_set = set(sample_idx)
    key_only = [i for i in key_pos if i not in sample_set]
    key_arr = [b_bits[i] for i in key_only]

    # Cascade reconciliation + privacy amplification over the wire.
    reconciled = False
    corrections = bits_leaked = 0
    secure_len = 0
    n_key_in = len(key_arr)
    if do_reconcile and key_only and summary["secure_fraction"] > 0:  # abort above ~11% QBER
        finite = ({"n_sample": summary["num_sampled"], **fk_eps}
                  if fk_eps is not None else None)
        try:
            key_arr, corrections, bits_leaked = drive_cascade(
                rpc, key_arr, summary["qber"], seed + 303, passes=cascade_passes,
                finite=finite)
            secure_len = len(key_arr)
            reconciled = True
        except KeyVerificationError as e:                    # residual error: no key
            corrections, bits_leaked = e.corrections, e.bits_leaked
            key_arr = []

    finite_info = None
    if fk_eps is not None and reconciled:
        from qne.finite_key import finite_key_length
        fk = finite_key_length(n_key_in, summary["num_sampled"], summary["qber"],
                               bits_leaked, **fk_eps)
        finite_info = {"secret_bits": fk.secret_bits,
                       "asymptotic_bits": fk.asymptotic_bits,
                       "qber_upper": fk.qber_upper, "mu": fk.mu, **fk_eps}

    bob_key = bits_to_int(key_arr)
    return {"key": bob_key, "detected_pairs": int(sum(surviving)),
            "num_pairs": num_pairs, "reconciled": reconciled,
            "corrections": corrections, "bits_leaked": bits_leaked,
            "secure_key_bits": secure_len, "finite_key": finite_info,
            **summary}
