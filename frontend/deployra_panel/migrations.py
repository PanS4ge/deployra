"""Migracje schematu (DDL zależny od dialektu: sqlite / mysql)."""

from __future__ import annotations

from collections.abc import Callable


def _types(dialect: str) -> dict[str, str]:
    if dialect == "mysql":
        return {
            "id": "INT AUTO_INCREMENT PRIMARY KEY",
            "text": "MEDIUMTEXT",
            "str": "VARCHAR(190)",
            "int": "INT",
            "real": "DOUBLE",
            "tail": " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
        }
    return {"id": "INTEGER PRIMARY KEY AUTOINCREMENT", "text": "TEXT", "str": "VARCHAR(190)", "int": "INTEGER", "real": "REAL", "tail": ""}


def v1(dialect: str) -> list[str]:
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"CREATE TABLE settings (skey {s} PRIMARY KEY, value {x} NOT NULL){tail}",
        f"""CREATE TABLE users (
            id {i}, email {s} NOT NULL UNIQUE, password_hash {x} NOT NULL, name {s}, surname {s},
            permissions {s} NOT NULL DEFAULT '', undeletable {n} NOT NULL DEFAULT 0, created_at {s}
        ){tail}""",
        f"""CREATE TABLE sessions (
            id {s} PRIMARY KEY, user_id {n} NOT NULL, csrf {s} NOT NULL, created_at {s},
            expires_at {r} NOT NULL, ip {s}, user_agent {x}
        ){tail}""",
        f"CREATE TABLE notifications (id {i}, message {x} NOT NULL, level {s} NOT NULL DEFAULT 'info', created_at {s}, is_read {n} NOT NULL DEFAULT 0){tail}",
        f"""CREATE TABLE gateway (
            id {i}, name {s}, bootstrap_url {x}, api_url {x}, secret {x}, public_host {s}, wg_port {n},
            subnet {s}, hub_address {s}, hub_public_key {s}, panel_address {s}, panel_wg_private {x},
            info {x}, created_at {s}
        ){tail}""",
        f"""CREATE TABLE nodes (
            id {i}, name {s} NOT NULL, transport {s} NOT NULL, api_url {x}, secret {x}, tunnel_ip {s},
            peer_id {s}, lan_subnets {x}, status {s} NOT NULL, pair_secret {x}, token_expires {r},
            proxy_address {s}, info {x}, created_at {s}, paired_at {s}
        ){tail}""",
        f"""CREATE TABLE certificates (
            id {i}, name {s}, domains {x} NOT NULL, challenge {s} NOT NULL, status {s} NOT NULL,
            error {x}, expires_at {s}, last_job {s}, created_at {s}
        ){tail}""",
        f"""CREATE TABLE access_lists (
            id {i}, name {s} NOT NULL, satisfy_any {n} NOT NULL DEFAULT 0, pass_auth {n} NOT NULL DEFAULT 0,
            users {x}, clients {x}, created_at {s}
        ){tail}""",
        f"""CREATE TABLE sites (
            id {i}, kind {s} NOT NULL, domains {x} NOT NULL, target {x}, redirect {x}, locations {x},
            cert_id {n}, ssl_forced {n} NOT NULL DEFAULT 0, http2 {n} NOT NULL DEFAULT 1, hsts {n} NOT NULL DEFAULT 0,
            hsts_subdomains {n} NOT NULL DEFAULT 0, block_exploits {n} NOT NULL DEFAULT 1, websockets {n} NOT NULL DEFAULT 1,
            caching {n} NOT NULL DEFAULT 0, trust_forwarded_proto {n} NOT NULL DEFAULT 0, access_list_id {n},
            advanced {x}, max_body_mb {n} NOT NULL DEFAULT 100, enabled {n} NOT NULL DEFAULT 1, app_id {n},
            source {s} NOT NULL DEFAULT 'manual', dns {n} NOT NULL DEFAULT 0, created_at {s}
        ){tail}""",
        f"""CREATE TABLE streams (
            id {i}, listen_port {n} NOT NULL, node_id {n}, upstream_host {s} NOT NULL, upstream_port {n} NOT NULL,
            tcp {n} NOT NULL DEFAULT 1, udp {n} NOT NULL DEFAULT 0, enabled {n} NOT NULL DEFAULT 1, created_at {s}
        ){tail}""",
        f"""CREATE TABLE apps (
            id {i}, slug {s} NOT NULL UNIQUE, name {s} NOT NULL, node_id {n} NOT NULL, kind {s} NOT NULL,
            spec {x} NOT NULL, domains {x}, site_id {n}, cert_id {n}, status {s} NOT NULL, host_port {n},
            webhook_secret {x}, last_job {s}, last_deploy_at {s}, last_error {x}, created_at {s}
        ){tail}""",
        f"CREATE TABLE dns_records (id {i}, site_id {n}, domain {s} NOT NULL, zone_id {s}, record_id {s}, created_at {s}){tail}",
    ]


def v2(dialect: str) -> list[str]:
    """Uptime: monitory, surowe sprawdzenia (48 h) i agregaty godzinowe (90 dni)."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE monitors (
            id {i}, name {s} NOT NULL, kind {s} NOT NULL, target {x}, ref_id {n}, node_id {n},
            interval_s {n} NOT NULL DEFAULT 60, enabled {n} NOT NULL DEFAULT 1, status {s} NOT NULL DEFAULT 'unknown',
            last_check {r}, last_change {r}, last_message {x}, created_at {s}
        ){tail}""",
        f"CREATE TABLE monitor_checks (id {i}, monitor_id {n} NOT NULL, ts {r} NOT NULL, ok {n} NOT NULL, latency_ms {r}, message {x}){tail}",
        "CREATE INDEX idx_monitor_checks ON monitor_checks (monitor_id, ts)",
        f"""CREATE TABLE monitor_hourly (
            monitor_id {n} NOT NULL, hour {n} NOT NULL, checks {n} NOT NULL DEFAULT 0, ups {n} NOT NULL DEFAULT 0,
            latency_sum {r} NOT NULL DEFAULT 0, latency_n {n} NOT NULL DEFAULT 0, PRIMARY KEY (monitor_id, hour)
        ){tail}""",
    ]


