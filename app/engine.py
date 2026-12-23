# Site Publisher - engine
# Pure logic, no network and no window: read a page, work out its index card,
# keep the index page, the tab bar, the zoom and site.json in step.
# Standard library only.

import datetime
import html
import io
import json
import os
import re
import shutil
import zipfile
from html.parser import HTMLParser
from urllib.parse import quote, unquote

VERSION = "1.10"

# ----------------------------------------------------------------------------
# Small HTML tree that remembers where every element sits in the source text,
# so one card can be rewritten without touching anything else in the file.
# ----------------------------------------------------------------------------

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr"}


class Node:
    __slots__ = ("tag", "attrs", "start", "start_end", "end_start", "end",
                 "children", "parent")

    def __init__(self, tag, attrs, start, start_end, parent):
        self.tag = tag
        self.attrs = attrs
        self.start = start
        self.start_end = start_end
        self.end_start = start_end
        self.end = start_end
        self.children = []
        self.parent = parent

    def cls(self):
        return (self.attrs.get("class") or "").split()

    def walk(self):
        for c in self.children:
            yield c
            yield from c.walk()

    def find_all(self, tag):
        return [n for n in self.walk() if n.tag == tag]

    def find(self, tag):
        for n in self.walk():
            if n.tag == tag:
                return n
        return None


class _Builder(HTMLParser):
    def __init__(self, src):
        super().__init__(convert_charrefs=False)
        self.src = src
        self.lines = [0]
        i = src.find("\n")
        while i != -1:
            self.lines.append(i + 1)
            i = src.find("\n", i + 1)
        self.root = Node("#root", {}, 0, 0, None)
        self.root.end = self.root.end_start = len(src)
        self.stack = [self.root]

    def _off(self):
        line, col = self.getpos()
        return self.lines[line - 1] + col

    def _open(self, tag, attrs):
        pos = self._off()
        raw = self.get_starttag_text() or ""
        node = Node(tag, {k: (v if v is not None else "") for k, v in attrs},
                    pos, pos + len(raw), self.stack[-1])
        self.stack[-1].children.append(node)
        return node

    def handle_starttag(self, tag, attrs):
        node = self._open(tag, attrs)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs)

    def handle_endtag(self, tag):
        pos = self._off()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                gt = self.src.find(">", pos)
                end = (gt + 1) if gt != -1 else len(self.src)
                for n in self.stack[i + 1:]:      # children left open
                    n.end_start = n.end = pos
                self.stack[i].end_start = pos
                self.stack[i].end = end
                del self.stack[i:]
                return

    def finish(self):
        for n in self.stack[1:]:
            n.end_start = n.end = len(self.src)
        return self.root


def parse(src):
    b = _Builder(src)
    try:
        b.feed(src)
        b.close()
    except Exception:
        pass
    return b.finish()


_DROP = re.compile(r"(?is)<(svg|script|style)\b.*?</\1\s*>")
_TAG = re.compile(r"(?s)<[^>]*>")


def strip_tags(fragment, sep=" "):
    x = _DROP.sub(" ", fragment)
    x = _TAG.sub(sep, x)
    return re.sub(r"\s+", " ", html.unescape(x)).strip()


def text_of(src, node, sep=" "):
    return strip_tags(src[node.start_end:node.end_start], sep)


def own_text(src, node):
    """Text that sits directly inside node, outside its child elements."""
    out, pos = [], node.start_end
    for c in node.children:
        out.append(src[pos:c.start])
        pos = c.end
    out.append(src[pos:node.end_start])
    return re.sub(r"\s+", " ", html.unescape("".join(out))).strip()


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slim(src):
    """A light copy of a page for reading: embedded images and drawings removed."""
    x = re.sub(r"data:[a-zA-Z0-9/+.\-]+;base64,[A-Za-z0-9+/=\s]{64,}", "data:,", src)
    x = re.sub(r"(?is)<svg\b.*?</svg\s*>", "", x)
    return x


# ----------------------------------------------------------------------------
# Dates and small text helpers
# ----------------------------------------------------------------------------

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
AP = ["Jan", "Feb", "Mar", "Apr", "May", "June", "July", "Aug", "Sept", "Oct", "Nov", "Dec"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_MON = (r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|"
        r"Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
DATE_RE = re.compile(
    r"(?:\b(Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)[a-z]*\.?,?\s+)?"
    r"\b" + _MON + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)
ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
PAGES_RE = re.compile(r"(\d+)[\s|]*(?:PDF[\s|]+)?pages?\b", re.I)
IMAGES_RE = re.compile(r"(\d+)[\s|]*(?:original[\s|]+)?(?:images?|photos?)\b|"
                       r"original[\s|]+(?:images?|photos?)[\s|:]*(\d+)", re.I)
_SEC = r"\d[\d.]*(?:\s?[–—-]\s?\d[\d.]*)?"
BOOK_RE = re.compile(
    r"\b([A-Z][A-Za-z]+)\s+(?:\d+(?:st|nd|rd|th)\s+ed(?:ition|\.)?,?\s+)?"
    r"(§\s?" + _SEC + r"(?:,\s*§?\s?" + _SEC + r")*)")


def find_date(text):
    m = DATE_RE.search(text or "")
    if m:
        mon = m.group(2)[:3].lower()
        idx = [x[:3].lower() for x in MONTHS].index(mon) + 1
        try:
            return datetime.date(int(m.group(4)), idx, int(m.group(3))), m
        except ValueError:
            return None, None
    m = ISO_RE.search(text or "")
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))), m
        except ValueError:
            pass
    return None, None


def render_date(d, weekday="full", month="full"):
    wd = ""
    if weekday == "full":
        wd = DAYS[d.weekday()] + ", "
    elif weekday == "abbr":
        wd = DAYS[d.weekday()][:3] + " "
    if month == "full":
        mo = MONTHS[d.month - 1]
    elif month == "ap":
        mo = AP[d.month - 1]
    else:
        mo = MONTHS[d.month - 1][:3]
    return "%s%s %d, %d" % (wd, mo, d.day, d.year)


def num_key(num):
    """'Lecture 12' -> ('lecture', (12,)), '13.3-13.4' -> ('', (13, 3))."""
    m = re.search(r"\d+(?:\.\d+)*", num or "")
    if not m:
        return None
    prefix = re.sub(r"[^a-z]+", "", (num[:m.start()]).lower())
    return prefix, tuple(int(x) for x in m.group(0).split("."))


def all_numbers(num):
    return [tuple(int(x) for x in s.split(".")) for s in re.findall(r"\d+(?:\.\d+)*", num or "")]


def slugify(s):
    x = re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")
    return x or "page"


def href_for(name):
    return quote(name, safe=",()'!*-._~")


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "replace"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("latin-1"), "latin-1"


def write_text(path, text, enc="utf-8"):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(text.encode(enc, "replace") if enc != "utf-8-sig" else b"\xef\xbb\xbf" + text.encode("utf-8"))


# ----------------------------------------------------------------------------
# Reading a page: everything a card needs, taken from the page itself
# ----------------------------------------------------------------------------

_SKIP_TOPIC = re.compile(r"at a glance|textbook|homework|^glance$|^top$|^contents$|back to|^last time$|^recap$|"
                         r"^review$|^summary( of formulas)?$|^overview$|^intro(duction)?$|^how it works$", re.I)
_PROPER = {"bayes", "venn", "poisson", "stewart", "devore", "gauss", "euler", "newton", "taylor", "lagrange",
           "green", "stokes", "fubini", "clairaut", "kepler", "cauchy", "riemann", "bernoulli", "markov",
           "chebyshev", "pascal", "fourier", "laplace", "jacobian", "hessian", "maclaurin", "simpson", "i"}


def join_topics(topics, sep):
    """'Dot product', 'Properties', 'Bayes with a tree' -> 'Dot product, properties, Bayes with a tree'."""
    out = []
    for i, t in enumerate(topics[:10]):
        first = re.match(r"[A-Za-z]+", t)
        if i and first and len(first.group(0)) > 1 and first.group(0)[1:].islower() \
                and first.group(0).lower().rstrip("'s") not in _PROPER and first.group(0).lower() not in _PROPER \
                and not re.match(r"[A-Za-z]+['\u2019]s\b", t):
            t = t[0].lower() + t[1:]
        out.append(t)
    return sep.join(out)


