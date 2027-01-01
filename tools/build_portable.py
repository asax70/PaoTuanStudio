"""构建「解压即用」Windows 便携压缩包（用于 GitHub Releases 发布）。

产物内容（顶层目录固定为 PaoTuanStudio/）：
  start.bat                 双击即用：直接调用内置 runtime\\python.exe，不依赖系统 Python、不创建 .venv
  run.py / tablelog/        项目运行代码与静态资源
  assets/*.wav              内置示例音频（演示模式需要）
  runtime/                  Python 3.12.10 官方 embeddable 运行时 + 预装的 requirements.txt 依赖
  models/                   预下载并校验 SHA-256 的 ASR + 声纹模型（可用 --skip-models 改为首启下载）
  README.md / 使用说明.txt   说明文档与常见问题
  docs/                     第三方许可声明、Oopz 接入说明、凭据提取脚本与 README 配图

用法（请用 Python 3.12 运行，保证 cp312 轮子 ABI 匹配）：
  python tools/build_portable.py                      # 完整内置模型 + 解压自检
  python tools/build_portable.py --skip-models        # 不内置模型（体积更小，首次运行自动下载）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Python 3.12.10 embeddable (64-bit) 官方 SHA-256（来自 python.org SPDX SBOM）
EMBED_PY_VER = "3.12.10"
EMBED_ZIP_NAME = f"python-{EMBED_PY_VER}-embed-amd64.zip"
EMBED_PY_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
EMBED_URLS = [
    f"https://registry.npmmirror.com/-/binary/python/{EMBED_PY_VER}/{EMBED_ZIP_NAME}",
    f"https://www.python.org/ftp/python/{EMBED_PY_VER}/{EMBED_ZIP_NAME}",
]

PIP_INDEXES = [
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://pypi.org/simple",
]

RUNTIME_FILES = ["run.py", "requirements.txt", "README.md", "LICENSE"]
# _pth 中的相对路径均以 runtime/python.exe 所在目录为基准：.. 即项目根目录（tablelog 包所在处）
PTH_CONTENT = "python312.zip\n.\n..\nLib\\site-packages\nimport site\n"


def log(msg: str) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(f"[build] {msg}", flush=True)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_embed_zip(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / EMBED_ZIP_NAME
    if cached.is_file():
        if sha256_file(cached) == EMBED_PY_SHA256:
            log(f"内嵌 Python 缓存命中：{cached}")
            return cached
        cached.unlink()
        log("本地缓存哈希不符，重新下载")

    for url in EMBED_URLS:
        tmp = cached.with_suffix(".part")
        try:
            log(f"下载内嵌 Python 3.12：{url}")
            req = urllib.request.Request(url, headers={"User-Agent": f"PaoTuanStudio-Builder/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
                shutil.copyfileobj(resp, out)
            got = sha256_file(tmp)
            if got != EMBED_PY_SHA256:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"SHA-256 校验失败（期望 {EMBED_PY_SHA256}，实际 {got}）")
            os.replace(tmp, cached)
            return cached
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            log(f"下载源失败：{exc}")
    raise RuntimeError("所有内嵌 Python 下载源均失败")


def write_crlf(path: Path, text: str, bom: bool = False) -> None:
    data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8-sig" if bom else "utf-8")
    path.write_bytes(data)


def portable_start_bat() -> str:
    return """@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 跑团Studio - 本地跑团实时记录（便携版）
if not exist "%~dp0runtime\\python.exe" (
  echo [错误] 未找到内置运行环境 runtime\\python.exe。
  echo 请确认你是「完整解压整个压缩包」后再运行 start.bat，不要直接在压缩包预览窗口里双击。
  pause
  exit /b 1
)
"%~dp0runtime\\python.exe" -I -B "%~dp0run.py" %*
set "RC=%errorlevel%"
if not "%RC%"=="0" (
  echo.
  echo 程序退出（代码 %RC%）。若提示端口被占用，请关闭其他正在运行的跑团Studio窗口后重试。
  pause
)
endlocal
"""


def usage_txt(ver: str, bundled_models: bool) -> str:
    model_line = (
        "已内置语音识别与声纹模型（约 216 MB），首次启动无需联网下载模型，直接出字。"
        if bundled_models else
        "未内置模型：首次双击 start.bat 会自动从国内镜像下载语音模型（约 189 MB，附声纹模型 27 MB），下完一次永久离线可用。"
    )
    return f"""跑团Studio v{ver} 便携版 —— 使用说明
