import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# scripts/ 不是包，需要把项目根加入 sys.path 才能导入
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.incremental_update as iu


class TestStageSelection(unittest.TestCase):
    """
    步骤选择必须与文档一致：

    - 无参数            → 1-3（下载/解析/硬过滤）
    - --export-since    → 仅导出（不跑 1-3）
    - --export          → 仅导出（不跑 1-3）
    - --validate        → 1-3 + 验证
    - --validate --export → 1-3 + 验证 + 导出

    回归背景：模式日志按 not (validate or export or export_since) 计算"默认步骤"，
    但实际执行只看 --skip-*，导致 --export-since 明明是"仅导出"却先跑了 1-3。
    """

    def _run(self, argv, download_ret=None):
        """执行 main()，返回各阶段是否被调用的记录"""
        calls = {}

        def rec(name, ret=None):
            def inner(*a, **kw):
                calls[name] = True
                calls[f"{name}_args"] = a
                calls[f"{name}_kwargs"] = kw
                return ret
            return inner

        with patch.object(sys, "argv", ["incremental_update.py"] + argv), \
             patch.object(iu, "init_db"), \
             patch.object(iu, "pending_xml_files", return_value=[]), \
             patch.object(iu, "run_incremental_download",
                          side_effect=rec(
                              "download",
                              [] if download_ret is None else download_ret,
                          )), \
             patch.object(iu, "run_parse", side_effect=rec("parse")), \
             patch.object(iu, "run_incremental_hard_filter", side_effect=rec("filter")), \
             patch.object(iu, "run_validation", side_effect=rec("validate")), \
             patch.object(iu, "export_incremental_raw_csv",
                          side_effect=rec("export", Path("out.csv"))), \
             patch.object(iu, "export_incremental_filtered_csv",
                          side_effect=rec("export_filtered", Path("out_filtered.csv"))), \
             patch.object(iu, "export_by_research_field",
                          side_effect=rec("export_by_field", [Path("out_植物保护.csv")])), \
             patch("downloader.fulltext_library.prune_relevant_fulltext",
                   side_effect=rec("prune")), \
             patch.object(iu, "get_removed_pmids", side_effect=rec("removed", set())), \
             patch.object(iu, "mark_removed_pmids"):
            iu.main()
        return calls

    def test_no_args_runs_default_steps_only(self):
        calls = self._run([])
        self.assertTrue(calls.get("download"))
        self.assertTrue(calls.get("parse"))
        self.assertTrue(calls.get("filter"))
        self.assertFalse(calls.get("validate"))
        self.assertFalse(calls.get("export"))

    def test_downloaded_batch_is_recovered_after_parse_interruption(self):
        from downloader.incremental_downloader import pending_xml_files
        from parser.xml_parser import run_parse
        from utils.db import init_db, get_conn
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "test.db"
            init_db(db)
            archived = root / "_archive_old"
            archived.mkdir()
            batch = archived / "batch_00001.xml"
            batch.write_text('<PubmedArticleSet><PubmedArticle><MedlineCitation>'
                             '<PMID>1</PMID><Article><ArticleTitle>Potato</ArticleTitle></Article>'
                             '</MedlineCitation></PubmedArticle></PubmedArticleSet>', encoding="utf8")
            (root / "pmid_list.json").write_text(json.dumps({"pmids": ["1"], "query": "potato"}), encoding="utf8")
            pending = pending_xml_files(root, db)
            self.assertEqual(pending, [batch])
            run_parse(xml_dir=root, db_path=db, xml_files=pending)
            with get_conn(db) as conn:
                self.assertEqual(conn.execute("SELECT pmid FROM articles").fetchone()[0], "1")
            self.assertEqual(pending_xml_files(root, db), [])

    def test_query_narrowing_and_widening_refresh_duplicate_winner_in_same_run(self):
        from downloader.incremental_downloader import _IncrementalDownloadResult
        from utils.db import init_db, get_conn
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "test.db"
            init_db(db)
            with get_conn(db) as conn:
                conn.executemany("INSERT INTO articles (pmid,title,abstract) VALUES (?,'same title','abstract')",
                                 [("10",), ("20",)])
            iu.run_incremental_hard_filter(db)
            for removed, matched, winner in (({"10"}, {"20"}, "20"), (set(), {"10", "20"}, "10")):
                result = _IncrementalDownloadResult([], removed, matched)
                with patch.object(iu, "DB_PATH", db), patch.object(iu, "RAW_XML_DIR", root), \
                        patch.object(iu, "run_incremental_download", return_value=result), \
                        patch.object(sys, "argv", ["incremental_update.py", "--skip-parse", "--mark-removed"]):
                    iu.main()
                with get_conn(db) as conn:
                    passed = {r[0] for r in conn.execute("SELECT pmid FROM filter_log WHERE stage='hard_filter_pass'")}
                self.assertEqual(passed, {winner})

    def test_export_since_should_skip_all_three_default_steps(self):
        """仅导出：不应触发下载/解析/硬过滤"""
        calls = self._run(["--export-since", "2025-08-01T00:00:00"])
        self.assertNotIn("download", calls)
        self.assertNotIn("parse", calls)
        self.assertNotIn("filter", calls)
        self.assertTrue(calls.get("export"))

    def test_export_alone_should_skip_all_three_default_steps(self):
        """仅导出（本次运行新增）：同样不应触发 1-3"""
        calls = self._run(["--export"])
        self.assertNotIn("download", calls)
        self.assertNotIn("parse", calls)
        self.assertNotIn("filter", calls)
        self.assertTrue(calls.get("export"))

    def test_validate_should_run_default_steps_then_validate(self):
        """--validate 文档定义为"核心三步 + 验证"，故 1-3 仍需执行"""
        calls = self._run(["--validate"])
        self.assertTrue(calls.get("download"))
        self.assertTrue(calls.get("parse"))
        self.assertTrue(calls.get("filter"))
        self.assertTrue(calls.get("validate"))

    def test_validate_with_export_should_run_everything(self):
        """--validate --export 是文档里的"完整增量"，1-3 必须执行"""
        calls = self._run(["--validate", "--export"])
        self.assertTrue(calls.get("download"))
        self.assertTrue(calls.get("parse"))
        self.assertTrue(calls.get("filter"))
        self.assertTrue(calls.get("validate"))
        self.assertTrue(calls.get("export"))

    def test_explicit_skip_flags_still_honored(self):
        """显式 --skip-* 依旧生效"""
        calls = self._run(["--skip-download", "--skip-parse", "--validate"])
        self.assertNotIn("download", calls)
        self.assertNotIn("parse", calls)
        self.assertTrue(calls.get("filter"))
        self.assertTrue(calls.get("validate"))

    def test_export_since_passes_timestamp_through(self):
        """时间戳必须原样传给三个导出函数（raw / filtered / 按方向）"""
        seen = {}

        def fake_export(since=None, db_path=None):
            seen["since"] = since
            return Path("out.csv")

        def fake_export_filtered(since=None, db_path=None):
            seen["since_filtered"] = since
            return Path("out_filtered.csv")

        def fake_export_by_field(db_path=None, since_timestamp=None):
            seen["since_by_field"] = since_timestamp
            return [Path("out_植物保护.csv")]

        with patch.object(sys, "argv", ["incremental_update.py",
                                        "--export-since", "2025-08-01T00:00:00"]), \
             patch.object(iu, "init_db"), \
             patch.object(iu, "run_incremental_download", return_value=[]), \
             patch.object(iu, "run_parse"), \
             patch.object(iu, "run_incremental_hard_filter"), \
             patch.object(iu, "export_incremental_raw_csv", side_effect=fake_export), \
             patch.object(iu, "export_incremental_filtered_csv",
                          side_effect=fake_export_filtered), \
             patch.object(iu, "export_by_research_field",
                          side_effect=fake_export_by_field), \
            patch("downloader.fulltext_library.prune_relevant_fulltext"):
            iu.main()

        self.assertEqual(seen.get("since"), "2025-08-01T00:00:00")
        self.assertEqual(seen.get("since_filtered"), "2025-08-01T00:00:00")
        self.assertEqual(seen.get("since_by_field"), "2025-08-01T00:00:00")

    def test_export_emits_raw_filtered_and_by_field(self):
        """--export 必须同时产出 raw、带研究方向的 filtered、按方向拆分三份"""
        calls = self._run(["--export"])
        self.assertTrue(calls.get("export"))
        self.assertTrue(calls.get("export_filtered"))
        self.assertTrue(calls.get("export_by_field"))
        self.assertTrue(calls.get("prune"))

    def test_default_run_does_not_prune(self):
        calls = self._run([])
        self.assertNotIn("prune", calls)

    def test_mark_removed_reuses_download_removed_set(self):
        class Result(list):
            removed_pmids = {"9"}

        with patch.object(sys, "argv", ["incremental_update.py", "--mark-removed"]), \
             patch.object(iu, "init_db"), \
             patch.object(iu, "run_incremental_download", return_value=Result()), \
             patch.object(iu, "run_parse"), \
             patch.object(iu, "run_incremental_hard_filter"), \
             patch.object(iu, "get_removed_pmids",
                          side_effect=AssertionError("不应重复查询")), \
             patch.object(iu, "mark_removed_pmids") as mark:
            iu.main()
        mark.assert_called_once_with(iu.DB_PATH, {"9"})

    def test_parse_receives_only_new_batch_files(self):
        new_files = [Path("batch_00002.xml")]
        calls = self._run([], download_ret=new_files)
        self.assertEqual(
            calls["parse_kwargs"]["xml_files"], new_files
        )

    def test_skip_download_parse_scans_full_directory(self):
        calls = self._run(["--skip-download"])
        self.assertIsNone(calls["parse_kwargs"]["xml_files"])


