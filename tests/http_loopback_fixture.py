"""Exact live test listener registry. Never grants arbitrary loopback or DNS access."""
import asyncio
import socket

_listeners = {}


def register(server):
    if (not isinstance(server, asyncio.Server) or not server.is_serving()
            or server.get_loop() is not asyncio.get_running_loop() or len(_listeners) >= 8):
        raise AssertionError('Only an owned active test server may be registered')
    endpoints = []
    for listener in server.sockets or ():
        address = listener.getsockname()
        if (listener.family != socket.AF_INET or listener.type != socket.SOCK_STREAM
                or type(address) is not tuple or len(address) != 2 or address[0] != '127.0.0.1'
                or type(address[1]) is not int or not 1024 < address[1] < 65536
                or listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 1):
            raise AssertionError('Only an exact IPv4 test listener may be registered')
        endpoints.append((listener.fileno(), address))
    if len(endpoints) != 1:
        raise AssertionError('One test listener is required')
    token = object()
    _listeners[token] = (server, tuple(endpoints))
    return token


def unregister(token):
    _listeners.pop(token, None)


def permits(address):
    if (type(address) is not tuple or len(address) != 2 or address[0] != '127.0.0.1'
            or type(address[1]) is not int):
        return False
    for server, expected in tuple(_listeners.values()):
        if not server.is_serving():
            continue
        try:
            current = tuple((sock.fileno(), sock.getsockname()) for sock in (server.sockets or ()))
            if current == expected and any(endpoint == address for _, endpoint in expected):
                return True
        except OSError:
            continue
    return False
