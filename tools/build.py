#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["pyyaml", "pillow"]
# ///
"""Build the volumes: one interior PDF and one cover PDF per volume, ready for Lulu.

Each article lives in articles/<folder>/index.md with YAML front matter:
  title, author, site, published (YYYY-MM-DD), url, and optionally pdf: <file>
  (for studies whose original PDF pages are inserted as they are).

Usage:
  uv run tools/build.py            final volumes into volumes/
  uv run tools/build.py --draft    quick review copies with low-resolution images
Settings (title, pages per volume, layout) live in compendium.yaml.
"""
import argparse, datetime as dt, re, shutil, subprocess, sys
from pathlib import Path

import yaml
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "template"


def latex_escape(s: str) -> str:
    rep = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
           "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    s = "".join(rep.get(c, c) for c in str(s))
    # typographic quotes and dashes
    s = re.sub(r'(^|[\s(\[])"', r"\1``", s).replace('"', "''")
    s = re.sub(r"(^|[\s(\[])'", r"\1`", s)
    s = s.replace(" -- ", "\u2013").replace("---", "\u2014")
    return CJK.sub(r"\\cjk{\1}", s)


TRACKING = re.compile(r"^(utm_.*|campaign_id|instance_id|nl|regi_id|segment_id|user_id|smid|smtyp|sgrp|"
                      r"referringSource|ref|ref_src|fbclid|gclid|mc_cid|mc_eid|_hsenc|_hsmi|mkt_tok|cmpid|"
                      r"share|giftcopy|unlocked_article_code|triedRedirect|publication_id|post_id|isFreemail|"
                      r"igshid|si)$", re.I)


def clean_url(url: str) -> str:
    """Never print tracking or personal parameters (e.g. newsletter user ids) or #fragments."""
    from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
    u = urlparse(str(url).strip())
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if not TRACKING.match(k)]
    return urlunparse(u._replace(query=urlencode(q), fragment=""))


CJK = re.compile("([\u3000-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]+)")


def url_display(url: str) -> str:
    bare = re.sub(r"^https?://", "", url).rstrip("/")
    return r"\url{" + bare.replace("\\", "/").replace("%", r"\%").replace("#", r"\#") + "}"


def qr_payload(url: str) -> str:
    out = []
    for c in url:
        out.append("\\" + c if c in "#%&{}\\~_^$" else c)
    return "".join(out)


def nice_date(d) -> str:
    if isinstance(d, (dt.date, dt.datetime)):
        return f"{d.day} {d:%B %Y}"
    s = str(d or "").strip()
    for fmt, out in (("%Y-%m-%d", None), ("%Y-%m", "%B %Y"), ("%Y", "%Y")):
        try:
            x = dt.datetime.strptime(s, fmt)
            return f"{x.day} {x:%B %Y}" if out is None else x.strftime(out)
        except ValueError:
            pass
    return s or "date unknown"


def read_article(d: Path):
    text = (d / "index.md").read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not m:
        sys.exit(f"{d}: missing front matter")
    meta = yaml.safe_load(m.group(1)) or {}
    return meta, m.group(2)


DRAFT = False  # --draft: small, low-resolution images so the PDF is quick to share and review
MAX_IMG_W_PX, MAX_IMG_H_PX = 1410, 1620  # 300 PPI at the largest size an image is printed


