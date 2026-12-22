#!/usr/bin/env python3
"""Le Réveil Gamer — journal gaming quotidien.

Étapes :
  1. lit les flux RSS/Atom listés dans config.json ;
  2. range les articles par rubrique (Nintendo, jeux, tech & consoles, bons plans, monde) ;
  3. écrit le journal du jour dans docs/ (index.html + archives/AAAA-MM-JJ.html + archive.html) ;
  4. traduit en français les titres et résumés des sources anglaises ;
  5. envoie la notification sur le téléphone via ntfy (sauf --no-notify).

Aucune dépendance externe : Python 3.9+ suffit (stdlib uniquement).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import html
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text("utf-8"))
PARIS = ZoneInfo(CONFIG.get("timezone", "Europe/Paris"))
UA = "Mozilla/5.0 (compatible; ReveilGamerBot/1.0; +https://github.com/lsalingue-maker/reveil-gamer)"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
NTFY_URL = "https://ntfy.sh/"

MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]

# ---------------------------------------------------------------------------
# Petites aides texte
# ---------------------------------------------------------------------------

def fold(text: str) -> str:
    """Minuscules sans accents, pour comparer des titres."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def clean_html(raw: str) -> str:
    if not raw:
        return ""
    try:
        parser = _TextExtractor()
        parser.feed(raw)
        parser.close()
        text = " ".join(parser.parts)
    except Exception:  # noqa: BLE001
        text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    text = re.sub(r"\s+", " ", text).strip()
    return html.unescape(text)


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:.-") + "…"


def french_date(d: date) -> str:
    return f"{JOURS[d.weekday()].capitalize()} {d.day} {MOIS[d.month - 1]} {d.year}"


def short_date(d: date) -> str:
    return f"{d.day} {MOIS[d.month - 1]}"


def esc(value: str) -> str:
    return html.escape(value or "", quote=True)


