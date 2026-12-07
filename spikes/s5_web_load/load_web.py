"""Mesure de charge du client web (étape c), contre un vrai serveur SRS lancé en local (Windows).

    python spikes/s5_web_load/load_web.py N [TALKERS] [SECONDS]

Monte : `SRS-Server-Commandline.exe` (`SRS_SERVER_EXE`, sécurité par coalition coupée comme chez VEAF), la
passerelle dans un processus à part (`python -m srs_gateway`, libopus par `OPUS_LIBRARY`), deux pilotes SRS
qui parlent sans arrêt sur 251.0 et 124.0 (25 paquets/s, 81 octets d'Opus, la taille mesurée en S1), puis N
navigateurs simulés (WebSocket), réglés sur ces deux fréquences. TALKERS d'entre eux émettent aussi en continu
(25 trames/s de 96 octets, la moyenne de Chromium en S3) sur une troisième fréquence, 30.0.

Mesure sur SECONDS secondes (30 par défaut), après 5 s de chauffe : CPU et mémoire de la passerelle et du
serveur SRS (GetProcessTimes, K32GetProcessMemoryInfo), trames et octets reçus par les navigateurs.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from srs_gateway.protocol import (  # noqa: E402
    GUID_LEN,
    MsgType,
    VoicePacket,
    client_state,
    encode_message,
    short_guid,
)
from srs_gateway.web import DOWN_HEADER, FRAME_VOICE, UP_HEADER  # noqa: E402

SRS_PORT = 5997
GW_PORT = 8097
KEY = "cle-de-mesure-0123456789"

# --------------------------------------------------------------------------- mesure d'un processus (Windows)


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD)] + [
        (n, ctypes.c_size_t)
        for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                  "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")
    ]  # fmt: skip


k32 = ctypes.windll.kernel32
k32.OpenProcess.restype = ctypes.c_void_p
k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wt.FILETIME)] * 4
k32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD]


class Probe:
    def __init__(self, pid: int):
        self.h = k32.OpenProcess(0x1000 | 0x0400 | 0x0010, False, pid)

    def cpu_s(self) -> float:
        c, e, k, u = (wt.FILETIME() for _ in range(4))
        k32.GetProcessTimes(self.h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u))
        return sum((t.dwHighDateTime << 32 | t.dwLowDateTime) for t in (k, u)) / 1e7

    def rss_mb(self) -> float:
        m = PMC()
        m.cb = ctypes.sizeof(m)
        k32.K32GetProcessMemoryInfo(self.h, ctypes.byref(m), m.cb)
        return m.WorkingSetSize / 1e6


def real_pid(pid: int) -> int:
    """Le python.exe d'un venv Windows relance l'interpréteur de base en processus fils : c'est lui qu'on mesure."""
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}' | Select-Object -First 1).ProcessId"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()  # fmt: skip
    return int(out) if out.isdigit() else pid


# --------------------------------------------------------------------------- pilotes SRS


class Pilot(asyncio.DatagramProtocol):
    def __init__(self, name: str, freq_mhz: float):
        self.guid = short_guid()
        self.freq = freq_mhz * 1e6
        self.state = client_state(self.guid, name, 2, self.freq)
        self.ready = asyncio.Event()

    async def connect(self):
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", SRS_PORT, limit=4 * 1024 * 1024)
        self.writer.write(encode_message(MsgType.SYNC, self.state))
        self.drain = asyncio.create_task(self._drain())
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(lambda: self, remote_addr=("127.0.0.1", SRS_PORT))
        for _ in range(100):
            self.transport.sendto(self.guid.encode())
            if self.ready.is_set():
                return
            await asyncio.sleep(0.1)
        raise RuntimeError("pilote : mise en route UDP impossible")

    async def _drain(self):
        while await self.reader.readline():
            pass

    def datagram_received(self, data, addr):
        if len(data) == GUID_LEN:
            self.ready.set()

    async def talk_forever(self):
        audio = os.urandom(81)
        n = 0
        t0 = time.perf_counter()
        while True:
            n += 1
            pkt = VoicePacket(audio, (self.freq,), (0,), (0,), 1, n, 0, self.guid, self.guid)
            self.transport.sendto(pkt.encode())
            await asyncio.sleep(max(0.0, t0 + n * 0.04 - time.perf_counter()))


# --------------------------------------------------------------------------- navigateurs simulés


class Browser:
    def __init__(self, i: int, talker: bool):
        self.i = i
        self.talker = talker
        self.frames = 0
        self.bytes = 0
        self.sent = 0

    async def run(self, client: httpx.AsyncClient):
        body = {"user": f"u{self.i}", "nickname": f"Mesure {self.i}", "srs_port": SRS_PORT, "transmit": True}
        r = await client.post("/web/tickets", json=body, headers={"X-API-Key": KEY})
        r.raise_for_status()
        url = f"ws://127.0.0.1:{GW_PORT}/web/ws"
        async with websockets.connect(url, max_queue=None) as ws:
            await ws.send(json.dumps({"type": "auth", "ticket": r.json()["ticket"]}))
            radios = [{"freq_mhz": 251.0}, {"freq_mhz": 124.0}, {"freq_mhz": 30.0}]
            await ws.send(json.dumps({"type": "tune", "radios": radios}))
            talk = asyncio.create_task(self._talk(ws)) if self.talker else None
            try:
                async for msg in ws:
                    if isinstance(msg, bytes) and msg[0] == FRAME_VOICE:
                        self.frames += 1
                        self.bytes += len(msg)
            finally:
                if talk:
                    talk.cancel()

    async def _talk(self, ws):
        await asyncio.sleep(1)
        opus = os.urandom(96)
        t0 = time.perf_counter()
        n = 0
        while True:
            n += 1
            await ws.send(UP_HEADER.pack(FRAME_VOICE, 2) + opus)
            self.sent += 1
            await asyncio.sleep(max(0.0, t0 + n * 0.04 - time.perf_counter()))


# --------------------------------------------------------------------------- montage


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_port(port: int, proc: subprocess.Popen, what: str):
    deadline = time.monotonic() + 60
    while not port_open(port):
        if proc.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError(f"{what} n'a pas démarré")
        time.sleep(0.2)


async def main(n: int, talkers: int, seconds: float):
    srs_exe = os.environ["SRS_SERVER_EXE"]
    opus = os.environ["OPUS_LIBRARY"]
    work = Path(tempfile.mkdtemp(prefix="load_web_"))
    (work / "server.cfg").write_text("[Server Settings]\nUPNP_ENABLED=false\n", encoding="utf-8")
    config = work / "config.toml"
    config.write_text(
        f"""
