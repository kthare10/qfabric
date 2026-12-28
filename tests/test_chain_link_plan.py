"""Port and MAC plan for repeater chains through the P4 switch (no slice needed)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import deploy_fabric as df  # noqa: E402


class _Iface:
    def __init__(self, dev, mac):
        self._dev, self._mac = dev, mac

    def get_device_name(self):
        return self._dev

    def get_mac(self):
        return self._mac


class _Node:
    def __init__(self, name):
        self.name, self.ifaces = name, {}

    def get_interface(self, network_name):
        return self.ifaces[network_name]


class _Net:
    def __init__(self, name):
        self._name = name

    def get_name(self):
        return self._name


class _Slice:
    """Fake slice: every network joins one host NIC to one switch NIC."""

    def __init__(self, k):
        self.nodes = {n: _Node(n) for n in ["alice", "bob", "switch",
                                            *(f"station{i}" for i in range(1, k + 1))]}
        nets = [("net_alice_switch", "alice"), ("net_switch_bob", "bob")]
        for i in range(1, k + 1):
            nets += [(net, host) for net, host, _, _ in df._chain_segments(i)]
        self.nets = [_Net(n) for n, _ in nets]
        for j, (net, host) in enumerate(nets):
            self.nodes[host].ifaces[net] = _Iface(f"{host}-{net}", f"02:00:00:00:{j:02x}:01")
            self.nodes["switch"].ifaces[net] = _Iface(f"sw-{net}", f"02:00:00:00:{j:02x}:02")

    def get_node(self, name):
        return self.nodes[name]

    def get_network_services(self):
        return self.nets


def test_two_station_plan_ports_and_maps():
    s = _Slice(2)
    assert df.chain_num_stations(s) == 2
    plan = df.chain_link_plan(s)

    # ports 2..9: ar1 alice, ar1 station, rb1 station, rb1 bob, then station 2
    assert [p for p, _ in plan["switch_ports"]] == list(range(2, 10))
    assert plan["switch_ports"][0][1] == "sw-net_ar1_a"
    assert plan["switch_ports"][7][1] == "sw-net_rb2_b"

    # both directions of 4 links, each pair forwarding to its peer port
    pairs = {(i, o) for i, o, _, _ in plan["pairs"]}
    assert pairs == {(2, 3), (3, 2), (4, 5), (5, 4), (6, 7), (7, 6), (8, 9), (9, 8)}
    # egress rewrite uses the egress segment's switch MAC and host MAC
    by_in = {i: (sw, host) for i, _, sw, host in plan["pairs"]}
    st1_ar = s.nodes["station1"].ifaces["net_ar1_s"].get_mac()
    sw_ar1_s = s.nodes["switch"].ifaces["net_ar1_s"].get_mac()
    assert by_in[2] == (sw_ar1_s, st1_ar)          # alice -> station 1

    nodes = plan["nodes"]
    assert set(nodes["alice"]) == {"ab", "ar1", "ar2"}
    assert set(nodes["bob"]) == {"ab", "rb1", "rb2"}
    assert set(nodes["station2"]) == {"ar", "rb"}
    # every link endpoint sends to the switch port MAC on its own segment
    a_ar1 = nodes["alice"]["ar1"]
    assert a_ar1["iface"] == "alice-net_ar1_a"
    assert a_ar1["dst_mac"] == s.nodes["switch"].ifaces["net_ar1_a"].get_mac()
    # no two links of one node share an interface (raw 0x7102 needs one per link)
    for links in nodes.values():
        ifaces = [spec["iface"] for spec in links.values()]
        assert len(ifaces) == len(set(ifaces))


def test_plain_slice_has_no_chain():
    assert df.chain_num_stations(_Slice(0)) == 0
