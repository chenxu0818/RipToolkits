"""PT-GEN: turn a Douban or IMDb link into a PT-style BBCode information post.

Data sources
------------
Douban subject data comes from the mobile ``rexxar`` JSON endpoints (cast roles,
tags and the IMDb-bearing description have their own endpoints). IMDb info is
only added when Douban itself carries an IMDb ID, never by searching titles.
IMDb pages are blocked by an AWS WAF challenge (HTTP 202), so IMDb's public
GraphQL endpoint supplies ratings, credits, plot and images; the suggestion
endpoint is only a fallback. IMDb-link results never mix in Douban data, while
Douban results include both posters when an IMDb ID is present.

Douban poster images on ``img3`` / ``img9`` return HTTP 418 in many networks
while ``img1`` serves the same files, so every doubanio image URL is rewritten
to ``img1.doubanio.com`` and upgraded to the large poster variant.
"""
from __future__ import annotations

import html
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
DOUBAN_API = "https://m.douban.com/rexxar/api/v2/movie/"
IMDB_SUGGEST = "https://v3.sg.media-imdb.com/suggestion/{key}/{query}.json"
IMDB_GRAPHQL = "https://api.graphql.imdb.com/"
DOUBAN_SUBJECT = "https://movie.douban.com/subject/{id}/"
IMDB_TITLE = "https://www.imdb.com/title/{id}/"

IMDB_QUERY = """query Details($id: ID!) {
  title(id: $id) {
    id
    titleText { text }
    originalTitleText { text }
    releaseYear { year endYear }
    titleType { text id }
    runtime { seconds displayableProperty { value { plainText } } }
    ratingsSummary { aggregateRating voteCount }
    genres { genres { text } }
    countriesOfOrigin { countries { text } }
    spokenLanguages { spokenLanguages { text } }
    plot { plotText { plainText } }
    primaryImage { url width height }
    principalCredits { category { text id } credits { name { nameText { text } id } } }
  }
}"""


class PtsError(Exception):
    """User-facing error with a stable message key and optional detail."""


@dataclass
class Source:
    """Detected media source."""

    kind: str  # "douban" | "imdb" | "" for auto-detect failure
    media_id: str = ""


@dataclass
class GenResult:
    """Generated BBCode plus the metadata shown above the result box."""

    source: str  # "douban" | "imdb"
    media_id: str
    text: str
    title: str = ""
    url: str = ""


def _context() -> ssl.SSLContext:
    """Use bundled CA when available, never disable verification."""
    try:
        from ..settings import resource_dir

        cafile = resource_dir() / "resources" / "cacert.pem"
        if cafile.is_file():
            return ssl.create_default_context(cafile=str(cafile))
    except Exception:
        pass
    return ssl.create_default_context()


def _fetch(url: str, referer: str | None = None, timeout: int = 20) -> Any:
    headers = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_context()) as resp:
            raw = resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        raise PtsError(f"HTTP {exc.code}: {url}") from exc
    except urllib.error.URLError as exc:
        raise PtsError(str(getattr(exc, "reason", exc))) from exc
    if not raw.strip():
        raise PtsError("empty response")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PtsError("invalid JSON response") from exc


def detect_source(text: str) -> Source:
    """Extract the site and subject ID from a pasted link or bare ID."""
    value = (text or "").strip()
    if not value:
        return Source("")
    # IMDb title ID: tt followed by 7-10 digits, anywhere in the string.
    imdb = re.search(r"\b(tt\d{7,10})\b", value, re.I)
    douban = re.search(r"movie\.douban\.com/subject/(\d+)", value)
    if not douban:
        douban = re.search(r"\bdouban(?:\.com)?[:/\s]*(\d{6,10})\b", value, re.I)
    if imdb and not douban:
        return Source("imdb", imdb.group(1).lower())
    if douban:
        return Source("douban", douban.group(1))
    if imdb:
        return Source("imdb", imdb.group(1).lower())
    return Source("")


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return html.unescape(str(value)).strip()


def _list(values: Any) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        return [_clean(values)] if _clean(values) else []
    return [_clean(v) for v in values if _clean(v)]


