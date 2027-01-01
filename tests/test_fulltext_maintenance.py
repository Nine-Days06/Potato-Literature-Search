"""全文清理和体检的文件边界回归测试。"""
import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import prune_bad_fulltext as prune
from scripts import check_fulltext_integrity as integrity
from downloader.fulltext_library import latest_main_integrity_csv, load_main_integrity_rows


class TestPruneFiles(unittest.TestCase):
    def test_dry_run_is_read_only_and_apply_audits_before_unlink(self):
        import hashlib
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "failures").mkdir()
            bad = root / "1.pdf"
            content = b"bad full text"
            bad.write_bytes(content)
            report = root / "failures" / "fulltext_integrity_20000101.csv"
            report.write_text("pmid,file,verdict,reason\n1,1.pdf,broken,bad\n", encoding="utf8")
            with patch.object(prune, "OUTPUT_DIR", root), patch.object(prune, "PDF_DIR", root), \
                    patch("utils.audit.OUTPUT_DIR", root):
                with patch("sys.argv", ["prune"]):
                    prune.main()
                self.assertEqual(bad.read_bytes(), content)
                self.assertFalse((root / "logs").exists())
                self.assertFalse((root / "cache").exists())
                with patch("sys.argv", ["prune", "--apply"]):
                    prune.main()
            audit = json.loads((root / "logs" / "fulltext_audit.jsonl").read_text(encoding="utf8"))
            self.assertEqual(audit["md5"], hashlib.md5(content).hexdigest())
            self.assertEqual(audit["op"], "delete")
            self.assertFalse(bad.exists())

    def test_foreign_report_fails_before_deleting_any_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            report = root / "foreign.csv"
            report.write_text("pmid,file,verdict,reason\n10.1234_x,10.1234_x.pdf,broken,bad\n", encoding="utf8")
            victim = root / "10.1234_x.pdf"
            victim.write_bytes(b"keep")
            with patch.object(prune, "OUTPUT_DIR", root), patch.object(prune, "PDF_DIR", root), \
                    patch.object(prune, "record") as audit, \
                    patch("sys.argv", ["prune", "--apply", "--integrity", str(report)]):
                with self.assertRaises(ValueError):
                    prune.main()
            audit.assert_not_called()
            self.assertEqual(victim.read_bytes(), b"keep")

    def test_deleted_fulltext_goes_to_retryable_nofile_list(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "failures").mkdir()
            (root / "cache").mkdir()
            (root / "1.pdf").write_bytes(b"broken")
            excluded = root / "cache" / "fulltext_excluded.json"
            excluded.write_text('{"2": {"reason": "retracted"}}', encoding="utf8")
            report = root / "failures" / "fulltext_integrity_20000101.csv"
            report.write_text("pmid,file,verdict,reason\n1,1.pdf,broken,bad\n", encoding="utf8")
            with patch.object(prune, "OUTPUT_DIR", root), patch.object(prune, "PDF_DIR", root), \
                    patch.object(prune, "record"), patch("sys.argv", ["prune", "--apply"]):
                prune.main()
            self.assertEqual(json.loads(excluded.read_text(encoding="utf8")), {"2": {"reason": "retracted"}})
            nofile = json.loads((root / "cache" / "fulltext_nofile.json").read_text(encoding="utf8"))
            self.assertEqual(nofile["1"]["reason"], "integrity_broken")

    def test_bad_suffix_does_not_delete_good_file_or_exclude_pmid(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            failures = root / "failures"
            failures.mkdir()
            (root / "cache").mkdir()
            good = root / "1.pdf"
            bad = root / "1.txt"
            good.write_bytes(b"%PDF good" * 500)
            bad.write_text("broken", encoding="utf8")
            report = failures / "fulltext_integrity_20000101.csv"
            with report.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.DictWriter(fh, fieldnames=["pmid", "file", "verdict", "reason"])
                writer.writeheader()
                writer.writerows([
                    dict(pmid="1", file=good.name, verdict="ok", reason="match"),
                    dict(pmid="1", file=bad.name, verdict="broken", reason="bad"),
                ])
            with patch.object(prune, "OUTPUT_DIR", root), patch.object(prune, "PDF_DIR", root), \
                    patch.object(prune, "record"), patch("sys.argv", ["prune", "--apply"]):
                self.assertEqual(prune.main(), 0)
            self.assertTrue(good.exists())
            self.assertFalse(bad.exists())
            for name in ("fulltext_excluded.json", "fulltext_nofile.json"):
                path = root / "cache" / name
                if path.exists():
                    self.assertNotIn("1", json.loads(path.read_text(encoding="utf8")))


class TestIntegrityDirectory(unittest.TestCase):
    def test_docling_keeps_suffix_results_separate_and_uses_supplied_metadata(self):
        from scripts import recheck_with_docling as docling
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = []
            for name, body in (("1.pdf", "correct"), ("1.txt", "wrong")):
                (root / name).write_text(body, encoding="utf8")
                rows.append(dict(pmid="1", file=name, verdict="unparsed"))
            def convert(workdir, outdir, pages, mode):
                outdir.mkdir(parents=True)
                for path in workdir.iterdir():
                    (outdir / f"{path.stem}.md").write_text(path.read_text(encoding="utf8"), encoding="utf8")
            def judge(body, metadata, pages):
                self.assertEqual(metadata["title"], "expected title")
                return {"verdict": "ok" if body == "correct" else "mismatch"}
            with patch.object(docling, "run_docling", side_effect=convert), \
                    patch.object(docling, "judge_fulltext", side_effect=judge):
                result = docling.recheck(rows, source_dir=root, records={"1": {"title": "expected title"}})
            self.assertEqual({r["file"]: r["verdict"] for r in result}, {"1.pdf": "ok", "1.txt": "mismatch"})

    def test_legacy_external_report_cannot_replace_main_baseline(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main = root / "fulltext_integrity_20000101.csv"
            external = root / "fulltext_integrity_20000102.csv"
            for path, pmid, name in ((main, "1", "1.pdf"), (external, "10.1234_x", "10.1234_x.pdf")):
                path.write_text(f"pmid,file,verdict\n{pmid},{name},broken\n", encoding="utf8")
            os.utime(main, (1, 1))
            os.utime(external, (2, 2))
            self.assertEqual(latest_main_integrity_csv(root), main)
            with self.assertRaises(ValueError):
                load_main_integrity_rows(external)
            main.write_text(f"pmid,file,source_dir\n1,1.pdf,{root / 'external'}\n", encoding="utf8")
            self.assertIsNone(latest_main_integrity_csv(root, root / "main"))

    def test_quarantine_uses_inspected_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            main = root / "main"
            external = root / "external"
            main.mkdir()
            external.mkdir()
            for directory in (main, external):
                (directory / "1.pdf").write_bytes(b"broken")
            row = dict(pmid="1", file="1.pdf", verdict="broken", reason="bad")
            with patch.object(integrity, "PDF_DIR", main), patch.object(integrity, "record"):
                self.assertEqual(integrity.quarantine([row], external), 1)
            self.assertTrue((main / "1.pdf").exists())
            self.assertTrue((external / "_quarantine" / "1.pdf").exists())
            self.assertFalse((external / "1.pdf").exists())
