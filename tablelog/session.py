"""会话状态机与业务中枢。

所有公开方法线程安全。对外通过 emit(dict) 推送 JSON 事件给前端 Hub。
默认保存原始录音（WAV，位于 sessions/recordings/ 下，可在设置中关闭）以及文本、标签、发言人、
时间戳与声纹向量；任何代码路径都不删除 sessions/*.json 或已生成的录音文件。
"""

from __future__ import annotations

import bisect
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import APP_FULL_NAME, __version__, archive, audio, config, exporter, models, recorder, tags
from .asr import MultiLaneASR, StreamingASR
from .voiceprint import VoiceprintEngine

DEFAULT_SPEAKERS = ["主持人", "调查员A", "调查员B"]
PARALLEL_LOCAL_MIC_KEY = "__local_mic__"
PARALLEL_SOURCE_ID = "oopz:parallel"
ACTIVE_STATUS = {"starting", "recording", "paused", "stopping"}


class StartCancelled(RuntimeError):
    """启动模型预热期间被用户主动停止：属于正常取消，不应向页面弹错误告警。"""

# 历史摘要缓存：key=文件路径，value=(mtime_ns, size, summary)，避免每段重写重复解析全部旧档里的 192 维向量
_SUMMARY_CACHE: dict[str, tuple[int, int, dict]] = {}
_SUMMARY_CACHE_LOCK = threading.Lock()