=====================================================

1. 怎么用（三步）
----------------
① 完整解压整个 zip 压缩包（建议解压到纯英文路径，例如 D:\\TableLog\\）。
   不要直接在压缩软件预览窗口里双击 bat，否则只会解压单个文件导致报错。
② 双击文件夹里的 start.bat。
   服务启动后会自动用默认浏览器打开 http://127.0.0.1:8750 。
③ 在右侧「录制」里选声音来源（本机麦克风 / 系统声音内录 / Oopz），点「开始记录」（或按 Ctrl+Enter）。

   {model_line}

2. 你的数据存在哪里？
--------------------
全部保存在这个解压目录内，不写到系统其它位置：
  sessions/            跑团文字存档（_backups/ 只备份文字 JSON，保留最近 10 份）
  sessions/recordings/ 默认保存的原录音 WAV（按存档分文件夹；关闭「保存原录音」开关后不写新录音）
  voiceprints.json     声纹特征库（只存数值向量，不存录音）
  settings.json        界面与来源偏好
  oopz_credentials.json  你手动保存的 Oopz 凭据（如不使用 Oopz 监听则不会生成）
原录音说明：默认开启保存（每小时约 110 MB），可在右侧「录制」里点「保存原录音」随时关闭；程序绝不自动删除已有录音，不需要时请手动清理该子目录。
换电脑：整体拷贝这个文件夹即可；卸载：直接删除整个文件夹即可，无残留。

3. 关于声音来源与分人
--------------------
- 线下围桌：选「本机麦克风」。在「手动指定身份」里选谁说话就记谁；或在「标注」页先给每人录 6 秒声纹，再切「声纹自动识别人」。
- 线上只听不说（记录者）：Oopz 用户用「录制 → Oopz 语音房监听」连接后选全员混音，或用「系统声音（内录）」；配合声纹库自动分人。
- 线上自己也开麦玩：Oopz 混音或系统内录 + 开启「同时混入我的麦克风」（建议戴耳机），并在声纹库给自己和队友都录好声纹。
- Oopz 凭据配置：见 docs/Oopz接入指南.md，一键提取脚本在 docs/oopz_extract.js。

4. 常见问题
-----------
- Windows 弹出 SmartScreen 蓝色提示：脚本与内嵌 Python 未购买商业代码签名证书，点「更多信息」→「仍要运行」即可。
- 打不开网页：查看黑色命令行窗口里打印的地址（默认端口 8750 被占用时会自动顺延到 8751、8752……）。
- 几乎听不到声音：检查系统音量、麦克风权限或内录来源是否选对（顶部出现黄色警告即无声守望提醒）。
- 杀毒软件拦截：内嵌 Python 来自 python.org 官方原件（SHA-256 已在构建脚本钉死校验），若被误拦请加白名单。

