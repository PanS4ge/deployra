"""Podzespoły serwera: procesor, pamięć, dyski, karta graficzna, model maszyny.

Wszystko z /proc i /sys, które kontener węzła widzi bez dodatkowych uprawnień. W LXC to opis fizycznej maszyny,
więc obok podajemy, ile z niej dostał ten serwer. Czego nie da się odczytać, tego po prostu brakuje w odpowiedzi.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

PCI_IDS = ("usr/share/hwdata/pci.ids", "usr/share/misc/pci.ids")
SKIP_DISKS = re.compile(r"^(loop|ram|zram|dm-|md|sr|fd|nbd|rbd|drbd|mtdblock|zd)|^mmcblk\d+(boot|rpmb)")
VIRTUAL_GPUS = {"1234", "1013", "15ad", "1af4", "1b36", "80ee", "1414", "1d0f"}  # karty udawane przez hipernadzorcę
JUNK = re.compile(r"o\.?e\.?m|default string|system (manufacturer|product|version)|not (specified|applicable|available)|^(none|n/a|unknown|\.*|0+)$", re.I)
VM_VENDORS = re.compile(r"qemu|kvm|vmware|innotek|virtualbox|xen|bochs|openstack|hetzner|parallels|virtual machine|amazon ec2|google compute", re.I)
ARM_PARTS = {("41", "d03"): "Cortex-A53", ("41", "d04"): "Cortex-A35", ("41", "d05"): "Cortex-A55", ("41", "d07"): "Cortex-A57",
             ("41", "d08"): "Cortex-A72", ("41", "d09"): "Cortex-A73", ("41", "d0a"): "Cortex-A75", ("41", "d0b"): "Cortex-A76",
             ("41", "d0c"): "Neoverse-N1", ("41", "d40"): "Neoverse-V1", ("41", "d49"): "Neoverse-N2", ("41", "d4f"): "Neoverse-V2",
             ("41", "c07"): "Cortex-A7", ("41", "b76"): "ARM1176", ("c0", "ac3"): "AmpereOne"}  # fmt: skip


def _text(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip("\0 \n")
    except OSError:
        return ""


def _int(path: Path) -> int | None:
    try:
        return int(_text(path))
    except ValueError:
        return None


def _children(path: Path) -> list[Path]:
    try:
        return sorted(path.iterdir())
    except OSError:
        return []


def _cpu(root: Path) -> dict[str, Any]:
    first: dict[str, str] = {}
    parts: list[str] = []
    threads, cores = 0, set()
    package = "0"
    for line in _text(root / "proc/cpuinfo").splitlines():
        key, _, value = (part.strip() for part in line.partition(":"))
        if not key or not value:
            continue
        first.setdefault(key, value)
        if key == "processor" and value.isdigit():
            threads += 1
        elif key == "physical id":
            package = value
        elif key == "core id":
            cores.add((package, value))
        elif key == "CPU part":
            name = ARM_PARTS.get((first.get("CPU implementer", "")[2:].lower(), value[2:].lower()))
            if name and name not in parts:
                parts.append(name)
    model = re.sub(r"\((R|TM|tm)\)|\bCPU\b|\b(\d+-Core )?Processor\b", " ", first.get("model name", "")) or " + ".join(parts)
    khz = _int(root / "sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
    return {"model": " ".join(model.split()) or None, "cores": len(cores) or None, "threads": threads or None, "mhz": khz // 1000 if khz else None,
            "board": first.get("Model"), "hypervisor": "hypervisor" in first.get("flags", "").split(), "mongodb": _runs_mongodb(first)}  # fmt: skip


def _runs_mongodb(cpu: dict[str, str]) -> bool | None:
    """MongoDB od 5.0 wymaga instrukcji AVX, a na ARM wersji 8.2 (Raspberry Pi 4 jej nie ma); None, gdy jądro nie podaje cech procesora."""
    if flags := cpu.get("flags", "").split():
        return "avx" in flags
    return "atomics" in features if (features := cpu.get("Features", "").split()) else None


def _machine(root: Path, board: str | None) -> tuple[str | None, bool]:
    """(nazwa maszyny, czy opis wskazuje na maszynę wirtualną)."""
    dmi = {key: _text(root / "sys/class/dmi/id" / key)
           for key in ("sys_vendor", "product_name", "product_version", "board_vendor", "board_name", "chassis_asset_tag")}  # fmt: skip
    virtual = bool(VM_VENDORS.search(f"{dmi['sys_vendor']} {dmi['product_name']}"))
    if "oraclecloud" in dmi["chassis_asset_tag"].lower():
        return "Oracle Cloud", True
    if board:  # Raspberry Pi i podobne
        return board, False
    vendor, name = dmi["sys_vendor"], dmi["product_name"]
    if vendor.upper() == "LENOVO" and dmi["product_version"] and not JUNK.search(dmi["product_version"]):
        name = dmi["product_version"]  # u Lenovo product_name to sam numer, np. 20351
    if not name or JUNK.search(name):
        vendor, name = dmi["board_vendor"], dmi["board_name"]
    if not name or JUNK.search(name):
        return None, virtual
    vendor = "" if JUNK.search(vendor) else re.sub(r",? (computer )?(inc|corp(oration)?|co|ltd|gmbh)\b.*", "", vendor, flags=re.I)
    vendor = vendor.title() if vendor == "LENOVO" else vendor
    return (name if name.lower().startswith(vendor.lower()) else f"{vendor} {name}").strip(), virtual


def _disks(root: Path, virtual: bool) -> list[dict[str, Any]]:
    out = []
    for block in _children(root / "sys/block"):
        size = _int(block / "size") or 0
        if SKIP_DISKS.search(block.name) or not size or not (block / "device").exists():
            continue
        if block.name.startswith("nvme"):
            kind = "NVMe"
        elif block.name.startswith("mmcblk"):
            kind = "SD/eMMC"
        elif virtual or block.name.startswith(("vd", "xvd")):
            kind = "virtual"
        elif "/usb" in str(block.resolve()):
            kind = "USB"
        else:
            kind = "HDD" if _int(block / "queue/rotational") else "SSD"
        out.append({"name": block.name, "model": " ".join((_text(block / "device/model") or _text(block / "device/name")).split()) or None,
                    "size": size * 512, "type": kind})  # fmt: skip
    return out[:24]


def _pci_names(root: Path, wanted: set[tuple[str, str]]) -> dict[tuple[str, str], tuple[str, str]]:
    path = next((root / p for p in PCI_IDS if (root / p).exists()), None)
    found: dict[tuple[str, str], tuple[str, str]] = {}
    if not path or not wanted:
        return found
    vendor, vendor_name = "", ""
    try:
        with path.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if line.startswith("C "):  # dalej są już klasy urządzeń
                    break
                if line[:1] not in "\t#\n":
                    vendor, vendor_name = line[:4].lower(), line[4:].strip()
                elif line.startswith("\t") and line[1:2] != "\t" and (vendor, line[1:5].lower()) in wanted:
                    found[(vendor, line[1:5].lower())] = (vendor_name, line[5:].strip())
    except OSError:
        pass
    return found


def _gpus(root: Path) -> list[str]:
    cards = []
    for device in _children(root / "sys/bus/pci/devices"):
        if _text(device / "class").startswith("0x03"):
            key = (_text(device / "vendor")[2:].lower(), _text(device / "device")[2:].lower())
            if key[0] not in VIRTUAL_GPUS:
                cards.append(key)
    names = _pci_names(root, set(cards))
    brand = {"10de": "NVIDIA", "1002": "AMD", "8086": "Intel"}
    out = []
    for vendor, device in cards:
        vendor_name, name = names.get((vendor, device), ("", f"[{vendor}:{device}]"))
        short = re.search(r"\[([^\]]+)\]", name) if vendor in ("10de", "1002") else None  # „Jet PRO [Radeon R5 M230 / …]”
        out.append(f"{brand.get(vendor, vendor_name)} {short[1] if short else name}".strip())
    return out[:8]


def _network(root: Path) -> int | None:
    """Najszybsza podłączona karta przewodowa (Mb/s); wirtualne interfejsy nie mają wpisu `device`."""
    speeds = [_int(card / "speed") or 0 for card in _children(root / "sys/class/net") if (card / "device").exists()]
    return max(speeds, default=0) if max(speeds, default=0) > 0 else None


def read(ram_total: int | None, ram_machine: int | None, cpus: int | None, disk_total: int | None = None, root: Path = Path("/")) -> dict[str, Any]:
    """`ram_total` i `cpus` — ile naprawdę ma ten serwer (widok Dockera), `ram_machine` — ile widzi jądro."""
    cpu = _cpu(root)
    machine, virtual = _machine(root, cpu.pop("board"))
    virtual, mongodb = cpu.pop("hypervisor") or virtual, cpu.pop("mongodb")
    part = bool((ram_total and ram_machine and ram_total < ram_machine * 0.9) or (cpus and cpu["threads"] and cpus < cpu["threads"]))
    return {
        "kind": "container" if part else "vm" if virtual else "physical",
        "machine": machine,
        "cpu": cpu,
        "mongodb": mongodb,
        "cpus": cpus or cpu["threads"],
        "ram": ram_total,
        "ram_machine": ram_machine,
        "disk": disk_total,
        "disks": _disks(root, virtual),
        "gpus": _gpus(root),
        "network_mbps": _network(root),
    }
