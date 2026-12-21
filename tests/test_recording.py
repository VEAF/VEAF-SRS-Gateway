"""Enregistrement (FEAT-RADIO-RECORDING-REPLAY 01) : assemblage, écriture, index, conservation, effacement,
relecture en Ogg Opus, mixage, interrupteur par serveur, heure mission."""

import struct

import numpy as np
import pytest
from conftest import tone
from test_audio import needs_ffmpeg, peak_hz, rms
from test_receiver import F124, F251, OURS, PILOT, WINGMAN, packet

from srs_gateway.audio import decode_file
from srs_gateway.ogg import FRAME_GRANULE, ogg_crc, ogg_opus
from srs_gateway.opus import encode_pcm
from srs_gateway.protocol import FRAME_SAMPLES, SAMPLE_RATE, UNIT_ID, MsgType, VoicePacket, short_guid
from srs_gateway.receiver import ServerReceiver
from srs_gateway.recording import (
    CLOCK_STALE_S,
    KIND_GATEWAY,
    KIND_SRS,
    KIND_WEB,
    MAGIC,
    Clip,
    MissionClock,
    Recorder,
    read_rec,
)

T0 = 1_766_000_000.0  # 2025-12-17, heure murale de départ des tests
DAY = 86400.0


class Clock:
    def __init__(self, t=T0 + 3600):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def recorder(tmp_path, opus_lib, clock):
    r = Recorder(tmp_path / "rec", [5002], opus_lib, retention_days=30, min_free_mb=0, clock=clock)
    r.start()
    yield r
    r.close()


def speak(r: Recorder, frames: list[bytes], start: float, freq=F251, origin=PILOT, sender="Zip", first=100,
          kind=KIND_SRS, port=5002, **kw) -> None:  # fmt: skip
    """Une émission complète : une trame toutes les 40 ms, puis la fermeture sur silence."""
    for k, opus in enumerate(frames):
        t = start + k * 0.04
        r.feed(port, origin, freq, 0, 0, first + k, opus, sender, 2, kind, t, t, 0.3, **kw)
    r.sweep(port, start + len(frames) * 0.04 + 1, 0.3)


# --------------------------------------------------------------------------- assemblage


def test_clip_orders_by_packet_number_and_drops_duplicates():
    c = Clip(5002, PILOT, F251, 0, 0, "Zip", 2, KIND_SRS, None, None, None, T0, 0, None, first_number=10)
    c.add(10, b"a", T0, 100)
    c.add(11, b"b", T0 + 0.2, 100)  # arrivé en retard : le numéro décide, pas l'heure
    c.add(11, b"b", T0 + 0.2, 100)  # même paquet par un second relais
    c.add(14, b"c", T0 + 0.16, 100)  # deux paquets perdus : un trou de 80 ms
    assert c.frames == [(0, b"a"), (1, b"b"), (4, b"c")]
    assert c.ended_at == pytest.approx(T0 + 0.2)


def test_clip_keeps_its_timing_when_two_packets_swap():
    """101, 103, 102, 104… : le paquet doublé reprend sa place, la suite ne glisse pas."""
    c = Clip(5002, PILOT, F251, 0, 0, "Zip", 2, KIND_SRS, None, None, None, T0, 0, None, first_number=100)
    order = [100, 101, 103, 102, *range(104, 140)]
    for k, n in enumerate(order):
        c.add(n, bytes([n % 256]), T0 + k * 0.04 + (0.12 if n in (110, 111, 112) else 0), 1000)
    assert [i for i, _ in c.frames] == list(range(40))
    assert [o for _, o in c.frames] == [bytes([n % 256]) for n in range(100, 140)]
    assert c.ended_at == pytest.approx(T0 + 1.6)


