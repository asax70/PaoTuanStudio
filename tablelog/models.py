"""本地模型检查、断点续传下载与 SHA-256 校验。

- ASR 四件套：转写必需；缺失时明确提示并可一键/自动下载。
- 声纹 CAM++ 模型：可选；缺失时声纹功能降级，转写等其余功能完全不受影响。
- 下载过程只写 models/ 目录，绝不触碰用户存档。
"""

from __future__ import annotations

import hashlib
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from . import config

ProgressFn = Callable[[dict], None]

_lock = threading.Lock()
_state: dict = {"running": False, "phase": "idle", "kind": "", "done": 0, "total": 0, "file": "", "error": ""}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_HASH_CACHE: dict = {}
_HASH_LOCK = threading.Lock()


def _file_ok(path: Path, size: int, sha256: str, full_hash: bool = True) -> bool:
    try:
        if not path.is_file() or path.stat().st_size != size:
            return False
    except OSError:
        return False
    if full_hash:
        try:
            st = path.stat()
        except OSError:
            return False
        key = (str(path), int(size), int(st.st_mtime_ns))
        with _HASH_LOCK:
            hit = _HASH_CACHE.get(key)
        if hit is not None:
            return hit == sha256
        digest = _sha256(path)
        with _HASH_LOCK:
            if len(_HASH_CACHE) > 32:
                _HASH_CACHE.clear()
            _HASH_CACHE[key] = digest
        return digest == sha256
    return True


def file_ok(path: Path | str, size: int, sha256: str, full_hash: bool = True) -> bool:
    """公开校验入口：字节数 + 缓存式 SHA-256。"""
    return _file_ok(Path(path), size, sha256, full_hash=full_hash)


def verify_all(models_dir: Path | None = None) -> dict[str, bool]:
    """按 SHA-256 全量校验（启动或手动点「校验模型」时调用）。"""
    d = Path(models_dir or config.MODELS_DIR)
    out = {}
    for name, size, sha in config.ASR_FILES:
        out[name] = _file_ok(d / name, size, sha, full_hash=True)
    vname, vsize, vsha, _ = config.VP_MODEL
    out[vname] = _file_ok(d / vname, vsize, vsha, full_hash=True)
    return out


def missing_asr_files(models_dir: Path | None = None, verify_hash: bool = True) -> list[str]:
    d = Path(models_dir or config.MODELS_DIR)
    return [
        name for name, size, sha in config.ASR_FILES
        if not _file_ok(d / name, size, sha, full_hash=verify_hash)
    ]


def asr_status(models_dir: Path | None = None) -> dict:
    d = Path(models_dir or config.MODELS_DIR)
    missing = missing_asr_files(d)
    present_bytes = 0
    for name, size, _ in config.ASR_FILES:
        try:
            if (d / name).is_file():
                present_bytes += min(size, (d / name).stat().st_size)
        except OSError:
            pass
    missing_set = set(missing)
    return {
        "ready": not missing,
        "missing": missing,
        "dir": str(d),
        "engine": config.ENGINE_LABEL,
        "total_bytes": config.ASR_TOTAL_BYTES,
        "present_bytes": present_bytes,
        "files": [
            {"name": n, "size": sz, "sha256": sh, "ready": n not in missing_set}
            for n, sz, sh in config.ASR_FILES
        ],
    }


def vp_model_status(models_dir: Path | None = None) -> dict:
    d = Path(models_dir or config.MODELS_DIR)
    name, size, sha, urls = config.VP_MODEL
    ok = _file_ok(d / name, size, sha)
    return {
        "available": ok,
        "model": name,
        "dir": str(d),
        "size": size,
        "sha256": sha,
        "urls": urls,
        "files": [{"name": name, "size": size, "sha256": sha, "ready": ok}],
        "hint": "" if ok else "声纹模型未安装，可点击下载（约 27 MB）；不下载也不影响语音转写。",
    }




# ---------------------------------------------------------------- 离线精修大模型（models_offline/）
OFFLINE_ROOT = config.ROOT / "models_offline"
DEFAULT_REFINE_MODEL_ID = "qwen3_asr_1.7b"

