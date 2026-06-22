#!/usr/bin/env python3
"""
Daily arXiv recommender — cheap-to-expensive funnel.

Stages:
  1. fetch     : daily RSS per category, keep announce_type=='new', deduplicate
  2. prefilter : generous keyword OR over title+abstract
  3. triage    : batched DeepSeek JSON scoring of survivors
  4. summarize : detailed summaries for top picks and brief summaries for backups
  5. deliver   : used by arxiv_telegram.py for Telegram push delivery

Environment:
  DEEPSEEK_API_KEY   required
  ARXIV_PROFILE      optional; recommended for personalized public-repo deployments
"""

import datetime as dt
import json
import os
import re
import sqlite3
import smtplib
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.text import MIMEText

import feedparser
from openai import OpenAI

# ------------------------------------------------------------------ config
CATEGORIES = [
    "physics.chem-ph",
    "cond-mat.mtrl-sci",
    "physics.comp-ph",
    "cs.LG",
    "cond-mat.soft",
]
KEEP_CROSS = True
DB = os.path.expanduser(os.environ.get("ARXIV_DAILY_DB", "~/arxiv_daily.db"))
MODEL = os.environ.get("ARXIV_MODEL", "deepseek-v4-pro")
N_DETAIL = int(os.environ.get("ARXIV_N_DETAIL", "5"))
N_BRIEF = int(os.environ.get("ARXIV_N_BRIEF", "10"))
LLM_JSON_RETRIES = int(os.environ.get("ARXIV_LLM_JSON_RETRIES", "3"))
TRIAGE_BATCH_SIZE = int(os.environ.get("ARXIV_TRIAGE_BATCH_SIZE", "20"))
API_FALLBACK_ENABLED = os.environ.get("ARXIV_API_FALLBACK", "1") != "0"
API_FALLBACK_MAX_RESULTS = int(os.environ.get("ARXIV_API_FALLBACK_MAX_RESULTS", "120"))
API_FALLBACK_LOOKBACK_DAYS = int(os.environ.get("ARXIV_API_FALLBACK_LOOKBACK_DAYS", "4"))


def _client():
    return OpenAI(
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
    )


DEFAULT_PROFILE = """\
Computational chemistry researcher interested in molecular simulation, ML interatomic
potentials, QM/MM, interfaces, enhanced sampling, free-energy methods, catalysis,
biomolecular simulation, and atomistic simulation workflows. Prefer papers with
methods, datasets, code, or results that can inform practical computational chemistry
or molecular simulation work. Deprioritize generic machine-learning theory without a
chemistry/materials/atomistic connection and purely experimental papers without a
computational or methodological component.
"""

# Recommended for public repos: define ARXIV_PROFILE as a GitHub/VPS secret instead
# of hard-coding a detailed personal research profile in source control.
PROFILE = os.environ.get("ARXIV_PROFILE") or DEFAULT_PROFILE

# ------------------------------------------------------------------ JSON-mode LLM helper

def _strip_json_fences(txt):
    """Accept raw JSON, or a fenced JSON block if the model ignored instructions."""
    txt = (txt or "").strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def _chat_json(client, prompt, *, label, max_tokens):
    """DeepSeek JSON-mode wrapper with non-thinking mode and retries."""
    messages = [
        {"role": "system", "content": "Return only a valid JSON object. Do not use markdown fences, prose, or comments. The entire response must be parseable by Python json.loads()."},
        {"role": "user", "content": prompt},
    ]
    last_error = None
    for attempt in range(1, LLM_JSON_RETRIES + 1):
        resp = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            temperature=0,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            extra_body={"thinking": {"type": "disabled"}},
        )
        choice = resp.choices[0]
        txt = (choice.message.content or "").strip()
        print(f"[llm] {label} attempt {attempt}: finish_reason={choice.finish_reason}, content_chars={len(txt)}")
        if not txt:
            last_error = f"empty content; finish_reason={choice.finish_reason}; usage={getattr(resp, 'usage', None)}"
            continue
        candidate = _strip_json_fences(txt)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as exc:
            start, end = candidate.find("{"), candidate.rfind("}")
            if 0 <= start < end:
                try:
                    return json.loads(candidate[start:end + 1])
                except json.JSONDecodeError:
                    pass
            snippet = candidate[:600].replace("\n", " ")
            last_error = f"JSONDecodeError: {exc}; first_chars={snippet!r}"
    raise RuntimeError(f"{label}: failed to get valid JSON after {LLM_JSON_RETRIES} attempts: {last_error}")


