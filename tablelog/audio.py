"""音频采集与预处理：麦克风、WASAPI 系统环回、内置示例、外部 PCM 流（Oopz）。

统一输出 16 kHz 单声道 PCM16LE 的 20 ms 帧（640 字节）。
设备不接受 16 kHz 或单声道时，按 采样率 × 声道数 降级矩阵重试并流式重采样。
音频只在内存中流转，绝不写磁盘。
"""

from __future__ import annotations

import math
import queue
import threading
import time
import warnings
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from . import config

FrameFn = Callable[[bytes], None]
LevelFn = Callable[[float], None]
ErrorFn = Callable[[str], None]
FinishedFn = Callable[[], None]

try:
    import soundcard as _sc  # type: ignore

    _HAS_SOUNDCARD = True
except Exception:
    _sc = None  # type: ignore
    _HAS_SOUNDCARD = False


def demo_device_list() -> list[dict]:
    """内置示例始终可用，不依赖声卡或 soundcard 库。"""
    out = []
    for d in config.DEMO_DEVICES:
        if Path(d["path"]).is_file():
            item = {k: v for k, v in d.items() if k != "path"}
            out.append(item)
    return out


def list_devices() -> list[dict]:
    """枚举麦克风与系统环回（WASAPI loopback）以及内置示例。可能耗时 100ms+，调用方应放线程池。"""
    devices: list[dict] = []
    if _HAS_SOUNDCARD:
        default_mic_id = None
        default_spk_name = None
        try:
            m = _sc.default_microphone()
            default_mic_id = m.id if m is not None else None
        except Exception:
            pass
        try:
            s = _sc.default_speaker()
            default_spk_name = s.name if s is not None else None
        except Exception:
            pass
        mics: list[dict] = []
        loops: list[dict] = []
        try:
            all_mics = _sc.all_microphones(include_loopback=True)
        except Exception:
            all_mics = []
        for m in all_mics:
            try:
                is_loop = bool(getattr(m, "isloopback", False))
                item = {
                    "id": str(m.id),
                    "name": str(m.name),
                    "kind": "loopback" if is_loop else "mic",
                    "channels": int(getattr(m, "channels", 1) or 1),
                    "is_default": (
                        bool(default_spk_name and m.name == default_spk_name)
                        if is_loop
                        else bool(default_mic_id and m.id == default_mic_id)
                    ),
                }
            except Exception:
                continue
            (loops if is_loop else mics).append(item)
        mics.sort(key=lambda d: (not d["is_default"], d["name"].lower()))
        loops.sort(key=lambda d: (not d["is_default"], d["name"].lower()))
        devices.extend(mics)
        devices.extend(loops)
    devices.extend(demo_device_list())
    return devices


def default_device_id() -> str:
    try:
        for d in list_devices():
            if d["kind"] == "mic" and d["is_default"]:
                return d["id"]
        for d in list_devices():
            if d["kind"] == "mic":
                return d["id"]
    except Exception:
        pass
    demos = demo_device_list()
    return demos[0]["id"] if demos else ""


class StreamingResampler:
    """流式线性重采样（跨块相位连续），把任意采样率单声道 float32 转为目标采样率。"""

    def __init__(self, rate_in: int, rate_out: int = config.SAMPLE_RATE) -> None:
        self.rate_in = int(rate_in)
        self.rate_out = int(rate_out)
        self.ratio = self.rate_in / self.rate_out
        self._prev_last: float | None = None
        self._next_pos = 0.0  # 下一个输出点在「拼接上一尾样本后的逻辑坐标系」中的位置
        self._abs_offset = 0  # 当前输入块在全局输入流中的起始样本下标（以原始流为坐标）

    def process(self, chunk: np.ndarray) -> np.ndarray:
        x = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        if self.rate_in == self.rate_out:
            return x
        if self._prev_last is None:
            joined = x
            logical_start = self._abs_offset
        else:
            joined = np.concatenate(([self._prev_last], x))
            logical_start = self._abs_offset - 1
        self._prev_last = float(x[-1])
        self._abs_offset += x.size

        # joined[0] 位于 logical_start，joined[-1] 位于 logical_start + len(joined) - 1
        last_pos = logical_start + len(joined) - 1
        if self._next_pos < logical_start:
            self._next_pos = logical_start
        if self._next_pos > last_pos:
            return np.zeros(0, dtype=np.float32)
        count = int(math.floor((last_pos - self._next_pos) / self.ratio + 1e-9)) + 1
        if count <= 0:
            return np.zeros(0, dtype=np.float32)
        positions = self._next_pos + np.arange(count, dtype=np.float64) * self.ratio
        rel = positions - logical_start
        out = np.interp(rel, np.arange(len(joined), dtype=np.float64), joined).astype(np.float32)
        self._next_pos = float(self._next_pos + count * self.ratio)
        return out


