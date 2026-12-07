from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fakesrs import FakeSrsServer

from srs_gateway.opus import OpusError, load_library
from srs_gateway.protocol import SAMPLE_RATE
from srs_gateway.srs_client import Timing

FAST = Timing(
    connect_timeout_s=2.0,
    tcp_ping_interval_s=0.2,
    full_update_interval_s=0.5,
    udp_ping_interval_s=0.2,
    udp_handshake_retry_s=0.05,
    sync_retry_s=0.1,
    udp_timeout_s=0.6,
    backoff_initial_s=0.05,
    backoff_max_s=0.2,
    stable_after_s=5.0,
)


@pytest.fixture(scope="session")
def opus_lib():
    """libopus : `OPUS_LIBRARY` (opus.dll de la release SRS sous Windows) ou celle du système."""
    try:
        return load_library(os.environ.get("OPUS_LIBRARY"))
    except OpusError as e:
        pytest.skip(str(e))


@pytest.fixture
async def fake_srs():
    server = await FakeSrsServer().start()
    yield server
    await server.stop()


def tone(seconds: float, freq: float = 440.0, rate: int = SAMPLE_RATE, amplitude: float = 8000) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (amplitude * np.sin(2 * np.pi * freq * t)).astype(np.int16)