def _num(x, lo, hi, default=0):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


KEYWORDS = [
    r"proton", r"grotthuss", r"MS-?EVB", r"\bEVB\b", r"reactive force field",
    r"reaction mechanism", r"enzyme", r"catalysis", r"catalyst",
    r"constant.?potential", r"electrochem", r"electrode", r"electrolyte",
    r"ionic liquid", r"\bbattery\b", r"interfac", r"solvation", r"\bsolvent",
    r"machine.?learn\w*\s+(potential|force ?field)", r"\bMLIP\b", r"\bMLFF\b",
    r"interatomic potential", r"neural network potential", r"\bNNP\b",
    r"polarizable force field", r"force field", r"knowledge distillation",
    r"QM[/-]?MM", r"link.?atom", r"(electrostatic|quantum|polarizable) embedding",
    r"molecular dynamics", r"\bAIMD\b", r"ab.initio molecular dynamics",
    r"metadynamics", r"umbrella sampling", r"free energy", r"enhanced sampling",
    r"replica exchange", r"thermodynamic integration",
]
KW = re.compile("|".join(KEYWORDS), re.I)

ML_KW = re.compile("|".join([
    r"generativ", r"diffusion model", r"flow matching", r"normalizing flow",
    r"de novo", r"inverse design", r"crystal structure prediction",
    r"foundation model", r"active learning", r"differentiable",
    r"transformer", r"graph neural network", r"\bGNN\b",
]), re.I)
CHEM_ANCHOR = re.compile("|".join([
    r"molecul", r"\bmaterial", r"chem", r"crystal", r"protein", r"ligand",
    r"\bdrug", r"catal", r"conform", r"atomistic", r"force field",
    r"\bsolvent", r"polymer", r"reaction", r"\bDFT\b", r"potential energy surface",
]), re.I)