def greyscale_images(src_dir: Path, dst_dir: Path):
    if not (src_dir / "images").is_dir():
        return
    (dst_dir / "images").mkdir(parents=True, exist_ok=True)
    for f in (src_dir / "images").iterdir():
        suffix = f.suffix.lower()
        if suffix == ".svg":  # vector images: render to a bitmap first
            tmp = dst_dir / "images" / (f.stem + ".svg.png")
            r = subprocess.run(["rsvg-convert", "-w", "1600", "-b", "white", "-o", str(tmp), str(f)],
                               capture_output=True)
            if r.returncode != 0:
                continue
            f, suffix = tmp, ".png"
        if suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".avif"}:
            try:
                im = Image.open(f)
                im.load()
            except Exception:
                continue  # unreadable image: the page shows "[Image missing]"
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = Image.new("RGBA", im.size, "white")
                im = Image.alpha_composite(bg, im)
            im = im.convert("L")
            stem = f.stem.removesuffix(".svg")
            if DRAFT:
                im.thumbnail((800, 800))
                im.save(dst_dir / "images" / (stem + ".jpg"), quality=70)
                continue
            # cap at ~300 PPI: an image is printed at most as wide as the text column (4.7 in)
            # and at most 0.6 of the page height (5.4 in). The PPI written into the file keeps its
            # natural size unchanged, so the page layout does not move.
            scale = min(1.0, MAX_IMG_W_PX / im.width, MAX_IMG_H_PX / im.height)
            dpi = 72.0
            if scale < 1.0:
                im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS)
                dpi = 72.0 * scale
            if suffix in {".jpg", ".jpeg", ".webp", ".avif"}:  # photographs: JPEG is far smaller
                im.save(dst_dir / "images" / (stem + ".jpg"), quality=90, dpi=(dpi, dpi))
            else:  # charts, screenshots, line art: lossless
                im.save(dst_dir / "images" / (stem + ".png"), dpi=(dpi, dpi))


JUNK_LINE = re.compile(r"^\s*(Advertisement|Supported by|Share full article|Read in app|Listen to this article.*|"
                       r"\[SKIP ADVERTISEMENT\]\(.*\)|\[(Order Reprints|Today.s Paper|Subscribe)\]\(.*\)\|?)\s*$")
JUNK_TAIL = re.compile(r"^#+\s*(Related Content|More on this story|Most Popular|Read more|Recommended)\s*$", re.M)


def strip_site_junk(body: str) -> str:
    """Remove newspaper boilerplate (ads, reprint and subscribe links, related-content tails)."""
    m = JUNK_TAIL.search(body)
    if m:
        body = body[:m.start()]
    return "\n".join(l for l in body.splitlines() if not JUNK_LINE.match(l))


IMG_TOKEN = re.compile(r"\[!\[(?:\\.|[^\]\\])*\]\([^)\s]*\)\]\([^)]*\)|!\[(?:\\.|[^\]\\])*\]\([^)\s]*\)")


def isolate_images(body: str) -> str:
    """Give every image a paragraph of its own. An image that shares a line with text or with a
    heading is set inline at full column width, which pushes it off the page."""
    out = []
    for line in body.split("\n"):
        tokens = IMG_TOKEN.findall(line)
        rest = IMG_TOKEN.sub("", line).strip()
        prefix = re.match(r"^\s*(#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)?", line).group(1) or ""
        if not tokens or not rest or rest.strip("#>-*+ ") == "" or (prefix and (prefix[0] in "-*+" or prefix[0].isdigit())):
            out.append(line)
            continue
        # a linked image keeps just the image: a link cannot be followed on paper
        images = [re.sub(r"^\[(!\[.*?\]\([^)\s]*\))\]\([^)]*\)$", r"\1", t) for t in tokens]
        text = IMG_TOKEN.sub("", line).rstrip()
        if prefix.startswith(">"):
            for im in images:
                out += ["> " + im, ">"]
            out.append(text)
        else:
            for im in images:
                out += ["", im, ""]
            out.append(text)
    return "\n".join(out)


def respace_bold(body: str) -> str:
    """Extraction sometimes drops the space beside bold text ("**Fido**was", "program.**The").
    Pair up the ** marks on each line and put the missing spaces back."""
    out = []
    for line in body.split("\n"):
        marks = [m.start() for m in re.finditer(r"\*\*", line)]
        if not marks or len(marks) % 2 or line.lstrip().startswith(("```", "    ")):
            out.append(line); continue
        res, last = [], 0
        for n, pos in enumerate(marks):
            res.append(line[last:pos])
            before = line[pos - 1] if pos else ""
            after = line[pos + 2] if pos + 2 < len(line) else ""
            if n % 2 == 0 and re.match(r"[A-Za-z0-9.,;:!?)]", before):   # opening mark
                res.append(" ")
            res.append("**")
            if n % 2 == 1 and re.match(r"[A-Za-z0-9(]", after):          # closing mark
                res.append(" ")
            last = pos + 2
        res.append(line[last:])
        out.append("".join(res))
    return "\n".join(out)


