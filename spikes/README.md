# Spikes

Scripts de preuve de concept jetables. Ce n'est pas le code de la passerelle.

## S1 — protocole SRS

`s1_protocol/s1_protocol.py` : client SRS minimal en Python, testé contre un serveur SRS 2.4.1.0 local.
Résultats dans `docs/ETUDE.md`, §10.

Pour le relancer (PowerShell, depuis la racine du dépôt) :

1. Créer le venv : `python -m venv spikes\.venv` puis `spikes\.venv\Scripts\python -m pip install piper-tts`.
2. Télécharger la voix : `spikes\.venv\Scripts\python -m piper.download_voices --download-dir spikes\models fr_FR-siwis-medium`.
3. Extraire `ServerCommandLine-Windows\SRS-Server-Commandline.exe` et `ExternalAudio\opus.dll` du zip de la release SRS 2.4.1.0.
4. Lancer le serveur : `SRS-Server-Commandline.exe -p 5999 --serverBindIP 127.0.0.1 --coalitionSecurity true --enableEAM true --eamBluePassword spikeblue --eamRedPassword spikered --testFrequencies 108.0`.
5. Lancer le spike : `spikes\.venv\Scripts\python spikes\s1_protocol\s1_protocol.py --opus-dll <chemin>\opus.dll --voice spikes\models\fr_FR-siwis-medium.onnx`.

La dernière ligne affiche le verdict ; les WAV reçus sont dans `spikes/s1_protocol/out/`.
