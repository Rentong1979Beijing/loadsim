"""纯标准库 PNG 图表渲染（折线 / 柱状 / 散点 / 多面板）。

不依赖 matplotlib/Pillow，保证离线环境零依赖。

文字分两套位图：
* ASCII 用内置 5×7 点阵（按 ``scale`` 放大，``scale=2`` 即 14px 高）；
* 汉字用 16×16 点阵（``loadsim.cnfont_data``，由 ``tools/make_cnfont.py`` 生成），
  绘制倍率按 ASCII 的字高自动折算，缺字回退 ``?``。

1.10.0 起报告图内的标题、图例、坐标轴标签都改中文，与正文表格口径一致；
英文机器可读的代码（指标 code、单位缩写）仍保留 ASCII。
"""

import datetime
import math
import struct
import time
import zlib

from . import cnfont

# ---------------------------------------------------------------- 5x7 位图字体
_FONT = {
    " ": ("....." "....." "....." "....." "....." "....." "....."),
    "0": (".XXX." "X...X" "X..XX" "X.X.X" "XX..X" "X...X" ".XXX."),
    "1": ("..X.." ".XX.." "..X.." "..X.." "..X.." "..X.." ".XXX."),
    "2": (".XXX." "X...X" "....X" "...X." "..X.." ".X..." "XXXXX"),
    "3": ("XXXXX" "...X." "..X.." "...X." "....X" "X...X" ".XXX."),
    "4": ("...X." "..XX." ".X.X." "X..X." "XXXXX" "...X." "...X."),
    "5": ("XXXXX" "X...." "XXXX." "....X" "....X" "X...X" ".XXX."),
    "6": ("..XX." ".X..." "X...." "XXXX." "X...X" "X...X" ".XXX."),
    "7": ("XXXXX" "....X" "...X." "..X.." ".X..." ".X..." ".X..."),
    "8": (".XXX." "X...X" "X...X" ".XXX." "X...X" "X...X" ".XXX."),
    "9": (".XXX." "X...X" "X...X" ".XXXX" "....X" "...X." ".XX.."),
    "A": ("..X.." ".X.X." "X...X" "X...X" "XXXXX" "X...X" "X...X"),
    "B": ("XXXX." "X...X" "X...X" "XXXX." "X...X" "X...X" "XXXX."),
    "C": (".XXX." "X...X" "X...." "X...." "X...." "X...X" ".XXX."),
    "D": ("XXXX." "X...X" "X...X" "X...X" "X...X" "X...X" "XXXX."),
    "E": ("XXXXX" "X...." "X...." "XXXX." "X...." "X...." "XXXXX"),
    "F": ("XXXXX" "X...." "X...." "XXXX." "X...." "X...." "X...."),
    "G": (".XXX." "X...X" "X...." "X..XX" "X...X" "X...X" ".XXXX"),
    "H": ("X...X" "X...X" "X...X" "XXXXX" "X...X" "X...X" "X...X"),
    "I": (".XXX." "..X.." "..X.." "..X.." "..X.." "..X.." ".XXX."),
    "J": ("..XXX" "...X." "...X." "...X." "...X." "X..X." ".XX.."),
    "K": ("X...X" "X..X." "X.X.." "XX..." "X.X.." "X..X." "X...X"),
    "L": ("X...." "X...." "X...." "X...." "X...." "X...." "XXXXX"),
    "M": ("X...X" "XX.XX" "X.X.X" "X.X.X" "X...X" "X...X" "X...X"),
    "N": ("X...X" "XX..X" "X.X.X" "X..XX" "X...X" "X...X" "X...X"),
    "O": (".XXX." "X...X" "X...X" "X...X" "X...X" "X...X" ".XXX."),
    "P": ("XXXX." "X...X" "X...X" "XXXX." "X...." "X...." "X...."),
    "Q": (".XXX." "X...X" "X...X" "X...X" "X.X.X" "X..X." ".XX.X"),
    "R": ("XXXX." "X...X" "X...X" "XXXX." "X.X.." "X..X." "X...X"),
    "S": (".XXXX" "X...." "X...." ".XXX." "....X" "....X" "XXXX."),
    "T": ("XXXXX" "..X.." "..X.." "..X.." "..X.." "..X.." "..X.."),
    "U": ("X...X" "X...X" "X...X" "X...X" "X...X" "X...X" ".XXX."),
    "V": ("X...X" "X...X" "X...X" "X...X" "X...X" ".X.X." "..X.."),
    "W": ("X...X" "X...X" "X...X" "X.X.X" "X.X.X" "X.X.X" ".X.X."),
    "X": ("X...X" "X...X" ".X.X." "..X.." ".X.X." "X...X" "X...X"),
    "Y": ("X...X" "X...X" ".X.X." "..X.." "..X.." "..X.." "..X.."),
    "Z": ("XXXXX" "....X" "...X." "..X.." ".X..." "X...." "XXXXX"),
    ".": ("....." "....." "....." "....." "....." "..XX." "..XX."),
    ":": ("....." "..XX." "..XX." "....." "..XX." "..XX." "....."),
    "-": ("....." "....." "....." "XXXXX" "....." "....." "....."),
    "_": ("....." "....." "....." "....." "....." "....." "XXXXX"),
    "/": ("....X" "...X." "...X." "..X.." ".X..." ".X..." "X...."),
    "%": ("XX..X" "XX.X." "...X." "..X.." ".X..." "X..XX" "...XX"),
    "+": ("....." "..X.." "..X.." "XXXXX" "..X.." "..X.." "....."),
    "=": ("....." "....." "XXXXX" "....." "XXXXX" "....." "....."),
    "(": ("..X.." ".X..." "X...." "X...." "X...." ".X..." "..X.."),
    ")": ("..X.." "...X." "....X" "....X" "....X" "...X." "..X.."),
    ",": ("....." "....." "....." "....." "..XX." "..XX." ".XX.."),
    "#": (".X.X." ".X.X." "XXXXX" ".X.X." "XXXXX" ".X.X." ".X.X."),
    ">": ("X...." ".X..." "..X.." "...X." "..X.." ".X..." "X...."),
}