def _poster(url: str) -> str:
    """Repair Douban poster links: working host + large size."""
    url = _clean(url)
    if not url:
        return ""
    url = re.sub(r"https?://img\d+\.doubanio\.com", "https://img1.doubanio.com", url)
    url = url.replace("/s_ratio_poster/", "/l_ratio_poster/")
    url = url.replace("/m_ratio_poster/", "/l_ratio_poster/")
    return url


def _douban_subject(media_id: str) -> dict:
    data = _fetch(DOUBAN_API + media_id, referer="https://m.douban.com/")
    if not isinstance(data, dict) or not data.get("title"):
        raise PtsError("Douban subject not found")
    return data


def _douban_celebrities(media_id: str) -> dict:
    try:
        data = _fetch(DOUBAN_API + media_id + "/celebrities", referer="https://m.douban.com/")
        return data if isinstance(data, dict) else {}
    except PtsError:
        return {}


def _douban_tags(media_id: str) -> list[str]:
    try:
        data = _fetch(DOUBAN_API + media_id + "/tags", referer="https://m.douban.com/")
        return _list(data.get("tags")) if isinstance(data, dict) else []
    except PtsError:
        return []


def _douban_imdb_id(media_id: str) -> str:
    """Read the IMDb ID from Douban's own description endpoint.

    The subject API has no IMDb ID field, but the rexxar ``desc`` endpoint
    returns an HTML block containing it. The ID is only trusted when it comes
    from Douban itself; titles are never searched on IMDb by name, which would
    mismatch duplicate titles.
    """
    try:
        data = _fetch(DOUBAN_API + media_id + "/desc", referer="https://m.douban.com/")
    except PtsError:
        return ""
    page = data.get("html", "") if isinstance(data, dict) else ""
    # desc endpoint renders a table: <td>IMDb</td><td>tt38277657</td>
    match = re.search(r"<td>\s*IMDb\s*</td>\s*<td>\s*(tt\d{7,10})\b", page, re.I)
    if not match:
        match = re.search(r"IMDb\s*[:：]?\s*</span>\s*(tt\d{7,10})\b", page, re.I)
    if not match:
        match = re.search(r"imdb\.com/title/(tt\d{7,10})\b", page, re.I)
    return match.group(1).lower() if match else ""


def _imdb_suggest(query: str, year: str = "") -> dict | None:
    """Look up an IMDb title by ``tt`` ID or by name.

    The suggestion endpoint is keyed by the first letter of the query. For a
    title search the first result is not always the wanted subject, so prefer
    an exact title match, then a title match whose year agrees with Douban.
    """
    query = (query or "").strip()
    if not query:
        return None
    key = query[0].lower() if query[0].isascii() else "x"
    quoted = urllib.parse.quote(query)
    url = IMDB_SUGGEST.format(key=key, query=quoted)
    try:
        data = _fetch(url)
    except PtsError:
        return None
    if not isinstance(data, dict):
        return None
    items = [i for i in (data.get("d") or []) if isinstance(i, dict) and str(i.get("id", "")).startswith("tt")]
    if not items:
        return None
    # Direct ID lookup.
    if query.lower().startswith("tt"):
        for item in items:
            if str(item.get("id", "")).lower() == query.lower():
                return item
        return None
    # Name lookup: exact title first, then exact title with matching year.
    lowered = query.lower()
    exact = [i for i in items if _clean(i.get("l")).lower() == lowered]
    if year:
        for item in exact:
            if str(item.get("y") or "") == year:
                return item
    if exact:
        return exact[0]
    # A leading article is often dropped, e.g. "Léon: The Professional".
    return items[0]


def _imdb_details(media_id: str) -> dict | None:
    """Fetch full title metadata from IMDb's public GraphQL endpoint."""
    headers = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": "https://www.imdb.com",
        "Referer": "https://www.imdb.com/",
        "x-imdb-client-name": "imdb-web-next",
        "x-imdb-client-version": "1.0.0",
    }
    payload = json.dumps({"query": IMDB_QUERY, "variables": {"id": media_id}}).encode()
    req = urllib.request.Request(IMDB_GRAPHQL, data=payload, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20, context=_context()) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    title = ((data.get("data") or {}).get("title")) if isinstance(data, dict) else None
    return title if isinstance(title, dict) else None


