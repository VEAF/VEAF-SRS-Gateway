"""Spike S1 bis -- jetable. Test minimal sur un serveur SRS en service.

Un seul client, coalition 0, sans drapeau Gateway, aucune radio réglée.
Il émet une phrase sur une fréquence de test du serveur (écho à l'émetteur seul, personne d'autre ne
l'entend), vérifie l'écho, mesure Piper, puis se déconnecte.
Il n'affiche aucun nom de joueur : seulement le nombre de clients connectés.

Usage : python s1bis_live.py --opus-dll libopus.so.0 --voice <modèle .onnx> --host srs.veaf.org --port 5002
"""

import argparse
import asyncio
import json
import time

from s1_protocol import AM, Opus, SrsClient, tts_to_frames


async def main(args):
    from piper_tts import PiperVoice

    t0 = time.perf_counter()
    voice = PiperVoice.load(args.voice)
    load_s = time.perf_counter() - t0
    opus = Opus(args.opus_dll)
    texte = "Essai de la passerelle VEAF sur la fréquence de test. Fin de l'essai."
    frames, stats_froid = tts_to_frames(voice, opus, texte)
    _, stats_chaud = tts_to_frames(voice, opus, texte)

    c = SrsClient(args.name, 0, [], args.host, args.port)
    t1 = time.perf_counter()
    await c.connect()
    connect_s = time.perf_counter() - t1
    test_freqs = c.server_settings.get("TEST_FREQUENCIES", "")
    assert str(args.freq) in [f.strip() for f in test_freqs.split(",")] or float(args.freq) in [
        float(f) for f in test_freqs.split(",") if f.strip()], f"{args.freq} n'est pas une fréquence de test ({test_freqs})"

    cpu0 = time.process_time()
    gaps = await c.transmit(frames, [args.freq], [AM])
    cpu_tx = time.process_time() - cpu0
    await asyncio.sleep(1.0)
    echo = len(c.received.by_sender.get(c.guid, []))
    autres = sum(len(v) for k, v in c.received.by_sender.items() if k != c.guid)
    nb_clients = len(c.directory)
    await c.close()

    res = {
        "serveur_version": c.server_version,
        "frequences_test": test_freqs,
        "connexion_s": round(connect_s, 3),
        "clients_dans_annuaire": nb_clients,
        "trames_emises": len(frames),
        "echo_recu": echo,
        "paquets_d_autres_emetteurs": autres,
        "cadence_moyenne_ms": round(sum(gaps) / len(gaps), 2),
        "cadence_max_ms": round(max(gaps), 2),
        "cpu_emission_s": round(cpu_tx, 3),
        "piper_chargement_s": round(load_s, 2),
        "piper_froid": stats_froid,
        "piper_chaud": stats_chaud,
    }
    print(json.dumps(res, indent=1, ensure_ascii=False))
    ok = echo == len(frames)
    print(f"VERDICT : {'OK' if ok else 'KO'} écho {echo}/{len(frames)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--opus-dll", required=True)
    ap.add_argument("--voice", required=True)
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--freq", type=float, default=108.0)
    ap.add_argument("--name", default="VEAF Passerelle (essai)")
    asyncio.run(main(ap.parse_args()))