def read_page(src, filename=""):
    """Return the facts found on a page.

    num, title, summary, topics[], date (ISO), textbook, pages, images, tab,
    explicit (True when the page carries its own site-card block), plus checks.
    """
    info = {"num": "", "title": "", "summary": "", "topics": [], "date": "",
            "textbook": "", "pages": None, "images": None, "tab": "", "meta": None,
            "text": "", "explicit": False, "warnings": [], "assets": [], "links": []}

    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", src[:200000])
    title_tag = strip_tags(m.group(1)) if m else ""
    info["page_title"] = title_tag
    info["head_closes"] = len(re.findall(r"(?i)</head\s*>", src))
    info["has_back_link"] = bool(re.search(r'(?i)href\s*=\s*["\'](?:\./)?index\.html?["\']', src))

    stem = re.sub(r"\.html?$", "", os.path.basename(filename), flags=re.I)

    light = slim(src)
    root = parse(light)

    # --- the page's own card block wins -------------------------------------
    m = re.search(r'(?is)<script\b[^>]*\bid\s*=\s*["\']site-card["\'][^>]*>(.*?)</script>', light)
    card = None
    if m:
        try:
            card = json.loads(html.unescape(m.group(1)) if "&quot;" in m.group(1) else m.group(1))
        except Exception:
            info["warnings"].append("The page has a site-card block, but it is not valid JSON, so it was ignored.")

    # --- heading ------------------------------------------------------------
    h1 = root.find("h1")
    scope = None
    if h1 is not None:
        scope = h1.parent
        p = h1.parent
        while p is not None and p.tag != "#root":
            if p.tag == "header":
                scope = p
                break
            p = p.parent
        lead = None
        if h1.children:
            first = h1.children[0]
            before = strip_tags(light[h1.start_end:first.start])
            lead_text = text_of(light, first)
            if not before and lead_text and len(lead_text) <= 28 and first.end < h1.end_start:
                rest = strip_tags(light[first.end:h1.end_start])
                if rest:
                    lead = first
                    info["num"] = lead_text
                    info["title"] = re.sub(r"^[\s—–:·|-]+", "", rest)
        if lead is None:
            info["title"] = text_of(light, h1)

    if not info["title"]:
        info["title"] = title_tag or stem

    if not info["num"]:
        parts = re.split(r"\s+[·|—–-]\s+", title_tag, maxsplit=1)
        if len(parts) == 2 and len(parts[0]) <= 24 and re.search(r"\d", parts[0]):
            info["num"] = parts[0].strip()
        else:
            mm = re.match(r"((?:Lecture|Lec|Week|Chapter|Ch|Unit|Lab|Section|Part|Module|Tutorial|Assignment|Quiz)\.?\s*\d+[A-Za-z]?|"
                          r"\d+(?:\.\d+)+(?:\s?[-–]\s?\d+(?:\.\d+)+)?)(?=[\s._–-]|$)", stem, re.I)
            if mm:
                info["num"] = mm.group(1).replace("-", "–") if re.match(r"\d", mm.group(1)) else mm.group(1)
    # a title that starts by repeating the number ("12.3 The Dot Product")
    if info["num"] and info["title"].lower().startswith(info["num"].lower()):
        t = re.sub(r"^[\s—–:·|.-]+", "", info["title"][len(info["num"]):])
        if t:
            info["title"] = t

    # --- header text: summary, date, counts, textbook -------------------------
    head_html = light[scope.start_end:scope.end_start] if scope is not None else light[:6000]
    head_text = strip_tags(head_html, " | ")
    if scope is not None:
        for p in scope.find_all("p"):
            if h1 is not None and p.start < h1.end:
                continue
            t = text_of(light, p)
            if len(t) >= 40:
                info["summary"] = t
                break
    if not info["summary"]:
        mm = re.search(r'(?is)<meta\s+name=["\']description["\']\s+content=["\'](.*?)["\']', light[:20000])
        if mm:
            info["summary"] = html.unescape(mm.group(1)).strip()

    d, _ = find_date(head_text)
    if d:
        info["date"] = d.isoformat()
    mm = PAGES_RE.search(head_text)
    if mm:
        info["pages"] = int(mm.group(1))
    mm = IMAGES_RE.search(head_text)
    if mm:
        info["images"] = int(mm.group(1) or mm.group(2))
    mm = BOOK_RE.search(head_text.replace(" | ", " "))
    if mm:
        info["textbook"] = "%s %s" % (mm.group(1), re.sub(r"§\s+", "§", mm.group(2)))

    # --- topics: the page's own section links, else its section headings ------
    topics = []
    best = None
    for nav in root.walk():
        if nav.tag == "nav" or (set(nav.cls()) & {"toc", "bar", "sections", "secnav"}):
            links = [a for a in nav.find_all("a") if (a.attrs.get("href") or "").startswith("#")]
            if len(links) >= 3 and (best is None or len(links) > len(best)):
                best = links
    if best:
        topics = [text_of(light, a) for a in best]
    else:
        topics = [text_of(light, h) for h in root.find_all("h2")]
    clean = []
    for t in topics:
        t = re.sub(r"^\s*\d+[.)]?\s*", "", t).strip()
        if t and not _SKIP_TOPIC.search(t) and t not in clean:
            clean.append(t)
    info["topics"] = clean[:14]

    # --- files the page needs -------------------------------------------------
    assets, links, external = [], [], []
    for mm in re.finditer(r'(?i)\b(src|href|poster)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', light):
        ref = html.unescape(mm.group(2) if mm.group(2) is not None else mm.group(3)).strip()
        if not ref or ref.startswith(("#", "data:", "mailto:", "tel:", "javascript:", "about:", "blob:")):
            continue
        if re.match(r"(?i)^(https?:)?//", ref):
            if mm.group(1).lower() != "href" or re.search(r'(?is)<link\b[^>]*$', light[max(0, mm.start() - 300):mm.start()]):
                external.append(ref)
            continue
        ref = unquote(ref.split("#")[0].split("?")[0])
        if not ref or ref.startswith("/") or re.match(r"^[a-zA-Z]:", ref):
            continue
        if re.search(r"(?i)\.html?$", ref):
            if ref not in links:
                links.append(ref)
        elif ref not in assets:
            assets.append(ref)
    info["assets"] = assets
    info["links"] = links
    if external:
        info["warnings"].append("Needs the internet for %d outside file%s (for example %s), so it will not work offline."
                                % (len(external), "" if len(external) == 1 else "s", external[0][:70]))
    if info["head_closes"] == 0:
        info["warnings"].append("The page has no </head> tag, so the site zoom cannot be applied to it.")

    # --- fold in the explicit card block ---------------------------------------
    if isinstance(card, dict) and (card.get("title") or card.get("num")):
        info["explicit"] = True
        for k in ("num", "title", "tab", "textbook"):
            if card.get(k):
                info[k] = str(card[k]).strip()
        if card.get("summary"):
            info["summary"] = str(card["summary"]).strip()
        if isinstance(card.get("topics"), list) and card["topics"]:
            info["topics"] = [str(x).strip() for x in card["topics"] if str(x).strip()]
            info["explicit_topics"] = True
        if card.get("text"):
            info["text"] = str(card["text"]).strip()
        if card.get("date"):
            dd, _ = find_date(str(card["date"]))
            if dd:
                info["date"] = dd.isoformat()
        for k in ("pages", "images"):
            try:
                if card.get(k) is not None:
                    info[k] = int(card[k])
            except (TypeError, ValueError):
                pass
        if isinstance(card.get("meta"), list) and card["meta"]:
            info["meta"] = [str(x).strip() for x in card["meta"] if str(x).strip()]

    if not info["tab"]:
        info["tab"] = tab_label(title_tag, info)
    return info


def tab_label(title_tag, info):
    t = (title_tag or "").strip()
    cut = re.split(r"\s+[—|]\s+", t)
    if len(cut) > 1 and len(cut[0]) >= 3:
        t = cut[0].strip()
    if not t:
        t = ("%s · %s" % (info["num"], info["title"])) if info["num"] else info["title"]
    if len(t) > 70:
        t = t[:67].rstrip() + "…"
    return t or "Page"


# ----------------------------------------------------------------------------
# The index page: find its cards, learn how they are written, write new ones
# ----------------------------------------------------------------------------

_ITEM_TAGS = {"span", "li", "small", "b", "i", "em", "strong", "time", "a"}
_TITLE_CLS = {"t", "title", "ttl", "name", "head", "heading", "ctitle", "card-title"}
_META_CLS = {"m", "meta", "info", "imeta", "foot", "details", "sub", "card-meta"}


def item_kind(item):
    low = item.lower()
    if DATE_RE.search(item) or ISO_RE.search(item):
        return "date"
    if re.search(r"\d+\s*(?:pdf\s+)?pages?\b", low) and len(item) <= 26:
        return "pages"
    if re.search(r"\d+\s*(?:original\s+)?(?:images?|photos?)\b", low) and len(item) <= 34:
        return "images"
    if "§" in item:
        return "textbook"
    return "other"


class Card:
    """One card on the index page."""

    def __init__(self, src, a, unit):
        self.a = a
        self.unit = unit          # the element that is repeated (the <a>, or an <li> around it)
        self.start, self.end = unit.start, unit.end
        self.html = src[unit.start:unit.end]
        self.href = html.unescape(a.attrs.get("href", ""))
        self.file = unquote(self.href)
        self.roles = card_roles(src, a)
        self.plain = not a.children
        self.num = text_of(src, self.roles["num"]) if "num" in self.roles else ""
        self.title = text_of(src, self.roles["title"]) if "title" in self.roles else (text_of(src, a) if self.plain else "")
        self.text = text_of(src, self.roles["text"]) if "text" in self.roles else ""
        self.meta = []
        self.meta_style = None
        if "meta" in self.roles:
            n = self.roles["meta"]
            if n.children:
                self.meta_style = "items"
                self.meta = [t for t in (text_of(src, c) for c in n.children) if t]
            else:
                self.meta_style = "joined"
                self.meta = [t.strip() for t in re.split(r"\s+·\s+", text_of(src, n)) if t.strip()]
        self.rich = "title" in self.roles and ("text" in self.roles or "meta" in self.roles or "num" in self.roles)

    def fields(self):
        return {"num": self.num, "title": self.title, "text": self.text, "meta": list(self.meta)}

    def count(self, kind):
        for item in self.meta:
            if item_kind(item) == kind:
                m = re.search(r"\d+", item)
                if m:
                    return int(m.group(0))
        return None


def card_roles(src, a):
    kids = list(a.children)
    roles = {}
    if not kids:
        return roles
    title = None
    for n in kids:
        if re.fullmatch(r"h[1-6]", n.tag):
            title = n
            break
    if title is None:
        for n in kids:
            if set(c.lower() for c in n.cls()) & _TITLE_CLS:
                title = n
                break
    meta = None
    last = kids[-1]
    if last is not title and len(kids) >= 2:
        if last.children and all(c.tag in _ITEM_TAGS for c in last.children) and not own_text(src, last) \
                and last.tag in ("div", "p", "ul", "ol", "footer", "span", "small"):
            meta = last
        elif not last.children and len(kids) >= 3:
            t = text_of(src, last)
            hit = set(c.lower() for c in last.cls()) & _META_CLS
            if hit or item_kind(t) != "other" or any(item_kind(x) != "other" for x in re.split(r"\s+·\s+", t)):
                meta = last
    rest = [n for n in kids if n is not meta]
    if title is None and rest:
        if len(rest) >= 2 and len(text_of(src, rest[0])) <= 28:
            title = rest[1]
        else:
            title = rest[0]
    if title is not None:
        roles["title"] = title
        i = rest.index(title)
        if i > 0 and len(text_of(src, rest[0])) <= 28:
            roles["num"] = rest[0]
        if i + 1 < len(rest):
            roles["text"] = rest[i + 1]
    if meta is not None:
        roles["meta"] = meta
    return roles


