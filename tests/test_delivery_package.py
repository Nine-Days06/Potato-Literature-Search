import csv
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import build_delivery_package as bdp


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _write_manifest(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["pmid", "action", "filename", "size", "md5"],
        )
        writer.writeheader()
        writer.writerows(rows)


class TestBuildDeliveryPackage(unittest.TestCase):
    def test_copy_failure_preserves_previous_package(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            handoff = root / "handoff"
            dest = handoff / "delivery"
            dest.mkdir(parents=True)
            (dest / "keep.txt").write_text("previous package", encoding="utf8")
            pdfs = root / "pdfs"
            pdfs.mkdir()
            (pdfs / "1.pdf").write_bytes(b"replacement")
            _write_manifest(handoff / "recipient_cleanup.csv", [
                dict(pmid="1", action="replace", filename="1.pdf"),
            ])
            with patch.object(bdp, "HANDOFF", handoff), patch.object(bdp, "DEST", dest), \
                    patch.object(bdp, "PENDING", handoff / "pending.csv"), \
                    patch.object(bdp, "PDF_DIR", pdfs), \
                    patch.object(bdp.shutil, "copy2", side_effect=OSError("disk full")):
                self.assertEqual(bdp.main(), 1)
            self.assertEqual((dest / "keep.txt").read_text(encoding="utf8"), "previous package")
            self.assertEqual(list(handoff.glob(".delivery_staging_*")), [])

    def test_build_uses_staging_and_counts_all_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdfs = root / "pdfs"
            pdfs.mkdir()
            (pdfs / "2.pdf").write_bytes(b"new pdf")
            handoff = root / "handoff"
            handoff.mkdir()
            rows = [
                {"pmid": "1", "action": "delete", "filename": "1.pdf"},
                {"pmid": "2", "action": "replace", "filename": "2.pdf"},
            ]
            _write_manifest(handoff / "recipient_cleanup.csv", rows)
            dest = handoff / "delivery"
            dest.mkdir()
            (dest / "old.txt").write_text("old", encoding="utf-8")

            with patch.object(bdp, "HANDOFF", handoff), \
                 patch.object(bdp, "DEST", dest), \
                 patch.object(bdp, "PENDING", handoff / "pending.csv"), \
                 patch.object(bdp, "PDF_DIR", pdfs), \
                 patch.object(bdp, "record"):
                rc = bdp.main()

            with open(dest / "manifest.csv", encoding="utf-8-sig") as fh:
                manifest = list(csv.DictReader(fh))
            self.assertEqual(rc, 0)
            self.assertEqual(len(manifest), 2)
            self.assertFalse((dest / "old.txt").exists())
            self.assertEqual((dest / "replace" / "2.pdf").read_bytes(), b"new pdf")

    def test_missing_replace_source_preserves_existing_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdfs = root / "pdfs"
            pdfs.mkdir()
            handoff = root / "handoff"
            handoff.mkdir()
            _write_manifest(handoff / "recipient_cleanup.csv", [
                {"pmid": "1", "action": "replace", "filename": "missing.pdf"},
            ])
            dest = handoff / "delivery"
            dest.mkdir()
            (dest / "keep.txt").write_text("keep", encoding="utf-8")

            with patch.object(bdp, "HANDOFF", handoff), \
                 patch.object(bdp, "DEST", dest), \
                 patch.object(bdp, "PENDING", handoff / "pending.csv"), \
                 patch.object(bdp, "PDF_DIR", pdfs):
                rc = bdp.main()

            self.assertEqual(rc, 1)
            self.assertEqual((dest / "keep.txt").read_text(encoding="utf-8"), "keep")


class TestApplyCleanup(unittest.TestCase):
    def _run(self, package: Path, root: Path):
        return subprocess.run(
            [sys.executable, str(package / "apply_cleanup.py"), str(root)],
            capture_output=True, text=True, encoding="utf-8",
        )

    def test_applies_delete_and_replace_without_overwriting_first_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            package = Path(tmp) / "package"
            root.mkdir()
            root.joinpath("1.pdf").write_bytes(b"old pdf")
            root.joinpath("2.pdf").write_bytes(b"delete me")
            root.joinpath("2.xml").write_bytes(b"delete xml")
            root.joinpath("2.txt").write_bytes(b"delete text")
            root.joinpath("20.pdf").write_bytes(b"keep neighbour")
            backup = root / "_replaced_backup"
            backup.mkdir()
            (backup / "1.pdf").write_bytes(b"first backup")
            replacement = package / "replace" / "1.pdf"
            replacement.parent.mkdir(parents=True)
            replacement.write_bytes(b"new pdf")
            (package / "apply_cleanup.py").write_text(bdp.APPLY_PY, encoding="utf-8")
            _write_manifest(package / "manifest.csv", [
                {"pmid": "1", "action": "replace", "filename": "1.pdf",
                 "size": "7", "md5": _md5(b"new pdf")},
                {"pmid": "2", "action": "delete", "filename": "2.pdf",
                 "size": "", "md5": ""},
            ])

            result = self._run(package, root)

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((root / "1.pdf").read_bytes(), b"new pdf")
            self.assertEqual((backup / "1.pdf").read_bytes(), b"first backup")
            self.assertFalse((root / "2.pdf").exists())
            self.assertTrue((root / "_deleted" / "2.pdf").exists())
            for suffix in (".xml", ".txt"):
                self.assertFalse((root / f"2{suffix}").exists())
                self.assertTrue((root / "_deleted" / f"2{suffix}").exists())
            self.assertTrue((root / "20.pdf").exists())
            result = self._run(package, root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_tampered_replacement_fails_before_any_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            package = Path(tmp) / "package"
            root.mkdir()
            root.joinpath("1.pdf").write_bytes(b"old pdf")
            replacement = package / "replace" / "1.pdf"
            replacement.parent.mkdir(parents=True)
            replacement.write_bytes(b"corrupt")
            (package / "apply_cleanup.py").write_text(bdp.APPLY_PY, encoding="utf-8")
            _write_manifest(package / "manifest.csv", [
                {"pmid": "1", "action": "replace", "filename": "1.pdf",
                 "size": "7", "md5": _md5(b"new pdf")},
            ])

            result = self._run(package, root)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("新文件校验失败", result.stdout)
            self.assertEqual((root / "1.pdf").read_bytes(), b"old pdf")
            self.assertFalse((root / "_replaced_backup").exists())


if __name__ == "__main__":
    unittest.main()
