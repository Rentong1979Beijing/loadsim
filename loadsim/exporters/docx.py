"""纯标准库 DOCX 写入器（WordprocessingML）。

生成无需宏、无需插件的 .docx：封面标题、多级标题、正文、表格、PNG 图表、
页脚页码，可直接由 Microsoft Word / WPS / LibreOffice 打开。
"""

import datetime
import os
import re
import struct
import zipfile

from xml.sax.saxutils import escape

_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]")
_EMU_PER_INCH = 914400
_EMU_PER_TWIP = 635
_TOTAL_TWIPS = 9000

_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"'
)

_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:styles %s>'
    '<w:docDefaults><w:rPrDefault><w:rPr>'
    '<w:rFonts w:ascii="Microsoft YaHei" w:hAnsi="Microsoft YaHei" w:eastAsia="Microsoft YaHei" w:cs="Microsoft YaHei"/>'
    '<w:sz w:val="21"/><w:szCs w:val="21"/><w:color w:val="222222"/>'
    '</w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:line="300" w:lineRule="auto" w:after="80"/></w:pPr></w:pPrDefault>'
    '</w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/>'
    '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:jc w:val="center"/><w:spacing w:before="240" w:after="240"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="44"/><w:szCs w:val="44"/><w:color w:val="163A6E"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Subtitle"><w:name w:val="Subtitle"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="center"/><w:spacing w:after="240"/></w:pPr>'
    '<w:rPr><w:sz w:val="24"/><w:color w:val="5A6472"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
    '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:outlineLvl w:val="0"/>'
    '<w:spacing w:before="320" w:after="140"/><w:pBdr><w:bottom w:val="single" w:sz="8" w:space="4" w:color="1F6CC8"/></w:pBdr></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="30"/><w:szCs w:val="30"/><w:color w:val="163A6E"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/>'
    '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:outlineLvl w:val="1"/><w:spacing w:before="240" w:after="100"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="26"/><w:szCs w:val="26"/><w:color w:val="1F6CC8"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/><w:basedOn w:val="Normal"/>'
    '<w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:outlineLvl w:val="2"/><w:spacing w:before="180" w:after="80"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="22"/><w:color w:val="2A3A4E"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:jc w:val="center"/><w:spacing w:before="60" w:after="200"/></w:pPr>'
    '<w:rPr><w:sz w:val="18"/><w:color w:val="6B7480"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Code"><w:name w:val="Code"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:shd w:val="clear" w:color="auto" w:fill="F4F7FB"/>'
    '<w:pBdr><w:left w:val="single" w:sz="18" w:space="8" w:color="9DC3E6"/></w:pBdr>'
    '<w:spacing w:line="240" w:lineRule="auto" w:after="0"/><w:ind w:left="240" w:right="120"/></w:pPr>'
    '<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="Microsoft YaHei"/><w:sz w:val="17"/><w:color w:val="243B53"/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Bullet"><w:name w:val="Bullet"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:ind w:left="420" w:hanging="240"/><w:spacing w:after="60"/></w:pPr></w:style>'
    '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/>'
    '<w:tblPr><w:tblBorders>'
    '<w:top w:val="single" w:sz="4" w:space="0" w:color="C9D2DE"/>'
    '<w:left w:val="single" w:sz="4" w:space="0" w:color="C9D2DE"/>'
    '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="C9D2DE"/>'
    '<w:right w:val="single" w:sz="4" w:space="0" w:color="C9D2DE"/>'
    '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="C9D2DE"/>'
    '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="C9D2DE"/>'
    '</w:tblBorders><w:tblCellMar><w:top w:w="40" w:type="dxa"/><w:left w:w="90" w:type="dxa"/>'
    '<w:bottom w:w="40" w:type="dxa"/><w:right w:w="90" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>'
    '</w:styles>'
) % _NS


def _clean(text):
    return _INVALID_XML.sub("", str(text if text is not None else ""))


def _png_size(path):
    with open(path, "rb") as fh:
        head = fh.read(24)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return 1200, 480
    w, h = struct.unpack(">II", head[16:24])
    return w, h