class FramePacker:
    """把任意长度的 float32 样本流打包成严格 320 样本（640 字节）的 PCM16LE 帧。"""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, samples: np.ndarray) -> list[bytes]:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return []
        pcm = np.clip(np.round(arr * 32767.0), -32768, 32767).astype("<i2").tobytes()
        self._buf.extend(pcm)
        frames: list[bytes] = []
        fb = config.FRAME_BYTES
        while len(self._buf) >= fb:
            frames.append(bytes(self._buf[:fb]))
            del self._buf[:fb]
        return frames


def pcm_level_and_energy(pcm: bytes) -> tuple[float, float, float]:
    """返回 (0..1 音量条电平, RMS, 峰值绝对值)。RMS/Peak 用于静音守望。"""
    if not pcm:
        return 0.0, 0.0, 0.0
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if x.size == 0:
        return 0.0, 0.0, 0.0
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    peak = float(np.max(np.abs(x)))
    if rms <= 1e-6:
        return 0.0, rms, peak
    db = 20.0 * math.log10(rms)
    ui = min(1.0, max(0.0, (db + 55.0) / 55.0))
    return ui, rms, peak


def is_audible(rms: float, peak: float) -> bool:
    return rms >= config.SILENCE_RMS_THRESHOLD or peak >= config.SILENCE_PEAK_THRESHOLD


def _resolve_soundcard_device(device_id: str):
    if not _HAS_SOUNDCARD:
        raise RuntimeError("未安装 soundcard 录音库，无法使用麦克风/系统声音内录")
    all_mics = _sc.all_microphones(include_loopback=True)
    for m in all_mics:
        if str(m.id) == str(device_id):
            return m
    for m in all_mics:
        if str(m.name) == str(device_id):
            return m
    raise RuntimeError(f"找不到录音设备（可能已被拔出）：{device_id}")


class BaseCapture(threading.Thread):
    """采集线程基类：stop() 线程安全，崩溃通过 on_error 回调上报，不影响主服务。"""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self._stop_evt = threading.Event()

    def stop(self) -> None:
        self._stop_evt.set()


class SoundcardCapture(BaseCapture):
    """麦克风或系统声音内录（WASAPI loopback），自动降级采样率与声道数。"""

    def __init__(self, device_id: str, on_frame: FrameFn, on_level: LevelFn | None = None,
                 on_error: ErrorFn | None = None, should_pause: Callable[[], bool] | None = None) -> None:
        super().__init__()
        self.name = "tablelog-capture"
        self._device_id = device_id
        self._on_frame = on_frame
        self._on_level = on_level
        self._on_error = on_error
        self._should_pause = should_pause or (lambda: False)

    def run(self) -> None:
        rec = None
        try:
            mic = _resolve_soundcard_device(self._device_id)
            native_rate = int(getattr(mic, "default_samplerate", 0) or 0)
            native_ch = int(getattr(mic, "channels", 2) or 2)
            rate_cands: list[int] = []
            for r in (config.SAMPLE_RATE, native_rate, 48000, 44100, 32000):
                if r and r > 0 and r not in rate_cands:
                    rate_cands.append(r)
            ch_cands: list[int] = []
            for c in (1, 2, native_ch):
                if c and c > 0 and c not in ch_cands:
                    ch_cands.append(c)
            last_exc: Exception | None = None
            rate, ch = config.SAMPLE_RATE, 1
            for c in ch_cands:
                for r in rate_cands:
                    if self._stop_evt.is_set():
                        return
                    try:
                        rec = mic.recorder(samplerate=r, channels=c)
                        rec.__enter__()
                        rate, ch = r, c
                        break
                    except Exception as exc:
                        last_exc = exc
                        rec = None
                if rec is not None:
                    break
            if rec is None:
                raise RuntimeError(f"无法打开录音设备（已尝试多种采样率/声道组合）：{last_exc}")

            resampler = StreamingResampler(rate, config.SAMPLE_RATE) if rate != config.SAMPLE_RATE else None
            packer = FramePacker()
            in_block = max(160, int(round(rate * config.FRAME_MS / 1000.0)))
            last_level_at = 0.0
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                while not self._stop_evt.is_set():
                    data = rec.record(numframes=in_block)
                    arr = np.asarray(data, dtype=np.float32)
                    if arr.ndim > 1:
                        arr = arr.mean(axis=1)
                    out = resampler.process(arr) if resampler is not None else arr
                    frames = packer.feed(out)
                    now = time.monotonic()
                    if not frames:
                        continue
                    for pcm in frames:
                        if self._stop_evt.is_set():
                            break
                        if self._should_pause():
                            continue
                        self._on_frame(pcm)
                    if self._on_level and now - last_level_at >= 0.1:
                        last_level_at = now
                        ui, _, _ = pcm_level_and_energy(frames[-1])
                        self._on_level(0.0 if self._should_pause() else ui)
        except Exception as exc:
            if self._on_error is not None and not self._stop_evt.is_set():
                self._on_error(str(exc))
        finally:
            if rec is not None:
                try:
                    rec.__exit__(None, None, None)
                except Exception:
                    pass