class IndexDoc:
    def __init__(self, src):
        self.src = src
        self.root = parse(src)
        self.cards = []
        self.container = None
        self.sep = ""
        self._find_cards()

    def _find_cards(self):
        src = self.src
        groups = {}
        order = []
        for a in self.root.find_all("a"):
            href = html.unescape(a.attrs.get("href") or "")
            if not re.search(r"(?i)\.html?$", href.split("#")[0].split("?")[0]):
                continue
            if re.match(r"(?i)^[a-z][a-z0-9+.-]*:", href) or href.startswith(("/", "#")) or "/" in unquote(href):
                continue
            if unquote(href).lower() in ("index.html", "index.htm"):
                continue
            unit = a
            p = a.parent
            if p is not None and p.tag in ("li", "div", "article", "section") and len(p.children) == 1 \
                    and not own_text(src, p) and p.parent is not None:
                # a wrapper only counts when its siblings are wrapped the same way
                sibs = [s for s in p.parent.children if s.tag == p.tag]
                if len(sibs) >= 2 or p.tag == "li":
                    unit = p
            key = (id(unit.parent), " ".join(a.cls()), unit.tag)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append((a, unit))
        if not groups:
            return
        best = max(order, key=lambda k: (len(groups[k]), order.index(k)))
        self.cards = [Card(src, a, unit) for a, unit in groups[best]]
        self.container = self.cards[0].unit.parent
        if len(self.cards) > 1:
            gap = src[self.cards[0].end:self.cards[1].start]
            if not gap.strip():
                self.sep = gap

    # --- what the existing cards look like ------------------------------------
    def template(self):
        rich = [c for c in self.cards if c.rich]
        if not rich:
            return None
        full = [c for c in rich if "text" in c.roles and "meta" in c.roles and "num" in c.roles]
        return (full or rich)[-1]

    def style(self):
        """Learn the wording of the small labels and of the description line."""
        st = {"meta": ["date", "textbook", "pages", "images"], "weekday": "full", "month": "full",
              "date_prefix": "", "pages_word": " pages", "images_word": " images",
              "text": "topics", "sep": " · ", "learned": False}
        rich = [c for c in self.cards if c.meta]
        patterns = {}
        for c in rich:
            kinds = tuple(item_kind(x) for x in c.meta)
            if any(k != "other" for k in kinds):
                patterns.setdefault(kinds, []).append(c)
        if patterns:
            kinds = max(patterns, key=lambda k: (len(patterns[k]), sum(1 for x in k if x != "other")))
            sample = patterns[kinds][-1]
            st["meta"] = [k for k in kinds if k != "other"]
            st["learned"] = True
            months = []
            for c in rich:
                for item in c.meta:
                    m = DATE_RE.search(item)
                    if m:
                        months.append(m.group(2))
            for item in sample.meta:
                k = item_kind(item)
                if k == "date":
                    m = DATE_RE.search(item)
                    if m:
                        st["date_prefix"] = item[:m.start()]
                        wd = m.group(1)
                        st["weekday"] = "none" if not wd else ("full" if re.match(
                            r"(?i)(mon|tues|wednes|thurs|fri|satur|sun)day", item[m.start():]) else "abbr")
                elif k in ("pages", "images"):
                    m = re.search(r"\d+", item)
                    st[k + "_word"] = item[m.end():]
                    st[k + "_lead"] = item[:m.start()]
            if any(mo.lower() in [x.lower() for x in MONTHS if len(x) > 4] for mo in months):
                st["month"] = "full"
            elif any(mo.lower() in ("sept", "june", "july") for mo in months):
                st["month"] = "ap"
            elif months:
                st["month"] = "abbr"
        texts = [c.text for c in self.cards if c.text]
        if texts:
            dots = sum(1 for t in texts if t.count(" · ") >= 2)
            commas = sum(1 for t in texts if t.count(", ") >= 2 and not t.rstrip().endswith(".") and t.count(" · ") < 2)
            if dots * 2 >= len(texts):
                st["text"], st["sep"] = "topics", " · "
            elif commas * 2 >= len(texts):
                st["text"], st["sep"] = "topics", ", "
            else:
                st["text"] = "summary"
        return st

    def stats(self):
        nums = []
        for c in self.cards:
            nums.extend(all_numbers(c.num))
        keyed = [c for c in self.cards if num_key(c.num)]
        lectures = [num_key(c.num)[1][0] for c in keyed if num_key(c.num)[0].startswith("lec")]
        return {
            "count": len(self.cards),
            "numbered": len(keyed),
            "pages": sum(c.count("pages") or 0 for c in self.cards),
            "images": sum(c.count("images") or 0 for c in self.cards),
            "min": min(nums) if nums else None,
            "max": max(nums) if nums else None,
            "max_lecture": max(lectures) if lectures else None,
        }

    def find(self, name):
        for c in self.cards:
            if c.file.lower() == name.lower():
                return c
        return None


def build_meta(facts, st):
    if facts.get("meta"):
        return list(facts["meta"])
    out = []
    for k in st["meta"]:
        if k == "date" and facts.get("date"):
            d = datetime.date.fromisoformat(facts["date"])
            out.append(st["date_prefix"] + render_date(d, st["weekday"], st["month"]))
        elif k == "textbook" and facts.get("textbook"):
            out.append(facts["textbook"])
        elif k in ("pages", "images") and facts.get(k) is not None:
            word = st[k + "_word"]
            if facts[k] == 1:
                word = re.sub(r"s\b\s*$", "", word)
            out.append("%s%d%s" % (st.get(k + "_lead", ""), facts[k], word))
    return out


def build_text(facts, st, mode=None):
    if facts.get("text") and mode is None:
        return facts["text"]
    topics = facts.get("topics") or []
    if mode is None and facts.get("explicit_topics") and topics:
        return join_topics(topics, st["sep"])
    mode = mode or st["text"]
    if mode == "topics" and len(topics) >= 3:
        return join_topics(topics, st["sep"])
    if mode == "summary" and facts.get("summary"):
        return facts["summary"]
    return facts.get("summary") or (join_topics(topics, st["sep"]) if topics else "")


def card_fields(facts, st, mode=None):
    return {"num": facts.get("num", ""), "title": facts.get("title", ""),
            "text": build_text(facts, st, mode), "meta": build_meta(facts, st)}


_BUILTIN_CARD = ('<a class="icard" href=""><div class="inum"></div><h2></h2>'
                 '<p class="itop"></p><div class="imeta"><span></span></div></a>')


def render_card(template_html, href, f):
    """Copy the look of an existing card and put this page's words into it."""
    src = template_html
    root = parse(src)
    a = root.find("a")
    if a is None:
        return '<a href="%s">%s</a>' % (esc(href), esc(f.get("title", "")))
    roles = card_roles(src, a)
    edits = []
    hm = re.search(r'(?i)\bhref\s*=\s*("[^"]*"|\'[^\']*\')', src[a.start:a.start_end])
    if hm:
        edits.append((a.start + hm.start(1), a.start + hm.end(1), '"%s"' % esc(href).replace('"', "%22")))
    if not roles:
        name = ("%s – %s" % (f["num"], f["title"])) if f.get("num") else f.get("title", "")
        edits.append((a.start_end, a.end_start, esc(name)))
    for role in ("num", "title", "text"):
        n = roles.get(role)
        if n is None:
            continue
        val = (f.get(role) or "").strip()
        if val:
            edits.append((n.start_end, n.end_start, esc(val)))
        else:
            edits.append((n.start, n.end, ""))
    n = roles.get("meta")
    if n is not None:
        items = [x for x in (f.get("meta") or []) if str(x).strip()]
        if not items:
            edits.append((n.start, n.end, ""))
        elif n.children:
            first = n.children[0]
            open_tag = src[first.start:first.start_end]
            close = "</%s>" % first.tag
            edits.append((n.start_end, n.end_start, "".join(open_tag + esc(x) + close for x in items)))
        else:
            edits.append((n.start_end, n.end_start, esc(" · ".join(items))))
    for s, e, new in sorted(edits, key=lambda x: -x[0]):
        src = src[:s] + new + src[e:]
    return src


def _splice(src, start, end, new):
    return src[:start] + new + src[end:]


def index_set_card(src, name, f):
    """Rewrite the card for one page. Returns the new index source."""
    doc = IndexDoc(src)
    c = doc.find(name)
    if c is None:
        return index_add_card(src, name, f)
    tpl = c if c.rich else doc.template()
    tpl_html = tpl.html if tpl else _wrap_like(doc, _BUILTIN_CARD)
    return _splice(src, c.start, c.end, render_card(tpl_html, href_for(name), f))


def _wrap_like(doc, card_html):
    if doc.cards and doc.cards[0].unit is not doc.cards[0].a:
        u, a = doc.cards[0].unit, doc.cards[0].a
        return doc.src[u.start:a.start] + card_html + doc.src[a.end:u.end]
    return card_html


def index_add_card(src, name, f):
    doc = IndexDoc(src)
    tpl = doc.template()
    if tpl is not None:
        tpl_html = tpl.html
    elif doc.cards:
        tpl_html = doc.cards[-1].html          # a plain list of links: stay a plain link
    else:
        tpl_html = _BUILTIN_CARD
    new = render_card(tpl_html, href_for(name), f)
    if not doc.cards:
        # an index page with no cards yet: put the card in the first grid-like box
        box = None
        for n in doc.root.walk():
            if set(n.cls()) & {"igrid", "grid", "cards", "card-grid", "list"}:
                box = n
                break
        if box is None:
            body = doc.root.find("main") or doc.root.find("body")
            if body is None:
                return src + new
            return _splice(src, body.end_start, body.end_start, new + "\n")
        return _splice(src, box.end_start, box.end_start, new + "\n")
    key = num_key(f.get("num", ""))
    pos = None
    if key:
        same = [c for c in doc.cards if num_key(c.num) and num_key(c.num)[0] == key[0]]
        if same:
            before = [c for c in same if num_key(c.num)[1] <= key[1]]
            if before:
                pos = before[-1].end
                return _splice(src, pos, pos, doc.sep + new)
            pos = same[0].start
            return _splice(src, pos, pos, new + doc.sep)
    pos = doc.cards[-1].end
    return _splice(src, pos, pos, doc.sep + new)