def body_to_latex(body: str, aid: str, image_root: Path, layout: str) -> str:
    body = re.sub(r"\[Image could not be downloaded: [^\]]*\]", "[Image missing]", body)
    body = isolate_images(strip_site_junk(body))
    body = respace_bold(body)
    # a link run straight into the next word ("[Macintosh](…)with") lost its space in extraction
    body = re.sub(r"(?<!!)(\[[^\]\n]*\]\([^)\s]+\))(?=[A-Za-z])", r"\1 ", body)
    def local_image(m):  # point at whichever converted file exists (.jpg for photos, .png otherwise)
        stem = m.group(1)
        for ext in (".jpg", ".png"):
            if (image_root / "images" / (stem + ext)).exists():
                return f"](images/{stem}{ext}"
        return f"](images/{stem}.png"
    body = re.sub(r"\]\(images/([^)\s]+)\.(jpe?g|png|gif|webp|tiff?|avif|svg)", local_image, body)
    env = {"IMAGE_ROOT": str(image_root), "PATH": "/usr/bin:/bin:/usr/local/bin"}
    tex = subprocess.run(
        ["pandoc", "-f", "markdown+smart-auto_identifiers-raw_tex-raw_attribute", "-t", "latex", "--no-highlight", "--wrap=preserve",
         f"--id-prefix={aid}-", f"--lua-filter={TEMPLATE / 'print.lua'}"],
        input=body, capture_output=True, text=True, env=env, check=True).stdout
    tex = tex.replace("\\begin{verbatim}", "\\begin{codeblock}").replace("\\end{verbatim}", "\\end{codeblock}")
    if layout == "twocol":
        tex = longtable_to_tabular(tex)
    if layout == "margin":
        tex = captions_to_margin(tex)
    return tex


def captions_to_margin(tex: str) -> str:
    """Margin layout: a figure's caption becomes a margin note beside the foot of the image. Margin
    notes and captions then share one queue in the margin, so they stack instead of overlapping."""
    out, pos = [], 0
    while True:
        i = tex.find("\\begin{figure}", pos)
        if i < 0:
            out.append(tex[pos:]); break
        j = tex.index("\\end{figure}", i) + len("\\end{figure}")
        block, caption = tex[i:j], ""
        k = block.find("\\caption{")
        if k >= 0:
            a = b = k + len("\\caption{"); depth = 1
            while depth:
                depth += {"{": 1, "}": -1}.get(block[b], 0); b += 1
            caption = block[a:b - 1]
            block = block[:k] + block[b:]
        out.append(tex[pos:i])
        caption = re.sub(r"^\s*(.+?)\s+\1\s*$", r"\1", caption, flags=re.S)  # "Name Name" -> "Name"
        plain = re.sub(r"\\[a-zA-Z]+|[{}]", "", caption).strip()
        if re.match(r"^(https?:|www\.)", plain) or (" " not in plain and len(plain) > 25):
            caption = ""  # an address or a file name is no caption
        graphics = "\n".join(l for l in block.splitlines() if l.strip().startswith("\\includegraphics"))
        # the image sits on its own line, and the caption is attached to that same line,
        # so the two always stay on the same page
        note = ("\\marginpar{\\figcaption{" + caption + "}}") if caption.strip() else ""
        out.append("\\par\\vspace{0.7\\baselineskip}\\noindent\\makebox[\\linewidth]{" + graphics + "}"
                   + note + "\\par\\vspace{0.7\\baselineskip}\n")
        pos = j
    return "".join(out)


