import base64
import time

import pytest

from deployra_common import pairing, wg
from deployra_common.hmac_auth import NonceCache, SignatureError, sign, verify

SECRET = b"s" * 32


def test_sign_verify_roundtrip_with_query():
    headers = sign(SECRET, "post", "/api/x?a=1&b=2", b'{"x":1}', key_id="panel")
    assert verify(SECRET, "POST", "/api/x?a=1&b=2", b'{"x":1}', headers, nonces=NonceCache()) == "panel"


@pytest.mark.parametrize(
    "method,path,body,secret",
    [
        ("POST", "/api/x?a=1&b=2", b'{"x":2}', SECRET),  # zmienione body
        ("POST", "/api/x?a=1&b=3", b'{"x":1}', SECRET),  # zmienione query
        ("GET", "/api/x?a=1&b=2", b'{"x":1}', SECRET),  # zmieniona metoda
        ("POST", "/api/x?a=1&b=2", b'{"x":1}', b"z" * 32),  # inny sekret
    ],
)
def test_verify_rejects_tampering(method, path, body, secret):
    headers = sign(SECRET, "POST", "/api/x?a=1&b=2", b'{"x":1}')
    with pytest.raises(SignatureError):
        verify(secret, method, path, body, headers, nonces=None)


def test_verify_rejects_old_timestamp_and_replay():
    old = sign(SECRET, "GET", "/a", ts=int(time.time()) - 500)
    with pytest.raises(SignatureError, match="okn"):
        verify(SECRET, "GET", "/a", b"", old, nonces=None)
    nonces = NonceCache()
    fresh = sign(SECRET, "GET", "/a")
    verify(SECRET, "GET", "/a", b"", fresh, nonces=nonces)
    with pytest.raises(SignatureError, match="powtórz"):
        verify(SECRET, "GET", "/a", b"", fresh, nonces=nonces)


def test_streamed_body_uses_declared_digest():
    headers = sign(SECRET, "POST", "/up", body_sha256="ab" * 32)
    assert verify(SECRET, "POST", "/up", None, headers, nonces=None) == "panel"
    headers["X-Deployra-Body-Sha256"] = "cd" * 32
    with pytest.raises(SignatureError):
        verify(SECRET, "POST", "/up", None, headers, nonces=None)


def test_pairing_derives_same_secret_and_detects_mitm():
    code = pairing.new_code()
    a_priv, a_pub = pairing.new_keypair()
    b_priv, b_pub = pairing.new_keypair()
    request = pairing.seal(code, {"kind": "pair-gateway", "x25519": a_pub})
    assert pairing.unseal(code, request, "pair-gateway")["x25519"] == a_pub
    assert pairing.derive_secret(a_priv, b_pub, code, "gw") == pairing.derive_secret(b_priv, a_pub, code, "gw")
    assert pairing.derive_secret(a_priv, b_pub, code, "gw") != pairing.derive_secret(a_priv, b_pub, code, "node")

    # MITM podmienia klucz, ale nie zna kodu
    _, evil_pub = pairing.new_keypair()
    forged = {**request, "x25519": evil_pub}
    with pytest.raises(ValueError):
        pairing.unseal(code, forged, "pair-gateway")
    with pytest.raises(ValueError):
        pairing.unseal("DPLR-AAAA-BBBB-CCCC", request, "pair-gateway")
    with pytest.raises(ValueError):
        pairing.unseal(code, request, "pair-node")


def test_code_and_join_token_format():
    code = pairing.new_code()
    assert code.startswith("DPLR-") and len(code) == 19
    assert pairing.normalize_code(" " + code[5:].lower()) == code
    token = pairing.JoinToken.generate()
    assert pairing.JoinToken.parse(token.encode()) == token
    with pytest.raises(ValueError):
        pairing.JoinToken.parse("dplr1.abc.def")


