import socket
import urllib.request

import httpx
import httpx2
import pytest
import requests


@pytest.mark.parametrize(
    "call",
    [
        lambda: httpx.get("https://service.invalid/"),
        lambda: httpx2.get("https://service.invalid/"),
        lambda: requests.get("https://service.invalid/"),
        lambda: urllib.request.urlopen("https://service.invalid/"),
        lambda: socket.create_connection(("192.0.2.1", 443)),
        lambda: socket.socket().connect_ex(("192.0.2.1", 443)),
        lambda: socket.socket(type=socket.SOCK_DGRAM).sendto(b"x", ("192.0.2.1", 53)),
        lambda: socket.gethostbyname("service.invalid"),
    ],
    ids=["httpx", "httpx2", "requests", "urllib", "socket", "connect_ex", "udp", "look-up"],
)
def test_no_request_leaves_the_tests(outside, call):
    with pytest.raises(AssertionError, match="nothing stands in for"):
        call()
    assert len(outside.unplanned) == 1
    outside.unplanned.clear()
