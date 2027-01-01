"""FastAPI HTTP + WebSocket 服务。

- 静态页面与脚本全部本地提供，不引用外部字体或 CDN；
- 录音状态保存在后端进程中，页面刷新或 WebSocket 断开重连不影响录音；
- 模型加载、声纹注册、Oopz 网络请求、设备枚举、模型下载全部放到工作线程执行；
- WebSocket 与状态变更 POST 校验浏览器 Origin，防跨站 WebSocket 劫持（CSWSH）与 CSRF。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import APP_FULL_NAME, __version__, archive, config, exporter, models, recorder, retranscribe as rt_mod
from .oopz.bridge import OopzBridge
from .session import DEFAULT_SPEAKERS, SessionManager, StartCancelled, list_sessions


class NoCacheStaticFiles(StaticFiles):
    """静态资源始终携带 no-cache：浏览器每次用 ETag/Last-Modified 回源校验，杜绝旧 CSS/JS 混新 HTML。"""

    async def get_response(self, path: str, scope) -> Response:
        resp = await super().get_response(path, scope)
        if isinstance(resp, Response):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


def _index_html_with_asset_version() -> str:
    """给 index.html 中的样式/脚本版本参数动态写入最新文件修改时间戳。"""
    static_dir = config.STATIC_DIR
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    stamp = max(
        (static_dir / name).stat().st_mtime_ns for name in ("styles.css", "app.js", "index.html")
        if (static_dir / name).is_file()
    ) if (static_dir / "index.html").is_file() else 0
    return re.sub(r'([?&]v=)[^"&]*', rf'\g<1>{stamp}', html)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_allowed_origin(origin: str | None, bound_host: str = "127.0.0.1", bound_port: int = 8750) -> bool:
    """允许无 Origin（本机命令行/测试脚本），浏览器 Origin 必须指向本机同一服务端口。

    浏览器（含恶意网页）发起 WebSocket 必带 Origin；拦截 null 与非本机来源即可挡住 CSWSH，
    无需登录鉴权（符合需求「单机单人、不做多用户鉴权」）。
    """
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    origin_host = parsed.hostname.lower()
    try:
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    if origin_port != int(bound_port):
        return False
    if bound_host in ("0.0.0.0", "::"):
        # 用户显式绑定全网卡时（已打印安全警告），允许同端口来源
        return True
    if origin_host in _LOOPBACK_HOSTS:
        return True
    return origin_host == str(bound_host).lower()


class Hub:
    """线程安全的 WebSocket 广播中心。慢客户端队列满时丢最旧消息，不拖累录音线程。"""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.clients: set[asyncio.Queue] = set()
        self._lock = threading.Lock()

    def register(self, q: asyncio.Queue) -> None:
        with self._lock:
            self.clients.add(q)

    def unregister(self, q: asyncio.Queue) -> None:
        with self._lock:
            self.clients.discard(q)

    def _deliver(self, payload: dict) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait(text)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(text)
                except Exception:
                    pass

    def broadcast(self, payload: dict) -> None:
        self._deliver(payload)

    def broadcast_threadsafe(self, payload: dict) -> None:
        try:
            self.loop.call_soon_threadsafe(self._deliver, payload)
        except RuntimeError:
            pass


def create_app(session: SessionManager | None = None, oopz_bridge: OopzBridge | None = None,
               host: str = "127.0.0.1", port: int = 8750) -> FastAPI:
    config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title=APP_FULL_NAME, version=__version__, docs_url=None, redoc_url=None)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        hub = Hub(loop)
        nonlocal oopz_bridge
        own_session = session is None
        if own_session:
            if oopz_bridge is None:
                oopz_bridge = OopzBridge(base_url=f"http://{host}:{port}")
            mgr = SessionManager(hub.broadcast_threadsafe, oopz=oopz_bridge)
        else:
            mgr = session
            mgr._emit = hub.broadcast_threadsafe  # 接管事件出口，统一广播给所有页面
            if mgr.oopz is None:
                if oopz_bridge is None:
                    oopz_bridge = OopzBridge(base_url=f"http://{host}:{port}")
                mgr.oopz = oopz_bridge
            mgr.oopz.notify = mgr._on_oopz_notify
            if oopz_bridge is None:
                oopz_bridge = mgr.oopz

        try:
            dest = archive.backup_sessions(mgr.sessions_dir, extra_files=[mgr.vp.store_path])
            if dest is not None:
                print(f"  已备份现有存档至 {dest.parent.name}/{dest.name}")
        except Exception:
            pass

        app.state.hub = hub
        app.state.session = mgr
        app.state.oopz = oopz_bridge if oopz_bridge is not None else mgr.oopz
        yield
        rt_mgr = getattr(app.state, "retranscribe", None)
        if rt_mgr is not None:
            try:
                rt_mgr.cancel()
            except Exception:
                pass
        if own_session:
            mgr.shutdown()
        else:
            try:
                mgr._asr.stop(finalize=False)
            except Exception:
                pass

    app.router.lifespan_context = lifespan

    def _full_payload(mgr: SessionManager, bridge: OopzBridge | None) -> dict:
        return {
            "type": "snapshot",
            "version": __version__,
            "state": mgr.snapshot(),
            "devices": mgr._compute_devices(),
            "sessions": list_sessions(mgr.sessions_dir),
            "model": models.asr_status(mgr.models_dir),
            "vp_model": models.vp_model_status(mgr.models_dir),
            "refine_models": models.all_refine_models_status(),
            "refine_model_id": getattr(mgr, "_refine_model_id", models.DEFAULT_REFINE_MODEL_ID),
            "download": models.download_state(),
            "oopz": bridge.snapshot() if bridge is not None else {},
            "speakers_default": list(DEFAULT_SPEAKERS),
        }

    def _start_model_download(kind: str, hub: Hub, mgr: SessionManager) -> bool:
        """原子占位后启动后台下载线程；已有下载在跑时直接返回 False（不重复起线程、不误报 model_failed）。"""
        if not models.try_reserve_download(kind):
            return False
        models_dir = mgr.models_dir

        def worker() -> None:
            def on_progress(info: dict) -> None:
                hub.broadcast_threadsafe({"type": "model_progress", "progress": info})

            try:
                result = models.download_models(kind=kind, progress=on_progress, models_dir=models_dir, reserved=True)
                try:
                    mgr.vp.reset_failure()
                except Exception:
                    pass
                hub.broadcast_threadsafe({
                    "type": "model_done", "kind": kind, "result": result,
                    "model": models.asr_status(models_dir),
                    "vp_model": models.vp_model_status(models_dir),
                    "refine_models": models.all_refine_models_status(),
                    "refine_model_id": getattr(mgr, "_refine_model_id", models.DEFAULT_REFINE_MODEL_ID),
                    "voiceprints": mgr.vp.status(),
                })
            except Exception as exc:
                hub.broadcast_threadsafe({"type": "model_failed", "error": str(exc)})
                hub.broadcast_threadsafe({"type": "model_progress", "progress": models.download_state()})

        threading.Thread(target=worker, name="tablelog-model-dl", daemon=True).start()
        return True

    async def handle_command(cmd: dict, ws: WebSocket | None = None) -> None:
        mgr: SessionManager = app.state.session
        hub: Hub = app.state.hub
        bridge: OopzBridge = app.state.oopz
        action = str(cmd.get("cmd") or "")

        try:
            if action == "start":
                device = cmd.get("device")
                speed = float(cmd.get("speed") or 1.0)
                await asyncio.to_thread(mgr.start, str(device) if device else None, speed)
            elif action == "pause":
                await asyncio.to_thread(mgr.pause)
            elif action == "resume":
                await asyncio.to_thread(mgr.resume)
            elif action == "stop":
                await asyncio.to_thread(mgr.stop)
            elif action == "set_source":
                await asyncio.to_thread(mgr.set_source, str(cmd.get("device") or ""))
            elif action == "set_companion_mic":
                dev = cmd.get("device")
                await asyncio.to_thread(
                    mgr.set_companion_mic, bool(cmd.get("on")), str(dev) if dev is not None else None
                )
            elif action == "set_parallel_mic":
                name = cmd.get("name")
                await asyncio.to_thread(
                    mgr.set_parallel_mic, bool(cmd.get("on")), str(name) if name is not None else None
                )
            elif action == "set_save_audio":
                await asyncio.to_thread(mgr.set_save_audio, bool(cmd.get("on")))
            elif action == "set_title":
                await asyncio.to_thread(mgr.set_title, cmd.get("title") or "")
            elif action == "set_speaker":
                await asyncio.to_thread(mgr.set_current_speaker, cmd.get("speaker") or "")
            elif action == "add_speaker":
                await asyncio.to_thread(mgr.add_speaker, cmd.get("speaker") or cmd.get("name") or "")
            elif action == "remove_speaker":
                await asyncio.to_thread(mgr.remove_speaker, cmd.get("speaker") or "")
            elif action == "update_segment":
                await asyncio.to_thread(
                    mgr.update_segment, int(cmd["id"]),
                    text=cmd.get("text") if "text" in cmd else None,
                    speaker=cmd.get("speaker") if "speaker" in cmd else None,
                    proofread=cmd.get("proofread") if "proofread" in cmd else None,
                )
            elif action == "delete_segment":
                await asyncio.to_thread(mgr.delete_segment, int(cmd["id"]))
            elif action == "set_tags_enabled":
                await asyncio.to_thread(mgr.set_tags_enabled, bool(cmd.get("on")))
            elif action == "vp_enroll":
                await asyncio.to_thread(mgr.vp_enroll, int(cmd["id"]), str(cmd.get("name") or ""))
            elif action == "vp_live_enroll":
                await asyncio.to_thread(
                    mgr.start_live_enroll,
                    str(cmd.get("name") or ""),
                    str(cmd.get("device") or ""),
                    float(cmd.get("seconds") or 6.0),
                )
            elif action == "vp_live_cancel":
                await asyncio.to_thread(mgr.cancel_live_enroll)
            elif action == "vp_forget":
                await asyncio.to_thread(mgr.vp_forget, str(cmd.get("name") or ""))
            elif action == "vp_set_auto":
                await asyncio.to_thread(mgr.vp_set_auto, bool(cmd.get("on", True)))
            elif action == "vp_set_threshold":
                await asyncio.to_thread(mgr.vp_set_threshold, float(cmd.get("value") or 0.5))
            elif action == "new_session":
                await asyncio.to_thread(mgr.new_session)
            elif action == "load_session":
                await asyncio.to_thread(mgr.load_session, str(cmd.get("file") or ""))
            elif action == "refresh_devices":
                devs = await asyncio.to_thread(mgr.refresh_devices)
                hub.broadcast({"type": "devices", "devices": devs})
            elif action == "verify_models":
                vkind = str(cmd.get("kind") or "")
                if vkind == "refine":
                    res = await asyncio.to_thread(models.verify_refine_models, getattr(mgr, "_refine_model_id", None))
                    hub.broadcast({
                        "type": "models_verified", "kind": "refine", "files": res,
                        "refine_models": models.all_refine_models_status(),
                    })
                else:
                    res = await asyncio.to_thread(models.verify_all, mgr.models_dir)
                    hub.broadcast({
                        "type": "models_verified", "files": res,
                        "model": models.asr_status(mgr.models_dir),
                        "vp_model": models.vp_model_status(mgr.models_dir),
                    })
            elif action == "set_refine_model":
                mid = await asyncio.to_thread(mgr.set_refine_model, str(cmd.get("model_id") or ""))
                hub.broadcast({
                    "type": "refine_model_changed", "refine_model_id": mid,
                    "refine_models": models.all_refine_models_status(),
                })
            elif action == "download_models":
                kind = str(cmd.get("kind") or "all")
                if kind not in ("asr", "vp", "all", "refine"):
                    raise ValueError("模型下载类型只能是 asr / vp / all / refine")
                if _start_model_download(kind, hub, mgr):
                    await asyncio.sleep(0.05)
                if ws is not None:
                    await ws.send_text(json.dumps({"type": "model_progress", "progress": models.download_state()}, ensure_ascii=False))
            elif action == "oopz_connect":
                await asyncio.to_thread(bridge.start, str(cmd.get("area") or ""), str(cmd.get("channel") or ""))
            elif action == "oopz_disconnect":
                await asyncio.to_thread(bridge.stop)
            elif action == "oopz_save_creds":
                await asyncio.to_thread(bridge.save_credentials, cmd.get("creds") or {})
                hub.broadcast({"type": "oopz", "oopz": bridge.snapshot()})
            elif action == "ping":
                if ws is not None:
                    await ws.send_text(json.dumps({"type": "pong"}))
            elif ws is not None:
                await ws.send_text(json.dumps({"type": "error", "message": f"未知指令：{action}"}, ensure_ascii=False))
        except StartCancelled:
            # 用户在预热阶段主动点停止：正常取消，不弹错误告警
            return
        except Exception as exc:
            msg = str(exc) or exc.__class__.__name__
            try:
                if ws is not None:
                    await ws.send_text(json.dumps({"type": "error", "message": msg}, ensure_ascii=False))
                else:
                    hub.broadcast({"type": "error", "message": msg})
            except Exception:
                pass

    @app.get("/")
    async def index():
        return HTMLResponse(_index_html_with_asset_version(),
                            headers={"Cache-Control": "no-store"})

    @app.get("/oopz-listener")
    async def oopz_listener():
        p = Path(__file__).resolve().parent / "oopz" / "listener.html"
        return FileResponse(p, media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/state")
    async def api_state():
        payload = await asyncio.to_thread(_full_payload, app.state.session, app.state.oopz)
        return JSONResponse(payload)

    @app.get("/api/sessions")
    async def api_sessions():
        mgr: SessionManager = app.state.session
        return JSONResponse({"sessions": await asyncio.to_thread(list_sessions, mgr.sessions_dir)})

    def _export_response(doc: dict, fmt: str) -> Response:
        fmt = fmt.lower()
        if fmt in ("md", "markdown"):
            body, ext, media = exporter.to_markdown(doc), "md", "text/markdown; charset=utf-8"
        elif fmt == "txt":
            body, ext, media = exporter.to_txt(doc), "txt", "text/plain; charset=utf-8"
        elif fmt == "json":
            body, ext, media = exporter.to_json(doc), "json", "application/json; charset=utf-8"
        else:
            return JSONResponse({"error": "不支持的导出格式（可选 md / txt / json）"}, status_code=400)
        filename = exporter.safe_filename(doc.get("title") or "", doc.get("date") or "", ext)
        disposition = f"attachment; filename=\"tablelog.{ext}\"; filename*=UTF-8''{quote(filename)}"
        return Response(content=body.encode("utf-8"), media_type=media,
                        headers={"Content-Disposition": disposition})

    @app.get("/api/export/{fmt}")
    async def api_export(fmt: str, file: str | None = None):
        mgr: SessionManager = app.state.session
        try:
            doc = await asyncio.to_thread(mgr.export_doc, file)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return _export_response(doc, fmt)

    @app.get("/api/sessions/{file}/export/{fmt}")
    async def api_session_export(file: str, fmt: str):
        mgr: SessionManager = app.state.session
        try:
            doc = await asyncio.to_thread(mgr.export_doc, file)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return _export_response(doc, fmt)

    @app.get("/api/sessions/{file}/audio")
    async def api_session_audio(file: str, track: str | None = None, download: bool = False):
        mgr: SessionManager = app.state.session

        def _resolve():
            try:
                return recorder.resolve_audio_file(mgr.sessions_dir, file, track)
            except Exception:
                return None

        path = await asyncio.to_thread(_resolve)
        if path is None:
            return JSONResponse({"error": "找不到该存档的原录音文件"}, status_code=404)
        dl_name = None
        if download:
            stem = Path(file).stem
            suffix = Path(track).stem if track else "全场原音"
            dl_name = f"{stem}-{suffix}.wav"
        # FileResponse 原生支持 HTTP Range，浏览器 <audio> 可直接拖动进度条；关闭期间录到一半的 WAV 也可正常播放
        return FileResponse(path, media_type="audio/wav", filename=dl_name)

    # ---------------- 离线精修重转 ----------------
    def _get_rt() -> rt_mod.RetranscribeManager:
        inst = getattr(app.state, "retranscribe", None)
        if inst is None:
            mgr: SessionManager = app.state.session
            inst = rt_mod.RetranscribeManager(sessions_dir=mgr.sessions_dir, vp_engine=getattr(mgr, "vp", None))
            app.state.retranscribe = inst
        return inst

    @app.get("/api/retranscribe/env")
    async def api_retranscribe_env():
        info = await asyncio.to_thread(_get_rt().environment_status)
        active_id = getattr(app.state.session, "_refine_model_id", models.DEFAULT_REFINE_MODEL_ID)
        info["active_model_id"] = active_id
        info["active_model_name"] = models.refine_model_status(active_id, verify_hash=False)["name"]
        info["refine_models"] = await asyncio.to_thread(models.all_refine_models_status)
        return JSONResponse(info)

    @app.get("/api/retranscribe/status")
    async def api_retranscribe_status(file: str = ""):
        try:
            st = await asyncio.to_thread(_get_rt().status, file or None)
            suggestions = []
            if file:
                suggestions = await asyncio.to_thread(_get_rt().hotword_suggestions, file)
            return JSONResponse({"task": st, "suggestions": suggestions})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @app.get("/api/retranscribe/result")
    async def api_retranscribe_result(file: str):
        try:
            doc = await asyncio.to_thread(_get_rt().get_result, file)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if doc is None:
            # 204 No Content：查询尚无精修稿属正常业务探测，避免浏览器自动打 console.error 404 污染控制台
            return Response(status_code=204)
        return JSONResponse(doc)

    @app.get("/api/retranscribe/markdown")
    async def api_retranscribe_markdown(file: str):
        try:
            body, disp = await asyncio.to_thread(_get_rt().markdown_bytes, file)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return Response(body, media_type="text/markdown; charset=utf-8", headers={"Content-Disposition": disp})

    @app.post("/api/retranscribe/start")
    async def api_retranscribe_start(request: Request):
        if not is_allowed_origin(request.headers.get("origin"), host, port):
            return JSONResponse({"error": "禁止跨站触发精修任务"}, status_code=403)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)
        file = str(payload.get("file") or "")
        hotwords = str(payload.get("hotwords") or "")
        provider = str(payload.get("provider") or "cuda")
        try:
            st = await asyncio.to_thread(_get_rt().start, file, hotwords, provider)
            return JSONResponse({"task": st})
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": f"启动精修失败：{exc}"}, status_code=500)

    @app.post("/api/retranscribe/cancel")
    async def api_retranscribe_cancel(request: Request):
        if not is_allowed_origin(request.headers.get("origin"), host, port):
            return JSONResponse({"error": "禁止跨站取消精修任务"}, status_code=403)
        file = ""
        try:
            payload = await request.json()
            file = str(payload.get("file") or "")
        except Exception:
            pass
        ok = await asyncio.to_thread(_get_rt().cancel, file or None)
        return JSONResponse({"ok": ok})

    @app.post("/api/retranscribe/download_model")
    async def api_retranscribe_download_model(request: Request):
        """兼容入口：统一走「模型与识别引擎」的全局模型下载通道，进度在模型面板实时可见。"""
        if not is_allowed_origin(request.headers.get("origin"), host, port):
            return JSONResponse({"error": "禁止跨站触发模型下载"}, status_code=403)
        started = _start_model_download("refine", app.state.hub, app.state.session)
        return JSONResponse({"ok": True, "started": started})

    @app.get("/api/models/download")
    async def api_model_download_status():
        return JSONResponse(models.download_state())

    @app.post("/api/models/download")
    async def api_model_download_start(request: Request, kind: str = "all"):
        if not is_allowed_origin(request.headers.get("origin"), host, port):
            return JSONResponse({"error": "禁止跨站触发模型下载"}, status_code=403)
        if kind not in ("asr", "vp", "all"):
            return JSONResponse({"error": "kind 只能是 asr / vp / all"}, status_code=400)
        hub: Hub = app.state.hub
        mgr: SessionManager = app.state.session
        _start_model_download(kind, hub, mgr)
        return JSONResponse(models.download_state())

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        if not is_allowed_origin(ws.headers.get("origin"), host, port):
            await ws.close(code=1008)
            return
        await ws.accept()
        hub: Hub = app.state.hub
        mgr: SessionManager = app.state.session

        q: asyncio.Queue = asyncio.Queue(maxsize=400)
        hub.register(q)
        try:
            initial = await asyncio.to_thread(_full_payload, mgr, app.state.oopz)
            q.put_nowait(json.dumps(initial, ensure_ascii=False))
        except Exception as exc:
            q.put_nowait(json.dumps({"type": "error", "message": str(exc)}, ensure_ascii=False))

        async def sender() -> None:
            try:
                while True:
                    text = await q.get()
                    await ws.send_text(text)
            except Exception:
                pass

        send_task = asyncio.create_task(sender())
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    cmd = json.loads(raw)
                except Exception:
                    continue
                if isinstance(cmd, dict):
                    await handle_command(cmd, ws)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            hub.unregister(q)
            send_task.cancel()

    @app.websocket("/ws/oopz")
    async def ws_oopz_bridge(ws: WebSocket):
        if not is_allowed_origin(ws.headers.get("origin"), host, port):
            await ws.close(code=1008)
            return
        await ws.accept()
        bridge: OopzBridge = app.state.oopz
        bridge.attach_ws(ws, asyncio.get_running_loop())
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, dict):
                    # Oopz 消息含 base64 PCM 解码与 Token 续期网络请求，放工作线程避免阻塞事件循环
                    await asyncio.to_thread(bridge.on_page_message, msg)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            bridge.detach_ws(ws)

    app.mount("/static", NoCacheStaticFiles(directory=str(config.STATIC_DIR)), name="static")
    return app
