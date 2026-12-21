"""Routes de l'enregistrement (`/recordings`) : interrupteur par serveur, droits, liste, audio, mixage,
effacement, heure mission."""

import time
from datetime import UTC, datetime

import httpx
import numpy as np
import pytest
from conftest import FAST, tone
from test_api import KEY, SITE_KEY, FakeTts
from test_audio import needs_ffmpeg
from test_receiver import F124, F251, PILOT, WINGMAN
from test_recording import mp3_frames, parse_pages

from srs_gateway.api import create_app
from srs_gateway.audio import decode_file
from srs_gateway.config import ApiClient, RecordingConfig, ServerConfig, Settings
from srs_gateway.gateway import Gateway
from srs_gateway.opus import encode_pcm
from srs_gateway.protocol import SAMPLE_RATE
from srs_gateway.recording import KIND_SRS

BOT = {"X-API-Key": KEY}
SITE = {"X-API-Key": SITE_KEY}
# Des émissions d'il y a dix minutes : plus vieilles que 30 jours, le balayage les effacerait aussitôt.
T0 = float(int(time.time()) // 60 * 60 - 600 + 20)  # 20 s après le début d'une minute


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


SINCE, UNTIL = iso(T0 - 20), iso(T0 + 40)


@pytest.fixture
async def setup(fake_srs, opus_lib, tmp_path):
    """Deux serveurs : celui du faux SRS enregistré, 5999 non."""
    settings = Settings(
        clients=(ApiClient("bot", KEY), ApiClient("site", SITE_KEY)),
        servers=[ServerConfig(fake_srs.port, fake_srs.host, record=True), ServerConfig(5999, "127.0.0.1")],
        recording=RecordingConfig(dir=tmp_path / "rec", min_free_mb=0, max_list_s=3600, max_mix_s=600),
    )
    gateway = Gateway(settings, FakeTts(), opus_lib, timing=FAST, settle_s=0.01)
    app = create_app(gateway)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as client,
    ):
        yield client, gateway, fake_srs.port


def speak(
    gateway: Gateway, port: int, frames, start: float, freq=F251, origin=PILOT, sender="Zip", coalition=2
):
    rec = gateway.recorder
    for k, opus in enumerate(frames):
        t = start + k * 0.04
        rec.feed(port, origin, freq, 0, 0, k, opus, sender, coalition, KIND_SRS, t, t, 0.3)
    rec.sweep(port, start + 100, 0.3)
    assert rec.flush()


def test_no_recorder_without_a_recorded_server(opus_lib, tmp_path):
    settings = Settings(
        clients=(ApiClient("bot", KEY),),
        servers=[ServerConfig(5002, "127.0.0.1")],
        recording=RecordingConfig(dir=tmp_path / "rec"),
    )
    gateway = Gateway(settings, FakeTts(), opus_lib)
    assert gateway.recorder is None
    assert gateway.links[5002].receiver.recorder is None
    assert not (tmp_path / "rec").exists()


async def test_only_the_recorded_server_has_a_recorder(setup):
    client, gateway, port = setup
    assert gateway.links[port].receiver.recorder is gateway.recorder
    assert gateway.links[5999].receiver.recorder is None
    r = await client.get("/activity", headers=BOT)
    servers = {s["srs_port"]: s for s in r.json()["servers"]}
    assert servers[port]["recording"]["recorded"] == 0
    assert servers[5999]["recording"] is None


