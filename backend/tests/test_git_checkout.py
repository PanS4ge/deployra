"""Kopia repozytorium na węźle ma iść za adresem z ustawień aplikacji."""

import subprocess

from deployra_backend.services import git_build


class _Job:
    def __init__(self):
        self.lines = []

    def log(self, line):
        self.lines.append(line)


def _repo(path, text):
    path.mkdir()
    (path / "index.html").write_text(text, encoding="utf-8")
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=path, check=True)
    return path.as_uri()


def test_checkout_follows_changed_repository_url(tmp_path):
    first, second = _repo(tmp_path / "pierwsze", "stare"), _repo(tmp_path / "drugie", "nowe")
    job = _Job()
    repo, sha = git_build.checkout(job, tmp_path / "builds", tmp_path, "app", first, "main", None, None)
    assert (repo / "index.html").read_text(encoding="utf-8") == "stare"
    repo, new_sha = git_build.checkout(job, tmp_path / "builds", tmp_path, "app", second, "main", None, None)
    assert (repo / "index.html").read_text(encoding="utf-8") == "nowe"
    assert new_sha != sha
