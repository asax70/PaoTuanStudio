"""声纹注册、自动归属与持久化（CAM++ 说话人嵌入）。

设计要点：
- 模型缺失/加载失败时，available=False 并给出中文说明，绝不抛异常拖垮转写主流程；
- 嵌入提取放到独立后台线程执行，绝不占用 ASR 解码线程，避免声纹推理引起转写掉帧；
- 只把 192 维数值向量存入 voiceprints.json 和存档 JSON 的 emb 字段——不是音频、无法回放，
  只用于余弦相似度比对，因此可以支持「载入历史存档后依然能拿任意段落注册声纹」；
- 声纹库、自动开关、阈值持久化在 voiceprints.json（原子写入），重启不丢。
"""

from __future__ import annotations

import queue
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

import numpy as np
import sherpa_onnx

from . import config, models
from .archive import atomic_write_json


def cosine(a, b) -> float:
    x = np.asarray(a, dtype=np.float32)
    y = np.asarray(b, dtype=np.float32)
    denom = float(np.linalg.norm(x) * np.linalg.norm(y))
    return float(np.dot(x, y) / denom) if denom > 1e-9 else 0.0


class VoiceprintEngine:
    """声纹模型懒加载封装；测试可注入 model_path 指向不存在路径验证降级。"""

    def __init__(self, store_path: Path | str | None = None,
                 model_dir: Path | str | None = None, model_file: str | None = None) -> None:
        mdir = Path(model_dir or config.MODELS_DIR)
        fname = model_file or config.VP_MODEL_FILENAME
        self.model_path = mdir / fname
        self.store_path = Path(store_path or config.VOICEPRINTS_FILE)
        self._extractor = None
        self._extract_lock = threading.Lock()
        self._load_failed = False
        self._failed_signature: tuple[int, int] | None = None
        self._load_error = ""
        self._use_manifest = (fname == config.VP_MODEL_FILENAME)

        self._lock = threading.RLock()
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict = {
            "speakers": {},      # name -> {embedding: [...], samples: n, updated: str}
            "auto_enabled": True,
            "threshold": config.VP_DEFAULT_THRESHOLD,
        }
        self._load()

        # 后台嵌入计算队列（元素为 (job_id, pcm16le)，None 表示结束）
        self._jobs: queue.Queue = queue.Queue(maxsize=64)
        self._callbacks: dict[int, Callable] = {}
        self._cb_lock = threading.Lock()
        self._worker_thread: threading.Thread | None = None

    # ---------------- 持久化 ----------------
    def _load(self) -> None:
        try:
            import json
            if self.store_path.is_file():
                doc = json.loads(self.store_path.read_text(encoding="utf-8"))
                speakers = {}
                for k, v in (doc.get("speakers") or {}).items():
                    emb = v.get("embedding") or []
                    if emb:
                        speakers[str(k)] = {
                            "embedding": [float(x) for x in emb],
                            "samples": max(1, int(v.get("samples") or 1)),
                            "updated": str(v.get("updated") or ""),
                        }
                self._data["speakers"] = speakers
                self._data["auto_enabled"] = bool(doc.get("auto", doc.get("auto_enabled", True)))
                th = float(doc.get("threshold") or config.VP_DEFAULT_THRESHOLD)
                self._data["threshold"] = max(0.15, min(0.95, th))
        except Exception as exc:
            self._load_error = f"声纹库读取失败：{exc}"

    def _save_locked(self) -> None:
        doc = {
            "version": 1,
            "auto": self._data["auto_enabled"],
            "threshold": self._data["threshold"],
            "speakers": self._data["speakers"],
        }
        atomic_write_json(self.store_path, doc)

    # ---------------- 状态 ----------------
    @property
    def model_available(self) -> bool:
        try:
            if not self.model_path.is_file():
                return False
            if self._use_manifest:
                vname, vsize, vsha, _ = config.VP_MODEL
                return models.file_ok(self.model_path, vsize, vsha)
            return self.model_path.stat().st_size > 1_000_000
        except OSError:
            return False

    def _model_signature(self) -> tuple[int, int] | None:
        try:
            st = self.model_path.stat()
            return st.st_size, st.st_mtime_ns
        except OSError:
            return None

    def reset_failure(self) -> None:
        """清除加载失败缓存（例如刚下载完成声纹模型后），允许下次提取时重新加载。"""
        with self._extract_lock:
            self._load_failed = False
            self._failed_signature = None
            self._load_error = ""
            if self._extractor is None:
                self._extractor = None

    def status(self) -> dict:
        with self._lock:
            speakers = [
                {
                    "name": name,
                    "samples": int(v.get("samples") or 1),
                    "updated": v.get("updated") or "",
                }
                for name, v in sorted(self._data["speakers"].items(), key=lambda kv: kv[0])
            ]
            ok = self.model_available and not self._load_failed
            return {
                "available": ok,
                "model_file": self.model_path.name,
                "hint": (
                    "" if ok
                    else (self._load_error or "声纹模型文件缺失或未通过校验，已降级为纯手动发言人标注；下载模型后无需重启即可恢复，其余功能不受影响。")
                ),
                "auto": bool(self._data["auto_enabled"]),
                "threshold": float(self._data["threshold"]),
                "speakers": speakers,
            }

    def set_auto(self, on: bool) -> bool:
        with self._lock:
            self._data["auto_enabled"] = bool(on)
            self._save_locked()
            return self._data["auto_enabled"]

    def auto_enabled(self) -> bool:
        with self._lock:
            return bool(self._data["auto_enabled"])

    def set_threshold(self, value: float) -> float:
        with self._lock:
            v = max(0.15, min(0.95, float(value)))
            self._data["threshold"] = round(v, 2)
            self._save_locked()
            return self._data["threshold"]

    def forget(self, name: str) -> bool:
        name = (name or "").strip()
        with self._lock:
            if name in self._data["speakers"]:
                del self._data["speakers"][name]
                self._save_locked()
                return True
        return False

    # ---------------- 嵌入提取（后台线程） ----------------
    def _get_extractor(self):
        with self._extract_lock:
            if self._extractor is not None:
                return self._extractor
            if not self.model_available:
                # 文件缺失不写死 _load_failed：稍后下载好模型立即可用
                self._load_error = "声纹模型未安装或未通过校验，已降级为纯手动发言人标注；可在面板下载模型，其余功能不受影响。"
                return None
            sig = self._model_signature()
            if self._load_failed and sig != self._failed_signature:
                # 模型文件已被替换/重新下载：自动清除旧失败标记并重试，无需重启进程
                self._load_failed = False
                self._load_error = ""
            if self._load_failed:
                return None
            try:
                cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(self.model_path), num_threads=1, debug=False
                )
                ext = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
                if getattr(ext, "dim", 192) != 192:
                    raise RuntimeError(f"声纹模型维度异常：{getattr(ext, 'dim', None)}")
                self._extractor = ext
                return ext
            except Exception as exc:
                self._load_failed = True
                self._failed_signature = sig
                self._load_error = f"声纹模型加载失败：{exc}"
                return None

    def compute_pcm(self, pcm16le: bytes) -> list[float] | None:
        """从 16kHz PCM16LE 字节计算 192 维嵌入；过短或模型不可用返回 None。"""
        if not pcm16le or not self.model_available:
            return None
        samples = np.frombuffer(pcm16le, dtype="<i2").astype(np.float32) / 32768.0
        if samples.size < config.SAMPLE_RATE * config.VP_MIN_DURATION_SECONDS:
            return None
        try:
            ext = self._get_extractor()
            if ext is None:
                return None
            s = ext.create_stream()
            s.accept_waveform(config.SAMPLE_RATE, samples)
            s.input_finished()
            emb = ext.compute(s)
            if emb is None or len(emb) == 0:
                return None
            vec = np.asarray(emb, dtype=np.float32)
            return [round(float(x), 6) for x in vec]
        except Exception as exc:
            with self._lock:
                self._load_error = f"声纹特征提取失败：{exc}"
            return None

    def _ensure_worker(self) -> None:
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._worker_thread = threading.Thread(target=self._worker_loop, name="tablelog-vp", daemon=True)
            self._worker_thread.start()

    def submit_embedding(self, key, pcm16le: bytes, callback: Callable) -> None:
        """投递一段音频给后台线程算声纹；完成后 callback(key, emb_list_or_None)。"""
        if not pcm16le or not self.model_available:
            return
        self._ensure_worker()
        with self._cb_lock:
            self._callbacks[key] = callback
        try:
            self._jobs.put_nowait((key, pcm16le))
        except queue.Full:
            with self._cb_lock:
                self._callbacks.pop(key, None)

    def _worker_loop(self) -> None:
        while True:
            item = self._jobs.get()
            if item is None:
                break
            key, pcm = item
            with self._cb_lock:
                cb = self._callbacks.pop(key, None)
            if cb is None:
                continue
            try:
                emb = self.compute_pcm(pcm)
            except Exception:
                emb = None
            try:
                cb(key, emb)
            except Exception:
                pass

    def cancel_pending(self) -> None:
        """取消尚未开始计算的排队声纹任务（切换/新建会话时调用，防止旧任务占用后台队列）。"""
        with self._cb_lock:
            self._callbacks.clear()
        while True:
            try:
                self._jobs.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        self.cancel_pending()
        try:
            self._jobs.put_nowait(None)
        except Exception:
            pass

    # ---------------- 注册与匹配 ----------------
    def enroll(self, name: str, embedding) -> dict:
        name = (name or "").strip()[:24]
        if not name:
            raise RuntimeError("声纹名字不能为空")
        emb = np.asarray(embedding, dtype=np.float32)
        if emb.size == 0 or np.linalg.norm(emb) < 1e-6:
            raise RuntimeError("这段语音太短或没有可用声纹（建议选 1 秒以上的清晰人声段落）")
        emb = emb / np.linalg.norm(emb)  # L2 归一化后累加质心更稳
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            entry = self._data["speakers"].get(name)
            if entry:
                n = max(1, int(entry.get("samples") or 1))
                old = np.asarray(entry["embedding"], dtype=np.float32)
                merged = (old * n + emb) / (n + 1)
                merged = merged / np.linalg.norm(merged)
                entry["embedding"] = [round(float(x), 6) for x in merged]
                entry["samples"] = n + 1
                entry["updated"] = now
            else:
                self._data["speakers"][name] = {
                    "embedding": [round(float(x), 6) for x in emb],
                    "samples": 1,
                    "updated": now,
                }
            self._save_locked()
            return {"name": name, "samples": self._data["speakers"][name]["samples"], "updated": now}

    def match(self, embedding) -> tuple[str, float] | None:
        """返回余弦相似度最高且 >= 阈值 的 (名字, 相似度)，否则 None。"""
        if embedding is None:
            return None
        emb = np.asarray(embedding, dtype=np.float32)
        if emb.size == 0:
            return None
        with self._lock:
            items = list(self._data["speakers"].items())
            th = float(self._data["threshold"])
        if not items:
            return None
        best_name, best_score = None, th
        for name, info in items:
            ref = info.get("embedding")
            if not ref:
                continue
            score = cosine(emb, ref)
            if score >= best_score:
                best_name, best_score = name, score
        if best_name is None:
            return None
        return best_name, round(best_score, 4)
