"""HTTP(S) downloads with version-checked range requests."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class Paused(Exception):
    pass


class RangeChanged(Exception):
    pass


class WebRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in ("http", "https"):
            raise ValueError("重定向目标必须使用 HTTP 或 HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url, proxy="", **headers):
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    return build_opener(WebRedirects(), ProxyHandler(proxies)).open(
        Request(url, headers={"Accept-Encoding": "identity", **headers}), timeout=15
    )


def check_pause(stop):
    if stop.is_set():
        raise Paused()


def read_body(response, out, stop, on_bytes, expected):
    remaining = expected
    try:
        while remaining is None or remaining > 0:
            check_pause(stop)
            block = response.read(65536 if remaining is None else min(65536, remaining))
            if not block:
                if remaining:
                    raise OSError("响应提前结束")
                break
            out.write(block)
            on_bytes(len(block))
            if remaining is not None:
                remaining -= len(block)
    except http.client.HTTPException as exc:
        raise OSError("读取响应失败") from exc


def download(url, target, connections, stop, progress, proxy=""):
    """Report byte deltas, totals, and bytes already on disk."""
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        raise ValueError("请输入有效的 HTTP 或 HTTPS 链接")
    target = Path(target).resolve()
    if target.exists():
        raise FileExistsError("目标文件已存在，请更换文件名")
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(os.fsencode(target)).hexdigest()[:24]
    work = target.parent / (".download-" + digest)
    work.mkdir(exist_ok=True)
    merged = work / "complete"
    check_pause(stop)
    try:
        probe = request(url, proxy, Range="bytes=0-0")
    except HTTPError as exc:
        if exc.code != 416:
            raise
        exc.close()
        probe = request(url, proxy)
    with probe:
        match = re.fullmatch(r"bytes 0-0/([1-9][0-9]*)", probe.headers.get("Content-Range", ""))
        etag = probe.headers.get("ETag", "")
        if probe.status == 200:
            single(probe, merged, stop, progress)
        elif probe.status == 206 and match and re.fullmatch(r'"[^"]*"', etag):
            version = (probe.geturl(), int(match[1]), etag)
        elif probe.status == 206:
            version = None
        else:
            raise OSError(f"意外的 HTTP 状态码 {probe.status}")
        needs_second_request = probe.status == 206
    if needs_second_request:
        try:
            if version is None:
                raise RangeChanged()
            segmented(url, version, work, merged, connections, stop, progress, proxy)
        except RangeChanged:
            check_pause(stop)
            with request(url, proxy) as response:
                single(response, merged, stop, progress)
    check_pause(stop)
    if os.name == "nt":
        os.rename(merged, target)
    else:
        os.link(merged, target)
    shutil.rmtree(work, ignore_errors=True)


def single(response, merged, stop, progress):
    if response.status != 200:
        raise OSError(f"完整下载请求返回 HTTP {response.status}")
    value = response.headers.get("Content-Length", "")
    length = int(value) if value.isdecimal() else None
    progress(0, length if length is not None else -1)
    with merged.open("wb") as out:
        read_body(response, out, stop, progress_bytes(progress), length)


def progress_bytes(progress):
    return lambda count: progress(count, None)


def segmented(url, version, work, merged, connections, stop, progress, proxy):
    effective_url, total, etag = version
    count = min(connections, (total + 1048575) // 1048576)
    manifest = work / "version.json"
    identity = json.dumps([url, effective_url, total, etag, count])
    if not manifest.exists() or manifest.read_text(encoding="utf-8") != identity:
        for part in work.glob("part-*.bin"):
            part.unlink()
        manifest.write_text(identity, encoding="utf-8")
    progress(0, total)

    def segment(index):
        start, end = total * index // count, total * (index + 1) // count - 1
        part = work / f"part-{index}.bin"
        size = part.stat().st_size if part.exists() else 0
        if size > end - start + 1:
            part.unlink()
            size = 0
        progress(size, None, existing=True)
        offset = start + size
        if offset <= end:
            check_pause(stop)
            with request(url, proxy, Range=f"bytes={offset}-{end}", **{"If-Range": etag}) as response:
                if (response.status != 206 or response.geturl() != effective_url
                        or response.headers.get("ETag") != etag
                        or response.headers.get("Content-Range") != f"bytes {offset}-{end}/{total}"):
                    raise RangeChanged()
                with part.open("ab") as out:
                    read_body(response, out, stop, progress_bytes(progress), end - offset + 1)
        return part

    with ThreadPoolExecutor(max_workers=count) as pool:
        parts = list(pool.map(segment, range(count)))
    with merged.open("wb") as out:
        for part in parts:
            with part.open("rb") as source:
                while block := source.read(1048576):
                    check_pause(stop)
                    out.write(block)
