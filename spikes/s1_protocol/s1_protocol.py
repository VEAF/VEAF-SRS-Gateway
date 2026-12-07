"""Spike S1 -- jetable. Client SRS minimal en Python, testé contre un serveur SRS local.

Ce que le script vérifie, sur un serveur SRS 2.4.1.0 lancé en local avec
`--coalitionSecurity true --testFrequencies 108.0` :

  T1  Une émission TTS Piper sur 251.0 AM, coalition bleue :
      entendue par un récepteur bleu réglé sur 251.0, pas par un rouge (sécurité par coalition),
      reçue par un client Gateway sans radio et d'une autre coalition.
  T2  Une émission sur la fréquence de test 108.0 : renvoyée à l'émetteur seul (+ Gateway).
  T3  Un client virtuel déclaré par la connexion Gateway (GATEWAY_CLIENT_FULL_UPDATE)
      parle sur 251.0 : le récepteur bleu le voit dans son annuaire et l'entend.
  T4  Le mot de passe EAM donne la coalition attendue (bon et mauvais mot de passe).

Usage :
  python s1_protocol.py --opus-dll <chemin opus.dll> --voice <modèle .onnx> [--port 5999]

Ce code n'est pas la passerelle : il sert à prouver le protocole et à mesurer.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import json
import struct
import time
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

SRS_VERSION = "2.4.1.0"
SAMPLE_RATE = 16000
FRAME_MS = 40
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 640
GUID_LEN = 22
MAX_RADIOS = 11

# MsgType (Common/Models/NetworkMessage.cs)
UPDATE, PING, SYNC, RADIO_UPDATE, SERVER_SETTINGS, CLIENT_DISCONNECT, VERSION_MISMATCH = range(7)
EAM_PASSWORD, EAM_DISCONNECT, GW_FULL_UPDATE, GW_METADATA_UPDATE, GW_DISCONNECT = range(7, 12)

# Modulation (Common/Models/Player/Modulation.cs)
AM, FM, INTERCOM, DISABLED = 0, 1, 2, 3


def short_guid() -> str:
    """ShortGuid SRS : base64 url-safe d'un GUID, sans '==', 22 caractères ASCII."""
    return base64.urlsafe_b64encode(uuid.uuid4().bytes).decode("ascii")[:GUID_LEN]


# --------------------------------------------------------------------------- Opus (libopus via ctypes)

