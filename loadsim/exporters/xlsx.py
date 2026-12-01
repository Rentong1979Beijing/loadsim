"""纯标准库 XLSX 写入器（Office Open XML）。

支持多工作表、表头样式、冻结首行、自动筛选、列宽与流式行写入，
可将 100 万行业务单元分批导出而不占用大量内存（NFR-04）。
"""

import datetime
import os
import re
import zipfile

from xml.sax.saxutils import escape

_INVALID_XML = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]"
)

_CONTENT_TYPES_HEAD = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    '<Override PartName="/docProps/core.xml" '
    'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    '<Override PartName="/docProps/app.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
)

_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="3">'
    '<font><sz val="10.5"/><name val="Microsoft YaHei"/><family val="2"/></font>'
    '<font><b/><sz val="10.5"/><color rgb="FFFFFFFF"/><name val="Microsoft YaHei"/><family val="2"/></font>'
    '<font><b/><sz val="11"/><color rgb="FF163A6E"/><name val="Microsoft YaHei"/><family val="2"/></font>'
    '</fonts>'
    '<fills count="3">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FF1F6CC8"/><bgColor indexed="64"/></patternFill></fill>'
    '</fills>'
    '<borders count="2">'
    '<border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border><left style="thin"><color rgb="FFD0D7E2"/></left>'
    '<right style="thin"><color rgb="FFD0D7E2"/></right>'
    '<top style="thin"><color rgb="FFD0D7E2"/></top>'
    '<bottom style="thin"><color rgb="FFD0D7E2"/></bottom><diagonal/></border>'
    '</borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="3">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
    '<alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">'
    '<alignment vertical="center" wrapText="0"/></xf>'
    '</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)


def col_letter(index):
    """0 -> A, 26 -> AA"""
    letters = ""
    n = int(index)
    while True:
        n, rem = divmod(n, 26)
        letters = chr(65 + rem) + letters
        if n == 0:
            return letters
        n -= 1


def _clean(text):
    return _INVALID_XML.sub("", str(text))


def _cell_value(value):
    """返回 (type, xml_inner)。"""
    if value is None:
        return None, None
    if isinstance(value, bool):
        return "n", "1" if value else "0"
    if isinstance(value, (int, float)):
        if isinstance(value, float):
            if value != value or value in (float("inf"), float("-inf")):
                return "inlineStr", '<is><t>-</t></is>'
            return "n", ("%.6f" % value).rstrip("0").rstrip(".") or "0"
        return "n", str(value)
    if isinstance(value, datetime.datetime):
        return "inlineStr", '<is><t>%s</t></is>' % value.strftime("%Y-%m-%d %H:%M:%S")
    text = _clean(value)
    if text == "":
        return None, None
    space = ' xml:space="preserve"' if text != text.strip() else ""
    return "inlineStr", "<is><t%s>%s</t></is>" % (space, escape(text))


class Sheet(object):
    def __init__(self, zipf, index, name, header, widths=None, freeze=True, autofilter=True):
        self.zf = zipf
        self.name = name
        self.header = list(header)
        self.widths = widths
        self.freeze = freeze
        self.autofilter = autofilter
        self.path = "xl/worksheets/sheet%d.xml" % index
        self._fh = self.zf.open(self.path, "w")
        self._rows = 0
        self._write_prolog()

    def _write(self, text):
        self._fh.write(text.encode("utf-8"))

    def _write_prolog(self):
        self._write(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        )
        if self.freeze:
            self._write('<sheetViews><sheetView workbookViewId="0">'
                        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                        '</sheetView></sheetViews>')
        else:
            self._write('<sheetViews><sheetView workbookViewId="0"/></sheetViews>')
        self._write('<sheetFormatPr defaultRowHeight="15"/>')
        widths = self.widths or self._auto_widths()
        if widths:
            self._write("<cols>")
            for idx, width in enumerate(widths, 1):
                self._write('<col min="%d" max="%d" width="%.1f" customWidth="1"/>'
                            % (idx, idx, max(8.0, min(60.0, float(width)))))
            self._write("</cols>")
        self._write("<sheetData>")
        self._write_row(self.header, header_style=True)

    def _auto_widths(self):
        widths = []
        for idx, title in enumerate(self.header):
            widths.append(max(10.0, min(40.0, len(str(title)) * 2.2 + 4)))
        return widths

    def _write_row(self, values, header_style=False, row_index=None):
        self._rows += 1
        r = row_index or self._rows
        parts = ['<row r="%d"%s>' % (r, ' ht="20" customHeight="1"' if header_style else "")]
        for ci, value in enumerate(values):
            ref = "%s%d" % (col_letter(ci), r)
            ctype, inner = _cell_value(value)
            if ctype is None:
                continue
            style = ' s="1"' if header_style else ""
            parts.append('<c r="%s"%s t="%s">%s</c>' % (ref, style, ctype, inner))
        parts.append("</row>")
        self._write("".join(parts))

    def add_rows(self, rows):
        for row in rows:
            self._write_row(list(row))

    def close(self):
        self._write("</sheetData>")
        if self.autofilter and self._rows > 1:
            last_col = col_letter(max(0, len(self.header) - 1))
            self._write('<autoFilter ref="A1:%s%d"/>' % (last_col, self._rows))
        self._write('<pageMargins left="0.4" right="0.4" top="0.5" bottom="0.5" header="0.3" footer="0.3"/>')
        self._write("</worksheet>")
        self._fh.close()