def v3(dialect: str) -> list[str]:
    """Ruch przychodzący per host: publiczne IP bramki albo Cloudflare Tunnel (cloudflared)."""
    return ["ALTER TABLE sites ADD COLUMN ingress VARCHAR(16) NOT NULL DEFAULT 'public'"]


def v4(dialect: str) -> list[str]:
    """Język interfejsu wybrany przez użytkownika (NULL = domyślny panelu / przeglądarki)."""
    return ["ALTER TABLE users ADD COLUMN lang VARCHAR(8)"]


def v5(dialect: str) -> list[str]:
    """Zasoby: próbki co minutę (48 h) i agregaty godzinowe (30 dni) dla węzłów i aplikacji; kanały powiadomień i alerty."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE node_samples (
            id {i}, node_id {n} NOT NULL, ts {r} NOT NULL, cpu {r}, ram {r}, swap {r}, disk {r}, load1 {r},
            ram_used {r}, ram_total {r}, disk_used {r}, disk_total {r}
        ){tail}""",
        "CREATE INDEX idx_node_samples ON node_samples (node_id, ts)",
        f"""CREATE TABLE node_hourly (
            node_id {n} NOT NULL, hour {n} NOT NULL, n {n} NOT NULL DEFAULT 0, cpu_sum {r} NOT NULL DEFAULT 0, cpu_max {r} NOT NULL DEFAULT 0,
            ram_sum {r} NOT NULL DEFAULT 0, ram_max {r} NOT NULL DEFAULT 0, disk_max {r} NOT NULL DEFAULT 0, PRIMARY KEY (node_id, hour)
        ){tail}""",
        f"CREATE TABLE app_samples (id {i}, app_id {n} NOT NULL, ts {r} NOT NULL, cpu {r}, mem {r}, mem_limit {r}){tail}",
        "CREATE INDEX idx_app_samples ON app_samples (app_id, ts)",
        f"""CREATE TABLE app_hourly (
            app_id {n} NOT NULL, hour {n} NOT NULL, n {n} NOT NULL DEFAULT 0, cpu_sum {r} NOT NULL DEFAULT 0, cpu_max {r} NOT NULL DEFAULT 0,
            mem_sum {r} NOT NULL DEFAULT 0, mem_max {r} NOT NULL DEFAULT 0, PRIMARY KEY (app_id, hour)
        ){tail}""",
        f"""CREATE TABLE notify_channels (
            id {i}, name {s} NOT NULL, kind {s} NOT NULL, config {x}, enabled {n} NOT NULL DEFAULT 1, created_at {s}
        ){tail}""",
        f"""CREATE TABLE alerts (
            id {i}, rule {s} NOT NULL, target_kind {s} NOT NULL, target_id {n}, target_name {s}, status {s} NOT NULL,
            message {x}, value {r}, started_at {r} NOT NULL, resolved_at {r}
        ){tail}""",
        "CREATE INDEX idx_alerts ON alerts (status, started_at)",
    ]


def v6(dialect: str) -> list[str]:
    """Bramka brzegowa („widelec”): rola bramki (hub WireGuard / brzeg z ruchem publicznym) i oczekujące dołączenie."""
    x = _types(dialect)["text"]
    return [
        "ALTER TABLE gateway ADD COLUMN role VARCHAR(16) NOT NULL DEFAULT 'hub'",
        "ALTER TABLE gateway ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'paired'",
        f"ALTER TABLE gateway ADD COLUMN pair_secret {x}",
        "ALTER TABLE gateway ADD COLUMN token_id VARCHAR(64)",
    ]


def v7(dialect: str) -> list[str]:
    """Konta „tylko przypisane serwery” (w stylu Pterodactyla) i przypisania aplikacji/kontenerów z uprawnieniami."""
    t = _types(dialect)
    i, s, n, tail = t["id"], t["str"], t["int"], t["tail"]
    return [
        "ALTER TABLE users ADD COLUMN scoped INTEGER NOT NULL DEFAULT 0",
        f"""CREATE TABLE grants (
            id {i}, user_id {n} NOT NULL, kind {s} NOT NULL, node_id {n}, app_id {n}, container {s},
            perms {s} NOT NULL DEFAULT '', created_at {s}
        ){tail}""",
        "CREATE INDEX idx_grants_user ON grants (user_id)",
    ]


def v8(dialect: str) -> list[str]:
    """Archiwum hostów proxy: wyłączone i schowane z listy, do przywrócenia jednym kliknięciem."""
    return ["ALTER TABLE sites ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"]


def v9(dialect: str) -> list[str]:
    """Wyciszanie alertów: data zignorowania alertu."""
    t = _types(dialect)
    r = t["real"]
    return [f"ALTER TABLE alerts ADD COLUMN ignored_at {r}"]


def v10(dialect: str) -> list[str]:
    """Trwała historia zadań w panelu: wdrożenia, aktualizacje, certyfikaty."""
    t = _types(dialect)
    s, x, r, tail = t["str"], t["text"], t["real"], t["tail"]
    lines = "`lines`" if dialect == "mysql" else "lines"  # słowo zastrzeżone: bez apostrofów panel nie wstawał na MySQL
    return [
        f"""CREATE TABLE jobs (
            id VARCHAR(32) PRIMARY KEY, kind {s} NOT NULL, title {s} NOT NULL, status {s} NOT NULL,
            error {x}, result {x}, {lines} {x}, created {r} NOT NULL, finished {r}
        ){tail}""",
        "CREATE INDEX idx_jobs_created ON jobs (created)",
    ]


def v11(dialect: str) -> list[str]:
    """Rejestry Docker: prywatne rejestry obrazów (Docker Hub, GHCR, GitLab, Harbor)."""
    t = _types(dialect)
    i, s, x, tail = t["id"], t["str"], t["text"], t["tail"]
    return [
        f"""CREATE TABLE registries (
            id {i}, name {s} NOT NULL, url {s} NOT NULL, username {s} NOT NULL,
            password {x} NOT NULL, created_at {s}
        ){tail}"""
    ]


