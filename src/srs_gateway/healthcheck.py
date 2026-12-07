"""Contrôle de santé du conteneur : le port d'écoute de la configuration répond-il ?

`python -m srs_gateway.healthcheck` : code 0 si le port accepte une connexion, 1 sinon.
Lit seulement `gateway.listen_port` (8080 par défaut) : pas besoin de la clé d'API.
"""

from __future__ import annotations

import os
import socket
import sys
import tomllib
from pathlib import Path

from .config import DEFAULT_CONFIG, ENV_CONFIG


def listen_port(path: Path) -> int:
    try:
        with path.open("rb") as f:
            port = tomllib.load(f).get("gateway", {}).get("listen_port", 8080)
    except (OSError, tomllib.TOMLDecodeError):
        return 8080
    return port if isinstance(port, int) else 8080


def main() -> int:
    port = listen_port(Path(os.environ.get(ENV_CONFIG) or DEFAULT_CONFIG))
    try:
        socket.create_connection(("127.0.0.1", port), 3).close()
    except OSError as e:
        print(f"port {port} : {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