# ---------------------------------------------------------------------------
# Récupération des flux
# ---------------------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el: ET.Element, name: str) -> str:
    for child in el:
        if _local(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


IMG_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:[?#]|$)", re.IGNORECASE)
BAD_IMG_RE = re.compile(
    r"(pixel|tracker|beacon|doubleclick|google-analytics|googletagmanager|feedburner|feedproxy|"
    r"scorecardresearch|quantserve|1x1|spacer|blank\.gif|gravatar|"
    # Sites qui refusent que leurs images s'affichent ailleurs que chez eux :
    r"nintendolife\.com|dealabs\.com|videogameschronicle\.com)",
    re.IGNORECASE,
)


def _clean_image_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith(("http://", "https://")) or BAD_IMG_RE.search(url):
        return ""
    return url


def extract_image(el: ET.Element, raw_html: str) -> str:
    """Cherche une image d'illustration : balises média du flux, puis <img> du texte."""
    for child in el.iter():
        name = _local(child.tag)
        if name not in ("enclosure", "content", "thumbnail", "image", "link"):
            continue
        url = child.get("url") or child.get("href") or ""
        if not url:
            continue
        typ = (child.get("type") or "").lower()
        medium = (child.get("medium") or "").lower()
        if name == "link" and child.get("rel") != "enclosure":
            continue
        if (
            typ.startswith("image/")
            or medium == "image"
            or name in ("thumbnail", "image")
            or IMG_EXT_RE.search(url)
        ):
            cleaned = _clean_image_url(url)
            if cleaned:
                return cleaned
    if raw_html:
        m = re.search(r"<img[^>]+?(?:data-src|src)=[\"']([^\"']+)[\"']", raw_html, re.IGNORECASE)
        if m:
            return _clean_image_url(html.unescape(m.group(1)))
    return ""


def parse_feed(raw: bytes) -> list[dict]:
    raw = raw.lstrip(b"\xef\xbb\xbf").strip()
    root = ET.fromstring(raw)
    entries: list[dict] = []
    for el in root.iter():
        name = _local(el.tag)
        if name == "item":
            link = _child_text(el, "link")
            if not link:
                guid = _child_text(el, "guid")
                if guid.startswith("http"):
                    link = guid
            desc_raw = _child_text(el, "description") or _child_text(el, "encoded") or _child_text(el, "summary")
            entries.append({
                "title": _child_text(el, "title"),
                "link": link,
                "desc": desc_raw,
                "image": extract_image(el, desc_raw),
                "date": _child_text(el, "pubDate") or _child_text(el, "date") or _child_text(el, "published") or _child_text(el, "updated"),
            })
        elif name == "entry":
            link = ""
            for l in el:
                if _local(l.tag) == "link" and l.get("href"):
                    if l.get("rel", "alternate") == "alternate":
                        link = l.get("href", "")
                        break
                    if not link:
                        link = l.get("href", "")
            desc_raw = _child_text(el, "summary") or _child_text(el, "content")
            entries.append({
                "title": _child_text(el, "title"),
                "link": link,
                "desc": desc_raw,
                "image": extract_image(el, desc_raw),
                "date": _child_text(el, "published") or _child_text(el, "updated"),
            })
    return entries


def parse_date(value: str) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
        if dt is not None:
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def fetch_feed(url: str) -> list[dict]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=25) as resp:
        raw = resp.read()
    return parse_feed(raw)


# ---------------------------------------------------------------------------
# Classement des articles
# ---------------------------------------------------------------------------

NINTENDO_RE = re.compile(
    r"\b(nintendo|switch|mario|zelda|pokemon|pokopia|kirby|metroid|splatoon|animal crossing|smash bros|fire emblem|"
    r"xenoblade|donkey kong|luigi|pikmin|miyamoto|game freak|amiibo|nintendo direct|famicom|super famicom|"
    r"game ?boy|gamecube|wii|3ds|snes|nes|n64|joy-?con|hyrule|ganondorf|bowser|yoshi|toad|peach|"
    r"monolith soft|retro studios|hal laboratory|intelligent systems|game & watch)"
)
# Mots-clés « forts » : servent à choisir la une en priorité.
STRONG_NINTENDO_RE = re.compile(
    r"\b(nintendo|switch 2|switch|mario|zelda|pokemon|pokopia|kirby|metroid|splatoon|animal crossing|smash|fire emblem|"
    r"xenoblade|donkey kong|luigi|pikmin|miyamoto|game freak|amiibo|nintendo direct|hyrule|joy-?con)"
)
TECH_RE = re.compile(
    r"\b(console|consoles|nintendo|switch|playstation|ps5|ps4|xbox|manette|manettes|jeu video|jeux video|gaming|gamer|"
    r"pc|portable|ordinateur|ordinateurs|mini[- ]pc|carte graphique|gpu|rtx|gtx|radeon|nvidia|amd|intel|"
    r"processeur|ssd|disque dur|ram|memoire|ecran|ecrans|moniteur|clavier|claviers|souris|casque|casques|"
    r"smartphone|smartphones|mobile|android|iphone|batterie|usb|hdmi|wifi|wi-fi|bluetooth|windows|steam|valve|"
    r"chargeur|chargeurs|tv|television|routeur|fibre|puce|pixel|pixels)"
)
DEAL_RE = re.compile(
    r"\b(nintendo|switch|playstation|ps5|ps4|xbox|console|jeu|jeux|gaming|gamer|manette|video|clavier|souris|"
    r"casque|ecran|pc|ssd|disque|rtx|gpu|carte graphique|steam|batterie|chargeur|accessoire|volant|tapis)"
)
PRICE_RE = re.compile(
    r"(\d{1,3}(?:[\s\u202f\u00a0]\d{3})+(?:[.,]\d{1,2})?|\d{1,4}(?:[.,]\d{1,2})?)[\s\u202f\u00a0]*(?:€|euros?)",
    re.IGNORECASE,
)
# Un montant précédé de ces mots est une remise, pas un prix : on ne l'affiche pas en badge.
DISCOUNT_HINT_RE = re.compile(r"(perd|perdez|economi|remise|reduction|moins|baisse|baissez|casse|offert|gagnez?|jusqu'a|au lieu de)\s*$")

STOPWORDS = set(
    "the of and to in a for on with at by from is are as its it this that new de la le les des du un une et en au aux "
    "pour sur dans avec sans par plus est sont ce cette ces vos votre notre leur leurs qui que quoi dont ou a l d s n y "
    "apres avant deja fait font mais car son ses mon mes ton tes".split()
)


def title_tokens(title: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", fold(title))
    return {w for w in cleaned.split() if len(w) >= 3 and w not in STOPWORDS}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def extract_price(title: str, desc: str) -> str:
    for source in (title, desc):
        if not source:
            continue
        for m in PRICE_RE.finditer(source):
            before = fold(source[max(0, m.start() - 24):m.start()])
            if DISCOUNT_HINT_RE.search(before):
                continue
            amount = re.sub(r"[\s\u202f\u00a0]", "\u00a0", m.group(1)).replace(".", ",")
            return amount + "\u00a0€"
    return ""


def classify(feed: dict, title: str) -> str | None:
    base = feed["category"]
    t = fold(title)
    flt = feed.get("filter")
    if flt == "tech" and not TECH_RE.search(t):
        return None
    if flt == "gaming_deal" and not DEAL_RE.search(t):
        return None
    if base == "jeux" and NINTENDO_RE.search(t):
        return "nintendo"
    return base


def collect_items(now: datetime) -> tuple[list[dict], int, int]:
    """Lit tous les flux en parallèle. Renvoie (articles, flux OK, flux en échec)."""
    items: list[dict] = []
    ok_feeds = 0
    failed: list[str] = []

    with cf.ThreadPoolExecutor(max_workers=12) as ex:
        futures = {ex.submit(fetch_feed, f["url"]): f for f in CONFIG["feeds"]}
        for fut in cf.as_completed(futures):
            feed = futures[fut]
            per_feed_cap = 12 if feed["category"] in ("nintendo", "jeux") else 8
            try:
                entries = fut.result()
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{feed['name']} ({type(exc).__name__})")
                continue
            ok_feeds += 1
            kept = 0
            for entry in entries[:20]:
                title = clean_html(entry["title"])
                link = (entry["link"] or "").strip()
                if not title or not link.startswith(("http://", "https://")):
                    continue
                category = classify(feed, title)
                if not category:
                    continue
                desc = truncate(clean_html(entry["desc"]), 190)
                published = parse_date(entry["date"])
                price = extract_price(title, desc) if category == "bonsplans" else ""
                items.append({
                    "title": title,
                    "link": link,
                    "summary": desc,
                    "published": published,
                    "source": feed.get("short") or feed["name"],
                    "source_full": feed["name"],
                    "category": category,
                    "lang": feed.get("lang", "fr"),
                    "price": price,
                    "image": entry.get("image", ""),
                })
                kept += 1
                if kept >= per_feed_cap:
                    break

    if failed:
        print("Flux ignorés : " + ", ".join(sorted(failed)))
    return items, ok_feeds, len(failed)


# ---------------------------------------------------------------------------
# Sélection des articles pour chaque rubrique
# ---------------------------------------------------------------------------

class Picker:
    def __init__(self, items: list[dict], now: datetime) -> None:
        self.items = items
        self.now = now
        self.taken: set[str] = set()
        self.used_tokens: list[set[str]] = []

    def _is_dup(self, item: dict) -> bool:
        tokens = title_tokens(item["title"])
        if not tokens:
            return False
        for other in self.used_tokens:
            if not other:
                continue
            inter = len(tokens & other)
            if inter / len(tokens | other) >= 0.55:
                return True
            # Deux titres qui partagent presque tous les mots du plus court parlent du même sujet.
            if min(len(tokens), len(other)) >= 4 and inter / min(len(tokens), len(other)) >= 0.62:
                return True
        return False

    def take(
        self,
        category: str,
        limit: int,
        per_source: int = 2,
        fresh_hours: int = 36,
        need_summary: bool = False,
        avoid_sources: tuple[str, ...] = (),
        prefer=None,
    ) -> list[dict]:
        pool = [it for it in self.items if it["category"] == category]
        if prefer:
            pool.sort(key=lambda it: (prefer(it), it["published"] or EPOCH), reverse=True)
        else:
            pool.sort(key=lambda it: it["published"] or EPOCH, reverse=True)
        picked: list[dict] = []
        per_src: dict[str, int] = {}
        for relaxed in (False, True):
            cap = per_source + (1 if relaxed else 0)
            for it in pool:
                if len(picked) >= limit:
                    break
                if it["link"] in self.taken:
                    continue
                if it["source"] in avoid_sources:
                    continue
                if per_src.get(it["source"], 0) >= cap:
                    continue
                if not relaxed:
                    if fresh_hours and it["published"] and (self.now - it["published"]) > timedelta(hours=fresh_hours):
                        continue
                    if need_summary and len(it["summary"]) < 35:
                        continue
                if self._is_dup(it):
                    continue
                self.taken.add(it["link"])
                self.used_tokens.append(title_tokens(it["title"]))
                picked.append(it)
                per_src[it["source"]] = per_src.get(it["source"], 0) + 1
        return picked


def with_image(it: dict) -> datetime:
    """Petit bonus de fraîcheur pour les articles qui ont une image."""
    return (it["published"] or EPOCH) + (timedelta(hours=8) if it.get("image") else timedelta())


def build_sections(items: list[dict], now: datetime) -> dict | None:
    picker = Picker(items, now)

    def hero_score(it: dict) -> int:
        score = 2 if STRONG_NINTENDO_RE.search(fold(it["title"])) else 1
        # Une image aide à faire une belle une : léger bonus.
        return score + (1 if it.get("image") else 0)

    hero_list = (
        picker.take("nintendo", 1, per_source=1, fresh_hours=40, need_summary=True, prefer=hero_score)
        or picker.take("jeux", 1, per_source=1, fresh_hours=40, need_summary=True)
        or picker.take("nintendo", 1, per_source=1, need_summary=True, prefer=hero_score)
        or picker.take("jeux", 1, per_source=1, need_summary=True)
    )
    if not hero_list:
        return None
    hero = hero_list[0]
    hero_source = (hero["source"],)

    secondary = (
        picker.take("nintendo", 1, per_source=1, fresh_hours=40, avoid_sources=hero_source, prefer=with_image)
        + picker.take("jeux", 1, per_source=1, fresh_hours=40, avoid_sources=hero_source, prefer=with_image)
    )[:2]

    return {
        "hero": hero,
        "secondary": secondary,
        "nintendo": picker.take("nintendo", 8, per_source=2, prefer=with_image),
        "jeux": picker.take("jeux", 8, per_source=2, prefer=with_image),
        "tech": picker.take("tech", 6, per_source=2, fresh_hours=48, prefer=with_image),
        "bonsplans": picker.take("bonsplans", 7, per_source=3, fresh_hours=72, prefer=with_image),
        "monde": picker.take("monde", 5, per_source=3, fresh_hours=48, prefer=with_image),
    }


def time_label(published: datetime | None, now: datetime) -> str:
    if not published:
        return ""
    delta = now - published
    seconds = delta.total_seconds()
    if seconds < 60:
        return "à l'instant"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"il y a {minutes} min"
    hours = minutes // 60
    if hours < 24:
        return f"il y a {hours} h"
    days = hours // 24
    if days == 1:
        return "hier"
    return f"il y a {days} jours"


# ---------------------------------------------------------------------------
# Rendu HTML du journal
# ---------------------------------------------------------------------------

CSS = """
*,*::before,*::after{box-sizing:border-box}
:root{--paper:#f7f2e7;--paper-2:#efe7d6;--ink:#16130e;--soft:#4d463c;--muted:#776e61;--rule:#1c1813;--hair:#d8cfbd;--accent:#c8102e}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:#d9d1c0;color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;line-height:1.5;-webkit-font-smoothing:antialiased}
a{color:inherit}
.paper{max-width:720px;margin:0 auto;background:var(--paper);min-height:100vh;box-shadow:0 0 50px rgba(30,20,10,.22);overflow:hidden}
.masthead{padding:16px 18px 0;text-align:center}
.topline{display:flex;justify-content:space-between;gap:10px;font-size:.64rem;font-weight:600;letter-spacing:.16em;text-transform:uppercase;color:var(--muted);padding-bottom:6px}
.masthead h1{font-family:Georgia,"Times New Roman",Times,serif;font-weight:900;font-size:clamp(2.25rem,11vw,3.5rem);line-height:.95;letter-spacing:-.01em;margin:10px 0 8px;text-transform:uppercase}
.masthead h1 .alt{color:var(--accent)}
.tagline{font-family:Georgia,"Times New Roman",Times,serif;font-style:italic;font-size:.93rem;color:var(--soft);margin:0 auto 12px;max-width:30rem}
.dateline{display:flex;justify-content:center;flex-wrap:wrap;gap:2px 12px;font-size:.68rem;font-weight:600;letter-spacing:.14em;text-transform:uppercase;padding:8px 0;border-top:3px double var(--rule);border-bottom:3px double var(--rule);margin-bottom:6px}
.dateline .sep{color:var(--accent)}
nav.sommaire{display:flex;flex-wrap:wrap;justify-content:center;padding:8px 6px;border-bottom:1px solid var(--hair);margin:0 18px 4px;font-size:.67rem;font-weight:700;letter-spacing:.1em;text-transform:uppercase}
nav.sommaire a{text-decoration:none;padding:2px 8px;color:var(--soft);border-right:1px solid var(--hair)}
nav.sommaire a:last-child{border-right:none}
nav.sommaire a .n{color:var(--accent)}
main{padding:0 18px}
.sec{margin-top:26px;scroll-margin-top:8px}
.sec-head{display:flex;align-items:baseline;gap:9px;border-bottom:2px solid var(--rule);padding-bottom:5px;margin-bottom:12px}
.sec-head .sq{width:9px;height:9px;background:var(--accent);flex:none;transform:translateY(-1px)}
.sec-head h2{font-family:Georgia,"Times New Roman",Times,serif;font-size:1.12rem;font-weight:900;letter-spacing:.09em;text-transform:uppercase;margin:0;flex:1;line-height:1.1}
.sec-head .note{font-size:.62rem;font-weight:600;letter-spacing:.13em;text-transform:uppercase;color:var(--muted);white-space:nowrap}
.hero .kicker{display:inline-block;background:var(--accent);color:#fff;font-size:.62rem;font-weight:800;letter-spacing:.16em;padding:4px 9px 3px;text-transform:uppercase}
.hero h3{font-family:Georgia,"Times New Roman",Times,serif;font-size:clamp(1.5rem,6.5vw,2.05rem);font-weight:900;line-height:1.13;margin:11px 0 9px;letter-spacing:-.005em}
.hero h3 a{text-decoration:none}
.hero-media,.card-media{margin:0 0 10px;overflow:hidden;background:var(--paper-2)}
.hero-media img,.card-media img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover}
.hero .dek{font-family:Georgia,"Times New Roman",Times,serif;font-size:1.03rem;line-height:1.5;color:var(--soft);margin:0 0 9px}
.meta{font-size:.64rem;font-weight:600;letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.meta b{color:var(--accent);font-weight:800}
.meta .dot{margin:0 3px}
.sub-une{display:grid;grid-template-columns:1fr;border-top:1px solid var(--hair);margin-top:14px}
.sub-une article{padding:12px 0;border-bottom:1px solid var(--hair)}
.sub-une article:last-child{border-bottom:none}
.sub-une h4{font-family:Georgia,"Times New Roman",Times,serif;font-size:1.04rem;font-weight:700;line-height:1.24;margin:0 0 5px}
.sub-une h4 a{text-decoration:none}
.sub-une p{margin:0 0 6px;font-size:.86rem;color:var(--soft)}
@media (min-width:600px){.sub-une{grid-template-columns:1fr 1fr;column-gap:20px}}
.stories{list-style:none;margin:0;padding:0}
.stories li{padding:11px 0 10px;border-bottom:1px solid var(--hair)}
.stories li:last-child{border-bottom:none;padding-bottom:2px}
.stories li.with-img{display:grid;grid-template-columns:minmax(0,1fr) 86px;gap:12px;align-items:start}
.stories .thumb{display:block;width:86px;height:86px;object-fit:cover;background:var(--paper-2)}
.stories .t{font-family:Georgia,"Times New Roman",Times,serif;font-size:1.04rem;font-weight:700;line-height:1.27;margin:0 0 4px}
.stories .t a{text-decoration:none}
.stories .t a:active{color:var(--accent)}
.stories p{margin:0 0 6px;font-size:.86rem;line-height:1.5;color:var(--soft)}
.price{display:inline-block;background:var(--accent);color:#fff;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;font-size:.7rem;font-weight:800;letter-spacing:.02em;padding:2px 6px 1px;border-radius:2px;margin-right:7px;vertical-align:2px;white-space:nowrap}
.dossier{background:var(--paper-2);border:1px solid var(--hair);border-top:4px solid var(--accent);padding:15px 16px 6px;margin-top:4px}
.dossier .label{display:inline-block;font-size:.62rem;font-weight:800;letter-spacing:.16em;text-transform:uppercase;color:var(--accent)}
.dossier h3{font-family:Georgia,"Times New Roman",Times,serif;font-size:1.38rem;font-weight:900;line-height:1.14;margin:7px 0 10px}
.dossier p{font-family:Georgia,"Times New Roman",Times,serif;font-size:.98rem;line-height:1.58;margin:0 0 11px;color:#2a251e}
.dossier p.lead::first-letter{float:left;font-family:Georgia,"Times New Roman",serif;font-size:3.05em;line-height:.8;font-weight:900;color:var(--accent);padding:3px 7px 0 0}
footer{margin-top:34px;border-top:3px double var(--rule);padding:16px 18px 34px;text-align:center;font-size:.74rem;line-height:1.55;color:var(--muted)}
footer .btn{display:inline-block;margin:0 4px 12px;padding:9px 16px 8px;border:1.5px solid var(--rule);font-size:.68rem;font-weight:800;letter-spacing:.14em;text-transform:uppercase;text-decoration:none;color:var(--ink)}
footer p{margin:0 auto 7px;max-width:34rem}
footer .sign{font-family:Georgia,"Times New Roman",serif;font-style:italic;color:var(--soft);font-size:.86rem}
.archive-list{list-style:none;margin:0;padding:0}
.archive-list li{display:flex;gap:12px;align-items:baseline;padding:11px 0;border-bottom:1px solid var(--hair)}
.archive-list .d{font-size:.64rem;font-weight:700;letter-spacing:.1em;text-transform:uppercase;color:var(--accent);white-space:nowrap}
.archive-list .t{font-family:Georgia,"Times New Roman",Times,serif;font-weight:700;font-size:.98rem;line-height:1.3}
.archive-list .t a{text-decoration:none}
.empty{font-style:italic;color:var(--muted);font-size:.9rem}
"""

FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E"
    "%3Ctext y='.9em' font-size='90'%3E%F0%9F%93%B0%3C/text%3E%3C/svg%3E"
)


def page_shell(title: str, description: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="fr">\n<head>\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        '<meta name="theme-color" content="#c8102e">\n'
        f"<title>{esc(title)}</title>\n"
        f'<meta name="description" content="{esc(description)}">\n'
        f'<link rel="icon" href="{FAVICON}">\n'
        f"<style>{CSS}</style>\n"
        "</head>\n<body>\n"
        f"{body}\n"
        "</body>\n</html>\n"
    )


def render_meta(item: dict, now: datetime) -> str:
    when = time_label(item["published"], now)
    dot = '<span class="dot">·</span>' if when else ""
    return f'<div class="meta"><b>{esc(item["source"])}</b>{dot}{esc(when)}</div>'


def img_attrs(src: str, eager: bool = False) -> str:
    loading = "eager" if eager else "lazy"
    return (
        f'src="{esc(src)}" alt="" loading="{loading}" decoding="async" '
        'referrerpolicy="no-referrer"'
    )


def render_stories(items: list[dict], now: datetime, show_price: bool = False) -> str:
    rows = []
    for it in items:
        price = f'<span class="price">{esc(it["price"])}</span>' if show_price and it.get("price") else ""
        summary = f'<p>{esc(it["summary"])}</p>' if it["summary"] else ""
        image = it.get("image") or ""
        thumb = ""
        li_cls = ""
        if image:
            thumb = (
                f'<img class="thumb" {img_attrs(image)} '
                'onerror="this.closest(\'li\').classList.remove(\'with-img\');this.remove()">'
            )
            li_cls = ' class="with-img"'
        rows.append(
            f"<li{li_cls}>"
            '<div class="body">'
            f'<h3 class="t"><a href="{esc(it["link"])}" target="_blank" rel="noopener">{price}{esc(it["title"])}</a></h3>'
            f"{summary}{render_meta(it, now)}"
            "</div>"
            f"{thumb}"
            "</li>"
        )
    return '<ul class="stories">' + "".join(rows) + "</ul>"


def render_hero(item: dict, now: datetime) -> str:
    dek = f'<p class="dek">{esc(item["summary"])}</p>' if item["summary"] else ""
    media = ""
    if item.get("image"):
        media = (
            '<figure class="hero-media">'
            f'<img {img_attrs(item["image"], eager=True)} onerror="this.parentNode.remove()">'
            "</figure>"
        )
    return (
        '<article class="hero">'
        '<span class="kicker">À la une</span>'
        f'<h3><a href="{esc(item["link"])}" target="_blank" rel="noopener">{esc(item["title"])}</a></h3>'
        f"{media}{dek}{render_meta(item, now)}"
        "</article>"
    )


def render_secondary(items: list[dict], now: datetime) -> str:
    if not items:
        return ""
    cards = []
    for it in items:
        summary = f'<p>{esc(it["summary"])}</p>' if it["summary"] else ""
        media = ""
        if it.get("image"):
            media = (
                '<figure class="card-media">'
                f'<img {img_attrs(it["image"])} onerror="this.parentNode.remove()">'
                "</figure>"
            )
        cards.append(
            "<article>"
            f"{media}"
            f'<h4><a href="{esc(it["link"])}" target="_blank" rel="noopener">{esc(it["title"])}</a></h4>'
            f"{summary}{render_meta(it, now)}"
            "</article>"
        )
    return '<div class="sub-une">' + "".join(cards) + "</div>"


def sec_head(sid: str, title: str, note: str = "") -> str:
    note_html = f'<span class="note">{esc(note)}</span>' if note else ""
    return f'<div class="sec-head"><span class="sq"></span><h2>{esc(title)}</h2>{note_html}</div>'


def count_note(items: list[dict]) -> str:
    n = len(items)
    return f"{n} article" + ("s" if n > 1 else "")


def render_dossier(dossier: dict) -> str:
    paragraphs = []
    for idx, text in enumerate(dossier["paragraphes"]):
        cls = ' class="lead"' if idx == 0 else ""
        paragraphs.append(f"<p{cls}>{esc(text)}</p>")
    return (
        '<div class="dossier">'
        f'<span class="label">Le dossier du jour · {esc(dossier["rubrique"])}</span>'
        f'<h3>{esc(dossier["titre"])}</h3>'
        + "".join(paragraphs)
        + "</div>"
    )


def render_issue(sections: dict, dossier: dict, today: date, numero: int, now: datetime,
                 sources_count: int, prefix: str = "") -> tuple[str, str]:
    """Renvoie (html, titre à la une)."""
    paris_now = now.astimezone(PARIS)
    date_fr = french_date(today)
    hero = sections["hero"]

    # Sommaire
    items_links = []
    if sections["nintendo"] or hero["category"] == "nintendo":
        n = len(sections["nintendo"]) + (1 if hero["category"] == "nintendo" else 0)
        items_links.append(f'<a href="#nintendo">Nintendo <span class="n">{n}</span></a>')
    if sections["jeux"] or hero["category"] == "jeux":
        n = len(sections["jeux"]) + (1 if hero["category"] == "jeux" else 0)
        items_links.append(f'<a href="#jeux">Jeux <span class="n">{n}</span></a>')
    if sections["tech"]:
        items_links.append(f'<a href="#tech">Tech <span class="n">{len(sections["tech"])}</span></a>')
    if sections["bonsplans"]:
        items_links.append(f'<a href="#bonsplans">Bons plans <span class="n">{len(sections["bonsplans"])}</span></a>')
    if sections["monde"]:
        items_links.append(f'<a href="#monde">Monde <span class="n">{len(sections["monde"])}</span></a>')
    items_links.append('<a href="#dossier">Dossier</a>')

    html_parts: list[str] = []
    html_parts.append('<div class="paper">')
    html_parts.append(
        '<header class="masthead">'
        f'<div class="topline"><span>Journal quotidien</span><span>N° {numero}</span></div>'
        '<h1>Le Réveil <span class="alt">Gamer</span></h1>'
        f'<p class="tagline">{esc(CONFIG.get("tagline", ""))}</p>'
        '<div class="dateline">'
        f"<span>{esc(date_fr)}</span>"
        '<span class="sep">◆</span><span>Édition du matin</span>'
        f'<span class="sep">◆</span><span>Mise à jour à {paris_now:%H}h{paris_now:%M}</span>'
        "</div>"
        "</header>"
    )
    html_parts.append('<nav class="sommaire">' + "".join(items_links) + "</nav>")
    html_parts.append("<main>")

    # La une
    html_parts.append('<section class="sec" id="une">')
    html_parts.append(sec_head("une", "La une", ""))
    html_parts.append(render_hero(hero, now))
    html_parts.append(render_secondary(sections["secondary"], now))
    html_parts.append("</section>")

    # Rubriques
    rubriques = [
        ("nintendo", "Nintendo", sections["nintendo"], False),
        ("jeux", "L'actu des jeux", sections["jeux"], False),
        ("tech", "Le point tech & consoles", sections["tech"], False),
        ("bonsplans", "Bons plans & offres", sections["bonsplans"], True),
        ("monde", "Dans le monde", sections["monde"], False),
    ]
    for sid, title, items, show_price in rubriques:
        if not items:
            continue
        html_parts.append(f'<section class="sec" id="{sid}">')
        html_parts.append(sec_head(sid, title, count_note(items)))
        html_parts.append(render_stories(items, now, show_price=show_price))
        html_parts.append("</section>")

    # Dossier du jour
    html_parts.append('<section class="sec" id="dossier">')
    html_parts.append(sec_head("dossier", "Le dossier du jour", "Info spéciale"))
    html_parts.append(render_dossier(dossier))
    html_parts.append("</section>")

    html_parts.append("</main>")
    html_parts.append(
        "<footer>"
        f'<a class="btn" href="{prefix}archive.html">Toutes les archives</a>'
        + (f'<a class="btn" href="{prefix}index.html">Dernière édition</a>' if prefix else "")
        + f'<p class="sign">« Le Réveil Gamer » — votre journal gaming du matin, servi par automatisation.</p>'
        f"<p>Édition n° {numero} du {esc(date_fr)}. Préparée automatiquement à partir de {sources_count} sources. "
        "Les titres et résumés appartiennent à leurs auteurs ; chaque article renvoie vers son site d'origine.</p>"
        "</footer>"
        "</div>"
    )

    title = f"Le Réveil Gamer — {date_fr}"
    description = f"Le journal gaming du matin : Nintendo, jeux, tech, bons plans et dossier du jour. {hero['title']}"
    return page_shell(title, truncate(description, 180), "".join(html_parts)), hero["title"]


def render_archive_page(issues: list[dict]) -> str:
    rows = []
    for issue in issues:
        d = date.fromisoformat(issue["date"])
        rows.append(
            "<li>"
            f'<span class="d">{esc(short_date(d))}</span>'
            f'<span class="t"><a href="{esc(issue["fichier"])}">N° {issue["numero"]} — {esc(issue["titre"])}</a></span>'
            "</li>"
        )
    listing = '<ul class="archive-list">' + "".join(rows) + "</ul>" if rows else '<p class="empty">Aucune édition pour le moment.</p>'
    body = (
        '<div class="paper">'
        '<header class="masthead">'
        f'<div class="topline"><span>Journal quotidien</span><span>{len(issues)} éditions</span></div>'
        '<h1>Archives</h1>'
        '<p class="tagline">Toutes les éditions du Réveil Gamer, de la plus récente à la plus ancienne.</p>'
        '<div class="dateline"><span>Toutes les éditions</span><span class="sep">◆</span><span>Le Réveil Gamer</span></div>'
        "</header>"
        "<main>"
        '<section class="sec">'
        + sec_head("archives", "Les éditions", count_note(issues).replace("article", "édition"))
        + listing
        + "</section></main>"
        "<footer>"
        '<a class="btn" href="index.html">Lire la dernière édition</a>'
        '<p class="sign">« Le Réveil Gamer » — un journal par jour, servi par automatisation.</p>'
        "</footer></div>"
    )
    return page_shell("Le Réveil Gamer — Archives", "Toutes les éditions du journal gaming du matin.", body)


# ---------------------------------------------------------------------------
# Dossier du jour (rotation)
# ---------------------------------------------------------------------------

def load_dossiers() -> list[dict]:
    path = ROOT / "data" / "dossiers.json"
    return json.loads(path.read_text("utf-8"))


def pick_dossier(dossiers: list[dict], today: date) -> dict:
    launch = date.fromisoformat(CONFIG.get("launch_date", today.isoformat()))
    return dossiers[(today - launch).days % len(dossiers)]


# ---------------------------------------------------------------------------
# Traduction en français des titres et des résumés des sources étrangères
# ---------------------------------------------------------------------------

TRANSLATION_CACHE_PATH = ROOT / "data" / "translations_cache.json"


def load_translation_cache() -> dict:
    try:
        return json.loads(TRANSLATION_CACHE_PATH.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_translation_cache(cache: dict) -> None:
    entries = list(cache.items())
    if len(entries) > 4000:
        entries = entries[-4000:]
    TRANSLATION_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    TRANSLATION_CACHE_PATH.write_text(json.dumps(dict(entries), ensure_ascii=False, indent=0) + "\n", "utf-8")


def cache_key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _http_json(url: str, timeout: int = 15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _translate_google(text: str, target: str) -> str:
    url = (
        "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&dt=t&tl="
        + urllib.parse.quote(target)
        + "&q="
        + urllib.parse.quote(text)
    )
    data = _http_json(url)
    return "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()


def _translate_mymemory(text: str, target: str) -> str:
    url = (
        "https://api.mymemory.translated.net/get?langpair="
        + urllib.parse.quote("en|" + target)
        + "&q="
        + urllib.parse.quote(text)
    )
    data = _http_json(url)
    out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
    if "MYMEMORY WARNING" in out.upper():
        return ""
    return out


def translate_text(text: str, target: str) -> str:
    """Traduit un texte court vers `target` (fr). Renvoie "" si aucun service ne répond."""
    for provider in (_translate_google, _translate_mymemory):
        try:
            out = provider(text, target)
            if out:
                return out
        except Exception:  # noqa: BLE001
            continue
    return ""


def translate_sections(sections: dict) -> tuple[int, int]:
    """Traduit les titres et les résumés des articles qui ne sont pas déjà dans la langue cible.

    Réglages dans config.json : `translate_titles_to` et `translate_summaries_to`
    ("fr" pour traduire en français, "" pour laisser la langue d'origine).
    """
    target_title = (CONFIG.get("translate_titles_to") or "").strip().lower()
    target_summary = (CONFIG.get("translate_summaries_to") or "").strip().lower()
    if not target_title and not target_summary:
        return 0, 0
    cache = load_translation_cache()
    keys = ("secondary", "nintendo", "jeux", "tech", "bonsplans", "monde")
    all_items = [sections["hero"]] + [it for key in keys for it in sections[key]]
    jobs: list[tuple[dict, str, str, str]] = []
    for it in all_items:
        lang = it.get("lang", "fr")
        if target_title and it.get("title") and lang != target_title:
            jobs.append((it, "title", it["title"], target_title))
        if target_summary and it.get("summary") and lang != target_summary:
            jobs.append((it, "summary", it["summary"], target_summary))
    if not jobs:
        return 0, 0

    def work(job: tuple[dict, str, str, str]) -> tuple[tuple[dict, str, str, str], str]:
        item, _field, text, target = job
        key = cache_key(f"{target}|{text}")
        if key in cache:
            return job, cache[key]
        out = translate_text(text, target)
        if out:
            cache[key] = out
        return job, out

    done = 0
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for (item, field, _text, _target), translated in ex.map(work, jobs):
            if translated:
                item[field] = translated
                done += 1
    save_translation_cache(cache)
    return done, len(jobs)


# ---------------------------------------------------------------------------
# Notification ntfy
# ---------------------------------------------------------------------------

def send_notification(headlines: list[str], today: date, numero: int) -> tuple[bool, str]:
    site = CONFIG["site_url"].rstrip("/")
    day_fr = french_date(today)
    lines = [f"• {truncate(t, 85)}" for t in headlines if t]
    message = (
        "☕ Bonjour ! Votre journal est prêt :\n\n"
        + "\n".join(lines)
        + "\n\n👉 Touchez la notification pour lire le journal complet."
    )
    payload = {
        "topic": CONFIG["ntfy_topic"],
        "title": f"📰 Le Réveil Gamer — {day_fr} (n° {numero})",
        "message": message,
        "tags": ["newspaper"],
        "priority": 4,
        "click": site + "/",
        "actions": [
            {"action": "view", "label": "Lire le journal", "url": site + "/", "clear": True},
            {"action": "view", "label": "Cette édition", "url": f"{site}/archives/{today.isoformat()}.html"},
            {"action": "view", "label": "Archives", "url": site + "/archive.html"},
        ],
    }
    req = urllib.request.Request(
        NTFY_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = resp.read().decode("utf-8", "ignore").strip()
            return 200 <= resp.status < 300, body
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def should_notify(now: datetime, today_iso: str, out_dir: Path, force: bool) -> tuple[bool, str]:
    if force:
        return True, "envoi forcé (test manuel)"
    flag = out_dir / ".last_notified"
    last = flag.read_text("utf-8").strip() if flag.exists() else ""
    if last == today_iso:
        return False, "notification déjà envoyée aujourd'hui"
    paris_now = now.astimezone(PARIS)
    hh, mm = CONFIG.get("notify_after", "07:40").split(":")
    threshold = int(hh) * 60 + int(mm)
    current = paris_now.hour * 60 + paris_now.minute
    if current < threshold:
        return False, f"trop tôt ({paris_now:%Hh%M} à Paris, envoi à partir de {CONFIG.get('notify_after', '07:40')})"
    return True, "heure prévue atteinte"


# ---------------------------------------------------------------------------
# Programme principal
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Génère Le Réveil Gamer et notifie le téléphone.")
    parser.add_argument("--now", help="date ISO pour simuler l'heure (ex. 2026-12-22T06:45:00Z)")
    parser.add_argument("--force-notify", action="store_true", help="envoyer la notification immédiatement")
    parser.add_argument("--no-notify", action="store_true", help="ne pas envoyer de notification")
    parser.add_argument("--out", default=str(ROOT / "docs"), help="dossier de sortie du site")
    args = parser.parse_args()

    out_dir = Path(args.out)
    now = datetime.fromisoformat(args.now.replace("Z", "+00:00")).astimezone(timezone.utc) if args.now else datetime.now(timezone.utc)
    now = now.replace(microsecond=0)
    paris_now = now.astimezone(PARIS)
    today = paris_now.date()
    today_iso = today.isoformat()

    print(f"[{now.isoformat()}] Construction du journal du {today_iso} (heure de Paris : {paris_now:%H:%M})")

    items, ok_feeds, failed_feeds = collect_items(now)
    print(f"{len(items)} articles retenus depuis {ok_feeds} flux ({failed_feeds} en échec)")
    if len(items) < 5:
        print("ERREUR : trop peu d'articles récupérés, le journal n'est pas généré.", file=sys.stderr)
        return 1

    sections = build_sections(items, now)
    if not sections:
        print("ERREUR : impossible de composer la une.", file=sys.stderr)
        return 1

    nb_translated, nb_to_translate = translate_sections(sections)
    if nb_to_translate:
        print(f"Titres et résumés traduits en français : {nb_translated}/{nb_to_translate}")

    dossiers = load_dossiers()
    dossier = pick_dossier(dossiers, today)
    launch = date.fromisoformat(CONFIG.get("launch_date", today_iso))
    numero = max(1, (today - launch).days + 1)
    sources_count = len(CONFIG["feeds"])

    site = CONFIG["site_url"].rstrip("/")

    # Page d'accueil (dernière édition)
    index_html, hero_title = render_issue(sections, dossier, today, numero, now, sources_count, prefix="")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".nojekyll").write_text("", "utf-8")
    (out_dir / "index.html").write_text(index_html, "utf-8")

    # Édition datée (archive)
    archives_dir = out_dir / "archives"
    archives_dir.mkdir(exist_ok=True)
    archive_html, _ = render_issue(sections, dossier, today, numero, now, sources_count, prefix="../")
    (archives_dir / f"{today_iso}.html").write_text(archive_html, "utf-8")

    # Liste des éditions
    issues_path = out_dir / "issues.json"
    issues: list[dict] = []
    if issues_path.exists():
        try:
            issues = json.loads(issues_path.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            issues = []
    issues = [i for i in issues if i.get("date") != today_iso and i.get("fichier") != f"archives/{today_iso}.html"]
    issues.append({
        "date": today_iso,
        "numero": numero,
        "titre": hero_title,
        "fichier": f"archives/{today_iso}.html",
        "sources": sources_count,
    })
    issues.sort(key=lambda i: i["date"], reverse=True)
    limit = int(CONFIG.get("archive_limit", 90))
    kept, dropped = issues[:limit], issues[limit:]
    for old in dropped:
        try:
            (out_dir / old["fichier"]).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    issues_path.write_text(json.dumps(kept, ensure_ascii=False, indent=1) + "\n", "utf-8")
    (out_dir / "archive.html").write_text(render_archive_page(kept), "utf-8")

    counts = {k: len(v) for k, v in sections.items() if isinstance(v, list)}
    print("Rubriques : " + ", ".join(f"{k}={v}" for k, v in counts.items()) + f" | héros : {hero_title!r}")
    print(f"Journal écrit dans {out_dir} (édition n° {numero})")

    # Notification
    if args.no_notify:
        print("Notification ignorée (--no-notify).")
        return 0

    force = args.force_notify or os.environ.get("FORCE_NOTIFY") == "1"
    notify, reason = should_notify(now, today_iso, out_dir, force)
    if not notify:
        print(f"Pas de notification : {reason}.")
        return 0

    headlines = [hero_title]
    if sections["secondary"]:
        headlines.append(sections["secondary"][0]["title"])
    extra = sections["nintendo"] or sections["jeux"]
    if extra:
        headlines.append(extra[0]["title"])

    ok, detail = send_notification(headlines[:3], today, numero)
    if ok:
        (out_dir / ".last_notified").write_text(today_iso + "\n", "utf-8")
        print(f"Notification envoyée sur le sujet « {CONFIG['ntfy_topic']} » ({reason}).")
    else:
        print(f"::warning::Notification non envoyée ({detail}). Nouvel essai à la prochaine exécution.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
