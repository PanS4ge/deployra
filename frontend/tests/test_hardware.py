"""Podzespoły węzła: opis odświeża się sam i widać go na liście oraz na stronie węzła."""

import asyncio

from deployra_panel.services import resources

GB = 1 << 30
HW = {"kind": "container", "machine": "Lenovo G50-70", "cpu": {"model": "Intel Pentium 3558U @ 1.70GHz", "cores": 2, "threads": 2, "mhz": 1600}, "cpus": 2,
      "ram": 4 * GB, "ram_machine": 12 * GB, "disk": 36 * GB, "gpus": ["AMD Radeon R5 M230"], "network_mbps": 1000,
      "disks": [{"name": "sda", "model": "ADATA SU800", "size": 512 * 10**9, "type": "SSD"}]}  # fmt: skip


class Node:
    def __init__(self):
        self.asked, self.info = 0, {"service": "deployra-backend", "version": "4.0.4", "hardware": HW}

    async def get(self, path, **_):
        assert path == "/api/info"
        self.asked += 1
        if isinstance(self.info, Exception):
            raise self.info
        return self.info


def test_info_refreshes_after_start_update_and_hours(admin):
    panel, fake = admin.app.state.panel, Node()
    panel.node_client = lambda _: fake
    nid = panel.db.insert("nodes", name="ct", transport="direct", api_url="http://127.0.0.1:1", status="paired", info={"version": "4.0.1"})
    resources._INFO_AT.pop(nid, None)

    def minute(at, version="4.0.4"):
        asyncio.run(resources.refresh_info(panel, panel.db.get("nodes", nid), {"version": version}, at))
        return fake.asked

    start = 1_000_000.0
    assert minute(start) == 1 and panel.db.get("nodes", nid)["info"]["hardware"]["machine"] == "Lenovo G50-70"
    assert minute(start + 600) == 1  # nic się nie zmieniło
    assert minute(start + 700, "4.0.5") == 2  # węzeł po aktualizacji
    assert minute(start + 760, "4.0.5") == 2  # nie częściej niż co 5 minut
    fake.info = ConnectionError("x")
    assert minute(start + 700 + resources.INFO_AGE) == 3 and panel.db.get("nodes", nid)["info"]["hardware"]  # błąd nie kasuje opisu


def test_pages_show_hardware(admin):
    panel = admin.app.state.panel
    nid = panel.db.insert("nodes", name="ct", transport="direct", api_url="http://127.0.0.1:1", status="paired", info={"hardware": HW})
    page = admin.get(f"/nodes/{nid}", headers={"HX-Request": ""}).text
    for text in ("Lenovo G50-70", "Intel Pentium 3558U", "ADATA SU800", "AMD Radeon R5 M230", "1 Gb/s", "12.0 GB", "kontener LXC/VPS"):
        assert text in page, text
    assert "Intel Pentium 3558U @ 1.70GHz · rdzeni: 2" in admin.get("/nodes", headers={"HX-Request": ""}).text
    panel.db.update("nodes", nid, info={"version": "4.0.1", "cpu_logical": 2, "ram_human": "4 GB"})  # węzeł sprzed 4.0.4
    page = admin.get(f"/nodes/{nid}", headers={"HX-Request": ""}).text
    assert "Pojawią się, gdy zaktualizujesz" in page and "CPU / RAM" in page
    bare = {"kind": "physical", "machine": None, "cpu": {"model": None, "cores": None, "threads": None, "mhz": None}, "cpus": None, "ram": None,
            "ram_machine": None, "disk": None, "disks": [], "gpus": [], "network_mbps": None}  # fmt: skip
    panel.db.update("nodes", nid, info={"hardware": bare})
    assert admin.get(f"/nodes/{nid}").status_code == admin.get("/nodes").status_code == 200