def longtable_to_tabular(tex: str) -> str:
    """longtable cannot be used in two-column mode; turn each one into a centred tabular."""
    out, pos, opener = [], 0, "\\begin{longtable}[]{"
    while True:
        i = tex.find(opener, pos)
        if i < 0:
            out.append(tex[pos:]); break
        out.append(tex[pos:i])
        j, depth = i + len(opener), 1          # find the end of the column spec
        while depth:
            depth += {"{": 1, "}": -1}.get(tex[j], 0); j += 1
        spec = tex[i + len(opener) - 1:j].replace("\\columnwidth", "\\linewidth")
        k = tex.index("\\end{longtable}", j)
        inner = tex[j:k]
        seg = {}
        for marker in ("\\endfirsthead", "\\endhead", "\\endfoot", "\\endlastfoot"):
            if marker in inner:
                before, inner = inner.split(marker, 1)
                seg[marker] = before
        head = seg.get("\\endfirsthead", seg.get("\\endhead", ""))
        foot = seg.get("\\endlastfoot", seg.get("\\endfoot", ""))
        rows = "\n".join(l for l in (head + inner + foot).splitlines()
                         if not l.lstrip().startswith("\\caption"))
        out.append("\\begin{center}\\small\\begin{tabular}" + spec + rows +
                   "\n\\end{tabular}\\end{center}")
        pos = k + len("\\end{longtable}")
    return "".join(out)


