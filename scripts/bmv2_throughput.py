#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measure sustainable 0x7101 photon-frame throughput through BMv2.

The public entry point runs from the controller and uses FABlib to execute a
paced raw-socket sender on Alice and a sequence-checking raw-socket receiver on
Bob.  The same file is uploaded to both nodes; its private remote modes use only
the Python standard library.

Example:
    python scripts/bmv2_throughput.py --slice qfabric-bb84
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import select
import shlex
import socket
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))
RESULTS_DIR = PROJECT_DIR / "results"
REMOTE_SCRIPT = "qfabric/scripts/bmv2_throughput.py"
ETHERTYPE_PHOTON = 0x7101
MAX_PHOTON_COUNT = 8
PHOTON_HEADER_FORMAT = "!4B3IB"
FRAME_SIZE = 60
COUNTER_NAMES = ("photon_tx_counter", "photon_drop_counter")
NIC_STAT_NAMES = (
    "rx_packets",
    "tx_packets",
    "rx_dropped",
    "tx_dropped",
    "rx_errors",
    "tx_errors",
    "rx_missed_errors",
)


def _mac_bytes(mac: str) -> bytes:
    parts = mac.split(":")
    if len(parts) != 6:
        raise ValueError(f"invalid MAC address: {mac!r}")
    return bytes(int(part, 16) for part in parts)


def build_photon_frame(
    sequence: int,
    src_mac: str,
    dst_mac: str,
    photon_count: int = 1,
    timestamp_ns: int | None = None,
) -> bytearray:
    """Build the same minimum-sized frame as ``qne.photon.PhotonPacket``."""
    timestamp_ns = time.time_ns() if timestamp_ns is None else timestamp_ns
    photon_count = max(1, min(int(photon_count), MAX_PHOTON_COUNT))
    ethernet = _mac_bytes(dst_mac) + _mac_bytes(src_mac) + struct.pack("!H", ETHERTYPE_PHOTON)
    photon = struct.pack(
        PHOTON_HEADER_FORMAT,
        1,
        sequence & 1,
        (sequence >> 1) & 1,
        0,
        sequence & 0xFFFFFFFF,
        (timestamp_ns >> 32) & 0xFFFFFFFF,
        timestamp_ns & 0xFFFFFFFF,
        photon_count,
    )
    return bytearray((ethernet + photon).ljust(FRAME_SIZE, b"\x00"))


def parse_photon_sequence(frame: bytes) -> int | None:
    """Return a 0x7101 frame's sequence number, or ``None`` for other frames."""
    if len(frame) < 31 or frame[12:14] != ETHERTYPE_PHOTON.to_bytes(2, "big"):
        return None
    return struct.unpack_from("!I", frame, 18)[0]


def _safe_div(numerator: float, denominator: float) -> float:
    return numerator / denominator if denominator else 0.0


def sustainable_rate(
    trials: Iterable[dict[str, Any]], loss_limit_percent: float = 0.1
) -> float | None:
    """Highest achieved rate among trials whose measured loss is below the limit."""
    passing = [
        float(trial["achieved_send_rate_fps"])
        for trial in trials
        if trial.get("error") is None
        and float(trial.get("loss_percent", math.inf)) < loss_limit_percent
    ]
    return max(passing) if passing else None


def summarize_trials(
    trials: list[dict[str, Any]], loss_limit_percent: float = 0.1
) -> dict[str, Any]:
    """Return the paper-facing sustainable-rate summary for zero-loss trials."""
    rate = sustainable_rate(trials, loss_limit_percent)
    passing = [
        trial.get("target_rate_fps", "max")
        for trial in trials
        if trial.get("error") is None
        and float(trial.get("loss_percent", math.inf)) < loss_limit_percent
    ]
    return {
        "loss_limit_percent": loss_limit_percent,
        "sustainable_rate_fps": rate,
        "passing_target_rates_fps": passing,
    }


