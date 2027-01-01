"""核心单元测试（pytest）：无需麦克风，全部在临时目录隔离运行。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from tablelog import archive, audio, config, exporter, models, server as tl_server, tags
from tablelog.asr import StreamingASR
from tablelog.oopz.api import OopzApi, OopzError
from tablelog.oopz.bridge import OopzBridge
from tablelog.session import SessionManager
from tablelog.voiceprint import VoiceprintEngine


# ---------------------------------------------------------------- F22–F24 标签
def test_tags_rules():
    assert "骰点" in tags.tag_text("我先过一个侦查检定")
    assert "骰点" in tags.tag_text("投个 d100 看看运气")
    assert "骰点" in tags.tag_text("Roll for 闪避！")
    assert "理智" in tags.tag_text("理智检定失败，掉 2 点 SAN")
    assert "理智" in tags.tag_text("看到邪神开始发疯，SAN 值狂掉")
    assert tags.tag_text("今天天气真不错，我们去喝奶茶吧") == []
    # 英文普通词不应误触发 SAN
    assert "理智" not in tags.tag_text("I saw a sanction paper on the desk")


# ---------------------------------------------------------------- F29–F30 导出
def _sample_doc(tags_on=True):
    return {
        "title": "雾港第一夜",
        "date": "2027-01-01",
        "duration_seconds": 125.4,
        "tags_enabled": tags_on,
        "segments": [
            {"id": 1, "t0": 1.2, "t1": 4.5, "text": "过个侦查检定", "speaker": "DM", "tags": ["骰点"], "proofread": True},
            {"id": 2, "t0": 5.0, "t1": 9.2, "text": "理智 SAN 掉了", "speaker": "阿杰", "tags": ["理智"], "proofread": False},
        ],
    }


def test_export_formats_and_stats():
    doc = _sample_doc()
    st = exporter.compute_stats(doc)
    assert st["segments"] == 2 and st["dice"] == 1 and st["san"] == 1 and st["edited"] == 1
    assert st["chars"] == len("过个侦查检定") + len("理智 SAN 掉了")

    md = exporter.to_markdown(doc)
    assert md.startswith("# 雾港第一夜") and "[00:01]" in md and "〔骰点〕" in md and "理智 1" in md
    txt = exporter.to_txt(doc)
    assert "雾港第一夜" in txt and "理智" in txt
    js = json.loads(exporter.to_json(doc))
    assert js["stats"]["san"] == 1 and js["segments"][0]["tags"] == ["骰点"]


def test_export_tags_disabled_hidden():
    doc = _sample_doc(tags_on=False)
    md = exporter.to_markdown(doc)
    assert "〔骰点〕" not in md and "〔理智〕" not in md
    # 关闭标签时导出摘要行与统计计数也应归零，不泄漏隐藏的骰点/理智计数
    assert "骰点 0" in md and "理智 0" in md
    assert "骰点：0" in exporter.to_txt(doc)
    js = json.loads(exporter.to_json(doc))
    assert all(s["tags"] == [] for s in js["segments"])
    assert js["stats"]["dice"] == 0 and js["stats"]["san"] == 0


def test_safe_filename():
    assert "/" not in exporter.safe_filename("雾港/第一章", "2027-01-01", "md")
    assert exporter.safe_filename("", "", "txt").endswith(".txt")


# ---------------------------------------------------------------- F25 / F31 存档与备份
def test_archive_never_deletes_and_backs_up(tmp_path: Path):
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    for i in range(5):
        (sdir / f"s{i}.json").write_text(json.dumps({"title": f"t{i}", "segments": []}), encoding="utf-8")

    with pytest.raises(ValueError):
        archive.safe_session_path("../evil.json", sdir)
    with pytest.raises(ValueError):
        archive.safe_session_path("sub/a.json", sdir)
    with pytest.raises(ValueError):
        archive.safe_session_path("a.txt", sdir)

    # 连续备份 14 次，触发滚动清理旧备份快照，但主存档一个都不能少
    for _ in range(14):
        archive.backup_sessions(sdir)
        time.sleep(0.01)
    backups_root = sdir / "_backups"
    backup_dirs = [d for d in backups_root.iterdir() if d.is_dir()]
    assert len(backup_dirs) <= archive.MAX_BACKUP_SETS
    remaining = sorted(p.name for p in sdir.glob("*.json"))
    assert remaining == ["s0.json", "s1.json", "s2.json", "s3.json", "s4.json"]
    # 最近一次备份里包含全部 5 份主存档副本
    latest = sorted(backups_root.iterdir())[-1]
    assert len(list(latest.glob("*.json"))) == 5


def test_start_bat_uses_crlf_no_bom():
    """Windows 批处理必须为 CRLF 且无 UTF-8 BOM，否则 cmd 块解析错乱导致双击闪退。"""
    raw = (Path(__file__).resolve().parent.parent / "start.bat").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.startswith(b"@echo off\r\n")
    assert raw.count(b"\n") > 0
    assert raw.count(b"\r\n") == raw.count(b"\n"), "start.bat 存在裸 LF 换行，双击会被 cmd 解析错乱"


def test_no_code_deletes_session_json():
    """F31 代码审计：主存档无删除接口；临时文件清理仅限 archive 的 tmp 变量，rmtree 仅限合规快照轮转。"""
    import ast
    pkg = Path(__file__).resolve().parent.parent / "tablelog"
    for py_file in pkg.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = ""
            if isinstance(func, ast.Attribute):
                name = func.attr
            elif isinstance(func, ast.Name):
                name = func.id
            if name in ("remove", "unlink") or (isinstance(func, ast.Attribute) and func.attr == "rmtree"):
                # 禁止 os.remove / os.unlink（主存档删除风险面）
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "os":
                    pytest.fail(f"{py_file.name} 包含 os.{func.attr} 删除调用")
                # shutil.rmtree 只允许出现在 archive.rotate_backups 的快照目录清理中
                if name == "rmtree" or (isinstance(func, ast.Attribute) and func.attr == "rmtree"):
                    if py_file.name != "archive.py":
                        pytest.fail(f"{py_file.name} 包含非预期的 rmtree 目录删除调用")
                # 文件 unlink 仅允许 archive.py 清理名为 tmp 的临时文件
                if name == "unlink":
                    if py_file.name != "archive.py":
                        pytest.fail(f"{py_file.name} 包含非临时文件 unlink 调用")
                    recv = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else None
                    if recv != "tmp" or node.args:
                        pytest.fail(f"{py_file.name} 的 unlink 只能作用于临时 tmp 文件：recv={recv}")


# ---------------------------------------------------------------- 音频重采样与打包
def test_resampler_and_frame_packer():
    sr_in = 48000
    t = np.arange(sr_in * 2) / sr_in
    x = np.sin(2 * np.pi * 440 * t).astype(np.float32) * 0.5
    rs = audio.StreamingResampler(sr_in, 16000)
    out = np.concatenate([rs.process(x[i:i + 997]) for i in range(0, len(x), 997)])
    # 输出长度约为 2 秒 * 16000 = 32000（±少量边界样本）
    assert abs(len(out) - 32000) < 32
    # 过零率对应 ~440Hz（每秒 ~880 次过零）
    crossings = int(np.sum(np.diff(np.signbit(out[:16000]))))
    assert 800 <= crossings <= 960

    packer = audio.FramePacker()
    frames = []
    for i in range(0, len(x), 333):
        frames.extend(packer.feed(rs.process(x[i:i + 333])))
    assert all(len(f) == config.FRAME_BYTES == 640 for f in frames)


# ---------------------------------------------------------------- N2 背压与 run 隔离
class _SlowFakeRecognizer:
    def __init__(self, delay=0.04):
        self.delay = delay

    def create_stream(self):
        return type("FakeStream", (), {"chunks": []})()

    def is_ready(self, s):
        return True

    def decode_stream(self, s):
        time.sleep(self.delay)

    def accept(self, s):
        pass


def test_asr_backpressure_and_run_isolation(monkeypatch):
    class FakeStream:
        def __init__(self):
            self.samples = []

        def accept_waveform(self, sr, arr):
            self.samples.extend(arr)

        def input_finished(self):
            pass

    class FakeRec:
        def create_stream(self):
            return FakeStream()

        def is_ready(self, s):
            return False  # 不触发 decode，构造无解码纯排队

        def decode_stream(self, s):
            pass

        def get_result(self, s):
            return ""

        def is_endpoint(self, s):
            return False

        def reset(self, s):
            pass

    monkeypatch.setattr(config, "MAX_QUEUED_FRAMES", 20)
    events = []
    asr = StreamingASR(events.append, recognizer_factory=lambda: FakeRec())
    run1 = asr.start(offset=0)
    # 模拟慢消费导致队列满：直接填 200 帧，丢弃数应 > 0
    for _ in range(200):
        asr.feed(b"\x00\x00" * 320)
    assert asr.dropped_frames > 0
    # 直接给 worker 塞一个慢 stop 以隔离下一轮的旧帧
    asr.stop(finalize=False)
    run2 = asr.start(offset=10.0)
    assert run2 > run1
    asr.close()


# ---------------------------------------------------------------- F14 / F16 声纹降级与持久化
def test_voiceprint_store_persistence_and_degrade(tmp_path: Path):
    vp_file = tmp_path / "vp.json"
    # 指定一个不存在的模型文件名 -> 模型缺失降级
    eng = VoiceprintEngine(store_path=vp_file, model_dir=tmp_path, model_file="missing_campp.onnx")
    st = eng.status()
    assert st["available"] is False
    assert st["hint"]
    assert eng.compute_pcm(b"\x00\x00" * 32000) is None

    # 用模拟向量测质心注册、匹配与阈值
    a = np.zeros(192, dtype=np.float32); a[0] = 1.0
    b = np.zeros(192, dtype=np.float32); b[1] = 1.0
    eng.enroll("甲", a.tolist())
    eng.enroll("甲", a.tolist())
    eng.enroll("乙", b.tolist())
    assert eng.match(a) == ("甲", 1.0)
    assert eng.match(b)[0] == "乙"
    eng.set_auto(False)
    eng.set_threshold(0.65)

    # 重启（新建实例读取同一 voiceprints.json）数据不丢
    eng2 = VoiceprintEngine(store_path=vp_file, model_dir=tmp_path, model_file="missing_campp.onnx")
    assert eng2.auto_enabled() is False
    assert abs(eng2.status()["threshold"] - 0.65) < 1e-6
    assert {s["name"] for s in eng2.status()["speakers"]} == {"甲", "乙"}
    assert eng2.forget("乙") is True
    assert len(eng2.status()["speakers"]) == 1


# ---------------------------------------------------------------- F10 静音守望（真实线程触发）
def test_silence_watchdog(tmp_path: Path, monkeypatch):
    import wave
    silent_wav = tmp_path / "silent.wav"
    with wave.open(str(silent_wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000 * 6)  # 6 秒纯静音

    monkeypatch.setattr(config, "DEMO_DEVICES", [{"id": "demo:silent", "name": "静音测试", "kind": "demo", "path": str(silent_wav)}])
    monkeypatch.setattr(config, "SILENCE_TIMEOUT_SECONDS", 1.2)

    events = []
    mgr = SessionManager(lambda e: events.append(e), sessions_dir=tmp_path / "sessions",
                         voiceprint=VoiceprintEngine(store_path=tmp_path / "vp.json", model_file="none.onnx"))
    try:
        mgr.start("demo:silent", speed=1.0)
        deadline = time.time() + 4
        while time.time() < deadline and not mgr.snapshot()["silence_warn"]:
            time.sleep(0.1)
        assert mgr.snapshot()["silence_warn"] is True
        assert any(e.get("type") == "silence" and e.get("warn") for e in events)
    finally:
        mgr.stop()
        time.sleep(0.3)
        mgr.shutdown()


# ---------------------------------------------------------------- F24 会话内标签开关
def test_session_tags_toggle_and_speaker_ops(tmp_path: Path):
    events = []
    mgr = SessionManager(lambda e: events.append(e), sessions_dir=tmp_path / "sessions",
                         voiceprint=VoiceprintEngine(store_path=tmp_path / "vp.json", model_file="none.onnx"))
    try:
        # 直接注入两条模拟落段来测标签开关、改派、删除与增删发言人逻辑
        with mgr._lock:
            mgr._status = "recording"
            mgr._segments.append({
                "id": 1, "t0": 0.0, "t1": 3.0, "text": "过一个侦查检定", "speaker": "主持人",
                "tags": ["骰点"], "proofread": False, "manual_speaker": False, "vp_name": None, "vp_score": None, "emb": None,
            })
            mgr._save_locked()
            mgr._status = "idle"
        assert mgr.snapshot()["segments"][0]["tags"] == ["骰点"]

        mgr.set_tags_enabled(False)
        assert mgr.snapshot()["segments"][0]["tags"] == []
        assert mgr.snapshot()["tags_enabled"] is False

        mgr.set_tags_enabled(True)
        assert mgr.snapshot()["segments"][0]["tags"] == ["骰点"]

        # 编辑文字 -> 标记已人工校对；改派发言人 -> 不强制改 proofread
        mgr.update_segment(1, text="失去理智 SAN 下降")
        assert mgr.snapshot()["segments"][0]["proofread"] is True
        assert mgr.snapshot()["segments"][0]["tags"] == ["理智"]
        mgr.update_segment(1, speaker="阿杰")
        assert mgr.snapshot()["segments"][0]["speaker"] == "阿杰"
        assert mgr.snapshot()["segments"][0]["proofread"] is True

        # 增删发言人候选列表不删段落、不删存档文件
        before_files = set(p.name for p in (tmp_path / "sessions").glob("*.json"))
        mgr.remove_speaker("阿杰")
        assert "阿杰" not in mgr.snapshot()["speakers"]
        assert mgr.snapshot()["segments"][0]["speaker"] == "阿杰"  # 段落正文归属保留
        after_files = set(p.name for p in (tmp_path / "sessions").glob("*.json"))
        assert before_files == after_files
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------- F17–F21 Oopz 签名与按人分路
def _gen_key_and_creds():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    creds = {
        "person_uid": "987654321",
        "jwt_token": "jwt-token-123",
        "device_id": "device-uuid-1",
        "private_key": pem,
        "agora_app_id": "358eebceadb94c2a9fd91ecd7b341602",
    }
    return key, creds


def test_oopz_api_sign_and_endpoints(monkeypatch, tmp_path: Path):
    key, creds = _gen_key_and_creds()
    captured = []

    class FakeResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=20):
        body = req.data.decode("utf-8") if req.data else ""
        from urllib.parse import urlparse
        parsed = urlparse(req.full_url)
        url_path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        ts = req.headers["Oopz-time"]
        sign = req.headers["Oopz-sign"]
        sign_str = hashlib.md5((url_path + body).encode()).hexdigest() + ts
        # 用公钥验证 RSA-PKCS1v15-SHA256 签名
        key.public_key().verify(base64.b64decode(sign), sign_str.encode(), padding.PKCS1v15(), hashes.SHA256())
        captured.append((req.get_method(), url_path, body))

        if "channel/enter" in url_path:
            data = {"roomId": "room-888", "supplierSign": "agora-token-abc"}
        elif "membersByChannels" in url_path:
            data = {"channelMembers": {"555": [{"uid": "111"}, {"uid": "987654321"}]}}
        elif "personInfos" in url_path:
            data = [{"uid": "111", "name": "小明"}]
        else:
            data = {}
        return FakeResp(json.dumps({"status": True, "data": data}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    api = OopzApi(creds)
    enter = api.enter_voice_channel("888", "555")
    assert enter["roomId"] == "room-888" and enter["supplierSign"] == "agora-token-abc"
    members = api.channel_members("888", ["555"])
    assert members["555"] == ["111", "987654321"]
    names = api.person_infos(["111"])
    assert names["111"] == "小明"
    assert len(captured) >= 4


def test_oppz_bridge_per_user_queues_and_mix(tmp_path: Path):
    bridge = OopzBridge(credentials_path=tmp_path / "c.json", work_dir=tmp_path / "work", notify=lambda _m: None)
    try:
        bridge._running = True
        # 两个成员各自推 20ms 音频（16k 下 320 样本）
        pcm_a = (np.ones(320, dtype=np.int16) * 1000).tobytes()
        pcm_b = (np.ones(320, dtype=np.int16) * 2000).tobytes()
        bridge._push_pcm("userA", pcm_a)
        bridge._push_pcm("userB", pcm_b)
        bridge._tracks["userA"]["name"] = "小明"
        bridge._tracks["userB"]["name"] = "小红"

        devs = bridge.devices()
        names = [d["name"] for d in devs]
        assert "Oopz · 小明" in names and "Oopz · 小红" in names
        assert any(d["id"] == "oopz:mix" for d in devs)
        spk_names = {d.get("speaker_name") for d in devs}
        assert "小明" in spk_names and "小红" in spk_names

        # 单独拉 userA 队列只能拿到 userA 的数据
        popped_a = bridge._pop_queue("userA", 640)
        assert popped_a == pcm_a
        popped_b = bridge._pop_queue("userB", 640)
        assert popped_b == pcm_b

        # 全员混音：两路叠加应为 3000
        bridge._push_pcm("userA", pcm_a)
        bridge._push_pcm("userB", pcm_b)
        mixed = bridge._mix_frame()
        arr = np.frombuffer(mixed, dtype="<i2")
        assert int(arr[0]) == 3000
    finally:
        bridge._running = False
        bridge.stop()


def test_oppz_credentials_saved_gitignored(tmp_path: Path):
    _, creds = _gen_key_and_creds()
    cred_path = tmp_path / "oopz_credentials.json"
    bridge = OopzBridge(credentials_path=cred_path, work_dir=tmp_path / "w")
    bridge.save_credentials(creds)
    assert bridge.credentials_present()
    loaded = json.loads(cred_path.read_text(encoding="utf-8"))
    assert loaded["person_uid"] == "987654321"

    gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    assert "oopz_credentials.json" in gitignore
    assert "models/" in gitignore or "models/*.onnx" in gitignore
    assert "sessions/" in gitignore


# ---------------------------------------------------------------- N5 模型下载与 SHA-256 校验
def test_model_download_and_sha256_verify(monkeypatch, tmp_path: Path):
    import http.server
    import threading

    payload = b"fake model bytes for hash verification" * 50
    sha = hashlib.sha256(payload).hexdigest()
    size = len(payload)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        name = "fake_encoder.onnx"
        monkeypatch.setattr(config, "ASR_FILES", [(name, size, sha)])
        monkeypatch.setattr(config, "ASR_SOURCES", [("local-test", f"http://127.0.0.1:{port}")])
        monkeypatch.setattr(config, "ASR_TOTAL_BYTES", size)
        monkeypatch.setattr(config, "VP_MODEL", ("unused_vp.onnx", 1, "0" * 64, []))

        dest = tmp_path / "models"
        st = models.download_models(kind="asr", models_dir=dest)
        assert st["asr"]["ready"] is True
        assert (dest / name).read_bytes() == payload

        # 哈希不匹配（同字节数但内容损坏）必须识别为缺失并拒绝当作就绪
        (dest / name).write_bytes(b"X" * size)
        assert models.asr_status(dest)["ready"] is False
        assert models.missing_asr_files(dest) == [name]
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- 审查修复回归测试
def _make_mgr(tmp_path: Path, events: list | None = None) -> SessionManager:
    vp = VoiceprintEngine(store_path=tmp_path / "vp.json", model_dir=tmp_path, model_file="none.onnx")
    return SessionManager(events.append if events is not None else (lambda _e: None),
                          sessions_dir=tmp_path / "sessions", voiceprint=vp)


def test_backup_rotation_preserves_user_folders_and_backs_up_voiceprints(tmp_path: Path):
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    for i in range(5):
        (sdir / f"s{i}.json").write_text(json.dumps({"title": f"t{i}", "segments": []}), encoding="utf-8")
    broot = sdir / "_backups"
    keep_dir = broot / "user_keep_me"
    keep_dir.mkdir(parents=True)
    (keep_dir / "笔记.txt").write_text("不要删我", encoding="utf-8")
    manual_dir = broot / "manual-copy"
    manual_dir.mkdir()
    vp_file = tmp_path / "voiceprints.json"
    vp_file.write_text(json.dumps({"speakers": {"甲": {"embedding": [0.1] * 192}}}), encoding="utf-8")

    for _ in range(14):
        archive.backup_sessions(sdir, extra_files=[vp_file])
        time.sleep(0.01)

    assert (keep_dir / "笔记.txt").read_text(encoding="utf-8") == "不要删我"
    assert manual_dir.is_dir(), "非时间戳快照命名的用户文件夹绝不能被轮转删除"
    snap_dirs = sorted((d for d in broot.iterdir() if d.is_dir() and archive.SNAPSHOT_DIR_RE.match(d.name)),
                       key=archive._snapshot_sort_key)
    assert 0 < len(snap_dirs) <= archive.MAX_BACKUP_SETS
    latest = snap_dirs[-1]
    assert (latest / "_extra" / "voiceprints.json").is_file(), "启动备份应同时保留声纹库快照"
    assert len(list(sdir.glob("*.json"))) == 5


def test_vp_model_download_uses_full_urls_and_retries_on_bad_hash(monkeypatch, tmp_path: Path):
    import http.server
    import threading as _th

    good = b"VALID_CAMPP_MODEL_BYTES" * 40
    bad = b"X" * len(good)
    sha = hashlib.sha256(good).hexdigest()
    size = len(good)
    local_name = "local_campplus_name.onnx"
    remote_name = "3dspeaker_remote_real_name.onnx"  # 远端文件名故意与本地名不同
    path_a = f"/mirror-a/{remote_name}"
    path_b = f"/mirror-b/{remote_name}"
    seen_paths: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_paths.append(self.path)
            payload = bad if self.path == path_a else good
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    _th.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url_a = f"http://127.0.0.1:{port}{path_a}"
        url_b = f"http://127.0.0.1:{port}{path_b}"
        monkeypatch.setattr(config, "VP_MODEL", (local_name, size, sha, [url_a, url_b]))
        dest = tmp_path / "models"
        st = models.download_models(kind="vp", models_dir=dest)
        assert st["vp"]["available"] is True
        assert (dest / local_name).read_bytes() == good, "源 A 哈希错误后应换源 B 下载正确文件"
        assert set(seen_paths) <= {path_a, path_b}, f"下载请求路径被错误拼接：{seen_paths}"
        assert path_b in seen_paths, "源 A 校验失败后必须实际请求源 B"
    finally:
        srv.shutdown()


def test_voiceprint_load_failure_recovers_without_restart(monkeypatch, tmp_path: Path):
    import sherpa_onnx

    state = {"fail": True, "constructs": 0}

    class FakeStream:
        def accept_waveform(self, *a):
            pass

        def input_finished(self):
            pass

    class FakeExt:
        def __init__(self, _cfg):
            state["constructs"] += 1
            if state["fail"]:
                raise RuntimeError("模拟模型文件损坏")
            self.dim = 192

        def create_stream(self):
            return FakeStream()

        def compute(self, _s):
            return [0.01] * 192

    monkeypatch.setattr(sherpa_onnx, "SpeakerEmbeddingExtractorConfig", lambda **kw: kw)
    monkeypatch.setattr(sherpa_onnx, "SpeakerEmbeddingExtractor", FakeExt)

    mdir = tmp_path / "m"
    mdir.mkdir()
    mf = mdir / "custom_campp.onnx"
    mf.write_bytes(b"a" * 1_100_000)
    eng = VoiceprintEngine(store_path=tmp_path / "vp.json", model_dir=mdir, model_file=mf.name)
    pcm = b"\x01\x00" * 32000
    assert eng.compute_pcm(pcm) is None
    assert eng.status()["available"] is False and eng.status()["hint"]
    # 文件未变化时重复调用不会反复重试卡死
    assert eng.compute_pcm(pcm) is None
    assert state["constructs"] == 1
    # 替换/重新下载模型文件后无需重启进程即可恢复
    mf.write_bytes(b"b" * 1_100_200)
    state["fail"] = False
    assert eng.compute_pcm(pcm) == [0.01] * 192
    assert eng.status()["available"] is True

    # 模型原本缺失也不应锁死：补齐模型文件后立即可用
    mf2 = mdir / "later_campp.onnx"
    eng2 = VoiceprintEngine(store_path=tmp_path / "vp2.json", model_dir=mdir, model_file=mf2.name)
    assert eng2.compute_pcm(pcm) is None
    mf2.write_bytes(b"c" * 1_100_000)
    assert eng2.compute_pcm(pcm) == [0.01] * 192


def test_oppz_single_user_capture_lossless_for_nonstandard_chunks(tmp_path: Path):
    bridge = OopzBridge(credentials_path=tmp_path / "c.json", work_dir=tmp_path / "w")
    # 30 个 680B 包（每包 340 个采样，模拟浏览器实际回传的非 640B 整数倍块）
    samples = np.arange(1000, 1000 + 30 * 340, dtype=np.int16)
    full_bytes = samples.tobytes()
    for i in range(30):
        bridge._push_pcm("u", full_bytes[i * 680:(i + 1) * 680])
    frames: list[bytes] = []
    cap = bridge.capture_for("oopz:u", on_frame=frames.append)
    try:
        cap.start()
        time.sleep(0.35)
    finally:
        cap.stop()
        cap.join(timeout=3)
        bridge.stop()
    assert frames and all(len(f) == config.FRAME_BYTES for f in frames)
    joined = b"".join(frames)
    assert len(joined) >= 10000, "预存缓冲充足时不应欠载丢帧"
    assert joined == full_bytes[:len(joined)], "单人 Oopz 输出必须与输入字节流逐字节一致（无截尾、无丢样、无插零）"

    # 空队列持续无声超过约 60ms 后应输出整帧零数据以推进静音端点
    silent_frames: list[bytes] = []
    cap2 = bridge.capture_for("oopz:empty", on_frame=silent_frames.append)
    try:
        cap2.start()
        time.sleep(0.25)
    finally:
        cap2.stop()
        cap2.join(timeout=3)
    assert len(silent_frames) >= 5 and all(len(f) == config.FRAME_BYTES for f in silent_frames)
    assert silent_frames[-1] == b"\x00" * config.FRAME_BYTES


def test_oppz_member_lifecycle_events_and_poll_sync(tmp_path: Path):
    class FakeApi:
        creds = {"person_uid": "999"}
        online = ["111", "222", "999"]

        def channel_members(self, area, channels):
            return {channels[0]: list(self.online)}

        def person_infos(self, uids):
            return {u: ("小明" if u == "111" else f"用户{u}") for u in uids}

    bridge = OopzBridge(credentials_path=tmp_path / "c.json", work_dir=tmp_path / "w")
    fake_api = FakeApi()
    bridge._api = fake_api  # type: ignore[assignment]
    bridge._running = True
    bridge._area, bridge._channel = "888", "555"
    bridge.notify = lambda _m: None
    try:
        bridge._refresh_members()
        assert any(d["speaker_name"] == "小明" for d in bridge.devices())

        # 真实音轨到达后合并占位来源，不重复列同一成员
        bridge._push_pcm("111", b"\x01\x00" * 320)
        devs = [d for d in bridge.devices() if d.get("speaker_name") == "小明"]
        assert len(devs) == 1 and devs[0]["speaker_name"] == "小明"
        assert devs[0]["id"] == "oopz:111"

        # 静音/停麦（user-unpublished）人还在频道，不应误删来源
        bridge.on_page_message({"type": "user-unpublished", "uid": "111"})
        assert any(d.get("speaker_name") == "小明" for d in bridge.devices())

        # 轮询发现成员不在线时，非虚拟真实音轨来源也必须下架
        bridge._push_pcm("222", b"\x01\x00" * 320)
        assert bridge._tracks["222"]["oopz_uid"] == "222"
        fake_api.online = ["111", "999"]  # 222 已离开，且模拟未收到 Agora user-left 事件
        bridge._refresh_members()
        assert all(d.get("speaker_name") != "用户222" for d in bridge.devices())

        # user-left 事件立即移除来源
        bridge.on_page_message({"type": "user-left", "uid": "111"})
        assert all(d.get("speaker_name") != "小明" for d in bridge.devices())
        assert "111" not in bridge._queues
    finally:
        bridge.stop()


def test_oppz_listener_html_events_and_batching_via_node(tmp_path: Path):
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过监听页脚本运行时测试")
    html = (Path(__file__).resolve().parent.parent / "tablelog/oopz/listener.html").read_text(encoding="utf-8")
    scripts = [m.group(1) for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)]
    inline_js = "\n".join(s for s in scripts if s.strip())
    assert "ws(wrapUserLeft" not in inline_js, "user-left 回调不得把 WebSocket 对象当函数调用"

    harness = f"""
