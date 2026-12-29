#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["trafilatura"]
# ///
"""Fetch the articles listed in urls.txt into articles/<folder>/.

For each URL this saves:
  index.md      front matter (title, author, site, published, url) + the article as Markdown
  images/       the article's images, downloaded locally
  source.html   the raw page, so the article can be re-extracted later without the web
  original.pdf  for studies: the paper's own PDF, when the publisher offers it openly

URLs that were already fetched are skipped, so the script can be re-run after adding URLs.
Everything that needs a human look is listed in fetch-report.txt.

Run:           uv run tools/fetch.py   (uv installs trafilatura itself on first run)
Options:       --only URL     fetch just one URL (for testing)
               --refetch      fetch again even if already fetched
               --repair       for articles already fetched: clean printed URLs and authors,
                              and retry images that failed
               --saved        use pages saved from Firefox into saved/ (File > Save Page As >
                              Web Page, complete) for paywalled or blocked articles
"""
import argparse, datetime as dt, json, re, shutil, sys, time, unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlparse, quote, unquote

try:
    import certifi, urllib3, trafilatura
    from lxml import html as lxml_html
except ImportError:
    sys.exit("Missing packages. Run this script with:  uv run tools/fetch.py")

ROOT = Path(__file__).resolve().parent.parent
ARTICLES = ROOT / "articles"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
http = urllib3.PoolManager(cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
                           headers={"User-Agent": UA, "Accept-Language": "en;q=0.9,*;q=0.5"},
                           timeout=urllib3.Timeout(connect=10, read=40),
                           retries=urllib3.Retry(total=2, redirect=10, backoff_factor=1))
IMG_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
             "image/avif": ".avif", "image/svg+xml": ".svg", "image/tiff": ".tif"}


TRACKING = re.compile(r"^(utm_.*|campaign_id|instance_id|nl|regi_id|segment_id|user_id|smid|smtyp|sgrp|"
                      r"referringSource|ref|ref_src|fbclid|gclid|mc_cid|mc_eid|_hsenc|_hsmi|"
                      r"mkt_tok|cmpid|share|giftcopy|unlocked_article_code|triedRedirect|publication_id|"
                      r"post_id|isFreemail|igshid|si)$", re.I)


def clean_url(url):
    """The address to print: tracking and personal parameters removed, no #fragment."""
    from urllib.parse import parse_qsl, urlencode, urlunparse
    u = urlparse(url.strip())
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not TRACKING.match(k)]
    return urlunparse(u._replace(query=urlencode(q), fragment=""))


BAD_AUTHOR = re.compile(r"(published on|author links open|overlay panel|^admin$|@|^staff$|^editor$|"
                        r"^by$|^unknown$|^vkc$)", re.I)
MONTHS = r"(January|February|March|April|May|June|July|August|September|October|November|December)"


def clean_author(author, site):
    if not author:
        return None
    a = re.sub(r"\s+", " ", author).strip(" ,;|")
    a = re.sub(r"\s+" + MONTHS + r"(\s+\d{1,2})?(,?\s*\d{4})?$", "", a)   # "Rachel Nuwer July"
    a = a.replace(";", ",")
    if BAD_AUTHOR.search(a) or (site and a.lower() == str(site).lower()) or len(a) > 80:
        return None
    return a


IMAGE_MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif"),
               (b"RIFF", ".webp"), (b"<svg", ".svg"), (b"<?xml", ".svg"))


def sniff_image(data, ctype):
    if ctype in IMG_TYPES:
        return IMG_TYPES[ctype]
    head = data[:16]
    for magic, ext in IMAGE_MAGIC:
        if head.startswith(magic):
            return ext
    if head[4:12] in (b"ftypavif", b"ftypheic", b"ftypmif1"):
        return ".avif"
    return None


def get(url, referer=None):
    headers = {"Referer": referer} if referer else {}
    r = http.request("GET", url, headers=headers, preload_content=True)
    return r.status, r.headers.get("Content-Type", "").split(";")[0].strip().lower(), r.data, r.geturl() or url


