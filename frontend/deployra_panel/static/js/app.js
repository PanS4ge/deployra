/* Deployra — spoiwo UI: toasty, potwierdzenia, logi na żywo, kopiowanie. */
(function () {
  "use strict";

  // ---------- Toasty ----------
  document.addEventListener("alpine:init", () => {
    Alpine.store("toasts", {
      items: [],
      push(message, level = "ok") {
        const id = Date.now() + Math.random();
        this.items.push({ id, message, level });
        setTimeout(() => this.remove(id), level === "err" ? 9000 : 4500);
      },
      remove(id) { this.items = this.items.filter((t) => t.id !== id); },
    });

    // szybkie szukanie: strzałki wybierają, Enter otwiera
    Alpine.data("palette", () => ({
      open: false, active: 0,
      items() { return [...this.$root.querySelectorAll(".palette-item")]; },
      paint() { this.items().forEach((el, i) => { el.classList.toggle("on", i === this.active); if (i === this.active) el.scrollIntoView({ block: "nearest" }); }); },
      show() {
        this.open = true; this.active = 0;
        this.$root.style.removeProperty("display");  // x-show pokazuje dopiero w następnej klatce, a pisać można od razu
        this.$refs.q.focus(); this.$refs.q.select();
        htmx.trigger(this.$refs.q, "palette-open");
      },
      hotkey(e) {
        if (e.target.closest && e.target.closest(".xterm")) return;  // w terminalu Ctrl+K kasuje resztę linii
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); this.open ? this.open = false : this.show(); return; }
        if (e.key === "Escape") { this.open = false; return; }
        const typing = e.target.closest && e.target.closest("input, textarea, select, [contenteditable]");
        if (e.key === "/" && !typing && !this.open && !e.ctrlKey && !e.metaKey && !e.altKey) { e.preventDefault(); this.show(); }
      },
      move(step) { const n = this.items().length; if (n) { this.active = (this.active + step + n) % n; this.paint(); } },
      go() { const el = this.items()[this.active]; if (el) el.click(); },
    }));

    Alpine.store("confirm", {
      open: false, title: "", text: "", danger: false, math: null, answers: [], resolve: null,
      ask({ title, text, danger = false, math = false }) {
        this.title = title; this.text = text; this.danger = danger; this.math = null; this.answers = [];
        if (math) {
          const a = 20 + Math.floor(Math.random() * 21), b = 20 + Math.floor(Math.random() * 21);
          const op = Math.random() < 0.5 ? "+" : "-";
          const result = op === "+" ? a + b : a - b;
          const set = new Set([result]);
          while (set.size < 6) set.add(result + Math.floor(Math.random() * 31) - 15);
          this.math = { question: `${a} ${op} ${b} = ?`, result };
          this.answers = [...set].sort(() => Math.random() - 0.5);
        }
        this.open = true;
        return new Promise((resolve) => { this.resolve = resolve; });
      },
      answer(ok) { this.open = false; if (this.resolve) this.resolve(ok); this.resolve = null; },
    });
  });

  // Upuszczone pliki razem z zawartością folderów → [[File, ścieżka względna]] (serwer odtwarza podfoldery z nazwy).
  // Wpisy trzeba wziąć od razu w zdarzeniu `drop` — po pierwszym `await` przeglądarka czyści DataTransfer.
  function droppedFiles(dt) {
    const entries = [...(dt.items || [])].filter((i) => i.kind === "file").map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
    const plain = [...(dt.files || [])];
    return (async () => {
      if (!entries.length) return plain.map((f) => [f, f.name]);
      const out = [];
      const walk = async (entry, prefix) => {
        if (entry.isFile) {
          out.push([await new Promise((ok, fail) => entry.file(ok, fail)), prefix + entry.name]);
        } else if (entry.isDirectory) {
          const reader = entry.createReader();
          for (;;) {  // readEntries oddaje katalog porcjami (po ~100 wpisów)
            const batch = await new Promise((ok, fail) => reader.readEntries(ok, fail));
            if (!batch.length) break;
            for (const child of batch) await walk(child, prefix + entry.name + "/");
          }
        }
      };
      for (const entry of entries) await walk(entry, "");
      return out;
    })();
  }

  // Odpowiedź akcji panelu wysłanej poza HTMX: toast z HX-Trigger, przejście z HX-Redirect, przeładowanie z HX-Refresh
  function followHtmx(xhr) {
    const trigger = xhr.getResponseHeader("HX-Trigger");
    if (trigger) {
      try { const ev = JSON.parse(trigger).toast; if (ev) window.toast(ev.message, ev.level); } catch (_) { /* inny format */ }
    }
    const target = xhr.getResponseHeader("HX-Redirect");
    if (target) { location.href = target; return; }
    if (xhr.getResponseHeader("HX-Refresh")) { location.reload(); return; }
    if (xhr.status >= 400 && !trigger) window.toast((I18N.error_status || "Error {status}").replace("{status}", xhr.status), "err");
  }

  window.followHtmx = followHtmx;

  // ---------- Menedżer plików kontenera (edytor w modalu, drag&drop) ----------
  document.addEventListener("alpine:init", () => {
    Alpine.data("containerFiles", (urls) => {
      const q = (path) => new URLSearchParams(urls.ep === "local" ? {path} : {path, ep: urls.ep}).toString();
      return {
        showEditor: false, showUpload: false, uploadFolder: false, showMkdir: false, loading: false, saving: false,
        filePath: "", fileContent: "", isBinary: false, isTruncated: false, fileSize: 0,
        dragging: false, uploading: false, progress: 0, showRename: false, renamePath: "", renameName: "",
        browser() { return document.getElementById("files-browser"); },
        askRename(path, name) {
          Object.assign(this, {renamePath: path, renameName: name, showRename: true});
          setTimeout(() => {  // po pokazaniu okna; zaznaczona sama nazwa, bez rozszerzenia (jak w menedżerach plików)
            const input = document.getElementById("rename-input");  // $refs nie sięga z tabeli podmienianej przez HTMX
            if (!input) return;
            const dot = name.lastIndexOf(".");
            input.focus();
            input.setSelectionRange(0, dot > 0 ? dot : name.length);
          }, 50);
        },
        // drag&drop: tylko z prawem zapisu (bez niego szablon nie podaje adresu `upload`)
        dragOver(e) {
          if (!urls.upload || this.uploading || ![...(e.dataTransfer?.types || [])].includes("Files")) return;
          e.preventDefault();
          e.dataTransfer.dropEffect = "copy";
          this.dragging = true;
        },
        dragLeave(e) { if (!this.$root.contains(e.relatedTarget)) this.dragging = false; },
        async drop(e) {
          if (!urls.upload || this.uploading || !this.dragging) return;
          e.preventDefault();
          this.dragging = false;
          const files = await droppedFiles(e.dataTransfer);
          if (!files.length) return;
          const form = new FormData();
          form.append("dir_path", this.currentPath());
          for (const [file, path] of files) form.append("files", file, path);
          Object.assign(this, {uploading: true, progress: 0});
          const xhr = new XMLHttpRequest();
          xhr.open("POST", urls.upload);
          xhr.setRequestHeader("X-CSRF-Token", document.querySelector("meta[name=csrf-token]").content);
          xhr.setRequestHeader("HX-Request", "true");
          xhr.upload.onprogress = (ev) => { if (ev.lengthComputable) this.progress = Math.round((ev.loaded / ev.total) * 100); };
          xhr.onload = () => { this.uploading = false; followHtmx(xhr); };
          xhr.onerror = () => { this.uploading = false; window.toast(I18N.offline, "err"); };
          xhr.send(form);
        },
        currentPath() { return new URL(this.browser().dataset.url, location.origin).searchParams.get("path") || "/"; },
        downloadUrl() { return `${urls.download}?${q(this.filePath)}`; },
        sizeText() { const s = this.fileSize; return s > 1048576 ? (s / 1048576).toFixed(2) + " MB" : s > 1024 ? (s / 1024).toFixed(1) + " KB" : s + " B"; },
        async openFile(path) {
          Object.assign(this, {filePath: path, showEditor: true, loading: true, fileContent: ""});
          try {
            const res = await fetch(`${urls.read}?${q(path)}`);
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || res.status);
            Object.assign(this, {fileContent: data.content || "", isBinary: !!data.is_binary, isTruncated: !!data.truncated, fileSize: data.size || 0});
          } catch (err) {
            window.toast(String(err.message || err), "err");
            this.showEditor = false;
          } finally {
            this.loading = false;
          }
        },
        async saveFile() {
          this.saving = true;
          try {
            const res = await fetch(urls.write, {method: "POST", body: new URLSearchParams({path: this.filePath, content: this.fileContent}),
              headers: {"X-CSRF-Token": document.querySelector("meta[name=csrf-token]").content}});
            if (!res.ok) throw new Error(res.status);
            window.toast(I18N.saved || "OK", "ok");
            this.showEditor = false;
            htmx.ajax("GET", this.browser().dataset.url, {target: "#files-browser"});
          } catch (err) {
            window.toast(String(err.message || err), "err");
          } finally {
            this.saving = false;
          }
        },
      };
    });
  });

  // ---------- Źródło „Git” w kreatorze i ustawieniach aplikacji ----------
  document.addEventListener("alpine:init", () => {
    const gitRepo = (o) => ({  // konto, lista repozytoriów, adres i gałąź; po wyborze woła `inspect()`
      account: String(o.account ?? ""), url: o.url, branch: o.branch, repos: [], branches: [], q: "", open: false, loading: false, busy: false, note: "", bad: false,
      async loadRepos(q) {
        if (!this.account) { this.repos = []; return; }
        this.loading = true;
        const res = await fetch(`/git/repos?${new URLSearchParams({account: this.account, q})}`).catch(() => null);
        const data = res ? await res.json().catch(() => null) : null;
        this.loading = false;
        this.repos = Array.isArray(data) ? data : [];
        if (!Array.isArray(data)) window.toast(data?.error || I18N.offline, "err");
      },
      choose(repo) {
        Object.assign(this, {url: repo.url, branch: repo.branch, q: repo.name, open: false});
        this.inspect();
      },
      async ask(address, more) {  // wysyła repozytorium do sprawdzenia; null, gdy się nie udało (powód jest pod polem)
        const field = (name) => this.$root.closest("form").querySelector(`[name="${name}"]`)?.value || "";
        const body = new URLSearchParams({git_url: this.url, git_branch: this.branch, git_account: this.account, git_token: field("git_token"), git_ssh_key: field("git_ssh_key"), ...more});
        Object.assign(this, {busy: true, note: "", bad: false});
        const res = await fetch(address, {method: "POST", body, headers: {"X-CSRF-Token": document.querySelector("meta[name=csrf-token]").content}}).catch(() => null);
        const data = res ? await res.json().catch(() => null) : null;
        this.busy = false;
        if (!res?.ok || !data) { Object.assign(this, {bad: true, note: data?.error || I18N.offline}); return null; }
        Object.assign(this, {branch: data.branch, branches: data.branches});
        return data;
      },
    });
    Alpine.data("stackGit", (o) => ({
      ...gitRepo(o), kind: "git", path: o.path, files: [], host: [],
      init() { if (o.like) this.inspect(); },
      async inspect() {
        const data = await this.ask(`/nodes/${o.node}/stacks/git/files?ep=${o.ep}`, {like: o.like});
        if (!data) return;
        this.files = data.files;
        const found = data.files.find((f) => f.path === this.path) || (data.files.length === 1 && !o.like ? data.files[0] : null);
        if (found) this.pick(found);
        else Object.assign(this, {path: "", host: [], bad: !data.files.length || !!o.like, note: data.files.length ? I18N.stack_pick : I18N.stack_no_files});
      },
      pick(file) {
        Object.assign(this, {path: file.path, host: file.host || []});
        const form = this.$root, env = form.querySelector("#stack-env"), box = form.querySelector("#stack-compose");
        if (!o.like && (!env.value.trim() || env.dataset.example === env.value)) { env.value = file.example; env.dataset.example = file.example; }  // własnych zmiennych nie ruszamy
        box.value = file.compose;
        box.dispatchEvent(new Event("input", { bubbles: true }));
      },
    }));
    Alpine.data("gitSource", (o) => ({
      ...gitRepo(o), appId: o.app || "", dir: o.dir, sdir: o.sdir, rt: o.runtime, gentry: o.entry, gstart: o.start, ginstall: o.install,
      useRuntime(id) {
        const info = this.rts[id] || {};
        Object.assign(this, {rt: id, gentry: "", gstart: "", ginstall: "", cport: info.port || ""});
        if ("mem" in this) this.mem = info.memory || this.mem;
      },
      async inspect() {
        const node = this.$root.closest("form").querySelector('[name="node_id"]')?.value || "";
        const data = await this.ask("/git/inspect", {build_context: this.dir || ".", app_id: this.appId, node_id: node});
        if (!data) return;
        const found = data.found;
        if (!found) { this.note = I18N.git_unknown; return; }
        this.gmode = found.mode;
        if (found.mode === "runtime") {
          this.useRuntime(found.runtime);
          Object.assign(this, {gentry: found.entry || "", gstart: found.start_command || "", ginstall: found.install_command || "", cport: found.port || ""});
        } else if (found.mode === "static") { this.sdir = found.static_dir; } else if (found.port) { this.cport = found.port; }
        const what = found.mode === "runtime" ? this.rts[found.runtime].name : found.mode === "static" ? I18N.git_static : "Dockerfile";
        this.note = I18N.git_found.replace("{what}", what).replace("{file}", found.found);
      },
    }));
  });

  // ---------- Lista wyboru w stylu Deployry (makro `pick`) ----------
  document.addEventListener("alpine:init", () => {
    Alpine.data("pick", (initial) => ({
      open: false,
      value: String(initial ?? ""),
      options() { return [...this.$root.querySelectorAll(".pick-opt")]; },
      label() {
        const found = this.options().find((o) => o.dataset.value === this.value);
        return found ? found.dataset.label : this.value;
      },
      choose(el) {
        this.value = el.dataset.value;
        this.open = false;
        this.$nextTick(() => this.$root.querySelector("input[type=hidden]").dispatchEvent(new Event("change", { bubbles: true })));
      },
      move(step) {
        const opts = this.options();
        const index = Math.max(0, Math.min(opts.length - 1, opts.findIndex((o) => o.dataset.value === this.value) + step));
        if (opts[index]) this.value = opts[index].dataset.value;
      },
    }));
  });

  // ---------- Stacki: zakładki strony stacka i pole .env w formularzu ----------
  document.addEventListener("alpine:init", () => {
    Alpine.data("stackPage", () => ({
      tab: "services",
      picked: [],  // usługi zaznaczone w logach; pusto = wszystkie
      init() {
        const wanted = location.hash.slice(1);
        if (this.$root.querySelector(`.tabs a[href="#${CSS.escape(wanted)}"]`)) this.$nextTick(() => this.go(wanted));
      },
      go(tab) {
        this.tab = tab;
        history.replaceState(history.state, "", "#" + tab);
        this.$nextTick(() => htmx.trigger(document.body, "stack-" + tab));  // logi i historia wczytują się dopiero po otwarciu
      },
      logsOf(service) {
        this.picked = [service];
        this.go("logs");
      },
    }));
    const randomText = (length) => {
      const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
      let out = "";
      while (out.length < length) {
        for (const byte of crypto.getRandomValues(new Uint8Array(64))) {
          if (byte < 248 && out.length < length) out += chars[byte % 62];  // 248 = 4 × 62: każdy znak równie częsty
        }
      }
      return out;
    };
    Alpine.data("stackFile", () => ({
      fill(names, random) {  // dopisuje zmienne do .env; hasła od razu losowe
        const box = this.$root.querySelector("[name=env]");
        const lines = box.value.split("\n");
        while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
        for (const name of names.split(" ")) {
          const line = `${name}=${random ? randomText(28) : ""}`;
          const at = lines.findIndex((l) => l.trim().startsWith(name + "="));
          if (at >= 0) lines[at] = line; else lines.push(line);
        }
        box.value = lines.join("\n") + (random ? "\n" : "");
        box.dispatchEvent(new Event("input", { bubbles: true }));
        if (!random) { box.focus(); box.setSelectionRange(box.value.length, box.value.length); }
      },
    }));
  });

  // ---------- Lista aplikacji: wyszukiwarka, filtr stanu, sortowanie (kolejność przez CSS `order`) ----------
  document.addEventListener("alpine:init", () => {
    Alpine.data("appList", (items) => {
      const load = (key, fallback) => { try { return localStorage.getItem(key) ?? fallback; } catch (_) { return fallback; } };
      const save = (key, value) => { try { localStorage.setItem(key, value); } catch (_) { /* tryb prywatny */ } };
      const STOPPED = ["stopped", "exited", "paused", "created"];
      const RANK = { error: 0, deploying: 1, pending: 1, stopped: 2, paused: 2, running: 3 };
      const byName = (a, b) => a.name.localeCompare(b.name);
      const desc = (key) => (a, b) => (b[key] - a[key]) || byName(a, b);  // brak danych (-1) na końcu
      const SORTS = {
        name: byName,
        status: (a, b) => ((RANK[a.status] ?? 2) - (RANK[b.status] ?? 2)) || byName(a, b),
        node: (a, b) => a.node.localeCompare(b.node) || byName(a, b),
        cpu: desc("cpu"),
        mem: desc("mem"),
        uptime: (a, b) => ((a.uptime < 0) - (b.uptime < 0)) || (a.uptime - b.uptime) || byName(a, b),  // najsłabsze najpierw
      };
      // kontenery spoza aplikacji (wszystkie węzły): ładowane przy pierwszym włączeniu przełącznika
      const OTHER_STATE = { running: ["running"], stopped: STOPPED, error: ["dead", "restarting"], sleeping: [] };
      return {
        q: "", status: load("apps.status", ""), sort: load("apps.sort", "name"), project: "", ranks: {}, matches: {},
        others: load("apps.others", "") === "1", othersLoaded: false,
        init() {
          this.$watch("sort", (v) => { save("apps.sort", v); this.recompute(); });
          this.$watch("status", (v) => { save("apps.status", v); this.recompute(); });
          this.$watch("q", () => this.recompute());
          const kept = load("apps.project", "");  // projekt mógł zniknąć albo stracić ostatnią aplikację
          this.project = items.some((it) => String(it.project) === kept) ? kept : "";
          this.$watch("project", (v) => { save("apps.project", v); this.recompute(); });
          this.recompute();
          if (this.others) this.$nextTick(() => this.loadOthers());
        },
        toggleOthers() {
          this.others = !this.others;
          save("apps.others", this.others ? "1" : "");
          if (this.others) this.loadOthers();
        },
        loadOthers() {
          if (this.othersLoaded) return;
          this.othersLoaded = true;
          htmx.ajax("GET", "/apps/containers", { target: "#other-containers-slot", swap: "innerHTML" });
        },
        otherVisible(el) {
          const words = this.q.toLowerCase().split(/\s+/).filter(Boolean);
          const okStatus = !this.status || (OTHER_STATE[this.status] || []).includes(el.dataset.state);
          return okStatus && words.every((w) => (el.dataset.text || "").includes(w));
        },
        recompute() {
          const words = this.q.toLowerCase().split(/\s+/).filter(Boolean);
          const matches = {};
          for (const it of items) {
            const okStatus = !this.status || (this.status === "stopped" ? STOPPED.includes(it.status) : it.status === this.status);
            matches[it.id] = okStatus && (!this.project || String(it.project) === this.project) && words.every((w) => it.text.includes(w));
          }
          const ranks = {};
          [...items].sort(SORTS[this.sort] || byName).forEach((it, i) => { ranks[it.id] = i; });
          this.matches = matches;
          this.ranks = ranks;
        },
        visible(id) { return this.matches[id] !== false; },
        order(id) { return this.ranks[id] || 0; },
        get shown() { return Object.values(this.matches).some(Boolean); },
      };
    });
  });

  window.toast = (message, level = "ok") => {
    if (window.Alpine) Alpine.store("toasts").push(message, level);
  };

  document.body.addEventListener("toast", (e) => toast(e.detail.message, e.detail.level));

  // Komunikat po przeładowaniu strony (ciasteczko dpl_flash)
  document.addEventListener("alpine:initialized", () => {
    const match = document.cookie.match(/(?:^|; )dpl_flash=([^;]*)/);
    if (!match) return;
    document.cookie = "dpl_flash=; Max-Age=0; path=/";
    try {
      const data = JSON.parse(decodeURIComponent(match[1].replace(/^"|"$/g, "")));
      toast(data.m, data.l || "ok");
    } catch (_) { /* ignorujemy uszkodzone ciasteczko */ }
  });

  // ---------- HTMX ----------
  document.addEventListener("htmx:configRequest", (e) => {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta) e.detail.headers["X-CSRF-Token"] = meta.content;
  });

  // ---------- Token CSRF: karta sprzed ponownego logowania (w innej karcie) sama bierze nowy ----------
  let tokenCheck = null, lastCheck = 0;
  function refreshToken() {
    if (tokenCheck) return tokenCheck;
    lastCheck = Date.now();
    tokenCheck = fetch("/session/token", {credentials: "same-origin", cache: "no-store"})
      .then((res) => (res.status === 401 ? {user: null} : res.json()))
      .then((data) => {
        const meta = document.querySelector('meta[name="csrf-token"]');
        const who = document.querySelector('meta[name="session-user"]');
        if (!data.user) { location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search); return "gone"; }
        if (who && who.content && String(data.user) !== who.content) {  // w innej karcie zalogowano się na inne konto
          toast((I18N.session_switched || "{name}").replace("{name}", data.name), "warn");
          setTimeout(() => location.reload(), 1500);
          return "switched";
        }
        if (meta) meta.content = data.csrf;
        return "fresh";
      })
      .catch(() => "error")
      .finally(() => { setTimeout(() => { tokenCheck = null; }, 0); });
    return tokenCheck;
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && Date.now() - lastCheck > 30000) refreshToken();
  });

  document.addEventListener("htmx:responseError", (e) => {
    const xhr = e.detail.xhr;
    if (xhr.getResponseHeader("X-CSRF-Failed")) {  // nieaktualny token: nowy i jedno ponowienie, bez czerwonego komunikatu
      const elt = e.detail.elt, cfg = e.detail.requestConfig || {};
      if (elt && elt.dataset.csrfRetried) { delete elt.dataset.csrfRetried; return; }
      refreshToken().then((state) => {
        if (state !== "fresh" || !elt || !cfg.verb) return;
        elt.dataset.csrfRetried = "1";
        htmx.ajax(cfg.verb.toUpperCase(), cfg.path, {source: elt, values: cfg.parameters instanceof FormData ? undefined : cfg.parameters})
          .finally(() => { delete elt.dataset.csrfRetried; });
      });
      return;
    }
    if (xhr.getResponseHeader("HX-Trigger")) return; // serwer sam wysłał toast
    let message = (I18N.error_status || "Error {status}").replace("{status}", xhr.status);
    try {
      const data = JSON.parse(xhr.responseText);
      if (data.detail) message = typeof data.detail === "string" ? data.detail : data.detail.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("\n");
    } catch (_) {
      if (xhr.responseText && xhr.responseText.length < 300) message = xhr.responseText;
    }
    toast(message, "err");
  });

  document.addEventListener("htmx:sendError", () => toast(I18N.offline, "err"));

  // Ładniejsze potwierdzenia zamiast window.confirm
  document.addEventListener("htmx:confirm", (e) => {
    const elt = e.detail.elt;
    const question = elt.getAttribute("hx-confirm");
    if (!question) return;
    e.preventDefault();
    Alpine.store("confirm")
      .ask({
        title: elt.dataset.confirmTitle || I18N.confirm_title,
        text: question,
        danger: elt.hasAttribute("data-danger"),
        math: elt.hasAttribute("data-math"),
      })
      .then((ok) => { if (ok) e.detail.issueRequest(true); });
  });

  // ---------- Logi na żywo ----------
  const MAX_LINES = 3000;
  const follow = new WeakMap();
  document.addEventListener("htmx:sseBeforeMessage", (e) => {
    const box = e.detail.elt.closest(".log") || e.detail.elt;
    if (box.classList.contains("log")) follow.set(box, box.scrollHeight - box.scrollTop - box.clientHeight < 60);
  });
  // dopisywanie linii przez hx-swap-oob (konsola Minecrafta): ten sam limit i przewijanie co przy SSE
  document.addEventListener("htmx:oobBeforeSwap", (e) => {
    const box = e.detail.target;
    if (box && box.classList.contains("log")) follow.set(box, box.scrollHeight - box.scrollTop - box.clientHeight < 60);
  });
  document.addEventListener("htmx:oobAfterSwap", (e) => {
    const box = e.detail.target;
    if (!box || !box.classList.contains("log")) return;
    while (box.childElementCount > MAX_LINES) box.firstElementChild.remove();
    if (follow.get(box) !== false) box.scrollTop = box.scrollHeight;
  });
  // logi odświeżane w całości (strona stacka): zostają tam, gdzie ktoś je przewinął
  document.addEventListener("htmx:beforeSwap", (e) => {
    const box = e.detail.target;
    if (box?.matches?.(".log[data-tail]")) follow.set(box, box.scrollHeight - box.scrollTop - box.clientHeight < 60);
  });
  document.addEventListener("htmx:afterSwap", (e) => {
    const box = e.detail.target;
    if (box?.matches?.(".log[data-tail]") && follow.get(box) !== false) box.scrollTop = box.scrollHeight;
  });
  // Menu ustawień na telefonie to poziomy pasek — aktywna pozycja ma być widoczna
  const centerSettingsNav = () => {
    const nav = document.querySelector(".settings-nav");
    const active = nav && nav.querySelector("a.active");
    if (active && nav.scrollWidth > nav.clientWidth) nav.scrollLeft = active.offsetLeft - (nav.clientWidth - active.offsetWidth) / 2;
  };
  document.addEventListener("DOMContentLoaded", centerSettingsNav);
  document.addEventListener("htmx:load", centerSettingsNav);

  document.addEventListener("htmx:sseMessage", (e) => {
    const reload = e.detail.elt.closest("[data-reload]");  // koniec zadania → strona z wynikami (np. skan podatności)
    if (reload) {
      setTimeout(() => { window.location.href = reload.dataset.reload; }, 800);
      return;
    }
    const box = e.detail.elt.closest(".log") || e.detail.elt;
    if (!box.classList.contains("log")) return;
    while (box.childElementCount > MAX_LINES) box.firstElementChild.remove();
    if (follow.get(box) !== false) box.scrollTop = box.scrollHeight;
  });

  // ---------- Edycja wartości w bazie: Enter zapisuje, Shift + Enter (a na telefonie sam Enter) to nowa linia ----------
  window.enterSaves = (e) => {
    if (e.shiftKey || e.isComposing || window.matchMedia("(pointer: coarse)").matches) return;
    e.preventDefault();
    e.target.form.requestSubmit();
  };
  document.addEventListener("htmx:afterRequest", (e) => {  // usunięty wiersz znika bez odświeżania strony, więc licznik poprawiamy tutaj
    const count = document.getElementById("db-count");
    if (!count || !e.detail.successful || !e.detail.requestConfig?.path.endsWith("/row/delete")) return;
    const { first, text } = count.dataset, last = --count.dataset.last, total = --count.dataset.total;
    const spaced = String(total).replace(/\B(?=(\d{3})+$)/g, " ");
    count.textContent = last < first ? "" : text.replace("#1", first).replace("#2", last).replace("#3", spaced);
  });

  // ---------- Udostępnianie pliku ----------
  // Plik idzie kawałkami, więc duży mieści się w limitach bramki i Cloudflare, a zerwane połączenie powtarza tylko jeden kawałek.
  document.addEventListener("alpine:init", () => {
    Alpine.data("shareFile", (chunk) => ({
      file: null, dragging: false, sending: false, sent: 0, password: "", domain: "", xhr: null, link: 0,
      percent() { return this.file && this.file.size ? Math.min(100, Math.round((this.sent / this.file.size) * 100)) : 0; },
      size() { const s = this.file ? this.file.size : 0; return s >= 1073741824 ? (s / 1073741824).toFixed(2) + " GB" : s >= 1048576 ? (s / 1048576).toFixed(1) + " MB" : Math.ceil(s / 1024) + " KB"; },
      pick(list) { if (list && list.length && !this.sending) this.file = list[0]; },
      post(url, body, onProgress) {
        return new Promise((ok, fail) => {
          const xhr = this.xhr = new XMLHttpRequest();
          xhr.open("POST", url);
          xhr.setRequestHeader("X-CSRF-Token", document.querySelector("meta[name=csrf-token]").content);
          xhr.setRequestHeader("HX-Request", "true");
          if (onProgress) xhr.upload.onprogress = (ev) => onProgress(ev.loaded);
          xhr.onload = () => (xhr.status < 400 ? ok(xhr) : fail(xhr));
          xhr.onerror = xhr.onabort = () => fail(xhr);
          xhr.send(body);
        });
      },
      async part(offset) {
        for (let attempt = 0; ; attempt++) {
          try {
            return await this.post(`/share/${this.link}/part?offset=${offset}`, this.file.slice(offset, offset + chunk), (n) => { this.sent = offset + n; });
          } catch (xhr) {
            if (!this.sending || attempt >= 4 || (xhr.status && xhr.status < 500)) throw xhr;
            await new Promise((next) => setTimeout(next, 1000 * 2 ** attempt));
          }
        }
      },
      async send(form) {
        if (this.sending || !this.file) return;
        const data = new FormData(form);
        data.set("name", this.file.name);
        data.set("size", this.file.size);
        Object.assign(this, {sending: true, sent: 0, link: 0});
        try {
          this.link = JSON.parse((await this.post("/share", data)).responseText).id;
          for (let offset = 0; offset < this.file.size; offset += chunk) {
            if (!this.sending) return;
            await this.part(offset);
          }
          const done = await this.post(`/share/${this.link}/done`);
          this.sending = false;
          followHtmx(done);
        } catch (xhr) {
          if (!this.sending) return;  // anulowane
          this.sending = false;
          if (xhr instanceof XMLHttpRequest && xhr.status) followHtmx(xhr); else window.toast(I18N.offline, "err");
          this.drop();
        }
      },
      cancel() { this.sending = false; if (this.xhr) this.xhr.abort(); this.drop(); },
      drop() { if (this.link) this.post(`/share/${this.link}/delete`).catch(() => {}); this.link = 0; },
      destroy() { if (this.sending) this.cancel(); },
    }));
  });

  // ---------- Losowe hasło ----------
  // Bez znaków, które łatwo pomylić przy przepisywaniu (0/O, 1/l/I).
  window.randomPassword = (length = 18) => {
    const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
    return Array.from(crypto.getRandomValues(new Uint32Array(length)), (v) => chars[v % chars.length]).join("");
  };

  // ---------- Kopiowanie ----------
  document.addEventListener("click", (e) => {
    const el = e.target.closest("[data-copy]");
    if (!el) return;
    const value = el.dataset.copy || el.textContent.trim();
    navigator.clipboard.writeText(value).then(
      () => toast(I18N.copied),
      () => toast(I18N.copy_failed, "err"),
    );
  });

  // ---------- Tabele na telefonie ----------
  // Na wąskim ekranie wiersze tabel układają się w karty; każda komórka dostaje podpis z nagłówka kolumny.
  const labelTables = () => {
    document.querySelectorAll("table.table:not(.keep)").forEach((table) => {
      const heads = [...table.querySelectorAll(":scope > thead th")].map((th) => th.textContent.trim());
      if (!heads.length) return;
      table.querySelectorAll(":scope > tbody > tr").forEach((tr) => {
        let col = 0;
        for (const td of tr.children) {
          if (col > 0 && !td.hasAttribute("data-label")) td.setAttribute("data-label", heads[col] || "");
          col += td.colSpan || 1;
        }
      });
    });
  };
  // zakładki przewijane w bok: aktywna ma być widoczna od razu
  const showActiveTab = () => {
    document.querySelectorAll(".tabs").forEach((tabs) => {
      const active = tabs.querySelector("a.active");
      if (active && tabs.scrollWidth > tabs.clientWidth) tabs.scrollLeft = active.offsetLeft - tabs.offsetLeft - 16;
    });
  };
  // długie listy (table data-fold) na telefonie: najpierw kilka wierszy, reszta po dotknięciu
  const FOLD = 6, unfolded = new Set();
  const foldTables = () => {
    if (!window.matchMedia("(max-width: 700px)").matches) return;
    document.querySelectorAll("table[data-fold]").forEach((table) => {
      const key = location.pathname + "#" + table.dataset.fold, rows = table.tBodies[0] ? table.tBodies[0].rows.length : 0;
      if (table.classList.contains("folded") || unfolded.has(key) || rows <= FOLD + 2) return;
      table.classList.add("folded");
      const more = document.createElement("button");
      more.type = "button"; more.className = "btn ghost fold-more";
      more.textContent = I18N.show_all.replace("{count}", rows);
      more.addEventListener("click", () => { unfolded.add(key); table.classList.remove("folded"); more.remove(); });
      table.after(more);
    });
  };
  const mobile = () => { labelTables(); foldTables(); showActiveTab(); };
  document.addEventListener("DOMContentLoaded", mobile);
  document.addEventListener("htmx:afterSettle", mobile);

  // ---------- Mapa infrastruktury (force-graph, ładowany dopiero na tej stronie) ----------
  const loadScript = (src) => new Promise((resolve, reject) => {
    const found = document.querySelector(`script[data-src="${src}"]`);
    if (found) return found.dataset.ready ? resolve() : found.addEventListener("load", resolve);
    const el = Object.assign(document.createElement("script"), { src, onerror: reject });
    el.dataset.src = src;
    el.addEventListener("load", () => { el.dataset.ready = "1"; resolve(); });
    document.head.appendChild(el);
  });
  // znak ikony Bootstrap Icons (z CSS ::before), żeby rysować ją na płótnie tą samą czcionką
  const glyph = (name) => {
    const el = Object.assign(document.createElement("i"), { className: `bi bi-${name}` });
    el.style.position = "absolute"; el.style.visibility = "hidden";
    document.body.appendChild(el);
    const content = getComputedStyle(el, "::before").content.replace(/^"|"$/g, "");
    el.remove();
    return content;
  };
  const MAP_TYPES = {
    panel: { icon: "stars", color: "--violet", size: 9 },
    gateway: { icon: "router", color: "--cyan", size: 7 },
    node: { icon: "hdd-network", color: "--info", size: 7 },
    ct: { icon: "box", color: "--violet-2", size: 5 },
    app: { icon: "rocket-takeoff", color: "--magenta", size: 5.5 },
    site: { icon: "globe2", color: "--text-dim", size: 4 },
  };
  const MAP_STATUS = { running: "--ok", paired: "--ok", ok: "--ok", deploying: "--warn", pending: "--warn", joined: "--warn",
                       new: "--warn", error: "--err", stopped: "--muted", off: "--muted" };
  const LINK_COLORS = { manage: "--violet", tunnel: "--cyan", host: "--border-strong", traffic: "--magenta" };

  document.addEventListener("alpine:init", () => {
    Alpine.data("topologyGraph", (url, labels) => {
      const g = {};  // graf i kolory poza reaktywnym stanem Alpine — rysowanie co klatkę nie idzie przez proxy
      return {
      ready: false, error: "", hidden: {}, layout: "free",
      async init() {
        try {
          await Promise.all([loadScript("/static/vendor/force-graph.min.js?v=1.52.0"), document.fonts.load('16px "bootstrap-icons"')]);
        } catch (_) { this.error = "force-graph"; return; }
        const css = getComputedStyle(document.documentElement);
        const v = (name) => css.getPropertyValue(name).trim();
        g.colors = { text: v("--text"), muted: v("--muted"), bg: v("--surface-solid") };
        g.types = Object.fromEntries(Object.entries(MAP_TYPES).map(([k, t]) => [k, { ...t, color: v(t.color), char: glyph(t.icon) }]));
        g.status = Object.fromEntries(Object.entries(MAP_STATUS).map(([k, c]) => [k, v(c)]));
        g.links = Object.fromEntries(Object.entries(LINK_COLORS).map(([k, c]) => [k, v(c)]));
        this.$root.querySelectorAll(".map-chip").forEach((chip) => chip.style.setProperty("--dot", g.types[chip.dataset.type]?.color));
        this.draw();
        await this.load();
      },
      draw() {
        g.hidden = {};
        const box = this.$refs.canvas;
        const tooltip = (n) => {
          const kind = n.type === "gateway" && n.role ? `${labels.type.gateway} · ${labels.role[n.role] || n.role}` : labels.type[n.type];
          const status = labels.status[n.status] || n.status || "";
          const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
          return `<b>${esc(n.label)}</b><br><span>${esc(kind)}${status ? " · " + esc(status) : ""}${n.host ? " · " + esc(n.host) : ""}</span>`;
        };
        g.graph = new ForceGraph(box)
          .backgroundColor("rgba(0,0,0,0)")
          .width(box.clientWidth).height(box.clientHeight)
          .nodeId("id").nodeLabel(tooltip)
          .nodeVal((n) => g.types[n.type].size)
          .nodeVisibility((n) => !g.hidden[n.type])
          .linkVisibility((l) => !g.hidden[l.source.type ?? l.source] && !g.hidden[l.target.type ?? l.target])
          .linkColor((l) => g.links[l.kind] + "99")
          .linkWidth((l) => (l.kind === "tunnel" ? 1.6 : 1))
          .linkLineDash((l) => (l.kind === "tunnel" ? [3, 2] : null))
          .linkDirectionalArrowLength(3).linkDirectionalArrowRelPos(1)
          .linkDirectionalParticles((l) => (l.kind === "tunnel" || l.kind === "traffic" ? 2 : 0))
          .linkDirectionalParticleWidth(2).linkDirectionalParticleSpeed(0.005)
          .linkDirectionalParticleColor((l) => g.links[l.kind])
          .dagLevelDistance(70)
          .onNodeClick((n) => n.url && (window.location.href = n.url))
          .onNodeHover((n) => { box.style.cursor = n && n.url ? "pointer" : null; })
          .nodeCanvasObject((n, ctx, scale) => this.paint(n, ctx, scale))
          .nodePointerAreaPaint((n, color, ctx) => {
            ctx.fillStyle = color;
            ctx.beginPath(); ctx.arc(n.x, n.y, g.types[n.type].size + 2, 0, 2 * Math.PI); ctx.fill();
          })
          .cooldownTicks(120)
          .onEngineStop(() => { if (!g.fitted) { g.fitted = true; this.fit(); } });
        g.graph.d3Force("charge").strength(-140);
        g.observer = new ResizeObserver(() => g.graph.width(box.clientWidth).height(box.clientHeight));
        g.observer.observe(box);
      },
      paint(n, ctx, scale) {
        const t = g.types[n.type];
        const r = t.size;
        ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, 2 * Math.PI);
        ctx.fillStyle = g.colors.bg; ctx.fill();
        ctx.lineWidth = Math.max(1.2, 2 / scale);
        ctx.strokeStyle = g.status[n.status] || t.color; ctx.stroke();
        if (n.img && n.img.complete && n.img.naturalWidth) {
          ctx.save(); ctx.beginPath(); ctx.arc(n.x, n.y, r * 0.72, 0, 2 * Math.PI); ctx.clip();
          ctx.drawImage(n.img, n.x - r * 0.72, n.y - r * 0.72, r * 1.44, r * 1.44); ctx.restore();
        } else {
          ctx.font = `${r * 1.05}px "bootstrap-icons"`; ctx.textAlign = "center"; ctx.textBaseline = "middle";
          ctx.fillStyle = t.color; ctx.fillText(t.char, n.x, n.y + r * 0.06);
        }
        // podpisy: zawsze dla głównych elementów, dla aplikacji i domen dopiero po przybliżeniu
        if (["panel", "gateway", "node"].includes(n.type) || scale > 1.6) {
          const size = Math.max(10 / scale, 2.4);
          ctx.font = `${n.type === "site" ? "" : "600 "}${size}px ${getComputedStyle(document.body).fontFamily}`;
          ctx.textAlign = "center"; ctx.textBaseline = "top";
          ctx.fillStyle = n.status === "off" ? g.colors.muted : g.colors.text;
          ctx.fillText(n.label, n.x, n.y + r + 2 / scale);
        }
      },
      async load() {
        try {
          const res = await fetch(url, { headers: { Accept: "application/json" } });
          if (!res.ok) throw new Error(res.status);
          const data = await res.json();
          const old = new Map((g.graph.graphData().nodes || []).map((n) => [n.id, n]));
          data.nodes.forEach((n) => {
            const prev = old.get(n.id);
            if (prev) Object.assign(n, { x: prev.x, y: prev.y, vx: prev.vx, vy: prev.vy, img: prev.img });
            else if (n.app_id) { n.img = new Image(); n.img.src = `/apps/${n.app_id}/icon`; }
          });
          g.graph.graphData(data);
          this.ready = true;
        } catch (exc) { this.error = String(exc); }
      },
      toggle(type) {
        this.hidden = { ...this.hidden, [type]: !this.hidden[type] };
        g.hidden = { ...this.hidden };
        g.graph.nodeVisibility(g.graph.nodeVisibility()).linkVisibility(g.graph.linkVisibility());
      },
      setLayout(mode) {
        this.layout = mode;
        g.graph.dagMode(mode === "free" ? null : mode);
        g.graph.d3Force("charge").strength(mode === "free" ? -140 : -60);
        g.fitted = false;
        g.graph.d3ReheatSimulation();
      },
      fit() { g.graph && g.graph.zoomToFit(500, 50); },
      destroy() {
        g.observer && g.observer.disconnect();
        if (g.graph) { g.graph.pauseAnimation(); g.graph._destructor && g.graph._destructor(); }
      },
    };
    });
  });
})();

