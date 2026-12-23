import collections

import pytest

from deployra_backend.services import shares


def _new(api, size=10):
    return api.request("POST", "/api/shares", json={"size": size}).json()["id"]


def test_file_arrives_in_parts_and_reads_back_with_ranges(api, ctx):
    share = _new(api)
    assert api.request("POST", f"/api/shares/{share}?offset=0", content=b"abcde").json() == {"size": 5}
    assert api.request("POST", f"/api/shares/{share}?offset=5", content=b"XXXXX").json() == {"size": 10}
    assert api.request("POST", f"/api/shares/{share}?offset=5", content=b"fghij").json() == {"size": 10}  # powtórka po zerwanym połączeniu
    assert api.request("GET", f"/api/shares/{share}").content == b"abcdefghij"
    assert api.request("POST", f"/api/shares/{share}?offset=99", content=b"x").status_code == 400  # dziura w pliku
    from deployra_common.hmac_auth import sign

    path = f"/api/shares/{share}"
    part = api.client.get(path, headers={**sign(api.secret, "GET", path, b""), "Range": "bytes=4-6"})
    assert part.status_code == 206 and part.content == b"efg" and part.headers["content-range"] == "bytes 4-6/10"
    assert api.request("DELETE", path).json() == {"ok": True} and api.request("DELETE", path).status_code == 200
    assert api.request("GET", path).status_code == 404 and not list((ctx.config.srv_dir / "shares").iterdir())


def test_only_signed_and_only_own_ids(api, ctx):
    share = _new(api)
    assert api.client.get(f"/api/shares/{share}").status_code == 401
    (ctx.config.srv_dir / "tajne").write_text("x")
    for bad in ("..%2ftajne", "tajne", share.upper() + "0"):
        assert api.request("GET", f"/api/shares/{bad}").status_code in (400, 404)


def test_limits(ctx, monkeypatch):
    ctx.config.max_transfer_mb = 1
    with pytest.raises(ValueError):
        shares.create(ctx.config, 2 * 1024 * 1024)
    share = shares.create(ctx.config, 10)
    with pytest.raises(ValueError):  # rozmiar zapowiedziany mniejszy niż prawdziwy
        shares.write(ctx.config, share, 0, b"x" * (1024 * 1024 + 1))
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(shares.shutil, "disk_usage", lambda path: usage(10**10, 0, shares.RESERVE + 5))
    with pytest.raises(ValueError, match="(?i)dysk|disk"):
        shares.create(ctx.config, 10)