class Doc(object):
    def __init__(self, title="", subject=""):
        self.meta_title = title
        self.meta_subject = subject
        self.body = []
        self.images = []
        self._rid = 1
        self._docpr_id = 1
        self._has_footer = True
        self.footer_text = "loadsim 测试报告"

    # ------------------------------------------------------------- 文本元素
    def _p(self, text, style=None, align=None, bold=False, size=None, color=None,
           indent=None, space_after=None, keep_next=False):
        ppr = []
        if style:
            ppr.append('<w:pStyle w:val="%s"/>' % style)
        if keep_next:
            ppr.append("<w:keepNext/>")
        spacing = []
        if space_after is not None:
            spacing.append('w:after="%d"' % int(space_after * 20))
        if spacing:
            ppr.append("<w:spacing %s/>" % " ".join(spacing))
        if align:
            ppr.append('<w:jc w:val="%s"/>' % align)
        if indent:
            ppr.append('<w:ind w:left="%d"/>' % int(indent * 20))
        rpr = []
        if bold:
            rpr.append("<w:b/>")
        if size:
            rpr.append('<w:sz w:val="%d"/><w:szCs w:val="%d"/>' % (int(size * 2), int(size * 2)))
        if color:
            rpr.append('<w:color w:val="%s"/>' % color)
        rpr_xml = "<w:rPr>%s</w:rPr>" % "".join(rpr) if rpr else ""
        ppr_xml = "<w:pPr>%s</w:pPr>" % "".join(ppr) if ppr else ""
        runs = []
        for idx, line in enumerate(str(text).split("\n")):
            if idx:
                runs.append("<w:r><w:br/></w:r>")
            runs.append('<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r>' % (rpr_xml, escape(_clean(line))))
        self.body.append("<w:p>%s%s</w:p>" % (ppr_xml, "".join(runs)))

    def title(self, text):
        self._p(text, style="Title")

    def subtitle(self, text):
        self._p(text, style="Subtitle")

    def h1(self, text):
        self._p(text, style="Heading1")

    def h2(self, text):
        self._p(text, style="Heading2")

    def h3(self, text):
        self._p(text, style="Heading3")

    def p(self, text, bold=False, size=None, align=None, color=None, space_after=None):
        self._p(text, bold=bold, size=size, align=align, color=color, space_after=space_after)

    def bullet(self, text):
        self._p("• " + str(text), style="Bullet")

    def numbered(self, index, text):
        self._p("%s. %s" % (index, text), style="Bullet")

    def code(self, text):
        for line in str(text).split("\n"):
            self._p(line if line else " ", style="Code")
        self.spacer(6)

    def caption(self, text):
        self._p(text, style="Caption")

    def page_break(self):
        self.body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')

    def spacer(self, points=6):
        self.body.append(
            '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="%d" w:lineRule="exact"/>'
            '</w:pPr></w:p>' % max(20, int(points * 20)))

    # ---------------------------------------------------------------- 表格
    def table(self, headers, rows, widths=None, font_size=9, header_fill="1F6CC8"):
        ncols = len(headers)
        if widths is None:
            widths = [1.0] * ncols
        total = float(sum(widths)) or 1.0
        col_tw = [max(600, int(_TOTAL_TWIPS * w / total)) for w in widths]
        grid = "".join('<w:gridCol w:w="%d"/>' % w for w in col_tw)

        def cell(text, width, header=False, align=None):
            shade = ('<w:shd w:val="clear" w:color="auto" w:fill="%s"/>' % header_fill) if header else (
                '<w:shd w:val="clear" w:color="auto" w:fill="F4F7FB"/>' if False else "")
            rpr = '<w:rPr><w:rFonts w:ascii="Microsoft YaHei" w:eastAsia="Microsoft YaHei"/>' \
                  '<w:sz w:val="%d"/>%s%s</w:rPr>' % (
                      int(font_size * 2),
                      "<w:b/>" if header else "",
                      '<w:color w:val="FFFFFF"/>' if header else "")
            runs = []
            for idx, line in enumerate(str(text if text is not None else "").split("\n")):
                if idx:
                    runs.append("<w:r><w:br/></w:r>")
                runs.append('<w:r>%s<w:t xml:space="preserve">%s</w:t></w:r>' % (rpr, escape(_clean(line))))
            jc = '<w:jc w:val="%s"/>' % align if align else ""
            keep = "<w:keepNext/>" if header else ""
            return ('<w:tc><w:tcPr><w:tcW w:w="%d" w:type="dxa"/>%s<w:vAlign w:val="center"/></w:tcPr>'
                    '<w:p><w:pPr><w:spacing w:before="30" w:after="30" w:line="240" w:lineRule="auto"/>%s%s</w:pPr>%s</w:p></w:tc>'
                    % (width, shade, keep, jc, "".join(runs)))

        parts = ['<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="%d" w:type="dxa"/>'
                 '<w:tblLayout w:type="fixed"/>'
                 '<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="0" w:lastColumn="0"/>'
                 '</w:tblPr><w:tblGrid>%s</w:tblGrid>' % (_TOTAL_TWIPS, grid)]
        hdr = "".join(cell(h, col_tw[i], header=True, align="center") for i, h in enumerate(headers))
        parts.append('<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>%s</w:tr>' % hdr)
        for row in rows:
            values = list(row) + [""] * (ncols - len(row))
            tds = "".join(cell(values[i], col_tw[i]) for i in range(ncols))
            parts.append("<w:tr><w:trPr><w:cantSplit/></w:trPr>%s</w:tr>" % tds)
        parts.append("</w:tbl>")
        self.body.append("".join(parts))
        self.spacer(8)

    # ---------------------------------------------------------------- 图片
    def image(self, path, max_width_inch=6.0, caption=None):
        w_px, h_px = _png_size(path)
        width_inch = min(max_width_inch, 6.2)
        height_inch = width_inch * h_px / float(w_px or 1)
        if height_inch > 8.0:
            height_inch = 8.0
            width_inch = height_inch * w_px / float(h_px or 1)
        cx = int(width_inch * _EMU_PER_INCH)
        cy = int(height_inch * _EMU_PER_INCH)
        rid = "rId%d" % self._rid
        self._rid += 1
        with open(path, "rb") as fh:
            data = fh.read()
        self.images.append((rid, os.path.basename(path), data))
        pid = self._docpr_id
        self._docpr_id += 1
        drawing = (
            '<w:p><w:pPr><w:jc w:val="center"/><w:spacing w:before="120" w:after="40"/></w:pPr><w:r><w:drawing>'
            '<wp:inline distT="0" distB="0" distL="0" distR="0">'
            '<wp:extent cx="%d" cy="%d"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
            '<wp:docPr id="%d" name="Picture %d"/><wp:cNvGraphicFramePr>'
            '<a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr>'
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            '<pic:pic><pic:nvPicPr><pic:cNvPr id="%d" name="%s"/><pic:cNvPicPr/></pic:nvPicPr>'
            '<pic:blipFill><a:blip r:embed="%s"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="%d" cy="%d"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
            '</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>'
            % (cx, cy, pid, pid, pid, escape(os.path.basename(path)), rid, cx, cy)
        )
        self.body.append(drawing)
        if caption:
            self.caption(caption)

    # ---------------------------------------------------------------- 输出
    def save(self, path):
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        sect = (
            '<w:sectPr><w:footerReference w:type="default" r:id="rIdF"/>'
            '<w:pgSz w:w="11906" w:h="16838"/>'
            '<w:pgMar w:top="1440" w:right="1247" w:bottom="1440" w:left="1247" '
            'w:header="851" w:footer="992" w:gutter="0"/>'
            '<w:docGrid w:linePitch="312"/></w:sectPr>'
        )
        document = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document %s><w:body>%s%s</w:body></w:document>'
            % (_NS, "".join(self.body), sect)
        )
        footer = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:ftr %s><w:p><w:pPr><w:jc w:val="center"/></w:pPr>'
            '<w:r><w:rPr><w:sz w:val="16"/><w:color w:val="808080"/></w:rPr>'
            '<w:t>%s   第 </w:t></w:r>'
            '<w:r><w:rPr><w:sz w:val="16"/></w:rPr><w:fldChar w:fldCharType="begin"/></w:r>'
            '<w:r><w:rPr><w:sz w:val="16"/></w:rPr><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
            '<w:r><w:rPr><w:sz w:val="16"/></w:rPr><w:fldChar w:fldCharType="end"/></w:r>'
            '<w:r><w:rPr><w:sz w:val="16"/><w:color w:val="808080"/></w:rPr><w:t> 页</w:t></w:r>'
            '</w:p></w:ftr>' % (_NS, escape(_clean(self.footer_text)))
        )

        rels = [
            '<Relationship Id="rIdF" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>',
            '<Relationship Id="rIdS" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
        ]
        content_types = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
            '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        ]
        for idx, (rid, name, data) in enumerate(self.images, 1):
            content_types.append('<Override PartName="/word/media/image%d.png" ContentType="image/png"/>' % idx)
            rels.append('<Relationship Id="%s" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image%d.png"/>' % (rid, idx))
        content_types.append("</Types>")

        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "".join(content_types))
            zf.writestr("_rels/.rels",
                        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
                        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
                        '</Relationships>')
            zf.writestr("word/document.xml", document)
            zf.writestr("word/styles.xml", _STYLES)
            zf.writestr("word/footer1.xml", footer)
            zf.writestr("word/_rels/document.xml.rels",
                        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '%s</Relationships>' % "".join(rels))
            for idx, (rid, name, data) in enumerate(self.images, 1):
                zf.writestr("word/media/image%d.png" % idx, data)
            now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            zf.writestr("docProps/core.xml",
                        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                        '<dc:title>%s</dc:title><dc:subject>%s</dc:subject><dc:creator>loadsim</dc:creator>'
                        '<cp:lastModifiedBy>loadsim</cp:lastModifiedBy>'
                        '<dcterms:created xsi:type="dcterms:W3CDTF">%s</dcterms:created>'
                        '<dcterms:modified xsi:type="dcterms:W3CDTF">%s</dcterms:modified>'
                        '</cp:coreProperties>' % (escape(_clean(self.meta_title)), escape(_clean(self.meta_subject)), now, now))
            zf.writestr("docProps/app.xml",
                        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
                        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
                        '<Application>loadsim</Application><Company>loadsim</Company>'
                        '<Pages>1</Pages><Words>0</Words></Properties>')
        return path