def test_clip_falls_back_on_arrival_time_when_numbers_jump():
    c = Clip(5002, PILOT, F251, 0, 0, "Zip", 2, KIND_SRS, None, None, None, T0, 0, None, first_number=10)
    c.add(10, b"a", T0, 100)
    c.add(5, b"b", T0 + 0.04, 100)  # le client a recommencé sa numérotation
    c.add(10_000, b"c", T0 + 0.4, 100)  # saut absurde
    assert [i for i, _ in c.frames] == [0, 1, 10]
    c.add(10_001, b"d", T0 + 0.44, 100)  # après le saut, le rang reprend par numéro
    assert [i for i, _ in c.frames] == [0, 1, 10, 11]


def test_truncated_rec_file_is_a_value_error(tmp_path):
    path = tmp_path / "1.rec"
    path.write_bytes(MAGIC + struct.pack("<IH", 0, 3) + b"abc" + b"\x00\x00")
    with pytest.raises(ValueError):
        read_rec(path)


def test_clip_stops_growing_at_max_frames():
    c = Clip(5002, PILOT, F251, 0, 0, "Zip", 2, KIND_SRS, None, None, None, T0, 0, None, first_number=0)
    for n in range(5):
        c.add(n, b"x", T0 + n * 0.04, 3)
    assert len(c.frames) == 3 and c.truncated


def test_clip_span_is_bounded_too():
    """Des paquets espacés (ou des sauts de numéro) ne font pas grossir l'émission au-delà de la borne."""
    c = Clip(5002, PILOT, F251, 0, 0, "Zip", 2, KIND_SRS, None, None, None, T0, 0, None, first_number=0)
    for n in range(10):
        c.add(n * 50, b"x", T0 + n * 0.29, 100)
    assert c.last_index < 100 and c.truncated


def test_clip_ignores_empty_and_oversized_frames():
    c = Clip(5002, PILOT, F251, 0, 0, "Zip", 2, KIND_SRS, None, None, None, T0, 0, None, first_number=0)
    c.add(0, b"", T0, 100)
    c.add(1, b"x" * 5000, T0, 100)
    assert c.frames == []


# --------------------------------------------------------------------------- écriture et index


def test_transmission_written_with_its_index(recorder, opus_lib):
    frames = encode_pcm(opus_lib, tone(0.4))
    speak(recorder, frames, T0)
    assert recorder.flush()
    [t] = recorder.list(5002, T0 - 1, T0 + 10)
    assert t["sender"] == "Zip" and t["coalition"] == 2 and t["kind"] == KIND_SRS
    assert t["frequency_mhz"] == 251.0 and t["modulation"] == "AM" and not t["encrypted"]
    assert t["started_at"] == "2025-12-17T19:33:20.000Z"
    assert t["duration_s"] == pytest.approx(0.4)
    assert t["mission_time_s"] is None
    rec_files = list((recorder.directory / "5002" / "2025-12-17").glob("*.rec"))
    assert [p.name for p in rec_files] == [f"{t['id']}.rec"]
    assert rec_files[0].read_bytes().startswith(MAGIC)
    assert [o for _, o in read_rec(rec_files[0])] == frames  # l'Opus tel que reçu
    assert recorder.stats[5002].recorded == 1
    assert recorder.stats[5002].bytes == sum(len(f) for f in frames)


def test_two_frequencies_and_two_senders_make_separate_transmissions(recorder):
    speak(recorder, [b"\x01"] * 3, T0, freq=F251)
    speak(recorder, [b"\x02"] * 3, T0, freq=F124, origin=WINGMAN, sender="Mitch")
    assert recorder.flush()
    found = recorder.list(5002, T0 - 1, T0 + 10)
    assert sorted((t["sender"], t["frequency_mhz"]) for t in found) == [("Mitch", 124.0), ("Zip", 251.0)]
    assert [t["sender"] for t in recorder.list(5002, T0 - 1, T0 + 10, [F124])] == ["Mitch"]


def test_silence_closes_a_transmission(recorder):
    speak(recorder, [b"\x01"] * 3, T0)
    speak(recorder, [b"\x01"] * 3, T0 + 2, first=200)
    assert recorder.flush()
    assert len(recorder.list(5002, T0 - 1, T0 + 10)) == 2


