#!/usr/bin/env python3
"""Stage 2027: raccolta giornaliera di offerte di summer internship da fonti ufficiali.

Uso:
    python scraper/scrape.py                  # esecuzione completa (richiede rete)
    python scraper/scrape.py --offline        # solo lead manuali, nessuna richiesta di rete

Legge:   data/sources.json, data/manual_leads.json
Scrive:  site/data/offers.json  (letto dalla dashboard)
         build/new_offers.md    (solo se ci sono offerte nuove, usato per l'avviso)

Usa solo la libreria standard di Python. Per le pagine HTML controlla robots.txt
e salta i siti che non consentono l'accesso automatico.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib import error, parse, request, robotparser

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "data" / "sources.json"
MANUAL_FILE = ROOT / "data" / "manual_leads.json"
OUT_FILE = ROOT / "site" / "data" / "offers.json"

UA = "stage-2027-tracker/1.0 (ricerca personale di stage; accesso rispettoso, 1 volta al giorno)"
CLOSED_KEEP_DAYS = 45
CLOSE_AFTER_DAYS = 3  # giorni di assenza prima di considerare chiusa un'offerta

# ---------------------------------------------------------------- riconoscimento

INTERN_RE = re.compile(
    r"\b(intern|interns|internship|internships|stage|stages|stagista|stagiaire|praktikum|praktikant|"
    r"summer analyst|summer associate|summer program(?:me)?|summer placement|werkstudent|"
    r"tirocinio|tirocini|tirocinante)\b",
    re.I,
)
# graduate programme e percorsi d'ingresso per neolaureati (contratto a tempo pieno, di solito 12-24 mesi)
GRAD_RE = re.compile(
    r"\b(graduates?|trainee(?:ship)?s?|traineeprogramm\w*|management trainee|neolaureat\w*|"
    r"(?:full[- ]time|new|campus|graduate)\s+analysts?|analyst\s+(?:program(?:me)?|class|development)|"
    r"associate\s+program(?:me)?|rotational\s+(?:program(?:me)?|analyst|scheme)|early\s+careers?\s+program(?:me)?|"
    r"(?:young|junior)\s+(?:talent|professional)s?\s+program(?:me)?|talent\s+program(?:me)?|career\s+starter|"
    r"programma\s+(?:graduate|giovani|trainee)|berufseinst\w*|hochschulabsolvent\w*|absolvent\w*|einsteigerprogramm\w*|"
    r"jeunes?\s+diplômé\w*)\b",
    re.I,
)
START_RE = re.compile(
    r"(?:(?:start(?:s|ing)?|intake|class of|cohort|beginning|inizio|partenza|einstieg|eintritt|ab|from|dal)\b[^.\n]{0,40}?"
    r"|(?:january|february|march|april|may|june|july|august|september|october|november|december|autumn|fall|spring|"
    r"gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre|autunno|"
    r"januar|februar|märz|juni|juli|oktober|dezember|herbst)\s+)(20[2-3]\d)",
    re.I,
)


def job_kind(title: str, commitment: str = "") -> str:
    """"stage" per gli stage, "graduate" per i graduate programme, "" per tutto il resto.
    Se compaiono entrambe le parole (es. "Graduate Internship") vince lo stage."""
    text = f"{title} {commitment}"
    if INTERN_RE.search(text):
        return "stage"
    if GRAD_RE.search(text):
        return "graduate"
    return ""


def is_target(text: str) -> bool:
    return bool(INTERN_RE.search(text) or GRAD_RE.search(text))
LUGANO_RE = re.compile(r"\b(lugano|ticino|bellinzona|locarno|chiasso|mendrisio|massagno|paradiso|manno)\b", re.I)
MILANO_RE = re.compile(r"\b(milan|milano|mailand)\b", re.I)
CH_RE = re.compile(
    r"\b(switzerland|schweiz|svizzera|suisse|zurich|zürich|zurigo|geneva|genève|ginevra|genf|basel|basilea|"
    r"bern|berna|lausanne|losanna|zug|zugo|baar|pfäffikon|pfaffikon|lucerne|luzern|st\.? gallen|winterthur|"
    r"gland|nyon)\b",
    re.I,
)
REL_RE = re.compile(
    r"(financ|invest|bank|wealth|asset|portfolio|equity|credit|treasur|valuation|m&a|capital|venture|"
    r"private (?:equity|banking)|risk|quant|trading|markets|fund|advis|analyst|fintech|payment|"
    r"finanz|investiment|banc|gestione)",
    re.I,
)

DUR_RE = re.compile(
    r"(\d{1,2})(?:\s*(?:-|–|to|a|bis)\s*(\d{1,2}))?[\s-]*"
    r"(months?|mesi|mese|monate|monaten|monat|mois|weeks?|settimane|settimana|wochen|woche|semaines?)\b",
    re.I,
)
DUR_CONTEXT_RE = re.compile(
    r"(intern|stage|duration|durata|programme|program|placement|period|periodo|dauer|dura|lasting|lasts)", re.I
)
SUMMER_RE = re.compile(
    r"(summer\s+(?:intern|analyst|associate|program|placement|20\d\d)|summer\s*20\d\d|estate\s+20\d\d|"
    r"stage\s+estiv|sommerpraktik|giugno|june|luglio|july)",
    re.I,
)
NOT_SUMMER_RE = re.compile(
    r"(off[- ]cycle|"
    r"(?:start(?:s|ing)?|begin(?:s|ning)?|from|dal|ab|inizio|partenza)\s*(?:date\s*)?(?:in\s+|of\s+|:)?\s*"
    r"(?:early\s+)?(?:january|february|march|april|gennaio|febbraio|marzo|aprile|januar|februar|märz)\b)",
    re.I,
)
PROCESS_RE = re.compile(
    r"(assessment|interview|colloqui|colloquio|case study|hirevue|online test|test online|video interview|"
    r"assessment centre|assessment center|psychometric)",
    re.I,
)
DEADLINE_KW_RE = re.compile(
    r"(deadline|apply (?:by|before)|applications? (?:close|closes|closing|due|until)|closing date|scadenza|"
    r"candidature? (?:entro|fino al|chiud\w+)|entro il|bewerbungsfrist|bewerben sie sich bis|date limite)",
    re.I,
)

MONTHS = {
    "january": 1, "jan": 1, "gennaio": 1, "januar": 1, "janvier": 1,
    "february": 2, "feb": 2, "febbraio": 2, "februar": 2, "février": 2,
    "march": 3, "mar": 3, "marzo": 3, "märz": 3, "mars": 3,
    "april": 4, "apr": 4, "aprile": 4, "avril": 4,
    "may": 5, "maggio": 5, "mai": 5,
    "june": 6, "jun": 6, "giugno": 6, "juni": 6, "juin": 6,
    "july": 7, "jul": 7, "luglio": 7, "juli": 7, "juillet": 7,
    "august": 8, "aug": 8, "agosto": 8, "août": 8,
    "september": 9, "sep": 9, "sept": 9, "settembre": 9, "septembre": 9,
    "october": 10, "oct": 10, "ottobre": 10, "oktober": 10, "octobre": 10,
    "november": 11, "nov": 11, "novembre": 11,
    "december": 12, "dec": 12, "dicembre": 12, "dezember": 12, "décembre": 12,
}
DATE_PATTERNS = [
    (re.compile(r"(\d{4})-(\d{2})-(\d{2})"), "ymd"),
    (re.compile(r"(\d{1,2})(?:st|nd|rd|th|°)?\s+(?:of\s+)?([A-Za-zÀ-ÿ]+)\.?,?\s+(\d{4})"), "dmy"),
    (re.compile(r"([A-Za-zÀ-ÿ]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})"), "mdy"),
    (re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})"), "dmy_num"),
]


def parse_date(text: str) -> str | None:
    """Primo giorno trovato nel testo, come YYYY-MM-DD, oppure None."""
    best = None
    for pattern, kind in DATE_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        try:
            if kind == "ymd":
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            elif kind == "dmy":
                d, mo, y = int(m.group(1)), MONTHS.get(m.group(2).lower()), int(m.group(3))
            elif kind == "mdy":
                mo, d, y = MONTHS.get(m.group(1).lower()), int(m.group(2)), int(m.group(3))
            else:
                d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if not mo:
                continue
            value = dt.date(y, mo, d).isoformat()
        except (ValueError, TypeError):
            continue
        if best is None or m.start() < best[0]:
            best = (m.start(), value)
    return best[1] if best else None


def extract_deadline(text: str) -> str | None:
    for m in DEADLINE_KW_RE.finditer(text):
        found = parse_date(text[m.end(): m.end() + 90])
        if found:
            return found
    return None


def parse_durations(text: str, require_context: bool = True) -> list[float]:
    """Durate in mesi citate nel testo. Con require_context ignora numeri lontani da parole come 'stage'."""
    out: list[float] = []
    for m in DUR_RE.finditer(text):
        unit = m.group(3).lower()
        weeks = unit.startswith(("week", "settiman", "woche", "semain"))
        if require_context:
            ctx = text[max(0, m.start() - 80): m.end() + 80]
            if not DUR_CONTEXT_RE.search(ctx):
                continue
        for raw in (m.group(1), m.group(2)):
            if raw is None:
                continue
            v = int(raw)
            if weeks:
                if 3 <= v <= 52:
                    out.append(round(v / 4.345, 1))
            elif 1 <= v <= 24:
                out.append(float(v))
    return out


def duration_ok(months: list[float]) -> bool | None:
    if not months:
        return None
    if max(months) <= 3.05:
        return True
    if min(months) > 3.05:
        return False
    return None


def season_ok(text: str) -> bool | None:
    if NOT_SUMMER_RE.search(text) and not re.search(r"summer\s+(?:intern|analyst|associate|program)", text, re.I):
        return False
    if SUMMER_RE.search(text):
        return True
    return None


def location_class(location: str) -> str:
    if not location.strip() or re.match(r"^\s*\d+\s+(?:locations?|sedi|standorte)\s*$", location, re.I):
        return "sconosciuta"  # Workday: "2 Locations" finché non si legge il dettaglio
    if LUGANO_RE.search(location):
        return "lugano"
    if MILANO_RE.search(location):
        return "milano"
    if CH_RE.search(location):
        return "svizzera"
    return "fuori"


FINANCE_CATEGORIES = {"banca", "asset_management", "vc_pe", "family_office"}
NON_FIN_RE = re.compile(
    r"(software|engineer|developer|devops|sviluppator|designer|\bhr\b|human resources|recruit|legal|counsel|"
    r"marketing|communication|facilit|\bit support\b|cyber|infrastructure|data engineer|security|legali|"
    r"contenzioso|events?\b)",
    re.I,
)


def relevance(title: str, description: str, category: str = "") -> str:
    if REL_RE.search(title):
        return "alta"
    hits = {m.group(0).lower() for m in REL_RE.finditer(description[:1500])}
    if len(hits) >= 3:
        return "media"
    # uno stage generico presso una banca o un fondo e' comunque un ruolo di finanza,
    # a meno che il titolo indichi chiaramente un altro mestiere
    if category in FINANCE_CATEGORIES and not NON_FIN_RE.search(title):
        return "media"
    return "bassa"


def extract_process(text: str, limit: int = 2) -> str:
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
    picked = []
    for s in sentences:
        s = s.strip()
        if 15 <= len(s) <= 300 and PROCESS_RE.search(s):
            picked.append(s)
        if len(picked) >= limit:
            break
    return " ".join(picked)


def summarize(text: str, limit: int = 280) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut + "…"


def classify(raw: dict) -> dict:
    """Aggiunge a un'offerta grezza i campi calcolati e il verdetto (match / check / excluded)."""
    title = raw.get("title", "")
    location = raw.get("location", "")
    description = raw.get("description", "")
    explicit = " ".join(filter(None, [raw.get("duration_text"), raw.get("period_text")]))
    blob = " ".join(filter(None, [title, raw.get("commitment", ""), description, explicit, raw.get("summary", "")]))

    months = parse_durations(blob)
    if raw.get("duration_text"):
        months = parse_durations(raw["duration_text"], require_context=False) or months
    kind = raw.get("kind") or ("stage" if raw.get("force_intern") else job_kind(title, raw.get("commitment", "")))
    if kind == "graduate":
        return classify_graduate(raw, title, location, description, explicit, blob, months)
    d_ok = duration_ok(months)
    assumed = False
    if d_ok is None and not months and raw.get("assume_months"):
        # la fonte dichiara una durata tipica (es. stage extracurriculari Intesa: 6 mesi) e l'annuncio non dice altro
        months, assumed = [float(raw["assume_months"])], True
        d_ok = duration_ok(months)
    s_ok = season_ok(" ".join(filter(None, [title, explicit, description[:3000]])))
    loc = location_class(location)
    is_intern = kind == "stage"

    excluded = []
    if not is_intern:
        excluded.append("non è uno stage né un graduate programme")
    if loc == "fuori":
        excluded.append(f"sede fuori criteri ({location})")
    if d_ok is False:
        label = "presunta (tipica della fonte)" if assumed else "oltre i 3 mesi"
        excluded.append(f"durata {label}: " + "/".join(f"{m:g}" for m in months) + " mesi")
    if s_ok is False:
        excluded.append("partenza non estiva")

    unknown = []
    if loc == "sconosciuta":
        unknown.append("sede da verificare")
    if d_ok is None:
        unknown.append("durata non indicata o ambigua")
    if s_ok is None:
        unknown.append("periodo non indicato")

    verdict = "excluded" if excluded else ("match" if not unknown else "check")
    return {
        "kind": "stage" if is_intern else "",
        "location_class": loc,
        "duration_months": sorted(set(months)),
        "duration_ok": d_ok,
        "summer_ok": s_ok,
        "relevance": "media" if raw.get("category") == "tech" else relevance(title, description, raw.get("category", "")),
        "verdict": verdict,
        "reasons": excluded if excluded else unknown,
    }