更多说明与第三方许可：README.md、docs/THIRD_PARTY_NOTICES.md
"""


def copy_project_into(stage: Path) -> None:
    for rel in RUNTIME_FILES:
        src = ROOT / rel
        if src.is_file():
            shutil.copy2(src, stage / rel)
    shutil.copytree(ROOT / "tablelog", stage / "tablelog",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (stage / "assets").mkdir(parents=True, exist_ok=True)
    for wav in (ROOT / "assets").glob("*.wav"):
        shutil.copy2(wav, stage / "assets" / wav.name)

    docs_dir = stage / "docs"
    shots_dst = docs_dir / "screenshots"
    shots_dst.mkdir(parents=True, exist_ok=True)
    for name in ("THIRD_PARTY_NOTICES.md", "Oopz接入指南.md", "oopz_extract.js", "开发指南.md", "发布指南.md"):
        src = ROOT / "docs" / name
        if src.is_file():
            shutil.copy2(src, docs_dir / name)
    # 仅放 README 引用的图片，减小体积
    import re
    readme_text = (ROOT / "README.md").read_text(encoding="utf-8") if (ROOT / "README.md").is_file() else ""
    for rel_img in set(re.findall(r"docs/screenshots/([A-Za-z0-9_.-]+\.png)", readme_text)):
        p = ROOT / "docs" / "screenshots" / rel_img
        if p.is_file():
            shutil.copy2(p, shots_dst / rel_img)


def prepare_models(stage_models: Path, bundle_asr: bool, bundle_vp: bool) -> None:
    from tablelog import models

    stage_models.mkdir(parents=True, exist_ok=True)
    # 优先复用本机已通过校验的模型文件，避免重复下载 216 MB
    local_models = ROOT / "models"
    if local_models.is_dir():
        for f in local_models.iterdir():
            if f.is_file() and not f.name.endswith(".part"):
                shutil.copy2(f, stage_models / f.name)
    if bundle_asr and not models.asr_status(stage_models)["ready"]:
        log("本地 ASR 模型不完整，开始下载补齐（约 189 MB）……")
        models.download_models(kind="asr", models_dir=stage_models)
    if bundle_vp and not models.vp_model_status(stage_models)["available"]:
        log("本地声纹模型缺失，开始下载补齐（约 27 MB）……")
        models.download_models(kind="vp", models_dir=stage_models)
    if not bundle_asr:
        # 不内置模型时清空拷过来的文件，保证 --skip-models 真正精简
        for f in stage_models.iterdir():
            if f.is_file():
                f.unlink()


def clean_pycache(folder: Path) -> None:
    for p in sorted(folder.rglob("__pycache__"), key=lambda x: len(x.parts), reverse=True):
        shutil.rmtree(p, ignore_errors=True)
    for p in folder.rglob("*.pyc"):
        p.unlink(missing_ok=True)


def verify_portable_zip(zip_path: Path, expect_models: bool) -> None:
    """解压到带中文的临时路径，在剥离系统 Python PATH 的环境中跑离线 ASR 与 HTTP 服务自检。"""
    log("开始便携包实测：解压到含中文的临时目录并脱离系统 Python 运行……")
    with tempfile.TemporaryDirectory(prefix="便携验收_") as tmp_s:
        tmp = Path(tmp_s)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(tmp)
        app = tmp / "PaoTuanStudio"
        py_exe = app / "runtime" / "python.exe"
        assert py_exe.is_file(), "解压后缺少 runtime/python.exe"

        clean_env = {
            "PATH": os.environ.get("SystemRoot", r"C:\Windows") + r"\System32",
            "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
            "COMSPEC": os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\cmd.exe",
            "TEMP": str(tmp / "tmp"),
            "TMP": str(tmp / "tmp"),
            "USERPROFILE": str(tmp / "home"),
            "PYTHONIOENCODING": "utf-8",
            "TABLELOG_SESSIONS_DIR": str(tmp / "ud" / "sessions"),
            "TABLELOG_VOICEPRINTS_FILE": str(tmp / "ud" / "voiceprints.json"),
            "TABLELOG_SETTINGS_FILE": str(tmp / "ud" / "settings.json"),
            "TABLELOG_OOPZ_CRED_FILE": str(tmp / "ud" / "oopz_credentials.json"),
            "TABLELOG_CACHE_DIR": str(tmp / "ud" / "cache"),
        }
        Path(clean_env["TEMP"]).mkdir(parents=True, exist_ok=True)
        Path(clean_env["USERPROFILE"]).mkdir(parents=True, exist_ok=True)

        # 1. 依赖与原生 DLL 导入检查
        imp = subprocess.run(
            [str(py_exe), "-I", "-B", "-c",
             "import sherpa_onnx, soundcard, fastapi, uvicorn, cryptography, numpy; "
             "import sys; print('sys.path has Lib\\\\site-packages:', any('Lib\\\\site-packages' in p for p in sys.path))"],
            env=clean_env, cwd=str(app), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        if imp.returncode != 0:
            raise RuntimeError(f"便携运行时依赖导入失败：\n{imp.stdout}\n{imp.stderr}")
        log("依赖与原生扩展导入通过：" + imp.stdout.strip().splitlines()[-1])

        # 2. 真实离线 ASR 解码（只读 assets 示例 WAV，不联网）
        decode_code = r"""