def test_list_period_bounds(recorder):
    speak(recorder, [b"\x01"] * 25, T0)  # de T0 à T0 + 1 s
    assert recorder.flush()
    assert len(recorder.list(5002, T0 + 0.5, T0 + 0.6)) == 1  # en cours pendant la période
    assert recorder.list(5002, T0 + 2, T0 + 3) == []
    assert recorder.list(5002, T0 - 3, T0 - 2) == []


def test_unrecorded_port_is_ignored(recorder):
    speak(recorder, [b"\x01"] * 3, T0, port=5102)
    assert recorder.flush()
    assert recorder.list(5102, T0 - 1, T0 + 10) == []
    assert not (recorder.directory / "5102").exists()


def test_close_writes_transmissions_in_progress(tmp_path, opus_lib, clock):
    r = Recorder(tmp_path, [5002], opus_lib, min_free_mb=0, clock=clock)
    r.start()
    r.feed(5002, PILOT, F251, 0, 0, 1, b"\x01", "Zip", 2, KIND_SRS, T0, T0, 0.3)
    r.close()
    r2 = Recorder(tmp_path, [5002], opus_lib, clock=clock)
    assert len(r2.list(5002, T0 - 1, T0 + 1)) == 1


def test_low_disk_skips_writing(tmp_path, opus_lib, clock):
    r = Recorder(tmp_path, [5002], opus_lib, min_free_mb=10**12, clock=clock)
    r.start()
    try:
        speak(r, [b"\x01"] * 3, T0)
        assert r.flush()
        assert r.list(5002, T0 - 1, T0 + 10) == []
        assert r.stats[5002].skipped_low_disk == 1
    finally:
        r.close()


# --------------------------------------------------------------------------- conservation et effacement


def test_purge_removes_transmissions_older_than_retention(recorder, clock):
    speak(recorder, [b"\x01"] * 3, T0)
    speak(recorder, [b"\x01"] * 3, T0 + 20 * DAY, first=500)
    assert recorder.flush()
    clock.t = T0 + 31 * DAY
    assert recorder.purge() == 1
    left = recorder.list(5002, T0 - 1, T0 + 40 * DAY)
    assert len(left) == 1 and left[0]["started_at"].startswith("2026-01-06")
    assert not (recorder.directory / "5002" / "2025-12-17").exists()  # dossier du jour vidé, retiré
    assert recorder.stats[5002].purged == 1


def test_delete_one_persons_voice(recorder):
    speak(recorder, [b"\x01"] * 3, T0, sender="Zip")
    speak(recorder, [b"\x01"] * 3, T0 + 5, sender="Zip", first=300)
    speak(recorder, [b"\x01"] * 3, T0, origin=WINGMAN, sender="Mitch", freq=F124)
    assert recorder.flush()
    assert recorder.delete(sender="zip") == 2  # sans tenir compte de la casse
    assert [t["sender"] for t in recorder.list(5002, T0 - 1, T0 + 10)] == ["Mitch"]
    assert len(list(recorder.directory.rglob("*.rec"))) == 1
    assert recorder.stats[5002].deleted == 2


def test_delete_by_ids_and_by_site_user(recorder):
    speak(recorder, [b"\x01"] * 3, T0, origin="web-guid", sender="WEB Zip", kind=KIND_WEB, site_user="42")
    speak(recorder, [b"\x01"] * 3, T0, origin=WINGMAN, sender="Mitch", freq=F124)
    assert recorder.flush()
    mitch = next(t for t in recorder.list(5002, T0 - 1, T0 + 10) if t["sender"] == "Mitch")
    assert recorder.delete(site_user="42") == 1
    assert recorder.delete(ids=[mitch["id"]]) == 1
    assert recorder.list(5002, T0 - 1, T0 + 10) == []


def test_delete_needs_someone(recorder):
    with pytest.raises(ValueError):
        recorder.delete(srs_port=5002)


# --------------------------------------------------------------------------- heure mission (D8)


