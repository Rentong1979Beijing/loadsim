"""极简 YAML 子集解析器（零第三方依赖）。

覆盖场景配置所需的语法子集：
- 缩进嵌套的映射与序列
- ``- key: value`` 形式的对象数组
- 行内列表 ``[a, b, c]``、行内对象 ``{a: 1}``
- 单/双引号字符串、整数、浮点、布尔、null、注释、文档分隔符

若环境中已安装 PyYAML，则优先使用 PyYAML（loader 中做判断），本模块作为离线兜底。
"""

__all__ = ["loads", "load", "YamlError"]


class YamlError(ValueError):
    pass


_TRUE = {"true", "yes", "on", "y"}
_FALSE = {"false", "no", "off", "n"}
_NULL = {"null", "~", ""}


def _strip_comment(line):
    out = []
    quote = None
    for i, ch in enumerate(line):
        if quote:
            out.append(ch)
            if ch == quote and (i == 0 or line[i - 1] != "\\"):
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            continue
        if ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _split_kv(text):
    """在首个未被引号包裹的 ':' 处切分 key / value。"""
    quote = None
    depth = 0
    for i, ch in enumerate(text):
        if quote:
            if ch == quote and text[i - 1] != "\\":
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0:
            key = text[:i].strip()
            if not key:
                return None
            return key, text[i + 1:].strip()
    return None


def _unquote(text):
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        body = text[1:-1]
        if text[0] == '"':
            body = (
                body.replace('\\"', '"')
                .replace("\\n", "\n")
                .replace("\\t", "\t")
                .replace("\\\\", "\\")
            )
        else:
            body = body.replace("''", "'")
        return body
    return text


def _parse_scalar(text):
    raw = text.strip()
    if not raw:
        return None
    if raw[0] == "[" and raw[-1] == "]":
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(p) for p in _split_flow(inner)]
    if raw[0] == "{" and raw[-1] == "}":
        inner = raw[1:-1].strip()
        out = {}
        if not inner:
            return out
        for part in _split_flow(inner):
            kv = _split_kv(part)
            if not kv:
                raise YamlError("行内对象语法错误: %r" % part)
            out[_unquote(kv[0].strip())] = _parse_scalar(kv[1])
        return out
    if raw[0] in ("'", '"'):
        return _unquote(raw)
    low = raw.lower()
    if low in _NULL:
        return None
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    try:
        if raw.startswith("0x") or raw.startswith("0X"):
            return int(raw, 16)
        if "." in raw or "e" in low:
            return float(raw)
        return int(raw)
    except ValueError:
        return raw


def _split_flow(text):
    parts, buf, quote, depth = [], [], None, 0
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _tokenize(text):
    lines = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise YamlError("第 %d 行使用了 Tab 缩进，YAML 仅允许空格" % lineno)
        line = _strip_comment(raw)
        if not line.strip():
            continue
        stripped = line.strip()
        if stripped in ("---", "..."):
            continue
        indent = len(line) - len(line.lstrip(" "))
        lines.append([indent, stripped, lineno])
    return lines


def _parse_block(lines, i, indent):
    if i >= len(lines):
        return None, i
    if lines[i][1].startswith("- "):
        return _parse_list(lines, i, indent)
    if lines[i][1] == "-":
        return _parse_list(lines, i, indent)
    return _parse_map(lines, i, indent)


def _parse_map(lines, i, indent):
    out = {}
    while i < len(lines):
        cur_indent, content, lineno = lines[i]
        if cur_indent < indent:
            break
        if cur_indent > indent:
            raise YamlError("第 %d 行缩进不一致" % lineno)
        if content.startswith("- "):
            break
        kv = _split_kv(content)
        if kv is None:
            raise YamlError("第 %d 行缺少 ':'，无法解析为映射: %r" % (lineno, content))
        key, value = kv
        key = _unquote(key.strip())
        i += 1
        if value == "":
            if i < len(lines) and lines[i][0] > cur_indent:
                node, i = _parse_block(lines, i, lines[i][0])
                out[key] = node
            elif i < len(lines) and lines[i][0] == cur_indent and lines[i][1].startswith("-"):
                node, i = _parse_list(lines, i, cur_indent)
                out[key] = node
            else:
                out[key] = None
        else:
            out[key] = _parse_scalar(value)
    return out, i


def _parse_list(lines, i, indent):
    out = []
    while i < len(lines):
        cur_indent, content, lineno = lines[i]
        if cur_indent != indent or not content.startswith("-"):
            break
        rest = content[1:].strip()
        if not rest:
            i += 1
            if i < len(lines) and lines[i][0] > cur_indent:
                node, i = _parse_block(lines, i, lines[i][0])
                out.append(node)
            else:
                out.append(None)
            continue
        kv = _split_kv(rest)
        if kv and not (rest[0] in "[{"):
            # 行内映射起点：把后续更深缩进行一并纳入同一映射块
            synthetic = [[cur_indent + 2, rest, lineno]]
            i += 1
            while i < len(lines) and lines[i][0] > cur_indent:
                synthetic.append(lines[i])
                i += 1
            node, _ = _parse_map(synthetic, 0, cur_indent + 2)
            out.append(node)
        else:
            out.append(_parse_scalar(rest))
            i += 1
    return out, i


def loads(text):
    lines = _tokenize(text)
    if not lines:
        return None
    node, idx = _parse_block(lines, 0, lines[0][0])
    if idx < len(lines):
        raise YamlError("第 %d 行无法解析（缩进层级冲突）" % lines[idx][2])
    return node


def load(path):
    with open(path, "r", encoding="utf-8") as fh:
        return loads(fh.read())