class DemoPlayback(BaseCapture):
    """内置示例回放：按实时节奏（或指定倍速）喂 20 ms 帧，暂停时冻结进度。"""

    def __init__(self, wav_path: Path, on_frame: FrameFn, on_level: LevelFn | None = None,
                 on_error: ErrorFn | None = None, on_finished: FinishedFn | None = None,
                 should_pause: Callable[[], bool] | None = None, speed: float = 1.0) -> None:
        super().__init__()
        self.name = "tablelog-demo"
        self._wav_path = Path(wav_path)
        self._on_frame = on_frame
        self._on_level = on_level
        self._on_error = on_error
        self._on_finished = on_finished
        self._should_pause = should_pause or (lambda: False)
        self._speed = max(0.5, min(4.0, float(speed or 1.0)))

    def run(self) -> None:
        try:
            x, rate = read_demo_wav(self._wav_path)
            samples = resample_array(x, rate)
            total = len(samples)
            pos = 0
            frame_s = config.FRAME_SAMPLES
            started = time.monotonic()
            frames_sent = 0
            last_level_at = 0.0
            while not self._stop_evt.is_set() and pos < total:
                if self._should_pause():
                    self._stop_evt.wait(0.02)
                    started += 0.02
                    continue
                end = min(pos + frame_s, total)
                chunk = samples[pos:end]
                if len(chunk) < frame_s:
                    chunk = np.pad(chunk, (0, frame_s - len(chunk)))
                pcm = np.clip(chunk * 32767.0, -32768, 32767).astype("<i2").tobytes()
                self._on_frame(pcm)
                frames_sent += 1
                pos += frame_s
                now = time.monotonic()
                if self._on_level and now - last_level_at >= 0.1:
                    last_level_at = now
                    ui, _, _ = pcm_level_and_energy(pcm)
                    self._on_level(ui)
                if self._speed >= 0.99:
                    target = started + frames_sent * (config.FRAME_MS / 1000.0) / self._speed
                    delay = target - time.monotonic()
                    if delay > 0:
                        self._stop_evt.wait(delay)
                else:
                    self._stop_evt.wait((config.FRAME_MS / 1000.0) / self._speed)
            if not self._stop_evt.is_set() and self._on_finished is not None:
                self._on_finished()
        except Exception as exc:
            if self._on_error is not None and not self._stop_evt.is_set():
                self._on_error(str(exc))


def read_demo_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        if w.getsampwidth() != 2:
            raise RuntimeError("示例 WAV 必须为 16-bit PCM")
        raw = w.readframes(w.getnframes())
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


