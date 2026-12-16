"""Zmiana pojedynczych wartości w plikach konfiguracji: reszta pliku (komentarze, układ) zostaje co do znaku."""

import json

import pytest

from deployra_panel.services import config_values as cv


def put(text, fmt, key, value):
    field = next(f for f in cv.fields(text, fmt) if f.label == key)
    return cv.replace(text, fmt, field.id, value)


def test_format_by_file_name():
    assert [cv.format_of(p) for p in ("/app/config.json", "/a/.env", "/a/.env.local", "/a/x.yml", "/a/pyproject.toml", "/etc/my.cnf", "/a/x.py", "/a/LICENSE")] == [
        "json", "env", "env", "yaml", "toml", "ini", None, None]  # fmt: skip


JSON = """{
  // tryb testowy
  "debug": false, "port": 8080,
  "db": {"host": "lo\\"cal", "password": "x", "replicas": [ {"host": "a"}, {"host": "b"} ]},
  /* koniec */ "motd": null,
}
"""


def test_json_keeps_comments_and_layout():
    labels = {f.label: (f.value, f.kind) for f in cv.fields(JSON, "json")}
    assert labels["debug"] == ("false", "bool") and labels["port"] == ("8080", "number") and labels["db.host"] == ('lo"cal', "text")
    assert labels["db.replicas[1].host"] == ("b", "text") and labels["motd"] == ("", "null")
    assert put(JSON, "json", "debug", "true") == JSON.replace('"debug": false', '"debug": true')
    assert put(JSON, "json", "db.replicas[1].host", 'zażółć "x"') == JSON.replace('"host": "b"', '"host": "zażółć \\"x\\""')
    assert '"motd": "cześć"' in put(JSON, "json", "motd", "cześć") and '"motd": 5' in put(JSON, "json", "motd", "5")
    for key, value in (("port", "abc"), ("port", "1; rm"), ("debug", "maybe"), ("db.host", "a\nb")):
        with pytest.raises(ValueError):
            put(JSON, "json", key, value)
    with pytest.raises(ValueError):
        cv.fields('{"a": 1', "json")
    assert cv.fields(json.dumps({"db_password": "x", "n": 1}), "json")[0].secret is True


YAML = """# główne
server:
  port: 80        # publiczny
  host: 'it''s'
  debug: yes
  mode: 0755
base: &b {name: one, ttl: 1.5}
copy: *b
empty:
text: |
  długi
  opis
list: [a, "b c"]
"""


def test_yaml_keeps_comments_styles_and_anchors():
    labels = {f.label: (f.value, f.kind) for f in cv.fields(YAML, "yaml")}
    assert labels["server.port"] == ("80", "number") and labels["server.debug"] == ("true", "bool") and labels["server.host"] == ("it's", "text")
    assert "text" not in labels and "copy.name" not in labels  # blok tekstu i alias nie są pojedynczą wartością
    assert put(YAML, "yaml", "server.port", "81") == YAML.replace("port: 80 ", "port: 81 ")
    assert put(YAML, "yaml", "server.debug", "false") == YAML.replace("debug: yes", "debug: no")
    assert put(YAML, "yaml", "server.host", "that's") == YAML.replace("it''s", "that''s")
    assert "list: [x, " in put(YAML, "yaml", "list[0]", "x") and 'list: ["x, y: z", ' in put(YAML, "yaml", "list[0]", "x, y: z")
    assert '{name: "true", ttl' in put(YAML, "yaml", "base.name", "true")  # napis „true” nie zamienia się w wartość logiczną
    assert 'empty: "ok"' in put(YAML, "yaml", "empty", "ok")
    with pytest.raises(ValueError):
        cv.fields("a: [1", "yaml")


def test_env_and_ini():
    env = "# komentarz\nexport A=1 # uwaga\nURL=\"http://x/#a\"\nEMPTY=\nNAME='jan'\r\nP=a#b\n"
    labels = {f.label: f.value for f in cv.fields(env, "env")}
    assert labels == {"A": "1", "URL": "http://x/#a", "EMPTY": "", "NAME": "jan", "P": "a#b"}
    assert put(env, "env", "A", "dwa słowa # x").startswith("# komentarz\nexport A=\"dwa słowa # x\" # uwaga\n")
    assert "EMPTY=nowa\n" in put(env, "env", "EMPTY", "nowa") and "NAME='ola'\r\n" in put(env, "env", "NAME", "ola")
    assert put(env, "env", "URL", 'a"b\\c').splitlines()[2] == 'URL="a\\"b\\\\c"'
    ini = "[mysqld]\nmax_connections = 100 ; limit\nskip = True\n[client]\nmax_connections=5\n"
    assert put(ini, "ini", "client.max_connections", "7") == ini.replace("=5", "=7")
    assert put(ini, "ini", "mysqld.skip", "false") == ini.replace("True", "False")


def test_toml():
    text = 'title = "x" # t\n[server]\nport = 80\non = true\ntags = ["a"]\nlong = """\nport = 1\n"""\n[[users]]\nname = \'a\'\n[[users]]\nname = \'b\'\n'
    labels = {f.label: f.value for f in cv.fields(text, "toml")}
    assert labels == {"title": "x", "server.port": "80", "server.on": "true", "users[0].name": "a", "users[1].name": "b"}
    assert put(text, "toml", "users[1].name", "c") == text.replace("'b'", "'c'")
    assert put(text, "toml", "title", 'q"') == text.replace('"x"', '"q\\""')
    assert put(text, "toml", "server.port", "81") == text.replace("= 80", "= 81")
