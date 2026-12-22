"""Pliki strony przez SFTP, zamknięte w jej katalogu także wtedy, gdy leżą w nim dowiązania.

`SFTPServer(chroot=...)` z asyncssh sprawdza tylko tekst ścieżki, a potem idzie za dowiązaniami systemu. Ten sam katalog
zapisuje kontener aplikacji, więc `ln -s /var/lib/deployra x` wystarczało, żeby przez SFTP czytać sekrety węzła i pisać po nich.

Tutaj każda operacja:
1. liczy rzeczywistą ścieżkę i odmawia, gdy wychodzi poza katalog strony;
2. działa względem deskryptora katalogu otwieranego część po części bez dowiązań (`dir_fd` + `O_NOFOLLOW`), żeby kontener nie zdążył
   podmienić katalogu na dowiązanie między sprawdzeniem a użyciem.

Na Windowsie (podgląd deweloperski) nie ma `dir_fd`, więc zostaje sam punkt 1.
"""

from __future__ import annotations

import os
import posixpath
import stat
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path

import asyncssh

_DIR_FD = os.open in os.supports_dir_fd
_DIR_FLAGS = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
# potok albo urządzenie zrobione w kontenerze nie może zawiesić ani otworzyć niczego na węźle
_FILE_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
_SAFE_MODE = 0o1777  # bez setuid i setgid


def _denied() -> asyncssh.SFTPPermissionDenied:
    return asyncssh.SFTPPermissionDenied("Path leaves the site directory")


