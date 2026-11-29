"""Verify actual BT payload transfer using a deterministic local web seed."""
from hashlib import sha1
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
import functools
import socket
import subprocess
import struct
from urllib.parse import urlsplit

from torrent import engine_path

from torrent import download_torrent


def bencode(value):
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    return b"d" + b"".join(bencode(key) + bencode(value[key]) for key in sorted(value)) + b"e"


def main():
    payload = b"DirectDownloader BitTorrent smoke check" * 300
    with TemporaryDirectory() as folder:
        root = Path(folder)
        seed = root / "seed"
        seed.mkdir()
        (seed / "sample.bin").write_bytes(payload)
        handler = functools.partial(SimpleHTTPRequestHandler, directory=seed)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            source = root / "sample.torrent"
            source.write_bytes(bencode({
                b"info": {b"length": len(payload), b"name": b"sample.bin", b"piece length": 16384,
                          b"pieces": sha1(payload).digest()},
                b"url-list": f"http://127.0.0.1:{server.server_port}/sample.bin".encode(),
            }))
            stop = Event()
            timeout = Timer(30, stop.set)
            timeout.start()
            try:
                dest = root / "download"
                download_torrent(source, dest, stop, lambda *_: None)
                if (dest / "sample.bin").read_bytes() != payload:
                    raise RuntimeError("Downloaded BT payload differs from the source")
                print("BitTorrent payload matches the source")
            finally:
                timeout.cancel()
                server.shutdown()


def check_peer(proxy_enabled=False):
    payload = b"Local peer BitTorrent check." * 500
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    proxy_hits = Event()

    class Tracker(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).hostname == "tracker.invalid":
                proxy_hits.set()
            peer = socket.inet_aton("127.0.0.1") + struct.pack("!H", port)
            data = bencode({b"interval": 30, b"peers": peer})
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Tracker) as server:
        root = Path(folder)
        seed = root / "seed"
        seed.mkdir()
        (seed / "peer.bin").write_bytes(payload)
        source = root / "peer.torrent"
        source.write_bytes(bencode({
            b"announce": (b"http://tracker.invalid/announce" if proxy_enabled else
                          f"http://127.0.0.1:{server.server_port}/announce".encode()),
            b"info": {b"length": len(payload), b"name": b"peer.bin", b"piece length": 16384,
                      b"pieces": sha1(payload).digest(), b"private": 1},
        }))
        Thread(target=server.serve_forever, daemon=True).start()
        seeder = subprocess.Popen([
            engine_path(), "--no-conf", f"--listen-port={port}",
            "--enable-dht=false", "--enable-dht6=false", "--check-integrity=true",
            "--seed-time=3", f"--dir={seed}", f"--torrent-file={source}",
            *([f"--http-proxy=http://127.0.0.1:{server.server_port}"] if proxy_enabled else []),
        ])
        stop = Event()
        timeout = Timer(45, stop.set)
        timeout.start()
        try:
            dest = root / "download"
            proxy = f"http://127.0.0.1:{server.server_port}" if proxy_enabled else ""
            download_torrent(source, dest, stop, lambda *_: None, proxy)
            if proxy_enabled and not proxy_hits.is_set():
                raise RuntimeError("Tracker request missed the configured proxy")
            assert (dest / "peer.bin").read_bytes() == payload
            print("BitTorrent payload received from a local peer via Tracker")
        finally:
            timeout.cancel()
            seeder.terminate()
            seeder.wait()
            server.shutdown()


if __name__ == "__main__":
    main()
    check_peer()
    check_peer(proxy_enabled=True)
