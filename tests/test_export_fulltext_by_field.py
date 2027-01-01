"""相关全文库按领域导出测试，不访问真实库或网络。"""

import csv
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts import export_fulltext_by_field as export
from utils.db import CREATE_ARTICLES_SQL, CREATE_FILTER_LOG_SQL, CREATE_LLM_VALIDATION_SQL


class TestExportFulltextByField(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.pdfs = root / "pdfs"
        self.pdfs.mkdir()
        self.db = root / "test.db"
        self.out = root / "out"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(CREATE_ARTICLES_SQL)
            conn.execute(CREATE_FILTER_LOG_SQL)
            conn.execute(CREATE_LLM_VALIDATION_SQL)
            conn.executemany("INSERT INTO articles (pmid, doi, title) VALUES (?, ?, ?)", [
                ("1", "10.1/a", "植物保护篇"),
                ("2", "10.1/b", "空领域篇"),
                ("3", "10.1/c", "越界领域篇"),
                ("4", "10.1/d", "无全文篇"),
                ("5", "10.1/e", "不相关篇"),
                ("6", "10.1/f", "查询移除篇"),
            ])
            conn.executemany(
                "INSERT INTO llm_validation (pmid, llm_verdict, research_field) "
                "VALUES (?, ?, ?)", [
                    ("1", "RELEVANT", "植物保护"),
                    ("2", "RELEVANT", None),
                    ("3", "RELEVANT", "自造标签"),
                    ("4", "RELEVANT", "分子生物学"),
                    ("5", "NOT_RELEVANT", ""),
                    ("6", "RELEVANT", "分子生物学"),
                ])
            conn.execute("INSERT INTO filter_log (pmid, stage) VALUES ('6', 'query_removed')")
            for name in ("1.pdf", "2.txt", "3.pdf", "5.pdf", "6.pdf"):
                (self.pdfs / name).write_bytes(b"x" * 3000)

    def test_export_buckets_and_filters(self):
        index = export.export(self.out, db_path=self.db, pdf_dir=self.pdfs)
        counts = {row[0]: row[1] for row in index}
        self.assertEqual(counts, {"植物保护": 1, "其他": 2})

        def read(field):
            row = next(r for r in index if r[0] == field)
            with open(self.out / row[2] / row[3], encoding="utf-8-sig") as fh:
                return list(csv.DictReader(fh))

        self.assertEqual([r["pmid"] for r in read("植物保护")], ["1"])
        others = {r["pmid"] for r in read("其他")}
        self.assertEqual(others, {"2", "3"})
        self.assertEqual(list(read("植物保护")[0]), ["pmid", "title", "abstract", "doi"])
        self.assertEqual(read("植物保护")[0]["doi"], "10.1/a")


if __name__ == "__main__":
    unittest.main()
