from __future__ import annotations

import colorsys
import difflib
import json
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

import yt_dlp
from rich.text import Text
from textual.binding import Binding
from textual.timer import Timer
from textual.widgets import Static

from database import Track

_USER_AGENT = "FreePlay/1.0.0 (https://github.com/GersonAAM/freeplay)"
LYRICS_CACHE_TAG = "[fp_ver:2]"
MAX_LYRICS_CACHE = 32
_LRC_LINE_RE = re.compile(r"^\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\](.*)$")
_LRC_MULTI_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]")
_LRC_META_TAG_RE = re.compile(r"^\[[a-zA-Z_]{2,14}:[^\]]*\]$")
_LRC_OFFSET_RE = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)
_ENHANCED_WORD_RE = re.compile(r"<(\d{1,3}):(\d{2}(?:\.\d{1,3})?)>\s*([^<]+)")
_MUSIC_SYMBOL_RE = re.compile(r"[\u2669-\u266f]+")
_FEAT_RE = re.compile(r"\s*[\(\[]?\b(?:feat|ft|featuring)\.?\b[^\)\]]*[\)\]]?", re.IGNORECASE)
_FEAT_EXTRACT_RE = re.compile(r"\b(?:feat|ft|featuring)\.?\s+([^\)\]\n]+)", re.IGNORECASE)
_BRACKET_NOISE_RE = re.compile(r"(\([^)]*\)|\[[^\]]*\]|\{[^}]*\}|\u3010[^\u3011]*\u3011)")
_INLINE_CENSOR_RE = re.compile(r"(?<=\w)[\*\$\@#]+(?=\w)")
_VIDEO_NOISE_RE = re.compile(
    r"\b("
    r"official\s+music\s+video|official\s+lyric\s+video|official\s+video|"
    r"video\s+oficial|music\s+video|visual\s+video|visualizer|"
    r"official\s+audio|audio\s+oficial|lyric\s+video|lyrics|lyric|"
    r"letra\s+completa|con\s+letra|letra|audio|"
    r"videoclip|oficial|remastered|remaster|bonus\s+track|"
    r"hd|4k|8k|hq|1080p|720p|mv"
    r")\b",
    re.IGNORECASE,
)
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:&|,|;|/|\bx\b|\by\b|\band\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bcon\b|\bwith\b)\s*",
    re.IGNORECASE,
)
_CHANNEL_SUFFIX_RE = re.compile(
    r"(?:\s*-\s*topic\b|\bvevo\b|\bofficial\b|\boficial\b)",
    re.IGNORECASE,
)
_LABEL_WORD_RE = re.compile(r"\b(?:music|records)\b", re.IGNORECASE)
_NON_WORD_UNICODE_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")
_VERSION_MOD_MAP: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("live", re.compile(r"\b(?:en\s+vivo|live)\b", re.IGNORECASE)),
    ("remix", re.compile(r"\bremix\b", re.IGNORECASE)),
    ("sped_up", re.compile(r"\bsped\s+up\b", re.IGNORECASE)),
    ("slowed", re.compile(r"\bslowed\b", re.IGNORECASE)),
    ("nightcore", re.compile(r"\bnightcore\b", re.IGNORECASE)),
    ("acoustic", re.compile(r"\b(?:acoustic|acustico|unplugged)\b", re.IGNORECASE)),
    ("instrumental", re.compile(r"\binstrumental\b", re.IGNORECASE)),
    ("karaoke", re.compile(r"\b(?:karaoke|tribute)\b", re.IGNORECASE)),
    ("cover", re.compile(r"\bcover\b", re.IGNORECASE)),
)


@dataclass(slots=True)
class LyricWord:
    text: str
    start_sec: float
    end_sec: float


@dataclass(slots=True)
class LyricLine:
    start_sec: float
    end_sec: float
    text: str
    words: list[LyricWord]


@dataclass(slots=True)
class LyricsDocument:
    youtube_id: str
    synced: bool
    source: str
    lines: list[LyricLine]
    raw_text: str
    network_verified: bool = True


def is_verified_lyrics_payload(raw_text: str | None) -> bool:
    """Indica si el payload cacheado fue validado por el motor estricto v2."""
    return (raw_text or "").lstrip().startswith(LYRICS_CACHE_TAG)


