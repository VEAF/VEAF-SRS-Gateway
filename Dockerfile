# Passerelle SRS VEAF — image pour docker2 (Debian, CPU virtuel kvm64 sans SSE4 ni AVX).
FROM python:3.12-slim

# libopus0 : encodage Opus par ctypes. ffmpeg : décodage MP3/OGG pour /play.
# Paquets Debian compilés pour le x86-64 de base : sûrs sur kvm64.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libopus0 ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --home-dir /data --no-create-home gateway \
    && mkdir -p /data/voices /data/cache /config \
    && chown -R gateway /data

WORKDIR /app
# Versions figées : NumPy 2.3 (la 2.4 exige x86-64-v2 et ne démarre pas sur kvm64).
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .

ENV PYTHONUNBUFFERED=1 \
    SRS_GATEWAY_CONFIG=/config/config.toml
USER gateway
VOLUME ["/data"]
EXPOSE 8080
# Le contrôle suit gateway.listen_port de la configuration montée.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD ["python", "-m", "srs_gateway.healthcheck"]
CMD ["srs-gateway"]
