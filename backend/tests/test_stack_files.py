"""Plik stacka nadąża za wersją działającego kontenera, a reszta pliku zostaje nietknięta."""

from deployra_backend.services import compose, stack_files

FILE = """# bramka na saturnie
services:
  gateway:
    image: ghcr.io/pans4ge/deployra-wg:1.2.4   # nie ruszać
    network_mode: host
  nginx:
    image: "nginx:1.27"
  obok:
    image: ${OBRAZ:-redis:7}
"""
WG = "ghcr.io/pans4ge/deployra-wg:"


def stack(ctx, text=FILE, name="gw", env=None):
    return compose.write_stack(ctx.config.stacks_dir, name, text, env) / compose.COMPOSE_FILE


def test_only_the_image_value_changes(ctx):
    path, root = stack(ctx), ctx.config.stacks_dir
    assert stack_files.set_image(root, "gw", "gateway", WG + "4.0.2", newer_only=True)
    assert path.read_text(encoding="utf-8") == FILE.replace("1.2.4", "4.0.2")
    assert stack_files.set_image(root, "gw", "nginx", "nginx:1.29")
    assert 'image: "nginx:1.29"\n' in path.read_text(encoding="utf-8")


def test_never_downgrades_and_skips_what_it_does_not_own(ctx):
    path, root = stack(ctx, FILE.replace("1.2.4", "5.0.0")), ctx.config.stacks_dir
    before = path.read_text(encoding="utf-8")
    assert not stack_files.set_image(root, "gw", "gateway", WG + "4.0.2", newer_only=True)
    assert not stack_files.set_image(root, "gw", "gateway", "ghcr.io/inny/deployra-wg:9.0.0", newer_only=True)
    assert not stack_files.set_image(root, "gw", "nginx", "nginx:9", newer_only=True)
    assert not stack_files.set_image(root, "gw", "obok", "redis:8")  # obraz ze zmiennej
    assert not stack_files.set_image(root, "portainer", "x", "nginx:9") and not stack_files.set_image(root, "../gw", "nginx", "nginx:9")
    assert path.read_text(encoding="utf-8") == before


def test_version_from_env_file(ctx):
    text = "services:\n  gateway:\n    image: ${DEPLOYRA_IMAGES:-ghcr.io/pans4ge/deployra}-wg:${DEPLOYRA_VERSION:-latest}\n"
    path = stack(ctx, text, env={"DEPLOYRA_VERSION": "3.0.0", "TZ": "Europe/Warsaw"})
    assert stack_files.set_image(ctx.config.stacks_dir, "gw", "gateway", WG + "4.0.2", newer_only=True)
    assert path.with_name(".env").read_text(encoding="utf-8") == "DEPLOYRA_VERSION='4.0.2'\nTZ='Europe/Warsaw'\n"
    stack(ctx, text, name="bez")  # bez wpisu obowiązuje latest
    assert not stack_files.set_image(ctx.config.stacks_dir, "bez", "gateway", WG + "4.0.2", newer_only=True)


def test_usage_loop_fixes_the_gateway_stack(api, ctx):
    path, docker = stack(ctx), ctx.docker.api
    labels = {"com.docker.compose.project": "gw", "com.docker.compose.service": "gateway"}
    docker.start(docker.create_container(WG + "4.0.2", name="gw", labels=labels, host_config={})["Id"])
    api.request("GET", "/api/usage")
    assert WG + "4.0.2   # nie ruszać" in path.read_text(encoding="utf-8")
    stack(ctx)  # ktoś świadomie wpisał starszą wersję — ten sam kontener nie nadpisuje jej co minutę
    api.request("GET", "/api/usage")
    assert path.read_text(encoding="utf-8") == FILE
