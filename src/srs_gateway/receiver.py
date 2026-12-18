"""Réception : une connexion SRS en mode Gateway par serveur, assemblage des transmissions, abonnements.

Le serveur SRS envoie à un client marqué `Gateway` toutes les transmissions, toutes fréquences et coalitions
(`Common/Network/Server/UDPVoiceRouter.cs`, `GenerateOutgoingPacket` : `if (global || client.Value.Gateway)`).
Les paquets arrivent tels que l'émetteur les a envoyés : la passerelle trie elle-même.

Ce module ne garde aucun audio : seulement les transmissions en cours et un court historique de leurs
métadonnées (`docs/ETUDE.md`, §8.3). Les paquets Opus passent vers les abonnés et, sur un serveur
`record = true` seulement, vers l'enregistreur (`recording.py`), qui les écrit.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from .protocol import FRAME_MS, UNIT_ID, Modulation, MsgType, ProtocolError, VoicePacket, freq_close_enough
from .recording import KIND_GATEWAY, KIND_SRS, KIND_WEB, Recorder
from .srs_client import NotConnected, SrsConnection, Timing

log = logging.getLogger(__name__)

# Modulations jamais assemblées ni transmises aux abonnés. INTERCOM : la conversation interne d'un
# équipage (fréquence propre à l'unité), sans intérêt pour la passerelle. DISABLED : radio coupée.
_SKIPPED_MODULATIONS = frozenset({int(Modulation.INTERCOM), int(Modulation.DISABLED)})


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _modulation_name(m: int) -> str:
    try:
        return Modulation(m).name
    except ValueError:
        return str(m)


@dataclass(frozen=True)
class Heard:
    """Un paquet voix reçu, tel qu'un abonné le voit : l'Opus brut et ce qu'il faut pour le jouer."""

    srs_port: int
    received_at: float  # horloge murale (time.time)
    frequencies_hz: tuple[float, ...]  # fréquences du paquet qui touchent l'abonnement
    modulations: tuple[int, ...]
    encryptions: tuple[int, ...]  # 0 : en clair ; sinon la clé de chiffrement SRS
    origin_guid: str  # celui qui parle (une retransmission garde l'émetteur d'origine)
    sender_guid: str  # celui qui a envoyé ce paquet (le relais, pour une retransmission)
    sender_name: str | None  # nom dans l'annuaire du serveur ; None s'il n'y est pas (encore)
    coalition: int | None
    packet_number: int
    retransmit: int
    own: bool  # émis par la passerelle elle-même
    opus: bytes


@dataclass
class Transmission:
    """Une suite de paquets du même émetteur sur la même fréquence, sans silence plus long que le délai."""

    id: int
    origin_guid: str
    frequency_hz: float
    modulation: int
    encryption: int
    sender_name: str | None
    coalition: int | None
    started_at: float  # horloge murale
    last_at: float  # horloge murale du dernier paquet
    last_seen: float  # horloge monotone du dernier paquet
    packets: int = 1
    ended_at: float | None = None  # fin du dernier paquet (horloge murale), une fois la transmission fermée

    def as_dict(self) -> dict:
        end = self.ended_at if self.ended_at is not None else self.last_at
        return {
            "id": self.id,
            "frequency_mhz": round(self.frequency_hz / 1e6, 6),
            "modulation": _modulation_name(self.modulation),
            "encrypted": self.encryption != 0,
            "sender": self.sender_name,
            "coalition": self.coalition,
            "started_at": _iso(self.started_at),
            "ended_at": _iso(self.ended_at) if self.ended_at is not None else None,
            "duration_s": round(end - self.started_at, 2),
            "packets": self.packets,
        }


class SubscriptionClosed(Exception):
    """L'abonnement est fermé : plus rien à lire."""


