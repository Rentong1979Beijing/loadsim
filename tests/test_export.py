"""导出格式测试：PNG 图表、XLSX、DOCX 的结构与可解析性。"""

import os
import shutil
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from loadsim.charts import bar_chart, line_chart
from loadsim.exporters.docx import Doc
from loadsim.exporters.xlsx import Workbook, col_letter

NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
NS_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class ChartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_chart_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _png_size(self, path):
        with open(path, "rb") as fh:
            head = fh.read(24)
        self.assertEqual(head[:8], b"\x89PNG\r\n\x1a\n")
        w, h = struct.unpack(">II", head[16:24])
        return w, h

    def test_line_chart(self):
        path = os.path.join(self.tmp, "line.png")
        pts = [(1750000000 + i * 10, 40 + (i % 7)) for i in range(60)]
        target = [(1750000000 + i * 10, 50) for i in range(60)]
        line_chart(path, "CPU UTILIZATION", [
            {"label": "TARGET", "points": target, "color": "orange", "dash": True},
            {"label": "ACTUAL", "points": pts, "color": "blue"},
        ], width=900, height=380, y_label="%")
        self.assertEqual(self._png_size(path), (900, 380))
        self.assertGreater(os.path.getsize(path), 3000)

    def test_bar_chart(self):
        path = os.path.join(self.tmp, "bar.png")
        bar_chart(path, "SEGMENT COMPARISON", ["S1", "S2", "S3"], [
            {"label": "AVG", "values": [120, 110, 105], "color": "blue"},
            {"label": "P95", "values": [200, 190, 180], "color": "lightblue"},
        ], width=800, height=400)
        self.assertEqual(self._png_size(path), (800, 400))

    def test_empty_series(self):
        path = os.path.join(self.tmp, "empty.png")
        line_chart(path, "NO DATA", [{"label": "X", "points": []}])
        self.assertTrue(os.path.exists(path))


class XlsxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_xlsx_")
        self.path = os.path.join(self.tmp, "out.xlsx")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_col_letter(self):
        self.assertEqual(col_letter(0), "A")
        self.assertEqual(col_letter(25), "Z")
        self.assertEqual(col_letter(26), "AA")
        self.assertEqual(col_letter(701), "ZZ")

    def test_workbook_structure(self):
        wb = Workbook(self.path)
        wb.add_sheet("Summary", ["项目", "值"], [["场景", "s1"], ["单元数", 200]])
        wb.add_raw_sheet("WorkUnits", ["序号", "耗时"], lambda: ([i, 1000 + i] for i in range(50)))
        wb.add_sheet("Config", ["配置项", "值"], [["a.b", 1]])
        wb.close()

        with zipfile.ZipFile(self.path) as zf:
            names = zf.namelist()
            for required in ("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml",
                             "xl/_rels/workbook.xml.rels", "xl/styles.xml",
                             "xl/worksheets/sheet1.xml", "docProps/core.xml"):
                self.assertIn(required, names)
            root = ET.fromstring(zf.read("xl/workbook.xml"))
            sheets = [s.get("name") for s in root.iter(NS_MAIN + "sheet")]
            self.assertEqual(sheets, ["Summary", "WorkUnits", "Config"])
            # 所有 XML 必须可解析
            for name in names:
                if name.endswith(".xml"):
                    ET.fromstring(zf.read(name))
            sheet1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn("场景", sheet1)
            self.assertIn("inlineStr", sheet1)
            self.assertIn("autoFilter", sheet1)
            self.assertIn("pane", zf.read("xl/worksheets/sheet1.xml").decode("utf-8"))

    def test_numeric_and_special_chars(self):
        wb = Workbook(self.path)
        wb.add_sheet("S", ["名称", "数值", "备注"], [
            ["含 <特殊> & 字符", 3.14159, None],
            ["换行\r\n测试", -7, True],
        ])
        wb.close()
        with zipfile.ZipFile(self.path) as zf:
            xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertIn("&lt;特殊&gt;", xml)
        self.assertIn("&amp;", xml)
        self.assertIn("3.14159", xml)
        ET.fromstring(xml.encode("utf-8"))


class DocxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="loadsim_docx_")
        self.png = os.path.join(self.tmp, "chart.png")
        line_chart(self.png, "TEST", [{"label": "A", "points": [(1, 1), (2, 2)]}], 600, 300)
        self.path = os.path.join(self.tmp, "report.docx")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_document_structure(self):
        doc = Doc(title="测试报告", subject="run-1")
        doc.title("测试报告")
        doc.subtitle("场景 s1")
        doc.h1("一、测试概述")
        doc.p("这是正文段落，包含中文与 <标签> 字符。")
        doc.h2("1.1 子章节")
        doc.bullet("要点一")
        doc.code("loadsim run -f scenario.yaml")
        doc.table(["任务", "目标", "实际"], [["cpu-1", 70, 68.5], ["io-1", 2000, 1980]],
                  widths=[2, 1, 1])
        doc.image(self.png, caption="图 1 测试图表")
        doc.page_break()
        doc.save(self.path)

        with zipfile.ZipFile(self.path) as zf:
            names = zf.namelist()
            for required in ("[Content_Types].xml", "_rels/.rels", "word/document.xml",
                             "word/_rels/document.xml.rels", "word/styles.xml",
                             "word/footer1.xml", "word/media/image1.png", "docProps/core.xml"):
                self.assertIn(required, names)
            for name in names:
                if name.endswith((".xml", ".rels")):
                    ET.fromstring(zf.read(name))
            document = zf.read("word/document.xml")
            root = ET.fromstring(document)
            text = "".join(node.text or "" for node in root.iter(NS_W + "t"))
            self.assertIn("一、测试概述", text)
            self.assertIn("cpu-1", text)
            self.assertIn("要点一", text)
            tables = list(root.iter(NS_W + "tbl"))
            self.assertEqual(len(tables), 1)
            drawings = list(root.iter(
                "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}inline"))
            self.assertEqual(len(drawings), 1)
            rels = zf.read("word/_rels/document.xml.rels").decode("utf-8")
            self.assertIn("media/image1.png", rels)
            self.assertIn("footer1.xml", rels)

    def test_escaping(self):
        doc = Doc()
        doc.p('非法字符 & < > " 与控制符 \x0b 应被处理')
        doc.save(self.path)
        with zipfile.ZipFile(self.path) as zf:
            document = zf.read("word/document.xml").decode("utf-8")
        self.assertIn("&amp;", document)
        self.assertIn("&lt;", document)
        self.assertNotIn("\x0b", document)
        ET.fromstring(document.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
