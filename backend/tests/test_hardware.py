import threading
import time
from pathlib import Path

from deployra_backend.services import hardware

GB = 1 << 30


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def cpuinfo(threads: int, cores: int, flags: str = "fpu", model: str = "Intel(R) Pentium(R) CPU 3558U @ 1.70GHz") -> str:
    return "\n\n".join(f"processor\t: {i}\nmodel name\t: {model}\nphysical id\t: 0\ncore id\t\t: {i % cores}\nflags\t\t: {flags}" for i in range(threads))


def laptop(root: Path) -> Path:
    disk = "sys/block/{}/"
    return write(root, {
        "proc/cpuinfo": cpuinfo(4, 2),
        "sys/class/dmi/id/sys_vendor": "LENOVO\n", "sys/class/dmi/id/product_name": "20351\n", "sys/class/dmi/id/product_version": "Lenovo G50-70\n",
        disk.format("sda") + "size": "1000215216", disk.format("sda") + "device/model": "ADATA SU800     ", disk.format("sda") + "queue/rotational": "0",
        disk.format("sdb") + "size": "1953525168", disk.format("sdb") + "device/model": "HN-M101MBB", disk.format("sdb") + "queue/rotational": "1",
        disk.format("sr0") + "size": "2097151", disk.format("sr0") + "device/model": "DVD", disk.format("dm-0") + "size": "999",
        "sys/bus/pci/devices/0/class": "0x030000", "sys/bus/pci/devices/0/vendor": "0x1002", "sys/bus/pci/devices/0/device": "0x666f",
        "sys/bus/pci/devices/1/class": "0x020000", "sys/bus/pci/devices/1/vendor": "0x10ec", "sys/bus/pci/devices/1/device": "0x8168",
        "sys/class/net/nic0/speed": "1000", "sys/class/net/nic0/device/x": "", "sys/class/net/veth1/speed": "10000", "sys/class/net/wlan0/device/x": "",
        "usr/share/hwdata/pci.ids": "# x\n1002  Advanced Micro Devices, Inc. [AMD/ATI]\n\t666f  Jet LE [Radeon R5 M230]\n\t\t1028 06bf  coś\nC 00  Klasa\n",
    })  # fmt: skip


def test_physical_machine_and_lxc_on_it(tmp_path):
    root = laptop(tmp_path)
    hw = hardware.read(8 * GB, 8 * GB, 4, 100 * GB, root)
    assert hw["kind"] == "physical" and hw["machine"] == "Lenovo G50-70" and hw["gpus"] == ["AMD Radeon R5 M230"] and hw["network_mbps"] == 1000
    assert hw["cpu"] == {"model": "Intel Pentium 3558U @ 1.70GHz", "cores": 2, "threads": 4, "mhz": None}
    assert [(d["model"], d["type"]) for d in hw["disks"]] == [("ADATA SU800", "SSD"), ("HN-M101MBB", "HDD")]
    assert hw["disks"][0]["size"] == 1000215216 * 512
    part = hardware.read(2 * GB, 8 * GB, 2, 36 * GB, root)  # kontener LXC z częścią tej maszyny
    assert part["kind"] == "container" and (part["cpus"], part["ram"], part["ram_machine"]) == (2, 2 * GB, 8 * GB)


def test_vm_arm_and_missing_files(tmp_path):
    vm = write(tmp_path / "vm", {"proc/cpuinfo": cpuinfo(2, 2, "fpu hypervisor"), "sys/class/dmi/id/sys_vendor": "QEMU", "sys/block/sda/size": "2048",
                                 "sys/block/sda/device/model": "QEMU HARDDISK", "sys/class/dmi/id/product_name": "Standard PC"})  # fmt: skip
    hw = hardware.read(GB, GB, 2, None, vm)
    assert hw["kind"] == "vm" and hw["disks"][0]["type"] == "virtual"
    arm = write(tmp_path / "arm", {"proc/cpuinfo": "processor\t: 0\nCPU implementer\t: 0x41\nCPU part\t: 0xd0c\n", "sys/class/dmi/id/chassis_asset_tag": "OracleCloud.com"})
    hw = hardware.read(GB, GB, 1, None, arm)
    assert hw["cpu"]["model"] == "Neoverse-N1" and hw["machine"] == "Oracle Cloud" and hw["kind"] == "vm"
    pi = write(tmp_path / "pi", {"proc/cpuinfo": "processor\t: 0\nCPU implementer\t: 0x41\nCPU part\t: 0xd08\n\nModel\t\t: Raspberry Pi 4 Model B"})
    assert hardware.read(GB, GB, 1, None, pi)["machine"] == "Raspberry Pi 4 Model B"
    board = write(tmp_path / "pc", {"sys/class/dmi/id/sys_vendor": "To Be Filled By O.E.M.", "sys/class/dmi/id/product_name": "To Be Filled By O.E.M.",
                                    "sys/class/dmi/id/board_vendor": "Micro-Star International Co., Ltd.", "sys/class/dmi/id/board_name": "B450M PRO"})  # fmt: skip
    assert hardware.read(GB, GB, None, None, board)["machine"] == "Micro-Star International B450M PRO"
    empty = hardware.read(None, None, None, None, tmp_path / "nic")
    assert empty["mongodb"] is None
    assert empty["kind"] == "physical" and empty["disks"] == empty["gpus"] == [] and empty["cpu"]["model"] is None


def test_info_has_hardware(api):
    hw = api.request("GET", "/api/info").json()["hardware"]
    assert hw["ram_machine"] > 0 and hw["kind"] in ("physical", "vm", "container")


def test_stuck_docker_does_not_hold_memory_reading(api, ctx, monkeypatch):
    """LXC bez własnego meminfo pyta Dockera o pamięć — zacięty nie może przez to wstrzymać odpowiedzi węzła."""
    from deployra_backend.services import vitals

    gate = threading.Event()
    monkeypatch.setattr(vitals, "ASK_WAIT", 0.1)
    monkeypatch.setattr(ctx.docker.api, "containers", lambda **_: gate.wait(20) and [])
    memory = ctx.vitals.memory = vitals.HostMemory(meminfo_paths=(), docker_total=lambda: 1 << 20, containers_used=lambda: len(ctx.docker.api.containers()))
    ctx.vitals._last_sample_time, ctx.usage.docker_wait = 0, 0.2
    started = time.time()
    usage = api.request("GET", "/api/usage").json()
    assert usage["docker"]["error"] == "timeout" and usage["host"]["ram_total"] == 1 << 20 and time.time() - started < 10
    assert memory.read()["used"] is None
    gate.set()
    memory._running["used"].result(5)
    assert memory.read()["used"] == 0


def test_mongodb_needs_a_newer_processor(tmp_path):
    arm = "processor\t: 0\nCPU part\t: 0xd0c\nFeatures\t: fp asimd {}\n"
    for name, text, runs in (("pentium", cpuinfo(1, 1, "fpu sse4_2"), False), ("nowy", cpuinfo(1, 1, "fpu avx avx2"), True),
                             ("pi4", arm.format("crc32"), False), ("ampere", arm.format("atomics"), True)):  # fmt: skip
        assert hardware.read(GB, GB, 1, None, write(tmp_path / name, {"proc/cpuinfo": text}))["mongodb"] is runs, name
