"""Stacki: profile, akcje na usługach, historia wersji, pilnowanie startu i powrót do działającej wersji."""

import pytest

from deployra_backend.services import compose, stacks
from deployra_common.i18n import tr
from deployra_common.jobs import Job, JobFailed
from deployra_common.schemas import StackSpec

FILE = """services:
  web:
    image: nginx:1.27
  db:
    image: postgres:16
  adminer:
    image: adminer:4
    profiles: [narzedzia]
  kopia:
    image: alpine:3
    profiles: ["kopie", narzedzia]
"""


class Cli:
    """Udaje `docker compose`: zapisuje polecenia i stawia kontenery w atrapie Dockera."""

    def __init__(self, ctx):
        self.docker, self.calls, self.dead = ctx.docker.api, [], set()

    def __call__(self, job, cmd, cwd=None, env=None, shown=None, seen=None):
        args = cmd[cmd.index("compose") + 1 :]
        name = args[args.index("-p") + 1]
        shown, skip = [], False
        for a, after in zip(args, [*args[1:], ""]):  # bez `-p nazwa` i ścieżek (`-f`, `--env-file`, `--project-directory`)
            if skip or a == "-p" or (a in ("-f", "--env-file", "--project-directory") and after.startswith(str(cwd))):
                skip = not skip
                continue
            shown.append(a)
        self.calls.append(shown)
        if "up" not in args:
            return
        root = cwd.parent
        profiles = {args[i + 1] for i, a in enumerate(args) if a == "--profile"}
        text = (cwd / compose.COMPOSE_FILE).read_text(encoding="utf-8")
        listed, services = compose.service_profiles(text), compose.parse_compose(text)["services"]
        only = [a for a in args[args.index("up") + 1 :] if not a.startswith("-")]
        for service, body in services.items():
            if service not in only and (only or (service in listed and not profiles & set(listed[service]))):
                continue
            labels = {"com.docker.compose.project": name, "com.docker.compose.service": service}
            for old in [c for c in self.docker.containers(all=True) if labels.items() <= (c["Labels"] or {}).items()]:
                self.docker.remove_container(old["Id"], force=True)
            cid = self.docker.create_container(body["image"], name=f"{name}-{service}-1", labels=labels, host_config={})["Id"]
            self.docker.start(cid)
            if body["image"] in self.dead:
                self.docker._find(cid)["state"] = "exited"
        assert root.exists()


@pytest.fixture
def cli(ctx, monkeypatch):
    fake = Cli(ctx)
    monkeypatch.setattr(compose, "run_streaming", fake)
    monkeypatch.setattr(stacks, "CALM", 0.0)
    monkeypatch.setattr(stacks, "LIMIT", 0.05)
    monkeypatch.setattr(stacks, "POLL", 0.01)
    return fake


def run(ctx, text=FILE, env=None, **spec):
    job = Job("stack", "x")
    stacks.deploy(job, ctx.config.stacks_dir, "sklep", StackSpec(compose=text, env=env or {}, **spec), client=ctx.docker)
    return job


def running(ctx):
    return sorted(c["Labels"]["com.docker.compose.service"] for c in ctx.docker.api.containers(all=True) if c["State"] == "running" and c["Labels"])


def test_only_enabled_profiles_start(ctx, cli):
    run(ctx)
    assert cli.calls == [["up", "-d", "--remove-orphans"]] and running(ctx) == ["db", "web"]
    run(ctx, env={"COMPOSE_PROFILES": "kopie"})
    assert cli.calls[-1] == ["--profile", "kopie", "up", "-d", "--remove-orphans"] and running(ctx) == ["db", "kopia", "web"]


def test_disabled_profile_loses_its_containers(ctx, cli):
    run(ctx, env={"COMPOSE_PROFILES": "narzedzia,kopie"})
    run(ctx, env={"COMPOSE_PROFILES": "kopie"})
    assert cli.calls[-1] == ["--profile", "narzedzia", "--profile", "kopie", "rm", "-s", "-f", "adminer"]  # kopia ma drugi, włączony profil
    count = len(cli.calls)
    run(ctx, env={"COMPOSE_PROFILES": "kopie"})
    assert len(cli.calls) == count + 1  # sprzątanie tylko raz


def test_switched_off_profile_waits_for_a_successful_start(ctx, cli, monkeypatch):
    run(ctx, env={"COMPOSE_PROFILES": "narzedzia"})
    good = cli.__class__.__call__

    def broken(self, job, cmd, **kw):
        if "up" in cmd:
            raise JobFailed("port zajęty")
        return good(self, job, cmd, **kw)

    monkeypatch.setattr(Cli, "__call__", broken)
    with pytest.raises(JobFailed):
        run(ctx)
    monkeypatch.setattr(Cli, "__call__", good)
    run(ctx)
    assert cli.calls[-1][-5:] == ["rm", "-s", "-f", "adminer", "kopia"]


