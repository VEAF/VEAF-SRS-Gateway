import socket

from srs_gateway import healthcheck
from srs_gateway.config import ENV_CONFIG


def test_listen_port_from_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[gateway]\nlisten_port = 9123\n", encoding="utf-8")
    assert healthcheck.listen_port(path) == 9123
    assert healthcheck.listen_port(tmp_path / "absent.toml") == 8080


def test_main_checks_configured_port(tmp_path, monkeypatch):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        path = tmp_path / "config.toml"
        path.write_text(f"[gateway]\nlisten_port = {port}\n", encoding="utf-8")
        monkeypatch.setenv(ENV_CONFIG, str(path))
        assert healthcheck.main() == 0
    assert healthcheck.main() == 1
