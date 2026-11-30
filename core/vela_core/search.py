"""全文检索的切词：SQLite FTS5 + BM25，不用向量模型。

FTS5 自带的两种切法都不认中文：unicode61 把一整串汉字当一个词，trigram 至少三个字（「报表」「日期」搜不到）。
所以入库前自己切：汉字两两一组（「报表模板」→ 报表 表模 模板），字母数字按词、转小写，空格隔开交给 unicode61。
查询同样切，各组 OR 起来，由 bm25() 排序——命中的组越多、越稀有，排得越前。
"""

from __future__ import annotations

import re

_SEG = re.compile(r"[㐀-鿿豈-﫿]+|[A-Za-z0-9_]+")
_CJK = re.compile(r"[㐀-鿿豈-﫿]")
MAX_QUERY_GRAMS = 48


def grams(text: str) -> list[str]:
    out: list[str] = []
    for seg in _SEG.findall(text or ""):
        if _CJK.match(seg):
            out += [seg[i:i + 2] for i in range(len(seg) - 1)] if len(seg) > 1 else [seg]
        else:
            out.append(seg.lower())
    return out


def index_text(*parts: str) -> str:
    return " ".join(g for p in parts for g in grams(p))


def match_query(text: str) -> str:
    """给 FTS5 MATCH 用的查询串；没有可查的词时返回空串（调用方别去查）。"""
    seen: list[str] = []
    for g in grams(text):
        if g not in seen:
            seen.append(g)
        if len(seen) >= MAX_QUERY_GRAMS:
            break
    return " OR ".join('"' + g.replace('"', '""') + '"' for g in seen)


def cjk_prefilter_query(text: str) -> str:
    """精确子串搜索的 FTS5 预过滤串：提取查询中所有 ≥2 字连续汉字的 2-gram 并用 AND 连接。

    任意包含 text 的正文必然包含这些 2-gram，不会漏召回；再由 LIKE 做精确复核。
    无 ≥2 字连续汉字时返回空串（调用方走普通扫描）。
    """
    seen: list[str] = []
    for seg in _SEG.findall(text or ""):
        if len(seg) >= 2 and _CJK.match(seg):
            for i in range(len(seg) - 1):
                g = seg[i:i + 2]
                if g not in seen:
                    seen.append(g)
                    if len(seen) >= 24:
                        break
        if len(seen) >= 24:
            break
    if not seen:
        return ""
    return " AND ".join('"' + g.replace('"', '""') + '"' for g in seen)
