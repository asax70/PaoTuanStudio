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
        return build_default_recognizer(self._models_dir, self._factory)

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


def build_default_recognizer(models_dir: Path | str, factory: RecognizerFactory | None = None) -> Any:
    if factory is not None:
        return factory()
    mdir = Path(models_dir)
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


class MultiLaneASR:
    """多路独立音轨并行识别：共享一个 OnlineRecognizer 模型，在单个工作线程内为每个 Lane 维护独立 Stream。

    设计要点：
    - 每个成员（或机主麦克风）一条独立识别流、独立的断句状态与连续时钟；各人的 `final` 直接携带所属人的
      `speaker` 并标记 `source_fixed_speaker=True`（声纹不会覆盖）；
    - 模型权重只加载一份，线程只有一条，多人房间内存与 CPU 开销远低于 N 个独立 StreamingASR；
    - 支持录制中途动态 `add_lane`（成员进房，支持改名补齐昵称）与 `remove_lane`（成员离房自动收尾末句）；
    - 接口与 StreamingASR 对齐（`start/stop/close/dropped_frames`），所有 Lane 的 `stop` 都冲刷完后只发一次 `ended`。
    """

    def __init__(self, on_event: EventFn, models_dir: Path | str | None = None,
                 recognizer_factory: RecognizerFactory | None = None) -> None:
        self._on_event = on_event
        self._models_dir = Path(models_dir or config.MODELS_DIR)
        self._factory = recognizer_factory
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._lane_pending: dict[str, int] = {}
        self._dropped = 0
        self._run = 0
        self._closed = False
        self._thread: threading.Thread | None = None
        self._start_evt = threading.Event()
        self._start_evt.set()
        self._start_error: str | None = None
        self._lanes_spec: list[tuple[str, str]] = []

    @property
    def dropped_frames(self) -> int:
        return self._dropped

    def set_lanes(self, lanes: list[tuple[str, str]]) -> None:
        """设置下一次 start 时立即创建的静态 Lane（例如机主本机麦克风）。"""
        with self._lock:
            self._lanes_spec = [(str(k), str(s)) for k, s in lanes]

    def add_lane(self, lane_key: str, speaker: str, clock_offset: float = 0.0) -> None:
        """动态加入一路（若已存在且名字变化则只更新说话人名，不重置该路识别状态）。"""
        self._queue.put_nowait(("add_lane", str(lane_key), str(speaker), float(clock_offset)))

    def remove_lane(self, lane_key: str) -> None:
        self._queue.put_nowait(("remove_lane", str(lane_key)))

    def feed_lane(self, lane_key: str, pcm16le: bytes) -> bool:
        if self._closed or not pcm16le:
            return False
        if len(pcm16le) % 2:
            raise ValueError("PCM16LE 长度必须是 2 的倍数")
        lane_key = str(lane_key)
        with self._lock:
            run = self._run
            pend = self._lane_pending.get(lane_key, 0)
            if pend >= config.MAX_QUEUED_FRAMES:
                self._dropped += 1
                return False
            self._lane_pending[lane_key] = pend + 1
            self._queue.put_nowait(("feed", run, lane_key, bytes(pcm16le)))
        return True

    def start(self, offset: float = 0.0, timeout: float = 90.0) -> int:
        self._ensure_thread()
        with self._lock:
            self._run += 1
            run = self._run
            self._lane_pending.clear()
            self._start_error = None
            specs = list(self._lanes_spec)
        self._start_evt.clear()
        with self._lock:
            self._queue.put_nowait(("start", run, float(offset), specs))
        if not self._start_evt.wait(timeout):
            raise RuntimeError("语音识别模型加载超时")
        if self._start_error:
            msg, self._start_error = self._start_error, None
            raise RuntimeError(msg)
        return run

    def stop(self, finalize: bool = True) -> None:
        with self._lock:
            run = self._run
            if not finalize:
                self._run += 1
            self._queue.put_nowait(("stop", run, bool(finalize)))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            self._run += 1
        self._queue.put(("close",))

    def _ensure_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="tablelog-asr-multilane", daemon=True)
            self._thread.start()

    def _emit(self, event: dict) -> None:
        try:
            self._on_event(event)
        except Exception:
            pass

    def _loop(self) -> None:
        recognizer = None
        lanes: dict[str, dict] = {}
        active_run: int | None = None
        last_feed_err_at = 0.0
        pad_samples = int(config.SAMPLE_RATE * config.FINAL_PADDING_SECONDS)
        pad_sec = pad_samples / config.SAMPLE_RATE

        def make_state(speaker: str, clock: float, run_id: int, lane_key: str = "") -> dict:
            return {
                "speaker": speaker,
                "lane_key": str(lane_key or ""),
                "stream": recognizer.create_stream(),
                "clock": float(clock),
                "run": run_id,
                "seg_start": None,
                "last_partial": "",
                "seg_pcm": bytearray(),
            }

        def emit_final(st: dict, t0_val: float, t1_val: float) -> None:
            text = (recognizer.get_result(st["stream"]) or "").strip()
            if text:
                self._emit({
                    "type": "final",
                    "run": st["run"],
                    "speaker": st["speaker"],
                    "lane_key": st.get("lane_key") or "",
                    "source_fixed_speaker": True,
                    "text": text,
                    "t0": round(float(t0_val), 3),
                    "t1": round(float(max(t0_val, t1_val)), 3),
                    "pcm": bytes(st["seg_pcm"]),
                })
            recognizer.reset(st["stream"])
            st["seg_start"] = None
            st["last_partial"] = ""
            st["seg_pcm"] = bytearray()

        while True:
            cmd = self._queue.get()
            kind = cmd[0]
            try:
                if kind == "close":
                    break

                if kind == "start":
                    _, run, offset, specs = cmd
                    t0 = time.monotonic()
                    if recognizer is None:
                        recognizer = build_default_recognizer(self._models_dir, self._factory)
                        warm = recognizer.create_stream()
                        warm.accept_waveform(config.SAMPLE_RATE, np.zeros(config.SAMPLE_RATE, dtype=np.float32))
                        while recognizer.is_ready(warm):
                            recognizer.decode_stream(warm)
                        recognizer.reset(warm)
                        self._emit({"type": "loaded", "run": run, "seconds": round(time.monotonic() - t0, 2)})
                    lanes.clear()
                    active_run = run
                    for key, spk in specs:
                        if key not in lanes:
                            lanes[key] = make_state(spk, offset, run, key)
                    self._start_evt.set()
                    continue

                if kind == "add_lane":
                    _, key, speaker, clock_offset = cmd
                    if active_run is None:
                        continue
                    if key not in lanes:
                        lanes[key] = make_state(speaker, clock_offset, active_run, key)
                    elif speaker and lanes[key]["speaker"] != speaker:
                        lanes[key]["speaker"] = speaker
                    continue

                if kind == "remove_lane":
                    _, key = cmd
                    st = lanes.pop(key, None)
                    with self._lock:
                        self._lane_pending.pop(key, None)
                    if st is not None and recognizer is not None:
                        stream = st["stream"]
                        while recognizer.is_ready(stream):
                            recognizer.decode_stream(stream)
                        emit_final(st, st["seg_start"] if st["seg_start"] is not None else max(0.0, st["clock"] - 0.5), st["clock"])
                    continue

                if kind == "feed":
                    _, run, key, pcm = cmd
                    with self._lock:
                        self._lane_pending[key] = max(0, self._lane_pending.get(key, 0) - 1)
                    st = lanes.get(key)
                    if st is None:
                        continue
                    if run != active_run or st["run"] != run or recognizer is None:
                        continue
                    stream = st["stream"]
                    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                    frame_start = st["clock"]
                    st["clock"] += len(samples) / config.SAMPLE_RATE
                    st["seg_pcm"].extend(pcm)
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
                                "speaker": st["speaker"],
                                "lane_key": st.get("lane_key") or "",
                                "source_fixed_speaker": True,
                                "text": text,
                                "t0": round(st["seg_start"] if st["seg_start"] is not None else frame_start, 3),
                                "t1": round(st["clock"], 3),
                                "pcm": bytes(st["seg_pcm"]),
                            })
                        recognizer.reset(stream)
                        st["seg_start"] = None
                        st["last_partial"] = ""
                        st["seg_pcm"] = bytearray()
                    else:
                        if text and st["seg_start"] is None:
                            st["seg_start"] = frame_start
                        if not text and st["seg_start"] is None:
                            max_pre = config.FRAME_BYTES * 25
                            if len(st["seg_pcm"]) > max_pre:
                                del st["seg_pcm"][: len(st["seg_pcm"]) - max_pre]
                        if text != st["last_partial"]:
                            st["last_partial"] = text
                            self._emit({
                                "type": "partial",
                                "run": run,
                                "speaker": st["speaker"],
                                "text": text,
                                "t0": round(st["seg_start"] if st["seg_start"] is not None else frame_start, 3),
                                "t1": round(st["clock"], 3),
                            })
                    continue

                if kind == "stop":
                    _, run, finalize = cmd
                    try:
                        for key in list(lanes.keys()):
                            st = lanes[key]
                            try:
                                if run == active_run and st["run"] == run and recognizer is not None:
                                    stream = st["stream"]
                                    if finalize:
                                        stream.accept_waveform(config.SAMPLE_RATE, np.zeros(pad_samples, dtype=np.float32))
                                        st["clock"] += pad_sec
                                        stream.input_finished()
                                        while recognizer.is_ready(stream):
                                            recognizer.decode_stream(stream)
                                        emit_final(
                                            st,
                                            st["seg_start"] if st["seg_start"] is not None else max(0.0, st["clock"] - pad_sec),
                                            st["clock"],
                                        )
                            except Exception as lane_exc:
                                self._emit({"type": "error", "message": str(lane_exc), "stage": "feed", "run": run})
                    finally:
                        lanes.clear()
                        active_run = None
                        self._emit({"type": "ended", "run": run})
                    continue

            except Exception as exc:
                if kind in ("start", "stop"):
                    lanes.clear()
                    active_run = None
                    self._emit({"type": "error", "message": str(exc), "stage": kind, "run": run})
                    if kind == "stop":
                        self._emit({"type": "ended", "run": run})
                elif kind in ("feed", "remove_lane"):
                    now = time.monotonic()
                    if now - last_feed_err_at >= 5.0:
                        last_feed_err_at = now
                        self._emit({"type": "error", "message": str(exc), "stage": "feed"})
                if kind == "start":
                    self._start_error = str(exc)
                    self._start_evt.set()

        lanes.clear()
        recognizer = None