class TestIncrementalDownloadMerge(unittest.TestCase):
    def test_failed_pmids_are_not_added_to_accumulated_list(self):
        from pathlib import Path
        from unittest.mock import Mock
        from downloader import incremental_downloader as dl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pmid_list.json").write_text(
                json.dumps({"query": "old", "total": 1, "pmids": ["1"]}),
                encoding="utf-8",
            )

            def fake_download(pmids, out_dir=None, query=None, failed_pmids=None):
                failed_pmids.extend(["2"])
                return [root / "batch_00001.xml"]

            with patch.object(dl, "RAW_XML_DIR", root), \
                 patch.object(dl, "fetch_all_pmids_for_query",
                              return_value=["1", "2"]), \
                 patch.object(dl, "download_xml_batches",
                              side_effect=fake_download):
                result = dl.run_incremental_download(
                    new_query="new", new_year_min=2020, new_year_max=2020,
                )

            saved = json.loads((root / "pmid_list.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["pmids"], ["1"])
        self.assertEqual(result.removed_pmids, set())

    def test_no_added_returns_removed_without_losing_history(self):
        from pathlib import Path
        from downloader import incremental_downloader as dl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pmid_list.json").write_text(
                json.dumps({"query": "old", "total": 2, "pmids": ["1", "2"]}),
                encoding="utf-8",
            )
            with patch.object(dl, "RAW_XML_DIR", root), \
                 patch.object(dl, "fetch_all_pmids_for_query", return_value=["1"]):
                result = dl.run_incremental_download(
                    new_query="new", new_year_min=2020, new_year_max=2020,
                )
            saved = json.loads((root / "pmid_list.json").read_text(encoding="utf-8"))
        self.assertEqual(result, [])
        self.assertEqual(result.removed_pmids, {"2"})
        self.assertEqual(saved["pmids"], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