def v12(dialect: str) -> list[str]:
    """Tokeny API / MCP: klucze dostępu dla agentów AI i narzędzi zewnętrznych."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE api_tokens (
            id {i}, name {s} NOT NULL, token_hash {s} NOT NULL UNIQUE, prefix {s} NOT NULL,
            user_id {n} NOT NULL, permissions {s} NOT NULL DEFAULT '', created_at {s}, last_used_at {r}
        ){tail}""",
        "CREATE INDEX idx_api_tokens_hash ON api_tokens (token_hash)",
    ]


def v13(dialect: str) -> list[str]:
    """Bramka bez WireGuarda (czysty nginx), przypisanie bramki do rejestracji i hostów proxy."""
    t = _types(dialect)
    n = t["int"]
    return [
        "ALTER TABLE gateway ADD COLUMN wg_enabled INTEGER NOT NULL DEFAULT 1",
        f"ALTER TABLE sites ADD COLUMN gateway_id {n}",
        f"ALTER TABLE nodes ADD COLUMN gateway_id {n}",
    ]


def v14(dialect: str) -> list[str]:
    """Własna ikona aplikacji (`url:…` albo `file:…`; pusta = automatycznie: favicon → logo obrazu)."""
    return [f"ALTER TABLE apps ADD COLUMN icon {_types(dialect)['text']}"]


def v15(dialect: str) -> list[str]:
    """Serwery Minecraft z pluginem DeployraBridge (parowanie kodem, sekret zaszyfrowany kluczem panelu)."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE minecraft_servers (
            id {i}, name {s} NOT NULL, app_id {n}, secret {x}, pair_hash {s}, pair_code {x}, pair_expires {r}, ftp {x}, macros {x},
            info {x}, last_seen {r}, created_at {s}
        ){tail}""",
        "CREATE INDEX idx_minecraft_pair ON minecraft_servers (pair_hash)",
    ]


def v16(dialect: str) -> list[str]:
    """Ręczne limity zasobów węzła — kontenery LXC (np. mikr.us) bez lxcfs widzą RAM całego serwera fizycznego."""
    n = _types(dialect)["int"]
    return [f"ALTER TABLE nodes ADD COLUMN ram_limit_mb {n}", f"ALTER TABLE nodes ADD COLUMN disk_limit_gb {n}"]


def v17(dialect: str) -> list[str]:
    """Zadania cykliczne w kontenerach aplikacji: harmonogram (cron), polecenie i historia uruchomień (ostatnie 50)."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE scheduled_tasks (
            id {i}, app_id {n} NOT NULL, name {s} NOT NULL, command {x} NOT NULL, schedule {s} NOT NULL,
            timeout_s {n} NOT NULL DEFAULT 300, enabled {n} NOT NULL DEFAULT 1, last_run_at {r}, last_status {s}, created_at {s}
        ){tail}""",
        "CREATE INDEX idx_scheduled_tasks_app ON scheduled_tasks (app_id)",
        f"""CREATE TABLE scheduled_task_runs (
            id {i}, task_id {n} NOT NULL, started_at {r} NOT NULL, duration_s {r}, exit_code {n}, status {s} NOT NULL,
            output {x}
        ){tail}""",
        "CREATE INDEX idx_scheduled_task_runs ON scheduled_task_runs (task_id, started_at)",
    ]


def v18(dialect: str) -> list[str]:
    """Harmonogram kopii baz danych: zrzut kontenera bazy (pg_dump / mysqldump / mongodump) do magazynu kopii."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE db_backup_schedules (
            id {i}, node_id {n} NOT NULL, container {s} NOT NULL, folder {s} NOT NULL, cron {s} NOT NULL,
            retention {n} NOT NULL DEFAULT 7, enabled {n} NOT NULL DEFAULT 1, last_run {r}, last_status {s},
            last_message {x}, last_filename {s}, last_size {r}, created_at {s}
        ){tail}"""
    ]


def v19(dialect: str) -> list[str]:
    """Wdrożenie bez przestojów (opcjonalne) i ścieżka testu zdrowia — kopia ustawień z zapisanej specyfikacji aplikacji."""
    t = _types(dialect)
    return [f"ALTER TABLE apps ADD COLUMN zero_downtime {t['int']} NOT NULL DEFAULT 0", f"ALTER TABLE apps ADD COLUMN health_path {t['str']}"]


def v20(dialect: str) -> list[str]:
    """Logowanie Deployra przed aplikacją (forward auth): włącznik na liście dostępu i lista dozwolonych użytkowników."""
    t = _types(dialect)
    n, x = t["int"], t["text"]
    return [
        f"ALTER TABLE access_lists ADD COLUMN deployra_login {n} NOT NULL DEFAULT 0",
        f"ALTER TABLE access_lists ADD COLUMN login_users {x}",
    ]


def v22(dialect: str) -> list[str]:
    """HTTP/3 (QUIC) per host proxy — domyślnie wyłączony."""
    return [f"ALTER TABLE sites ADD COLUMN http3 {_types(dialect)['int']} NOT NULL DEFAULT 0"]


def v21(dialect: str) -> list[str]:
    """Zmienne współdzielone: nazwane zestawy zmiennych (zaszyfrowane) i ich dołączenie do aplikacji w kolejności."""
    t = _types(dialect)
    i, s, x, n, tail = t["id"], t["str"], t["text"], t["int"], t["tail"]
    return [
        f"CREATE TABLE env_groups (id {i}, name {s} NOT NULL UNIQUE, payload {x} NOT NULL, created_at {s}){tail}",
        f"CREATE TABLE app_env_groups (app_id {n} NOT NULL, group_id {n} NOT NULL, position {n} NOT NULL DEFAULT 0, PRIMARY KEY (app_id, group_id)){tail}",
        "CREATE INDEX idx_app_env_groups_group ON app_env_groups (group_id)",
    ]


