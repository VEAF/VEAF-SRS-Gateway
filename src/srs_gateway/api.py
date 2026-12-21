"""API HTTP de la passerelle, selon le contrat figé de l'étape (a) : `docs/API.md`."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile

from .audio import AudioError, decode_file
from .gateway import Gateway, ServerLink
from .mp3 import Mp3Error
from .protocol import Modulation, Position
from .recording import MixBusy
from .transmitter import Message, QueueFull
from .tts import VoiceError
from .web import DISCONNECTED, WebError, read_ticket, run_session

log = logging.getLogger(__name__)

_JSON_OVERHEAD = 16 * 1024  # place pour le reste du JSON autour du texte
_MULTIPART_OVERHEAD = 64 * 1024  # en-têtes multipart et champ meta autour du fichier
# Caractères de contrôle et séparateurs de ligne : remplacés partout, rien ne casse les journaux.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


# --------------------------------------------------------------------------- Modèles


class PositionIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    alt: float = 0.0


class MetaIn(BaseModel):
    """Champs communs à `/say` et `/play`. Les champs inconnus sont ignorés."""

    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")
    srs_port: int = Field(gt=0, lt=65536)
    frequencies: list[Annotated[float, Field(gt=0, lt=10000)]] = Field(min_length=1)
    modulations: list[Literal["AM", "FM"]] = Field(default_factory=lambda: ["AM"], min_length=1)
    coalition: int = Field(default=0, ge=0, le=2)
    name: str | None = None
    position: PositionIn | None = None
    channel: str | None = None

    @field_validator("modulations", mode="before")
    @classmethod
    def _upper(cls, v):
        return [m.strip().upper() if isinstance(m, str) else m for m in v] if isinstance(v, list) else v

    @model_validator(mode="after")
    def _lengths(self):
        if len(self.modulations) not in (1, len(self.frequencies)):
            raise ValueError("modulations : un élément, ou autant que de fréquences")
        return self


class SayIn(MetaIn):
    text: str
    voice: str | None = None


class TicketIn(BaseModel):
    """Demande de ticket du site : qui est l'utilisateur, ce qu'il peut faire (`docs/API.md`, client web)."""

    model_config = ConfigDict(extra="ignore")
    user: str = Field(min_length=1, max_length=64)
    nickname: str = Field(min_length=1, max_length=64)
    srs_port: int = Field(gt=0, lt=65536)
    transmit: bool = False
    guard: bool = False
    tx_per_minute: int = Field(default=0, ge=0, le=1000)


class ClockIn(BaseModel):
    """Heure mission d'un serveur, envoyée par le bot (D8 de FEAT-RADIO-RECORDING-REPLAY)."""

    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")
    srs_port: int = Field(gt=0, lt=65536)
    mission_time_s: float = Field(ge=0)
    paused: bool = False


class SegmentIn(BaseModel):
    """Un morceau de l'heure réelle d'une piste : les émissions qui commencent entre `since` et
    `until` se placent à la seconde `at_s` + (leur début - `since`)."""

    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")
    since: datetime
    until: datetime
    at_s: float


MixFormat = Literal["ogg", "mp3"]
MIX_MEDIA_TYPES = {"ogg": "audio/ogg", "mp3": "audio/mpeg"}
# `none` : la voix brute, telle qu'émise ; `radio` : l'effet radio du client SRS (`radio_effect.py`)
MixEffects = Literal["none", "radio"]


class MixIn(BaseModel):
    """Une piste faite de morceaux de l'heure réelle (`POST /recordings/mix`) : le Tacview d'un serveur
    qui s'est mis en pause, dont l'horloge s'arrête quand l'heure réelle continue."""

    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")
    srs_port: int = Field(gt=0, lt=65536)
    length_s: float = Field(gt=0)
    segments: list[SegmentIn] = Field(min_length=1, max_length=1000)
    frequencies: list[float] | None = None
    coalitions: list[int] | None = None
    format: MixFormat = "ogg"
    effects: MixEffects = "none"


