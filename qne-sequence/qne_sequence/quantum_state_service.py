"""QuantumStateService — the authority that owns the shared entangled register.

One process runs this; both parties issue create/measure ops against it (locally,
or over the wire via RemoteQuantumManager). It wraps a QStateRegister and adds the
network-facing concerns the protocol needs:

  * pair *loss* — a pair whose transported half is dropped in the fiber/P4 channel
    is never established for the receiver (reuses the BB84 loss model, so sifted
    counts stay comparable across BB84 and E91).
  * batched measurement — a peer measures all its halves in one request (one round
    trip), mirroring bulk photon mode.

Designed for multi-hop: the register is n-qubit and keyed by id, so a repeater
station later swaps two qubits (Bell measurement) inside the same service.
"""

from __future__ import annotations

import math
import numpy as np

from . import dqc
from .qstate_core import QStateRegister

_PLUS = np.array([1, 1], dtype=complex) / np.sqrt(2.0)


class QuantumStateService:
    """Owns the entangled register; serves create/measure to both parties."""

    def __init__(self, seed: int = 0, memory_t2: float | None = None):
        self.register = QStateRegister(seed=seed)
        # deterministic measurement-sample stream, independent of the register's
        # own Werner sampling, so outcomes are reproducible from the service seed
        self._samp_rng = np.random.default_rng(seed + 7919)
        t2 = None if memory_t2 is None else float(memory_t2)
        self.memory_t2 = t2 if (t2 is not None and t2 > 0.0) else None
        self._born_s: dict[int, float | None] = {}

    @property
    def memory_enabled(self) -> bool:
        return self.memory_t2 is not None

    def modeled_wait(self, qubit_id: int, current_time: float | None) -> float | None:
        """Modeled wait (seconds) of ``qubit_id`` at ``current_time``.

        Returns ``None`` when memory decay is disabled or the caller did not pass
        modeled time.
        """
        if self.memory_t2 is None or current_time is None:
            return None
        born = self._born_s.get(qubit_id)
        if born is None:
            return None
        return max(0.0, float(current_time) - born)

    def _record_birth(self, qubit_id: int, current_time: float | None) -> None:
        self._born_s[qubit_id] = (float(current_time) if current_time is not None else None)

    def _reset_birth(self, qubit_ids: list[int], current_time: float | None) -> None:
        born = float(current_time) if current_time is not None else None
        for qubit_id in qubit_ids:
            self._born_s[qubit_id] = born

    def _apply_memory_decay(self, qubit_id: int, current_time: float | None) -> float:
        """Apply one-qubit depolarizing memory noise and return the decay factor.

        For enabled memory and a known modeled time, this applies a Pauli channel
        whose Werner-weight multiplier is ``exp(-dt / t_mem)`` for that qubit.
        """
        if self.memory_t2 is None or current_time is None:
            return 1.0
        wait_s = self.modeled_wait(qubit_id, current_time)
        if wait_s is None or wait_s <= 0.0:
            return 1.0
        factor = float(math.exp(-wait_s / self.memory_t2))
        if factor >= 1.0:
            return 1.0
        # One-qubit isotropic depolarizing channel represented as a random Pauli:
        # P(I)=(1+3f)/4 and P(X)=P(Y)=P(Z)=(1-f)/4, with f=exp(-dt/t_mem).
        # Y is equivalent to XZ up to global phase, so we sample from {I, X, Z, XZ}.
        draw = float(self._samp_rng.random())
        p_err = (1.0 - factor) / 4.0
        if draw < p_err:
            self.register.apply_pauli(qubit_id, x=1, z=0)    # X
        elif draw < 2.0 * p_err:
            self.register.apply_pauli(qubit_id, x=0, z=1)    # Z
        elif draw < 3.0 * p_err:
            self.register.apply_pauli(qubit_id, x=1, z=1)    # Y (up to phase)
        return factor

    def create_pairs(self, num_pairs: int, fidelity: float = 1.0,
                     loss_probability: float = 0.0,
                     current_time: float | None = None) -> dict:
        """Create ``num_pairs`` Bell pairs; return the qubit ids for each side.

        Returns {"a_ids", "b_ids", "surviving"} where surviving[i] is False if the
        i-th pair's transported (B) half was lost — that pair yields no detection
        for the receiver, exactly like a lost BB84 photon.
        """
        a_ids: list[int] = []
        b_ids: list[int] = []
        surviving: list[bool] = []
        loss_rng = self.register._rng   # share the register's RNG stream
        for _ in range(num_pairs):
            a, b = self.register.create_bell_pair(fidelity)
            a_ids.append(a)
            b_ids.append(b)
            self._record_birth(a, current_time)
            self._record_birth(b, current_time)
            surviving.append(not (loss_probability > 0.0
                                  and loss_rng.random() < loss_probability))
        return {"a_ids": a_ids, "b_ids": b_ids, "surviving": surviving}

    def measure(self, qubit_id: int, angle: float,
                current_time: float | None = None) -> int:
        """Measure one qubit at ``angle`` (X–Z plane); collapse & return the bit."""
        self._apply_memory_decay(qubit_id, current_time)
        self._born_s.pop(qubit_id, None)
        return self.register.measure(qubit_id, angle,
                                     samp=float(self._samp_rng.random()))

    def measure_batch(self, requests: list[tuple[int, float]],
                      current_time: float | None = None) -> list[int]:
        """Measure many (qubit_id, angle) pairs in order; return the outcomes."""
        return [self.measure(qid, ang, current_time=current_time) for qid, ang in requests]

    def bell_measure(self, q1: int, q2: int,
                     current_time: float | None = None) -> tuple[int, int]:
        """Entanglement swap: BSM on two qubits; returns the (m1, m2) herald bits.

        A repeater station holding one half of each adjacent link calls this; the
        herald travels classically to an end node, which applies the correction.
        """
        g1 = self.register._groups.get(q1)
        g2 = self.register._groups.get(q2)
        pre_ids: list[int] = []
        if g1 is not None:
            pre_ids.extend(g1.ids)
        if g2 is not None and g2 is not g1:
            pre_ids.extend(g2.ids)

        self._apply_memory_decay(q1, current_time)
        self._apply_memory_decay(q2, current_time)
        m1, m2 = self.register.bell_measure(q1, q2,
                                            samp1=float(self._samp_rng.random()),
                                            samp2=float(self._samp_rng.random()))
        self._born_s.pop(q1, None)
        self._born_s.pop(q2, None)
        # Survivors (the far ends of the swapped pairs) keep their ORIGINAL birth
        # time: their memories have held them since pair creation, and a swap
        # does not refresh a memory. Resetting here would silently drop the
        # creation->swap wait from both the applied decay and the reported wait.
        return m1, m2

    def apply_correction(self, qubit_id: int, x: int, z: int) -> None:
        """Apply the heralded Pauli correction X^x·Z^z (restores Φ+ after swaps)."""
        self.register.apply_pauli(qubit_id, x=x, z=z)

    # -- distributed computing (ROADMAP Phase 6) --------------------------------

    def alloc_batch(self, count: int, state: str = "zero") -> list[int]:
        """Allocate ``count`` fresh data qubits in |0> or |+> and return their ids.

        A node's *local* qubits still live in the shared register — the centralized
        quantum-manager model the entanglement protocols already use (ASSUMPTIONS).
        """
        amp = None if state == "zero" else _PLUS
        if state not in ("zero", "plus"):
            raise ValueError(f"unknown data state {state!r} (expected 'zero'/'plus')")
        return [self.register.alloc(amp) for _ in range(count)]

    def telegate_apply_batch(self, requests: list[tuple[int, int, int]]) -> list[int]:
        """Serve the target node's half of a non-local CNOT, batched.

        ``requests`` are (epr_half, target_id, m1) — the peer's own qubits and the
        correction bit **as it arrived over the link**. Returns the m2 bits the peer
        owes back to the control node.
        """
        return [dqc.telegate_cnot_apply(self.register, epr, target, m1)
                for epr, target, m1 in requests]

    def teleport_recv_batch(self, requests: list[tuple[int, int, int]]) -> None:
        """Apply X^m2.Z^m1 to each received half — the receiver's half of a teleport."""
        for epr, m1, m2 in requests:
            dqc.teleport_recv(self.register, epr, m1, m2)

    def discard_pair(self, a_id: int, b_id: int,
                     current_time: float | None = None) -> None:
        """Retire a pair whose transported half was lost in the channel.

        Measured out rather than deleted, so no half-consumed group is ever left
        behind for a later gate to entangle itself with.
        """
        self.measure(a_id, 0.0, current_time=current_time)
        self.measure(b_id, 0.0, current_time=current_time)

    def drop(self, qubit_id: int) -> None:
        """Discard a lost qubit's state so its group can be garbage-collected."""
        self._born_s.pop(qubit_id, None)
        g = self.register._groups.pop(qubit_id, None)
        if g is not None and len(g.ids) == 1:
            pass  # single-qubit group fully removed