const vm = require('vm');
const code = {json.dumps(inline_js)};
const sent = [];
const handlers = {{}};
class FakeWS {{
  constructor(url) {{ this.url = url; this.readyState = 1; }}
  send(s) {{ sent.push(JSON.parse(s)); }}
  close() {{}}
}}
FakeWS.OPEN = 1;
const fakeClient = {{
  on(ev, fn) {{ handlers[ev] = fn; }},
  async join() {{ return 123456; }},
  async leave() {{}},
  async subscribe() {{}},
  async renewToken() {{}},
}};
const sandbox = {{
  console, Int16Array, Uint8Array,
  setTimeout: () => 1, clearTimeout: () => {{}},
  WebSocket: FakeWS,
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  Blob: class {{}}, URL: {{ createObjectURL: () => 'blob:x' }},
  AudioContext: class {{
    constructor() {{ this.sampleRate = 48000; this.state = 'running'; this.audioWorklet = {{ addModule: async () => {{}} }}; this.destination = {{}}; }}
    resume() {{}}
    createMediaStreamSource() {{ return {{ connect() {{}}, disconnect() {{}} }}; }}
    createGain() {{ return {{ gain: {{ value: 0 }}, connect() {{}}, disconnect() {{}} }}; }}
  }},
  AudioWorkletNode: class {{ constructor() {{ this.port = {{ onmessage: null }}; }} connect() {{}} disconnect() {{}} }},
  MediaStream: class {{}},
  AgoraRTC: {{ createClient: () => fakeClient }},
  document: {{ getElementById: () => ({{ textContent: '' }}) }},
  location: {{ protocol: 'http:', host: '127.0.0.1' }},
  window: {{ addEventListener: () => {{}} }},
}};
(async () => {{
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox);
  await vm.runInContext("joinRoom('appId', 'room', 'token', 123)", sandbox);
  handlers['user-left']({{ uid: 555 }});
  handlers['user-unpublished']({{ uid: 556 }}, 'audio');
  // 批处理测试：2000 样本应只发前 1600，留下 400 样本，不丢尾
  vm.runInContext("buffers.set('u', [new Int16Array(2000)])", sandbox);
  const beforeLen = sent.length;
  vm.runInContext("flushPcm('u')", sandbox);
  const pcmMsgs = sent.slice(beforeLen).filter(m => m.type === 'pcm');
  const leftLen = vm.runInContext("buffers.get('u')[0] ? buffers.get('u')[0].length : 0", sandbox);
  const bytesSent = pcmMsgs.length ? Buffer.from(pcmMsgs[0].pcm, 'base64').length : 0;
  console.log(JSON.stringify({{ sent, pcmCount: pcmMsgs.length, bytesSent, leftLen }}));
}})().catch(e => {{ console.error(e); process.exit(2); }});
"""
    r = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=25)
    assert r.returncode == 0, f"监听页脚本运行失败：{r.stderr}"
    out = json.loads(r.stdout.strip().splitlines()[-1])
    types = [m["type"] for m in out["sent"]]
    assert "user-left" in types, "离开成员事件必须正确发给后端"
    assert "user-unpublished" in types
    assert out["pcmCount"] == 1 and out["bytesSent"] == 3200 and out["leftLen"] == 400


def test_stale_vp_callback_cannot_overwrite_history_and_forget_persists(tmp_path: Path):
    sdir = tmp_path / "sessions"
    sdir.mkdir()
    hist_file = sdir / "hist.json"
    hist_doc = {
        "title": "历史团", "date": "2027-01-01", "duration_seconds": 8.0,
        "speakers": ["阿杰"], "current_speaker": "阿杰",
        "segments": [{"id": 1, "t0": 0.0, "t1": 4.0, "text": "旧团原文", "speaker": "阿杰",
                      "tags": [], "proofread": False, "manual_speaker": True, "source_fixed_speaker": False,
                      "vp_name": None, "vp_score": None, "emb": None}],
    }
    hist_file.write_text(json.dumps(hist_doc, ensure_ascii=False), encoding="utf-8")

    mgr = _make_mgr(tmp_path)
    try:
        # 模拟上一场录制产生了 id=1 的段落，声纹还在后台算
        with mgr._lock:
            mgr._status = "idle"
            mgr._file_path = sdir / "old.json"
            mgr._segments.append({"id": 1, "t0": 0.0, "t1": 3.0, "text": "上一场", "speaker": "主持人",
                                  "tags": [], "proofread": False, "manual_speaker": False,
                                  "source_fixed_speaker": False, "vp_name": None, "vp_score": None, "emb": None})
            mgr._save_locked()
        old_gen = mgr._session_gen
        mgr.load_session("hist.json")
        assert mgr._session_gen > old_gen
        before_bytes = hist_file.read_bytes()
        # 旧代次迟到回调：不得改内存也不得改磁盘历史文件
        mgr._on_seg_embedding(1, [0.5] * 192, gen=old_gen)
        with mgr._lock:
            assert mgr._segments[0]["emb"] is None
        assert hist_file.read_bytes() == before_bytes
        # 当前代次回调正常工作
        mgr._on_seg_embedding(1, [0.25] * 192, gen=mgr._session_gen)
        with mgr._lock:
            assert mgr._segments[0]["emb"] == [0.25] * 192

        # 声纹删除徽标在自动归属关闭、发言人不变时也必须落盘
        vec = [1.0] + [0.0] * 191
        mgr.vp.enroll("测试声纹", vec)
        mgr.vp_set_auto(False)
        with mgr._lock:
            mgr._segments[0]["emb"] = vec
            mgr._segments[0]["vp_name"] = "测试声纹"
            mgr._segments[0]["vp_score"] = 1.0
            mgr._save_locked()
        mgr.vp_forget("测试声纹")
        on_disk = json.loads(hist_file.read_text(encoding="utf-8"))
        assert on_disk["segments"][0]["vp_name"] is None
        assert on_disk["segments"][0]["vp_score"] is None
    finally:
        mgr.shutdown()


def test_start_toctou_lock_and_stopping_timeout(tmp_path: Path, monkeypatch):
    import threading as _th
    import types as _types

    monkeypatch.setattr(models, "missing_asr_files", lambda *a, **k: [])

    class FakeAsr:
        dropped_frames = 0

        def __init__(self):
            self.entered = _th.Event()
            self.release = _th.Event()

        def start(self, offset: float = 0.0) -> int:
            self.entered.set()
            self.release.wait(timeout=5.0)
            return 42

        def stop(self, finalize: bool = True):
            pass

        def close(self):
            pass

    fake_asr = FakeAsr()
    mgr = _make_mgr(tmp_path)
    mgr._asr = fake_asr  # type: ignore[assignment]
    fake_cap = _types.SimpleNamespace(start=lambda: None, stop=lambda: None)
    mgr._make_capture_locked = lambda source_id, speed: fake_cap  # type: ignore[assignment]
    t = _th.Thread(target=lambda: mgr.start("demo:trpg", speed=1.0), daemon=True)
    try:
        t.start()
        assert fake_asr.entered.wait(timeout=3.0)
        assert mgr.snapshot()["status"] == "starting"
        for op in (lambda: mgr.new_session(), lambda: mgr.set_source("demo:human"), lambda: mgr.load_session("none.json")):
            with pytest.raises(RuntimeError):
                op()
        fake_asr.release.set()
        t.join(timeout=5)
        assert mgr.snapshot()["status"] == "recording"
    finally:
        fake_asr.release.set()
        t.join(timeout=5)
        mgr.shutdown()

    # stopping 超时自动恢复，不软锁
    mgr2 = _make_mgr(tmp_path)
    try:
        with mgr2._lock:
            mgr2._status = "stopping"
            mgr2._stopping_since = time.monotonic() - 10.0
        deadline = time.time() + 3.0
        while time.time() < deadline and mgr2.snapshot()["status"] != "idle":
            time.sleep(0.05)
        assert mgr2.snapshot()["status"] == "idle", "stopping 超时后必须自动恢复为 idle"
        mgr2.new_session()  # 不抛异常即解除软锁
    finally:
        mgr2.shutdown()


def test_static_cache_headers_and_asset_versioning(tmp_path: Path, monkeypatch):
    """防旧 CSS/JS 缓存混新 HTML：/ 输出带 ?v= 版本参数且随文件变动更新，/static 响应带 no-cache。"""
    import os
    import socket
    import threading
    import uvicorn
    import httpx

    # 全部在临时静态目录模拟，绝不触碰项目真实静态文件
    fake_static = tmp_path / "static"
    fake_static.mkdir()
    (fake_static / "index.html").write_text(
        '<link rel="stylesheet" href="/static/styles.css?v=1"><script src="/static/app.js?v=1"></script>',
        encoding="utf-8",
    )
    (fake_static / "styles.css").write_text("body{color:#111}", encoding="utf-8")
    (fake_static / "app.js").write_text("window.ok=1;", encoding="utf-8")
    monkeypatch.setattr(config, "STATIC_DIR", fake_static)

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    mgr = _make_mgr(tmp_path)
    app = tl_server.create_app(session=mgr, host="127.0.0.1", port=port)
    srv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(srv_cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base, timeout=5) as client:
            r1 = client.get("/")
            assert r1.status_code == 200
            assert r1.headers.get("cache-control") == "no-store"
            v1 = re.search(r'styles\.css\?v=([^"]+)', r1.text)
            assert v1 and v1.group(1).isdigit(), "index.html 应输出数字版本参数"

            r_css = client.get(f"/static/styles.css?v={v1.group(1)}")
            assert r_css.status_code == 200
            assert "no-cache" in (r_css.headers.get("cache-control") or "")
            r_js = client.get("/static/app.js")
            assert r_js.status_code == 200
            assert "no-cache" in (r_js.headers.get("cache-control") or "")

            # 修改文件 mtime 后版本号变化，保证改前端立即绕过缓存
            css_path = fake_static / "styles.css"
            old_mtime = css_path.stat().st_mtime
            os.utime(css_path, (old_mtime + 10, old_mtime + 10))
            r2 = client.get("/")
            v2 = re.search(r'styles\.css\?v=([^"]+)', r2.text)
            assert v2 and v2.group(1) != v1.group(1), "文件修改后版本参数应变化"
    finally:
        server.should_exit = True
        th.join(timeout=8)
        mgr.shutdown()


def test_websocket_origin_protection_live(tmp_path: Path):
    import socket
    import threading
    import uvicorn
    import httpx
    from websockets.sync.client import connect
    from websockets.exceptions import InvalidStatus

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    mgr = _make_mgr(tmp_path)
    app = tl_server.create_app(session=mgr, host="127.0.0.1", port=port)
    srv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(srv_cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started, "测试服务未启动"

        # 恶意网页 Origin 一律拒绝（/ws 与 /ws/oopz，以及 null Origin）
        for path in ("/ws", "/ws/oopz"):
            for bad_origin in ("https://evil.example", "null", f"http://127.0.0.1:{port + 1}"):
                with pytest.raises(InvalidStatus):
                    with connect(f"ws://127.0.0.1:{port}{path}", origin=bad_origin, open_timeout=5, legacy=True):
                        pass

        # 同源 localhost / 127.0.0.1 Origin 正常连接并执行命令
        with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://127.0.0.1:{port}", open_timeout=5, legacy=True) as ws:
            first = json.loads(ws.recv(timeout=8))
            assert first["type"] == "snapshot"
            ws.send(json.dumps({"cmd": "ping"}))
            got_pong = False
            for _ in range(30):
                if json.loads(ws.recv(timeout=8)).get("type") == "pong":
                    got_pong = True
                    break
            assert got_pong

        # 非浏览器工具不带 Origin 仍可正常连接（CLI 测试兼容）
        with connect(f"ws://127.0.0.1:{port}/ws", open_timeout=5, legacy=True) as ws:
            assert json.loads(ws.recv(timeout=8))["type"] == "snapshot"

        # 跨站 POST 触发模型下载被拒绝且不启动下载
        r = httpx.post(f"http://127.0.0.1:{port}/api/models/download?kind=vp",
                       headers={"Origin": "https://evil.example"}, timeout=5)
        assert r.status_code == 403
        assert not models.download_state().get("running")
    finally:
        server.should_exit = True
        th.join(timeout=8)
        mgr.shutdown()


def test_model_status_includes_file_manifest(tmp_path: Path):
    """模型状态包含逐文件大小与 SHA-256 信息，供模型与识别引擎抽屉展示模型卡明细。"""
    asr = models.asr_status(tmp_path)
    assert asr["ready"] is False
    assert len(asr["files"]) == len(config.ASR_FILES)
    for f, (name, size, sha) in zip(asr["files"], config.ASR_FILES):
        assert f["name"] == name and f["size"] == size and f["sha256"] == sha and f["ready"] is False

    vp = models.vp_model_status(tmp_path)
    assert vp["available"] is False and len(vp["files"]) == 1
    assert vp["files"][0]["name"] == config.VP_MODEL[0] and vp["files"][0]["size"] == config.VP_MODEL[1]


# ---------------------------------------------------------------- 第二批审查回归测试
def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_strict_port_only_checks_requested_port(monkeypatch):
    """--strict-port 在指定端口被占用时必须立即报错，不能悄悄顺延到 8751/8752。"""
    import socket
    import run as run_mod

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if hasattr(socket, "SO_EXCLUSIVEADDRUSE") else socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]

        assert run_mod._port_free("127.0.0.1", port) is False, "已监听端口不能被误判为空闲（检查 SO_REUSEADDR）"
        with pytest.raises(RuntimeError, match="被占用"):
            run_mod.pick_port("127.0.0.1", port, strict=True)

        # 非 strict 模式允许顺延到后续空闲端口
        p2 = run_mod.pick_port("127.0.0.1", port, strict=False)
        assert p2 != port and port < p2 <= port + 30


def test_startup_creates_single_backup_and_strict_port_rejects_live(tmp_path: Path):
    """通过 run.py 启动一次只生成 1 份启动备份快照；同端口再加 --strict-port 实例必须退出而不顺延。"""
    import subprocess

    sdir = tmp_path / "sessions"
    sdir.mkdir()
    doc = {"title": "预置历史", "date": "2027-01-01", "duration_seconds": 3.0,
           "segments": [{"id": 1, "t0": 0, "t1": 3, "text": "预置段落", "speaker": "DM", "tags": []}]}
    (sdir / "20270101-000000.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    port = _free_port()
    env = dict(__import__("os").environ)
    env.update({
        "TABLELOG_SESSIONS_DIR": str(sdir),
        "TABLELOG_VOICEPRINTS_FILE": str(tmp_path / "vp.json"),
        "TABLELOG_SETTINGS_FILE": str(tmp_path / "settings.json"),
        "TABLELOG_OOPZ_CRED_FILE": str(tmp_path / "cred.json"),
        "TABLELOG_CACHE_DIR": str(tmp_path / "cache"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    py = Path(__file__).resolve().parent.parent / ".venv" / "Scripts" / "python.exe"
    py = str(py) if py.is_file() else __import__("sys").executable
    root = str(Path(__file__).resolve().parent.parent)

    p1 = subprocess.Popen(
        [py, "-B", "run.py", "--port", str(port), "--strict-port", "--no-browser", "--no-download"],
        cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    p2 = None
    try:
        deadline = time.time() + 20
        up = False
        while time.time() < deadline:
            if p1.poll() is not None:
                pytest.fail("第一个 run.py 实例启动失败：" + (p1.communicate(timeout=3)[0] or "")[-1000:])
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1):
                    up = True
                    break
            except Exception:
                time.sleep(0.2)
        assert up, "run.py 服务未及时就绪"

        snaps = [d for d in (sdir / "_backups").iterdir() if d.is_dir() and archive.SNAPSHOT_DIR_RE.match(d.name)]
        assert len(snaps) == 1, f"启动一次应只产生 1 份备份快照，实际 {len(snaps)} 份"

        # 同端口 --strict-port 的第二个实例必须失败退出（而不是顺延到 port+1 抢跑）
        p2 = subprocess.Popen(
            [py, "-B", "run.py", "--port", str(port), "--strict-port", "--no-browser", "--no-download"],
            cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        out2, _ = p2.communicate(timeout=30)
        assert p2.returncode != 0 and "被占用" in out2, f"strict-port 冲突实例未按预期退出：rc={p2.returncode}, out={out2[-300:]}"
    finally:
        for proc in (p2, p1):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except Exception:
                    proc.kill()


def test_session_load_preserves_source_and_atomic_filename_claim(tmp_path: Path, monkeypatch):
    """载入历史保留已选来源与 Oopz 固定归属；并发占位文件名原子互斥且不会写坏已存在文件。"""
    from tablelog.session import StartCancelled  # noqa: F401 确认导出

    class FakeOopz:
        notify = None

        def devices(self):
            return [{"id": "oopz:u1", "name": "Oopz · 小明", "kind": "oopz", "speaker_name": "小明", "is_default": False}]

        def stop(self):
            pass

    vp1 = VoiceprintEngine(store_path=tmp_path / "vp1.json", model_dir=tmp_path, model_file="none.onnx")
    mgr = SessionManager(lambda _e: None, sessions_dir=tmp_path / "sessions", voiceprint=vp1)
    mgr.oopz = FakeOopz()
    vp2 = VoiceprintEngine(store_path=tmp_path / "vp2.json", model_dir=tmp_path, model_file="none.onnx")
    mgr2 = SessionManager(lambda _e: None, sessions_dir=tmp_path / "sessions", voiceprint=vp2)
    try:
        mgr.set_source("oopz:u1")
        with mgr._lock:
            mgr._speaker_override_source = "小明"
            mgr._segments.append({"id": 1, "t0": 0.0, "t1": 3.0, "text": "第一团", "speaker": "小明",
                                  "tags": [], "proofread": False, "manual_speaker": False,
                                  "source_fixed_speaker": True, "vp_name": None, "vp_score": None, "emb": None})
            mgr._save_locked()
            fname = mgr._file_path.name

        mgr.new_session()
        mgr.set_source("demo:human")
        mgr.load_session(fname)
        assert mgr.snapshot()["source_id"] == "demo:human", "载入历史后不应把已选来源清空"
        assert mgr.snapshot()["source_name"], "载入历史后来源显示名不应为空"

        mgr.set_source("oopz:u1")
        with mgr._lock:
            mgr._speaker_override_source = "小明"
        mgr.load_session(fname)
        assert mgr._speaker_override_source == "小明", "载入历史后来源仍在时保留 Oopz 固定归属发言人"

        # 跨实例并发占位：mgr 与 mgr2 同时新建文件必须拿到不同文件名
        with mgr._lock:
            mgr._file_path = None
            mgr._ensure_file_locked()
            p1 = mgr._file_path
        with mgr2._lock:
            mgr2._ensure_file_locked()
            p2 = mgr2._file_path
        assert p1 != p2 and p1.exists() and p2.exists(), "两个实例不能领到同一个新存档文件名"

        # 模拟 exists() 缓存误报「不存在」的极端竞态：O_EXCL 原子占位仍会避开真实已存在的文件
        target = mgr._file_path
        orig_open = __import__("os").open
        with target.open("w", encoding="utf-8") as f:
            f.write('{"keep": true}')
        # 直接验证 O_EXCL 对已存在路径拒绝覆盖
        with pytest.raises(FileExistsError):
            __import__("os").open(str(target), __import__("os").O_CREAT | __import__("os").O_EXCL | __import__("os").O_WRONLY)
        assert target.read_text(encoding="utf-8") == '{"keep": true}'
    finally:
        mgr.shutdown()
        mgr2.shutdown()


def test_model_download_full_part_and_416_resume(monkeypatch, tmp_path: Path):
    """满尺寸 .part 不发 Range 直接校验入库；416 时清残片从 0 重下；坏内容 .part 校验失败后自动重下成功。"""
    import http.server
    import threading

    payload = b"ABCD1234" * 2000  # 16000B
    sha = hashlib.sha256(payload).hexdigest()
    size = len(payload)

    for mode in ("full_ok", "wrong_full_then_redownload", "partial_416_then_full"):
        ranges: list[str | None] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                rng = self.headers.get("Range")
                ranges.append(rng)
                if mode == "partial_416_then_full" and rng:
                    self.send_response(416)
                    self.end_headers()
                    return
                start = 0
                if rng and rng.startswith("bytes="):
                    start = int(rng[6:].split("-")[0])
                body = payload[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            mdir = tmp_path / f"m_{mode}"
            mdir.mkdir()
            if mode == "full_ok":
                (mdir / "m.onnx.part").write_bytes(payload)
            elif mode == "wrong_full_then_redownload":
                (mdir / "m.onnx.part").write_bytes(b"X" * size)
            else:
                (mdir / "m.onnx.part").write_bytes(payload[:3000])

            monkeypatch.setattr(config, "ASR_FILES", [("m.onnx", size, sha)])
            monkeypatch.setattr(config, "ASR_SOURCES", [("local", f"http://127.0.0.1:{port}")])
            with models._HASH_LOCK:
                models._HASH_CACHE.clear()

            st = models.download_models(kind="asr", models_dir=mdir)
            assert st["asr"]["ready"] is True
            assert (mdir / "m.onnx").read_bytes() == payload
            assert not (mdir / "m.onnx.part").exists()

            if mode == "full_ok":
                assert ranges == [], f"满尺寸 .part 不应发出 HTTP Range 请求，实际 {ranges}"
            elif mode == "wrong_full_then_redownload":
                assert None in ranges, "坏残片清空后应重新整文件下载"
            else:
                assert any(r == "bytes=3000-" for r in ranges) and None in ranges, f"416 后应从 0 重下：{ranges}"
        finally:
            srv.shutdown()


def test_model_download_concurrent_reservation_no_false_failure(tmp_path: Path, monkeypatch):
    """并发触发下载只有一个真正启动，且绝不广播伪造的 model_failed。"""
    import socket
    import threading
    import uvicorn
    from websockets.sync.client import connect

    assert models.try_reserve_download("vp") is True
    assert models.try_reserve_download("vp") is False, "同一时刻第二次占位必须失败"
    with models._lock:
        models._state.update({"running": False, "phase": "idle"})  # 释放上面预占的标记，再测完整服务链路

    started_calls: list[str] = []
    release_dl = threading.Event()
    import httpx  # 提前导入，避免冷导入耗时跨过假下载完成时点

    def fake_download(kind="vp", progress=None, models_dir=None, stop=None, reserved=False):
        started_calls.append(kind)
        try:
            release_dl.wait(timeout=15)
            return {"asr": models.asr_status(models_dir), "vp": models.vp_model_status(models_dir)}
        finally:
            with models._lock:
                models._state.update({"running": False, "phase": "done"})

    monkeypatch.setattr(models, "download_models", fake_download)
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        mgr = _make_mgr(tmp_path)
        app = tl_server.create_app(session=mgr, host="127.0.0.1", port=port)
        cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
        srv = uvicorn.Server(cfg)
        th = threading.Thread(target=srv.run, daemon=True)
        th.start()
        try:
            deadline = time.time() + 8
            while time.time() < deadline and not srv.started:
                time.sleep(0.05)
            assert srv.started
            with connect(f"ws://127.0.0.1:{port}/ws", open_timeout=5, legacy=True) as ws:
                ws.recv(timeout=5)  # snapshot
                # 在下载 #1 被闸门卡住期间并发触发三条请求：必须全部被去重拒绝，不误报 model_failed
                ws.send(json.dumps({"cmd": "download_models", "kind": "vp"}))
                ws.send(json.dumps({"cmd": "download_models", "kind": "vp"}))
                deadline = time.time() + 5
                while time.time() < deadline and not started_calls:
                    time.sleep(0.01)
                assert started_calls == ["vp"]
                # trust_env=False：避免测试环境系统代理把本机回环请求拖慢数秒而跨过假下载闸门
                with httpx.Client(trust_env=False, timeout=5) as http_client:
                    http_client.post(f"http://127.0.0.1:{port}/api/models/download?kind=vp")
                    http_client.post(f"http://127.0.0.1:{port}/api/models/download?kind=vp")
                time.sleep(0.15)  # 给第二个 WS 指令留出处理时间（仍被原子占位拦截）
                assert started_calls == ["vp"], f"下载进行中重复触发不应启动新任务：{started_calls}"
                release_dl.set()

                got_failed: list[str] = []
                got_done = 0
                t_end = time.time() + 4.0
                while time.time() < t_end:
                    try:
                        raw = ws.recv(timeout=max(0.1, t_end - time.time()))
                    except Exception:
                        break
                    m = json.loads(raw)
                    if m.get("type") == "model_failed":
                        got_failed.append(str(m.get("error")))
                    elif m.get("type") == "model_done":
                        got_done += 1
                assert got_failed == [], f"并发重复触发不应产生 model_failed 告警：{got_failed}"
                assert got_done == 1 and len(started_calls) == 1, f"实际启动下载次数异常：{started_calls}, done={got_done}"
        finally:
            srv.should_exit = True
            th.join(timeout=8)
            mgr.shutdown()
    finally:
        with models._lock:
            models._state.update({"running": False, "phase": "idle"})


def test_start_cancel_during_starting_raises_start_cancelled_and_idles(tmp_path: Path, monkeypatch):
    """预热期间被 stop：ASR 取消并以 StartCancelled 结束，由服务层静默处理（状态回 idle 不软锁）。"""
    import threading
    from tablelog.session import StartCancelled

    monkeypatch.setattr(models, "missing_asr_files", lambda *a, **k: [])

    class BlockingAsr:
        dropped_frames = 0

        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()

        def start(self, offset: float = 0.0) -> int:
            self.entered.set()
            self.release.wait(timeout=5)
            return 1

        def stop(self, finalize: bool = True):
            pass

        def close(self):
            pass

    mgr = _make_mgr(tmp_path)
    fake = BlockingAsr()
    mgr._asr = fake  # type: ignore[assignment]
    errs: list[BaseException] = []

    def run_start():
        try:
            mgr.start("demo:trpg", 1.0)
        except BaseException as exc:
            errs.append(exc)

    t = threading.Thread(target=run_start, daemon=True)
    t.start()
    assert fake.entered.wait(timeout=3)
    mgr.stop()
    fake.release.set()
    t.join(timeout=5)
    assert len(errs) == 1 and isinstance(errs[0], StartCancelled)
    assert mgr.snapshot()["status"] == "idle"
    mgr.shutdown()


def test_oppz_agora_oopz_uid_link_alias_and_exact_queue_pop(tmp_path: Path):
    """user-joined 即解析昵称；虚拟占位来源预选后仍能收到真实 Agora 队列音频；_pop_queue 严格按字节切分。"""
    ouid = "123456789012345"      # 模拟长 Oopz UID
    agora_uid = "123456789"       # 前 9 位对应 Agora 数字 UID
    notifies: list[dict] = []

    class FakeApi:
        creds = {"person_uid": "999999999999"}
        online = [ouid, "999999999999"]

        def channel_members(self, area, channels):
            return {channels[0]: list(self.online)}

        def person_infos(self, uids):
            return {u: ("小明" if u == ouid else "我") for u in uids}

        def leave_channel(self, area, channel):
            return {}

    bridge = OopzBridge(credentials_path=tmp_path / "c.json", work_dir=tmp_path / "w",
                        notify=lambda m: notifies.append(m))
    bridge._api = FakeApi()  # type: ignore[assignment]
    bridge._running = True
    bridge._area, bridge._channel = "888", "555"
    try:
        bridge._refresh_members()
        assert any(d["id"] == f"oopz:{ouid}" and d["speaker_name"] == "小明" for d in bridge.devices())

        n_before = len(notifies)
        bridge._refresh_members()
        bridge._refresh_members()
        assert len(notifies) == n_before, "成员无变化时 4s 轮询不应重复广播 oopz 状态"

        # 预选虚拟占位来源并开始采集，然后才收到 Agora 的 user-joined 与 PCM
        frames: list[bytes] = []
        cap = bridge.capture_for(f"oopz:{ouid}", on_frame=frames.append)
        cap.start()
        try:
            time.sleep(0.08)
            bridge.on_page_message({"type": "user-joined", "uid": agora_uid})
            # user-joined 时就已解析出 oopz_uid 与昵称，不必等音频帧
            assert bridge._tracks[agora_uid]["oopz_uid"] == ouid
            assert bridge._tracks[agora_uid]["name"] == "小明"

            chunk1 = b"\x01\x00" * 1600  # 3200B 浏览器批次
            bridge._push_pcm(agora_uid, chunk1)
            bridge._push_pcm(agora_uid, chunk1)
            time.sleep(0.35)
        finally:
            cap.stop()
            cap.join(timeout=3)

        # 虚拟占位来源预选的采集拿到了切链接后真实队列里的音频
        non_silent = b"".join(frames)
        assert b"\x01\x00" in non_silent, "预选虚拟来源后到达的真实 Agora 音频应通过队列别名送达"

        # 成员来源不重复列出同一昵称
        devs = [d for d in bridge.devices() if d.get("speaker_name") == "小明"]
        assert len(devs) == 1 and devs[0]["id"] == f"oopz:{agora_uid}"
        assert bridge._tracks[agora_uid]["name"] == "小明"

        # _pop_queue 严格 max_bytes 切分、余量无损续取
        seq = np.arange(5000, dtype="<i2").tobytes()  # 10000B
        for off in range(0, len(seq), 3200):
            bridge._push_pcm("bigU", seq[off:off + 3200])
        out = bytearray()
        while len(out) < len(seq):
            chunk = bridge._pop_queue("bigU", 640)
            assert 0 < len(chunk) <= 640
            out.extend(chunk)
        assert bytes(out) == seq, "_pop_queue 切分后拼接必须与原始字节流完全一致"

        # join-failed 即时把 running 置 False，并在后台清理进程与进频道状态、保留错误说明
        bridge._running = True
        bridge.on_page_message({"type": "join-failed", "message": "invalid vendor key"})
        assert bridge._running is False and "invalid vendor key" in bridge._error
        deadline = time.time() + 3.0
        while time.time() < deadline and "oopz:mix" in [d["id"] for d in bridge.devices()]:
            time.sleep(0.05)
        snap = bridge.snapshot()
        assert snap["running"] is False and "invalid vendor key" in snap["error"]
        assert bridge._proc is None
    finally:
        bridge.stop()


# ---------------------------------------------------------------- 双路混采与现场录声纹回归测试
def test_mix_pcm_frames_math():
    from tablelog import audio
    f1 = (1000).to_bytes(2, "little", signed=True) * 320
    f2 = (2000).to_bytes(2, "little", signed=True) * 320
    out = np.frombuffer(audio.mix_pcm_frames([f1, f2]), dtype="<i2")
    assert len(out) == 320 and np.all(out == 3000)
    # 限幅不溢出 + None 补零 + 短帧补齐
    big = (30000).to_bytes(2, "little", signed=True) * 320
    out2 = np.frombuffer(audio.mix_pcm_frames([big, big], [1.0, 1.0]), dtype="<i2")
    assert np.all(out2 == 32767)
    out3 = np.frombuffer(audio.mix_pcm_frames([None, b"\x02\x00" * 100]), dtype="<i2")
    assert out3[:100].tolist() == [2] * 100 and out3[100:].tolist() == [0] * 220


def test_dual_mix_capture_thread_mixes_and_pauses():
    import threading
    from tablelog import audio

    class FakeSub:
        def __init__(self):
            self.started = False
            self.stopped = False

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True

        def join(self, timeout=None):
            pass

    frames: list[bytes] = []
    paused = threading.Event()
    dual = audio.DualMixCapture(frames.append, should_pause=paused.is_set)
    a, b = FakeSub(), FakeSub()
    dual.attach(a, b)
    dual.start()
    try:
        deadline = time.time() + 2
        while time.time() < deadline and (not a.started or not b.started):
            time.sleep(0.01)
        assert a.started and b.started
        fa = (100).to_bytes(2, "little", signed=True) * 320
        fb = (250).to_bytes(2, "little", signed=True) * 320
        for _ in range(5):
            dual.push_a(fa)
            dual.push_b(fb)
        time.sleep(0.25)
        assert frames, "混音线程应按 20ms 节拍输出帧"
        assert any(np.frombuffer(f, dtype="<i2").tolist() == [350] * 320 for f in frames), \
            "两路信号（100+250）应在输出流中混成 350"

        # 暂停时清空队列且不输出帧，恢复后旧积压不回放
        paused.set()
        frames.clear()
        for _ in range(20):
            dual.push_a(fa)
        time.sleep(0.15)
        assert frames == [], "暂停期间不应向 ASR 推帧"
        paused.clear()
        frames.clear()
        dual.push_b(fb)
        time.sleep(0.15)
        assert frames, "恢复后应立即恢复节拍输出"
        vals = [np.frombuffer(f, dtype="<i2").tolist() for f in frames]
        assert [250] * 320 in vals, "恢复后应立即输出 B 路新推来的声音"
        assert all(v == [0] * 320 or v == [250] * 320 for v in vals), "恢复后不应回放暂停时积压的 A 路旧帧"
    finally:
        dual.stop()
    assert a.stopped and b.stopped, "DualMixCapture.stop 必须同时停止两路子采集"


def test_companion_mic_settings_and_capture_build(tmp_path: Path, monkeypatch):
    from tablelog import audio

    mgr = _make_mgr(tmp_path)
    try:
        fake_devs = [
            {"id": "mic1", "name": "默认麦克风", "kind": "mic", "is_default": True},
            {"id": "loop1", "name": "扬声器内录", "kind": "loopback", "is_default": True},
        ]
        monkeypatch.setattr(mgr, "_compute_devices", lambda: list(fake_devs))
        with mgr._lock:
            mgr._source_id = "loop1"
        assert mgr._companion_mic_enabled is False
        cap = mgr._make_capture_locked("loop1", 1.0)
        assert isinstance(cap, audio.SoundcardCapture), "默认未开混麦时内录就是普通单路采集"

        mgr.set_companion_mic(True, "mic1")
        doc = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert doc["companion_mic_enabled"] is True and doc["companion_mic_id"] == "mic1"
        assert mgr.snapshot()["companion_mic_enabled"] is True

        cap2 = mgr._make_capture_locked("loop1", 1.0)
        assert isinstance(cap2, audio.DualMixCapture)
        assert cap2._caps[1]._device_id == "mic1"
        # 主来源本身是麦克风时不再叠加第二路麦克风
        cap3 = mgr._make_capture_locked("mic1", 1.0)
        assert isinstance(cap3, audio.SoundcardCapture) and not isinstance(cap3, audio.DualMixCapture)

        # 找不到的麦克风直接拒绝
        with pytest.raises(RuntimeError):
            mgr.set_companion_mic(True, "missing-mic")

        # 录制中锁定
        with mgr._lock:
            mgr._status = "recording"
        with pytest.raises(RuntimeError, match="锁定"):
            mgr.set_companion_mic(False)
        with mgr._lock:
            mgr._status = "idle"
    finally:
        mgr.shutdown()


def _fake_voiceprint_model_mgr(tmp_path: Path, events: list):
    from tablelog import audio

    model_file = tmp_path / "fake_vp.onnx"
    model_file.write_bytes(b"x" * 1_100_000)
    vp = VoiceprintEngine(store_path=tmp_path / "vp.json", model_dir=tmp_path, model_file="fake_vp.onnx")
    vp.compute_pcm = lambda pcm: ([0.05] * 192) if pcm and len(pcm) > 16000 else None
    mgr = SessionManager(events.append, sessions_dir=tmp_path / "sessions", voiceprint=vp)
    fake_devs = [{"id": "mic1", "name": "麦1", "kind": "mic", "is_default": True}]
    mgr._compute_devices = lambda: list(fake_devs)

    class FakeCap:
        mode = "loud"

        def __init__(self, dev, on_frame, *a, **kw):
            self.dev, self.on_frame = dev, on_frame
            self._stop = threading.Event()

        def start(self):
            self._t = threading.Thread(target=self._run, daemon=True)
            self._t.start()

        def _run(self):
            amp = 6000 if FakeCap.mode == "loud" else 0
            frame = amp.to_bytes(2, "little", signed=True) * 320
            end = time.time() + 5.0
            while time.time() < end and not self._stop.is_set():
                self.on_frame(frame)
                self._stop.wait(0.02)

        def stop(self):
            self._stop.set()

        def join(self, timeout=None):
            if hasattr(self, "_t"):
                self._t.join(timeout)

    orig_sc = audio.SoundcardCapture
    audio.SoundcardCapture = FakeCap
    return mgr, audio, orig_sc


def test_live_voiceprint_enroll_success_and_guards(tmp_path: Path):
    events: list = []
    mgr, audio_mod, orig_sc = _fake_voiceprint_model_mgr(tmp_path, events)
    try:
        # 校验 guard：全员混音不可录单人声纹 / 空名字 / 非法来源
        with pytest.raises(RuntimeError, match="混音"):
            mgr.start_live_enroll("阿杰", "oopz:mix")
        with pytest.raises(RuntimeError, match="名字"):
            mgr.start_live_enroll("  ", "mic1")
        with pytest.raises(RuntimeError, match="找不到"):
            mgr.start_live_enroll("阿杰", "unknown-dev")

        snap = mgr.start_live_enroll("阿杰", "mic1", seconds=2.0)
        assert snap and snap["name"] == "阿杰" and mgr.vp_live_status() is not None
        # 录入中重复触发拒绝；开始录音也拒绝
        with pytest.raises(RuntimeError, match="正在录入"):
            mgr.start_live_enroll("别人", "mic1", seconds=2.0)
        with mgr._lock:
            mgr._status = "recording"
        with pytest.raises(RuntimeError, match="正在录音中"):
            mgr.start_live_enroll("录音中", "mic1", seconds=2.0)
        with mgr._lock:
            mgr._status = "idle"

        deadline = time.time() + 6
        done = None
        while time.time() < deadline:
            done = next((e for e in events if e.get("type") == "vp_live_enroll" and e.get("result")), None)
            if done:
                break
            time.sleep(0.1)
        assert done is not None, f"现场声纹录入应成功完成：{events[-3:]}"
        assert done["result"]["name"] == "阿杰"
        names = [s["name"] for s in mgr.vp.status()["speakers"]]
        assert "阿杰" in names and "阿杰" in mgr.snapshot()["speakers"]
        assert mgr.vp_live_status() is None

        # 静音输入不能污染声纹库
        events.clear()
        audio_mod.SoundcardCapture.mode = "silence"
        mgr.start_live_enroll("静音怪", "mic1", seconds=2.0)
        deadline = time.time() + 6
        fail_ev = None
        while time.time() < deadline:
            fail_ev = next((e for e in events if e.get("type") == "vp_live_enroll" and e.get("error")), None)
            if fail_ev:
                break
            time.sleep(0.1)
        assert fail_ev and "有效人声" in fail_ev["error"]
        assert "静音怪" not in [s["name"] for s in mgr.vp.status()["speakers"]]

        # 取消立即生效
        events.clear()
        mgr.start_live_enroll("取消测试", "mic1", seconds=2.0)
        assert mgr.cancel_live_enroll() is True
        deadline = time.time() + 4
        c_ev = None
        while time.time() < deadline:
            c_ev = next((e for e in events if e.get("type") == "vp_live_enroll" and e.get("cancelled")), None)
            if c_ev:
                break
            time.sleep(0.05)
        assert c_ev is not None and mgr.vp_live_status() is None
        assert "取消测试" not in [s["name"] for s in mgr.vp.status()["speakers"]]
    finally:
        audio_mod.SoundcardCapture = orig_sc
        mgr.shutdown()


def test_portable_build_config_and_brand():
    """便携包打包脚本关键配置与统一品牌名回归：防止 _pth 漏项目根目录、bat 非 CRLF 或误带隐私目录。"""
    import importlib.util
    import sys
    from pathlib import Path

    import tablelog

    assert tablelog.APP_FULL_NAME == "跑团Studio" and tablelog.APP_NAME == "跑团Studio"
    spec = importlib.util.spec_from_file_location(
        "build_portable", Path(__file__).resolve().parents[1] / "tools" / "build_portable.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    lines = [x.strip() for x in mod.PTH_CONTENT.splitlines() if x.strip()]
    assert ".." in lines and "Lib\\site-packages" in lines and "import site" in lines
    assert len(mod.EMBED_PY_SHA256) == 64

    bat = mod.portable_start_bat()
    assert "runtime\\python.exe" in bat and "-I -B" in bat and "run.py" in bat
    # 便携脚本内嵌的模型与启动脚本生成逻辑不含用户私有目录
    assert "sessions/" not in "".join(mod.RUNTIME_FILES)


# ---------------------------------------------------------------- Oopz 全场分轨并行识别测试
class _LaneFakeStream:
    def __init__(self):
        self.pending = 0
        self.buf = np.zeros(0, dtype=np.float32)
        self.text = ""

    def accept_waveform(self, rate, samples):
        self.buf = np.concatenate([self.buf, np.asarray(samples, dtype=np.float32).reshape(-1)])
        self.pending += 1

    def input_finished(self):
        self.pending += 1


class _LaneFakeRec:
    def create_stream(self):
        return _LaneFakeStream()

    def is_ready(self, s):
        return s.pending > 0

    def decode_stream(self, s):
        s.pending = 0
        nz = s.buf[np.abs(s.buf) > 0.01]
        if nz.size >= 1000:  # 至少 0.06s 非静音才出字，模拟真实端点不识别纯静音
            s.text = f"词{int(round(float(np.mean(np.abs(nz)) * 1000)))}"

    def get_result(self, s):
        return s.text

    def is_endpoint(self, s):
        return False

    def reset(self, s):
        s.buf = np.zeros(0, dtype=np.float32)
        s.text = ""
        s.pending = 0


def _amp_pcm(amp: int, samples: int = 320) -> bytes:
    return np.full(samples, amp, dtype="<i2").tobytes()


def test_multi_lane_asr_isolates_lanes_and_dynamic_lifecycle():
    from tablelog.asr import MultiLaneASR

    events: list[dict] = []
    ml = MultiLaneASR(events.append, recognizer_factory=lambda: _LaneFakeRec())
    ml.set_lanes([("mic", "机主阿明")])
    run = ml.start(offset=5.0)
    try:
        ml.add_lane("uA", "阿杰", clock_offset=5.0)
        # 两路分别喂不同幅度的声音（模拟两个人同时在说不同的话）
        for _ in range(25):  # 0.5s 每人
            ml.feed_lane("uA", _amp_pcm(1000))
            ml.feed_lane("mic", _amp_pcm(3000))
        ml.add_lane("uB", "小美", clock_offset=5.6)
        for _ in range(20):
            ml.feed_lane("uB", _amp_pcm(6000))

        # 中途成员 uA 离房：应立即把 TA 未落定的末句收尾到「阿杰」，但绝不发会话级 ended
        ml.remove_lane("uA")
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if any(e.get("type") == "final" and e.get("speaker") == "阿杰" for e in events):
                break
            time.sleep(0.03)
        finals_a = [e for e in events if e.get("type") == "final" and e.get("speaker") == "阿杰"]
        assert finals_a and all("词" in e["text"] for e in finals_a)
        assert not any(e.get("type") == "ended" for e in events), "成员离房只收尾该路，不能触发整场停止"
        assert all(e.get("source_fixed_speaker") is True for e in finals_a)
        assert all(abs(e["t0"] - 5.0) < 0.5 for e in finals_a), "uA 的时钟应从会话偏移 5s 开始对齐"

        ml.stop(finalize=True)
        deadline = time.time() + 3.0
        while time.time() < deadline and not any(e.get("type") == "ended" for e in events):
            time.sleep(0.03)
        ended = [e for e in events if e.get("type") == "ended"]
        assert len(ended) == 1 and ended[0]["run"] == run, "所有路冲刷完只发一次 ended"
        speakers = {e["speaker"] for e in events if e.get("type") == "final"}
        assert {"阿杰", "机主阿明", "小美"}.issubset(speakers), f"三条路各自归各自的名字：{speakers}"
        # 各路文本内容应与音量指纹对应，没有串音轨
        mic_texts = [e["text"] for e in events if e.get("type") == "final" and e.get("speaker") == "机主阿明"]
        exp_mic = f"词{int(round(3000 / 32768 * 1000))}"
        assert mic_texts and all(exp_mic in t for t in mic_texts), mic_texts
    finally:
        ml.close()


def test_multi_lane_asr_per_lane_backpressure_independent():
    from tablelog.asr import MultiLaneASR

    ml = MultiLaneASR(lambda _e: None, recognizer_factory=lambda: _LaneFakeRec())
    try:
        # 队列背压按路独立统计：feed_lane 本身只入队，通过手动填满 _lane_pending 验证只丢该路
        with ml._lock:
            ml._lane_pending["slow_lane"] = 50
        assert ml.feed_lane("slow_lane", _amp_pcm(1000)) is False
        assert ml.feed_lane("fast_lane", _amp_pcm(1000)) is True
        assert ml.dropped_frames == 1
    finally:
        ml.close()


def test_parallel_lane_capture_join_leave_and_pause():
    from tablelog import audio

    sources: dict[str, str] = {"u1": "阿杰"}
    raw: dict[str, bytearray] = {"u1": bytearray()}
    lock = threading.Lock()

    def pull(k: str, max_b: int) -> bytes:
        with lock:
            b = raw.get(k)
            if not b:
                return b""
            out = bytes(b[:max_b])
            del b[:max_b]
            return out

    opened: list[tuple[str, str]] = []
    closed: list[str] = []
    frames: list[tuple[str, bytes]] = []
    f_lock = threading.Lock()

    cap = audio.ParallelLaneCapture(
        list_sources=lambda: dict(sources),
        pull_source=pull,
        on_lane_open=lambda k, n: opened.append((k, n)),
        on_lane_close=lambda k: closed.append(k),
        on_lane_frame=lambda k, f: (f_lock.acquire(), frames.append((k, f)), f_lock.release()),
        should_pause=lambda: False,
    )
    paused = threading.Event()
    cap._should_pause = paused.is_set
    cap.start()
    try:
        pcm1 = _amp_pcm(2000, 320)
        for _ in range(10):
            with lock:
                raw["u1"].extend(pcm1)
            time.sleep(0.02)
        assert any(k == "u1" for k, _ in opened)
        with f_lock:
            u1_frames = [f for k, f in frames if k == "u1"]
        assert u1_frames and all(len(f) == 640 for f in u1_frames), "分轨采集只输出严格 640B 帧"

        # 中途加人 u2，移除 u1
        with lock:
            sources["u2"] = "小美"
            raw["u2"] = bytearray(pcm1 * 20)
            sources.pop("u1")
        time.sleep(0.8)
        assert any(k == "u2" and n == "小美" for k, n in opened)
        assert "u1" in closed
        with f_lock:
            u2_frames = [f for k, f in frames if k == "u2"]
        assert u2_frames

        # 暂停期间不出分轨帧
        paused.set()
        time.sleep(0.1)
        with f_lock:
            before = len(frames)
        time.sleep(0.2)
        with f_lock:
            assert len(frames) == before, "暂停期间 ParallelLaneCapture 不应向识别层推帧"
    finally:
        cap.stop()
        cap.join(timeout=3)


def test_session_parallel_mode_end_to_end_state_and_speaker_sort(tmp_path: Path, monkeypatch):
    from tablelog.asr import MultiLaneASR

    monkeypatch.setattr(models, "missing_asr_files", lambda *a, **k: [])
    events: list[dict] = []
    mgr = _make_mgr(tmp_path, events)

    class FakeBridge:
        def snapshot(self):
            return {"running": True}

        def devices(self):
            return [{"id": "oopz:parallel", "name": "Oopz · 全场分轨并行（按昵称自动分人）", "kind": "oopz_parallel", "speaker_name": ""}]

        def parallel_sources(self):
            return {}

        def pop_member_bytes(self, k, n):
            return b""

    mgr.oopz = FakeBridge()
    try:
        assert mgr._companion_mic_active_locked("oopz:parallel") is False
        mgr._companion_mic_enabled = True  # 即使开着混麦，分轨模式也不走混麦逻辑
        mgr.set_parallel_mic(True, "我的昵称")
        assert mgr.snapshot()["parallel_mic_enabled"] is True and mgr.snapshot()["parallel_mic_name"] == "我的昵称"

        # 注入假并行引擎（走真实 SessionManager 状态机与分段插入逻辑）
        mgr._asr_parallel = MultiLaneASR(
            lambda ev: mgr._on_asr_event(ev, engine="parallel"),
            recognizer_factory=lambda: _LaneFakeRec(),
        )
        mgr.start("oopz:parallel")
        assert mgr.snapshot()["status"] == "recording"
        assert mgr.snapshot()["source_name"].startswith("Oopz · 全场分轨并行")
        run_id = mgr._asr_run

        # 模拟机主麦克风与本机并行 lane 出句；再人为乱序塞一条更早 t0 的段落验证按时间轴归并
        with mgr._lock:
            mgr._on_asr_event({"type": "final", "run": run_id, "text": "晚一句", "t0": 20.0, "t1": 21.0, "speaker": "阿杰"}, engine="parallel")
            mgr._on_asr_event({"type": "final", "run": run_id, "text": "早一句", "t0": 10.0, "t1": 11.0, "speaker": "小美"}, engine="parallel")
            mgr._on_asr_event({"type": "partial", "run": run_id, "text": "机主正在说", "t0": 21.2, "speaker": "我的昵称"}, engine="parallel")
        segs = mgr.snapshot()["segments"]
        assert [(s["t0"], s["speaker"]) for s in segs[:2]] == [(10.0, "小美"), (20.0, "阿杰")]
        assert all(s["source_fixed_speaker"] for s in segs[:2])
        partial_ev = [e for e in events if e.get("type") == "partial"][-1]
        assert partial_ev["speaker"] == "我的昵称"
        assert mgr._active_asr_engine == "parallel"

        # 停止后必须能由单次 ended 收尾回 idle，且录制中禁止改机主声轨开关
        mgr.stop()
        assert mgr.snapshot()["status"] in ("stopping", "idle")
        deadline = time.time() + 4
        while time.time() < deadline and mgr.snapshot()["status"] != "idle":
            time.sleep(0.05)
        assert mgr.snapshot()["status"] == "idle", "并行模式停止后应正常回到 idle"

        # 切回普通示例来源时应切回单路引擎（测试替身验证不串引擎）
        class _SingleStub:
            dropped_frames = 0

            def start(self, offset=0.0):
                return 77

            def stop(self, finalize=True):
                pass

            def close(self):
                pass

        mgr._asr_single = _SingleStub()
        monkeypatch.setattr(mgr, "_make_capture_locked", lambda s, sp: type("C", (), {"start": lambda self: None, "stop": lambda self: None})())
        mgr.start("demo:trpg")
        assert mgr._active_asr_engine == "single" and mgr._asr is mgr._asr_single
    finally:
        mgr.shutdown()


def test_bridge_parallel_sources_and_device_list():
    from tablelog.oopz.bridge import OopzBridge

    bridge = OopzBridge(credentials_path=Path(tempfile.mkdtemp()) / "c.json")
    bridge._running = True
    bridge._self_agora_uid = "999"
    try:
        # 虚拟占位 + 真实音轨同时存在时，parallel_sources 只列真实键不重复
        bridge._add_track("ouid1", active=True, oopz_uid="ouid1", virtual=True)
        bridge._add_track("123456", active=True, oopz_uid="ouid1", virtual=False)
        bridge._tracks["123456"]["name"] = "阿杰"
        bridge._add_track("selfkey", active=True, oopz_uid="u9", virtual=False)
        bridge._self_agora_uid = "selfkey"

        srcs = bridge.parallel_sources()
        assert srcs == {"123456": "阿杰"}, srcs

        ids = [d["id"] for d in bridge.devices()]
        assert "oopz:parallel" in ids and "oopz:mix" in ids
        pdata = next(d for d in bridge.devices() if d["id"] == "oopz:parallel")
        assert pdata["kind"] == "oopz_parallel" and pdata["speaker_name"] == ""
        with pytest.raises(Exception):
            bridge.capture_for("oopz:parallel", lambda _b: None)
    finally:
        bridge.stop()


# ---------------------------------------------------------------- 原录音保存与回听
def _sine_frame(val: int = 10000, n: int = 320) -> bytes:
    import numpy as np
    return np.full(n, val, dtype="<i2").tobytes()


def test_audio_recorder_single_source_pause_resume_timeline(tmp_path: Path):
    import wave
    from tablelog import recorder as rec_mod

    folder = tmp_path / "sessions" / "recordings" / "s1"
    r1 = rec_mod.SessionAudioRecorder(folder, parallel=False, start_offset=0.0)
    for _ in range(100):
        r1.push(_sine_frame(10000))   # 2.0s
    r1.set_paused(True)
    for _ in range(50):
        r1.push(_sine_frame(5000))    # 暂停期间写入应全部忽略
    r1.set_paused(False)
    for _ in range(50):
        r1.push(_sine_frame(12000))   # 再录 1.0s，无暂停空白缝
    r1.close()

    r2 = rec_mod.SessionAudioRecorder(folder, parallel=False, start_offset=3.0)
    for _ in range(50):
        r2.push(_sine_frame(14000))   # 续录 1.0s，从第 3.0s 接续
    r2.close()

    with wave.open(str(folder / "mix.wav"), "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2
        assert w.getnframes() == 320 * 200, f"期望 4.0s（64000 样本），实际 {w.getnframes()}"
        raw = w.readframes(w.getnframes())
    import numpy as np
    arr = np.frombuffer(raw, dtype="<i2")
    assert int(arr[100]) == 10000
    assert int(arr[32000 + 100]) == 12000, "暂停后接续位置样本不符"
    assert int(arr[16000 * 3 + 100]) == 14000, "停止续录起点样本不符"

    (tmp_path / "sessions" / "s1.json").write_text('{"segments": []}', encoding="utf-8")
    info = rec_mod.list_audio_for_session(tmp_path / "sessions", "s1.json")
    assert info["available"] is True and abs(info["duration_seconds"] - 4.0) < 0.01
    assert rec_mod.resolve_audio_file(tmp_path / "sessions", "s1.json", "not-exist.wav") is None
    try:
        rec_mod.resolve_audio_file(tmp_path / "sessions", "../escape.json")
        raise AssertionError("路径穿越应被拒绝")
    except ValueError:
        pass


def test_audio_recorder_parallel_mix_tracks_gap_and_manifest(tmp_path: Path):
    import wave
    from tablelog import recorder as rec_mod

    folder = tmp_path / "sessions" / "recordings" / "p1"
    mic_key = "__local_mic__"
    r = rec_mod.SessionAudioRecorder(folder, parallel=True, start_offset=0.0, mic_key=mic_key)
    r.open_lane("u1", "阿杰")
    r.open_lane("u2", "小美")
    f1 = _sine_frame(3000)
    f2 = _sine_frame(2000)
    # 前 5 拍（0.1s）两人 + 机主麦都在
    for _ in range(5):
        r.push_lane_pcm(mic_key, _sine_frame(1000))
        r.on_capture_tick({"u1": f1, "u2": f2})
    # 接下来 25 拍（0.5s）u1 不在（离房/无帧），u2 继续说话
    for _ in range(25):
        r.on_capture_tick({"u2": f2})
    # u1 回来再说 5 拍
    for _ in range(5):
        r.on_capture_tick({"u1": f1, "u2": f2})
    r.close()

    (tmp_path / "sessions" / "p1.json").write_text('{"segments": []}', encoding="utf-8")
    info = rec_mod.list_audio_for_session(tmp_path / "sessions", "p1.json")
    assert info["available"] is True and info["duration_seconds"] > 0.6
    by_label = {t["label"]: t for t in info["tracks"]}
    assert "阿杰" in by_label and "小美" in by_label

    p_jie = rec_mod.resolve_audio_file(tmp_path / "sessions", "p1.json", by_label["阿杰"]["file"])
    assert p_jie is not None
    with wave.open(str(p_jie), "rb") as w:
        import numpy as np
        arr = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    assert int(arr[160]) == 3000, "阿杰声轨第 0 秒应有本人声音"
    gap_mid = int((15 * 0.02) * 16000)  # 第 0.3s（阿杰离场空洞）应为静音
    assert int(arr[gap_mid]) == 0, f"离场期间分轨应自动补静音，实际 {arr[gap_mid]}"
    back_idx = int((33 * 0.02) * 16000)  # 阿杰回来后
    assert int(arr[back_idx]) == 3000, "阿杰回房后位置应与全局时间轴对齐"

    # 混音轨前段有三人叠加，强度应显著高于单人
    with wave.open(str(folder / "mix.wav"), "rb") as w:
        import numpy as np
        m = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    assert int(m[160]) > 5000


def test_parallel_lane_capture_on_tick_delivers_aligned_frames():
    from tablelog.audio import ParallelLaneCapture
    ticks: list[dict] = []
    frames: list[tuple[str, bytes]] = []
    lock = threading.Lock()

    def list_sources():
        return {"a": "A", "b": "B"}

    def pull_source(k: str, n: int):
        return _sine_frame(2000 if k == "a" else 4000) * 2

    cap = ParallelLaneCapture(
        list_sources, pull_source,
        lambda k, f: (lock.acquire(), frames.append((k, f)), lock.release()),
        lambda k, nm: None, lambda k: None,
        on_tick=lambda d: (lock.acquire(), ticks.append(d), lock.release()),
    )
    cap.start()
    try:
        time.sleep(0.35)
    finally:
        cap.stop()
        cap.join(timeout=2)
    assert ticks and all(len(v) == 640 for t in ticks for v in t.values()), "每拍回调应给出 640B 标准帧"


def test_session_save_audio_default_toggle_persistence_and_http_range(tmp_path: Path, monkeypatch):
    import socket
    import threading
    import time
    import wave
    import uvicorn
    import httpx
    from tablelog import models as models_mod, server as tl_server
    from tablelog.session import list_sessions

    monkeypatch.setattr(models_mod, "missing_asr_files", lambda *a, **k: [])

    class StubASR:
        dropped_frames = 0

        def __init__(self, mgr):
            self.mgr = mgr
            self._run = 0

        def start(self, offset: float = 0.0):
            self._run += 1
            return self._run

        def feed(self, data):
            pass

        def stop(self, finalize: bool = True):
            run = self._run

            def done():
                self.mgr._on_asr_event({"type": "ended", "run": run}, engine="single")

            threading.Thread(target=done, daemon=True).start()

        def close(self):
            pass

    class FakeCap:
        def __init__(self, on_frame, should_pause):
            self.on_frame = on_frame
            self.should_pause = should_pause
            self._stop = threading.Event()
            self.frames = 0
            self.th = None

        def start(self):
            def loop():
                import time as _t
                while not self._stop.is_set():
                    if not self.should_pause():
                        self.frames += 1
                        self.on_frame(_sine_frame(9000))
                    _t.sleep(0.02)

            self.th = threading.Thread(target=loop, daemon=True)
            self.th.start()

        def stop(self):
            self._stop.set()
            if self.th:
                self.th.join(timeout=2)

    mgr = _make_mgr(tmp_path)
    assert mgr.snapshot()["save_audio_enabled"] is True, "默认必须开启原录音保存"
    stub = StubASR(mgr)
    mgr._asr_single = stub
    mgr._asr = stub
    holder: dict[str, FakeCap] = {}
    monkeypatch.setattr(mgr, "_make_capture_locked", lambda s, sp: holder.setdefault(
        "cap", FakeCap(lambda b: mgr._on_frame(b), lambda: mgr._status == "paused")
    ))

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = tl_server.create_app(session=mgr, host="127.0.0.1", port=port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()

    try:
        deadline = time.time() + 8
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            mgr.start("fake-mic")
            time.sleep(0.4)
            mgr.pause()
            time.sleep(0.3)
            mgr.resume()
            time.sleep(0.4)
            mgr.stop()
            deadline = time.time() + 4
            while time.time() < deadline and mgr.snapshot()["status"] != "idle":
                time.sleep(0.05)
            assert mgr.snapshot()["status"] == "idle"
            fname = mgr.snapshot()["file"]
            cap1 = holder["cap"]
            # 换掉 cap 以便下轮重新生成（monkeypatch 已缓存 setdefault）
            monkeypatch.setattr(mgr, "_make_capture_locked", lambda s, sp: FakeCap(
                lambda b: mgr._on_frame(b), lambda: mgr._status == "paused"
            ))

            audio = mgr.snapshot()["audio"]
            assert audio["available"] is True
            wav_p = tmp_path / "sessions" / "recordings" / Path(fname).stem / "mix.wav"
            with wave.open(str(wav_p), "rb") as w:
                sec1 = w.getnframes() / 16000.0
            assert 0.5 < sec1 < 1.5, f"录音时长应接近有效录制时长约 0.8s，实际 {sec1}s"

            r = client.get(f"/api/sessions/{fname}/audio")
            assert r.status_code == 200 and r.content[:4] == b"RIFF" and "audio/wav" in r.headers["content-type"]
            rr = client.get(f"/api/sessions/{fname}/audio", headers={"Range": "bytes=0-63"})
            assert rr.status_code == 206 and len(rr.content) == 64
            rd = client.get(f"/api/sessions/{fname}/audio", params={"download": True})
            assert rd.status_code == 200 and "attachment" in rd.headers.get("content-disposition", "")
            assert client.get(f"/api/sessions/{fname}/audio", params={"track": "evil.wav"}).status_code == 404
            assert client.get(f"/api/sessions/{fname}/audio", params={"track": "../mix.wav"}).status_code == 404

            # 录制中随时关闭/重新开启
            mgr.start("fake-mic")
            time.sleep(0.25)
            mgr.set_save_audio(False)
            assert mgr.snapshot()["save_audio_enabled"] is False
            with wave.open(str(wav_p), "rb") as w:
                mid = w.getnframes()
            time.sleep(0.25)
            with wave.open(str(wav_p), "rb") as w:
                after = w.getnframes()
            assert mid == after, "关闭开关后录音应立即停止增长"
            mgr.set_save_audio(True)
            assert mgr.snapshot()["save_audio_enabled"] is True
            time.sleep(0.25)
            mgr.stop()
            deadline = time.time() + 4
            while time.time() < deadline and mgr.snapshot()["status"] != "idle":
                time.sleep(0.05)
            assert mgr.snapshot()["status"] == "idle"
            with wave.open(str(wav_p), "rb") as w:
                final_frames = w.getnframes()
            assert final_frames > after, "重新开启后录音应继续写入"

            # 持久化到 settings.json：关掉的偏好在新建 SessionManager 后仍保持关闭
            mgr.set_save_audio(False)
            mgr2 = _make_mgr(tmp_path)
            try:
                assert mgr2.snapshot()["save_audio_enabled"] is False
            finally:
                mgr2.shutdown()
            summ = list_sessions(tmp_path / "sessions")
            assert any(it["audio"]["available"] for it in summ)
    finally:
        server.should_exit = True
        th.join(timeout=5)
        mgr.shutdown()


def test_parallel_recorder_reopen_preserves_manifest_labels_without_reopen_event(tmp_path: Path):
    """录制中关闭再开启「保存原录音」：新录音器实例不会收到采集器重发的 on_lane_open，
    也必须从 tracks.json 恢复昵称与原文件名，且不把暂无声成员从清单里漏掉。"""
    from tablelog import recorder as rec_mod

    folder = tmp_path / "s"
    r1 = rec_mod.SessionAudioRecorder(folder, parallel=True)
    r1.open_lane("u1001", "阿杰")
    r1.open_lane("u2002", "小美")
    for _ in range(10):
        r1.on_capture_tick({"u1001": _sine_frame(3000), "u2002": _sine_frame(2000)})
    r1.close()

    # 重开（期间小美暂未发声，但后续帧回调由采集器按每拍给出阿杰帧）
    r2 = rec_mod.SessionAudioRecorder(folder, parallel=True)
    for _ in range(10):
        r2.on_capture_tick({"u1001": _sine_frame(3000)})
    r2.close()

    import json
    manifest = json.loads((folder / "tracks.json").read_text(encoding="utf-8"))
    by_key = {t["lane_key"]: t for t in manifest["tracks"]}
    assert by_key["u1001"]["label"] == "阿杰", f"重开后昵称被重置：{by_key}"
    assert by_key["u2002"]["label"] == "小美", "暂无声成员不应从清单丢失昵称"
    assert Path(by_key["u1001"]["file"]).stem.startswith("阿杰"), "文件名 slug 应保持稳定"

    # 分轨文件内容连续可读且两段都保留（第二段写在接点，未截掉第一段）
    import wave
    with wave.open(str(folder / "tracks" / by_key["u1001"]["file"]), "rb") as w:
        secs = w.getnframes() / 16000.0
    assert secs >= 0.18, f"续写后分轨文件被截坏：{secs}s"


# ---------------------------------------------------------------- 离线精修重转
def test_offline_worker_clean_text_hotwords_and_vad_segments():
    from tablelog.offline_worker import clean_asr_text, merge_hotwords, segments_from_flags

    assert clean_asr_text("language English<asr_text>I will roll a D100.") == "I will roll a D100."
    assert clean_asr_text("language Chinese<asr_text>欢迎来到雾港。") == "欢迎来到雾港。"
    assert clean_asr_text("正常文本<|im_end|>") == "正常文本"
    assert clean_asr_text("") == ""

    hw = merge_hotwords("雾港, 阿杰，SAN check、d100  COC\nSAN check")
    assert hw == "雾港,阿杰,SAN check,d100 COC", f"热词格式不符：{hw}"

    # 构造 20s 音频、hop=0.1s 的语音窗：0.5~2.0s 与 2.4~4.0s 间隔 0.4s 应合并；6.0~7.0s 间隔大应分开
    flags = [False] * 200
    for k in range(5, 20):
        flags[k] = True
    for k in range(24, 40):
        flags[k] = True
    for k in range(60, 70):
        flags[k] = True
    segs = segments_from_flags(flags, hop_sec=0.1, total_dur=20.0, min_silence_sec=0.5, merge_gap_sec=0.65, max_seg_sec=20.0)
    assert len(segs) == 2, f"预期 2 段实际 {len(segs)}：{segs}"
    assert segs[0][0] < 0.5 and segs[0][1] > 4.0, f"前两小段未正确合并：{segs}"
    assert segs[1][0] > 5.5 and segs[1][1] <= 7.2

    # 超长段强制切分不超过 max_seg_sec
    long_flags = [True] * 600  # 60s 连续语音
    long_segs = segments_from_flags(long_flags, hop_sec=0.1, total_dur=60.0, max_seg_sec=20.0)
    assert len(long_segs) == 3
    assert all(b - a <= 20.0 + 0.35 + 1e-6 for a, b in long_segs), f'{long_segs}'


def _write_min_wav(path: Path, seconds: float = 1.0) -> None:
    import wave
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))


def _write_fake_worker_script(folder: Path, sleep_s: float = 0.2) -> Path:
    """生成一个模拟精修 worker 的 Python 小脚本（输出 RT_PROGRESS 进度并写结果 JSON）。"""
    script = folder / "fake_rt_worker.py"
    script.write_text(
        "import json, sys, time\n"
        "args = sys.argv\n"
        "job_p = args[args.index('--job') + 1]\n"
        "out_p = args[args.index('--out') + 1]\n"
        f"time.sleep({sleep_s})\n"
        "print('RT_PROGRESS ' + json.dumps({'phase': 'decode', 'done': 1, 'total': 2, 'message': '识别一半'}), flush=True)\n"
        "doc = {'mode': 'mix', 'provider_used': 'cuda', 'fallback_reason': '', 'hotwords': '测试', 'elapsed_seconds': 1.5,\n"
        "       'segments': [{'id': 1, 't0': 0.5, 't1': 2.0, 'text': '这是精修后的一句话。', 'speaker': '', 'lane_key': ''}]}\n"
        "open(out_p, 'w', encoding='utf-8').write(json.dumps(doc, ensure_ascii=False))\n",
        encoding="utf-8",
    )
    return script


def test_retranscribe_manager_lifecycle_cancel_mutex_and_markdown(tmp_path: Path):
    import sys
    from tablelog import retranscribe as rt

    mgr = rt.RetranscribeManager(
        sessions_dir=tmp_path / "sessions",
        python_exe=sys.executable,
    )
    # 绕开真实大模型文件检查：在临时 monkeypatch 中把环境就绪函数短路
    orig_env = mgr.environment_status
    mgr.environment_status = lambda: {"gpu_env_ready": True, "model_ready": True, "expected_mb": 2400, "missing_files": []}  # type: ignore

    sdir = tmp_path / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "s1.json").write_text('{"title": "测试场次", "segments": [{"t0": 0, "t1": 3, "speaker": "阿杰", "text": "旧文"}]}', encoding="utf-8")
    _write_min_wav(sdir / "recordings" / "s1" / "mix.wav", 2.0)
    (sdir / "s2.json").write_text('{"title": "第二场", "segments": []}', encoding="utf-8")
    _write_min_wav(sdir / "recordings" / "s2" / "mix.wav", 2.0)

    fake_script = _write_fake_worker_script(tmp_path, sleep_s=0.15)
    mgr._worker_cmd_builder = lambda jp, op: [sys.executable, str(fake_script), "--job", str(jp), "--out", str(op)]

    st = mgr.start("s1.json", hotwords="奈亚拉托提普", provider="cuda")
    assert st["status"] == "running"
    # 运行中重复启动其他场次应触发互斥保护
    try:
        mgr.start("s2.json")
        raise AssertionError("并发精修未被拦截")
    except RuntimeError:
        pass

    deadline = time.time() + 5
    while time.time() < deadline and mgr.status("s1.json")["status"] == "running":
        time.sleep(0.05)
    done_st = mgr.status("s1.json")
    assert done_st["status"] == "done", f"精修未完成：{done_st}"

    doc = mgr.get_result("s1.json")
    assert doc is not None and len(doc["segments"]) == 1 and doc["segments"][0]["text"] == "这是精修后的一句话。"
    # 原实时存档内容完全未被改动
    orig = json.loads((sdir / "s1.json").read_text(encoding="utf-8"))
    assert orig["segments"][0]["text"] == "旧文"
    # 精修结果目录下不残留临时文件
    leftover = [p.name for p in (sdir / "recordings" / "s1").iterdir()]
    assert leftover == ["mix.wav", "refined.json"] or sorted(leftover) == sorted(["mix.wav", "refined.json"]), f"残留临时文件：{leftover}"

    md, disp = mgr.markdown_bytes("s1.json")
    assert "这是精修后的一句话" in md.decode("utf-8-sig") and "attachment" in disp

    # 缓存状态查询（新 manager 实例也能发现已有精修稿）
    mgr2 = rt.RetranscribeManager(sessions_dir=sdir, python_exe=sys.executable)
    assert mgr2.status("s1.json")["status"] == "done" and mgr2.has_saved_result("s1.json")

    # 取消测试
    slow_script = _write_fake_worker_script(tmp_path, sleep_s=8.0)
    mgr._worker_cmd_builder = lambda jp, op: [sys.executable, str(slow_script), "--job", str(jp), "--out", str(op)]
    mgr.start("s2.json")
    time.sleep(0.4)
    assert mgr.cancel("s2.json") is True
    time.sleep(0.4)
    assert mgr.status("s2.json")["status"] == "cancelled"

    # 路径穿越拒绝
    for bad in ("../evil.json", "a/b.json", "..\\escape.json", "not_json.txt"):
        try:
            mgr.start(bad)
            raise AssertionError(f"未拒绝非法文件名：{bad}")
        except (ValueError, RuntimeError):
            pass


def test_retranscribe_http_api_auth_and_routes(tmp_path: Path, monkeypatch):
    import sys, socket, threading
    import httpx, uvicorn
    from tablelog import models as models_mod, server as tl_server
    from tablelog import retranscribe as rt

    monkeypatch.setattr(models_mod, "missing_asr_files", lambda *a, **k: [])
    mgr = _make_mgr(tmp_path)
    (tmp_path / "sessions" / "h1.json").write_text('{"title":"H1","segments":[]}', encoding="utf-8")
    _write_min_wav(tmp_path / "sessions" / "recordings" / "h1" / "mix.wav", 1.0)

    fake_script = _write_fake_worker_script(tmp_path, sleep_s=0.1)
    rt_mgr = rt.RetranscribeManager(
        sessions_dir=tmp_path / "sessions",
        python_exe=sys.executable,
        worker_cmd_builder=lambda jp, op: [sys.executable, str(fake_script), "--job", str(jp), "--out", str(op)],
    )
    orig_env = rt_mgr.environment_status
    rt_mgr.environment_status = lambda: {"gpu_env_ready": True, "model_ready": True, "expected_mb": 2400, "missing_files": []}  # type: ignore

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = tl_server.create_app(session=mgr, host="127.0.0.1", port=port)
    app.state.retranscribe = rt_mgr
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            r = client.get("/api/retranscribe/env")
            assert r.status_code == 200 and r.json()["model_ready"] is True
            # 恶意 Origin 跨站 POST 必须 403
            bad = client.post("/api/retranscribe/start", json={"file": "h1.json"}, headers={"Origin": "https://evil.example.com"})
            assert bad.status_code == 403
            bad_md = client.post("/api/retranscribe/cancel", headers={"Origin": "https://evil.example.com"})
            assert bad_md.status_code == 403
            # 正常启动并拿到结果与 Markdown
            ok = client.post("/api/retranscribe/start", json={"file": "h1.json", "hotwords": "雾港", "provider": "cuda"})
            assert ok.status_code == 200, ok.text
            deadline = time.time() + 5
            while time.time() < deadline:
                st = client.get("/api/retranscribe/status", params={"file": "h1.json"}).json()["task"]
                if st["status"] != "running":
                    break
                time.sleep(0.1)
            assert st["status"] == "done", st
            res = client.get("/api/retranscribe/result", params={"file": "h1.json"})
            assert res.status_code == 200 and res.json()["segments"][0]["text"]
            md = client.get("/api/retranscribe/markdown", params={"file": "h1.json"})
            assert md.status_code == 200 and "attachment" in md.headers.get("content-disposition", "")
            assert client.get("/api/retranscribe/result", params={"file": "../secret.json"}).status_code == 400
    finally:
        server.should_exit = True
        th.join(timeout=5)
        mgr.shutdown()


# ---------------------------------------------------------------- 精修模型并入模型与识别引擎面板
def test_refine_model_registry_status_and_download_target_dir(tmp_path: Path, monkeypatch):
    import hashlib
    from tablelog import models as mm

    content_map = {
        "sub_dir/encoder.onnx": b"fake-encoder-bytes" * 100,
        "vad.onnx": b"fake-vad-bytes" * 50,
    }
    sha_map = {k: hashlib.sha256(v).hexdigest() for k, v in content_map.items()}
    fake_spec = {
        "qwen3_asr_1.7b": {
            "id": "qwen3_asr_1.7b",
            "name": "Fake Refine Model",
            "slug": "fake-refine",
            "model_dir": tmp_path / "offline" / "sub_dir",
            "files": [
                (rel, len(data), sha_map[rel], [("TestSrc", f"http://127.0.0.1/{rel}")])
                for rel, data in content_map.items()
            ],
        }
    }
    fake_root = tmp_path / "offline"
    monkeypatch.setattr(mm, "OFFLINE_ROOT", fake_root)
    monkeypatch.setattr(mm, "REFINE_MODEL_SPECS", fake_spec)

    st0 = mm.refine_model_status("qwen3_asr_1.7b")
    assert st0["ready"] is False and len(st0["missing"]) == 2 and len(st0["files"]) == 2

    calls = []

    def fake_download_item(dest_name, size, sha, urls, base_done, grand_total, kind, stop, progress, models_dir):
        calls.append((dest_name, str(models_dir), kind, grand_total))
        p = Path(models_dir) / dest_name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content_map[dest_name])
        info = {"running": True, "phase": "downloading", "kind": kind, "done": base_done + size, "total": grand_total, "file": dest_name}
        mm._set_state(**info)
        if progress:
            progress(info)
        return size

    monkeypatch.setattr(mm, "_download_item", fake_download_item)
    res = mm.download_models(kind="refine", reserved=False)
    assert all(c[1] == str(fake_root) for c in calls), f"精修模型未下载到 OFFLINE_ROOT：{calls}"
    assert all(c[2] == "refine" for c in calls)
    assert res["refine_model"]["ready"] is True
    assert mm.refine_model_status("qwen3_asr_1.7b")["ready"] is True
    assert mm.verify_refine_models("qwen3_asr_1.7b") == {k: True for k in content_map}
    # 未知 kind 拒绝
    try:
        mm.download_models(kind="bogus_kind")
        raise AssertionError("未知 kind 应抛错")
    except ValueError:
        pass


def test_refine_model_ws_selection_verify_and_persistence(tmp_path: Path, monkeypatch):
    import socket
    import threading
    import time
    import json as _json
    import httpx
    import uvicorn
    from websockets.sync.client import connect
    from tablelog import models as models_mod, server as tl_server

    monkeypatch.setattr(models_mod, "missing_asr_files", lambda *a, **k: [])
    mgr = _make_mgr(tmp_path)
    assert mgr.snapshot()["refine_model_id"] == models_mod.DEFAULT_REFINE_MODEL_ID
    try:
        mgr.set_refine_model("nonexistent_model")
        raise AssertionError("非法精修模型 ID 应拒绝")
    except ValueError:
        pass
    mgr.set_refine_model("qwen3_asr_1.7b")
    mgr2 = _make_mgr(tmp_path)
    try:
        assert mgr2.snapshot()["refine_model_id"] == "qwen3_asr_1.7b", "精修模型选择未持久化"
    finally:
        mgr2.shutdown()

    # 兼容 HTTP 下载入口复用统一通道（不真正发起网络下载）
    monkeypatch.setattr(models_mod, "download_models", lambda kind="all", **kw: {
        "refine_model": models_mod.refine_model_status(), "called_kind": kind
    })

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = tl_server.create_app(session=mgr, host="127.0.0.1", port=port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
            bad_dl = client.post("/api/retranscribe/download_model", headers={"Origin": "https://evil.example.com"})
            assert bad_dl.status_code == 403
            ok_dl = client.post("/api/retranscribe/download_model", headers={"Origin": f"http://127.0.0.1:{port}"})
            assert ok_dl.status_code == 200 and ok_dl.json()["ok"] is True

        with connect(f"ws://127.0.0.1:{port}/ws", open_timeout=5) as ws:
            msg = _json.loads(ws.recv(timeout=8))
            for _ in range(20):
                if msg.get("type") in ("snapshot", "snapshot_full") and "refine_models" in msg:
                    break
                msg = _json.loads(ws.recv(timeout=8))
            assert msg.get("refine_models") and msg["refine_models"][0]["id"] == "qwen3_asr_1.7b"

            # 校验精修模型（用临时微型清单真算 SHA-256，避免测试依赖 2.4GB 模型是否存在）
            import hashlib as _hl
            tiny_data = b"tiny-refine-test"
            monkeypatch.setattr(models_mod, "OFFLINE_ROOT", tmp_path / "mini_offline")
            mini_root = tmp_path / "mini_offline"
            (mini_root / "m").mkdir(parents=True)
            (mini_root / "m" / "a.onnx").write_bytes(tiny_data)
            monkeypatch.setattr(models_mod, "REFINE_MODEL_SPECS", {
                "qwen3_asr_1.7b": {"id": "qwen3_asr_1.7b", "name": "Mini", "slug": "mini", "model_dir": mini_root / "m",
                    "files": [("m/a.onnx", len(tiny_data), _hl.sha256(tiny_data).hexdigest(), [("T", "http://x/a")])]},
            })
            ws.send(_json.dumps({"cmd": "verify_models", "kind": "refine"}))
            found_ver = None
            for _ in range(15):
                m = _json.loads(ws.recv(timeout=8))
                if m.get("type") == "models_verified" and m.get("kind") == "refine":
                    found_ver = m
                    break
            assert found_ver is not None and all(found_ver["files"].values()), f"精修模型校验失败：{found_ver}"

            # WS 切换精修模型收到广播
            ws.send(_json.dumps({"cmd": "set_refine_model", "model_id": "qwen3_asr_1.7b"}))
            got_change = False
            for _ in range(15):
                m = _json.loads(ws.recv(timeout=8))
                if m.get("type") == "refine_model_changed":
                    got_change = True
                    assert m["refine_model_id"] == "qwen3_asr_1.7b"
                    break
            assert got_change

            # WS 非法下载 kind 报错但不崩溃
            ws.send(_json.dumps({"cmd": "download_models", "kind": "invalid_kind"}))
            got_err = False
            for _ in range(20):
                m = _json.loads(ws.recv(timeout=8))
                if m.get("type") == "error" and "refine" in m.get("message", ""):
                    got_err = True
                    break
            assert got_err
    finally:
        server.should_exit = True
        th.join(timeout=5)
        mgr.shutdown()


def test_retranscribe_builtin_cpu_fallback_when_no_gpu_env(tmp_path: Path, monkeypatch):
    """便携包/新克隆仓库没有 .venv-gpu 目录时，下载完模型后仍能直接精修（自动用内置 sys.executable 跑 CPU）。"""
    import sys
    from tablelog import retranscribe as rt, models as mm

    monkeypatch.setattr(mm, "REFINE_MODEL_SPECS", mm.REFINE_MODEL_SPECS)
    sdir = tmp_path / "sessions"
    sdir.mkdir(parents=True)
    (sdir / "nofenv.json").write_text('{"title":"无GPU环境场","segments":[]}', encoding="utf-8")
    _write_min_wav(sdir / "recordings" / "nofenv" / "mix.wav", 0.5)

    mgr = rt.RetranscribeManager(
        sessions_dir=sdir,
        python_exe=tmp_path / "nonexistent_venv_gpu" / "Scripts" / "python.exe",
    )
    fake_script = _write_fake_worker_script(tmp_path, sleep_s=0.05)
    seen = {}
    orig_builder = None

    def capture_builder(jp, op):
        import json as _j
        spec = _j.loads(Path(jp).read_text(encoding="utf-8"))
        seen["provider"] = spec["provider"]
        seen["cmd_python"] = str(mgr.active_python())
        return [sys.executable, str(fake_script), "--job", str(jp), "--out", str(op)]

    mgr._worker_cmd_builder = capture_builder
    # 伪造模型已下载完整（避免依赖 2.4GB 文件是否存在）
    monkeypatch.setattr(rt, "offline_files_status", lambda *a, **k: {"ready": True, "missing_files": [], "expected_mb": 2500, "present_mb": 2500})

    st = mgr.start("nofenv.json", provider="cuda")  # 即使请求 cuda 也应安全降级 cpu
    assert st["status"] == "running" and st["provider"] == "cpu", f"未自动降级 CPU：{st}"
    assert Path(mgr.active_python()) == Path(sys.executable), "未回退到内置 Python"
    deadline = time.time() + 5
    while time.time() < deadline and mgr.status("nofenv.json")["status"] == "running":
        time.sleep(0.05)
    assert mgr.status("nofenv.json")["status"] == "done"
    assert seen["provider"] == "cpu"