def test_down_and_remove_reach_every_profile(ctx, cli):
    run(ctx)
    root = ctx.config.stacks_dir
    everything = ["--profile", "narzedzia", "--profile", "kopie"]
    stacks.run(Job("stack", "x"), root, "sklep", "down", client=ctx.docker)
    assert cli.calls[-1] == [*everything, "down"]
    stacks.run(Job("stack", "x"), root, "sklep", "restart", client=ctx.docker)
    assert cli.calls[-1] == ["restart"]
    compose.remove(Job("stack", "x"), root, "sklep", volumes=True)
    assert cli.calls[-1] == [*everything, "down", "-v", "--remove-orphans"] and not (root / "sklep").exists()


def test_actions_on_one_service(ctx, cli):
    run(ctx)
    root = ctx.config.stacks_dir

    def act(verb, service):
        stacks.run(Job("stack", "x"), root, "sklep", verb, service, client=ctx.docker)

    act("update", "web")
    assert cli.calls[-2:] == [["pull", "web"], ["up", "-d", "--no-deps", "web"]]
    act("up", "adminer")  # jednorazowo, bez włączania profilu na stałe
    assert cli.calls[-1] == ["up", "-d", "adminer"] and "adminer" in running(ctx)
    act("restart", "db")
    assert cli.calls[-1][-2:] == ["restart", "db"]
    count = len(cli.calls)
    for verb, service in (("restart", "--help"), ("restart", "brak"), ("down", "web"), ("exec", None)):
        with pytest.raises(ValueError):
            act(verb, service)
    assert len(cli.calls) == count


def test_history_keeps_versions_without_leaking_values(ctx, cli, monkeypatch):
    monkeypatch.setattr(stacks, "KEEP", 3)
    root = ctx.config.stacks_dir
    run(ctx, env={"HASLO": "tajne", "COMPOSE_PROFILES": "kopie"}, note="pierwsza")
    run(ctx, env={"HASLO": "tajne", "COMPOSE_PROFILES": "kopie"})  # to samo — bez nowego wpisu
    listed = stacks.versions(root, "sklep")
    assert len(listed) == 1 and listed[0]["note"] == "pierwsza" and listed[0]["ok"] is True and listed[0]["profiles"] == ["kopie"]
    assert "tajne" not in str(listed)
    for tag in ("1.28", "1.29", "1.30"):
        run(ctx, FILE.replace("1.27", tag))
    listed = stacks.versions(root, "sklep")
    assert len(listed) == 3 and "1.30" in stacks.version(root, "sklep", listed[0]["id"])["compose"]
    assert not list((root / "sklep").glob("**/*.json"))  # nie w katalogu, który bywa kontekstem budowania
    (root / ".bak-sklep-1798677726").mkdir()  # poprzedni folder odłożony przy przywracaniu kopii to nie stack
    (root / ".bak-sklep-1798677726" / "compose.yml").write_text(FILE, encoding="utf-8")
    assert [s["name"] for s in compose.list_stacks(ctx.docker, root) if s["managed"]] == ["sklep"]
    for bad in ("../sklep", "1", "0" * 13):
        with pytest.raises(FileNotFoundError):
            stacks.version(root, "sklep", bad)


def test_stack_from_before_history_gets_its_first_version(ctx, cli):
    compose.write_stack(ctx.config.stacks_dir, "sklep", FILE, {"A": "1"})
    run(ctx, FILE.replace("1.27", "1.28"))
    newest, oldest = stacks.versions(ctx.config.stacks_dir, "sklep")
    assert "1.27" in stacks.version(ctx.config.stacks_dir, "sklep", oldest["id"])["compose"] and newest["ok"]


def test_dead_service_fails_the_job_and_shows_its_logs(ctx, cli):
    cli.dead.add("postgres:16")
    ctx.docker.api.crash_images.add("postgres:16")
    job = Job("stack", "x")
    with pytest.raises(JobFailed, match="db"):
        stacks.deploy(job, ctx.config.stacks_dir, "sklep", StackSpec(compose=FILE, rollback=True), client=ctx.docker)
    assert "  blad: brak konfiguracji" in job.lines
    assert stacks.versions(ctx.config.stacks_dir, "sklep")[0]["ok"] is False


