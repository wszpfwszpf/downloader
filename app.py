import hashlib
import json
import os
import sys
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from urllib.parse import unquote, urlsplit

from engine import Paused, download
from torrent import download_torrent


if getattr(sys, "frozen", False):
    STATE = Path(sys.executable).resolve().parent / "DirectDownloader-data"
else:
    STATE = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "state") / "DirectDownloader"
READY = {"暂停", "失败"}


def size_text(size):
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} KiB"
    return f"{size / 1024 ** 2:.1f} MiB"


class Meter:
    def __init__(self):
        self.lock = Lock()
        self.received = self.interval_bytes = 0
        self.total = -1
        self.speed = None
        self.activity = ""
        self.peers = ""

    def update(self, count, total, *, existing=False):
        with self.lock:
            if total is not None:
                self.received = self.interval_bytes = 0
                self.total = total
            self.received += count
            if not existing:
                self.interval_bytes += count

    def report_torrent(self, received, total, speed, activity, peers):
        with self.lock:
            self.received, self.total, self.speed = received, total, speed
            self.activity, self.peers = activity, peers

    def snapshot(self):
        with self.lock:
            result = (self.received, self.total, self.interval_bytes, self.speed,
                      self.activity, self.peers)
            self.interval_bytes = 0
            return result


class App:
    def __init__(self, root):
        self.root = root
        self.jobs = {}
        self.running = {}
        self.events = SimpleQueue()
        self.closing = False
        self.proxy = ""
        self.proxy_address = "http://127.0.0.1:7890"
        try:
            network = json.loads((STATE / "network.json").read_text(encoding="utf-8"))
            self.proxy_address = network["address"]
            if network["enabled"]:
                self.proxy = self.proxy_address
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.last_refresh = time.monotonic()
        root.title("下载器 · HTTP / BT")
        root.geometry("960x440")
        root.minsize(690, 300)
        root.protocol("WM_DELETE_WINDOW", self.close)
        panel = ttk.Frame(root, padding=14)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(3, weight=1)
        ttk.Label(panel, text="下载链接").grid(row=0, column=0, sticky="w")
        self.url = ttk.Entry(panel)
        self.url.grid(row=0, column=1, sticky="ew", padx=8, pady=4)
        ttk.Button(panel, text="添加并下载", command=self.add).grid(row=0, column=2, sticky="ew")
        ttk.Label(panel, text="保存目录").grid(row=1, column=0, sticky="w")
        default_dir = Path.home() / "Downloads"
        self.directory = tk.StringVar(value=str(default_dir))
        ttk.Entry(panel, textvariable=self.directory).grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        ttk.Button(panel, text="浏览", command=self.choose_dir).grid(row=1, column=2, sticky="ew")
        toolbar = ttk.Frame(panel)
        toolbar.grid(row=2, column=0, columnspan=3, sticky="ew", pady=10)
        ttk.Label(toolbar, text="每任务连接数").pack(side="left")
        self.connections = tk.StringVar(value="4")
        ttk.Combobox(toolbar, textvariable=self.connections, state="readonly", width=4,
                     values=list(range(1, 9))).pack(side="left", padx=(6, 16))
        ttk.Button(toolbar, text="打开种子…", command=self.add_torrent).pack(side="left", padx=3)
        ttk.Button(toolbar, text="暂停", command=self.pause_selected).pack(side="left", padx=3)
        ttk.Button(toolbar, text="继续 / 重试", command=self.resume_selected).pack(side="left", padx=3)
        ttk.Button(toolbar, text="查看详情", command=self.details).pack(side="left", padx=3)
        self.network_label = tk.StringVar()
        self.update_network_label()
        ttk.Button(toolbar, textvariable=self.network_label, command=self.network_settings).pack(side="right")
        table = ttk.Frame(panel)
        table.grid(row=3, column=0, columnspan=3, sticky="nsew")
        columns = ("文件名", "状态", "进度", "下载速度", "BT 节点")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        for column, width in zip(columns, (270, 100, 170, 110, 135)):
            self.tree.heading(column, text=column)
            self.tree.column(column, width=width, minwidth=75, stretch=column == "文件名")
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.status = tk.StringVar()
        ttk.Label(panel, textvariable=self.status).grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.tree.bind("<Double-1>", lambda _: self.details())
        self.url.bind("<Return>", lambda _: self.add())
        self.load()
        self.tick()

    def load(self):
        try:
            records = json.loads((STATE / "jobs.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法读取任务", str(exc))
            return
        for record in records:
            if record["status"] in {"下载中", "等待中", "正在暂停"}:
                record["status"] = "暂停"
            self.insert(record)

    def save(self):
        try:
            pending = STATE / "jobs.tmp"
            pending.write_text(json.dumps(list(self.jobs.values()), ensure_ascii=False), encoding="utf-8")
            pending.replace(STATE / "jobs.json")
        except OSError as exc:
            self.status.set(f"保存任务列表失败。{exc}")

    def insert(self, data):
        row = self.tree.insert("", "end")
        self.jobs[row] = data
        self.render(row)
        return row

    def render(self, row, progress="", speed="", activity="", peers=""):
        job = self.jobs[row]
        self.tree.item(row, values=(job.get("name", Path(job["target"]).name), activity if job["status"] == "下载中" and activity else job["status"], progress, speed, peers))

    def update_network_label(self):
        self.network_label.set("网络设置 · " + ("代理" if self.proxy else "直连"))

    def network_settings(self):
        window = tk.Toplevel(self.root)
        window.title("网络设置")
        window.transient(self.root)
        window.grab_set()
        panel = ttk.Frame(window, padding=16)
        panel.pack(fill="both", expand=True)
        enabled = tk.BooleanVar(value=bool(self.proxy))
        address = tk.StringVar(value=self.proxy_address)
        ttk.Radiobutton(panel, text="直连", variable=enabled, value=False).pack(anchor="w")
        ttk.Radiobutton(panel, text="手动 HTTP 代理", variable=enabled, value=True).pack(anchor="w")
        ttk.Entry(panel, textvariable=address, width=42).pack(fill="x", pady=6)
        ttk.Label(panel, wraplength=360, justify="left", text=(
            "填写代理软件的 HTTP 或混合端口，例如 http://127.0.0.1:7890。"
            "代理适用于直链和 BT 的 HTTP(S) Tracker / Web Seed。"
            "BT 节点和 DHT 走系统网络。已运行任务需暂停后继续。"
        )).pack(anchor="w")

        def save_network():
            value = address.get().strip()
            if enabled.get():
                try:
                    parsed = urlsplit(value)
                    if (parsed.scheme != "http" or not parsed.hostname or not parsed.port
                            or parsed.username is not None or parsed.password is not None
                            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                            or any(ch.isspace() for ch in value)):
                        raise ValueError
                    value = "http://" + parsed.netloc
                except ValueError:
                    messagebox.showerror("代理地址无效", "请输入 http://主机:端口。", parent=window)
                    return
            try:
                temporary = STATE / "network.tmp"
                temporary.write_text(json.dumps({"address": value, "enabled": enabled.get()}), encoding="utf-8")
                temporary.replace(STATE / "network.json")
            except OSError as exc:
                messagebox.showerror("无法保存设置", str(exc), parent=window)
                return
            self.proxy_address = value
            self.proxy = value if enabled.get() else ""
            self.update_network_label()
            window.destroy()

        ttk.Button(panel, text="保存", command=save_network).pack(anchor="e", pady=(10, 0))

    def choose_dir(self):
        selected = filedialog.askdirectory(initialdir=self.directory.get())
        if selected:
            self.directory.set(selected)

    def add(self):
        if self.closing:
            return
        url = self.url.get().strip()
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError
        except ValueError:
            messagebox.showerror("链接无效", "请输入有效的 HTTP 或 HTTPS 链接。")
            return
        name = unquote(parsed.path.rsplit("/", 1)[-1]) or "download.bin"
        name = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name).strip(" .")
        target = filedialog.asksaveasfilename(initialdir=self.directory.get(), initialfile=name or "download.bin")
        if not target:
            return
        path = Path(target).resolve()
        if path.exists() or any(Path(j["target"]) == path and j["status"] != "完成" for j in self.jobs.values()):
            messagebox.showerror("文件名已占用", "请为此任务选择其他文件名。")
            return
        self.directory.set(str(path.parent))
        row = self.insert(dict(url=url, target=str(path), connections=int(self.connections.get()),
                               status="等待中", error=""))
        self.tree.selection_set(row)
        self.url.delete(0, "end")
        self.save()
        self.schedule()

    def add_torrent(self):
        if self.closing:
            return
        source = filedialog.askopenfilename(filetypes=[("BitTorrent 种子", "*.torrent")])
        if not source:
            return
        try:
            with Path(source).open("rb") as handle:
                data = handle.read(16 * 1024 * 1024 + 1)
            if len(data) > 16 * 1024 * 1024 or not data.startswith(b"d"):
                raise ValueError("种子格式无效，或文件超过 16 MiB。")
            directory = filedialog.askdirectory(initialdir=self.directory.get(),
                                                title="选择种子下载位置")
            if not directory:
                return
            name = Path(source).stem
            digest = hashlib.sha256(data).hexdigest()
            target = Path(directory).resolve() / f"BT-{digest[:20]}"
            if any(j["target"] == str(target) for j in self.jobs.values()):
                raise ValueError("该种子已添加到此位置，请在列表中选择已有任务。")
            cache = STATE / "torrents"
            cache.mkdir(exist_ok=True)
            stored = cache / f"{digest}.torrent"
            if not stored.exists():
                pending = stored.with_suffix(".tmp")
                pending.write_bytes(data)
                pending.replace(stored)
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法添加种子", str(exc))
            return
        self.directory.set(directory)
        row = self.insert(dict(kind="torrent", source=stored.name, target=str(target),
                               name=name, status="等待中", error=""))
        self.tree.selection_set(row)
        self.save()
        self.schedule()

    def schedule(self):
        if self.closing:
            return
        for row, job in self.jobs.items():
            if len(self.running) >= 2:
                break
            if job["status"] == "等待中":
                stop, meter = Event(), Meter()
                self.running[row] = stop, meter
                self.change(row, "下载中")
                Thread(target=self.worker, args=(row, job.copy(), stop, meter, self.proxy), daemon=True).start()

    def worker(self, row, job, stop, meter, proxy):
        try:
            if job.get("kind") == "torrent":
                source = STATE / "torrents" / job["source"]
                download_torrent(source, job["target"], stop, meter.report_torrent, proxy)
            else:
                download(job["url"], job["target"], job["connections"], stop, meter.update, proxy)
        except Paused:
            self.events.put((row, "暂停", ""))
        except Exception as exc:
            self.events.put((row, "失败", str(exc)))
        else:
            self.events.put((row, "完成", ""))

    def change(self, row, status, error=""):
        self.jobs[row].update(status=status, error=error)
        self.render(row, "100%" if status == "完成" else "")
        self.save()

    def selected(self):
        return next(iter(self.tree.selection()), None)

    def pause_selected(self):
        row = self.selected()
        if row in self.running:
            self.running[row][0].set()
            self.change(row, "正在暂停")
        elif row and self.jobs[row]["status"] == "等待中":
            self.change(row, "暂停")

    def resume_selected(self):
        row = self.selected()
        if row and self.jobs[row]["status"] in READY and not self.closing:
            self.change(row, "等待中")
            self.schedule()

    def details(self):
        row = self.selected()
        if row:
            job = self.jobs[row]
            messagebox.showinfo("任务详情", f"{job['target']}\n\n状态：{job['status']}\n{job['error']}")

    def tick(self):
        while True:
            try:
                row, status, error = self.events.get_nowait()
            except Empty:
                break
            self.running.pop(row)
            self.change(row, status, error)
        if self.closing and not self.running:
            self.root.destroy()
            return
        now = time.monotonic()
        interval = now - self.last_refresh
        self.last_refresh = now
        for row, (_, meter) in self.running.items():
            received, total, delta, speed, activity, peers = meter.snapshot()
            progress = size_text(received)
            if total > 0:
                progress = f"{received / total:.1%} · {progress}"
            if speed is None:
                speed = delta / max(0.01, interval)
            self.render(row, progress, size_text(speed) + "/s", activity, peers)
        self.schedule()
        self.root.after(500, self.tick)

    def close(self):
        self.closing = True
        self.status.set("正在保存下载进度并关闭…")
        for stop, _ in self.running.values():
            stop.set()


def main():
    root = tk.Tk()
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / "instance.lock").open("a+b") as guard:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            App(root)
            root.mainloop()
    except OSError as exc:
        messagebox.showerror("启动失败", f"请检查应用是否已打开或数据目录是否可写。\n{exc}")
        root.destroy()


if __name__ == "__main__":
    main()