def resample_array(x: np.ndarray, rate_in: int) -> np.ndarray:
    if rate_in == config.SAMPLE_RATE:
        return x.astype(np.float32)
    rs = StreamingResampler(rate_in, config.SAMPLE_RATE)
    out = rs.process(x)
    n_expected = int(round(len(x) * config.SAMPLE_RATE / rate_in))
    if len(out) < n_expected and len(out) > 0:
        extra = np.full(n_expected - len(out), out[-1], dtype=np.float32)
        out = np.concatenate([out, extra[: n_expected - len(out)]])
    return out[:n_expected] if n_expected > 0 else out


class QueueCapture(BaseCapture):
    """从外部回调源（如 Oopz 按人队列）拉取 PCM16LE 字节并切成 20 ms 帧。"""

    def __init__(self, pull_fn: Callable[[int], bytes], on_frame: FrameFn,
                 on_level: LevelFn | None = None, on_error: ErrorFn | None = None,
                 should_pause: Callable[[], bool] | None = None) -> None:
        super().__init__()
        self.name = "tablelog-queue-capture"
        self._pull_fn = pull_fn  # pull_fn(max_bytes) -> bytes（非阻塞或短阻塞）
        self._on_frame = on_frame
        self._on_level = on_level
        self._on_error = on_error
        self._should_pause = should_pause or (lambda: False)

    def run(self) -> None:
        try:
            buf = bytearray()
            last_level_at = 0.0
            while not self._stop_evt.is_set():
                if self._should_pause():
                    self._stop_evt.wait(0.02)
                    continue
                try:
                    more = self._pull_fn(config.FRAME_BYTES * 25)
                    if more:
                        # 限制缓冲上限 2 秒，避免积压导致字幕延迟越来越大
                        if len(buf) + len(more) > config.FRAME_BYTES * 100:
                            drop = len(buf) + len(more) - config.FRAME_BYTES * 100
                            del buf[:drop]
                        buf.extend(more)
                except Exception:
                    pass
                while len(buf) >= config.FRAME_BYTES and not self._stop_evt.is_set():
                    if self._should_pause():
                        break
                    pcm = bytes(buf[:config.FRAME_BYTES])
                    del buf[:config.FRAME_BYTES]
                    self._on_frame(pcm)
                    now = time.monotonic()
                    if self._on_level and now - last_level_at >= 0.1:
                        last_level_at = now
                        ui, _, _ = pcm_level_and_energy(pcm)
                        self._on_level(ui)
                if len(buf) < config.FRAME_BYTES:
                    self._stop_evt.wait(0.02)
        except Exception as exc:
            if self._on_error is not None and not self._stop_evt.is_set():
                self._on_error(str(exc))


class CadenceCapture(BaseCapture):
    """按 20 ms 节拍输出严格 640B 帧，内部用字节缓冲跨块攒帧，绝不截尾丢样。

    frame_source() 可返回任意长度的 PCM16LE 字节（网络包常为 680B / 3200B 等非整帧大小）：
    - 每次拉取都全部保留在内部字节缓冲中，多余字节留给后续节拍，绝不截断丢弃；
    - 队列短暂未到时最多让路 3 拍（60 ms）等数据补齐，避免把正常抖动变成插入静音；
    - 连续无数据超过 60 ms 才输出零帧，保证长静音仍能触发 ASR 静音端点；
    - 缓冲上限 2 秒，积压超限时丢最旧字节保实时。
    """

    def __init__(self, frame_source: Callable[[], bytes], on_frame: FrameFn,
                 on_level: LevelFn | None = None, on_error: ErrorFn | None = None,
                 should_pause: Callable[[], bool] | None = None) -> None:
        super().__init__()
        self.name = "tablelog-cadence"
        self._source = frame_source
        self._on_frame = on_frame
        self._on_level = on_level
        self._on_error = on_error
        self._should_pause = should_pause or (lambda: False)

    def run(self) -> None:
        try:
            next_tick = time.monotonic()
            last_level = 0.0
            fb = config.FRAME_BYTES
            max_buf = fb * 100
            buf = bytearray()
            underrun_ticks = 0
            step_s = config.FRAME_MS / 1000.0
            while not self._stop_evt.is_set():
                if self._should_pause():
                    self._stop_evt.wait(0.02)
                    next_tick += 0.02
                    underrun_ticks = 0
                    continue
                raw_chunk = self._source() or b""
                if raw_chunk:
                    buf.extend(raw_chunk)
                    if len(buf) > max_buf:
                        del buf[: len(buf) - max_buf]

                emitted: bytes | None = None
                if len(buf) >= fb:
                    emitted = bytes(buf[:fb])
                    del buf[:fb]
                    underrun_ticks = 0
                elif raw_chunk:
                    # 刚有新字节但还凑不齐一帧：再等一拍，不切零缝
                    underrun_ticks = 0
                else:
                    underrun_ticks += 1
                    if underrun_ticks >= 3:
                        # 持续无声：补零帧驱动 ASR 静音端点；残余半帧一并并入该帧消费掉
                        have = len(buf)
                        emitted = bytes(buf) + b"\x00" * (fb - have)
                        buf.clear()

                if emitted is not None:
                    self._on_frame(emitted)
                    now = time.monotonic()
                    if self._on_level and now - last_level >= 0.1:
                        last_level = now
                        ui, _, _ = pcm_level_and_energy(emitted)
                        self._on_level(ui)

                next_tick += step_s
                wait = next_tick - time.monotonic()
                if wait > 0:
                    self._stop_evt.wait(wait)
                elif wait < -0.2:
                    next_tick = time.monotonic()  # 卡顿后重新对齐节拍，避免追帧风暴
        except Exception as exc:
            if self._on_error and not self._stop_evt.is_set():
                self._on_error(str(exc))