def classify_graduate(raw: dict, title: str, location: str, description: str, explicit: str, blob: str, months: list[float]) -> dict:
    """Graduate programme: contano la sede (Svizzera o Milano) e che sia un ruolo d'ingresso.
    Durata e periodo estivo non si applicano; l'anno di partenza viene solo mostrato."""
    loc = location_class(location)
    starts = sorted({int(y) for y in START_RE.findall(" ".join(filter(None, [title, explicit, description[:4000]])))})
    excluded, unknown = [], []
    if loc == "fuori":
        excluded.append(f"sede fuori criteri ({location})")
    if re.search(r"\b(experienced|senior|lateral|vice president|director|\d+\+?\s*years? of (?:professional )?experience)\b", title, re.I):
        excluded.append("richiede esperienza: non è un programma per neolaureati")
    if loc == "sconosciuta":
        unknown.append("sede da verificare")
    verdict = "excluded" if excluded else ("match" if not unknown else "check")
    return {
        "kind": "graduate",
        "location_class": loc,
        "duration_months": sorted(set(months)),
        "duration_ok": None,
        "summer_ok": None,
        "start_years": starts,
        "relevance": "media" if raw.get("category") == "tech" else relevance(title, description, raw.get("category", "")),
        "verdict": verdict,
        "reasons": excluded if excluded else unknown,
    }