class ConfinedSFTPServer(asyncssh.SFTPServer):
    def __init__(self, chan: asyncssh.SSHServerChannel, root: Path) -> None:
        super().__init__(chan, chroot=os.fsencode(root))
        self._root = os.path.realpath(root)

    # --- ścieżki ------------------------------------------------------------------------------------

    def _inside(self, real: str) -> bool:
        return real == self._root or real.startswith(self._root + os.sep)

    def _real(self, path: bytes, follow: bool) -> str:
        """Rzeczywista ścieżka w katalogu strony. `follow=False` zostawia ostatnią część (np. usuwane dowiązanie) bez rozwijania."""
        if sys.platform == "win32":
            path = path.replace(b"\\", b"/")
        parts = [os.fsdecode(p) for p in posixpath.normpath(posixpath.join(b"/", path)).split(b"/") if p]
        if not parts:
            return self._root
        if follow:
            real = os.path.realpath(os.path.join(self._root, *parts))
        else:
            real = os.path.join(os.path.realpath(os.path.join(self._root, *parts[:-1])), parts[-1])
        if not self._inside(real):
            raise _denied()
        return real

    @contextmanager
    def _dir(self, real: str) -> Iterator[int | None]:
        """Deskryptor katalogu `real`; dowiązanie podstawione po drodze kończy się błędem, a nie wyjściem na zewnątrz."""
        if not _DIR_FD:
            yield None
            return
        fd = os.open(self._root, os.O_RDONLY | _DIR_FLAGS)
        try:
            for part in [] if real == self._root else os.path.relpath(real, self._root).split(os.sep):
                inner = os.open(part, os.O_RDONLY | _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = inner
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _at(self, path: bytes, follow: bool = False, root_ok: bool = False) -> Iterator[tuple[str, int | None]]:
        """(nazwa, dir_fd) do wywołań `os.*`; bez `dir_fd` nazwą jest cała ścieżka."""
        real = self._real(path, follow)
        if real == self._root:
            if not root_ok:
                raise _denied()
            with self._dir(real) as fd:
                yield (real if fd is None else "."), fd
            return
        with self._dir(os.path.dirname(real)) as fd:
            yield (real if fd is None else os.path.basename(real)), fd

    def map_path(self, path: bytes) -> bytes:
        """Dla operacji, których tu nie nadpisano (także dodanych w przyszłych wersjach asyncssh)."""
        self._real(path, follow=True)
        return super().map_path(path)

    # --- pliki --------------------------------------------------------------------------------------

    def _open(self, path: bytes, mode: str, flags: int, attrs: asyncssh.SFTPAttrs) -> object:
        perms = 0o666 if attrs.permissions is None else attrs.permissions & _SAFE_MODE

        with self._at(path, follow=True, root_ok=True) as (name, dir_fd):

            def opener(_: str, __: int) -> int:
                fd = os.open(name, flags | _FILE_FLAGS, perms, dir_fd=dir_fd) if dir_fd is not None else os.open(name, flags | _FILE_FLAGS, perms)
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    raise asyncssh.SFTPPermissionDenied("Not a regular file")
                return fd

            return open(name, mode, buffering=0, opener=opener)  # noqa: SIM115 — plik zamyka klient SFTP

    def open(self, path: bytes, pflags: int, attrs: asyncssh.SFTPAttrs) -> object:
        """SFTP w wersji 3 (używają jej zwykłe klienty)."""
        write, read = bool(pflags & asyncssh.FXF_WRITE), bool(pflags & asyncssh.FXF_READ)
        flags = os.O_RDWR if write and read else os.O_WRONLY if write else os.O_RDONLY
        mode = "xb" if pflags & asyncssh.FXF_EXCL else "ab" if pflags & asyncssh.FXF_APPEND else "wb" if write and not read else "rb"
        for bit, flag in ((asyncssh.FXF_APPEND, os.O_APPEND), (asyncssh.FXF_CREAT, os.O_CREAT), (asyncssh.FXF_TRUNC, os.O_TRUNC), (asyncssh.FXF_EXCL, os.O_EXCL)):
            if pflags & bit:
                flags |= flag
        return self._open(path, mode + ("+" if write and read else ""), flags, attrs)

    def open56(self, path: bytes, desired_access: int, flags: int, attrs: asyncssh.SFTPAttrs) -> object:
        """SFTP w wersjach 5 i 6."""
        write, read = bool(desired_access & asyncssh.ACE4_WRITE_DATA), bool(desired_access & asyncssh.ACE4_READ_DATA)
        os_flags = os.O_RDWR if write and read else os.O_WRONLY if write else os.O_RDONLY
        mode, extra = {
            asyncssh.FXF_CREATE_NEW: ("xb", os.O_CREAT | os.O_EXCL),
            asyncssh.FXF_CREATE_TRUNCATE: ("wb", os.O_CREAT | os.O_TRUNC),
            asyncssh.FXF_OPEN_OR_CREATE: ("wb", os.O_CREAT),
            asyncssh.FXF_TRUNCATE_EXISTING: ("wb", os.O_TRUNC),
        }.get(flags & asyncssh.FXF_ACCESS_DISPOSITION, ("wb" if write else "rb", 0))
        if desired_access & asyncssh.ACE4_APPEND_DATA or flags & asyncssh.FXF_APPEND_DATA:
            mode, extra = "ab", extra | os.O_APPEND
        return self._open(path, mode + ("+" if write and read else ""), os_flags | extra, attrs)

    # --- atrybuty -----------------------------------------------------------------------------------

    def _stat(self, path: bytes, follow: bool) -> os.stat_result:
        with self._at(path, follow, root_ok=True) as (name, dir_fd):
            return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)  # ścieżka jest już rozwinięta

    def lstat(self, path: bytes) -> os.stat_result:
        return self._stat(path, follow=False)

    def stat(self, path: bytes) -> os.stat_result:
        return self._stat(path, follow=True)

    @staticmethod
    def _apply(target: int | str, attrs: asyncssh.SFTPAttrs) -> None:
        if attrs.size is not None:
            os.truncate(target, attrs.size)
        if attrs.uid is not None and attrs.gid is not None and hasattr(os, "chown"):
            os.chown(target, attrs.uid, attrs.gid)
        if attrs.permissions is not None:
            os.chmod(target, attrs.permissions & _SAFE_MODE)
        if attrs.atime is not None or attrs.mtime is not None:
            current = os.stat(target)
            times = [
                old if seconds is None else int(seconds) * 10**9 + (nanos or 0)
                for seconds, nanos, old in ((attrs.atime, attrs.atime_ns, current.st_atime_ns), (attrs.mtime, attrs.mtime_ns, current.st_mtime_ns))
            ]
            os.utime(target, ns=(times[0], times[1]))

    def setstat(self, path: bytes, attrs: asyncssh.SFTPAttrs) -> None:
        with self._at(path, follow=True, root_ok=True) as (name, dir_fd):
            if dir_fd is None:
                self._apply(name, attrs)
                return
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dir_fd)
            try:
                if not stat.S_ISREG(mode := os.fstat(fd).st_mode) and not stat.S_ISDIR(mode):
                    raise _denied()
                self._apply(f"/proc/self/fd/{fd}", attrs)
            finally:
                os.close(fd)

    def lsetstat(self, path: bytes, attrs: asyncssh.SFTPAttrs) -> None:
        if stat.S_ISLNK(self.lstat(path).st_mode):
            raise asyncssh.SFTPOpUnsupported("Changing a symbolic link is not supported")
        self.setstat(path, attrs)

    def fsetstat(self, file_obj: object, attrs: asyncssh.SFTPAttrs) -> None:
        file_obj.flush()
        self._apply(file_obj.name if sys.platform == "win32" else file_obj.fileno(), attrs)

    def statvfs(self, path: bytes) -> os.statvfs_result:
        self._real(path, follow=True)
        if not hasattr(os, "statvfs"):
            raise asyncssh.SFTPOpUnsupported("statvfs not supported")
        return os.statvfs(self._root)

    # --- katalogi i nazwy ---------------------------------------------------------------------------

    async def scandir(self, path: bytes) -> AsyncIterator[asyncssh.SFTPName]:
        real = self._real(path, follow=True)
        names = [asyncssh.SFTPName(name, attrs=asyncssh.SFTPAttrs.from_local(self.stat(posixpath.join(path, name)))) for name in (b".", b"..")]
        with self._dir(real) as fd, os.scandir(real if fd is None else fd) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:  # aplikacja usunęła plik w trakcie listowania
                    continue
                names.append(asyncssh.SFTPName(os.fsencode(entry.name), attrs=asyncssh.SFTPAttrs.from_local(info)))
        for name in names:
            yield name

    def remove(self, path: bytes) -> None:
        with self._at(path) as (name, dir_fd):
            os.remove(name, dir_fd=dir_fd)

    def mkdir(self, path: bytes, attrs: asyncssh.SFTPAttrs) -> None:
        mode = 0o777 if attrs.permissions is None else attrs.permissions & _SAFE_MODE
        with self._at(path) as (name, dir_fd):
            os.mkdir(name, mode, dir_fd=dir_fd)

    def rmdir(self, path: bytes) -> None:
        with self._at(path) as (name, dir_fd):
            os.rmdir(name, dir_fd=dir_fd)

    def rename(self, oldpath: bytes, newpath: bytes) -> None:
        with self._at(oldpath) as (old, old_fd), self._at(newpath) as (new, new_fd):
            try:
                os.stat(new, dir_fd=new_fd, follow_symlinks=False)
            except FileNotFoundError:
                os.rename(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd)
            else:
                raise asyncssh.SFTPFileAlreadyExists("File already exists")

    def posix_rename(self, oldpath: bytes, newpath: bytes) -> None:
        with self._at(oldpath) as (old, old_fd), self._at(newpath) as (new, new_fd):
            os.replace(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd)

    # --- dowiązania ---------------------------------------------------------------------------------

    def _shown(self, real: str) -> bytes:
        return b"/" if real == self._root else b"/" + os.fsencode(os.path.relpath(real, self._root).replace(os.sep, "/"))

    def realpath(self, path: bytes) -> bytes:
        return self._shown(self._real(path, follow=True))

    def readlink(self, path: bytes) -> bytes:
        with self._at(path) as (name, dir_fd):
            target = os.readlink(name, dir_fd=dir_fd)
        if os.path.isabs(target) and self._inside(os.path.normpath(target)):
            return self._shown(os.path.normpath(target))
        return os.fsencode(target)

    def symlink(self, oldpath: bytes, newpath: bytes) -> None:
        """Dowiązanie tylko do środka katalogu strony. Bezwzględne zapisuje jako względne, więc działa też w kontenerze."""
        with self._at(newpath) as (name, dir_fd):
            folder = os.path.dirname(self._real(newpath, follow=False))
            if posixpath.isabs(oldpath):
                target = os.path.relpath(self._real(oldpath, follow=True), folder)
            else:
                target = os.fsdecode(oldpath)
                if not self._inside(os.path.normpath(os.path.join(folder, target))) or not self._inside(os.path.realpath(os.path.join(folder, target))):
                    raise _denied()
            os.symlink(target, name, dir_fd=dir_fd)

    def link(self, oldpath: bytes, newpath: bytes) -> None:
        with self._at(oldpath, follow=True) as (old, old_fd), self._at(newpath) as (new, new_fd):
            if old_fd is None:
                os.link(old, new)
            else:
                os.link(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd, follow_symlinks=False)
