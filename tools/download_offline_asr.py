"""下载「离线精修重转」所需的 Qwen3-ASR-1.7B int8 ONNX 模型与 Silero VAD 模型。

    .venv/Scripts/python.exe tools/download_offline_asr.py

模型默认保存到项目根目录 models_offline/（不入 git，也不会被打进默认便携包）。
全部文件下载后均按精确字节数校验，重复运行自动跳过已下载文件。
"""
from __future__ import annotations

import argparse
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tablelog.retranscribe import MODEL_DIR, VAD_MODEL_PATH, VAD_SIZE

QWEN_REPO = "https://www.modelscope.cn/models/zengshuishui/Qwen3-ASR-onnx/resolve/master"
_REMOTE_PATHS = {
    "conv_frontend.onnx": "model_1.7B/conv_frontend.onnx",
    "encoder.int8.onnx": "model_1.7B/encoder.int8.onnx",
    "decoder.int8.onnx": "model_1.7B/decoder.int8.onnx",
    "tokenizer/vocab.json": "tokenizer/vocab.json",
    "tokenizer/merges.txt": "tokenizer/merges.txt",
    "tokenizer/tokenizer_config.json": "tokenizer/tokenizer_config.json",
}

VAD_URLS = [
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
    "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
    "https://hf-mirror.com/onnx-community/silero-vad/resolve/main/onnx/model.onnx",  # 备用镜像若大小不同会在校验报错
]


def offline_files_status(model_dir: Path | None = None, vad_path: Path | None = None) -> dict:
    """快速检查离线模型文件是否齐全（只比字节数，不读大文件，毫秒级完成）。"""
    mdir = Path(model_dir or MODEL_DIR)
    vpath = Path(vad_path or VAD_MODEL_PATH)
    missing: list[str] = []
    total_expected = 0
    present_bytes = 0
    for rel, size, _ in QWEN_FILES:
        total_expected += size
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
        "model_dir": str(mdir),
        "expected_mb": round(total_expected / 1048576, 1),
        "present_mb": round(present_bytes / 1048576, 1),
    }


def download_file(dest: Path, size: int, urls: list[str], label: str, proxy: str | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size == size:
        print(f"[SKIP] {label} 已就绪", flush=True)
        return
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy}) if proxy else urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handler)
    tmp = dest.with_name(dest.name + ".part")
    for url in urls:
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                t0 = time.time()
                with opener.open(req, timeout=60) as r, open(tmp, "wb") as f:
                    got = 0
                    last = t0
                    while True:
                        chunk = r.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        now = time.time()
                        if now - last >= 5:
                            mb_s = got / max(now - t0, 0.01) / 1048576
                            print(f"[PROGRESS] {label}: {got / 1048576:.0f}/{size / 1048576:.0f} MB ({mb_s:.1f} MB/s)", flush=True)
                            last = now
                if tmp.stat().st_size != size:
                    raise RuntimeError(f"字节数不符（{tmp.stat().st_size} != {size}）")
                tmp.replace(dest)
                print(f"[OK] {label} 下载完成", flush=True)
                return
            except Exception as exc:
                print(f"[RETRY {attempt}] {label}: {exc}", flush=True)
                time.sleep(2)
    raise RuntimeError(f"模型下载失败：{label}")


def download_all(proxy: str | None = None, include_vad: bool = True) -> None:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for rel, size, urls in QWEN_FILES:
        download_file(MODEL_DIR / rel, size, urls, rel, proxy=proxy)
    if include_vad:
        # VAD 主源优先直连/代理，逐个尝试
        download_file(VAD_MODEL_PATH, VAD_SIZE, VAD_URLS[:2], "silero_vad.onnx", proxy=proxy)
    print("[ALL_DONE] 离线精修模型已全部就绪", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="下载离线精修模型（Qwen3-ASR-1.7B int8 + VAD）")
    ap.add_argument("--proxy", default="", help="可选代理地址，例如 http://127.0.0.1:10808（仅 VAD GitHub 源可能用到）")
    ap.add_argument("--skip-vad", action="store_true", help="只下载主模型，跳过 VAD")
    args = ap.parse_args()
    download_all(proxy=args.proxy or None, include_vad=not args.skip_vad)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
