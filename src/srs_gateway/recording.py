"""Enregistrement des émissions radio (lot FEAT-RADIO-RECORDING-REPLAY de VMCT, ticket 01).

Seulement sur les serveurs `record = true` (décision D1) : ailleurs, rien n'est gardé. Chaque émission
terminée devient un fichier, ses trames Opus telles que reçues, sans silence autour (D7), et une ligne
d'index SQLite : serveur, fréquence, émetteur, heure réelle et heure mission (D8). Les messages de la
passerelle et la radio du site sont enregistrés aussi, marqués comme tels (D6). Ce qui est enregistré est
ce qui a été émis, pas ce qu'un pilote a entendu (D5). Au-delà de la conservation (30 jours, D3), un
balayage efface ; une personne peut faire effacer sa voix avant (`delete`).

L'écoute ne doit jamais attendre le disque : elle assemble en mémoire, et un fil à part écrit.

Arborescence : `<dir>/index.sqlite3` et `<dir>/<srs_port>/<AAAA-MM-JJ>/<id>.rec`. Un `.rec` est
`MAGIC` puis, par trame, son rang de 40 ms depuis le début (uint32), sa longueur (uint16) et l'Opus.
"""

from __future__ import annotations

import bisect
import contextlib
import ctypes
import logging
import queue
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from .mp3 import encode_mp3
from .ogg import MAX_PACKET, ogg_opus
from .opus import Decoder, Encoder, OpusError
from .protocol import FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE, Modulation
from .radio_effect import EFFECTS, radio_effect

log = logging.getLogger(__name__)

MAGIC = b"SRSREC1\n"
_FRAME = struct.Struct("<IH")
FRAME_S = FRAME_MS / 1000
MAX_JUMP = 50  # un trou de numéros plus grand que 2 s n'est pas une perte : l'émetteur a été réinitialisé
CLOCK_STALE_S = 300.0  # une heure mission plus vieille que 5 min n'est plus crue (mission relancée ?)
PURGE_EVERY_S = 3600.0
MIX_WINDOW_FRAMES = 750  # le mixage avance par fenêtres de 30 s : la mémoire ne dépend pas de la durée
_STOP = object()
MIX_FORMATS = ("ogg", "mp3")  # Ogg Opus pour le navigateur, MP3 CBR pour Tacview (`mp3.py`)

# Origine d'une émission (D6)
KIND_SRS = "srs"  # un client SRS : pilote, contrôleur, AWACS…
KIND_GATEWAY = "gateway"  # un message de la passerelle (`/say`, `/play`)
KIND_WEB = "web"  # la radio du site (client web)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transmissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    srs_port INTEGER NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL NOT NULL,
    mission_time_s REAL,
    frequency_hz REAL NOT NULL,
    modulation INTEGER NOT NULL,
    encryption INTEGER NOT NULL,
    coalition INTEGER,
    sender TEXT,
    origin_guid TEXT NOT NULL,
    unit TEXT,
    unit_id INTEGER,
    kind TEXT NOT NULL,
    site_user TEXT,
    frames INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    truncated INTEGER NOT NULL,
    path TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transmissions_port_start ON transmissions (srs_port, started_at);
