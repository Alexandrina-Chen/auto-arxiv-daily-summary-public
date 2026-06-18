#!/usr/bin/env python3
"""
Telegram delivery + interactive agent for the arXiv pipeline (arxiv_daily.py).

Two modes:
  python arxiv_telegram.py          # PUSH: run pipeline, send digest  (cron / GitHub Actions)
  python arxiv_telegram.py listen   # LISTEN: long-poll for replies & 👍/👎  (always-on host)

Push is stateless-friendly. Listen needs an always-on host because it holds a
Telegram getUpdates polling loop.

Setup:
  1. Message @BotFather -> /newbot -> copy the token into env TG_TOKEN.
  2. Message your new bot once, then GET
     https://api.telegram.org/bot<TOKEN>/getUpdates -> copy chat.id into TG_CHAT_ID.
Deps: pip install feedparser openai
Env:  DEEPSEEK_API_KEY, TG_TOKEN, TG_CHAT_ID, optional ARXIV_PROFILE
"""

import datetime as dt
import html
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from arxiv_daily import (DB, MODEL, N_BRIEF, N_DETAIL, PROFILE, _client, db,
                         fetch, log, mark_seen, prefilter, summarize, triage,
                         unseen)

TG = f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}"
CHAT = os.environ["TG_CHAT_ID"]
ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})(?:v\d+)?$")
ARXIV_ID_ANY_RE = re.compile(r"(?:arxiv(?:\.org)?/(?:abs|pdf)/)?(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
LISTENER_VERSION = "2026-06-18-listener-stability-v4"


def _api(method, **params):
    body = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
            for k, v in params.items()}
    data = urllib.parse.urlencode(body).encode()
    with urllib.request.urlopen(f"{TG}/{method}", data=data, timeout=70) as r:
        return json.load(r)


def _safe_answer_callback(callback_query_id, text=None):
    """Acknowledge a Telegram callback without letting stale/double-click errors spam chat."""
    try:
        kwargs = {"callback_query_id": callback_query_id}
        if text:
            kwargs["text"] = text[:180]
        _api("answerCallbackQuery", **kwargs)
        return True
    except Exception as e:
        print(f"[listen] answerCallbackQuery ignored: {e}", file=sys.stderr, flush=True)
        return False


def _split_telegram_html(text, limit=3400):
    """Split long HTML-mode Telegram messages with a safety margin below 4096 chars."""
    text = text or ""
    if len(text) <= limit:
        return [text]

    chunks = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit * 0.45:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit * 0.45:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit * 0.45:
            cut = limit

        amp = remaining.rfind("&", 0, cut)
        semi = remaining.rfind(";", 0, cut)
        if amp > semi and cut - amp < 12:
            cut = amp

        chunk = remaining[:cut].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks or [""]


def send(text, buttons=None):
    """Send HTML-mode message chunks, with a plain-text fallback for Telegram 400s."""
    chunks = _split_telegram_html(text)
    total = len(chunks)
    for i, chunk in enumerate(chunks):
        kw = {"reply_markup": {"inline_keyboard": buttons}} if buttons and i == 0 else {}
        prefix = f"<i>Part {i + 1}/{total}</i>\n\n" if total > 1 else ""
        payload = prefix + chunk
        try:
            _api("sendMessage", chat_id=CHAT, text=payload, parse_mode="HTML",
                 disable_web_page_preview=True, **kw)
        except Exception as e:
            print(f"[send] HTML send failed, retrying plain text: {e}", file=sys.stderr, flush=True)
            plain = re.sub(r"<[^>]+>", "", html.unescape(payload))
            _api("sendMessage", chat_id=CHAT, text=plain[:4000],
                 disable_web_page_preview=True)


def esc(s):
    return html.escape(s or "")


# ----------------------------------------------------------------- PUSH

def push():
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

    send(f"<b>arXiv digest — {time.strftime('%Y-%m-%d')}</b>  ({len(cand)} screened)")
    for p in detail:
        body = (f"<b>{esc(p['title'])}</b>\n"
                f"rel {p['relevance']}/10 · nov {p['novelty']}/5 · act {p['actionable']}/5\n\n"
                f"{esc(p['writeup'])}\n\n{p['url']}")
        btns = [[{"text": "👍", "callback_data": f"up:{p['id']}"},
                 {"text": "👎", "callback_data": f"down:{p['id']}"},
                 {"text": "↪ deeper", "callback_data": f"more:{p['id']}"}]]
        send(body, buttons=btns)

    if brief:
        lines = [f"• <b>{esc(p['title'])}</b> — {esc(p['writeup'])} {p['url']}"
                 for p in brief]
        send("<b>Also worth a look</b>\n\n" + "\n\n".join(lines))

    mark_seen(c, papers)


# ----------------------------------------------------------------- arXiv metadata grounding for ↪ deeper

def _normalize_ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def extract_arxiv_id(text):
    """Extract the first modern arXiv ID from a free-text Telegram message."""
    if not text:
        return None
    cleaned = text.replace(".pdf", " ")
    m = ARXIV_ID_ANY_RE.search(cleaned)
    return m.group(1) if m else None