import sys
from pathlib import Path
import numpy as np
import sherpa_onnx
import wave
from tablelog import models, config
assert models.asr_status()["ready"], f"ASR 模型未就绪: {models.asr_status()}"
print("VP available:", models.vp_model_status()["available"])
mdir = config.MODELS_DIR
rec = sherpa_onnx.OnlineRecognizer.from_transducer(
    tokens=str(mdir / "tokens.txt"), encoder=str(mdir / "encoder-epoch-99-avg-1.int8.onnx"),
    decoder=str(mdir / "decoder-epoch-99-avg-1.int8.onnx"), joiner=str(mdir / "joiner-epoch-99-avg-1.int8.onnx"),
    num_threads=2, sample_rate=16000, feature_dim=80, decoding_method="greedy_search", provider="cpu",
)
with wave.open("assets/demo_trpg.wav", "rb") as w:
    sr = w.getframerate()
    raw = w.readframes(min(w.getnframes(), sr * 12))
x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
if sr != 16000:
    from tablelog.audio import resample_array
    x = resample_array(x, sr)
s = rec.create_stream()
s.accept_waveform(16000, x)
s.accept_waveform(16000, np.zeros(8000, dtype=np.float32))
s.input_finished()
while rec.is_ready(s):
    rec.decode_stream(s)
txt = (rec.get_result(s) or "").strip()
print("ASR_TEXT:", txt)
assert len(txt) >= 2, "离线转写结果为空"

from tablelog import recorder as rec_mod
import tempfile
with tempfile.TemporaryDirectory() as _td:
    _sr = rec_mod.SessionAudioRecorder(Path(_td), parallel=False)
    for _ in range(50):
        _sr.push((np.sin(np.arange(320) * 0.1) * 10000).astype("<i2").tobytes())
    _sr.close()
    with wave.open(str(Path(_td) / "mix.wav"), "rb") as _w:
        assert _w.getframerate() == 16000 and _w.getnframes() == 50 * 320
