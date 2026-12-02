from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

_XDG_DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
APP_DATA_DIR = _XDG_DATA_HOME / "freeplay"
DEFAULT_DB_PATH = APP_DATA_DIR / "musica.db"
_LEGACY_DB_PATH = Path(__file__).resolve().parent / "musica.db"
_SESSION_VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SONG_LIST_COLS = "id, youtube_id, titulo, canal, duracion, url_permanente, ruta_local, agregado_en"
_PLAYLIST_SONG_COLS = (
    "c.id, c.youtube_id, c.titulo, c.canal, c.duracion, c.url_permanente, c.ruta_local, c.agregado_en"
)


@dataclass(slots=True)
class Track:
    youtube_id: str
    titulo: str
    canal: str
    duracion: int
    url_permanente: str
    id: int | None = None
    agregado_en: str | None = None
    ruta_local: str | None = None
    letra_lrc: str | None = None
    _checked_local_path: str | None = field(default=None, init=False, repr=False, compare=False)
    _checked_local_ok: bool = field(default=False, init=False, repr=False, compare=False)

    @property
    def duracion_formateada(self) -> str:
        return format_seconds(self.duracion)

    @property
    def tiene_archivo_local(self) -> bool:
        path = self.ruta_local
        if not path:
            self._checked_local_path = None
            self._checked_local_ok = False
            return False
        if self._checked_local_path != path:
            self._checked_local_path = path
            self._checked_local_ok = Path(path).is_file()
        return self._checked_local_ok


@dataclass(slots=True)
class Playlist:
    id: int
    nombre: str
    creada_en: str
    total_canciones: int = 0
    offline: bool = False


