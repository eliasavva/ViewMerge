#!/usr/bin/env python3
"""
discovery.py - zero-configuration pairing between the Pi and the PC app.

Both sides broadcast a tiny UDP message on the LAN every few seconds:

    {"vm": 1, "role": "pi"|"pc", "url": "http://<their-address>"}

Whoever hears the *other* role calls its on_peer(url) callback, which
persists the address (Pi: config.json "pc_url"; PC app: its settings file)
and connects. Change Wi-Fi or swap PCs and both sides re-announce with
their new addresses - pairing heals itself, nothing to type ever.

Fallback for networks that block broadcasts: find_pi() scans the local
subnet with plain unicast TCP connects - those work almost everywhere.

Standard library only.
"""

# Keep annotations lazy (strings) so the "X | None" syntax below also runs
# on Python 3.9 - eager evaluation of that syntax needs Python 3.10+, and
# the macOS build script may pick a 3.9 interpreter.
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

DISCOVERY_PORT = 8099
ANNOUNCE_INTERVAL = 5.0        # seconds between announcements
_RECV_TIMEOUT = 1.0

_MAGIC = "viewmerge-discovery-v1"


def local_ip() -> str:
    """Best guess at this machine's LAN address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _broadcast_targets(ip: str) -> list:
    """Limited broadcast + this subnet's directed broadcast (x.x.x.255)."""
    targets = ["255.255.255.255"]
    parts = ip.split(".")
    if len(parts) == 4:
        targets.append(".".join(parts[:3]) + ".255")
    return targets


def _rehost(url: str, ip: str) -> str:
    """Replace the hostname in url with ip, keeping scheme/port/path.

    Used to re-announce with a changed address (DHCP renewal, new Wi-Fi)
    without losing the port we were given."""
    try:
        parts = urlsplit(url)
        if not parts.hostname:
            return url
        netloc = ip + (f":{parts.port}" if parts.port else "")
        return urlunsplit((parts.scheme, netloc, parts.path,
                           parts.query, parts.fragment))
    except ValueError:
        return url


def start(role: str, url: str, on_peer, port: int = DISCOVERY_PORT):
    """Announce this machine and watch for the other role.

    role:     "pi" or "pc"
    url:      the HTTP address of this machine (what peers should use)
    on_peer:  callable(url) - invoked from the discovery thread whenever a
              peer of the opposite role announces itself
    Returns the listener socket (close it to stop), or None on failure.
    """
    if role not in ("pi", "pc"):
        raise ValueError("role must be 'pi' or 'pc'")
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", port))
    except OSError:
        return None                     # discovery is a bonus - never fatal

    me = f"{_MAGIC}|{role}|{url or ''}"
    stop = threading.Event()

    def run():
        announced_ip = None
        while not stop.is_set():
            # 1) announce myself (only when I have a reachable URL to offer).
            #    Re-derive our IP each cycle and re-write the announced URL,
            #    so a changed address (DHCP renewal, new Wi-Fi, new PC) is
            #    picked up live - peers always hear our *current* address.
            ip = local_ip()
            if url and ip != "127.0.0.1":
                if ip != announced_ip:
                    announced_ip = ip
                    me = f"{_MAGIC}|{role}|{_rehost(url, ip)}"
                try:
                    for target in _broadcast_targets(ip):
                        sock.sendto(me.encode(), (target, port))
                except OSError:
                    pass
            # 2) listen for the other role until the next announcement
            deadline = time.monotonic() + ANNOUNCE_INTERVAL
            while not stop.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                sock.settimeout(min(left, _RECV_TIMEOUT))
                try:
                    data, addr = sock.recvfrom(2048)
                except (socket.timeout, TimeoutError):
                    continue
                except OSError:
                    return
                try:
                    text = data.decode("utf-8")
                    magic, peer_role, peer_url = text.split("|", 2)
                except (UnicodeDecodeError, ValueError):
                    continue
                if magic != _MAGIC or peer_role == role or not peer_url:
                    continue            # our own announcement or junk
                try:
                    on_peer(peer_url)
                except Exception:
                    pass                # a broken callback must not kill us

    threading.Thread(target=run, daemon=True,
                     name=f"vm-discovery-{role}").start()
    return sock


def _is_pi(url: str, timeout: float = 1.5) -> bool:
    """Is this URL really a ViewMerge library server?"""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/runs",
                                    timeout=timeout) as r:
            json.loads(r.read())
        return True
    except Exception:
        return False


def find_pi(port: int = 8091, my_ip: str | None = None,
            timeout: float = 0.25) -> str | None:
    """Subnet scan: find a ViewMerge Pi on this machine's /24.

    Works on networks that block broadcasts, because it uses plain TCP
    connects. Returns the Pi's URL, or None. Can take a few seconds.
    """
    my_ip = my_ip or local_ip()
    prefix = ".".join(my_ip.split(".")[:3])
    candidates = [f"{prefix}.{i}" for i in range(1, 255)
                  if f"{prefix}.{i}" != my_ip]

    def probe(ip: str):
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                pass
        except OSError:
            return None
        url = f"http://{ip}:{port}"
        return url if _is_pi(url) else None

    with ThreadPoolExecutor(max_workers=64) as pool:
        for result in pool.map(probe, candidates):
            if result:
                return result
    return None
