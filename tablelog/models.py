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
    models_dir.mkdir(parents=True, exist_ok=True)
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

        grand_total = sum(it[1] for it in items)
        _set_state(phase="downloading", done=0, total=grand_total)
        done = 0
        for name, size, sha, urls, item_kind in items:
            dest = d / name
            if _file_ok(dest, size, sha):
                done += size
                _set_state(phase="downloading", done=done, total=grand_total, file=name)
                continue
            done += _download_item(name, size, sha, urls, done, grand_total, item_kind, stop, progress, d)

        _set_state(running=False, phase="done", done=grand_total, total=grand_total, file="")
        result = {"asr": asr_status(d), "vp": vp_model_status(d)}
        if progress:
            progress({"phase": "done", "done": grand_total, "total": grand_total, **result})
        return result
    except Exception as exc:
        _set_state(running=False, phase="failed", error=str(exc))
        if progress:
            progress({"phase": "failed", "error": str(exc)})
        raise