# ---------------------------------------------------------------- rete e HTML


class Blocked(Exception):
    """robots.txt non consente l'accesso automatico."""


def http_get(url: str, timeout: int = 25, data: bytes | None = None, headers: dict | None = None, retries: int = 2) -> str:
    """GET/POST con nuovi tentativi su 429/502/503/504 (es. Workday di Julius Baer risponde spesso 429)."""
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.8,it;q=0.6", **(headers or {})}
    for attempt in range(retries + 1):
        req = request.Request(url, data=data, headers=hdrs)
        try:
            with request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(5_000_000)
                charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
        except error.HTTPError as e:
            if e.code not in (429, 502, 503, 504) or attempt == retries:
                raise
            wait = e.headers.get("Retry-After", "")
            time.sleep(min(int(wait), 90) if wait.isdigit() else min(15 * 2 ** attempt, 90))
    raise RuntimeError("non raggiungibile")  # non si arriva mai qui


_robots: dict[str, robotparser.RobotFileParser | None] = {}


def allowed_by_robots(url: str) -> bool:
    p = parse.urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = robotparser.RobotFileParser()
        try:
            rp.parse(http_get(base + "/robots.txt", timeout=10).splitlines())
            _robots[base] = rp
        except Exception:
            _robots[base] = None  # robots.txt non raggiungibile: si procede
    rp = _robots[base]
    return True if rp is None else rp.can_fetch(UA, url)