def _remote_send(args: argparse.Namespace) -> int:
    if not hasattr(socket, "AF_PACKET"):
        raise RuntimeError("raw photon sending requires Linux AF_PACKET")
    frame = build_photon_frame(
        args.sequence_start, args.src_mac, args.dst_mac, args.photon_count
    )
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETHERTYPE_PHOTON))
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16 * 1024 * 1024)
    sock.bind((args.interface, 0))

    target_rate = args.target_rate
    batch_size = 1
    if target_rate > 0:
        batch_size = max(1, int(target_rate * args.batch_window_ms / 1000.0))
    started = time.perf_counter()
    sent = 0
    try:
        for index in range(args.frames):
            sequence = args.sequence_start + index
            now_ns = time.time_ns()
            struct.pack_into("!I", frame, 18, sequence & 0xFFFFFFFF)
            struct.pack_into("!I", frame, 22, (now_ns >> 32) & 0xFFFFFFFF)
            struct.pack_into("!I", frame, 26, now_ns & 0xFFFFFFFF)
            sock.send(frame)
            sent += 1
            if target_rate > 0 and (sent % batch_size == 0 or sent == args.frames):
                deadline = started + sent / target_rate
                delay = deadline - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
    finally:
        ended = time.perf_counter()
        sock.close()

    duration = ended - started
    print(json.dumps({
        "sent_frames": sent,
        "send_duration_s": duration,
        "achieved_send_rate_fps": _safe_div(sent, duration),
        "target_rate_fps": target_rate if target_rate > 0 else None,
        "batch_size": batch_size,
    }))
    return 0


def _packet_socket_stats(sock: socket.socket) -> tuple[int | None, int | None]:
    """Read Linux PACKET_STATISTICS (delivered-to-socket packets, socket drops)."""
    try:
        raw = sock.getsockopt(263, 6, 8)  # SOL_PACKET, PACKET_STATISTICS, tpacket_stats
        return struct.unpack("II", raw[:8])
    except OSError:
        return None, None


def _remote_receive(args: argparse.Namespace) -> int:
    if not hasattr(socket, "AF_PACKET"):
        raise RuntimeError("raw photon receiving requires Linux AF_PACKET")
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETHERTYPE_PHOTON))
    requested_buffer = 64 * 1024 * 1024
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, requested_buffer)
    sock.bind((args.interface, 0))
    Path(args.ready_file).write_text("ready\n")

    expected_end = args.sequence_start + args.frames
    seen: set[int] = set()
    duplicate_frames = 0
    out_of_order_frames = 0
    out_of_range_frames = 0
    max_sequence = -1
    first_arrival: float | None = None
    last_arrival: float | None = None
    deadline = time.monotonic() + args.timeout

    try:
        while time.monotonic() < deadline:
            now = time.monotonic()
            if last_arrival is not None and now - last_arrival >= args.idle_timeout:
                break
            readable, _, _ = select.select([sock], [], [], min(0.2, deadline - now))
            if not readable:
                continue
            frame = sock.recv(65535)
            sequence = parse_photon_sequence(frame)
            if sequence is None:
                continue
            if not (args.sequence_start <= sequence < expected_end):
                out_of_range_frames += 1
                continue
            arrived = time.monotonic()
            if first_arrival is None:
                first_arrival = arrived
            last_arrival = arrived
            if sequence in seen:
                duplicate_frames += 1
                continue
            if sequence < max_sequence:
                out_of_order_frames += 1
            max_sequence = max(max_sequence, sequence)
            seen.add(sequence)
            if len(seen) == args.frames:
                break
    finally:
        packet_socket_packets, packet_socket_drops = _packet_socket_stats(sock)
        actual_buffer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        sock.close()

    arrival_duration = (
        last_arrival - first_arrival
        if first_arrival is not None and last_arrival is not None
        else 0.0
    )
    result = {
        "received_unique_frames": len(seen),
        "missing_frames": args.frames - len(seen),
        "duplicate_frames": duplicate_frames,
        "out_of_order_frames": out_of_order_frames,
        "out_of_range_frames": out_of_range_frames,
        "first_sequence": min(seen) if seen else None,
        "last_sequence": max(seen) if seen else None,
        "arrival_duration_s": arrival_duration,
        "wire_arrival_rate_fps": _safe_div(max(0, len(seen) - 1), arrival_duration),
        "packet_socket_packets": packet_socket_packets,
        "packet_socket_drops": packet_socket_drops,
        "receive_buffer_bytes": actual_buffer,
    }
    Path(args.output).write_text(json.dumps(result))
    return 0