async def test_list_and_audio(setup, opus_lib):
    client, gateway, port = setup
    frames = encode_pcm(opus_lib, tone(0.4))
    speak(gateway, port, frames, T0)
    speak(gateway, port, [b"\x01"] * 3, T0 + 1, freq=F124, origin=WINGMAN, sender="Mitch")
    r = await client.get(
        "/recordings", params={"srs_port": port, "since": SINCE, "until": UNTIL}, headers=SITE
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recording"] is True
    assert [t["sender"] for t in body["transmissions"]] == ["Zip", "Mitch"]
    only = await client.get(
        "/recordings",
        params={"srs_port": port, "since": SINCE, "until": UNTIL, "frequencies": [124.0]},
        headers=SITE,
    )
    assert [t["sender"] for t in only.json()["transmissions"]] == ["Mitch"]
    zip_id = body["transmissions"][0]["id"]
    a = await client.get(f"/recordings/{zip_id}/audio", headers=SITE)
    assert a.status_code == 200 and a.headers["content-type"] == "audio/ogg"
    assert [p for page in parse_pages(a.content)[2:] for p in page[2]] == frames
    assert (await client.get("/recordings/999999/audio", headers=SITE)).status_code == 404


async def test_unrecorded_and_unknown_servers(setup):
    client, _, port = setup
    r = await client.get(
        "/recordings", params={"srs_port": 5999, "since": SINCE, "until": UNTIL}, headers=SITE
    )
    assert r.json() == {"srs_port": 5999, "recording": False, "transmissions": []}
    r = await client.get(
        "/recordings", params={"srs_port": 1234, "since": SINCE, "until": UNTIL}, headers=SITE
    )
    assert r.status_code == 404
    r = await client.get(
        "/recordings/mix", params={"srs_port": 5999, "since": SINCE, "until": UNTIL}, headers=SITE
    )
    assert r.status_code == 404


async def test_only_listed_clients_read_recordings(setup):
    client, _, port = setup
    params = {"srs_port": port, "since": SINCE, "until": UNTIL}
    assert (await client.get("/recordings", params=params)).status_code == 401
    assert (await client.get("/recordings", params=params, headers=BOT)).status_code == 403
    assert (await client.get("/recordings/1/audio", headers=BOT)).status_code == 403
    assert (await client.get("/recordings/mix", params=params, headers=BOT)).status_code == 403
    r = await client.post("/recordings/delete", json={"sender": "Zip"}, headers=BOT)
    assert r.status_code == 403


@pytest.mark.parametrize(
    "since, until",
    [
        (UNTIL, SINCE),  # à l'envers
        (SINCE, iso(T0 + 7200)),  # plus long que max_list_s
    ],
)
async def test_bad_periods(setup, since, until):
    client, _, port = setup
    r = await client.get(
        "/recordings", params={"srs_port": port, "since": since, "until": until}, headers=SITE
    )
    assert r.status_code == 400


async def test_mix(setup, opus_lib):
    client, gateway, port = setup
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0)
    params = {"srs_port": port, "since": iso(T0 - 1), "until": iso(T0 + 9)}
    r = await client.get("/recordings/mix", params=params, headers=SITE)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/ogg"
    packets = [p for page in parse_pages(r.content)[2:] for p in page[2]]
    assert len(packets) == 250  # 10 s
    long = {**params, "until": iso(T0 + 3599)}
    assert (await client.get("/recordings/mix", params=long, headers=SITE)).status_code == 400


async def test_coalitions_filter(setup, opus_lib):
    """Une piste par camp pour le Tacview : `coalitions` filtre la liste et le mixage."""
    client, gateway, port = setup
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0)  # bleu
    speak(
        gateway,
        port,
        encode_pcm(opus_lib, tone(0.4)),
        T0 + 5,
        freq=F124,
        origin=WINGMAN,
        sender="Ivan",
        coalition=1,
    )
    params = {"srs_port": port, "since": SINCE, "until": UNTIL}
    r = await client.get("/recordings", params={**params, "coalitions": [1]}, headers=SITE)
    assert [t["sender"] for t in r.json()["transmissions"]] == ["Ivan"]
    r = await client.get("/recordings", params={**params, "coalitions": [2, 0]}, headers=SITE)
    assert [t["sender"] for t in r.json()["transmissions"]] == ["Zip"]
    window = {"srs_port": port, "since": iso(T0 - 1), "until": iso(T0 + 9)}
    blue = await client.get("/recordings/mix", params={**window, "coalitions": [2]}, headers=SITE)
    red = await client.get("/recordings/mix", params={**window, "coalitions": [1]}, headers=SITE)
    assert blue.status_code == red.status_code == 200
    blue_packets = [p for page in parse_pages(blue.content)[2:] for p in page[2]]
    red_packets = [p for page in parse_pages(red.content)[2:] for p in page[2]]
    assert len(blue_packets) == len(red_packets) == 250
    # la piste part de T0 - 1 : Zip parle aux trames 25 à 35, Ivan aux trames 150 à 160
    assert len(set(blue_packets[20:40])) > 1 and len(set(blue_packets[60:])) == 1
    assert len(set(red_packets[3:140])) == 1 and len(set(red_packets[145:165])) > 1
    for bad in ([3], [-1]):
        r = await client.get("/recordings/mix", params={**window, "coalitions": bad}, headers=SITE)
        assert r.status_code == 400
        r = await client.get("/recordings", params={**params, "coalitions": bad}, headers=SITE)
        assert r.status_code == 400