def test_mission_clock():
    c = MissionClock()
    assert c.at(5002, T0) is None
    c.report(5002, 3600.0, False, T0)
    assert c.at(5002, T0 + 10) == 3610.0
    c.report(5002, 3700.0, True, T0 + 100)  # pause : l'horloge mission s'arrête
    assert c.at(5002, T0 + 130) == 3700.0
    assert c.at(5002, T0 + 100 + CLOCK_STALE_S + 1) is None  # plus de nouvelles : on ne sait plus
    assert c.at(5102, T0) is None


def test_transmission_keeps_mission_time(recorder):
    recorder.mission_clock.report(5002, 1200.0, False, T0 - 60)
    speak(recorder, [b"\x01"] * 3, T0)
    assert recorder.flush()
    [t] = recorder.list(5002, T0 - 1, T0 + 10)
    assert t["mission_time_s"] == 1260.0


# --------------------------------------------------------------------------- Ogg Opus


def test_ogg_crc_known_value():
    # Valeur de référence : la page d'en-tête d'un fichier produit par opusenc, CRC remis à zéro
    assert ogg_crc(b"") == 0
    assert ogg_crc(b"OggS") == 0x5FB0A94F


def parse_pages(data: bytes) -> list[tuple[int, int, list[bytes]]]:
    """(drapeaux, position, paquets) de chaque page ; vérifie le CRC."""
    pages, off = [], 0
    while off < len(data):
        assert data[off : off + 4] == b"OggS"
        flags, granule, nseg = data[off + 5], struct.unpack_from("<q", data, off + 6)[0], data[off + 26]
        lacing = data[off + 27 : off + 27 + nseg]
        body = off + 27 + nseg
        size = sum(lacing)
        page = bytearray(data[off : body + size])
        crc = struct.unpack_from("<I", page, 22)[0]
        struct.pack_into("<I", page, 22, 0)
        assert ogg_crc(bytes(page)) == crc
        packets, cur = [], bytearray()
        p = body
        for v in lacing:
            cur += data[p : p + v]
            p += v
            if v < 255:
                packets.append(bytes(cur))
                cur = bytearray()
        pages.append((flags, granule, packets))
        off = body + size
    return pages


def test_ogg_opus_layout():
    frames = [bytes([i % 256]) * (300 if i == 3 else 20) for i in range(120)]
    pages = parse_pages(b"".join(ogg_opus(frames)))
    assert pages[0][2][0].startswith(b"OpusHead") and pages[0][0] == 0x02
    assert pages[1][2][0].startswith(b"OpusTags")
    assert [p for page in pages[2:] for p in page[2]] == frames
    assert pages[-1][0] == 0x04 and pages[-1][1] == 120 * FRAME_GRANULE


def test_ogg_pages_never_exceed_255_segments():
    frames = [b"x" * 1275] * 120  # 6 segments chacune : 50 par page n'y tiendraient pas
    pages = parse_pages(b"".join(ogg_opus(frames)))
    assert [p for page in pages[2:] for p in page[2]] == frames


def test_audio_of_one_transmission_fills_lost_packets(recorder, opus_lib):
    frames = encode_pcm(opus_lib, tone(0.4))
    for k, opus in enumerate(frames):
        if k != 3:  # paquet perdu
            recorder.feed(5002, PILOT, F251, 0, 0, k, opus, "Zip", 2, KIND_SRS, T0 + k * 0.04, T0, 0.3)
    recorder.close_all()
    assert recorder.flush()
    [t] = recorder.list(5002, T0 - 1, T0 + 10)
    pages = parse_pages(b"".join(recorder.audio(t["id"])))
    packets = [p for page in pages[2:] for p in page[2]]
    assert len(packets) == len(frames)
    assert packets[2] == frames[2] and packets[4] == frames[4] and packets[3] != frames[3]
    assert recorder.audio(999_999) is None