def tag_verified_lyrics(raw_text: str) -> str:
    """Marca un payload LRC/texto con la etiqueta de verificación v2."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(LYRICS_CACHE_TAG):
        return cleaned
    return f"{LYRICS_CACHE_TAG}\n{cleaned}"


def max_lrc_timestamp(raw_text: str) -> float:
    """Retorna el timestamp más alto (en segundos) de un payload LRC, o 0.0 si es plano."""
    best = 0.0
    for m in _LRC_MULTI_TS_RE.finditer(raw_text or ""):
        ts = _ts_to_seconds(m.group(1), m.group(2))
        if ts > best:
            best = ts
    return best


def _strip_combining_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _extract_version_flags(raw_text: str) -> set[str]:
    lowered = _strip_combining_accents((raw_text or "").lower())
    return {flag for flag, pattern in _VERSION_MOD_MAP if pattern.search(lowered)}


def _norm_song_title(raw: str, strip_brackets: bool = True) -> str:
    text = _INLINE_CENSOR_RE.sub("", raw or "")
    text = _strip_combining_accents(text.lower())
    text = _FEAT_RE.sub(" ", text)
    if strip_brackets:
        text = _BRACKET_NOISE_RE.sub(" ", text)
    text = _VIDEO_NOISE_RE.sub(" ", text)
    text = _NON_WORD_UNICODE_RE.sub(" ", text)
    cleaned = _MULTI_SPACE_RE.sub(" ", text).strip()
    if cleaned:
        return cleaned
    fallback = _NON_WORD_UNICODE_RE.sub(" ", _strip_combining_accents((raw or "").lower()))
    return _MULTI_SPACE_RE.sub(" ", fallback).strip()


def _norm_artist_name(raw: str) -> str:
    text = _INLINE_CENSOR_RE.sub("", raw or "")
    text = _strip_combining_accents(text.lower())
    text = _CHANNEL_SUFFIX_RE.sub(" ", text)
    text = _NON_WORD_UNICODE_RE.sub(" ", text)
    return _MULTI_SPACE_RE.sub(" ", text).strip()


def _extract_artists(raw_artist: str) -> list[str]:
    parts = _ARTIST_SPLIT_RE.split(raw_artist or "")
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        norm = _norm_artist_name(part)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
        trimmed = _MULTI_SPACE_RE.sub(" ", _LABEL_WORD_RE.sub(" ", norm)).strip()
        if trimmed and trimmed not in seen:
            seen.add(trimmed)
            result.append(trimmed)
    return result


def _extract_feat_artists(raw_title: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _FEAT_EXTRACT_RE.finditer(raw_title or ""):
        for art in _extract_artists(match.group(1)):
            if art not in seen:
                seen.add(art)
                found.append(art)
    return found


@dataclass(frozen=True, slots=True)
class _SearchSpec:
    song_query: str
    alt_song_query: str
    query_artist: str
    allowed_artists: tuple[str, ...]


def _artist_similarity(allowed_artists: tuple[str, ...], cand_artist_raw: str) -> float:
    """Evalúa coincidencia estricta entre los artistas esperados y el artista del candidato."""
    if not allowed_artists or not (cand_artist_raw or "").strip():
        return 0.0
    cand_full = _norm_artist_name(cand_artist_raw)
    if not cand_full:
        return 0.0
    cand_list = _extract_artists(cand_artist_raw)
    if cand_full not in cand_list:
        cand_list.append(cand_full)

    best = 0.0
    for ea in allowed_artists:
        if not ea:
            continue
        if ea == cand_full:
            return 1.0
        for ca in cand_list:
            if not ca:
                continue
            if ea == ca:
                return 1.0
            if len(ea) >= 6 and re.search(rf"\b{re.escape(ea)}\b", cand_full):
                best = max(best, 0.94)
                continue
            if len(ca) >= 6 and re.search(rf"\b{re.escape(ca)}\b", ea):
                best = max(best, 0.92)
                continue
            ratio = difflib.SequenceMatcher(None, ea, ca).ratio()
            if max(len(ea), len(ca)) <= 5:
                if ratio >= 0.88:
                    best = max(best, ratio)
            else:
                best = max(best, ratio)
    return best


def _ts_to_seconds(mins_str: str, secs_str: str) -> float:
    return int(mins_str) * 60.0 + float(secs_str)


def _format_lrc_ts(seconds: float) -> str:
    sec = max(0.0, seconds)
    mins = int(sec // 60)
    rem = sec - mins * 60.0
    return f"{mins:02d}:{rem:05.2f}"


def _clean_lyric_text(raw: str) -> str:
    cleaned = _MUSIC_SYMBOL_RE.sub("", raw).replace("\u200b", "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _interpolate_words(text: str, start_sec: float, next_start: float) -> list[LyricWord]:
    """Calcula intervalos palabra por palabra proporcionales al peso silábico (estilo Apple Music)."""
    tokens = text.split()
    if not tokens:
        return []

    natural_span = sum(0.14 + 0.068 * len(w) for w in tokens)
    available = max(0.35, next_start - start_sec - 0.08)
    sung_span = min(available, max(1.1, natural_span * 1.45))

    weights = [
        max(1.5, float(len(w))) + (1.1 if w.endswith((",", ".", ";", "?", "!")) else 0.0)
        for w in tokens
    ]
    total_w = sum(weights) or 1.0

    words: list[LyricWord] = []
    cursor = start_sec
    for token, weight in zip(tokens, weights):
        dur = sung_span * (weight / total_w)
        end = cursor + max(0.06, dur)
        words.append(LyricWord(text=token, start_sec=cursor, end_sec=end))
        cursor = end
    return words


def parse_lyrics_payload(
    youtube_id: str,
    raw_text: str,
    duration: float = 0.0,
    source: str = "LRCLIB",
) -> LyricsDocument:
    """Parsea LRC estándar, Enhanced LRC (<mm:ss.xx>) o texto plano a LyricsDocument."""
    cleaned_payload = (raw_text or "").strip()
    if not cleaned_payload:
        return LyricsDocument(
            youtube_id=youtube_id,
            synced=False,
            source="Sin letra",
            lines=[],
            raw_text="",
        )

    offset_sec = 0.0
    raw_lines = cleaned_payload.splitlines()
    for raw_line in raw_lines:
        m_off = _LRC_OFFSET_RE.match(raw_line.strip())
        if m_off:
            try:
                offset_sec = int(m_off.group(1)) / 1000.0
            except ValueError:
                offset_sec = 0.0
            break

    timed_entries: list[tuple[float, str]] = []
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line:
            continue
        matches = list(_LRC_MULTI_TS_RE.finditer(line))
        if not matches:
            continue
        # Ignorar etiquetas de metadatos [ar:...], [ti:...], [al:...]
        content_start = matches[-1].end()
        body = line[content_start:].strip()
        for m in matches:
            ts = max(0.0, _ts_to_seconds(m.group(1), m.group(2)) - offset_sec)
            timed_entries.append((ts, body))

    if timed_entries:
        timed_entries.sort(key=lambda item: item[0])
        lines: list[LyricLine] = []
        total_entries = len(timed_entries)

        for idx, (start_sec, raw_body) in enumerate(timed_entries):
            if idx + 1 < total_entries:
                next_start = max(start_sec + 0.35, timed_entries[idx + 1][0])
            else:
                next_start = max(duration, start_sec + 5.0)

            enhanced_matches = list(_ENHANCED_WORD_RE.finditer(raw_body))
            if enhanced_matches:
                words: list[LyricWord] = []
                text_parts: list[str] = []
                for w_idx, wm in enumerate(enhanced_matches):
                    w_start = max(0.0, _ts_to_seconds(wm.group(1), wm.group(2)) - offset_sec)
                    w_text = _clean_lyric_text(wm.group(3))
                    if not w_text:
                        continue
                    if w_idx + 1 < len(enhanced_matches):
                        next_w_ts = max(
                            0.0,
                            _ts_to_seconds(
                                enhanced_matches[w_idx + 1].group(1),
                                enhanced_matches[w_idx + 1].group(2),
                            )
                            - offset_sec,
                        )
                        w_end = max(w_start + 0.08, next_w_ts)
                    else:
                        w_end = max(w_start + 0.25, min(next_start, w_start + 1.2))
                    for sub_tok in w_text.split():
                        text_parts.append(sub_tok)
                        words.append(LyricWord(text=sub_tok, start_sec=w_start, end_sec=w_end))
                full_text = " ".join(text_parts)
                if not full_text:
                    full_text = "[ ~ ~ ~ ]"
                    words = []
                end_sec = words[-1].end_sec if words else next_start
                lines.append(
                    LyricLine(
                        start_sec=start_sec,
                        end_sec=max(end_sec, start_sec + 0.2),
                        text=full_text,
                        words=words,
                    )
                )
            else:
                text = _clean_lyric_text(raw_body)
                if not text:
                    # Pausa instrumental marcada en LRC
                    if lines and lines[-1].text == "[ ~ ~ ~ ]":
                        continue
                    lines.append(
                        LyricLine(
                            start_sec=start_sec,
                            end_sec=next_start,
                            text="[ ~ ~ ~ ]",
                            words=[],
                        )
                    )
                    continue
                words = _interpolate_words(text, start_sec, next_start)
                end_sec = words[-1].end_sec if words else next_start
                lines.append(
                    LyricLine(
                        start_sec=start_sec,
                        end_sec=max(end_sec, start_sec + 0.2),
                        text=text,
                        words=words,
                    )
                )

        return LyricsDocument(
            youtube_id=youtube_id,
            synced=True,
            source=source,
            lines=lines,
            raw_text=cleaned_payload,
        )

    # Fallback: texto plano sin timestamps -> distribuir proporcionalmente sobre la duración
    plain_rows = [
        _clean_lyric_text(ln)
        for ln in cleaned_payload.splitlines()
        if not _LRC_META_TAG_RE.match(ln.strip())
    ]
    plain_rows = [ln for ln in plain_rows if ln]
    if not plain_rows:
        return LyricsDocument(
            youtube_id=youtube_id,
            synced=False,
            source="Sin letra",
            lines=[],
            raw_text="",
        )

    span_dur = max(duration, 180.0)
    t_begin = span_dur * 0.05
    t_end = max(t_begin + 15.0, span_dur * 0.94)
    step = (t_end - t_begin) / max(1, len(plain_rows))

    plain_lines = [
        LyricLine(
            start_sec=t_begin + i * step,
            end_sec=t_begin + (i + 1) * step,
            text=ln,
            words=[],
        )
        for i, ln in enumerate(plain_rows)
    ]
    return LyricsDocument(
        youtube_id=youtube_id,
        synced=False,
        source=source if source == "Offline" else "Texto",
        lines=plain_lines,
        raw_text=cleaned_payload,
    )


def find_active_line_index(doc: LyricsDocument, time_pos: float) -> int:
    """Retorna el índice de la línea activa para time_pos (-1 si aún está en la intro)."""
    if not doc.lines:
        return -1
    if time_pos + 0.08 < doc.lines[0].start_sec:
        return -1
    lo = 0
    hi = len(doc.lines) - 1
    ans = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if doc.lines[mid].start_sec <= time_pos + 0.08:
            ans = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return ans


class LyricsService:
    """Servicio de obtención y caché de letras sincronizadas (LRCLIB + YouTube json3)."""

    def __init__(self) -> None:
        self._cache: OrderedDict[str, LyricsDocument] = OrderedDict()
        self._lock = threading.Lock()

    def get_cached(self, youtube_id: str) -> LyricsDocument | None:
        with self._lock:
            doc = self._cache.get(youtube_id)
            if doc is not None:
                self._cache.move_to_end(youtube_id)
            return doc

    def put_cached(self, doc: LyricsDocument) -> None:
        with self._lock:
            self._cache[doc.youtube_id] = doc
            self._cache.move_to_end(doc.youtube_id)
            while len(self._cache) > MAX_LYRICS_CACHE:
                self._cache.popitem(last=False)

    def invalidate(self, youtube_id: str) -> None:
        with self._lock:
            self._cache.pop(youtube_id, None)

    @staticmethod
    def _build_search_specs(
        track: Track,
        extra_artist: str | None = None,
        extra_track: str | None = None,
    ) -> list[_SearchSpec]:
        """Construye especificaciones estructuradas de búsqueda; SIEMPRE exige artista."""
        raw_title = track.titulo.strip()
        feat_artists = _extract_feat_artists(raw_title)
        specs: list[_SearchSpec] = []

        def _append_spec(song_raw: str, artist_raw: str, extra_allowed: list[str] | None = None) -> None:
            song_q = _norm_song_title(song_raw, strip_brackets=True)
            alt_q = _norm_song_title(song_raw, strip_brackets=False) or song_q
            if not song_q:
                return
            extracted = _extract_artists(artist_raw)
            full_artist = _norm_artist_name(artist_raw)
            allowed: list[str] = []
            for cand in [full_artist, *extracted, *(extra_allowed or []), *feat_artists]:
                if cand and cand not in allowed:
                    allowed.append(cand)
            if not allowed:
                return
            query_candidates = [extracted[0]] if extracted else [allowed[0]]
            if full_artist and full_artist not in query_candidates:
                query_candidates.append(full_artist)
            for q_art in query_candidates:
                specs.append(
                    _SearchSpec(
                        song_query=song_q,
                        alt_song_query=alt_q,
                        query_artist=q_art,
                        allowed_artists=tuple(allowed),
                    )
                )

        if extra_artist:
            _append_spec(extra_track or raw_title, extra_artist)
            if extra_track and _norm_song_title(extra_track) != _norm_song_title(raw_title):
                _append_spec(raw_title, extra_artist)

        title_no_brackets = _BRACKET_NOISE_RE.sub(" ", raw_title).strip()
        for sep in (" - ", " \u2013 ", " \u2014 ", " | "):
            if sep in title_no_brackets:
                left, right = title_no_brackets.split(sep, 1)
                n_left = _norm_song_title(left)
                n_right = _norm_song_title(right)
                if n_left and n_right and n_left != n_right:
                    _append_spec(right, left)
                    _append_spec(left, right)
                break

        if track.canal and track.canal.strip().lower() != "desconocido":
            _append_spec(raw_title, track.canal)

        deduped: list[_SearchSpec] = []
        seen: set[tuple[str, str, tuple[str, ...]]] = set()
        for sp in specs:
            key = (sp.song_query, sp.query_artist, sp.allowed_artists)
            if key not in seen:
                seen.add(key)
                deduped.append(sp)
        return deduped[:6]

    @staticmethod
    def _score_lrclib_item(
        item: dict,
        spec: _SearchSpec,
        track_flags: set[str],
        target_dur: float,
    ) -> tuple[float, str | None, str | None, float] | None:
        if item.get("instrumental") is True and "instrumental" not in track_flags:
            return None

        cand_title_raw = str(item.get("trackName") or "")
        cand_artist_raw = str(item.get("artistName") or "")
        cand_album_raw = str(item.get("albumName") or "")
        synced_txt = (item.get("syncedLyrics") or "").strip()
        plain_txt = (item.get("plainLyrics") or "").strip()
        if not synced_txt and not plain_txt:
            return None

        cand_flags = _extract_version_flags(f"{cand_title_raw} {cand_album_raw}")
        if cand_flags - track_flags:
            return None

        cand_title = _norm_song_title(cand_title_raw, strip_brackets=True)
        cand_title_full = _norm_song_title(cand_title_raw, strip_brackets=False) or cand_title
        if not cand_title:
            return None

        if len(spec.song_query) <= 4:
            if cand_title != spec.song_query:
                return None
            title_sim = 1.0
        else:
            title_sim = max(
                difflib.SequenceMatcher(None, spec.song_query, cand_title).ratio(),
                difflib.SequenceMatcher(None, spec.alt_song_query, cand_title_full).ratio(),
            )
            if title_sim < 0.80:
                return None

        artist_sim = _artist_similarity(spec.allowed_artists, cand_artist_raw)
        if artist_sim < 0.78:
            return None

        cand_dur = float(item.get("duration") or 0)
        if target_dur > 0 and cand_dur > 0:
            diff = abs(cand_dur - target_dur)
            if diff > 12.0:
                synced_txt = ""
            if diff > 45.0:
                plain_txt = ""
        else:
            diff = -1.0

        if synced_txt and target_dur > 0 and max_lrc_timestamp(synced_txt) > target_dur + 12.0:
            synced_txt = ""

        if not synced_txt and not plain_txt:
            return None

        dur_bonus = max(0.0, 35.0 - diff * 3.0) if diff >= 0.0 else 0.0
        score = title_sim * 60.0 + artist_sim * 40.0 + dur_bonus
        return (score, synced_txt or None, plain_txt or None, diff)

    @staticmethod
    def _http_get_json(url: str, timeout: float = 5.0) -> object:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))

    def _search_lrclib(
        self,
        track: Track,
        duration_hint: float,
        extra_artist: str | None = None,
        extra_track: str | None = None,
    ) -> tuple[str | None, str | None, bool, float]:
        """Retorna `(synced_lrc, plain_lyrics, network_ok, synced_diff)` desde LRCLIB."""
        specs = self._build_search_specs(
            track, extra_artist=extra_artist, extra_track=extra_track
        )
        if not specs:
            return (None, None, True, -1.0)

        target_dur = duration_hint if duration_hint > 0 else float(track.duracion or 0)
        track_flags = _extract_version_flags(extra_track or track.titulo)
        best_synced: tuple[float, str, float] | None = None
        best_plain: tuple[float, str] | None = None
        network_ok = False

        for spec in specs:
            params = {
                "track_name": spec.song_query,
                "artist_name": spec.query_artist,
            }
            q_str = urllib.parse.urlencode({"q": f"{spec.song_query} {spec.query_artist}"})
            urls = [
                f"https://lrclib.net/api/search?{urllib.parse.urlencode(params)}",
                f"https://lrclib.net/api/search?{q_str}",
            ]

            for url in urls:
                try:
                    payload = self._http_get_json(url, timeout=4.5)
                    network_ok = True
                except Exception:
                    continue
                if not isinstance(payload, list) or not payload:
                    continue

                for item in payload[:15]:
                    if not isinstance(item, dict):
                        continue
                    scored = self._score_lrclib_item(item, spec, track_flags, target_dur)
                    if scored is None:
                        continue
                    score, synced_txt, plain_txt, diff = scored
                    if synced_txt and (best_synced is None or score > best_synced[0]):
                        best_synced = (score, synced_txt, diff)
                    if plain_txt and (best_plain is None or score > best_plain[0]):
                        best_plain = (score, plain_txt)

                if (
                    best_synced is not None
                    and best_synced[0] >= 125.0
                    and (best_synced[2] < 0.0 or best_synced[2] <= 3.0)
                ):
                    return (
                        best_synced[1],
                        best_plain[1] if best_plain else None,
                        network_ok,
                        best_synced[2],
                    )

        return (
            best_synced[1] if best_synced else None,
            best_plain[1] if best_plain else None,
            network_ok,
            best_synced[2] if best_synced else -1.0,
        )

    def _inspect_youtube_video(
        self, track: Track
    ) -> tuple[str | None, str | None, str | None, bool]:
        """Extrae metadatos reales (artist/track) y subtítulos manuales json3 del video exacto."""
        ydl_opts = {
            "skip_download": True,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(track.url_permanente, download=False)
        except Exception:
            return (None, None, None, False)
        if not isinstance(info, dict):
            return (None, None, None, True)

        yt_artist = str(info.get("artist") or info.get("creator") or "").strip() or None
        yt_track = str(info.get("track") or "").strip() or None

        subtitles = info.get("subtitles") or {}
        if not isinstance(subtitles, dict) or not subtitles:
            return (yt_artist, yt_track, None, True)

        excluded_langs = {"live_chat", "rechat"}
        preferred_langs = [
            lang
            for lang in subtitles
            if lang.startswith(("es", "en")) and lang not in excluded_langs
        ]
        other_langs = [
            lang
            for lang in subtitles
            if lang not in preferred_langs and lang not in excluded_langs
        ]
        ordered_langs = preferred_langs + other_langs

        json3_url: str | None = None
        for lang in ordered_langs:
            formats = subtitles.get(lang) or []
            for fmt in formats:
                if isinstance(fmt, dict) and fmt.get("ext") == "json3" and fmt.get("url"):
                    json3_url = str(fmt["url"])
                    break
            if json3_url:
                break

        if not json3_url:
            return (yt_artist, yt_track, None, True)

        try:
            data = self._http_get_json(json3_url, timeout=5.0)
        except Exception:
            return (yt_artist, yt_track, None, True)
        if not isinstance(data, dict):
            return (yt_artist, yt_track, None, True)

        lrc_lines: list[str] = []
        for ev in data.get("events") or []:
            if not isinstance(ev, dict):
                continue
            t_start_ms = ev.get("tStartMs")
            segs = ev.get("segs")
            if t_start_ms is None or not isinstance(segs, list):
                continue
            base_sec = float(t_start_ms) / 1000.0
            word_chunks: list[str] = []
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                word_txt = _clean_lyric_text(str(seg.get("utf8") or ""))
                if not word_txt:
                    continue
                offset_ms = float(seg.get("tOffsetMs") or 0.0)
                w_sec = base_sec + offset_ms / 1000.0
                word_chunks.append(f"<{_format_lrc_ts(w_sec)}>{word_txt}")
            if word_chunks:
                lrc_lines.append(f"[{_format_lrc_ts(base_sec)}] {' '.join(word_chunks)}")

        yt_lrc = "\n".join(lrc_lines) if len(lrc_lines) >= 3 else None
        return (yt_artist, yt_track, yt_lrc, True)

    def fetch_lyrics(
        self,
        track: Track,
        duration_hint: float = 0.0,
        force_refresh: bool = False,
    ) -> LyricsDocument:
        """Busca letras verificadas: RAM -> LRCLIB estricto -> YouTube metadata/json3 -> Texto."""
        if force_refresh:
            self.invalidate(track.youtube_id)
        else:
            cached = self.get_cached(track.youtube_id)
            if cached is not None:
                return cached

        dur = duration_hint if duration_hint > 0 else float(track.duracion or 0)
        synced_lrc, plain_txt, lrclib_ok, synced_diff = self._search_lrclib(track, dur)

        if synced_lrc and (dur <= 0 or synced_diff < 0.0 or synced_diff <= 6.0):
            tagged = tag_verified_lyrics(synced_lrc)
            doc = parse_lyrics_payload(track.youtube_id, tagged, dur, source="LRCLIB")
            self.put_cached(doc)
            return doc

        yt_artist, yt_track, yt_lrc, yt_ok = self._inspect_youtube_video(track)
        if yt_artist:
            channel_artists = tuple(_extract_artists(track.canal))
            if _artist_similarity(channel_artists, yt_artist) < 0.78:
                s2, p2, ok2, d2 = self._search_lrclib(
                    track, dur, extra_artist=yt_artist, extra_track=yt_track
                )
                lrclib_ok = lrclib_ok or ok2
                if s2 and (
                    not synced_lrc
                    or (d2 >= 0.0 and (synced_diff < 0.0 or d2 < synced_diff))
                ):
                    synced_lrc = s2
                    synced_diff = d2
                if p2 and not plain_txt:
                    plain_txt = p2

        if yt_lrc and (not synced_lrc or (synced_diff > 6.0)):
            tagged = tag_verified_lyrics(yt_lrc)
            doc = parse_lyrics_payload(track.youtube_id, tagged, dur, source="YouTube")
            self.put_cached(doc)
            return doc

        if synced_lrc:
            tagged = tag_verified_lyrics(synced_lrc)
            doc = parse_lyrics_payload(track.youtube_id, tagged, dur, source="LRCLIB")
            self.put_cached(doc)
            return doc

        if yt_lrc:
            tagged = tag_verified_lyrics(yt_lrc)
            doc = parse_lyrics_payload(track.youtube_id, tagged, dur, source="YouTube")
            self.put_cached(doc)
            return doc

        if plain_txt:
            tagged = tag_verified_lyrics(plain_txt)
            doc = parse_lyrics_payload(track.youtube_id, tagged, dur, source="Texto")
            self.put_cached(doc)
            return doc

        verified_net = lrclib_ok or yt_ok
        empty = LyricsDocument(
            youtube_id=track.youtube_id,
            synced=False,
            source="Sin letra",
            lines=[],
            raw_text="",
            network_verified=verified_net,
        )
        if verified_net:
            self.put_cached(empty)
        return empty


# =========================================================================
# Renderizador Compartido (Pestaña [k] Letra + Visualizador Modo Karaoke)
# =========================================================================


def _wrap_lyric_words(words: list[LyricWord], max_width: int) -> list[list[LyricWord]]:
    if not words:
        return []
    rows: list[list[LyricWord]] = []
    current: list[LyricWord] = []
    cur_len = 0
    for w in words:
        add_len = len(w.text) + (1 if current else 0)
        if current and cur_len + add_len > max_width:
            rows.append(current)
            current = [w]
            cur_len = len(w.text)
        else:
            current.append(w)
            cur_len += add_len
    if current:
        rows.append(current)
    return rows


def _wrap_plain_text(text: str, max_width: int) -> list[str]:
    tokens = text.split()
    if not tokens:
        return [""]
    rows: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for tok in tokens:
        add_len = len(tok) + (1 if cur else 0)
        if cur and cur_len + add_len > max_width:
            rows.append(" ".join(cur))
            cur = [tok]
            cur_len = len(tok)
        else:
            cur.append(tok)
            cur_len += add_len
    if cur:
        rows.append(" ".join(cur))
    return rows


def _center_text_line(content: Text, width: int) -> Text:
    pad = max(0, (width - len(content.plain)) // 2)
    out = Text(" " * pad)
    out.append_text(content)
    return out


def _resolve_karaoke_palette(
    color_mode_name: str,
    solid_hex: str,
    now_t: float,
) -> tuple[str, str, str, str]:
    """Retorna `(sung_style, active_word_style, upcoming_in_line_style, marker_style)`.

    Todo el verso activo utiliza negritas (`bold`) para destacarse visualmente del resto.
    """
    mode = color_mode_name.lower()
    if mode == "solido":
        return (
            f"bold {solid_hex}",
            f"bold #11111b on {solid_hex}",
            "bold #9399b2",
            f"bold {solid_hex}",
        )
    if mode == "rgb":
        r1, g1, b1 = colorsys.hsv_to_rgb((now_t * 0.14) % 1.0, 0.72, 1.0)
        r2, g2, b2 = colorsys.hsv_to_rgb((now_t * 0.14 + 0.18) % 1.0, 0.85, 1.0)
        c1 = f"#{int(r1 * 255):02x}{int(g1 * 255):02x}{int(b1 * 255):02x}"
        c2 = f"#{int(r2 * 255):02x}{int(g2 * 255):02x}{int(b2 * 255):02x}"
        return (
            f"bold {c1}",
            f"bold #11111b on {c2}",
            "bold #9399b2",
            f"bold {c2}",
        )
    # Por defecto (Obsidian & Lavender / Frecuencias): Apple Music Bold + Pastilla Lavanda
    return (
        "bold #ffffff",
        "bold #11111b on #cba6f7",
        "bold #9399b2",
        "bold #cba6f7",
    )


def compute_karaoke_frame_key(
    width: int,
    height: int,
    track: Track | None,
    doc: LyricsDocument | None,
    loading: bool,
    time_pos: float,
    color_mode_name: str,
    solid_hex: str,
    show_header: bool,
) -> tuple[object, ...]:
    """Clave ligera para evitar redibujos redundantes cuando ninguna palabra cambió."""
    track_id = track.youtube_id if track else None
    if track is not None and doc is not None and doc.youtube_id != track.youtube_id:
        doc = None
        loading = True
    if doc is None or not doc.lines or loading or track is None:
        return (width, height, track_id, loading, None, -1, -1, color_mode_name, solid_hex, show_header)

    active_idx = find_active_line_index(doc, time_pos)
    word_state = -1
    if active_idx >= 0 and doc.synced:
        cur_line = doc.lines[active_idx]
        word_state = sum(1 for w in cur_line.words if time_pos >= w.start_sec) * 2 + sum(
            1 for w in cur_line.words if time_pos >= w.end_sec
        )
        # Incluir progreso discreto de la barra del verso en ventanas grandes
        if height >= 26 and cur_line.end_sec > cur_line.start_sec:
            span = max(0.2, cur_line.end_sec - cur_line.start_sec)
            prog_bucket = int(min(18, max(0, round(((time_pos - cur_line.start_sec) / span) * 18))))
            word_state = word_state * 32 + prog_bucket

    return (
        width,
        height,
        track_id,
        loading,
        id(doc),
        active_idx,
        word_state,
        color_mode_name,
        solid_hex,
        show_header,
    )


def render_karaoke_view(
    width: int,
    height: int,
    track: Track | None,
    doc: LyricsDocument | None,
    loading: bool,
    time_pos: float,
    color_mode_name: str = "frecuencias",
    solid_hex: str = "#cba6f7",
    now_t: float = 0.0,
    show_header: bool = False,
) -> Text:
    """Renderiza letras responsivas con verso activo en negritas + pastilla palabra por palabra."""
    if width < 10 or height < 3:
        return Text("")

    def _centered_status(message: str, style: str = "#a6adc8") -> Text:
        out = Text()
        top_pad = max(0, (height - 1) // 2)
        if top_pad:
            out.append("\n" * top_pad)
        clipped = message if len(message) <= width - 2 else message[: max(4, width - 5)] + "..."
        pad_l = max(0, (width - len(clipped)) // 2)
        out.append(" " * pad_l)
        out.append(clipped, style=style)
        return out

    if track is None:
        return _centered_status(
            ":: Reproduce una cancion para ver su letra en vivo ::",
            style="#6c7086",
        )
    if doc is not None and doc.youtube_id != track.youtube_id:
        doc = None
        loading = True
    if loading:
        return _centered_status(
            f":: [..] Sincronizando letra: {track.titulo[:42]} ::",
            style="bold #89dceb",
        )
    if doc is None or not doc.lines:
        return _centered_status(
            f":: Sin letra disponible para '{track.titulo[:40]}' ::",
            style="#6c7086",
        )

    sung_style, active_word_style, upcoming_in_line_style, marker_style = _resolve_karaoke_palette(
        color_mode_name, solid_hex, now_t
    )
    max_w = max(22, min(96, int(width * 0.78)))

    header_lines: list[Text] = []
    if show_header and height >= 20:
        title_part = track.titulo[: max(12, max_w // 2)]
        artist_part = track.canal[: max(10, max_w // 3)]
        hdr = Text()
        hdr.append(title_part, style="bold #cba6f7")
        hdr.append("  |  ", style="#45475a")
        hdr.append(artist_part, style="#a6adc8")
        header_lines.append(_center_text_line(hdr, width))
        rule_w = min(max_w, max(20, len(hdr.plain) + 6))
        header_lines.append(_center_text_line(Text("─" * rule_w, style="#313244"), width))
        header_lines.append(Text(""))

    body_h = max(3, height - len(header_lines))
    airy = body_h >= 22
    framed = body_h >= 24 and width >= 46
    neighbor_limit = max(6, body_h // 2 + 2)
    active_idx = find_active_line_index(doc, time_pos)

    before_rows: list[Text] = []
    active_rows: list[Text] = []
    after_rows: list[Text] = []

    if active_idx == -1:
        intro_line = Text()
        intro_line.append(">>  ", style=marker_style)
        intro_line.append(" ~ ~ ~ ", style=active_word_style)
        intro_line.append("  <<", style=marker_style)
        active_rows.append(_center_text_line(intro_line, width))
        start_after = 0
    else:
        # Contexto superior con gradiente tipográfico por distancia
        prev_start = max(0, active_idx - neighbor_limit)
        for idx in range(prev_start, active_idx):
            dist = active_idx - idx
            if dist == 1:
                dim_style = "#7f849c"
            elif dist == 2:
                dim_style = "#6c7086"
            elif dist <= 4:
                dim_style = "#585b70"
            else:
                dim_style = "italic #45475a"
            for seg in _wrap_plain_text(doc.lines[idx].text, max_w):
                before_rows.append(_center_text_line(Text(seg, style=dim_style), width))
            if airy and idx < active_idx - 1:
                before_rows.append(Text(""))

        # Verso activo en negritas completas + pastilla resaltada palabra por palabra
        cur_line = doc.lines[active_idx]
        if framed:
            frame_w = min(max_w, max(26, len(cur_line.text) + 10))
            active_rows.append(_center_text_line(Text("─" * frame_w, style="#313244"), width))

        if doc.synced and cur_line.words:
            wrapped_word_rows = _wrap_lyric_words(cur_line.words, max_w - 8)
            for row_i, w_row in enumerate(wrapped_word_rows):
                line_txt = Text()
                if row_i == 0:
                    line_txt.append(">>  ", style=marker_style)
                for w_i, word in enumerate(w_row):
                    if w_i > 0:
                        line_txt.append(" ")
                    if time_pos >= word.end_sec:
                        w_style = sung_style
                    elif time_pos >= word.start_sec:
                        w_style = active_word_style
                    else:
                        w_style = upcoming_in_line_style
                    line_txt.append(word.text, style=w_style)
                if row_i == len(wrapped_word_rows) - 1:
                    line_txt.append("  <<", style=marker_style)
                active_rows.append(_center_text_line(line_txt, width))
        else:
            wrapped_plain = _wrap_plain_text(cur_line.text, max_w - 8)
            for row_i, seg in enumerate(wrapped_plain):
                line_txt = Text()
                if row_i == 0:
                    line_txt.append(">>  ", style=marker_style)
                line_txt.append(seg, style=sung_style)
                if row_i == len(wrapped_plain) - 1:
                    line_txt.append("  <<", style=marker_style)
                active_rows.append(_center_text_line(line_txt, width))

        if framed:
            if body_h >= 26 and doc.synced and cur_line.end_sec > cur_line.start_sec:
                bar_w = min(36, max(18, len(cur_line.text) // 2))
                ratio = max(
                    0.0,
                    min(1.0, (time_pos - cur_line.start_sec) / max(0.2, cur_line.end_sec - cur_line.start_sec)),
                )
                filled = int(round(ratio * bar_w))
                p_txt = Text()
                if filled > 0:
                    p_txt.append("━" * filled, style=marker_style)
                if filled < bar_w:
                    p_txt.append("─" * (bar_w - filled), style="#313244")
                active_rows.append(_center_text_line(p_txt, width))
            else:
                frame_w = min(max_w, max(26, len(cur_line.text) + 10))
                active_rows.append(_center_text_line(Text("─" * frame_w, style="#313244"), width))

        start_after = active_idx + 1

    # Contexto inferior dinámico llenando el espacio disponible con degradado elegante
    after_end = min(len(doc.lines), start_after + neighbor_limit)
    for idx in range(start_after, after_end):
        dist = idx - max(0, active_idx)
        if dist <= 1:
            dim_style = "#cdd6f4"
        elif dist == 2:
            dim_style = "#6c7086"
        elif dist <= 4:
            dim_style = "#585b70"
        else:
            dim_style = "italic #45475a"
        for seg in _wrap_plain_text(doc.lines[idx].text, max_w):
            after_rows.append(_center_text_line(Text(seg, style=dim_style), width))
        if airy and idx < after_end - 1:
            after_rows.append(Text(""))

    # Quitar líneas vacías sobrantes en los bordes de before/after
    while before_rows and not before_rows[0].plain:
        before_rows.pop(0)
    while after_rows and not after_rows[-1].plain:
        after_rows.pop()

    active_h = len(active_rows)
    pad_around = 2 if airy else 1
    center_top = max(0, (body_h - active_h) // 2)
    space_above = max(0, center_top - pad_around)
    space_below = max(0, body_h - center_top - active_h - pad_around)

    vis_before = before_rows[-space_above:] if space_above > 0 else []
    vis_after = after_rows[:space_below] if space_below > 0 else []

    top_blank = max(0, center_top - len(vis_before) - (pad_around if vis_before else 0))

    final_lines: list[Text] = list(header_lines)
    final_lines.extend(Text("") for _ in range(top_blank))
    final_lines.extend(vis_before)
    if vis_before:
        final_lines.extend(Text("") for _ in range(pad_around))
    final_lines.extend(active_rows)
    if vis_after:
        final_lines.extend(Text("") for _ in range(pad_around))
        final_lines.extend(vis_after)

    out = Text()
    limit = min(len(final_lines), height)
    for i in range(limit):
        out.append_text(final_lines[i])
        if i < limit - 1:
            out.append("\n")
    return out


class LyricsViewWidget(Static):
    """Widget reactivo para la pestaña [k] Letra con salto de verso y caché de frames."""

    can_focus = True

    BINDINGS = [
        Binding("up", "prev_verse", "Verso anterior", show=False),
        Binding("down", "next_verse", "Verso siguiente", show=False),
    ]

    def __init__(
        self,
        playback_state_fn: Callable[[], tuple[Track | None, float, float, bool]],
        lyrics_state_fn: Callable[[], tuple[LyricsDocument | None, bool]],
        on_seek_seconds: Callable[[float], None] | None = None,
        id: str | None = None,
    ) -> None:
        super().__init__(id=id, markup=False)
        self._playback_state_fn = playback_state_fn
        self._lyrics_state_fn = lyrics_state_fn
        self._on_seek_seconds = on_seek_seconds
        self._timer: Timer | None = None
        self._active: bool = False
        self._last_frame_key: tuple[object, ...] | None = None

    def on_mount(self) -> None:
        self._timer = self.set_interval(1.0 / 20.0, self._tick_frame, pause=True)

    def on_resize(self) -> None:
        self._last_frame_key = None
        if self._active:
            self._tick_frame()

    def set_active(self, active: bool) -> None:
        if self._active == active:
            return
        self._active = active
        self._last_frame_key = None
        if active:
            if self._timer is not None:
                self._timer.resume()
            self._tick_frame()
        else:
            if self._timer is not None:
                self._timer.pause()

    def _jump_verse(self, delta: int) -> None:
        if self._on_seek_seconds is None:
            return
        track, time_pos, _, _ = self._playback_state_fn()
        doc, loading = self._lyrics_state_fn()
        if track is None or loading or doc is None or not doc.lines:
            return
        cur_idx = find_active_line_index(doc, time_pos)
        target_idx = max(0, min(len(doc.lines) - 1, cur_idx + delta))
        self._on_seek_seconds(doc.lines[target_idx].start_sec)
        self._last_frame_key = None
        self._tick_frame()

    def action_prev_verse(self) -> None:
        self._jump_verse(-1)

    def action_next_verse(self) -> None:
        self._jump_verse(1)

    def _tick_frame(self) -> None:
        if not self._active:
            return
        w = self.size.width
        h = self.size.height
        if w < 10 or h < 3:
            return
        track, time_pos, _, _ = self._playback_state_fn()
        doc, loading = self._lyrics_state_fn()
        frame_key = compute_karaoke_frame_key(
            w, h, track, doc, loading, time_pos, "frecuencias", "#cba6f7", True
        )
        if frame_key == self._last_frame_key:
            return
        self._last_frame_key = frame_key
        canvas = render_karaoke_view(
            width=w,
            height=h,
            track=track,
            doc=doc,
            loading=loading,
            time_pos=time_pos,
            color_mode_name="frecuencias",
            now_t=time.monotonic(),
            show_header=True,
        )
        self.update(canvas)