// Moje konto → powiadomienia na telefon: stan tego urządzenia, włączenie i wyłączenie
window.pushCard = function (key, known) {
  const bytes = (text) => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const same = (a, b) => !!a && a.byteLength === b.length && new Uint8Array(a).every((v, i) => v === b[i]);
  const hash = async (text) => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)))).map((b) => b.toString(16).padStart(2, "0")).join("");
  const headers = () => ({"X-CSRF-Token": document.querySelector("meta[name=csrf-token]").content});
  return {
    state: "", busy: false, error: "",
    async init() {
      const ios = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
      if (!window.isSecureContext) this.state = "insecure";
      else if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) this.state = ios ? "ios" : "unsupported";
      else if (Notification.permission === "denied") this.state = "denied";
      else {
        const reg = await navigator.serviceWorker.getRegistration("/");
        const sub = reg && reg.pushManager ? await reg.pushManager.getSubscription() : null;
        this.state = sub && known.includes(await hash(sub.endpoint)) ? "on" : "off";
      }
    },
    async enable() {
      this.busy = true; this.error = "";
      try {
        if (await Notification.requestPermission() !== "granted") { this.state = Notification.permission === "denied" ? "denied" : "off"; return; }
        await navigator.serviceWorker.register("/sw.js", {scope: "/"});
        const reg = await navigator.serviceWorker.ready;
        let sub = await reg.pushManager.getSubscription();
        if (sub && !same(sub.options.applicationServerKey, bytes(key))) { await sub.unsubscribe(); sub = null; }  // np. panel postawiony od nowa
        sub = sub || await reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: bytes(key)});
        const res = await fetch("/account/push/subscribe", {method: "POST", headers: {...headers(), "Content-Type": "application/json"}, body: JSON.stringify(sub.toJSON())});
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          throw new Error(body.error || body.detail || `HTTP ${res.status}`);
        }
        location.reload();
      } catch (e) { this.error = e.message || String(e); } finally { this.busy = false; }
    },
    async disable() {
      this.busy = true; this.error = "";
      try {
        const reg = await navigator.serviceWorker.getRegistration("/");
        const sub = reg && await reg.pushManager.getSubscription();
        if (sub) {
          await fetch("/account/push/off", {method: "POST", headers: headers(), body: new URLSearchParams({endpoint: sub.endpoint})});
          await sub.unsubscribe();
        }
        location.reload();
      } catch (e) { this.error = e.message || String(e); } finally { this.busy = false; }
    },
  };
};