def v23(dialect: str) -> list[str]:
    """Węzeł za zewnętrznym WireGuardem (wg-easy itp.): adres i podsieć WG, kontener dla `network_mode`, adres dla bramki."""
    return [f"ALTER TABLE nodes ADD COLUMN external_wg {_types(dialect)['text']}"]


def v24(dialect: str) -> list[str]:
    """Podatności: paczka w kontenerze/aplikacji z listą podatności z OSV.dev i pamięć podręczna wpisów OSV."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE vuln_findings (
            id {i}, node_id {n} NOT NULL, endpoint {s} NOT NULL, container {s} NOT NULL, app_id {n}, label {s} NOT NULL,
            ecosystem {s} NOT NULL, package {x} NOT NULL, version {s} NOT NULL, source {x}, severity {s} NOT NULL, score {r},
            vulns {x} NOT NULL, fixed {s}, kev {n} NOT NULL DEFAULT 0, status {s} NOT NULL, ignored_ids {x},
            first_seen {r} NOT NULL, last_seen {r} NOT NULL, resolved_at {r}
        ){tail}""",
        "CREATE INDEX idx_vuln_findings_status ON vuln_findings (status)",
        f"CREATE TABLE vuln_cache (id {s} PRIMARY KEY, modified {s}, data {x} NOT NULL, fetched_at {r} NOT NULL){tail}",
    ]


def v25(dialect: str) -> list[str]:
    """Aktualizacje obrazów aplikacji: tryb per aplikacja (pusty — jak w ustawieniach) i znalezione aktualizacje."""
    t = _types(dialect)
    s, x, n, r, tail = t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"ALTER TABLE apps ADD COLUMN update_policy {s}",
        f"CREATE TABLE app_updates (app_id {n} PRIMARY KEY, items {x} NOT NULL, notified {s}, checked_at {r} NOT NULL){tail}",
    ]


def v26(dialect: str) -> list[str]:
    """„Ignoruj” dla aktualizacji obrazu: odcisk zignorowanej aktualizacji (nowszy build albo wersja pokazuje się znowu)."""
    return [f"ALTER TABLE app_updates ADD COLUMN ignored {_types(dialect)['str']}"]


def v27(dialect: str) -> list[str]:
    """Podatność, którą łata dopiero nowsza gałąź: obraz z poprawką znaleziony w rejestrze (np. php:8.2-apache)."""
    return [f"ALTER TABLE vuln_findings ADD COLUMN suggest {_types(dialect)['str']}"]


def v28(dialect: str) -> list[str]:
    """Przeglądarka baz: połączenia z MySQL/MariaDB (zewnętrzny serwer albo kontener na węźle), opcjonalnie przypięte do aplikacji."""
    t = _types(dialect)
    i, s, x, n, tail = t["id"], t["str"], t["text"], t["int"], t["tail"]
    ssl = "`ssl`" if dialect == "mysql" else "ssl"  # słowo zastrzeżone, jak `lines` w v10
    return [
        f"""CREATE TABLE db_connections (
            id {i}, name {s} NOT NULL, app_id {n}, node_id {n} NOT NULL, endpoint {s} NOT NULL DEFAULT 'local', container {s},
            host {s}, port {n}, username {s}, password {x}, dbname {s}, {ssl} {s} NOT NULL DEFAULT '', created_at {s}
        ){tail}""",
        "CREATE INDEX idx_db_connections_app ON db_connections (app_id)",
    ]


def v29(dialect: str) -> list[str]:
    """Podatności w kontenerach samej Deployry (panel, węzeł, bramka): naprawia je aktualizacja Deployry, nie „Napraw”."""
    return [f"ALTER TABLE vuln_findings ADD COLUMN owner {_types(dialect)['str']}"]


def v30(dialect: str) -> list[str]:
    """Bezpieczeństwo: wygasanie tokenów API i trwały licznik nieudanych logowań (restart panelu go nie kasuje)."""
    t = _types(dialect)
    i, s, r, tail = t["id"], t["str"], t["real"], t["tail"]
    return [
        f"ALTER TABLE api_tokens ADD COLUMN expires_at {r}",
        f"CREATE TABLE login_attempts (id {i}, akey {s} NOT NULL, at {r} NOT NULL){tail}",
        "CREATE INDEX idx_login_attempts_key ON login_attempts (akey, at)",
    ]