class Opus:
    OPUS_APPLICATION_VOIP = 2048

    def __init__(self, dll_path: str):
        self.lib = ctypes.CDLL(dll_path)
        self.lib.opus_encoder_create.restype = ctypes.c_void_p
        self.lib.opus_encoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.lib.opus_encode.restype = ctypes.c_int
        self.lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
                                         ctypes.c_char_p, ctypes.c_int]
        self.lib.opus_decoder_create.restype = ctypes.c_void_p
        self.lib.opus_decoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.lib.opus_decode.restype = ctypes.c_int
        self.lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int,
                                         ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]

    def encoder(self):
        err = ctypes.c_int()
        enc = self.lib.opus_encoder_create(SAMPLE_RATE, 1, self.OPUS_APPLICATION_VOIP, ctypes.byref(err))
        assert err.value == 0, f"opus_encoder_create: {err.value}"
        return enc

    def decoder(self):
        err = ctypes.c_int()
        dec = self.lib.opus_decoder_create(SAMPLE_RATE, 1, ctypes.byref(err))
        assert err.value == 0, f"opus_decoder_create: {err.value}"
        return dec

    def encode(self, enc, pcm_frame: np.ndarray) -> bytes:
        out = ctypes.create_string_buffer(4000)
        pcm = np.ascontiguousarray(pcm_frame, dtype=np.int16)
        n = self.lib.opus_encode(enc, pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)), FRAME_SAMPLES, out, 4000)
        assert n > 0, f"opus_encode: {n}"
        return out.raw[:n]

    def decode(self, dec, data: bytes) -> np.ndarray:
        pcm = np.zeros(SAMPLE_RATE // 10, dtype=np.int16)  # place pour 100 ms
        n = self.lib.opus_decode(dec, data, len(data), pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                                 len(pcm), 0)
        assert n > 0, f"opus_decode: {n}"
        return pcm[:n].copy()


# --------------------------------------------------------------------------- Paquet voix (Common/Models/UDPVoicePacket.cs)

@dataclass
class VoicePacket:
    audio: bytes
    freqs: list[float]
    mods: list[int]
    encs: list[int]
    unit_id: int
    packet_number: int
    retransmit: int
    origin_guid: str
    sender_guid: str


def encode_voice(p: VoicePacket) -> bytes:
    freq_part = b"".join(struct.pack("<dBB", f, m, e) for f, m, e in zip(p.freqs, p.mods, p.encs))
    fixed = (struct.pack("<IQB", p.unit_id, p.packet_number, p.retransmit)
             + p.origin_guid.encode("ascii") + p.sender_guid.encode("ascii"))
    total = 6 + len(p.audio) + len(freq_part) + len(fixed)
    return struct.pack("<HHH", total, len(p.audio), len(freq_part)) + p.audio + freq_part + fixed


def decode_voice(raw: bytes) -> VoicePacket:
    _total, audio_len, freq_len = struct.unpack_from("<HHH", raw, 0)
    audio = raw[6:6 + audio_len]
    freqs, mods, encs = [], [], []
    off = 6 + audio_len
    for _ in range(freq_len // 10):
        f, m, e = struct.unpack_from("<dBB", raw, off)
        freqs.append(f), mods.append(m), encs.append(e)
        off += 10
    unit_id, number, retransmit = struct.unpack_from("<IQB", raw, off)
    origin = raw[-2 * GUID_LEN:-GUID_LEN].decode("ascii")
    sender = raw[-GUID_LEN:].decode("ascii")
    return VoicePacket(audio, freqs, mods, encs, unit_id, number, retransmit, origin, sender)


# --------------------------------------------------------------------------- Client SRS

def radio(freq_mhz: float | None, mod: int = AM) -> dict:
    if freq_mhz is None:
        return {"enc": False, "encKey": 0, "freq": 1.0, "modulation": DISABLED, "secFreq": 1.0, "retransmit": False}
    return {"enc": False, "encKey": 0, "freq": freq_mhz * 1e6, "modulation": mod, "secFreq": 1.0, "retransmit": False}


def client_state(guid: str, name: str, coalition: int, tuned: list[float], gateway=False,
                 gateway_client=False, unit_id=100000) -> dict:
    radios = [radio(None)] * MAX_RADIOS
    for i, f in enumerate(tuned, start=1):  # la radio 0 est l'intercom
        radios[i] = radio(f)
    return {
        "ClientGuid": guid, "Name": name, "Coalition": coalition, "AllowRecord": False, "Seat": 0,
        "Gateway": gateway, "GatewayClient": gateway_client,
        "LatLngPosition": {"lat": 0.0, "lng": 0.0, "alt": 0.0},
        "RadioInfo": {"radios": radios, "unit": "EXTERNAL", "unitId": unit_id,
                      "ambient": {"vol": 1.0, "abType": ""}},
    }


@dataclass
class Received:
    by_sender: dict[str, list[VoicePacket]] = field(default_factory=dict)

    def add(self, p: VoicePacket):
        self.by_sender.setdefault(p.sender_guid, []).append(p)


class SrsClient(asyncio.DatagramProtocol):
    def __init__(self, name: str, coalition: int, tuned: list[float], host: str, port: int, gateway=False):
        self.guid = short_guid()
        self.name, self.host, self.port = name, host, port
        self.state = client_state(self.guid, name, coalition, tuned, gateway=gateway)
        self.directory: dict[str, dict] = {}
        self.server_settings: dict = {}
        self.server_version: str | None = None
        self.received = Received()
        self.eam_replies: list[int] = []
        self.udp_ready = asyncio.Event()
        self.synced = asyncio.Event()
        self.packet_number = 1
        self.transport = None

    # ----- TCP
    async def connect(self):
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port, limit=4 * 1024 * 1024)
        self._tcp_task = asyncio.create_task(self._read_loop())
        await self.send({"Client": self.state, "MsgType": SYNC})
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: self, remote_addr=(self.host, self.port))
        self._ping_task = asyncio.create_task(self._udp_ping_loop())
        await asyncio.wait_for(self.synced.wait(), 5)
        await asyncio.wait_for(self.udp_ready.wait(), 5)

    async def send(self, msg: dict):
        msg = {**msg, "Version": SRS_VERSION}
        self.writer.write((json.dumps(msg) + "\n").encode("utf-8"))
        await self.writer.drain()

    async def _read_loop(self):
        while line := await self.reader.readline():
            msg = json.loads(line)
            t, c = msg.get("MsgType"), msg.get("Client")
            if t == SYNC:
                self.server_version = msg.get("Version")
                self.server_settings = msg.get("ServerSettings") or {}
                for other in msg.get("Clients") or []:
                    self.directory[other["ClientGuid"]] = other
                self.synced.set()
            elif t in (UPDATE, RADIO_UPDATE) and c:
                self.directory.setdefault(c["ClientGuid"], {}).update(c)
            elif t == CLIENT_DISCONNECT and c:
                self.directory.pop(c["ClientGuid"], None)
            elif t == EAM_PASSWORD and c:
                self.eam_replies.append(c.get("Coalition", 0))

    # ----- UDP
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if len(data) == GUID_LEN:
            self.udp_ready.set()
        elif len(data) > GUID_LEN:
            self.received.add(decode_voice(data))

    async def _udp_ping_loop(self):
        while True:
            self.transport.sendto(self.guid.encode("ascii"))
            await asyncio.sleep(0.5 if not self.udp_ready.is_set() else 15)

    async def transmit(self, opus_frames: list[bytes], freqs: list[float], mods: list[int],
                       sender_guid: str | None = None) -> list[float]:
        """Envoie une trame toutes les 40 ms, calée sur l'horloge (pas de dérive). Rend les écarts mesurés."""
        sender = sender_guid or self.guid
        loop = asyncio.get_running_loop()
        start = loop.time()
        sent_at = []
        for i, frame in enumerate(opus_frames):
            await asyncio.sleep(max(0.0, start + i * FRAME_MS / 1000 - loop.time()))
            pkt = VoicePacket(frame, [f * 1e6 for f in freqs], mods, [0] * len(freqs), 100000,
                              self.packet_number, 0, sender, sender)
            self.packet_number += 1
            self.transport.sendto(encode_voice(pkt))
            sent_at.append(loop.time())
        return [(b - a) * 1000 for a, b in zip(sent_at, sent_at[1:])]

    async def close(self):
        for t in (self._tcp_task, self._ping_task):
            t.cancel()
        self.writer.close()
        self.transport.close()


