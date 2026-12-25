"""Polarization drift on Bob's channel, tracked by a compensation loop that crosses the link.

The fiber to Bob slowly rotates his polarization reference: a rotation by theta(t) in the
X-Z Bloch plane, modeled as a deterministic rate ``omega`` (rad/s) plus a random walk of
diffusion ``sigma`` (rad/sqrt(s)). Bob's compensator rotates back by its setting ``c``, so a
pair measured at time t sees the residual phi = theta(t) - c, and

    E(a, b) = w cos(a - b + phi)          (X-Z-plane angles a, b; Werner weight w)

so the matched-basis QBER is (1 - w cos phi)/2.

Pairs are emitted at ``pair_rate_hz`` in modeled time and processed in blocks. After each
block Alice announces that block's bases and the bits of a random ``track_fraction`` of its
positions (sacrificed: they never enter the key). The announcement is an ordinary timed
classical message, so it reaches Bob ``channel_delay`` after the block ends. Bob estimates
the residual from every announcement that has *arrived* by the start of a block, by least
squares on s = (-1)^(a xor b) ~ w cos(phi) cos(d) - w sin(phi) sin(d) with d = a - b, and sets
his compensator to the estimated drift. The loop latency is therefore real message timing,
not a parameter: a longer link means older estimates and a larger residual.

Needs the logical clock (global timeline); memory decoherence is not combined with it.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np

from .e91 import _ANGLE

_TRACK = "TRACK"


@dataclass(frozen=True)
class DriftConfig:
    sigma: float = 0.0            # random-walk diffusion of theta, rad / sqrt(s)
    omega: float = 0.0            # deterministic drift rate, rad / s
    pair_rate_hz: float = 100_000.0
    block_pairs: int = 1000
    track_fraction: float = 0.2
    compensate: bool = True
    t0: float = 0.0               # modeled emission time of pair 0, s

    def __post_init__(self):
        if not (self.sigma >= 0.0 and self.omega == self.omega):
            raise ValueError("drift sigma must be >= 0 and omega a number")
        if not self.pair_rate_hz > 0.0:
            raise ValueError("pair_rate_hz must be > 0")
        if self.block_pairs < 1:
            raise ValueError("block_pairs must be >= 1")
        if not (0.0 < self.track_fraction < 1.0):
            raise ValueError("track_fraction must be in (0, 1)")

    def t(self, i: int) -> float:
        return self.t0 + i / self.pair_rate_hz

    def blocks(self, num_pairs: int) -> list[tuple[int, int]]:
        b = self.block_pairs
        return [(s, min(s + b, num_pairs)) for s in range(0, num_pairs, b)]


class DriftChannel:
    """theta(t) = omega t + sigma W(t), sampled at increasing times from a seeded stream."""

    def __init__(self, cfg: DriftConfig, seed: int):
        self.cfg = cfg
        self._rng = np.random.default_rng(seed + 313)
        self._t = cfg.t0
        self._walk = 0.0

    def theta(self, t: float) -> float:
        if t < self._t:
            raise ValueError("drift is sampled at non-decreasing times")
        if self.cfg.sigma > 0.0 and t > self._t:
            self._walk += self.cfg.sigma * math.sqrt(t - self._t) * float(self._rng.standard_normal())
        self._t = t
        return self.cfg.omega * (t - self.cfg.t0) + self._walk


def estimate_residual(a_codes, a_bits, b_codes, b_bits) -> tuple[float | None, int, float | None]:
    """Least-squares residual angle phi from disclosed positions (any basis pair).

    Fits s = (-1)^(a xor b) ~ C cos(d) + S (-sin(d)) with C = w cos(phi), S = w sin(phi), and
    returns (phi_hat, n, var_phi_hat). The variance is the delta-method propagation of the
    heteroscedastic (sandwich) covariance of (C, S): each s is +/-1 with mean m and
    variance 1 - m^2. It is what the estimate itself contributes to the loop's residual,
    computed only from data Bob holds.
    """
    rows = []
    for ac, ab, bc, bb in zip(a_codes, a_bits, b_codes, b_bits):
        if bb is None:
            continue
        d = _ANGLE[int(ac)] - _ANGLE[int(bc)]
        rows.append((math.cos(d), -math.sin(d), 1.0 if int(ab) == int(bb) else -1.0))
    n = len(rows)
    if n < 4:
        return None, n, None
    X = np.array([(x, y) for x, y, _ in rows])
    yv = np.array([r[2] for r in rows])
    xtx = X.T @ X
    if abs(float(np.linalg.det(xtx))) < 1e-9:
        return None, n, None
    inv = np.linalg.inv(xtx)
    c, s_ = (inv @ (X.T @ yv)).tolist()                  # w cos(phi), w sin(phi)
    m = np.clip(X @ np.array([c, s_]), -1.0, 1.0)
    meat = (X * (1.0 - m ** 2)[:, None]).T @ X
    cov = inv @ meat @ inv
    r2 = c * c + s_ * s_
    if r2 < 1e-12:
        return math.atan2(s_, c), n, None
    g = np.array([-s_, c]) / r2                          # d atan2(S, C) / d(C, S)
    return math.atan2(s_, c), n, float(g @ cov @ g)


# ---------------------------------------------------------------------------- alice

def alice_blocks(rpc, svc, cfg: DriftConfig, spec, num_pairs, fidelity, loss_probability,
                 a_rng, seed):
    """Alice's block phase. Returns (a_codes, a_bits, surviving, track_idx, chan_log);
    chan_log holds theta at each block's middle and the true residual of every pair."""
    chan = DriftChannel(cfg, seed)
    track_rng = np.random.default_rng(seed + 409)
    a_codes = a_rng.choice(np.array(spec["alice"]), size=num_pairs)
    a_bits: list[int] = [0] * num_pairs
    surviving: list[bool] = [False] * num_pairs
    track_idx: list[int] = []
    theta_mid: list[float] = []
    residual = [0.0] * num_pairs
    for j, (s, e) in enumerate(cfg.blocks(num_pairs)):
        made = svc.create_pairs(e - s, fidelity=fidelity, loss_probability=loss_probability)
        a_ids, b_ids = made["a_ids"], made["b_ids"]
        for k in range(e - s):
            a_bits[s + k] = svc.measure(a_ids[k], _ANGLE[int(a_codes[s + k])])
            surviving[s + k] = bool(made["surviving"][k])
        # Bob's photons arrive and are measured (modeled quantum layer: untimed)
        req = rpc.recv("DRIFT_MEAS_REQ")
        assert int(req["block"]) == j
        comp = float(req["comp"])
        outcomes: list[int | None] = []
        thetas = []
        for k in range(e - s):
            th = chan.theta(cfg.t(s + k))
            thetas.append(th)
            residual[s + k] = th - comp
            if not surviving[s + k]:
                outcomes.append(None)
                continue
            angle = _ANGLE[int(req["codes"][k])] - (th - comp)
            outcomes.append(svc.measure(int(b_ids[k]), angle))
        theta_mid.append(float(np.mean(thetas)))
        rpc.send("DRIFT_MEAS_RESP", {"outcomes": outcomes}, timed=False)
        # block over: announce bases + sacrificed tracking bits (classical, timed)
        picks = [s + k for k in range(e - s) if track_rng.random() < cfg.track_fraction]
        track_idx.extend(picks)
        t_end_ps = int(round(cfg.t(e) * 1e12))
        if rpc.clock is not None:
            rpc.clock.advance_to(t_end_ps)
        rpc.send(_TRACK, {"block": j, "t_send_ps": t_end_ps, "a_codes": [int(c) for c in a_codes[s:e]],
                          "idx": picks, "bits": [int(a_bits[i]) for i in picks]})
    return list(a_codes), a_bits, surviving, track_idx, {"theta_mid": theta_mid, "residual": residual}


