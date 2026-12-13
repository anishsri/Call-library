"""Daily checker for Call Library.

1. Builds the event list from companies' IR pages plus pipeline/manual.json.
2. For past events without audio, finds the webcast, records the audio,
   transcribes it with word timings (AssemblyAI) and grabs the slide deck.
3. Writes site/data/events.json, site/media/<id>.mp3, site/tx/<id>.json, site/slides/<id>/<n>.jpg

Run: python pipeline/run.py [--only TICKER] [--no-discover] [--add-url URL --tk T --date YYYY-MM-DD --title "..."]
"""
import argparse, datetime as dt, json, os, re, shutil, subprocess, sys, time, traceback, urllib.parse
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
DATA = SITE / "data" / "events.json"
COMPANIES = json.loads((ROOT / "pipeline" / "companies.json").read_text())
MANUAL = ROOT / "pipeline" / "manual.json"
LOG = []

MEDIA_RE = re.compile(r"\.(m3u8|mp3|mp4|m4a|aac)(\?|$)", re.I)
WEBCAST_HOSTS = re.compile(r"(q4inc\.com|q4cdn|edge\.media-server\.com|media-server\.com|viavid|webcasts\.com|on24\.com|"
                           r"notified\.com|globalmeet|choruscall|youtube\.com|youtu\.be|palantir\.events|zoom\.us|"
                           r"brightcove|vimeo\.com|kaltura|event\.webcasts|webcast|wsw\.com|onlinexperiences)", re.I)
KEYWORDS = re.compile(r"(earnings|results|quarter|\bQ[1-4]\b|fiscal|conference|investor day|analyst day|fireside|webcast|summit|symposium|forum)", re.I)
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
DATE_RE = re.compile(rf"(({MONTHS})\.?\s+\d{{1,2}},?\s+20\d\d)|(\d{{1,2}}\s+({MONTHS})\.?,?\s+20\d\d)|(20\d\d-\d\d-\d\d)|(\d{{1,2}}\s*/\s*\d{{1,2}}\s*/\s*(20)?\d\d)", re.I)
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
MIN_AUDIO_SEC = 8 * 60          # anything shorter is a hold-music clip or teaser, not the call
CAPTURE_WINDOW_DAYS = 60        # replays usually expire after 2-4 weeks; don't keep retrying old events
MAX_ATTEMPTS = 6


def dump_page(page, name):
    """Save what a page showed (text, links, screenshot) under debug/ so problems can be diagnosed from the repo."""
    try:
        dd = ROOT / "debug"; dd.mkdir(exist_ok=True)
        links = page.evaluate("[...document.links].map(a=>(a.innerText||'').trim().replace(/\\s+/g,' ').slice(0,80)+' -> '+a.href)")[:300]
        frames = "\n".join(f.url for f in page.frames)
        (dd / f"{name}.txt").write_text(f"URL {page.url}\nTITLE {page.title()}\nFRAMES\n{frames}\n\nTEXT\n" + page.inner_text("body")[:15000] + "\n\nLINKS\n" + "\n".join(links))
        page.screenshot(path=str(dd / f"{name}.jpg"), type="jpeg", quality=55)
    except Exception as e:
        print("debug dump failed", e)


class Blocked(RuntimeError):
    pass