def wayback(url):
    """Closest archived copy of a page, raw (without the archive's toolbar)."""
    try:
        s, _, data, _ = get("https://archive.org/wayback/available?url=" + quote(url, safe=""))
        snap = json.loads(data).get("archived_snapshots", {}).get("closest", {})
        if s == 200 and snap.get("available"):
            ts = snap["timestamp"]
            return f"https://web.archive.org/web/{ts}id_/{url}"
    except Exception:
        pass
    return None


def slugify(text, n=60):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:n].rstrip("-") or "untitled"


def scholar_meta(page_bytes):
    """Read the citation_* meta tags that journals, arXiv and PubMed Central publish."""
    try:
        tree = lxml_html.fromstring(page_bytes)
    except Exception:
        return {}
    meta = {}
    for m in tree.xpath("//meta[@name or @property]"):
        name = (m.get("name") or m.get("property") or "").lower()
        content = (m.get("content") or "").strip()
        if name.startswith("citation_") and content:
            meta.setdefault(name, []).append(content)
    return meta


def normalise_date(s):
    """Return YYYY-MM-DD (or YYYY-MM / YYYY when that is all the page gives), else None."""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"^(\d{4})(?:[-/](\d{1,2}))?(?:[-/](\d{1,2}))?", s)
    if m:
        y, mo, d = m.groups()
        return "-".join([y] + [f"{int(x):02d}" for x in (mo, d) if x])
    try:
        from dateutil import parser as dparser  # installed with trafilatura
        return dparser.parse(s, fuzzy=False).strftime("%Y-%m-%d")
    except Exception:
        return None


def already_fetched():
    seen = {}
    for md in ARTICLES.glob("*/index.md"):
        text = md.read_text(encoding="utf-8", errors="ignore")
        for key in ("url", "link"):
            m = re.search(r'^' + key + r':\s*"?([^"\n]+)"?\s*$', text, re.M)
            if m:
                seen[m.group(1).strip()] = md.parent
                seen[clean_url(m.group(1).strip())] = md.parent
    return seen


def front_matter(d):
    lines = ["---"]
    for k, v in d.items():
        if v is None or v == []:
            continue
        lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def localise_images(md, page_url, folder, notes, local_base=None):
    """Download every image the Markdown references (or copy it from a page saved with
    Firefox's "Web Page, complete") and point the Markdown at the local copy."""
    # alt text may contain escaped brackets; the address may contain one level of (parentheses)
    pattern = re.compile(r'!\[((?:\\.|[^\]\\])*)\]\(\s*<?((?:[^()\s<>]|\([^()\s]*\))+)>?(?:\s+"[^"]*")?\s*\)')
    count, failed = 0, 0

    def repl(m):
        nonlocal count, failed
        alt, src = m.group(1), m.group(2)
        if src.startswith("images/"):
            return m.group(0)  # already local
        if src.startswith("data:") or "#fn" in src:
            return ""
        absolute = urljoin(page_url, src)
        local = None
        if local_base and not re.match(r"^(https?:)?//", src):
            cand = (local_base / unquote(src.split("?")[0])).resolve()
            if cand.is_file():
                local = cand
        if local_base and local is None:
            # the extractor may have turned "Page_files/x.jpg" into an absolute address
            path = unquote(urlparse(absolute).path)
            m = re.search(r"[^/]*_files/.*$", path)
            if m and (local_base / m.group(0)).is_file():
                local = local_base / m.group(0)
        try:
            if local:
                s, ctype, data = 200, "", local.read_bytes()
            else:
                s, ctype, data, _ = get(absolute, referer=page_url)
            ext = sniff_image(data, ctype)
            if s != 200 or not ext or len(data) < 1500:  # skip tracking pixels
                raise ValueError(f"HTTP {s} {ctype} {len(data)} bytes")
        except Exception:
            failed += 1
            return f"\n\n*[Image could not be downloaded: {absolute}]*\n\n"
        count += 1
        (folder / "images").mkdir(exist_ok=True)
        while list((folder / "images").glob(f"{count:02d}.*")):  # never overwrite an earlier image
            count += 1
        name = f"{count:02d}{ext}"
        (folder / "images" / name).write_bytes(data)
        return f"![{alt}](images/{name})"

    # addresses of images saved with a page may contain spaces ("My Page_files/x.jpg")
    md = re.sub(r"(!\[[^\]\n]*\]\()([^)\n]*_files/[^)\n]*)\)",
                lambda m: m.group(1) + m.group(2).replace(" ", "%20") + ")", md)
    md = pattern.sub(repl, md)
    if failed:
        notes.append(f"{failed} image(s) could not be downloaded")
    return md, count