class _TextParser(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _TextParser()
    parser.feed(markup or "")
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, re.sub(r"\s+", " ", "".join(self._text)).strip()))
            self._href = None


def extract_links(markup: str, base_url: str) -> list[tuple[str, str]]:
    parser = _LinkParser()
    parser.feed(markup)
    out = []
    for href, text in parser.links:
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        out.append((parse.urljoin(base_url, href), text))
    return out


# ---------------------------------------------------------------- adattatori per fonte
# Ogni adattatore restituisce una lista di dict con: title, location, url, published, description, ext_id


def fetch_greenhouse(src: dict) -> list[dict]:
    token = src["params"]["token"]
    data = json.loads(http_get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"))
    out = []
    for j in data.get("jobs", []):
        out.append({
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "url": j.get("absolute_url", ""),
            "published": (j.get("first_published") or j.get("updated_at") or "")[:10],
            "deadline": (j.get("application_deadline") or "")[:10] or None,
            "description": html_to_text(html.unescape(j.get("content") or "")),
            "ext_id": str(j.get("id", "")),
        })
    return out


def fetch_lever(src: dict) -> list[dict]:
    company = src["params"]["company"]
    data = json.loads(http_get(f"https://api.lever.co/v0/postings/{company}?mode=json"))
    out = []
    for j in data:
        cats = j.get("categories") or {}
        desc = j.get("descriptionPlain") or html_to_text(j.get("description") or "")
        for block in j.get("lists") or []:
            desc += "\n" + block.get("text", "") + ": " + html_to_text(block.get("content", ""))
        created = j.get("createdAt")
        published = dt.datetime.fromtimestamp(created / 1000, tz=dt.timezone.utc).date().isoformat() if created else ""
        out.append({
            "title": j.get("text", ""),
            "commitment": cats.get("commitment", ""),
            "location": cats.get("location") or ", ".join(cats.get("allLocations") or []),
            "url": j.get("hostedUrl", ""),
            "published": published,
            "description": desc,
            "ext_id": j.get("id", ""),
        })
    return out


def fetch_recruitee(src: dict) -> list[dict]:
    company = src["params"]["company"]
    data = json.loads(http_get(f"https://{company}.recruitee.com/api/offers/"))
    out = []
    for j in data.get("offers", []):
        loc = j.get("location") or ", ".join(filter(None, [j.get("city"), j.get("country")]))
        out.append({
            "title": j.get("title", ""),
            "commitment": str(j.get("employment_type_code") or j.get("employment_type") or ""),
            "location": loc,
            "url": j.get("careers_url", ""),
            "published": (j.get("published_at") or "")[:10],
            "description": html_to_text((j.get("description") or "") + "\n" + (j.get("requirements") or "")),
            "ext_id": str(j.get("id", "")),
        })
    return out


def fetch_workday(src: dict) -> list[dict]:
    p = src["params"]
    host, tenant, site = p["host"], p["tenant"], p["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    # Workday limita le richieste (429) dagli indirizzi condivisi di GitHub: più tentativi, pause più lunghe
    jh = {"Content-Type": "application/json", "Accept": "application/json",
          "Origin": f"https://{host}", "Referer": f"https://{host}/en-US/{site}"}
    out, seen = [], set()
    # la ricerca Workday è "sfumata": "intern" restituisce anche ruoli normali; si filtra dopo
    for term in p.get("searches") or [p.get("search", "intern")]:
        offset = 0
        for _ in range(5):
            body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term})
            data = json.loads(http_get(api, data=body.encode(), headers=jh, retries=4))
            posts = data.get("jobPostings", [])
            for j in posts:
                path = j.get("externalPath", "")
                if path in seen:
                    continue
                seen.add(path)
                out.append({
                    "title": j.get("title", ""),
                    "location": j.get("locationsText", ""),
                    "url": f"https://{host}/en-US/{site}{path}",
                    "published": "",
                    "description": " ".join(j.get("bulletFields") or []),
                    "ext_id": path,
                })
            offset += 20
            if not posts or offset >= data.get("total", 0):
                break
            time.sleep(2)
    # dettaglio solo per gli annunci che sembrano stage: descrizione completa, sede, data di pubblicazione
    for item in out:
        if not is_target(item["title"]) or location_class(item["location"] or "") == "fuori":
            continue  # il dettaglio serve solo per gli annunci che possono rientrare nei criteri
        try:
            time.sleep(2)
            info = json.loads(http_get(f"https://{host}/wday/cxs/{tenant}/{site}{item['ext_id']}", headers={k: v for k, v in jh.items() if k != "Content-Type"}))
            info = info.get("jobPostingInfo") or {}
            item["description"] = html_to_text(info.get("jobDescription") or "") or item["description"]
            extra = [info.get("location", "")] + list(info.get("additionalLocations") or [])
            if item["location"] in ("", None) or re.match(r"^\d+ Locations?$", item["location"] or ""):
                item["location"] = ", ".join(x for x in extra if x)
            item["published"] = (info.get("startDate") or "")[:10]
            if info.get("timeType"):
                item["commitment"] = info["timeType"]
        except Exception:
            pass  # resta l'annuncio con i dati dell'elenco
    return out