def test_working_stack_goes_back_and_a_broken_one_does_not(ctx, cli):
    root = ctx.config.stacks_dir
    run(ctx, env={"HASLO": "stare"})
    cli.dead.add("nginx:zepsuty")
    with pytest.raises(JobFailed, match="web"):
        run(ctx, FILE.replace("nginx:1.27", "nginx:zepsuty"), env={"HASLO": "nowe"}, rollback=True)
    now = compose.read_stack(root, "sklep")
    assert now["compose"] == FILE and now["env"] == {"HASLO": "stare"} and running(ctx) == ["db", "web"]
    assert any(ref == "nginx:1.27" for _, ref in ctx.docker.api.tagged)  # nowy build tego samego tagu też jest cofany
    assert [(v["ok"], v["current"]) for v in stacks.versions(root, "sklep")] == [(False, False), (True, True)]

    with pytest.raises(JobFailed):  # bez zgody zostaje nowa wersja
        run(ctx, FILE.replace("nginx:1.27", "nginx:zepsuty"))
    assert "zepsuty" in compose.read_stack(root, "sklep")["compose"]
    with pytest.raises(JobFailed):  # stack już nie działał, więc nie cofamy kolejnej próby naprawy
        run(ctx, FILE.replace("nginx:1.27", "nginx:zepsuty") + "# próba\n", rollback=True)
    assert "# próba" in compose.read_stack(root, "sklep")["compose"]


def test_failed_return_is_not_reported_as_working(ctx, cli):
    """Stara wersja też już nie wstaje (np. nowa zmieniła dane): komunikat nie może twierdzić, że działa."""
    run(ctx)
    cli.dead |= {"nginx:zepsuty", "nginx:1.27"}
    with pytest.raises(JobFailed) as failure:
        run(ctx, FILE.replace("nginx:1.27", "nginx:zepsuty"), rollback=True)
    dead = tr("node.stack.unwell", services=f"web ({tr('node.stack.exited')})")
    assert str(failure.value) == tr("node.stack.back_failed", error=dead, second=dead)


def test_finished_job_is_not_a_failure_but_restart_loop_is(ctx, monkeypatch):
    monkeypatch.setattr(stacks, "CALM", 0.0)
    monkeypatch.setattr(stacks, "LIMIT", 0.05)
    monkeypatch.setattr(stacks, "POLL", 0.01)
    api = ctx.docker.api

    def one(status, state, restarts=lambda: 0):
        labels = {"com.docker.compose.project": "s", "com.docker.compose.service": "web"}
        monkeypatch.setattr(api, "containers", lambda all=False, filters=None: [{"Id": "c1", "State": state, "Status": status, "Labels": labels}])
        monkeypatch.setattr(api, "inspect_container", lambda cid: {"RestartCount": restarts()})
        monkeypatch.setattr(api, "logs", lambda cid, **kw: b"")
        stacks.watch(Job("stack", "x"), ctx.docker, "s")

    one("Exited (0) 2 seconds ago", "exited")  # np. migracja bazy
    one("Up 3 seconds (healthy)", "running")
    for status, state in (("Restarting (1) 1 second ago", "restarting"), ("Up 9 seconds (unhealthy)", "running"), ("Exited (137) now", "exited")):
        with pytest.raises(JobFailed):
            one(status, state)
    ticks = iter(range(1000))
    monkeypatch.setattr(stacks, "CALM", 0.04)
    with pytest.raises(JobFailed):  # w chwili sprawdzenia „działa”, ale licznik restartów ciągle rośnie
        one("Up Less than a second", "running", lambda: next(ticks))


def test_api(api, ctx, cli):
    def job(method, path, **kw):
        done = api.wait_job(api.request(method, path, **kw).json()["job"]["id"])["job"]
        assert done["status"] == "ok", done

    job("PUT", "/api/stacks/sklep", json={"compose": FILE, "env": {"COMPOSE_PROFILES": "kopie"}, "note": "start", "rollback": True})
    stack = next(s for s in api.request("GET", "/api/stacks").json() if s["name"] == "sklep")
    assert stack["profiles"] == ["kopie", "narzedzia"] and stack["active"] == ["kopie"]
    entry = api.request("GET", "/api/stacks/sklep/history").json()[0]
    assert entry["note"] == "start" and api.request("GET", f"/api/stacks/sklep/history/{entry['id']}").json()["compose"] == FILE
    assert api.request("GET", "/api/stacks/sklep/history/1").status_code == 404
    job("POST", "/api/stacks/sklep/restart?service=web")
    assert cli.calls[-1][-2:] == ["restart", "web"]
    job("DELETE", "/api/stacks/sklep?volumes=true")
    assert api.request("GET", "/api/stacks/sklep/history").json() == []