def log(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def ev_id(e):
    return slug(f"{e['tk']}-{e['date']}-{e['title']}")


def parse_date(s):
    s = re.sub(r"\s*/\s*", "/", s.strip().replace("Sept", "Sep")).replace(".", "")
    for f in ("%d %B %Y", "%d %b %Y", "%d %B, %Y", "%d %b, %Y", "%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%b. %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def kind_of(title):
    t = title.lower()
    if re.search(r"earnings|results|quarter|\bq[1-4]\b", t):
        return "Earnings"
    if re.search(r"investor day|analyst day", t):
        return "Investor day"
    return "Conference"


# ---------------------------------------------------------------- discovery
DISCOVER_JS = r"""
(KW) => {
  const kw = new RegExp(KW, 'i'), out = [];
  const blocks = new Set();
  document.querySelectorAll('a[href]').forEach(a => {
    let el = a;
    for (let i = 0; i < 6 && el.parentElement; i++) {
      el = el.parentElement;
      if (el.innerText && el.innerText.length > 40) break;
    }
    blocks.add(el);
  });
  blocks.forEach(b => {
    const text = (b.innerText || '').replace(/\s+/g, ' ').trim();
    if (!text || text.length > 900 || !kw.test(text)) return;
    const links = [...b.querySelectorAll('a[href]')].map(a => ({href: a.href, text: (a.innerText || a.getAttribute('aria-label') || '').trim()}));
    const head = b.querySelector('h1,h2,h3,h4,h5,.title,[class*=title]');
    out.push({text, title: head ? head.innerText.trim() : '', links});
  });
  return out;
}
"""


def discover(page, tk, url):
    found = []
    xhr = []
    page.on("response", lambda r: xhr.append(f"{r.status} {r.request.resource_type} {r.url[:200]}") if r.request.resource_type in ("xhr", "fetch", "document") else None)
    dbg = ROOT / "work" / "discover"; dbg.mkdir(parents=True, exist_ok=True)
    try:
        resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        page.wait_for_timeout(3000)
        blocks = page.evaluate(DISCOVER_JS, KEYWORDS.pattern)
        log(f"  [{tk}] {resp.status if resp else '?'} {page.url} title={page.title()!r} links={page.evaluate('document.links.length')} blocks={len(blocks)}")
    except Exception as e:
        log(f"  [{tk}] could not read {url}: {e}")
        blocks = []
    try:
        (dbg / f"{tk}.html").write_text(page.content())
        dump_page(page, f"ir-{tk}")
        page.screenshot(path=str(dbg / f"{tk}.png"), full_page=True)
        (dbg / f"{tk}.requests.txt").write_text("\n".join(xhr))
    except Exception:
        pass
    if not blocks:
        return found
    today = dt.date.today()
    for b in blocks:
        m = DATE_RE.search(b["text"])
        if not m:
            continue
        d = parse_date(m.group(0))
        if not d or abs((d - today).days) > 400:
            continue
        cand = [l["text"] for l in b["links"] if KEYWORDS.search(l["text"]) and len(l["text"]) > 12
                and not re.fullmatch(r"(listen to )?(the )?(webcast|replay|presentation|slides|audio|transcript|register)[\w ]*", l["text"], re.I)]
        title = max(cand, key=len) if cand else (b["title"] or b["text"][:120])
        title = re.sub(DATE_RE, "", title)
        title = re.sub(r"\b\d{1,2}:\d\d\s*(a\.?m\.?|p\.?m\.?)?\s*(ET|PT|MT|CT|EST|PST|EDT|PDT|UTC|GMT)?\b", "", title, flags=re.I)
        title = re.sub(r"(\s+(webcast|presentation|replay|slides|transcript|audio))+$", "", title.strip(), flags=re.I)
        title = re.sub(r"\s+", " ", title).strip(" -|·,")[:110]
        if not title or not KEYWORDS.search(title):
            continue
        webcast = next((l["href"] for l in b["links"] if WEBCAST_HOSTS.search(l["href"]) or re.search(r"webcast|listen|replay|audio", l["text"], re.I)), None)
        pdf = next((l["href"] for l in b["links"] if re.search(r"\.pdf(\?|$)", l["href"], re.I) and re.search(r"present|slide|deck", l["href"] + " " + l["text"], re.I)), None)
        detail = next((l["href"] for l in b["links"] if l["href"] != webcast and l["href"] != pdf and urllib.parse.urlparse(l["href"]).netloc == urllib.parse.urlparse(url).netloc), None)
        found.append({"tk": tk, "date": d.isoformat(), "title": title, "kind": kind_of(title),
                      "webcast": webcast, "slides_pdf": pdf, "page": detail})
    # one entry per day+kind; keep the one with the most information
    best = {}
    for f in found:
        k = (f["date"], f["kind"])
        score = (f["webcast"] is not None) * 2 + (f["slides_pdf"] is not None)
        if k not in best or score > best[k][0]:
            best[k] = (score, f)
    out = [v[1] for v in best.values()]
    log(f"  [{tk}] found {len(out)} events on IR page")
    return out


def merge(events, new, source):
    by_id = {e["id"]: e for e in events}
    for n in new:
        # an actual event replaces an estimated one for the same company and kind within 3 weeks
        for e in list(by_id.values()):
            if e.get("est") and not n.get("est") and e["tk"] == n["tk"] and e["kind"] == n["kind"] and \
                    abs((dt.date.fromisoformat(e["date"]) - dt.date.fromisoformat(n["date"])).days) <= 21:
                del by_id[e["id"]]
        # same company, same day, same kind = same event even if titles differ
        same = next((e for e in by_id.values() if e["tk"] == n["tk"] and e["date"] == n["date"] and e["kind"] == n["kind"] and not e.get("est")), None)
        if same:
            for k in ("webcast", "slides_pdf", "page", "audio_url"):
                if n.get(k) and not same.get(k):
                    same[k] = n[k]
            if source == "manual":
                same["title"] = n["title"]
            continue
        n = dict(n)
        n.setdefault("kind", kind_of(n["title"]))
        n["co"] = COMPANIES.get(n["tk"], {}).get("name", n["tk"])
        n["id"] = ev_id(n)
        by_id[n["id"]] = n
    return sorted(by_id.values(), key=lambda e: e["date"])


# ---------------------------------------------------------------- capture
def cookie_header(ctx, url):
    host = urllib.parse.urlparse(url).hostname or ""
    parts = []
    for c in ctx.cookies():
        d = c["domain"].lstrip(".")
        if host.endswith(d):
            parts.append(f"{c['name']}={c['value']}")
    return "; ".join(parts)


def try_register(frame):
    """Fill the usual webcast registration form fields; harmless if there is no form."""
    email = os.environ.get("REG_EMAIL", "listener@example.com")
    fields = [
        (r"first", "Private"), (r"last", "Investor"), (r"^name|full.?name|your.?name", "Private Investor"),
        (r"e-?mail", email), (r"company|organi[sz]ation|firm", "Private investor"), (r"title|job|position", "Investor"),
        (r"phone", "0000000000"), (r"city", "Singapore"),
    ]
    filled = 0
    for inp in frame.query_selector_all("input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=submit])"):
        try:
            if not inp.is_visible() or inp.input_value():
                continue
            key = " ".join(filter(None, [inp.get_attribute("name"), inp.get_attribute("id"), inp.get_attribute("placeholder"),
                                         inp.get_attribute("aria-label"), inp.get_attribute("autocomplete")])).lower()
            for pat, val in fields:
                if re.search(pat, key):
                    inp.fill(val); filled += 1; break
        except Exception:
            pass
    for sel in frame.query_selector_all("select"):
        try:
            if sel.is_visible():
                opts = [o for o in sel.query_selector_all("option") if (o.get_attribute("value") or "").strip()]
                pick = next((o for o in opts if re.search(r"singapore|investor|individual|other", o.inner_text(), re.I)), opts[0] if opts else None)
                if pick:
                    sel.select_option(value=pick.get_attribute("value"))
        except Exception:
            pass
    for cb in frame.query_selector_all("input[type=checkbox]"):
        try:
            if cb.is_visible() and not cb.is_checked():
                cb.check()
        except Exception:
            pass
    if filled:
        for b in frame.query_selector_all("button, input[type=submit], a[role=button]"):
            try:
                t = (b.inner_text() if b.evaluate("e=>e.tagName") != "INPUT" else b.get_attribute("value")) or ""
                if b.is_visible() and re.search(r"register|submit|join|enter|continue|access|watch|view|log ?in|sign ?in", t, re.I):
                    b.click(timeout=3000); return True
            except Exception:
                pass
    return False


def press_play(frame):
    for sel in ["button[aria-label*='play' i]", ".vjs-big-play-button", "[class*='play' i][role=button]", "button:has-text('Play')",
                "button:has-text('Listen')", "a:has-text('Replay')", "button:has-text('Replay')", "a:has-text('Listen')", "a:has-text('Audio')"]:
        try:
            el = frame.query_selector(sel)
            if el and el.is_visible():
                el.click(timeout=2000)
        except Exception:
            pass
    try:
        frame.evaluate("()=>document.querySelectorAll('video,audio').forEach(m=>{m.muted=true;m.play&&m.play().catch(()=>{})})")
    except Exception:
        pass


def sniff_media(url, workdir):
    from playwright.sync_api import sync_playwright
    found = []
    with sync_playwright() as p:
        br = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        ctx = br.new_context(user_agent=UA, viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        def on_req(r):
            if MEDIA_RE.search(r.url) or r.resource_type == "media":
                found.append(r.url)
        ctx.on("request", on_req)
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(6000)
        for round_ in range(3):
            for fr in page.frames:
                try_register(fr)
            page.wait_for_timeout(5000)
            for fr in page.frames:
                press_play(fr)
            for _ in range(10):
                if found:
                    break
                page.wait_for_timeout(2000)
            for fr in page.frames:
                try:
                    found += [s for s in fr.evaluate("()=>[...document.querySelectorAll('video,audio,source')].map(m=>m.currentSrc||m.src).filter(Boolean)") if s.startswith("http")]
                except Exception:
                    pass
            if found:
                break
        page.screenshot(path=str(workdir / "webcast.png"))
        walled = any(re.search(r"captcha|challenge|turnstile", f.url, re.I) for f in page.frames) or \
            re.search(r"just a moment|access denied|attention required", page.title() or "", re.I)
        if not found:
            dump_page(page, "webcast-" + workdir.name)
        # prefer an HLS master playlist, then a plain audio file, then video
        found = list(dict.fromkeys(found))
        found.sort(key=lambda u: (0 if ".m3u8" in u else 1 if re.search(r"\.(mp3|m4a|aac)", u) else 2, len(u)))
        best = found[0] if found else None
        headers = {"Referer": page.url, "User-Agent": UA, "Cookie": cookie_header(ctx, best) if best else ""}
        br.close()
    if walled and not best:
        raise Blocked("the webcast page asks to prove you're a human (CAPTCHA), so it can't be recorded automatically; paste the audio link instead")
    return best, headers


def ffmpeg_to_mp3(src, out, headers=None):
    hdr = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items() if v)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if hdr:
        cmd += ["-headers", hdr]
    cmd += ["-i", src, "-vn", "-ac", "1", "-ar", "22050", "-b:a", "32k", str(out)]
    subprocess.run(cmd, check=True, timeout=3 * 3600)


def duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def capture(e, workdir):
    out = workdir / "audio.mp3"
    if e.get("audio_url"):
        log(f"  downloading audio file")
        ffmpeg_to_mp3(e["audio_url"], out)
    elif e.get("webcast") and re.search(r"youtube\.com|youtu\.be", e["webcast"]):
        log(f"  downloading from YouTube")
        subprocess.run(["yt-dlp", "-f", "bestaudio", "-x", "--audio-format", "mp3", "-o", str(workdir / "yt.%(ext)s"), e["webcast"]],
                       check=True, timeout=3600)
        ffmpeg_to_mp3(str(workdir / "yt.mp3"), out)
    else:
        url = e.get("webcast") or e.get("page")
        if not url:
            raise RuntimeError("no webcast link found yet")
        log(f"  opening webcast {url}")
        media, headers = sniff_media(url, workdir)
        if not media:
            raise RuntimeError("webcast page opened but no audio stream appeared (registration or player not handled)")
        log(f"  recording stream {media[:120]}")
        ffmpeg_to_mp3(media, out, headers)
    d = duration(out)
    if d < MIN_AUDIO_SEC:
        raise RuntimeError(f"recording only {d/60:.1f} min long, probably not the full call")
    return out, d


# ---------------------------------------------------------------- transcription
def transcribe(mp3):
    key = os.environ.get("ASSEMBLYAI_API_KEY")
    if not key:
        raise RuntimeError("ASSEMBLYAI_API_KEY secret is missing")
    H = {"authorization": key}
    with open(mp3, "rb") as f:
        up = requests.post("https://api.assemblyai.com/v2/upload", headers=H, data=f, timeout=600).json()["upload_url"]
    job = requests.post("https://api.assemblyai.com/v2/transcript", headers=H, timeout=60,
                        json={"audio_url": up, "speaker_labels": True, "punctuate": True, "format_text": True}).json()
    if "id" not in job:
        raise RuntimeError(f"transcription request refused: {job}")
    for _ in range(360):
        time.sleep(10)
        r = requests.get(f"https://api.assemblyai.com/v2/transcript/{job['id']}", headers=H, timeout=60).json()
        if r["status"] == "completed":
            return r
        if r["status"] == "error":
            raise RuntimeError(f"transcription failed: {r.get('error')}")
    raise RuntimeError("transcription timed out")


def to_blocks(r):
    """AssemblyAI utterances -> app format: blocks of sentences of words (seconds)."""
    blocks = []
    for u in r.get("utterances") or []:
        sents, cur = [], []
        for w in u["words"]:
            cur.append({"w": w["text"], "s": round(w["start"] / 1000, 2), "e": round(w["end"] / 1000, 2)})
            if re.search(r"[.?!]$", w["text"]) and len(cur) > 2:
                sents.append(cur); cur = []
        if cur:
            sents.append(cur)
        blocks.append({"speaker": f"Speaker {u['speaker']}", "role": "",
                       "sentences": [{"start": s[0]["s"], "end": s[-1]["e"], "text": " ".join(x["w"] for x in s), "words": s} for s in sents]})
    # merge consecutive blocks from the same speaker
    merged = []
    for b in blocks:
        if merged and merged[-1]["speaker"] == b["speaker"]:
            merged[-1]["sentences"] += b["sentences"]
        else:
            merged.append(b)
    return merged


def name_speakers(blocks):
    """Replace 'Speaker A' with a name when someone introduces themselves or is handed the call."""
    names = {}
    for i, b in enumerate(blocks):
        text = " ".join(s["text"] for s in b["sentences"][:3])
        m = re.search(r"\b(?:this is|my name is|I'm|I am)\s+([A-Z][a-z]+ [A-Z][a-z]+)", text)
        if m and b["speaker"] not in names:
            names[b["speaker"]] = m.group(1)
        if i + 1 < len(blocks):
            tail = " ".join(s["text"] for s in b["sentences"][-2:])
            m = re.search(r"(?:over to|turn it to|hand it (?:over )?to|pass it to|welcome)\s+(?:our\s+\w+\s+)?([A-Z][a-z]+(?: [A-Z][a-z]+)?)", tail)
            nxt = blocks[i + 1]["speaker"]
            if m and nxt not in names:
                names[nxt] = m.group(1)
    if blocks and blocks[0]["speaker"] not in names and re.search(r"operator|welcome to|good (morning|afternoon|day)", blocks[0]["sentences"][0]["text"], re.I):
        names[blocks[0]["speaker"]] = "Operator"
    for b in blocks:
        b["speaker"] = names.get(b["speaker"], b["speaker"])
    return blocks


# ---------------------------------------------------------------- slides
def grab_slides(e, workdir):
    pdf_url = e.get("slides_pdf")
    if not pdf_url:
        return None
    pdf = workdir / "deck.pdf"
    r = requests.get(pdf_url, headers={"User-Agent": UA}, timeout=120)
    if r.status_code != 200 or not r.content.startswith(b"%PDF"):
        return None
    pdf.write_bytes(r.content)
    outdir = SITE / "slides" / e["id"]
    shutil.rmtree(outdir, ignore_errors=True); outdir.mkdir(parents=True)
    subprocess.run(["pdftoppm", "-jpeg", "-jpegopt", "quality=72", "-scale-to", "1280", "-l", "80", str(pdf), str(outdir / "p")], check=True)
    pages = sorted(outdir.glob("p-*.jpg"))
    files = []
    for i, p in enumerate(pages, 1):
        q = outdir / f"{i}.jpg"; p.rename(q); files.append(f"slides/{e['id']}/{i}.jpg")
    return files or None


# ---------------------------------------------------------------- main
def process(e):
    work = ROOT / "work" / e["id"]
    shutil.rmtree(work, ignore_errors=True); work.mkdir(parents=True)
    mp3, d = capture(e, work)
    log(f"  recorded {d/60:.0f} min, transcribing")
    r = transcribe(mp3)
    blocks = name_speakers(to_blocks(r))
    (SITE / "media").mkdir(exist_ok=True); (SITE / "tx").mkdir(exist_ok=True)
    shutil.copy(mp3, SITE / "media" / f"{e['id']}.mp3")
    (SITE / "tx" / f"{e['id']}.json").write_text(json.dumps({"duration": round(d, 2), "blocks": blocks}, separators=(",", ":")))
    e["src"] = f"media/{e['id']}.mp3"; e["tx"] = f"tx/{e['id']}.json"; e["dur"] = round(d)
    try:
        s = grab_slides(e, work)
        if s:
            e["slides"] = s
    except Exception as ex:
        log(f"  slides skipped: {ex}")
    e.pop("error", None)
    log(f"  done")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only"); ap.add_argument("--no-discover", action="store_true"); ap.add_argument("--no-capture", action="store_true")
    ap.add_argument("--add-url"); ap.add_argument("--tk"); ap.add_argument("--date"); ap.add_argument("--title")
    a = ap.parse_args()

    events = json.loads(DATA.read_text()) if DATA.exists() else []
    events = merge(events, json.loads(MANUAL.read_text()), "manual")
    if a.add_url:
        u = a.add_url
        n = {"tk": a.tk.upper(), "date": a.date, "title": a.title or "Event", "kind": kind_of(a.title or "")}
        n["audio_url" if re.search(r"\.(mp3|m4a|wav|mp4|m3u8)(\?|$)", u, re.I) else "webcast"] = u
        events = merge(events, [n], "manual")
        for e in events:
            if e["tk"] == n["tk"] and e["date"] == n["date"]:
                e["attempts"] = 0

    if not a.no_discover:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            br = p.chromium.launch(); ctx = br.new_context(user_agent=UA, viewport={"width": 1280, "height": 900}, locale="en-US")
            for tk, c in COMPANIES.items():
                if a.only and tk != a.only.upper():
                    continue
                page = ctx.new_page()
                events = merge(events, discover(page, tk, c["events_url"]), "ir")
                page.close()
            br.close()

    today = dt.date.today()
    for e in events:
        if a.no_capture or (a.only and e["tk"] != a.only.upper()):
            continue
        d = dt.date.fromisoformat(e["date"])
        if e.get("src") or e.get("est") or d > today or (today - d).days > CAPTURE_WINDOW_DAYS and not e.get("audio_url"):
            continue
        if e.get("attempts", 0) >= MAX_ATTEMPTS:
            continue
        log(f"[{e['tk']}] {e['date']} {e['title']}")
        try:
            process(e)
        except Exception as ex:
            e["attempts"] = MAX_ATTEMPTS if isinstance(ex, Blocked) else e.get("attempts", 0) + 1
            e["error"] = str(ex)[:300]
            log(f"  not captured (attempt {e['attempts']}): {ex}")
            traceback.print_exc()
        DATA.parent.mkdir(parents=True, exist_ok=True)
        DATA.write_text(json.dumps(events, indent=1))

    DATA.parent.mkdir(parents=True, exist_ok=True)
    DATA.write_text(json.dumps(events, indent=1))
    (ROOT / "work").mkdir(exist_ok=True)
    (ROOT / "work" / "summary.txt").write_text("\n".join(LOG))


if __name__ == "__main__":
    main()