def fetch_smartrecruiters(src: dict) -> list[dict]:
    company = src["params"]["company"]
    api = f"https://api.smartrecruiters.com/v1/companies/{company}/postings"
    out, offset = [], 0
    for _ in range(10):
        data = json.loads(http_get(f"{api}?limit=100&offset={offset}"))
        for j in data.get("content", []):
            loc = j.get("location") or {}
            level = (j.get("experienceLevel") or {}).get("label", "")
            etype = (j.get("typeOfEmployment") or {}).get("label", "")
            out.append({
                "title": j.get("name", ""),
                "commitment": " ".join(filter(None, [level, etype])),
                "location": loc.get("fullLocation") or ", ".join(filter(None, [loc.get("city"), loc.get("country")])),
                "url": f"https://jobs.smartrecruiters.com/{company}/{j.get('id', '')}",
                "published": (j.get("releasedDate") or "")[:10],
                "description": "",
                "ext_id": str(j.get("id", "")),
            })
        offset += 100
        if offset >= data.get("totalFound", 0):
            break
    for item in out:
        if not (is_target(item["title"]) or is_target(item["commitment"])):
            continue
        try:
            time.sleep(0.5)
            d = json.loads(http_get(f"{api}/{item['ext_id']}"))
            sections = ((d.get("jobAd") or {}).get("sections") or {}).values()
            item["description"] = html_to_text("\n".join(s.get("text", "") for s in sections if isinstance(s, dict)))
        except Exception:
            pass
    return out


