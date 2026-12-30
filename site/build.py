#!/usr/bin/env python3
"""Build the Nodeglow website from the repository. See site/README.md."""
from __future__ import annotations

import html
import re
import shutil
import sys
from datetime import date
from email.utils import format_datetime
from datetime import datetime, timezone
from pathlib import Path

import markdown
from PIL import Image

SITE = Path(__file__).resolve().parent
ROOT = SITE.parent
OUT = SITE / "dist"
REPO = "https://github.com/jubacCH/Nodeglow"
URL = "https://jubacch.github.io/Nodeglow/"


def die(msg: str) -> None:
    sys.exit(f"site build: {msg}")


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    """Body below ``heading`` up to the next heading of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    m = re.search(rf"^{re.escape(heading)}[^\n]*\n(.*?)(?=^#{{1,{level}}} |^---$|\Z)", text, re.M | re.S)
    if not m or not m[1].strip():
        die(f"section {heading!r} not found")
    return m[1].strip()


def md(text: str) -> str:
    out = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    # Relative links in repository documents point into the repository.
    return re.sub(r'href="(?!https?:|#|mailto:|[a-z]+\.html)([^"]+)"', rf'href="{REPO}/blob/main/\1"', out)


def upper(text: str) -> str:
    return text[:1].upper() + text[1:]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# ── Sources ──────────────────────────────────────────────────────────────────
def features() -> list[tuple[str, list[tuple[str, str]]]]:
    groups = []
    body = section(read("README.md"), "## Features").split("### Integrations")[0]
    for title, items in re.findall(r"^\*\*([^*\n]+)\*\*\n\n(.*?)(?=^\*\*|\Z)", body, re.M | re.S):
        found = re.findall(r"^- \*\*(.+?)\*\* — (.*?)(?=^- |\Z)", items, re.M | re.S)
        groups.append((title, [(n, md(upper(" ".join(t.split())))) for n, t in found]))
    if len(groups) < 3 or any(not g[1] for g in groups):
        die("could not read the feature list from README.md")
    return groups


def integrations() -> list[tuple[str, str, str]]:
    """(name, what is monitored, tested against a real system) per README row."""
    rows = re.findall(r"^\| \*\*(.+?)\*\* \| (.+?) \| (.+?) \|$", section(read("README.md"), "### Integrations"), re.M)
    if len(rows) < 10:
        die("could not read the integrations from README.md")
    return sorted(((n, md(t), md(s)) for n, t, s in rows), key=lambda r: r[0].lower())


def changelog() -> list[dict]:
    text = re.sub(r"^\[[^\]]+\]: .*$", "", read("CHANGELOG.md"), flags=re.M)
    parts = re.split(r"^## \[([^\]]+)\](?: - (\d{4}-\d\d-\d\d))?[^\n]*\n", text, flags=re.M)[1:]
    out = [{"version": v, "date": d, "html": md(body.strip())} for v, d, body in zip(parts[::3], parts[1::3], parts[2::3])]
    if not any(r["date"] for r in out):
        die("no release found in CHANGELOG.md")
    return [r for r in out if r["html"]]


def news() -> list[dict]:
    posts = []
    for path in sorted((SITE / "news").glob("*.md"), reverse=True):
        m = re.match(r"(\d{4}-\d\d-\d\d)-(.+)\.md$", path.name)
        head, _, body = path.read_text(encoding="utf-8").partition("\n")
        if not m or not head.startswith("# "):
            die(f"{path.name}: expected YYYY-MM-DD-slug.md starting with '# Title'")
        posts.append({"date": m[1], "id": m[2], "title": head[2:].strip(), "html": md(body.strip())})
    return posts


# ── Templates ────────────────────────────────────────────────────────────────
def lockup() -> str:
    src = read("frontend/src/components/ui/NodeglowMark.tsx")
    pulse = re.search(r"const PULSE = '([^']+)'", src)
    if not pulse:
        die("logo path not found in NodeglowMark.tsx")
    return (f'<svg viewBox="0 0 32 32" width="30" height="30" aria-hidden="true"><path d="{pulse[1]}" fill="none" stroke="currentColor" '
            'stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"/><circle cx="23" cy="8.5" r="3.5" fill="var(--ng-accent)"/></svg>')


def nice(d: str) -> str:
    x = date.fromisoformat(d)
    return f"{x.day} {x:%B %Y}"


NAV = [("index.html", "Overview"), ("features.html", "Features"), ("news.html", "News"), ("changelog.html", "Changelog")]


def page(name: str, title: str, desc: str, body: str) -> None:
    nav = "".join(f'<a href="{h}"{" aria-current=page" if h == name else ""}>{t}</a>' for h, t in NAV)
    full = "Nodeglow: self-hosted infrastructure monitoring" if name == "index.html" else f"{title} · Nodeglow"
    (OUT / name).write_text(f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{full}</title>
<meta name="description" content="{html.escape(desc)}">
<meta property="og:title" content="{full}">
<meta property="og:description" content="{html.escape(desc)}">
<meta property="og:image" content="{URL}img/overview-dark.png">
<link rel="canonical" href="{URL}{'' if name == 'index.html' else name}">
<link rel="icon" href="favicon.svg" type="image/svg+xml">
<link rel="alternate" type="application/rss+xml" title="Nodeglow news" href="feed.xml">
<link rel="stylesheet" href="style.css">
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="top"><div class="wrap">
<a class="brand" href="index.html">{lockup()}<span>nodeglow</span></a>
<nav aria-label="Main">{nav}<a href="{REPO}">GitHub</a></nav>
</div></header>
<main id="main">{body}</main>
<footer><div class="wrap">
<p>Nodeglow is free and open source software under the <a href="{REPO}/blob/main/LICENSING.md">AGPL-3.0</a>, developed in the open. <a href="{REPO}/blob/main/SECURITY.md">Security policy</a>, <a href="{REPO}/blob/main/CONTRIBUTING.md">contributing</a>, <a href="feed.xml">RSS</a>.</p>
</div></footer>
</body>
</html>
""", encoding="utf-8", newline="\n")