@needs_ffmpeg
async def test_audio_plays_in_a_standard_decoder(recorder, opus_lib):
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 440)), T0)
    assert recorder.flush()
    [t] = recorder.list(5002, T0 - 1, T0 + 10)
    pcm = await decode_file(b"".join(recorder.audio(t["id"])), 60)
    assert abs(len(pcm) / SAMPLE_RATE - 1.0) < 0.1
    assert abs(peak_hz(pcm, SAMPLE_RATE) - 440) < 5


@needs_ffmpeg
async def test_mix_places_each_transmission_at_its_time(recorder, opus_lib):
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 440)), T0 + 2)  # 440 Hz de 2 à 3 s
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 880)), T0 + 5, origin=WINGMAN, freq=F124)  # de 5 à 6 s
    assert recorder.flush()
    pcm = await decode_file(b"".join(recorder.mix(5002, T0, T0 + 40)), 600)
    assert abs(len(pcm) / SAMPLE_RATE - 40) < 0.1  # une fenêtre de 30 s, puis le reste
    second = lambda s: pcm[int(s * SAMPLE_RATE) : int((s + 0.8) * SAMPLE_RATE)]  # noqa: E731
    assert np.abs(second(0.5)).max() < 300  # silence avant
    assert abs(peak_hz(second(2.1), SAMPLE_RATE) - 440) < 5
    assert abs(peak_hz(second(5.1), SAMPLE_RATE) - 880) < 5
    assert np.abs(second(30)).max() < 300
    only_124 = await decode_file(b"".join(recorder.mix(5002, T0, T0 + 10, [F124])), 600)
    assert np.abs(only_124[2 * SAMPLE_RATE : 3 * SAMPLE_RATE]).max() < 300


def test_only_one_mix_at_a_time(recorder):
    from srs_gateway.recording import MixBusy

    recorder._mixing.acquire()  # un mixage en cours
    try:
        with pytest.raises(MixBusy):
            recorder.mix(5002, T0, T0 + 10)
    finally:
        recorder._mixing.release()
    pending = recorder.mix(5002, T0, T0 + 1)  # calculé : le verrou est rendu avant la lecture
    assert not recorder._mixing.locked()
    assert b"".join(pending)


def test_mix_silence_costs_little(recorder):
    """Une heure de silence : la trame de silence recopiée, pas 90 000 encodages."""
    data = b"".join(recorder.mix(5002, T0, T0 + 3600))
    packets = [p for page in parse_pages(data)[2:] for p in page[2]]
    assert len(packets) == 3600 * SAMPLE_RATE // FRAME_SAMPLES
    assert len(set(packets[3:])) == 1


MPEG2_L3_KBPS = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
MPEG2_RATES = (22050, 24000, 16000)


def mp3_frames(data: bytes) -> list[tuple[int, int]]:
    """Les en-têtes de trame d'un MP3 MPEG-2 Layer III qui n'est fait que de trames : (kbit/s, Hz) de
    chacune. Un octet hors trame (ID3, Xing, autre chose) fait échouer."""
    frames, pos = [], 0
    while pos < len(data):
        b1, b2, b3 = data[pos + 1], data[pos + 2], data[pos + 3]
        assert data[pos] == 0xFF and b1 & 0xE0 == 0xE0, f"pas d'en-tête de trame à l'octet {pos}"
        assert (b1 >> 3) & 3 == 2 and (b1 >> 1) & 3 == 1, "pas du MPEG-2 Layer III"
        kbps, rate = MPEG2_L3_KBPS[b2 >> 4], MPEG2_RATES[(b2 >> 2) & 3]
        assert (b3 >> 6) == 3, "pas mono"
        frames.append((kbps, rate))
        pos += 72 * kbps * 1000 // rate + ((b2 >> 1) & 1)
    assert pos == len(data)
    return frames