def fetch_workable(src: dict) -> list[dict]:
    account = src["params"]["account"]
    data = json.loads(http_get(f"https://apply.workable.com/api/v1/widget/accounts/{account}?details=true"))
    out = []
    for j in data.get("jobs", []):
        locs = j.get("locations") or []
        loc = ", ".join(filter(None, [j.get("city"), j.get("country")])) or "; ".join(
            ", ".join(filter(None, [l.get("city"), l.get("country")])) for l in locs)
        out.append({
            "title": j.get("title", ""),
            "commitment": j.get("employment_type", ""),
            "location": loc,
            "url": j.get("url") or j.get("shortlink") or f"https://apply.workable.com/{account}/j/{j.get('shortcode', '')}/",
            "published": (j.get("published_on") or j.get("created_at") or "")[:10],
            "description": html_to_text(j.get("description") or ""),
            "ext_id": str(j.get("shortcode") or j.get("code") or j.get("url", "")),
        })
    return out


def fetch_ashby(src: dict) -> list[dict]:
    board = src["params"]["board"]
    data = json.loads(http_get(f"https://api.ashbyhq.com/posting-api/job-board/{board}"))
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")] + [l.get("location", "") for l in j.get("secondaryLocations") or []]
        out.append({
            "title": j.get("title", ""),
            "commitment": j.get("employmentType", ""),
            "location": "; ".join(x for x in locs if x),
            "url": j.get("jobUrl", ""),
            "published": (j.get("publishedAt") or "")[:10],
            "description": j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or ""),
            "ext_id": str(j.get("id", "")),
        })
    return out


def guess_location(text: str) -> str:
    head = text[:2500]
    for regex in (LUGANO_RE, MILANO_RE, CH_RE):
        m = regex.search(head)
        if m:
            return m.group(0)
    return ""


def is_job_link(href: str, text: str, list_url: str, pattern: str = "") -> bool:
    """Scarta i link di navigazione (cambio lingua, ordinamento, filtri) che contengono la parola cercata solo
    perché ripetono la query della pagina, es. ?q=stage&locale=en_US. Con `pattern` (regex sul percorso,
    es. "/job/") tiene solo i link che lo rispettano."""
    href_p, list_p = parse.urlparse(href), parse.urlparse(list_url)
    if pattern:
        return bool(re.search(pattern, href_p.path))
    if href_p.netloc == list_p.netloc and href_p.path == list_p.path:
        return False  # stessa pagina con altri parametri
    path = parse.unquote(href_p.path)
    return is_target(text) or is_target(path)


def location_from_url(url: str) -> str:
    """Molti portali (es. SuccessFactors di Intesa) mettono la città nel percorso: /job/Milano-Titolo/123/."""
    raw_path = parse.unquote(parse.urlparse(url).path)
    path = raw_path.replace("-", " ").replace("_", " ")
    m = re.search(r"/job/([^/]+)/", raw_path)
    if m:
        first = m.group(1).split("-")[0]
        if first and first[0].isupper():
            return first
    return guess_location(path)


def fetch_html_links(src: dict) -> list[dict]:
    """Legge una o più pagine di elenco (params.url oppure params.urls) e ne estrae i link agli annunci."""
    p = src["params"]
    urls = p.get("urls") or [p["url"]]
    seen, items = set(), []
    for url in urls:
        if not allowed_by_robots(url):
            raise Blocked("robots.txt non consente l'accesso automatico")
        page = http_get(url)
        for href, text in extract_links(page, url):
            href = href.split("#")[0]
            if href in seen or not is_job_link(href, text, url, p.get("link_pattern", "")):
                continue
            if not is_target(text + " " + parse.unquote(href)):
                continue
            seen.add(href)
            items.append((href, text))
        if len(urls) > 1:
            time.sleep(1)
    out = []
    for href, text in items[: p.get("limit", 40)]:
        item = {"title": text or "Stage", "location": location_from_url(href), "url": href,
                "published": "", "description": "", "ext_id": href}
        if p.get("detail", True):
            try:
                if not allowed_by_robots(href):
                    raise Blocked("robots")
                time.sleep(0.7)
                body = html_to_text(http_get(href))
                item["description"] = body[:6000]
                item["location"] = item["location"] or guess_location(body)  # la sede nell'URL è più affidabile
            except Exception as e:
                item["detail_error"] = type(e).__name__
        out.append(item)
    return out


ADAPTERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "recruitee": fetch_recruitee,
    "workday": fetch_workday,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
    "ashby": fetch_ashby,
    "html_links": fetch_html_links,
}


# ---------------------------------------------------------------- pipeline


def offer_id(source_id: str, key: str) -> str:
    return hashlib.sha1(f"{source_id}|{key}".encode()).hexdigest()[:12]