CREATE INDEX IF NOT EXISTS transmissions_start ON transmissions (started_at);
"""

_COLUMNS = (
    "id, srs_port, started_at, ended_at, mission_time_s, frequency_hz, modulation, encryption, coalition, "
    "sender, origin_guid, unit, unit_id, kind, site_user, frames, bytes, truncated, path"
)


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _modulation_name(m: int) -> str:
    try:
        return Modulation(m).name
    except ValueError:
        return str(m)


@dataclass
class Clip:
    """Une émission en cours d'assemblage : un émetteur, une fréquence, ses trames rangées par rang."""

    srs_port: int
    origin_guid: str
    frequency_hz: float
    modulation: int
    encryption: int
    sender: str | None
    coalition: int | None
    kind: str
    unit: str | None
    unit_id: int | None
    site_user: str | None
    started_at: float  # horloge murale du premier paquet
    last_seen: float  # horloge monotone du dernier paquet
    mission_time_s: float | None
    first_number: int
    frames: list[tuple[int, bytes]] = field(default_factory=list)
    last_index: int = -1
    truncated: bool = False
    _numbers: set[int] = field(default_factory=set)
    _indexes: set[int] = field(default_factory=set)

    def add(self, number: int, opus: bytes, wall: float, max_frames: int) -> None:
        """Range une trame. Le rang vient du numéro de paquet : un paquet en retard ou doublé par le suivant
        reprend sa place, l'écart à l'arrivée ne déforme pas la voix. Un numéro incohérent (l'émetteur a
        recommencé sa numérotation, ou un saut de plus de 2 s) se rabat sur l'heure d'arrivée, et les paquets
        suivants se rangent de nouveau par numéro à partir de là. Un numéro déjà vu (relais) est écarté."""
        if number in self._numbers or not opus or len(opus) > MAX_PACKET:
            return
        self._numbers.add(number)
        if len(self._numbers) > 256:
            self._numbers = set(sorted(self._numbers)[-128:])
        index = number - self.first_number
        if index < 0 or index > self.last_index + MAX_JUMP:
            index = max(self.last_index + 1, round((wall - self.started_at) / FRAME_S))
            self.first_number = number - index  # nouvel ancrage : la suite reprend le rang par numéro
        # La borne porte sur le rang, pas seulement le nombre de trames : des paquets espacés ou des sauts de
        # numéro ne font pas grossir l'émission au-delà de `max_transmission_s` (mémoire du mixage).
        if index >= max_frames:
            self.truncated = True
            return
        if index > self.last_index:
            self.frames.append((index, opus))
            self.last_index = index
        elif index not in self._indexes:  # en retard : à sa place, si elle est libre
            bisect.insort(self.frames, (index, opus))
        else:
            return
        self._indexes.add(index)

    @property
    def ended_at(self) -> float:
        return self.started_at + (self.last_index + 1) * FRAME_S


class MixBusy(RuntimeError):
    """Un mixage est déjà en cours : un seul à la fois, pour ne pas prendre le cœur de la réception."""


@dataclass
class RecordingStats:
    recorded: int = 0  # émissions écrites depuis le démarrage
    bytes: int = 0  # octets d'Opus écrits
    errors: int = 0  # émissions perdues (disque, index)
    skipped_low_disk: int = 0  # émissions jetées faute de place
    purged: int = 0  # émissions effacées par la conservation
    deleted: int = 0  # émissions effacées sur demande


class MissionClock:
    """Heure mission d'un serveur, d'après ce que le bot en dit (`PUT /recordings/clock`).

    SRS ne la connaît pas. L'horloge mission s'arrête quand le serveur est en pause, l'horloge réelle
    non (D8).
    """

    def __init__(self):
        self._reports: dict[int, tuple[float, float, bool]] = {}  # port → (heure réelle, mission, pause)

    def report(self, srs_port: int, mission_time_s: float, paused: bool, wall: float) -> None:
        self._reports[srs_port] = (wall, mission_time_s, paused)

    def at(self, srs_port: int, wall: float) -> float | None:
        report = self._reports.get(srs_port)
        if report is None:
            return None
        reported_at, mission, paused = report
        elapsed = wall - reported_at
        if elapsed < -1 or elapsed > CLOCK_STALE_S:
            return None
        return round(mission if paused else mission + max(0.0, elapsed), 3)


class Chunks:
    """Le contenu d'un fichier temporaire, par morceaux ; `close` le ferme même s'il n'a jamais été lu
    (l'API l'appelle à la fin de la réponse, quoi qu'il arrive)."""

    def __init__(self, f, size: int = 64 * 1024):
        self._f, self._size = f, size

    def __iter__(self) -> Iterator[bytes]:
        try:
            while chunk := self._f.read(self._size):
                yield chunk
        finally:
            self.close()

    def close(self) -> None:
        self._f.close()


def read_rec(path: Path) -> list[tuple[int, bytes]]:
    data = path.read_bytes()
    if not data.startswith(MAGIC):
        raise ValueError(f"{path} : pas un enregistrement")
    frames, off = [], len(MAGIC)
    while off < len(data):
        if off + _FRAME.size > len(data):
            raise ValueError(f"{path} : fichier tronqué")  # arrêt brutal pendant l'écriture
        index, size = _FRAME.unpack_from(data, off)
        off += _FRAME.size
        if off + size > len(data):
            raise ValueError(f"{path} : fichier tronqué")
        frames.append((index, data[off : off + size]))
        off += size
    return frames