class Subscription:
    """Abonnement d'un consommateur (le client web de l'étape c) aux paquets de quelques fréquences.

    File bornée : si l'abonné traîne, les paquets les plus vieux sont jetés (`dropped` les compte). Pour de
    la voix en direct, un paquet en retard ne sert plus à rien.

    Usage (le `async with` ferme l'abonnement, même si le consommateur est annulé) :
        async with receiver.subscribe([251e6, 124e6]) as sub:
            async for heard in sub:
                ...

    Deux relais qui retransmettent le même émetteur sur la même fréquence donnent deux fois le même
    paquet : un consommateur qui joue le son dédoublonne sur (`origin_guid`, `packet_number`).
    """

    def __init__(
        self, receiver: ServerReceiver, frequencies_hz: Iterable[float], maxsize: int, include_own: bool
    ):
        if maxsize <= 0:
            raise ValueError("maxsize doit être positif")
        self._receiver = receiver
        self.frequencies_hz: tuple[float, ...] = tuple(frequencies_hz)
        self.include_own = include_own
        self.dropped = 0
        self._queue: deque[Heard] = deque(maxlen=maxsize)
        self._ready = asyncio.Event()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def __len__(self) -> int:
        return len(self._queue)

    def set_frequencies(self, frequencies_hz: Iterable[float]) -> None:
        """Change les fréquences écoutées (l'utilisateur tourne un bouton) ; la file garde ce qu'elle a."""
        self.frequencies_hz = tuple(frequencies_hz)

    def matches(self, freq_hz: float) -> bool:
        return any(freq_close_enough(freq_hz, f) for f in self.frequencies_hz)

    def push(self, heard: Heard) -> None:
        if self._closed:
            return
        if len(self._queue) == self._queue.maxlen:
            self.dropped += 1  # deque(maxlen) jette le plus vieux
        self._queue.append(heard)
        self._ready.set()

    def get_nowait(self) -> Heard | None:
        if not self._queue:
            return None
        heard = self._queue.popleft()
        if not self._queue:
            self._ready.clear()
        return heard

    async def get(self) -> Heard:
        """Le plus vieux paquet en file ; attend s'il n'y en a pas. Une fois fermé : `SubscriptionClosed`."""
        while True:
            heard = self.get_nowait()
            if heard is not None:
                return heard
            if self._closed:
                raise SubscriptionClosed
            await self._ready.wait()

    def __aiter__(self):
        return self

    async def __anext__(self) -> Heard:
        try:
            return await self.get()
        except SubscriptionClosed:
            raise StopAsyncIteration from None

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._queue.clear()
            self._ready.set()  # réveille un `get` en attente
            self._receiver._unsubscribe(self)


@dataclass
class ReceptionStats:
    packets: int = 0  # paquets voix reçus
    own: int = 0  # dont émis par la passerelle
    invalid: int = 0  # illisibles
    skipped: int = 0  # intercom, radio coupée, fréquence nulle, audio vide
    transmissions: int = 0  # transmissions ouvertes depuis le démarrage


# --------------------------------------------------------------------------- pilotes suivables
#
# Un client web peut « suivre » un pilote : ses radios prennent les fréquences du pilote. Le serveur SRS les
# diffuse dans `RadioInfo` (`PlayerRadioInfoBase` : `unit`, `unitId`, `radios[11]`) avec chaque
# RADIO_UPDATE et chaque SYNC. Un UPDATE (métadonnées, position) arrive sans `RadioInfo`
# (`ServerSync.HandleClientMetaDataUpdate`) : les radios connues restent alors valables.

# `unit` des clients qui ne sont pas un pilote dans un avion : nos clients (`EXTERNAL`, `WEB`), l'AWACS
# externe du client SRS (`EAM`, `DCSRadioSyncHandler`). ExternalAudio envoie un `unit` vide.
_NOT_A_PILOT = frozenset({"EXTERNAL", "WEB", "EAM"})
# Les places sans avion (spectateur, commandant, JTAC, observateur) ont un `unitId` à partir de 100000001
# (`DCSPlayerRadioInfo.UnitIdOffset` et `DCS-SimpleRadioStandalone.lua`) ; un avion a l'identifiant DCS du
# joueur (`LoGetPlayerPlaneId()`).
_SLOT_UNIT_ID = 100_000_000
_FOLLOWABLE_MODULATIONS = frozenset({int(Modulation.AM), int(Modulation.FM)})