class Workbook(object):
    def __init__(self, path):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self.zf = zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True)
        self.sheet_names = []
        self.sheet_count = 0
        self._closed = False

    def add_sheet(self, name, header, rows, widths=None, freeze=True, autofilter=True):
        safe = str(name)[:31]
        for ch in "[]:*?/\\":
            safe = safe.replace(ch, "_")
        if not safe:
            safe = "Sheet%d" % (self.sheet_count + 1)
        sheet = Sheet(self.zf, self.sheet_count + 1, safe, header, widths=widths,
                      freeze=freeze, autofilter=autofilter)
        sheet.add_rows(rows)
        sheet.close()
        self.sheet_names.append(safe)
        self.sheet_count += 1
        return sheet

    def add_raw_sheet(self, name, header, rows_iter_factory, widths=None, freeze=True, autofilter=True):
        """由工厂函数返回可迭代对象，便于超大数据集流式写入。"""
        safe = str(name)[:31]
        for ch in "[]:*?/\\":
            safe = safe.replace(ch, "_")
        sheet = Sheet(self.zf, self.sheet_count + 1, safe, header, widths=widths,
                      freeze=freeze, autofilter=autofilter)
        sheet.add_rows(rows_iter_factory())
        sheet.close()
        self.sheet_names.append(safe)
        self.sheet_count += 1
        return sheet

    def close(self):
        if self._closed:
            return self.path
        self._closed = True
        n = self.sheet_count
        content_types = [_CONTENT_TYPES_HEAD]
        for i in range(1, n + 1):
            content_types.append(
                '<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="application/'
                'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' % i)
        content_types.append("</Types>")
        self.zf.writestr("[Content_Types].xml", "".join(content_types))

        self.zf.writestr("_rels/.rels",
                         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                         '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                         '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
                         '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
                         '</Relationships>')

        sheets_xml = []
        rels = []
        for i, name in enumerate(self.sheet_names, 1):
            sheets_xml.append('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (escape(name), i, i))
            rels.append('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%d.xml"/>' % (i, i))
        rels.append('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' % (n + 1))

        self.zf.writestr("xl/workbook.xml",
                         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                         '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                         'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                         '<sheets>%s</sheets></workbook>' % "".join(sheets_xml))
        self.zf.writestr("xl/_rels/workbook.xml.rels",
                         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                         '%s</Relationships>' % "".join(rels))
        self.zf.writestr("xl/styles.xml", _STYLES_XML)

        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.zf.writestr("docProps/core.xml",
                         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                         '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                         'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                         'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                         '<dc:title>loadsim export</dc:title><dc:creator>loadsim</dc:creator>'
                         '<cp:lastModifiedBy>loadsim</cp:lastModifiedBy>'
                         '<dcterms:created xsi:type="dcterms:W3CDTF">%s</dcterms:created>'
                         '<dcterms:modified xsi:type="dcterms:W3CDTF">%s</dcterms:modified>'
                         '</cp:coreProperties>' % (now, now))
        self.zf.writestr("docProps/app.xml",
                         '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                         '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
                         'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
                         '<Application>loadsim</Application><Company>loadsim</Company></Properties>')
        self.zf.close()
        return self.path
