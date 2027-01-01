"""生成两套内置示例音频（离线生成一次，作为只读资源入库）。

1. assets/demo_trpg.wav：用 Windows 自带 SAPI5 合成一段跑团对白：
   - 守秘人（中文 Huihui）：包含「侦查检定」等触发词；
   - 调查员（英文 Zira）：英文句子包含 roll / d100 / sanity，清晰稳定且命中标签。
2. assets/demo_bilingual_human.wav：由 tests/fixtures/0.wav 与 1/2/3.wav（sherpa-onnx
   官方测试音频，Apache-2.0，真人中英混说）拼接，包含两位真实说话人，便于验证声纹区分度。

重新生成：.venv\\Scripts\\python tools/build_demo_audio.py
"""

from __future__ import annotations

import os
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "assets"
FIXTURES = ROOT / "tests" / "fixtures"
SAMPLE_RATE = 16000
GAP_SECONDS = 1.35


def read_wav_mono(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        if width != 2:
            raise RuntimeError(f"{path} 不是 16-bit PCM")
        raw = w.readframes(w.getnframes())
    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        x = x.reshape(-1, channels).mean(axis=1)
    return x, rate


def resample_linear(x: np.ndarray, rate_in: int, rate_out: int = SAMPLE_RATE) -> np.ndarray:
    if rate_in == rate_out or x.size == 0:
        return x.astype(np.float32)
    n_out = int(round(len(x) * rate_out / rate_in))
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    return np.interp(np.linspace(0, len(x) - 1, n_out), np.arange(len(x)), x).astype(np.float32)


def write_wav(path: Path, x: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(np.round(x * 32768.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())
    print(f"写入 {path}：{len(pcm) / SAMPLE_RATE:.1f} 秒")


def concat(parts: list[np.ndarray], gap_seconds: float = GAP_SECONDS) -> np.ndarray:
    gap = np.zeros(int(SAMPLE_RATE * gap_seconds), dtype=np.float32)
    out: list[np.ndarray] = []
    for i, p in enumerate(parts):
        if i:
            out.append(gap)
        out.append(p)
    # 开头留 0.5s、结尾留 1.6s 静音，保证端点稳定切句
    return np.concatenate([np.zeros(SAMPLE_RATE // 2, dtype=np.float32), *out, np.zeros(int(SAMPLE_RATE * 1.6), dtype=np.float32)])


def build_trpg_demo() -> None:
    import win32com.client  # pywin32，Windows 自带

    tts = win32com.client.Dispatch("SAPI.SpVoice")
    tokens = tts.GetVoices()
    if tokens.Count < 2:
        raise RuntimeError("需要本机至少安装中英文两个 SAPI5 语音（Windows 默认自带）")

    lines = [
        # (voice_index, rate, text)
        (0, 0, "欢迎来到雾港。现在请大家过一个侦查检定。"),
        (1, 0, "I will roll a d one hundred for spot hidden. Twenty three, success!"),
        (0, 0, "桌上有一封潮湿的信，先过一个幸运骰子决定谁先看到。"),
        (1, 0, "My sanity dropped after reading it. I feel madness creeping in."),
        (0, 0, "门外传来脚步声，先过一次闪避检定，决定谁先行动。"),
    ]
    clips: list[np.ndarray] = []
    for vi, rate, text in lines:
        tts.Voice = tokens.Item(vi)
        tts.Rate = rate
        fd, tmp_name = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        stream.Open(tmp_name, 3)  # SSFMCreateForWrite
        tts.AudioOutputStream = stream
        tts.Speak(text)
        stream.Close()
        tts.AudioOutputStream = None
        x, sr = read_wav_mono(Path(tmp_name))
        os.unlink(tmp_name)
        clips.append(resample_linear(x, sr))
    write_wav(OUT_DIR / "demo_trpg.wav", concat(clips))


def build_human_demo() -> None:
    files = ["0.wav", "1.wav", "2.wav", "3.wav"]
    clips: list[np.ndarray] = []
    for name in files:
        x, sr = read_wav_mono(FIXTURES / name)
        clips.append(resample_linear(x, sr))
    write_wav(OUT_DIR / "demo_bilingual_human.wav", concat(clips))


if __name__ == "__main__":
    build_trpg_demo()
    build_human_demo()
