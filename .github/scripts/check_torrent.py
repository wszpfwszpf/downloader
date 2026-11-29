"""Verify actual BT payload transfer using a deterministic local web seed."""
from hashlib import sha1
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
import functools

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


if __name__ == "__main__":
    main()