def _imdb_rating(item: dict | None, details: dict | None = None) -> tuple[str, str]:
    """Return (rating line value, IMDb URL).

    ``details`` is an IMDb GraphQL title node and carries the real aggregate
    rating and vote count. Without it the suggestion payload has no scores, so
    keep the familiar PT-GEN placeholder rather than inventing a value.
    """
    rating = (details or {}).get("ratingsSummary") or {}
    try:
        value = float(rating.get("aggregateRating"))
        score = f"{value:.1f} / 10 from {rating.get('voteCount') or 0} users"
    except (TypeError, ValueError):
        score = "0.0 / 10 from 0 users"
    imdb_id = _clean((item or {}).get("id"))
    return score, IMDB_TITLE.format(id=imdb_id) if imdb_id else ""


def _douban_rating(data: dict) -> str:
    rating = data.get("rating") or {}
    try:
        value = float(rating.get("value") or 0)
    except (TypeError, ValueError):
        value = 0.0
    count = rating.get("count") or 0
    return f"{value:.1f} / 10 from {count} users"


def _person_line(person: dict, director: bool = False) -> str:
    name = _clean(person.get("name"))
    if not name:
        return ""
    # Douban splits multi-character Chinese names into spaced glyphs in the
    # desktop layout (唐　嫣); keep the natural full name from the API.
    character = _clean(person.get("character") or person.get("simple_character"))
    character = re.sub(r"^饰\s*", "", character)
    if director or not character or character in ("演员", "导演", "编剧"):
        return name
    return f"{name} (饰 {character})"


def _line(label: str, value: str) -> str:
    if not value:
        return ""
    return f"○\u3000{label}\u3000{value}"


def _join_lines(lines: list[str]) -> str:
    """Join result lines, dropping empty field rows (e.g. a missing genre).

    Each element is one logical row; an empty element comes from ``_line``
    when a field is absent and would otherwise render as a blank line. The
    synopsis is appended as a single element, so its own internal paragraph
    breaks are preserved.
    """
    return "\n".join(row for row in lines if row.strip()).strip()


# Labels are pre-spaced to the fixed width used by PT-GEN posts, matching the
# reference layout: 片　　名 / 上映日期 / IMDb评分 etc.
L = {
    "title": "片　　名", "aka": "译　　名", "year": "年　　代", "country": "产　　地",
    "genre": "类　　别", "language": "语　　言", "runtime": "片　　长", "pubdate": "上映日期",
    "imdb_score": "IMDb评分", "imdb_url": "IMDb链接", "douban_score": "豆瓣评分",
    "douban_url": "豆瓣链接", "tags": "标　　签", "episodes": "集　　数",
    "director": "导　　演", "actor": "主　　演", "intro": "简　　介",
}


