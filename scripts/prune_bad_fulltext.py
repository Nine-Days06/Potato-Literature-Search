"""按体检结论清理全文：LLM 判 MATCH 的保留，无剩余文件的记入 fulltext_nofile。

默认 dry-run，列清单不删文件：

    python scripts/prune_bad_fulltext.py
    python scripts/prune_bad_fulltext.py --apply

合并三份结果：体检 CSV、Docling 复核 CSV（覆盖 unparsed/no_text）、
所有 fulltext_llm_check_*.csv（同一 PMID 取最新一份）。weak 只有 LLM=MATCH 才留；
non_english 保留（外语原文仍可用，只影响自动抽取）。
"""

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import OUTPUT_DIR, PDF_DIR, SUBDIR_FAILURE
from utils.audit import record
from downloader.fulltext_library import existing_fulltext_path, latest_main_integrity_csv, load_main_integrity_rows
from downloader.pubmed_downloader import _write_json_atomic


def _latest(pattern: str) -> Path | None:
    files = sorted((Path(OUTPUT_DIR) / SUBDIR_FAILURE).glob(pattern))
    # 按修改时间取最新，不能靠文件名字典序（`..._docling_2026...` 会排在日期之后）。
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def _load(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


KEEP_VERDICTS = {"ok", "non_english"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--integrity", type=Path)
    parser.add_argument("--docling", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    report = args.integrity or latest_main_integrity_csv(Path(OUTPUT_DIR) / SUBDIR_FAILURE, Path(PDF_DIR))
    if report is None:
        raise SystemExit("未找到主全文库体检报告")
    rows = load_main_integrity_rows(report, Path(PDF_DIR))
    docling_path = args.docling or _latest("fulltext_integrity_docling_*.csv")
    docling = {r["file"]: r["verdict"] for r in _load(docling_path)} if docling_path else {}

    llm: dict[str, str] = {}
    for path in sorted((Path(OUTPUT_DIR) / SUBDIR_FAILURE).glob("fulltext_llm_check_*.csv")):
        for r in _load(path):
            if r.get("identity") and r["identity"] != "ERROR":
                llm[r["pmid"]] = r["identity"]

    # 只有体检还停在 unparsed/no_text 时才吃 Docling 结论：全库体检现在已自动重判，
    # 过时的 docling CSV 不能覆盖新的 mismatch 等判定。
    verdict = {r["file"]: (docling[r["file"]] if r["verdict"] in ("unparsed", "no_text")
                           and r["file"] in docling else r["verdict"])
               for r in rows}
    keep = {r["file"] for r in rows
            if verdict[r["file"]] in KEEP_VERDICTS
            or (verdict[r["file"]] == "weak" and r["file"] == f"{r['pmid']}.pdf"
                and llm.get(r["pmid"]) == "MATCH")}
    drop = [r for r in rows if r["file"] not in keep]

    print(f"体检 {len(rows)} 篇，保留 {len(keep)}，删除 {len(drop)}")
    for reason in sorted({v for p, v in verdict.items() if p not in keep}):
        print(f"  {reason}: {sum(1 for r in drop if verdict[r['file']] == reason)}")
    for row in drop[:10]:
        print("   ", row["pmid"], verdict[row["file"]], row["file"])
    if not args.apply:
        print("dry-run，未删除（加 --apply 执行）")
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path(OUTPUT_DIR) / SUBDIR_FAILURE / f"fulltext_deleted_{stamp}.csv"
    nofile_path = Path(OUTPUT_DIR) / "cache" / "fulltext_nofile.json"
    nofile_path.parent.mkdir(parents=True, exist_ok=True)
    nofile = json.loads(nofile_path.read_text(encoding="utf-8")) if nofile_path.exists() else {}
    written = 0
    with open(log_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=["pmid", "file", "verdict", "reason", "size_kb"])
        writer.writeheader()
        for row in drop:
            path = Path(PDF_DIR) / row["file"]
            if not path.exists():
                continue
            size_kb = round(path.stat().st_size / 1024, 1)
            record("delete", row["pmid"], path, verdict=verdict[row["file"]],
                   reason=row["reason"], source="prune")
            path.unlink()
            written += 1
            writer.writerow({"pmid": row["pmid"], "file": row["file"],
                             "verdict": verdict[row["file"]], "reason": row["reason"],
                             "size_kb": size_kb})
            if existing_fulltext_path(row["pmid"], Path(PDF_DIR)):
                continue
            nofile[row["pmid"]] = {
                "pmid": row["pmid"], "file": row["file"],
                "reason": f"integrity_{verdict[row['file']]}",
                "title": "", "types": "", "moved_at": datetime.now().isoformat(timespec="seconds"),
            }
    _write_json_atomic(nofile_path, nofile)
    print(f"已删除 {written} 篇，清单 {log_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
