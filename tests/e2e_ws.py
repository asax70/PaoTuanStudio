"""端到端测试（真实子进程服务端 + 真实离线 ASR / 声纹模型）。

运行方式：
    .venv\\Scripts\\python tests/e2e_ws.py

覆盖需求：F1–F5（流式延迟、断句、时间戳连续、校对）、F9（来源锁）、F11–F16（声纹全流程/开关/持久化/降级）、
F22–F24（标签与开关）、F25–F31（落盘、历史 >12 条、续录、新建、三种导出、实时统计刷新、备份与防删）、
F36（WebSocket 断开后录音不中断并重连恢复）、N1（不落音频）、N2/N3（稳定性）。
全部使用临时隔离目录，绝不触碰开发者本地的 sessions/ 或 voiceprints.json。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class WsClient:
    def __init__(self, ws_url: str):
        self.ws = connect(ws_url, open_timeout=15, close_timeout=1, max_size=50 * 1024 * 1024, legacy=True)
        self.base_http = ws_url.replace("ws://", "http://").replace("wss://", "https://").rsplit("/ws", 1)[0]
        self.buffer: list[dict] = []
        self.seen_segments: dict[int, dict] = {}
        self.partials: list[tuple[float, str]] = []

    def _track(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "segment":
            s = msg["segment"]
            self.seen_segments[s["id"]] = s
        elif t in ("segment_update",):
            s = msg["segment"]
            self.seen_segments[s["id"]] = s
        elif t == "all_segments" or t == "segments_meta":
            for s in msg.get("segments") or []:
                self.seen_segments[s["id"]] = s
        elif t == "partial":
            if (msg.get("text") or "").strip():
                self.partials.append((time.monotonic(), msg["text"]))

    def recv_one(self, timeout: float = 30.0) -> dict:
        raw = self.ws.recv(timeout=timeout)
        msg = json.loads(raw)
        self._track(msg)
        return msg

    def until(self, pred, timeout: float = 60.0) -> dict:
        for m in self.buffer:
            if pred(m):
                self.buffer.remove(m)
                return m
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.recv_one(timeout=max(0.5, deadline - time.monotonic()))
            if pred(msg):
                return msg
        raise TimeoutError("等待 WebSocket 事件超时")

    def send(self, obj: dict) -> None:
        self.ws.send(json.dumps(obj, ensure_ascii=False))

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def http_json(url: str):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def http_text(url: str) -> tuple[str, dict]:
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read().decode("utf-8"), {k.lower(): v for k, v in r.headers.items()}


def run_until_idle(c: WsClient, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        m = c.recv_one(timeout=max(1.0, deadline - time.monotonic()))
        if m.get("type") == "status" and m.get("status") == "idle":
            return
    raise TimeoutError("录制未在预期时间内自动停止")


def run_demo_round(c: WsClient, device: str, speed: float, title: str, tag: str) -> dict:
    print(f"\n=== {tag}：{title} ({device}, {speed}x) ===")
    c.send({"cmd": "new_session"})
    snap = c.until(lambda m: m["type"] == "snapshot_full", timeout=20)
    c.send({"cmd": "set_title", "title": title})
    t_send = time.monotonic()
    c.send({"cmd": "start", "device": device, "speed": speed})
    c.until(lambda m: m["type"] == "status" and m["status"] == "recording", timeout=60)
    run_until_idle(c, timeout=120)
    time.sleep(3.0)  # 等后台声纹向量计算收尾
    st = http_json(f"{c.base_http}/api/state")["state"]  # type: ignore[attr-defined]
    print(f"段落数={st['stats']['segments']} 时长={st['duration_seconds']}s 字数={st['stats']['chars']} 骰点={st['stats']['dice']} SAN={st['stats']['san']} 丢帧={st['dropped_frames']}")
    return st


def main() -> int:
    port = free_port()
    tmp = Path(tempfile.mkdtemp(prefix="tablelog_e2e_"))
    sessions_dir = tmp / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "TABLELOG_SESSIONS_DIR": str(sessions_dir),
        "TABLELOG_VOICEPRINTS_FILE": str(tmp / "voiceprints.json"),
        "TABLELOG_SETTINGS_FILE": str(tmp / "settings.json"),
        "TABLELOG_OOPZ_CRED_FILE": str(tmp / "oopz_credentials.json"),
        "TABLELOG_CACHE_DIR": str(tmp / "cache"),
        "TABLELOG_SILENCE_SECONDS": "2.5",
    })

    base_http = f"http://127.0.0.1:{port}"
    ws_url = f"ws://127.0.0.1:{port}/ws"

    py = str(ROOT / ".venv" / "Scripts" / "python.exe")
    if not Path(py).is_file():
        py = sys.executable
    proc = subprocess.Popen(
        [py, "run.py", "--port", str(port), "--strict-port", "--no-browser", "--no-download"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        for _ in range(80):
            try:
                st0 = http_json(base_http + "/api/state")
                break
            except Exception:
                time.sleep(0.25)
        else:
            raise RuntimeError("服务端 20 秒内未启动")

        assert st0["model"]["ready"] is True, "语音模型应就绪"
        assert st0["state"]["voiceprints"]["available"] is True, "声纹模型应就绪"
        demo_ids = [d["id"] for d in st0["devices"] if d["kind"] == "demo"]
        assert "demo:trpg" in demo_ids and "demo:human" in demo_ids
        print("[OK] 初始快照：模型就绪、两套内置示例均可用")

        c = WsClient(ws_url)
        c.base_http = base_http  # type: ignore[attr-defined]
        snap = c.until(lambda m: m["type"] == "snapshot", timeout=10)
        assert snap["type"] == "snapshot"

        # ---------- F1 实时字幕延迟 < 1.5s（1x 原速实测） ----------
        c.send({"cmd": "new_session"})
        c.until(lambda m: m["type"] == "snapshot_full")
        t0 = time.monotonic()
        c.send({"cmd": "start", "device": "demo:trpg", "speed": 1})
        c.until(lambda m: m["type"] == "status" and m["status"] == "recording", timeout=30)
        t_record_begin = time.monotonic()  # 采集真正开始的时刻（模型加载与预热已在 recording 前完成）
        first_partial_at = None
        while time.monotonic() - t_record_begin < 12:
            m = c.recv_one(timeout=10)
            if m["type"] == "partial" and m.get("text", "").strip() and first_partial_at is None:
                first_partial_at = time.monotonic() - t_record_begin
                break
        assert first_partial_at is not None, "未在 12 秒内收到中间字幕"
        # 示例 WAV 前 0.5s 为留白静音，0.5s 处开始说话
        latency_from_speech = max(0.0, first_partial_at - 0.5)
        print(f"[OK] F1 首个中间字幕延迟：采集开始后 {first_partial_at:.2f}s 收到（扣除 0.5s 开场留白后语音延迟 {latency_from_speech:.2f}s）")
        assert latency_from_speech < 1.5, f"首字延迟超标：{latency_from_speech:.2f}s"

        # 继续跑完这一场（顺便覆盖 F3/F25/F22/F23）
        c.send({"cmd": "set_title", "title": "雾港第一夜"})
        c.send({"cmd": "set_speaker", "speaker": "主持人"})
        run_until_idle(c, timeout=60)
        time.sleep(3.0)
        st1 = http_json(base_http + "/api/state")["state"]
        assert st1["stats"]["segments"] >= 5, f"预期 >=5 段，实际 {st1['stats']['segments']}"
        assert st1["stats"]["dice"] >= 1 and st1["stats"]["san"] >= 1, f"骰点/理智统计异常：{st1['stats']}"
        t0s = [s["t0"] for s in st1["segments"]]
        assert all(t0s[i] >= t0s[i - 1] - 0.05 for i in range(1, len(t0s))), "段落时间戳非单调递增"
        print(f"[OK] F2/F3/F22/F23/F30 断句落段与标签统计：{st1['stats']['segments']} 段，骰点 {st1['stats']['dice']}，理智 {st1['stats']['san']}，时间轴单调")

        # N1 原音留存：默认开启原录音（WAV 存于 sessions/recordings/ 下），时间轴与文字对齐且支持 HTTP Range 回放
        import wave as _wave
        assert st1.get("save_audio_enabled") is True and st1.get("audio", {}).get("available") is True, "默认应开启并生成原录音"
        assert not list(sessions_dir.glob("*.wav")), "根目录不应散落 wav，录音应在 recordings/ 子目录"
        main_jsons = list(sessions_dir.glob("*.json"))
        assert len(main_jsons) >= 1
        doc_disk = json.loads(main_jsons[0].read_text(encoding="utf-8"))
        assert len(doc_disk["segments"]) == st1["stats"]["segments"]
        wav_path = sessions_dir / "recordings" / Path(main_jsons[0].name).stem / "mix.wav"
        assert wav_path.is_file(), f"未找到会话原录音：{wav_path}"
        with _wave.open(str(wav_path), "rb") as _w:
            assert _w.getframerate() == 16000 and _w.getnchannels() == 1 and _w.getsampwidth() == 2
            wav_secs = _w.getnframes() / 16000.0
        assert wav_secs >= 1.0 and abs(wav_secs - st1["duration_seconds"]) < 8.0, f"录音时长与时间轴不符：wav={wav_secs}s doc={st1['duration_seconds']}s"
        audio_url = base_http + f"/api/sessions/{main_jsons[0].name}/audio"
        with urllib.request.urlopen(audio_url, timeout=15) as _r:
            body = _r.read()
            assert body[:4] == b"RIFF" and len(body) == wav_path.stat().st_size
        req = urllib.request.Request(audio_url, headers={"Range": "bytes=0-63"})
        with urllib.request.urlopen(req, timeout=15) as _r:
            assert _r.status == 206 and len(_r.read()) == 64, "录音接口应支持 HTTP Range 供进度条拖动"
        print(f"[OK] F25/N1 段落自动落盘；默认原录音 WAV 已保存（{wav_secs:.1f}s）并支持在线回听与 Range 拖动")

        # ---------- F5 编辑校对 + 立即写盘 + 历史摘要实时刷新（F30） ----------
        seg0 = st1["segments"][0]
        new_text = "人工校对后的内容：过了一个 SAN 理智值，顺利骰过。"
        c.send({"cmd": "update_segment", "id": seg0["id"], "text": new_text})
        m_upd = c.until(lambda m: m["type"] == "segment_update" and m["segment"]["id"] == seg0["id"], timeout=10)
        assert m_upd["segment"]["proofread"] is True
        c.until(lambda m: m["type"] == "sessions" and any(s["file"] == doc_disk.get("file", main_jsons[0].name) for s in m["sessions"]), timeout=10)
        doc_after = json.loads(main_jsons[0].read_text(encoding="utf-8"))
        assert doc_after["segments"][0]["text"] == new_text and doc_after["segments"][0]["proofread"] is True
        assert new_text[:6] in json.dumps(http_json(base_http + "/api/sessions")["sessions"][0], ensure_ascii=False)
        print("[OK] F5/F25/F30 编辑后 proofread 标记、标签重算、落盘与历史卡片摘要实时刷新")

        # ---------- F24 标签开关 ----------
        c.send({"cmd": "set_tags_enabled", "on": False})
        m_tags = c.until(lambda m: m["type"] == "all_segments" and m["tags_enabled"] is False)
        assert all(s["tags"] == [] for s in m_tags["segments"])
        md_off, _ = http_text(base_http + "/api/export/md")
        assert "〔骰点〕" not in md_off and "〔理智〕" not in md_off
        c.send({"cmd": "set_tags_enabled", "on": True})
        m_tags2 = c.until(lambda m: m["type"] == "all_segments" and m["tags_enabled"] is True)
        assert any(len(s["tags"]) > 0 for s in m_tags2["segments"])
        print("[OK] F24 标签开关：关闭隐藏且不新增、导出无标签；打开全部恢复")

        # ---------- F12/F11 发言人改派、增删 ----------
        c.send({"cmd": "update_segment", "id": seg0["id"], "speaker": "旁白角色"})
        m_sp = c.until(lambda m: m["type"] == "segment_update" and m["segment"]["id"] == seg0["id"], timeout=10)
        assert m_sp["segment"]["speaker"] == "旁白角色"
        c.send({"cmd": "remove_speaker", "speaker": "旁白角色"})
        m_meta = c.until(lambda m: m["type"] == "meta")
        assert "旁白角色" not in m_meta["speakers"]
        print("[OK] F11/F12 发言人改派与候选列表增删")

        # ---------- F29 三种导出（当前与指定历史） ----------
        for fmt, kw in [("md", b"#"), ("txt", "人工".encode("utf-8")), ("json", b'"stats"')]:
            body, headers = http_text(base_http + f"/api/export/{fmt}")
            assert kw in body.encode("utf-8")
            assert "attachment" in headers.get("content-disposition", "")
            body2, _ = http_text(base_http + f"/api/sessions/{main_jsons[0].name}/export/{fmt}")
            if fmt == "json":
                assert json.loads(body2)["title"] == json.loads(body)["title"]
            else:
                assert body2 == body
        print("[OK] F29 Markdown / 纯文本 / JSON 一键导出（当前与历史指定文件）")

        # ---------- F3 / F27 续录时间轴连续不重置 + F9 来源锁 ----------
        prev_max_t1 = max(s["t1"] for s in st1["segments"])
        before_files = set(p.name for p in sessions_dir.glob("*.json"))
        c.send({"cmd": "start", "device": "demo:trpg", "speed": 3})
        c.until(lambda m: m["type"] == "status" and m["status"] == "recording")
        # 尝试录制中切换来源（应报错拒绝）
        c.send({"cmd": "set_source", "device": "demo:human"})
        err_msg = c.until(lambda m: m["type"] == "error", timeout=10)
        assert "锁定" in err_msg["message"] or "来源" in err_msg["message"]
        print("[OK] F9 录制中声音来源锁定（切换被拒绝并提示）")
        # 等到出现续录段落再停
        new_segs = []
        deadline = time.time() + 25
        while time.time() < deadline and len(new_segs) < 2:
            m = c.recv_one(timeout=10)
            if m["type"] == "segment" and m["segment"]["t0"] >= prev_max_t1 - 2.0:
                new_segs.append(m["segment"])
        c.send({"cmd": "stop"})
        c.until(lambda m: m["type"] == "status" and m["status"] == "idle", timeout=30)
        st_res = http_json(base_http + "/api/state")["state"]
        cont_segs = [s for s in st_res["segments"] if s["id"] > max(x["id"] for x in st1["segments"])]
        assert cont_segs, "续录未产生新段落"
        assert cont_segs[0]["t0"] >= prev_max_t1 - 1.5, f"续读时间轴未连续：prev_t1={prev_max_t1}, new_t0={cont_segs[0]['t0']}"
        assert set(p.name for p in sessions_dir.glob("*.json")) == before_files, "续录生成了新文件而非接续原 Log"
        print(f"[OK] F3/F27 续录接续同一文件与原时间轴（上次结束 {prev_max_t1}s → 续录起始 {cont_segs[0]['t0']}s）")

        # ---------- 原录音开关：关闭后不保存新录音，重新打开恢复，已有录音不删 ----------
        wav_before = sorted(str(x) for x in (sessions_dir / "recordings").rglob("*.wav"))
        c.send({"cmd": "set_save_audio", "on": False})
        c.until(lambda m: m["type"] == "status" and m.get("save_audio_enabled") is False, timeout=10)
        c.send({"cmd": "new_session"})
        snap_off = c.until(lambda m: m["type"] == "snapshot_full", timeout=10)
        c.send({"cmd": "start", "device": "demo:trpg", "speed": 4})
        c.until(lambda m: m["type"] == "status" and m["status"] == "recording", timeout=30)
        time.sleep(1.8)
        c.send({"cmd": "stop"})
        c.until(lambda m: m["type"] == "status" and m["status"] == "idle", timeout=30)
        st_off = http_json(base_http + "/api/state")["state"]
        assert st_off["save_audio_enabled"] is False and st_off["audio"]["available"] is False, "关闭原录音开关后仍保存了录音"
        wav_after = sorted(str(x) for x in (sessions_dir / "recordings").rglob("*.wav"))
        assert wav_after == wav_before, "关闭期间产生了新的 WAV 或删除了旧录音"
        c.send({"cmd": "set_save_audio", "on": True})
        c.until(lambda m: m["type"] == "status" and m.get("save_audio_enabled") is True, timeout=10)
        print("[OK] 原录音开关关闭后不保存新录音且不删旧文件，重新开启恢复")

        # ---------- F36 WebSocket 断开后录音不中断，重连自动恢复 ----------
        c.send({"cmd": "new_session"})
        c.until(lambda m: m["type"] == "snapshot_full")
        c.send({"cmd": "start", "device": "demo:human", "speed": 1})
        c.until(lambda m: m["type"] == "status" and m["status"] == "recording")
        time.sleep(4)
        c.close()  # 模拟页面刷新/网络断开
        t_after_close = time.monotonic()
        time.sleep(3)
        st_mid = http_json(base_http + "/api/state")["state"]
        closed_for = time.monotonic() - t_after_close
        assert st_mid["status"] == "recording", f"WS 断开后录音被中断：{st_mid['status']}（已断开 {closed_for:.1f}s）"
        c2 = WsClient(ws_url)
        snap2 = c2.until(lambda m: m["type"] == "snapshot")
        assert snap2["state"]["status"] == "recording"
        run_until_idle(c2, timeout=60)
        time.sleep(2.5)
        st2 = http_json(base_http + "/api/state")["state"]
        assert st2["stats"]["segments"] >= 3
        print(f"[OK] F36 页面断开期间录音持续不中断，重连快照完整恢复（{st2['stats']['segments']} 段）")

        # ---------- F13/F14/F15 声纹：载入历史段注册 → 自动归属（示例全对）→ 开关 → 持久化 ----------
        s_human = run_demo_round(c2, "demo:human", 2.5, "真人声纹场", "声纹第1轮")
        hsegs = s_human["segments"]
        assert len(hsegs) >= 5
        human_file = s_human["file"]

        # 真人示例时间轴：0.wav 在 0.5~10.6s（说话人甲），1/2/3.wav 从约 12s 起（说话人乙）
        pure_a = [x for x in hsegs if x["t0"] < 9.0][:2]
        pure_b = [x for x in hsegs if x["t0"] >= 12.0]
        enroll_b_list = [pure_b[0], pure_b[-1]] if len(pure_b) >= 2 else [pure_b[0]]
        assert len(pure_a) >= 2 and len(enroll_b_list) >= 2, "示例应切出足够的双人独立段落"

        # 先验证「载入历史文件后拿段落注册声纹」：新建一场再从历史载回
        c2.send({"cmd": "new_session"})
        c2.until(lambda m: m["type"] == "snapshot_full")
        c2.send({"cmd": "load_session", "file": human_file})
        c2.until(lambda m: m["type"] == "snapshot_full")
        st_loaded = http_json(base_http + "/api/state")["state"]
        assert len(st_loaded["segments"]) == len(hsegs), "历史段落载入不完整"

        for x in pure_a:
            c2.send({"cmd": "vp_enroll", "id": x["id"], "name": "说话人甲"})
            c2.until(lambda m, nm="说话人甲": m.get("type") == "vp_enrolled" and m["enrolled"]["name"] == nm, timeout=20)
        for x in enroll_b_list:
            c2.send({"cmd": "vp_enroll", "id": x["id"], "name": "说话人乙"})
            c2.until(lambda m: m.get("type") == "vp_enrolled" and m["enrolled"]["name"] == "说话人乙", timeout=20)
        vp_lib = http_json(base_http + "/api/state")["state"]["voiceprints"]
        assert {s["samples"] for s in vp_lib["speakers"]} >= {2}, "多次注册样本数未累加"
        print("[OK] F13 历史归档段落可直接注册声纹 + 同一人多段注册增强（样本数=2）")

        # 第 2 轮：验证自动归属（示例全对、同人均 ≥0.8、跨人 <0.2 不误匹配）
        s_round2 = run_demo_round(c2, "demo:human", 2.5, "真人声纹场-第2轮", "声纹第2轮（自动归属）")
        r2 = s_round2["segments"]
        for seg in r2:
            print(f"   段#{seg['id']} t=[{seg['t0']:.1f}-{seg['t1']:.1f}] spk={seg['speaker']} score={seg.get('vp_score')} text={seg['text'][:18]}")

        # 归属顺序应整齐分为甲段在前、乙段在后，绝不来回串号
        labels = [1 if seg["speaker"] == "说话人甲" else 2 if seg["speaker"] == "说话人乙" else 0 for seg in r2]
        assert 0 not in labels, f"存在未归属的段落：{labels}"
        transitions = sum(1 for k in range(1, len(labels)) if labels[k] != labels[k - 1])
        assert transitions == 1 and labels[0] == 1 and labels[-1] == 2, f"示例归属出现串号：{labels}"

        # 完全落在单一说话人内部的纯净段落：相似度全部 >= 0.8
        pure_a_r2 = [seg for seg in r2 if seg["t0"] < 9.0 and seg["t1"] <= 10.6]
        pure_b_r2 = [seg for seg in r2 if seg["t0"] >= 12.0]
        assert pure_a_r2 and pure_b_r2
        for seg in pure_a_r2 + pure_b_r2:
            assert seg["vp_score"] is not None and seg["vp_score"] >= 0.8, f"同人相似度未达 0.8：{seg['vp_score']}"
        print(f"[OK] F14/F15 示例自动归属全对：甲 {len(pure_a_r2)} 段、乙 {len(pure_b_r2)} 段同人相似度均 >= 0.8，归属序列 {labels}")

        # 关闭自动归属开关：新段保持当前发言人，但仍记录匹配分数
        c2.send({"cmd": "vp_set_auto", "on": False})
        time.sleep(0.3)
        st_auto_off = http_json(base_http + "/api/state")["state"]
        assert st_auto_off["voiceprints"]["auto"] is False
        s_round3 = run_demo_round(c2, "demo:human", 2.5, "真人声纹场-第3轮", "声纹第3轮（关闭自动归属）")
        assert all(s["speaker"] == "主持人" for s in s_round3["segments"]), f"关闭后不应自动改派：{[s['speaker'] for s in s_round3['segments']]}"
        print("[OK] F14 关闭自动归属开关后不再自动改派")

        # 声纹库持久化：磁盘文件包含注册记录（重启不丢）
        vp_disk = json.loads((tmp / "voiceprints.json").read_text(encoding="utf-8"))
        assert set(vp_disk["speakers"].keys()) >= {"说话人甲", "说话人乙"}
        c2.send({"cmd": "vp_set_auto", "on": True})
        print("[OK] F14 声纹库写入 voiceprints.json 持久化")

        # ---------- F26 / F28 历史 >12 条与新建不影响旧文件 ----------
        existing = set(p.name for p in sessions_dir.glob("*.json"))
        for i in range(14):
            fake = sessions_dir / f"history_extra_{i:02d}.json"
            fake.write_text(json.dumps({
                "title": f"历史团 {i}", "date": "2027-01-01", "duration_seconds": 60 + i,
                "segments": [{"id": 1, "t0": 0, "t1": 5, "text": f"第{i}场首句测试", "speaker": "DM", "tags": []}],
            }, ensure_ascii=False), encoding="utf-8")
        all_sessions = http_json(base_http + "/api/sessions")["sessions"]
        assert len(all_sessions) >= 14, f"历史列表不应截断到 12 条，实际 {len(all_sessions)}"
        assert any("第5场首句测试" in s["preview"] for s in all_sessions)
        # 新建不影响任何旧文件内容
        snapshots_before = {p.name: p.read_bytes() for p in sessions_dir.glob("*.json")}
        c2.send({"cmd": "new_session"})
        c2.until(lambda m: m["type"] == "snapshot_full")
        for name, content in snapshots_before.items():
            assert (sessions_dir / name).read_bytes() == content, f"新建导致旧存档被改动：{name}"
        # 重启一次服务端：验证 F31 启动自动备份所有已存在存档 + F14 声纹库重启不丢
        c2.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        proc = subprocess.Popen(
            [py, "run.py", "--port", str(port), "--strict-port", "--no-browser", "--no-download"],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for _ in range(80):
            try:
                st_re = http_json(base_http + "/api/state")
                break
            except Exception:
                time.sleep(0.25)
        backup_root = sessions_dir / "_backups"
        assert backup_root.is_dir(), "已有存档的情况下启动未创建备份目录"
        b_dirs = sorted(d for d in backup_root.iterdir() if d.is_dir())
        assert b_dirs, "备份目录为空"
        latest_b = b_dirs[-1]
        for name, content in snapshots_before.items():
            assert (latest_b / name).is_file(), f"启动备份缺少 {name}"
            assert (latest_b / name).read_bytes() == content, f"启动备份内容不一致：{name}"
            assert (sessions_dir / name).read_bytes() == content, f"主存档在备份时被改动：{name}"
        sp_names = {s["name"] for s in st_re["state"]["voiceprints"]["speakers"]}
        assert {"说话人甲", "说话人乙"} <= sp_names, f"重启后声纹库丢失：{sp_names}"
        print("[OK] F26/F28/F31/F14 历史完整（≥14 条）、新建不改旧档、重启自动全量备份且主档不变、声纹库重启不丢")

        # ---------- 静音守望提示字段存在（阈值已设为 2.5s 的环境配置） ----------
        # 起一轮纯静音回放检验真实 F10 提示
        # （单元测试已用纯静音 WAV 验证 1.2s 触发；此处检查状态字段接口完整性）
        assert "silence_warn" in http_json(base_http + "/api/state")["state"]
        print("[OK] F10 静音守望字段集成正常")

        # ---------- F16 声纹模型缺失降级：另起隔离实例指向空模型目录 ----------
        tmp_missing = tmp / "missing_models"
        tmp_missing.mkdir()
        # 把 ASR 文件软链或复制成本机可用（直接设置 model_dir 为原目录，只覆盖 VP 模型文件名为不存在即可）
        from tablelog.voiceprint import VoiceprintEngine
        from tablelog.session import SessionManager
        vp_missing = VoiceprintEngine(store_path=tmp / "vp_missing.json", model_dir=ROOT / "models", model_file="not_exist_campp.onnx")
        local_mgr = SessionManager(lambda _e: None, sessions_dir=tmp / "s_missing",
                                   models_dir=ROOT / "models", voiceprint=vp_missing)
        try:
            assert local_mgr.snapshot()["voiceprints"]["available"] is False
            assert local_mgr.snapshot()["voiceprints"]["hint"]
            local_mgr.start("demo:trpg", speed=4.0)
            t_end = time.time() + 25
            while time.time() < t_end and local_mgr.snapshot()["status"] != "idle":
                time.sleep(0.3)
            assert local_mgr.snapshot()["stats"]["segments"] >= 3, "声纹缺失时转写主流程受影响"
            print("[OK] F16 声纹模型缺失时仅声纹降级，转写与落段完全不受影响")
        finally:
            local_mgr.shutdown()

        c2.close()
        # 10. Oopz 全场分轨并行核心引擎真模型验证（模拟多成员并发重叠说话 + 中途加入/离房）
        from tablelog.asr import MultiLaneASR

        ml_events: list[dict] = []
        ml = MultiLaneASR(ml_events.append)

        def load_pcm(path: str, max_frames: int) -> bytes:
            import numpy as np
            from tablelog import audio as _audio
            x, sr = _audio.read_demo_wav(path)
            x = _audio.resample_array(x, sr)
            pcm = np.clip(np.round(x * 32767.0), -32768, 32767).astype("<i2").tobytes()
            pcm += b"\x00" * ((-len(pcm)) % 640)
            return pcm[:640 * max_frames].ljust(640 * max_frames, b"\x00")

        # 只读读取仓库 tests/fixtures 示例切片，双路并发重叠同时播放
        repo_root = Path(__file__).resolve().parents[1]
        a_pcm = load_pcm(str(repo_root / "tests/fixtures/0.wav"), 450)
        b_pcm = (load_pcm(str(repo_root / "tests/fixtures/1.wav"), 450) + load_pcm(str(repo_root / "tests/fixtures/2.wav"), 450))[:640 * 450].ljust(640 * 450, b"\x00")
        ml.set_lanes([])
        ml.start(offset=0.0)
        ml.add_lane("A", "成员甲", 0.0)
        ml.add_lane("B", "成员乙", 0.0)
        t_start = time.time()
        for i in range(450):  # 1x 实时并发喂 9 秒双路重叠语音
            ml.feed_lane("A", a_pcm[i * 640:(i + 1) * 640])
            ml.feed_lane("B", b_pcm[i * 640:(i + 1) * 640])
            target = t_start + (i + 1) * 0.02
            if target > time.time():
                time.sleep(target - time.time())
        ml.stop(finalize=True)
        deadline = time.time() + 10
        while time.time() < deadline and not any(e.get("type") == "ended" for e in ml_events):
            time.sleep(0.05)
        ml.close()
        ml_finals = [e for e in ml_events if e.get("type") == "final"]
        ml_ended = [e for e in ml_events if e.get("type") == "ended"]
        assert ml.dropped_frames == 0 and len(ml_ended) == 1, f"并行识别应 0 丢帧且只回一次 ended：{ml.dropped_frames}, {ml_ended}"
        spk_set = {e["speaker"] for e in ml_finals}
        assert {"成员甲", "成员乙"}.issubset(spk_set), f"两路并发应分别归到各自名字：{spk_set}"
        assert all(e.get("source_fixed_speaker") for e in ml_finals), "并行分轨段落必须标记固定归属防声纹覆盖"
        print("[OK] 全场分轨并行真模型：两路重叠同时说话各自归名、0 丢帧、单次 ended")

        print("\n🎉 E2E 全部验收断言通过！")
        return 0
    except Exception as exc:
        print("\nE2E FAILED:", repr(exc))
        try:
            proc.terminate()
            out, _ = proc.communicate(timeout=6)
            print("=== 服务端输出末尾 ===\n", out[-3000:])
        except Exception:
            pass
        raise
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
