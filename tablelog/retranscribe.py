"""离线精修重转任务管理（运行在主服务环境中，不直接加载大模型，也不依赖 GPU）。

通过子进程调用独立环境（默认 .venv-gpu）运行 `tablelog.offline_worker`：
- 环境隔离：实时转写继续使用原 .venv，互不抢依赖；子进程结束后自动释放全部显存；
- 分轨优先：若该场存在并行模式成员独立声轨，按人逐轨识别并直接锁定昵称，再按 t0 合并；
- 混音兜底：单音轨录音按 VAD 切句识别后，复用已加载的声纹引擎匹配已注册说话人；
- 原稿保护：精修结果单独保存在 sessions/recordings/<stem>/refined.json，绝不覆盖原实时记录。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from pathlib import Path

from . import config, recorder

OFFLINE_ROOT = config.ROOT / "models_offline"
MODEL_DIR = OFFLINE_ROOT / "qwen3_asr_1.7b"
VAD_MODEL_PATH = OFFLINE_ROOT / "silero_vad.onnx"
DEFAULT_GPU_PYTHON = config.ROOT / ".venv-gpu" / "Scripts" / "python.exe"

from .models import REFINE_MODEL_SPECS as _REFINE_SPECS

_qwen_spec_files = _REFINE_SPECS["qwen3_asr_1.7b"]["files"]
QWEN_FILES = [
    (rel[len("qwen3_asr_1.7b/"):], size)
    for rel, size, _sha, _urls in _qwen_spec_files
    if rel.startswith("qwen3_asr_1.7b/") and rel != "qwen3_asr_1.7b/tokenizer/chat_template.json"
]
VAD_SIZE = next(size for rel, size, _sha, _u in _qwen_spec_files if rel == "silero_vad.onnx")

MODEL_DISPLAY_NAME = "Qwen3-ASR-1.7B（int8 离线大模型）"


def offline_files_status(model_dir: Path | None = None, vad_path: Path | None = None) -> dict:
    mdir = Path(model_dir or MODEL_DIR)
    vpath = Path(vad_path or VAD_MODEL_PATH)
    missing: list[str] = []
    total_bytes = 0
    present_bytes = 0
    for rel, size in QWEN_FILES:
        total_bytes += size
        p = mdir / rel
        if p.is_file() and p.stat().st_size == size:
            present_bytes += size
        else:
            missing.append(rel)
    if vpath.is_file() and vpath.stat().st_size == VAD_SIZE:
        present_bytes += VAD_SIZE
    else:
        missing.append("silero_vad.onnx")
    return {
        "ready": not missing,
        "missing_files": missing,
        "expected_mb": round(total_bytes / 1048576, 1),
        "present_mb": round(present_bytes / 1048576, 1),
    }


def normalize_hotwords(raw) -> str:
    """复用 worker 相同的规则在本地规范化热词（主环境用，避免为格式化起子进程）。"""
    import re
    parts = list(raw) if isinstance(raw, (list, tuple)) else re.split(r"[,，、;；\n]+", str(raw or ""))
    seen = set()
    out = []
    for it in parts:
        w = re.sub(r"\s+", " ", str(it).replace(",", " ")).strip()
        if w and w not in seen and len(w) <= 64:
            seen.add(w)
            out.append(w)
    return ",".join(out[:200])


def refined_path_for(sessions_dir: Path | str, file_name: str) -> Path:
    stem = Path(_validate_session_name(file_name)).stem
    return Path(sessions_dir) / "recordings" / stem / "refined.json"


def _validate_session_name(file_name: str) -> str:
    name = str(file_name or "").strip()
    if not name or Path(name).name != name or "/" in name or "\\" in name or ".." in name:
        raise ValueError("非法的存档文件名")
    if not name.lower().endswith(".json"):
        raise ValueError("存档文件必须为 .json")
    return name


def _clock(sec: float) -> str:
    s = max(0, int(round(sec or 0)))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def to_refined_markdown(doc: dict) -> str:
    title = (doc.get("title") or "未命名跑团记录").strip() + " · 离线精修稿"
    segs = doc.get("segments") or []
    chars = sum(len(s.get("text") or "") for s in segs)
    lines = [
        f"# {title}",
        "",
        f"> 精修模型：{doc.get('model') or MODEL_DISPLAY_NAME} · 生成于 {doc.get('generated_at') or ''} · "
        f"共 {len(segs)} 段 / {chars} 字 · 推理设备 {str(doc.get('provider_used') or '').upper()}",
        "",
        "---",
        "",
    ]
    for seg in segs:
        sp = seg.get("speaker") or "未标注"
        lines.append(f"**[{_clock(seg.get('t0', 0))}] {sp}**：{seg.get('text', '')}")
        lines.append("")
    return "\n".join(lines)


class RetranscribeManager:
    def __init__(self, sessions_dir: Path | str | None = None, vp_engine=None,
                 python_exe: Path | str | None = None, worker_cmd_builder=None) -> None:
        self.sessions_dir = Path(sessions_dir or config.SESSIONS_DIR)
        self.vp_engine = vp_engine
        self.python_exe = Path(python_exe or DEFAULT_GPU_PYTHON)
        # 单测可注入假 worker 命令构建器：(job_path, out_path) -> [cmd...]
        self._worker_cmd_builder = worker_cmd_builder
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._active_file: str | None = None
        self._proc: subprocess.Popen | None = None
        self._cancel_requested = False

    def active_python(self) -> Path:
        """优先使用独立 .venv-gpu（支持 CUDA GPU）；不存在时回退到当前内置 Python 环境（CPU 模式精修）。"""
        if self.python_exe.is_file():
            return self.python_exe
        return Path(sys.executable)

    # ---------------- 状态查询 ----------------
    def environment_status(self) -> dict:
        files = offline_files_status()
        gpu_env_ready = self.python_exe.is_file()
        return {
            "gpu_env_ready": gpu_env_ready,
            "gpu_python": str(self.python_exe),
            "effective_python": str(self.active_python()),
            "runtime_ready": True,
            "using_fallback_runtime": not gpu_env_ready,
            "model_ready": files["ready"],
            "missing_files": files["missing_files"],
            "expected_mb": files["expected_mb"],
            "present_mb": files["present_mb"],
            "default_provider": "cuda" if gpu_env_ready else "cpu",
            "model_name": MODEL_DISPLAY_NAME,
            "active_file": self._active_file,
        }

    def has_saved_result(self, file_name: str) -> bool:
        try:
            p = refined_path_for(self.sessions_dir, file_name)
        except ValueError:
            return False
        return p.is_file()

    def status(self, file_name: str | None = None) -> dict:
        with self._lock:
            if file_name:
                fname = _validate_session_name(file_name)
                t = self._tasks.get(fname)
                if t is not None:
                    return dict(t)
            else:
                if self._active_file and self._active_file in self._tasks:
                    return dict(self._tasks[self._active_file])
            saved = None
            if file_name:
                p = refined_path_for(self.sessions_dir, file_name)
                if p.is_file():
                    try:
                        doc = json.loads(p.read_text(encoding="utf-8"))
                        saved = {
                            "status": "done",
                            "cached": True,
                            "file": _validate_session_name(file_name),
                            "mode": doc.get("mode", "mix"),
                            "provider_used": doc.get("provider_used", "cuda"),
                            "elapsed_seconds": doc.get("elapsed_seconds", 0),
                            "generated_at": doc.get("generated_at", ""),
                            "segment_count": len(doc.get("segments") or []),
                            "progress": 1.0,
                            "message": "已加载上次精修结果",
                        }
                    except Exception:
                        saved = None
            return saved or {"status": "idle", "progress": 0.0, "message": "", "file": file_name or ""}

    def hotword_suggestions(self, file_name: str) -> list[str]:
        name = _validate_session_name(file_name)
        p = self.sessions_dir / name
        names: list[str] = []
        seen = set()
        if p.is_file():
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                for seg in doc.get("segments") or []:
                    sp = str(seg.get("speaker") or "").strip()
                    if sp and sp not in seen and len(names) < 50:
                        seen.add(sp)
                        names.append(sp)
            except Exception:
                pass
        try:
            for t in recorder.list_audio_for_session(self.sessions_dir, name).get("tracks") or []:
                sp = str(t.get("label") or "").strip()
                if sp and sp not in seen and len(names) < 50:
                    seen.add(sp)
                    names.append(sp)
        except Exception:
            pass
        return names

    # ---------------- 启动 / 取消 ----------------
    def start(self, file_name: str, hotwords: str = "", provider: str = "cuda") -> dict:
        name = _validate_session_name(file_name)
        if not (self.sessions_dir / name).is_file():
            raise ValueError(f"找不到会话存档：{name}")
        env = self.environment_status()
        # 没有独立 .venv-gpu 不再拦截：自动使用内置 Python 环境（CPU 模式）完成精修，确保下载模型后开箱即用
        try:
            import sherpa_onnx as _so
            if not hasattr(_so.OfflineRecognizer, "from_qwen3_asr"):
                raise RuntimeError("当前内置 sherpa-onnx 不支持 Qwen3-ASR（版本过低）")
        except Exception as exc:
            raise RuntimeError(f"内置精修运行环境不可用（{exc}），请检查运行依赖中的 sherpa-onnx") from exc
        if not env["model_ready"]:
            raise RuntimeError("离线精修模型尚未下载完整，请在「模型与识别引擎 → 精修重转」中点击下载")

        audio_info = recorder.list_audio_for_session(self.sessions_dir, name)
        if not audio_info.get("available"):
            raise ValueError("该场没有保存的原录音（可能录制时关闭了「保存原录音」），无法离线精修")

        tracks_spec: list[dict] = []
        mix_path = None
        if audio_info.get("tracks"):
            for t in audio_info["tracks"]:
                p = recorder.resolve_audio_file(self.sessions_dir, name, t["file"])
                if p is not None:
                    tracks_spec.append({"lane_key": t.get("lane_key") or "", "label": t.get("label") or "成员", "path": str(p)})
            mode = "tracks" if tracks_spec else "mix"
        else:
            mode = "mix"
        if mode == "mix":
            mp = recorder.resolve_audio_file(self.sessions_dir, name, None)
            if mp is None:
                raise ValueError("未找到可读取的原录音 mix.wav")
            mix_path = str(mp)

        # 热词 = 说话人昵称 + 音轨标签 + 用户自定义热词
        combined_hw = []
        if tracks_spec:
            combined_hw.extend(t["label"] for t in tracks_spec)
        combined_hw.extend(self.hotword_suggestions(name))
        combined_hw.extend(str(hotwords or "").split(","))
        hw_str = normalize_hotwords(combined_hw)

        prov = str(provider or "cuda").lower()
        if prov not in ("cuda", "cpu"):
            prov = "cuda"
        if not env["gpu_env_ready"]:
            prov = "cpu"

        with self._lock:
            if self._active_file is not None:
                if self._active_file == name:
                    cur = self._tasks.get(name)
                    if cur and cur.get("status") == "running":
                        return dict(cur)
                raise RuntimeError("已有其他场次的离线精修正在运行，请等待完成或先取消它")

            folder = refined_path_for(self.sessions_dir, name).parent
            folder.mkdir(parents=True, exist_ok=True)
            final_out = folder / "refined.json"

            job_spec = {
                "model_dir": str(MODEL_DIR),
                "vad_path": str(VAD_MODEL_PATH),
                "provider": prov,
                "hotwords": hw_str,
            }
            if mode == "tracks":
                job_spec["tracks"] = tracks_spec
            else:
                job_spec["mix_path"] = mix_path

            self._cancel_requested = False
            self._active_file = name
            self._tasks[name] = {
                "status": "running",
                "file": name,
                "mode": mode,
                "phase": "prepare",
                "progress": 0.0,
                "done_segments": 0,
                "total_segments": 0,
                "message": "正在启动离线精修子进程...",
                "hotwords": hw_str,
                "provider": prov,
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }

        th = threading.Thread(
            target=self._run_task,
            args=(name, job_spec, final_out, mode),
            name=f"tablelog-retranscribe-{name[:16]}",
            daemon=True,
        )
        th.start()
        return self.status(name)

    def _build_cmd(self, job_path: Path, out_path: Path) -> list[str]:
        if self._worker_cmd_builder is not None:
            return self._worker_cmd_builder(job_path, out_path)
        return [str(self.active_python()), "-u", "-m", "tablelog.offline_worker", "--job", str(job_path), "--out", str(out_path)]

    def _update_task(self, name: str, **fields) -> None:
        with self._lock:
            t = self._tasks.get(name)
            if t is not None:
                t.update(fields)

    def _run_task(self, name: str, job_spec: dict, final_out: Path, mode: str) -> None:
        import tempfile
        stderr_lines: list[str] = []

        proc = None
        try:
            with tempfile.TemporaryDirectory(prefix="tablelog_rt_") as td:
                job_path = Path(td) / "job.json"
                tmp_out = Path(td) / "result.json"
                job_path.write_text(json.dumps(job_spec, ensure_ascii=False, indent=2), encoding="utf-8")
                self._execute_worker(name, job_path, tmp_out, stderr_lines)
                self._finalize_result(name, mode, tmp_out, final_out, job_path)
        except Exception as exc:
            with self._lock:
                self._proc = None
            if str(exc) == "__rt_handled_error__":
                return
            if self._cancel_requested:
                self._update_task(name, status="cancelled", message="已手动取消精修任务")
            else:
                self._update_task(name, status="error", message=f"离线精修异常：{exc}")
        finally:
            with self._lock:
                if self._active_file == name:
                    self._active_file = None

    def _execute_worker(self, name: str, job_path: Path, tmp_out: Path, stderr_lines: list[str]) -> None:
        """在指定临时目录中启动并监控 worker 子进程；临时目录由外层 TemporaryDirectory 统一回收。"""
        def drain_stderr(stream):
            try:
                for line in stream:
                    stderr_lines.append(str(line).rstrip())
                    if len(stderr_lines) > 40:
                        del stderr_lines[0]
            except Exception:
                pass

        if True:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(config.ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            env["PYTHONIOENCODING"] = "utf-8"
            cmd = self._build_cmd(job_path, tmp_out)
            proc = subprocess.Popen(
                cmd,
                cwd=str(config.ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with self._lock:
                self._proc = proc
            et = threading.Thread(target=drain_stderr, args=(proc.stderr,), daemon=True)
            et.start()

            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("RT_PROGRESS "):
                    continue
                try:
                    ev = json.loads(line[len("RT_PROGRESS "):])
                except Exception:
                    continue
                phase = str(ev.get("phase") or "")
                done_seg = int(ev.get("done") or 0)
                total_seg = int(ev.get("total") or 0)
                if phase == "vad":
                    prog = 0.05
                elif phase == "load_model":
                    prog = 0.12
                elif phase == "decode":
                    ratio = (done_seg / total_seg) if total_seg > 0 else 0.0
                    prog = 0.15 + 0.80 * ratio
                elif phase == "done":
                    prog = 1.0
                else:
                    prog = 0.02
                fields = {
                    "phase": phase,
                    "progress": round(prog, 4),
                    "message": str(ev.get("message") or ""),
                }
                if total_seg:
                    fields["total_segments"] = total_seg
                    fields["done_segments"] = done_seg
                if ev.get("provider"):
                    fields["provider_used"] = ev["provider"]
                self._update_task(name, **fields)

            rc = proc.wait()
            with self._lock:
                self._proc = None
            if self._cancel_requested or rc != 0:
                if self._cancel_requested:
                    self._update_task(name, status="cancelled", message="已手动取消精修任务")
                else:
                    err_tail = "\n".join(stderr_lines[-6:]).strip() or f"子进程退出码 {rc}"
                    self._update_task(name, status="error", message=f"离线精修失败：{err_tail[:400]}")
                raise RuntimeError("__rt_handled_error__")

    def _finalize_result(self, name: str, mode: str, tmp_out: Path, final_out: Path, job_path: Path) -> None:
        with self._lock:
            self._proc = None
        if self._cancel_requested or self._tasks.get(name, {}).get("status") in ("cancelled", "error"):
            return
        try:
            if not tmp_out.is_file():
                raise RuntimeError("精修子进程未产出结果文件")
            doc = json.loads(tmp_out.read_text(encoding="utf-8"))
            segs = doc.get("segments") or []

            # 混音模式：用已注册声纹库给段落匹配说话人（失败不影响文字）
            self._update_task(name, phase="voiceprint", message="正在匹配声纹与说话人昵称...", progress=0.96)
            if mode == "mix":
                self._apply_voiceprints(name, segs, job_path)

            # 附上原场标题等信息，另存独立精修稿
            orig_doc = {}
            try:
                orig_doc = json.loads((self.sessions_dir / name).read_text(encoding="utf-8"))
            except Exception:
                orig_doc = {}
            saved_doc = {
                "version": 1,
                "source_file": name,
                "title": orig_doc.get("title") or Path(name).stem,
                "date": orig_doc.get("date") or "",
                "duration_seconds": orig_doc.get("duration_seconds") or 0,
                "model": MODEL_DISPLAY_NAME,
                "mode": doc.get("mode", mode),
                "provider_used": doc.get("provider_used", "cuda"),
                "fallback_reason": doc.get("fallback_reason", ""),
                "hotwords": doc.get("hotwords", ""),
                "elapsed_seconds": doc.get("elapsed_seconds", 0),
                "generated_at": doc.get("generated_at", ""),
                "segments": segs,
            }
            final_out.write_text(json.dumps(saved_doc, ensure_ascii=False, indent=2), encoding="utf-8")

            self._update_task(
                name,
                status="done",
                phase="done",
                progress=1.0,
                provider_used=saved_doc["provider_used"],
                elapsed_seconds=saved_doc["elapsed_seconds"],
                segment_count=len(segs),
                fallback_reason=saved_doc["fallback_reason"],
                generated_at=saved_doc["generated_at"],
                message=f"精修完成：共 {len(segs)} 段",
            )
        except Exception as exc:
            self._update_task(name, status="error", message=f"离线精修结果保存异常：{exc}")

    def _apply_voiceprints(self, name: str, segs: list[dict], job_path: Path) -> None:
        vp = self.vp_engine
        if vp is None or not segs:
            return
        try:
            if not vp.model_available:
                return
        except Exception:
            return
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
            mix_p = Path(job["mix_path"])
            with wave.open(str(mix_p), "rb") as w:
                raw = w.readframes(w.getnframes())
            # 原段落说话人做参考兜底
            orig_speakers: list[tuple[float, float, str]] = []
            try:
                doc = json.loads((self.sessions_dir / name).read_text(encoding="utf-8"))
                for s in doc.get("segments") or []:
                    orig_speakers.append((float(s.get("t0") or 0), float(s.get("t1") or 0), str(s.get("speaker") or "")))
            except Exception:
                pass

            matched_cnt = 0
            for seg in segs:
                spk = ""
                score = None
                try:
                    i0 = max(0, int(float(seg["t0"]) * 32000))
                    i1 = min(len(raw), int(float(seg["t1"]) * 32000))
                    if i1 - i0 > 32000 * 0.4:
                        emb = vp.compute_pcm(raw[i0:i1])
                        m = vp.match(emb) if emb else None
                        if m:
                            spk = m[0]
                            score = round(float(m[1]), 3)
                except Exception:
                    pass
                if spk:
                    matched_cnt += 1
                else:
                    mid = (float(seg["t0"]) + float(seg["t1"])) / 2
                    for a, b, osp in orig_speakers:
                        if osp and a <= mid <= max(a + 0.1, b):
                            spk = osp
                            break
                seg["speaker"] = spk
                if score is not None:
                    seg["vp_score"] = score
            self._update_task(name, voiceprint_matched=matched_cnt)
        except Exception:
            pass

    def cancel(self, file_name: str | None = None) -> bool:
        with self._lock:
            target = file_name or self._active_file
            if target is None:
                return False
            t = self._tasks.get(target)
            if not t or t.get("status") != "running":
                return False
            self._cancel_requested = True
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        self._update_task(target, message="正在取消精修任务...")
        return True

    # ---------------- 结果读取与导出 ----------------
    def get_result(self, file_name: str) -> dict | None:
        p = refined_path_for(self.sessions_dir, _validate_session_name(file_name))
        if not p.is_file():
            return None
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        return doc

    def markdown_bytes(self, file_name: str) -> tuple[bytes, str]:
        doc = self.get_result(file_name)
        if doc is None:
            raise FileNotFoundError("该场还没有生成精修稿")
        title = str(doc.get("title") or Path(file_name).stem)
        safe_title = "".join(ch for ch in title if ch not in '\\/:*?"<>|\r\n\t').strip()[:40] or "精修稿"
        fname = f"{safe_title}-精修稿.md"
        ascii_name = "retranscribed.md"
        disp = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(fname)}"
        return to_refined_markdown(doc).encode("utf-8-sig"), disp
