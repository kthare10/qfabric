"""RemoteQuantumManager — a proxy to a QuantumStateService over a Link (DESIGN §6.2).

Bob's node has no local quantum state (the entangled register lives in Alice's
service). This proxy turns Bob's ``measure_batch`` into a single MEASURE_REQ frame
over the existing TCP Link and blocks for the MEASURE_RESP — so the classical
coordination rides the real WAN while the entanglement bookkeeping stays authoritative
in the one service. A tiny synchronous RPC (queue-backed) is enough: the E91 flow is
strictly request/response, not event-driven.
"""

from __future__ import annotations

import json
import queue
from time import sleep, time_ns

_TAG = "__e91_rpc__"


class LogicalClock:
    """One simulation clock per NODE, shared by all of that node's RPC channels.

    A node is a single sequential entity: it cannot be at two simulation times at
    once, so a repeater station or an Alice serving several links must advance one
    clock, not one per link. Monotonic by construction.
    """

    def __init__(self, start_ps: int = 0):
        self.ps = int(start_ps)
        self.start_ps = int(start_ps)

    def advance_to(self, ps: int) -> int:
        if ps > self.ps:
            self.ps = ps
        return self.ps

    @property
    def elapsed_ps(self) -> int:
        return max(0, self.ps - self.start_ps)