import sherpa_onnx as _so
assert hasattr(_so.OfflineRecognizer, "from_qwen3_asr") and hasattr(_so, "VadModel"), "内置环境缺少离线精修接口"
print("RECORDER_OK")
"""
        dec = subprocess.run(
            [str(py_exe), "-I", "-B", "-c", decode_code],
            env=clean_env, cwd=str(app), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )
        if dec.returncode != 0:
            raise RuntimeError(f"便携离线 ASR 实测失败：\n{dec.stdout}\n{dec.stderr}")
        if "RECORDER_OK" not in dec.stdout:
            raise RuntimeError(f"便携录音器自检未通过：\n{dec.stdout}\n{dec.stderr}")
        for line in dec.stdout.splitlines():
            if line.startswith(("ASR_TEXT", "VP available", "RECORDER_OK")):
                log("自检 " + line)

        # 3. 直接调用便携包里的 start.bat（模拟用户双击）启动服务并请求 /api/state
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env_bat = dict(clean_env)
        env_bat["PATH"] = str(py_exe.parent) + os.pathsep + clean_env["PATH"]
        srv_log_path = tmp / "server.log"
        with srv_log_path.open("wb") as log_f:
            proc = subprocess.Popen(
                ["cmd.exe", "/d", "/c", str(app / "start.bat"), "--port", str(port), "--strict-port", "--no-browser"],
                env=env_bat, cwd=str(app), stdout=log_f, stderr=subprocess.STDOUT,
            )
            ok = False
            try:
                base = f"http://127.0.0.1:{port}"
                deadline = time.time() + 30
                while time.time() < deadline:
                    try:
                        with urllib.request.urlopen(base + "/api/state", timeout=2) as r:
                            doc = json.loads(r.read().decode("utf-8"))
                        assert doc["state"]["status"] == "idle"
                        if expect_models:
                            assert doc["model"]["ready"] is True, "服务端 model.ready 应为 True"
                        ok = True
                        break
                    except Exception:
                        time.sleep(0.4)
                if not ok:
                    raise RuntimeError("便携 start.bat 服务在 30 秒内未正常响应 /api/state")
                log("便携 start.bat 启动与 /api/state 自检通过")
            finally:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                )
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
        if not ok:
            tail = srv_log_path.read_bytes().decode("utf-8", errors="replace")[-1500:]
            raise RuntimeError("便携服务自检失败，服务端日志：\n" + tail)


def main() -> int:
    ap = argparse.ArgumentParser(description="构建跑团Studio 解压即用便携包")
    from tablelog import __version__
    ap.add_argument("--version", default=f"v{__version__}", help="版本号，如 v1.0.0")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "dist" / "release")
    ap.add_argument("--work-dir", type=Path, default=ROOT / "dist" / "_build_portable")
    ap.add_argument("--cache-dir", type=Path, default=ROOT / "dist" / "_cache")
    ap.add_argument("--skip-models", action="store_true", help="不内置模型（首次运行自动下载）")
    ap.add_argument("--no-vp-model", action="store_true", help="只内置 ASR 模型，不内置可选声纹模型")
    ap.add_argument("--no-verify", action="store_true", help="跳过解压离线自检（仅调试用）")
    args = ap.parse_args()

    if sys.platform != "win32":
        raise RuntimeError("请在 Windows 上构建便携包")
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError(f"请用 Python 3.12 运行本脚本以匹配 cp312 依赖（当前 {sys.version.split()[0]}）")

    ver = args.version if args.version.startswith("v") else f"v{args.version}"
    stage_root = args.work_dir / "stage"
    app_dir = stage_root / "PaoTuanStudio"
    if stage_root.exists():
        shutil.rmtree(stage_root)
    app_dir.mkdir(parents=True)

    # 1. 内嵌 Python 运行时
    embed_zip = ensure_embed_zip(args.cache_dir)
    runtime_dir = app_dir / "runtime"
    runtime_dir.mkdir()
    with zipfile.ZipFile(embed_zip) as zf:
        zf.extractall(runtime_dir)
    # 开启 site-packages 与 site 模块（不引上级目录，保持干净）
    (runtime_dir / "python312._pth").write_text(PTH_CONTENT, encoding="utf-8")

    # 2. pip --target 安装运行依赖到 runtime/Lib/site-packages
    sp = runtime_dir / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    last_rc = 1
    for idx in PIP_INDEXES:
        log(f"安装运行依赖到内嵌运行时（index: {idx}）……")
        cmd = [
            sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
            "--no-input", "--no-compile", "--upgrade",
            "--target", str(sp), "-r", str(ROOT / "requirements.txt"),
            "-i", idx, "--timeout", "60",
        ]
        rc = subprocess.run(cmd).returncode
        last_rc = rc
        if rc == 0:
            break
    if last_rc != 0:
        raise RuntimeError("运行依赖 pip 安装失败（所有镜像源均失败）")

    # 3. 项目文件、模型与说明
    copy_project_into(app_dir)
    log("准备模型文件……")
    prepare_models(app_dir / "models", bundle_asr=not args.skip_models, bundle_vp=not args.no_vp_model)
    write_crlf(app_dir / "start.bat", portable_start_bat())
    write_crlf(app_dir / "使用说明.txt", usage_txt(ver, not args.skip_models), bom=True)
    clean_pycache(app_dir)

    # 4. 打包 zip 与 .sha256 校验文件
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = f"PaoTuanStudio-{ver}-windows-x64-portable.zip"
    zip_path = out_dir / zip_name
    if zip_path.exists():
        zip_path.unlink()
    log(f"压缩打包中：{zip_path}")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in sorted(app_dir.rglob("*")):
            if f.is_file():
                arc = str(f.relative_to(stage_root)).replace("\\", "/")
                zf.write(f, arc)

    digest = sha256_file(zip_path)
    (out_dir / (zip_name + ".sha256")).write_text(f"{digest}  {zip_name}\n", encoding="ascii")
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    log(f"打包完成：{zip_path}（{size_mb:.1f} MB）")
    log(f"SHA-256：{digest}")

    if not args.no_verify:
        verify_portable_zip(zip_path, expect_models=not args.skip_models)
        log("全部便携自检通过，可直接上传到 GitHub Releases！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
