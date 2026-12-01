"""报告模版配置（1.10.0，M-4）。

报告不再写死在导出代码里：章节启停、单位时间、封面字段（单位名称、报告编号、
Logo、编制 / 审核 / 批准）与自定义文本块都可以改配置，不用改代码。

存放位置：``<data_dir>/report_template.json``。之所以用文件而不是建表：
* 一台机器只有一份“本单位的报告模版”，没有按用户 / 按任务存的必要；
* 升级不需要迁移库结构，回滚时删文件即可回到默认；
* 与 ``auth.json`` 同一目录、同一 0600 权限，运维备份数据目录就一起备份了。

导出时仍以请求里的 ``options.template`` 为最高优先级（前端表单现改现用），
未提交的字段回落到本文件，再回落到默认值。
"""

import json
import os

from .errors import ErrorCode, LoadsimError

#: 与 ExportService.REPORT_SECTIONS 保持一致的章节 key（顺序即报告顺序）
SECTION_KEYS = ("hardware", "config", "periods", "freq_stats", "freq_corr",
                "curves_live", "curves_res", "overhead")

#: 自定义文本块可以插入的位置：封面之后、某章之后、全文末尾
BLOCK_POSITIONS = ("cover", "end") + SECTION_KEYS

PERIOD_KEYS = ("1h", "12h", "24h", "1w")

LIMITS = {
    "org": 60, "doc_no": 40, "logo": 260, "prepared_by": 20,
    "reviewed_by": 20, "approved_by": 20, "blocks": 8, "block_title": 40,
    "block_body": 3000,
}


def defaults():
    return {
        "sections": list(SECTION_KEYS),
        "period": "1h",
        "freq": {"per_core": False, "normalized": False},
        "cover": {"org": "", "doc_no": "", "logo": "", "prepared_by": "",
                  "reviewed_by": "", "approved_by": ""},
        "blocks": [],
    }


def _text(value, limit, field, issues):
    text = str(value or "").strip()
    if len(text) > limit:
        issues.append("%s 超过 %d 个字符" % (field, limit))
        text = text[:limit]
    return text


def validate(raw):
    """归一化并校验模版配置，返回 (clean, issues)。"""
    issues = []
    clean = defaults()
    if raw is None:
        return clean, issues
    if not isinstance(raw, dict):
        return clean, ["模版配置应为对象"]

    sections = raw.get("sections")
    if sections is None:
        pass
    elif not isinstance(sections, list):
        issues.append("sections 应为数组")
    else:
        picked = [str(x) for x in sections if str(x) in SECTION_KEYS]
        # 全部取消勾选没有意义：明确拒绝，避免生成一份只有封面的空报告
        clean["sections"] = picked or list(SECTION_KEYS)
        if not picked:
            issues.append("至少需保留一个章节，已按全部章节处理")

    period = str(raw.get("period") or clean["period"]).lower()
    if period not in PERIOD_KEYS:
        issues.append("period 取值应为 %s" % "/".join(PERIOD_KEYS))
        period = clean["period"]
    clean["period"] = period

    freq = raw.get("freq")
    if isinstance(freq, dict):
        clean["freq"] = {"per_core": bool(freq.get("per_core")),
                         "normalized": bool(freq.get("normalized"))}

    cover = raw.get("cover")
    if isinstance(cover, dict):
        for key in ("org", "doc_no", "logo", "prepared_by", "reviewed_by", "approved_by"):
            clean["cover"][key] = _text(cover.get(key), LIMITS[key], "cover." + key, issues)
    elif cover is not None:
        issues.append("cover 应为对象")

    blocks = raw.get("blocks")
    if isinstance(blocks, list):
        items = []
        if len(blocks) > LIMITS["blocks"]:
            issues.append("自定义文本块最多 %d 条，超出部分已忽略" % LIMITS["blocks"])
        for idx, item in enumerate(blocks[:LIMITS["blocks"]]):
            if not isinstance(item, dict):
                issues.append("blocks[%d] 应为对象" % idx)
                continue
            after = str(item.get("after") or "end")
            if after not in BLOCK_POSITIONS:
                issues.append("blocks[%d].after 取值不合法：%s" % (idx, after))
                after = "end"
            title = _text(item.get("title"), LIMITS["block_title"], "blocks[%d].title" % idx, issues)
            body = _text(item.get("body"), LIMITS["block_body"], "blocks[%d].body" % idx, issues)
            if not title and not body:
                continue
            items.append({"after": after, "title": title, "body": body})
        clean["blocks"] = items
    elif blocks is not None:
        issues.append("blocks 应为数组")
    return clean, issues


def load(path):
    """读模版文件；不存在或损坏时返回默认值（不阻塞出报告）。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return defaults()
    clean, _issues = validate(data)
    return clean


def save(path, data):
    clean, issues = validate(data)
    if issues:
        raise LoadsimError(ErrorCode.BAD_REQUEST, "；".join(issues), detail={"issues": issues})
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return clean


def merge(saved, requested):
    """合并“已保存模版”与“本次请求里提交的字段”：请求优先，缺省回落保存值。"""
    base = defaults()
    base.update(saved or {})
    if not isinstance(requested, dict):
        return base
    out = dict(base)
    if isinstance(requested.get("sections"), list):
        picked = [str(x) for x in requested["sections"] if str(x) in SECTION_KEYS]
        if picked:
            out["sections"] = picked
    period = str(requested.get("period") or "").lower()
    if period in PERIOD_KEYS:
        out["period"] = period
    if isinstance(requested.get("freq"), dict):
        out["freq"] = {"per_core": bool(requested["freq"].get("per_core")),
                       "normalized": bool(requested["freq"].get("normalized"))}
    for key in ("start", "end"):
        if requested.get(key):
            out[key] = requested[key]
    if isinstance(requested.get("cover"), dict):
        out["cover"] = dict(out.get("cover") or {}, **requested["cover"])
    if isinstance(requested.get("blocks"), list):
        out["blocks"] = requested["blocks"]
    return out
