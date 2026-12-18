"""Mesure de charge de la réception.

    python load_rx.py server N                    # faux SRS + N émetteurs simulés (processus à part)
    python load_rx.py client PORT SUBS SECONDS N [DIR]  # réception seule, mesurée (RSS : psapi, Windows)

Avec DIR : la réception enregistre aussi (FEAT-RADIO-RECORDING-REPLAY), dans DIR ; le CPU compté est celui
de tout le processus, fil d'écriture compris.

Le serveur attend la connexion Gateway, puis envoie N émetteurs × 25 paquets/s (81 octets d'Opus, comme
mesuré en S1), chacun sur sa fréquence : 10 s de parole, 0,5 s de silence, et ainsi de suite.
Le client s'abonne avec SUBS abonnés de deux fréquences chacun, qui lisent tout.
"""

import asyncio
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

TESTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tests")
sys.path.insert(0, TESTS)

from fakesrs import FakeSrsServer  # noqa: E402

from srs_gateway.protocol import UNIT_ID, VoicePacket, short_guid  # noqa: E402
from srs_gateway.receiver import ServerReceiver  # noqa: E402
from srs_gateway.recording import Recorder  # noqa: E402
from srs_gateway.srs_client import Timing  # noqa: E402


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD)] + [
        (n, ctypes.c_size_t)
        for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                  "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")
    ]


def rss_mb() -> float:
    c = PMC()
    c.cb = ctypes.sizeof(c)
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD]
    k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
    return c.WorkingSetSize / 1e6


async def server(n_emitters: int):
    srv = await FakeSrsServer().start()
    srv.directory = []
    guids = [short_guid() for _ in range(n_emitters)]
    srv.directory = [{"ClientGuid": g, "Name": f"Pilote {i}", "Coalition": 1 + i % 2} for i, g in enumerate(guids)]
    print(srv.port, flush=True)
    while not any(g in srv.udp_addrs for g in srv.gateway_guids):
        await asyncio.sleep(0.05)
    audio = os.urandom(81)
    loop = asyncio.get_running_loop()
    start = loop.time()
    i = 0
    while True:
        for k, g in enumerate(guids):
            srv.inject_voice(VoicePacket(audio, (250e6 + k * 1e6,), (0,), (0,), UNIT_ID, i, 0, g, g))
        i += 1
        # 40 ms, toutes les 250 transmissions on coupe 0,5 s pour faire des débuts et fins
        delay = start + i * 0.04 - loop.time()
        if i % 250 == 0:
            await asyncio.sleep(0.5)
            start += 0.5
        elif delay > 0:
            await asyncio.sleep(delay)


async def client(port: int, subs: int, seconds: float, n_emitters: int, directory: str | None = None):
    recorder = None
    if directory:
        recorder = Recorder(directory, [port], None, min_free_mb=0)
        recorder.start()
    rx = ServerReceiver(port, "127.0.0.1", "VEAF Écoute", timing=Timing(), recorder=recorder)
    consumers = []
    got = [0]

    async def consume(sub):
        async for _ in sub:
            got[0] += 1

    for s in range(subs):
        sub = rx.subscribe([250e6 + (s % n_emitters) * 1e6, 250e6 + ((s + 1) % n_emitters) * 1e6])
        consumers.append(asyncio.create_task(consume(sub)))
    rx.start()
    await rx.conn.wait_connected(10)
    await asyncio.sleep(5)  # chauffe
    c0, w0, p0, g0 = time.process_time(), time.perf_counter(), rx.stats.packets, got[0]
    await asyncio.sleep(seconds)
    c1, w1, p1, g1 = time.process_time(), time.perf_counter(), rx.stats.packets, got[0]
    print(
        f"émetteurs={n_emitters} abonnés={subs} durée={w1 - w0:.1f}s paquets={p1 - p0} "
        f"({(p1 - p0) / (w1 - w0):.0f}/s) livrés={g1 - g0} CPU={c1 - c0:.2f}s "
        f"soit {100 * (c1 - c0) / (w1 - w0):.2f} % d'un cœur ; RSS={rss_mb():.1f} Mo ; "
        f"historique={len(rx.history)} transmissions={rx.stats.transmissions}",
        flush=True,
    )
    await rx.close()
    if recorder is not None:
        recorder.close()
        st = recorder.stats[port]
        print(f"enregistré : {st.recorded} émissions, {st.bytes} octets d'Opus, erreurs={st.errors}", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "server":
        asyncio.run(server(int(sys.argv[2])))
    else:
        rec_dir = sys.argv[6] if len(sys.argv) > 6 else None
        asyncio.run(client(int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4]), int(sys.argv[5]), rec_dir))