_QWEN_MS = "https://www.modelscope.cn/models/zengshuishui/Qwen3-ASR-onnx/resolve/master"
_QWEN_HF = "https://hf-mirror.com/zengshuishui/Qwen3-ASR-onnx/resolve/main"

# 每个文件项：(相对 OFFLINE_ROOT 的路径, 字节数, SHA-256, [(源标签, 完整 URL), ...])
REFINE_MODEL_SPECS: dict[str, dict] = {
    "qwen3_asr_1.7b": {
        "id": "qwen3_asr_1.7b",
        "name": "Qwen3-ASR-1.7B 离线精修",
        "slug": "qwen3-asr-1.7b-int8-offline-refine",
        "model_dir": OFFLINE_ROOT / "qwen3_asr_1.7b",
        "files": [
            ("qwen3_asr_1.7b/conv_frontend.onnx", 48080441, "fa894a4ba53da6a4238f2a6ca0b09362e505d39cecbd646051b033e2e8d7e2fb",
             [("ModelScope 魔搭", f"{_QWEN_MS}/model_1.7B/conv_frontend.onnx"), ("hf-mirror", f"{_QWEN_HF}/model_1.7B/conv_frontend.onnx")]),
            ("qwen3_asr_1.7b/encoder.int8.onnx", 314222162, "436fbd910a0c8914851e5ac1354e807be9f283d08a5da728adaa609731c41469",
             [("ModelScope 魔搭", f"{_QWEN_MS}/model_1.7B/encoder.int8.onnx"), ("hf-mirror", f"{_QWEN_HF}/model_1.7B/encoder.int8.onnx")]),
            ("qwen3_asr_1.7b/decoder.int8.onnx", 2037458645, "c43c853fa6e97d08365cb8a5502b360b595cd43c00dc60e4d8ca7cc18cad460b",
             [("ModelScope 魔搭", f"{_QWEN_MS}/model_1.7B/decoder.int8.onnx"), ("hf-mirror", f"{_QWEN_HF}/model_1.7B/decoder.int8.onnx")]),
            ("qwen3_asr_1.7b/tokenizer/vocab.json", 2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910",
             [("ModelScope 魔搭", f"{_QWEN_MS}/tokenizer/vocab.json"), ("hf-mirror", f"{_QWEN_HF}/tokenizer/vocab.json")]),
            ("qwen3_asr_1.7b/tokenizer/merges.txt", 1671853, "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5",
             [("ModelScope 魔搭", f"{_QWEN_MS}/tokenizer/merges.txt"), ("hf-mirror", f"{_QWEN_HF}/tokenizer/merges.txt")]),
            ("qwen3_asr_1.7b/tokenizer/tokenizer_config.json", 12487, "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c",
             [("ModelScope 魔搭", f"{_QWEN_MS}/tokenizer/tokenizer_config.json"), ("hf-mirror", f"{_QWEN_HF}/tokenizer/tokenizer_config.json")]),
            ("qwen3_asr_1.7b/tokenizer/chat_template.json", 1161, "75a8cfca24f00de72d796fbfed6858fc9614ef3dabd8696684cc3bc03a9c58ff",
             [("ModelScope 魔搭", f"{_QWEN_MS}/tokenizer/chat_template.json"), ("hf-mirror", f"{_QWEN_HF}/tokenizer/chat_template.json")]),
            ("silero_vad.onnx", 643854, "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
             [("GitHub Release", "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"),
              ("hf-mirror", "https://hf-mirror.com/csukuangfj/sherpa-onnx-silero-vad/resolve/main/silero_vad.onnx")]),
        ],
    },
}


def _valid_refine_id(model_id: str | None) -> str:
    mid = str(model_id or "").strip()
    return mid if mid in REFINE_MODEL_SPECS else DEFAULT_REFINE_MODEL_ID