def mix_pcm_frames(frames: list[bytes | None], gains: list[float] | None = None) -> bytes:
    """把若干路 16 kHz PCM16LE 帧逐样本相加混成严格 640B 的一帧（不足补零，防削顶限幅）。"""
    n = config.FRAME_SAMPLES
    if gains is None:
        gains = [1.0] * len(frames)
    acc = np.zeros(n, dtype=np.float32)
    for pcm, g in zip(frames, gains):
        if not pcm or not g:
            continue
        arr = np.frombuffer(pcm[: config.FRAME_BYTES], dtype="<i2").astype(np.float32)
        if arr.size < n:
            arr = np.pad(arr, (0, n - arr.size))
        acc[:n] += arr[:n] * float(g)
    return np.clip(np.round(acc), -32768, 32767).astype("<i2").tobytes()


class DualMixCapture(BaseCapture):
    """双路混音采集器：把两路独立 20ms 帧来源（如 Oopz/内录远端语音 + 本机麦克风）按节拍对齐混成一路。

    - 子采集器通过 ``push_a`` / ``push_b`` 回调把各自切好的 640B 帧推入有界队列；
    - 混音线程按 20ms 固定节拍各取一帧相加，任一路暂时缺帧时用零帧补齐，不中断 ASR 连续节拍；
    - 单路队列超过 ``max_lag_frames``（默认 15 帧 = 300ms）时丢弃最旧帧保实时，避免延迟越积越大；
    - 暂停时清空两路队列、不出帧，恢复时不回放暂停期间积压的旧声音。
    """

    def __init__(self, on_frame: FrameFn, on_level: LevelFn | None = None,
                 on_error: ErrorFn | None = None, should_pause: Callable[[], bool] | None = None,
                 gain_a: float = 1.0, gain_b: float = 1.0, max_lag_frames: int = 15) -> None:
        super().__init__()
        self.name = "tablelog-dualmix"
        self._on_frame = on_frame
        self._on_level = on_level
        self._on_error = on_error
        self._should_pause = should_pause or (lambda: False)
        self._gain_a = float(gain_a)
        self._gain_b = float(gain_b)
        self._max_lag = max(1, int(max_lag_frames))
        self._q_a: queue.Queue = queue.Queue(maxsize=60)
        self._q_b: queue.Queue = queue.Queue(maxsize=60)
        self._caps: tuple = ()
        self._err_lock = threading.Lock()

    def attach(self, cap_a, cap_b) -> None:
        self._caps = (cap_a, cap_b)

    def _push(self, q: queue.Queue, pcm: bytes) -> None:
        if not pcm or self._stop_evt.is_set() or self._should_pause():
            return
        b = bytes(pcm)
        try:
            q.put_nowait(b)
        except queue.Full:
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(b)
            except Exception:
                pass

    def push_a(self, pcm: bytes) -> None:
        self._push(self._q_a, pcm)

    def push_b(self, pcm: bytes) -> None:
        self._push(self._q_b, pcm)

    def report_error(self, msg: str) -> None:
        if self._on_error is not None and not self._stop_evt.is_set():
            self._on_error(f"双路混采子来源异常：{msg}")

    def _drain(self) -> None:
        for q in (self._q_a, self._q_b):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    @staticmethod
    def _pop_one(q: queue.Queue, max_lag: int) -> bytes | None:
        item: bytes | None = None
        # 每次最多丢掉积压超出的最旧帧，取出最新一帧以对齐节拍
        budget = max(4, max_lag + 4)
        while budget > 0:
            budget -= 1
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if q.qsize() >= max_lag:
                continue
            break
        return item

    def run(self) -> None:
        cap_a, cap_b = self._caps if len(self._caps) == 2 else (None, None)
        started: list = []
        try:
            for c in (cap_a, cap_b):
                if c is not None:
                    c.start()
                    started.append(c)
        except Exception as exc:
            self.report_error(str(exc))
            self.stop()
            return

        step_s = config.FRAME_MS / 1000.0
        next_tick = time.monotonic()
        last_level = 0.0
        try:
            while not self._stop_evt.is_set():
                if self._should_pause():
                    self._drain()
                    next_tick = time.monotonic()
                    self._stop_evt.wait(0.02)
                    continue
                fa = self._pop_one(self._q_a, self._max_lag)
                fb = self._pop_one(self._q_b, self._max_lag)
                pcm = mix_pcm_frames([fa, fb], [self._gain_a, self._gain_b])
                self._on_frame(pcm)
                now = time.monotonic()
                if self._on_level and now - last_level >= 0.1:
                    last_level = now
                    ui, _, _ = pcm_level_and_energy(pcm)
                    self._on_level(ui)

                next_tick += step_s
                wait = next_tick - time.monotonic()
                if wait > 0:
                    self._stop_evt.wait(wait)
                elif wait < -0.2:
                    next_tick = time.monotonic()
        except Exception as exc:
            self.report_error(str(exc))
        finally:
            for c in started:
                try:
                    c.stop()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop_evt.set()
        for c in self._caps:
            try:
                c.stop()
            except Exception:
                pass
        for c in self._caps:
            try:
                if c is not threading.current_thread():
                    c.join(timeout=1.5)
            except Exception:
                pass
        self._drain()


