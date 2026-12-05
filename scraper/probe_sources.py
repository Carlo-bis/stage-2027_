#!/usr/bin/env python3
"""Sonda delle fonti: scopre quali aziende "manuali" usano un sistema di annunci leggibile in automatico.

Si lancia da GitHub: scheda Actions -> "Sonda fonti" -> Run workflow.
In locale:  python scraper/probe_sources.py   (richiede rete)

Cosa fa, per ogni fonte di data/sources.json:
  1. fonti già automatiche: le esegue con lo stesso codice dello scraper e riporta quante offerte trova;
  2. fonti manuali: apre la pagina carriere ufficiale (rispettando robots.txt) e i link "lavora con noi"
     che contiene, cerca le tracce di sistemi noti (Workday, Greenhouse, Lever, SmartRecruiters,
     Recruitee, Workable, Personio, Ashby, SuccessFactors, Oracle...) e prova le loro API pubbliche;
  3. come ultima risorsa prova le API più comuni con il nome dell'azienda: questi risultati sono
     "indovinati" e vanno confermati guardando i titoli e le sedi d'esempio.

Scrive un riepilogo in Markdown su stdout, nel riepilogo del job di GitHub e in build/probe_report.md,
più i blocchi JSON pronti da incollare in data/sources.json.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib import parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scrape  # noqa: E402

ROOT = scrape.ROOT
REPORT = ROOT / "build" / "probe_report.md"

# tracce di sistemi supportati (o supportabili) nell'HTML delle pagine carriere
SUPPORTED = {
    "workday": re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
    "greenhouse": re.compile(r"greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
    "lever": re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_-]+)"),
    "smartrecruiters": re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"),
    "recruitee": re.compile(r"([a-z0-9-]+)\.recruitee\.com"),
    "workable": re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)"),
    "personio": re.compile(r"([a-z0-9-]+)\.jobs\.personio\.(?:de|com)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)"),
}
# sistemi riconosciuti ma senza API pubblica semplice: utile saperlo per decidere
OTHER = {
    "SuccessFactors": r"successfactors|jobs\.sap\.com|career\d*\.successfactors",
    "Oracle HCM": r"oraclecloud\.com/hcmUI|fa\.oraclecloud",
    "Taleo": r"taleo\.net",
    "iCIMS": r"icims\.com",
    "Avature": r"avature\.net",
    "Eightfold": r"eightfold\.ai",
    "Phenom": r"phenompeople|phenom\.com",
    "Umantis/Abacus": r"umantis\.com",
    "Softgarden": r"softgarden\.io",
    "Teamtailor": r"teamtailor\.com",
    "JOIN": r"join\.com/companies",
    "Refline": r"refline\.ch",
    "inRecruiting": r"inrecruiting\.com",
}
IGNORE_SLUGS = {"embed", "js", "jobs", "job", "api", "v1", "en", "de", "it", "fr", "www", "careers", "search"}
PORTAL_LINK_RE = re.compile(r"(job|career|karriere|carriere|vacanc|stellen|posizioni|lavora|offerte|opportunit|talent|recruit)", re.I)
SWISS_MI_RE = re.compile(f"({scrape.LUGANO_RE.pattern}|{scrape.MILANO_RE.pattern}|{scrape.CH_RE.pattern})", re.I)


def get(url: str, **kw) -> str:
    return scrape.http_get(url, timeout=20, retries=1, **kw)


def get_json(url: str, **kw):
    return json.loads(get(url, **kw))


# ---------------------------------------------------------------- prova di un sistema

def try_system(kind: str, ident: tuple) -> dict | None:
    """Prova l'API pubblica. Restituisce {total, intern, sample, params, type} oppure None."""
    try:
        jobs: list[tuple[str, str]] = []  # (titolo, sede)
        params: dict
        if kind == "workday":
            tenant, wd, site = ident
            host = f"{tenant}.{wd}.myworkdayjobs.com"
            api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
            hdr = {"Content-Type": "application/json", "Accept": "application/json"}
            data = json.loads(get(api, data=json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}).encode(), headers=hdr))
            total = data.get("total", 0)
            data_i = json.loads(get(api, data=json.dumps({"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "intern"}).encode(), headers=hdr))
            jobs = [(j.get("title", ""), j.get("locationsText", "")) for j in data_i.get("jobPostings", [])]
            params = {"host": host, "tenant": tenant, "site": site}
            if not total and not jobs:
                return None
            interns = [j for j in jobs if scrape.INTERN_RE.search(j[0])]
            return {"type": "workday", "params": params, "total": total, "intern": len(interns), "sample": interns or jobs}
        (slug,) = ident
        if kind == "greenhouse":
            data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
            jobs = [(j.get("title", ""), (j.get("location") or {}).get("name", "")) for j in data.get("jobs", [])]
            params = {"token": slug}
        elif kind == "lever":
            for host in ("api.lever.co", "api.eu.lever.co"):
                try:
                    data = get_json(f"https://{host}/v0/postings/{slug}?mode=json")
                    break
                except Exception:
                    data = None
            if not isinstance(data, list):
                return None
            jobs = [(j.get("text", ""), (j.get("categories") or {}).get("location", "")) for j in data]
            params = {"company": slug}
        elif kind == "smartrecruiters":
            data = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
            jobs = [(j.get("name", ""), (j.get("location") or {}).get("fullLocation") or (j.get("location") or {}).get("city", ""))
                    for j in data.get("content", [])]
            params = {"company": slug}
        elif kind == "recruitee":
            data = get_json(f"https://{slug}.recruitee.com/api/offers/")
            jobs = [(j.get("title", ""), j.get("location", "")) for j in data.get("offers", [])]
            params = {"company": slug}
        elif kind == "workable":
            data = get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
            jobs = [(j.get("title", ""), ", ".join(filter(None, [j.get("city"), j.get("country")]))) for j in data.get("jobs", [])]
            params = {"account": slug}
        elif kind == "personio":
            xml = get(f"https://{slug}.jobs.personio.de/xml")
            names = re.findall(r"<name>(.*?)</name>", xml, re.S)
            offices = re.findall(r"<office>(.*?)</office>", xml, re.S)
            jobs = list(zip(names, offices + [""] * (len(names) - len(offices))))
            params = {"company": slug}
        elif kind == "ashby":
            data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            jobs = [(j.get("title", ""), j.get("location", "")) for j in data.get("jobs", [])]
            params = {"board": slug}
        else:
            return None
        if not jobs:
            return {"type": kind, "params": params, "total": 0, "intern": 0, "sample": []}
        interns = [j for j in jobs if scrape.INTERN_RE.search(j[0])]
        local = [j for j in jobs if SWISS_MI_RE.search(j[1] or "")]
        sample = (interns or local or jobs)[:3]
        return {"type": kind, "params": params, "total": len(jobs), "intern": len(interns), "local": len(local), "sample": sample}
    except Exception:
        return None


# ---------------------------------------------------------------- analisi pagine carriere

def scan_markup(markup: str) -> tuple[list[tuple[str, tuple]], list[str]]:
    found: list[tuple[str, tuple]] = []
    for kind, rx in SUPPORTED.items():
        for m in rx.finditer(markup):
            ident = m.groups() if kind == "workday" else (m.group(1),)
            if kind != "workday" and ident[0].lower() in IGNORE_SLUGS:
                continue
            if (kind, ident) not in found:
                found.append((kind, ident))
    others = [name for name, rx in OTHER.items() if re.search(rx, markup, re.I)]
    return found, others


def inspect_careers(url: str) -> tuple[list[tuple[str, tuple]], list[str], str]:
    """Apre la pagina carriere e fino a 6 link verso portali di annunci. Restituisce (sistemi, altri, nota)."""
    if not url:
        return [], [], "nessuna pagina carriere"
    try:
        if not scrape.allowed_by_robots(url):
            return [], [], "robots.txt vieta l'accesso"
        page = get(url)
    except Exception as e:
        return [], [], f"pagina non raggiungibile ({type(e).__name__})"
    found, others = scan_markup(page)
    base_host = parse.urlparse(url).netloc
    links = []
    for href, text in scrape.extract_links(page, url):
        if href.startswith("http") and (PORTAL_LINK_RE.search(href) or PORTAL_LINK_RE.search(text)) and href.split("#")[0] != url:
            if href not in links:
                links.append(href)
    # prima i link verso altri domini (spesso il portale vero), poi gli altri
    links.sort(key=lambda h: parse.urlparse(h).netloc == base_host)
    for href in links[:6]:
        f2, o2 = scan_markup(href)
        found += [x for x in f2 if x not in found]
        try:
            if scrape.allowed_by_robots(href):
                time.sleep(0.5)
                sub = get(href)
                f3, o3 = scan_markup(sub)
                found += [x for x in f3 if x not in found]
                o2 += o3
        except Exception:
            pass
        others += [o for o in o2 if o not in others]
    note = "" if (found or others) else "nessun sistema riconosciuto (annunci forse caricati con JavaScript o solo candidature spontanee)"
    return found, others, note


def slug_guesses(src: dict) -> list[str]:
    name = re.sub(r"\(.*?\)", "", src["name"]).lower()
    name = (name.replace("&", "").replace("è", "e").replace("é", "e").replace("ü", "u").replace(".", ""))
    words = [w for w in re.split(r"[^a-z0-9]+", name) if w and w not in {"group", "bank", "ag", "sa", "spa", "co", "the", "international"}]
    out = []
    for g in (src["id"].replace("-", ""), src["id"], "".join(words), "-".join(words), words[0] if words else ""):
        if g and len(g) >= 3 and g not in out:
            out.append(g)
    return out[:3]


GUESS_KINDS = ("greenhouse", "lever", "smartrecruiters", "ashby", "workable", "recruitee")


# ---------------------------------------------------------------- main

def fmt_sample(res: dict) -> str:
    return "; ".join(f"{t} ({l or '?'})" for t, l in res.get("sample", [])[:3]).replace("|", "/")


def main() -> int:
    sources = json.loads(scrape.SOURCES_FILE.read_text(encoding="utf-8"))["sources"]
    only = set(a for a in sys.argv[1:] if not a.startswith("-"))
    rows_auto, rows_found, rows_none, snippets = [], [], [], []

    for src in sources:
        if only and src["id"] not in only:
            continue
        print(f"... {src['name']}", file=sys.stderr)
        if src["type"] != "manual":
            try:
                raws = scrape.ADAPTERS[src["type"]](src)
                interns = [r for r in raws if scrape.INTERN_RE.search(r.get("title", ""))]
                rows_auto.append(f"| {src['name']} | {src['type']} | ✅ {len(raws)} annunci, {len(interns)} stage | "
                                 + "; ".join(f"{r['title']} ({r.get('location') or '?'})" for r in interns[:3]).replace("|", "/") + " |")
            except Exception as e:
                rows_auto.append(f"| {src['name']} | {src['type']} | ❌ {type(e).__name__}: {str(e)[:80]} | |")
            continue

        found, others, note = inspect_careers(src.get("careers_url", ""))
        results = []
        for kind, ident in found[:6]:
            time.sleep(0.4)
            res = try_system(kind, ident)
            if res:
                res["how"] = "trovato nella pagina ufficiale"
                results.append(res)
        if not results:
            for slug in slug_guesses(src):
                for kind in GUESS_KINDS:
                    time.sleep(0.3)
                    res = try_system(kind, (slug,))
                    if res and res["total"]:
                        res["how"] = "indovinato dal nome: verificare che sia davvero l'azienda"
                        results.append(res)
                if results:
                    break
        if results:
            best = max(results, key=lambda r: (r["how"].startswith("trovato"), r["total"]))
            rows_found.append(f"| {src['name']} | {best['type']} | {best['total']} annunci, {best['intern']} stage | "
                              f"{best['how']} | {fmt_sample(best)} |")
            if best["type"] in scrape.ADAPTERS:
                snippets.append({"id": src["id"], "type": best["type"], "params": best["params"],
                                 "_verifica": best["how"]})
            else:
                snippets.append({"id": src["id"], "type": best["type"], "params": best["params"],
                                 "_nota": "tipo non ancora supportato dallo scraper: chiedere a Claude di aggiungerlo",
                                 "_verifica": best["how"]})
        else:
            extra = ("sistema: " + ", ".join(others)) if others else note
            rows_none.append(f"| {src['name']} | {extra} |")

    lines = ["# Sonda delle fonti", "",
             "## Fonti automatiche: funzionano?", "", "| Fonte | Tipo | Esito | Stage d'esempio |", "|---|---|---|---|", *rows_auto, "",
             "## Fonti manuali che si possono automatizzare", "",
             "| Fonte | Sistema | Annunci | Come | Esempi |", "|---|---|---|---|---|", *(rows_found or ["| nessuna | | | | |"]), "",
             "## Fonti che restano manuali", "", "| Fonte | Motivo |", "|---|---|", *(rows_none or ["| nessuna | |"]), ""]
    if snippets:
        lines += ["## Da incollare (o da passare a Claude)", "", "```json", json.dumps(snippets, ensure_ascii=False, indent=1), "```", ""]
    report = "\n".join(lines)
    print(report)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(report, encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
