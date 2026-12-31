"""
EZTV Torrent Client Engine
Acede a https://eztvx.to para pesquisar torrents de séries por prefixo
e descarregar o ficheiro .torrent mais atual.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional


DEFAULT_BASE_URL = "https://eztvx.to"
DEFAULT_DEST_DIR = r"d:\PARTILHA\BiglyBT\torrent_in"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


@dataclass
class TorrentItem:
    id: str
    title: str
    filename: str
    info_hash: str
    magnet_url: str
    date_released_unix: int
    size_bytes: int = 0
    seeds: int = 0
    peers: int = 0
    season: str = ""
    episode: str = ""
    imdb_id: str = ""
    torrent_url: str = ""
    hash_is_reliable: bool = True

    @property
    def unique_key(self) -> str:
        if self.id:
            return f"id:{self.id}"
        if self.info_hash:
            return f"hash:{self.info_hash.lower()}"
        return f"title:{self.title.lower()}:{self.size_bytes}"

    @property
    def date_str(self) -> str:
        if not self.date_released_unix:
            return "-"
        try:
            return datetime.fromtimestamp(self.date_released_unix).strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return "-"

    @property
    def size_str(self) -> str:
        if not self.size_bytes:
            return "-"
        size = float(self.size_bytes)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size < 1024.0 or unit == "TB":
                return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
            size /= 1024.0
        return f"{size:.1f} TB"

    @property
    def episode_code(self) -> str:
        if self.season and self.episode and self.season != "0":
            try:
                return f"S{int(self.season):02d}E{int(self.episode):02d}"
            except ValueError:
                pass
        m = re.search(r"(S\d{1,2}E\d{1,2}|S\d{1,2})", self.title, re.IGNORECASE)
        return m.group(1).upper() if m else "-"


# ---------------------------------------------------------------------------
# Minimal Bencode parser/serializer (preserves exact raw `info` dict bytes)
# ---------------------------------------------------------------------------

def _bdecode_next(data: bytes, idx: int):
    if idx >= len(data):
        raise ValueError("Unexpected end of bencoded data")
    c = data[idx:idx + 1]
    if c == b"i":
        end = data.index(b"e", idx + 1)
        val = int(data[idx + 1:end])
        return val, end + 1
    if c == b"l":
        idx += 1
        out = []
        while data[idx:idx + 1] != b"e":
            item, idx = _bdecode_next(data, idx)
            out.append(item)
        return out, idx + 1
    if c == b"d":
        idx += 1
        out = {}
        while data[idx:idx + 1] != b"e":
            key, idx = _bdecode_next(data, idx)
            if not isinstance(key, bytes):
                raise ValueError("Bencode dict key must be bytes")
            val, idx = _bdecode_next(data, idx)
            out[key] = val
        return out, idx + 1
    if c.isdigit():
        colon = data.index(b":", idx)
        length = int(data[idx:colon])
        start = colon + 1
        end = start + length
        if end > len(data):
            raise ValueError("Truncated bencoded byte string")
        return data[start:end], end
    raise ValueError(f"Invalid bencode token at {idx}: {c!r}")


def _bencode(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode("ascii")
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode("ascii") + obj
    if isinstance(obj, str):
        b = obj.encode("utf-8")
        return f"{len(b)}:".encode("ascii") + b
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(item) for item in obj) + b"e"
    if isinstance(obj, dict):
        items = []
        for k in sorted(obj.keys()):
            kb = k if isinstance(k, bytes) else k.encode("utf-8")
            items.append(_bencode(kb) + _bencode(obj[k]))
        return b"d" + b"".join(items) + b"e"
    raise TypeError(f"Unsupported bencode type: {type(obj)}")


def extract_raw_info_bytes(torrent_bytes: bytes) -> Optional[bytes]:
    """Return the exact raw bencoded slice of the top-level `info` value."""
    if not torrent_bytes.startswith(b"d"):
        return None
    idx = 1
    try:
        while idx < len(torrent_bytes) and torrent_bytes[idx:idx + 1] != b"e":
            key, idx = _bdecode_next(torrent_bytes, idx)
            val_start = idx
            _, idx = _bdecode_next(torrent_bytes, idx)
            val_end = idx
            if key == b"info":
                return torrent_bytes[val_start:val_end]
    except Exception:
        return None
    return None


def compute_torrent_info_hash(torrent_bytes: bytes) -> Optional[str]:
    raw_info = extract_raw_info_bytes(torrent_bytes)
    if not raw_info:
        return None
    return hashlib.sha1(raw_info).hexdigest().lower()


def extract_trackers_from_magnet(magnet_url: str) -> list[str]:
    if not magnet_url:
        return []
    parsed = urllib.parse.urlparse(magnet_url)
    qs = urllib.parse.parse_qs(parsed.query)
    trackers = []
    for tr in qs.get("tr", []):
        tr_clean = tr.strip()
        if tr_clean and tr_clean not in trackers:
            trackers.append(tr_clean)
    return trackers


def ensure_trackers_in_torrent(torrent_bytes: bytes, magnet_url: str) -> bytes:
    """
    Ensure the .torrent file includes trackers from EZTV's magnet_url if
    `announce` is missing, without altering the raw `info` dictionary bytes.
    """
    trackers = extract_trackers_from_magnet(magnet_url)
    if not trackers:
        return torrent_bytes
    if not torrent_bytes.startswith(b"d"):
        return torrent_bytes

    try:
        idx = 1
        top_raw: dict[bytes, bytes] = {}
        while idx < len(torrent_bytes) and torrent_bytes[idx:idx + 1] != b"e":
            key, idx = _bdecode_next(torrent_bytes, idx)
            val_start = idx
            _, idx = _bdecode_next(torrent_bytes, idx)
            val_end = idx
            top_raw[key] = torrent_bytes[val_start:val_end]
        if b"info" not in top_raw:
            return torrent_bytes

        if b"announce" in top_raw and b"announce-list" in top_raw:
            return torrent_bytes

        if b"announce" not in top_raw:
            top_raw[b"announce"] = _bencode(trackers[0])
        if b"announce-list" not in top_raw:
            top_raw[b"announce-list"] = _bencode([[t] for t in trackers])

        rebuilt = bytearray(b"d")
        for k in sorted(top_raw.keys()):
            rebuilt.extend(_bencode(k))
            rebuilt.extend(top_raw[k])
        rebuilt.extend(b"e")
        return bytes(rebuilt)
    except Exception:
        return torrent_bytes


# ---------------------------------------------------------------------------
# Prefix normalization & matching
# ---------------------------------------------------------------------------

def normalize_text(text: str, strip_punct: bool = False) -> str:
    s = text.replace(".", " ").replace("_", " ").replace("-", " ")
    if strip_punct:
        s = re.sub(r"['\":,!?\(\)\[\]]+", "", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _expand_season_episode_variants(prefix: str) -> list[str]:
    """
    Generate equivalent season/episode zero-padding variants for a prefix.
    E.g. 'Show S1E2' -> ['Show S1E2', 'Show S01E02']
         'Show S01E23' -> ['Show S01E23', 'Show S1E23']
         'Show S4' -> ['Show S4', 'Show S04']
    Leaves partial zero-leading prefixes like 'Show S09E0' or 'Show S0' intact
    so they match S09E01..S09E09 or S01..S09.
    """
    variants = [prefix]
    m_se = re.search(r"(\bS)(\d{1,2})(E)(\d{1,3})\b$", prefix, flags=re.IGNORECASE)
    if m_se:
        s_str = m_se.group(2)
        e_str = m_se.group(4)
        s_num = int(s_str)
        e_num = int(e_str)
        base = prefix[:m_se.start()]
        # Partial zero-prefix like S09E0 -> do not expand into S09E00, keep as S09E0 / S9E0
        if e_str == "0":
            for fmt in (f"S{s_num:02d}E0", f"S{s_num}E0"):
                cand = base + fmt
                if cand.lower() not in (v.lower() for v in variants):
                    variants.append(cand)
            return variants
        for fmt in (f"S{s_num:02d}E{e_num:02d}", f"S{s_num}E{e_num}"):
            cand = base + fmt
            if cand.lower() not in (v.lower() for v in variants):
                variants.append(cand)
        return variants

    m_s = re.search(r"(\bS)(\d{1,2})\b$", prefix, flags=re.IGNORECASE)
    if m_s:
        s_str = m_s.group(2)
        if s_str == "0":
            return variants
        s_num = int(s_str)
        base = prefix[:m_s.start()]
        for fmt in (f"S{s_num:02d}", f"S{s_num}"):
            cand = base + fmt
            if cand.lower() not in (v.lower() for v in variants):
                variants.append(cand)
    return variants


def _is_partial_zero_prefix(p_norm: str) -> bool:
    """True when p_norm ends with a partial leading zero like '... s09e0' or '... s0'."""
    return bool(re.search(r"(?:^|\s)s\d{1,2}e0$", p_norm) or re.search(r"(?:^|\s)s0$", p_norm))


def matches_prefix(candidate: str, prefix: str) -> bool:
    """
    Check if `candidate` starts with `prefix` (case-insensitive, normalizing
    dots/underscores/hyphens vs spaces, and supporting season/episode up to
    SxxEyy such as 'The Curse of Oak Island S01E23' or partial 'S09E0').
    Prevents partial number collisions like `S1` matching `S14` or `S01E2` matching `S01E23`.
    """
    if not candidate or not prefix:
        return False

    prefix_variants = _expand_season_episode_variants(prefix.strip())

    for strip_punct in (False, True):
        c_norm = normalize_text(candidate, strip_punct=strip_punct)
        if not c_norm:
            continue
        for variant in prefix_variants:
            p_norm = normalize_text(variant, strip_punct=strip_punct)
            if not p_norm:
                continue
            if c_norm.startswith(p_norm):
                rest = c_norm[len(p_norm):]
                if not rest:
                    return True
                # Avoid matching "S1" against "S14" or "S01E2" against "S01E23",
                # while allowing partial zero-prefixes like "S09E0" -> "S09E01..S09E09".
                if p_norm[-1].isdigit() and rest[0].isdigit() and not _is_partial_zero_prefix(p_norm):
                    continue
                return True
    return False


def matches_quality(item: TorrentItem, quality_filter: str) -> bool:
    qf = (quality_filter or "").strip().lower()
    if not qf or qf in ("qualquer", "any", "todas", "all"):
        return True
    haystack = f"{item.title} {item.filename}".lower()
    if qf in ("x265/hevc", "hevc", "x265"):
        return "x265" in haystack or "hevc" in haystack or "h265" in haystack
    return qf in haystack


def matches_open_filter(item: TorrentItem, open_filter: str) -> bool:
    """
    Free-text filter (e.g. 'MeGusta' or 'MeGusta 1080p').
    All whitespace-separated terms must match (case-insensitive) in title or filename.
    """
    raw = (open_filter or "").strip()
    if not raw:
        return True
    haystack_raw = f"{item.title} {item.filename}".lower()
    haystack_norm = normalize_text(f"{item.title} {item.filename}", strip_punct=True)
    terms = raw.split()
    for term in terms:
        t_raw = term.lower()
        t_norm = normalize_text(term, strip_punct=True)
        if t_raw not in haystack_raw and (not t_norm or t_norm not in haystack_norm):
            return False
    return True


def filter_torrents(
    items: list[TorrentItem],
    quality_filter: str = "Qualquer",
    open_filter: str = "",
) -> list[TorrentItem]:
    return [
        it
        for it in items
        if matches_quality(it, quality_filter) and matches_open_filter(it, open_filter)
    ]


def extract_show_name(prefix: str) -> str:
    """
    Extract the TV show name from a search prefix such as:
      "The Curse of Oak Island S14" -> "The Curse of Oak Island"
      "Black.Clover.S02E08"         -> "Black Clover"
    """
    cleaned = re.sub(r"[\._]+", " ", prefix).strip()
    cleaned = re.sub(
        r"\s+(?:S\d{1,2}(?:E\d{0,3})?|Season\s+\d+|\d{1,2}x\d{1,3}|"
        r"1080p|720p|480p|2160p|4K|HDTV|WEB(?:-DL)?|x264|x265).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or prefix.strip()


def sanitize_filename(name: str) -> str:
    # Remove trailing " EZTV" if present
    name = re.sub(r"\s+EZTV\s*$", "", name, flags=re.IGNORECASE).strip()
    # Strip video extensions so we end with clean .torrent
    name = re.sub(r"\.(mkv|mp4|avi|mov|wmv)$", "", name, flags=re.IGNORECASE)
    # Remove Windows invalid filename characters
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "eztv_download"
    if not name.lower().endswith(".torrent"):
        name += ".torrent"
    return name


# ---------------------------------------------------------------------------
# EZTV Client
# ---------------------------------------------------------------------------

class EZTVClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = 20,
        log_callback: Optional[Callable[[str], None]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._log_cb = log_callback
        self._rss_cache: Optional[tuple[float, list[TorrentItem], dict[str, str]]] = None
        self._ssl_ctx = ssl.create_default_context()

    def _log(self, msg: str) -> None:
        if self._log_cb:
            self._log_cb(msg)

    def _http_get(self, url: str, accept: str = "*/*") -> tuple[bytes, dict[str, str]]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_ctx) as resp:
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return data, resp_headers

    def _http_get_json(self, url: str) -> dict | list:
        data, _ = self._http_get(url, accept="application/json")
        return json.loads(data.decode("utf-8", errors="replace"))

    def lookup_imdb_ids(self, show_name: str) -> list[tuple[str, str]]:
        """
        Resolve candidate IMDb numeric IDs (without 'tt') for a show name
        using TVMaze and IMDb suggestion APIs.
        Returns list of (show_title, numeric_imdb_id).
        """
        candidates: list[tuple[str, str]] = []
        seen_ids: set[str] = set()

        def add_candidate(name: str, imdb_raw: Optional[str]):
            if not imdb_raw:
                return
            num = re.sub(r"^tt", "", str(imdb_raw).strip(), flags=re.IGNORECASE)
            if num.isdigit() and num not in seen_ids:
                seen_ids.add(num)
                candidates.append((name, num))

        queries = [show_name]
        # Also try removing trailing year (e.g. "Doctor Who 2005" -> "Doctor Who")
        no_year = re.sub(r"\s+\(?(?:19|20)\d{2}\)?$", "", show_name).strip()
        if no_year and no_year.lower() != show_name.lower():
            queries.append(no_year)

        for q in queries:
            # 1. TVMaze
            try:
                url = "https://api.tvmaze.com/search/shows?q=" + urllib.parse.quote(q)
                res = self._http_get_json(url)
                if isinstance(res, list):
                    for entry in res[:5]:
                        show = entry.get("show") or {}
                        externals = show.get("externals") or {}
                        add_candidate(show.get("name", q), externals.get("imdb"))
            except Exception as e:
                self._log(f"Aviso TVMaze ({q}): {e}")

            # 2. IMDb suggestion API
            try:
                clean_q = re.sub(r"[^a-zA-Z0-9]+", "_", q.lower()).strip("_")
                if clean_q:
                    first_char = clean_q[0]
                    url = f"https://v2.sg.media-imdb.com/suggestion/{first_char}/{urllib.parse.quote(clean_q)}.json"
                    res = self._http_get_json(url)
                    if isinstance(res, dict):
                        for item in res.get("d", [])[:6]:
                            qid = (item.get("qid") or "").lower()
                            if qid in ("tvseries", "tvminiseries", "tvspecial", ""):
                                add_candidate(item.get("l", q), item.get("id"))
            except Exception as e:
                self._log(f"Aviso IMDb ({q}): {e}")

        return candidates

    @staticmethod
    def _parse_prefix_target(prefix: str) -> tuple[Optional[int], Optional[int], bool]:
        """
        Extract (season, episode, is_partial_zero_ep) from a prefix.
        E.g. 'Law and Order S21E01' -> (21, 1, False)
             'FBI S07E0'            -> (7, None, True)
             'Law and Order S21'    -> (21, None, False)
             'Law and Order'        -> (None, None, False)
        """
        m_se = re.search(r"\bS(\d{1,2})E(\d{1,3})\b", prefix, flags=re.IGNORECASE)
        if m_se:
            s_num = int(m_se.group(1))
            e_str = m_se.group(2)
            if e_str == "0":
                return s_num, None, True
            return s_num, int(e_str), False
        m_s = re.search(r"\bS(\d{1,2})\b", prefix, flags=re.IGNORECASE)
        if m_s and m_s.group(1) != "0":
            return int(m_s.group(1)), None, False
        return None, None, False

    def _fetch_tvmaze_season_episodes(self, show_name: str, season: int) -> list[int]:
        try:
            url = (
                "https://api.tvmaze.com/singlesearch/shows?q="
                + urllib.parse.quote(show_name)
                + "&embed=episodes"
            )
            data = self._http_get_json(url)
            if not isinstance(data, dict):
                return []
            episodes = (data.get("_embedded") or {}).get("episodes") or []
            nums = sorted({
                int(ep["number"])
                for ep in episodes
                if ep.get("season") == season and isinstance(ep.get("number"), int) and ep["number"] > 0
            })
            return nums
        except Exception:
            return []

    @staticmethod
    def _parse_torrentio_size(text: str) -> int:
        m = re.search(r"💾\s*([\d.]+)\s*(TB|GB|MB|KB|B)\b", text, flags=re.IGNORECASE)
        if not m:
            return 0
        val = float(m.group(1))
        unit = m.group(2).upper()
        mult = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}.get(unit, 1)
        return int(val * mult)

    @staticmethod
    def _parse_torrentio_seeds(text: str) -> int:
        m = re.search(r"👤\s*(\d+)", text)
        return int(m.group(1)) if m else 0

    def _fetch_torrentio_episode(
        self,
        imdb_id: str,
        season: int,
        episode: int,
        prefix: str,
    ) -> list[TorrentItem]:
        url = f"https://torrentio.strem.fun/stream/series/tt{imdb_id}:{season}:{episode}.json"
        try:
            data = self._http_get_json(url)
        except Exception:
            return []
        streams = data.get("streams") or [] if isinstance(data, dict) else []
        items: list[TorrentItem] = []
        for st in streams:
            h = str(st.get("infoHash") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{40}", h):
                continue
            raw_title = str(st.get("title") or "")
            title_line = raw_title.split("\n", 1)[0].strip()
            hints = st.get("behaviorHints") or {}
            filename = str(hints.get("filename") or "").strip() or title_line
            if not (matches_prefix(title_line, prefix) or matches_prefix(filename, prefix)):
                continue
            items.append(
                TorrentItem(
                    id=h[:10],
                    title=title_line or filename,
                    filename=filename,
                    info_hash=h,
                    magnet_url=f"magnet:?xt=urn:btih:{h}",
                    date_released_unix=0,
                    size_bytes=self._parse_torrentio_size(raw_title),
                    seeds=self._parse_torrentio_seeds(raw_title),
                    peers=0,
                    season=str(season),
                    episode=str(episode),
                    imdb_id=imdb_id,
                    hash_is_reliable=True,
                )
            )
        return items

    def _search_torrentio(
        self,
        imdb_id: str,
        show_name: str,
        prefix: str,
    ) -> list[TorrentItem]:
        season, episode, is_partial_zero = self._parse_prefix_target(prefix)
        if season is None:
            return []

        if episode is not None:
            ep_list = [episode]
        elif is_partial_zero:
            ep_list = list(range(1, 10))
        else:
            ep_list = self._fetch_tvmaze_season_episodes(show_name, season)
            if not ep_list:
                ep_list = list(range(1, 25))

        self._log(f"A consultar Torrentio (IMDb tt{imdb_id}, S{season:02d}, {len(ep_list)} episódio(s))...")
        found: list[TorrentItem] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = [
                pool.submit(self._fetch_torrentio_episode, imdb_id, season, ep, prefix)
                for ep in ep_list
            ]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    found.extend(fut.result())
                except Exception:
                    pass
        return found

    def _search_apibay(self, prefix: str) -> list[TorrentItem]:
        query = normalize_text(prefix, strip_punct=True)
        if not query:
            return []
        url = "https://apibay.org/q.php?q=" + urllib.parse.quote(query)
        self._log(f"A consultar APIBay para '{query}'...")
        try:
            data = self._http_get_json(url)
        except Exception as e:
            self._log(f"Aviso APIBay: {e}")
            return []
        if not isinstance(data, list):
            return []

        items: list[TorrentItem] = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            tid = str(raw.get("id") or "0")
            h = str(raw.get("info_hash") or "").strip().lower()
            name = str(raw.get("name") or "").strip()
            if tid == "0" or not re.fullmatch(r"[0-9a-f]{40}", h) or h == "0" * 40:
                continue
            if not matches_prefix(name, prefix):
                continue
            try:
                size_bytes = int(raw.get("size") or 0)
            except (ValueError, TypeError):
                size_bytes = 0
            try:
                seeds = int(raw.get("seeders") or 0)
            except (ValueError, TypeError):
                seeds = 0
            try:
                peers = int(raw.get("leechers") or 0)
            except (ValueError, TypeError):
                peers = 0
            try:
                added = int(raw.get("added") or 0)
            except (ValueError, TypeError):
                added = 0
            items.append(
                TorrentItem(
                    id=tid,
                    title=name,
                    filename=name,
                    info_hash=h,
                    magnet_url=f"magnet:?xt=urn:btih:{h}",
                    date_released_unix=added,
                    size_bytes=size_bytes,
                    seeds=seeds,
                    peers=peers,
                    hash_is_reliable=True,
                )
            )
        return items

    def fetch_rss(self, force: bool = False) -> tuple[list[TorrentItem], dict[str, str]]:
        """
        Fetch https://eztvx.to/ezrss.xml.
        Returns (list of TorrentItem, dict mapping lowercase info_hash -> enclosure .torrent URL).
        Cached for 60 seconds.
        """
        now = time.time()
        if not force and self._rss_cache and (now - self._rss_cache[0]) < 60:
            return self._rss_cache[1], self._rss_cache[2]

        items: list[TorrentItem] = []
        enclosure_map: dict[str, str] = {}

        try:
            url = f"{self.base_url}/ezrss.xml"
            raw, _ = self._http_get(url, accept="application/rss+xml, application/xml, text/xml")
            root = ET.fromstring(raw)
            ns = {"torrent": "http://xmlns.ezrss.it/0.1/"}

            for node in root.findall("./channel/item"):
                title = (node.findtext("title") or "").strip()
                info_hash = (node.findtext("torrent:infoHash", "", ns) or "").strip().lower()
                magnet = (node.findtext("torrent:magnetURI", "", ns) or "").strip()
                filename = (node.findtext("torrent:fileName", "", ns) or "").strip()
                size_txt = (node.findtext("torrent:contentLength", "0", ns) or "0").strip()
                seeds_txt = (node.findtext("torrent:seeds", "0", ns) or "0").strip()
                peers_txt = (node.findtext("torrent:peers", "0", ns) or "0").strip()
                pub_date = (node.findtext("pubDate") or "").strip()

                enclosure = node.find("enclosure")
                enc_url = enclosure.attrib.get("url", "").strip() if enclosure is not None else ""
                if info_hash and enc_url:
                    enclosure_map[info_hash] = enc_url

                ts = 0
                if pub_date:
                    try:
                        from email.utils import parsedate_to_datetime
                        ts = int(parsedate_to_datetime(pub_date).timestamp())
                    except Exception:
                        ts = 0

                try:
                    size_bytes = int(size_txt)
                except ValueError:
                    size_bytes = 0
                try:
                    seeds = int(seeds_txt)
                except ValueError:
                    seeds = 0
                try:
                    peers = int(peers_txt)
                except ValueError:
                    peers = 0

                if info_hash:
                    items.append(
                        TorrentItem(
                            id=info_hash[:10],
                            title=title,
                            filename=filename or title,
                            info_hash=info_hash,
                            magnet_url=magnet,
                            date_released_unix=ts,
                            size_bytes=size_bytes,
                            seeds=seeds,
                            peers=peers,
                            torrent_url=enc_url,
                        )
                    )
        except Exception as e:
            self._log(f"Aviso ao ler RSS ({self.base_url}/ezrss.xml): {e}")

        self._rss_cache = (now, items, enclosure_map)
        return items, enclosure_map

    def _parse_api_torrent(self, raw: dict, enclosure_map: dict[str, str]) -> Optional[TorrentItem]:
        info_hash = str(raw.get("hash") or "").strip().lower()
        if not info_hash:
            return None
        try:
            date_unix = int(raw.get("date_released_unix") or 0)
        except (ValueError, TypeError):
            date_unix = 0
        try:
            size_bytes = int(raw.get("size_bytes") or 0)
        except (ValueError, TypeError):
            size_bytes = 0
        try:
            seeds = int(raw.get("seeds") or 0)
        except (ValueError, TypeError):
            seeds = 0
        try:
            peers = int(raw.get("peers") or 0)
        except (ValueError, TypeError):
            peers = 0

        torrent_url = str(raw.get("torrent_url") or "").strip()
        if not torrent_url and info_hash in enclosure_map:
            torrent_url = enclosure_map[info_hash]

        return TorrentItem(
            id=str(raw.get("id") or info_hash[:10]),
            title=str(raw.get("title") or "").strip(),
            filename=str(raw.get("filename") or "").strip(),
            info_hash=info_hash,
            magnet_url=str(raw.get("magnet_url") or "").strip(),
            date_released_unix=date_unix,
            size_bytes=size_bytes,
            seeds=seeds,
            peers=peers,
            season=str(raw.get("season") or ""),
            episode=str(raw.get("episode") or ""),
            imdb_id=str(raw.get("imdb_id") or ""),
            torrent_url=torrent_url,
        )

    def _fetch_api_page(self, imdb_id: str, page: int) -> dict:
        url = f"{self.base_url}/api/get-torrents?imdb_id={imdb_id}&limit=100&page={page}"
        data = self._http_get_json(url)
        return data if isinstance(data, dict) else {}

    def _query_eztv_api_by_imdb(
        self,
        imdb_id: str,
        prefix: str,
        enclosure_map: dict[str, str],
    ) -> list[TorrentItem]:
        first_data = self._fetch_api_page(imdb_id, 1)
        first_torrents = first_data.get("torrents") or []
        if not first_torrents:
            return []

        all_raw_torrents: list[dict] = list(first_torrents)

        total = int(first_data.get("torrents_count") or 0)
        total_pages = (total + 99) // 100 if total > 0 else 1

        if total_pages > 1:
            self._log(f"A verificar todas as {total_pages} páginas ({total} torrents da série)...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                future_to_page = {
                    pool.submit(self._fetch_api_page, imdb_id, page): page
                    for page in range(2, total_pages + 1)
                }
                page_results: dict[int, list[dict]] = {}
                for future in concurrent.futures.as_completed(future_to_page):
                    page = future_to_page[future]
                    try:
                        pdata = future.result()
                        page_results[page] = pdata.get("torrents") or []
                    except Exception as e:
                        self._log(f"Aviso ao ler página {page}/{total_pages}: {e}")
                        page_results[page] = []

                for page in range(2, total_pages + 1):
                    all_raw_torrents.extend(page_results.get(page, []))

        # Detect EZTV API bug where all items share the same duplicated hash
        hash_to_ids: dict[str, set[str]] = {}
        for raw in all_raw_torrents:
            h = str(raw.get("hash") or "").strip().lower()
            tid = str(raw.get("id") or "")
            if h:
                hash_to_ids.setdefault(h, set()).add(tid)
        duplicated_hashes = {h for h, ids in hash_to_ids.items() if len(ids) > 1}
        if duplicated_hashes:
            self._log(
                "Aviso: a API do EZTV devolveu hashes duplicados; "
                "a listar todos os torrents por ID e a resolver hashes reais no download."
            )

        found: list[TorrentItem] = []
        seen_keys: set[str] = set()

        for raw in all_raw_torrents:
            item = self._parse_api_torrent(raw, enclosure_map)
            if not item:
                continue
            if item.info_hash in duplicated_hashes:
                item.hash_is_reliable = False
                # Do not trust enclosure_map matched via a bogus duplicated hash
                if not str(raw.get("torrent_url") or "").strip():
                    item.torrent_url = ""
            if matches_prefix(item.title, prefix) or matches_prefix(item.filename, prefix):
                key = item.unique_key
                if key not in seen_keys:
                    seen_keys.add(key)
                    found.append(item)

        return found

    def search_prefix(
        self,
        prefix: str,
        quality_filter: str = "Qualquer",
        open_filter: str = "",
        apply_filters: bool = True,
    ) -> list[TorrentItem]:
        """
        Search https://eztvx.to for all torrents starting with `prefix`
        (supports show, season, or season+episode e.g. 'The Curse of Oak Island S01E23').
        Returns results sorted from most recent to oldest.
        """
        prefix = prefix.strip()
        if not prefix:
            return []

        self._log(f"A pesquisar prefixo: '{prefix}'...")
        rss_items, enclosure_map = self.fetch_rss()

        results_by_key: dict[str, TorrentItem] = {}
        rss_by_name: dict[str, TorrentItem] = {}

        def _name_key(text: str) -> str:
            cleaned = re.sub(r"\s+EZTV\s*$", "", text or "", flags=re.IGNORECASE)
            cleaned = re.sub(r"\[eztvx?\.to\]", "", cleaned, flags=re.IGNORECASE)
            return normalize_text(cleaned, strip_punct=True)

        # 1. Include any immediate matches from EZTV RSS feed
        for item in rss_items:
            if matches_prefix(item.title, prefix) or matches_prefix(item.filename, prefix):
                results_by_key[item.info_hash] = item
                for raw_name in (item.title, item.filename):
                    nk = _name_key(raw_name)
                    if nk and nk not in rss_by_name:
                        rss_by_name[nk] = item

        # 2. Resolve IMDb IDs for the show name and query EZTV API + Torrentio + APIBay
        show_name = extract_show_name(prefix)
        self._log(f"A identificar série '{show_name}'...")
        imdb_candidates = self.lookup_imdb_ids(show_name)

        def _merge_item(item: TorrentItem) -> None:
            if not item.hash_is_reliable:
                rss_match = rss_by_name.get(_name_key(item.filename)) or rss_by_name.get(_name_key(item.title))
                if rss_match:
                    item.info_hash = rss_match.info_hash
                    item.magnet_url = rss_match.magnet_url or item.magnet_url
                    item.torrent_url = rss_match.torrent_url or item.torrent_url
                    item.hash_is_reliable = True

            key = item.info_hash if item.hash_is_reliable else item.unique_key
            existing = results_by_key.get(key)
            if existing is None:
                results_by_key[key] = item
                return
            if not existing.torrent_url and item.torrent_url:
                existing.torrent_url = item.torrent_url
            if existing.date_released_unix == 0 and item.date_released_unix > 0:
                existing.date_released_unix = item.date_released_unix
            if item.seeds > existing.seeds:
                existing.seeds = item.seeds
            if existing.size_bytes == 0 and item.size_bytes > 0:
                existing.size_bytes = item.size_bytes

        if imdb_candidates:
            for cand_name, imdb_id in imdb_candidates[:4]:
                self._log(f"A consultar {self.base_url} para '{cand_name}' (IMDb tt{imdb_id})...")
                try:
                    matched = self._query_eztv_api_by_imdb(imdb_id, prefix, enclosure_map)
                except Exception as e:
                    self._log(f"Erro ao consultar EZTV API (IMDb {imdb_id}): {e}")
                    continue

                if matched:
                    for item in matched:
                        _merge_item(item)
                    self._log(f"EZTV: encontrados {len(matched)} torrents em '{cand_name}'.")
                    break

            # Query Torrentio with primary IMDb ID for complete season/episode coverage
            primary_name, primary_imdb = imdb_candidates[0]
            try:
                t_items = self._search_torrentio(primary_imdb, show_name, prefix)
                if t_items:
                    for item in t_items:
                        _merge_item(item)
                    self._log(f"Torrentio: encontrados {len(t_items)} torrents em '{primary_name}'.")
            except Exception as e:
                self._log(f"Aviso Torrentio: {e}")
        else:
            self._log("Não foi possível obter IMDb ID; a procurar nos lançamentos recentes do EZTV...")

        # Query APIBay as an additional public index
        try:
            ap_items = self._search_apibay(prefix)
            if ap_items:
                for item in ap_items:
                    _merge_item(item)
                self._log(f"APIBay: encontrados {len(ap_items)} torrents.")
        except Exception as e:
            self._log(f"Aviso APIBay: {e}")

        # Upgrade any remaining unreliable EZTV items if Torrentio/APIBay found a reliable match with same name
        reliable_by_name: dict[str, TorrentItem] = {}
        for item in results_by_key.values():
            if item.hash_is_reliable:
                for raw_name in (item.title, item.filename):
                    nk = _name_key(raw_name)
                    if nk and nk not in reliable_by_name:
                        reliable_by_name[nk] = item

        upgraded_results: dict[str, TorrentItem] = {}
        for key, item in results_by_key.items():
            if not item.hash_is_reliable:
                rel_match = reliable_by_name.get(_name_key(item.filename)) or reliable_by_name.get(_name_key(item.title))
                if rel_match:
                    # Drop the unreliable duplicate since the reliable item is already in results_by_key
                    continue
            upgraded_results[key] = item
        results_by_key = upgraded_results

        # 3. Fallback: scan latest EZTV API pages if nothing found yet
        if not results_by_key:
            self._log("A pesquisar nas páginas recentes da API EZTV...")
            for page in range(1, 5):
                try:
                    url = f"{self.base_url}/api/get-torrents?limit=100&page={page}"
                    data = self._http_get_json(url)
                    torrents = data.get("torrents") or [] if isinstance(data, dict) else []
                    for raw in torrents:
                        item = self._parse_api_torrent(raw, enclosure_map)
                        if not item:
                            continue
                        if matches_prefix(item.title, prefix) or matches_prefix(item.filename, prefix):
                            results_by_key[item.info_hash] = item
                    if results_by_key or not torrents:
                        break
                except Exception as e:
                    self._log(f"Erro na pesquisa recente (página {page}): {e}")
                    break

        results = list(results_by_key.values())

        # Sort by season/episode descending, then release date, then seeds
        def sort_key(it: TorrentItem):
            try:
                s = int(it.season or 0)
            except ValueError:
                s = 0
            try:
                ep = int(it.episode or 0)
            except ValueError:
                ep = 0
            if s == 0 and ep == 0:
                m = re.search(r"S(\d{1,2})(?:E(\d{1,3}))?", it.title, re.IGNORECASE)
                if m:
                    s = int(m.group(1))
                    ep = int(m.group(2) or 0)
            return (s, ep, it.date_released_unix, it.seeds)

        results.sort(key=sort_key, reverse=True)

        if apply_filters:
            before = len(results)
            results = filter_torrents(results, quality_filter=quality_filter, open_filter=open_filter)
            active_filters = []
            if quality_filter and quality_filter.lower() not in ("qualquer", "any", "todas", "all"):
                active_filters.append(f"qualidade='{quality_filter}'")
            if (open_filter or "").strip():
                active_filters.append(f"filtro='{open_filter.strip()}'")
            if active_filters:
                self._log(
                    f"Filtros ({', '.join(active_filters)}): {len(results)} de {before} torrents."
                )

        return results

    def _resolve_hashes_via_torrentio(self, item: TorrentItem) -> list[str]:
        """
        Resolve real info_hash candidates via Torrentio when EZTV's API returns
        a duplicated/unreliable hash.
        """
        imdb_id = re.sub(r"^tt", "", str(item.imdb_id or "").strip(), flags=re.IGNORECASE)
        season = item.season
        episode = item.episode
        if not (season and episode):
            m = re.search(r"S(\d{1,2})E(\d{1,3})", f"{item.title} {item.filename}", re.IGNORECASE)
            if m:
                season = season or m.group(1)
                episode = episode or m.group(2)

        if not (imdb_id.isdigit() and season and episode):
            return []

        try:
            s_num = int(season)
            e_num = int(episode)
        except ValueError:
            return []

        url = f"https://torrentio.strem.fun/stream/series/tt{imdb_id}:{s_num}:{e_num}.json"
        try:
            data = self._http_get_json(url)
        except Exception as e:
            self._log(f"Aviso Torrentio ({url}): {e}")
            return []

        streams = data.get("streams") or [] if isinstance(data, dict) else []
        if not streams:
            return []

        def _strip_tags(text: str) -> str:
            t = re.sub(r"\s+EZTV\s*$", "", text or "", flags=re.IGNORECASE)
            t = re.sub(r"\[eztvx?\.to\]", "", t, flags=re.IGNORECASE)
            t = re.sub(r"\.(mkv|mp4|avi|mov|wmv)$", "", t, flags=re.IGNORECASE)
            return normalize_text(t, strip_punct=True)

        target_fn_raw = (item.filename or "").strip().lower()
        target_fn_clean = _strip_tags(item.filename)
        target_title_clean = _strip_tags(item.title)

        scored: list[tuple[int, str]] = []
        for st in streams:
            h = str(st.get("infoHash") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{40}", h):
                continue
            hints = st.get("behaviorHints") or {}
            st_fn = str(hints.get("filename") or "").strip()
            st_title_line = str(st.get("title") or "").split("\n", 1)[0].strip()

            score = 0
            if target_fn_raw and st_fn.lower() == target_fn_raw:
                score = 100
            elif target_fn_clean and _strip_tags(st_fn) == target_fn_clean:
                score = 80
            elif target_title_clean and _strip_tags(st_title_line) == target_title_clean:
                score = 70
            elif target_title_clean and _strip_tags(st_fn) == target_title_clean:
                score = 60

            if score > 0:
                scored.append((score, h))

        scored.sort(key=lambda x: x[0], reverse=True)
        out: list[str] = []
        for _, h in scored:
            if h not in out:
                out.append(h)
        return out

    def download_torrent_file(
        self,
        item: TorrentItem,
        dest_dir: str | Path,
        overwrite: bool = True,
    ) -> Path:
        """
        Download the .torrent file for `item` and save it into `dest_dir`.
        Verifies the bencoded structure and SHA-1 info_hash before writing.
        """
        dest_path = Path(dest_dir)
        dest_path.mkdir(parents=True, exist_ok=True)

        filename = sanitize_filename(item.filename or item.title)
        target_file = dest_path / filename

        if target_file.exists() and not overwrite:
            self._log(f"Ficheiro já existe: {target_file}")
            return target_file

        # Build prioritized list of (source_name, url, expected_hash)
        candidates: list[tuple[str, str, str]] = []

        if item.hash_is_reliable:
            if item.torrent_url:
                candidates.append(("EZTV/Zoink", item.torrent_url, item.info_hash.lower()))
            else:
                # Refresh RSS enclosure map in case it's a very recent upload
                _, enclosure_map = self.fetch_rss()
                if item.info_hash in enclosure_map:
                    candidates.append(("EZTV RSS/Zoink", enclosure_map[item.info_hash], item.info_hash.lower()))

            h_upper = item.info_hash.upper()
            h_lower = item.info_hash.lower()
            candidates.append(("iTorrents", f"https://itorrents.org/torrent/{h_upper}.torrent", h_lower))
            candidates.append(("iTorrents (lower)", f"https://itorrents.org/torrent/{h_lower}.torrent", h_lower))
        else:
            self._log(f"A resolver hash real para '{item.title}'...")
            resolved_hashes = self._resolve_hashes_via_torrentio(item)
            if not resolved_hashes:
                raise RuntimeError(
                    f"A API do EZTV devolveu um hash duplicado para '{item.title}' e "
                    "não foi possível obter o hash real alternativo."
                )
            for idx, h_lower in enumerate(resolved_hashes, start=1):
                h_upper = h_lower.upper()
                candidates.append((f"Torrentio/iTorrents #{idx}", f"https://itorrents.org/torrent/{h_upper}.torrent", h_lower))

        last_err = "Nenhuma fonte devolveu um ficheiro .torrent válido."
        torrent_bytes: Optional[bytes] = None

        for source_name, url, expected_hash in candidates:
            self._log(f"A descarregar .torrent via {source_name}...")
            try:
                raw, _ = self._http_get(url, accept="application/x-bittorrent, */*")
                if not raw or not raw.startswith(b"d"):
                    last_err = f"{source_name} devolveu conteúdo inválido (não é .torrent)."
                    continue
                computed_hash = compute_torrent_info_hash(raw)
                if not computed_hash:
                    last_err = f"{source_name} devolveu .torrent sem dicionário 'info'."
                    continue
                if expected_hash and computed_hash != expected_hash:
                    last_err = (
                        f"{source_name}: info_hash não coincide "
                        f"(esperado {expected_hash}, obtido {computed_hash})."
                    )
                    continue

                torrent_bytes = ensure_trackers_in_torrent(raw, item.magnet_url)
                # Double-check hash integrity after injecting trackers
                if expected_hash and compute_torrent_info_hash(torrent_bytes) != expected_hash:
                    torrent_bytes = raw

                item.info_hash = computed_hash
                item.hash_is_reliable = True
                break
            except Exception as e:
                last_err = f"{source_name}: {e}"
                continue

        if torrent_bytes is None:
            raise RuntimeError(
                f"Não foi possível descarregar o ficheiro .torrent para '{item.title}'. "
                f"Último erro: {last_err}"
            )

        target_file.write_bytes(torrent_bytes)
        self._log(f"Guardado com sucesso: {target_file} ({len(torrent_bytes)} bytes)")
        return target_file