def build_bbcode(data: dict, celebrities: dict, tags: list[str], imdb_id: str = "",
                 imdb_details: dict | None = None) -> str:
    """Render the PT-GEN BBCode for one Douban subject.

    When Douban carries an IMDb ID, both the Douban poster and the IMDb poster
    are emitted (Douban images may be blocked), and real IMDb rating/link are
    added. Without an ID no IMDb lines are produced at all.
    """
    lines: list[str] = []
    poster = _poster(data.get("cover_url") or (data.get("pic") or {}).get("large"))
    if poster:
        lines.append(f"[img]{poster}[/img]")

    if imdb_id and imdb_details:
        imdb_poster = _clean((imdb_details.get("primaryImage") or {}).get("url"))
        if imdb_poster and imdb_poster != poster:
            lines.append(f"[img]{imdb_poster}[/img]")

    lines.append(_line(L["title"], _clean(data.get("title"))))

    aka = _list(data.get("aka")) + _list(data.get("aka_en"))
    original = _clean(data.get("original_title"))
    if original and original not in aka:
        aka.insert(0, original)
    if aka:
        lines.append(_line(L["aka"], " / ".join(dict.fromkeys(aka))))

    lines.append(_line(L["year"], _clean(data.get("year"))))
    lines.append(_line(L["country"], " / ".join(_list(data.get("countries")))))
    lines.append(_line(L["genre"], " / ".join(_list(data.get("genres")))))
    lines.append(_line(L["language"], " / ".join(_list(data.get("languages")))))
    lines.append(_line(L["runtime"], " / ".join(_list(data.get("durations")))))
    lines.append(_line(L["pubdate"], " / ".join(_list(data.get("pubdate")))))

    if imdb_id:
        imdb_rating, _ = _imdb_rating({"id": imdb_id}, imdb_details)
        lines.append(_line(L["imdb_score"], imdb_rating))
        lines.append(_line(L["imdb_url"], IMDB_TITLE.format(id=imdb_id)))
    lines.append(_line(L["douban_score"], _douban_rating(data)))
    lines.append(_line(L["douban_url"], _clean(data.get("url")) or DOUBAN_SUBJECT.format(id=data.get("id", ""))))

    if tags:
        lines.append(_line(L["tags"], " | ".join(tags[:12])))
    episodes = data.get("episodes_count")
    if episodes:
        lines.append(_line(L["episodes"], _clean(episodes)))

    directors = [_person_line(p, director=True) for p in (celebrities.get("directors") or [])]
    directors = [d for d in directors if d]
    if not directors:
        directors = [_clean(p.get("name")) for p in (data.get("directors") or []) if _clean(p.get("name"))]
    if directors:
        lines.append(_line(L["director"], " / ".join(directors)))

    actors = [_person_line(p) for p in (celebrities.get("actors") or [])]
    actors = [a for a in actors if a]
    if not actors:
        actors = [_clean(p.get("name")) for p in (data.get("actors") or []) if _clean(p.get("name"))]
    if actors:
        # Align continuation lines with the first actor's name rather than
        # leaving them flush left. The label "○　主　　演　" is two columns
        # per full-width glyph, so 14 half-width spaces match its width.
        indent = " " * 14
        lines.append(_line(L["actor"], ("\n" + indent).join(actors)))

    intro = _clean(data.get("intro"))
    if intro:
        lines.append(f"○\u3000{L['intro']}")
        lines.append(intro)
    return _join_lines(lines)


def _texts(values: Any) -> list[str]:
    """Extract ``text`` fields from IMDb GraphQL node lists."""
    result: list[str] = []
    for value in values or []:
        if isinstance(value, dict):
            value = value.get("text")
        text = _clean(value)
        if text:
            result.append(text)
    return result


def build_imdb_bbcode(data: dict, media_id: str) -> str:
    """Render a PT-GEN post using IMDb data only (no Douban fields)."""
    lines: list[str] = []
    poster = _clean((data.get("primaryImage") or {}).get("url"))
    if poster:
        lines.append(f"[img]{poster}[/img]")

    title = _clean((data.get("titleText") or {}).get("text"))
    lines.append(_line(L["title"], title))
    original = _clean((data.get("originalTitleText") or {}).get("text"))
    if original and original.lower() != title.lower():
        lines.append(_line(L["aka"], original))

    lines.append(_line(L["year"], _clean((data.get("releaseYear") or {}).get("year"))))
    lines.append(_line(L["country"], " / ".join(_texts((data.get("countriesOfOrigin") or {}).get("countries")))))
    lines.append(_line(L["genre"], " / ".join(_texts((data.get("genres") or {}).get("genres")))))
    lines.append(_line(L["language"], " / ".join(_texts((data.get("spokenLanguages") or {}).get("spokenLanguages")))))
    runtime = (data.get("runtime") or {}).get("displayableProperty") or {}
    lines.append(_line(L["runtime"], _clean((runtime.get("value") or {}).get("plainText"))))

    ratings = data.get("ratingsSummary") or {}
    try:
        value = ratings.get("aggregateRating")
        score = f"{float(value):.1f}" if value is not None else "0.0"
    except (TypeError, ValueError):
        score = "0.0"
    lines.append(_line(L["imdb_score"], f"{score} / 10 from {ratings.get('voteCount') or 0} users"))
    lines.append(_line(L["imdb_url"], IMDB_TITLE.format(id=media_id)))

    directors: list[str] = []
    actors: list[str] = []
    for group in data.get("principalCredits") or []:
        if not isinstance(group, dict):
            continue
        category = _clean((group.get("category") or {}).get("text")).lower()
        names: list[str] = []
        for credit in group.get("credits") or []:
            if not isinstance(credit, dict):
                continue
            name = _clean(((credit.get("name") or {}).get("nameText") or {}).get("text"))
            if name:
                names.append(name)
        if category.startswith("director"):
            directors.extend(names)
        elif category.startswith(("star", "cast", "actor")):
            actors.extend(names)
    if directors:
        lines.append(_line(L["director"], " / ".join(directors)))
    if actors:
        lines.append(_line(L["actor"], ("\n" + " " * 14).join(actors)))

    plot = _clean(((data.get("plot") or {}).get("plotText") or {}).get("plainText"))
    if plot:
        lines.append(f"○\u3000{L['intro']}")
        lines.append(plot)
    return _join_lines(lines)