def v31(dialect: str) -> list[str]:
    """Lista dostępu 2.0: tryb logowania (brak / Deployra / okienko nginx), własne konta listy i sesje logowania
    Deployra po stronie serwera (do odwołania). Stare hasła Basic przenosi `access_accounts.migrate_legacy`."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"ALTER TABLE access_lists ADD COLUMN login_mode {s} NOT NULL DEFAULT 'none'",
        f"ALTER TABLE access_lists ADD COLUMN session_hours {n}",
        f"ALTER TABLE access_lists ADD COLUMN require_totp {n} NOT NULL DEFAULT 0",
        f"ALTER TABLE access_lists ADD COLUMN allow_panel {n} NOT NULL DEFAULT 1",  # konta panelu też mogą wchodzić
        "UPDATE access_lists SET login_mode = 'deployra' WHERE deployra_login = 1",
        "UPDATE access_lists SET login_mode = 'basic' WHERE login_mode = 'none' AND users IS NOT NULL AND users <> '[]' AND users <> ''",
        f"""CREATE TABLE access_accounts (
            id {i}, acl_id {n} NOT NULL, username {s} NOT NULL, name {s}, password_hash {x}, htpasswd {x},
            totp_secret {x}, totp_step {n}, enabled {n} NOT NULL DEFAULT 1, failed {n} NOT NULL DEFAULT 0, locked_until {r},
            last_login_at {r}, last_login_ip {s}, created_at {s}
        ){tail}""",
        "CREATE UNIQUE INDEX idx_access_accounts_user ON access_accounts (acl_id, username)",
        f"""CREATE TABLE forward_sessions (
            id {s} PRIMARY KEY, acl_id {n}, account_id {n}, user_id {n}, host {s} NOT NULL, created_at {r},
            expires_at {r} NOT NULL, last_seen {r}, ip {s}, user_agent {x}
        ){tail}""",
        "CREATE INDEX idx_forward_sessions_exp ON forward_sessions (expires_at)",
    ]


def v32(dialect: str) -> list[str]:
    """WebSSH do węzła (ustawienia z zaszyfrowanymi sekretami i zaufanym kluczem hosta) i świeże potwierdzenie
    tożsamości w sesji (hasło / 2FA przed ryzykownymi akcjami, np. powłoką na węźle)."""
    t = _types(dialect)
    return [f"ALTER TABLE nodes ADD COLUMN ssh {t['text']}", f"ALTER TABLE sessions ADD COLUMN reauth_at {t['real']}"]


def v33(dialect: str) -> list[str]:
    """2FA kont panelu (TOTP + kody zapasowe) i ostatnia aktywność sesji (lista „Aktywne sesje” w Moim koncie)."""
    t = _types(dialect)
    x, n, r = t["text"], t["int"], t["real"]
    return [
        f"ALTER TABLE users ADD COLUMN totp_secret {x}",
        f"ALTER TABLE users ADD COLUMN totp_step {n}",
        f"ALTER TABLE users ADD COLUMN backup_codes {x}",
        f"ALTER TABLE sessions ADD COLUMN last_seen {r}",
    ]


def v34(dialect: str) -> list[str]:
    """Dziennik zdarzeń (logowania, zmiany, WebSSH) — bez treści formularzy."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE audit_log (
            id {i}, at {r} NOT NULL, user_id {n}, user_email {s}, ip {s}, action {s} NOT NULL, target {s}, ok {n} NOT NULL DEFAULT 1,
            method {s}, path {x}, status {n}, details {x}
        ){tail}""",
        "CREATE INDEX idx_audit_at ON audit_log (at)",
        "CREATE INDEX idx_audit_user ON audit_log (user_id, action)",
    ]


def v35(dialect: str) -> list[str]:
    """Kopie wolumenów aplikacji: jeden harmonogram na aplikację (cron, retencja, czy zatrzymać aplikację na czas kopii)."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE volume_backups (
            id {i}, app_id {n} NOT NULL, cron {s} NOT NULL, retention {n} NOT NULL DEFAULT 7, stop_app {n} NOT NULL DEFAULT 0,
            enabled {n} NOT NULL DEFAULT 1, last_run_at {r}, last_status {s}, last_error {x}, last_size {n}, created_at {s}
        ){tail}""",
        "CREATE UNIQUE INDEX idx_volume_backups_app ON volume_backups (app_id)",
    ]


def v36(dialect: str) -> list[str]:
    """Certyfikaty: rozróżnienie certyfikatów testowych (Let's Encrypt Staging), samopodpisanych i wystawcy."""
    t = _types(dialect)
    return [
        f"ALTER TABLE certificates ADD COLUMN issuer {t['text']}",
        f"ALTER TABLE certificates ADD COLUMN staging {t['int']} NOT NULL DEFAULT 0",
        f"ALTER TABLE certificates ADD COLUMN self_signed {t['int']} NOT NULL DEFAULT 0",
    ]


def v37(dialect: str) -> list[str]:
    """Wejście węzła: jeden nginx na jednym porcie rozdziela ruch po domenie do kontenerów aplikacji (węzły bez wolnych portów)."""
    t = _types(dialect)
    return [f"ALTER TABLE nodes ADD COLUMN ingress_port {t['int']}", f"ALTER TABLE nodes ADD COLUMN ingress_secret {t['text']}"]


def v38(dialect: str) -> list[str]:
    """Serwer WireGuard dla klientów (zastępstwo wg-easy) na bramce: serwer, klienci, wygasanie, linki jednorazowe."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE wg_servers (
            id {i}, name {s} NOT NULL, gateway_id {n}, iface {s} NOT NULL, private_key {x} NOT NULL, public_key {s} NOT NULL,
            port {n} NOT NULL, public_port {n}, host {s}, ipv4_cidr {s} NOT NULL, ipv6_cidr {s}, mtu {n}, keepalive {n},
            default_dns {x}, default_allowed_ips {x}, nat {n} NOT NULL DEFAULT 1, status {s} NOT NULL DEFAULT 'draft',
            origin {x}, last_error {x}, created_at {s}
        ){tail}""",
        f"""CREATE TABLE wg_clients (
            id {i}, server_id {n} NOT NULL, name {s} NOT NULL, ipv4 {s} NOT NULL, ipv6 {s}, public_key {s} NOT NULL,
            private_key {x}, psk {x}, enabled {n} NOT NULL DEFAULT 1, expires_at {r}, client_dns {x}, client_allowed_ips {x},
            keepalive {n}, mtu {n}, link_token {s}, link_expires {r}, imported {n} NOT NULL DEFAULT 0, created_at {s}
        ){tail}""",
        "CREATE INDEX idx_wg_clients_server ON wg_clients (server_id)",
    ]


def v39(dialect: str) -> list[str]:
    """Podatności: obraz kontenera (naprawa compose i zwykłych kontenerów) i ślad po naprawie, która nic nie dała."""
    t = _types(dialect)
    return [f"ALTER TABLE vuln_findings ADD COLUMN image {t['str']}", f"ALTER TABLE vuln_findings ADD COLUMN attempted_version {t['str']}",
            f"ALTER TABLE vuln_findings ADD COLUMN attempted_at {t['real']}"]  # fmt: skip


def v40(dialect: str) -> list[str]:
    """Szybkie ustawienia aplikacji: podpięte pliki konfiguracji i przypięte klucze (bez wartości — te są tylko w pliku)."""
    t = _types(dialect)
    return [
        f"""CREATE TABLE app_config_files (
            id {t['id']}, app_id {t['int']} NOT NULL, container {t['str']}, path {t['text']} NOT NULL, pinned {t['text']},
            restart {t['int']} NOT NULL DEFAULT 0
        ){t['tail']}""",
        "CREATE INDEX idx_app_config_files_app ON app_config_files (app_id)",
    ]


