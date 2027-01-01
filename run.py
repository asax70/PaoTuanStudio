"""启动跑团Studio：备份检查 → 模型自动准备 → 启动本地服务并打开浏览器。

    python run.py                     # 默认 127.0.0.1:8750（被占用自动顺延）
    python run.py --port 9000 --no-browser
"""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tablelog import config, models  # noqa: E402


def _port_free(host: str, port: int) -> bool:
    # Windows 下 SO_REUSEADDR 语义与 Unix 不同（可能允许绑定已被占用的监听端口），此处禁用并尽量独占探测
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(host: str, start_port: int, strict: bool = False) -> int:
    if strict:
        if _port_free(host, start_port):
            return start_port
        raise RuntimeError(f"端口 {start_port} 被占用（--strict-port 不自动顺延）")
    for p in range(start_port, start_port + 30):
        if _port_free(host, p):
            return p
    raise RuntimeError(f"{start_port}~{start_port + 29} 端口均被占用，请用 --port 指定其他端口")


def ensure_models(interactive_download: bool = True) -> None:
    st = models.asr_status()
    if st["ready"]:
        # 声纹模型可选：缺失时给出明确提示，不阻塞启动
        vp = models.vp_model_status()
        if not vp["available"]:
            print("  提示：声纹模型未安装（约 27MB），可在页面右侧「标注 → 下载声纹模型」按需下载；不影响转写。")
        return
    print("\n首次运行或模型不完整，需要离线语音模型（约 189 MB）。")
    print("下载源：ModelScope 魔搭国内镜像（备用 hf-mirror），下载后自动校验 SHA-256。")
    if not interactive_download:
        print("已跳过自动下载。可在页面中点击「下载语音模型」，或稍后重新运行 start.bat。")
        return
    print("开始自动下载（只需下载一次）……")

    last_print = [0.0]

    def on_progress(info: dict) -> None:
        now = time.monotonic()
        phase = info.get("phase")
        if now - last_print[0] < 0.5 and phase not in ("done", "failed"):
            return
        last_print[0] = now
        if phase == "done":
            print("\n  模型下载完成，SHA-256 校验通过！")
        elif phase == "failed":
            print(f"\n  模型下载失败：{info.get('error')}")
        else:
            total = info.get("total") or 1
            done = info.get("done") or 0
            pct = min(100.0, done / total * 100)
            bar = "#" * int(pct / 4) + "-" * (25 - int(pct / 4))
            mb_done = done / (1024 * 1024)
            mb_total = total / (1024 * 1024)
            print(f"\r  [{bar}] {pct:5.1f}%  {mb_done:.0f}/{mb_total:.0f} MB  ({info.get('source') or info.get('file') or ''})          ",
                  end="", flush=True)

    try:
        models.download_models(kind="asr", progress=on_progress)
        try:
            models.download_models(kind="vp", progress=on_progress)
        except Exception:
            pass
    except Exception as exc:
        print(f"\n模型自动下载未完成：{exc}")
        print("排查建议：检查网络连接后重新运行 start.bat；或在启动后的页面右侧面板点击「下载语音模型」。\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="跑团Studio · 本地离线跑团实时转写工作台")
    parser.add_argument("--host", default=config.DEFAULT_HOST, help="监听地址（默认 127.0.0.1 仅本机访问）")
    parser.add_argument("--port", type=int, default=config.DEFAULT_PORT, help="起始端口（默认 8750，占用时自动顺延）")
    parser.add_argument("--strict-port", action="store_true", help="端口被占用时报错退出而不顺延")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--no-download", action="store_true", help="缺少模型时不自动下载")
    args = parser.parse_args()

    print("=" * 58)
    print(f"  {config.APP_FULL_NAME}  v{config.__version__}")
    print("  本地离线 · 纯内存识别 · 磁盘只存文本，不存录音")
    print("=" * 58)

    # 启动备份统一由服务 lifespan 执行一次（覆盖 sessions/*.json 与当前声纹库文件，滚动保留多份），
    # 避免 CLI 入口与 FastAPI 启动钩子各备份一次、一次启动产生两份快照。

    ensure_models(interactive_download=not args.no_download)

    port = pick_port(args.host, args.port, strict=args.strict_port)
    url = f"http://{args.host}:{port}"
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"  安全警告：当前监听地址为 {args.host}（非纯本机回环），局域网内他人可能访问本服务！")

    import uvicorn
    from tablelog.server import create_app  # 延迟导入，确保启动信息先显示

    app = create_app(host=args.host, port=port)
    print(f"\n  工作台地址：{url}")
    print("  音频只在本机内存中流转；关闭本窗口或按 Ctrl+C 结束服务。\n")

    if not args.no_browser:
        def _open():
            time.sleep(1.2)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=args.host, port=port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
