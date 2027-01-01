"""离线精修重转子进程 Worker：在独立 GPU 虚拟环境（如 .venv-gpu）中运行。

职责单一：读取音频 -> Silero VAD 切句合并 -> Qwen3-ASR-1.7B 带热词识别 -> 输出带时间戳文本段落。
不依赖 FastAPI / soundcard / 主服务的其他运行时包，只依赖标准库、numpy 与 sherpa_onnx。

通过 stdout 行输出协议（前缀 RT_PROGRESS + JSON）汇报进度，最终结果写入 --out 指定的 JSON 文件：
    python -m tablelog.offline_worker --job job.json --out result.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import wave
from pathlib import Path


def setup_cuda_dll_dirs() -> list[str]:
    """在 import sherpa_onnx 之前把 pip 安装的 nvidia-* 运行库 DLL 目录加入搜索路径。"""
    site = Path(sys.prefix) / "Lib" / "site-packages"
    candidates = []
    for sub in ("bin", "lib"):
        nvidia_root = site / "nvidia"
        if nvidia_root.is_dir():
            candidates.extend(str(p) for p in nvidia_root.glob(f"*/{sub}") if p.is_dir())
    for b in candidates:
        try:
            os.add_dll_directory(b)
        except Exception:
            pass
    key = "PATH" if os.name == "nt" else "LD_LIBRARY_PATH"
    os.environ[key] = os.pathsep.join(candidates) + os.pathsep + os.environ.get(key, "")
    return candidates


setup_cuda_dll_dirs()

import numpy as np  # noqa: E402
import sherpa_onnx  # noqa: E402

SAMPLE_RATE = 16000
PROGRESS_PREFIX = "RT_PROGRESS "

# 分轨补零与录音切点保护参数
DEFAULT_MIN_SILENCE_SEC = 0.5
DEFAULT_MIN_SPEECH_SEC = 0.35
DEFAULT_MERGE_GAP_SEC = 0.65
DEFAULT_MAX_SEG_SEC = 20.0
PAD_START_SEC = 0.2
PAD_END_SEC = 0.15


def emit_progress(payload: dict) -> None:
    try:
        sys.stdout.write(PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def clean_asr_text(text: str) -> str:
    """清理 Qwen3-ASR 输出中残留的模板标记（如 'language English<asr_text>'）与特殊标签。"""
    if not text:
        return ""
    t = str(text).strip()
    if "<asr_text>" in t:
        t = t.split("<asr_text>")[-1]
    # 去掉偶发的前缀语种标签（如行首 'language English'）与尖括号控制符
    t = re.sub(r"^\s*language\s+[A-Za-z_]+\s*", "", t)
    t = re.sub(r"<\|[^|]*\|>", "", t)
    t = re.sub(r"<[^>]+>", "", t)
    return t.strip()


def merge_hotwords(raw) -> str:
    """把用户输入的字符串或列表规范为英文逗号分隔的热词串（模型约定格式）。"""
    items: list[str] = []
    if raw is None:
        return ""
    parts = list(raw) if isinstance(raw, (list, tuple)) else re.split(r"[,，、;；\n]+", str(raw))
    seen = set()
    for it in parts:
        w = str(it).strip()
        # 内部英文逗号也会破坏 hotwords 分隔约定，统一替换为空格
        w = w.replace(",", " ")
        w = re.sub(r"\s+", " ", w).strip()
        if w and w not in seen and len(w) <= 64:
            seen.add(w)
            items.append(w)
    return ",".join(items[:200])


def segments_from_flags(
    speech_flags: list[bool],
    hop_sec: float,
    total_dur: float,
    min_silence_sec: float = DEFAULT_MIN_SILENCE_SEC,
    min_speech_sec: float = DEFAULT_MIN_SPEECH_SEC,
    merge_gap_sec: float = DEFAULT_MERGE_GAP_SEC,
    max_seg_sec: float = DEFAULT_MAX_SEG_SEC,
    pad_start: float = PAD_START_SEC,
    pad_end: float = PAD_END_SEC,
) -> list[tuple[float, float]]:
    """从逐窗语音布尔序列生成合并后的 [t0, t1] 时间区间（纯逻辑，可独立单测）。

    步骤：
    1. 语音状态聚合：静音持续超过 min_silence_sec 才判定为一句结束；
    2. 过滤短于 min_speech_sec 的碎噪声（碰桌、咳嗽单音等）；
    3. 相邻区间间隔 < merge_gap_sec 且合并后时长 <= max_seg_sec 时合并（保留完整语义上下文）；
    4. 超过 max_seg_sec 的长段均分为若干不超过上限的子段，防止模型 KV 溢出或注意力发散；
    5. 添加首尾保护余量并夹在 [0, total_dur] 内，重叠处取中点截断。
    """
    if total_dur <= 0 or hop_sec <= 0 or not speech_flags:
        return []

    raw: list[tuple[float, float]] = []
    in_sp = False
    start_idx = 0
    last_sp_idx = 0
    silence_windows_needed = max(1, int(round(min_silence_sec / hop_sec)))
    silence_run = 0

    for i, flag in enumerate(speech_flags):
        if flag:
            if not in_sp:
                in_sp = True
                start_idx = i
            last_sp_idx = i
            silence_run = 0
        elif in_sp:
            silence_run += 1
            if silence_run >= silence_windows_needed:
                raw.append((start_idx * hop_sec, min(total_dur, (last_sp_idx + 1) * hop_sec)))
                in_sp = False
                silence_run = 0
    if in_sp:
        raw.append((start_idx * hop_sec, min(total_dur, (last_sp_idx + 1) * hop_sec)))

    filtered = [(a, b) for (a, b) in raw if b - a >= min_speech_sec]

    merged: list[tuple[float, float]] = []
    for a, b in filtered:
        if merged and a - merged[-1][1] < merge_gap_sec and b - merged[-1][0] <= max_seg_sec:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))

    capped: list[tuple[float, float]] = []
    for a, b in merged:
        dur = b - a
        if dur <= max_seg_sec:
            capped.append((a, b))
        else:
            n = int(np.ceil(dur / max_seg_sec))
            step = dur / n
            for k in range(n):
                s0 = a + k * step
                s1 = min(b, a + (k + 1) * step)
                if s1 - s0 >= 0.2:
                    capped.append((s0, s1))

    padded = []
    for a, b in capped:
        s0 = max(0.0, a - pad_start)
        s1 = min(total_dur, b + pad_end)
        padded.append((s0, s1))
    for i in range(1, len(padded)):
        pa, pb = padded[i - 1]
        ca, cb = padded[i]
        if ca < pb:
            mid = (pb + ca) / 2.0
            padded[i - 1] = (pa, mid)
            padded[i] = (mid, cb)
    return [(round(a, 3), round(b, 3)) for a, b in padded if b - a >= 0.15]


def read_wav_mono_16k(path: str | Path) -> np.ndarray:
    """读取 WAV 为 16kHz float32 单声道（[-1, 1]）；多声道混合，其他采样率线性重采样。"""
    with wave.open(str(path), "rb") as w:
        sr = int(w.getframerate())
        ch = max(1, int(w.getnchannels()))
        sw = int(w.getsampwidth())
        n = w.getnframes()
        raw = w.readframes(n)
    if sw == 2:
        arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 4:
        arr = (np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0).astype(np.float32)
    else:
        raise RuntimeError(f"不支持的 WAV 位深：{sw * 8} bit（{path}）")
    if ch > 1:
        usable = (len(arr) // ch) * ch
        arr = arr[:usable].reshape(-1, ch).mean(axis=1)
    if sr != SAMPLE_RATE and sr > 0 and len(arr) > 1:
        target_len = int(round(len(arr) * SAMPLE_RATE / sr))
        xp = np.linspace(0.0, 1.0, num=len(arr), endpoint=False)
        xq = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        arr = np.interp(xq, xp, arr).astype(np.float32)
    return arr


def detect_speech_segments(samples: np.ndarray, vad_path: Path, total_dur: float) -> list[tuple[float, float]]:
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(vad_path)
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_speech_duration = 0.2
    cfg.silero_vad.min_silence_duration = DEFAULT_MIN_SILENCE_SEC
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = SAMPLE_RATE
    cfg.num_threads = 1
    cfg.provider = "cpu"  # VAD 模型极小，CPU 毫秒级完成，省去 GPU 调度开销
    vad = sherpa_onnx.VadModel.create(cfg)
    win = int(vad.window_size())
    if win <= 0:
        win = 512
    flags: list[bool] = []
    for pos in range(0, max(0, len(samples) - win + 1), win):
        flags.append(bool(vad.is_speech(samples[pos:pos + win])))
    return segments_from_flags(flags, hop_sec=win / SAMPLE_RATE, total_dur=total_dur)


def build_recognizer(model_dir: Path, provider: str, hotwords: str) -> sherpa_onnx.OfflineRecognizer:
    return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(model_dir / "conv_frontend.onnx"),
        encoder=str(model_dir / "encoder.int8.onnx"),
        decoder=str(model_dir / "decoder.int8.onnx"),
        tokenizer=str(model_dir / "tokenizer"),
        provider=provider,
        num_threads=4 if provider == "cuda" else 4,
        max_total_len=1024,
        max_new_tokens=256,
        hotwords=hotwords,
    )


def run_job(job_path: Path, out_path: Path) -> int:
    t_start = time.time()
    job = json.loads(job_path.read_text(encoding="utf-8"))
    model_dir = Path(job["model_dir"])
    vad_path = Path(job["vad_path"])
    want_provider = str(job.get("provider") or "cuda").lower()
    hotwords = merge_hotwords(job.get("hotwords"))

    # 1. 读取音频并对每条轨先跑 VAD 切句（拿到总段数用于精确进度条）
    tracks = job.get("tracks") or []
    mix_path = job.get("mix_path")
    sources: list[dict] = []
    if tracks:
        mode = "tracks"
        for t in tracks:
            sources.append({
                "lane_key": t.get("lane_key") or "",
                "label": t.get("label") or "成员",
                "path": t["path"],
            })
    else:
        mode = "mix"
        sources.append({"lane_key": "", "label": "", "path": mix_path})

    emit_progress({"phase": "vad", "message": f"正在切分语音（{len(sources)} 条音轨）...", "done": 0, "total": 0})
    plan: list[tuple[dict, np.ndarray, list[tuple[float, float]]]] = []
    total_segments = 0
    for idx, src in enumerate(sources):
        audio = read_wav_mono_16k(src["path"])
        dur = len(audio) / SAMPLE_RATE
        segs = detect_speech_segments(audio, vad_path, dur)
        total_segments += len(segs)
        plan.append((src, audio, segs))
        emit_progress({
            "phase": "vad",
            "message": f"VAD 切分 {idx + 1}/{len(sources)}（{src['label'] or '全场混音'}）：{len(segs)} 句",
            "done": 0,
            "total": total_segments,
            "current_track": src["label"],
        })

    # 2. 加载识别模型（GPU 优先，异常自动回退 CPU）
    cur_provider = want_provider if want_provider in ("cuda", "cpu") else "cuda"
    fallback_reason = ""
    emit_progress({"phase": "load_model", "provider": cur_provider, "message": f"正在加载 Qwen3-ASR-1.7B（{cur_provider.upper()}）...", "done": 0, "total": total_segments})
    try:
        rec = build_recognizer(model_dir, cur_provider, hotwords)
        # 预热一条 0.5s 静音流，确保 CUDA provider 与内存分配真正可用（加载失败在此捕获）
        warm = rec.create_stream()
        warm.accept_waveform(SAMPLE_RATE, np.zeros(SAMPLE_RATE // 2, dtype=np.float32))
        rec.decode_stream(warm)
    except Exception as exc:
        if cur_provider != "cuda":
            raise
        fallback_reason = f"GPU 初始化失败已自动切换 CPU：{str(exc)[:180]}"
        emit_progress({"phase": "load_model", "provider": "cpu", "message": fallback_reason, "done": 0, "total": total_segments})
        cur_provider = "cpu"
        rec = build_recognizer(model_dir, "cpu", hotwords)

    # 3. 逐段识别；GPU 中途异常时重建 CPU 识别器重跑该段，绝不静默丢句
    results: list[dict] = []
    done = 0
    for src, audio, segs in plan:
        for t0, t1 in segs:
            seg_audio = audio[int(t0 * SAMPLE_RATE):int(t1 * SAMPLE_RATE)]
            text = ""
            for attempt in range(2):
                try:
                    # 注意：create_stream(hotwords=...) 仅 transducer 支持，Qwen3-ASR 只能在模型构造参数传 hotwords
                    st = rec.create_stream()
                    st.accept_waveform(SAMPLE_RATE, seg_audio)
                    rec.decode_stream(st)
                    text = clean_asr_text(st.result.text)
                    break
                except Exception as exc:
                    if cur_provider == "cuda" and attempt == 0:
                        fallback_reason = f"GPU 推理中断已自动切换 CPU：{str(exc)[:180]}"
                        emit_progress({"phase": "decode", "provider": "cpu", "message": fallback_reason, "done": done, "total": total_segments})
                        try:
                            rec = build_recognizer(model_dir, "cpu", hotwords)
                        except Exception:
                            pass
                        cur_provider = "cpu"
                        continue
                    emit_progress({"phase": "decode", "message": f"某段识别跳过（{str(exc)[:80]}）", "done": done + 1, "total": total_segments})
                    text = ""
                    break
            if text:
                item = {
                    "id": len(results) + 1,
                    "t0": round(t0, 3),
                    "t1": round(t1, 3),
                    "text": text,
                    "lane_key": src["lane_key"],
                }
                if mode == "tracks":
                    item["speaker"] = src["label"]
                    item["source_fixed_speaker"] = True
                else:
                    item["speaker"] = ""
                results.append(item)
            done += 1
            emit_progress({
                "phase": "decode",
                "provider": cur_provider,
                "message": f"正在精修识别 {done}/{total_segments} 句...",
                "done": done,
                "total": total_segments,
                "current_track": src["label"],
                "last_text": text[:60],
            })

    results.sort(key=lambda x: (x["t0"], x.get("lane_key") or "", x["id"]))
    for i, r in enumerate(results):
        r["id"] = i + 1

    out_doc = {
        "mode": mode,
        "provider_used": cur_provider,
        "fallback_reason": fallback_reason,
        "hotwords": hotwords,
        "segments": results,
        "elapsed_seconds": round(time.time() - t_start, 2),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".json.tmp")
    tmp_out.write_text(json.dumps(out_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_out.replace(out_path)
    emit_progress({
        "phase": "done",
        "done": total_segments,
        "total": total_segments,
        "message": f"精修完成：共 {len(results)} 段（{out_doc['elapsed_seconds']:.0f} 秒）",
    })
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Qwen3-ASR 离线精修 Worker")
    ap.add_argument("--job", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    return run_job(Path(args.job), Path(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