@dataclass(frozen=True)
class PilotRadio:
    """Une radio d'un pilote, telle qu'un client web peut la reprendre (AM ou FM, réglée)."""

    index: int  # 1 à 10 dans SRS (la radio 0 est l'intercom, jamais listée)
    freq_hz: float
    modulation: int
    guard_hz: float | None  # veille de la garde (`secFreq`), None sans veille
    encrypted: bool
    name: str  # nom de la radio dans l'avion (« AN/ARC-164 »), souvent vide

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "freq_mhz": round(self.freq_hz / 1e6, 6),
            "modulation": _modulation_name(self.modulation),
            "guard_mhz": None if self.guard_hz is None else round(self.guard_hz / 1e6, 6),
            "encrypted": self.encrypted,
            "name": self.name,
        }


def _number(value) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _read_radios(radio_info: dict) -> tuple[PilotRadio, ...]:
    radios = radio_info.get("radios")
    if not isinstance(radios, list):
        return ()
    out = []
    for index, r in enumerate(radios[:11]):
        if index == 0 or not isinstance(r, dict):
            continue  # intercom
        freq, modulation, sec = _number(r.get("freq")), r.get("modulation"), _number(r.get("secFreq"))
        # Une radio coupée vaut 1 Hz dans SRS (0 dans le script DCS) : rien à suivre en dessous de 100 Hz.
        if freq is None or freq < 100 or modulation not in _FOLLOWABLE_MODULATIONS:
            continue
        name = r.get("Name")
        out.append(
            PilotRadio(
                index=index,
                freq_hz=freq,
                modulation=modulation,
                guard_hz=sec if sec is not None and sec >= 100 else None,
                encrypted=r.get("enc") is True,
                name=name if isinstance(name, str) else "",
            )
        )
    return tuple(out)


# --------------------------------------------------------------------------- transpondeurs
#
# Le serveur SRS rediffuse le transpondeur de chaque client dans `RadioInfo.iff` (`Transponder.cs`,
# SRS 2.4.1.0), avec chaque RADIO_UPDATE et chaque SYNC, dès qu'il change. `status` : 0 éteint, 1 normal,
# 2 IDENT (le client repasse en normal au bout de 40 s). `mode1`, `mode2`, `mode3` : un entier, -1 éteint,
# le code écrit en chiffres décimaux (0400 arrive en 400). `mode4` : un booléen. Le contrôleur du site s'en
# sert pour reconnaître un contact (FEAT-CAMPAIGN-SITAC-CONTROLLER 17 de VMCT).
#
# `control` ne sert à rien ici. Dans `Transponder.cs`, l'enum `IFFControlMode` dit 0 COCKPIT (le script du
# module règle le transpondeur), 1 OVERLAY (réglé dans SRS), 2 DISABLED (« not fitted at all »), et 2 est
# la valeur par défaut. Mais `Transponder.Copy()` ne recopie pas `control`, et le client envoie au serveur
# une copie (`DCSRadioSyncHandler` → `DCSPlayerRadioInfo.ConvertToRadioBase` → `iff.Copy()`) : sur le
# réseau, `control` vaut toujours 2. Relevé en production le 2026-12-14 dans `clients-list.json` :
# F-16C_50 en M3 7000 et M4, `status` 1, `control` 2.
# Seul `status` décide : le serveur remet d'ailleurs à zéro un transpondeur éteint (`status` 0).

_IFF_OFF = 0  # status
_IFF_IDENT = 2  # status


