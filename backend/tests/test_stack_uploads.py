import hashlib
import io
import os
import zipfile

import pytest

from deployra_backend.services import compose, stack_uploads
from deployra_common.hmac_auth import sign
from deployra_common.jobs import JobFailed


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def test_upload_adds_files_and_keeps_data_and_own_files(tmp_path):
    root = tmp_path / "stacks"
    compose.write_stack(root, "web", "services: {web: {build: .}}", {"HASLO": "tajne"})
    (root / "web" / "dane").mkdir()
    (root / "web" / "dane" / "baza.db").write_text("dane")
    archive = _zip(tmp_path / "a.zip", {"app-main/Dockerfile": "FROM x", "app-main/compose.yml": "zle", "app-main/.env": "zle",
                                        "app-main/conf/.env": "ok"})  # fmt: skip
    assert stack_uploads.add_zip(root, "web", archive, 10**6, True) == 2
    assert (root / "web" / "Dockerfile").read_text() == "FROM x" and (root / "web" / "conf" / ".env").read_text() == "ok"
    assert (root / "web" / "dane" / "baza.db").read_text() == "dane"
    assert compose.read_stack(root, "web") == {"name": "web", "compose": "services: {web: {build: .}}", "env": {"HASLO": "tajne"}, "git": None}
    assert [f["path"] for f in stack_uploads.list_files(root, "web")["files"]] == ["Dockerfile", "conf/.env", "dane/baza.db"]


def test_folder_stays_without_flatten_and_bad_zip_is_refused(tmp_path):
    root = tmp_path / "stacks"
    stack_uploads.add_zip(root, "web", _zip(tmp_path / "a.zip", {"conf/nginx.conf": "x"}), 10**6, False)
    assert (root / "web" / "conf" / "nginx.conf").exists()
    with pytest.raises(JobFailed):
        stack_uploads.add_zip(root, "web", _zip(tmp_path / "b.zip", {"../obcy": "x"}), 10**6, False)
    with pytest.raises(JobFailed):
        stack_uploads.add_zip(root, "web", _zip(tmp_path / "c.zip", {"compose.yml": "x"}), 10**6, False)
    assert not (root / "obcy").exists()
    assert stack_uploads.list_files(root, "nowy") == {"files": [], "more": False}


def test_symlink_from_container_does_not_lead_outside(tmp_path):
    root, outside = tmp_path / "stacks", tmp_path / "host"
    (root / "web").mkdir(parents=True)
    outside.mkdir()
    (outside / "plik").write_text("host")
    try:
        os.symlink(outside, root / "web" / "dane", target_is_directory=True)
        os.symlink(outside / "plik", root / "web" / "link")
    except OSError:
        pytest.skip("brak uprawnień do dowiązań (Windows)")
    with pytest.raises(JobFailed):
        stack_uploads.add_zip(root, "web", _zip(tmp_path / "a.zip", {"dane/x": "zle"}), 10**6, False)
    stack_uploads.add_zip(root, "web", _zip(tmp_path / "b.zip", {"link": "nowe"}), 10**6, False)
    assert (outside / "plik").read_text() == "host" and list(outside.iterdir()) == [outside / "plik"]


def test_up_builds_and_recreates_after_upload(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(compose, "run_streaming", lambda job, cmd, **kw: calls.append(cmd[6:]))
    compose.write_stack(tmp_path, "web", "services: {web: {build: .}}")
    stack_uploads.add_zip(tmp_path, "web", _zip(tmp_path / "a.zip", {"Dockerfile": "FROM x"}), 10**6, False)
    compose.up(None, tmp_path, "web", pull=True)
    assert calls == [["pull", "--ignore-buildable"], ["up", "-d", "--remove-orphans", "--build", "--force-recreate"]]
    calls.clear()
    compose.write_stack(tmp_path, "web", "services: {web: {image: nginx}}")
    compose.up(None, tmp_path, "web", pull=True)  # kolejny start bez nowych plików: po staremu
    assert calls == [["pull"], ["up", "-d", "--remove-orphans"]]


def test_upload_endpoint(api, ctx):
    buffer = io.BytesIO()
    _zip(buffer, {"projekt/index.js": "x"})
    body, path = buffer.getvalue(), "/api/stack-files/web?flatten=1&ep=local"
    headers = sign(api.secret, "POST", path, b"", body_sha256=hashlib.sha256(body).hexdigest())
    response = api.client.post(path, content=body, headers={**headers, "Content-Type": "application/octet-stream"})
    assert response.status_code == 200 and response.json() == {"files": 1}
    assert api.request("GET", "/api/stack-files/web?ep=local").json()["files"] == [{"path": "index.js", "size": 1}]