def index_remove_card(src, name):
    doc = IndexDoc(src)
    c = doc.find(name)
    if c is None:
        return src
    i = doc.cards.index(c)
    start, end = c.start, c.end
    if i + 1 < len(doc.cards) and not src[end:doc.cards[i + 1].start].strip():
        end = doc.cards[i + 1].start
    elif i > 0 and not src[doc.cards[i - 1].end:start].strip():
        start = doc.cards[i - 1].end
    return _splice(src, start, end, "")


def index_rename(src, old_name, new_name):
    """Point the card for old_name at new_name, leaving the rest of the card alone."""
    c = IndexDoc(src).find(old_name)
    if c is None:
        return src
    a = c.a
    tag = src[a.start:a.start_end]
    m = re.search(r'(?i)\bhref\s*=\s*("[^"]*"|\'[^\']*\')', tag)
    if not m:
        return src
    return _splice(src, a.start + m.start(1), a.start + m.end(1), '"%s"' % href_for(new_name))


def index_reorder(src, names):
    """Put the cards in the order of names (cards not named keep their place at the front)."""
    doc = IndexDoc(src)
    if len(doc.cards) < 2:
        return src
    want = [n.lower() for n in names]
    listed = sorted([c for c in doc.cards if c.file.lower() in want], key=lambda c: want.index(c.file.lower()))
    it = iter(listed)
    new_order = [next(it) if c.file.lower() in want else c for c in doc.cards]
    if [c.file for c in new_order] == [c.file for c in doc.cards]:
        return src
    out, pos = [], 0
    for old, new in zip(doc.cards, new_order):
        out.append(src[pos:old.start])
        out.append(new.html)
        pos = old.end
    out.append(src[pos:])
    return "".join(out)


def index_fix_totals(src, old):
    """Bring '<b>8</b> lectures', '<b>98</b> PDF pages' and '12.1 - 13.4' up to date."""
    doc = IndexDoc(src)
    if not doc.cards or doc.container is None:
        return src
    new = doc.stats()
    a, b = doc.cards[0].start, doc.cards[-1].end

    def fix(part):
        def pill(m):
            n = int(m.group(3))
            unit = m.group(5).strip().lower()
            val = None
            if "page" in unit:
                if n == old["pages"]:
                    val = new["pages"]
            elif "image" in unit or "photo" in unit:
                if n == old["images"]:
                    val = new["images"]
            elif n == old["count"]:
                val = new["count"]
            elif n == old["numbered"]:
                val = new["numbered"]
            if val is None or val == n:
                return m.group(0)
            return m.group(1) + str(val) + m.group(4) + m.group(5)
        part = re.sub(r"(?is)(<(b|strong)\b[^>]*>\s*)(\d+)(\s*</\2>)(\s*[A-Za-z][A-Za-z ]*)", pill, part)

        def rng(m):
            lo = tuple(int(x) for x in m.group(1).split("."))
            hi = tuple(int(x) for x in m.group(3).split("."))
            if old["min"] and old["max"] and lo == old["min"] and hi == old["max"] and new["min"] and new["max"]:
                return ".".join(map(str, new["min"])) + m.group(2) + ".".join(map(str, new["max"]))
            return m.group(0)
        part = re.sub(r"(\d+(?:\.\d+)+)(\s*(?:–|—|-|to)\s*)(\d+(?:\.\d+)+)", rng, part)

        if new["max_lecture"]:
            def lec(m):
                return m.group(1) + str(new["max_lecture"]) + m.group(3) if int(m.group(2)) < new["max_lecture"] else m.group(0)
            part = re.sub(r"(\bto\s+[“\"']?Lecture\s+)(\d+)(\.pdf)", lec, part)
        return part

    return fix(src[:a]) + src[a:b] + fix(src[b:])


# ----------------------------------------------------------------------------
# A stylish index page for a site that does not have one yet
# ----------------------------------------------------------------------------

BUILTIN_INDEX = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{TITLE}}</title><meta name="color-scheme" content="light dark"><meta name="generator" content="Site Publisher">
<style>:root{--bg:#f6f4ef;--card:#fffdf9;--ink:#1d2330;--muted:#5f6675;--line:#e4dfd3;--accent:#2f5fd0;--shadow:0 1px 2px rgba(30,25,10,.06),0 6px 22px rgba(30,25,10,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1a1f28;--ink:#e8eaf0;--muted:#a2a9b8;--line:#2b3240;--accent:#86a8ff;--shadow:0 1px 2px rgba(0,0,0,.4),0 6px 22px rgba(0,0,0,.28)}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.62 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
.wrap{max-width:1240px;margin:0 auto;padding:0 20px}
header.top{padding:44px 0 8px}
h1{font:700 clamp(34px,5.4vw,62px)/1.06 Georgia,"Times New Roman",serif;margin:14px 0 16px;letter-spacing:-.01em}
.lede{font-size:clamp(18px,2.1vw,22px);color:var(--muted);max-width:780px;margin:0 0 18px;line-height:1.55}
.pills{display:flex;flex-wrap:wrap;gap:10px;margin:0 0 18px}
.pill{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:6px 15px;font-size:15px;color:var(--muted)}
.pill b{color:var(--ink)}
.igrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:18px;margin-top:26px}
.icard{display:block;background:var(--card);border-radius:16px;box-shadow:var(--shadow);padding:20px 22px;text-decoration:none;color:var(--ink);border:1px solid transparent}
.icard:hover{border-color:var(--accent)}
.inum{font:700 30px/1 Georgia,serif;color:var(--accent)}
.icard h2{font:700 21px/1.25 Georgia,serif;margin:8px 0 8px}
.itop{font-size:15px;color:var(--muted);margin:0 0 12px;line-height:1.5}
.imeta{display:flex;flex-wrap:wrap;gap:6px}.imeta span{font-size:12.5px;border:1px solid var(--line);border-radius:999px;padding:2px 10px;color:var(--muted)}
footer{color:var(--muted);font-size:14px;border-top:1px solid var(--line);margin-top:40px;padding:22px 0 60px}
@media (max-width:520px){.igrid{grid-template-columns:1fr}.wrap{padding:0 13px}}
</style></head>
<body><header class="top"><div class="wrap">
<h1>{{TITLE}}</h1>
<p class="lede">Pick a page to open it.</p>
<div class="pills"><span class="pill"><b>0</b> in this collection</span></div>
</div></header><main class="wrap"><div class="igrid">
</div><footer>Each page is a single self-contained file.</footer></main></body></html>
"""


# ----------------------------------------------------------------------------
# The tab bar page (index.html at the top of the site)
# ----------------------------------------------------------------------------

SHELL = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
:root{--bg:#f6f7f9;--bar:#fff;--text:#1d2127;--muted:#5f6b7a;--line:#e3e6eb;--accent:#2f6fed;--accent-bg:#e8f0fe}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--bar:#181c21;--text:#e8ebef;--muted:#9aa4b1;--line:#2a3038;--accent:#7aa7ff;--accent-bg:#1e2a40}}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{display:flex;flex-direction:column;height:100vh;height:100dvh;background:var(--bg);color:var(--text);font:15px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;align-items:center;gap:16px;padding:0 16px;background:var(--bar);border-bottom:1px solid var(--line);min-height:52px}
h1{font-size:16px;font-weight:650;margin:0;white-space:nowrap}
.tabwrap{flex:1;min-width:0;display:flex;flex-direction:column}
nav{display:flex;gap:4px;overflow-x:auto;scrollbar-width:none;padding:8px 0}
nav::-webkit-scrollbar{display:none}
#slide{-webkit-appearance:none;appearance:none;display:block;width:100%;height:14px;margin:-4px 0 4px;padding:0;background:transparent;cursor:pointer}
#slide[hidden]{display:none}
#slide::-webkit-slider-runnable-track{height:4px;border-radius:2px;background:var(--line)}
#slide::-webkit-slider-thumb{-webkit-appearance:none;width:var(--tw,48px);height:8px;margin-top:-2px;border:0;border-radius:4px;background:var(--muted)}
#slide::-moz-range-track{height:4px;border-radius:2px;background:var(--line)}
#slide::-moz-range-thumb{width:var(--tw,48px);height:8px;border:0;border-radius:4px;background:var(--muted)}
#slide:hover::-webkit-slider-thumb,#slide:active::-webkit-slider-thumb{background:var(--accent)}
#slide:hover::-moz-range-thumb,#slide:active::-moz-range-thumb{background:var(--accent)}
#slide:focus-visible{outline:2px solid var(--accent);outline-offset:1px;border-radius:4px}
nav button{flex:none;border:0;background:none;color:var(--muted);font:inherit;padding:7px 12px;border-radius:8px;cursor:pointer;white-space:nowrap}
nav button:hover{color:var(--text);background:var(--line)}
nav button[aria-selected="true"]{color:var(--accent);background:var(--accent-bg);font-weight:600}
nav button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
a.open{color:var(--muted);text-decoration:none;font-size:13px;white-space:nowrap}
a.open:hover{color:var(--text)}
iframe{flex:1;width:100%;border:0;background:#fff}
@media (max-width:640px){header{flex-wrap:wrap;gap:0;padding-top:10px}h1{flex:1}.tabwrap{order:3;flex:none;width:100%}}
</style>
</head>
<body>
<header>
<h1>{{TITLE}}</h1>
<div class="tabwrap">
<nav role="tablist" id="tabs" aria-label="Pages"></nav>
<input type="range" id="slide" min="0" max="1" value="0" step="1" aria-label="Scroll the tabs" hidden>
</div>
<a class="open" id="open" target="_blank" rel="noopener">Open &#8599;</a>
</header>
<iframe id="frame" title="Page content"></iframe>
<script>
const SITE = {{TITLE_JSON}};
const tabs = {{TABS_JSON}};
const nav = document.getElementById('tabs');
const frame = document.getElementById('frame');
const openLink = document.getElementById('open');
const slide = document.getElementById('slide');
let current = null;
tabs.forEach(t => {
  const b = document.createElement('button');
  b.setAttribute('role', 'tab');
  b.textContent = t.label;
  b.onclick = () => { location.hash = t.slug; };
  t.el = b;
  nav.appendChild(b);
});
nav.addEventListener('keydown', e => {
  if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
  const i = tabs.findIndex(t => t.el === document.activeElement);
  if (i < 0) return;
  const n = tabs[(i + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
  n.el.focus();
  location.hash = n.slug;
});
tabs.forEach(t => { t.path = decodeURIComponent(new URL(t.file, location.href).pathname); });
function mark(t) {
  openLink.href = t.file;
  tabs.forEach(x => { x.el.setAttribute('aria-selected', x === t); x.el.tabIndex = x === t ? 0 : -1; });
  t.el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  document.title = t.label + ' · ' + SITE;
}
function show() {
  const h = decodeURIComponent(location.hash.slice(1));
  const t = tabs.find(x => x.slug === h) || tabs[0];
  if (t !== current) {
    // ?v= changes whenever the page changes, so the browser never shows an old copy
    const url = new URL(t.file + (t.v ? '?v=' + t.v : ''), location.href).href;
    if (current) frame.contentWindow.location.replace(url); else frame.src = url;
    current = t;
  }
  mark(t);
}
// A link inside a page that leads to another tab (an index card, "All lectures")
// switches tabs instead, so the tab bar follows and the page is always the newest copy.
frame.addEventListener('load', () => {
  let doc, here;
  try { doc = frame.contentDocument; here = decodeURIComponent(frame.contentWindow.location.pathname); } catch (e) { return; }
  if (!doc) return;
  const now = tabs.find(x => x.path === here);
  if (now && now !== current) { current = now; history.replaceState(null, '', '#' + now.slug); mark(now); }
  doc.addEventListener('click', e => {
    if (e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a || (a.target && a.target !== '_self') || a.hasAttribute('download')) return;
    let u;
    try { u = new URL(a.getAttribute('href'), doc.baseURI); } catch (err) { return; }
    if (u.origin !== location.origin) return;
    const hit = tabs.find(x => x.path === decodeURIComponent(u.pathname));
    if (!hit || hit === current) return;
    e.preventDefault();
    location.hash = hit.slug;
  });
});
// Slider under the tabs: appears only when the tabs don't all fit
function syncSlide() {
  const max = nav.scrollWidth - nav.clientWidth;
  slide.hidden = max <= 1;
  if (slide.hidden) return;
  slide.max = max;
  slide.value = nav.scrollLeft;
  slide.style.setProperty('--tw', Math.max(36, Math.round(nav.clientWidth * nav.clientWidth / nav.scrollWidth)) + 'px');
}
slide.addEventListener('input', () => { nav.scrollLeft = +slide.value; });
nav.addEventListener('scroll', () => { slide.value = nav.scrollLeft; });
nav.addEventListener('wheel', e => {
  if (nav.scrollWidth <= nav.clientWidth || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
  e.preventDefault();
  nav.scrollLeft += e.deltaY;
}, { passive: false });
if (window.ResizeObserver) new ResizeObserver(syncSlide).observe(nav);
addEventListener('resize', syncSlide);
addEventListener('hashchange', show);
show();
syncSlide();
</script>
</body>
</html>
"""