def format_seconds(seconds: int | float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


class MusicDatabase:
    """Gestor de persistencia SQLite offline-first para canciones y playlists."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if (
            self.db_path == DEFAULT_DB_PATH
            and not self.db_path.exists()
            and _LEGACY_DB_PATH.is_file()
        ):
            shutil.copy2(_LEGACY_DB_PATH, self.db_path)
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS canciones (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    youtube_id TEXT NOT NULL UNIQUE,
                    titulo TEXT NOT NULL,
                    canal TEXT NOT NULL DEFAULT 'Desconocido',
                    duracion INTEGER NOT NULL DEFAULT 0,
                    url_permanente TEXT NOT NULL
                        CHECK (url_permanente NOT LIKE '%googlevideo.com%'),
                    ruta_local TEXT DEFAULT NULL,
                    letra_lrc TEXT DEFAULT NULL,
                    agregado_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    nombre TEXT NOT NULL UNIQUE,
                    offline INTEGER NOT NULL DEFAULT 0,
                    creada_en DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS playlist_canciones (
                    playlist_id INTEGER NOT NULL,
                    cancion_id INTEGER NOT NULL,
                    posicion INTEGER NOT NULL,
                    PRIMARY KEY (playlist_id, cancion_id),
                    FOREIGN KEY (playlist_id) REFERENCES playlists(id) ON DELETE CASCADE,
                    FOREIGN KEY (cancion_id) REFERENCES canciones(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_playlist_posicion
                    ON playlist_canciones(playlist_id, posicion);
                """
            )

            # Migraciones no destructivas para bases de datos existentes
            song_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(canciones);").fetchall()
            }
            if "ruta_local" not in song_cols:
                conn.execute(
                    "ALTER TABLE canciones ADD COLUMN ruta_local TEXT DEFAULT NULL;"
                )
            if "letra_lrc" not in song_cols:
                conn.execute(
                    "ALTER TABLE canciones ADD COLUMN letra_lrc TEXT DEFAULT NULL;"
                )

            pl_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(playlists);").fetchall()
            }
            if "offline" not in pl_cols:
                conn.execute(
                    "ALTER TABLE playlists ADD COLUMN offline INTEGER NOT NULL DEFAULT 0;"
                )

    @staticmethod
    def _validate_permanent_url(url: str) -> None:
        lowered = url.lower()
        if "googlevideo.com" in lowered:
            raise ValueError(
                "Prohibido guardar URLs temporales de stream (googlevideo.com) en SQLite."
            )
        if not lowered.startswith("https://www.youtube.com/watch?v="):
            raise ValueError(f"Se esperaba una URL canonica de YouTube, se recibio: {url}")

    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> Track:
        keys = row.keys()
        return Track(
            id=row["id"],
            youtube_id=row["youtube_id"],
            titulo=row["titulo"],
            canal=row["canal"],
            duracion=int(row["duracion"] or 0),
            url_permanente=row["url_permanente"],
            agregado_en=row["agregado_en"],
            ruta_local=row["ruta_local"] if "ruta_local" in keys else None,
            letra_lrc=row["letra_lrc"] if "letra_lrc" in keys else None,
        )

    # --- CRUD Canciones ---

    def upsert_song(self, track: Track) -> Track:
        """Inserta o actualiza una canción preservando ruta_local y letra_lrc."""
        self._validate_permanent_url(track.url_permanente)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO canciones (
                    youtube_id, titulo, canal, duracion, url_permanente, ruta_local, letra_lrc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(youtube_id) DO UPDATE SET
                    titulo = excluded.titulo,
                    canal = excluded.canal,
                    duracion = CASE
                        WHEN excluded.duracion > 0 THEN excluded.duracion
                        ELSE canciones.duracion
                    END,
                    url_permanente = excluded.url_permanente,
                    ruta_local = COALESCE(excluded.ruta_local, canciones.ruta_local),
                    letra_lrc = COALESCE(excluded.letra_lrc, canciones.letra_lrc);
                """,
                (
                    track.youtube_id,
                    track.titulo.strip() or "Sin titulo",
                    track.canal.strip() or "Desconocido",
                    max(0, int(track.duracion or 0)),
                    track.url_permanente,
                    track.ruta_local,
                    track.letra_lrc,
                ),
            )
            row = conn.execute(
                "SELECT * FROM canciones WHERE youtube_id = ?;",
                (track.youtube_id,),
            ).fetchone()
            return self._row_to_track(row)

    def get_song_by_youtube_id(self, youtube_id: str) -> Track | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM canciones WHERE youtube_id = ?;",
                (youtube_id,),
            ).fetchone()
        return self._row_to_track(row) if row is not None else None

    def get_song_lyrics(self, youtube_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT letra_lrc FROM canciones WHERE youtube_id = ?;",
                (youtube_id,),
            ).fetchone()
        if row is not None and row["letra_lrc"]:
            return str(row["letra_lrc"])
        return None

    def save_song_lyrics_if_exists(self, youtube_id: str, raw_lrc: str) -> None:
        if not raw_lrc.strip():
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE canciones SET letra_lrc = ? WHERE youtube_id = ?;",
                (raw_lrc, youtube_id),
            )

    def clear_song_lyrics(self, youtube_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE canciones SET letra_lrc = NULL WHERE youtube_id = ?;",
                (youtube_id,),
            )

    def set_song_local_path(self, youtube_id: str, ruta_local: str | None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE canciones SET ruta_local = ? WHERE youtube_id = ?;",
                (ruta_local, youtube_id),
            )

    def hydrate_local_paths(self, tracks: Iterable[Track]) -> None:
        """Completa ruta_local en lote con una sola consulta SQLite (evita N+1)."""
        pending = [t for t in tracks if not t.ruta_local]
        if not pending:
            return
        ids = list({t.youtube_id for t in pending})
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT youtube_id, ruta_local
                FROM canciones
                WHERE youtube_id IN ({placeholders})
                  AND ruta_local IS NOT NULL;
                """,
                ids,
            ).fetchall()
        local_map = {
            r["youtube_id"]: r["ruta_local"]
            for r in rows
            if r["ruta_local"] and Path(r["ruta_local"]).is_file()
        }
        if not local_map:
            return
        for track in pending:
            hit = local_map.get(track.youtube_id)
            if hit:
                track.ruta_local = hit

    @staticmethod
    def _sync_playlist_offline_flag(conn: sqlite3.Connection, playlist_id: int) -> None:
        rows = conn.execute(
            """
            SELECT c.ruta_local
            FROM playlist_canciones pc
            JOIN canciones c ON c.id = pc.cancion_id
            WHERE pc.playlist_id = ?;
            """,
            (playlist_id,),
        ).fetchall()
        is_offline = bool(rows) and all(
            bool(r["ruta_local"]) and Path(r["ruta_local"]).is_file() for r in rows
        )
        conn.execute(
            "UPDATE playlists SET offline = ? WHERE id = ?;",
            (1 if is_offline else 0, playlist_id),
        )

    def get_all_songs(self, search_query: str = "") -> list[Track]:
        query = search_query.strip()
        with self._connect() as conn:
            if query:
                pattern = f"%{query}%"
                rows = conn.execute(
                    f"""
                    SELECT {_SONG_LIST_COLS} FROM canciones
                    WHERE titulo LIKE ? COLLATE NOCASE
                       OR canal LIKE ? COLLATE NOCASE
                    ORDER BY agregado_en DESC, id DESC;
                    """,
                    (pattern, pattern),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_SONG_LIST_COLS} FROM canciones ORDER BY agregado_en DESC, id DESC;"
                ).fetchall()
        return [self._row_to_track(r) for r in rows]

    def delete_song(self, song_id: int) -> None:
        with self._connect() as conn:
            affected = [
                r["playlist_id"]
                for r in conn.execute(
                    "SELECT playlist_id FROM playlist_canciones WHERE cancion_id = ?;",
                    (song_id,),
                ).fetchall()
            ]
            conn.execute("DELETE FROM canciones WHERE id = ?;", (song_id,))
            for pl_id in affected:
                self._sync_playlist_offline_flag(conn, pl_id)

    # --- CRUD Playlists ---

    def create_playlist(self, nombre: str) -> Playlist:
        clean_name = nombre.strip()
        if not clean_name:
            raise ValueError("El nombre de la playlist no puede estar vacio.")
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO playlists (nombre) VALUES (?);",
                (clean_name,),
            )
            row = conn.execute(
                "SELECT id, nombre, offline, creada_en FROM playlists WHERE id = ?;",
                (cursor.lastrowid,),
            ).fetchone()
            return Playlist(
                id=row["id"],
                nombre=row["nombre"],
                creada_en=row["creada_en"],
                total_canciones=0,
                offline=bool(row["offline"]),
            )

    def get_playlist(self, playlist_id: int) -> Playlist | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT p.id, p.nombre, p.offline, p.creada_en,
                       COUNT(pc.cancion_id) AS total_canciones
                FROM playlists p
                LEFT JOIN playlist_canciones pc ON pc.playlist_id = p.id
                WHERE p.id = ?
                GROUP BY p.id;
                """,
                (playlist_id,),
            ).fetchone()
        if row is None:
            return None
        return Playlist(
            id=row["id"],
            nombre=row["nombre"],
            creada_en=row["creada_en"],
            total_canciones=row["total_canciones"],
            offline=bool(row["offline"]),
        )

    def set_playlist_offline(self, playlist_id: int, offline: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE playlists SET offline = ? WHERE id = ?;",
                (1 if offline else 0, playlist_id),
            )

    def delete_playlist(self, playlist_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM playlists WHERE id = ?;", (playlist_id,))

    def list_playlists(self) -> list[Playlist]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.id, p.nombre, p.offline, p.creada_en,
                       COUNT(pc.cancion_id) AS total_canciones
                FROM playlists p
                LEFT JOIN playlist_canciones pc ON pc.playlist_id = p.id
                GROUP BY p.id
                ORDER BY p.nombre COLLATE NOCASE ASC;
                """
            ).fetchall()
        return [
            Playlist(
                id=r["id"],
                nombre=r["nombre"],
                creada_en=r["creada_en"],
                total_canciones=r["total_canciones"],
                offline=bool(r["offline"]),
            )
            for r in rows
        ]

    # --- Relación Playlist <-> Canciones ---

    def add_song_to_playlist(self, playlist_id: int, track: Track) -> bool:
        """Guarda la canción en biblioteca (si no existe) y la vincula a la playlist."""
        saved = self.upsert_song(track)
        assert saved.id is not None
        with self._connect() as conn:
            exists = conn.execute(
                """
                SELECT 1 FROM playlist_canciones
                WHERE playlist_id = ? AND cancion_id = ?;
                """,
                (playlist_id, saved.id),
            ).fetchone()
            if exists:
                return False

            next_pos = conn.execute(
                """
                SELECT COALESCE(MAX(posicion), 0) + 1 AS next_pos
                FROM playlist_canciones
                WHERE playlist_id = ?;
                """,
                (playlist_id,),
            ).fetchone()["next_pos"]

            conn.execute(
                """
                INSERT INTO playlist_canciones (playlist_id, cancion_id, posicion)
                VALUES (?, ?, ?);
                """,
                (playlist_id, saved.id, next_pos),
            )
            # Si se agrega una canción sin copia local a una playlist offline, desmarcar hasta sincronizar
            if not saved.tiene_archivo_local:
                conn.execute(
                    "UPDATE playlists SET offline = 0 WHERE id = ?;",
                    (playlist_id,),
                )
            return True

    def remove_song_from_playlist(self, playlist_id: int, song_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                DELETE FROM playlist_canciones
                WHERE playlist_id = ? AND cancion_id = ?;
                """,
                (playlist_id, song_id),
            )
            self._sync_playlist_offline_flag(conn, playlist_id)

    def get_playlist_songs(self, playlist_id: int, search_query: str = "") -> list[Track]:
        query = search_query.strip()
        with self._connect() as conn:
            if query:
                pattern = f"%{query}%"
                rows = conn.execute(
                    f"""
                    SELECT {_PLAYLIST_SONG_COLS}
                    FROM playlist_canciones pc
                    JOIN canciones c ON c.id = pc.cancion_id
                    WHERE pc.playlist_id = ?
                      AND (c.titulo LIKE ? COLLATE NOCASE OR c.canal LIKE ? COLLATE NOCASE)
                    ORDER BY pc.posicion ASC;
                    """,
                    (playlist_id, pattern, pattern),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT {_PLAYLIST_SONG_COLS}
                    FROM playlist_canciones pc
                    JOIN canciones c ON c.id = pc.cancion_id
                    WHERE pc.playlist_id = ?
                    ORDER BY pc.posicion ASC;
                    """,
                    (playlist_id,),
                ).fetchall()
        return [self._row_to_track(r) for r in rows]

    # --- Caché ligero de sesión (continuar última canción buscada o playlist) ---

    @property
    def session_cache_path(self) -> Path:
        return self.db_path.parent / "session_cache.json"

    @staticmethod
    def track_to_session_dict(track: Track, source: str | None = None) -> dict[str, object]:
        data: dict[str, object] = {
            "y": track.youtube_id,
            "t": track.titulo,
            "c": track.canal,
            "d": int(track.duracion or 0),
        }
        if track.ruta_local:
            data["l"] = track.ruta_local
        if source is not None:
            data["s"] = source
        return data

    @staticmethod
    def track_from_session_dict(data: dict[str, object]) -> tuple[Track | None, str]:
        if not isinstance(data, dict):
            return (None, "context")
        vid = str(data.get("y") or "").strip()
        if not _SESSION_VID_RE.match(vid):
            return (None, "context")
        titulo = str(data.get("t") or "Sin titulo").strip() or "Sin titulo"
        canal = str(data.get("c") or "Desconocido").strip() or "Desconocido"
        try:
            dur = max(0, int(data.get("d") or 0))
        except (TypeError, ValueError):
            dur = 0
        raw_local = data.get("l")
        ruta_local = str(raw_local) if isinstance(raw_local, str) and raw_local else None
        source = str(data.get("s") or "context")
        return (
            Track(
                youtube_id=vid,
                titulo=titulo,
                canal=canal,
                duracion=dur,
                url_permanente=f"https://www.youtube.com/watch?v={vid}",
                ruta_local=ruta_local,
            ),
            source,
        )

    def save_session_state(self, payload: dict[str, object]) -> None:
        """Guarda atómicamente el caché de sesión sin URLs temporales ni letras."""
        path = self.session_cache_path
        tmp_path = path.parent / f".{path.name}.tmp"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            tmp_path.write_text(encoded, encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def load_session_state(self) -> dict[str, object] | None:
        path = self.session_cache_path
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None
