"""会话原始录音落盘模块（默认开启，可关闭）。

- 录音文件存放在 `sessions/recordings/<存档文件名去 .json>/` 下：
  `mix.wav` 为全场原音（16kHz / 单声道 / PCM16 WAV，所有播放器通用）；
  Oopz 分轨并行模式额外在 `tracks/` 下为每位成员（含可选机主麦）保存独立声轨，并写 `tracks.json` 清单。
- 时间轴与转写 `t0/t1` 严格对齐：
  * 单源模式直接顺序写入喂给 ASR 的同一份 PCM 帧（无重采样、无重编码，ASR 时钟即采样字节偏移）；
  * 并行模式跟随 ParallelLaneCapture 的 20ms 节拍写入一帧混音，分轨文件按全局节拍位置写入，
    后加入或中途离开的成员由 `_WavSink` 自动在空洞处补静音，因此每个文件的第 t 秒就是会话第 t 秒。
- 暂停时不写入也不推进游标（不产生暂停空白缝）；对同一存档停止后继续记录时从 `start_offset`
  对齐位置继续写，关闭时截掉残留旧尾并回写 WAV 头长度。
- 每 0.5s 回写一次 WAV 头长度并 flush：即使进程崩溃，已写入部分也是结构合法、可播放的 WAV。
- 本模块绝不删除任何录音文件或目录；不参与 sessions/*.json 的启动备份（避免每次启动复制几百 MB 音频）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import threading
from pathlib import Path
from urllib.parse import quote

import numpy as np

from . import archive, config

LANE_MAIN = "__main__"
MANIFEST_NAME = "tracks.json"
HEADER_BYTES = 44
BYTES_PER_SECOND = config.SAMPLE_RATE * 2  # 32000


def _wav_header(data_bytes: int) -> bytes:
    data_bytes = max(0, min(int(data_bytes), 0x7FFFF000))
    hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_bytes, b"WAVE",
        b"fmt ", 16, 1, 1, config.SAMPLE_RATE, BYTES_PER_SECOND, 2, 16,
        b"data", data_bytes,
    )
    assert len(hdr) == HEADER_BYTES
    return hdr


def time_to_byte_offset(seconds: float) -> int:
    """把会话秒数对齐到最近的完整 20ms 帧字节偏移。"""
    frames = int(round(max(0.0, float(seconds)) * config.SAMPLE_RATE / config.FRAME_SAMPLES))
    return frames * config.FRAME_BYTES


def recording_dir_for(sessions_dir: Path | str, json_file_name: str) -> Path:
    """由安全校验后的会话 JSON 文件名推导录音目录（不含任何用户可控子路径）。"""
    stem = Path(str(json_file_name)).stem
    return Path(sessions_dir) / "recordings" / stem


def safe_track_file_name(label: str, lane_key: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(label or "").strip()).strip(" .")[:24] or "成员"
    digest = hashlib.sha1(str(lane_key).encode("utf-8")).hexdigest()[:8]
    return f"{clean}-{digest}.wav"


class _WavSink:
    """显式字节偏移写入的 WAV 文件；pos_rel 从 0（首样本）计，自动填补偏移空洞并截掉残留尾。"""

    def __init__(self, path: Path, start_pos_rel: int = 0) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file() and self.path.stat().st_size >= HEADER_BYTES:
            self._f = self.path.open("r+b")
        else:
            self._f = self.path.open("w+b")
            self._f.write(b"\x00" * HEADER_BYTES)
        self.closed = False
        start_pos = max(0, int(start_pos_rel))
        try:
            existing_data = max(0, self.path.stat().st_size - HEADER_BYTES)
        except OSError:
            existing_data = 0
        self.high_water = min(existing_data, start_pos)
        self.pos_rel = start_pos
        self.patch_header(truncate=True)

    def write(self, data: bytes, pos_rel: int | None = None) -> None:
        if self.closed or not data:
            return
        pos = self.pos_rel if pos_rel is None else max(0, int(pos_rel))
        if pos > self.high_water:
            gap = pos - self.high_water
            self._f.seek(HEADER_BYTES + self.high_water)
            chunk = b"\x00" * min(gap, 1024 * 1024)
            while gap > 0:
                n = min(gap, len(chunk))
                self._f.write(chunk[:n])
                gap -= n
            self.high_water = pos
        self._f.seek(HEADER_BYTES + pos)
        self._f.write(data)
        self.pos_rel = pos + len(data)
        if self.pos_rel > self.high_water:
            self.high_water = self.pos_rel

    def patch_header(self, truncate: bool = False) -> None:
        if self.closed:
            return
        d = max(0, int(self.high_water))
        self._f.seek(0)
        self._f.write(_wav_header(d))
        if truncate:
            self._f.truncate(HEADER_BYTES + d)
        self._f.flush()

    def close(self) -> None:
        if self.closed:
            return
        try:
            self.patch_header(truncate=True)
            os.fsync(self._f.fileno())
        except Exception:
            pass
        self.closed = True
        try:
            self._f.close()
        except Exception:
            pass


class SessionAudioRecorder:
    """单场录音写入器：单源直写或并行分轨混音+成员独立轨。全部方法线程安全、自带锁。"""

    HEADER_PATCH_INTERVAL = 25  # 每 25 帧（0.5s）补一次 WAV 头并落盘

    def __init__(self, folder: Path | str, *, parallel: bool = False,
                 start_offset: float = 0.0, mic_key: str | None = None) -> None:
        self.folder = Path(folder)
        self.mix_path = self.folder / "mix.wav"
        self.tracks_dir = self.folder / "tracks"
        self.manifest_path = self.folder / MANIFEST_NAME
        self.parallel = bool(parallel)
        self.mic_key = mic_key if (self.parallel and mic_key) else None
        self._lock = threading.RLock()
        self._closed = False
        self._paused = False
        self._frames_since_patch = 0
        self._cursor_pos = time_to_byte_offset(start_offset)
        self._mix = _WavSink(self.mix_path, self._cursor_pos)
        self._lanes: dict[str, dict] = {}
        if self.parallel and self.manifest_path.is_file():
            # 同一存档关/开录音或停止后续录时：恢复已有分轨清单与标签，避免已在场的成员丢失昵称或被漏出清单
            for t in _load_manifest_tracks(self.folder):
                lk = t["lane_key"]
                if lk and lk not in self._lanes:
                    self._lanes[lk] = {
                        "lane_key": lk,
                        "label": t["label"],
                        "file": t["file"],
                        "sink": _WavSink(self.tracks_dir / t["file"], self._cursor_pos),
                        "buf": bytearray(),
                    }
        if self.mic_key:
            # 预注册机主麦声轨（名字暂用占位，首次收到帧或 open_lane 时更新标签不影响文件名哈希）
            self._ensure_lane_locked(self.mic_key, "我")
        if self.parallel and self._lanes:
            self._save_manifest_locked()

    def _ensure_lane_locked(self, lane_key: str, label: str = "") -> dict:
        lane = self._lanes.get(lane_key)
        if lane is None:
            label = (label or "").strip() or f"成员-{str(lane_key)[-4:]}"
            fname = safe_track_file_name(label, lane_key)
            sink = _WavSink(self.tracks_dir / fname, self._cursor_pos) if self.parallel else None
            lane = {
                "lane_key": lane_key,
                "label": label,
                "file": fname,
                "sink": sink,
                "buf": bytearray(),
            }
            self._lanes[lane_key] = lane
            self._save_manifest_locked()
        elif label and label.strip() and lane["label"] != label.strip():
            lane["label"] = label.strip()
            self._save_manifest_locked()
        return lane

    def _save_manifest_locked(self) -> None:
        if not self.parallel:
            return
        try:
            archive.atomic_write_json(self.manifest_path, {
                "version": 1,
                "tracks": [
                    {"file": ln["file"], "label": ln["label"], "lane_key": ln["lane_key"]}
                    for ln in self._lanes.values()
                ],
            })
        except Exception:
            pass

    def open_lane(self, lane_key: str, label: str = "") -> None:
        """注册/更新一条声轨的名字（不改变已生成的文件名与音频位置）。"""
        if not self.parallel:
            return
        with self._lock:
            if self._closed:
                return
            self._ensure_lane_locked(str(lane_key), str(label or ""))

    def push(self, pcm: bytes) -> None:
        """单源模式：写入一段喂给 ASR 的原始 PCM 帧。"""
        if not pcm:
            return
        with self._lock:
            if self._closed or self._paused or self.parallel:
                return
            self._mix.write(bytes(pcm), pos_rel=self._cursor_pos)
            self._cursor_pos += len(pcm)
            self._frames_since_patch += 1
            if self._frames_since_patch >= self.HEADER_PATCH_INTERVAL:
                self._frames_since_patch = 0
                self._mix.patch_header()

    def push_lane_pcm(self, lane_key: str, pcm: bytes, label: str = "") -> None:
        """并行模式下非节拍源（本机麦克风独立采集线程）的字节流缓冲。"""
        if not pcm:
            return
        with self._lock:
            if self._closed or self._paused or not self.parallel:
                return
            lane = self._ensure_lane_locked(str(lane_key), str(label or ""))
            lane["buf"].extend(pcm)
            max_buf = config.FRAME_BYTES * 100  # 2 秒上限，防积压丢旧
            if len(lane["buf"]) > max_buf:
                del lane["buf"][: len(lane["buf"]) - max_buf]

    def on_capture_tick(self, frames: dict[str, bytes]) -> None:
        """ParallelLaneCapture 每完成一拍（20ms）回调一次：写入全场混音与各在场成员独立轨。"""
        if not self.parallel:
            return
        with self._lock:
            if self._closed or self._paused:
                return
            fb = config.FRAME_BYTES
            pos = self._cursor_pos
            cur_frames: dict[str, bytes] = {}
            for k, f in (frames or {}).items():
                if f and len(f) == fb:
                    key = str(k)
                    self._ensure_lane_locked(key)
                    cur_frames[key] = bytes(f)
            if self.mic_key:
                mlane = self._lanes.get(self.mic_key)
                if mlane is not None and len(mlane["buf"]) > 0:
                    take = min(len(mlane["buf"]), fb) & ~1
                    chunk = bytes(mlane["buf"][:take])
                    del mlane["buf"][:take]
                    if chunk:
                        cur_frames[self.mic_key] = chunk + b"\x00" * (fb - len(chunk))
            acc = np.zeros(config.FRAME_SAMPLES, dtype=np.int32)
            for key, f in cur_frames.items():
                lane = self._ensure_lane_locked(key)
                if lane["sink"] is not None:
                    lane["sink"].write(f, pos_rel=pos)
                acc[:config.FRAME_SAMPLES] += np.frombuffer(f, dtype="<i2").astype(np.int32)
            # 正常电平求和混音；仅多人同时大声重叠超幅时削顶保护
            mix_bytes = np.clip(acc, -32768, 32767).astype("<i2").tobytes()
            self._mix.write(mix_bytes, pos_rel=pos)
            self._cursor_pos = pos + fb
            self._frames_since_patch += 1
            if self._frames_since_patch >= self.HEADER_PATCH_INTERVAL:
                self._frames_since_patch = 0
                self._mix.patch_header()
                for ln in self._lanes.values():
                    if ln["sink"] is not None:
                        ln["sink"].patch_header()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            if self._closed:
                return
            self._paused = bool(paused)
            if self._paused:
                for ln in self._lanes.values():
                    ln["buf"].clear()
                self._mix.patch_header()
                for ln in self._lanes.values():
                    if ln["sink"] is not None:
                        ln["sink"].patch_header()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._save_manifest_locked()
            try:
                self._mix.close()
            except Exception:
                pass
            for ln in self._lanes.values():
                if ln["sink"] is not None:
                    try:
                        ln["sink"].close()
                    except Exception:
                        pass


# ---------------------------------------------------------------------- 查询（供状态与 HTTP 接口使用）

def _load_manifest_tracks(folder: Path) -> list[dict]:
    mp = folder / MANIFEST_NAME
    out: list[dict] = []
    if not mp.is_file():
        return out
    try:
        doc = json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        return out
    seen: set[str] = set()
    for item in (doc.get("tracks") if isinstance(doc, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("file") or "")
        fname = Path(raw).name
        if not fname or fname != raw or not fname.endswith(".wav") or fname.startswith(".") or fname in seen:
            continue
        seen.add(fname)
        out.append({
            "file": fname,
            "label": str(item.get("label") or Path(fname).stem),
            "lane_key": str(item.get("lane_key") or ""),
        })
    return out


def list_audio_for_session(sessions_dir: Path | str, file_name: str | None) -> dict:
    """返回某存档当前可用的原音播放/下载信息（无录音时 available=False）。"""
    if not file_name:
        return {"available": False, "mix_url": None, "download_url": None,
                "duration_seconds": 0.0, "tracks": []}
    try:
        archive.safe_session_path(file_name, sessions_dir)
    except Exception:
        return {"available": False, "mix_url": None, "download_url": None,
                "duration_seconds": 0.0, "tracks": []}
    folder = recording_dir_for(sessions_dir, file_name)
    base = f"/api/sessions/{quote(str(file_name))}/audio"
    mix_path = folder / "mix.wav"
    mix_ok = False
    dur = 0.0
    try:
        if mix_path.is_file():
            sz = mix_path.stat().st_size
            if sz > HEADER_BYTES:
                mix_ok = True
                dur = round((sz - HEADER_BYTES) / float(BYTES_PER_SECOND), 2)
    except OSError:
        mix_ok = False
    tracks = []
    for t in _load_manifest_tracks(folder):
        tp = folder / "tracks" / t["file"]
        try:
            if not tp.is_file() or tp.stat().st_size <= HEADER_BYTES:
                continue
        except OSError:
            continue
        tq = quote(t["file"])
        tracks.append({
            "file": t["file"],
            "label": t["label"],
            "lane_key": t["lane_key"],
            "url": f"{base}?track={tq}",
            "download_url": f"{base}?track={tq}&download=1",
        })
    return {
        "available": bool(mix_ok or tracks),
        "mix_url": f"{base}" if mix_ok else (tracks[0]["url"] if tracks else None),
        "download_url": f"{base}?download=1" if mix_ok else None,
        "duration_seconds": dur,
        "tracks": tracks,
    }


def resolve_audio_file(sessions_dir: Path | str, file_name: str, track: str | None = None) -> Path | None:
    """严格校验会话文件名与 track 参数（track 必须存在于录音清单里），返回安全路径。"""
    json_path = archive.safe_session_path(file_name, sessions_dir)
    if not json_path.is_file():
        return None
    folder = recording_dir_for(sessions_dir, file_name)
    if track is None or str(track) in ("", "mix"):
        p = folder / "mix.wav"
        return p if p.is_file() and p.stat().st_size > HEADER_BYTES else None
    raw = str(track)
    fname = Path(raw).name
    if fname != raw or not fname.endswith(".wav") or fname.startswith("."):
        return None
    allowed = {t["file"] for t in _load_manifest_tracks(folder)}
    if fname not in allowed:
        return None
    p = folder / "tracks" / fname
    try:
        return p if p.is_file() and p.stat().st_size > HEADER_BYTES else None
    except OSError:
        return None