def absolutise_links(md, page_url):
    return re.sub(r'(?<!!)\[([^\]]*)\]\(\s*([^)\s]+)\s*\)',
                  lambda m: f"[{m.group(1)}]({urljoin(page_url, m.group(2))})", md)


def fetch_one(url, report):
    notes = []
    try:
        status, ctype, data, final = get(url)
    except Exception as e:
        status, ctype, data, final = 0, "", b"", url
        notes.append(f"download error: {e.__class__.__name__}")
    if status != 200 or not data:
        archived = wayback(clean_url(url)) or wayback(url)
        if not archived:
            report.append((url, "FAILED", [f"HTTP {status}; no archived copy found"]))
            return
        notes.append(f"original page unavailable (HTTP {status}); used the Wayback Machine copy")
        status, ctype, data, final = get(archived)
        if status != 200:
            report.append((url, "FAILED", notes + [f"archive copy also failed (HTTP {status})"]))
            return
        final = clean_url(url)  # keep the original address for printing

    # A direct link to a PDF: treat as a study and keep the PDF as-is.
    if ctype == "application/pdf" or data[:5] == b"%PDF-":
        name = Path(urlparse(url).path).stem or "document"
        folder = ARTICLES / f"undated-{slugify(name)}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "original.pdf").write_bytes(data)
        fm = {"title": name.replace("-", " ").replace("_", " "), "author": None, "site": urlparse(url).netloc,
              "published": None, "url": clean_url(url), "link": url, "pdf": "original.pdf",
              "fetched": dt.date.today().isoformat(), "review": ["fill in title, author and published date"]}
        (folder / "index.md").write_text(front_matter(fm), encoding="utf-8")
        report.append((url, "REVIEW", ["direct PDF link: fill in title, author and published date in " + folder.name + "/index.md"]))
        return

    store_page(url, final, data, notes, report)


def store_page(url, final, data, notes, report, replace=None, local_base=None):
    """Extract one page into an article folder. `replace`: existing folder to reuse.
    `local_base`: folder of a page saved from the browser, for its local images."""
    if not urlparse(final or "").netloc:  # some servers give no usable final address
        final = clean_url(url)
    cm = scholar_meta(data)
    meta = trafilatura.extract_metadata(data, default_url=final)
    title = (cm.get("citation_title") or [None])[0] or getattr(meta, "title", None) or "Untitled"
    authors = cm.get("citation_author") or ([meta.author] if getattr(meta, "author", None) else [])
    site = ((cm.get("citation_journal_title") or [None])[0] or getattr(meta, "sitename", None)
            or urlparse(url).netloc.removeprefix("www."))
    authors = [a for a in (clean_author(x, site) for x in authors) if a]
    author = ", ".join(authors[:6]) + (" et al." if len(authors) > 6 else "") if authors else None
    published = normalise_date((cm.get("citation_publication_date") or cm.get("citation_date")
                                or cm.get("citation_online_date") or [None])[0] or getattr(meta, "date", None))
    is_study = "citation_title" in cm and ("citation_journal_title" in cm or "citation_pdf_url" in cm
                                           or "citation_doi" in cm or "arxiv" in urlparse(final).netloc)

    wanted = ARTICLES / f"{published or 'undated'}-{slugify(title)}"
    if replace is not None:
        for old in ("images", "original.pdf"):
            target = replace / old
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        folder = replace
        if wanted != replace and not wanted.exists():
            replace.rename(wanted)
            folder = wanted
    else:
        folder, n = wanted, 2
        while folder.exists():
            folder = ARTICLES / f"{wanted.name}-{n}"; n += 1
        folder.mkdir(parents=True)
    (folder / "source.html").write_bytes(data)

    fm = {"title": title, "author": author, "site": site, "published": published, "url": clean_url(url),
          "link": url, "fetched": dt.date.today().isoformat()}
    body = ""

    if is_study:
        pdf_url = (cm.get("citation_pdf_url") or [None])[0]
        got_pdf = False
        if pdf_url:
            try:
                s, pt, pdata, _ = get(urljoin(final, pdf_url), referer=final)
                if s == 200 and pdata[:5] == b"%PDF-":
                    (folder / "original.pdf").write_bytes(pdata)
                    fm["pdf"] = "original.pdf"
                    got_pdf = True
            except Exception:
                pass
        if not got_pdf:
            notes.append("study: the PDF could not be downloaded (often a paywall or bot block). "
                         f"Download it yourself, save it as {folder.name}/original.pdf, "
                         'and add the line  pdf: "original.pdf"  to its index.md')

    if "pdf" not in fm:
        md = trafilatura.extract(data, url=final, output_format="markdown", include_images=True,
                                 include_links=True, include_formatting=True, include_tables=True,
                                 include_comments=False, favor_recall=True) or ""
        md = absolutise_links(md, final)
        md = re.sub(r"https?://archive\.(?:li|ph|is|today|md|vn)/o/[A-Za-z0-9]+/", "", md)  # unwrap archived links
        md, n_img = localise_images(md, final, folder, notes, local_base)
        words = len(re.findall(r"\w+", md))
        if words < 250:
            notes.append(f"only {words} words extracted: may be truncated, paywalled or mostly media")
        raw = data.decode("utf-8", "ignore").lower()
        embeds = raw.count("<iframe") + raw.count("twitter-tweet") + raw.count("<video")
        if embeds:
            notes.append(f"page has {embeds} embed(s) (video, tweet, interactive): check nothing important is missing")
        body = md.strip() + "\n"

    if not fm.get("published"):
        notes.append("no published date found: fill it in")
    if notes:
        fm["review"] = notes
    (folder / "index.md").write_text(front_matter(fm) + body, encoding="utf-8")
    report.append((url, "REVIEW" if notes else "OK", [folder.name] + notes))


