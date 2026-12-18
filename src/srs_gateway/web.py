"""Client web (étape c) : tickets, une session WebSocket par utilisateur, un client virtuel SRS par session.

Chaîne (`docs/ETUDE.md`, §7 ; contrat dans `docs/API.md`, « Ajout du 2026-12-07 (quinquies) ») :

- le backend du site demande un ticket (`POST /web/tickets`, clé `site`) qui porte l'identité et les droits ;
- le navigateur ouvre le WebSocket avec ce ticket, à usage unique et court ;
- la passerelle déclare un client virtuel « WEB <pseudo> » sur la connexion d'écoute du serveur SRS ;
- descente : les paquets Opus des fréquences réglées, tels quels, sans décodage ;
- montée : les trames Opus de 40 ms du navigateur, mises en paquet SRS au nom du client virtuel.

Ce module ne connaît pas Starlette : une session parle à un `Socket` (envoi de texte et d'octets), ce qui la
rend testable sans serveur HTTP.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import re
import secrets
import struct
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from starlette.websockets import WebSocketDisconnect, WebSocketDisconnected

from .config import WebConfig
from .protocol import (
    UNIT_ID,
    Modulation,
    VoicePacket,
    client_state,
    freq_close_enough,
    mhz_to_hz,
    short_guid,
)
from .receiver import Heard, ServerReceiver, Subscription, SubscriptionClosed
from .srs_client import NotConnected

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- format binaire

FRAME_VOICE = 1
FRAME_VOICE_MULTI = 2
DOWN_HEADER = struct.Struct("<BHII")  # type 1, masque des radios, n° d'émetteur, n° de paquet (32 bits bas)
# Type 2 : en plus, les radios qui l'entendent sur leur veille de garde ; envoyé seulement quand ce masque
# n'est pas vide (un navigateur qui ne règle aucune veille ne reçoit que des trames de type 1).
DOWN_GUARD_HEADER = struct.Struct("<BHHII")  # type 2, radios, radios sur la garde, émetteur, n° de paquet
UP_HEADER = struct.Struct("<BB")  # type 1, indice de la radio (ancien format, gardé pendant le déploiement)
UP_MULTI_HEADER = struct.Struct("<BHH")  # type 2, radios sur leur fréquence, radios sur leur garde
MAX_OPUS_BYTES = 1275  # plus grand paquet Opus (RFC 6716, §3.2.1)

# Fermetures du WebSocket (4000-4999 : codes libres de l'application, RFC 6455 §7.4.2)
CLOSE_TICKET = 4401  # ticket absent, inconnu, déjà servi ou périmé
CLOSE_FULL = 4429  # trop d'utilisateurs web
CLOSE_UNAVAILABLE = 4503  # client web coupé, serveur inconnu ou sans réception
CLOSE_REPLACED = 4409  # le même utilisateur a ouvert une autre session
CLOSE_KICKED = 4410  # coupé par le site (ban radio)
CLOSE_PROTOCOL = 4400  # message illisible
CLOSE_EXPIRED = 4408  # durée maximale de session atteinte : le navigateur redemande un ticket
CLOSE_SHUTDOWN = 1001

# Le ticket arrive dans le premier message du WebSocket, jamais dans l'URL (journaux des relais HTTP).
AUTH_TIMEOUT_S = 5.0

TX_GAP_S = 0.3  # silence montant qui termine une émission (comme la fermeture d'une transmission)
TX_BURST = 10  # trames d'avance tolérées au-delà de 25 par seconde (à-coups du réseau)
DEDUP_SIZE = 512  # (GUID d'origine, n° de paquet) déjà relayés, par session
# Chaque redéclaration (retrait puis déclaration) est diffusée à tous les pilotes du serveur : au plus une
# toutes les 5 s par session ; les réglages faits entre-temps partent ensemble dans la suivante.
REDECLARE_MIN_S = 5.0
# Entre deux listes `pilots` à une même session : une molette tournée dans le cockpit fait plusieurs
# RADIO_UPDATE par seconde, chacun pour toutes les sessions. Le dernier état part à la fin de la fenêtre
# (boucle de `pump`).
PILOTS_MIN_INTERVAL_S = 1.0

# Le navigateur quitte sans prévenir : un envoi en cours lève l'une de ces exceptions.
DISCONNECTED = (WebSocketDisconnect, WebSocketDisconnected, OSError)

_TICKET_IN_URL = re.compile(r"(ticket=)[^&\s\"']+")


def _mask(value: object) -> object:
    return _TICKET_IN_URL.sub(r"\1***", value) if isinstance(value, str) else value


class TicketFilter(logging.Filter):
    """Masque le ticket des URL dans les journaux d'uvicorn (« "WebSocket /web/ws?ticket=…" [accepted] »).

    Les arguments restent un tuple : le formateur de `uvicorn.access` les déballe un par un.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _mask(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_mask(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _mask(v) for k, v in record.args.items()}
        return True


def uvicorn_log_config() -> dict:
    """Configuration de journaux d'uvicorn, avec `TicketFilter` sur tous ses handlers."""

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["ticket"] = {"()": TicketFilter}
    for handler in config["handlers"].values():
        handler.setdefault("filters", []).append("ticket")
    return config


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
_USER_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class WebError(Exception):
    """Refus d'un ticket ou d'une session ; `status` : code HTTP du refus de ticket."""

    def __init__(self, status: int, message: str, close_code: int = CLOSE_UNAVAILABLE):
        super().__init__(message)
        self.status = status
        self.close_code = close_code


def clean_nickname(nickname: str, limit: int) -> str:
    return _CONTROL.sub(" ", nickname).strip()[:limit].strip()


# --------------------------------------------------------------------------- tickets


@dataclass(frozen=True)
class Ticket:
    """Ce que le site affirme de l'utilisateur, pour une session sur un serveur SRS."""

    user: str  # identifiant stable côté site (une session par utilisateur)
    nickname: str
    srs_port: int
    transmit: bool  # droit d'émettre
    guard: bool  # droit d'émettre sur la garde
    tx_per_minute: int  # émissions par minute ; 0 = sans limite
    client: str  # client de l'API qui a demandé le ticket (journaux)
    expires_at: float  # horloge monotone


class TicketStore:
    """Tickets à usage unique, gardés en mémoire jusqu'à leur expiration."""

    def __init__(self, ttl_s: float, max_pending: int = 1000, clock: Callable[[], float] = time.monotonic):
        self.ttl_s = ttl_s
        self.max_pending = max_pending
        self._clock = clock
        self._tickets: OrderedDict[str, Ticket] = OrderedDict()

    def issue(self, **fields) -> tuple[str, Ticket]:
        self._prune()
        while len(self._tickets) >= self.max_pending:
            self._tickets.popitem(last=False)  # le plus ancien part : un site trop bavard ne bloque rien
        ticket = Ticket(expires_at=self._clock() + self.ttl_s, **fields)
        token = secrets.token_urlsafe(32)
        self._tickets[token] = ticket
        return token, ticket

    def consume(self, token: str | None) -> Ticket | None:
        if not token:
            return None
        ticket = self._tickets.pop(token, None)
        if ticket is None or ticket.expires_at < self._clock():
            return None
        return ticket

    def revoke(self, user: str) -> None:
        """Retire les tickets pas encore servis d'un utilisateur (coupé par le site)."""
        for token in [t for t, k in self._tickets.items() if k.user == user]:
            del self._tickets[token]

    def _prune(self) -> None:
        now = self._clock()
        for token in [t for t, k in self._tickets.items() if k.expires_at < now]:
            del self._tickets[token]

    def __len__(self) -> int:
        return len(self._tickets)


# --------------------------------------------------------------------------- session


class Socket(Protocol):
    """Ce que la session attend du WebSocket (Starlette en vrai, un faux en test)."""

    async def send_text(self, data: str) -> None: ...

    async def send_bytes(self, data: bytes) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


@dataclass
class Radio:
    freq_hz: float
    modulation: int
    guard_hz: float | None = None  # veille de la garde (`secFreq` de SRS) : écoutée en plus de `freq_hz`

    def as_dict(self) -> dict:
        return {
            "freq_mhz": round(self.freq_hz / 1e6, 6),
            "modulation": Modulation(self.modulation).name,
            "guard_mhz": None if self.guard_hz is None else round(self.guard_hz / 1e6, 6),
        }


def bits(mask: int) -> list[int]:
    return [i for i in range(mask.bit_length()) if mask >> i & 1]


@dataclass
class WebStats:
    down_packets: int = 0
    down_bytes: int = 0
    up_packets: int = 0
    up_dropped: int = 0  # trames montantes refusées (droit, garde, débit, durée…)
    transmissions: int = 0


@dataclass
class _Tx:
    main: int  # masque des radios qui émettent sur leur fréquence
    guard: int  # masque des radios qui émettent sur leur fréquence de garde
    started: float
    last: float
    # Fréquences et modulations figées au début de l'émission, contrôles faits (vide : refusée)
    targets: tuple[tuple[float, int], ...] = ()
    frames: int = 0
    denied: str | None = None  # émission refusée : ses trames sont jetées jusqu'au relâchement

    @property
    def radios(self) -> int:
        return self.main | self.guard


class WebSession:
    """Un utilisateur web sur un serveur SRS : son client virtuel, son abonnement, ses émissions."""

    def __init__(
        self,
        hub: WebHub,
        ticket: Ticket,
        receiver: ServerReceiver,
        socket: Socket,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.hub = hub
        self.ticket = ticket
        self.receiver = receiver
        self.socket = socket
        self.config = hub.config
        self._clock = clock
        self.guid = short_guid()
        self.callsign = f"{self.config.callsign_prefix}{ticket.nickname}"[: hub.max_name_chars]
        self.coalition = 0
        self.radios: list[Radio] = []
        self.opened_at = time.time()
        self.stats = WebStats()
        self.subscription: Subscription = receiver.subscribe([], include_own=True)
        self.packet_number = 1
        self._speakers: dict[str, int] = {}  # GUID d'origine → n° d'émetteur
        self._speaker_names: dict[int, tuple[str | None, int | None]] = {}
        self._seen: OrderedDict[tuple[str, int], None] = OrderedDict()
        self._tx: _Tx | None = None
        self._tx_starts: deque[float] = deque()  # débuts d'émission de la dernière minute
        self._tokens = float(TX_BURST)
        self._tokens_at = clock()
        self._declare_task: asyncio.Task | None = None
        self._declared_at = -REDECLARE_MIN_S  # horloge de la dernière déclaration
        self._closed = False
        self.expired = False  # durée maximale atteinte : fermeture imminente
        self._pilots_sent = -1  # `pilots_version` de la réception à la dernière liste envoyée
        self._pilots_sent_at = -PILOTS_MIN_INTERVAL_S  # horloge du dernier envoi

    # ------------------------------------------------------------------ cycle de vie

    def state(self) -> dict:
        """État SRS du client virtuel : ses radios réglées, sans position (entendu partout)."""
        st = client_state(self.guid, self.callsign, self.coalition)
        radios = st["RadioInfo"]["radios"]
        for i, radio in enumerate(self.radios):
            # secFreq 1.0 : pas de veille, comme les radios sans garde de SRS (`awacs-radios.json`)
            sec = radio.guard_hz if radio.guard_hz is not None else 1.0
            radios[i + 1].update(freq=radio.freq_hz, modulation=radio.modulation, secFreq=sec)
        st["RadioInfo"]["unit"] = "WEB"
        st["GatewayClient"] = True
        return st

    async def start(self) -> None:
        # Déclaration sans radio : elle n'arme pas l'espacement, le premier réglage part aussitôt.
        await self.receiver.declare_virtual(self.state())
        await self.send_json(
            {
                "type": "hello",
                "callsign": self.callsign,
                "srs_port": self.ticket.srs_port,
                "transmit": self.ticket.transmit,
                "guard": self.ticket.guard,
                "guard_frequencies_mhz": list(self.config.guard_frequencies_mhz),
                "max_radios": self.config.max_radios,
                "max_tx_s": self.config.max_tx_s,
                "max_tx_frequencies": self.config.max_tx_frequencies,
                "protocol": 3,
                "max_session_s": self.config.max_session_s,
                "tx_per_minute": self.ticket.tx_per_minute,
                "connected": self.receiver.connected,
            }
        )
        await self.send_pilots()

    async def send_pilots(self) -> None:
        """Envoie la liste des pilotes suivables si elle a changé depuis le dernier envoi (protocole 3), au
        plus une fois par `PILOTS_MIN_INTERVAL_S` : un changement retenu part au passage suivant de `pump`.
        """
        version = self.receiver.pilots_version
        if version == self._pilots_sent or self._clock() - self._pilots_sent_at < PILOTS_MIN_INTERVAL_S:
            return
        self._pilots_sent = version
        self._pilots_sent_at = self._clock()
        pilots = self.receiver.pilots(self.config.guard_frequencies_mhz, self.config.max_radios)
        await self.send_json({"type": "pilots", "pilots": pilots})

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.subscription.close()
        if self._declare_task is not None:
            self._declare_task.cancel()
        self._end_tx()
        await self.receiver.remove_virtual(self.guid)

    async def send_json(self, msg: dict) -> None:
        await self.socket.send_text(json.dumps(msg, ensure_ascii=False, separators=(",", ":")))

    # ------------------------------------------------------------------ descente

    async def pump(self) -> None:
        """Relaie les paquets de l'abonnement vers le navigateur, jusqu'à la fermeture."""
        connected = self.receiver.connected
        while True:
            try:
                heard = await asyncio.wait_for(self.subscription.get(), 1.0)
            except TimeoutError:
                heard = None
            except SubscriptionClosed:
                return
            if self.receiver.connected != connected:
                connected = self.receiver.connected
                await self.send_json({"type": "status", "connected": connected})
            # Un pilote suivi a changé de fréquence : le navigateur le sait une à deux secondes après
            await self.send_pilots()
            if heard is not None:
                await self.relay(heard)

    async def relay(self, heard: Heard) -> None:
        if heard.origin_guid == self.guid or heard.sender_guid == self.guid:
            return  # sa propre voix
        key = (heard.origin_guid, heard.packet_number)
        if key in self._seen:
            return  # même paquet retransmis par un second relais
        self._seen[key] = None
        if len(self._seen) > DEDUP_SIZE:
            self._seen.popitem(last=False)
        mask, guard = self.radio_mask(heard)
        if not mask:
            return
        speaker = self._speakers.get(heard.origin_guid)
        if speaker is None:
            speaker = self._speakers[heard.origin_guid] = len(self._speakers) + 1
        if self._speaker_names.get(speaker) != (heard.sender_name, heard.coalition):
            self._speaker_names[speaker] = (heard.sender_name, heard.coalition)
            await self.send_json(
                {"type": "speaker", "id": speaker, "name": heard.sender_name, "coalition": heard.coalition}
            )
        number = heard.packet_number & 0xFFFFFFFF
        if guard:
            frame = DOWN_GUARD_HEADER.pack(FRAME_VOICE_MULTI, mask, guard, speaker, number) + heard.opus
        else:
            frame = DOWN_HEADER.pack(FRAME_VOICE, mask, speaker, number) + heard.opus
        self.stats.down_packets += 1
        self.stats.down_bytes += len(frame)
        await self.socket.send_bytes(frame)

    def radio_mask(self, heard: Heard) -> tuple[int, int]:
        """Radios de l'utilisateur qui entendent ce paquet, et parmi elles celles qui l'entendent sur leur
        veille de garde. Comme SRS (`PlayerRadioInfoBase.CanHearTransmission`) : une seule radio par
        segment, la première par index qui l'entend, sur sa fréquence (à 500 Hz près, même modulation) ou
        sinon sur sa garde (à 500 Hz près, sans regarder la modulation) ; en clair seulement. Un appel sur la
        garde n'est donc joué qu'une fois, même si plusieurs radios la veillent.
        Comme SRS (`IRL_RADIO_TX`), les radios qui émettent n'entendent rien."""
        if not self.receiver.hears(self.coalition, heard):
            return 0, 0  # sécurité par coalition : un client de cette coalition ne l'entendrait pas
        guard = 0
        transmitting = self._tx.radios if self._tx is not None and self._tx.denied is None else 0
        segments = [  # (fréquence, modulation) des segments en clair
            (f, m)
            for f, m, e in zip(heard.frequencies_hz, heard.modulations, heard.encryptions, strict=True)
            if e == 0
        ]
        main = 0
        for f, m in segments:
            for i, radio in enumerate(self.radios):
                if transmitting >> i & 1:
                    continue
                if m == radio.modulation and freq_close_enough(f, radio.freq_hz):
                    main |= 1 << i
                    break
                if radio.guard_hz is not None and freq_close_enough(f, radio.guard_hz):
                    guard |= 1 << i
                    break
        # Une radio qui entend un segment sur sa fréquence n'est pas « en garde », même si un autre segment
        # du paquet tombe sur sa veille
        mask = main | guard
        return mask, guard & ~main

    # ------------------------------------------------------------------ messages du navigateur

    async def on_text(self, data: str) -> None:
        try:
            msg = json.loads(data)
        except json.JSONDecodeError:
            raise WebError(400, "message JSON illisible", CLOSE_PROTOCOL) from None
        if not isinstance(msg, dict):
            raise WebError(400, "message JSON illisible", CLOSE_PROTOCOL)
        if msg.get("type") == "tune":
            await self.tune(msg)
        else:
            unknown = f"type de message inconnu : {msg.get('type')!r}"
            await self.send_json({"type": "error", "message": unknown})

    async def tune(self, msg: dict) -> None:
        radios_in = msg.get("radios")
        coalition = msg.get("coalition", self.coalition)
        error = None
        radios: list[Radio] = []
        if not isinstance(radios_in, list) or len(radios_in) > self.config.max_radios:
            error = f"radios : une liste de {self.config.max_radios} radios au plus"
        elif coalition not in (0, 1, 2) or isinstance(coalition, bool):
            error = "coalition : 0, 1 ou 2"
        else:
            for r in radios_in:
                freq = r.get("freq_mhz") if isinstance(r, dict) else None
                mod = str(r.get("modulation", "AM")).upper() if isinstance(r, dict) else None
                guard = r.get("guard_mhz") if isinstance(r, dict) else None
                if (
                    not isinstance(freq, int | float)
                    or isinstance(freq, bool)
                    or not 0 < freq < 10000
                    or mod not in ("AM", "FM")
                ):
                    error = "radio : freq_mhz entre 0 et 10000, modulation AM ou FM"
                    break
                if guard is not None and not self._is_guard(guard):
                    listed = ", ".join(f"{g:g}" for g in self.config.guard_frequencies_mhz)
                    error = f"radio : guard_mhz absent, null ou une fréquence de garde ({listed})"
                    break
                if guard is not None and mod != "AM":
                    error = "radio : guard_mhz seulement sur une radio AM (les gardes sont en AM)"
                    break
                radios.append(
                    Radio(mhz_to_hz(freq), int(Modulation[mod]), None if guard is None else mhz_to_hz(guard))
                )
        if error is not None:
            await self.send_json({"type": "error", "message": error})
            return
        self._end_tx()  # la trame suivante ouvre une nouvelle émission, contrôlée sur les nouvelles radios
        self.radios = radios
        self.coalition = coalition
        self.subscription.set_frequencies(
            [r.freq_hz for r in radios] + [r.guard_hz for r in radios if r.guard_hz is not None]
        )
        await self.send_json(
            {"type": "tuned", "coalition": coalition, "radios": [r.as_dict() for r in radios]}
        )
        # Les pilotes voient les radios du client virtuel ; on attend que l'utilisateur ait fini de régler.
        if self._declare_task is not None:
            self._declare_task.cancel()
        self._declare_task = asyncio.create_task(self._declare_later(self.hub.declare_delay_s))

    async def _declare_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        # Pas plus d'une redéclaration par `redeclare_min_s` : la liste des pilotes ne clignote pas.
        await asyncio.sleep(max(0.0, self._declared_at + self.hub.redeclare_min_s - self._clock()))
        # Pas pendant qu'il parle : le retrait du client virtuel coupe sa voix chez les pilotes.
        while self._tx is not None and not self._closed:  # noqa: ASYNC110 (fin d'émission sans événement)
            await asyncio.sleep(0.2)
        if not self._closed:
            self._declared_at = self._clock()
            await self.receiver.declare_virtual(self.state())

    # ------------------------------------------------------------------ montée

    async def on_bytes(self, data: bytes) -> None:
        if len(data) > UP_HEADER.size and data[0] == FRAME_VOICE:
            main, guard = 1 << data[1], 0
            opus = data[UP_HEADER.size :]
        elif len(data) > UP_MULTI_HEADER.size and data[0] == FRAME_VOICE_MULTI:
            _, main, guard = UP_MULTI_HEADER.unpack_from(data)
            opus = data[UP_MULTI_HEADER.size :]
        else:
            raise WebError(400, "trame binaire illisible", CLOSE_PROTOCOL)
        now = self._clock()
        tx = self._tx
        if tx is not None and (now - tx.last > TX_GAP_S or tx.main != main or tx.guard != guard):
            self._end_tx()
        if self._tx is None:
            tx = self._tx = _Tx(main, guard, now, now)
            denied, radio, targets = self._check_tx(main, guard, len(opus), now)
            if denied is None:
                self._tx_starts.append(now)
                self.stats.transmissions += 1
                tx.targets = targets
                log.info(
                    "Émission web de %s (utilisateur %s) sur %s, serveur %d",
                    self.callsign, self.ticket.user,
                    ", ".join(f"{f / 1e6:.3f} {Modulation(m).name}" for f, m in targets),
                    self.ticket.srs_port,
                )  # fmt: skip
            else:
                tx.denied = denied
                await self.send_json({"type": "tx_denied", "radio": radio, "reason": denied})
        tx = self._tx
        tx.last = now
        if tx.denied is None and now - tx.started > self.config.max_tx_s:
            tx.denied = "too_long"
            log.info("Émission web de %s coupée après %.0f s", self.callsign, self.config.max_tx_s)
            await self.send_json({"type": "tx_denied", "radio": bits(tx.radios)[0], "reason": "too_long"})
        if tx.denied is not None or not self._take_token(now) or len(opus) > MAX_OPUS_BYTES:
            self.stats.up_dropped += 1
            return
        # Un seul paquet pour toutes les fréquences, comme SRS (`UDPClientAudioProcessor.Send`). Ce sont
        # celles du début de l'émission : un réglage pendant l'émission ne la déplace pas.
        packet = VoicePacket(
            audio=opus,
            frequencies=tuple(f for f, _ in tx.targets),
            modulations=tuple(m for _, m in tx.targets),
            encryptions=(0,) * len(tx.targets),
            unit_id=UNIT_ID,
            packet_number=self.packet_number,
            retransmit=0,
            origin_guid=self.guid,
            sender_guid=self.guid,
        )
        self.packet_number += 1
        try:
            self.receiver.conn.send_packet(packet.encode())
        except NotConnected:
            self.stats.up_dropped += 1
            return
        self.receiver.record_outgoing(
            packet, self.callsign, self.coalition, self.ticket.user, time.monotonic(), time.time()
        )
        tx.frames += 1
        self.stats.up_packets += 1

    def _is_guard(self, freq_mhz: object) -> bool:
        return (
            isinstance(freq_mhz, int | float)
            and not isinstance(freq_mhz, bool)
            and any(abs(freq_mhz - g) <= 0.001 for g in self.config.guard_frequencies_mhz)
        )

    def _check_tx(
        self, main: int, guard: int, size: int, now: float
    ) -> tuple[str | None, int, tuple[tuple[float, int], ...]]:
        """Contrôles du début d'une émission : (raison du refus ou None, radio en cause, fréquences retenues).

        Chaque fréquence est contrôlée ; un seul refus refuse toute l'émission."""
        radios = bits(main | guard)
        first = radios[0] if radios else 0
        if not self.ticket.transmit:
            return "no_right", first, ()
        if self.expired:
            return "expired", first, ()
        if not radios:
            return "not_tuned", first, ()
        targets: list[tuple[float, int]] = []
        for i in radios:
            radio = self.radios[i] if i < len(self.radios) else None
            if radio is None or (guard >> i & 1 and radio.guard_hz is None):
                return "not_tuned", i, ()  # radio absente, ou garde demandée sans veille réglée
            wanted = ([radio.freq_hz] if main >> i & 1 else []) + ([radio.guard_hz] if guard >> i & 1 else [])
            for freq_hz in wanted:
                if not self.ticket.guard and self._is_guard(freq_hz / 1e6):
                    return "guard", i, ()
                # Même fréquence et même modulation sur deux radios : un seul segment, comme SRS
                if (freq_hz, radio.modulation) not in targets:
                    targets.append((freq_hz, radio.modulation))
        if len(targets) > self.config.max_tx_frequencies:
            return "too_many", first, ()
        if size > MAX_OPUS_BYTES:
            return "frame_too_big", first, ()
        if not self.receiver.connected:
            return "not_connected", first, ()
        limit = self.ticket.tx_per_minute
        while self._tx_starts and now - self._tx_starts[0] > 60:
            self._tx_starts.popleft()
        if limit > 0 and len(self._tx_starts) >= limit:
            return "rate", first, ()
        return None, first, tuple(targets)

    def _take_token(self, now: float) -> bool:
        """25 trames par seconde, plus `TX_BURST` d'avance : un navigateur ne peut pas inonder SRS."""
        self._tokens = min(float(TX_BURST), self._tokens + (now - self._tokens_at) * 25)
        self._tokens_at = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True

    def _end_tx(self) -> None:
        tx, self._tx = self._tx, None
        if tx is not None and tx.denied is None and tx.frames:
            log.info(
                "Fin d'émission web de %s : %d trames, %.1f s", self.callsign, tx.frames, tx.last - tx.started
            )

    def check_tx_end(self) -> None:
        """Termine l'émission en cours après `TX_GAP_S` sans trame (appelé régulièrement)."""
        if self._tx is not None and self._clock() - self._tx.last > TX_GAP_S:
            self._end_tx()

    def as_dict(self) -> dict:
        return {
            "user": self.ticket.user,
            "callsign": self.callsign,
            "srs_port": self.ticket.srs_port,
            "client": self.ticket.client,
            "transmit": self.ticket.transmit,
            "coalition": self.coalition,
            "radios": [r.as_dict() for r in self.radios],
            "transmitting": self._tx is not None and self._tx.denied is None,
            "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.opened_at)),
            "stats": {
                "down_packets": self.stats.down_packets,
                "down_bytes": self.stats.down_bytes,
                "dropped_down": self.subscription.dropped,
                "up_packets": self.stats.up_packets,
                "up_dropped": self.stats.up_dropped,
                "transmissions": self.stats.transmissions,
            },
        }


# --------------------------------------------------------------------------- registre


@dataclass
class WebHub:
    """Tickets et sessions web de toute la passerelle."""

    config: WebConfig
    receivers: dict[int, ServerReceiver | None]  # srs_port → réception (None : coupée)
    max_name_chars: int = 64
    declare_delay_s: float = 0.5
    redeclare_min_s: float = REDECLARE_MIN_S
    auth_timeout_s: float = AUTH_TIMEOUT_S
    tickets: TicketStore = field(init=False)
    sessions: dict[str, WebSession] = field(init=False, default_factory=dict)  # utilisateur → session

    def __post_init__(self):
        self.tickets = TicketStore(self.config.ticket_ttl_s)

    def _check_server(self, srs_port: int) -> ServerReceiver:
        if not self.config.enabled:
            raise WebError(503, "client web coupé ([web] enabled = false)")
        if srs_port not in self.receivers:
            raise WebError(404, f"srs_port inconnu : {srs_port}")
        receiver = self.receivers[srs_port]
        if receiver is None:
            raise WebError(503, f"réception coupée sur le serveur {srs_port} (receive = false)")
        return receiver

    def _check_room(self, user: str, srs_port: int) -> None:
        """Places libres, sans compter la session que l'utilisateur remplacerait."""
        others = [s for u, s in self.sessions.items() if u != user]
        if len(others) >= self.config.max_sessions:
            raise WebError(429, f"trop d'utilisateurs web ({self.config.max_sessions} au plus)", CLOSE_FULL)
        if sum(s.ticket.srs_port == srs_port for s in others) >= self.config.max_sessions_per_server:
            raise WebError(
                429,
                f"trop d'utilisateurs web sur ce serveur ({self.config.max_sessions_per_server} au plus)",
                CLOSE_FULL,
            )

    def issue_ticket(
        self,
        *,
        user: str,
        nickname: str,
        srs_port: int,
        transmit: bool,
        guard: bool,
        tx_per_minute: int,
        client: str,
    ) -> tuple[str, Ticket]:
        if not _USER_ID.match(user):
            raise WebError(400, "user : 1 à 64 caractères parmi lettres, chiffres, _ . : -")
        name = clean_nickname(nickname, self.max_name_chars - len(self.config.callsign_prefix))
        if not name:
            raise WebError(400, "nickname vide")
        self._check_server(srs_port)
        self._check_room(user, srs_port)
        return self.tickets.issue(
            user=user,
            nickname=name,
            srs_port=srs_port,
            transmit=transmit,
            guard=guard,
            tx_per_minute=tx_per_minute,
            client=client,
        )

    async def open(self, token: str | None, socket: Socket) -> WebSession:
        """Ticket → session ouverte (client virtuel déclaré). Une session déjà ouverte du même utilisateur
        est fermée (code 4409) : un onglet de plus remplace le précédent."""
        ticket = self.tickets.consume(token)
        if ticket is None:
            raise WebError(401, "ticket absent, inconnu, déjà utilisé ou périmé", CLOSE_TICKET)
        receiver = self._check_server(ticket.srs_port)
        self._check_room(ticket.user, ticket.srs_port)
        old = self.sessions.pop(ticket.user, None)
        if old is not None:
            await self._shut(old, CLOSE_REPLACED, "session ouverte ailleurs")
        session = WebSession(self, ticket, receiver, socket)
        self.sessions[ticket.user] = session
        log.info(
            "Client web ouvert : %s (utilisateur %s, client %s) sur le serveur %d, %s",
            session.callsign, ticket.user, ticket.client, ticket.srs_port,
            "écoute et émission" if ticket.transmit else "écoute seule",
        )  # fmt: skip
        try:
            await session.start()
        except BaseException:
            await self.release(session)
            raise
        return session

    async def release(self, session: WebSession) -> None:
        if self.sessions.get(session.ticket.user) is session:
            del self.sessions[session.ticket.user]
        if not session._closed:
            await session.close()
            log.info(
                "Client web fermé : %s, %d paquets reçus, %d émis",
                session.callsign, session.stats.down_packets, session.stats.up_packets,
            )  # fmt: skip

    async def _shut(self, session: WebSession, code: int, reason: str) -> None:
        await self.release(session)
        with contextlib.suppress(Exception):
            await session.socket.close(code, reason)

    async def kick(self, user: str) -> int:
        self.tickets.revoke(user)
        session = self.sessions.get(user)
        if session is None:
            return 0
        log.info("Client web coupé par le site : %s (utilisateur %s)", session.callsign, user)
        await self._shut(session, CLOSE_KICKED, "coupé par le site")
        return 1

    async def close(self) -> None:
        for session in list(self.sessions.values()):
            await self._shut(session, CLOSE_SHUTDOWN, "arrêt de la passerelle")

    def count(self, srs_port: int | None = None) -> int:
        return sum(srs_port is None or s.ticket.srs_port == srs_port for s in self.sessions.values())


async def read_ticket(receive: Callable[[], Awaitable[dict]], delay_s: float) -> str:
    """Premier message du navigateur : `{"type": "auth", "ticket": "…"}`, dans les `delay_s` secondes."""
    refused = WebError(401, "ticket attendu dans le premier message", CLOSE_TICKET)
    try:
        msg = await asyncio.wait_for(receive(), delay_s)
    except TimeoutError:
        raise refused from None
    if msg.get("type") != "websocket.receive" or msg.get("text") is None:
        raise refused
    try:
        data = json.loads(msg["text"])
    except ValueError:
        raise refused from None
    token = data.get("ticket") if isinstance(data, dict) and data.get("type") == "auth" else None
    if not isinstance(token, str) or not token:
        raise refused
    return token


async def run_session(
    hub: WebHub,
    session: WebSession,
    receive: Callable[[], Awaitable[dict]],
) -> None:
    """Boucle d'une session : `receive` rend les messages ASGI du WebSocket (`websocket.receive`)."""

    async def reader() -> None:
        while True:
            msg = await receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes") is not None:
                await session.on_bytes(msg["bytes"])
            elif msg.get("text") is not None:
                await session.on_text(msg["text"])

    async def tx_watch() -> None:
        while True:
            await asyncio.sleep(0.1)
            session.check_tx_end()

    async def expiry() -> None:
        # Le droit n'est vérifié qu'au ticket : une session a une durée maximale, puis le navigateur
        # redemande un ticket au site. On laisse finir l'émission en cours (`max_tx_s` au plus).
        await asyncio.sleep(hub.config.max_session_s)
        session.expired = True  # plus aucune émission ne commence
        # Attente bornée : des trames envoyées sans arrêt ne prolongent pas la session.
        grace = hub.config.max_tx_s + TX_GAP_S
        waited = 0.0
        while session._tx is not None and session._tx.denied is None and waited < grace:
            await asyncio.sleep(0.2)
            waited += 0.2
        log.info("Client web %s : durée maximale de session atteinte", session.callsign)
        raise WebError(401, "session expirée : reconnexion avec un nouveau ticket", CLOSE_EXPIRED)

    tasks = [asyncio.create_task(t) for t in (reader(), session.pump(), tx_watch(), expiry())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebError as e:
        with contextlib.suppress(Exception):
            await session.send_json({"type": "error", "message": str(e)})
            await session.socket.close(e.close_code, str(e)[:120])
    except DISCONNECTED as e:
        # Fermeture brutale du navigateur pendant un envoi : fin ordinaire de la session, pas une erreur.
        log.debug("Client web %s parti pendant un envoi : %r", session.callsign, e)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await hub.release(session)