def refine_model_status(model_id: str | None = None, verify_hash: bool = True) -> dict:
    mid = _valid_refine_id(model_id)
    spec = REFINE_MODEL_SPECS[mid]
    files_out = []
    missing = []
    total_bytes = 0
    present_bytes = 0
    for rel, size, sha, _urls in spec["files"]:
        ok = _file_ok(OFFLINE_ROOT / rel, size, sha, full_hash=verify_hash)
        total_bytes += size
        if ok:
            present_bytes += size
        else:
            missing.append(rel)
        files_out.append({"name": rel, "size": size, "sha256": sha, "ready": ok})
    first_urls = spec["files"][2][3] if len(spec["files"]) > 2 else spec["files"][0][3]
    return {
        "id": mid,
        "name": spec["name"],
        "slug": spec["slug"],
        "ready": not missing,
        "missing": missing,
        "dir": str(OFFLINE_ROOT),
        "model_dir": str(spec["model_dir"]),
        "size": total_bytes,
        "total_bytes": total_bytes,
        "present_bytes": present_bytes,
        "files": files_out,
        "urls": [u for _lbl, u in first_urls],
        "size_label": f"{total_bytes / 1e9:.1f} GB" if total_bytes >= 1000000000 else f"{total_bytes / (1024 ** 2):.0f} MB",
    }


def all_refine_models_status() -> list[dict]:
    return [refine_model_status(mid) for mid in REFINE_MODEL_SPECS]


def verify_refine_models(model_id: str | None = None) -> dict[str, bool]:
    mid = _valid_refine_id(model_id)
    spec = REFINE_MODEL_SPECS[mid]
    return {rel: _file_ok(OFFLINE_ROOT / rel, size, sha, full_hash=True) for rel, size, sha, _u in spec["files"]}



def download_state() -> dict:
    with _lock:
        return dict(_state)


def try_reserve_download(kind: str) -> bool:
    """原子占位下载运行标记，防止多客户端/双击在后台线程置位前重复启动下载任务。"""
    with _lock:
        if _state.get("running"):
            return False
        _state.update({"running": True, "phase": "preparing", "kind": kind, "done": 0, "total": 0, "file": "", "error": ""})
        return True


def _set_state(**kw) -> None:
    with _lock:
        _state.update(kw)


def _fetch_one(url: str, part: Path, expected_size: int, stop: threading.Event,
               on_bytes) -> None:
    for round_i in range(2):
        have = part.stat().st_size if part.is_file() else 0
        if have > expected_size:
            part.write_bytes(b"")
            have = 0
        if expected_size > 0 and have == expected_size:
            # 残片已达目标大小（上次在哈希校验/改名前中断）：交外层直接校验 SHA，不再发必返 416 的 Range 请求
            return
        headers = {"User-Agent": f"PaoTuanStudio/{__version__}"}
        if have:
            headers["Range"] = f"bytes={have}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            ctx = urllib.request.urlopen(req, timeout=40)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and have > 0 and round_i == 0:
                # 服务端拒绝 Range 起点（如远端文件已变化）：清空残片从 0 重新下载
                part.write_bytes(b"")
                continue
            raise
        with ctx as resp:
            if resp.status == 200 and have:
                have = 0  # 服务端不支持 Range，重新下
            mode = "ab" if have else "wb"
            with part.open(mode) as out:
                while True:
                    if stop.is_set():
                        raise RuntimeError("下载已取消")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    have += len(chunk)
                    on_bytes(have)
        return


from . import __version__  # noqa: E402