def build_offer(raw: dict, src: dict, origin: str, today: str) -> dict:
    description = raw.get("description", "")
    deadline = raw.get("deadline") or extract_deadline(description)
    offer = {
        "id": offer_id(src["id"], raw.get("ext_id") or raw.get("url") or raw.get("title", "")),
        "source_id": src["id"],
        "origin": origin,
        "company": raw.get("company") or src["name"],
        "category": src.get("category", "altro"),
        "title": raw.get("title", "").strip(),
        "location": raw.get("location", "").strip(),
        "url": raw.get("url", ""),
        "published": raw.get("published") or None,
        "deadline": deadline,
        "deadline_note": raw.get("deadline_note", ""),
        "duration_text": raw.get("duration_text", ""),
        "period_text": raw.get("period_text", ""),
        "process_text": raw.get("process_text") or extract_process(description),
        "requirements": raw.get("requirements", ""),
        "summary": raw.get("summary") or summarize(description),
        "description": description[:1800],
        "confidence": raw.get("confidence", ""),
        "checked_on": raw.get("checked_on", today if origin == "auto" else ""),
    }
    if raw.get("detail_error"):
        offer["detail_error"] = raw["detail_error"]
    assume = (src.get("params") or {}).get("assume_months")
    offer.update(classify({**raw, "title": offer["title"], "location": offer["location"], "description": description,
                           "assume_months": raw.get("assume_months") or assume}))
    if offer.get("kind") == "graduate" and not offer["period_text"] and offer.get("start_years"):
        offer["period_text"] = "Partenza " + " / ".join(str(y) for y in offer["start_years"])
    return offer


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def run(offline: bool, today: str | None = None) -> dict:
    today = today or dt.date.today().isoformat()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    sources = load_json(SOURCES_FILE, {"sources": []})["sources"]
    manual = load_json(MANUAL_FILE, {"leads": []})["leads"]
    previous = load_json(OUT_FILE, {})
    prev_offers = {o["id"]: o for o in previous.get("offers", [])}

    offers: dict[str, dict] = {}
    excluded: dict[str, dict] = {}
    statuses = []
    ok_sources = set()

    for src in sources:
        status = {k: src.get(k) for k in ("id", "name", "category", "city", "type", "careers_url", "verified", "note", "opens_hint")}
        status.update({"count": 0, "error": "", "checked_at": now})
        adapter = ADAPTERS.get(src["type"])
        if src["type"] == "manual" or not src.get("enabled", True):
            status["run"] = "manuale"
        elif adapter is None:
            status["run"] = "errore"
            status["error"] = f"tipo di fonte sconosciuto: {src['type']}"
        elif offline:
            status["run"] = "non eseguita"
        else:
            try:
                raws = adapter(src)
                ok_sources.add(src["id"])
                status["run"] = "ok"
                status["count"] = len(raws)
                for raw in raws:
                    o = build_offer(raw, src, "auto", today)
                    (excluded if o["verdict"] == "excluded" else offers)[o["id"]] = o
            except Blocked as e:
                status["run"] = "bloccata"
                status["error"] = str(e)
            except Exception as e:  # una fonte rotta non deve fermare le altre
                status["run"] = "errore"
                status["error"] = f"{type(e).__name__}: {e}"[:300]
            time.sleep(5 if src["type"] == "workday" else 0.5)
        statuses.append(status)

    src_by_id = {s["id"]: s for s in sources}
    for lead in manual:
        src = src_by_id.get(lead.get("source_id"), {"id": lead.get("source_id", "manuale"), "name": lead["company"], "category": lead.get("category", "altro")})
        src = {**src, "category": lead.get("category", src.get("category", "altro")), "name": lead["company"]}
        key = lead.get("key") or lead["url"] + "|" + lead.get("location", "")
        o = build_offer({**lead, "ext_id": key}, src, "manuale", today)  # lead["kind"] = "graduate" per i programmi
        (excluded if o["verdict"] == "excluded" else offers)[o["id"]] = o

    today_d = dt.date.fromisoformat(today)
    closed = [c for c in previous.get("closed", []) if (today_d - dt.date.fromisoformat(c.get("closed_on", today))).days <= CLOSED_KEEP_DAYS]
    closed_by_id = {c["id"]: c for c in closed}
    # tutte le offerte già viste (anche scartate) non vanno più segnalate come nuove
    known = set(prev_offers) | set(closed_by_id) | set(previous.get("seen_ids", []))

    # prima volta vista / ultima volta vista; un'offerta che ricompare dopo essere "sparita" non è nuova
    for oid, o in offers.items():
        old = prev_offers.get(oid) or closed_by_id.pop(oid, None)
        o["first_seen"] = old["first_seen"] if old and old.get("first_seen") else today
        o["last_seen"] = today
    closed = list(closed_by_id.values())
    # una fonte appena aggiunta (o mai riuscita prima) fa da base: le sue offerte non generano avvisi al primo giro
    prev_ok = {st["id"] for st in previous.get("sources", []) if st.get("run") == "ok"}
    new_ids = [oid for oid, o in offers.items()
               if oid not in known and (o["origin"] != "auto" or o["source_id"] in prev_ok)] if previous else []

    # offerte sparite da fonti che hanno risposto: chiuse solo dopo CLOSE_AFTER_DAYS giorni di assenza,
    # perché le pagine con elenchi parziali (es. prime N offerte) fanno "lampeggiare" gli annunci
    for oid, old in prev_offers.items():
        if oid in offers or oid in excluded or old.get("origin") != "auto":
            continue
        if old.get("source_id") not in ok_sources:
            offers[oid] = old  # fonte in errore: si tiene l'offerta com'era
            continue
        last = dt.date.fromisoformat(old.get("last_seen") or today)
        if (today_d - last).days < CLOSE_AFTER_DAYS:
            offers[oid] = old
        else:
            closed.append({**old, "closed_on": today})
    seen_ids = sorted(known | set(offers) | set(excluded))

    result = {
        "schema": 1,
        "generated_at": now,
        "offers": sorted(offers.values(), key=lambda o: (o["deadline"] or "9999", {"lugano": 0, "milano": 1, "svizzera": 2}.get(o["location_class"], 3), o["company"])),
        "excluded": [
            {k: o.get(k, "") for k in ("id", "company", "title", "location", "url", "reasons", "origin", "kind")}
            for o in sorted(excluded.values(), key=lambda o: o["company"])
        ],
        "closed": closed,
        "sources": statuses,
        "new_ids": new_ids,
        "seen_ids": seen_ids,
    }
    return result