STATES = [("up", "Up", "Checked and fine."), ("degraded", "Degraded", "Works, but slower than it should or part of an incident."),
          ("warning", "Warning", "A service stopped or a port check failed."), ("down", "Down", "Not reachable. This one glows, so you see it first."),
          ("maint", "Maintenance", "Planned work. Nobody gets paged."), ("unknown", "No data", "Nobody checked lately, so nobody claims it is up.")]


def build() -> None:
    shutil.rmtree(OUT, ignore_errors=True)
    (OUT / "img").mkdir(parents=True)
    log, posts, feats, ints = changelog(), news(), features(), integrations()
    # The latest stable release: what install.sh installs, so its docs are the ones to follow.
    release = next(r for r in log if r["date"] and "-" not in r["version"])

    tokens = read("frontend/src/styles/tokens.gen.css")
    dark = re.search(r'\[data-theme="dark"\] \{(.*?)\n\}', tokens, re.S)
    light = re.search(r'\[data-theme="light"\] \{(.*?)\n\}', tokens, re.S)
    if not dark or not light:
        die("theme blocks not found in tokens.gen.css")
    css = f":root {{{dark[1]}\n}}\n@media (prefers-color-scheme: light) {{ :root {{{light[1]}\n}} }}\n"
    (OUT / "style.css").write_text(css + (SITE / "style.css").read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    for f in ("figtree.woff2", "figtree-LICENSE.txt"):
        shutil.copy(SITE / "assets" / f, OUT / f)
    shutil.copy(ROOT / "frontend/public/favicon.svg", OUT / "favicon.svg")
    # The top of the overview during an outage: headline, open incidents, "Needs a look". The screenshots
    # are 1440 px wide and the layout is anchored at the top, so the boxes are fixed pixels.
    hero, phone = (240, 136, 1428, 652), (252, 262, 1004, 642)
    for theme in ("dark", "light"):
        with Image.open(ROOT / f"docs/screenshots/overview-{theme}.png") as im:
            if im.width != 1440:
                die(f"docs/screenshots/overview-{theme}.png must be 1440 px wide")
            im.crop(hero).save(OUT / f"img/overview-{theme}.png", optimize=True)
            # Phones get the open incidents card only; the whole top would be unreadable.
            im.crop(phone).save(OUT / f"img/incidents-{theme}.png", optimize=True)

    states = "".join(f'<li><i class="dot {k}"></i><b>{n}</b><span>{t}</span></li>' for k, n, t in STATES)
    groups = "".join(f'<li><a href="features.html#{slug(t)}">{t}</a><span>{", ".join(html.escape(n) for n, _ in items)}</span></li>'
                     for t, items in feats)
    latest = "".join(f'<li><time datetime="{p["date"]}">{nice(p["date"])}</time><a href="news.html#{p["id"]}">{html.escape(p["title"])}</a></li>'
                     for p in posts[:4])
    page("index.html", "Overview", "Self-hosted monitoring for hosts, logs and networks that groups related failures into one incident.", f"""
<section class="hero"><div class="wrap">
<h1>See what broke, and what it took down with it.</h1>
<p class="lead">Nodeglow monitors your hosts, logs and network from your own server. When a switch fails, you get one incident with
the seven hosts behind it, not eight alarms.</p>
<div class="install"><pre tabindex="0"><code>curl -fsSLO https://github.com/jubacCH/Nodeglow\\
/releases/latest/download/install.sh
sudo sh install.sh</code></pre>
<p>Linux with Docker, 2 vCPU and 4 GB RAM or more. <a href="{REPO}/blob/v{release['version']}/docs/INSTALL.md">Installation guide</a>
(for {release['version']}, the version this installs).
After the setup wizard: <a href="{REPO}/blob/main/docs/INSTALL.md#first-steps">first host and first alert</a>.</p></div>
</div>
<div class="wrap shot"><picture><source srcset="img/incidents-light.png" media="(max-width: 560px) and (prefers-color-scheme: light)">
<source srcset="img/incidents-dark.png" media="(max-width: 560px)"><source srcset="img/overview-light.png" media="(prefers-color-scheme: light)">
<img src="img/overview-dark.png" width="{hero[2] - hero[0]}" height="{hero[3] - hero[1]}" alt="Overview in Nodeglow during an outage: a failed switch and the seven hosts behind it are one incident, an unrelated host that is down is another; healthy hosts stay quiet. Demo data."></picture></div>
</section>
<section><div class="wrap split">
<div><h2>Six states, the same everywhere</h2>
<p>Lists, dashboard, topology and notifications use one rule to decide how a host is doing. If a check stops reporting, its hosts
turn to “No data”. They never stay green out of habit.</p></div>
<ul class="states">{states}</ul>
</div></section>
<section><div class="wrap split">
<div><h2>What it covers</h2><p>{len(ints)} integrations are built in, from Proxmox and UniFi to Kubernetes and Microsoft 365.
<a href="features.html">All features and integrations</a></p></div>
<ul class="areas">{groups}</ul>
</div></section>
<section><div class="wrap split">
<div><h2>News</h2><p>Current release: <a href="changelog.html#v{slug(release['version'])}">{release['version']}</a>, {nice(release['date'])}.</p></div>
<ul class="news">{latest}</ul>
</div></section>""")

    body = "".join(f'<section id="{slug(t)}"><h2>{t}</h2><dl>' + "".join(f"<div><dt>{html.escape(n)}</dt><dd>{d}</dd></div>" for n, d in items) +
                   "</dl></section>" for t, items in feats)
    table = "".join(f"<tr><th scope=row>{html.escape(n)}</th><td>{t}</td><td class=tested>{s}</td></tr>" for n, t, s in ints)
    tested = sum(1 for _, _, s in ints if not re.search(r">(not yet|never)", s, re.I))
    page("features.html", "Features", f"Everything Nodeglow does today, including {len(ints)} integrations.", f"""<div class="wrap doc wide">
<h1>Features</h1><p class="lead">Taken from the repository, so this is what the current code does. What is already in a release and
what comes with the next one is in the <a href="changelog.html">changelog</a>.</p>{body}
<section id="integrations"><h2>Integrations</h2><p>{tested} of {len(ints)} have been tested against the real product, with the version
named below. "Never ran against a real system" means the integration was written from the vendor's API documentation only, so expect rough
edges and please <a href="{REPO}/issues">report</a> what you find. The <a href="{REPO}/issues/157">integration test matrix</a> has the details.</p>
<table><thead><tr><th scope=col>Integration</th><th scope=col>What is monitored</th><th scope=col>Tested against</th></tr></thead><tbody>{table}</tbody></table></section></div>""")

    page("news.html", "News", "News about Nodeglow.", '<div class="wrap doc"><h1>News</h1>' + "".join(
        f'<article id="{p["id"]}"><h2>{html.escape(p["title"])}</h2><time datetime="{p["date"]}">{nice(p["date"])}</time>{p["html"]}</article>'
        for p in posts) + "</div>")

    def entry(r: dict) -> str:
        anchor = "v" + slug(r["version"]) if r["date"] else "unreleased"
        label = f'<time datetime="{r["date"]}">{nice(r["date"])}</time>' if r["date"] else "<p>Merged, and part of the next release.</p>"
        return f'<article id="{anchor}"><h2>{r["version"]}</h2>{label}{r["html"]}</article>'
    toc = "".join(f'<li><a href="#{"v" + slug(r["version"]) if r["date"] else "unreleased"}">{r["version"]}</a></li>' for r in log)
    page("changelog.html", "Changelog", "All changes to Nodeglow, release by release.",
         f'<div class="wrap doc"><h1>Changelog</h1><ul class="toc">{toc}</ul>' + "".join(entry(r) for r in log) + "</div>")

    items = "".join(f"<item><title>{html.escape(p['title'])}</title><link>{URL}news.html#{p['id']}</link><guid>{URL}news.html#{p['id']}</guid>"
                    f"<pubDate>{format_datetime(datetime.fromisoformat(p['date']).replace(tzinfo=timezone.utc))}</pubDate>"
                    f"<description>{html.escape(p['html'])}</description></item>" for p in posts)
    (OUT / "feed.xml").write_text(f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>Nodeglow news</title><link>{URL}</link>'
                                  f"<description>News about Nodeglow</description>{items}</channel></rss>", encoding="utf-8")

    for f in OUT.glob("*.html"):
        text = f.read_text(encoding="utf-8")
        for target, anchor in re.findall(r'(?:href|src|srcset)="(?!https?:|mailto:)([^"#]*)(?:#([^"]*))?"', text):
            dest = OUT / target if target else f
            if not dest.exists() or (anchor and f'id="{anchor}"' not in dest.read_text(encoding="utf-8")):
                die(f"{f.name}: broken link {target}#{anchor}")
    print(f"built {OUT}: {len(feats)} feature groups, {len(ints)} integrations, {len(log)} changelog sections, {len(posts)} posts")


if __name__ == "__main__":
    build()
