"""SFTP nie może wyjść z katalogu strony po dowiązaniu zrobionym przez kontener aplikacji."""

import os
import stat
import sys
from contextlib import asynccontextmanager

import asyncssh
import pytest

from deployra_backend.services import sftp_server, sftp_users

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="dowiązania i potoki tylko na Linuksie")


class _State(dict):
    def mutate(self, key, fn):
        self[key] = fn(self.get(key, {}))
        return self[key]


def link_dir(link, target):
    """Dowiązanie do katalogu; na Windowsie „junction”, bo nie wymaga uprawnień administratora."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@asynccontextmanager
async def client(tmp_path):
    state = _State(sftp_users={})
    sftp_users.set_user(state, "blogger", "blog", "tajne-hasło-123", None)
    service = sftp_server.SftpService(state, tmp_path / "sites", tmp_path / "hostkey")
    await service.start("127.0.0.1", 0)
    port = service._acceptor.sockets[0].getsockname()[1]
    try:
        async with asyncssh.connect("127.0.0.1", port, username="blogger", password="tajne-hasło-123", known_hosts=None) as conn:
            async with conn.start_sftp_client() as sftp:
                yield sftp
    finally:
        await service.stop()


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "sites" / "blog"
    root.mkdir(parents=True)
    secret = tmp_path / "node"
    (secret / "sub").mkdir(parents=True)
    (secret / "state.json").write_text("sekret", encoding="utf-8")
    return root, secret


@pytest.mark.anyio
async def test_directory_link_out_of_site_is_refused_for_every_operation(tmp_path, site):
    root, secret = site
    link_dir(root / "x", secret)
    (root / "own.txt").write_text("moje", encoding="utf-8")
    async with client(tmp_path) as sftp:
        attempts = {
            "read": lambda: sftp.open("x/state.json", "r"),
            "write": lambda: sftp.open("x/state.json", "w"),
            "create": lambda: sftp.open("x/nowy.txt", "w"),
            "list": lambda: sftp.listdir("x"),
            "stat": lambda: sftp.stat("x/state.json"),
            "lstat": lambda: sftp.lstat("x/state.json"),
            "stat link": lambda: sftp.stat("x"),
            "remove": lambda: sftp.remove("x/state.json"),
            "mkdir": lambda: sftp.mkdir("x/dir"),
            "rmdir": lambda: sftp.rmdir("x/sub"),
            "rename out": lambda: sftp.rename("own.txt", "x/own.txt"),
            "rename in": lambda: sftp.rename("x/state.json", "state.json"),
            "posix rename": lambda: sftp.posix_rename("x/state.json", "state.json"),
            "chmod": lambda: sftp.chmod("x/state.json", 0o777),
            "truncate": lambda: sftp.truncate("x/state.json", 0),
            "hardlink": lambda: sftp.link("x/state.json", "hard"),
            "symlink": lambda: sftp.symlink("own.txt", "x/own"),
            "realpath": lambda: sftp.realpath("x/state.json"),
        }
        for name, attempt in attempts.items():
            with pytest.raises(asyncssh.SFTPError):
                await attempt()
                pytest.fail(name)
    assert (secret / "state.json").read_text(encoding="utf-8") == "sekret"
    assert sorted(p.name for p in secret.iterdir()) == ["state.json", "sub"]
    assert sorted(p.name for p in root.iterdir()) == ["own.txt", "x"]


@pytest.mark.anyio
async def test_everyday_file_work_still_works(tmp_path, site):
    root, _ = site
    async with client(tmp_path) as sftp:
        await sftp.mkdir("css")
        async with sftp.open("css/a.css", "w") as fh:
            await fh.write("a{}")
        async with sftp.open("css/a.css", "a") as fh:
            await fh.write("b{}")
        async with sftp.open("/css/a.css") as fh:
            assert await fh.read() == "a{}b{}"
        async with sftp.open("css/a.css", "r+") as fh:
            await fh.write("c")
        assert (root / "css" / "a.css").read_text(encoding="utf-8") == "c{}b{}"
        assert (await sftp.stat("css/a.css")).size == 6
        assert set(await sftp.listdir("css")) == {".", "..", "a.css"}
        await sftp.utime("css/a.css", (1_700_000_000, 1_700_000_100))
        assert int((root / "css" / "a.css").stat().st_mtime) == 1_700_000_100
        await sftp.chmod("css/a.css", 0o644)
        await sftp.truncate("css/a.css", 1)
        assert (root / "css" / "a.css").read_text(encoding="utf-8") == "c"
        await sftp.rename("css/a.css", "b.css")
        with pytest.raises(asyncssh.SFTPError):
            async with sftp.open("inny.css", "w") as fh:
                await fh.write("x")
            await sftp.rename("inny.css", "b.css")  # zwykłe rename nie nadpisuje
        await sftp.posix_rename("inny.css", "b.css")
        assert (root / "b.css").read_text(encoding="utf-8") == "x"
        assert await sftp.realpath("css/../b.css") == "/b.css"
        await sftp.remove("b.css")
        await sftp.rmdir("css")
        with pytest.raises(asyncssh.SFTPError):
            await sftp.rmdir("/")  # katalogu strony nie da się usunąć
    assert list(root.iterdir()) == []


@posix_only
@pytest.mark.anyio
async def test_file_links_pipes_and_moved_links(tmp_path, site):
    root, secret = site
    os.symlink(secret / "state.json", root / "plik")
    os.symlink(secret / "nowy", root / "brak")
    os.mkfifo(root / "potok")
    (root / "a" / "b").mkdir(parents=True)
    (root / "own.txt").write_text("moje", encoding="utf-8")
    async with client(tmp_path) as sftp:
        for path, mode in (("plik", "r"), ("plik", "w"), ("brak", "w"), ("potok", "r"), ("potok", "w")):
            with pytest.raises(asyncssh.SFTPError):
                await sftp.open(path, mode)
        await sftp.symlink("../../own.txt", "a/b/link")  # w środku strony wolno
        async with sftp.open("a/b/link") as fh:
            assert await fh.read() == "moje"
        await sftp.rename("a/b/link", "link")  # po przeniesieniu wyżej pokazuje już na zewnątrz
        with pytest.raises(asyncssh.SFTPError):
            await sftp.open("link")
        with pytest.raises(asyncssh.SFTPError):
            await sftp.symlink("../../node/state.json", "wyjscie")
        await sftp.symlink("/own.txt", "a/abs")
        assert os.readlink(root / "a" / "abs") == "../own.txt"
        assert {"plik", "brak", "potok"} <= set(await sftp.listdir("."))  # widać je na liście i można usunąć
        await sftp.remove("plik")
        await sftp.chmod("own.txt", 0o6755)
        await sftp.statvfs("/")
    assert stat.S_IMODE((root / "own.txt").stat().st_mode) == 0o755
    assert (secret / "state.json").read_text(encoding="utf-8") == "sekret"
    assert not (secret / "nowy").exists()