def write_notification(result: dict, path: Path, site_url: str, mention: str) -> bool:
    new = set(result["new_ids"])
    fresh = [o for o in result["offers"] if o["id"] in new and o["relevance"] != "bassa"]
    stage = [o for o in fresh if o.get("kind", "stage") != "graduate"]
    grads = [o for o in fresh if o.get("kind") == "graduate"]
    matches = [o for o in stage if o["verdict"] == "match"]
    # "da verificare" entra nell'avviso solo se almeno sede o periodo sono già noti come compatibili:
    # un annuncio di cui non si sa nulla resta nella dashboard senza generare una notifica
    checks = [o for o in stage if o["verdict"] == "check" and (o["location_class"] != "sconosciuta" or o["summer_ok"])]
    grad_ok = [o for o in grads if o["verdict"] == "match"]
    if not (matches or checks or grad_ok):
        if path.exists():
            path.unlink()
        return False

    def line(o: dict) -> str:
        where = o["location"] or "sede da verificare"
        dl = f", scadenza {o['deadline']}" if o["deadline"] else ""
        flag = "" if o["verdict"] == "match" else f" _(da verificare: {', '.join(o['reasons'])})_"
        return f"- **{o['company']}**: {o['title']} ({where}{dl}) [apri l'offerta]({o['url']}){flag}"

    lines = []
    if mention:
        lines.append(f"@{mention} ci sono nuove offerte di stage o graduate programme.\n")
    if matches:
        lines.append("### Corrispondono ai criteri")
        lines += [line(o) for o in matches]
    if checks:
        lines.append("\n### Da verificare")
        lines += [line(o) for o in checks]
    if grad_ok:
        lines.append("\n### Graduate programme")
        lines += [line(o) for o in grad_ok]
    if site_url:
        lines.append(f"\nDashboard: {site_url}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="non fare richieste di rete: solo lead manuali")
    ap.add_argument("--notify-out", default="", help="file Markdown da scrivere se ci sono offerte nuove")
    ap.add_argument("--site-url", default="", help="URL della dashboard da citare nell'avviso")
    ap.add_argument("--mention", default="", help="utente GitHub da menzionare nell'avviso")
    ap.add_argument("--out", default=str(OUT_FILE))
    args = ap.parse_args(argv)

    result = run(args.offline)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    n_ok = sum(1 for s in result["sources"] if s["run"] == "ok")
    n_err = [s for s in result["sources"] if s["run"] in ("errore", "bloccata")]
    print(f"Offerte: {len(result['offers'])} (match {sum(o['verdict']=='match' for o in result['offers'])}, "
          f"da verificare {sum(o['verdict']=='check' for o in result['offers'])}), scartate {len(result['excluded'])}, "
          f"nuove {len(result['new_ids'])}, chiuse {len(result['closed'])}")
    print(f"Fonti automatiche riuscite: {n_ok}; con problemi: {len(n_err)}")
    for s in n_err:
        print(f"  - {s['name']}: {s['run']} ({s['error']})")
    if args.notify_out:
        sent = write_notification(result, Path(args.notify_out), args.site_url, args.mention)
        print("Avviso: " + ("scritto" if sent else "nessuna offerta nuova"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