def _download_item(dest_name: str, size: int, sha: str, urls: list[tuple[str, str]],
                   base_done: int, grand_total: int, kind: str, stop: threading.Event,
                   progress: ProgressFn | None, models_dir: Path) -> int:
    final = models_dir / dest_name
    if _file_ok(final, size, sha):
        return size
    part = models_dir / (dest_name + ".part")
    final.parent.mkdir(parents=True, exist_ok=True)
    part.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    # urls 传入的每一项都必须是完整下载地址（远端文件名可与本地 dest_name 不同），直接请求
    for label, url in urls:
        for attempt in range(2):
            if stop.is_set():
                raise RuntimeError("下载已取消")

            def on_bytes(cur: int) -> None:
                info = {
                    "running": True, "phase": "downloading", "kind": kind,
                    "source": label, "file": dest_name,
                    "done": base_done + min(cur, size), "total": grand_total,
                    "file_done": min(cur, size), "file_total": size, "error": "",
                }
                _set_state(**info)
                if progress:
                    progress(info)

            try:
                _fetch_one(url, part, size, stop, on_bytes)
                if part.stat().st_size != size:
                    raise RuntimeError(f"文件大小不符：{part.stat().st_size} != {size}")
                _set_state(phase="verifying")
                if _sha256(part) != sha:
                    raise RuntimeError("SHA-256 校验失败（文件已损坏或被替换）")
                part.replace(final)
                return size
            except RuntimeError as exc:
                if "SHA-256" in str(exc):
                    part.write_bytes(b"")
                errors.append(f"{label}: {exc}")
                if stop.is_set():
                    raise
                time.sleep(0.5)
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                errors.append(f"{label}: {exc}")
                time.sleep(0.5)
    raise RuntimeError(f"下载 {dest_name} 失败（" + "；".join(errors[-3:]) + "）")


def download_models(kind: str = "all", progress: ProgressFn | None = None,
                    models_dir: Path | None = None, stop: threading.Event | None = None,
                    reserved: bool = False) -> dict:
    """同步下载缺失模型。kind: 'asr' | 'vp' | 'all'。

    reserved=True 表示调用方已通过 try_reserve_download 原子占位，直接进入下载（仅服务端后台 worker 使用）。
    """
    d = Path(models_dir or config.MODELS_DIR)
    stop = stop or threading.Event()
    if reserved:
        _set_state(running=True, phase="preparing", kind=kind, done=0, total=0, file="", error="")
    elif not try_reserve_download(kind):
        raise RuntimeError("已有模型下载任务正在进行中")

    try:
        from urllib.parse import urlsplit

        if kind not in ("all", "asr", "vp", "refine"):
            raise ValueError(f"不支持的模型下载类型：{kind}")
        items: list[tuple[str, int, str, list[tuple[str, str]], str]] = []
        if kind in ("all", "asr"):
            for name, size, sha in config.ASR_FILES:
                asr_urls = [(lbl, base.rstrip("/") + "/" + name) for lbl, base in config.ASR_SOURCES]
                items.append((name, size, sha, asr_urls, "asr"))
        if kind in ("all", "vp"):
            vname, vsize, vsha, vurls = config.VP_MODEL
            # VP 远端资产名与本地保存名不同，必须使用清单给出的完整 URL 原样请求
            vp_urls = [(urlsplit(u).netloc or f"源{i + 1}", u) for i, u in enumerate(vurls)]
            items.append((vname, vsize, vsha, vp_urls, "vp"))
        if kind == "refine":
            spec = REFINE_MODEL_SPECS[DEFAULT_REFINE_MODEL_ID]
            for rel, size, sha, urls in spec["files"]:
                items.append((rel, size, sha, urls, "refine"))

        grand_total = sum(it[1] for it in items)
        _set_state(phase="downloading", done=0, total=grand_total)
        done = 0
        for name, size, sha, urls, item_kind in items:
            dest = d / name
            if _file_ok(dest, size, sha):
                done += size
                _set_state(phase="downloading", done=done, total=grand_total, file=name)
                continue
            target_dir = OFFLINE_ROOT if item_kind == 'refine' else d
            done += _download_item(name, size, sha, urls, done, grand_total, item_kind, stop, progress, target_dir)

        _set_state(running=False, phase="done", done=grand_total, total=grand_total, file="")
        result = {"asr": asr_status(d), "vp": vp_model_status(d)}
        if kind == "refine":
            result["refine_model"] = refine_model_status()
        if progress:
            progress({"phase": "done", "done": grand_total, "total": grand_total, **result})
        return result
    except Exception as exc:
        _set_state(running=False, phase="failed", error=str(exc))
        if progress:
            progress({"phase": "failed", "error": str(exc)})
        raise