def _parse_rates(text: str) -> list[float | None]:
    rates: list[float | None] = []
    for token in text.split(","):
        token = token.strip().lower()
        if token in {"max", "unpaced", "none"}:
            rates.append(None)
        else:
            rate = float(token)
            if rate <= 0:
                raise argparse.ArgumentTypeError("rates must be positive or 'max'")
            rates.append(rate)
    if not rates:
        raise argparse.ArgumentTypeError("at least one rate is required")
    return rates


def _parse_counter(output: str, name: str, index: int = 0) -> int:
    patterns = (
        # simple_switch_CLI for a packets_and_bytes counter:
        #   "photon_tx_counter[0]= (204707940 bytes, 3411799 packets)"
        rf"\b{re.escape(name)}\s*\[\s*{index}\s*\]\s*=\s*\(\s*\d+\s*bytes\s*,\s*(\d+)\s*packets",
        rf"\b{re.escape(name)}\s*\[\s*{index}\s*\]\s*=\s*(\d+)",
        rf"\b{re.escape(name)}\s+{index}\s*[:=]\s*(\d+)",
    )
    for pattern in patterns:
        match = re.search(pattern, output, re.IGNORECASE)
        if match:
            return int(match.group(1))
    raise RuntimeError(f"could not parse {name}[{index}] from BMv2 CLI output:\n{output}")


def _read_p4_counters(switch: Any, wavelength: int = 0) -> dict[str, int]:
    from scripts.deploy_fabric import _bmv2_cli

    cli = _bmv2_cli(switch)
    counters: dict[str, int] = {}
    for name in COUNTER_NAMES:
        command = f'echo "counter_read {name} {wavelength}" | {cli} --thrift-port 9090'
        output, _ = switch.execute(command, quiet=True)
        counters[name] = _parse_counter(output, name, wavelength)
    return counters