README_MARK = "<!-- Generated by Site Publisher - publish again to update this file -->"
OLD_README_MARK = "<!-- Generated by Publish-Site.ps1 - rerun the script to update this file -->"
ZOOM_RE = re.compile(r'(?is)<style id="(?:site-zoom|zoomfix)">.*?</style>')


def set_zoom_text(text, zoom):
    new = ZOOM_RE.sub("", text)
    if zoom != 100:
        m = re.search(r"(?i)</head\s*>", new)
        if not m:
            return text, False
        z = ("%g" % (zoom / 100.0))
        new = new[:m.start()] + '<style id="site-zoom">@media (min-width:900px){html{zoom:' + z + "}}</style>" + new[m.start():]
    return new, True


def page_zoom(text):
    m = re.search(r'(?is)<style id="(?:site-zoom|zoomfix)">.*?zoom:\s*([0-9.]+)', text)
    return int(round(float(m.group(1)) * 100)) if m else None


# ----------------------------------------------------------------------------
# Is a dropped page new, or a new version of a page the site already has?
# Downloads often come back as "page (1).html" or "notes-final.html", and a chat
# like ChatGPT may name the file anything, so the name alone is not enough.
# ----------------------------------------------------------------------------

_DL_JUNK = re.compile(r"(?i)(?:\s*\(\d{1,3}\)|\s*\((?:copy|final|edited|updated|fixed)\)|"
                      r"[\s_-]+(?:copy|final|edited|updated|fixed|revised|v\d{1,2})|\s+-\s+copy)$")


def _split_junk(name):
    """(stem, junk): the file name without its extension, and the bits a download or copy added at its end."""
    stem = re.sub(r"(?i)\.html?$", "", os.path.basename(name.replace("\\", "/"))).strip()
    whole = stem
    while True:
        cut = _DL_JUNK.sub("", stem).strip()
        if cut == stem or not cut:
            break
        stem = cut
    return stem, whole[len(stem):].strip(" -_")


def clean_stem(name):
    """The file name without its extension and the bits a download or a copy adds: ' (1)', '-copy', '_final', 'v2'."""
    return re.sub(r"[\s_]+", "-", _split_junk(name)[0].lower())


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower().replace("–", "-").replace("—", "-")).strip()


def compare_pages(new, old):
    """How alike two pages are, from their facts. Returns (title_same, shared_sections, section_count)."""
    nt = {_norm(new.get("page_title")), _norm(new.get("title"))} - {""}
    ot = {_norm(old.get("page_title")), _norm(old.get("title"))} - {""}
    title_same = bool(nt & ot)
    a = {_norm(t) for t in new.get("topics") or []} - {""}
    b = {_norm(t) for t in old.get("topics") or []} - {""}
    return title_same, len(a & b), max(len(a), len(b))


def safe_name(name):
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r'[#?%<>:"|*\x00-\x1f]', "", name).strip().rstrip(".")
    return name or "page.html"


_CHECKS = {}
_STAMPS = {}
_LINKS = {}


def _stamp(path):
    """A short code that changes whenever the file's content changes."""
    import zlib
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (st.st_mtime_ns, st.st_size)
    hit = _STAMPS.get(path)
    if hit and hit[0] == key:
        return hit[1]
    with open(path, "rb") as f:
        val = "%08x" % (zlib.crc32(f.read()) & 0xffffffff)
    _STAMPS[path] = (key, val)
    return val


def _page_check(path):
    """(number of </head> tags, loads files from the internet?) - remembered until the file changes."""
    try:
        st = os.stat(path)
    except OSError:
        return 1, False
    key = (st.st_mtime_ns, st.st_size)
    hit = _CHECKS.get(path)
    if hit and hit[0] == key:
        return hit[1]
    text = read_text(path)[0]
    val = (len(re.findall(r"(?i)</head\s*>", text)),
           bool(re.search(r'(?i)<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["\'](?:https?:)?//', slim(text))))
    _CHECKS[path] = (key, val)
    return val


# ----------------------------------------------------------------------------
# A site on disk (a working copy of its GitHub repository)
# ----------------------------------------------------------------------------