class DeleteIn(BaseModel):
    """Effacement sur demande (D3) : des émissions désignées, ou celles d'une personne."""

    model_config = ConfigDict(extra="ignore")
    ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=10_000)
    sender: str | None = Field(default=None, min_length=1, max_length=64)
    site_user: str | None = Field(default=None, min_length=1, max_length=64)
    srs_port: int | None = Field(default=None, gt=0, lt=65536)
    since: datetime | None = None
    until: datetime | None = None

    @model_validator(mode="after")
    def _someone(self):
        if not self.ids and self.sender is None and self.site_user is None:
            raise ValueError("ids, sender ou site_user requis")
        return self


def _timestamp(value: datetime) -> float:
    """Une heure sans fuseau est en UTC, comme toutes les heures de l'API."""
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()


class KickIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    user: str = Field(min_length=1, max_length=64)


def _errors(e: ValidationError) -> list[dict]:
    # Sans l'entrée : le texte vient parfois d'un marqueur F10, on ne le renvoie pas.
    return [{"loc": list(err["loc"]), "msg": err["msg"]} for err in e.errors(include_url=False)]


def _clean(text: str) -> str:
    return _CONTROL.sub(" ", text).strip()


# --------------------------------------------------------------------------- Application

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _caller(request: Request) -> str:
    """Adresse de l'appelant pour les journaux.

    Derrière nginx-proxy, la dernière adresse de `X-Forwarded-For` : celle que le proxy a vue et ajoutée
    lui-même. Les précédentes viennent de l'appelant, qui peut les inventer. L'adresse du pair suit entre
    parenthèses (« via … »). Sur un appel direct (`127.0.0.1:8090`, réseau Docker), l'en-tête entier vient
    de l'appelant : seule l'adresse du pair est fiable. La passerelle ne sait pas quel pair est le proxy :
    elle donne les deux, sans trancher.
    """
    peer = request.client.host if request.client else "?"
    forwarded = _clean(request.headers.get("x-forwarded-for", "").split(",")[-1])[:64]
    return f"{forwarded} (via {peer})" if forwarded else peer


def check_key(request: Request, key: Annotated[str | None, Depends(_api_key_header)]) -> None:
    """Clé d'API en en-tête `X-API-Key`, vérifiée avant de lire le corps. Attribue la requête à son
    client (`request.state.client`).

    Chaque clé déclarée est comparée en temps constant, toutes à chaque fois : le temps de réponse ne
    dit pas quelle clé ressemble à celle reçue.
    """
    client = None
    if key:
        received = key.encode()
        for candidate in request.app.state.gateway.settings.clients:
            if hmac.compare_digest(received, candidate.key.encode()):
                client = candidate.name
    if client is None:
        log.warning(
            "Refus 401 %s %s depuis %s, client inconnu : %s",
            request.method, request.url.path, _caller(request), "clé fausse" if key else "pas de clé",
        )  # fmt: skip
        raise HTTPException(status_code=401, detail="clé absente ou fausse")
    request.state.client = client


