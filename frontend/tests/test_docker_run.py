"""Polecenia `docker run` z prawdziwych poradników → wypełniony kreator aplikacji."""

import pytest
import yaml

from deployra_common import envfile
from deployra_common.schemas import AppSpec
from deployra_panel.services.docker_run import parse


def spec(out):
    """Wynik musi przejść tę samą walidację co formularz."""
    from deployra_panel.routes.apps import _volumes

    env, scopes = envfile.parse(out["env"])
    return AppSpec(slug=out["name"], source=out["source"], container_port=out["container_port"] or 80, env=env, env_scopes=scopes,
                   volumes=_volumes(out["volumes"]), memory_mb=out["memory_mb"], cpus=out["cpus"])  # fmt: skip


def test_simple_command_becomes_image_app():
    out = parse("""$ sudo docker run -d --restart=always \\
  -p 3001:3001 \\   # panel
  -e TZ="Europe/Warsaw" -e 'GREETING=it is $5 "ok"' -m 512m --cpus 0.5 \\
  -v uptime-kuma:/app/data --name uptime-kuma louislam/uptime-kuma:1 node server.js --port 3001""")
    s = spec(out)
    assert out["kind"] == "image" and s.source.image == "louislam/uptime-kuma:1" and s.source.command == ["node", "server.js", "--port", "3001"]
    assert s.env == {"TZ": "Europe/Warsaw", "GREETING": 'it is $5 "ok"'} and s.memory_mb == 512 and s.cpus == 0.5 and out["container_port"] == 3001
    assert [(v.source, v.target) for v in s.volumes] == [("uptime-kuma", "/app/data")]


@pytest.mark.parametrize("command", [
    "docker run -dp 8080:80 nginx", "docker container run -d -p127.0.0.1:8080:80/tcp nginx", "docker run `\n -p 8080:80 `\n nginx", "docker pull nginx && docker run -it --rm -p 8080:80 nginx",
    "docker run ^\n -p 8080:80 ^\n nginx", "docker run -p [::]:8080:80 nginx",
])  # fmt: skip
def test_shell_variants(command):
    out = parse(command)
    assert (out["kind"], out["source"]["image"], out["container_port"], out["name"]) == ("image", "nginx", 80, "nginx")


def test_author_paths_become_volumes():
    out = parse("docker run -v $(pwd)/data:/data -v /path/to/media:/media -v ~/.cfg:/config:ro -v C:\\dane\\x:/x -v /srv/real:/real "
                "-v ./nginx.conf:/etc/nginx/nginx.conf:ro -v /anon jellyfin/jellyfin")  # fmt: skip
    volumes = {v.target: (v.source, v.read_only) for v in spec(out).volumes}
    assert volumes["/data"] == ("app-data", False) and volumes["/media"][0] == "app-media" and volumes["/config"] == ("app-cfg", True)
    assert volumes["/real"] == ("/srv/real", False) and volumes["/x"][0] == "app-x" and volumes["/anon"][0] == "app-anon"
    assert "/etc/nginx/nginx.conf" not in volumes and any("nginx.conf" in n for n in out["notes"])


def test_options_outside_image_app_become_compose():
    out = parse("docker run -d --name pihole -p 53:53/tcp -p 53:53/udp -p 80:80 -e WEBPASSWORD=$(openssl rand -hex 8) -v pihole:/etc/pihole "
                "--cap-add=NET_ADMIN --shm-size 1g --ulimit nofile=1024:2048 --strange x pihole/pihole:latest")  # fmt: skip
    service = yaml.safe_load(out["source"]["compose"])["services"]["pihole"]
    assert out["kind"] == "compose" and out["container_port"] == 80
    assert service["ports"] == ["53:53", "53:53/udp"]  # port strony publikuje Deployra
    assert service["cap_add"] == ["NET_ADMIN"] and service["shm_size"] == "1g" and service["ulimits"] == {"nofile": {"soft": 1024, "hard": 2048}}
    assert service["environment"] == {"WEBPASSWORD": "${WEBPASSWORD}"} and len(spec(out).env["WEBPASSWORD"]) > 20
    assert yaml.safe_load(out["source"]["compose"])["volumes"] == {"pihole": {}} and any("--strange" in n for n in out["notes"])


def test_host_network_keeps_own_port():
    out = parse("docker run -d --net=host -v /run/dbus:/run/dbus:ro --name homeassistant ghcr.io/home-assistant/home-assistant:stable")
    assert yaml.safe_load(out["source"]["compose"])["services"]["homeassistant"]["network_mode"] == "host"
    assert out["container_port"] is None and any("port" in n for n in out["notes"])


def test_several_containers_share_one_compose():
    out = parse("""docker network create blog
docker run -d --name db --network blog -e MYSQL_ROOT_PASSWORD=a -e MODE=x -v db:/var/lib/mysql mariadb:11
docker run -d --name wp --network blog -p 8080:80 -e WORDPRESS_DB_HOST=db -e MODE='y$z' wordpress:6""")
    data = yaml.safe_load(out["source"]["compose"])
    assert list(data["services"]) == ["db", "wp"] and out["source"]["expose_service"] == "wp" and out["container_port"] == 80 and out["name"] == "wp"
    assert data["services"]["db"]["environment"]["MODE"] == "${MODE}" and data["services"]["wp"]["environment"]["MODE"] == "y$$z"  # ta sama nazwa, inne wartości


def test_compose_file_and_errors():
    out = parse("services:\n  db:\n    image: postgres:16\n  web:\n    image: x/y\n    ports:\n      - '${PORT:-8080}:3000'\n    environment:\n      A: ${SECRET}\n")
    assert out["source"]["expose_service"] == "web" and out["container_port"] == 3000 and "SECRET=" in out["env"]
    for bad in ("", "ls -la", "docker run -d", 'docker run -e "x nginx', "services:\n  a: [", "docker ps"):
        with pytest.raises(ValueError):
            parse(bad)


def test_pages(admin, panel):
    node = panel.db.insert("nodes", name="n1", transport="direct", api_url="http://127.0.0.1:1", status="paired", secret="x")
    other = panel.db.insert("nodes", name="n2", transport="direct", api_url="http://127.0.0.1:2", status="paired", secret="x")
    assert node and "/apps/docker-run" in admin.get("/apps/new").text and 'name="command"' in admin.get("/apps/docker-run").text
    page = admin.post("/apps/docker-run", data={"command": "docker run -p 1:80 -v a:/b nginx:1.27", "node_id": other}).text
    assert "step: 3" in page and f"node: '{other}'" in page and "nginx:1.27" in page and "a:/b" in page and "drun." not in page
    bad = admin.post("/apps/docker-run", data={"command": "echo hej", "node_id": node}).text
    assert "echo hej" in bad and 'name="command"' in bad