_COLORS = {
    "blue": (31, 108, 200),
    "lightblue": (110, 170, 230),
    "navy": (22, 58, 110),
    "teal": (0, 150, 150),
    "orange": (230, 140, 40),
    "red": (200, 60, 60),
    "green": (40, 150, 90),
    "gray": (120, 120, 120),
    "lightgray": (200, 205, 212),
    "grid": (228, 233, 240),
    "axis": (90, 100, 112),
    "text": (40, 48, 60),
    "white": (255, 255, 255),
}


class Canvas(object):
    def __init__(self, width, height, bg=_COLORS["white"]):
        self.w = int(width)
        self.h = int(height)
        self.buf = bytearray(bytes(bg) * (self.w * self.h))
    # ------------------------------------------------------------------ 绘图
    def px(self, x, y, color):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.buf[i] = color[0]
            self.buf[i + 1] = color[1]
            self.buf[i + 2] = color[2]

    def fill_rect(self, x0, y0, x1, y1, color):
        x0, x1 = sorted((int(x0), int(x1)))
        y0, y1 = sorted((int(y0), int(y1)))
        x0 = max(0, x0)
        y0 = max(0, y0)
        x1 = min(self.w - 1, x1)
        y1 = min(self.h - 1, y1)
        if x1 < x0 or y1 < y0:
            return
        row = bytes(color) * (x1 - x0 + 1)
        for y in range(y0, y1 + 1):
            i = (y * self.w + x0) * 3
            self.buf[i:i + len(row)] = row

    def hline(self, x0, x1, y, color, width=1):
        self.fill_rect(x0, y, x1, y + width - 1, color)

    def vline(self, x, y0, y1, color, width=1):
        self.fill_rect(x, y0, x + width - 1, y1, color)

    def line(self, x0, y0, x1, y1, color, width=1.6):
        x0, y0, x1, y1 = int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))
        dx, dy = abs(x1 - x0), abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx - dy
        r = max(0, int(width / 2))
        while True:
            if r:
                self.fill_rect(x0 - r, y0 - r, x0 + r, y0 + r, color)
            else:
                self.px(x0, y0, color)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                x0 += sx
            if e2 < dx:
                err += dx
                y0 += sy

    def text(self, x, y, text, color=_COLORS["text"], scale=2, bold=False):
        """写一行文字：ASCII 用 5×7 点阵，汉字用 16×16 点阵，二者基线居中对齐。

        ``bold=True`` 用“同位右移 1px 再画一次”实现加粗：点阵字号不变（报告图
        的标题层级靠字重区分，不靠 24px 的大字，避免中英文高低不齐）。
        """
        cx = self._text_run(x, y, text, color, scale)
        if bold:
            self._text_run(x + 1, y, text, color, scale)
        return cx

    def _text_run(self, x, y, text, color, scale):
        cx = int(x)
        for ch in str(text):
            if cnfont.is_wide(ch):
                cx += self._wide_char(cx, y, ch, color, scale)
                continue
            glyph = _FONT.get(ch.upper()) or _FONT.get(" ")
            for row in range(7):
                row_bits = glyph[row * 5:(row + 1) * 5]
                for col in range(5):
                    if col < len(row_bits) and row_bits[col] == "X":
                        self.fill_rect(cx + col * scale, y + row * scale,
                                       cx + col * scale + scale - 1, y + row * scale + scale - 1, color)
            cx += 6 * scale
        return cx

    def _wide_char(self, cx, y, ch, color, scale):
        """画一个汉字（16×16 点阵），返回推进宽度。缺字画 ``?``。"""
        cell = cnfont.cell()
        cs = _cjk_scale(scale)
        bitmap = cnfont.rows(ch) or cnfont.rows(cnfont.FALLBACK)
        height = cell * cs
        # 汉字比 ASCII 高：按“垂直居中”对齐，避免标题行高低不齐
        oy = y + int(round((7 * scale - height) / 2.0))
        if bitmap:
            for ry, mask in enumerate(bitmap):
                if not mask:
                    continue
                for rx in range(cell):
                    if (mask >> (cell - 1 - rx)) & 1:
                        self.fill_rect(cx + rx * cs, oy + ry * cs,
                                       cx + rx * cs + cs - 1, oy + ry * cs + cs - 1, color)
        return height + max(1, scale)

    def text_right(self, x_right, y, text, color=_COLORS["text"], scale=2, bold=False):
        return self.text(x_right - text_width(text, scale), y, text, color, scale, bold)

    def text_center(self, x_center, y, text, color=_COLORS["text"], scale=2, bold=False):
        return self.text(x_center - text_width(text, scale) // 2, y, text, color, scale, bold)

    # -------------------------------------------------------------------- PNG
    def save(self, path):
        raw = bytearray()
        stride = self.w * 3
        for y in range(self.h):
            raw.append(0)
            raw += self.buf[y * stride:(y + 1) * stride]
        comp = zlib.compress(bytes(raw), 6)

        def chunk(tag, data):
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        with open(path, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
            fh.write(chunk(b"IHDR", ihdr))
            fh.write(chunk(b"IDAT", comp))
            fh.write(chunk(b"IEND", b""))
        return path


def _nice_ticks(vmin, vmax, count=5):
    if vmax <= vmin:
        vmax = vmin + 1.0
    span = vmax - vmin
    raw_step = span / max(1, count)
    mag = 10 ** math.floor(math.log10(raw_step)) if raw_step > 0 else 1
    norm = raw_step / mag
    if norm <= 1:
        step = 1 * mag
    elif norm <= 2:
        step = 2 * mag
    elif norm <= 2.5:
        step = 2.5 * mag
    elif norm <= 5:
        step = 5 * mag
    else:
        step = 10 * mag
    start = math.floor(vmin / step) * step
    ticks = []
    v = start
    while v <= vmax + step * 0.001 and len(ticks) < 12:
        ticks.append(round(v, 6))
        v += step
    return ticks


def _has_wide(text):
    return any(cnfont.is_wide(ch) for ch in str(text))


def _frame(canvas, title, x_label, y_label, margin, subtitle=""):
    canvas.fill_rect(0, 0, canvas.w - 1, canvas.h - 1, _COLORS["white"])
    # 汉字点阵是 16×16，放大 2 倍就到 32px，会把标题区撑破；含汉字时改用 2 号字 + 加粗，
    # 靠字重而不是字号与正文拉开层级，中英文高度也更齐。
    scale = 2 if _has_wide(title) else 3
    canvas.text(margin["left"], 18, title, _COLORS["navy"], scale, bold=_has_wide(title))
    if subtitle:
        canvas.text(margin["left"], 50, subtitle, _COLORS["gray"], 2)
    if y_label:
        canvas.text(margin["left"], canvas.h - 26, y_label, _COLORS["gray"], 2)
    if x_label:
        canvas.text_right(canvas.w - margin["right"], canvas.h - 26, x_label, _COLORS["gray"], 2)


def _color_of(value):
    return _COLORS.get(value, value) if isinstance(value, str) else value


def _cjk_scale(scale):
    """汉字绘制倍率：让 16×16 点阵的高度接近 ASCII 的 7×scale。"""
    scale = max(1, int(scale))
    return max(1, int(round(scale * 7.0 / cnfont.cell())))


def _advance(ch, scale):
    if cnfont.is_wide(ch):
        return cnfont.cell() * _cjk_scale(scale) + max(1, scale)
    return 6 * scale


def text_width(text, scale=2):
    """一段文字的实际像素宽度（中英混排按各自步进累加）。"""
    text = str(text)
    if not text:
        return 0
    total = sum(_advance(ch, scale) for ch in text)
    return max(0, total - max(1, scale))


def _auto_range(ymin, ymax, tick_count=5):
    """纵轴自动范围：上下留一点余量，保证最高/最低的那条线不会压在边框上。

    旧实现用“刻度最大值”兜底：刻度只到 6 而数据是 7.6 时，7.6 就落在绘图区顶边，
    线与边框重合——看上去像“少了一条线”；反过来刻度恰好等于最大值时同理。
    现在上下各留 6% / 8% 的区间余量（不吸附到刻度，刻度由 `_draw_axes` 在区间内自适应），
    这样无论数据是 7.6 还是 3063，曲线距边框都稳定在图形高度的 5% 左右。
    """
    if ymax == ymin:
        ymax = ymin + (abs(ymin) * 0.1 or 1.0)
    span = ymax - ymin
    top = ymax + span * 0.06
    bottom = 0.0 if (ymin >= 0 and ymin < span * 0.5) else ymin - span * 0.08
    return bottom, top


def _tick_text(ts, tz, span):
    """时间刻度：按跨度自动选择精度，并统一到报告所用时区。

    旧实现固定用本机 ``time.localtime`` 并只画 ``HH:MM:SS``：
    ① 跨天的曲线每个刻度都长得一样，看不出是哪一天；
    ② 任务时区与本机不一致时，图与表会差几个小时。
    """
    try:
        moment = datetime.datetime.fromtimestamp(float(ts), tz) if tz else \
            datetime.datetime.fromtimestamp(float(ts))
    except (TypeError, ValueError, OSError):
        return ""
    if span >= 3 * 86400:
        return moment.strftime("%m-%d")
    if span >= 86400:
        return moment.strftime("%m-%d %H:%M")
    if span >= 3600:
        return moment.strftime("%H:%M")
    if span >= 600:
        return moment.strftime("%H:%M")
    return moment.strftime("%H:%M:%S")


def _draw_axes(canvas, box, x_lo, x_hi, y_lo, y_hi, tz=None, x_ticks=5, y_ticks=4,
               y_fmt="%g", labels=True):
    """在 box=(x0,y0,x1,y1) 内画网格、刻度与坐标轴，返回 (mx, my) 映射函数。"""
    x0, y0, x1, y1 = box

    def mx(x):
        return x0 + (x - x_lo) / float(x_hi - x_lo) * (x1 - x0)

    def my(y):
        return y1 - (y - y_lo) / float(y_hi - y_lo) * (y1 - y0)

    for tick in _nice_ticks(y_lo, y_hi, y_ticks):
        y = my(tick)
        if y < y0 - 1 or y > y1 + 1:
            continue
        canvas.hline(x0, x1, y, _COLORS["grid"])
        if labels and y0 - 1 <= y <= y1 + 1:
            # 刻度文字高 14px，贴边的刻度要收进来，否则会压到面板标题或坐标轴
            canvas.text_right(x0 - 10, min(max(y - 7, y0), y1 - 14),
                              y_fmt % tick, _COLORS["axis"], 2)
    if labels:
        for i in range(max(2, x_ticks)):
            x = x_lo + (x_hi - x_lo) * i / float(max(1, x_ticks - 1))
            px = mx(x)
            canvas.vline(px, y1, y1 + 6, _COLORS["axis"])
            text = _tick_text(x, tz, x_hi - x_lo)
            half = text_width(text, 2) / 2.0
            # 首末刻度贴着边框，文字要往里收，否则会被画布裁掉或压到相邻面板
            center = min(max(px, x0 + half), x1 - half) if x1 - x0 > 2 * half else px
            canvas.text_center(center, y1 + 14, text, _COLORS["axis"], 2)
    canvas.vline(x0, y0, y1, _COLORS["axis"])
    canvas.hline(x0, x1, y1, _COLORS["axis"])
    return mx, my


def line_chart(path, title, series, width=1200, height=480, x_label="TIME", y_label="",
               tz=None, x_range=None, y_range=None, subtitle=""):
    """折线图。

    series: [{"label": str, "points": [(x_ts, y)], "color": str|tuple, "dash": bool}]
    tz:      横轴时刻所用时区（None=本机时区），应与报告表格同一时间标准
    x_range: (起, 止)；给定后横轴严格按该区间画，数据不足处留空，
             便于把“图的起止时间”与表头标注的时刻对齐
    y_range: (下, 上)；给定后固定纵轴（如利用率固定 0~100）
    """
    m = {"left": 90, "right": 40, "top": 96 if subtitle else 70, "bottom": 70}
    canvas = Canvas(width, height)
    _frame(canvas, title, x_label, y_label, m, subtitle)
    plot_x0, plot_y0 = m["left"], m["top"]
    plot_x1, plot_y1 = width - m["right"], height - m["bottom"]

    all_points = [p for s in series for p in s.get("points", []) if p[1] is not None]
    if not all_points:
        canvas.text(plot_x0 + 20, (plot_y0 + plot_y1) // 2, "NO DATA", _COLORS["gray"], 3)
        canvas.save(path)
        return path

    xs = [p[0] for p in all_points]
    ys = [p[1] for p in all_points]
    xmin, xmax = (float(x_range[0]), float(x_range[1])) if x_range else (min(xs), max(xs))
    ymin, ymax = min(ys), max(ys)
    if y_range:
        y_lo, y_hi = float(y_range[0]), float(y_range[1])
    else:
        y_lo, y_hi = _auto_range(ymin, ymax, 5)
    if xmax <= xmin:
        xmax = xmin + 1

    mx, my = _draw_axes(canvas, (plot_x0, plot_y0, plot_x1, plot_y1),
                        xmin, xmax, y_lo, y_hi, tz=tz, x_ticks=6, y_ticks=5)

    for s in series:
        color = _color_of(s.get("color", "blue"))
        pts = [(mx(p[0]), my(p[1])) for p in s.get("points", [])
               if p[1] is not None and xmin - 1 <= p[0] <= xmax + 1]
        if not pts:
            continue
        if len(pts) == 1:
            canvas.fill_rect(pts[0][0] - 2, pts[0][1] - 2, pts[0][0] + 2, pts[0][1] + 2, color)
            continue
        dash = bool(s.get("dash"))
        for i in range(1, len(pts)):
            if dash and (i // 6) % 2 == 1:
                continue
            canvas.line(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1], color,
                        float(s.get("width", 2.0)))

    # 图例：标题（+ 副标题）占 18~64 行，图例固定排在它们下面，避免与副标题压字
    lx = plot_x0 + 8
    ly = 68 if subtitle else 42
    for s in series:
        color = _color_of(s.get("color", "blue"))
        canvas.fill_rect(lx, ly + 4, lx + 26, ly + 12, color)
        canvas.text(lx + 34, ly, str(s.get("label", "")).upper(), _COLORS["text"], 2)
        lx += 46 + text_width(str(s.get("label", "")), 2)

    canvas.save(path)
    return path


def panel_chart(path, title, panels, width=1400, row_height=340, x_range=None, tz=None,
                subtitle="", x_label="TIME", cols=2):
    """多面板折线图：一张图里按类别分格，每格一组曲线，横轴共用同一时间范围。

    panels: [{"title": str, "series": [{label, points, color, width, dash}],
              "y_range": (lo, hi) | None, "y_fmt": "%g"}]

    用于报告“分时段”章节：一个时段画一张，四类资源各占一格，
    横轴严格等于该时段的起止时刻（由 ``x_range`` 指定），避免“图上看不出是哪一段”。
    """
    panels = [p for p in (panels or []) if p.get("series")]
    cols = max(1, int(cols))
    rows = max(1, int(math.ceil(len(panels) / float(cols))))
    m = {"left": 84, "right": 52, "top": 100 if subtitle else 74, "bottom": 56}
    axis_h = 42                          # 每行下方的时间刻度区
    height = m["top"] + rows * (row_height + axis_h) + m["bottom"]
    canvas = Canvas(width, height)
    _frame(canvas, title, x_label, "", m, subtitle)

    gap = 54                             # 两列之间留够位置：右列纵轴刻度与左列末端时刻不挤在一起
    plot_left = m["left"]
    plot_right = width - m["right"]
    panel_w = (plot_right - plot_left - gap * (cols - 1)) / float(cols)

    all_pts = [p for panel in panels for s in panel["series"] for p in s.get("points", [])
               if p[1] is not None]
    if x_range:
        x_lo, x_hi = float(x_range[0]), float(x_range[1])
    elif all_pts:
        x_lo, x_hi = min(p[0] for p in all_pts), max(p[0] for p in all_pts)
    else:
        x_lo, x_hi = 0.0, 1.0
    if x_hi <= x_lo:
        x_hi = x_lo + 1

    for idx, panel in enumerate(panels):
        row, col = divmod(idx, cols)
        px0 = plot_left + col * (panel_w + gap)
        px1 = px0 + panel_w
        py0 = m["top"] + row * (row_height + axis_h)
        # 标题 + 图例（一行放不下就折到第二行）
        canvas.text(px0, py0, str(panel.get("title") or ""), _COLORS["navy"], 2)
        lx = px0 + 8 + text_width(str(panel.get("title") or ""), 2) + 16
        ly = py0
        for s in panel["series"]:
            text = str(s.get("label", "")).upper()[:10]
            # 色块 18px + 6px 间距 + 文字 + 8px 间距：按真实字宽算，中文标签也不会压到下一项
            box = 32 + text_width(text, 2)
            if lx + box > px1:
                lx = px0 + 8
                ly += 18
            canvas.fill_rect(lx, ly + 5, lx + 18, ly + 13, _color_of(s.get("color", "blue")))
            canvas.text(lx + 24, ly + 2, text, _COLORS["text"], 2)
            lx += box

        top = py0 + 22 + (18 if ly > py0 else 0)
        box = (px0, top, px1, py0 + row_height - 24)
        pts = [p for s in panel["series"] for p in s.get("points", []) if p[1] is not None]
        if not pts:
            canvas.text(px0 + 16, (box[1] + box[3]) // 2, "NO DATA", _COLORS["gray"], 2)
            canvas.text(px0, box[3] + 10, _tick_text(x_lo, tz, x_hi - x_lo), _COLORS["axis"], 2)
            canvas.text_right(px1, box[3] + 10, _tick_text(x_hi, tz, x_hi - x_lo),
                              _COLORS["axis"], 2)
            continue
        ys = [p[1] for p in pts]
        if panel.get("y_range"):
            y_lo, y_hi = float(panel["y_range"][0]), float(panel["y_range"][1])
        else:
            y_lo, y_hi = _auto_range(min(ys), max(ys), 4)
        mx, my = _draw_axes(canvas, box, x_lo, x_hi, y_lo, y_hi, tz=tz, x_ticks=4, y_ticks=4,
                            y_fmt=panel.get("y_fmt") or "%g")
        for s in panel["series"]:
            color = _color_of(s.get("color", "blue"))
            line = [(mx(p[0]), my(p[1])) for p in s.get("points", [])
                    if p[1] is not None and x_lo - 1 <= p[0] <= x_hi + 1]
            if not line:
                continue
            if len(line) == 1:
                canvas.fill_rect(line[0][0] - 2, line[0][1] - 2, line[0][0] + 2,
                                 line[0][1] + 2, color)
                continue
            dash = bool(s.get("dash"))
            for i in range(1, len(line)):
                if dash and (i // 8) % 2 == 1:
                    continue
                canvas.line(line[i - 1][0], line[i - 1][1], line[i][0], line[i][1],
                            color, float(s.get("width", 1.6)))

    canvas.save(path)
    return path


def bar_chart(path, title, categories, series, width=1200, height=480, y_label=""):
    """柱状图（支持多序列分组）。

    categories: ["A","B","C"]
    series: [{"label": str, "values": [float,...], "color": str|tuple}]
    """
    m = {"left": 90, "right": 40, "top": 70, "bottom": 90}
    canvas = Canvas(width, height)
    _frame(canvas, title, "", y_label, m)
    plot_x0, plot_y0 = m["left"], m["top"]
    plot_x1, plot_y1 = width - m["right"], height - m["bottom"]

    values = [v for s in series for v in s.get("values", []) if v is not None]
    if not values or not categories:
        canvas.text(plot_x0 + 20, (plot_y0 + plot_y1) // 2, "NO DATA", _COLORS["gray"], 3)
        canvas.save(path)
        return path

    ymax = max(values) * 1.12
    ymin = min(0.0, min(values) * 1.1)
    y_ticks = _nice_ticks(ymin, ymax, 5)
    y_lo, y_hi = min(y_ticks[0], ymin), max(y_ticks[-1], ymax)

    def my(y):
        return plot_y1 - (y - y_lo) / float(y_hi - y_lo) * (plot_y1 - plot_y0)

    for tick in y_ticks:
        y = my(tick)
        canvas.hline(plot_x0, plot_x1, y, _COLORS["grid"])
        canvas.text_right(plot_x0 - 12, y - 7, ("%g" % tick), _COLORS["axis"], 2)
    canvas.vline(plot_x0, plot_y0, plot_y1, _COLORS["axis"])
    canvas.hline(plot_x0, plot_x1, plot_y1, _COLORS["axis"])

    n = len(categories)
    group_w = (plot_x1 - plot_x0) / float(n)
    bar_w = max(4, min(56, group_w * 0.7 / max(1, len(series))))
    for i, cat in enumerate(categories):
        cx = plot_x0 + group_w * (i + 0.5)
        total_w = bar_w * len(series)
        for si, s in enumerate(series):
            value = s.get("values", [None] * n)[i] if i < len(s.get("values", [])) else None
            if value is None:
                continue
            color = s.get("color", "blue")
            color = _COLORS.get(color, color) if isinstance(color, str) else color
            x0 = cx - total_w / 2.0 + si * bar_w
            y_top = my(value)
            canvas.fill_rect(x0, y_top, x0 + bar_w - 2, plot_y1, color)
            canvas.text_center(x0 + bar_w / 2.0, y_top - 20, "%.4g" % value, _COLORS["text"], 2)
        label = str(cat)
        canvas.text_center(cx, plot_y1 + 14, label[:18], _COLORS["axis"], 2)

    lx = plot_x0 + 8
    ly = m["top"] - 34
    for s in series:
        color = s.get("color", "blue")
        color = _COLORS.get(color, color) if isinstance(color, str) else color
        canvas.fill_rect(lx, ly + 4, lx + 26, ly + 12, color)
        canvas.text(lx + 34, ly, str(s.get("label", "")).upper(), _COLORS["text"], 2)
        lx += 46 + text_width(str(s.get("label", "")), 2)

    canvas.save(path)
    return path


def scatter_chart(path, title, points, width=1200, height=480,
                  x_label="", y_label="", fit=None,
                  point_color=(31, 108, 200), fit_color=(230, 140, 40)):
    """散点图（可选拟合直线），用于“主频 × 业务耗时”的关联性展示。

    points: [(x, y)]；fit: (斜率 k, 截距 b)，表示 y = k * x + b。
    坐标轴刻度用数值标注（不是时间），因此与 line_chart 分开实现。
    """
    m = {"left": 90, "right": 40, "top": 70, "bottom": 70}
    canvas = Canvas(width, height)
    _frame(canvas, title, x_label, y_label, m)
    plot_x0, plot_y0 = m["left"], m["top"]
    plot_x1, plot_y1 = width - m["right"], height - m["bottom"]

    pts = [(float(x), float(y)) for x, y in points if x is not None and y is not None]
    if not pts:
        canvas.text(plot_x0 + 20, (plot_y0 + plot_y1) // 2, "NO DATA", _COLORS["gray"], 3)
        canvas.save(path)
        return path

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    if xmax == xmin:
        xmax = xmin + 1.0
    if ymax == ymin:
        ymax = ymin + (abs(ymin) * 0.1 or 1.0)
    pad_x = (xmax - xmin) * 0.04
    pad_y = (ymax - ymin) * 0.08
    x_lo, x_hi = xmin - pad_x, xmax + pad_x
    y_lo, y_hi = max(0.0, ymin - pad_y), ymax + pad_y

    def mx(x):
        return plot_x0 + (x - x_lo) / float(x_hi - x_lo) * (plot_x1 - plot_x0)

    def my(y):
        return plot_y1 - (y - y_lo) / float(y_hi - y_lo) * (plot_y1 - plot_y0)

    for tick in _nice_ticks(y_lo, y_hi, 5):
        y = my(tick)
        canvas.hline(plot_x0, plot_x1, y, _COLORS["grid"])
        canvas.text_right(plot_x0 - 12, y - 7, ("%g" % tick), _COLORS["axis"], 2)
    for tick in _nice_ticks(x_lo, x_hi, 6):
        x = mx(tick)
        canvas.vline(x, plot_y0, plot_y1, _COLORS["grid"])
        canvas.text_center(x, plot_y1 + 14, ("%g" % tick), _COLORS["axis"], 2)
    canvas.vline(plot_x0, plot_y0, plot_y1, _COLORS["axis"])
    canvas.hline(plot_x0, plot_x1, plot_y1, _COLORS["axis"])

    for x, y in pts:
        cx, cy = int(round(mx(x))), int(round(my(y)))
        canvas.fill_rect(cx - 2, cy - 2, cx + 2, cy + 2, point_color)

    if fit:
        k, b = float(fit[0]), float(fit[1])
        y1 = k * x_lo + b
        y2 = k * x_hi + b
        canvas.line(mx(x_lo), my(y1), mx(x_hi), my(y2), fit_color, 2.0)

    lx = plot_x0 + 8
    ly = m["top"] - 34
    canvas.fill_rect(lx, ly + 4, lx + 26, ly + 12, point_color)
    canvas.text(lx + 34, ly, "SAMPLE %d" % len(pts), _COLORS["text"], 2)
    if fit:
        lx += 46 + text_width("SAMPLE %d" % len(pts), 2)
        canvas.fill_rect(lx, ly + 4, lx + 26, ly + 12, fit_color)
        canvas.text(lx + 34, ly, "FIT", _COLORS["text"], 2)

    canvas.save(path)
    return path
