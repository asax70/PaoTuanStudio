"""跑团语境标签规则：骰点 / 理智。"""

from __future__ import annotations

import re

DICE_TAG = "骰点"
SAN_TAG = "理智"

DICE_PATTERN = re.compile(
    r"(检定|骰子|骰点|掷骰|投骰|投掷|丢骰|骰|大成功|大失败|先攻|命中|闪避|豁免"
    r"|\bd\s*-?\s*(?:100|20|12|10|8|6|4|3)\b|\broll\b|\bcheck\b)",
    re.IGNORECASE,
)
SAN_PATTERN = re.compile(
    r"(理智|心智|掉\s*san|\bsan\b|\bsanity\b|疯狂|发疯|失控)",
    re.IGNORECASE,
)


def tag_text(text: str) -> list[str]:
    text = text or ""
    out: list[str] = []
    if DICE_PATTERN.search(text):
        out.append(DICE_TAG)
    if SAN_PATTERN.search(text):
        out.append(SAN_TAG)
    return out