# --------------------------------------------------------------------------- TTS

def tts_to_frames(voice, opus: Opus, text: str) -> tuple[list[bytes], dict]:
    t0, c0 = time.perf_counter(), time.process_time()
    chunks = list(voice.synthesize(text))
    pcm = np.concatenate([c.audio_int16_array for c in chunks]).astype(np.float32)
    src_rate = chunks[0].sample_rate
    t_tts = time.perf_counter() - t0
    # rééchantillonnage simple vers 16 kHz (interpolation linéaire, suffisant pour un spike)
    n_out = int(len(pcm) * SAMPLE_RATE / src_rate)
    pcm16 = np.interp(np.linspace(0, len(pcm) - 1, n_out), np.arange(len(pcm)), pcm).astype(np.int16)
    pad = (-len(pcm16)) % FRAME_SAMPLES
    pcm16 = np.concatenate([pcm16, np.zeros(pad, dtype=np.int16)])
    enc = opus.encoder()
    t1 = time.perf_counter()
    frames = [opus.encode(enc, pcm16[i:i + FRAME_SAMPLES]) for i in range(0, len(pcm16), FRAME_SAMPLES)]
    t_opus = time.perf_counter() - t1
    stats = {
        "texte": text, "duree_audio_s": round(len(pcm16) / SAMPLE_RATE, 2), "trames": len(frames),
        "tts_s": round(t_tts, 3), "opus_s": round(t_opus, 4),
        "cpu_process_s": round(time.process_time() - c0, 3),
        "octets_opus_moyen": round(sum(map(len, frames)) / len(frames), 1), "taux_source_hz": src_rate,
    }
    return frames, stats