def test_wg_keys_match_rfc7748_vector():
    # RFC 7748 §6.1: klucz prywatny Alice → publiczny (WireGuard używa tej samej krzywej)
    alice = base64.b64encode(bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")).decode()
    expected = bytes.fromhex("8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a")
    assert base64.b64decode(wg.pubkey(alice)) == expected
    priv, pub = wg.genkey()
    assert wg.pubkey(priv) == pub and wg.valid_key(pub) and wg.valid_key(wg.genpsk())


def test_scrypt_rehash_and_strong_default(monkeypatch):
    from deployra_common import passwords

    old = passwords.hash_password("haslo-123")  # w testach N=2^14
    monkeypatch.setattr(passwords, "_N", 2**15)
    assert passwords.needs_rehash(old) and passwords.verify_password("haslo-123", old)
    strong = passwords.hash_password("haslo-123")  # domyślne: N=2^15, r=8, p=3 (~32 MiB, siła jak 2^17/p=1)
    assert strong.startswith("scrypt$32768$8$3$") and passwords.verify_password("haslo-123", strong)
    assert not passwords.needs_rehash(strong) and not passwords.verify_password("zle", strong)
    hungry = "scrypt$131072$8$1$" + strong.split("$", 4)[4]  # hash z v2.0–2.2 (128 MiB) — przeliczamy w dół
    assert passwords.needs_rehash(hungry)
    assert not passwords.verify_password("x", "scrypt$99999999$8$1$AAAA$AAAA")  # absurdalne parametry odrzucone


def test_signature_from_before_restart_is_rejected():
    import time

    import pytest

    from deployra_common import hmac_auth

    secret, now = b"s" * 32, time.time()
    old = hmac_auth.sign(secret, "GET", "/api/x", b"", key_id="k", ts=int(now) - 30)  # podpisane przed startem procesu
    cache = hmac_auth.NonceCache()
    with pytest.raises(hmac_auth.SignatureError):
        hmac_auth.verify(secret, "GET", "/api/x", b"", old, nonces=cache, now=now)
    fresh = hmac_auth.sign(secret, "GET", "/api/x", b"", key_id="k")
    assert hmac_auth.verify(secret, "GET", "/api/x", b"", fresh, nonces=cache) == "k"


def test_host_access_checks():
    from deployra_common import hostaccess
    from deployra_common.schemas import VolumeMount

    assert hostaccess.host_path_problem("/") and hostaccess.host_path_problem("/var/run/docker.sock")
    assert hostaccess.host_path_problem("/var") and hostaccess.host_path_problem("/etc/nginx")
    assert hostaccess.host_path_problem("/etc/localtime", read_only=True) is None and hostaccess.host_path_problem("/etc/localtime")
    assert hostaccess.host_path_problem("/srv/app") is None and hostaccess.host_path_problem("dane") is None
    assert hostaccess.spec_problems([VolumeMount(source="/srv/x", target="/x")], "deployra") == []
    assert hostaccess.spec_problems([], "host") and hostaccess.spec_problems([], "container:wg")
    compose = "services:\n  a:\n    image: x\n    cap_add: [NET_ADMIN]\n    volumes: ['./d:/d', {type: bind, source: /root, target: /r}]\n" \
              "volumes:\n  v:\n    driver_opts: {type: none, o: bind, device: /}\n"
    problems = hostaccess.compose_problems(compose)
    assert len(problems) == 3 and any("NET_ADMIN" in p for p in problems)
    assert hostaccess.compose_problems("services:\n  web:\n    image: nginx\n    volumes: ['./html:/usr/share/nginx/html:ro']\n") == []


def _compose(service: str, extra: str = "") -> str:
    return f"services:\n  a:\n    image: x\n    {service}\n{extra}"


def test_compose_check_sees_through_variables():
    from deployra_common.hostaccess import compose_problems

    mount = _compose("volumes: ['${KATALOG}:/dane']")
    assert compose_problems(mount, {"KATALOG": "/"}) and compose_problems(mount)  # nieznana wartość też nie przechodzi
    assert compose_problems(mount, {"KATALOG": "./dane"}) == []
    assert compose_problems(_compose("volumes: ['${KATALOG:-/etc}:/dane']")) and compose_problems(_compose("volumes: ['$KATALOG/x:/dane']"))
    assert compose_problems(_compose("volumes: ['${KATALOG:-./dane}:/dane']")) == []
    assert compose_problems(_compose("volumes: ['${A:-${B:-/root}}:/dane']"))
    assert compose_problems(_compose("volumes: ['./dane:/dane']\n    environment: ['X=${HASLO}', 'Y=$$HOME']")) == []
    assert compose_problems(_compose("privileged: ${P}"), {"P": "true"}) and compose_problems(_compose("privileged: ${P}"), {"P": "false"}) == []
    assert compose_problems(_compose("network_mode: ${SIEC}"), {"SIEC": "host"}) and compose_problems(_compose("network_mode: ${SIEC}"))


def test_compose_check_covers_less_known_ways_to_the_host():
    from deployra_common.hostaccess import compose_problems

    for service in ("volumes: ['~/.ssh:/x']", "env_file: /var/lib/deployra/state.json", "env_file: [{path: ../inny/.env}]", "build: /etc",
                    "build: {context: ., additional_contexts: {x: /root}}", "build: {context: ., network: host}", "volumes_from: ['container:baza']",
                    "device_cgroup_rules: ['b 8:* rmw']", "use_api_socket: true", "provider: {type: model}", "cgroup_parent: /", "pid: 'container:baza'",
                    "post_start: [{command: id, privileged: true}]"):  # fmt: skip
        assert compose_problems(_compose(service)), service
    assert compose_problems(_compose("secrets: [s]", "secrets: {s: {file: /etc/shadow}}\n"))
    assert compose_problems(_compose("configs: [c]", "configs: {c: {file: ../inny/tajne.yml}}\n"))
    assert compose_problems(_compose("networks: [n]", "networks: {n: {external: true, name: host}}\n"))
    fine = _compose("env_file: [.env, {path: ./app.env}]\n    build: {context: ./app, dockerfile: Dockerfile}\n    volumes_from: [b]\n    networks: [n]",
                    "secrets: {s: {file: ./haslo.txt}}\nnetworks: {n: {external: true, name: deployra}}\n")
    assert compose_problems(fine) == []