def generate(text: str, forced: str = "") -> GenResult:
    """Generate a PT-GEN post from a Douban/IMDb link.

    ``forced`` is "douban" | "imdb" | "" from the source dropdown. IMDb links
    are rendered from IMDb data only; Douban links use Douban data plus an
    IMDb rating and link resolved by title.
    """
    source = detect_source(text)
    if not source.kind:
        raise PtsError("unrecognised link")
    if forced and forced != source.kind:
        # Manual override: re-extract the ID for the chosen source.
        if forced == "imdb":
            match = re.search(r"\b(tt\d{7,10})\b", text, re.I)
            if not match:
                raise PtsError("no IMDb ID found in link")
            source = Source("imdb", match.group(1).lower())
        else:
            match = re.search(r"(\d{6,10})", text)
            if not match:
                raise PtsError("no Douban ID found in link")
            source = Source("douban", match.group(1))

    if source.kind == "douban":
        data = _douban_subject(source.media_id)
        # IMDb info is included only when Douban itself carries an IMDb ID.
        # Never search by title: duplicate titles would produce wrong matches.
        imdb_id = _douban_imdb_id(source.media_id)
        imdb_details = _imdb_details(imdb_id) if imdb_id else None
        celebrities = _douban_celebrities(source.media_id)
        tags = _douban_tags(source.media_id)
        body = build_bbcode(data, celebrities, tags, imdb_id, imdb_details)
        return GenResult("douban", source.media_id, body, _clean(data.get("title")),
                         _clean(data.get("url")) or DOUBAN_SUBJECT.format(id=source.media_id))

    # IMDb source: query IMDb directly. Never reverse-lookup Douban, so the
    # poster and every field in the result come from IMDb itself.
    details = _imdb_details(source.media_id)
    suggestion = _imdb_suggest(source.media_id)
    title_node = (details or {}).get("titleText") or {}
    title = (_clean(title_node.get("text")) or _clean((suggestion or {}).get("l"))
             or source.media_id)
    if details:
        body = build_imdb_bbcode(details, source.media_id)
    else:
        # GraphQL unavailable: fall back to the IMDb suggestion payload only.
        lines: list[str] = []
        poster = _clean(((suggestion or {}).get("i") or {}).get("imageUrl"))
        if poster:
            lines.append(f"[img]{poster}[/img]")
        lines.append(_line(L["title"], title))
        lines.append(_line(L["year"], _clean((suggestion or {}).get("y"))))
        kind = _clean((suggestion or {}).get("q"))
        kind_map = {"TV series": "电视剧", "TV mini series": "电视剧", "feature": "电影",
                    "movie": "电影", "TV movie": "电影", "video game": "游戏"}
        if kind:
            lines.append(_line(L["genre"], kind_map.get(kind, kind)))
        lines.append(_line(L["actor"], _clean((suggestion or {}).get("s") or "").replace(", ", " / ")))
        imdb_rating, imdb_url = _imdb_rating(suggestion)
        lines.append(_line(L["imdb_score"], imdb_rating))
        lines.append(_line(L["imdb_url"], imdb_url or IMDB_TITLE.format(id=source.media_id)))
        body = _join_lines(lines)
    return GenResult("imdb", source.media_id, body, title, IMDB_TITLE.format(id=source.media_id))