def v41(dialect: str) -> list[str]:
    """Automatyczny podział RAM-u na węźle oraz konta, które mogą same postawić serwer (w granicach przydziału)."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"ALTER TABLE nodes ADD COLUMN ram_balance {n} NOT NULL DEFAULT 0",
        f"ALTER TABLE nodes ADD COLUMN ram_error {x}",
        f"ALTER TABLE apps ADD COLUMN ram_fixed {n} NOT NULL DEFAULT 0",
        f"ALTER TABLE apps ADD COLUMN ram_cap_mb {n}",
        f"ALTER TABLE apps ADD COLUMN owner_id {n}",
        f"ALTER TABLE apps ADD COLUMN play_address {s}",
        f"ALTER TABLE users ADD COLUMN quota {x}",
        f"""CREATE TABLE ram_limits (
            id {i}, node_id {n} NOT NULL, container {s} NOT NULL, peak {r}, since {r}, oom_at {s}, limit_mb {n}, changed_at {r},
            short {n} NOT NULL DEFAULT 0, seen {r}
        ){tail}""",
        "CREATE INDEX idx_ram_limits_node ON ram_limits (node_id)",
    ]


def v42(dialect: str) -> list[str]:
    """Archiwum zadań: zadania z błędem można schować z listy bez kasowania logu."""
    return [f"ALTER TABLE jobs ADD COLUMN archived {_types(dialect)['int']} NOT NULL DEFAULT 0"]


def v43(dialect: str) -> list[str]:
    """Klient WireGuarda: alert o zniknięciu. Termin 9999-12-31 z importu wg-easy to po prostu „nigdy”."""
    return [
        f"ALTER TABLE wg_clients ADD COLUMN watch {_types(dialect)['int']} NOT NULL DEFAULT 0",
        "UPDATE wg_clients SET expires_at = NULL WHERE expires_at >= 4102444800",
    ]


def v44(dialect: str) -> list[str]:
    """Porty, które dostawca otwiera na węźle (mikr.us i podobne), np. „20101, 30101-30110”. Puste = wszystkie otwarte."""
    return [f"ALTER TABLE nodes ADD COLUMN open_ports {_types(dialect)['text']}"]


def v45(dialect: str) -> list[str]:
    """Własna domena aplikacji konta na węzeł (DNS u dostawcy właściciela) i wynik ostatniego sprawdzenia."""
    k = _types(dialect)
    return [f"ALTER TABLE apps ADD COLUMN own_domain {k['str']}", f"ALTER TABLE apps ADD COLUMN dns_check {k['text']}"]


def v46(dialect: str) -> list[str]:
    """Motyw konta, właściciel połączenia z bazą, tokeny API do wybranych aplikacji, powiadomienia push i zapasowy węzeł aplikacji."""
    k = _types(dialect)
    i, s, x, n, r, tail = k["id"], k["str"], k["text"], k["int"], k["real"], k["tail"]
    return [
        f"ALTER TABLE users ADD COLUMN theme {s}",
        f"ALTER TABLE db_connections ADD COLUMN owner_id {n}",
        f"ALTER TABLE api_tokens ADD COLUMN scopes {s}",
        f"ALTER TABLE api_tokens ADD COLUMN app_ids {x}",
        f"""CREATE TABLE push_subscriptions (
            id {i}, user_id {n} NOT NULL, endpoint {x} NOT NULL, endpoint_hash {s} NOT NULL UNIQUE, p256dh {s} NOT NULL, auth {s} NOT NULL,
            user_agent {x}, created_at {s}, last_ok_at {r}, fails {n} NOT NULL DEFAULT 0
        ){tail}""",
        f"""CREATE TABLE app_standby (
            id {i}, app_id {n} NOT NULL UNIQUE, node_id {n} NOT NULL, home_node_id {n} NOT NULL, port {n}, state {s} NOT NULL DEFAULT 'new',
            error {x}, minutes {n} NOT NULL DEFAULT 3, sync_hours {n} NOT NULL DEFAULT 24, auto_back {n} NOT NULL DEFAULT 1,
            synced_at {r}, switched_at {r}, created_at {s}
        ){tail}""",
    ]


def v47(dialect: str) -> list[str]:
    """Usypianie aplikacji, ochrona i przerwa techniczna hosta, konta Git i podgląd pull requestów, rodzaj bazy i jedna baza dla kilku aplikacji,
    test kopii baz, sprzątanie dysku i limit dysku kont, transfer i opłaty węzłów."""
    k = _types(dialect)
    i, s, x, n, r, tail = k["id"], k["str"], k["text"], k["int"], k["real"], k["tail"]
    return [
        f"ALTER TABLE apps ADD COLUMN sleep {x}",  # {"mode": "", "on", "off"; "minutes": własny czas albo null}
        f"ALTER TABLE apps ADD COLUMN slept {x}",  # {"at": kiedy zasnęła, "mem": ile RAM-u zwolniła}
        f"ALTER TABLE apps ADD COLUMN last_visit_at {r}",
        f"ALTER TABLE sites ADD COLUMN guard {x}",  # SiteGuard: kraje i limit zapytań
        f"ALTER TABLE sites ADD COLUMN maintenance {x}",  # SiteMaintenance; NULL = strona działa normalnie
        f"""CREATE TABLE git_accounts (
            id {i}, name {s} NOT NULL, provider {s} NOT NULL, base_url {x} NOT NULL, token {x} NOT NULL, login {s}, created_at {s}
        ){tail}""",
        f"ALTER TABLE apps ADD COLUMN git {x}",  # automatyczne wdrażanie, opis pól w services/git_deploy.py
        f"ALTER TABLE apps ADD COLUMN preview_of {n}",  # podgląd pull requesta: id aplikacji głównej
        f"ALTER TABLE apps ADD COLUMN preview {x}",  # {number, title, branch, sha, url}
        f"ALTER TABLE db_connections ADD COLUMN engine {s} NOT NULL DEFAULT 'mysql'",
        f"ALTER TABLE db_backup_schedules ADD COLUMN verify {n} NOT NULL DEFAULT 0",  # próbne przywracanie raz w tygodniu
        f"ALTER TABLE db_backup_schedules ADD COLUMN test_at {r}",
        f"ALTER TABLE db_backup_schedules ADD COLUMN test_status {s}",  # ok, error, skipped
        f"ALTER TABLE db_backup_schedules ADD COLUMN test_message {x}",
        f"ALTER TABLE nodes ADD COLUMN cleanup {x}",  # {auto, threshold, days}; NULL = domyślne (services/disk_care.py)
        f"ALTER TABLE nodes ADD COLUMN cleanup_last {x}",  # {at, deep_at, freed, images, errors}
        f"ALTER TABLE apps ADD COLUMN disk_bytes {r}",  # INT w MySQL kończy się na 2 GB
        f"ALTER TABLE apps ADD COLUMN disk_at {r}",
        f"CREATE TABLE db_connection_apps (connection_id {n} NOT NULL, app_id {n} NOT NULL, PRIMARY KEY (connection_id, app_id)){tail}",
        "INSERT INTO db_connection_apps (connection_id, app_id) SELECT id, app_id FROM db_connections WHERE app_id IS NOT NULL",
        f"CREATE TABLE node_traffic (node_id {n} NOT NULL, day {s} NOT NULL, rx {r} NOT NULL DEFAULT 0, tx {r} NOT NULL DEFAULT 0, PRIMARY KEY (node_id, day)){tail}",
        f"ALTER TABLE nodes ADD COLUMN net_mark {x}",  # ostatni stan liczników sieci: {rx, tx, boot}
        f"ALTER TABLE nodes ADD COLUMN billing {x}",  # limit transferu, dzień rozliczenia, termin i koszt odnowienia
    ]


def v48(dialect: str) -> list[str]:
    """Hasło tymczasowe: konto musi ustawić własne przy najbliższym logowaniu."""
    return [f"ALTER TABLE users ADD COLUMN must_change_password {_types(dialect)['int']} NOT NULL DEFAULT 0"]


def v49(dialect: str) -> list[str]:
    """Pliki udostępniane linkiem; sam plik leży na węźle (`file_id`)."""
    k = _types(dialect)
    i, s, x, n, r, tail = k["id"], k["str"], k["text"], k["int"], k["real"], k["tail"]
    return [
        f"""CREATE TABLE file_links (
            id {i}, token {s} NOT NULL UNIQUE, name {x} NOT NULL, size {r} NOT NULL, uploaded {r} NOT NULL DEFAULT 0, node_id {n} NOT NULL,
            file_id {s} NOT NULL, domain {s}, new_domain {n} NOT NULL DEFAULT 0, password {x}, max_downloads {n}, downloads {n} NOT NULL DEFAULT 0,
            hours {n}, expires_at {r}, last_at {r}, ready {n} NOT NULL DEFAULT 0, closed {n} NOT NULL DEFAULT 0, user_id {n}, created_at {s}
        ){tail}""",
    ]


def v50(dialect: str) -> list[str]:
    """Port węzła tylko dla stron z sieci lokalnej za nim (gdy wspólne wejście węzła jest wyłączone)."""
    return [f"ALTER TABLE nodes ADD COLUMN relay_port {_types(dialect)['int']}"]


def v51(dialect: str) -> list[str]:
    """Wspólne hasło listy dostępu (scrypt): wejście na stronę bez konta."""
    return [f"ALTER TABLE access_lists ADD COLUMN passphrase {_types(dialect)['text']}"]


def v52(dialect: str) -> list[str]:
    """Lista dostępu: adresy bez zabezpieczeń i stałe klucze dla programów (w bazie sam skrót klucza)."""
    t = _types(dialect)
    s, x, n = t["str"], t["text"], t["int"]
    return [
        f"ALTER TABLE access_lists ADD COLUMN open_paths {x}",
        f"""CREATE TABLE access_keys (
            id {t["id"]}, acl_id {n} NOT NULL, name {s} NOT NULL, hint {s} NOT NULL, key_hash {s} NOT NULL, paths {x},
            last_used_at {t["real"]}, last_used_ip {s}, created_at {s}
        ){t["tail"]}""",
        "CREATE UNIQUE INDEX idx_access_keys_hash ON access_keys (key_hash)",
    ]


def v53(dialect: str) -> list[str]:
    """Logowanie kluczem dostępu (passkey) i zewnętrznym kontem, skrzynka panelu, aktywacja kont i 2FA na e-mail."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"ALTER TABLE users ADD COLUMN activation {s}",  # pending = czeka na kliknięcie linku z maila; NULL = konto działa
        f"ALTER TABLE users ADD COLUMN email_2fa {n} NOT NULL DEFAULT 0",
        f"ALTER TABLE users ADD COLUMN email_self {n} NOT NULL DEFAULT 0",  # adres wpisany przez samą osobę i niepotwierdzony
        f"""CREATE TABLE passkeys (
            id {i}, user_id {n} NOT NULL, name {s} NOT NULL, rp_id {s} NOT NULL, cred_hash {s} NOT NULL, credential_id {x} NOT NULL,
            public_key {x} NOT NULL, sign_count {r} NOT NULL DEFAULT 0, created_at {s}, last_used_at {r}
        ){tail}""",
        "CREATE UNIQUE INDEX idx_passkeys_cred ON passkeys (cred_hash)",
        f"""CREATE TABLE sso_providers (
            id {i}, kind {s} NOT NULL, name {s} NOT NULL, client_id {x} NOT NULL, client_secret {x} NOT NULL, issuer {x},
            allow_panel {n} NOT NULL DEFAULT 1, match_email {n} NOT NULL DEFAULT 0, trust_email {n} NOT NULL DEFAULT 0,
            enabled {n} NOT NULL DEFAULT 1, created_at {s}
        ){tail}""",
        f"""CREATE TABLE sso_identities (
            id {i}, provider_id {n} NOT NULL, subject {s} NOT NULL, user_id {n} NOT NULL, label {s}, created_at {s}, last_used_at {r}
        ){tail}""",
        "CREATE UNIQUE INDEX idx_sso_identities_subject ON sso_identities (provider_id, subject)",
        f"ALTER TABLE access_lists ADD COLUMN sso {x}",  # {"providers": [id], "allow": ["jan@example.com", "@example.com"]}
        f"ALTER TABLE forward_sessions ADD COLUMN sso_provider {n}",
        f"ALTER TABLE forward_sessions ADD COLUMN sso_email {s}",
        f"""CREATE TABLE email_codes (
            id {i}, user_id {n} NOT NULL, kind {s} NOT NULL, code_hash {s} NOT NULL, email {s} NOT NULL, tries {n} NOT NULL DEFAULT 0,
            created_at {r} NOT NULL, expires_at {r} NOT NULL
        ){tail}""",
        "CREATE INDEX idx_email_codes_user ON email_codes (user_id, kind)",
        f"""CREATE TABLE mail_log (
            id {i}, message_id {s} NOT NULL, kind {s} NOT NULL, recipient {s} NOT NULL, subject {x}, status {s} NOT NULL, error {x}, created_at {r} NOT NULL
        ){tail}""",
        "CREATE INDEX idx_mail_log_message ON mail_log (message_id)",
    ]