def write_wav(path: Path, opus: Opus, packets: list[VoicePacket]):
    dec = opus.decoder()
    pcm = np.concatenate([opus.decode(dec, p.audio) for p in packets])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    return round(len(pcm) / SAMPLE_RATE, 2)


# --------------------------------------------------------------------------- Scénario

async def main(args):
    from piper_tts import PiperVoice

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    opus = Opus(args.opus_dll)
    voice = PiperVoice.load(args.voice)
    results: dict = {"checks": []}

    def check(name: str, ok: bool, detail: str = ""):
        results["checks"].append({"test": name, "ok": ok, "detail": detail})
        print(f"[{'OK ' if ok else 'KO '}] {name} {detail}")

    host, port = args.host, args.port
    tx = SrsClient("Spike TX", 2, [251.0], host, port)
    rx_blue = SrsClient("Spike RX bleu", 2, [251.0], host, port)
    rx_red = SrsClient("Spike RX rouge", 1, [251.0], host, port)
    gw = SrsClient("Spike Gateway", 0, [], host, port, gateway=True)
    clients = [tx, rx_blue, rx_red, gw]
    for c in clients:
        await c.connect()
    await asyncio.sleep(1.0)

    check("connexion + SYNC + mise en route UDP", True, f"serveur {tx.server_version}")
    check("annuaire : RX bleu voit les 3 autres",
          all(c.guid in rx_blue.directory for c in (tx, rx_red, gw)), f"{len(rx_blue.directory)} entrées")
    results["server_settings_extrait"] = {k: tx.server_settings.get(k) for k in
                                          ("COALITION_AUDIO_SECURITY", "EXTERNAL_AWACS_MODE", "TEST_FREQUENCIES",
                                           "LOS_ENABLED", "DISTANCE_ENABLED")}

    # ----- T1
    frames, stats1 = tts_to_frames(voice, opus,
                                   "Ici la tour de Kobuléti. Piste deux six en service, QNH un zéro un trois. "
                                   "Vent deux sept zéro degrés, huit nœuds.")
    results["tts_t1"] = stats1
    c0 = time.process_time()
    gaps = await tx.transmit(frames, [251.0], [AM])
    results["emission_t1"] = {"ecart_moyen_ms": round(float(np.mean(gaps)), 2),
                              "ecart_max_ms": round(float(np.max(gaps)), 2),
                              "cpu_emission_s": round(time.process_time() - c0, 3)}
    await asyncio.sleep(0.5)
    n = len(frames)
    got = {c.name: len(c.received.by_sender.get(tx.guid, [])) for c in clients}
    check("T1 RX bleu entend TX sur 251.0", got[rx_blue.name] == n, f"{got[rx_blue.name]}/{n} paquets")
    check("T1 RX rouge n'entend pas (sécurité coalition)", got[rx_red.name] == 0, f"{got[rx_red.name]} paquets")
    check("T1 Gateway (coalition 0, sans radio) reçoit tout", got[gw.name] == n, f"{got[gw.name]}/{n} paquets")
    check("T1 TX ne s'entend pas", got[tx.name] == 0, f"{got[tx.name]} paquets")
    if got[rx_blue.name]:
        results["wav_t1_s"] = write_wav(out / "t1_rx_bleu.wav", opus, rx_blue.received.by_sender[tx.guid])
        p = rx_blue.received.by_sender[tx.guid][0]
        check("T1 en-tête relu", p.freqs == [251e6] and p.mods == [AM] and p.origin_guid == tx.guid,
              f"freqs={p.freqs} mods={p.mods}")

    # ----- T2
    for c in clients:
        c.received = Received()
    frames2, _ = tts_to_frames(voice, opus, "Essai radio sur la fréquence de test.")
    await tx.transmit(frames2, [108.0], [AM])
    await asyncio.sleep(0.5)
    got = {c.name: len(c.received.by_sender.get(tx.guid, [])) for c in clients}
    check("T2 fréquence de test 108.0 : écho à l'émetteur", got[tx.name] == len(frames2),
          f"{got[tx.name]}/{len(frames2)}")
    check("T2 RX bleu (réglé 251) n'entend pas", got[rx_blue.name] == 0, f"{got[rx_blue.name]}")
    check("T2 Gateway reçoit aussi", got[gw.name] == len(frames2), f"{got[gw.name]}/{len(frames2)}")

    # ----- T3 : client virtuel porté par la connexion Gateway
    for c in clients:
        c.received = Received()
    vguid = short_guid()
    vstate = client_state(vguid, "WEB Spike", 2, [251.0], gateway_client=True)
    await gw.send({"Client": vstate, "MsgType": GW_FULL_UPDATE})
    await asyncio.sleep(0.5)
    check("T3 RX bleu voit le client virtuel", vguid in rx_blue.directory,
          f"nom={rx_blue.directory.get(vguid, {}).get('Name')}")
    frames3, _ = tts_to_frames(voice, opus, "Ici le client web, comment me recevez-vous ?")
    await gw.transmit(frames3, [251.0], [AM], sender_guid=vguid)
    await asyncio.sleep(0.5)
    got = {c.name: len(c.received.by_sender.get(vguid, [])) for c in clients}
    check("T3 RX bleu entend le client virtuel", got[rx_blue.name] == len(frames3),
          f"{got[rx_blue.name]}/{len(frames3)}")
    check("T3 RX rouge n'entend pas", got[rx_red.name] == 0, f"{got[rx_red.name]}")
    results["t3_gateway_recoit_son_virtuel"] = got[gw.name]
    if got[rx_blue.name]:
        write_wav(out / "t3_rx_bleu_virtuel.wav", opus, rx_blue.received.by_sender[vguid])
    await gw.send({"Client": vstate, "MsgType": GW_DISCONNECT})
    await asyncio.sleep(0.5)
    check("T3 retrait du client virtuel", vguid not in rx_blue.directory)

    # ----- T4 : EAM
    eam = SrsClient("Spike EAM", 0, [], host, port)
    await eam.connect()
    await eam.send({"Client": eam.state, "MsgType": EAM_PASSWORD, "ExternalAWACSModePassword": "spikeblue"})
    await eam.send({"Client": eam.state, "MsgType": EAM_PASSWORD, "ExternalAWACSModePassword": "mauvais"})
    await asyncio.sleep(0.5)
    check("T4 EAM : bon mot de passe -> 2, mauvais -> 0", eam.eam_replies == [2, 0], f"{eam.eam_replies}")
    await eam.close()

    for c in clients:
        await c.close()
    (out / "resultats.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    ko = [c for c in results["checks"] if not c["ok"]]
    print(f"\nVERDICT : {len(results['checks']) - len(ko)}/{len(results['checks'])} vérifications OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--opus-dll", required=True)
    ap.add_argument("--voice", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5999)
    ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
    asyncio.run(main(ap.parse_args()))