def alice_predictions(cfg: DriftConfig, fidelity: float, trace: list[dict], theta_mid,
                      key_positions, num_pairs: int, true_residuals,
                      arrivals: list[dict] | None = None) -> dict:
    """Oracle prediction (true residual per key pair) and the closed-form loop prediction.

    The loop prediction averages over drift histories: a pair compensated from block k's
    estimate carries the drift since that block (mean omega * lag, variance sigma^2 times
    the lag past the block end plus a third of the block, for an estimate that averages over
    the block) plus the estimate's own variance (``var_phi`` reported by Bob for block k)."""
    est_var = {int(r["block"]): (r.get("var_phi") or 0.0) for r in (arrivals or [])}
    w = fidelity
    phis = [true_residuals[i] for i in key_positions]
    oracle = float(np.mean([(1.0 - w * math.cos(p)) / 2.0 for p in phis])) if phis else None
    T = cfg.block_pairs / cfg.pair_rate_hz
    by_block = {int(r["block"]): r for r in trace}
    preds = []
    for i in key_positions:
        j = i // cfg.block_pairs
        used = by_block.get(j, {}).get("used_block")
        ti = cfg.t(i)
        if used is None or not cfg.compensate:
            mean, var = cfg.omega * (ti - cfg.t0), cfg.sigma ** 2 * (ti - cfg.t0)
        else:
            s, e = cfg.blocks(num_pairs)[int(used)]
            t_mid, t_end = (cfg.t(s) + cfg.t(e)) / 2.0, cfg.t(e)
            span = cfg.t(e) - cfg.t(s)
            mean = cfg.omega * (ti - t_mid)
            var = cfg.sigma ** 2 * ((ti - t_end) + span / 3.0) + est_var.get(int(used), 0.0)
        preds.append((1.0 - w * math.exp(-var / 2.0) * math.cos(mean)) / 2.0)
    loop = float(np.mean(preds)) if preds else None
    return {"qber_pred_drift_oracle": oracle, "qber_pred_drift_loop": loop,
            "drift": {**asdict(cfg), "block_s": T,
                      "trace": [{**r, "theta_mid": theta_mid[int(r["block"])]} for r in trace]}}