def v54(dialect: str) -> list[str]:
    """Historia wersji aplikacji, stacki z Gita, aktualizacje i kopie zwykłych stacków, próby odtworzenia kopii."""
    t = _types(dialect)
    i, s, x, n, r, tail = t["id"], t["str"], t["text"], t["int"], t["real"], t["tail"]
    return [
        f"""CREATE TABLE app_versions (
            id {i}, app_id {n} NOT NULL, spec {x} NOT NULL, artifact {x}, subject {s}, job_id {s}, created_at {r} NOT NULL, deployed_at {r} NOT NULL
        ){tail}""",
        "CREATE INDEX idx_app_versions_app ON app_versions (app_id, deployed_at)",
        # to, czego węzeł nie wie o stacku: skąd są pliki, kiedy aktualizować; wiersz powstaje przy pierwszym takim ustawieniu
        f"""CREATE TABLE stacks (
            id {i}, node_id {n} NOT NULL, ep {s} NOT NULL, name {s} NOT NULL, git {x}, git_secret {x}, webhook_secret {x}, strict {n} NOT NULL DEFAULT 1,
            update_policy {s}, items {x}, checked_at {r}, notified {s}, ignored {s}, last_job {s}, last_error {x}, created_at {s}
        ){tail}""",
        "CREATE UNIQUE INDEX idx_stacks_name ON stacks (node_id, ep, name)",
        f"ALTER TABLE volume_backups ADD COLUMN folders {x}",  # stack: foldery hosta brane do kopii; `app_id` stacka to -stacks.id
        f"ALTER TABLE volume_backups ADD COLUMN verify {n} NOT NULL DEFAULT 1",
        f"ALTER TABLE volume_backups ADD COLUMN test_at {r}",
        f"ALTER TABLE volume_backups ADD COLUMN test_status {s}",
        f"ALTER TABLE volume_backups ADD COLUMN test_message {x}",
    ]


