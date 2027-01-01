"""会话存档备份与原子写入工具。

安全铁律：
1. 本模块及整个项目绝不删除 sessions/*.json（主存档永不删，也没有删除存档的接口）。
2. 启动时把所有主存档复制到 sessions/_backups/<时间戳>/，滚动保留 MAX_BACKUP_SETS 份快照；
   滚动清理只删除符合时间戳命名规则的过期快照目录，绝不碰其它目录或主存档。
3. 所有主存档写入都先写同目录临时文件再 os.replace 原子替换，崩溃不会写坏半个 JSON。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config

MAX_BACKUP_SETS = 10
SNAPSHOT_DIR_RE = re.compile(r"^\d{8}-\d{6}(?:-\d+)?$")


def atomic_write_json(path: Path, doc: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = json.dumps(doc, ensure_ascii=False, indent=2)
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # Windows 上杀软/索引器可能短暂占用目标文件，做极短重试避免偶发 PermissionError
        last_exc: OSError | None = None
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt < 3:
                    time.sleep(0.02 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _snapshot_sort_key(d: Path) -> tuple[str, int]:
    name = d.name
    suffix = name[15:]
    seq = int(suffix[1:]) if suffix.startswith("-") and suffix[1:].isdigit() else 1
    return name[:15], seq


def backup_sessions(
    sessions_dir: Path | None = None,
    extra_files: list[Path | None] | None = None,
) -> Path | None:
    """启动时备份 sessions 下所有 *.json 到 _backups/<时间戳>/，返回备份目录。

    extra_files：额外需要随快照备份的文件（如 voiceprints.json），统一放进快照的 _extra/ 子目录，
    避免与用户主存档重名。主存档一个都不删。
    """
    src = Path(sessions_dir or config.SESSIONS_DIR)
    files = sorted(p for p in src.glob("*.json") if p.is_file()) if src.is_dir() else []
    extras = [Path(p) for p in (extra_files or []) if p and Path(p).is_file()]
    if not files and not extras:
        return None
    root = src / "_backups"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    n = 1
    while True:
        dest = root / stamp if n == 1 else root / f"{stamp}-{n}"
        try:
            # 原子独占创建快照目录：多实例同秒启动时不会同时写进同一个备份文件夹
            dest.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            n += 1
    for p in files:
        shutil.copy2(p, dest / p.name)
    if extras:
        extra_dest = dest / "_extra"
        extra_dest.mkdir(exist_ok=True)
        for p in extras:
            shutil.copy2(p, extra_dest / p.name)
    rotate_backups(root)
    return dest


def rotate_backups(root: Path, keep: int = MAX_BACKUP_SETS) -> None:
    """只清理 sessions/_backups 下超出保留数量、且名称符合时间戳快照格式的目录。"""
    if not root.is_dir():
        return
    dirs = sorted(
        (d for d in root.iterdir() if d.is_dir() and SNAPSHOT_DIR_RE.match(d.name)),
        key=_snapshot_sort_key,
    )
    excess = dirs[:-keep] if len(dirs) > keep else []
    for d in excess:
        # 双重确认只删 _backups 直下合规命名快照目录，绝不动用户放入的其它目录
        if d.parent.name != "_backups" or not SNAPSHOT_DIR_RE.match(d.name):
            continue
        try:
            shutil.rmtree(d)
        except OSError:
            pass


def safe_session_path(file_name: str, sessions_dir: Path | None = None) -> Path:
    """严格白名单校验会话文件名，防路径穿越、防访问备份目录。"""
    name = Path(str(file_name or "")).name
    if not name or name != str(file_name) or not name.endswith(".json"):
        raise ValueError("非法的存档文件名")
    if name.startswith(".") or "/" in name or "\\" in name:
        raise ValueError("非法的存档文件名")
    return Path(sessions_dir or config.SESSIONS_DIR) / name


def list_session_files(sessions_dir: Path | str) -> list[Path]:
    d = Path(sessions_dir or config.SESSIONS_DIR)
    if not d.is_dir():
        return []

    def _mtime(p: Path) -> int:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return -1

    found: list[tuple[int, Path]] = []
    for p in d.glob("*.json"):
        try:
            if p.is_file() and not p.name.startswith("."):
                mt = _mtime(p)
                if mt >= 0:
                    found.append((mt, p))
        except OSError:
            continue
    found.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    return [p for _, p in found]
