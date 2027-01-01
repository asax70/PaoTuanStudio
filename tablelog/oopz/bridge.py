"""Oopz 监听桥管理器：无头 Chrome/Edge + 本地 Agora Web SDK 按人分路监听。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np

from .. import config
from ..audio import CadenceCapture
from .api import OopzApi, OopzError, load_credentials, normalize_credentials

BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]
POLL_SECONDS = 4.0
TOKEN_FALLBACK_SECONDS = 40 * 60
QUEUE_MAX_ITEMS = 100


def find_browser() -> str | None:
    for p in BROWSER_CANDIDATES:
        if Path(p).is_file():
            return p
    return shutil.which("chrome") or shutil.which("msedge")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class OopzBridge:
    """管理 Oopz 语音房连接、成员昵称、每成员 PCM 队列与虚拟音频源。"""

    def __init__(self, credentials_path: Path | str | None = None,
                 work_dir: Path | str | None = None,
                 base_url: str = "http://127.0.0.1:8750",
                 notify=None) -> None:
        self.cred_path = Path(credentials_path or config.OOPZ_CREDENTIALS_FILE)
        self.work_dir = Path(work_dir or (config.CACHE_DIR / "oopz_browser"))
        self.base_url = base_url.rstrip("/")
        self.notify = notify or (lambda _msg: None)

        self._lock = threading.RLock()
        self._api: OopzApi | None = None
        self._proc: subprocess.Popen | None = None
        self._ws = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._hello_evt = threading.Event()
        self._bg_stop = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self._renew_lock = threading.Lock()
        self._next_token_refresh_at = 0.0

        self._running = False
        self._joining = False
        self._area = ""
        self._channel = ""
        self._error = ""
        self._last_token_ts = 0.0
        self._self_agora_uid = ""

        self._queues: dict[str, queue.Queue] = {}        # agora_uid -> Queue[bytes]
        self._q_leftovers: dict[str, bytearray] = {}     # 队列键 -> 已取出但超出单次拉取量的剩余字节
        self._aliases: dict[str, str] = {}               # 虚拟来源键(ouid) -> 真实队列键(agora_uid)
        self._tracks: dict[str, dict] = {}               # agora_uid -> {name, oopz_uid, active, joined_at, virtual}
        self._names: dict[str, str] = {}                 # oopz_uid -> 昵称
        self._name_fallback: set[str] = set()            # 昵称只是兜底「用户xxxx」（接口失败时），可定时重试真昵称
        self._last_name_retry_at: float = 0.0
        self._buffers: dict[str, bytearray] = {}         # 混音用每用户字节缓冲
        self._last_notify_sig: tuple | None = None

    # ---------------- 凭据 ----------------
    def save_credentials(self, creds: dict) -> None:
        clean = normalize_credentials(creds)
        self.cred_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cred_path.with_name(self.cred_path.name + ".tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.cred_path)
        try:
            os.chmod(self.cred_path, 0o600)
        except OSError:
            pass

    def credentials_present(self) -> bool:
        return self.cred_path.is_file()

    # ---------------- 状态 ----------------
    def snapshot(self) -> dict:
        with self._lock:
            tracks = []
            for key, info in sorted(self._tracks.items(), key=lambda kv: kv[1].get("joined_at", 0)):
                tracks.append({
                    "agora_uid": key,
                    "uid": info.get("oopz_uid") or key,
                    "name": info.get("name") or "成员",
                    "active": bool(info.get("active", True)),
                    "device_id": f"oopz:{key}",
                })
            return {
                "running": self._running,
                "joining": self._joining,
                "page_connected": self._ws is not None,
                "area": self._area,
                "channel": self._channel,
                "error": self._error,
                "credentials": self.credentials_present(),
                "browser": find_browser() or "",
                "tracks": tracks,
            }

    def devices(self) -> list[dict]:
        with self._lock:
            if not (self._running or self._joining):
                return []
            out = []
            real_ouids = {
                info.get("oopz_uid")
                for info in self._tracks.values()
                if info.get("active", True) and not info.get("virtual") and info.get("oopz_uid")
            }
            for key, info in sorted(self._tracks.items(), key=lambda kv: kv[1].get("joined_at", 0)):
                if not info.get("active", True):
                    continue
                if info.get("virtual") and info.get("oopz_uid") in real_ouids:
                    continue  # 已有对应的真实音轨来源时不重复列占位来源
                name = info.get("name") or f"成员{key[-4:]}"
                out.append({
                    "id": f"oopz:{key}",
                    "name": f"Oopz · {name}",
                    "kind": "oopz",
                    "speaker_name": name,
                    "is_default": False,
                })
            if self._running:
                out.append({
                    "id": "oopz:mix",
                    "name": "Oopz · 全员混音（配合声纹归属）",
                    "kind": "oopz_mix",
                    "speaker_name": "",
                    "is_default": False,
                })
                out.append({
                    "id": "oopz:parallel",
                    "name": "Oopz · 全场分轨并行（按昵称自动分人）",
                    "kind": "oopz_parallel",
                    "speaker_name": "",
                    "is_default": False,
                })
            return out

    def parallel_sources(self) -> dict[str, str]:
        """返回当前可并行识别的真实成员队列键 -> 昵称（按真实队列键去重，排除监听端自身）。"""
        with self._lock:
            out: dict[str, str] = {}
            for k, info in self._tracks.items():
                real = self._aliases.get(k, k)
                if real == k and not info.get("virtual") and info.get("active", True) and real != self._self_agora_uid:
                    out[real] = info.get("name") or f"成员{real[-4:]}"
            for k in self._queues:
                real = self._aliases.get(k, k)
                if real != self._self_agora_uid and real not in out:
                    out[real] = f"成员{real[-4:]}"
            return out

    def pop_member_bytes(self, key: str, max_bytes: int) -> bytes:
        """从指定成员的队列拉取最多 max_bytes 字节（与单人拉流共用余量管理）。"""
        return self._pop_queue(key, max_bytes)

    # ---------------- 启停 ----------------
    def start(self, area: str, channel: str) -> dict:
        area = str(area or "").strip()
        channel = str(channel or "").strip()
        if not area.isdigit() or not channel.isdigit():
            raise OopzError("域 ID 和语音频道 ID 必须填写纯数字（可在 Oopz 网页地址栏复制）")
        with self._lock:
            if self._running or self._joining:
                raise OopzError("Oopz 监听已在运行，请先断开再重新连接")
            self._joining = True
            self._error = ""

        try:
            creds = load_credentials(self.cred_path)
            browser = find_browser()
            if not browser:
                raise OopzError("未找到 Chrome 或 Edge 浏览器，无法启动 Agora 监听页")
            api = OopzApi(creds)
            self.work_dir.mkdir(parents=True, exist_ok=True)
            port = free_port()
            profile = self.work_dir / f"p-{os.getpid()}-{port}"
            url = f"{self.base_url}/oopz-listener"
            cmd = [
                browser, "--headless=new", f"--remote-debugging-port={port}",
                f"--user-data-dir={profile}", "--autoplay-policy=no-user-gesture-required",
                "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                "--window-size=480,320", url,
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with self._lock:
                self._proc = proc
                self._api = api
                self._area = area
                self._channel = channel
                self._hello_evt.clear()
            if not self._hello_evt.wait(timeout=25):
                raise OopzError("Agora 监听页连接超时，请检查浏览器是否可正常启动")

            enter = api.enter_voice_channel(area, channel)
            room_id = str(enter.get("roomId") or channel)
            token = str(enter.get("supplierSign") or "")
            if not token:
                raise OopzError("进入语音频道未返回 Agora Token")

            digits = "".join(ch for ch in creds["person_uid"] if ch.isdigit())
            self_uid = int(digits[:9]) if digits else int(creds["person_uid"][:8] or "88001122")
            agora_uid = str(self_uid)
            self._self_agora_uid = agora_uid
            ok = self._send_page({
                "type": "join",
                "appId": creds.get("agora_app_id") or OopzApi(creds).creds["agora_app_id"],
                "channel": room_id,
                "token": token,
                "uid": self_uid,
            })
            if not ok:
                raise OopzError("监听页指令下发失败")

            with self._lock:
                self._running = True
                self._joining = False
                self._last_token_ts = time.monotonic()
                self._next_token_refresh_at = time.monotonic() + TOKEN_FALLBACK_SECONDS
                self._bg_stop.clear()
            self._bg_thread = threading.Thread(target=self._housekeeping, name="tablelog-oopz-housekeep", daemon=True)
            self._bg_thread.start()
            self._refresh_members()
            self._notify()
            return {"ok": True, "room_id": room_id}
        except Exception as exc:
            self.stop()
            self._error = str(exc)
            self._notify()
            if isinstance(exc, OopzError):
                raise
            raise OopzError(str(exc)) from exc

    def stop(self) -> None:
        self._bg_stop.set()
        with self._lock:
            self._running = False
            self._joining = False
            api, proc = self._api, self._proc
            area, channel = self._area, self._channel
            self._api = None
            self._proc = None
        self._send_page({"type": "leave"})
        with self._lock:
            self._ws = None
            self._ws_loop = None
            self._tracks.clear()
            self._queues.clear()
            self._q_leftovers.clear()
            self._aliases.clear()
            self._buffers.clear()
            self._names.clear()
            self._name_fallback.clear()
            self._last_name_retry_at = 0.0
            self._self_agora_uid = ""
            self._last_notify_sig = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if api is not None and area and channel:
            try:
                api.leave_channel(area, channel)
            except Exception:
                pass
        self._notify()

    # ---------------- 页面桥接 ----------------
    def attach_ws(self, websocket, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            prev_ws, prev_loop = self._ws, self._ws_loop
            self._ws = websocket
            self._ws_loop = loop
        self._hello_evt.set()
        # 新监听页接管时关闭旧连接，避免两条页面连接同时收指令或互相抢连
        if prev_ws is not None and prev_ws is not websocket:
            self._close_socket_async(prev_ws, prev_loop or loop)

    @staticmethod
    def _close_socket_async(websocket, loop: asyncio.AbstractEventLoop | None) -> None:
        try:
            if loop is None or loop.is_closed():
                return
            coro = websocket.close(code=1000)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                loop.create_task(coro)
            else:
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                fut.result(timeout=3)
        except Exception:
            pass

    def detach_ws(self, websocket) -> None:
        with self._lock:
            if self._ws is websocket:
                self._ws = None

    def _state_sig_locked(self) -> tuple:
        return (
            self._running, self._joining, self._error,
            tuple(sorted(
                (k, str(v.get("name") or ""), bool(v.get("active")), str(v.get("oopz_uid") or ""), bool(v.get("virtual")))
                for k, v in self._tracks.items()
            )),
        )

    def _notify(self) -> None:
        with self._lock:
            self._last_notify_sig = self._state_sig_locked()
        try:
            self.notify({"type": "oopz"})
        except Exception:
            pass

    def _notify_if_changed(self) -> None:
        """成员/昵称/状态未变化时不重复广播，避免 4s 轮询每 4 秒重建前端来源下拉与成员列表。"""
        with self._lock:
            if self._state_sig_locked() == self._last_notify_sig:
                return
        self._notify()

    def _send_page(self, payload: dict) -> bool:
        with self._lock:
            ws, loop = self._ws, self._ws_loop
        if ws is None or loop is None or loop.is_closed():
            return False
        text = json.dumps(payload, ensure_ascii=False)
        try:
            coro = ws.send_text(text)
        except Exception:
            return False
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            # 已在目标事件循环线程内：直接排入任务，绝不同步 fut.result 等待自身死锁
            loop.create_task(coro)
            return True
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            fut.result(timeout=5)
            return True
        except Exception:
            return False

    def on_page_message(self, msg: dict) -> None:
        kind = str(msg.get("type") or "")
        if kind == "pcm":
            uid = str(msg.get("uid") or "")
            raw = msg.get("pcm") or ""
            if uid and raw:
                try:
                    self._push_pcm(uid, base64.b64decode(raw))
                except Exception:
                    pass
        elif kind in ("user-joined", "user-published"):
            uid = str(msg.get("uid") or "")
            if uid and uid != self._self_agora_uid:
                self._add_track(uid, active=True)
                self._notify()
        elif kind == "user-left":
            # 成员真正离开频道：立即下架来源并清掉残余队列
            uid = str(msg.get("uid") or "")
            if uid:
                with self._lock:
                    ouid_left = None
                    if uid in self._tracks:
                        self._tracks[uid]["active"] = False
                        ouid_left = self._tracks[uid].get("oopz_uid")
                    for k, info in self._tracks.items():
                        if ouid_left and info.get("virtual") and info.get("oopz_uid") == ouid_left:
                            info["active"] = False
                    self._queues.pop(uid, None)
                    self._q_leftovers.pop(uid, None)
                    self._buffers.pop(uid, None)
                    for ak, av in list(self._aliases.items()):
                        if ak == uid or av == uid:
                            self._aliases.pop(ak, None)
            self._notify()
        elif kind == "user-unpublished":
            # 成员只是停麦/取消发布音频，人仍在频道里：保留其来源，不误删
            self._notify()
        elif kind in ("need-token", "needs-token"):
            self._renew_token()
        elif kind == "join-failed":
            err = "加入 Agora 频道失败：" + str(msg.get("message") or "")
            with self._lock:
                self._error = err
                self._running = False
                self._joining = False
            self._notify()
            # 清理无头浏览器进程与 Oopz 进频道状态，防止残留后台浏览器或重连时泄漏
            threading.Thread(target=self._cleanup_failed_join, args=(err,), daemon=True).start()
        elif kind == "track-error":
            with self._lock:
                self._error = f"成员音轨接入失败（uid={msg.get('uid') or ''}）：{msg.get('message') or ''}"
            self._notify()
        elif kind == "renew-failed":
            with self._lock:
                self._error = f"Agora Token 续期失败：{msg.get('message') or '未知原因'}"
                self._next_token_refresh_at = time.monotonic() + 60.0
            self._notify()
        elif kind == "ready":
            with self._lock:
                self._self_agora_uid = str(msg.get("uid") or self._self_agora_uid)
                self._error = ""

    def _cleanup_failed_join(self, err: str) -> None:
        try:
            self.stop()
        finally:
            with self._lock:
                self._error = err
            self._notify()

    def _add_track(self, key: str, active: bool = True, oopz_uid: str | None = None, virtual: bool = False) -> None:
        with self._lock:
            ouid = oopz_uid or self._lookup_oopz_uid(key) or None
            info = self._tracks.get(key)
            if info is None:
                name = self._names.get(ouid or "") or f"成员{key[-4:]}"
                self._tracks[key] = {
                    "joined_at": time.monotonic(),
                    "active": active,
                    "oopz_uid": ouid,
                    "name": name,
                    "virtual": virtual,
                }
            else:
                if active:
                    info["active"] = True
                if not virtual:
                    info["virtual"] = False
                if ouid:
                    info["oopz_uid"] = ouid
                resolved_name = self._names.get(ouid or "") if ouid else ""
                if resolved_name:
                    info["name"] = resolved_name

    def _push_pcm(self, agora_uid: str, data: bytes) -> None:
        if not data or len(data) % 2:
            return
        with self._lock:
            if agora_uid == self._self_agora_uid and self._self_agora_uid:
                return
            q = self._queues.get(agora_uid)
            if q is None:
                q = queue.Queue(maxsize=QUEUE_MAX_ITEMS)
                self._queues[agora_uid] = q
        self._add_audio_track(agora_uid)
        try:
            q.put_nowait(data)
        except queue.Full:
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(data)
            except Exception:
                pass

    def _add_audio_track(self, agora_uid: str) -> None:
        ouid = self._lookup_oopz_uid(agora_uid)
        with self._lock:
            # 真实音轨到达：合并同成员的虚拟占位来源，并把占位来源别名指向真实队列
            # （用户若在 Agora 推送音频前就选了 oopz:<ouid> 占位来源，也能继续收到音频而不丢流）
            for k, info in list(self._tracks.items()):
                if k != agora_uid and info.get("virtual") and ouid and info.get("oopz_uid") == ouid:
                    self._tracks.pop(k, None)
                    self._aliases[k] = agora_uid
                    self._merge_queue_key_locked(k, agora_uid)
            if ouid and ouid != agora_uid:
                self._aliases[ouid] = agora_uid
            info = self._tracks.get(agora_uid)
            if info is None:
                name = self._names.get(ouid or "") or f"成员{agora_uid[-4:]}"
                self._tracks[agora_uid] = {
                    "joined_at": time.monotonic(),
                    "active": True,
                    "oopz_uid": ouid,
                    "name": name,
                    "virtual": False,
                }
            else:
                # 可能此前由 user-joined 先建了只有 agora_uid 的记录，这里补齐 oopz_uid 与平台昵称
                info["active"] = True
                info["virtual"] = False
                if ouid:
                    info["oopz_uid"] = ouid
                    known_name = self._names.get(ouid)
                    if known_name:
                        info["name"] = known_name

    def _lookup_oopz_uid(self, agora_uid: str) -> str | None:
        with self._lock:
            for ouid in list(self._names.keys()):
                if ouid == agora_uid:
                    return ouid
            if agora_uid.isdigit():
                a = int(agora_uid)
                for ouid in self._names:
                    if ouid.isdigit() and (int(ouid[:9]) == a or (int(ouid) % (2**32)) == a):
                        return ouid
        return None

    def _refresh_members(self) -> None:
        with self._lock:
            api, area, channel, running = self._api, self._area, self._channel, self._running
        if not running or api is None:
            return
        try:
            res = api.channel_members(area, [channel])
            members = []
            if isinstance(res, dict):
                for vals in res.values():
                    members.extend(vals or [])
                if not members:
                    members = res.get(channel) or []
            members = [str(u) for u in members if u]
            self_uid = api.creds["person_uid"]
            others = [u for u in members if u != self_uid]
            unknown = [u for u in others if u not in self._names]
            fetched = self._fetch_names(api, unknown)
            now = time.monotonic()
            retry_uids = [u for u in others if u in self._name_fallback and u not in unknown]
            if retry_uids and now - self._last_name_retry_at >= 30.0:
                self._last_name_retry_at = now
                fetched.update(self._fetch_names(api, retry_uids))
            with self._lock:
                for u in others:
                    if u in fetched and fetched[u]:
                        self._names[u] = fetched[u]
                        self._name_fallback.discard(u)
                    elif u not in self._names:
                        self._names[u] = f"用户{u[-4:]}"
                        self._name_fallback.add(u)
                online_set = set(others)
                for k, info in self._tracks.items():
                    ouid = info.get("oopz_uid")
                    if ouid in online_set and ouid in self._names and ouid not in self._name_fallback:
                        info["name"] = self._names[ouid]
                # 已在 Oopz 成员列表里但 Agora 还没推送事件的，也列为候选来源（已有对应真实音轨时不重复占位）
                linked_ouids = {
                    info.get("oopz_uid") for info in self._tracks.values()
                    if not info.get("virtual") and info.get("oopz_uid")
                }
                for ouid in others:
                    if ouid not in self._tracks and ouid not in linked_ouids:
                        self._add_track(ouid, active=True, oopz_uid=ouid, virtual=True)
            # 不在 Oopz 在线成员表里的来源一律下架（包括非虚拟的真实音轨来源），仍在线的保持上架
            with self._lock:
                active_names = set(others)
                for k, info in self._tracks.items():
                    ouid = info.get("oopz_uid")
                    if ouid:
                        info["active"] = ouid in active_names
            self._notify_if_changed()
        except Exception as exc:
            with self._lock:
                self._error = str(exc)
            self._notify_if_changed()

    def _fetch_names(self, api: OopzApi, uids: list[str]) -> dict:
        if not uids:
            return {}
        try:
            return api.person_infos(uids)
        except Exception:
            return {}

    def _renew_token(self) -> bool:
        # 互斥防并发重复进频道：will-expire / did-expire / 定时兜底同时触发时只跑一次
        if not self._renew_lock.acquire(blocking=False):
            return False
        try:
            with self._lock:
                api, area, channel = self._api, self._area, self._channel
            if api is None or not area or not channel:
                return False
            now = time.monotonic()
            try:
                enter = api.enter_voice_channel(area, channel)
                token = str(enter.get("supplierSign") or "")
                if token and self._send_page({"type": "renew", "token": token}):
                    with self._lock:
                        self._last_token_ts = time.monotonic()
                        self._next_token_refresh_at = time.monotonic() + TOKEN_FALLBACK_SECONDS
                        self._error = ""
                    self._notify()
                    return True
                raise OopzError("新 Token 为空或下发到监听页失败（监听页连接可能已断开）")
            except Exception as exc:
                with self._lock:
                    self._error = f"Token 自动续期失败：{exc}"
                    # 失败后 60 秒再重试，避免每 4 秒高频请求网关
                    self._next_token_refresh_at = time.monotonic() + 60.0
                self._notify()
            return False
        finally:
            self._renew_lock.release()

    def _housekeeping(self) -> None:
        while not self._bg_stop.wait(POLL_SECONDS):
            if self._bg_stop.is_set():
                return
            self._refresh_members()  # 内部已调用 _notify()
            with self._lock:
                now = time.monotonic()
                need = now >= (self._next_token_refresh_at or (self._last_token_ts + TOKEN_FALLBACK_SECONDS))
            if need:
                self._renew_token()

    # ---------------- 音频拉取（供采集线程调用） ----------------
    def _merge_queue_key_locked(self, src: str, dst: str) -> None:
        """把 src 队列与残余字节并入 dst（保持旧字节在前），供虚拟占位键切到真实 agora_uid 时使用。"""
        src_q = self._queues.pop(src, None)
        if src_q is not None:
            dst_q = self._queues.get(dst)
            if dst_q is None:
                dst_q = queue.Queue(maxsize=QUEUE_MAX_ITEMS)
                self._queues[dst] = dst_q
            while True:
                try:
                    item = src_q.get_nowait()
                except queue.Empty:
                    break
                try:
                    dst_q.put_nowait(item)
                except queue.Full:
                    break
        src_left = self._q_leftovers.pop(src, None)
        if src_left:
            self._q_leftovers[dst] = src_left + self._q_leftovers.get(dst, bytearray())

    def _pop_queue(self, key: str, max_bytes: int) -> bytes:
        """从 key（支持虚拟来源别名）精确取出不超过 max_bytes 的字节，多出的字节留在缓冲里下拍再取。"""
        if max_bytes <= 0:
            return b""
        with self._lock:
            real = self._aliases.get(key, key)
            if real != key:
                self._merge_queue_key_locked(key, real)
            q = self._queues.get(real)
            if q is None:
                q = self._queues.get(key)
            leftover = self._q_leftovers.setdefault(real, bytearray())
            while len(leftover) < max_bytes:
                if q is None:
                    break
                try:
                    chunk = q.get_nowait()
                except queue.Empty:
                    break
                if chunk:
                    leftover.extend(chunk)
            # 积压上限 2 秒：超出丢最旧字节保实时，正常情况下单帧消费远低于上限
            max_cap = config.FRAME_BYTES * 100
            if len(leftover) > max_cap:
                del leftover[: len(leftover) - max_cap]
            n = min(len(leftover), max_bytes)
            out = bytes(leftover[:n])
            del leftover[:n]
            return out

    def capture_for(self, device_id: str, on_frame, on_level=None, on_error=None, should_pause=None):
        if not device_id.startswith("oopz:"):
            raise OopzError("不是有效的 Oopz 来源")
        if device_id == "oopz:parallel":
            raise OopzError("全场分轨并行由会话多路识别模式直接拉取，不走单源混音拉流")
        if device_id == "oopz:mix":
            return CadenceCapture(
                self._mix_frame, on_frame, on_level, on_error, should_pause
            )
        key = device_id.split(":", 1)[1]

        def pull_one() -> bytes:
            # 每 20ms 节拍最多拉 2 帧（40ms）补给小抖动，避免超额拉取把内部字节缓冲顶满再周期性丢块
            return self._pop_queue(key, config.FRAME_BYTES * 2)

        return CadenceCapture(pull_one, on_frame, on_level, on_error, should_pause)

    def _mix_frame(self) -> bytes:
        keys: list[str]
        with self._lock:
            keys = [k for k, info in self._tracks.items() if not info.get("virtual") and info.get("active", True)]
            for k in self._queues:
                if k not in keys:
                    keys.append(k)
            # 归一化别名键并去重，防止同一人同时以虚拟键和真实 agora_uid 被混音两次
            keys = list(dict.fromkeys(self._aliases.get(k, k) for k in keys))
        acc = np.zeros(config.FRAME_SAMPLES, dtype=np.float32)
        for k in keys:
            with self._lock:
                buf = self._buffers.setdefault(k, bytearray())
                need = max(0, config.FRAME_BYTES - len(buf))
            if need:
                more = self._pop_queue(k, need)
                if more:
                    with self._lock:
                        self._buffers.setdefault(k, bytearray()).extend(more)
            with self._lock:
                buf = self._buffers.setdefault(k, bytearray())
                take = min(len(buf), config.FRAME_BYTES) & ~1
                chunk = bytes(buf[:take])
                del buf[:take]
            if not chunk:
                continue
            arr = np.frombuffer(chunk, dtype="<i2").astype(np.float32)
            acc[: len(arr)] += arr
        out = np.clip(np.round(acc), -32768, 32767).astype("<i2").tobytes()
        return out