@needs_ffmpeg
async def test_mix_mp3_is_constant_bitrate_and_places_each_transmission(recorder, opus_lib):
    """Pour Tacview, qui lit par les décodeurs de Windows : MP3 à débit constant, mono 16 kHz."""
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 440)), T0 + 2)  # 440 Hz de 2 à 3 s
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 880)), T0 + 35, origin=WINGMAN, freq=F124)  # 2e fenêtre
    assert recorder.flush()
    data = b"".join(recorder.mix(5002, T0, T0 + 40, fmt="mp3"))
    frames = mp3_frames(data)
    assert set(frames) == {(32, 16000)}
    # trames de 576 échantillons ; 70 ms de retard de l'encodeur et la dernière trame complétée en plus
    assert 0 <= len(frames) * 576 / SAMPLE_RATE - 40 < 0.15
    assert len(data) == len(frames) * 144  # 32 kbit/s : 4 000 octets par seconde
    pcm = await decode_file(data, 600)
    assert abs(len(pcm) / SAMPLE_RATE - 40) < 0.15  # le retard de l'encodeur en plus, 70 ms
    second = lambda s: pcm[int(s * SAMPLE_RATE) : int((s + 0.8) * SAMPLE_RATE)]  # noqa: E731
    assert np.abs(second(0.5)).max() < 300
    assert abs(peak_hz(second(2.1), SAMPLE_RATE) - 440) < 5
    assert np.abs(second(10)).max() < 300
    assert abs(peak_hz(second(35.1), SAMPLE_RATE) - 880) < 5
    assert not recorder._mixing.locked()


@needs_ffmpeg
async def test_mix_with_the_radio_effect(recorder, opus_lib):
    """`effects="radio"` : chaque émission sonne comme dans SRS, à sa place ; sans, la voix brute."""
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 2000)), T0 + 2)  # de 2 à 3 s, 251 MHz
    speak(recorder, encode_pcm(opus_lib, tone(1.0, 100)), T0 + 35, origin=WINGMAN, freq=F124)  # 2e fenêtre
    assert recorder.flush()
    raw = await decode_file(b"".join(recorder.mix(5002, T0, T0 + 40)), 600)
    pcm = await decode_file(b"".join(recorder.mix(5002, T0, T0 + 40, effects="radio")), 600)
    assert abs(len(pcm) / SAMPLE_RATE - 40) < 0.1
    second = lambda x, s, d=0.8: x[int(s * SAMPLE_RATE) : int((s + d) * SAMPLE_RATE)]  # noqa: E731
    assert np.abs(second(pcm, 0.5, 1.4)).max() < 300  # silence avant, pas de bruit hors des émissions
    assert abs(peak_hz(second(pcm, 2.1), SAMPLE_RATE) - 2000) < 5
    assert not np.array_equal(second(pcm, 2.1), second(raw, 2.1))
    assert np.abs(second(pcm, 3.0, 0.03)).max() > 3000  # le clic de fin, juste après la dernière trame
    assert np.abs(second(pcm, 3.1, 31)).max() < 300
    # 100 Hz : hors de la bande de l'ARC-210, il n'en reste presque rien (la voix brute, elle, le garde)
    assert rms(second(pcm, 35.1)) < rms(second(raw, 35.1)) / 10
    assert not recorder._mixing.locked()
    with pytest.raises(ValueError):
        recorder.mix(5002, T0, T0 + 10, effects="reverb")
    assert not recorder._mixing.locked()


def test_mix_mp3_without_ffmpeg(recorder, monkeypatch):
    from srs_gateway import mp3
    from srs_gateway.recording import MixBusy  # noqa: F401 : le verrou doit être rendu quand même

    monkeypatch.setattr(mp3, "ffmpeg_path", lambda: None)
    with pytest.raises(mp3.Mp3Error):
        recorder.mix(5002, T0, T0 + 10, fmt="mp3")
    assert not recorder._mixing.locked()
    with pytest.raises(ValueError):
        recorder.mix(5002, T0, T0 + 10, fmt="wav")


# --------------------------------------------------------------------------- réception → enregistrement