class ParallelLaneCapture(BaseCapture):
    """Oopz 按人分轨采集器：按 20ms 节拍为每位成员从各自队列切出独立 640B 帧（不混音）。

    - 每位成员一条字节缓冲，节奏与 CadenceCapture 对齐（网络抖动不动插零、持续无声补零驱动端点）；
      这样每位成员的识别时钟都随墙钟推进，不同人的段落时间戳可直接比较合并；
    - 每 0.5s 同步一次频道成员：新进成员回调 `on_lane_open(key, name)`，离开成员回调 `on_lane_close(key)`；
      成员昵称更新时通过重复 `on_lane_open` 把新名字同步给识别层；
    - 暂停时排空各队列积压、不出帧，恢复后不回放暂停期旧声音；
    - 可选挂载一路本机麦克风子采集（机主独立声道），随本采集器一起启停与暂停。
    """

    def __init__(self, list_sources: Callable[[], dict[str, str]],
                 pull_source: Callable[[str, int], bytes],
                 on_lane_frame: Callable[[str, bytes], None],
                 on_lane_open: Callable[[str, str], None],
                 on_lane_close: Callable[[str], None],
                 on_level: LevelFn | None = None, on_error: ErrorFn | None = None,
                 should_pause: Callable[[], bool] | None = None,
                 on_tick: Callable[[dict[str, bytes]], None] | None = None) -> None:
        super().__init__()
        self.name = "tablelog-parallel-lanes"
        self._list_sources = list_sources
        self._pull_source = pull_source
        self._on_lane_frame = on_lane_frame
        self._on_lane_open = on_lane_open
        self._on_lane_close = on_lane_close
        self._on_level = on_level
        self._on_error = on_error
        self._should_pause = should_pause or (lambda: False)
        self._on_tick = on_tick
        self._mic_cap = None

    def attach_mic(self, mic_cap) -> None:
        self._mic_cap = mic_cap

    def stop(self) -> None:
        self._stop_evt.set()
        if self._mic_cap is not None:
            try:
                self._mic_cap.stop()
                if hasattr(self._mic_cap, "join"):
                    self._mic_cap.join(timeout=1.5)
            except Exception:
                pass

    def run(self) -> None:
        if self._mic_cap is not None:
            try:
                self._mic_cap.start()
            except Exception as exc:
                if self._on_error:
                    self._on_error(f"机主麦克风启动失败：{exc}")
                self.stop()
                return
        try:
            fb = config.FRAME_BYTES
            max_buf = fb * 100  # 2 秒上限
            step_s = config.FRAME_MS / 1000.0
            bufs: dict[str, bytearray] = {}
            underrun: dict[str, int] = {}
            last_names: dict[str, str] = {}
            next_tick = time.monotonic()
            last_sync = 0.0
            last_level = 0.0

            while not self._stop_evt.is_set():
                if self._should_pause():
                    for k in list(bufs.keys()):
                        bufs[k].clear()
                        underrun[k] = 0
                    # 尽量排空桥下积压的旧音频，避免恢复时把暂停前的旧话回放出来
                    for k in list(bufs.keys()):
                        for _ in range(4):
                            try:
                                got = self._pull_source(k, fb * 100)
                            except Exception:
                                break
                            if not got:
                                break
                    next_tick = time.monotonic()
                    self._stop_evt.wait(0.02)
                    continue

                now = time.monotonic()
                if last_sync == 0.0 or now - last_sync >= 0.5:
                    last_sync = now
                    try:
                        sources = dict(self._list_sources() or {})
                    except Exception:
                        sources = {}
                    for k, name in sources.items():
                        if k not in bufs:
                            bufs[k] = bytearray()
                            underrun[k] = 0
                            try:
                                self._on_lane_open(k, name)
                            except Exception:
                                pass
                            last_names[k] = name
                        elif name and name != last_names.get(k):
                            last_names[k] = name
                            try:
                                self._on_lane_open(k, name)
                            except Exception:
                                pass
                    for k in list(bufs.keys()):
                        if k not in sources:
                            try:
                                self._on_lane_close(k)
                            except Exception:
                                pass
                            bufs.pop(k, None)
                            underrun.pop(k, None)
                            last_names.pop(k, None)

                max_ui = 0.0
                tick_frames: dict[str, bytes] = {}
                for k, buf in list(bufs.items()):
                    more = b""
                    try:
                        more = self._pull_source(k, fb * 2) or b""
                    except Exception:
                        more = b""
                    if more:
                        buf.extend(more)
                        if len(buf) > max_buf:
                            del buf[: len(buf) - max_buf]

                    emitted: bytes | None = None
                    if len(buf) >= fb:
                        emitted = bytes(buf[:fb])
                        del buf[:fb]
                        underrun[k] = 0
                    elif more:
                        underrun[k] = 0
                    else:
                        underrun[k] = underrun.get(k, 0) + 1
                        if underrun[k] >= 3:
                            have = len(buf)
                            emitted = bytes(buf) + b"\x00" * (fb - have)
                            buf.clear()

                    if emitted is not None and not self._stop_evt.is_set():
                        tick_frames[k] = emitted
                        try:
                            self._on_lane_frame(k, emitted)
                        except Exception:
                            pass
                        ui, _, _ = pcm_level_and_energy(emitted)
                        if ui > max_ui:
                            max_ui = ui

                if self._on_tick and not self._stop_evt.is_set():
                    try:
                        self._on_tick(tick_frames)
                    except Exception:
                        pass

                if self._on_level and time.monotonic() - last_level >= 0.1:
                    last_level = time.monotonic()
                    self._on_level(max_ui)

                next_tick += step_s
                wait = next_tick - time.monotonic()
                if wait > 0:
                    self._stop_evt.wait(wait)
                elif wait < -0.2:
                    next_tick = time.monotonic()
        except Exception as exc:
            if self._on_error and not self._stop_evt.is_set():
                self._on_error(str(exc))
        finally:
            if self._mic_cap is not None:
                try:
                    self._mic_cap.stop()
                except Exception:
                    pass
