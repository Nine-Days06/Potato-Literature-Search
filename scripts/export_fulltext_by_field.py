"""按研究方向导出相关全文库清单（只读：数据库 research_field + data/pdfs_relevant）。

不调用 LLM：research_field 直接取 llm_validation 已有分类；为空或越界回落
DEFAULT_RESEARCH_FIELD。输出 <out>/<方向>/<方向>_<ts>.csv 与一份索引 CSV。
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cleaner.llm_validator import _REVIEW_PASS_PREDICATE  # noqa: E402
from config.settings import (  # noqa: E402
    DB_PATH, DEFAULT_RESEARCH_FIELD, OUTPUT_DIR, PDF_DIR, RESEARCH_FIELDS,
)
from downloader.fulltext_library import existing_fulltext_path  # noqa: E402
from utils.db import get_conn  # noqa: E402

FIELDS = ["pmid", "title", "abstract", "doi"]


def export(out_dir: Path, db_path: Path | None = None,
           pdf_dir: Path | None = None) -> list[list]:
    """返回写出的方向索引行 [方向, 篇数, 子目录, 文件名]。"""
    pdf_dir = Path(pdf_dir or PDF_DIR)
    sql = f"""SELECT a.pmid, a.title, a.abstract, a.doi, v.research_field
              FROM articles a JOIN llm_validation v ON v.pmid = a.pmid
              WHERE {_REVIEW_PASS_PREDICATE}
                AND COALESCE(a.source, 'pubmed') != 'potato_ai'"""
    with get_conn(db_path or DB_PATH) as conn:
        rows = conn.execute(sql).fetchall()

    buckets = defaultdict(list)
    for pmid, title, abstract, doi, field in rows:
        path = existing_fulltext_path(str(pmid), pdf_dir)
        if path is None:
            continue
        field = field if field in RESEARCH_FIELDS else DEFAULT_RESEARCH_FIELD
        buckets[field].append([pmid, title or "", abstract or "", doi or ""])

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    ordered = [f for f in RESEARCH_FIELDS if buckets.get(f)]

    index = []
    for field in ordered:
        sub = out_dir / field
        sub.mkdir(parents=True, exist_ok=True)
        csv_path = sub / f"{field}_{ts}.csv"
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(FIELDS)
            writer.writerows(buckets[field])
        index.append([field, len(buckets[field]), field, csv_path.name])

    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / f"fulltext_by_field_index_{ts}.csv", "w",
              encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["research_field", "count", "dir", "file"])
        writer.writerows(index)
    return index


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUTPUT_DIR / "handoff" / "fulltext_by_field"))
    args = ap.parse_args()
    index = export(Path(args.out))
    total = sum(r[1] for r in index)
    print(f"{total} 篇 -> {args.out}")
    for field, count, _dir, _file in index:
        print(f"  {field}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