class RpcChannel:
    """Synchronous framed RPC over a Link: send a typed frame, block for a reply.

    Install ``on_frame`` as the Link's callback. ``call``/``recv`` block for the
    next frame of the expected type; ``send`` is fire-and-forget. Frames are the
    same length-prefixed JSON the rest of the wire uses.

    Two pacing modes, both enforcing the same contract — every message is handed
    to the protocol at exactly ``t_send + delay`` in shared simulation time:

    * **Wall-clock** (default): outbound frames carry the sender's wall clock and
      inbound frames are held until ``t_send + delay`` in the local clock
      (``peer_offset_ns`` from timesync.sync_link translates between the two).
      Fidelity holds only while real wire latency stays under the modeled delay;
      misses are counted (``late_events`` / ``max_lateness_ns``).
    * **Logical** (``logical=True``, used with the central time authority): frames
      carry the sender's *simulation* clock and the receiver's clock jumps to
      ``t_send + delay`` on arrival. Nothing sleeps. A frame whose modeled arrival
      is already behind the receiver's clock (the receiver executed past it) is
      counted late (``late_events`` / ``max_lateness_ps``) rather than silently
      absorbed, so the certificate can fail.
      This is sound here because the post-processing phase is a strict
      request/response ping-pong: the waiting side executes nothing until the
      message lands, so the message order is the schedule. Local computation is
      modelled as instantaneous (as the timeline models its handlers), so a
      Cascade of N round trips costs N·2·delay of simulation time —
      ``sim_elapsed_ps``, a deterministic time-to-key contribution instead of one
      that depends on the wire.
    """

    def __init__(self, link, delay_ps: int = 0, peer_offset_ns: int = 0,
                 logical: bool = False, logical_start_ps: int = 0,
                 clock: "LogicalClock | None" = None,
                 handoff=None):
        self.link = link
        self.delay_ps = int(delay_ps)
        self.delay_ns = int(delay_ps) // 1000
        self.peer_offset_ns = int(peer_offset_ns)
        # logical mode: an explicit shared clock, or a private one for a lone channel
        if clock is None and logical:
            clock = LogicalClock(logical_start_ps)
        self.clock = clock
        self.logical = clock is not None
        self._q: "queue.Queue[dict]" = queue.Queue()
        # frames taken off the queue by recv_kind/recv_by while looking for another
        # kind; kept in arrival order and served first to a matching receive
        self._pending: list[dict] = []
        self.on_time_events = 0
        self.late_events = 0
        self.max_lateness_ns = 0
        self.max_lateness_ps = 0           # logical mode: exact, in simulation ps
        # Taking over a link from the protocol Listener: the peer's first PARITY_REQ
        # can arrive before this point. `handoff.hand_over` delivers what the Listener
        # stashed and makes it forward anything later, atomically against the RX
        # thread; only then is the link re-pointed here. A frame the RX thread had
        # already dispatched to the Listener is forwarded by it, so none is lost or
        # reordered.
        if handoff is not None:
            handoff.hand_over(self._on_frame)
        link.on_frame = self._on_frame

    @property
    def logical_ps(self) -> int:
        """This node's simulation clock (0 when not in logical mode)."""
        return self.clock.ps if self.clock is not None else 0

    @property
    def sim_elapsed_ps(self) -> int:
        """Simulation time this phase consumed (logical mode; 0 otherwise)."""
        return self.clock.elapsed_ps if self.clock is not None else 0

    def _on_frame(self, payload: bytes) -> None:
        self._q.put(json.loads(payload.decode("utf-8")))

    def _paced(self, frame: dict, buffered: bool = False) -> dict:
        ts = frame.get("_ts")
        if self.logical:
            if ts is None or self.delay_ps <= 0:
                return frame
            due = int(ts) + self.delay_ps
            lateness_ps = self.clock.ps - due
            if lateness_ps > 0 and not buffered:
                # this node already executed past the frame's modeled arrival: the
                # distributed run did NOT follow the sequential schedule -- record it
                self.late_events += 1
                self.max_lateness_ps = max(self.max_lateness_ps, lateness_ps)
                self.max_lateness_ns = max(self.max_lateness_ns, -(-lateness_ps // 1000))
            else:
                # on time: the clock jumps to the arrival. A `buffered` frame
                # (recv_by) arrived by the receiver's query time and waited in its
                # inbox, which is the modeled behavior, not a schedule violation.
                self.on_time_events += 1
                self.clock.advance_to(due)
            return frame
        if ts is None or self.delay_ns <= 0:
            return frame
        # sender clock -> local clock, plus the modeled propagation delay
        deadline = int(ts) - self.peer_offset_ns + self.delay_ns
        wait_ns = deadline - time_ns()
        if wait_ns > 0:
            sleep(wait_ns / 1e9)
            self.on_time_events += 1
        else:
            self.late_events += 1
            self.max_lateness_ns = max(self.max_lateness_ns, -wait_ns)
        return frame

    def send(self, kind: str, body: dict, timed: bool = True) -> None:
        """Send a frame. ``timed=False`` marks an access to the MODELED quantum
        layer (the shared register: BSM, measurement of a stored qubit) rather
        than a classical message: it carries no timestamp, so it neither costs
        modeled channel delay nor advances the receiver's clock, and it is not
        counted by the lateness certificate. Classical messages stay timed."""
        frame: dict = {_TAG: kind, "body": body}
        if not timed:
            pass
        elif self.logical:
            if self.delay_ps > 0:
                frame["_ts"] = self.clock.ps        # simulation clock, not wall clock
        elif self.delay_ns > 0:
            frame["_ts"] = time_ns()
        self.link.send(json.dumps(frame, separators=(",", ":")).encode("utf-8"))

    def _take(self, expected: str, timeout: float) -> dict:
        for n, frame in enumerate(self._pending):
            if frame.get(_TAG) == expected:
                return self._pending.pop(n)
        while True:
            frame = self._q.get(timeout=timeout)
            if frame.get(_TAG) == expected:
                return frame
            self._pending.append(frame)

    def recv_kind(self, expected: str, timeout: float = 120.0) -> dict:
        """Receive the next frame of ``expected`` kind, setting aside frames of
        other kinds (in order) for later receives -- for a node that interleaves
        two message streams on one link."""
        return self._paced(self._take(expected, timeout))["body"]

    def recv_by(self, expected: str, deadline_ps: int | None,
                timeout: float = 120.0) -> tuple[dict, int] | None:
        """Logical mode: receive the next ``expected`` frame only if it has
        *arrived* by ``deadline_ps`` in simulation time; return (body, arrival_ps).

        A frame still in flight at the deadline is put back (the clock does not
        move), so a node can ask "what do I know at time T" without peeking into
        its own future. ``deadline_ps=None`` waits for the frame unconditionally.
        """
        if not self.logical:
            raise RuntimeError("recv_by needs the logical clock")
        frame = self._take(expected, timeout)
        ts = frame.get("_ts")
        if ts is None:                     # zero delay: frames carry no stamp, so the
            ts = frame["body"].get("t_send_ps")   # sender may name its send time
        arrival = int(ts) + max(self.delay_ps, 0) if ts is not None else self.clock.ps
        if deadline_ps is not None and arrival > deadline_ps:
            self._pending.insert(0, frame)
            return None
        body = self._paced(frame, buffered=True)["body"]
        self.clock.advance_to(arrival)
        return body, self.clock.ps

    def recv(self, expected: str, timeout: float = 120.0) -> dict:
        if self._pending:
            return self.recv_kind(expected, timeout)
        frame = self._paced(self._q.get(timeout=timeout))
        if frame.get(_TAG) != expected:
            raise ValueError(f"expected {expected!r}, got {frame.get(_TAG)!r}")
        return frame["body"]

    def recv_any(self, timeout: float = 120.0) -> tuple[str, dict]:
        """Receive the next frame, returning (kind, body) — for a serve loop that
        handles more than one message type (e.g. Cascade parity requests until done)."""
        frame = self._paced(self._q.get(timeout=timeout))
        return frame.get(_TAG), frame["body"]

    def call(self, kind: str, body: dict, expected: str, timeout: float = 120.0,
             timed: bool = True) -> dict:
        self.send(kind, body, timed=timed)
        return self.recv(expected, timeout=timeout)


class RemoteQuantumManager:
    """Measure-only proxy: forwards batched measurements to the remote service."""

    def __init__(self, rpc: RpcChannel):
        self.rpc = rpc

    def measure_batch(self, requests: list[tuple[int, int]],
                      current_time: float | None = None) -> list[int]:
        """requests: list of (qubit_id, angle_code). Returns outcomes in order."""
        body = {"reqs": [[int(q), int(c)] for q, c in requests]}
        if current_time is not None:
            body["current_time"] = float(current_time)
        resp = self.rpc.call("MEASURE_REQ", body,
                             expected="MEASURE_RESP", timed=False)
        return resp["outcomes"]
