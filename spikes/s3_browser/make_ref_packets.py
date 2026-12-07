"""Fabrique les trames Opus de référence du spike S3, encodées par libopus natif comme SRS.

16 kHz mono, trames de 40 ms (640 échantillons), application VoIP, débit par défaut.
Signal : 440 Hz + 1200 Hz, 1 s (25 trames). Sortie : une ligne JS à coller dans index.html.
Usage : python make_ref_packets.py <chemin de opus.dll ou libopus.so>
"""
import base64
import ctypes
import json
import math
import sys

lib = ctypes.CDLL(sys.argv[1])
lib.opus_get_version_string.restype = ctypes.c_char_p
lib.opus_encoder_create.restype = ctypes.c_void_p
lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
lib.opus_encode.restype = ctypes.c_int32
lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_char_p, ctypes.c_int32]
err = ctypes.c_int()
enc = lib.opus_encoder_create(16000, 1, 2048, ctypes.byref(err))  # 2048 = OPUS_APPLICATION_VOIP
assert err.value == 0, err.value
frames = []
buf = ctypes.create_string_buffer(4000)
for f in range(25):
    pcm = (ctypes.c_int16 * 640)()
    for i in range(640):
        t = (f * 640 + i) / 16000
        pcm[i] = int(32767 * 0.3 * (math.sin(2 * math.pi * 440 * t) + math.sin(2 * math.pi * 1200 * t)) / 2)
    n = lib.opus_encode(enc, pcm, 640, buf, 4000)
    assert n > 0, n
    frames.append(base64.b64encode(buf.raw[:n]).decode())
print("const REF = " + json.dumps({"lib": lib.opus_get_version_string().decode(), "frames": frames}) + ";")