# ------------------------------------------------------------------------------ bob

def bob_blocks(rpc, cfg: DriftConfig, spec, num_pairs, b_rng):
    """Bob's block phase. Returns (a_codes, b_codes, b_bits, surviving, track_set, trace)."""
    blocks = cfg.blocks(num_pairs)
    b_codes = [-1] * num_pairs
    b_bits: list[int | None] = [None] * num_pairs
    comp_used = [0.0] * len(blocks)
    a_codes = [0] * num_pairs
    track_set: set[int] = set()
    trace: list[dict] = []
    comp, used_block, next_track = 0.0, None, 0

    def absorb(msg, arrival_s):
        nonlocal comp, used_block
        k = int(msg["block"])
        s, e = blocks[k]
        a_codes[s:e] = msg["a_codes"]
        idx = [int(i) for i in msg["idx"]]
        track_set.update(idx)
        phi, n, var_phi = estimate_residual([a_codes[i] for i in idx], msg["bits"],
                                   [b_codes[i] for i in idx], [b_bits[i] for i in idx])
        if cfg.compensate and phi is not None:
            comp = comp_used[k] + phi            # estimated drift during block k
            used_block = k
        return {"block": k, "arrival_s": arrival_s, "phi_hat": phi, "var_phi": var_phi,
                "n_track": n}

    arrivals: list[dict] = []
    for j, (s, e) in enumerate(blocks):
        t_start = cfg.t(s)
        deadline_ps = int(round(t_start * 1e12))
        while next_track < j:                    # announcements already sent by Alice
            got = rpc.recv_by(_TRACK, deadline_ps)
            if got is None:
                break                            # still in flight at t_start: use it later
            msg, arr_ps = got
            arrivals.append(absorb(msg, arr_ps * 1e-12))
            next_track += 1
        comp_used[j] = comp
        codes = [int(c) for c in b_rng.choice(np.array(spec["bob"]), size=e - s)]
        rpc.send("DRIFT_MEAS_REQ", {"block": j, "codes": codes, "comp": comp}, timed=False)
        resp = rpc.recv_kind("DRIFT_MEAS_RESP")
        for k, out in enumerate(resp["outcomes"]):
            if out is not None:
                b_codes[s + k] = codes[k]
                b_bits[s + k] = int(out)
        trace.append({"block": j, "t_start": t_start, "comp": comp, "used_block": used_block})
    while next_track < len(blocks):              # drain the rest (clock advances)
        msg, arr_ps = rpc.recv_by(_TRACK, None)
        arrivals.append(absorb(msg, arr_ps * 1e-12))
        next_track += 1
    surviving = [b is not None for b in b_bits]
    return a_codes, b_codes, b_bits, surviving, track_set, {"blocks": trace, "arrivals": arrivals}