def _validate_interface(interface: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", interface):
        raise ValueError(f"unsafe interface name: {interface!r}")
    return interface


def _read_nic_stats(node: Any, interface: str) -> dict[str, int]:
    interface = _validate_interface(interface)
    paths = " ".join(
        f"/sys/class/net/{interface}/statistics/{name}" for name in NIC_STAT_NAMES
    )
    output, _ = node.execute(f"cat {paths}", quiet=True)
    values = [int(line.strip()) for line in output.splitlines() if line.strip().isdigit()]
    if len(values) != len(NIC_STAT_NAMES):
        raise RuntimeError(f"could not read NIC statistics for {interface}: {output!r}")
    return dict(zip(NIC_STAT_NAMES, values))


def _delta(after: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    return {name: after[name] - before[name] for name in before}


def _remote_path_command(arguments: list[str]) -> str:
    # Keep $HOME double-quoted (rather than shlex-quoting the dollar sign) so the
    # remote user's shell expands it before sudo starts the stdlib-only worker.
    return f'python3 "$HOME/{REMOTE_SCRIPT}" ' + shlex.join(arguments)


def _upload_remote_script(alice: Any, bob: Any) -> None:
    local = str(Path(__file__).resolve())
    for node in (alice, bob):
        node.execute("mkdir -p ~/qfabric/scripts", quiet=True)
        node.upload_file(local, REMOTE_SCRIPT)


def _poll_remote_json(node: Any, path: str, timeout_s: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        output, _ = node.execute(
            f"sudo test -s {shlex.quote(path)} && sudo cat {shlex.quote(path)} || true",
            quiet=True,
        )
        if output.strip():
            return json.loads(output)
        time.sleep(0.5)
    log_path = path + ".log"
    log, _ = node.execute(f"sudo cat {shlex.quote(log_path)} 2>/dev/null || true", quiet=True)
    raise TimeoutError(f"receiver did not produce {path} within {timeout_s:.1f}s; log:\n{log}")


def _locate_drops(
    sent: int,
    received: int,
    nic: dict[str, dict[str, int]],
    p4_ingress: int,
    p4_drops: int,
) -> dict[str, int]:
    """Best-effort drop localization; dedicated-interface background traffic may skew it."""
    p4_forwarded = max(0, p4_ingress - p4_drops)
    return {
        "sender_reported_minus_alice_nic_tx": max(0, sent - nic["alice"]["tx_packets"]),
        "alice_nic_tx_minus_switch_ingress_nic_rx": max(
            0, nic["alice"]["tx_packets"] - nic["switch_ingress"]["rx_packets"]
        ),
        "switch_ingress_nic_rx_minus_p4_ingress": max(
            0, nic["switch_ingress"]["rx_packets"] - p4_ingress
        ),
        "p4_loss_table_drops": p4_drops,
        "p4_forwarded_minus_switch_egress_nic_tx": max(
            0, p4_forwarded - nic["switch_egress"]["tx_packets"]
        ),
        "switch_egress_nic_tx_minus_bob_nic_rx": max(
            0, nic["switch_egress"]["tx_packets"] - nic["bob"]["rx_packets"]
        ),
        "bob_nic_rx_minus_receiver_unique": max(0, nic["bob"]["rx_packets"] - received),
    }


def _run_trial(
    *,
    alice: Any,
    bob: Any,
    switch: Any,
    alice_interface: str,
    bob_interface: str,
    switch_ingress_interface: str,
    switch_egress_interface: str,
    alice_mac: str,
    switch_alice_mac: str,
    frames: int,
    sequence_start: int,
    target_rate: float | None,
    photon_count: int,
    batch_window_ms: float,
    trial_number: int,
) -> dict[str, Any]:
    expected_duration = frames / target_rate if target_rate else 5.0
    receiver_timeout = max(15.0, expected_duration * 1.5 + 8.0)
    stem = f"/tmp/qfabric_bmv2_throughput_{os.getpid()}_{trial_number}"
    receive_output = stem + ".json"
    ready_file = stem + ".ready"
    receive_log = receive_output + ".log"
    pid_file = stem + ".pid"

    receive_args = [
        "--_remote-receive",
        "--interface", bob_interface,
        "--frames", str(frames),
        "--sequence-start", str(sequence_start),
        "--timeout", str(receiver_timeout),
        "--idle-timeout", "2.0",
        "--output", receive_output,
        "--ready-file", ready_file,
    ]
    receive_cmd = "sudo " + _remote_path_command(receive_args)
    shell = (
        f"sudo rm -f {shlex.quote(receive_output)} {shlex.quote(ready_file)} "
        f"{shlex.quote(receive_log)} {shlex.quote(pid_file)}; "
        f"nohup {receive_cmd} >{shlex.quote(receive_log)} 2>&1 & "
        f"echo $! >{shlex.quote(pid_file)}"
    )
    bob.execute(shell, quiet=True)

    ready_deadline = time.monotonic() + 10.0
    while time.monotonic() < ready_deadline:
        ready, _ = bob.execute(
            f"sudo test -f {shlex.quote(ready_file)} && echo READY || true", quiet=True
        )
        if "READY" in ready:
            break
        time.sleep(0.25)
    else:
        log, _ = bob.execute(f"sudo cat {shlex.quote(receive_log)} 2>/dev/null || true", quiet=True)
        raise RuntimeError(f"Bob receiver did not become ready; log:\n{log}")

    before_p4 = _read_p4_counters(switch)
    before_nic = {
        "alice": _read_nic_stats(alice, alice_interface),
        "switch_ingress": _read_nic_stats(switch, switch_ingress_interface),
        "switch_egress": _read_nic_stats(switch, switch_egress_interface),
        "bob": _read_nic_stats(bob, bob_interface),
    }

    send_args = [
        "--_remote-send",
        "--interface", alice_interface,
        "--src-mac", alice_mac,
        "--dst-mac", switch_alice_mac,
        "--frames", str(frames),
        "--sequence-start", str(sequence_start),
        "--target-rate", str(target_rate or 0),
        "--photon-count", str(photon_count),
        "--batch-window-ms", str(batch_window_ms),
    ]
    try:
        sender_output, sender_stderr = alice.execute(
            "sudo " + _remote_path_command(send_args), quiet=True
        )
        try:
            sender = json.loads(sender_output.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Alice sender did not return JSON; stdout={sender_output!r}, "
                f"stderr={sender_stderr!r}"
            ) from exc
        receiver = _poll_remote_json(bob, receive_output, receiver_timeout + 5.0)
    finally:
        bob.execute(
            f"sudo sh -c 'test -s {shlex.quote(pid_file)} && "
            f"kill $(cat {shlex.quote(pid_file)}) 2>/dev/null || true'",
            quiet=True,
        )

    after_p4 = _read_p4_counters(switch)
    after_nic = {
        "alice": _read_nic_stats(alice, alice_interface),
        "switch_ingress": _read_nic_stats(switch, switch_ingress_interface),
        "switch_egress": _read_nic_stats(switch, switch_egress_interface),
        "bob": _read_nic_stats(bob, bob_interface),
    }
    p4 = _delta(after_p4, before_p4)
    nic = {name: _delta(after_nic[name], before_nic[name]) for name in before_nic}
    sent = int(sender["sent_frames"])
    received = int(receiver["received_unique_frames"])
    p4_ingress = p4["photon_tx_counter"]
    p4_drops = p4["photon_drop_counter"]
    p4_forwarded = max(0, p4_ingress - p4_drops)
    send_duration = float(sender["send_duration_s"])

    return {
        "target_rate_fps": target_rate if target_rate else "max",
        "frames_requested": frames,
        "photon_count": photon_count,
        **sender,
        **receiver,
        "received_rate_fps": _safe_div(received, send_duration),
        "loss_percent": 100.0 * _safe_div(sent - received, sent),
        "switch_counted_ingress": p4_ingress,
        "switch_counted_egress": p4_forwarded,
        "switch_loss_table_drops": p4_drops,
        "p4_counters": p4,
        "nic_counters": nic,
        "drop_localization": _locate_drops(
            sent, received, nic, p4_ingress, p4_drops
        ),
        "sequence_start": sequence_start,
    }


def _loss_threshold(distance_km: float, attenuation_db_per_km: float) -> tuple[float, int]:
    probability = 1.0 - 10.0 ** (-attenuation_db_per_km * distance_km / 10.0)
    threshold = min((1 << 32) - 1, max(0, int(probability * (1 << 32))))
    return probability, threshold


def run_benchmark(
    slice_obj: Any,
    *,
    frames: int = 200_000,
    rates: Iterable[float | None] = (5_000, 10_000, 20_000, 50_000, 100_000, 200_000, None),
    photon_count: int = 1,
    loss_limit_percent: float = 0.1,
    loss_distance_km: float = 10.0,
    attenuation_db_per_km: float = 0.2,
    loss_check_rate: float = 10_000,
    batch_window_ms: float = 1.0,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the benchmark on an existing configured FABRIC slice.

    This is the notebook-callable API.  ``slice_obj`` is a FABlib slice whose
    nodes are named alice, bob, and switch and whose BMv2 tables are configured.
    """
    from scripts.deploy_fabric import get_channel_loss, set_channel_loss

    if frames <= 0:
        raise ValueError("frames must be positive")
    if not 1 <= photon_count <= MAX_PHOTON_COUNT:
        raise ValueError(f"photon_count must be between 1 and {MAX_PHOTON_COUNT}")
    rates = list(rates)

    alice = slice_obj.get_node("alice")
    bob = slice_obj.get_node("bob")
    switch = slice_obj.get_node("switch")
    alice_port = alice.get_interface(network_name="net_alice_switch")
    bob_port = bob.get_interface(network_name="net_switch_bob")
    switch_alice_port = switch.get_interface(network_name="net_alice_switch")
    switch_bob_port = switch.get_interface(network_name="net_switch_bob")
    interfaces = {
        "alice": alice_port.get_device_name(),
        "bob": bob_port.get_device_name(),
        "switch_ingress": switch_alice_port.get_device_name(),
        "switch_egress": switch_bob_port.get_device_name(),
    }

    _upload_remote_script(alice, bob)
    original_threshold = get_channel_loss(slice_obj)
    zero_loss_trials: list[dict[str, Any]] = []
    loss_trial: dict[str, Any] | None = None
    sequence_start = 1_000_000
    trial_number = 0
    loss_probability, nonzero_threshold = _loss_threshold(
        loss_distance_km, attenuation_db_per_km
    )

    print(f"Original switch threshold: {original_threshold}")
    try:
        set_channel_loss(slice_obj, 0)
        for target_rate in rates:
            trial_number += 1
            label = "max" if target_rate is None else f"{target_rate:g} fps"
            print(f"Running zero-loss trial at {label}...")
            trial = _run_trial(
                alice=alice,
                bob=bob,
                switch=switch,
                alice_interface=interfaces["alice"],
                bob_interface=interfaces["bob"],
                switch_ingress_interface=interfaces["switch_ingress"],
                switch_egress_interface=interfaces["switch_egress"],
                alice_mac=alice_port.get_mac(),
                switch_alice_mac=switch_alice_port.get_mac(),
                frames=frames,
                sequence_start=sequence_start,
                target_rate=target_rate,
                photon_count=photon_count,
                batch_window_ms=batch_window_ms,
                trial_number=trial_number,
            )
            zero_loss_trials.append(trial)
            sequence_start += frames + 1_000
            print(
                f"  achieved={trial['achieved_send_rate_fps']:.0f} fps, "
                f"received={trial['received_rate_fps']:.0f} fps, "
                f"loss={trial['loss_percent']:.4f}%"
            )

        set_channel_loss(slice_obj, nonzero_threshold)
        trial_number += 1
        print(
            f"Running loss-table confirmation at {loss_distance_km:g} km "
            f"(P_loss={loss_probability:.4f})..."
        )
        loss_trial = _run_trial(
            alice=alice,
            bob=bob,
            switch=switch,
            alice_interface=interfaces["alice"],
            bob_interface=interfaces["bob"],
            switch_ingress_interface=interfaces["switch_ingress"],
            switch_egress_interface=interfaces["switch_egress"],
            alice_mac=alice_port.get_mac(),
            switch_alice_mac=switch_alice_port.get_mac(),
            frames=frames,
            sequence_start=sequence_start,
            target_rate=loss_check_rate,
            photon_count=photon_count,
            batch_window_ms=batch_window_ms,
            trial_number=trial_number,
        )
    finally:
        set_channel_loss(slice_obj, original_threshold)
        print(f"Restored switch threshold: {original_threshold}")

    expected_frame_drop_probability = loss_probability ** photon_count
    if loss_trial is not None:
        p4_ingress = loss_trial["switch_counted_ingress"]
        loss_trial["configured_distance_km"] = loss_distance_km
        loss_trial["configured_photon_loss_probability"] = loss_probability
        loss_trial["configured_threshold"] = nonzero_threshold
        loss_trial["expected_frame_drop_probability"] = expected_frame_drop_probability
        loss_trial["observed_p4_frame_drop_probability"] = _safe_div(
            loss_trial["switch_loss_table_drops"], p4_ingress
        )

    result = {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "slice": slice_obj.get_name() if hasattr(slice_obj, "get_name") else None,
        "frame": {
            "ethertype": "0x7101",
            "size_bytes_without_fcs": FRAME_SIZE,
            "photon_count": photon_count,
        },
        "configuration": {
            "frames_per_trial": frames,
            "rates_fps": [rate if rate is not None else "max" for rate in rates],
            "batch_window_ms": batch_window_ms,
            "interfaces": interfaces,
            "original_loss_threshold": original_threshold,
        },
        "zero_loss_trials": zero_loss_trials,
        "summary": summarize_trials(zero_loss_trials, loss_limit_percent),
        "loss_table_confirmation": loss_trial,
        "counter_notes": {
            "switch_counted_ingress": (
                "BMv2 photon_tx_counter[0]: wavelength-0 frames that hit "
                "quantum_channel_params"
            ),
            "switch_loss_table_drops": (
                "BMv2 photon_drop_counter[0]: frames whose entire pulse was lost"
            ),
            "switch_counted_egress": (
                "derived as photon_tx_counter - photon_drop_counter; the P4 program "
                "does not define a separate egress counter"
            ),
            "nic_counters": "Linux sysfs packet/drop/error deltas on each data interface",
            "packet_socket_drops": "Bob AF_PACKET PACKET_STATISTICS tp_drops",
        },
    }

    if output_path is None:
        output_path = RESULTS_DIR / f"bmv2_throughput_{datetime.now().date().isoformat()}.json"
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, indent=2) + "\n")
    result["output_path"] = str(output_path)
    print(f"Saved benchmark: {output_path}")
    return result


def run_on_slice(slice_name: str, **kwargs: Any) -> dict[str, Any]:
    """Notebook-friendly wrapper that obtains an existing slice by name."""
    from scripts.deploy_fabric import get_fablib

    fablib = get_fablib()
    return run_benchmark(fablib.get_slice(name=slice_name), **kwargs)


def dry_run_result(
    rates: Iterable[float | None], loss_limit_percent: float = 0.1
) -> dict[str, Any]:
    """Exercise aggregation and JSON output without FABlib, root, or a slice."""
    trials = []
    for rate in rates:
        achieved = 300_000.0 if rate is None else float(rate) * 0.995
        loss = 0.0 if achieved < 150_000 else 0.2
        trials.append({
            "target_rate_fps": rate if rate is not None else "max",
            "achieved_send_rate_fps": achieved,
            "received_rate_fps": achieved * (1.0 - loss / 100.0),
            "loss_percent": loss,
            "error": None,
        })
    return {
        "dry_run": True,
        "zero_loss_trials": trials,
        "summary": summarize_trials(trials, loss_limit_percent),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slice", help="existing FABRIC slice name")
    parser.add_argument("--frames", type=int, default=200_000, help="frames per trial")
    parser.add_argument(
        "--rates",
        default="5000,10000,20000,50000,100000,200000,max",
        help="comma-separated target frame rates; use 'max' for unpaced",
    )
    parser.add_argument("--photon-count", type=int, default=1, choices=range(1, 9))
    parser.add_argument("--loss-limit-percent", type=float, default=0.1)
    parser.add_argument("--loss-distance-km", type=float, default=10.0)
    parser.add_argument("--attenuation-db-per-km", type=float, default=0.2)
    parser.add_argument("--loss-check-rate", type=float, default=10_000)
    parser.add_argument("--batch-window-ms", type=float, default=1.0)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dry-run", action="store_true")

    # Private modes used after this script is uploaded to Alice/Bob.
    parser.add_argument("--_remote-send", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_remote-receive", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--interface", help=argparse.SUPPRESS)
    parser.add_argument("--src-mac", help=argparse.SUPPRESS)
    parser.add_argument("--dst-mac", help=argparse.SUPPRESS)
    parser.add_argument("--sequence-start", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--target-rate", type=float, default=0.0, help=argparse.SUPPRESS)
    parser.add_argument("--timeout", type=float, default=30.0, help=argparse.SUPPRESS)
    parser.add_argument("--idle-timeout", type=float, default=2.0, help=argparse.SUPPRESS)
    parser.add_argument("--output-path", dest="remote_output", help=argparse.SUPPRESS)
    parser.add_argument("--ready-file", help=argparse.SUPPRESS)
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    # argparse maps public --output to the same value needed by the private receiver.
    if args._remote_receive:
        args.output = str(args.output) if args.output else args.remote_output
        if not all((args.interface, args.output, args.ready_file)):
            parser.error("remote receiver requires interface, output, and ready-file")
        return _remote_receive(args)
    if args._remote_send:
        if not all((args.interface, args.src_mac, args.dst_mac)):
            parser.error("remote sender requires interface, src-mac, and dst-mac")
        return _remote_send(args)

    rates = _parse_rates(args.rates)
    if args.dry_run:
        result = dry_run_result(rates, args.loss_limit_percent)
        print(json.dumps(result, indent=2))
        return 0
    if not args.slice:
        parser.error("--slice is required unless --dry-run is used")
    run_on_slice(
        args.slice,
        frames=args.frames,
        rates=rates,
        photon_count=args.photon_count,
        loss_limit_percent=args.loss_limit_percent,
        loss_distance_km=args.loss_distance_km,
        attenuation_db_per_km=args.attenuation_db_per_km,
        loss_check_rate=args.loss_check_rate,
        batch_window_ms=args.batch_window_ms,
        output_path=args.output,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
