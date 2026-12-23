import os
import shutil
import subprocess

import pytest
from deployra_common import container_profiles as cp


def test_postgres_restore_resets_schema_then_imports_file():
    env = ["POSTGRES_USER=app", "POSTGRES_DB=my shop"]
    cmd = cp.build_restore_command(cp.detect_profile("postgres:16", env), env, "/tmp/x.sql")

    assert cmd[:2] == ["sh", "-c"] and cmd[-2:] == ["sh", "/tmp/x.sql"]
    script = cmd[2]
    assert "DROP SCHEMA IF EXISTS public CASCADE" in script
    assert "psql -U app -d 'my shop'" in script  # nazwa bazy z spacją jest cytowana
    assert script.index("DROP SCHEMA") < script.index('< "$1"')
    assert script.endswith('rc=$?; rm -f "$1"; exit $rc')  # plik znika także przy błędzie


def test_mysql_restore_uses_root_password_and_single_database():
    env = ["MYSQL_ROOT_PASSWORD=p@ss w", "MYSQL_DATABASE=shop"]
    cmd = cp.build_restore_command(cp.detect_profile("mysql:8", env), env, "/tmp/x.sql")

    script = cmd[2]
    assert "mysql -uroot" in script and "shop" in script
    assert "'-pp@ss w'" in script  # hasło cytowane, nie rozbija polecenia
    assert '< "$1"' in script


def test_mariadb_without_database_restores_whole_server():
    env = ["MARIADB_ROOT_PASSWORD=x"]
    script = cp.build_restore_command(cp.detect_profile("mariadb:11", env), env, "/tmp/x")[2]
    assert "mysql -uroot -px <" in script and "mariadb" in script  # od MariaDB 11 nie ma polecenia mysql
    assert "shop" not in script


@pytest.mark.parametrize("env, login, db", [
    (["MARIADB_ROOT_PASSWORD=r", "MARIADB_DATABASE=a"], ["-uroot", "-pr"], "--all-databases"),
    (["MYSQL_ROOT_PASSWORD=r", "MYSQL_DATABASE=a"], ["-uroot", "-pr"], "a"),
    (["MARIADB_RANDOM_ROOT_PASSWORD=1", "MARIADB_USER=u", "MARIADB_PASSWORD=p", "MARIADB_DATABASE=a"], ["-uu", "-pp"], "a"),
])  # fmt: skip
def test_mysql_dump_picks_the_tool_and_login(env, login, db):
    cmd, is_dump, _ = cp.build_action_command(cp.detect_profile("mariadb:11", env), "dump_sql", env)
    assert is_dump and "mariadb-dump" in cmd[2] and "mysqldump" in cmd[2] and cmd[4:] == [*login, db]


def test_mongodb_restore_drops_collections_before_import():
    cmd = cp.build_restore_command(cp.detect_profile("mongo:7"), [], "/tmp/x.archive")
    assert "mongorestore" in cmd[2] and "--archive=" in cmd[2] and "--gzip" in cmd[2] and "--drop" in cmd[2]


@pytest.mark.skipif(not shutil.which("sh"), reason="brak powłoki sh")
@pytest.mark.parametrize("env, login", [
    ({"MONGO_INITDB_ROOT_USERNAME": "u x", "MONGO_INITDB_ROOT_PASSWORD": "p$a'ss"}, "-u|u x|-p|p$a'ss|--authenticationDatabase|admin|"),
    ({"MONGODB_ROOT_PASSWORD": "b"}, "-u|root|-p|b|--authenticationDatabase|admin|"),  # bitnami
    ({"MONGO_INITDB_ROOT_USERNAME": "u", "MONGO_INITDB_ROOT_PASSWORD_FILE": "sekret"}, "-u|u|-p|z pliku|--authenticationDatabase|admin|"),
    ({}, ""),
])  # fmt: skip
def test_mongodb_tools_log_in_with_container_variables(tmp_path, env, login):
    """Prawdziwa powłoka, a zamiast narzędzi bazy funkcje wypisujące swoje argumenty."""
    (tmp_path / "sekret").write_text("z pliku\n", encoding="utf-8")
    (tmp_path / "kopia").write_text("x", encoding="utf-8")
    clean = {k: v for k, v in os.environ.items() if not k.startswith("MONGO")} | env

    def run(command):
        assert not any(value in " ".join(command) for value in env.values() if len(value) > 2)  # hasło nie idzie przez API Dockera
        tools = 'show() { printf "%s|" "$@"; }; mongodump() { show "$@"; }; mongorestore() { show "$@"; }; mongosh() { show "$@"; }; '
        script = tools + command[2].replace("exec ", "")
        return subprocess.run(["sh", "-c", script, *command[3:]], cwd=tmp_path, env=clean, capture_output=True, text=True, encoding="utf-8")

    profile = cp.detect_profile("mongo:8")
    dump, is_dump, _ = cp.build_action_command(profile, "dump_archive")
    assert is_dump and run(dump).stdout == "--archive|--gzip|" + login
    restored = run(cp.build_restore_command(profile, None, "kopia"))
    assert restored.returncode == 0 and restored.stdout == f"--archive=kopia|--gzip|--drop|{login}" and not (tmp_path / "kopia").exists()
    counted = run(cp.count_command("mongodb", env)).stdout
    assert counted.startswith(f"--quiet|{login}--eval|") and "getCollectionNames" in counted


def test_mongodb_trial_and_profile():
    assert cp.trial_command("mongodb", ["mongod", "--replSet", "rs0", "--keyFile=/k", "--bind_ip_all"]) == ["mongod", "--bind_ip_all"]
    assert cp.trial_command("postgres", ["postgres", "--replSet"]) == ["postgres", "--replSet"] and cp.trial_command("mongodb", []) is None
    assert "/proc/1/comm" in cp.readiness_command("mongodb")[2]
    assert cp.detect_profile("mongo-express:1").kind == "generic" and cp.detect_profile("bitnami/mongodb:7.0").kind == "mongodb"


@pytest.mark.parametrize("image", ["nginx:alpine", "redis:7"])
def test_non_restorable_profiles_are_refused(image):
    with pytest.raises(ValueError):
        cp.build_restore_command(cp.detect_profile(image), [], "/tmp/x")
