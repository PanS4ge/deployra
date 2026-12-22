"""Strona startowa nowej aplikacji HTML: „Hej z Deployry” i trzy kroki, jak wgrać własne pliki.

Jeden plik bez zewnętrznych zasobów (czcionek, skryptów, obrazków), bo widzą go też goście strony. Właściciel podmienia go swoim
`index.html`. Teksty są w paczkach (`node.placeholder.*`) w stałym języku węzła, nie w języku gościa.
"""

from __future__ import annotations

from html import escape

from deployra_common import i18n

KEYS = ("title", "heading", "text", "step1", "step1_text", "step2", "step2_text", "step3", "step3_text", "footer")

PAGE = """<!DOCTYPE html>
<html lang="[[lang]]">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>[[title]]</title>
<style>
  :root { color-scheme: dark light; --bg: #070917; --text: #eceeff; --dim: #a9afd8; --card: rgba(22, 27, 60, .62); --line: rgba(148, 158, 255, .2); --accent: #a78bfa; --code: #67e8f9;
    --glow: radial-gradient(60% 50% at 15% 5%, rgba(124, 58, 237, .34), transparent 70%), radial-gradient(50% 45% at 90% 15%, rgba(34, 211, 238, .16), transparent 70%), radial-gradient(70% 50% at 70% 105%, rgba(192, 38, 211, .22), transparent 70%); }
  @media (prefers-color-scheme: light) { :root { --bg: #f5f6fd; --text: #1b1f3b; --dim: #4b527c; --card: rgba(255, 255, 255, .85); --line: rgba(70, 78, 150, .2); --accent: #6d28d9; --code: #0e7490;
    --glow: radial-gradient(60% 50% at 15% 5%, rgba(124, 58, 237, .14), transparent 70%), radial-gradient(50% 45% at 90% 15%, rgba(14, 165, 233, .13), transparent 70%); } }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; min-height: 100dvh; display: flex; flex-direction: column; font: 17px/1.6 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; color: var(--text); background: var(--glow), var(--bg); }
  main { flex: 1; width: min(880px, 100%); margin: 0 auto; padding: 48px 22px 32px; display: flex; flex-direction: column; justify-content: center; align-items: center; text-align: center; }
  .planet { width: clamp(110px, 24vw, 160px); animation: float 7s ease-in-out infinite; }
  .orbit { transform-origin: 32px 32px; animation: turn 9s linear infinite; }
  h1 { margin: 22px 0 8px; font-size: clamp(2rem, 7vw, 3.3rem); line-height: 1.12; letter-spacing: -.02em; }
  .lead { margin: 0; max-width: 34em; color: var(--dim); font-size: 1.08rem; }
  ol { list-style: none; counter-reset: s; margin: 36px 0 0; padding: 0; width: 100%; display: grid; gap: 14px; grid-template-columns: repeat(3, 1fr); text-align: left; }
  li { counter-increment: s; padding: 18px; border: 1px solid var(--line); border-radius: 16px; background: var(--card); }
  li::before { content: counter(s); display: grid; place-items: center; width: 28px; height: 28px; margin-bottom: 10px; border-radius: 9px; font-weight: 700; font-size: .9rem; color: #fff; background: linear-gradient(135deg, #7c3aed, #c026d3); }
  li b { display: block; }
  li span { color: var(--dim); font-size: .94rem; }
  code { color: var(--code); font: .92em ui-monospace, Menlo, Consolas, monospace; overflow-wrap: anywhere; }
  footer { padding: 18px 22px 26px; text-align: center; color: var(--dim); font-size: .86rem; }
  @keyframes float { 50% { transform: translateY(-9px); } }
  @keyframes turn { to { transform: rotate(360deg); } }
  @media (max-width: 720px) { main { padding-top: 34px; } ol { grid-template-columns: 1fr; margin-top: 28px; } li { display: grid; grid-template-columns: 28px 1fr; column-gap: 14px; } li::before { grid-row: span 2; margin: 2px 0 0; } }
  @media (prefers-reduced-motion: reduce) { .planet, .orbit { animation: none; } }
</style>
</head>
<body>
<main>
  <svg class="planet" viewBox="0 0 64 64" fill="none" aria-hidden="true">
    <defs>
      <radialGradient id="p" cx="38%" cy="32%" r="70%"><stop offset="0" stop-color="#f0abfc"/><stop offset=".45" stop-color="#8b5cf6"/><stop offset="1" stop-color="#312e81"/></radialGradient>
      <linearGradient id="r"><stop offset="0" stop-color="#22d3ee" stop-opacity=".2"/><stop offset=".5" stop-color="#22d3ee"/><stop offset="1" stop-color="#f472b6" stop-opacity=".3"/></linearGradient>
    </defs>
    <circle cx="32" cy="32" r="15" fill="url(#p)"/>
    <ellipse cx="32" cy="33" rx="27" ry="8.5" stroke="url(#r)" stroke-width="2.2" transform="rotate(-18 32 32)"/>
    <g class="orbit"><circle cx="58" cy="24" r="2.6" fill="#67e8f9"/></g>
  </svg>
  <h1>[[heading]]</h1>
  <p class="lead">[[text]]</p>
  <ol>
    <li><b>[[step1]]</b><span>[[step1_text]]</span></li>
    <li><b>[[step2]]</b><span>[[step2_text]]</span></li>
    <li><b>[[step3]]</b><span>[[step3_text]]</span></li>
  </ol>
</main>
<footer>[[footer]]</footer>
</body>
</html>
"""


def render(slug: str) -> str:
    lang = i18n.default_language()
    page = PAGE.replace("[[lang]]", lang)
    for key in KEYS:
        text = escape(i18n.server.raw(f"node.placeholder.{key}", lang))
        page = page.replace(f"[[{key}]]", text.replace("{slug}", f"<code>{escape(slug)}</code>" if key != "title" else escape(slug)).replace("index.html", "<code>index.html</code>"))
    return page