ARCHIVE_HOSTS = re.compile(r"^archive\.(li|ph|is|today|md|vn)$")


def norm(u):
    """Loose form of an address for matching: no scheme, www, tracking, fragment or trailing slash."""
    u = urlparse(clean_url(u))
    host = u.netloc.lower().removeprefix("www.")
    host = "archive.ph" if ARCHIVE_HOSTS.match(host) else host
    return host + u.path.rstrip("/") + (("?" + u.query) if u.query else "")


def page_address(data):
    try:
        tree = lxml_html.fromstring(data)
    except Exception:
        return None
    for xp in ('//link[@rel="canonical"]/@href', '//meta[@property="og:url"]/@content',
               '//meta[@name="twitter:url"]/@content'):
        for v in tree.xpath(xp):
            if v.strip().startswith("http"):
                return v.strip()
    return None


def process_saved():
    """Use pages saved from the browser (File > Save Page As > Web Page, complete) in saved/
    in place of what the script downloaded, or as new articles."""
    saved = ROOT / "saved"
    done = saved / "done"
    if not saved.is_dir():
        sys.exit("No saved/ folder. Create it and save pages into it from Firefox.")
    existing = {}
    for md in ARTICLES.glob("*/index.md"):
        fm, _ = read_front_matter(md.read_text(encoding="utf-8", errors="ignore"))
        for key in ("url", "link"):
            if fm and fm.get(key):
                existing[norm(fm[key])] = md.parent
    report, pdfs = [], []
    for f in sorted(saved.iterdir()):
        if f.suffix.lower() == ".pdf":
            pdfs.append(f.name)
            continue
        if f.suffix.lower() not in (".html", ".htm") or not f.is_file():
            continue
        data = f.read_bytes()
        address = page_address(data)
        if not address:
            report.append((f.name, "FAILED", ["could not tell which address this page came from"]))
            continue
        m = re.match(r"^https?://archive\.(?:li|ph|is|today|md|vn)/[\d.]+-\d+/(https?:/+.+)$", address)
        if m:  # a page saved from archive.today: use the original article's address
            address = re.sub(r"^(https?):/+", r"\1://", m.group(1))
        target = existing.get(norm(address))
        notes = ["from a page you saved"]
        print(("replacing " + target.name) if target else ("new article from " + address), flush=True)
        store_page(address, address, data, notes, report, replace=target, local_base=f.parent)
        done.mkdir(exist_ok=True)
        f.rename(done / f.name)
        files = f.with_name(f.stem + "_files")
        if files.is_dir():
            files.rename(done / files.name)
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(ROOT / "fetch-report.txt", "a", encoding="utf-8") as out:
        out.write(f"\n===== Saved pages {stamp} =====\n")
        for name, status, notes in report:
            out.write(f"\n[{status}] {name}\n" + "".join(f"    - {n}\n" for n in notes))
    print(f"\nProcessed {len(report)} saved page(s); moved to saved/done/. See fetch-report.txt")
    if pdfs:
        print("PDFs left in saved/ (move each into its article folder as original.pdf, see README): " + ", ".join(pdfs))