def db():
    c = sqlite3.connect(DB)
    c.execute("CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, ts TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS recs(
        id TEXT, day TEXT, relevance INT, novelty INT, actionable INT,
        composite REAL, reason TEXT, tier TEXT, label INT DEFAULT NULL)""")
    return c


def unseen(c, papers):
    out = []
    for p in papers:
        if not c.execute("SELECT 1 FROM seen WHERE id=?", (p["id"],)).fetchone():
            out.append(p)
    return out


def mark_seen(c, papers):
    now = dt.datetime.utcnow().isoformat()
    c.executemany("INSERT OR IGNORE INTO seen VALUES(?,?)", [(p["id"], now) for p in papers])
    c.commit()


ARXIV_ID = re.compile(r"(\d{4}\.\d{4,5})")
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "opensearch": "http://a9.com/-/spec/opensearch/1.1/"}


def _parse_arxiv_dt(value):
    if not value:
        return None
    value = value.strip()
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return dt.datetime.fromisoformat(value)
    except ValueError:
        return None


def _paper_from_api_entry(entry):
    eid = (entry.findtext("atom:id", default="", namespaces=ATOM_NS) or "").strip()
    m = ARXIV_ID.search(eid)
    if not m:
        return None
    aid = m.group(1)
    title = re.sub(r"\s+", " ", entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
    abstract = re.sub(r"\s+", " ", entry.findtext("atom:summary", default="", namespaces=ATOM_NS) or "").strip()
    authors = []
    for a in entry.findall("atom:author", ATOM_NS):
        name = re.sub(r"\s+", " ", a.findtext("atom:name", default="", namespaces=ATOM_NS) or "").strip()
        if name:
            authors.append(name)
    published = (entry.findtext("atom:published", default="", namespaces=ATOM_NS) or "").strip()
    updated = (entry.findtext("atom:updated", default="", namespaces=ATOM_NS) or "").strip()
    return {"id": aid, "title": title, "abstract": abstract, "authors": ", ".join(authors), "url": f"https://arxiv.org/abs/{aid}", "published": published, "updated": updated}


def fetch_api_fallback():
    """Fallback to the official arXiv API when RSS returns valid but empty feeds."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=API_FALLBACK_LOOKBACK_DAYS)
    papers, seen_ids = [], set()
    for cat in CATEGORIES:
        params = {"search_query": f"cat:{cat}", "start": 0, "max_results": API_FALLBACK_MAX_RESULTS, "sortBy": "submittedDate", "sortOrder": "descending"}
        url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)
        print(f"[fetch:fallback] {cat}: querying arXiv API")
        req = urllib.request.Request(url, headers={"User-Agent": "auto-arxiv-daily-summary/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                root = ET.fromstring(r.read())
        except Exception as exc:
            print(f"[fetch:fallback] {cat}: API request failed: {exc}")
            continue
        entries = root.findall("atom:entry", ATOM_NS)
        kept = 0
        for entry in entries:
            p = _paper_from_api_entry(entry)
            if not p or p["id"] in seen_ids:
                continue
            published_dt = _parse_arxiv_dt(p.get("published", ""))
            if published_dt and published_dt < cutoff:
                continue
            seen_ids.add(p["id"])
            papers.append(p)
            kept += 1
        print(f"[fetch:fallback] {cat}: entries={len(entries)} kept_recent={kept}")
        time.sleep(3)
    print(f"[fetch:fallback] total kept: {len(papers)}")
    return papers


def fetch():
    keep_types = {"new"} | ({"cross"} if KEEP_CROSS else set())
    papers, seen_ids = [], set()
    rss_entries_total = 0
    for cat in CATEGORIES:
        feed = feedparser.parse(f"https://rss.arxiv.org/rss/{cat}")
        entries = list(feed.entries)
        rss_entries_total += len(entries)
        print(f"[fetch] {cat}: {len(entries)} entries (bozo={feed.bozo})")
        kept = 0
        for e in entries:
            summary = e.get("summary", "")
            atype = (getattr(e, "arxiv_announce_type", "") or "").lower()
            if not atype:
                m = re.search(r"Announce Type:\s*([\w-]+)", summary, re.I)
                atype = m.group(1).lower() if m else ""
            if atype and atype not in keep_types:
                continue
            m = ARXIV_ID.search(e.get("id", "") + " " + e.get("link", ""))
            aid = m.group(1) if m else e.get("id", "")
            if aid in seen_ids:
                continue
            seen_ids.add(aid)
            abstract = summary.split("Abstract:", 1)[-1].strip() if "Abstract:" in summary else summary.strip()
            papers.append({"id": aid, "title": e.get("title", "").strip(), "abstract": abstract, "authors": getattr(e, "author", ""), "url": f"https://arxiv.org/abs/{aid}"})
            kept += 1
        print(f"[fetch] {cat}: kept {kept}")
    print(f"[fetch] total kept: {len(papers)}")
    if not papers and rss_entries_total == 0 and API_FALLBACK_ENABLED:
        print("[fetch] RSS feeds returned zero entries across all categories; trying arXiv API fallback")
        return fetch_api_fallback()
    return papers


def prefilter(papers):
    out = []
    for p in papers:
        text = p["title"] + " " + p["abstract"]
        if KW.search(text) or (ML_KW.search(text) and CHEM_ANCHOR.search(text)):
            out.append(p)
    return out


def triage(client, papers):
    for p in papers:
        p["relevance"] = 0
        p["novelty"] = 0
        p["actionable"] = 0
        p["reason"] = ""
        p["composite"] = 0.0
    for start in range(0, len(papers), TRIAGE_BATCH_SIZE):
        batch = papers[start:start + TRIAGE_BATCH_SIZE]
        items = [{"i": start + j, "title": p["title"], "abstract": p["abstract"][:1200]} for j, p in enumerate(batch)]
        prompt = f"""You score new arXiv papers for one researcher.

RESEARCHER PROFILE:
{PROFILE}

For each paper return one JSON object:
  {{"i": <index>, "relevance": 0-10, "novelty": 0-5, "actionable": 0-5,
    "reason": "<=20 words"}}
relevance = match to the profile's priorities; actionable = could they directly
use the method/data/code. Be strict; most papers are low relevance.

Return ONLY valid JSON in exactly this shape:
{{"papers": [{{"i": 0, "relevance": 0, "novelty": 0, "actionable": 0, "reason": "brief reason"}}]}}
The JSON array must contain one object per input paper. No prose. No markdown fences.

PAPERS:
{json.dumps(items, ensure_ascii=False)}"""
        data = _chat_json(client, prompt, label=f"triage[{start}:{start + len(batch)}]", max_tokens=6000)
        scores = data.get("papers", [])
        if not isinstance(scores, list):
            raise RuntimeError(f"triage[{start}:{start + len(batch)}]: JSON has no list field 'papers'")
        for s in scores:
            if not isinstance(s, dict):
                continue
            i = s.get("i")
            if not isinstance(i, int) or not (0 <= i < len(papers)):
                continue
            p = papers[i]
            p["relevance"] = _num(s.get("relevance"), 0, 10)
            p["novelty"] = _num(s.get("novelty"), 0, 5)
            p["actionable"] = _num(s.get("actionable"), 0, 5)
            p["reason"] = str(s.get("reason", ""))[:240]
            p["composite"] = 1.0*p["relevance"] + 0.5*p["novelty"] + 0.7*p["actionable"]
    return sorted(papers, key=lambda p: p["composite"], reverse=True)


def summarize(client, papers, detailed):
    if not papers:
        return papers
    style = "3-4 sentence summary of the method and key result, then a 1-2 sentence COMMENT on why it matters to the profile / how it could be used." if detailed else "1 sentence summary + a half-sentence comment on relevance."
    prompt = f"""For each paper write: {style}
Return ONLY valid JSON in exactly this shape:
  {{"papers": [{{"id": "arxiv_id", "text": "summary text"}}]}}
No prose. No markdown fences.

PROFILE:
{PROFILE}

PAPERS:
{json.dumps([{'id': p['id'], 'title': p['title'], 'abstract': p['abstract'][:2000]} for p in papers], ensure_ascii=False)}"""
    data = _chat_json(client, prompt, label="summarize-detail" if detailed else "summarize-brief", max_tokens=8000)
    rows = data.get("papers", [])
    if not isinstance(rows, list):
        raise RuntimeError("summarize: JSON has no list field 'papers'")
    by_id = {str(d.get("id")): str(d.get("text", "")) for d in rows if isinstance(d, dict)}
    for p in papers:
        p["writeup"] = by_id.get(p["id"], "")
    return papers


def render(detail, brief):
    L = [f"# arXiv digest — {dt.date.today():%Y-%m-%d}", "", "## Top picks", ""]
    for p in detail:
        L += [f"### {p['title']}", f"{p['authors']}  ·  {p['url']}  ·  rel {p['relevance']}/10 nov {p['novelty']}/5 act {p['actionable']}/5", "", p["writeup"], ""]
    L += ["## Also worth a look", ""]
    for p in brief:
        L += [f"- **{p['title']}** ({p['url']}) — {p['writeup']}"]
    return "\n".join(L)


def email(body):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = f"arXiv digest {dt.date.today():%Y-%m-%d}"
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = os.environ["SMTP_TO"]
    with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 465))) as s:
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)


def log(c, ranked):
    day = dt.date.today().isoformat()
    for rank, p in enumerate(ranked[:N_DETAIL + N_BRIEF]):
        tier = "detail" if rank < N_DETAIL else "brief"
        c.execute("INSERT INTO recs(id,day,relevance,novelty,actionable,composite,reason,tier) VALUES(?,?,?,?,?,?,?,?)", (p["id"], day, p["relevance"], p["novelty"], p["actionable"], p["composite"], p["reason"], tier))
    c.commit()


def main():
    c = db()
    papers = unseen(c, fetch())
    if not papers:
        return
    cand = prefilter(papers)
    if not cand:
        mark_seen(c, papers)
        return
    client = _client()
    ranked = triage(client, cand)
    detail = summarize(client, ranked[:N_DETAIL], detailed=True)
    brief = summarize(client, ranked[N_DETAIL:N_DETAIL + N_BRIEF], detailed=False)
    log(c, ranked)
    email(render(detail, brief))
    mark_seen(c, papers)


if __name__ == "__main__":
    main()