async def test_mix_segments(setup, opus_lib):
    """Le Tacview d'un serveur qui s'est mis en pause : la piste suit l'horloge mission, faite de morceaux de
    l'heure réelle ; une émission faite pendant la pause est laissée de côté (VEAF/website-2026#347)."""
    client, gateway, port = setup
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0)  # dans le premier morceau
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0 + 2.5, freq=F124, origin=WINGMAN, sender="Mitch")
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0 + 5, sender="Zip")  # dans le second
    body = {
        "srs_port": port,
        "length_s": 6,
        "segments": [
            {"since": iso(T0 - 1), "until": iso(T0 + 1), "at_s": 0},  # Zip à 1 s de la piste
            {"since": iso(T0 + 4), "until": iso(T0 + 9), "at_s": 3},  # pause de T0 + 1 à T0 + 4 ; Zip à 4 s
        ],
    }
    r = await client.post("/recordings/mix", json=body, headers=SITE)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/ogg"
    packets = [p for page in parse_pages(r.content)[2:] for p in page[2]]
    assert len(packets) == 150  # 6 s
    silent = packets[-1]
    # après les 3 trames d'amorce : Zip à la trame 25 (1 s) puis à la trame 100 (4 s) ; Mitch, pendant
    # la pause, nulle part ; quelques trames de plus après chaque émission, le temps que l'encodeur s'apaise
    spoken = [k for k, packet in enumerate(packets) if k >= 3 and packet != silent]
    assert spoken[0] in range(24, 27) and max(k for k in spoken if k < 80) < 45
    assert not [k for k in spoken if 45 <= k < 98]
    assert min(k for k in spoken if k >= 80) in range(99, 102)
    # une émission placée hors de la piste n'est pas décodée
    decoded = []
    real_decode = gateway.recorder._decode
    gateway.recorder._decode = lambda row, at: decoded.append(at) or real_decode(row, at)
    late = {**body, "segments": [{"since": iso(T0 - 1), "until": iso(T0 + 9), "at_s": -20}]}
    assert (await client.post("/recordings/mix", json=late, headers=SITE)).status_code == 200
    assert decoded == []
    # le bot ne lit pas la radio enregistrée
    assert (await client.post("/recordings/mix", json=body, headers=BOT)).status_code == 403


@needs_ffmpeg
async def test_mix_mp3(setup, opus_lib):
    """`format=mp3` : la même piste en MP3 à débit constant, pour Tacview ; Ogg reste le défaut."""
    client, gateway, port = setup
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0)
    params = {"srs_port": port, "since": iso(T0 - 1), "until": iso(T0 + 9), "format": "mp3"}
    r = await client.get("/recordings/mix", params=params, headers=SITE)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert set(mp3_frames(r.content)) == {(32, 16000)}
    assert abs(len(r.content) / 4000 - 10) < 0.1
    r = await client.get("/recordings/mix", params={**params, "format": "wav"}, headers=SITE)
    assert r.status_code == 400
    r = await client.get("/recordings/mix", params={**params, "effects": "radio"}, headers=SITE)
    assert r.status_code == 200 and set(mp3_frames(r.content)) == {(32, 16000)}
    r = await client.get("/recordings/mix", params={**params, "effects": "reverb"}, headers=SITE)
    assert r.status_code == 400


@needs_ffmpeg
async def test_mix_segments_mp3(setup, opus_lib):
    """Les morceaux de l'heure réelle restent à leur place en MP3 : Zip à 1 s et 4 s, rien de la pause."""
    client, gateway, port = setup
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0)
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0 + 2.5, freq=F124, origin=WINGMAN, sender="Mitch")
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4)), T0 + 5, sender="Zip")
    body = {
        "srs_port": port,
        "length_s": 6,
        "format": "mp3",
        "segments": [
            {"since": iso(T0 - 1), "until": iso(T0 + 1), "at_s": 0},
            {"since": iso(T0 + 4), "until": iso(T0 + 9), "at_s": 3},
        ],
    }
    r = await client.post("/recordings/mix", json=body, headers=SITE)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert set(mp3_frames(r.content)) == {(32, 16000)}
    pcm = await decode_file(r.content, 60)
    assert abs(len(pcm) / SAMPLE_RATE - 6) < 0.15
    loud = lambda a, b: np.abs(pcm[int(a * SAMPLE_RATE) : int(b * SAMPLE_RATE)]).max() > 1000  # noqa: E731
    assert not loud(0, 0.95) and loud(1.1, 1.3)  # Zip à 1 s (70 ms de retard de l'encodeur)
    assert not loud(1.6, 3.95)  # Mitch, pendant la pause : nulle part
    assert loud(4.1, 4.3) and not loud(4.6, 6)