def _row_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "srs_port": row["srs_port"],
        "started_at": _iso(row["started_at"]),
        "ended_at": _iso(row["ended_at"]),
        "duration_s": round(row["ended_at"] - row["started_at"], 2),
        "mission_time_s": row["mission_time_s"],
        "frequency_mhz": round(row["frequency_hz"] / 1e6, 6),
        "modulation": _modulation_name(row["modulation"]),
        "encrypted": row["encryption"] != 0,
        "coalition": row["coalition"],
        "sender": row["sender"],
        "unit": row["unit"],
        "unit_id": row["unit_id"],
        "kind": row["kind"],
        "truncated": bool(row["truncated"]),
    }


class Recorder:
    """Assemble les émissions des serveurs enregistrés, les écrit dans un fil à part, et les relit.

    Les méthodes `feed`, `sweep`, `close_all` tournent dans la boucle asyncio de la réception : elles ne
    touchent jamais le disque. `list`, `audio`, `mix`, `delete` sont bloquantes : l'API les appelle par
    `asyncio.to_thread`.
    """

    def __init__(
        self,
        directory: Path,
        srs_ports: Iterable[int],
        opus_lib: ctypes.CDLL | None,
        retention_days: int = 30,
        max_transmission_s: float = 300.0,
        min_free_mb: int = 1024,
        clock=time.time,
    ):
        self.directory = Path(directory)
        self.srs_ports = frozenset(srs_ports)
        self.opus_lib = opus_lib
        self.retention_s = retention_days * 86400.0
        self.max_frames = max(1, int(max_transmission_s / FRAME_S))
        self.min_free_bytes = min_free_mb * 1024 * 1024
        self.clock = clock
        self.mission_clock = MissionClock()
        self.stats: dict[int, RecordingStats] = {p: RecordingStats() for p in self.srs_ports}
        self._active: dict[tuple[int, str, int], Clip] = {}
        self._jobs: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._low_disk_logged = 0.0
        self._mixing = threading.Lock()

    # ------------------------------------------------------------------ cycle de vie

    def start(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self._connect()) as db:
            db.executescript(_SCHEMA)
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="recorder", daemon=True)
            self._thread.start()
        log.warning(
            "Enregistrement des voix actif sur le(s) serveur(s) %s, gardées %d jours, dans %s",
            ", ".join(str(p) for p in sorted(self.srs_ports)), self.retention_s // 86400, self.directory,
        )  # fmt: skip

    def close(self) -> None:
        """Écrit les émissions en cours et attend la fin des écritures (bloquant : par `to_thread`)."""
        self.close_all()
        if self._thread is not None:
            self._jobs.put(_STOP)
            self._thread.join(timeout=30)
            self._thread = None

    def flush(self, timeout: float = 30) -> bool:
        """Attend que les émissions déjà terminées soient écrites (bloquant). Faux si le délai passe."""
        if self._thread is None:
            return self._jobs.empty()
        done = threading.Event()
        self._jobs.put(done)
        return done.wait(timeout)

    def enabled(self, srs_port: int) -> bool:
        return srs_port in self.srs_ports

    # ------------------------------------------------------------------ assemblage (boucle asyncio)

    def feed(
        self,
        srs_port: int,
        origin_guid: str,
        frequency_hz: float,
        modulation: int,
        encryption: int,
        number: int,
        opus: bytes,
        sender: str | None,
        coalition: int | None,
        kind: str,
        now: float,
        wall: float,
        close_after_s: float,
        unit: str | None = None,
        unit_id: int | None = None,
        site_user: str | None = None,
    ) -> None:
        if srs_port not in self.srs_ports:
            return
        key = (srs_port, origin_guid, round(frequency_hz))
        clip = self._active.get(key)
        if clip is not None and now - clip.last_seen > close_after_s:
            self._finish(key, clip)
            clip = None
        if clip is None:
            clip = Clip(
                srs_port=srs_port,
                origin_guid=origin_guid,
                frequency_hz=frequency_hz,
                modulation=modulation,
                encryption=encryption,
                sender=sender,
                coalition=coalition,
                kind=kind,
                unit=unit,
                unit_id=unit_id,
                site_user=site_user,
                started_at=wall,
                last_seen=now,
                mission_time_s=self.mission_clock.at(srs_port, wall),
                first_number=number,
            )
            self._active[key] = clip
        elif clip.sender is None and sender is not None:  # l'annuaire est arrivé après le premier paquet
            clip.sender, clip.coalition = sender, coalition
        clip.last_seen = now
        clip.add(number, opus, wall, self.max_frames)

    def sweep(self, srs_port: int, now: float, close_after_s: float) -> None:
        for key, clip in list(self._active.items()):
            if key[0] == srs_port and now - clip.last_seen > close_after_s:
                self._finish(key, clip)

    def close_all(self) -> None:
        for key, clip in list(self._active.items()):
            self._finish(key, clip)

    def _finish(self, key, clip: Clip) -> None:
        del self._active[key]
        if clip.frames:
            self._jobs.put(clip)

    @property
    def pending(self) -> int:
        """Émissions terminées pas encore écrites."""
        return self._jobs.qsize()

    def active(self, srs_port: int) -> int:
        return sum(1 for k in self._active if k[0] == srs_port)

    # ------------------------------------------------------------------ écriture (fil à part)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.directory / "index.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def _run(self) -> None:
        db = self._connect()
        next_purge = 0.0
        try:
            while True:
                try:
                    job = self._jobs.get(timeout=60)
                except queue.Empty:
                    job = None
                if job is _STOP:
                    return
                if isinstance(job, threading.Event):
                    job.set()
                elif job is not None:
                    try:
                        self._store(db, job)
                    except Exception:
                        self.stats[job.srs_port].errors += 1
                        log.exception("Émission de %s non enregistrée", job.sender or job.origin_guid)
                if self.clock() >= next_purge:
                    try:
                        self.purge(db)
                    except Exception:
                        log.exception("Balayage des enregistrements en échec")
                    next_purge = self.clock() + PURGE_EVERY_S
        finally:
            db.close()

    def _free_bytes(self) -> int:
        return shutil.disk_usage(self.directory).free

    def _store(self, db: sqlite3.Connection, clip: Clip) -> None:
        stats = self.stats[clip.srs_port]
        if self._free_bytes() < self.min_free_bytes:
            stats.skipped_low_disk += 1
            if time.monotonic() - self._low_disk_logged > 600:
                self._low_disk_logged = time.monotonic()
                log.error("Enregistrement suspendu : moins de %d Mo libres", self.min_free_bytes // 2**20)
            return
        payload = bytearray(MAGIC)
        size = 0
        for index, opus in clip.frames:
            payload += _FRAME.pack(index, len(opus)) + opus
            size += len(opus)
        day = datetime.fromtimestamp(clip.started_at, UTC).strftime("%Y-%m-%d")
        with db:  # une transaction : sans fichier écrit, pas de ligne
            cur = db.execute(
                f"INSERT INTO transmissions ({_COLUMNS.removeprefix('id, ')}) VALUES ({', '.join('?' * 18)})",
                (
                    clip.srs_port, clip.started_at, clip.ended_at, clip.mission_time_s, clip.frequency_hz,
                    clip.modulation, clip.encryption, clip.coalition, clip.sender, clip.origin_guid,
                    clip.unit, clip.unit_id, clip.kind, clip.site_user, len(clip.frames), size,
                    int(clip.truncated), "",
                ),
            )  # fmt: skip
            rel = f"{clip.srs_port}/{day}/{cur.lastrowid}.rec"
            path = self.directory / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.write_bytes(payload)
            except OSError:
                path.unlink(missing_ok=True)
                raise
            db.execute("UPDATE transmissions SET path = ? WHERE id = ?", (rel, cur.lastrowid))
        stats.recorded += 1
        stats.bytes += size

    # ------------------------------------------------------------------ effacement

    def _remove(self, db: sqlite3.Connection, rows: list[sqlite3.Row], prune_dirs: bool = False) -> int:
        """Efface lignes et fichiers. `prune_dirs` retire les dossiers de jour vidés : seulement depuis le fil
        d'écriture (la purge), qui est le seul à en créer ; ailleurs, ce serait une course avec `_store`."""
        if not rows:
            return 0
        with db:
            db.executemany("DELETE FROM transmissions WHERE id = ?", [(r["id"],) for r in rows])
        for r in rows:
            path = self.directory / r["path"]
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
                if prune_dirs and not any(path.parent.iterdir()):
                    path.parent.rmdir()
        return len(rows)

    def purge(self, db: sqlite3.Connection | None = None) -> int:
        """Efface les émissions plus vieilles que la conservation (D3)."""
        own = db is None
        db = db or self._connect()
        try:
            limit = self.clock() - self.retention_s
            rows = db.execute("SELECT id, srs_port, path FROM transmissions WHERE started_at < ?", (limit,))
            rows = rows.fetchall()
            n = self._remove(db, rows, prune_dirs=True)
        finally:
            if own:
                db.close()
        for r in rows:
            if r["srs_port"] in self.stats:
                self.stats[r["srs_port"]].purged += 1
        if n:
            log.info("Conservation : %d émission(s) effacée(s)", n)
        return n

    def delete(
        self,
        ids: Iterable[int] = (),
        sender: str | None = None,
        site_user: str | None = None,
        srs_port: int | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> int:
        """Efface sur demande (D3) : des émissions désignées, ou toutes celles d'une personne.

        Une personne se désigne par son nom SRS (sans tenir compte de la casse) ou, pour la radio du site,
        par son identifiant de membre. Au moins un critère qui désigne quelqu'un est exigé.
        """
        ids = list(ids)
        if not ids and sender is None and site_user is None:
            raise ValueError("ids, sender ou site_user requis")
        where, args = [], []
        if ids:
            where.append(f"id IN ({','.join('?' * len(ids))})")
            args += ids
        if sender is not None:
            where.append("sender = ? COLLATE NOCASE")
            args.append(sender)
        if site_user is not None:
            where.append("site_user = ?")
            args.append(site_user)
        if srs_port is not None:
            where.append("srs_port = ?")
            args.append(srs_port)
        if since is not None:
            where.append("ended_at >= ?")
            args.append(since)
        if until is not None:
            where.append("started_at <= ?")
            args.append(until)
        with contextlib.closing(self._connect()) as db:
            rows = db.execute(
                f"SELECT id, srs_port, path FROM transmissions WHERE {' AND '.join(where)}", args
            ).fetchall()
            n = self._remove(db, rows)
        for r in rows:
            if r["srs_port"] in self.stats:
                self.stats[r["srs_port"]].deleted += 1
        log.info("Effacement sur demande : %d émission(s)", n)
        return n

    # ------------------------------------------------------------------ relecture

    def _select(
        self,
        srs_port: int,
        since: float,
        until: float,
        frequencies_hz: Iterable[float] | None,
        limit: int,
        coalitions: Iterable[int] | None = None,
    ) -> list[sqlite3.Row]:
        sql = f"SELECT {_COLUMNS} FROM transmissions WHERE srs_port = ? AND ended_at >= ? AND started_at <= ?"
        args: list = [srs_port, since, until]
        freqs = list(frequencies_hz or ())
        if freqs:
            # À 500 Hz près, comme SRS (`freq_close_enough`)
            sql += " AND (" + " OR ".join("ABS(frequency_hz - ?) < 500" for _ in freqs) + ")"
            args += freqs
        sides = sorted(set(coalitions or ()))
        if sides:
            # Une émission sans coalition connue n'est d'aucun camp : elle ne sort que sans filtre
            sql += " AND coalition IN (" + ", ".join("?" for _ in sides) + ")"
            args += sides
        sql += " ORDER BY started_at, id LIMIT ?"
        args.append(limit)
        with contextlib.closing(self._connect()) as db:
            return db.execute(sql, args).fetchall()

    def list(
        self,
        srs_port: int,
        since: float,
        until: float,
        frequencies_hz: Iterable[float] | None = None,
        limit: int = 10_000,
        coalitions: Iterable[int] | None = None,
    ) -> list[dict]:
        """Les émissions d'un serveur qui touchent la période, dans l'ordre où elles ont commencé."""
        return [_row_dict(r) for r in self._select(srs_port, since, until, frequencies_hz, limit, coalitions)]

    def _row(self, transmission_id: int) -> sqlite3.Row | None:
        with contextlib.closing(self._connect()) as db:
            return db.execute(
                f"SELECT {_COLUMNS} FROM transmissions WHERE id = ?", (transmission_id,)
            ).fetchone()

    def get(self, transmission_id: int) -> dict | None:
        row = self._row(transmission_id)
        return None if row is None else _row_dict(row)

    def _silence(self) -> bytes:
        """Une trame Opus de silence, pour boucher les trous : produite une fois par un encodeur."""
        if self.opus_lib is None:
            raise OpusError("libopus absente")
        enc = Encoder(self.opus_lib)
        try:
            zero = np.zeros(FRAME_SAMPLES, dtype=np.int16)
            for _ in range(4):
                enc.encode(zero)
            return enc.encode(zero)
        finally:
            enc.close()

    def audio(self, transmission_id: int) -> Iterator[bytes] | None:
        """Une émission en Ogg Opus : ses trames telles que reçues ; un paquet perdu devient du silence."""
        row = self._row(transmission_id)
        if row is None:
            return None
        frames = read_rec(self.directory / row["path"])
        silence = self._silence()

        def ordered() -> Iterator[bytes]:
            expected = 0
            for index, opus in frames:
                for _ in range(index - expected):
                    yield silence
                yield opus
                expected = index + 1

        return ogg_opus(ordered())

    def mix(
        self,
        srs_port: int,
        since: float,
        until: float,
        frequencies_hz: Iterable[float] | None = None,
        coalitions: Iterable[int] | None = None,
        fmt: str = "ogg",
        effects: str = "none",
    ) -> Chunks:
        """Les émissions d'une période (de quelques fréquences ou camps) mêlées en une piste Ogg Opus, ou
        en MP3 à débit constant (`fmt="mp3"`).

        La piste commence à `since` et dure jusqu'à `until` : la seconde n de la piste est l'heure
        `since + n`. Les émissions sont décodées et additionnées, puis réencodées ; le silence entre elles
        ne coûte presque rien (une trame de silence prête, recopiée). `effects="radio"` passe chaque
        émission par l'effet radio du client SRS avant de l'additionner (`radio_effect.py`).
        """
        if self.opus_lib is None:
            raise OpusError("libopus absente")
        rows = self._select(srs_port, since, until, frequencies_hz, 100_000, coalitions)
        placed = [(row, row["started_at"] - since) for row in rows]
        return self._mix_placed(placed, until - since, fmt, effects)

    def mix_segments(
        self,
        srs_port: int,
        length_s: float,
        segments: Iterable[tuple[float, float, float]],
        frequencies_hz: Iterable[float] | None = None,
        coalitions: Iterable[int] | None = None,
        fmt: str = "ogg",
        effects: str = "none",
    ) -> Chunks:
        """Une piste de `length_s` secondes faite de morceaux de l'heure réelle, en Ogg Opus ou en MP3.

        Chaque segment `(since, until, at)` prend les émissions qui *commencent* entre `since` et `until`
        et les place à la seconde `at + (début - since)` de la piste. Une émission d'aucun segment est
        laissée de côté. Sert au Tacview d'un serveur qui s'est mis en pause : la piste suit l'horloge
        mission, qui s'arrête pendant les pauses, quand l'heure réelle continue (VEAF/website-2026#347).
        Une émission qui commence dans deux segments n'est placée qu'une fois, par le premier ; une
        émission qui tombe en dehors de la piste n'est pas décodée.
        """
        if self.opus_lib is None:
            raise OpusError("libopus absente")
        placed: dict[int, tuple[sqlite3.Row, float]] = {}
        for since, until, at in segments:
            for row in self._select(srs_port, since, until, frequencies_hz, 100_000, coalitions):
                if not since <= row["started_at"] < until or row["id"] in placed:
                    continue
                place = at + row["started_at"] - since
                # hors de la piste : rien à décoder
                if place + (row["ended_at"] - row["started_at"]) > 0 and place < length_s:
                    placed[row["id"]] = (row, place)
        return self._mix_placed(sorted(placed.values(), key=lambda p: p[1]), length_s, fmt, effects)

    def _mix_placed(
        self,
        placed: list[tuple[sqlite3.Row, float]],
        length_s: float,
        fmt: str = "ogg",
        effects: str = "none",
    ) -> Chunks:
        """La piste de `length_s` secondes où chaque émission commence à la seconde donnée."""
        if fmt not in MIX_FORMATS:
            raise ValueError(f"format de piste inconnu : {fmt}")
        if effects not in EFFECTS:
            raise ValueError(f"effet inconnu : {effects}")
        # Le mixage se calcule en entier ici, dans un fichier temporaire, puis se sert : le verrou ne dépend
        # pas de la vitesse à laquelle le client lit la réponse.
        if not self._mixing.acquire(blocking=False):
            raise MixBusy("un mixage est déjà en cours")
        # ffmpeg écrit le MP3 directement dans le fichier : il lui faut un vrai fichier, pas la mémoire
        if fmt == "mp3":
            out = tempfile.TemporaryFile()  # noqa: SIM115 : fermé par Chunks
        else:
            out = tempfile.SpooledTemporaryFile(max_size=8 * 2**20)  # noqa: SIM115 : fermé par Chunks
        try:
            total = max(0, round(length_s / FRAME_S))
            windows = self._mixed_windows(placed, total, effects == "radio")
            if fmt == "mp3":
                encode_mp3(
                    (np.zeros(n * FRAME_SAMPLES, np.int16) if pcm is None else pcm for n, pcm in windows), out
                )
            else:
                for page in ogg_opus(self._opus_frames(windows), pre_skip=0):
                    out.write(page)
            out.seek(0)
        except BaseException:
            out.close()
            raise
        finally:
            self._mixing.release()
        return Chunks(out)

    def _mixed_windows(
        self, placed: list[tuple[sqlite3.Row, float]], total: int, radio: bool = False
    ) -> Iterator[tuple[int, np.ndarray | None]]:
        """La piste de `total` trames, par fenêtres de 30 s : `(trames, PCM int16)`, ou `(trames, None)`
        quand personne ne parle dans la fenêtre (rien à décoder ni à additionner)."""
        pending = list(placed)  # dans l'ordre de leur place dans la piste
        decoded: list[tuple[int, np.ndarray]] = []  # (premier échantillon dans la piste, PCM)
        for start in range(0, total, MIX_WINDOW_FRAMES):
            count = min(MIX_WINDOW_FRAMES, total - start)
            w0, w1 = start * FRAME_SAMPLES, (start + count) * FRAME_SAMPLES
            while pending and round(pending[0][1] * SAMPLE_RATE) < w1:
                row, at = pending.pop(0)
                first, pcm = self._decode(row, at)
                if radio and len(pcm):
                    # Avant d'additionner : chaque émission a sa modulation et sa fréquence, donc son effet.
                    # Le bruit est tiré de l'identifiant : la même piste redemandée est identique.
                    pcm = radio_effect(pcm, row["modulation"], row["frequency_hz"], seed=row["id"])
                decoded.append((first, pcm))
            decoded = [(f, p) for f, p in decoded if f + len(p) > w0]
            if not decoded:
                yield count, None
                continue
            buf = np.zeros(w1 - w0, dtype=np.int32)
            for first, pcm in decoded:
                lo, hi = max(first, w0), min(first + len(pcm), w1)
                if lo < hi:
                    buf[lo - w0 : hi - w0] += pcm[lo - first : hi - first]
            decoded = [(f, p) for f, p in decoded if f + len(p) > w1]
            yield count, np.clip(buf, -32768, 32767).astype(np.int16)

    def _opus_frames(self, windows: Iterable[tuple[int, np.ndarray | None]]) -> Iterator[bytes]:
        """Les fenêtres de la piste en trames Opus ; le silence ne coûte presque rien (une trame prête,
        recopiée)."""
        silence = self._silence()
        enc = Encoder(self.opus_lib)
        zero = np.zeros(FRAME_SAMPLES, dtype=np.int16)
        try:
            quiet = 0  # trames nulles d'affilée : les premières passent par l'encodeur, qui s'apaise
            for count, out in windows:
                for k in range(count):
                    frame = zero if out is None else out[k * FRAME_SAMPLES : (k + 1) * FRAME_SAMPLES]
                    if frame.any():
                        quiet = 0
                        yield enc.encode(frame)
                    elif quiet < 3:
                        quiet += 1
                        yield enc.encode(frame)
                    else:
                        yield silence
        finally:
            enc.close()

    def _decode(self, row: sqlite3.Row, at: float) -> tuple[int, np.ndarray]:
        """Une émission décodée, et son premier échantillon dans la piste (elle commence à `at` s)."""
        first = round(at * SAMPLE_RATE)
        try:
            frames = read_rec(self.directory / row["path"])
        except (OSError, ValueError) as e:
            log.warning("Émission %d illisible : %s", row["id"], e)
            return first, np.zeros(0, dtype=np.int32)
        length = (frames[-1][0] + 1) * FRAME_SAMPLES if frames else 0
        pcm = np.zeros(length, dtype=np.int32)
        dec = Decoder(self.opus_lib)
        try:
            for index, opus in frames:
                try:
                    samples = dec.decode(opus)[:FRAME_SAMPLES]
                except OpusError:
                    continue
                pcm[index * FRAME_SAMPLES : index * FRAME_SAMPLES + len(samples)] = samples
        finally:
            dec.close()
        return first, pcm