class Site:
    def __init__(self, root, repo_name=""):
        self.root = root
        self.repo = repo_name or os.path.basename(root)
        self.title = self.repo.replace("-", " ").title()
        self.layout = "tabs"
        self.zoom = 100
        self.index = ""
        self.url = ""
        self.tabs = []           # [{"label":..., "file": "pages/x.html"}]
        self.kept = []           # pages whose card was edited by hand
        self.managed = False
        self.notes = []          # what the last operation did, in plain words
        self.load()

    # --- paths ---------------------------------------------------------------
    def path(self, rel):
        return os.path.join(self.root, *rel.split("/"))

    def pages_dir(self):
        return os.path.join(self.root, "pages")

    def index_tab(self):
        if self.layout != "tabs":
            return None
        for t in self.tabs:
            if self.index and t["file"].lower() == self.index.lower():
                return t
        for t in self.tabs:
            if os.path.basename(t["file"]).lower() in ("index.html", "index.htm") and t["file"].startswith("pages/"):
                return t
        # a page whose cards link to most of the other tabs
        names = [os.path.basename(t["file"]).lower() for t in self.tabs]
        for t in self.tabs:
            p = self.path(t["file"])
            if not os.path.isfile(p) or os.path.getsize(p) > 600000:
                continue
            doc = IndexDoc(read_text(p)[0])
            hits = sum(1 for c in doc.cards if c.file.lower() in names)
            if hits >= 3 and hits * 2 >= len(names) - 1:
                return t
        return None

    # --- load / save -----------------------------------------------------------
    def load(self):
        j = self.path("site.json")
        if os.path.isfile(j):
            try:
                d = json.loads(read_text(j)[0])
            except Exception:
                d = {}
            self.managed = True
            self.title = str(d.get("title") or self.title)
            self.layout = "single" if d.get("layout") == "single" else "tabs"
            self.index = str(d.get("index") or "")
            self.url = str(d.get("url") or "")
            self.kept = [str(x) for x in (d.get("keptCards") or [])]
            self.tabs = [{"label": str(t.get("label") or ""), "file": str(t.get("file") or "")}
                         for t in (d.get("tabs") or [])
                         if t.get("file") and os.path.isfile(self.path(str(t["file"])))]
            z = d.get("zoom")
            self.zoom = int(z) if z else self._guess_zoom()
            return
        idx = self.path("index.html")
        if os.path.isfile(idx):
            text = read_text(idx)[0]
            m = re.search(r"const tabs = (\[.*?\]);", text)
            if m and os.path.isdir(self.pages_dir()):
                try:
                    old = json.loads(m.group(1).replace("<\\/", "</"))
                    self.tabs = [{"label": t["label"], "file": unquote(t["file"])} for t in old
                                 if os.path.isfile(self.path(unquote(t["file"])))]
                    self.managed = True
                    h = re.search(r"(?is)<h1>(.*?)</h1>", text)
                    if h:
                        self.title = html.unescape(h.group(1))
                    self.zoom = self._guess_zoom()
                    return
                except Exception:
                    pass
            self.layout = "single"
            self.tabs = [{"label": read_page(text, "index.html")["page_title"] or self.title, "file": "index.html"}]
            self.zoom = self._guess_zoom()

    def _guess_zoom(self):
        for t in self.tabs[:2]:
            p = self.path(t["file"])
            if os.path.isfile(p):
                z = page_zoom(read_text(p)[0])
                if z:
                    return z
        return 100

    def tab_data(self, stamps=False):
        seen, out = set(), []
        for t in self.tabs:
            s = slugify(t["label"])
            base, n = s, 2
            while s in seen:
                s = "%s-%d" % (base, n)
                n += 1
            seen.add(s)
            d = {"label": t["label"], "slug": s,
                 "file": "/".join(quote(x, safe="") for x in t["file"].split("/"))}
            if stamps:
                d["v"] = _stamp(self.path(t["file"]))
            out.append(d)
        return out

    # --- cards -----------------------------------------------------------------
    def _index_src(self):
        t = self.index_tab()
        if not t:
            return None, None, None
        p = self.path(t["file"])
        src, enc = read_text(p)
        return p, src, enc

    def cards(self):
        p, src, _ = self._index_src()
        if src is None:
            return {}
        return {c.file.lower(): c for c in IndexDoc(src).cards}

    def facts(self, rel):
        p = self.path(rel)
        if not os.path.isfile(p):
            return None
        return read_page(read_text(p)[0], os.path.basename(rel))

    def set_card(self, rel, fields, keep=True):
        p, src, enc = self._index_src()
        if src is None:
            return False
        old = IndexDoc(src).stats()
        name = os.path.basename(rel)
        f = {"num": (fields.get("num") or "").strip(), "title": (fields.get("title") or "").strip(),
             "text": (fields.get("text") or "").strip(),
             "meta": [str(x).strip() for x in (fields.get("meta") or []) if str(x).strip()]}
        new = index_fix_totals(index_set_card(src, name, f), old)
        if new != src:
            write_text(p, new, enc)
        if keep and rel not in self.kept:
            self.kept.append(rel)
        return True

    def rebuild_card(self, rel, mode=None):
        """Make the card again from what the page says."""
        p, src, enc = self._index_src()
        facts = self.facts(rel)
        if src is None or facts is None:
            return None
        st = IndexDoc(src).style()
        f = card_fields(facts, st, mode)
        self.set_card(rel, f, keep=False)
        if rel in self.kept:
            self.kept.remove(rel)
        return f

    def suggest(self, rel):
        """Both ways of writing the description, for the editor's buttons."""
        p, src, _ = self._index_src()
        facts = self.facts(rel)
        if src is None or facts is None:
            return {}
        st = IndexDoc(src).style()
        return {"topics": join_topics(facts["topics"], st["sep"]) if facts["topics"] else "",
                "summary": facts["summary"], "meta": build_meta(facts, st),
                "num": facts["num"], "title": facts["title"], "tab": facts["tab"]}

    def sync_index(self):
        """Every page gets a card, cards of deleted pages go, totals are corrected."""
        p, src, enc = self._index_src()
        if src is None:
            return
        ix = self.index_tab()
        self.index = ix["file"]
        base = os.path.dirname(ix["file"])
        doc = IndexDoc(src)
        old = doc.stats()
        st = doc.style()
        new = src
        have = set()
        for c in doc.cards:
            rel = (base + "/" if base else "") + c.file
            if not os.path.isfile(self.path(rel)):
                new = index_remove_card(new, c.file)
                self.notes.append("Removed the card for '%s' (its page is gone)." % c.file)
                continue
            have.add(c.file.lower())
            if c.plain and doc.template() is not None:
                facts = self.facts(rel)
                if facts:
                    new = index_set_card(new, c.file, card_fields(facts, st))
                    self.notes.append("Repaired the card for '%s'." % c.file)
        for t in self.tabs:
            if t is ix or os.path.dirname(t["file"]) != base:
                continue
            name = os.path.basename(t["file"])
            if name.lower() in have:
                continue
            facts = self.facts(t["file"])
            if not facts:
                continue
            new = index_add_card(new, name, card_fields(facts, st))
            have.add(name.lower())
            self.notes.append("Added a card for '%s'." % t["label"])
        new = index_fix_totals(new, old)
        if new != src:
            write_text(p, new, enc)

    def create_index(self):
        if self.index_tab() or self.layout != "tabs":
            return False
        os.makedirs(self.pages_dir(), exist_ok=True)
        name = "index.html"
        if os.path.exists(os.path.join(self.pages_dir(), name)):
            return False
        write_text(os.path.join(self.pages_dir(), name), BUILTIN_INDEX.replace("{{TITLE}}", esc(self.title)))
        self.tabs.insert(0, {"label": self.title, "file": "pages/" + name})
        self.index = "pages/" + name
        self.notes.append("Made an index page with a card for every page.")
        return True

    # --- pages -----------------------------------------------------------------
    def _convert_to_tabs(self):
        os.makedirs(self.pages_dir(), exist_ok=True)
        keep = {".git", ".github", ".nojekyll", ".gitignore", "site.json", "pages", "README.md", "CNAME", "LICENSE"}
        first = self.tabs[0] if self.tabs else None
        new_name = self._unique(slugify(first["label"]) + ".html") if first else None
        for item in os.listdir(self.root):
            if item in keep:
                continue
            src = os.path.join(self.root, item)
            if item == "index.html" and first:
                shutil.move(src, os.path.join(self.pages_dir(), new_name))
            else:
                shutil.move(src, os.path.join(self.pages_dir(), item))
        if first:
            first["file"] = "pages/" + new_name
        self.layout = "tabs"
        self.notes.append("Your single page became the first tab.")

    def _unique(self, name):
        base, ext = os.path.splitext(name)
        n = 2
        while os.path.exists(os.path.join(self.pages_dir(), name)):
            name = "%s-%d%s" % (base, n, ext)
            n += 1
        return name

    def looks_like_index(self, text, name):
        if os.path.basename(name).lower() in ("index.html", "index.htm"):
            return True
        if len(text) > 600000:
            return False
        ix = self.index_tab()
        if not ix:
            return False
        m = re.search(r"(?is)<title[^>]*>(.*?)</title>", text[:20000])
        mine = self.facts(ix["file"])
        same_title = bool(m and mine and strip_tags(m.group(1)) == mine["page_title"])
        names = [os.path.basename(t["file"]).lower() for t in self.tabs]
        hits = sum(1 for c in IndexDoc(text).cards if c.file.lower() in names)
        return same_title and hits >= 2

    def match_page(self, facts, name):
        """Find the page on the site that a dropped page is a new version of.

        Returns (tab, sure, kind, why, cmp). sure=False means it only might be: the page is then added as a new page
        and the person is asked. kind is "name", "number", "clean" (same name once download bits are ignored) or
        "content". Returns (None, ...) when nothing is close."""
        rel = "pages/" + name
        ix = self.index_tab()
        pages = [t for t in self.tabs if t is not ix]
        # the same file name
        for t in self.tabs:
            if t["file"].lower() == rel.lower():
                return t, True, "name", "Same file name.", None
        # the same number on its card ("Lecture 9", "3.1–3.3")
        cards = self.cards()
        if facts["num"] and num_key(facts["num"]):
            for t in pages:
                c = cards.get(os.path.basename(t["file"]).lower())
                if c is not None and c.num.strip().lower() == facts["num"].strip().lower():
                    return t, True, "number", "Same number (%s)." % c.num.strip(), None
        # the same name once ' (1)', '-copy', '_final' and the like are ignored
        mine = clean_stem(name)
        junk = _split_junk(name)[1]
        for t in pages:
            if clean_stem(t["file"]) == mine:
                return t, True, "clean", ("Same file name once “%s” is ignored." % junk) if junk else "Same file name.", None
        # what is on the page: its title and its sections
        best = None
        for t in pages:
            old = self.facts(t["file"])
            if not old:
                continue
            c = cards.get(os.path.basename(t["file"]).lower())
            onum = (c.num if c is not None else old.get("num")) or ""
            if facts["num"] and onum and _norm(facts["num"]) != _norm(onum):
                continue          # two different numbered pages ("Lecture 9" and "Lecture 10") are never the same
            same, shared, count = compare_pages(facts, old)
            share = shared / count if count else 0
            if same and (share >= 0.5 or count == 0):
                sure = True
            elif shared >= 3 and share >= 0.8:
                sure = True
            elif (same and share >= 0.25) or (shared >= 2 and share >= 0.4) or (same and count <= 1):
                sure = False
            else:
                continue
            key = (sure, share, same)
            if best is None or key > best[0]:
                best = (key, t, sure, same, shared, count)
        if best is None:
            return None, False, "", "", None
        _, t, sure, same, shared, count = best
        secs = ("%d of %d sections match" % (shared, count)) if count else "no sections to compare"
        cmp = {"title": "the same" if same else "different", "sections": secs.replace(" match", "") + (" match" if count else ""),
               "number": (facts["num"] or "none") if facts["num"] else "none on the dropped page"}
        if sure:
            why = ("Same title, and %s." % secs) if same else ("%s." % secs[0].upper() + secs[1:])
        else:
            why = ("The title is the same, but the sections are different (%s)." % secs) if same else \
                  ("The sections look alike (%s), but the title is different." % secs)
        return t, sure, "content", why, cmp

    def add_page(self, data, name, assets=None, as_index=False, as_page=False, replace=None, as_new=False):
        """Add a page, or update the page it replaces. data is the file's bytes.

        as_new: always add it as a new page, even if it looks like a page the site has.
        Returns a dict describing what happened (shown to the user).
        """
        name = safe_name(name)
        if not re.search(r"(?i)\.html?$", name):
            name += ".html"
        forced = None
        if replace:
            forced = self._tab(replace)
            if forced is None:
                raise ValueError("That page is not on the site.")
            name = os.path.basename(forced["file"])       # the page keeps its name, so links stay good
            if forced is self.index_tab():
                as_index, as_page = True, False
            else:
                as_index, as_page = False, True
        if as_page and not forced and name.lower() in ("index.html", "index.htm"):
            name = "index page.html"
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        res = {"name": name, "action": "added", "warnings": [], "file": "pages/" + name}

        if self.layout == "single":
            self._convert_to_tabs()
        os.makedirs(self.pages_dir(), exist_ok=True)

        ix = self.index_tab()
        if not as_index and not as_page and self.looks_like_index(text, name):
            res.update(action="skipped-index", file="",
                       message="This looks like an index page. The publisher keeps your index page up to date "
                               "itself, so it was left out.")
            return res
        if as_index:
            if ix:
                with open(self.path(ix["file"]), "wb") as f:
                    f.write(data)
                res.update(action="replaced-index", file=ix["file"], label=ix["label"])
            else:
                with open(os.path.join(self.pages_dir(), "index.html"), "wb") as f:
                    f.write(data)
                self.tabs.insert(0, {"label": read_page(text, name)["tab"], "file": "pages/index.html"})
                self.index = "pages/index.html"
                res.update(action="added-index", file="pages/index.html")
            return res

        facts = read_page(text, name)
        res["warnings"] = list(facts["warnings"])
        rel = "pages/" + name

        # is this a new version of a page the site already has?
        existing = forced
        if forced is not None:
            res["match"] = {"file": forced["file"], "label": forced["label"], "kind": "chosen",
                            "why": "You chose to replace this page."}
        elif not as_new:
            t, sure, kind, why, cmp = self.match_page(facts, name)
            if t is not None and sure:
                existing = t
                res["match"] = {"file": t["file"], "label": t["label"], "kind": kind, "why": why}
                if kind in ("clean", "content"):
                    # a download or a chat's copy: the page keeps its own name, so its links stay good
                    rel = t["file"]
                    name = os.path.basename(rel)
            elif t is not None:
                res["maybe"] = {"file": t["file"], "label": t["label"], "why": why, "cmp": cmp}
        if existing is None and any(t["file"].lower() == rel.lower() for t in self.tabs):
            name = self._unique(name)          # added as a new page although a page has this name
            rel = "pages/" + name
        res["name"], res["file"] = name, rel

        if existing is not None:
            old_rel = existing["file"]
            old_card = self.cards().get(os.path.basename(old_rel).lower())
            old_fields = old_card.fields() if old_card is not None else None
            old_meta = None
            if old_card is not None:
                of = self.facts(old_rel)
                p, isrc, _ = self._index_src()
                if of and isrc is not None:
                    old_meta = card_fields(of, IndexDoc(isrc).style())
            if old_rel.lower() != rel.lower():
                p, isrc, enc = self._index_src()
                if isrc is not None and old_card is not None:
                    write_text(p, index_rename(isrc, os.path.basename(old_rel), name), enc)
                try:
                    os.remove(self.path(old_rel))
                except OSError:
                    pass
                if old_rel in self.kept:
                    self.kept[self.kept.index(old_rel)] = rel
                res["renamed_from"] = os.path.basename(old_rel)
            elif os.path.basename(old_rel) != name:
                os.replace(self.path(old_rel), self.path(rel))
            with open(self.path(rel), "wb") as f:
                f.write(data)
            existing["file"] = rel
            res["action"] = "updated"
            # the card: keep its words unless the page was the source of them
            p, isrc, enc = self._index_src()
            if isrc is not None:
                st = IndexDoc(isrc).style()
                fresh = card_fields(facts, st)
                if old_fields is None or facts["explicit"] or not (old_card and old_card.rich):
                    self.set_card(rel, fresh, keep=False)
                    res["card"] = "rebuilt"
                elif rel in self.kept:
                    res["card"] = "kept"
                elif old_meta is not None and old_meta == old_fields:
                    self.set_card(rel, fresh, keep=False)     # it was auto-made, so remake it
                    res["card"] = "rebuilt"
                else:
                    merged = dict(old_fields)
                    if fresh["meta"] and old_meta is not None and old_meta["meta"] == old_fields["meta"]:
                        merged["meta"] = fresh["meta"]
                    self.set_card(rel, merged, keep=False)
                    res["card"] = "kept"
        else:
            with open(self.path(rel), "wb") as f:
                f.write(data)
            tab = {"label": facts["tab"], "file": rel}
            self._insert_tab(tab, facts)
            if not ix and len(self.tabs) >= 2:
                self.create_index()
            res["card"] = "new"

        res["label"] = (existing if existing is not None else tab)["label"]
        res["num"] = facts["num"]
        res["title"] = facts["title"]

        # files that sit next to the page
        have = {}
        for a in (assets or []):
            have[a[0].replace("\\", "/").lower()] = a
        missing = []
        for ref in facts["assets"]:
            key = ref.replace("\\", "/").lstrip("./")
            dest = os.path.normpath(os.path.join(self.pages_dir(), *key.split("/")))
            if not dest.startswith(os.path.normpath(self.pages_dir())):
                continue
            hit = have.get(key.lower()) or have.get(os.path.basename(key).lower())
            if hit:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(hit[1])
            elif not os.path.isfile(dest):
                missing.append(ref)
        if missing:
            res["warnings"].append(
                "Uses %s next to it that %s not included (for example '%s'). Drop %s in too, "
                "or pictures will be missing." % ("a file" if len(missing) == 1 else "%d files" % len(missing),
                                                  "was" if len(missing) == 1 else "were", missing[0],
                                                  "it" if len(missing) == 1 else "them"))
            res["missing"] = missing
        if not facts["has_back_link"] and self.index_tab():
            res["warnings"].append("The page has no link back to index.html (the tab bar still gets you there).")
        return res

    def add_asset(self, data, name):
        dest = os.path.normpath(os.path.join(self.pages_dir(), *name.replace("\\", "/").split("/")))
        if not dest.startswith(os.path.normpath(self.pages_dir())):
            return False
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        return True

    def _insert_tab(self, tab, facts):
        key = num_key(facts["num"])
        if key:
            cards = self.cards()
            pos = None
            for i, t in enumerate(self.tabs):
                c = cards.get(os.path.basename(t["file"]).lower())
                k = num_key(c.num) if c is not None else None
                if k is None:
                    f2 = None
                    if c is None and t is not self.index_tab():
                        f2 = self.facts(t["file"])
                    k = num_key(f2["num"]) if f2 else None
                if k and k[0] == key[0] and k[1] <= key[1]:
                    pos = i + 1
            if pos is None:
                for i, t in enumerate(self.tabs):
                    c = cards.get(os.path.basename(t["file"]).lower())
                    k = num_key(c.num) if c is not None else None
                    if k and k[0] == key[0] and k[1] > key[1]:
                        pos = i
                        break
            if pos is not None:
                self.tabs.insert(pos, tab)
                return
        self.tabs.append(tab)

    def save_source(self, rel, text):
        """Write edited code for a page and bring its card along. Returns 'rebuilt', 'labels' or ''."""
        t = self._tab(rel)
        if t is None:
            raise ValueError("That page is not on the site.")
        path = self.path(rel)
        old_text, enc = read_text(path)
        text = text.replace("\r\n", "\n")
        if "\r\n" in old_text:
            text = text.replace("\n", "\r\n")
        name = os.path.basename(rel)
        ix = self.index_tab()
        snap = st = None
        if ix and t is not ix and rel not in self.kept:
            c = self.cards().get(name.lower())
            if c is not None and c.rich:
                st = IndexDoc(self._index_src()[1]).style()
                auto = card_fields(read_page(old_text, name), st)
                snap = (c.fields(), auto)
        write_text(path, text, enc)
        if snap is None:
            return ""
        have, auto = snap
        facts = read_page(text, name)
        fresh = card_fields(facts, st)
        if auto == have or facts["explicit"]:
            if fresh != have:
                self.set_card(rel, fresh, keep=False)
                return "rebuilt"
        elif fresh["meta"] and auto["meta"] == have["meta"] and fresh["meta"] != have["meta"]:
            merged = dict(have)
            merged["meta"] = fresh["meta"]
            self.set_card(rel, merged, keep=False)
            return "labels"
        return ""

    def remove_page(self, rel):
        t = self._tab(rel)
        if not t:
            return False
        if t is self.index_tab():
            self.index = ""
        try:
            os.remove(self.path(rel))
        except OSError:
            pass
        self.tabs.remove(t)
        if rel in self.kept:
            self.kept.remove(rel)
        return True

    def _tab(self, rel):
        for t in self.tabs:
            if t["file"].lower() == rel.lower():
                return t
        return None

    def rename_tab(self, rel, label):
        t = self._tab(rel)
        if t and label.strip():
            t["label"] = label.strip()
            return True
        return False

    def reorder(self, files):
        want = [f.lower() for f in files]
        known = [t for t in self.tabs if t["file"].lower() in want]
        if len(known) != len(self.tabs):
            return False
        self.tabs = sorted(self.tabs, key=lambda t: want.index(t["file"].lower()))
        # cards follow the tabs
        p, src, enc = self._index_src()
        if src is not None:
            ix = self.index_tab()
            names = [os.path.basename(t["file"]) for t in self.tabs if t is not ix]
            new = index_reorder(src, names)
            if new != src:
                write_text(p, new, enc)
        return True

    # --- build -----------------------------------------------------------------
    def build(self, url=None):
        """Write everything that is worked out from the pages: zoom, cards, tab bar, site.json."""
        if url:
            self.url = url
        self.tabs = [t for t in self.tabs if os.path.isfile(self.path(t["file"]))]
        write_text(self.path(".nojekyll"), "")
        if self.layout == "tabs":
            try:
                self.sync_index()
            except Exception as e:      # never let the index stop a publish
                self.notes.append("Could not update the index page (%s). Everything else is fine." % e)
        for t in self.tabs:
            p = self.path(t["file"])
            text, enc = read_text(p)
            new, ok = set_zoom_text(text, self.zoom)
            if ok and new != text:
                write_text(p, new, enc)
        ix = self.index_tab()
        self.index = ix["file"] if ix else ""
        self.kept = [k for k in self.kept if os.path.isfile(self.path(k))]
        data = {"title": self.title, "layout": self.layout, "zoom": self.zoom, "index": self.index,
                "url": self.url, "tabs": [{"label": t["label"], "file": t["file"]} for t in self.tabs]}
        if self.kept:
            data["keptCards"] = self.kept
        write_text(self.path("site.json"), json.dumps(data, indent=4, ensure_ascii=False))
        self._readme()
        if self.layout == "tabs":
            td = self.tab_data(stamps=True)
            shell = (SHELL.replace("{{TITLE_JSON}}", json.dumps(self.title).replace("</", "<\\/"))
                     .replace("{{TABS_JSON}}", json.dumps(td, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/"))
                     .replace("{{TITLE}}", html.escape(self.title)))
            write_text(self.path("index.html"), shell)

    def _readme(self):
        path = self.path("README.md")
        url = self.url or ""
        if os.path.isfile(path):
            old = read_text(path)[0]
            if README_MARK not in old and OLD_README_MARK not in old:
                if url and url not in old:
                    write_text(path, "**Live site: [%s](%s)**\n\n%s" % (url, url, old))
                return

        def e(s):
            return re.sub(r"([\[\]\\*_`])", r"\\\1", str(s))
        lines = [README_MARK, "# " + e(self.title), ""]
        if url:
            lines += ["**Live site: [%s](%s)**" % (url, url), ""]
        if self.layout == "tabs" and self.tabs:
            lines += ["## Pages", ""]
            for t in self.tab_data():
                lines.append("- [%s](%s#%s) - [open on its own](%s%s)" % (e(t["label"]), url, t["slug"], url, t["file"]))
            lines.append("")
        write_text(path, "\n".join(lines).rstrip() + "\n")

    # --- checks ------------------------------------------------------------------
    def broken_links(self):
        """Links and pictures in the pages that point at files the site does not have."""
        out = []
        for t in self.tabs:
            p = self.path(t["file"])
            try:
                st = os.stat(p)
            except OSError:
                continue
            key = (p, st.st_mtime_ns, st.st_size)
            if key not in _LINKS:
                f = read_page(read_text(p)[0], os.path.basename(p))
                _LINKS[key] = (f["links"], f["assets"])
            links, assets = _LINKS[key]
            base = os.path.dirname(p)
            for ref in links:
                if not os.path.isfile(os.path.normpath(os.path.join(base, *ref.split("/")))):
                    out.append({"file": t["file"], "level": "warn",
                                "text": "'%s' links to '%s', which is not on the site." % (t["label"], ref)})
            gone = [a for a in assets if not os.path.isfile(os.path.normpath(os.path.join(base, *a.split("/"))))]
            if gone:
                out.append({"file": t["file"], "level": "warn",
                            "text": "'%s' uses %d file%s that %s not on the site (for example '%s'), so a picture may be missing."
                                    % (t["label"], len(gone), "" if len(gone) == 1 else "s",
                                       "is" if len(gone) == 1 else "are", gone[0])})
        return out

    def health(self):
        """Things worth knowing about, most of which build() already fixes."""
        out = []
        ix = self.index_tab()
        cards = self.cards() if ix else {}
        for t in self.tabs:
            if t is ix:
                continue
            n, outside = _page_check(self.path(t["file"]))
            if n != 1:
                out.append({"file": t["file"], "level": "warn",
                            "text": "'%s' has %d </head> tags (it should have exactly one), so the zoom may not apply."
                                    % (t["label"], n)})
            if outside:
                out.append({"file": t["file"], "level": "info",
                            "text": "'%s' loads files from the internet, so it will not work offline." % t["label"]})
            if ix and os.path.basename(t["file"]).lower() not in cards:
                out.append({"file": t["file"], "level": "fix", "text": "'%s' has no card on the index page yet." % t["label"]})
        if ix:
            base = os.path.dirname(ix["file"])
            tabfiles = {os.path.basename(t["file"]).lower() for t in self.tabs}
            for name, c in cards.items():
                if not os.path.isfile(self.path((base + "/" if base else "") + c.file)):
                    out.append({"file": "", "level": "fix", "text": "The index has a card for '%s', but that page is gone." % c.file})
                elif name not in tabfiles:
                    out.append({"file": "", "level": "info", "text": "'%s' has a card but no tab." % c.file})
                if c.plain:
                    out.append({"file": "", "level": "fix", "text": "The card for '%s' is a bare link." % c.file})
        elif self.layout == "tabs" and len(self.tabs) >= 2:
            out.append({"file": "", "level": "info", "text": "This site has no index page. You can make one from the Site panel."})
        return out


# ----------------------------------------------------------------------------
# The code editor: fold away the parts nobody edits by hand
# A lecture page is 2-3 MB, almost all of it embedded photos and typeset math.
# Folded, it is about 100 KB of readable HTML. Each folded part becomes a short
# marker such as [[image 3 . jpeg . 84 KB]] and is put back untouched on save.
# ----------------------------------------------------------------------------

_DATA_RE = re.compile(r"data:([a-zA-Z0-9/+.\-]+);base64,[A-Za-z0-9+/=]{256,}")
_FOLD_RE = re.compile(r"\[\[(image|math|drawing) (\d+)(?: · [^\]\n]*)?\]\]")


def _size(n):
    return "%d KB" % max(1, round(n / 1024.0)) if n >= 1000 else "%d B" % n


def fold_source(text, mode="all"):
    """Return (folded text, table). mode: 'all' folds photos, math and drawings; 'images' only photos."""
    table = {"image": [], "svg": []}
    out = text
    if mode == "all":
        skip = [(m.start(), m.end()) for m in re.finditer(r"(?is)<(script|style)\b.*?</\1\s*>", text)]
        ranges, depth, start, si = [], 0, 0, 0
        for m in re.finditer(r"(?i)<svg\b|</svg\s*>", text):
            while si < len(skip) and skip[si][1] <= m.start():
                si += 1
            if si < len(skip) and skip[si][0] <= m.start():
                continue
            if m.group(0)[1] != "/":
                if depth == 0:
                    start = m.start()
                depth += 1
            elif depth > 0:
                depth -= 1
                if depth == 0:
                    ranges.append((start, m.end()))
        parts, pos = [], 0
        for a, b in ranges:
            if b - a < 200:
                continue
            block = text[a:b]
            table["svg"].append(block)
            n = len(table["svg"])
            head = block[:block.find(">") + 1]
            lab = re.search(r'aria-label="([^"]*)"', head)
            label = re.sub(r"\s+", " ", html.unescape(lab.group(1))).replace("]", ")").strip()[:90] if lab else ""
            is_math = "data-mml-node" in block[:4000] or 'class="mj' in head or "MathJax" in head \
                or ('role="img"' in head and "focusable" in head)
            parts += [text[pos:a], "[[%s %d \u00b7 %s]]" % ("math" if is_math else "drawing", n, label or _size(b - a))]
            pos = b
        parts.append(text[pos:])
        out = "".join(parts)
    if mode in ("all", "images"):
        def img(m):
            table["image"].append(m.group(0))
            return "[[image %d · %s · %s]]" % (len(table["image"]), m.group(1).split("/")[-1],
                                                    _size(len(m.group(0)) * 3 // 4))
        out = _DATA_RE.sub(img, out)
    return out, table


COPY_NOTE = ("Light copy for editing. Markers such as [[math 4 \u00b7 x_i]], [[drawing 2 \u00b7 3 KB]] and "
             "[[image 3 \u00b7 jpeg \u00b7 84 KB]] stand for typeset math, drawings and photos that were taken out to keep "
             "this file small. Keep each marker exactly as written: you may move or delete one, but do not change "
             "its text or invent new ones. Keep this comment as the first line.")
_COPY_RE = re.compile(r'\s*<!--\s*site-publisher-copy id="([0-9a-f]+)"[^>]*-->[ \t]*\r?\n?')


def make_copy(text, ident):
    """A small, readable copy of a page for someone else to edit. Returns (copy, table)."""
    folded, table = fold_source(text, "all")
    full, info = unfold_source(folded, table)
    if full != text or info["unknown"]:
        folded, table = fold_source(text, "images")
        full, info = unfold_source(folded, table)
        if full != text or info["unknown"]:
            folded, table = text, {"image": [], "svg": []}
    return '<!-- site-publisher-copy id="%s" | %s -->\n%s' % (ident, COPY_NOTE, folded), table


def read_copy(text):
    """(id, text without the first-line comment) for a light copy, else (None, text)."""
    m = _COPY_RE.match(text)
    if m:
        return m.group(1), text[m.end():]
    return None, text


def has_markers(text):
    return bool(_FOLD_RE.search(text))


def unfold_source(text, table):
    """Put the folded parts back. Returns (full text, {'images': removed, 'svgs': removed, 'unknown': n})."""
    used = {"image": set(), "svg": set()}
    unknown = [0]

    def rep(m):
        kind = "image" if m.group(1) == "image" else "svg"
        i = int(m.group(2)) - 1
        if 0 <= i < len(table[kind]):
            used[kind].add(i)
            return table[kind][i]
        unknown[0] += 1
        return m.group(0)
    full = _FOLD_RE.sub(rep, text)
    return full, {"images": len(table["image"]) - len(used["image"]),
                  "svgs": len(table["svg"]) - len(used["svg"]), "unknown": unknown[0]}


# ----------------------------------------------------------------------------
# Zip files (the download from Claude can be dropped in as it is)
# ----------------------------------------------------------------------------

def read_zip(data):
    """Return (pages, skipped). pages is a list of (name, bytes, [(ref, bytes), ...])."""
    pages, skipped = [], []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        files = {}
        for zi in z.infolist():
            name = zi.filename.replace("\\", "/")
            if zi.is_dir() or name.startswith("__MACOSX/") or os.path.basename(name).startswith("."):
                continue
            files[name.lower()] = zi
        used = set()
        for key, zi in files.items():
            if not re.search(r"(?i)\.html?$", key):
                continue
            raw = z.read(zi)
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            base = os.path.dirname(zi.filename.replace("\\", "/"))
            assets = []
            for ref in read_page(text, zi.filename)["assets"]:
                full = os.path.normpath(os.path.join(base, ref)).replace("\\", "/").lower()
                if full in files:
                    assets.append((ref, z.read(files[full])))
                    used.add(full)
            pages.append((zi.filename.replace("\\", "/"), raw, assets))
            used.add(key)
        skipped = [files[k].filename for k in files if k not in used]
    return pages, skipped
