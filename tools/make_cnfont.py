"""生成报告图内中文点阵字库（开发期工具，不进运行期）。

用法：``python tools/make_cnfont.py``

做法：用系统字体（宋体 SimSun，回退黑体/微软雅黑）把每个汉字渲染成 16×16
黑白点阵，按“墨迹外框底边对齐到第 15 行、水平居中”归一化，再写成 16 行
十六进制串存进 ``loadsim/cnfont_data.py``。

为什么不在运行期读字体：现场是离线鲲鹏 / 飞腾服务器，既没有 matplotlib
也没有中文字体；报告图里的中文只能靠自带的点阵数据。字符集由本工具自动收集
（见 ``collect_chars``），改了报告里的中文措辞后重跑一次即可。

运行期只依赖生成出来的 ``cnfont_data.GLYPHS``，本文件与 Pillow 都不需要装机。
"""

import os
import re
import sys

CELL = 16          # 点阵边长（像素）
CROP = 20          # 渲染画布边长（留出边距）
THRESHOLD = 110    # 二值化阈值（0~255 灰度）

#: 报告图里会出现的固定短语。字符集从这里 + 源码扫描结果取并集，
#: 这样改了措辞也不用回来维护字符表。
PHRASES = [
    "第段业务单元与系统指标实时曲线全区间资源利用率运行主频各核",
    "平均最高最低模拟负载其他程序全部读取写入接收发送数值单位",
    "时刻统计区间起止共项占比说明表图例无数据采集软件自身开销",
    "内存磁盘网络速率个秒毫秒兆字节点次连续片段目标实际",
    "每秒入库行数采样写入耗时线程句柄数据库体积增长幅度",
    "测试任务报告生成版本场景配置哈希主机标识运行状态时长",
    "处理存储操作系统内核型号架构核数主频范围标称降频满频",
    "占比分位中位数峰值谷值抖动波动偏差稳定达标未达标",
    "业务单元平均完成耗时与关联性分析散点拟合相关系数每变化",
    "内存上限下限阈值区间边界余量耗时分布直方图趋势",
    "东南西北年月日期时分秒周星期上下左右前后首尾中间",
]

#: 兜底：源码里出现的中文（服务端拼装报告标题 / 图注时可能用到）
SCAN_FILES = ("loadsim/exporters/service.py", "loadsim/analysis.py", "loadsim/charts.py")


def collect_chars(root):
    chars = set()
    for text in PHRASES:
        chars.update(text)
    for rel in SCAN_FILES:
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as fh:
            src = fh.read()
        # 只取字符串字面量与注释里的汉字：粗暴地全扫也行，代价是数据稍大
        chars.update(re.findall(r"[\u4e00-\u9fff]", src))
        # 全角标点（（）、，。％等）也按汉字宽度排版，一并生成点阵
        chars.update(re.findall(r"[\u3000-\u303f\uff00-\uffef]", src))
    chars.discard("　")
    return sorted(chars)


def _render(ch, font):
    from PIL import Image, ImageDraw

    image = Image.new("L", (CROP, CROP), 0)
    ImageDraw.Draw(image).text((2, 1), ch, fill=255, font=font)
    pixels = image.load()
    rows = []
    for y in range(CROP):
        mask = 0
        for x in range(CROP):
            if pixels[x, y] >= THRESHOLD:
                mask |= 1 << (CROP - 1 - x)
        rows.append((mask, y))
    return image, rows


def _bitmap(ch, font):
    """返回 16 个 16 位整数（第 0 行在上）。"""
    image, _rows = _render(ch, font)
    pixels = image.load()
    ink = [(x, y) for y in range(CROP) for x in range(CROP) if pixels[x, y] >= THRESHOLD]
    if not ink:
        return None
    xs = [p[0] for p in ink]
    ys = [p[1] for p in ink]
    x0, x1, y1 = min(xs), max(xs), max(ys)
    width = x1 - x0 + 1
    height = y1 - min(ys) + 1
    if width > CELL:
        x0 = min(x0, CROP - CELL)
        width = CELL
    if height > CELL:
        y1 = CELL - 1
        height = CELL
    # 水平：在单元格内居中；垂直：墨迹底边对齐最后一行（汉字基本都占满字身）
    dx = max(0, (CELL - width) // 2) - x0
    dy = (CELL - 1) - y1
    grid = [[0] * CELL for _ in range(CELL)]
    for (x, y) in ink:
        gx, gy = x + dx, y + dy
        if 0 <= gx < CELL and 0 <= gy < CELL:
            grid[gy][gx] = 1
    out = []
    for row in grid:
        mask = 0
        for bit in row:
            mask = (mask << 1) | bit
        out.append(mask)
    return out


def _ascii_art(bitmap):
    lines = []
    for mask in bitmap:
        lines.append("".join("#" if (mask >> (CELL - 1 - x)) & 1 else "." for x in range(CELL)))
    return "\n".join(lines)


def main(argv=None):
    argv = list(argv or sys.argv[1:])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    from PIL import ImageFont

    font = None
    for candidate in ("C:/Windows/Fonts/simsun.ttc", "C:/Windows/Fonts/simhei.ttf",
                      "C:/Windows/Fonts/msyh.ttc",
                      "/usr/share/fonts/truetype/arphic/uming.ttc",
                      "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        if os.path.exists(candidate):
            font = ImageFont.truetype(candidate, CELL)
            print("使用字体：%s" % candidate)
            break
    if font is None:
        raise SystemExit("未找到可用的中文字体，无法生成点阵")

    chars = collect_chars(root)
    glyphs = {}
    missing = []
    for ch in chars:
        bitmap = _bitmap(ch, font)
        if not bitmap:
            missing.append(ch)
            continue
        glyphs[ch] = "".join("%04x" % m for m in bitmap)

    if argv and argv[0] == "--preview":
        for ch in argv[1:] or chars[:5]:
            print("== %s ==" % ch)
            print(_ascii_art([int(glyphs[ch][i:i + 4], 16) for i in range(0, 64, 4)]))

    out = os.path.join(root, "loadsim", "cnfont_data.py")
    lines = [
        '"""报告图内中文点阵字库（自动生成，勿手改）。',
        "",
        "由 ``tools/make_cnfont.py`` 用 16×16 点阵字体生成：每个字 16 行、每行 4 位十六进制，",
        "最高位为最左像素。运行期只查表，不读字体文件，也不依赖 Pillow。",
        "字符数：%d；缺字：%s" % (len(glyphs), "".join(missing) or "无"),
        '"""',
        "",
        "CELL = %d" % CELL,
        "",
        "GLYPHS = {",
    ]
    for ch in sorted(glyphs):
        lines.append('    "%s": "%s",' % (ch, glyphs[ch]))
    lines.append("}")
    lines.append("")
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines))
    print("已写入 %s：%d 字，%d 字节" % (out, len(glyphs), os.path.getsize(out)))
    if missing:
        print("缺字：%s" % "".join(missing))


if __name__ == "__main__":
    main()