// Klucze dostępu (passkeys): serwer daje opcje w JSON-ie (dane binarne jako base64url), przeglądarka je podpisuje
(() => {
  const bytes = (text) => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const text = (buffer) => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const post = (url, body, json) => fetch(url, {method: "POST", body: json ? JSON.stringify(body) : body, headers: {
    "HX-Request": "true", "X-CSRF-Token": (document.querySelector("meta[name=csrf-token]") || {}).content || "", ...(json ? {"Content-Type": "application/json"} : {})}});
  const finish = (res) => window.followHtmx({status: res.status, getResponseHeader: (name) => res.headers.get(name)});
  const ids = (list) => (list || []).map((c) => ({...c, id: bytes(c.id)}));
  const pack = (c) => {
    const response = {};
    for (const key of ["clientDataJSON", "attestationObject", "authenticatorData", "signature", "userHandle"]) if (c.response[key]) response[key] = text(c.response[key]);
    return {id: c.id, rawId: text(c.rawId), type: c.type, authenticatorAttachment: c.authenticatorAttachment || null, clientExtensionResults: {}, response};
  };
  const say = (error) => window.toast({NotAllowedError: I18N.passkey_cancelled, AbortError: I18N.passkey_cancelled, InvalidStateError: I18N.passkey_exists}[error.name] || error.message || String(error), "err");
  const ready = () => {
    if (window.PublicKeyCredential && navigator.credentials) return true;
    window.toast(I18N.passkey_unsupported, "err");
    return false;
  };

  window.passkeyLogin = async (next) => {
    if (!ready()) return;
    try {
      const res = await post("/login/passkey/options");
      if (!res.ok) return finish(res);
      const options = await res.json();
      const credential = await navigator.credentials.get({publicKey: {...options, challenge: bytes(options.challenge), allowCredentials: ids(options.allowCredentials)}});
      finish(await post("/login/passkey", {credential: pack(credential), next}, true));
    } catch (error) { say(error); }
  };

  window.passkeyCard = () => ({
    busy: false,
    async add(form) {
      if (!ready()) return;
      this.busy = true;
      try {
        const res = await post("/account/passkeys/options", new URLSearchParams(new FormData(form)));
        if (!res.ok) return finish(res);
        const options = await res.json();
        const credential = await navigator.credentials.create({publicKey: {...options, challenge: bytes(options.challenge),
          user: {...options.user, id: bytes(options.user.id)}, excludeCredentials: ids(options.excludeCredentials)}});
        finish(await post("/account/passkeys", {credential: pack(credential), name: form.elements.name.value}, true));
      } catch (error) { say(error); } finally { this.busy = false; }
    },
  });

  // Ustawienia → Poczta: wybór znanej skrzynki wpisuje adresy serwerów
  window.mailForm = (presets) => ({
    use(key) {
      const form = this.$root, preset = presets[key];
      for (const name of ["smtp_host", "smtp_port", "smtp_security", "imap_host"]) form.elements[name].value = preset[name];
      form.elements.imap_port.value = 993;
      form.elements.imap_security.value = "ssl";
      form.elements.smtp_username.focus();
    },
  });
})();
