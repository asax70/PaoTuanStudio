"""Oopz Web 网关客户端（非官方协议，参照社区 Oopzbot 公开方案）。

签名：sign_str = md5(url_path_and_query + body_json).hexdigest() + 毫秒时间戳
      Oopz-Sign = Base64(RSA_PKCS1v15_SHA256(sign_str, 私钥))
响应格式：{"status": true, "data": ...}；status 为 false 时抛出 OopzError。
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

GATEWAY = "https://gateway.oopz.cn"
APP_VERSION = "1.0.0"
DEFAULT_AGORA_APP_ID = "358eebceadb94c2a9fd91ecd7b341602"


class OopzError(RuntimeError):
    pass


def load_credentials(path: Path) -> dict:
    p = Path(path)
    if not p.is_file():
        raise OopzError("尚未配置 Oopz 凭据（oopz_credentials.json）")
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise OopzError(f"凭据文件不是合法 JSON：{exc}") from exc
    return normalize_credentials(doc)


def normalize_credentials(doc: dict) -> dict:
    if not isinstance(doc, dict):
        raise OopzError("凭据格式必须是 JSON 对象")
    key = str(doc.get("private_key") or "").strip()
    if key and not key.startswith("-----BEGIN"):
        # 支持直接粘贴 base64 的 PKCS#8 内容，自动包成 PEM
        import textwrap
        body = "".join(key.split())
        key = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(textwrap.wrap(body, 64)) + "\n-----END PRIVATE KEY-----\n"
    creds = {
        "person_uid": str(doc.get("person_uid") or "").strip(),
        "jwt_token": str(doc.get("jwt_token") or doc.get("jwt") or "").strip(),
        "device_id": str(doc.get("device_id") or "").strip(),
        "private_key": key,
        "agora_app_id": str(doc.get("agora_app_id") or DEFAULT_AGORA_APP_ID).strip(),
    }
    missing = [k for k in ("person_uid", "jwt_token", "device_id", "private_key") if not creds[k]]
    if missing:
        raise OopzError("Oopz 凭据缺少字段：" + "、".join(missing))
    return creds


class OopzApi:
    def __init__(self, creds: dict, gateway: str = GATEWAY) -> None:
        self.creds = normalize_credentials(creds)
        self.gateway = gateway.rstrip("/")
        self._private_key_obj = None

    def _get_key(self):
        if self._private_key_obj is None:
            try:
                self._private_key_obj = serialization.load_pem_private_key(
                    self.creds["private_key"].encode("utf-8"), password=None
                )
            except (ValueError, TypeError) as exc:
                raise OopzError(f"RSA 私钥格式无效（需 PKCS#8 PEM）：{exc}") from exc
        return self._private_key_obj

    def _sign(self, url_path: str, body_json: str, ts_ms: int) -> str:
        key = self._get_key()
        sign_str = hashlib.md5((url_path + body_json).encode("utf-8")).hexdigest() + str(ts_ms)
        try:
            sig = key.sign(sign_str.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise OopzError(f"请求签名失败：{exc}") from exc
        return base64.b64encode(sig).decode("ascii")

    def _headers(self, url_path: str, body_json: str) -> dict:
        ts_ms = int(time.time() * 1000)
        return {
            "Content-Type": "application/json",
            "Oopz-Sign": self._sign(url_path, body_json, ts_ms),
            "Oopz-Request-Id": str(uuid.uuid4()),
            "Oopz-Time": str(ts_ms),
            "Oopz-App-Version-Number": APP_VERSION,
            "Oopz-Channel": "Web",
            "Oopz-Device-Id": self.creds["device_id"],
            "Oopz-Platform": "windows",
            "Oopz-Web": "true",
            "Oopz-Person": self.creds["person_uid"],
            "Oopz-Signature": self.creds["jwt_token"],
        }

    def _request(self, method: str, path: str, body: dict | None = None):
        body_json = json.dumps(body or {}, ensure_ascii=False, separators=(",", ":"))
        req = urllib.request.Request(
            self.gateway + path,
            data=body_json.encode("utf-8") if method != "GET" else None,
            headers=self._headers(path, body_json),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:200]
            raise OopzError(f"Oopz 接口 {path} 返回 HTTP {exc.code}：{detail}") from exc
        except urllib.error.URLError as exc:
            raise OopzError(f"无法连接 Oopz 网关（检查网络）：{exc.reason}") from exc
        if doc.get("status") is False:
            raise OopzError(f"Oopz 接口 {path} 失败：{doc.get('message') or doc.get('error') or doc}")
        return doc.get("data")

    # ---------------- 具体接口 ----------------
    def enter_area(self, area: str):
        return self._request("POST", f"/client/v1/area/v1/enter?area={area}&recover=false")

    def enter_voice_channel(self, area: str, channel: str) -> dict:
        """进入域 + 进入语音频道，返回 {roomId, supplierSign, ...}。每次调用都会刷新 Token。"""
        self.enter_area(area)
        data = self._request(
            "POST",
            "/area/v2/channel/enter",
            {
                "type": "VOICE",
                "area": str(area),
                "channel": str(channel),
                "fromChannel": "",
                "fromArea": "",
                "password": "",
                "sign": 1,
                "pid": "",
            },
        )
        if not data or not data.get("supplierSign"):
            raise OopzError("频道进入失败：未返回 Agora Token（supplierSign），请确认频道类型为语音频道")
        return data

    def leave_channel(self, area: str, channel: str):
        uid = self.creds["person_uid"]
        return self._request(
            "DELETE",
            f"/client/v1/area/v1/member/v1/removeFromChannel?area={area}&channel={channel}&target={uid}",
        )

    def channel_members(self, area: str, channels: list[str]) -> dict[str, list[str]]:
        data = self._request("POST", "/area/v3/channel/membersByChannels", {"area": str(area), "channels": [str(c) for c in channels]})
        out: dict[str, list[str]] = {}
        for ch, members in ((data or {}).get("channelMembers") or {}).items():
            out[ch] = [str(m.get("uid")) for m in (members or []) if isinstance(m, dict) and m.get("uid")]
        return out

    def person_infos(self, uids: list[str]) -> dict[str, str]:
        if not uids:
            return {}
        data = self._request("POST", "/client/v1/person/v1/personInfos", {"uids": list(uids)})
        out: dict[str, str] = {}
        items = data if isinstance(data, list) else ((data or {}).get("list") or [])
        for it in items:
            if not isinstance(it, dict):
                continue
            uid = str(it.get("uid") or it.get("id") or "")
            if uid:
                out[uid] = str(it.get("name") or it.get("nick") or it.get("nickname") or f"用户{uid[-4:]}")
        return out