def v55(dialect: str) -> list[str]:
    """Projekty (grupy aplikacji, stacków i baz z dostępem dla kont), godziny pracy aplikacji i budowanie obrazu na innym węźle."""
    t = _types(dialect)
    i, s, x, n, tail = t["id"], t["str"], t["text"], t["int"], t["tail"]
    return [
        f"CREATE TABLE projects (id {i}, name {s} NOT NULL, color {s} NOT NULL, note {x}, created_at {s}){tail}",
        # rzecz należy najwyżej do jednego projektu; `item_id` to apps.id, stacks.id albo db_connections.id
        f"CREATE TABLE project_items (kind VARCHAR(16) NOT NULL, item_id {n} NOT NULL, project_id {n} NOT NULL, PRIMARY KEY (kind, item_id)){tail}",
        "CREATE INDEX idx_project_items_project ON project_items (project_id)",
        f"CREATE TABLE project_members (project_id {n} NOT NULL, user_id {n} NOT NULL, perms {s} NOT NULL DEFAULT '', PRIMARY KEY (project_id, user_id)){tail}",
        f"ALTER TABLE grants ADD COLUMN project_id {n}",  # przypisanie, które wynika z projektu; NULL = nadane osobno
        f"ALTER TABLE api_tokens ADD COLUMN project_id {n}",  # token do jednego projektu, także do aplikacji dodanych później
        f"ALTER TABLE apps ADD COLUMN work_hours {x}",  # {"on": true, "zone": "Europe/Warsaw", "windows": [{"days": [0-6], "from": "14:00", "to": "23:00"}]}
        f"ALTER TABLE apps ADD COLUMN hours_state {s}",  # on/off ustawione ostatnio przez harmonogram
        f"ALTER TABLE apps ADD COLUMN build_on {s}",  # NULL = jak w ustawieniach węzła, here = na miejscu, numer = tamten węzeł
        f"ALTER TABLE apps ADD COLUMN built_on {n}",  # węzeł, na którym leżą obrazy z budowania; posprzątać przy zmianie
        f"ALTER TABLE nodes ADD COLUMN build_node_id {n}",  # gdzie budować obrazy aplikacji tego węzła
    ]


MIGRATIONS: list[tuple[int, Callable[[str], list[str]]]] = [
    (1, v1), (2, v2), (3, v3), (4, v4), (5, v5), (6, v6), (7, v7), (8, v8), (9, v9), (10, v10), (11, v11), (12, v12), (13, v13),
    (14, v14), (15, v15), (16, v16), (17, v17), (18, v18), (19, v19), (20, v20), (21, v21), (22, v22), (23, v23), (24, v24), (25, v25), (26, v26), (27, v27), (28, v28),
    (29, v29), (30, v30), (31, v31), (32, v32), (33, v33), (34, v34), (35, v35), (36, v36), (37, v37), (38, v38), (39, v39), (40, v40), (41, v41), (42, v42), (43, v43), (44, v44), (45, v45), (46, v46),
    (47, v47), (48, v48), (49, v49), (50, v50), (51, v51), (52, v52), (53, v53), (54, v54), (55, v55),
]