class SessionManager:
    def __init__(self, emit: Callable[[dict], None], *,
                 sessions_dir: Path | str | None = None,
                 models_dir: Path | str | None = None,
                 voiceprint: VoiceprintEngine | None = None,
                 oopz=None) -> None:
        self._emit = emit
        self.sessions_dir = Path(sessions_dir or config.SESSIONS_DIR)
        self.models_dir = Path(models_dir or config.MODELS_DIR)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)

        self.oopz = oopz
        self.vp = voiceprint or VoiceprintEngine(model_dir=self.models_dir)
        self.settings_path = config.SETTINGS_FILE
        if config.SETTINGS_FILE != self.sessions_dir.parent / "settings.json" and str(self.sessions_dir) != str(config.SESSIONS_DIR):
            self.settings_path = self.sessions_dir.parent / "settings.json"
        self._prefs = self._load_prefs()

        self._lock = threading.RLock()
        self._status = "idle"           # idle / recording / paused / stopping
        self._error = ""
        self._title = ""
        self._date = datetime.now().strftime("%Y-%m-%d")
        self._created_at = datetime.now().isoformat(timespec="seconds")
        self._speakers = list(DEFAULT_SPEAKERS)
        self._current_speaker = self._speakers[0]
        self._tags_enabled = bool(self._prefs.get("tags_enabled", True))
        self._segments: list[dict] = []  # 内部含 emb 列表；广播前剥离
        self._next_id = 1
        self._session_gen = 0           # 会话代次：新建/载入历史递增，用于作废迟到声纹回调
        self._asr_run: int | None = None
        self._partial = ""
        self._partial_t0 = 0.0
        self._level = 0.0
        self._source_id = str(self._prefs.get("last_source_id") or "")
        self._source_name = ""
        self._speaker_override_source = ""  # Oopz 单人源固定归属的发言人名
        self._companion_mic_enabled = bool(self._prefs.get("companion_mic_enabled", False))
        self._companion_mic_id = str(self._prefs.get("companion_mic_id") or "")
        self._parallel_mic_enabled = bool(self._prefs.get("parallel_mic_enabled", False))
        self._parallel_mic_name = str(self._prefs.get("parallel_mic_name") or "")
        self._save_audio_enabled = bool(self._prefs.get("save_audio_enabled", True))
        _rmid = str(self._prefs.get("refine_model_id") or models.DEFAULT_REFINE_MODEL_ID)
        self._refine_model_id = _rmid if _rmid in models.REFINE_MODEL_SPECS else models.DEFAULT_REFINE_MODEL_ID
        self._audio_rec: recorder.SessionAudioRecorder | None = None
        self._audio_lock = threading.Lock()
        self._vp_live: dict | None = None   # 现场录声纹任务 {name, device_id, seconds, elapsed}
        self._vp_live_stop = threading.Event()

        self._file_path: Path | None = None
        self._acc_seconds = 0.0         # 已累计录制秒数（暂停不计）
        self._run_started_at: float | None = None
        self._stopping_since: float | None = None
        self._capture = None
        self._sessions_dirty = False
        self._sessions_last_emit = 0.0
        self._local_devices_cache: tuple[float, list[dict]] | None = None
        self._last_devices_sig: tuple | None = None
        self._last_sound_at = time.monotonic()
        self._silence_warn = False

        self._asr_single = StreamingASR(lambda ev: self._on_asr_event(ev, engine="single"), models_dir=self.models_dir)
        self._asr_parallel: MultiLaneASR | None = None
        self._asr = self._asr_single
        self._active_asr_engine = "single"
        self._partial_spk = ""
        self._asr_enabled = True
        self._closed = False

        self._watch_stop = threading.Event()
        self._watch_thread = threading.Thread(target=self._watchdog_loop, name="tablelog-silence-watch", daemon=True)
        self._watch_thread.start()

        if self.oopz is not None:
            self.oopz.notify = self._on_oopz_notify

    # ------------------------------------------------------------------ 偏好与状态
    def _load_prefs(self) -> dict:
        try:
            if self.settings_path.is_file():
                return json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_prefs_locked(self) -> None:
        try:
            archive.atomic_write_json(self.settings_path, {
                "tags_enabled": self._tags_enabled,
                "last_source_id": self._source_id,
                "companion_mic_enabled": self._companion_mic_enabled,
                "companion_mic_id": self._companion_mic_id,
                "parallel_mic_enabled": self._parallel_mic_enabled,
                "parallel_mic_name": self._parallel_mic_name,
                "save_audio_enabled": self._save_audio_enabled,
                "refine_model_id": self._refine_model_id,
                "refine_model_id": self._refine_model_id,
            })
        except Exception:
            pass

    def _on_oopz_notify(self, _msg: dict) -> None:
        self._emit({"type": "oopz", "oopz": self.oopz.snapshot() if self.oopz else {}})
        # 仅在来源签名变化时广播 devices；本机声卡列表短时缓存，避免 Oopz 4s 轮询触发频繁 COM 枚举
        devs = self._compute_devices()
        sig = tuple((d.get("id"), d.get("name"), d.get("speaker_name")) for d in devs)
        if sig != self._last_devices_sig:
            self._last_devices_sig = sig
            self._emit({"type": "devices", "devices": devs})

    def _local_devices_cached(self, max_age: float = 5.0) -> list[dict]:
        now = time.monotonic()
        if self._local_devices_cache and now - self._local_devices_cache[0] < max_age:
            return list(self._local_devices_cache[1])
        try:
            base = audio.list_devices()
        except Exception:
            base = audio.demo_device_list()
        self._local_devices_cache = (now, base)
        return list(base)

    def refresh_devices(self) -> list[dict]:
        """强制重新枚举本机声卡并合并 Oopz 来源。"""
        self._local_devices_cache = None
        return self._compute_devices()

    def _compute_devices(self) -> list[dict]:
        base = self._local_devices_cached()
        if self.oopz is not None:
            try:
                base = base + self.oopz.devices()
            except Exception:
                pass
        return base

    # ------------------------------------------------------------------ 工具
    def _duration_locked(self) -> float:
        d = self._acc_seconds
        if self._status == "recording" and self._run_started_at is not None:
            d += max(0.0, time.monotonic() - self._run_started_at)
        for s in self._segments:
            t1 = float(s.get("t1") or 0)
            if t1 > d:
                d = t1
        return d

    def _public_segment(self, s: dict) -> dict:
        d = {k: v for k, v in s.items() if k != "emb"}
        d["tags"] = list(s.get("tags") or []) if self._tags_enabled else []
        return d

    def _public_segments_locked(self) -> list[dict]:
        return [self._public_segment(s) for s in self._segments]

    def _doc_locked(self) -> dict:
        return {
            "version": 1,
            "app": APP_FULL_NAME,
            "title": self._title,
            "date": self._date,
            "created_at": self._created_at,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "duration_seconds": round(self._duration_locked(), 2),
            "engine": config.ENGINE_LABEL,
            "tags_enabled": self._tags_enabled,
            "speakers": list(self._speakers),
            "current_speaker": self._current_speaker,
            "segments": [dict(s, tags=list(s.get("tags") or [])) for s in self._segments],
        }

    def _ensure_file_locked(self) -> None:
        if self._file_path is not None:
            return
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        n = 1
        while True:
            candidate = self.sessions_dir / (f"{stamp}.json" if n == 1 else f"{stamp}-{n}.json")
            try:
                # O_EXCL 原子占位文件名：多个实例同秒开始记录也不会选中同一文件互相覆盖
                fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                self._file_path = candidate
                return
            except FileExistsError:
                n += 1

    def _save_locked(self) -> None:
        if self._file_path is None and not self._segments:
            return
        self._ensure_file_locked()
        try:
            archive.atomic_write_json(self._file_path, self._doc_locked())
        except Exception as exc:
            # 写盘失败绝不静默丢失：记录错误并通知页面告警，同时不中断内存落段与广播
            self._error = f"自动存档写入失败：{exc}"
            self._emit({"type": "error", "message": self._error})

    def _emit_status(self) -> None:
        with self._lock:
            st = {
                "type": "status",
                "status": self._status,
                "error": self._error,
                "duration_seconds": round(self._duration_locked(), 2),
                "source_id": self._source_id,
                "source_name": self._source_name,
                "source_locked": self._status in ACTIVE_STATUS,
                "silence_warn": self._silence_warn,
                "tags_enabled": self._tags_enabled,
                "file": self._file_path.name if self._file_path else None,
                "companion_mic_enabled": self._companion_mic_enabled,
                "companion_mic_id": self._companion_mic_id,
                "parallel_mic_enabled": self._parallel_mic_enabled,
                "parallel_mic_name": self._parallel_mic_name,
                "save_audio_enabled": self._save_audio_enabled,
                "refine_model_id": self._refine_model_id,
                "vp_live": dict(self._vp_live) if self._vp_live else None,
            }
        st["audio"] = recorder.list_audio_for_session(
            self.sessions_dir, self._file_path.name if self._file_path else None
        )
        self._emit(st)

    def _emit_sessions(self) -> None:
        """标记历史摘要待刷新，由后台守望线程合并去抖发送（最多约 0.35s 延迟），不占 ASR/事件循环线程。"""
        self._sessions_dirty = True

    def _emit_meta(self) -> None:
        with self._lock:
            payload = {
                "type": "meta",
                "title": self._title,
                "speakers": list(self._speakers),
                "current_speaker": self._current_speaker,
                "tags_enabled": self._tags_enabled,
            }
        self._emit(payload)

    # ------------------------------------------------------------------ 快照
    def snapshot(self) -> dict:
        with self._lock:
            doc = {
                "title": self._title,
                "duration_seconds": self._duration_locked(),
                "tags_enabled": self._tags_enabled,
                "segments": self._segments,
            }
            st = exporter.compute_stats(doc)
            return {
                "status": self._status,
                "error": self._error,
                "title": self._title,
                "date": self._date,
                "created_at": self._created_at,
                "duration_seconds": round(self._duration_locked(), 2),
                "speakers": list(self._speakers),
                "current_speaker": self._current_speaker,
                "tags_enabled": self._tags_enabled,
                "segments": self._public_segments_locked(),
                "partial": self._partial,
                "partial_t0": round(self._partial_t0, 2),
                "level": round(self._level, 3),
                "source_id": self._source_id,
                "source_name": self._source_name,
                "source_locked": self._status in ACTIVE_STATUS,
                "file": self._file_path.name if self._file_path else None,
                "companion_mic_enabled": self._companion_mic_enabled,
                "companion_mic_id": self._companion_mic_id,
                "parallel_mic_enabled": self._parallel_mic_enabled,
                "parallel_mic_name": self._parallel_mic_name,
                "save_audio_enabled": self._save_audio_enabled,
                "refine_model_id": self._refine_model_id,
                "audio": recorder.list_audio_for_session(
                    self.sessions_dir, self._file_path.name if self._file_path else None
                ),
                "vp_live": dict(self._vp_live) if self._vp_live else None,
                "silence_warn": self._silence_warn,
                "silence_seconds": round(max(0.0, time.monotonic() - self._last_sound_at), 1) if self._status == "recording" else 0.0,
                "dropped_frames": self._asr.dropped_frames,
                "stats": st,
                "voiceprints": self.vp.status(),
            }

    # ------------------------------------------------------------------ 录制控制
    def _find_source_name(self, device_id: str) -> tuple[str, str]:
        """返回 (显示名, Oopz 固定发言人名)。"""
        for d in self._compute_devices():
            if d["id"] == device_id:
                return d.get("name") or device_id, str(d.get("speaker_name") or "")
        if device_id == PARALLEL_SOURCE_ID:
            return "Oopz · 全场分轨并行（按昵称自动分人）", ""
        return device_id or "未知设备", ""

    def set_source(self, device_id: str) -> None:
        with self._lock:
            if self._status in ACTIVE_STATUS:
                raise RuntimeError("录制中已锁定声音来源，请先停止记录再切换")
            self._source_id = str(device_id or "").strip()
            self._source_name, _ = self._find_source_name(self._source_id)
            self._save_prefs_locked()
        self._emit_status()

    def start(self, device_id: str | None = None, speed: float = 1.0) -> None:
        # 模型 SHA 校验（带缓存）先做，不长时间持有状态锁
        if models.missing_asr_files(self.models_dir):
            raise RuntimeError("语音模型尚未就绪，请先点击「下载模型」或运行 start.bat（约 189 MB）")

        # 先占住 starting 状态，防止模型加载期间另一客户端并发执行 load_session / new_session 造成串档
        with self._lock:
            if self._status in ACTIVE_STATUS:
                raise RuntimeError("当前正在记录中或正在启动，请稍候")
            if self._vp_live is not None:
                raise RuntimeError("正在现场录入声纹，请等这几秒采完（或点取消）后再开始记录")
            offset = self._duration_locked()
            if device_id:
                self._source_id = str(device_id)
            if not self._source_id:
                self._source_id = audio.default_device_id()
            self._source_name, self._speaker_override_source = self._find_source_name(self._source_id)
            if self._source_id == PARALLEL_SOURCE_ID:
                if self.oopz is None or not self.oopz.snapshot().get("running"):
                    raise RuntimeError("Oopz 监听尚未连接，请先在「Oopz 语音房监听」连接后再用全场分轨并行")
                if self._asr_parallel is None:
                    self._asr_parallel = MultiLaneASR(
                        lambda ev: self._on_asr_event(ev, engine="parallel"), models_dir=self.models_dir
                    )
                self._asr = self._asr_parallel
                self._active_asr_engine = "parallel"
                init_lanes: list[tuple[str, str]] = []
                if self._parallel_mic_enabled:
                    mic_label = self._parallel_mic_name.strip() or self._current_speaker or "我"
                    init_lanes.append((PARALLEL_LOCAL_MIC_KEY, mic_label))
                self._asr_parallel.set_lanes(init_lanes)
            else:
                if self._asr is self._asr_parallel:
                    self._asr = self._asr_single
                self._active_asr_engine = "single"
            self._save_prefs_locked()
            self._status = "starting"
            self._stopping_since = None
            self._error = ""
        self._emit_status()

        # 先同步启动识别 worker 并完成模型加载与预热，再开采集，防止开头丢帧
        try:
            run_id = self._asr.start(offset=offset)
        except Exception as exc:
            with self._lock:
                self._status = "idle"
                self._asr_run = None
                self._error = str(exc)
            self._emit({"type": "error", "message": str(exc)})
            self._emit_status()
            raise

        with self._lock:
            if self._status != "starting":
                # 启动期间被外部 stop：不再进入 recording（原子占位文件若已生成但无内容则保持空文件待写）
                self._asr.stop(finalize=False)
                self._status = "idle"
                self._asr_run = None
                raise StartCancelled("记录启动已取消")
            self._asr_run = run_id
            self._status = "recording"
            self._error = ""
            self._partial = ""
            self._partial_t0 = 0.0
            self._level = 0.0
            self._silence_warn = False
            self._last_sound_at = time.monotonic()
            self._run_started_at = time.monotonic()
            self._acc_seconds = offset
            self._ensure_file_locked()
            self._save_locked()
            audio_on = self._save_audio_enabled

        if audio_on:
            self._open_audio_recorder(offset)

        try:
            capture = self._make_capture_locked(self._source_id, speed)
        except Exception as exc:
            with self._lock:
                self._status = "idle"
                self._run_started_at = None
                self._error = str(exc)
            self._close_audio_recorder()
            self._asr.stop(finalize=False)
            self._emit({"type": "error", "message": str(exc)})
            self._emit_status()
            self._emit_sessions()
            raise

        with self._lock:
            self._capture = capture
        capture.start()
        self._emit_status()
        self._emit({"type": "partial", "text": "", "t0": 0.0, "speaker": self._current_speaker})

    def _default_mic_id_locked(self) -> str:
        mics = [d for d in self._compute_devices() if d.get("kind") == "mic"]
        if not mics:
            return ""
        chosen = next((d["id"] for d in mics if d.get("is_default")), mics[0]["id"])
        return str(chosen)

    def set_companion_mic(self, on: bool, device_id: str | None = None) -> None:
        """设置是否把本机麦克风与主来源（Oopz 混音 / 系统内录）同时混入一路转写（配合声纹分人）。"""
        with self._lock:
            if self._status in ACTIVE_STATUS:
                raise RuntimeError("录制中已锁定采集来源，请先停止记录再修改麦克风混采")
            if device_id is not None:
                did = str(device_id).strip()
                if did:
                    found = next(
                        (d for d in self._compute_devices() if d["id"] == did and d.get("kind") == "mic"),
                        None,
                    )
                    if found is None:
                        raise RuntimeError("找不到所选的本机麦克风（可能已被拔出），请重新选择")
                self._companion_mic_id = did
            self._companion_mic_enabled = bool(on)
            self._save_prefs_locked()
        self._emit_status()

    def _companion_mic_active_locked(self, source_id: str) -> bool:
        if source_id == PARALLEL_SOURCE_ID:
            return False
        if not self._companion_mic_enabled or not source_id:
            return False
        if source_id.startswith("oopz:") or source_id.startswith("demo:"):
            return True
        for d in self._compute_devices():
            if d["id"] == source_id:
                return d.get("kind") == "loopback"
        return False

    def set_parallel_mic(self, on: bool, name: str | None = None) -> None:
        """并行分轨模式下：是否把机主麦克风作为独立一路识别，并指定固定发言人名字（不混入队友流）。"""
        with self._lock:
            if self._status in ACTIVE_STATUS:
                raise RuntimeError("录制中已锁定声音来源，请先停止记录再修改机主声轨设置")
            self._parallel_mic_enabled = bool(on)
            if name is not None:
                self._parallel_mic_name = str(name).strip()[:24]
            self._save_prefs_locked()
        self._emit_status()

    def set_refine_model(self, model_id: str) -> str:
        """设置默认离线精修模型（在「模型与识别引擎」面板点选精修模型卡片时调用，持久化到 settings.json）。"""
        mid = str(model_id or "").strip()
        if mid not in models.REFINE_MODEL_SPECS:
            raise ValueError(f"未知的精修模型：{model_id}")
        with self._lock:
            self._refine_model_id = mid
            self._save_prefs_locked()
        self._emit_status()
        return mid

    def set_save_audio(self, on: bool) -> None:
        """设置是否保存原录音（默认开启）。录制中也可切换：关闭立即停止写入并收尾 WAV 头，
        重新开启则从当前会话时间轴位置继续写入；已有文件绝不删除。"""
        need_close = False
        open_offset: float | None = None
        with self._lock:
            self._save_audio_enabled = bool(on)
            has_rec = self._audio_rec is not None
            if not self._save_audio_enabled and has_rec:
                need_close = True
            elif self._save_audio_enabled and not has_rec and self._status in ("recording", "paused"):
                open_offset = self._audio_position_locked()
                self._ensure_file_locked()
            self._save_prefs_locked()
        if need_close:
            self._close_audio_recorder()
        if open_offset is not None:
            self._open_audio_recorder(open_offset, start_paused=(self._status == "paused"))
        self._emit_status()
        self._emit_sessions()

    def _audio_position_locked(self) -> float:
        pos = self._acc_seconds
        if self._status == "recording" and self._run_started_at is not None:
            pos += max(0.0, time.monotonic() - self._run_started_at)
        return max(0.0, pos)

    def _open_audio_recorder(self, offset: float, start_paused: bool = False) -> None:
        """打开（如尚未打开）当前会话的录音器；失败只告警，绝不影响文字转写。"""
        with self._audio_lock:
            if not self._save_audio_enabled or self._audio_rec is not None:
                return
            fpath = self._file_path
            if fpath is None:
                return
            folder = recorder.recording_dir_for(self.sessions_dir, fpath.name)
            parallel = self._source_id == PARALLEL_SOURCE_ID
            mic_key = PARALLEL_LOCAL_MIC_KEY if (parallel and self._parallel_mic_enabled) else None
            try:
                rec = recorder.SessionAudioRecorder(
                    folder, parallel=parallel, start_offset=offset, mic_key=mic_key
                )
                if parallel and mic_key:
                    mic_label = self._parallel_mic_name.strip() or self._current_speaker or "我"
                    rec.open_lane(mic_key, mic_label)
                if start_paused:
                    rec.set_paused(True)
            except Exception as exc:
                self._emit({"type": "error", "message": f"原录音文件创建失败（文字识别不受影响）：{exc}"})
                return
            self._audio_rec = rec

    def _close_audio_recorder(self) -> None:
        with self._audio_lock:
            rec = self._audio_rec
            self._audio_rec = None
        if rec is not None:
            try:
                rec.close()
            except Exception:
                pass

    def _set_audio_paused(self, paused: bool) -> None:
        with self._audio_lock:
            rec = self._audio_rec
        if rec is not None:
            try:
                rec.set_paused(paused)
            except Exception:
                pass

    def _audio_write_error(self, exc: Exception) -> None:
        self._close_audio_recorder()
        self._emit({"type": "error", "message": f"原录音写入中断已停止保存（文字识别不受影响，已写入部分已保存）：{exc}"})
        self._emit_status()

    def _on_parallel_capture_tick(self, frames: dict[str, bytes]) -> None:
        with self._audio_lock:
            rec = self._audio_rec
        if rec is not None:
            try:
                rec.on_capture_tick(frames)
            except Exception as exc:
                self._audio_write_error(exc)

    def _parallel_lane_open_with_audio(self, key: str, name: str) -> None:
        with self._audio_lock:
            rec = self._audio_rec
        if rec is not None:
            try:
                rec.open_lane(key, name)
            except Exception:
                pass
        self._parallel_lane_open(key, name)

    def _make_parallel_capture(self, should_pause):
        if self.oopz is None:
            raise RuntimeError("Oopz 监听桥未初始化")
        cap = audio.ParallelLaneCapture(
            list_sources=self.oopz.parallel_sources,
            pull_source=self.oopz.pop_member_bytes,
            on_lane_frame=self._on_parallel_lane_frame,
            on_lane_open=self._parallel_lane_open_with_audio,
            on_lane_close=self._parallel_lane_close,
            on_level=self._on_level,
            on_error=self._on_capture_error,
            should_pause=should_pause,
            on_tick=self._on_parallel_capture_tick,
        )
        if self._parallel_mic_enabled:
            mic_id = self._companion_mic_id or self._default_mic_id_locked()
            if not mic_id:
                raise RuntimeError("已开启并行模式的「同时录入我自己的麦克风」，但未找到可用本机麦克风")
            mic_cap = audio.SoundcardCapture(
                mic_id,
                on_frame=lambda pcm: self._on_parallel_lane_frame(PARALLEL_LOCAL_MIC_KEY, pcm),
                on_level=None,
                on_error=self._on_capture_error,
                should_pause=should_pause,
            )
            cap.attach_mic(mic_cap)
        return cap

    def _make_capture_locked(self, source_id: str, speed: float):
        should_pause = lambda: self._status == "paused"  # noqa: E731
        if source_id == PARALLEL_SOURCE_ID:
            return self._make_parallel_capture(should_pause)
        if self._companion_mic_active_locked(source_id):
            mic_id = self._companion_mic_id or self._default_mic_id_locked()
            if not mic_id:
                raise RuntimeError("已开启「同时混入我的麦克风」，但未找到可用的本机麦克风")
            dual = audio.DualMixCapture(
                self._on_frame, self._on_level, self._on_capture_error, should_pause
            )
            cap_a = self._build_single_capture(source_id, dual.push_a, None, speed, should_pause)
            cap_b = audio.SoundcardCapture(
                mic_id, dual.push_b, None, dual.report_error, should_pause
            )
            dual.attach(cap_a, cap_b)
            return dual
        return self._build_single_capture(source_id, self._on_frame, self._on_level, speed, should_pause)

    def _build_single_capture(self, source_id: str, on_frame, on_level, speed: float, should_pause):
        if source_id == config.DEMO_LEGACY_ID:
            source_id = "demo:trpg"
        if source_id.startswith("demo:"):
            wav = next((Path(d["path"]) for d in config.DEMO_DEVICES if d["id"] == source_id and Path(d["path"]).is_file()), None)
            if wav is None:
                raise RuntimeError("内置示例音频文件不存在")
            return audio.DemoPlayback(
                wav, on_frame=on_frame, on_level=on_level,
                on_error=self._on_capture_error, on_finished=self._on_demo_finished,
                should_pause=should_pause, speed=speed,
            )
        if source_id.startswith("oopz:"):
            if self.oopz is None:
                raise RuntimeError("Oopz 监听桥未初始化")
            return self.oopz.capture_for(source_id, on_frame, on_level, self._on_capture_error, should_pause)
        return audio.SoundcardCapture(source_id, on_frame, on_level, self._on_capture_error, should_pause)

    def pause(self) -> None:
        with self._lock:
            if self._status != "recording":
                return
            if self._run_started_at is not None:
                self._acc_seconds += max(0.0, time.monotonic() - self._run_started_at)
                self._run_started_at = None
            self._status = "paused"
            self._level = 0.0
            self._partial = ""
            self._save_locked()
        self._set_audio_paused(True)
        self._emit({"type": "level", "level": 0.0})
        self._emit_status()
        self._emit({"type": "partial", "text": "", "t0": 0.0})

    def resume(self) -> None:
        self._set_audio_paused(False)
        with self._lock:
            if self._status != "paused":
                return
            self._run_started_at = time.monotonic()
            self._status = "recording"
            self._last_sound_at = time.monotonic()
            self._silence_warn = False
            self._save_locked()
            need_audio_open = self._save_audio_enabled and self._audio_rec is None
            audio_offset = self._acc_seconds
        if need_audio_open:
            self._open_audio_recorder(audio_offset)
        self._emit_status()

    def stop(self) -> None:
        with self._lock:
            if self._status not in ("starting", "recording", "paused"):
                return
            if self._run_started_at is not None and self._status == "recording":
                self._acc_seconds += max(0.0, time.monotonic() - self._run_started_at)
            self._run_started_at = None
            self._status = "stopping"
            self._stopping_since = time.monotonic()
            cap = self._capture
            self._capture = None
            self._level = 0.0
            self._silence_warn = False
        if cap is not None:
            cap.stop()
        self._close_audio_recorder()
        self._emit({"type": "level", "level": 0.0})
        self._emit_status()
        # 交给 ASR worker 冲刷最后一句后触发 ended -> idle
        self._asr.stop(finalize=True)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._watch_stop.set()
        self._vp_live_stop.set()
        try:
            with self._lock:
                cap = self._capture
                self._capture = None
            if cap is not None:
                cap.stop()
            self._asr.stop(finalize=False)
            if self._asr_parallel is not None and self._asr_parallel is not self._asr:
                self._asr_parallel.stop(finalize=False)
            time.sleep(0.05)
            self._asr.close()
            if self._asr_parallel is not None and self._asr_parallel is not self._asr:
                self._asr_parallel.close()
        finally:
            self._close_audio_recorder()
            with self._lock:
                if self._file_path is not None:
                    if self._status in ("recording", "paused", "stopping"):
                        if self._run_started_at is not None:
                            self._acc_seconds += max(0.0, time.monotonic() - self._run_started_at)
                        self._run_started_at = None
                    self._status = "idle"
                    self._partial = ""
                try:
                    self._save_locked()
                except Exception:
                    pass
            try:
                self.vp.close()
            except Exception:
                pass
            if self.oopz is not None:
                try:
                    self.oopz.stop()
                except Exception:
                    pass

    # ------------------------------------------------------------------ 回调
    def _parallel_lane_open(self, key: str, name: str) -> None:
        with self._lock:
            if self._status != "recording" or self._source_id != PARALLEL_SOURCE_ID or self._asr_parallel is None:
                return
            clock = self._duration_locked()
            eng = self._asr_parallel
        eng.add_lane(key, name, clock_offset=clock)

    def _parallel_lane_close(self, key: str) -> None:
        with self._lock:
            eng = self._asr_parallel
        if eng is not None:
            eng.remove_lane(key)

    def _on_parallel_lane_frame(self, key: str, pcm: bytes) -> None:
        need_silence_emit = False
        with self._lock:
            if self._status != "recording":
                return
            _, rms, peak = audio.pcm_level_and_energy(pcm)
            if audio.is_audible(rms, peak):
                self._last_sound_at = time.monotonic()
                if self._silence_warn:
                    self._silence_warn = False
                    need_silence_emit = True
            eng = self._asr
        if need_silence_emit:
            self._emit({"type": "silence", "warn": False})
            self._emit_status()
        if key == PARALLEL_LOCAL_MIC_KEY:
            with self._audio_lock:
                rec = self._audio_rec
            if rec is not None:
                try:
                    rec.push_lane_pcm(key, pcm, self._parallel_mic_name or self._current_speaker)
                except Exception as exc:
                    self._audio_write_error(exc)
        if hasattr(eng, "feed_lane"):
            eng.feed_lane(key, pcm)

    def _on_frame(self, pcm: str | bytes) -> None:
        data = bytes(pcm)
        with self._lock:
            if self._status != "recording":
                return
            _, rms, peak = audio.pcm_level_and_energy(data)
            if audio.is_audible(rms, peak):
                self._last_sound_at = time.monotonic()
                if self._silence_warn:
                    self._silence_warn = False
                    need_silence_emit = True
                else:
                    need_silence_emit = False
            else:
                need_silence_emit = False
        if need_silence_emit:
            self._emit({"type": "silence", "warn": False})
            self._emit_status()
        with self._audio_lock:
            rec = self._audio_rec
        if rec is not None:
            try:
                rec.push(data)
            except Exception as exc:
                self._audio_write_error(exc)
        self._asr.feed(data)

    def _on_level(self, level: float) -> None:
        with self._lock:
            if self._status != "recording":
                return
            self._level = level
        self._emit({"type": "level", "level": round(level, 3)})

    def _on_capture_error(self, message: str) -> None:
        with self._lock:
            if self._status not in ACTIVE_STATUS:
                return
            was_active = self._status in ("recording", "paused")
            if self._run_started_at is not None and self._status == "recording":
                self._acc_seconds += max(0.0, time.monotonic() - self._run_started_at)
            self._run_started_at = None
            self._status = "idle" if was_active else self._status
            if self._status == "idle":
                self._stopping_since = None
            self._error = message
            cap = self._capture
            self._capture = None
            self._level = 0.0
            self._partial = ""
            self._save_locked()
        if cap is not None:
            cap.stop()
        self._close_audio_recorder()
        if was_active:
            self._asr.stop(finalize=False)
        self._emit({"type": "error", "message": f"录音中断：{message}"})
        self._emit({"type": "partial", "text": "", "t0": 0.0})
        self._emit_status()
        self._emit_sessions()

    def _on_demo_finished(self) -> None:
        try:
            self.stop()
        except Exception:
            pass

    def _flush_sessions_now(self) -> None:
        try:
            summaries = list_sessions(self.sessions_dir)
        except Exception:
            return
        self._emit({"type": "sessions", "sessions": summaries})

    def _watchdog_loop(self) -> None:
        while not self._watch_stop.wait(0.25):
            emit_silence = False
            force_idle = False
            flush_sessions = False
            timeout_msg = ""
            with self._lock:
                now = time.monotonic()
                if self._status == "recording":
                    elapsed = now - self._last_sound_at
                    if elapsed >= config.SILENCE_TIMEOUT_SECONDS and not self._silence_warn:
                        self._silence_warn = True
                        emit_silence = True
                else:
                    if self._silence_warn:
                        self._silence_warn = False
                        emit_silence = True
                # stopping 超时兜底：任何异常导致 ended 丢失时都不会永久软锁
                if self._status == "stopping" and self._stopping_since is not None and now - self._stopping_since > 5.0:
                    self._status = "idle"
                    self._stopping_since = None
                    self._partial = ""
                    self._partial_t0 = 0.0
                    timeout_msg = "识别收尾超时，已自动恢复可操作状态（已落盘段落不受影响）"
                    self._error = timeout_msg
                    self._save_locked()
                    force_idle = True
                if self._sessions_dirty and now - self._sessions_last_emit >= 0.35:
                    self._sessions_dirty = False
                    self._sessions_last_emit = now
                    flush_sessions = True
            if force_idle:
                self._close_audio_recorder()
                try:
                    self._asr.stop(finalize=False)
                except Exception:
                    pass
                self._emit({"type": "partial", "text": "", "t0": 0.0})
                self._emit({"type": "error", "message": timeout_msg})
                self._emit_status()
                flush_sessions = True
            if emit_silence:
                with self._lock:
                    warn = self._silence_warn
                self._emit({"type": "silence", "warn": warn, "message": self._silence_message() if warn else ""})
                self._emit_status()
            if flush_sessions:
                self._flush_sessions_now()

    def _silence_message(self) -> str:
        return "几乎听不到声音（已持续约 8 秒以上无有效声音）：请检查麦克风是否被静音、输入源是否选对，或系统声音/语音房音量是否未播放。"

    def _on_asr_event(self, ev: dict, engine: str | None = None) -> None:
        if engine is not None and engine != self._active_asr_engine:
            return
        kind = ev.get("type")
        ev_run = ev.get("run")
        if kind == "partial":
            text = ev.get("text") or ""
            with self._lock:
                if ev_run is not None and self._asr_run is not None and ev_run != self._asr_run:
                    return
                if self._status not in ("recording", "paused", "stopping"):
                    return
                spk = ev.get("speaker") or self._speaker_override_source or self._current_speaker
                if text == self._partial and spk == self._partial_spk:
                    return
                self._partial = text
                self._partial_spk = spk
                self._partial_t0 = float(ev.get("t0") or 0.0)
                payload = {"type": "partial", "text": text, "t0": round(self._partial_t0, 2), "speaker": spk}
            self._emit(payload)

        elif kind == "final":
            text = (ev.get("text") or "").strip()
            if not text:
                return
            pcm_bytes = ev.get("pcm") or b""
            with self._lock:
                if ev_run is not None and self._asr_run is not None and ev_run != self._asr_run:
                    return
                if self._status not in ("recording", "paused", "stopping"):
                    return
                fixed_spk = str(ev.get("speaker") or "")
                seg = {
                    "id": self._next_id,
                    "t0": round(float(ev.get("t0") or 0.0), 2),
                    "t1": round(max(float(ev.get("t0") or 0.0), float(ev.get("t1") or 0.0)), 2),
                    "text": text,
                    "speaker": fixed_spk or self._speaker_override_source or self._current_speaker,
                    "lane_key": str(ev.get("lane_key") or ""),
                    "tags": tags.tag_text(text) if self._tags_enabled else [],
                    "proofread": False,
                    "manual_speaker": False,
                    "source_fixed_speaker": bool(fixed_spk) or bool(self._speaker_override_source),
                    "vp_name": None,
                    "vp_score": None,
                    "emb": None,
                }
                if seg["speaker"] and seg["speaker"] not in self._speakers:
                    self._speakers.append(seg["speaker"])
                self._next_id += 1
                pos = bisect.bisect_right([float(x.get("t0") or 0.0) for x in self._segments], seg["t0"])
                self._segments.insert(pos, seg)
                if not fixed_spk or fixed_spk == self._partial_spk:
                    self._partial = ""
                    self._partial_spk = ""
                self._partial_t0 = 0.0
                # 落定即写盘：崩溃最多丢最后一句
                self._save_locked()
                pub = self._public_segment(seg)
                seg_id = seg["id"]
                gen = self._session_gen
            self._emit({"type": "segment", "segment": pub})
            self._emit_sessions()
            if pcm_bytes:
                self.vp.submit_embedding(("seg", gen, seg_id, id(self)), pcm_bytes,
                                         lambda _key, emb, sid=seg_id, g=gen: self._on_seg_embedding(sid, emb, gen=g))

        elif kind == "ended":
            with self._lock:
                if ev_run is not None and self._asr_run is not None and ev_run != self._asr_run:
                    return
                if self._status == "stopping":
                    self._status = "idle"
                    self._stopping_since = None
                    self._partial = ""
                    self._partial_t0 = 0.0
                    self._save_locked()
                    changed = True
                else:
                    changed = False
            if changed:
                self._close_audio_recorder()
                self._emit({"type": "partial", "text": "", "t0": 0.0})
                self._emit_status()
                self._emit_sessions()

        elif kind == "error":
            msg = str(ev.get("message") or "识别引擎出错")
            with self._lock:
                self._error = msg
                fatal = ev.get("stage") in ("start", "stop") and self._status in ("recording", "stopping")
            if fatal:
                self._on_capture_error(msg)
            else:
                self._emit({"type": "asr_error", "message": msg})

    def _on_seg_embedding(self, seg_id: int, emb: list[float] | None, gen: int | None = None) -> None:
        """后台声纹线程回调：不阻塞 ASR 解码；带会话代次校验，迟到旧会话结果直接丢弃。"""
        changed = False
        with self._lock:
            if gen is not None and gen != self._session_gen:
                return
            seg = next((s for s in self._segments if s["id"] == seg_id), None)
            if seg is None or emb is None:
                return
            seg["emb"] = emb
            m = self.vp.match(emb)
            seg["vp_name"] = m[0] if m else None
            seg["vp_score"] = m[1] if m else None
            if (
                m and self.vp.auto_enabled()
                and not seg.get("manual_speaker")
                and not seg.get("source_fixed_speaker")
            ):
                if seg["speaker"] != m[0]:
                    seg["speaker"] = m[0]
                    if m[0] not in self._speakers:
                        self._speakers.append(m[0])
                    changed = True
            # 把向量写入内存，这里也及时保存落盘，防崩溃丢声纹嵌入
            self._save_locked()
            pub = self._public_segment(seg)
        self._emit({"type": "segment_update", "segment": pub, "voiceprints": self.vp.status()})

    # ------------------------------------------------------------------ 标题 / 发言人 / 标签
    def set_title(self, title: str) -> None:
        with self._lock:
            self._title = str(title or "").strip()[:120]
            self._save_locked()
        self._emit_meta()
        self._emit_sessions()

    def set_current_speaker(self, name: str) -> None:
        name = (name or "").strip()[:24]
        if not name:
            raise RuntimeError("发言人名字不能为空")
        with self._lock:
            if name not in self._speakers:
                self._speakers.append(name)
            self._current_speaker = name
            self._save_locked()
        self._emit_meta()

    def add_speaker(self, name: str) -> None:
        name = (name or "").strip()[:24]
        if not name:
            raise RuntimeError("发言人名字不能为空")
        self.set_current_speaker(name)

    def remove_speaker(self, name: str) -> None:
        name = (name or "").strip()
        with self._lock:
            self._speakers = [x for x in self._speakers if x != name]
            if self._current_speaker == name:
                self._current_speaker = self._speakers[0] if self._speakers else ""
            self._save_locked()
        self._emit_meta()

    def set_tags_enabled(self, on: bool) -> None:
        with self._lock:
            self._tags_enabled = bool(on)
            # 打开后恢复全部段落的标签；关闭时新段落不再写入新标签
            if self._tags_enabled:
                for seg in self._segments:
                    seg["tags"] = tags.tag_text(seg["text"])
            self._save_locked()
            self._save_prefs_locked()
            segs = self._public_segments_locked()
        self._emit({"type": "all_segments", "segments": segs, "tags_enabled": self._tags_enabled})
        self._emit_sessions()

    def update_segment(self, seg_id: int, *, text: str | None = None, speaker: str | None = None,
                      proofread: bool | None = None) -> dict:
        with self._lock:
            seg = next((s for s in self._segments if s["id"] == int(seg_id)), None)
            if seg is None:
                raise RuntimeError("找不到要修改的段落")
            if text is not None:
                seg["text"] = text.replace("\r\n", "\n").strip()
                seg["tags"] = tags.tag_text(seg["text"]) if self._tags_enabled else []
                seg["proofread"] = True   # 编辑文字即标记已人工校对
            if speaker is not None:
                sp = speaker.strip()[:24]
                if not sp:
                    raise RuntimeError("发言人不能为空")
                if sp not in self._speakers:
                    self._speakers.append(sp)
                seg["speaker"] = sp
                seg["manual_speaker"] = True  # 人工改派优先于声纹猜测
            if proofread is not None:
                seg["proofread"] = bool(proofread)
            self._save_locked()
            pub = self._public_segment(seg)
            spks = list(self._speakers)
            tags_on = self._tags_enabled
        self._emit({"type": "segment_update", "segment": pub, "speakers": spks, "tags_enabled": tags_on})
        self._emit_segments_meta()
        self._emit_sessions()
        return seg

    def _emit_segments_meta(self) -> None:
        with self._lock:
            payload = {
                "type": "segments_meta",
                "segments": self._public_segments_locked(),
                "speakers": list(self._speakers),
            }
        self._emit(payload)

    def delete_segment(self, seg_id: int) -> None:
        with self._lock:
            before = len(self._segments)
            self._segments = [s for s in self._segments if s["id"] != int(seg_id)]
            if len(self._segments) != before:
                self._save_locked()
        self._emit({"type": "segment_deleted", "id": int(seg_id)})
        self._emit_sessions()


    # ------------------------------------------------------------------ 声纹操作
    def _apply_voiceprints_to_existing(self) -> None:
        changed = False
        with self._lock:
            for seg in self._segments:
                emb = seg.get("emb")
                if not emb:
                    continue
                m = self.vp.match(emb)
                new_name, new_score = (m[0], m[1]) if m else (None, None)
                if seg.get("vp_name") != new_name or seg.get("vp_score") != new_score:
                    changed = True
                seg["vp_name"] = new_name
                seg["vp_score"] = new_score
                if m and self.vp.auto_enabled() and not seg.get("manual_speaker") and not seg.get("source_fixed_speaker"):
                    if seg["speaker"] != m[0]:
                        seg["speaker"] = m[0]
                        if m[0] not in self._speakers:
                            self._speakers.append(m[0])
                        changed = True
            if changed:
                self._save_locked()
        self._emit({
            "type": "voiceprint_applied",
            "segments": self._public_segments_snapshot(),
            "voiceprints": self.vp.status(),
            "speakers": list(self._speakers_snapshot()),
        })
        self._emit_session_summaries()

    def _public_segments_snapshot(self) -> list[dict]:
        with self._lock:
            return self._public_segments_locked()

    def _speakers_snapshot(self) -> list[str]:
        with self._lock:
            return list(self._speakers)

    def _emit_session_summaries(self) -> None:
        self._emit_sessions()

    def vp_enroll(self, seg_id: int, name: str) -> dict:
        with self._lock:
            seg = next((x for x in self._segments if x["id"] == int(seg_id)), None)
            emb = seg.get("emb") if seg is not None else None
        if emb is None:
            raise RuntimeError("这段暂无可用的声纹特征（可能不足 1 秒或声纹模型未就绪）")
        info = self.vp.enroll(name, emb)
        with self._lock:
            for x in self._segments:
                if x["id"] == int(seg_id):
                    x["speaker"] = info["name"]
                    x["vp_name"] = info["name"]
                    if info["name"] not in self._speakers:
                        self._speakers.append(info["name"])
            self._save_locked()
        self._apply_voiceprints_to_existing()
        self._emit({
            "type": "vp_enrolled",
            "enrolled": info,
            "voiceprints": self.vp.status(),
        })
        return info

    def _save_and_broadcast(self) -> None:
        with self._lock:
            self._save_locked()
        self._emit_session_summaries()

    # ---------------------------------------------------------------- 现场录入声纹（不依赖已录段落）
    def vp_live_status(self) -> dict | None:
        with self._lock:
            return dict(self._vp_live) if self._vp_live else None

    def start_live_enroll(self, name: str, device_id: str, seconds: float = 6.0) -> dict | None:
        name = (name or "").strip()[:24]
        device_id = (device_id or "").strip()
        seconds = max(2.0, min(20.0, float(seconds or 6.0)))
        if not name:
            raise RuntimeError("请先填写声纹名字（例如：我 / 阿杰）")
        if not device_id:
            raise RuntimeError("请选择现场录声纹的声音来源（麦克风或某位 Oopz 成员）")
        if device_id == "oopz:mix":
            raise RuntimeError("全员混音里有多个人，不能用来录单人声纹；请选某位 Oopz 成员的独立来源或本机麦克风")
        if not self.vp.model_available:
            raise RuntimeError("声纹模型未安装或未通过校验，请先下载声纹模型（约 27 MB）再录声纹")

        with self._lock:
            if self._status in ACTIVE_STATUS:
                raise RuntimeError("正在录音中，不能同时占用采集队列录声纹；请直接点已有段落右侧声纹图标注册，或停止后再录")
            if self._vp_live is not None:
                raise RuntimeError("已有一段声纹正在录入，请等它完成或先取消")
            if device_id.startswith("oopz:"):
                if self.oopz is None or not self.oopz.snapshot().get("running"):
                    raise RuntimeError("Oopz 监听尚未连接，请先连接 Oopz 监听再采集该成员声纹")
            else:
                found = next(
                    (d for d in self._compute_devices() if d["id"] == device_id and d.get("kind") in ("mic", "loopback")),
                    None,
                )
                if found is None:
                    raise RuntimeError("找不到所选的本机录音来源（麦克风/内录），请刷新设备后再试")

            self._vp_live_stop = threading.Event()
            stop_evt = self._vp_live_stop
            self._vp_live = {
                "name": name,
                "device_id": device_id,
                "seconds": round(seconds, 2),
                "elapsed": 0.0,
            }
            snap = dict(self._vp_live)

        th = threading.Thread(
            target=self._live_enroll_worker, args=(name, device_id, seconds, stop_evt),
            name="tablelog-vp-live", daemon=True,
        )
        th.start()
        self._emit({"type": "vp_live_enroll", "job": snap})
        return snap

    def cancel_live_enroll(self) -> bool:
        with self._lock:
            active = self._vp_live is not None
            self._vp_live_stop.set()
        return active

    def _live_enroll_worker(self, name: str, device_id: str, seconds: float, stop_evt: threading.Event) -> None:
        buf = bytearray()
        b_lock = threading.Lock()
        errs: list[str] = []
        cap = None
        try:
            def on_frame(pcm: bytes) -> None:
                with b_lock:
                    buf.extend(pcm)

            def on_err(msg: str) -> None:
                errs.append(str(msg))

            if device_id.startswith("oopz:"):
                if self.oopz is None:
                    raise RuntimeError("Oopz 监听桥未初始化")
                cap = self.oopz.capture_for(device_id, on_frame, None, on_err, lambda: False)
            else:
                cap = audio.SoundcardCapture(device_id, on_frame, None, on_err, lambda: False)
            cap.start()

            t0 = time.monotonic()
            last_emit = 0.0
            while not stop_evt.is_set() and not self._closed:
                el = time.monotonic() - t0
                if el >= seconds:
                    break
                with self._lock:
                    if self._vp_live is not None:
                        self._vp_live["elapsed"] = round(min(el, seconds), 2)
                if el - last_emit >= 0.4:
                    last_emit = el
                    self._emit({"type": "vp_live_enroll", "job": self.vp_live_status()})
                stop_evt.wait(0.15)
        except Exception as exc:
            errs.append(str(exc))
        finally:
            if cap is not None:
                try:
                    cap.stop()
                    if hasattr(cap, "join"):
                        cap.join(timeout=2.0)
                except Exception:
                    pass

        try:
            with self._lock:
                self._vp_live = None
            if stop_evt.is_set() or self._closed:
                self._emit({"type": "vp_live_enroll", "job": None, "cancelled": True})
                return
            if errs:
                raise RuntimeError("采集失败：" + errs[0])
            data = bytes(buf)
            voiced_frames = 0
            total_frames = max(1, len(data) // config.FRAME_BYTES)
            for i in range(0, total_frames * config.FRAME_BYTES, config.FRAME_BYTES):
                _, rms, peak = audio.pcm_level_and_energy(data[i:i + config.FRAME_BYTES])
                if audio.is_audible(rms, peak):
                    voiced_frames += 1
            voiced_sec = voiced_frames * (config.FRAME_MS / 1000.0)
            if voiced_sec < 1.2:
                raise RuntimeError(
                    f"这 {seconds:.0f} 秒里有效人声只有约 {voiced_sec:.1f} 秒（需 ≥1.2 秒）。"
                    "请确认对方正在说话/麦克风音量正常后再试。"
                )
            emb = self.vp.compute_pcm(data)
            if not emb:
                raise RuntimeError("未能提取到这段声音的声纹特征，请换一段更清晰的说话声重试")
            info = self.vp.enroll(name, emb)
            with self._lock:
                if info["name"] not in self._speakers:
                    self._speakers.append(info["name"])
                    self._save_locked()
                spks = list(self._speakers)
            self._emit({"type": "meta", "title": self._title, "speakers": spks,
                        "current_speaker": self._current_speaker, "tags_enabled": self._tags_enabled})
            self._emit({
                "type": "vp_live_enroll", "job": None, "result": info,
                "voiceprints": self.vp.status(),
            })
        except Exception as exc:
            self._emit({
                "type": "vp_live_enroll", "job": None, "error": str(exc), "cancelled": False,
                "voiceprints": self.vp.status(),
            })

    def vp_forget(self, name: str) -> None:
        if not self.vp.forget(name):
            raise RuntimeError("没有找到这个声纹")
        with self._lock:
            for seg in self._segments:
                if seg.get("vp_name") == name:
                    seg["vp_name"] = None
                    seg["vp_score"] = None
            self._save_locked()  # 无条件落盘，避免下次刷新残留旧徽标
        self._apply_voiceprints_to_existing()

    def vp_set_auto(self, on: bool) -> None:
        self.vp.set_auto(bool(on))
        self._apply_voiceprints_to_existing()

    def vp_set_threshold(self, value: float) -> None:
        self.vp.set_threshold(value)
        self._apply_voiceprints_to_existing()

    # ------------------------------------------------------------------ 历史 / 新建 / 载入
    def _check_idle(self) -> None:
        if self._status in ACTIVE_STATUS:
            raise RuntimeError("正在录音中，请先停止再继续该操作")

    def load_session(self, file_name: str) -> None:
        with self._lock:
            self._check_idle()
            # 预先解析当前保留声音来源的显示名（避免在持锁时做声卡枚举，锁外先算好）
            cur_source_id = self._source_id
        kept_source_name, kept_fixed_speaker = self._find_source_name(cur_source_id) if cur_source_id else ("", "")
        with self._lock:
            self._check_idle()
            path = archive.safe_session_path(file_name, self.sessions_dir)
            if not path.is_file():
                raise RuntimeError("找不到该历史记录文件")
            doc = json.loads(path.read_text(encoding="utf-8"))
            self._file_path = path
            self._title = str(doc.get("title") or "")
            self._date = str(doc.get("date") or self._date)
            self._created_at = str(doc.get("created_at") or self._created_at)
            segs = []
            max_id = 0
            seen_ids: set[int] = set()
            for raw in doc.get("segments") or []:
                if not isinstance(raw, dict):
                    continue
                try:
                    sid = int(raw.get("id") or 0)
                except (TypeError, ValueError):
                    sid = 0
                if sid <= 0 or sid in seen_ids:
                    sid = max_id + 1
                seen_ids.add(sid)
                max_id = max(max_id, sid)
                try:
                    vp_score = float(raw["vp_score"]) if raw.get("vp_score") is not None else None
                except (TypeError, ValueError):
                    vp_score = None
                segs.append({
                    "id": sid,
                    "t0": float(raw.get("t0") or 0),
                    "t1": float(raw.get("t1") or 0),
                    "text": str(raw.get("text") or ""),
                    "speaker": str(raw.get("speaker") or "未标注"),
                    "lane_key": str(raw.get("lane_key") or ""),
                    "tags": list(raw.get("tags") or []),
                    "proofread": bool(raw.get("proofread") or raw.get("edited")),
                    "manual_speaker": bool(raw.get("manual_speaker")),
                    "source_fixed_speaker": bool(raw.get("source_fixed_speaker")),
                    "vp_name": str(raw["vp_name"]) if raw.get("vp_name") is not None else None,
                    "vp_score": vp_score,
                    "emb": raw.get("emb") if isinstance(raw.get("emb"), list) else None,
                })
            self._segments = segs
            self._next_id = max_id + 1
            spks = list(doc.get("speakers") or DEFAULT_SPEAKERS)
            for s in segs:
                if s["speaker"] and s["speaker"] not in spks:
                    spks.append(s["speaker"])
            self._speakers = spks or list(DEFAULT_SPEAKERS)
            cs = str(doc.get("current_speaker") or (self._speakers[0] if self._speakers else "主持人"))
            self._current_speaker = cs
            self._acc_seconds = float(doc.get("duration_seconds") or max((s["t1"] for s in segs), default=0.0))
            self._run_started_at = None
            self._partial = ""
            self._partial_t0 = 0.0
            self._error = ""
            self._status = "idle"
            self._stopping_since = None
            self._session_gen += 1  # 载入历史后旧会话的后台声纹结果一律作废
            # 保留当前声音来源偏好（与 new_session 一致），仅当来源已下线无法确认固定发言人时清掉归属覆盖
            self._source_name = kept_source_name if cur_source_id else ""
            self._speaker_override_source = kept_fixed_speaker if (cur_source_id and self._source_id == cur_source_id) else ""
            self._silence_warn = False
        self.vp.cancel_pending()
        # 只更新内存状态，直到下一次编辑才写原路径；立即作废缓存防止刚改过的文件读到旧摘要
        self._emit_full_snapshot()

    def new_session(self) -> None:
        with self._lock:
            self._check_busy_noop()
            self._save_locked()  # 保险：旧文件已在此前每次编辑时落盘，这里再确保一次
            self._file_path = None
            self._title = ""
            self._date = datetime.now().strftime("%Y-%m-%d")
            self._created_at = datetime.now().isoformat(timespec="seconds")
            self._segments = []
            self._next_id = 1
            self._session_gen += 1  # 作废此前所有尚未返回的声纹后台回调
            self._acc_seconds = 0.0
            self._run_started_at = None
            self._stopping_since = None
            self._partial = ""
            self._partial_t0 = 0.0
            self._error = ""
            self._status = "idle"
            self._level = 0.0
            self._silence_warn = False
            self._speaker_override_source = ""
        self.vp.cancel_pending()
        self._emit_full_snapshot()

    def _check_busy_noop(self) -> None:
        self._check_idle()

    def _emit_full_snapshot(self) -> None:
        self._emit({"type": "snapshot_full", "state": self.snapshot()})
        self._emit_session_summaries()

    def export_doc(self, file_name: str | None = None) -> dict:
        if file_name:
            safe = archive.safe_session_path(file_name, self.sessions_dir)
            doc = json.loads(safe.read_text(encoding="utf-8"))
            doc["tags_enabled"] = self._tags_enabled
            return doc
        with self._lock:
            return self._doc_locked()


def list_sessions(sessions_dir: Path | str, limit: int | None = None) -> list[dict]:
    """历史 Log 卡片摘要：标题、时长、段数、首句预览与完整统计。

    按 (mtime_ns, size) 缓存未修改文件的摘要：历史再长也不会每次落段重复解析全部旧 JSON。
    """
    root_dir = Path(sessions_dir)
    out: list[dict] = []
    files = archive.list_session_files(root_dir)
    for p in files:
        if limit is not None and len(out) >= limit:
            break
        try:
            st_fs = p.stat()
            mtime_ns, fsize = st_fs.st_mtime_ns, st_fs.st_size
        except OSError:
            continue  # 文件在扫描间隙被外部移走/删除：跳过即可
        key = str(p.resolve())
        with _SUMMARY_CACHE_LOCK:
            hit = _SUMMARY_CACHE.get(key)
        if hit is not None and hit[0] == mtime_ns and hit[1] == fsize:
            cached = dict(hit[2])
            cached["audio"] = recorder.list_audio_for_session(root_dir, p.name)
            out.append(cached)
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue
        except Exception:
            continue
        segs = doc.get("segments") or []
        st = exporter.compute_stats(doc)
        preview = ""
        for s in segs:
            t = re.sub(r"\s+", " ", str(s.get("text") or "")).strip()
            if t:
                preview = t[:100]
                break
        updated = datetime.fromtimestamp(mtime_ns / 1e9).strftime("%Y-%m-%d %H:%M")
        item = {
            "file": p.name,
            "title": str(doc.get("title") or "").strip() or f"未命名跑团记录 {doc.get('date') or ''}".strip(),
            "date": str(doc.get("date") or ""),
            "updated_at": updated,
            "duration_seconds": round(float(st["duration_seconds"]), 2),
            "segments": st["segments"],
            "chars": st["chars"],
            "dice": st["dice"],
            "san": st["san"],
            "proofread_count": st["edited"],
            "preview": preview or "（暂无内容）",
        }
        with _SUMMARY_CACHE_LOCK:
            if len(_SUMMARY_CACHE) > 2048:
                _SUMMARY_CACHE.clear()
            _SUMMARY_CACHE[key] = (mtime_ns, fsize, dict(item))
        item["audio"] = recorder.list_audio_for_session(root_dir, p.name)
        out.append(item)
    return out