def wants_deeper(text):
    """Heuristic for routing free-text messages to grounded arXiv deeper-summary mode."""
    if not text:
        return False
    t = text.lower()
    return any(k in t for k in ("deeper", "deep dive", "deeper look", "summarize", "summary", "paper"))


def fetch_arxiv_metadata_exact(pid):
    """Return exact arXiv metadata for pid, or raise. Never returns a mismatched ID."""
    pid = pid.strip()
    url = "https://export.arxiv.org/api/query?id_list=" + urllib.parse.quote(pid)
    req = urllib.request.Request(url, headers={"User-Agent": "auto-arxiv-daily-summary/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()

    root = ET.fromstring(raw)
    entries = root.findall("atom:entry", ATOM_NS)
    if not entries:
        raise RuntimeError(f"arXiv API returned no entry for {pid}")

    for entry in entries:
        eid_url = _normalize_ws(entry.findtext("atom:id", default="", namespaces=ATOM_NS))
        m = ARXIV_ID_RE.search(eid_url)
        returned_pid = m.group(1) if m else ""
        if returned_pid != pid:
            continue

        title = _normalize_ws(entry.findtext("atom:title", default="", namespaces=ATOM_NS))
        abstract = _normalize_ws(entry.findtext("atom:summary", default="", namespaces=ATOM_NS))
        published = _normalize_ws(entry.findtext("atom:published", default="", namespaces=ATOM_NS))
        updated = _normalize_ws(entry.findtext("atom:updated", default="", namespaces=ATOM_NS))
        authors = []
        for a in entry.findall("atom:author", ATOM_NS):
            name = _normalize_ws(a.findtext("atom:name", default="", namespaces=ATOM_NS))
            if name:
                authors.append(name)
        categories = [c.attrib.get("term", "") for c in entry.findall("atom:category", ATOM_NS)]
        categories = [c for c in categories if c]
        return {
            "id": pid,
            "title": title,
            "abstract": abstract,
            "authors": ", ".join(authors),
            "published": published,
            "updated": updated,
            "categories": ", ".join(categories),
            "url": f"https://arxiv.org/abs/{pid}",
        }

    returned = []
    for entry in entries:
        eid_url = _normalize_ws(entry.findtext("atom:id", default="", namespaces=ATOM_NS))
        returned.append(eid_url)
    raise RuntimeError(f"arXiv API did not return exact ID {pid}; returned: {returned}")


def _chat_content(resp):
    msg = resp.choices[0].message
    content = getattr(msg, "content", None)
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(item.get("text", "") or item.get("content", ""))
            else:
                parts.append(str(item))
        content = "".join(parts)
    return (content or "").strip()


def _chat_finish_reason(resp):
    return getattr(resp.choices[0], "finish_reason", None)


def _llm_once(messages, *, thinking=False, max_tokens=2200):
    kwargs = {
        "model": MODEL,
        "max_tokens": max_tokens,
        "messages": messages,
        "extra_body": {"thinking": {"type": "enabled" if thinking else "disabled"}},
    }
    if thinking:
        kwargs["reasoning_effort"] = "high"
    resp = _client().chat.completions.create(**kwargs)
    return _chat_content(resp), _chat_finish_reason(resp)


def ask_llm(prompt, *, thinking=False, max_tokens=1800):
    text, _finish_reason = _llm_once(
        [{"role": "user", "content": prompt}],
        thinking=thinking,
        max_tokens=max_tokens,
    )
    return text


def ask_llm_complete(prompt, *, thinking=False, max_tokens=3200, max_continuations=3):
    """Return a complete answer; continue if the model stopped because of token limit."""
    messages = [{"role": "user", "content": prompt}]
    parts = []
    complete_marker = "[END OF DEEPER SUMMARY]"

    for _attempt in range(max_continuations + 1):
        text, finish_reason = _llm_once(messages, thinking=thinking, max_tokens=max_tokens)
        if text:
            parts.append(text)
            messages.append({"role": "assistant", "content": text})

        answer_so_far = "\n\n".join(p for p in parts if p).strip()
        if answer_so_far.rstrip().endswith(complete_marker):
            break
        if finish_reason != "length":
            break

        messages.append({
            "role": "user",
            "content": (
                "Continue exactly where you stopped. Do not restart, do not repeat "
                "earlier sections, and finish the remaining analysis. End with the "
                f"literal line: {complete_marker}"
            ),
        })

    answer = "\n\n".join(p for p in parts if p).strip()
    if answer and not answer.rstrip().endswith(complete_marker):
        answer += f"\n\n{complete_marker}"
    return answer


def deeper_summary(pid):
    """Grounded deeper analysis. If exact metadata cannot be fetched, do not let LLM guess."""
    paper = fetch_arxiv_metadata_exact(pid)
    today = dt.date.today().isoformat()
    prompt = f"""You are Sijia's arXiv research assistant.

Today is {today}. The following metadata was fetched live from the arXiv Atom API.
Use ONLY the metadata below. Do not use memory, search assumptions, or title guesses.
Do not claim you can or will run shell commands, curl, Python, pdftotext, browser tools, or internet tools. The caller already fetched metadata for you.
Do not say you cannot retrieve the paper, cannot browse, cannot access the internet, or have a training cutoff problem; the live-fetched metadata and abstract are already provided here by the caller.
Do not change the title or arXiv identifier.
If you cannot infer something from the abstract, say that the abstract does not specify it.

Researcher profile:
{PROFILE}

Paper metadata:
- arXiv ID: {paper['id']}
- Exact title: {paper['title']}
- Authors: {paper['authors']}
- Published: {paper['published']}
- Updated: {paper['updated']}
- Categories: {paper['categories']}
- URL: {paper['url']}
- Abstract: {paper['abstract']}

Write a deeper technical summary for this exact paper. Start with this exact line:
Title checked: {paper['title']}

Then structure the response:
1. What the paper is doing technically.
2. Why the method/result is or is not relevant to Sijia's computational chemistry / MLIP / MD / QM-MM profile.
3. Concrete possible follow-up action, if any.
Be concise but technical. Do not invent details not supported by the abstract.
End the response with the literal line: [END OF DEEPER SUMMARY]
"""
    text = ask_llm_complete(prompt, thinking=True, max_tokens=3200, max_continuations=4)
    if not text:
        text = ask_llm_complete(prompt, thinking=False, max_tokens=2400, max_continuations=3)
    if not text:
        raise RuntimeError("DeepSeek returned empty content for deeper summary")

    header = (f"<b>Deeper look: {esc(paper['title'])}</b>\n"
              f"arXiv:{esc(paper['id'])} · {esc(paper['categories'])}\n"
              f"{esc(paper['authors'])}\n"
              f"{esc(paper['url'])}\n\n")
    return header + esc(text)


# ----------------------------------------------------------------- LISTEN

def set_label(pid, val):
    c = sqlite3.connect(DB)
    c.execute("UPDATE recs SET label=? WHERE id=?", (val, pid))
    c.commit()


def ask_general(question):
    msg = (f"You are the user's arXiv research assistant.\nProfile:\n{PROFILE}\n\n"
           f"User: {question}\nAnswer concisely and technically. Do not claim to run shell commands or tools.")
    text = ask_llm(msg, thinking=False, max_tokens=1200)
    return text or "I received your message, but the model returned an empty response."


def handle_text_message(text):
    pid = extract_arxiv_id(text)
    if pid and wants_deeper(text):
        send(f"Fetching exact arXiv metadata for arXiv:{esc(pid)}…")
        try:
            send(deeper_summary(pid))
        except Exception as e:
            send((f"I found arXiv:{esc(pid)} in your message, but could not produce a grounded deeper summary.\n\n"
                  f"Error: {esc(str(e))}\n"
                  f"URL: https://arxiv.org/abs/{esc(pid)}"))
            print(f"[listen] manual deeper failed for {pid}: {e}", file=sys.stderr, flush=True)
    else:
        send(esc(ask_general(text)))


def listen():
    db()  # ensure tables exist
    send(f"🤖 arXiv agent listening. Version: {LISTENER_VERSION}. Reply with an arXiv link and 'deeper' for a grounded deeper summary; tap 👍/👎 to train me.")
    offset = None
    while True:
        try:
            upd = _api("getUpdates", timeout=50, **({"offset": offset} if offset else {}))
        except Exception as e:
            print(f"[listen] getUpdates failed: {e}", file=sys.stderr, flush=True)
            time.sleep(5)
            continue

        for u in upd.get("result", []):
            offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    cq = u["callback_query"]
                    data = cq.get("data", "")
                    if ":" not in data:
                        _safe_answer_callback(cq["id"], "bad callback data")
                        continue
                    act, pid = data.split(":", 1)
                    pid = pid.strip()

                    if act in ("up", "down"):
                        set_label(pid, 1 if act == "up" else 0)
                        _safe_answer_callback(cq["id"], "logged ✓")
                    elif act == "more":
                        _safe_answer_callback(cq["id"], f"Fetching arXiv:{pid}…")
                        print(f"[listen] more callback for arXiv:{pid} using {LISTENER_VERSION}", file=sys.stderr, flush=True)
                        try:
                            send(deeper_summary(pid))
                        except Exception as e:
                            err = (f"I could not fetch exact arXiv metadata for arXiv:{esc(pid)}, "
                                   f"so I did not ask the model to guess.\n\n"
                                   f"Error: {esc(str(e))}\n"
                                   f"URL: https://arxiv.org/abs/{esc(pid)}")
                            send(err)
                            print(f"[listen] deeper failed for {pid}: {e}", file=sys.stderr, flush=True)
                    else:
                        _safe_answer_callback(cq["id"], "unknown action")
                elif "message" in u and "text" in u["message"]:
                    handle_text_message(u["message"]["text"])
            except Exception as e:
                print(f"[listen] update handling failed: {e}", file=sys.stderr, flush=True)
                try:
                    send(f"Listener error while handling update; see server logs. Error: {esc(str(e))}")
                except Exception as send_error:
                    print(f"[listen] failed to send listener-error notice: {send_error}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    listen() if len(sys.argv) > 1 and sys.argv[1] == "listen" else push()