@dataclass(frozen=True)
class Transponder:
    """Le transpondeur allumé d'un client : codes en texte, zéros de tête remis ; None : mode éteint."""

    mode1: str | None
    mode2: str | None
    mode3: str | None
    mode4: bool
    ident: bool

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _code(value, digits: int) -> str | None:
    """Un code de transpondeur en texte sur `digits` chiffres ; None pour un mode éteint (-1) ou illisible."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    return f"{value:0{digits}d}"


def _read_transponder(radio_info: dict) -> Transponder | None:
    """Le transpondeur de `RadioInfo.iff`, ou None : éteint (`status` 0) ou illisible."""
    iff = radio_info.get("iff")
    if not isinstance(iff, dict):
        return None
    status = iff.get("status")
    if not isinstance(status, int) or isinstance(status, bool) or status == _IFF_OFF:
        return None
    return Transponder(
        mode1=_code(iff.get("mode1"), 2),
        mode2=_code(iff.get("mode2"), 4),
        mode3=_code(iff.get("mode3"), 4),
        mode4=iff.get("mode4") is True,
        ident=status == _IFF_IDENT,
    )


@dataclass
class _Peer:
    name: str
    coalition: int
    unit: str = ""  # type d'avion (« F-16C_50 ») ; place sans avion : son nom (« Spectator »)
    unit_id: int = 0
    gateway_client: bool = False  # client virtuel d'une passerelle
    radios: tuple[PilotRadio, ...] = ()
    seat: int = 0  # place dans un biplace : 0 à l'avant
    transponder: Transponder | None = None


class ServerReceiver:
    """Réception d'un serveur SRS : annuaire des clients, transmissions en cours, historique, abonnés."""

    def __init__(
        self,
        srs_port: int,
        host: str,
        name: str,
        own_guids: Iterable[str] = (),
        close_after_s: float = 0.3,
        history_size: int = 50,
        queue_size: int = 50,
        timing: Timing | None = None,
        recorder: Recorder | None = None,
    ):
        self.srs_port = srs_port
        # Enregistreur : seulement sur un serveur `record = true` (sinon None, et rien n'est gardé)
        self.recorder = recorder if recorder is not None and recorder.enabled(srs_port) else None
        self.close_after_s = close_after_s
        self.queue_size = queue_size
        self.conn = SrsConnection(
            host,
            srs_port,
            name,
            timing,
            gateway=True,
            on_voice=self._on_voice,
            on_message=self._on_message,
            on_connected=self._redeclare_virtual,
        )
        self.label = self.conn.label
        # GUID des connexions de la passerelle : leurs paquets ne sont ni assemblés ni comptés. Ensemble
        # modifiable : l'étape (c) y ajoutera les clients virtuels.
        self.own_guids: set[str] = {*own_guids, self.conn.guid}
        self.directory: dict[str, _Peer] = {}
        # Pilotes suivables (voir `pilots`) : le numéro change à chaque changement de la liste
        self.pilots_version = 0
        self._pilots_signature: tuple = ()
        # Réglages du serveur, lus dans le SYNC (`ServerSettings`) : voir `hears`.
        self.coalition_security = False
        self.lobby_frequencies_hz: tuple[float, ...] = ()
        self.history: deque[Transmission] = deque(maxlen=history_size)
        self.stats = ReceptionStats()
        self._active: dict[tuple[str, int], Transmission] = {}  # (GUID d'origine, fréquence en Hz)
        self._subs: list[Subscription] = []
        self._ids = itertools.count(1)
        self._sweeper: asyncio.Task | None = None
        # Clients virtuels (étape c) : GUID → état SRClientBase, et ceux que le serveur connaît déjà.
        self._virtual: dict[str, dict] = {}
        self._declared: set[str] = set()
        self._virtual_lock = asyncio.Lock()
        # Paquets de la radio du site déjà enregistrés à l'émission : (GUID, numéro) → audio
        self._sent: OrderedDict[tuple[str, int], bytes] = OrderedDict()

    # ------------------------------------------------------------------ cycle de vie

    @property
    def connected(self) -> bool:
        return self.conn.connected

    def start(self) -> None:
        self.conn.start()
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._sweep_loop(), name=f"rx-sweep-{self.label}")

    async def close(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
            self._sweeper = None
        await self.conn.close()
        for sub in list(self._subs):
            sub.close()

    async def _sweep_loop(self) -> None:
        period = max(0.02, min(0.1, self.close_after_s / 3))
        while True:
            await asyncio.sleep(period)
            self.sweep()

    # ------------------------------------------------------------------ état public

    def active(self) -> list[Transmission]:
        return sorted(self._active.values(), key=lambda t: t.started_at)

    def busy(self, freq_hz: float) -> bool:
        """Quelqu'un d'autre que la passerelle parle sur cette fréquence (à 500 Hz près, comme SRS)."""
        return any(freq_close_enough(t.frequency_hz, freq_hz) for t in self._active.values())

    def busy_frequencies(self) -> list[float]:
        return sorted({t.frequency_hz for t in self._active.values()})

    def subscribe(
        self, frequencies_hz: Iterable[float], maxsize: int | None = None, include_own: bool = False
    ) -> Subscription:
        """Abonne aux paquets de ces fréquences (Hz). `include_own` : recevoir aussi ceux de la passerelle."""
        sub = Subscription(self, frequencies_hz, maxsize or self.queue_size, include_own)
        self._subs.append(sub)
        return sub

    def _unsubscribe(self, sub: Subscription) -> None:
        with contextlib.suppress(ValueError):
            self._subs.remove(sub)

    @property
    def subscriptions(self) -> int:
        return len(self._subs)

    # ------------------------------------------------------------------ clients virtuels (étape c)

    @property
    def virtual_clients(self) -> int:
        return len(self._virtual)

    async def declare_virtual(self, state: dict) -> None:
        """Déclare ou met à jour un client virtuel porté par la connexion d'écoute.

        SRS 2.4.1.0 (`ServerSync.HandleGatewayClientUpdate`) ne garde que la première version d'un client
        virtuel : un `GATEWAY_CLIENT_FULL_UPDATE` sur un GUID connu rediffuse les anciennes radios. Pour
        changer ses radios ou sa coalition, on le retire puis on le déclare à nouveau.
        Sans connexion, l'état est gardé et part à la (re)connexion.
        """
        guid = state["ClientGuid"]
        async with self._virtual_lock:
            self._virtual[guid] = state
            if not self.conn.connected:
                return
            try:
                if guid in self._declared:
                    await self.conn.send_message(MsgType.GATEWAY_CLIENT_DISCONNECT, _without_radios(state))
                    self._declared.discard(guid)
                await self.conn.send_message(MsgType.GATEWAY_CLIENT_FULL_UPDATE, state)
                self._declared.add(guid)
            except NotConnected:
                pass  # la reconnexion le redéclarera

    async def remove_virtual(self, guid: str) -> None:
        async with self._virtual_lock:
            state = self._virtual.pop(guid, None)
            if state is None or guid not in self._declared:
                return
            self._declared.discard(guid)
            with contextlib.suppress(NotConnected):
                await self.conn.send_message(MsgType.GATEWAY_CLIENT_DISCONNECT, _without_radios(state))

    async def _redeclare_virtual(self) -> None:
        """Nouvelle session TCP : le serveur a oublié les clients virtuels de la précédente."""
        async with self._virtual_lock:
            self._declared.clear()
            for guid, state in list(self._virtual.items()):
                await self.conn.send_message(MsgType.GATEWAY_CLIENT_FULL_UPDATE, state)
                self._declared.add(guid)
        if self._virtual:
            log.info("[%s] %d client(s) web redéclaré(s)", self.label, len(self._virtual))

    # ------------------------------------------------------------------ annuaire (TCP)

    def _on_message(self, msg: dict) -> None:
        t = msg["MsgType"]
        if t in (MsgType.SYNC, MsgType.SERVER_SETTINGS) and isinstance(msg.get("ServerSettings"), dict):
            self._read_settings(msg["ServerSettings"])
        if t == MsgType.SYNC:
            clients = msg.get("Clients")
            if isinstance(clients, list):
                self.directory.clear()
                for c in clients:
                    self._upsert(c)
        elif t in (MsgType.UPDATE, MsgType.RADIO_UPDATE):
            self._upsert(msg.get("Client"))
        elif t == MsgType.CLIENT_DISCONNECT:
            c = msg.get("Client")
            if isinstance(c, dict):
                self.directory.pop(c.get("ClientGuid"), None)
        self._check_pilots()

    def _read_settings(self, settings: dict) -> None:
        """Réglages du serveur qui décident de ce qu'un client entend : sécurité par coalition et fréquences
        « lobby », entendues de tous (`UDPVoiceRouter.GenerateOutgoingPacket`). Valeurs en texte."""
        security = settings.get("COALITION_AUDIO_SECURITY")
        if security is not None:
            self.coalition_security = str(security).strip().lower() == "true"
        lobby = settings.get("GLOBAL_LOBBY_FREQUENCIES")
        if lobby is not None:
            freqs = []
            for part in str(lobby).split(","):
                with contextlib.suppress(ValueError):
                    freqs.append(float(part) * 1e6)
            self.lobby_frequencies_hz = tuple(freqs)

    def hears(self, listener_coalition: int, heard: Heard) -> bool:
        """Un client normal de cette coalition entendrait-il ce paquet, côté coalition ? Oui si la sécurité
        par coalition est coupée (serveurs VEAF) ; sinon sa coalition seule, sauf sur fréquence « lobby »."""
        if not self.coalition_security or heard.coalition == listener_coalition:
            return True
        return any(freq_close_enough(f, g) for f in heard.frequencies_hz for g in self.lobby_frequencies_hz)

    def _upsert(self, c) -> None:
        if not isinstance(c, dict) or not isinstance(guid := c.get("ClientGuid"), str):
            return
        name = c.get("Name")
        coalition = c.get("Coalition")
        peer = _Peer(name if isinstance(name, str) else "", coalition if isinstance(coalition, int) else 0)
        old = self.directory.get(guid)
        # `GatewayClient` n'est vrai que dans le SYNC : le serveur ne le recopie pas dans les RADIO_UPDATE
        # qu'il rediffuse (`ServerSync.SendFullRadioUpdate`). Un client vu passerelle le reste.
        peer.gateway_client = c.get("GatewayClient") is True or (old is not None and old.gateway_client)
        seat = c.get("Seat")
        peer.seat = seat if isinstance(seat, int) and not isinstance(seat, bool) else 0
        radio_info = c.get("RadioInfo")
        if isinstance(radio_info, dict):
            unit, unit_id = radio_info.get("unit"), radio_info.get("unitId")
            peer.unit = unit if isinstance(unit, str) else ""
            peer.unit_id = unit_id if isinstance(unit_id, int) and not isinstance(unit_id, bool) else 0
            peer.radios = _read_radios(radio_info)
            peer.transponder = _read_transponder(radio_info)
        elif old is not None:
            # UPDATE : métadonnées seules, le serveur a retiré les radios du message
            peer.unit, peer.unit_id, peer.radios = old.unit, old.unit_id, old.radios
            peer.transponder = old.transponder
        self.directory[guid] = peer

    # ------------------------------------------------------------------ pilotes suivables

    def _in_aircraft(self, guid: str, peer: _Peer) -> bool:
        """Un humain dans un avion ; ni la passerelle (écoute, TTS, clients web), ni un client externe, ni une
        place sans avion (spectateur, commandant…)."""
        return (
            guid not in self.own_guids
            and guid not in self._virtual
            and not peer.gateway_client
            and bool(peer.unit)
            and peer.unit not in _NOT_A_PILOT
            and 0 < peer.unit_id < _SLOT_UNIT_ID
            and peer.unit_id != UNIT_ID
        )

    def _followable(self, guid: str, peer: _Peer) -> bool:
        """Un pilote humain dans un avion (`_in_aircraft`), avec au moins une radio AM ou FM réglée."""
        return self._in_aircraft(guid, peer) and bool(peer.radios)

    def transponders(self) -> list[dict]:
        """Les transpondeurs allumés, un par avion (`unit_id`, l'identifiant d'objet DCS de l'avion), avec les
        noms SRS de son équipage. Dans un biplace, comme l'export LotATC de SRS (`ServerState.cs`) : le
        transpondeur du siège avant, celui de l'arrière dans un F-14 (le RIO le règle)."""
        crews: dict[int, list[_Peer]] = {}
        for guid, peer in sorted(self.directory.items()):
            if self._in_aircraft(guid, peer):
                crews.setdefault(peer.unit_id, []).append(peer)
        out = []
        for unit_id, crew in crews.items():
            crew.sort(key=lambda p: (p.seat, p.name.casefold()))
            chosen = crew[0]
            if chosen.unit.startswith("F-14"):
                chosen = next((p for p in crew if p.seat > 0), chosen)
            if chosen.transponder is None:
                continue
            out.append(
                {
                    "unit_id": unit_id,
                    "unit": chosen.unit,
                    "names": [p.name for p in crew],
                    "coalition": chosen.coalition,
                    **chosen.transponder.as_dict(),
                }
            )
        out.sort(key=lambda t: t["unit_id"])
        return out

    def pilots(self, guards_mhz: Iterable[float] | None = None, max_radios: int | None = None) -> list[dict]:
        """Les pilotes qu'un client web peut suivre, par coalition (bleus, rouges, neutres) puis par nom.

        Avec `guards_mhz` et `max_radios` (ceux du client web), chaque liste de radios se reprend telle quelle
        dans un `tune` : au plus `max_radios` radios, et une veille seulement sur une radio AM réglée sur
        l'une des gardes listées (sinon `guard_mhz` vaut None) ; une veille FM (40,5 MHz de l'ARC-182) ou
        hors des gardes ferait refuser tout le réglage.
        """
        guards = None if guards_mhz is None else tuple(guards_mhz)

        def radios(peer: _Peer) -> list[dict]:
            listed = [r.as_dict() for r in peer.radios[:max_radios]]
            if guards is not None:
                for r in listed:
                    g = r["guard_mhz"]
                    known = g is not None and any(abs(g - x) <= 0.001 for x in guards)
                    if g is not None and (r["modulation"] != "AM" or not known):
                        r["guard_mhz"] = None
            return listed

        found = [(g, p) for g, p in self.directory.items() if self._followable(g, p)]
        found.sort(key=lambda gp: ({2: 0, 1: 1}.get(gp[1].coalition, 2), gp[1].name.casefold(), gp[0]))
        return [
            {
                "id": guid,
                "name": peer.name,
                "coalition": peer.coalition,
                "unit": peer.unit,
                "radios": radios(peer),
            }
            for guid, peer in found
        ]

    def _check_pilots(self) -> None:
        """Change `pilots_version` quand la liste des pilotes suivables change (pas sur un mouvement)."""
        signature = tuple(
            (g, p.name, p.coalition, p.unit, p.radios)
            for g, p in sorted(self.directory.items())
            if self._followable(g, p)
        )
        if signature != self._pilots_signature:
            self._pilots_signature = signature
            self.pilots_version += 1

    # ------------------------------------------------------------------ voix (UDP)

    def _on_voice(self, raw: bytes) -> None:
        self.ingest(raw, time.monotonic(), time.time())

    def ingest(self, raw: bytes, now: float, wall: float) -> None:
        """Traite un paquet voix reçu. `now` : horloge monotone ; `wall` : horloge murale."""
        self.stats.packets += 1
        try:
            pkt = VoicePacket.decode(raw)
        except ProtocolError as e:
            self.stats.invalid += 1
            log.debug("[%s] paquet voix illisible : %s", self.label, e)
            return
        own = pkt.origin_guid in self.own_guids or pkt.sender_guid in self.own_guids
        if own:
            self.stats.own += 1
        idx = [
            i
            for i, (f, m) in enumerate(zip(pkt.frequencies, pkt.modulations, strict=True))
            if f > 0 and m not in _SKIPPED_MODULATIONS
        ]
        if not idx or not pkt.audio:
            self.stats.skipped += 1
            return
        peer = self.directory.get(pkt.origin_guid)
        name, coalition = (peer.name or None, peer.coalition) if peer else (None, None)
        if not own:
            for i in idx:
                self._track(pkt, i, name, coalition, now, wall)
        # La radio du site s'enregistre à l'émission (`record_outgoing`) : son éventuel retour est écarté,
        # s'il reprend à l'identique un paquet réellement envoyé : GUID, numéro et audio (un GUID copié ne
        # suffit pas à échapper à l'enregistrement).
        if self.recorder is not None and self._sent.get((pkt.origin_guid, pkt.packet_number)) != pkt.audio:
            in_aircraft = peer is not None and self._in_aircraft(pkt.origin_guid, peer)
            for i in idx:
                self.recorder.feed(
                    self.srs_port, pkt.origin_guid, pkt.frequencies[i], pkt.modulations[i],
                    pkt.encryptions[i], pkt.packet_number, pkt.audio, name, coalition,
                    KIND_GATEWAY if own else KIND_SRS, now, wall, self.close_after_s,
                    unit=peer.unit if in_aircraft else None,
                    unit_id=peer.unit_id if in_aircraft else None,
                )  # fmt: skip
        if self._subs:
            self._fan_out(pkt, idx, name, coalition, own, wall)

    def record_outgoing(
        self, pkt: VoicePacket, sender: str, coalition: int, site_user: str, now: float, wall: float
    ) -> None:
        """Enregistre un paquet de la radio du site, au moment où la passerelle l'envoie (D6)."""
        if self.recorder is None:
            return
        self._sent[(pkt.origin_guid, pkt.packet_number)] = pkt.audio
        if len(self._sent) > 2000:  # 80 s de voix d'un utilisateur web : un retour arrive bien avant
            self._sent.popitem(last=False)
        for f, m, e in zip(pkt.frequencies, pkt.modulations, pkt.encryptions, strict=True):
            self.recorder.feed(
                self.srs_port, pkt.origin_guid, f, m, e, pkt.packet_number, pkt.audio, sender, coalition,
                KIND_WEB, now, wall, self.close_after_s, site_user=site_user,
            )  # fmt: skip

    def _track(self, pkt: VoicePacket, i: int, name: str | None, coalition: int | None, now, wall) -> None:
        freq = pkt.frequencies[i]
        key = (pkt.origin_guid, round(freq))
        tx = self._active.get(key)
        if tx is not None and now - tx.last_seen > self.close_after_s:
            self._close(key, tx)  # le balayage n'est pas encore passé : le silence a déjà fini la précédente
            tx = None
        if tx is None:
            tx = Transmission(
                id=next(self._ids),
                origin_guid=pkt.origin_guid,
                frequency_hz=freq,
                modulation=pkt.modulations[i],
                encryption=pkt.encryptions[i],
                sender_name=name,
                coalition=coalition,
                started_at=wall,
                last_at=wall,
                last_seen=now,
            )
            self._active[key] = tx
            self.stats.transmissions += 1
            log.debug(
                "[%s] début de transmission %d : %s sur %.3f %s",
                self.label, tx.id, name or pkt.origin_guid, freq / 1e6, _modulation_name(tx.modulation),
            )  # fmt: skip
        else:
            tx.packets += 1
            tx.last_at = wall
            tx.last_seen = now
            if tx.sender_name is None and name is not None:  # l'annuaire est arrivé après le premier paquet
                tx.sender_name, tx.coalition = name, coalition

    def _fan_out(self, pkt: VoicePacket, idx: list[int], name, coalition, own: bool, wall: float) -> None:
        for sub in self._subs:
            if own and not sub.include_own:
                continue
            hit = [i for i in idx if sub.matches(pkt.frequencies[i])]
            if hit:
                sub.push(
                    Heard(
                        srs_port=self.srs_port,
                        received_at=wall,
                        frequencies_hz=tuple(pkt.frequencies[i] for i in hit),
                        modulations=tuple(pkt.modulations[i] for i in hit),
                        encryptions=tuple(pkt.encryptions[i] for i in hit),
                        origin_guid=pkt.origin_guid,
                        sender_guid=pkt.sender_guid,
                        sender_name=name,
                        coalition=coalition,
                        packet_number=pkt.packet_number,
                        retransmit=pkt.retransmit,
                        own=own,
                        opus=pkt.audio,
                    )
                )

    # ------------------------------------------------------------------ fermeture sur silence

    def sweep(self, now: float | None = None) -> None:
        """Ferme les transmissions sans paquet depuis `close_after_s`."""
        now = time.monotonic() if now is None else now
        for key, tx in list(self._active.items()):
            if now - tx.last_seen > self.close_after_s:
                self._close(key, tx)
        if self.recorder is not None:
            self.recorder.sweep(self.srs_port, now, self.close_after_s)

    def _close(self, key, tx: Transmission) -> None:
        del self._active[key]
        tx.ended_at = tx.last_at + FRAME_MS / 1000  # le dernier paquet porte encore 40 ms de voix
        self.history.append(tx)
        log.debug(
            "[%s] fin de transmission %d : %d paquets, %.1f s",
            self.label, tx.id, tx.packets, tx.ended_at - tx.started_at,
        )  # fmt: skip


def _without_radios(state: dict) -> dict:
    """Le client SRS retire un client virtuel par un message sans radios (`TCPClientHandler`)."""
    return {k: v for k, v in state.items() if k != "RadioInfo"}
