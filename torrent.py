"""Run the bundled aria2 engine for one BitTorrent task."""
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from engine import Paused


def engine_path():
    if getattr(sys, "frozen", False):
        return str(Path(sys._MEIPASS) / "aria2" / "aria2c.exe")
    executable = shutil.which("aria2c")
    if not executable:
        raise OSError("缺少 aria2c。请使用绿色版 EXE 或在开发环境安装 aria2。")
    return executable


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def download_torrent(source, target, stop, report, proxy=""):
    if stop.is_set():
        raise Paused()
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    port = free_port()
    secret = secrets.token_hex(24)
    opener = build_opener(ProxyHandler({}))

    def rpc(method, *params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "aria2." + method,
                           "params": ["token:" + secret, *params]}).encode()
        req = Request(f"http://127.0.0.1:{port}/jsonrpc", data=body,
                      headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=2) as response:
            result = json.load(response)
        if "error" in result:
            raise OSError(result["error"]["message"])
        return result["result"]

    args = [
        engine_path(), "--no-conf", "--enable-rpc", "--rpc-listen-all=false",
        f"--rpc-listen-port={port}", f"--rpc-secret={secret}",
        "--listen-port=6881-6999", "--dht-listen-port=6881-6999",
        "--enable-dht=true", "--enable-peer-exchange=true",
        "--dht-entry-point=router.bittorrent.com:6881",
        "--bt-tracker-connect-timeout=15", "--bt-tracker-timeout=20",
        f"--dht-file-path={target / '.routing.dht'}",
        "--enable-dht6=false", "--seed-time=0", "--continue=true",
        "--check-integrity=true", "--allow-overwrite=false", "--auto-file-renaming=false",
        "--max-download-limit=0", "--file-allocation=none", "--auto-save-interval=1",
        f"--http-proxy={proxy}", f"--https-proxy={proxy}", "--no-proxy=",
        "--bt-stop-timeout=0", f"--dir={target}", f"--torrent-file={source}",
    ]
    env = {key: value for key, value in os.environ.items()
           if not key.lower().endswith("_proxy")}
    process = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    connected = False
    keys = ["status", "totalLength", "completedLength", "downloadSpeed", "errorMessage",
            "connections", "numSeeders", "verifiedLength", "verifyIntegrityPending"]
    try:
        deadline = time.monotonic() + 10
        while not stop.is_set():
            if process.poll() is not None:
                raise OSError(f"BT 引擎已退出（{process.returncode}）。请检查种子格式和保存路径。")
            try:
                rpc("getVersion")
            except (URLError, TimeoutError):
                if time.monotonic() >= deadline:
                    raise OSError("无法连接本地 BT 引擎")
                stop.wait(0.2)
            else:
                connected = True
                break
        while not stop.is_set():
            active = rpc("tellActive", keys)
            jobs = active or rpc("tellWaiting", 0, 1, keys) or rpc("tellStopped", 0, 1, keys)
            if jobs:
                job = jobs[0]
                speed = int(job["downloadSpeed"])
                peers = int(job.get("connections", "0"))
                seeders = int(job.get("numSeeders", "0"))
                if "verifiedLength" in job or job.get("verifyIntegrityPending") == "true":
                    status = "校验文件"
                elif speed:
                    status = "下载中"
                elif peers:
                    status = "等待传输"
                else:
                    status = "寻找节点"
                report(int(job["completedLength"]), int(job["totalLength"]), speed,
                       status, f"连接 {peers} · 做种 {seeders}")
                if job["status"] == "complete":
                    return
                if job["status"] in {"error", "removed"}:
                    raise OSError(job.get("errorMessage") or "BT 下载失败")
            if process.poll() is not None:
                raise OSError("BT 引擎意外退出")
            stop.wait(0.5)
        raise Paused()
    finally:
        if process.poll() is None:
            try:
                if not connected:
                    rpc("getVersion")
                rpc("forceShutdown")
                process.wait(timeout=6)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait()
