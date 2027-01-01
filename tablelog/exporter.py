"""统计与 Markdown / 纯文本 / JSON 导出。"""

from __future__ import annotations

import json

from . import APP_FULL_NAME

DICE_TAG = "骰点"
SAN_TAG = "理智"


def clock(seconds: float, always_hours: bool = False) -> str:
    s = max(0, int(round(seconds or 0)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h or always_hours:
        return f"{h:02d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def compute_stats(doc: dict) -> dict:
    segs = doc.get("segments") or []
    tags_on = bool(doc.get("tags_enabled", True))
    by_speaker: dict[str, int] = {}
    for s in segs:
        sp = s.get("speaker") or "未标注"
        by_speaker[sp] = by_speaker.get(sp, 0) + 1
    return {
        "duration_seconds": round(float(doc.get("duration_seconds") or 0), 2),
        "segments": len(segs),
        "chars": sum(len((s.get("text") or "").strip()) for s in segs),
        "dice": (sum(1 for s in segs if DICE_TAG in (s.get("tags") or [])) if tags_on else 0),
        "san": (sum(1 for s in segs if SAN_TAG in (s.get("tags") or [])) if tags_on else 0),
        "edited": sum(1 for s in segs if (s.get("proofread") or s.get("edited"))),
        "by_speaker": by_speaker,
    }


def visible_tags(seg: dict, tags_enabled: bool) -> list[str]:
    return list(seg.get("tags") or []) if tags_enabled else []


def safe_filename(title: str, date_str: str = "", ext: str = "md") -> str:
    base = "".join(ch for ch in (title or "").strip() if ch not in '\\/:*?"<>|\r\n\t').strip(" .")
    base = base[:50] or "跑团记录"
    return f"{base}-{date_str}.{ext}" if date_str else f"{base}.{ext}"


def to_markdown(doc: dict) -> str:
    title = (doc.get("title") or "").strip() or "未命名跑团记录"
    st = compute_stats(doc)
    tags_on = bool(doc.get("tags_enabled", True))
    lines = [
        f"# {title}",
        "",
        f"> 日期：{doc.get('date') or ''} · 时长 {clock(st['duration_seconds'], True)} · "
        f"{st['segments']} 段 · {st['chars']} 字 · 骰点 {st['dice']} · 理智 {st['san']}",
        f"> 引擎：{doc.get('engine') or APP_FULL_NAME}（本地离线实时转写）",
        "",
    ]
    if st["edited"]:
        lines += [f"> 已人工校对 {st['edited']} 段。", ""]
    segs = doc.get("segments") or []
    if not segs:
        lines += ["_（暂无记录内容）_", ""]
    for seg in segs:
        tgs = "".join(f"〔{t}〕" for t in visible_tags(seg, tags_on))
        text = (seg.get("text") or "").strip().replace("\r\n", "\n").replace("\n", "  \n")
        lines.append(f"**[{clock(seg.get('t0'))}] {seg.get('speaker') or '未标注'}**{tgs}：{text}")
        lines.append("")
    lines += ["---", "", f"_由「{APP_FULL_NAME}」在本机离线生成。_", ""]
    return "\n".join(lines)




def to_txt(doc: dict) -> str:
    title = (doc.get("title") or "").strip() or "未命名跑团记录"
    st = compute_stats(doc)
    tags_on = bool(doc.get("tags_enabled", True))
    lines = [
        title,
        f"日期：{doc.get('date') or ''}  时长：{clock(st['duration_seconds'], True)}  "
        f"段数：{st['segments']}  字数：{st['chars']}  骰点：{st['dice']}  理智：{st['san']}",
        "=" * 56,
        "",
    ]
    for seg in doc.get("segments") or []:
        tgs = "".join(f"（{t}）" for t in visible_tags(seg, tags_on))
        text = (seg.get("text") or "").strip()
        lines.append(f"[{clock(seg.get('t0'))}-{clock(seg.get('t1'))}] {seg.get('speaker') or '未标注'}{tgs}：{text}")
        lines.append("")
    return "\n".join(lines)


def to_json(doc: dict) -> str:
    tags_on = bool(doc.get("tags_enabled", True))
    out = {
        "app": doc.get("app") or APP_FULL_NAME,
        "version": doc.get("version") or 1,
        "title": doc.get("title") or "",
        "date": doc.get("date") or "",
        "created_at": doc.get("created_at") or "",
        "updated_at": doc.get("updated_at") or "",
        "duration_seconds": doc.get("duration_seconds") or 0,
        "engine": doc.get("engine") or "",
        "tags_enabled": tags_on,
        "speakers": list(doc.get("speakers") or []),
        "current_speaker": doc.get("current_speaker") or "",
        "stats": compute_stats(doc),
        "segments": [],
    }
    for s in doc.get("segments") or []:
        item = {k: v for k, v in s.items() if k != "emb"}
        item["tags"] = list(item.get("tags") or []) if tags_on else []
        out["segments"].append(item)
    return json.dumps(out, ensure_ascii=False, indent=2)