def create_app(gateway: Gateway) -> FastAPI:
    settings = gateway.settings
    limits = settings.limits

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await gateway.start()
        try:
            yield
        finally:
            await gateway.close()

    app = FastAPI(
        title="VEAF SRS Gateway",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.gateway = gateway

    @app.exception_handler(RequestValidationError)
    async def _validation(_request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content={"detail": jsonable(exc.errors())})

    async def read_limited(request: Request, limit: int) -> bytes:
        """Lit le corps sans dépasser `limit` octets ; au-delà : 413, sans tout lire."""
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    raise HTTPException(status_code=413, detail="requête trop grosse")
            except ValueError:
                raise HTTPException(status_code=400, detail="Content-Length invalide") from None
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail="requête trop grosse")
            chunks.append(chunk)
        return b"".join(chunks)

    channel_names = {c.id: c.name for c in settings.channels}

    def target(meta: MetaIn) -> tuple[ServerLink, str]:
        if len(meta.frequencies) > limits.max_frequencies:
            raise HTTPException(status_code=400, detail=f"au plus {limits.max_frequencies} fréquences")
        link = gateway.links.get(meta.srs_port)
        if link is None:
            raise HTTPException(status_code=404, detail=f"srs_port inconnu : {meta.srs_port}")
        channel = meta.channel or settings.default_channel
        if channel not in channel_names:
            raise HTTPException(
                status_code=400, detail=f"canal inconnu (disponibles : {', '.join(channel_names)})"
            )
        return link, channel

    def sender_name(meta: MetaIn, channel: str) -> str:
        """Nom de l'émetteur pour les journaux ; il ne renomme pas la connexion SRS."""
        name = _clean(meta.name or "") or channel_names[channel]
        if len(name) > limits.max_name_chars:
            raise HTTPException(status_code=400, detail=f"nom trop long (au plus {limits.max_name_chars})")
        return name

    def require_ready(link: ServerLink, channel: str) -> None:
        if not link.transmitter.connected(channel):
            raise HTTPException(status_code=503, detail=f"serveur SRS {link.srs_port} non connecté")
        if link.transmitter.pending(channel) >= limits.max_queue:
            raise HTTPException(
                status_code=429,
                detail=f"file pleine : {limits.max_queue} messages du canal {channel} en attente",
            )

    def build_message(request: Request, meta: MetaIn, channel: str, name: str, audio, label: str) -> Message:
        mods = [Modulation[m] for m in meta.modulations]
        if len(mods) == 1:
            mods = mods * len(meta.frequencies)
        position = (
            Position(meta.position.lat, meta.position.lon, meta.position.alt) if meta.position else None
        )
        return Message(
            frequencies_mhz=list(meta.frequencies),
            modulations=mods,
            coalition=meta.coalition,
            name=name,
            position=position,
            audio=audio,
            channel=channel,
            label=label,
            client=request.state.client,
        )

    def accepted(link: ServerLink, message: Message) -> JSONResponse:
        try:
            queued = link.transmitter.submit(message)
        except QueueFull as e:
            raise HTTPException(status_code=429, detail=str(e)) from None
        return JSONResponse(status_code=202, content={"id": message.id, "queued": queued})

    @app.post("/say", dependencies=[Depends(check_key)])
    async def say(request: Request):
        body = await read_limited(request, limits.max_text_chars * 4 + _JSON_OVERHEAD)
        try:
            req = SayIn.model_validate_json(body)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=_errors(e)) from None
        text = _clean(req.text)
        if not text:
            raise HTTPException(status_code=400, detail="texte vide")
        if len(text) > limits.max_text_chars:
            raise HTTPException(status_code=413, detail=f"texte trop long (au plus {limits.max_text_chars})")
        link, channel = target(req)
        name = sender_name(req, channel)
        try:
            voice = gateway.tts.resolve(req.voice)
        except VoiceError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        require_ready(link, channel)

        async def audio():
            return await gateway.tts.synthesize(text, voice)

        return accepted(link, build_message(request, req, channel, name, audio, f"{voice} : {text[:60]}"))

    @app.post("/play", dependencies=[Depends(check_key)])
    async def play(request: Request):
        body = await read_limited(request, limits.max_file_bytes + _MULTIPART_OVERHEAD)

        async def replay():
            return {"type": "http.request", "body": body, "more_body": False}

        try:
            form = await Request(request.scope, replay).form(max_files=1, max_fields=1)
        except Exception as e:  # corps multipart mal formé
            raise HTTPException(status_code=400, detail=f"multipart illisible : {e}") from None
        meta_raw, upload = form.get("meta"), form.get("file")
        if not isinstance(meta_raw, str) or not isinstance(upload, UploadFile):
            raise HTTPException(status_code=400, detail="champs meta (JSON) et file (fichier) requis")
        try:
            meta = MetaIn.model_validate_json(meta_raw)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=_errors(e)) from None
        data = await upload.read()
        if len(data) > limits.max_file_bytes:
            raise HTTPException(
                status_code=413, detail=f"fichier trop gros (au plus {limits.max_file_bytes} octets)"
            )
        link, channel = target(meta)
        name = sender_name(meta, channel)
        require_ready(link, channel)
        try:
            pcm = await decode_file(data, limits.max_audio_seconds)
        except AudioError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None

        async def audio():
            return pcm

        return accepted(
            link,
            build_message(
                request, meta, channel, name, audio, f"fichier {_clean(upload.filename or '')[:80] or '?'}"
            ),
        )

    @app.get("/health", dependencies=[Depends(check_key)])
    async def health():
        return {
            "servers": [
                {
                    "srs_port": link.srs_port,
                    "connected": link.connected,
                    "srs_version": link.server_version,
                    "connections_up": sum(c.connected for c in link.connections),
                    "connections_total": len(link.connections),
                    "receiving": link.receiver.connected if link.receiver else None,
                    "web_sessions": gateway.web.count(link.srs_port),
                }
                for link in gateway.links.values()
            ]
        }

    web = gateway.web

    def require_ticket_client(request: Request) -> str:
        client = request.state.client
        if client not in settings.web.ticket_clients:
            raise HTTPException(status_code=403, detail=f"le client {client} ne peut pas demander de ticket")
        return client

    @app.post("/web/tickets", dependencies=[Depends(check_key)], status_code=201)
    async def web_ticket(request: Request, req: TicketIn):
        client = require_ticket_client(request)
        try:
            token, ticket = web.issue_ticket(
                user=req.user,
                nickname=req.nickname,
                srs_port=req.srs_port,
                transmit=req.transmit,
                guard=req.guard,
                tx_per_minute=req.tx_per_minute,
                client=client,
            )
        except WebError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from None
        return {
            "ticket": token,
            "expires_in": int(settings.web.ticket_ttl_s),
            "callsign": f"{settings.web.callsign_prefix}{ticket.nickname}"[: limits.max_name_chars],
        }

    @app.post("/web/kick", dependencies=[Depends(check_key)])
    async def web_kick(request: Request, req: KickIn):
        require_ticket_client(request)
        return {"closed": await web.kick(req.user)}

    @app.get("/web/sessions", dependencies=[Depends(check_key)])
    async def web_sessions(request: Request, srs_port: int | None = None):
        require_ticket_client(request)
        return {
            "sessions": [
                s.as_dict()
                for s in web.sessions.values()
                if srs_port is None or s.ticket.srs_port == srs_port
            ],
            "max_sessions": settings.web.max_sessions,
            "max_sessions_per_server": settings.web.max_sessions_per_server,
        }

    @app.websocket("/web/ws")
    async def web_socket(websocket: WebSocket):
        # Accepter d'abord : un refus avant l'acceptation n'arrive au navigateur que comme un 403 sans raison.
        # Le ticket vient dans le premier message, pas dans l'URL : les relais HTTP journalisent les URL.
        await websocket.accept()
        try:
            ticket = await read_ticket(websocket.receive, web.auth_timeout_s)
            session = await web.open(ticket, websocket)
        except WebError as e:
            log.info("Client web refusé : %s", e)
            with contextlib.suppress(*DISCONNECTED):
                await websocket.send_json({"type": "error", "message": str(e)})
                await websocket.close(e.close_code, str(e)[:120])
            return
        await run_session(web, session, websocket.receive)

    # ------------------------------------------------------------------ enregistrements (D1 à D8)

    recorder = gateway.recorder
    recording = settings.recording

    def require_recording_client(request: Request) -> None:
        client = request.state.client
        if client not in recording.clients:
            raise HTTPException(
                status_code=403, detail=f"le client {client} ne peut pas lire les enregistrements"
            )

    def recorded_link(srs_port: int) -> bool:
        """Le serveur existe (sinon 404) ; vrai s'il est enregistré."""
        if srs_port not in gateway.links:
            raise HTTPException(status_code=404, detail=f"srs_port inconnu : {srs_port}")
        return recorder is not None and recorder.enabled(srs_port)

    def period(since: datetime, until: datetime, longest: float) -> tuple[float, float]:
        t0, t1 = _timestamp(since), _timestamp(until)
        if t1 <= t0:
            raise HTTPException(status_code=400, detail="until doit suivre since")
        if t1 - t0 > longest:
            raise HTTPException(status_code=400, detail=f"période trop longue (au plus {longest:g} s)")
        return t0, t1

    def frequencies_hz(frequencies: list[float] | None) -> list[float] | None:
        if not frequencies:
            return None
        if len(frequencies) > limits.max_frequencies or not all(0 < f < 10000 for f in frequencies):
            raise HTTPException(
                status_code=400, detail=f"au plus {limits.max_frequencies} fréquences, en MHz"
            )
        return [f * 1e6 for f in frequencies]

    def coalition_set(coalitions: list[int] | None) -> list[int] | None:
        if not coalitions:
            return None
        if not all(c in (0, 1, 2) for c in coalitions):
            raise HTTPException(status_code=400, detail="coalitions : 0 (neutres), 1 (rouges) ou 2 (bleus)")
        return sorted(set(coalitions))

    @app.put("/recordings/clock", dependencies=[Depends(check_key)])
    async def recordings_clock(req: ClockIn):
        """Le bot donne l'heure mission d'un serveur : chaque émission qui commence la garde (D8)."""
        if not recorded_link(req.srs_port):
            return {"srs_port": req.srs_port, "recording": False}
        recorder.mission_clock.report(req.srs_port, req.mission_time_s, req.paused, recorder.clock())
        return {"srs_port": req.srs_port, "recording": True}

    @app.get("/recordings", dependencies=[Depends(check_key)])
    async def recordings_list(
        request: Request,
        srs_port: int,
        since: datetime,
        until: datetime,
        frequencies: Annotated[list[float] | None, Query()] = None,
        coalitions: Annotated[list[int] | None, Query()] = None,
    ):
        """Les émissions enregistrées d'un serveur sur une période (docs/API.md, enregistrement)."""
        require_recording_client(request)
        if not recorded_link(srs_port):
            return {"srs_port": srs_port, "recording": False, "transmissions": []}
        t0, t1 = period(since, until, recording.max_list_s)
        found = await asyncio.to_thread(
            recorder.list, srs_port, t0, t1, frequencies_hz(frequencies), 10_000, coalition_set(coalitions)
        )
        return {"srs_port": srs_port, "recording": True, "transmissions": found}

    @app.get("/recordings/mix", dependencies=[Depends(check_key)])
    async def recordings_mix(
        request: Request,
        srs_port: int,
        since: datetime,
        until: datetime,
        frequencies: Annotated[list[float] | None, Query()] = None,
        coalitions: Annotated[list[int] | None, Query()] = None,
        format: MixFormat = "ogg",
        effects: MixEffects = "none",
    ):
        """Une piste Ogg Opus, ou MP3 (`format=mp3`), de la période : la seconde n de la piste est l'heure
        `since` + n. `effects=radio` : chaque émission sonne comme dans SRS."""
        require_recording_client(request)
        if not recorded_link(srs_port):
            raise HTTPException(status_code=404, detail=f"serveur {srs_port} non enregistré")
        t0, t1 = period(since, until, recording.max_mix_s)
        try:
            pages = await asyncio.to_thread(
                recorder.mix,
                srs_port,
                t0,
                t1,
                frequencies_hz(frequencies),
                coalition_set(coalitions),
                format,
                effects,
            )
        except MixBusy as e:
            raise HTTPException(status_code=429, detail=str(e)) from None
        except Mp3Error as e:
            log.error("Mixage MP3 impossible : %s", e)
            raise HTTPException(status_code=500, detail="encodage MP3 impossible") from None
        # Le fichier temporaire se ferme à la fin de la réponse, même si le client part avant de lire
        return StreamingResponse(
            pages, media_type=MIX_MEDIA_TYPES[format], background=BackgroundTask(pages.close)
        )

    @app.post("/recordings/mix", dependencies=[Depends(check_key)])
    async def recordings_mix_segments(request: Request, req: MixIn):
        """Une piste de `length_s` secondes, faite de morceaux de l'heure réelle, en Ogg Opus ou en MP3."""
        require_recording_client(request)
        if not recorded_link(req.srs_port):
            raise HTTPException(status_code=404, detail=f"serveur {req.srs_port} non enregistré")
        if req.length_s > recording.max_mix_s:
            raise HTTPException(
                status_code=400, detail=f"piste trop longue (au plus {recording.max_mix_s:g} s)"
            )
        segments = [(_timestamp(s.since), _timestamp(s.until), s.at_s) for s in req.segments]
        if any(until <= since for since, until, _ in segments):
            raise HTTPException(status_code=400, detail="until doit suivre since, dans chaque segment")
        if max(u for _, u, _ in segments) - min(s for s, _, _ in segments) > recording.max_list_s:
            raise HTTPException(
                status_code=400, detail=f"segments trop étalés (au plus {recording.max_list_s:g} s)"
            )
        try:
            pages = await asyncio.to_thread(
                recorder.mix_segments,
                req.srs_port,
                req.length_s,
                segments,
                frequencies_hz(req.frequencies),
                coalition_set(req.coalitions),
                req.format,
                req.effects,
            )
        except MixBusy as e:
            raise HTTPException(status_code=429, detail=str(e)) from None
        except Mp3Error as e:
            log.error("Mixage MP3 impossible : %s", e)
            raise HTTPException(status_code=500, detail="encodage MP3 impossible") from None
        return StreamingResponse(
            pages, media_type=MIX_MEDIA_TYPES[req.format], background=BackgroundTask(pages.close)
        )

    @app.get("/recordings/{transmission_id}/audio", dependencies=[Depends(check_key)])
    async def recordings_audio(request: Request, transmission_id: int):
        """Une émission en Ogg Opus, ses trames telles que reçues."""
        require_recording_client(request)
        try:
            pages = None if recorder is None else await asyncio.to_thread(recorder.audio, transmission_id)
        except (OSError, ValueError) as e:  # index sans fichier, fichier abîmé
            log.error("Émission %d illisible : %s", transmission_id, e)
            raise HTTPException(status_code=500, detail="enregistrement illisible") from None
        if pages is None:
            raise HTTPException(status_code=404, detail=f"émission inconnue : {transmission_id}")
        return StreamingResponse(pages, media_type="audio/ogg")

    @app.post("/recordings/delete", dependencies=[Depends(check_key)])
    async def recordings_delete(request: Request, req: DeleteIn):
        """Efface sur demande la voix d'une personne, ou des émissions désignées (D3)."""
        require_recording_client(request)
        if recorder is None:
            return {"deleted": 0}
        n = await asyncio.to_thread(
            recorder.delete,
            ids=req.ids,
            sender=req.sender,
            site_user=req.site_user,
            srs_port=req.srs_port,
            since=None if req.since is None else _timestamp(req.since),
            until=None if req.until is None else _timestamp(req.until),
        )
        log.info("Effacement d'enregistrements demandé par %s : %d émission(s)", request.state.client, n)
        return {"deleted": n}

    @app.get("/transponders", dependencies=[Depends(check_key)])
    async def transponders(srs_port: int):
        """Les transpondeurs allumés des pilotes d'un serveur SRS, un par avion (docs/API.md)."""
        link = gateway.links.get(srs_port)
        if link is None:
            raise HTTPException(status_code=404, detail=f"srs_port inconnu : {srs_port}")
        rx = link.receiver
        if rx is None:
            return {"srs_port": srs_port, "reception": False, "transponders": []}
        found = rx.transponders()
        return {"srs_port": srs_port, "reception": True, "connected": rx.connected, "transponders": found}

    @app.get("/activity", dependencies=[Depends(check_key)])
    async def activity(srs_port: int | None = None):
        """Ce que la réception entend : transmissions en cours et historique court, par serveur."""
        if srs_port is not None and srs_port not in gateway.links:
            raise HTTPException(status_code=404, detail=f"srs_port inconnu : {srs_port}")
        servers = []
        for port, link in gateway.links.items():
            if srs_port is not None and port != srs_port:
                continue
            rx = link.receiver
            if rx is None:
                servers.append({"srs_port": port, "reception": False})
                continue
            servers.append(
                {
                    "srs_port": port,
                    "reception": True,
                    "connected": rx.connected,
                    "clients_known": len(rx.directory),
                    "busy_frequencies_mhz": [round(f / 1e6, 6) for f in rx.busy_frequencies()],
                    "active": [t.as_dict() for t in rx.active()],
                    "history": [t.as_dict() for t in reversed(rx.history)],
                    "stats": dataclasses.asdict(rx.stats),
                    "recording": None
                    if rx.recorder is None
                    else {
                        "active": rx.recorder.active(port),
                        "pending": rx.recorder.pending,
                        **dataclasses.asdict(rx.recorder.stats[port]),
                    },
                }
            )
        return {"servers": servers}

    return app


def jsonable(errors) -> list:
    """Erreurs de validation FastAPI sans l'entrée, sérialisables."""
    out = []
    for err in errors:
        out.append({"loc": list(err.get("loc", [])), "msg": str(err.get("msg", ""))})
    return json.loads(json.dumps(out, default=str))
