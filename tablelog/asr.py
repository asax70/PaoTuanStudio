"""流式语音识别引擎：独占工作线程 + sherpa-onnx OnlineRecognizer。

端上流式语音识别设计要点：
- 16 kHz / 20 ms PCM16LE 帧，run 编号隔离新旧轮次，迟到旧帧直接丢弃；
- 队列背压：最多积压 50 帧（1 秒音频），满了丢新帧保实时；
- 端点：rule2 静音 1.0 s 成段，rule3 单段 110 s 强制切段；
- 结束冲刷：补 0.3 s 静音 + input_finished()，输出最后一句再发 ended；
- 错误处理：start/stop 错误即时上报；连续 feed 解码异常按 5 秒节流上报。

识别器通过工厂函数注入，便于未来替换为其它离线流式模型（识别器抽象）。
音频 PCM 仅存在于内存，随 final 事件传给声纹后台线程后即释放，绝不落盘。
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import sherpa_onnx

from . import config

EventFn = Callable[[dict], None]
RecognizerFactory = Callable[[], Any]


class StreamingASR:
    def __init__(self, on_event: EventFn, models_dir: Path | str | None = None,
                 recognizer_factory: RecognizerFactory | None = None) -> None:
        self._on_event = on_event
        self._models_dir = Path(models_dir or config.MODELS_DIR)
        self._factory = recognizer_factory
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0
        self._dropped = 0
        self._run = 0
        self._closed = False
        self._thread: threading.Thread | None = None
        self._start_evt = threading.Event()
        self._start_evt.set()
        self._start_error: str | None = None

    @property
    def dropped_frames(self) -> int:
        return self._dropped

    def start(self, offset: float = 0.0, timeout: float = 90.0) -> int:
        """启动新一轮识别；阻塞至模型加载与预热完成才返回，避免开头丢帧。失败抛 RuntimeError。"""
        self._ensure_thread()
        with self._lock:
            self._run += 1
            run = self._run
            self._pending = 0
            self._start_error = None
        self._start_evt.clear()
        # Queue 为无界队列，put_nowait 不阻塞，放在锁内保证 start/stop/feed 入队顺序与 run 号一致
        with self._lock:
            self._queue.put_nowait(("start", run, float(offset)))
        if not self._start_evt.wait(timeout):
            raise RuntimeError("语音识别模型加载超时")
        if self._start_error:
            msg, self._start_error = self._start_error, None
            raise RuntimeError(msg)
        return run

    def feed(self, pcm16le: bytes) -> bool:
        """送入一帧音频；队列积压超过上限时丢弃该帧并返回 False。"""
        if self._closed or not pcm16le:
            return False
        if len(pcm16le) % 2:
            raise ValueError("PCM16LE 长度必须是 2 的倍数")
        with self._lock:
            run = self._run
            if self._pending >= config.MAX_QUEUED_FRAMES:
                self._dropped += 1
                return False
            self._pending += 1
            self._queue.put_nowait(("feed", run, bytes(pcm16le)))
        return True

    def stop(self, finalize: bool = True) -> None:
        with self._lock:
            run = self._run
            if not finalize:
                self._run += 1  # 立即作废本轮后续帧
            self._queue.put_nowait(("stop", run, bool(finalize)))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            self._run += 1
        self._queue.put(("close",))

    # ---------------------------------------------------------------- worker
    def _ensure_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="tablelog-asr", daemon=True)
            self._thread.start()

    def _emit(self, event: dict) -> None:
        try:
            self._on_event(event)
        except Exception:
            pass

    def _build_recognizer(self) -> Any:
        if self._factory is not None:
            return self._factory()
        mdir = self._models_dir
        return sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(mdir / "tokens.txt"),
            encoder=str(mdir / "encoder-epoch-99-avg-1.int8.onnx"),
            decoder=str(mdir / "decoder-epoch-99-avg-1.int8.onnx"),
            joiner=str(mdir / "joiner-epoch-99-avg-1.int8.onnx"),
            num_threads=config.NUM_THREADS,
            sample_rate=config.SAMPLE_RATE,
            feature_dim=80,
            enable_endpoint_detection=True,
            rule1_min_trailing_silence=config.RULE1_TRAILING_SILENCE,
            rule2_min_trailing_silence=config.RULE2_TRAILING_SILENCE,
            rule3_min_utterance_length=config.RULE3_MAX_UTTERANCE,
            decoding_method="greedy_search",
            provider="cpu",
        )

    def _loop(self) -> None:
        recognizer = None
        stream = None
        active_run: int | None = None
        stream_time = 0.0
        seg_start: float | None = None
        last_partial = ""
        seg_pcm = bytearray()
        last_feed_err_at = 0.0
        pad_samples = int(config.SAMPLE_RATE * config.FINAL_PADDING_SECONDS)

        def clear_stream() -> None:
            nonlocal stream
            stream = None

        while True:
            cmd = self._queue.get()
            kind = cmd[0]
            try:
                if kind == "close":
                    break

                if kind == "start":
                    _, run, offset = cmd
                    t0 = time.monotonic()
                    if recognizer is None:
                        recognizer = self._build_recognizer()
                        # 预热：触发 ONNX Runtime 懒加载，避免首秒音频在队列里被丢
                        warm = recognizer.create_stream()
                        warm.accept_waveform(config.SAMPLE_RATE, np.zeros(config.SAMPLE_RATE, dtype=np.float32))
                        while recognizer.is_ready(warm):
                            recognizer.decode_stream(warm)
                        self._emit({"type": "loaded", "seconds": round(time.monotonic() - t0, 2)})
                    clear_stream()
                    stream = recognizer.create_stream()
                    active_run = run
                    stream_time = float(offset)
                    seg_start = None
                    last_partial = ""
                    seg_pcm = bytearray()
                    self._start_evt.set()
                    continue

                if kind == "feed":
                    _, run, pcm = cmd
                    with self._lock:
                        self._pending = max(0, self._pending - 1)
                    if stream is None or run != active_run:
                        continue  # 旧轮迟到帧或已停止帧
                    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                    frame_start = stream_time
                    stream_time += len(samples) / config.SAMPLE_RATE
                    seg_pcm.extend(pcm)
                    stream.accept_waveform(config.SAMPLE_RATE, samples)
                    ready = False
                    while recognizer.is_ready(stream):
                        recognizer.decode_stream(stream)
                        ready = True
                    if not ready:
                        continue
                    text = (recognizer.get_result(stream) or "").strip()
                    if recognizer.is_endpoint(stream):
                        if text:
                            self._emit({
                                "type": "final",
                                "run": run,
                                "text": text,
                                "t0": round(seg_start if seg_start is not None else frame_start, 3),
                                "t1": round(stream_time, 3),
                                "pcm": bytes(seg_pcm),
                            })
                        recognizer.reset(stream)
                        seg_start = None
                        last_partial = ""
                        seg_pcm = bytearray()
                    else:
                        if text and seg_start is None:
                            seg_start = frame_start
                        if not text and seg_start is None:
                            # 尚未出字的前导只保留最近 0.5s 预滚动音频，不在出字前反复清空声纹样本
                            max_pre = config.FRAME_BYTES * 25
                            if len(seg_pcm) > max_pre:
                                del seg_pcm[: len(seg_pcm) - max_pre]
                        if text != last_partial:
                            last_partial = text
                            self._emit({
                                "type": "partial",
                                "run": run,
                                "text": text,
                                "t0": round(seg_start if seg_start is not None else frame_start, 3),
                                "t1": round(stream_time, 3),
                            })
                    continue

                if kind == "stop":
                    _, run, finalize = cmd
                    if run == active_run and stream is not None:
                        if finalize:
                            tail = np.zeros(pad_samples, dtype=np.float32)
                            stream.accept_waveform(config.SAMPLE_RATE, tail)
                            stream_time += pad_samples / config.SAMPLE_RATE
                            stream.input_finished()
                            while recognizer.is_ready(stream):
                                recognizer.decode_stream(stream)
                            text = (recognizer.get_result(stream) or "").strip()
                            if text:
                                t0_val = seg_start if seg_start is not None else max(0.0, stream_time - pad_samples / config.SAMPLE_RATE)
                                self._emit({
                                    "type": "final",
                                    "run": run,
                                    "text": text,
                                    "t0": round(float(t0_val), 3),
                                    "t1": round(stream_time, 3),
                                    "pcm": bytes(seg_pcm),
                                })
                        active_run = None
                        clear_stream()
                        self._emit({"type": "ended", "run": run})
                    else:
                        # 当前轮已不在运行（例如流已被错误清理）：也必须回 ended，防上层卡在 stopping
                        self._emit({"type": "ended", "run": run})
                    continue

            except Exception as exc:
                if kind in ("start", "stop"):
                    active_run = None
                    stream = None
                    self._emit({"type": "error", "message": str(exc), "stage": kind})
                    if kind == "stop":
                        self._emit({"type": "ended", "run": run})
                elif kind == "feed":
                    now = time.monotonic()
                    if now - last_feed_err_at >= 5.0:
                        last_feed_err_at = now
                        self._emit({"type": "error", "message": str(exc), "stage": "feed"})
                if kind == "start":
                    self._start_error = str(exc)
                    self._start_evt.set()

        try:
            stream = None
            recognizer = None
        except Exception:
            pass
