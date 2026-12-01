"""报告图内中文点阵（预留查表接口）。

报告 PNG 由 :mod:`loadsim.charts` 纯标准库绘制，现场没有中文字体可用，
因此汉字使用自带点阵：``cnfont_data.GLYPHS`` 里每个字 16 行、每行 4 位十六
进制（最高位为最左像素）。数据由 ``tools/make_cnfont.py`` 生成。

缺字策略：查不到就退回英文占位符 ``?``，绝不因为一个生僻字让整张图报错。
"""

from .cnfont_data import CELL, GLYPHS

#: 汉字在图表里的最小绘制倍率（1 倍即 16px，与 ASCII 的 7×2=14px 视觉相当）
FALLBACK = "?"
_CACHE = {}


def cell():
    return CELL


def has(ch):
    return ch in GLYPHS


def is_wide(ch):
    """是否需要按汉字宽度排版（含全角标点）。"""
    if ch in GLYPHS:
        return True
    code = ord(ch)
    return 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF


def rows(ch):
    """返回 16 个整数的行位图（第 0 行在上）；缺字返回 None。"""
    data = GLYPHS.get(ch)
    if not data:
        return None
    cached = _CACHE.get(ch)
    if cached is not None:
        return cached
    if len(data) != CELL * 4:
        return None
    bitmap = tuple(int(data[i:i + 4], 16) for i in range(0, CELL * 4, 4))
    _CACHE[ch] = bitmap
    return bitmap


def count():
    return len(GLYPHS)
