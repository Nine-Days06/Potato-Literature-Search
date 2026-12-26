"""站点文献（potato-ai.top）单独导出：一份 CSV + 全文硬链接。

`--scope site`（默认）取站点全量：读 `potato_ai_literature_coverage.csv` 的
7,290 个唯一 DOI，按 DOI 回查库内记录——原本就在 PubMed 的用真 PMID，
补录进库的用 `x` + DOI sha1 前 12 位。`--scope imported` 只要 source='potato_ai'。

CSV 固定四列 pmid,title,abstract,doi，摘要为空照样输出（不做筛选）。
默认 dry-run，`--apply` 才写 CSV / 建硬链接；目标已有同名文件时跳过，不覆盖。
"""
from __future__ import annotations

import argparse
import csv
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import DB_PATH, EXTERNAL_PDF_DIR, OUTPUT_DIR  # noqa: E402
from utils.db import get_conn  # noqa: E402
from utils.logger import get_logger  # noqa: E402
from cleaner.llm_validator import _REVIEW_PASS_PREDICATE  # noqa: E402
from scripts.import_missing_fulltext import doi_to_stem  # noqa: E402

logger = get_logger(__name__)

FIELDS = ["pmid", "title", "abstract", "doi"]
COVERAGE = Path(__file__).resolve().parents[1] / "data/output/handoff/potato_ai_literature_coverage.csv"


def _fulltext(pmid: str, doi: str):
    if pmid.isdigit():
        from downloader.fulltext_library import existing_fulltext_path
        return existing_fulltext_path(pmid)
    stem = doi_to_stem(doi or "")
    hits = sorted(EXTERNAL_PDF_DIR.glob(stem + ".*")) if stem else []
    return hits[0] if hits else None


def collect_site(db_path: Path, coverage: Path, only_relevant: bool) -> list[dict]:
    """站点全量：覆盖表给 DOI/pmid，摘要与标题回查库内记录。"""
    site = list(csv.DictReader(open(coverage, encoding="utf-8-sig")))
    sql = f"""
        SELECT a.pmid, a.title, a.abstract, a.doi,
               CASE WHEN {_REVIEW_PASS_PREDICATE} THEN 1 ELSE 0 END
        FROM articles a LEFT JOIN llm_validation v ON a.pmid = v.pmid
    """
    with get_conn(db_path) as conn:
        rows = conn.execute(sql).fetchall()
    by_doi = {(d or "").strip().lower().rstrip("."): (p, t, ab, d, ok)
              for p, t, ab, d, ok in rows if (d or "").strip()}
    by_pmid = {p: (p, t, ab, d, ok) for p, t, ab, d, ok in rows}

    out, seen = [], set()
    for r in site:
        doi = (r["site_doi"] or "").strip().lower().rstrip(".")
        if not doi or doi in seen:
            continue
        seen.add(doi)
        # 覆盖表里的 pmid 是当初比对的结果，优先用它回查（DOI 可能被 PubMed 改写过）
        pmid = r["pmid"] if r["in_db"] == "Y" else ""
        rec = by_pmid.get(pmid) or by_doi.get(doi)
        if not rec:
            continue
        if only_relevant and not rec[4]:
            continue
        pmid = pmid or rec[0]
        title = rec[1] or r["site_title"] or ""
        out.append({"pmid": pmid, "title": title, "abstract": rec[2] or "",
                    "doi": rec[3] or r["site_doi"] or "",
                    "file": _fulltext(pmid, rec[3] or "")})
    return out


def collect_imported(db_path: Path) -> list[dict]:
    """只要 source='potato_ai' 的补录文献（无真 PMID 的那批）。"""
    sql = f"""
        SELECT a.pmid, a.title, a.abstract, a.doi
        FROM articles a JOIN llm_validation v ON a.pmid = v.pmid
        WHERE {_REVIEW_PASS_PREDICATE}
          AND a.source = 'potato_ai'
        ORDER BY a.pub_year, a.pmid
    """
    with get_conn(db_path) as conn:
        rows = conn.execute(sql).fetchall()
    return [{"pmid": pmid, "title": title or "", "abstract": abstract or "",
             "doi": doi or "", "file": _fulltext(pmid, doi or "")}
            for pmid, title, abstract, doi in rows]


def link(src: Path, dest_dir: Path) -> str:
    dest = dest_dir / src.name
    if dest.exists():
        return "exists"
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dest)
        return "linked"
    except OSError:
        shutil.copy2(src, dest)
        return "copied"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-csv", default="")
    ap.add_argument("--link-dir", default="", help="PDF 硬链接目标目录")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--scope", default="site", choices=("site", "imported"))
    ap.add_argument("--coverage", default=str(COVERAGE))
    ap.add_argument("--include-irrelevant", action="store_true",
                    help="site 口径下把未通过复核的也导出")
    args = ap.parse_args()

    if args.scope == "site":
        rows = collect_site(DB_PATH, Path(args.coverage), not args.include_irrelevant)
    else:
        rows = collect_imported(DB_PATH)
    if args.limit:
        rows = rows[: args.limit]
    with_file = [r for r in rows if r["file"]]
    logger.info(f"站点文献（{args.scope}）{len(rows)} 篇，其中 {len(with_file)} 篇有全文")

    if not args.apply:
        return 0

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = Path(args.out_csv) if args.out_csv else \
        Path(OUTPUT_DIR) / "handoff" / f"site_literature_{ts}.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    stat = {"linked": 0, "copied": 0, "exists": 0}
    if args.link_dir:
        target = Path(args.link_dir)
        for r in with_file:
            stat[link(r["file"], target)] += 1
    logger.info(f"CSV: {csv_path} ({len(rows)} 行)")
    if args.link_dir:
        logger.info(f"硬链接 -> {args.link_dir}: {stat}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
