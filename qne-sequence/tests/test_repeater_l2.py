"""Repeater chains over the raw-L2 0x7102 transport (ReliableLink).

On a slice every chain link has its own NIC pair and the P4 switch forwards by
ingress port, so each link is a point-to-point datagram pipe. Here each pipe is
a ``LoopbackDatagram`` pair and the K+2 nodes run as threads, so the test
exercises the chain's link set-up order (Bob listens on all of his links before
accepting any), the reliable shim under the RPC/herald traffic, and the logical
clock, without AF_PACKET.
"""

from __future__ import annotations

import threading

import pytest

from qne_sequence.distributed_repeater import ROLES, run_repeater_node
from qne_sequence.l2_link import LoopbackDatagram


def _l2_plan(k: int) -> dict[str, dict[str, dict]]:
    """Per-node l2_links maps, one LoopbackDatagram pair per chain link."""
    plan: dict[str, dict[str, dict]] = {"alice": {}, "bob": {}}
    a, b = LoopbackDatagram.pair()
    plan["alice"]["ab"], plan["bob"]["ab"] = {"backend": a}, {"backend": b}
    for i in range(1, k + 1):
        st = plan.setdefault(f"st{i}", {})
        a_side, s_side = LoopbackDatagram.pair()
        plan["alice"][f"ar{i}"], st["ar"] = {"backend": a_side}, {"backend": s_side}
        s_side2, b_side = LoopbackDatagram.pair()
        st["rb"], plan["bob"][f"rb{i}"] = {"backend": s_side2}, {"backend": b_side}
    return plan


def _run_chain_l2(k: int, *, pairs: int, fidelity: float, delay_ps: int = 0,
                  memory_t2: float | None = None, seed: int = 0) -> dict[str, dict]:
    plan = _l2_plan(k)
    common = dict(port_ab=0, num_stations=k, num_pairs=pairs, fidelity=fidelity,
                  mode="bbm92", sample_fraction=0.2, channel_delay=delay_ps,
                  logical_clock=True, memory_t2=memory_t2)
    jobs = {"bob": (ROLES["bob"], "bob", dict(seed=2 + 100 * seed))}
    for i in range(1, k + 1):
        jobs[f"st{i}"] = (ROLES["repeater"], f"station{i}",
                          dict(station_index=i, seed=2 + i + 100 * seed))
    jobs["alice"] = (ROLES["alice"], "alice", dict(seed=1 + 100 * seed))

    results: dict[str, dict] = {}
    errors: dict[str, BaseException] = {}

    def work(who, role, name, extra):
        try:
            results[who] = run_repeater_node(role, name, "l2", l2_links=plan[who],
                                             **common, **extra)
        except BaseException as exc:          # surfaced by the assertion below
            errors[who] = exc

    threads = [threading.Thread(target=work, args=(who, *job), daemon=True)
               for who, job in jobs.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=180)
    assert not errors, f"chain nodes failed: {errors!r}"
    assert set(results) == set(jobs), f"missing results: {set(jobs) - set(results)}"
    return results


@pytest.mark.parametrize("k", [1, 2])
def test_chain_over_l2_follows_the_werner_law(k):
    f = 0.95
    r = _run_chain_l2(k, pairs=3000, fidelity=f, delay_ps=50_000_000)
    a, b = r["alice"], r["bob"]

    for who in r.values():
        assert who["classical_transport"] == "l2"
        assert who["short_frames"] == 0
        # every timed message took effect at t_send + d: nothing late
        assert who["lookahead"]["late_events"] == 0
    pred = (1 - f ** (k + 1)) / 2
    assert abs(a["qber"] - pred) < 0.05
    for i in range(1, k + 1):
        assert r[f"st{i}"]["swaps"] == 3000
    assert len(b["heralds_per_station"]) == k
    assert a["reconciled"] and b["reconciled"]
    assert a["key"] is not None and a["key"] == b["key"]


def test_herald_delay_charges_memory_time_over_l2():
    """Longer herald delay -> longer modeled wait -> higher QBER (Fig. herald)."""
    short = _run_chain_l2(1, pairs=2000, fidelity=0.99, delay_ps=1_000_000,
                          memory_t2=1.0)
    long = _run_chain_l2(1, pairs=2000, fidelity=0.99, delay_ps=60_000_000_000,
                         memory_t2=1.0)
    assert long["bob"]["mean_modeled_wait_s"] > short["bob"]["mean_modeled_wait_s"]
    assert long["alice"]["qber"] > short["alice"]["qber"] + 0.02
