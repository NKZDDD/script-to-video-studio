"""Anonymous direct HTTPS checks. Shared by Studio and the standalone utility."""
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

LOGIN = ('login.respect.chat', '/health')
AKE = ('snumom.com', '/v1/models')
_slots = threading.BoundedSemaphore(6)


def provider_target(base):
    url = urlsplit(base)
    host = url.hostname or ''
    if (url.scheme != 'https' or url.port not in (None, 443) or url.username is not None
            or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', host)
            or host.endswith(('.invalid', '.local', '.localhost'))):
        raise ValueError('此通道不支持直接检测，请先检测登录服务')
    return AKE if host == AKE[0] else (host, '/')


def _failure(exc):
    if isinstance(exc, ssl.SSLCertVerificationError):
        return 'certificate'
    if isinstance(exc, ssl.SSLEOFError):
        return 'tls_eof'
    if isinstance(exc, ssl.SSLError):
        return 'tls'
    if isinstance(exc, TimeoutError):
        return 'timeout'
    if isinstance(exc, socket.gaierror):
        return 'dns'
    if isinstance(exc, http.client.RemoteDisconnected):
        return 'eof'
    if isinstance(exc, ConnectionResetError):
        return 'reset'
    if isinstance(exc, PermissionError):
        return 'blocked'
    return 'connection'


def sample(host, path, timeout=8):
    # Bound the caller even if the OS resolver or a response header stalls.
    if not _slots.acquire(blocking=False):
        return dict(stage='local', error='busy', ms={})
    start = time.monotonic()
    result = dict(stage='dns', ms={})
    done = threading.Event()

    def probe():
        then = start

        def advance(stage):
            nonlocal then
            now = time.monotonic()
            result['ms'][result['stage']] = round((now-then)*1000)
            then = now
            result['stage'] = stage
            if done.is_set():
                raise TimeoutError()

        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            if not addresses:
                raise socket.gaierror()
            family, socktype, proto, _, address = addresses[0]
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast:
                raise PermissionError()
            result['family'] = 'IPv6' if family == socket.AF_INET6 else 'IPv4'
            advance('tcp')
            with socket.socket(family, socktype, proto) as raw:
                raw.settimeout(timeout)
                raw.connect(address)
                advance('tls')
                context = ssl.create_default_context()
                with context.wrap_socket(raw, server_hostname=host, suppress_ragged_eofs=False) as sock:
                    result['tls'] = sock.version()
                    advance('http')
                    sock.sendall(f'GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n'.encode('ascii'))
                    with http.client.HTTPResponse(sock) as response:
                        response.begin()
                        if not 200 <= response.status <= 599:
                            raise http.client.BadStatusLine('')
                        result['status'] = response.status
                        advance('responded')
        except Exception as exc:
            result['error'] = _failure(exc)
            result['ms'][result['stage']] = round((time.monotonic()-then)*1000)
        finally:
            _slots.release()
            done.set()

    threading.Thread(target=probe, daemon=True).start()
    if not done.wait(timeout):
        done.set()
        times = result['ms'].copy()
        stage = result['stage']
        times[stage] = max(0, round(timeout*1000)-sum(times.values()))
        return dict(stage=stage, error='timeout', ms=times)
    return result


def run(targets, rounds=3):
    def series(target):
        rows = []
        for i in range(rounds):
            if i:
                time.sleep(1)
            rows.append(sample(*target))
        return rows

    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(zip(targets, pool.map(series, targets.values())))