[gateway]
listen_host = "127.0.0.1"
listen_port = {GW_PORT}
log_level = "WARNING"
[[clients]]
name = "site"
key_env = "LOAD_KEY"
[[servers]]
srs_port = {SRS_PORT}
host = "127.0.0.1"
[web]
max_sessions = 200
max_sessions_per_server = 200
max_tx_s = 3600
[tts]
voices_dir = "{(ROOT / 'voices').as_posix()}"
cache_dir = "{(work / 'cache').as_posix()}"
default_voice = "en_GB-cori-medium"
allowed_voices = ["en_GB-cori-medium"]
[opus]
library = "{Path(opus).as_posix()}"
""",
        encoding="utf-8",
    )
    srs = subprocess.Popen(
        [srs_exe, "-p", str(SRS_PORT), "--serverBindIP", "127.0.0.1", "--coalitionSecurity", "false"],
        cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    gw = None
    try:
        wait_port(SRS_PORT, srs, "le serveur SRS")
        gw = subprocess.Popen(
            [sys.executable, "-m", "srs_gateway", "--config", str(config)],
            env={**os.environ, "LOAD_KEY": KEY, "PYTHONPATH": str(ROOT / "src")},
        )
        wait_port(GW_PORT, gw, "la passerelle")
        await asyncio.sleep(3)  # connexions SRS de la passerelle
        pilots = [Pilot("Pilote 251", 251.0), Pilot("Pilote 124", 124.0)]
        for p in pilots:
            await p.connect()
        talking = [asyncio.create_task(p.talk_forever()) for p in pilots]
        browsers = [Browser(i, i < talkers) for i in range(n)]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{GW_PORT}") as client:
            tasks = [asyncio.create_task(b.run(client)) for b in browsers]
            await asyncio.sleep(5)
            gp, sp = Probe(real_pid(gw.pid)), Probe(srs.pid)
            f0, b0, s0 = sum(b.frames for b in browsers), sum(b.bytes for b in browsers), sum(b.sent for b in browsers)
            g0, c0, t0 = gp.cpu_s(), sp.cpu_s(), time.perf_counter()
            await asyncio.sleep(seconds)
            dt = time.perf_counter() - t0
            g_cpu, s_cpu = (gp.cpu_s() - g0) / dt, (sp.cpu_s() - c0) / dt
            frames = (sum(b.frames for b in browsers) - f0) / dt
            nbytes = (sum(b.bytes for b in browsers) - b0) / dt
            sent = (sum(b.sent for b in browsers) - s0) / dt
            failed = [t for t in tasks if t.done() and t.exception()]
            r = await client.get("/health", headers={"X-API-Key": KEY})
            sessions = r.json()["servers"][0]["web_sessions"]
            print(
                f"N={n} émetteurs web={talkers} sessions={sessions} échecs={len(failed)} | "
                f"passerelle : CPU {100 * g_cpu:.1f} % d'un cœur, RSS {gp.rss_mb():.0f} Mo | "
                f"SRS : CPU {100 * s_cpu:.1f} %, RSS {sp.rss_mb():.0f} Mo | "
                f"descente : {frames:.0f} trames/s, {8 * nbytes / 1000:.0f} kbit/s au total, "
                f"{8 * nbytes / 1000 / max(n, 1):.1f} kbit/s par navigateur | montée : {sent:.0f} trames/s",
                flush=True,
            )
            for t in tasks + talking:
                t.cancel()
    finally:
        if gw is not None:
            gw.terminate()
            gw.wait(10)
        srs.terminate()  # seulement le serveur SRS de mesure lancé ci-dessus
        srs.wait(10)


if __name__ == "__main__":
    args = sys.argv[1:]
    asyncio.run(main(int(args[0]), int(args[1]) if len(args) > 1 else 0, float(args[2]) if len(args) > 2 else 30))
