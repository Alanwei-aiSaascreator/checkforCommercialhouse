"""地址清洗：修卡片文本里常见的重复片段。

实测脏数据（LoopNet / Crexi 卡片与外部 API 都会出现）：
  - "537 Long Point Road Road"        → 街名重复
  - "1640 Meeting Street Street # 103" → 同上
  - "413 & 415 415 E Remington st"    → 门牌号重复（会让 Google 地理编码跑偏）
  - "975 Savannah Highway # 8"        → 正常，不能动
清洗只做「紧邻重复」的折叠，不做缩写/重写，避免误改合法地址。
"""
import re

CITY_STATE_ZIP = re.compile(
    r"(?:^|,\s*)([A-Za-z][A-Za-z .’'-]*),\s*([A-Za-z]{2})(?:\s+(\d{5}(?:-\d{4})?))?(?:,\s*USA)?\s*$", re.I)


def _city_key(city: str) -> str:
    return " ".join((city or "").casefold().replace(".", "").replace("’", "'").split())


def matches_location(address: str, city: str, state: str) -> bool:
    """只匹配末尾城市和州，允许街区、ZIP+4 和美国地址末尾的 USA。"""
    match = CITY_STATE_ZIP.search(address or "")
    return bool(match and (not state or match[2].casefold() == state.strip().casefold())
                and (not city or _city_key(match[1]) == _city_key(city)))


# 连续重复的单词/号码："Road Road"、"415 415"、"Ste Ste"
_DUP_WORD = re.compile(r"\b([A-Za-z0-9#]+)\s+\1\b", re.I)
# 连续重复的两词短语："Long Point Long Point"
_DUP_PAIR = re.compile(r"\b([A-Za-z]+(?:\s+[A-Za-z]+)?)\s+\1\b", re.I)


def clean_address(addr: str) -> str:
    """折叠紧邻重复片段并整理空白；无变化的地址原样返回。"""
    s = (addr or "").strip()
    if not s:
        return s
    prev = None
    while prev != s:
        prev = s
        s = _DUP_WORD.sub(r"\1", s)
        s = _DUP_PAIR.sub(r"\1", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"\s+,", ",", s)
    s = re.sub(r",\s*,", ",", s)
    return s.strip(" ,")