def load_config(path: Path) -> dict:
    cfg = {"title": "Compendium", "subtitle": "Collected articles", "pages_per_volume": 200, "layout": "margin"}
    if path.exists():
        cfg.update(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    return cfg


def roman(n: int) -> str:
    out = ""
    for v, r in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
                 (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out += r; n -= v
    return out


def clean_title(t: str) -> str:
    return re.sub(r"\s*\(Published \d{4}\)\s*$", "", str(t)).strip()


def load_items(dirs):
    items = []
    for d in dirs:
        meta, body = read_article(d)
        meta["title"] = clean_title(meta.get("title") or d.name)
        items.append((meta, body, d))
    items.sort(key=lambda t: str(t[0].get("published") or "9999"))
    return items


def byline(meta) -> tuple[str, str]:
    """(author line, small line above the title). Without an author, the site name takes its place."""
    author, site = meta.get("author"), meta.get("site") or ""
    if author:
        return latex_escape(author), latex_escape(site)
    return latex_escape(site or "Unknown author"), ""


def write_volume(items, build: Path, cfg: dict, volume: str, layout: str) -> Path:
    shutil.rmtree(build, ignore_errors=True)
    build.mkdir(parents=True)
    title = latex_escape(cfg["title"])
    years = [str(m.get("published"))[:4] for m, _, _ in items if m.get("published")]
    span = (f"Articles published {min(years)}\u2013{max(years)}" if min(years) != max(years)
            else f"Articles published {years[0]}") if years else ""
    parts = [r"\def\Layout{%s}" % layout] + ([r"\def\BodySize{%s}" % cfg["font_size"]] if cfg.get("font_size") else []) + [
             r"\input{%s}" % (TEMPLATE / "preamble.tex"),
             r"\renewcommand{\VolumeLabel}{%s \textperiodcentered{} %s}" % (title, latex_escape(volume)),
             r"\begin{document}", r"\frontmatter", r"\pagestyle{empty}",
             r"\titlepg{%s}{%s}{%s}{%s}" % (title, latex_escape(volume), span, latex_escape(cfg["subtitle"])),
             r"\colophon{%s}" % (
                 f"{title}, {latex_escape(volume)}. Compiled {nice_date(dt.date.today())}."
                 r"\par Set in TeX Gyre Pagella with \LaTeX."
                 r"\par Every piece in this volume remains the work and property of its author and "
                 r"original publisher. The address of each original is printed on its title page "
                 r"and in the list of sources at the back. This volume is a private copy for personal reading."),
             r"\contentspage",
             r"\mainmatter", r"\pagestyle{fancy}"]

    for i, (meta, body, d) in enumerate(items, 1):
        aid = f"a{i:03d}"
        url = clean_url(meta["url"]) if meta.get("url") else ""
        kind = "Study" if meta.get("pdf") else latex_escape(meta.get("kind", "Article"))
        author, site = byline(meta)
        parts.append(r"\articletitlepage{%s}{%s}{%s}{%s}{%s}{%s}{%s}" % (
            latex_escape(meta["title"]), author, site, nice_date(meta.get("published")),
            url_display(url) if url else "", qr_payload(url) if url else "none", kind))
        if meta.get("pdf"):
            parts.append(r"\insertstudy{%s}" % (d / meta["pdf"]))
        else:
            greyscale_images(d, build / aid)
            tex = body_to_latex(body, aid, build / aid, layout)
            (build / f"{aid}.tex").write_text(tex, encoding="utf-8")
            parts += [r"\articlebodystart", r"\input{%s}" % (build / f"{aid}.tex"), r"\articlebodystop"]

    parts.append(r"\sourcesheading")
    for meta, _, d in items:
        author = meta.get("author")
        who = ", ".join(latex_escape(x) for x in (author, meta.get("site")) if x)
        parts.append(r"\sourceentry{%s}{%s}{%s}{%s}" % (
            latex_escape(meta["title"]), who, nice_date(meta.get("published")),
            url_display(clean_url(meta["url"])) if meta.get("url") else ""))
    parts.append(r"\cleardoublepage")  # an even page count, as printers want
    parts.append(r"\end{document}")
    (build / "main.tex").write_text("\n".join(parts) + "\n", encoding="utf-8")
    return build / "main.tex"


def write_cover(items, build: Path, cfg: dict, volume: str, spine_in: float) -> Path:
    """The printed cover as one spread: back, spine and front, with 0.125 in bleed all round
    (Lulu's layout). The spine width comes from the interior's page count."""
    shutil.rmtree(build, ignore_errors=True)
    build.mkdir(parents=True)
    bleed, trim_w, trim_h = 0.125, 8.5, 11.0
    width, height = 2 * bleed + 2 * trim_w + spine_in, 2 * bleed + trim_h
    spine_l = bleed + trim_w
    spine_r = spine_l + spine_in
    title = latex_escape(cfg["title"])
    years = [str(m.get("published"))[:4] for m, _, _ in items if m.get("published")]
    span = (f"{min(years)}–{max(years)}" if min(years) != max(years) else years[0]) if years else ""
    titles = r" \textperiodcentered{} ".join(latex_escape(m["title"]) for m, _, _ in items)
    numeral = volume.split()[-1]
    tex = r"""\documentclass{article}
\usepackage[paperwidth=%(W).4fin,paperheight=%(H).4fin,margin=0pt]{geometry}
\usepackage{fontspec,tikz,xcolor}
\setmainfont{texgyrepagella}[Extension=.otf,UprightFont=*-regular,ItalicFont=*-italic,BoldFont=*-bold,Numbers=OldStyle]
\pagestyle{empty}\parindent=0pt
\begin{document}
\begin{tikzpicture}[remember picture,overlay,x=1in,y=1in,shift={(current page.south west)}]
  %% every title in the volume, as grey texture over the whole cover, running off all four edges
  %% (the block is wider than the cover, so lines are cut at both outer edges as well as top and bottom)
  \node[anchor=north west,inner sep=0,text width=%(TW).4fin,align=justify,text=black!38,
        font={\fontsize{19}{25}\selectfont}] at (-0.7,%(H).4f+0.17)
     {%(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s \textperiodcentered{} %(T)s};
  %% front: the name on a white band
  \fill[white] (%(SR).4f,%(CY).4f-1.25) rectangle (%(W).4f,%(CY).4f+1.25);
  \draw[line width=1.2pt] (%(SR).4f,%(CY).4f-1.25) -- (%(W).4f,%(CY).4f-1.25);
  \draw[line width=1.2pt] (%(SR).4f,%(CY).4f+1.25) -- (%(W).4f,%(CY).4f+1.25);
  \node at (%(FX).4f,%(CY).4f+0.42) {\fontsize{62}{64}\selectfont\addfontfeature{LetterSpace=10}\scshape\MakeLowercase{%(TITLE)s}};
  \node at (%(FX).4f,%(CY).4f-0.22) {\fontsize{14}{16}\selectfont\addfontfeature{LetterSpace=14}\scshape\MakeLowercase{%(SUB)s}};
  \node at (%(FX).4f,%(CY).4f-0.78) {\itshape\fontsize{15}{18}\selectfont %(VOL)s \quad\textperiodcentered\quad %(SPAN)s};
  %% back: a smaller band
  \fill[white] (0,%(CY).4f-0.75) rectangle (%(SL).4f,%(CY).4f+0.75);
  \draw[line width=0.6pt] (0,%(CY).4f-0.75) -- (%(SL).4f,%(CY).4f-0.75);
  \draw[line width=0.6pt] (0,%(CY).4f+0.75) -- (%(SL).4f,%(CY).4f+0.75);
  \node[align=center] at (%(BX).4f,%(CY).4f)
     {\fontsize{13}{18}\selectfont\addfontfeature{LetterSpace=8}\scshape\MakeLowercase{%(TITLE)s}\\[1pt]
      \itshape\fontsize{11}{15}\selectfont %(SUB)s\\[4pt]
      \itshape\fontsize{12}{16}\selectfont %(N)d articles, published %(SPAN)s};
  %% spine: white, with the name and the volume number reading top to bottom
  \fill[white] (%(SL).4f,0) rectangle (%(SR).4f,%(H).4f);
  \draw[line width=0.4pt] (%(SL).4f,0) -- (%(SL).4f,%(H).4f);
  \draw[line width=0.4pt] (%(SR).4f,0) -- (%(SR).4f,%(H).4f);
  \node[rotate=-90] at (%(SX).4f,%(H).4f-3.0) {\fontsize{%(SF).1f}{%(SF).1f}\selectfont\addfontfeature{LetterSpace=12}\scshape\MakeLowercase{%(TITLE)s}};
  \node[rotate=-90] at (%(SX).4f,1.1) {\fontsize{%(NF).1f}{%(NF).1f}\selectfont %(NUM)s};
\end{tikzpicture}
\end{document}
""" % {"W": width, "H": height, "TW": width + 1.4, "T": titles, "SR": spine_r, "SL": spine_l,
           "CY": height / 2, "FX": spine_r + trim_w / 2, "BX": bleed + trim_w / 2, "SX": (spine_l + spine_r) / 2,
           "TITLE": title, "SUB": latex_escape(cfg.get("cover_subtitle", "")), "VOL": latex_escape(volume), "SPAN": span, "N": len(items), "NUM": numeral,
           "SF": max(8.0, min(24.0, spine_in * 72 * 0.42)), "NF": max(9.0, min(30.0, spine_in * 72 * 0.5))}
    (build / "main.tex").write_text(tex, encoding="utf-8")
    return build / "main.tex"


def run_latex(build: Path, passes: int):
    for _ in range(passes):
        r = subprocess.run(["xelatex", "-interaction=nonstopmode", "-halt-on-error", "main.tex"],
                           cwd=build, capture_output=True, text=True)
        if r.returncode != 0:
            print(r.stdout[-4000:])
            sys.exit("LaTeX failed; see main.log in " + str(build))
    return build / "main.pdf"


def measure(items, build: Path, cfg, layout) -> list[int]:
    """Pages each article takes, from one LaTeX pass over everything."""
    write_volume(items, build, cfg, "Measure", layout)
    run_latex(build, 1)
    aux = (build / "main.aux").read_text(encoding="utf-8", errors="ignore")
    starts = {int(n): int(p) for n, p in re.findall(r"\\newlabel\{art:(\d+)\}\{\{[^}]*\}\{(\d+)\}", aux)}
    end = int(re.search(r"\\newlabel\{sources\}\{\{[^}]*\}\{(\d+)\}", aux).group(1))
    pages = []
    for i in range(1, len(items) + 1):
        nxt = starts.get(i + 1, end)
        pages.append(max(1, nxt - starts[i]))
    return pages


def split_volumes(pages: list[int], per_volume: int, overhead: int = 10) -> list[tuple[int, int]]:
    """Split articles (in order) into as few volumes as fit the target, then make the largest
    volume as small as possible, so the volumes come out close to one another in size."""
    room = max(20, per_volume - overhead)

    def greedy(cap):
        cuts, start, size = [], 0, 0
        for k, p in enumerate(pages):
            if size and size + p > cap:
                cuts.append((start, k)); start, size = k, 0
            size += p
        cuts.append((start, len(pages)))
        return cuts

    cap = max(room, max(pages))
    n = len(greedy(cap))  # fewest volumes that fit
    # best split into n volumes: dynamic programming that minimises the spread around the mean size
    prefix = [0]
    for p in pages:
        prefix.append(prefix[-1] + p)
    mean = prefix[-1] / n
    INF = float("inf")
    best = [[INF] * (len(pages) + 1) for _ in range(n + 1)]
    back = [[0] * (len(pages) + 1) for _ in range(n + 1)]
    best[0][0] = 0
    for v in range(1, n + 1):
        for j in range(1, len(pages) + 1):
            for i in range(j - 1, -1, -1):
                size = prefix[j] - prefix[i]
                if size > cap and j - i > 1:
                    break
                if best[v - 1][i] < INF:
                    cost = best[v - 1][i] + (size - mean) ** 2
                    if cost < best[v][j]:
                        best[v][j], back[v][j] = cost, i
    cuts, j = [], len(pages)
    for v in range(n, 0, -1):
        i = back[v][j]
        cuts.append((i, j)); j = i
    return cuts[::-1]


def main():
    ap = argparse.ArgumentParser(description="Build Compendium volumes. Settings live in compendium.yaml.")
    ap.add_argument("--config", default=str(ROOT / "compendium.yaml"))
    ap.add_argument("--articles-dir", default=str(ROOT / "articles"))
    ap.add_argument("--out-dir", default=str(ROOT / "volumes"))
    ap.add_argument("--layout", choices=["margin", "twocol", "single"])
    ap.add_argument("--draft", action="store_true", help="low-resolution images, for review copies")
    ap.add_argument("--single", metavar="OUT.pdf", help="build the given articles as one volume instead")
    ap.add_argument("--volume", default="Volume I", help="volume label with --single")
    ap.add_argument("articles", nargs="*")
    a = ap.parse_args()
    global DRAFT
    DRAFT = a.draft
    cfg = load_config(Path(a.config))
    layout = a.layout or cfg["layout"]

    dirs = [Path(p).resolve() for p in a.articles] or sorted(Path(a.articles_dir).resolve().glob("*/"))
    dirs = [d for d in dirs if (d / "index.md").exists()]
    items = load_items(dirs)
    pending = [d.name for m, _, d in items if m.get("review")]
    if pending:
        print(f"Note: {len(pending)} articles still have a 'review' list in their front matter.")

    if a.single:
        out = Path(a.single).resolve()
        build = out.parent / (out.stem + "-build")
        write_volume(items, build, cfg, a.volume, layout)
        shutil.copy(run_latex(build, 3), out)
        print("wrote", out)
        return

    out_dir = Path(a.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / "_build"
    print(f"Measuring {len(items)} articles ...", flush=True)
    pages = measure(items, work / "measure", cfg, layout)
    with open(out_dir / "article-lengths.csv", "w", encoding="utf-8", newline="") as fh:
        import csv
        w = csv.writer(fh)
        w.writerow(["pages", "words", "published", "title", "site", "folder"])
        rows = [(pg, len(re.findall(r"\w+", body)), m.get("published") or "", m["title"], m.get("site") or "", d.name)
                for pg, (m, body, d) in zip(pages, items)]
        for r in sorted(rows, key=lambda r: -r[0]):
            w.writerow(r)
    cuts = split_volumes(pages, int(cfg["pages_per_volume"]))
    print(f"{sum(pages)} pages of articles -> {len(cuts)} volumes of about {cfg['pages_per_volume']} pages")
    for v, (i, j) in enumerate(cuts, 1):
        label = f"Volume {roman(v)}"
        build = work / f"vol{v}"
        write_volume(items[i:j], build, cfg, label, layout)
        pdf = run_latex(build, 3)
        base = f"{cfg['title']} - Volume {v}" + (" (draft)" if DRAFT else "")
        shutil.copy(pdf, out_dir / f"{base} - interior.pdf")
        npages = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", str(pdf)],
                     capture_output=True, text=True).stdout).group(1))
        # spine width: a value in compendium.yaml wins, else Lulu's paperback formula
        spine = (cfg.get("spine_width_in") or {}).get(v) or round(npages / 444 + 0.06, 3)
        write_cover(items[i:j], work / f"cover{v}", cfg, label, spine)
        shutil.copy(run_latex(work / f"cover{v}", 2), out_dir / f"{base} - cover.pdf")
        first, last = (items[k][0].get("published") or "undated" for k in (i, j - 1))
        print(f"  {base}: {j - i} articles, {npages} interior pages, spine {spine} in, {first} to {last}", flush=True)


if __name__ == "__main__":
    main()
