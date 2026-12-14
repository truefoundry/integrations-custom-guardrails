"""Block outbound network for the whole suite, so a green run proves nothing calls out.

Loopback stays open: FastAPI's TestClient needs it. Entra and Graph are served in-process by
devtools/fake_graph.py through httpx.ASGITransport, which never opens a socket.
"""

from __future__ import annotations

import socket

import pytest

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _host_of(address: object) -> str:
    return str(address[0]) if isinstance(address, tuple) and address else str(address)


def _blocked(host: str) -> OSError:
    return OSError(f"network access blocked in tests: {host}")


@pytest.fixture(autouse=True)
def block_outbound_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def connect(self: socket.socket, address: object) -> None:
        if self.family == socket.AF_UNIX or _host_of(address) in LOOPBACK_HOSTS:
            return _real_connect(self, address)
        raise _blocked(_host_of(address))

    def connect_ex(self: socket.socket, address: object) -> int:
        if self.family == socket.AF_UNIX or _host_of(address) in LOOPBACK_HOSTS:
            return _real_connect_ex(self, address)
        raise _blocked(_host_of(address))

    def getaddrinfo(host: object, *args: object, **kwargs: object):
        if str(host) not in LOOPBACK_HOSTS:
            raise _blocked(str(host))
        return _real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