@needs_ffmpeg
async def test_mix_segments_mp3_with_the_radio_effect(setup, opus_lib):
    """`effects=radio` : chaque émission passe par l'effet de SRS ; les morceaux restent à leur place."""
    client, gateway, port = setup
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4, 2000)), T0)
    mitch = {"freq": F124, "origin": WINGMAN, "sender": "Mitch"}
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4, 2000)), T0 + 2.5, **mitch)
    speak(gateway, port, encode_pcm(opus_lib, tone(0.4, 2000)), T0 + 5, sender="Zip")
    body = {
        "srs_port": port,
        "length_s": 6,
        "format": "mp3",
        "effects": "radio",
        "segments": [
            {"since": iso(T0 - 1), "until": iso(T0 + 1), "at_s": 0},
            {"since": iso(T0 + 4), "until": iso(T0 + 9), "at_s": 3},
        ],
    }
    r = await client.post("/recordings/mix", json=body, headers=SITE)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert set(mp3_frames(r.content)) == {(32, 16000)}
    pcm = await decode_file(r.content, 60)
    assert abs(len(pcm) / SAMPLE_RATE - 6) < 0.15
    loud = lambda a, b: np.abs(pcm[int(a * SAMPLE_RATE) : int(b * SAMPLE_RATE)]).max() > 1000  # noqa: E731
    # Zip à 1 s (70 ms de retard de l'encodeur), son clic de fin à 1,4 s, puis plus rien
    assert not loud(0, 0.95) and loud(1.1, 1.3) and loud(1.4, 1.5)
    assert not loud(1.6, 3.95)  # Mitch, pendant la pause : nulle part
    assert loud(4.1, 4.3) and not loud(4.6, 6)
    # pas de souffle hors des émissions : le bruit de fond ne dure que le temps de la voix
    assert np.abs(pcm[int(2 * SAMPLE_RATE) : int(3.9 * SAMPLE_RATE)]).max() == 0
    body["effects"] = "reverb"
    assert (await client.post("/recordings/mix", json=body, headers=SITE)).status_code == 400


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"length_s": 601}, 400),  # au plus max_mix_s
        ({"segments": [{"since": iso(T0 + 1), "until": iso(T0), "at_s": 0}]}, 400),
        # étalés sur plus de max_list_s
        ({"segments": [{"since": iso(T0), "until": iso(T0 + 1), "at_s": 0},
                       {"since": iso(T0 + 3600), "until": iso(T0 + 3601), "at_s": 1}]}, 400),
        ({"segments": []}, 400),
        ({"srs_port": 5999}, 404),  # serveur non enregistré
    ],
)  # fmt: skip
async def test_bad_mix_segments(setup, change, status):
    client, _, port = setup
    body = {
        "srs_port": port,
        "length_s": 10,
        "segments": [{"since": SINCE, "until": UNTIL, "at_s": 0}],
        **change,
    }
    r = await client.post("/recordings/mix", json=body, headers=SITE)
    assert r.status_code == status, r.text


async def test_delete(setup):
    client, gateway, port = setup
    speak(gateway, port, [b"\x01"] * 3, T0)
    speak(gateway, port, [b"\x01"] * 3, T0 + 1, freq=F124, origin=WINGMAN, sender="Mitch")
    assert (await client.post("/recordings/delete", json={}, headers=SITE)).status_code == 400
    r = await client.post("/recordings/delete", json={"sender": "ZIP", "srs_port": port}, headers=SITE)
    assert r.json() == {"deleted": 1}
    r = await client.get(
        "/recordings", params={"srs_port": port, "since": SINCE, "until": UNTIL}, headers=SITE
    )
    assert [t["sender"] for t in r.json()["transmissions"]] == ["Mitch"]


async def test_mission_clock(setup):
    client, gateway, port = setup
    r = await client.put("/recordings/clock", json={"srs_port": port, "mission_time_s": 3600}, headers=BOT)
    assert r.json() == {"srs_port": port, "recording": True}
    now = gateway.recorder.clock()
    assert gateway.recorder.mission_clock.at(port, now) == pytest.approx(3600, abs=1)
    r = await client.put("/recordings/clock", json={"srs_port": 5999, "mission_time_s": 1}, headers=BOT)
    assert r.json() == {"srs_port": 5999, "recording": False}
    r = await client.put("/recordings/clock", json={"srs_port": port, "mission_time_s": -1}, headers=BOT)
    assert r.status_code == 400


async def test_missing_file_is_a_clear_error(setup):
    client, gateway, port = setup
    speak(gateway, port, [b"\x01"] * 3, T0)
    for f in gateway.recorder.directory.rglob("*.rec"):
        f.unlink()
    r = await client.get(
        "/recordings", params={"srs_port": port, "since": SINCE, "until": UNTIL}, headers=SITE
    )
    [t] = r.json()["transmissions"]
    r = await client.get(f"/recordings/{t['id']}/audio", headers=SITE)
    assert r.status_code == 500 and r.json()["detail"] == "enregistrement illisible"
