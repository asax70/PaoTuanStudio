"""全局路径、音频常数、模型清单与下载源（哈希均经本机文件实测）。

铁律：任何代码路径都不删除 sessions/ 下的存档文件。
"""

from __future__ import annotations

import os
from pathlib import Path

from . import APP_FULL_NAME, APP_NAME, __version__

ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = ROOT / "tablelog"
STATIC_DIR = PACKAGE_DIR / "static"
OOPZ_DIR = PACKAGE_DIR / "oopz"
ASSETS_DIR = ROOT / "assets"

# 模型与数据目录（可用环境变量覆盖，主要用于测试隔离）
MODELS_DIR = Path(os.environ.get("TABLELOG_MODELS_DIR") or (ROOT / "models"))
SESSIONS_DIR = Path(os.environ.get("TABLELOG_SESSIONS_DIR") or (ROOT / "sessions"))
VOICEPRINTS_FILE = Path(os.environ.get("TABLELOG_VOICEPRINTS_FILE") or (ROOT / "voiceprints.json"))
SETTINGS_FILE = Path(os.environ.get("TABLELOG_SETTINGS_FILE") or (ROOT / "settings.json"))
OOPZ_CREDENTIALS_FILE = Path(os.environ.get("TABLELOG_OOPZ_CRED_FILE") or (ROOT / "oopz_credentials.json"))
CACHE_DIR = Path(os.environ.get("TABLELOG_CACHE_DIR") or (ROOT / ".cache"))

# 两套内置只读示例音频（不是用户录音）
DEMO_TRPG_WAV = ASSETS_DIR / "demo_trpg.wav"
DEMO_HUMAN_WAV = ASSETS_DIR / "demo_bilingual_human.wav"
DEMO_DEVICES = [
    {
        "id": "demo:trpg",
        "name": "示例 · 跑团剧场（骰点/理智 + 中英对白）",
        "kind": "demo",
        "is_default": False,
        "path": str(DEMO_TRPG_WAV),
    },
    {
        "id": "demo:human",
        "name": "示例 · 真人中英混说（双人声纹对照）",
        "kind": "demo",
        "is_default": False,
        "path": str(DEMO_HUMAN_WAV),
    },
]
DEMO_LEGACY_ID = "demo"

# 音频帧：16 kHz / 单声道 / PCM16LE，20 ms 一帧（320 样本 = 640 字节）
SAMPLE_RATE = 16000
FRAME_N_BYTES = 320
FRAME_BYTES = 640
FRAME_SAMPLES = 320
FRAME_MS = 20
BYTES_PER_FRAME = 640

# 流式识别端点与背压
RULE1_TRAILING_SILENCE = 2.4
RULE2_TRAILING_SILENCE = 1.0
RULE3_MAX_UTTERANCE = 110.0
FINAL_PADDING_SECONDS = 0.3
MAX_QUEUED_FRAMES = 50
NUM_THREADS = 2

# 静音检测
SILENCE_TIMEOUT_SECONDS = float(os.environ.get("TABLELOG_SILENCE_SECONDS", "8.0"))
SILENCE_RMS_THRESHOLD = 0.008
SILENCE_PEAK_THRESHOLD = 0.025

# 声纹（CAM++）
VP_MODEL_FILENAME = 'campplus_zh_en_16k_advanced.onnx'
VP_MIN_DURATION_SECONDS = 1.0
VP_DEFAULT_THRESHOLD = 0.5

# 服务
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("TABLELOG_PORT", "8750"))

ENGINE_LABEL = "sherpa-onnx 流式 Zipformer（中英双语，离线）"
VP_ENGINE_LABEL = "3D-Speaker CAM++（声纹离线识别）"

# ASR 模型清单：本地文件名, 字节数, SHA-256
ASR_FILES = [('encoder-epoch-99-avg-1.int8.onnx', 181895032, '8fa764187a261844f859d7143ebaa563af5d10adfece4c18a8f414c88cba2a9b'), ('decoder-epoch-99-avg-1.int8.onnx', 13091040, '1a70c593d71e53f023f5f55b0b4cfff5055abb786ee3992e5f63dc2e273cc4fa'), ('joiner-epoch-99-avg-1.int8.onnx', 3228404, '1ed689c5ed19dbaa725d9d191bb4822b5f4855a39e1ffd28cbc1f340d25b2ee0'), ('tokens.txt', 56317, 'a8e0e4ec53810e433789b54a5c0134a7eaa2ffca595a6334d54c00da858841d3')]
ASR_TOTAL_BYTES = sum(item[1] for item in ASR_FILES)

ASR_SOURCES = [
    ("ModelScope 魔搭镜像", 'https://www.modelscope.cn/models/pkufool/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/resolve/master'),
    ("hf-mirror 镜像", "https://hf-mirror.com/csukuangfj/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/resolve/98590b7ed6443e77b714204da2757d75e1a642f4"),
    ("HuggingFace 官方源", "https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20/resolve/98590b7ed6443e77b714204da2757d75e1a642f4"),
]

# 声纹模型：本地名, 字节数, SHA-256, 下载地址候选
VP_MODEL = (
    'campplus_zh_en_16k_advanced.onnx',
    28281165,
    '53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b',
    [
        'https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx',
        'https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx',
    ],
)