def read_front_matter(text):
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        return None, text
    fm = {}
    for line in m.group(1).splitlines():
        k, _, v = line.partition(":")
        v = v.strip()
        try:
            fm[k.strip()] = json.loads(v) if v else None
        except ValueError:
            fm[k.strip()] = v.strip('"')
    return fm, m.group(2)


def repair():
    """Fix articles fetched by an earlier version: clean printed URLs and authors, retry missing images."""
    fixed_imgs = still_missing = 0
    for md in sorted(ARTICLES.glob("*/index.md")):
        fm, body = read_front_matter(md.read_text(encoding="utf-8"))
        if fm is None:
            continue
        original = fm.get("link") or fm.get("url")
        if original:
            fm["link"] = original
            fm["url"] = clean_url(original)
        fm["author"] = clean_author(fm.get("author"), fm.get("site"))
        if not fm.get("pdf") and body.strip():
            page = fm["url"] or ""
            body = re.sub(r"\*\[Image could not be downloaded: ([^\]]+)\]\*", r"![](\1)", body)
            notes = []
            before = len(re.findall(r"!\[[^\n]*?\]\(\s*<?https?://", body))
            body, _ = localise_images(body, page, md.parent, notes)
            after = len(re.findall(r"\*\[Image could not be downloaded", body))
            fixed_imgs += before - after
            still_missing += after
            review = [r for r in (fm.get("review") or []) if "image(s) could not be downloaded" not in r]
            if after:
                review.append(f"{after} image(s) could not be downloaded")
            fm["review"] = review or None
        if not fm.get("author") and "no author found: fill it in" not in (fm.get("review") or []):
            fm["review"] = (fm.get("review") or []) + ["no author found: fill it in"]
        md.write_text(front_matter(fm) + body.strip() + "\n", encoding="utf-8")
        print("checked", md.parent.name, flush=True)
    print(f"\nDone. Images still missing: {still_missing} (listed in each article's review notes).")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--refetch", action="store_true")
    ap.add_argument("--repair", action="store_true",
                    help="clean URLs and authors and retry missing images in articles already fetched")
    ap.add_argument("--saved", action="store_true",
                    help="use pages saved from the browser in saved/ (paywalled or blocked articles)")
    a = ap.parse_args()
    if a.repair:
        repair()
        return
    if a.saved:
        process_saved()
        return

    if a.only:
        urls = [a.only]
    else:
        lines = (ROOT / "urls.txt").read_text(encoding="utf-8").splitlines()
        urls = [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]
    urls = list(dict.fromkeys(urls))  # drop duplicates, keep order
    ARTICLES.mkdir(exist_ok=True)
    seen = already_fetched()
    report = []
    for i, url in enumerate(urls, 1):
        if url in seen and not a.refetch:
            continue
        print(f"[{i}/{len(urls)}] {url}", flush=True)
        try:
            fetch_one(url, report)
        except Exception as e:
            report.append((url, "FAILED", [f"{e.__class__.__name__}: {e}"]))
        time.sleep(1)  # be polite to the sites

    if not report:
        print("Nothing new to fetch.")
        return
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(ROOT / "fetch-report.txt", "a", encoding="utf-8") as f:
        f.write(f"\n===== Fetch run {stamp} =====\n")
        for url, status, notes in report:
            f.write(f"\n[{status}] {url}\n" + "".join(f"    - {n}\n" for n in notes))
    counts = {s: sum(1 for _, x, _ in report if x == s) for s in ("OK", "REVIEW", "FAILED")}
    print(f"\nDone: {counts['OK']} ok, {counts['REVIEW']} to review, {counts['FAILED']} failed. See fetch-report.txt")


if __name__ == "__main__":
    main()
