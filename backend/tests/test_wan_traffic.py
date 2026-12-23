"""Transfer łącza, z którego rozlicza dostawca serwera (liczy go panel)."""

from types import SimpleNamespace

from deployra_backend.services import vitals

HEAD = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"


def counters(**items):
    return {name: SimpleNamespace(bytes_recv=rx, bytes_sent=tx) for name, (rx, tx) in items.items()}


def route(iface, dest="00000000", flags="0003", metric=0, mask="00000000"):
    return f"{iface}\t{dest}\t0100A8C0\t{flags}\t0\t0\t{metric}\t{mask}\t0\t0\t0\n"


def proc(tmp_path, v4="", v6=""):
    (tmp_path / "route").write_text(HEAD + v4)
    (tmp_path / "ipv6_route").write_text(v6)
    return tmp_path


def test_default_route_picks_the_real_card(tmp_path):
    where = proc(tmp_path, route("wg0") + route("eth1", metric=200) + route("eth0", metric=100) + route("docker0", dest="000011AC", flags="0001", mask="0000FFFF"))
    assert vitals.default_interface(where) == "eth0"  # VPN i trasy lokalne się nie liczą, wygrywa mniejsza metryka
    everything = counters(lo=(9, 9), eth0=(100, 40), eth1=(5, 5), docker0=(70, 70), veth12=(70, 70), wg0=(60, 60))
    assert vitals.wan_traffic(everything, where, tmp_path / "none") == {"wan_if": "eth0", "wan_rx": 100, "wan_tx": 40}


def test_ipv6_only_server(tmp_path):
    zero = "0" * 32
    line = f"{zero} 00 {zero} 00 fe800000000000000000000000000001 00000400 00000001 00000000 00000003     ens3\n"
    down = f"{zero} 00 {zero} 00 {zero} ffffffff 00000001 00000000 00200200       lo\n"
    assert vitals.default_interface(proc(tmp_path, v6=down + line)) == "ens3"


def test_bridge_counts_its_physical_card(tmp_path):
    where, sys_net = proc(tmp_path, route("vmbr0")), tmp_path / "sys"
    (sys_net / "vmbr0" / "brif").mkdir(parents=True)
    for port in ("eno1", "tap100i0", "veth101i0", "fwpr102p0"):
        (sys_net / "vmbr0" / "brif" / port).mkdir()
    everything = counters(vmbr0=(10, 10), eno1=(500, 300), tap100i0=(480, 280))
    assert vitals.wan_traffic(everything, where, sys_net) == {"wan_if": "eno1", "wan_rx": 500, "wan_tx": 300}


def test_without_route_table_virtual_interfaces_are_skipped(tmp_path):
    everything = counters(lo=(9, 9), eth0=(100, 40), wlan0=(1, 2), docker0=(70, 70), **{"br-abc": (3, 3)})
    assert vitals.wan_traffic(everything, tmp_path / "missing", tmp_path) == {"wan_if": "eth0+wlan0", "wan_rx": 101, "wan_tx": 42}
    assert vitals.wan_traffic(counters(lo=(1, 1)), tmp_path / "missing", tmp_path) == {}


def test_vitals_carry_the_counters():
    data = vitals.VitalsSampler(lite_mode=True).latest()
    assert "wan_rx" not in data or (data["wan_rx"] >= 0 and data["wan_if"])