def directory_sync(r: ServerReceiver) -> None:
    r._on_message(
        {
            "MsgType": int(MsgType.SYNC),
            "Clients": [
                {"ClientGuid": PILOT, "Name": "Zip", "Coalition": 2,
                 "RadioInfo": {"unit": "F-16C_50", "unitId": 16777472, "radios": []}},
                {"ClientGuid": WINGMAN, "Name": "Mitch", "Coalition": 1},
                {"ClientGuid": OURS, "Name": "VEAF Missions 1", "Coalition": 0},
            ],
        }
    )  # fmt: skip


def test_receiver_feeds_only_a_recorded_server(recorder):
    other = ServerReceiver(5102, "127.0.0.1", "VEAF Écoute", recorder=recorder)
    assert other.recorder is None  # serveur sans `record = true` : rien ne part vers l'enregistreur
    assert ServerReceiver(5002, "127.0.0.1", "VEAF Écoute").recorder is None


def test_receiver_records_pilots_and_gateway_messages(recorder):
    rx = ServerReceiver(5002, "127.0.0.1", "VEAF Écoute", own_guids=[OURS], recorder=recorder)
    directory_sync(rx)
    for n in range(3):
        rx.ingest(packet(number=n), 100 + n * 0.04, T0 + n * 0.04)
        rx.ingest(packet(origin=OURS, freqs=((F124, 0, 0),), number=n), 100 + n * 0.04, T0 + n * 0.04)
    rx.sweep(200)
    assert recorder.flush()
    found = {t["sender"]: t for t in recorder.list(5002, T0 - 1, T0 + 10)}
    assert found["Zip"]["kind"] == KIND_SRS
    assert (found["Zip"]["unit"], found["Zip"]["unit_id"]) == ("F-16C_50", 16777472)
    assert found["VEAF Missions 1"]["kind"] == KIND_GATEWAY and found["VEAF Missions 1"]["unit"] is None
    assert [t.frequency_hz for t in rx.history] == [F251]  # l'historique ignore toujours la passerelle


def test_receiver_records_the_site_radio_at_the_source(recorder):
    rx = ServerReceiver(5002, "127.0.0.1", "VEAF Écoute", recorder=recorder)
    web = short_guid()
    rx._virtual[web] = {"ClientGuid": web}
    for n in range(3):
        pkt = VoicePacket(b"\x01", (F251, 243e6), (0, 0), (0, 0), UNIT_ID, n, 0, web, web)
        rx.record_outgoing(pkt, "WEB Zip", 2, "42", 100 + n * 0.04, T0 + n * 0.04)
        rx.ingest(pkt.encode(), 100 + n * 0.04, T0 + n * 0.04)  # retour éventuel par SRS : écarté
    rx.sweep(200)
    assert recorder.flush()
    found = recorder.list(5002, T0 - 1, T0 + 10)
    assert sorted(t["frequency_mhz"] for t in found) == [243.0, 251.0]
    assert {(t["kind"], t["sender"]) for t in found} == {(KIND_WEB, "WEB Zip")}
    assert recorder.delete(site_user="42") == 2


def test_a_copied_web_guid_does_not_escape_recording(recorder):
    """Un client qui reprend le GUID d'un utilisateur web est quand même enregistré."""
    rx = ServerReceiver(5002, "127.0.0.1", "VEAF Écoute", recorder=recorder)
    web = short_guid()
    rx._virtual[web] = {"ClientGuid": web}
    rx.record_outgoing(VoicePacket(b"\x01", (F251,), (0,), (0,), UNIT_ID, 1, 0, web, web), "WEB Zip", 2, "42",
                       100, T0)  # fmt: skip
    forged = VoicePacket(b"\x02", (F124,), (0,), (0,), UNIT_ID, 9000, 0, web, web)
    rx.ingest(forged.encode(), 100, T0)
    same_number = VoicePacket(b"\x03", (F124,), (0,), (0,), UNIT_ID, 1, 0, web, web)  # autre audio
    rx.ingest(same_number.encode(), 100.04, T0 + 0.04)
    rx.sweep(200)
    assert recorder.flush()
    assert sorted(t["frequency_mhz"] for t in recorder.list(5002, T0 - 1, T0 + 10)) == [124.0, 251.0]
