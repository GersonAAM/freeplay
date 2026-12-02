from __future__ import annotations

import difflib
import functools
import re
import shutil
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlparse

import yt_dlp

from database import Track

OFFLINE_STORAGE_DIR = Path.home() / ".local/share/termusic/offline"
MAX_STREAM_CACHE = 24
_HAS_FFMPEG: bool | None = None


def _has_ffmpeg() -> bool:
    global _HAS_FFMPEG
    if _HAS_FFMPEG is None:
        _HAS_FFMPEG = shutil.which("ffmpeg") is not None
    return _HAS_FFMPEG

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,}$")
YOUTUBE_HOST_RE = re.compile(
    r"^(?:https?://)?(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/",
    re.IGNORECASE,
)

YOUTUBE_VALID_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}

# Expresiones regulares para limpieza de títulos en el filtro Anti-Clones
_BRACKETS_RE = re.compile(r"(\([^)]*\)|\[[^\]]*\]|\{[^}]*\}|\u3010[^\u3011]*\u3011|«[^»]*»)")
_NOISE_TAGS_RE = re.compile(
    r"\b("
    r"official\s+music\s+video|official\s+lyric\s+video|official\s+video|"
    r"video\s+oficial|music\s+video|visual\s+video|visualizer|"
    r"official\s+audio|audio\s+oficial|lyric\s+video|lyrics|lyric|"
    r"letra\s+completa|con\s+letra|letra|audio|"
    r"live\s+session|sessions|session|en\s+vivo|unplugged|acustico|acoustic|"
    r"videoclip|oficial|remastered|remaster|old\s+version|new\s+version|version|"
    r"hd|4k|8k|hq|1080p|720p|mv"
    r")\b",
    re.IGNORECASE,
)
_CHANNEL_NOISE_RE = re.compile(
    r"\b(topic|vevo|official|oficial|music|records)\b",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")


def _strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


@functools.lru_cache(maxsize=512)
def limpiar_titulo(titulo: str) -> str:
    """Normaliza un título eliminando paréntesis, corchetes, acentos y tags de ruido."""
    lowered = _strip_accents(titulo.lower())
    without_brackets = _BRACKETS_RE.sub(" ", lowered)
    without_tags = _NOISE_TAGS_RE.sub(" ", without_brackets)
    alnum_only = _NON_ALNUM_RE.sub(" ", without_tags)
    cleaned = _MULTI_SPACE_RE.sub(" ", alnum_only).strip()
    return cleaned or _MULTI_SPACE_RE.sub(" ", _NON_ALNUM_RE.sub(" ", lowered)).strip()


@functools.lru_cache(maxsize=512)
def _limpiar_canal(canal: str) -> str:
    lowered = _strip_accents(canal.lower())
    no_noise = _CHANNEL_NOISE_RE.sub(" ", lowered)
    alnum = _NON_ALNUM_RE.sub(" ", no_noise)
    return _MULTI_SPACE_RE.sub(" ", alnum).strip()


@functools.lru_cache(maxsize=512)
def _split_artist_song(raw_title: str) -> tuple[str, str] | None:
    """Si el título tiene estructura 'Artista - Canción', retorna ambas partes limpias."""
    no_brackets = _BRACKETS_RE.sub(" ", raw_title)
    for sep in (" - ", " – ", " — ", " | "):
        if sep in no_brackets:
            left, right = no_brackets.split(sep, 1)
            c_left = limpiar_titulo(left)
            c_right = limpiar_titulo(right)
            if c_left and c_right:
                return c_left, c_right
    return None


@functools.lru_cache(maxsize=512)
def _sorted_tokens(clean_text: str) -> str:
    return " ".join(sorted(clean_text.split()))


def calcular_similitud_pistas(a: Track, b: Track) -> float:
    """Calcula la similitud [0.0 - 1.0] entre dos pistas usando difflib.SequenceMatcher."""
    if a.youtube_id == b.youtube_id:
        return 1.0

    clean_a = limpiar_titulo(a.titulo)
    clean_b = limpiar_titulo(b.titulo)
    if not clean_a or not clean_b:
        return 0.0
    if clean_a == clean_b:
        return 1.0

    split_a = _split_artist_song(a.titulo)
    split_b = _split_artist_song(b.titulo)

    if split_a and split_b:
        p1_a, p2_a = split_a
        p1_b, p2_b = split_b
        same_artist = difflib.SequenceMatcher(None, p1_a, p1_b).ratio()
        swapped_artist = min(
            difflib.SequenceMatcher(None, p1_a, p2_b).ratio(),
            difflib.SequenceMatcher(None, p2_a, p1_b).ratio(),
        )
        if swapped_artist > 0.78:
            return swapped_artist
        if same_artist > 0.80:
            return difflib.SequenceMatcher(None, p2_a, p2_b).ratio()

    chan_a = _limpiar_canal(a.canal)
    chan_b = _limpiar_canal(b.canal)
    if split_a and not split_b and chan_b:
        p1_a, p2_a = split_a
        if difflib.SequenceMatcher(None, p1_a, chan_b).ratio() > 0.75 or p1_a in chan_b:
            return difflib.SequenceMatcher(None, p2_a, clean_b).ratio()
    if split_b and not split_a and chan_a:
        p1_b, p2_b = split_b
        if difflib.SequenceMatcher(None, p1_b, chan_a).ratio() > 0.75 or p1_b in chan_a:
            return difflib.SequenceMatcher(None, clean_a, p2_b).ratio()

    direct_ratio = difflib.SequenceMatcher(None, clean_a, clean_b).ratio()
    sorted_ratio = difflib.SequenceMatcher(
        None, _sorted_tokens(clean_a), _sorted_tokens(clean_b)
    ).ratio()
    return max(direct_ratio, sorted_ratio)


def es_pista_clon(
    candidata: Track,
    referencias: Iterable[Track],
    umbral: float = 0.72,
) -> bool:
    """Retorna True si la pista candidata supera el umbral de similitud con alguna referencia."""
    for ref in referencias:
        if calcular_similitud_pistas(candidata, ref) > umbral:
            return True
    return False


@dataclass(frozen=True, slots=True)
class NormalizedTarget:
    kind: Literal["video", "playlist"]
    resource_id: str
    canonical_url: str


@dataclass(frozen=True, slots=True)
class ResolvedStream:
    youtube_id: str
    stream_url: str
    http_headers: dict[str, str]
    duration: int
    expires_at: float

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


def canonical_video_url(video_id: str) -> str:
    if not VIDEO_ID_RE.match(video_id):
        raise ValueError(f"ID de video de YouTube invalido: {video_id!r}")
    return f"https://www.youtube.com/watch?v={video_id}"


def canonical_playlist_url(playlist_id: str) -> str:
    if not PLAYLIST_ID_RE.match(playlist_id):
        raise ValueError(f"ID de playlist de YouTube invalido: {playlist_id!r}")
    return f"https://www.youtube.com/playlist?list={playlist_id}"


def is_youtube_url(text: str) -> bool:
    candidate = text.strip()
    if not candidate:
        return False
    if "googlevideo.com" in candidate.lower():
        return True
    return bool(YOUTUBE_HOST_RE.match(candidate))


def normalize_youtube_url(raw_url: str) -> NormalizedTarget:
    """Convierte cualquier variante de URL de YouTube a su URL canónica permanente."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("La URL proporcionada esta vacia.")

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", cleaned):
        cleaned = f"https://{cleaned}"

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()

    if "googlevideo.com" in host:
        raise ValueError(
            "Las URLs temporales de stream (googlevideo.com) no se pueden guardar ni normalizar."
        )

    if host not in YOUTUBE_VALID_HOSTS:
        raise ValueError(f"Dominio no soportado: {host or raw_url}")

    query = parse_qs(parsed.query)
    path_parts = [p for p in parsed.path.split("/") if p]

    if host in {"youtu.be", "www.youtu.be"}:
        if not path_parts:
            raise ValueError("Enlace corto youtu.be sin identificador de video.")
        vid = path_parts[0]
        return NormalizedTarget(
            kind="video",
            resource_id=vid,
            canonical_url=canonical_video_url(vid),
        )

    if path_parts and path_parts[0] == "playlist":
        list_ids = query.get("list", [])
        if not list_ids:
            raise ValueError("Enlace de playlist sin parametro 'list'.")
        pid = list_ids[0]
        return NormalizedTarget(
            kind="playlist",
            resource_id=pid,
            canonical_url=canonical_playlist_url(pid),
        )

    if len(path_parts) >= 2 and path_parts[0] in {"shorts", "live", "embed", "v"}:
        vid = path_parts[1]
        return NormalizedTarget(
            kind="video",
            resource_id=vid,
            canonical_url=canonical_video_url(vid),
        )

    video_ids = query.get("v", [])
    list_ids = query.get("list", [])

    if video_ids:
        vid = video_ids[0]
        return NormalizedTarget(
            kind="video",
            resource_id=vid,
            canonical_url=canonical_video_url(vid),
        )

    if list_ids:
        pid = list_ids[0]
        return NormalizedTarget(
            kind="playlist",
            resource_id=pid,
            canonical_url=canonical_playlist_url(pid),
        )

    raise ValueError(f"No se encontro un ID de video o playlist valido en: {raw_url}")


def _parse_stream_expiry(stream_url: str, fallback_ttl: int = 1500) -> float:
    """Extrae el timestamp de caducidad de la URL temporal dejando margen de seguridad."""
    try:
        qs = parse_qs(urlparse(stream_url).query)
        if "expire" in qs and qs["expire"]:
            exp = float(qs["expire"][0])
            return max(time.time() + 30.0, exp - 90.0)
    except (ValueError, IndexError):
        pass
    return time.time() + fallback_ttl


class YouTubeService:
    """Servicio de búsqueda, radio inteligente, descarga offline y resolución JIT."""

    def __init__(self, offline_dir: Path = OFFLINE_STORAGE_DIR) -> None:
        self.offline_dir = Path(offline_dir)
        self._cache: OrderedDict[str, ResolvedStream] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._inflight_locks: dict[str, threading.Lock] = {}

    def _get_track_lock(self, youtube_id: str) -> threading.Lock:
        with self._cache_lock:
            lock = self._inflight_locks.get(youtube_id)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[youtube_id] = lock
            return lock

    def _prune_expired_cache_unlocked(self) -> None:
        """Elimina streams caducados, acota tamaño LRU y limpia locks inactivos."""
        expired_ids = [vid for vid, item in self._cache.items() if item.is_expired]
        for vid in expired_ids:
            self._cache.pop(vid, None)
        while len(self._cache) > MAX_STREAM_CACHE:
            self._cache.popitem(last=False)
        stale_locks = [
            vid
            for vid, lock in self._inflight_locks.items()
            if vid not in self._cache and not lock.locked()
        ]
        for vid in stale_locks:
            self._inflight_locks.pop(vid, None)

    @staticmethod
    def _entry_to_track(entry: dict) -> Track | None:
        if not entry:
            return None
        vid = entry.get("id") or ""
        if not VIDEO_ID_RE.match(vid):
            url_candidate = entry.get("url") or entry.get("webpage_url") or ""
            if url_candidate and is_youtube_url(url_candidate):
                try:
                    norm = normalize_youtube_url(url_candidate)
                    if norm.kind == "video":
                        vid = norm.resource_id
                except ValueError:
                    return None
        if not VIDEO_ID_RE.match(vid):
            return None

        title = (entry.get("title") or "").strip()
        if title in {"[Private video]", "[Deleted video]", ""}:
            return None

        channel = (
            entry.get("channel")
            or entry.get("uploader")
            or entry.get("artist")
            or "Desconocido"
        ).strip()
        duration = int(entry.get("duration") or 0)

        return Track(
            youtube_id=vid,
            titulo=title,
            canal=channel,
            duracion=max(0, duration),
            url_permanente=canonical_video_url(vid),
        )

    def search_or_extract(
        self, query_or_url: str, max_results: int = 10
    ) -> tuple[str, list[Track]]:
        """Acepta texto de búsqueda o cualquier URL de YouTube (video o playlist)."""
        raw = query_or_url.strip()
        if not raw:
            return ("Vacio", [])

        flat_opts = {
            "extract_flat": True,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "ignoreerrors": True,
        }

        if is_youtube_url(raw):
            target = normalize_youtube_url(raw)
            if target.kind == "playlist":
                with yt_dlp.YoutubeDL(flat_opts) as ydl:
                    info = ydl.extract_info(target.canonical_url, download=False)
                if not info:
                    raise RuntimeError("No se pudo extraer informacion de la playlist.")
                playlist_title = info.get("title") or f"Playlist {target.resource_id}"
                entries = info.get("entries") or []
                tracks = [
                    t for entry in entries if (t := self._entry_to_track(entry)) is not None
                ]
                return (f"Playlist YT: {playlist_title}", tracks)

            single_opts = {**flat_opts, "noplaylist": True}
            with yt_dlp.YoutubeDL(single_opts) as ydl:
                info = ydl.extract_info(target.canonical_url, download=False)
            if not info:
                raise RuntimeError("No se pudo obtener la informacion del enlace.")
            info["id"] = target.resource_id
            track = self._entry_to_track(info)
            if track is None:
                raise RuntimeError("El video es privado, fue eliminado o no esta disponible.")
            return ("Enlace directo de YouTube", [track])

        search_target = f"ytsearch{max_results}:{raw}"
        with yt_dlp.YoutubeDL(flat_opts) as ydl:
            info = ydl.extract_info(search_target, download=False)
        if not info:
            return (f"Busqueda: {raw}", [])
        entries = info.get("entries") or []
        tracks = [t for entry in entries if (t := self._entry_to_track(entry)) is not None]
        return (f"YouTube: '{raw}'", tracks)

    def obtener_recomendaciones(
        self,
        video_id: str,
        pista_actual: Track | None = None,
        historial_reciente: list[Track] | None = None,
        cola_actual: list[Track] | None = None,
        max_extract: int = 25,
        similarity_threshold: float = 0.72,
    ) -> list[Track]:
        """Consulta el Mix de YouTube (RD{ID}) y filtra clones con SequenceMatcher (> 0.72)."""
        if not VIDEO_ID_RE.match(video_id):
            return []

        mix_url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
        mix_opts = {
            "extract_flat": True,
            "noplaylist": False,
            "playlistend": max_extract,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "ignoreerrors": True,
        }

        raw_entries: list[dict] = []
        with yt_dlp.YoutubeDL(mix_opts) as ydl:
            info = ydl.extract_info(mix_url, download=False)
            if info and info.get("entries"):
                raw_entries = list(info["entries"])

        if not raw_entries and pista_actual is not None:
            seed_query = limpiar_titulo(f"{pista_actual.canal} mix")
            if seed_query:
                fallback_opts = {
                    "extract_flat": True,
                    "quiet": True,
                    "no_warnings": True,
                    "skip_download": True,
                    "ignoreerrors": True,
                }
                with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                    fb_info = ydl.extract_info(f"ytsearch15:{seed_query}", download=False)
                    if fb_info and fb_info.get("entries"):
                        raw_entries = list(fb_info["entries"])

        referencias: list[Track] = []
        seen_ids: set[str] = {video_id}

        if pista_actual is not None:
            referencias.append(pista_actual)
            seen_ids.add(pista_actual.youtube_id)

        if historial_reciente:
            for item in historial_reciente[-15:]:
                referencias.append(item)
                seen_ids.add(item.youtube_id)

        if cola_actual:
            for item in cola_actual:
                referencias.append(item)
                seen_ids.add(item.youtube_id)

        recomendadas: list[Track] = []
        for entry in raw_entries:
            candidata = self._entry_to_track(entry)
            if candidata is None:
                continue
            if candidata.youtube_id in seen_ids:
                continue
            if candidata.duracion > 1080:
                continue
            if es_pista_clon(candidata, referencias, umbral=similarity_threshold):
                continue

            seen_ids.add(candidata.youtube_id)
            referencias.append(candidata)
            recomendadas.append(candidata)

        return recomendadas

    def find_existing_offline_file(self, youtube_id: str) -> Path | None:
        """Verifica si ya existe un archivo de audio local descargado para youtube_id."""
        if not self.offline_dir.is_dir():
            return None
        for ext in ("opus", "m4a", "ogg", "webm", "mp3"):
            candidate = self.offline_dir / f"{youtube_id}.{ext}"
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        return None

    def download_track_offline(self, track: Track) -> Path:
        """Descarga el mejor stream de audio en ~/.local/share/termusic/offline/ (.m4a u .opus)."""
        if track.ruta_local:
            existing = Path(track.ruta_local)
            if existing.is_file() and existing.stat().st_size > 0:
                return existing

        norm = normalize_youtube_url(track.url_permanente)
        vid = norm.resource_id
        self.offline_dir.mkdir(parents=True, exist_ok=True)

        already = self.find_existing_offline_file(vid)
        if already is not None:
            return already

        has_ffmpeg = _has_ffmpeg()
        ydl_opts: dict[str, object] = {
            "format": "bestaudio/best" if has_ffmpeg else "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": str(self.offline_dir / f"{vid}.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        if has_ffmpeg:
            # Extrae sin pérdida a .opus (desde webm/opus) o .m4a (desde mp4/aac)
            ydl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "best",
                }
            ]

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(norm.canonical_url, download=True)

        downloaded = self.find_existing_offline_file(vid)
        if downloaded is None:
            for item in self.offline_dir.glob(f"{vid}.*"):
                if item.suffix not in {".part", ".ytdl"} and item.is_file() and item.stat().st_size > 0:
                    downloaded = item
                    break

        if downloaded is None:
            raise RuntimeError(f"No se pudo guardar el archivo offline para '{track.titulo}'.")
        return downloaded

    def resolve_audio_stream(self, track: Track, force_refresh: bool = False) -> ResolvedStream:
        """Extrae la URL directa de solo audio Just-In-Time (o desde caché efímera en RAM)."""
        norm = normalize_youtube_url(track.url_permanente)
        vid = norm.resource_id

        track_lock = self._get_track_lock(vid)
        with track_lock:
            if not force_refresh:
                with self._cache_lock:
                    cached = self._cache.get(vid)
                    if cached and not cached.is_expired:
                        self._cache.move_to_end(vid)
                        return cached

            ydl_opts = {
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(norm.canonical_url, download=False)

            if not info or "url" not in info:
                raise RuntimeError(
                    f"No fue posible resolver el stream de audio para '{track.titulo}'."
                )

            stream_url = str(info["url"])
            raw_headers = info.get("http_headers") or {}
            headers = {str(k): str(v) for k, v in raw_headers.items()}
            duration = int(info.get("duration") or track.duracion or 0)

            resolved = ResolvedStream(
                youtube_id=vid,
                stream_url=stream_url,
                http_headers=headers,
                duration=max(0, duration),
                expires_at=_parse_stream_expiry(stream_url),
            )
            with self._cache_lock:
                self._cache[vid] = resolved
                self._cache.move_to_end(vid)
                self._prune_expired_cache_unlocked()
            return resolved

    def preload_stream(self, track: Track) -> ResolvedStream:
        """Precarga en segundo plano el stream de la siguiente pista en memoria."""
        return self.resolve_audio_stream(track, force_refresh=False)

    def has_valid_preload(self, youtube_id: str) -> bool:
        with self._cache_lock:
            cached = self._cache.get(youtube_id)
            return bool(cached and not cached.is_expired)
