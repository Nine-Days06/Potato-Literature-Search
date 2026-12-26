"""按 PMID 导出全文下载渠道（只读：数据库 + 全文目录 + worker progress）。

渠道标签固定为：PMC/OA、外置下载器(sci-hub)、浏览器脚本抓取、OA脚本补漏、人工补下、无可用渠道。
判定顺序见 AGENTS.md「全文获取渠道分类」一节。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import DB_PATH, OUTPUT_DIR, SUBDIR_EXPORT_FULL  # noqa: E402
from cleaner.llm_validator import _REVIEW_PASS_PREDICATE  # noqa: E402
from downloader.fulltext_library import existing_fulltext_path  # noqa: E402
from utils.db import get_conn  # noqa: E402

CACHE = OUTPUT_DIR / "cache"
SCIHUB_CUTOFF = datetime(2026, 10, 26, tzinfo=timezone.utc).timestamp()
BROWSER_PROGRESS = ["epmc_oa_progress", "proxy_progress_asm", "proxy_progress_tandf", "elsevier_progress", "oup_progress", "cambridge_progress", "ar_progress"]
OA_PROGRESS = ["openalex_oa_progress"]
SUB_PREFIXES = ("10.1002/", "10.1111/", "10.1016/", "10.1007/", "10.1038/", "10.1186/", "10.1021/", "10.1080/", "10.1093/", "10.1128/", "10.1146/", "10.1094/", "10.1099/")


def load_progress(names: list[str]) -> tuple[set[str], set[str]]:
    """返回 (pmid 或doi 集合, 成功集合)；openalex 用 DOI 做键，所以统一按字符串比。"""
    ok = set()
    for n in names:
        p = CACHE / f"{n}.json"
        if not p.exists():
            continue
        data = json.loads(p.read_text(encoding="utf-8"))
        for k, v in data.items():
            s = v.get("status") if isinstance(v, dict) else v
            if s in ("downloaded", "ok", "exists"):
                ok.add(k.lower())
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    browser_ok = load_progress(BROWSER_PROGRESS)
    oa_ok = load_progress(OA_PROGRESS)
    with get_conn(DB_PATH) as conn:
        rows = conn.execute(
            f"""SELECT a.pmid, a.doi, a.title, a.pmc_id
                FROM articles a JOIN llm_validation v ON v.pmid = a.pmid
                WHERE {_REVIEW_PASS_PREDICATE}
                  AND COALESCE(a.source, 'pubmed') != 'potato_ai'
                  AND (TRIM(COALESCE(a.abstract, '')) != ''
                       OR v.human_review = 'Y')"""
        ).fetchall()

    out, stat = [], {}
    for pmid, doi, title, pmc_id in rows:
        path = existing_fulltext_path(pmid)
        d = (doi or "").lower()
        if not path:
            tag = "无可用渠道"
        elif pmid in browser_ok or d in browser_ok:
            tag = "浏览器脚本抓取"
        elif pmid in oa_ok or d in oa_ok:
            tag = "OA脚本补漏"
        elif path.suffix == ".txt" or pmc_id:
            tag = "PMC/OA"
        elif path.stat().st_mtime <= SCIHUB_CUTOFF:
            tag = "外置下载器(sci-hub)"
        elif d.startswith(SUB_PREFIXES):
            tag = "浏览器脚本抓取"
        else:
            tag = "人工补下"
        stat[tag] = stat.get(tag, 0) + 1
        out.append((pmid, doi or "", title or "", tag))

    out.sort(key=lambda r: (0, int(r[0])) if r[0].isdigit() else (1, r[0]))
    dest = Path(args.out) if args.out else OUTPUT_DIR / SUBDIR_EXPORT_FULL / f"fulltext_channel_by_pmid_{datetime.now():%Y%m%d_%H%M%S}.csv"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 分类统计写进前几行的右侧空白列：不新增行、不改正文列，Excel 打开即见分布。
    summary = [f"{k}: {v} ({v / len(out):.1%})"
               for k, v in sorted(stat.items(), key=lambda x: -x[1])]
    with open(dest, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["pmid", "doi", "title", "标记", "统计"])
        for i, row in enumerate(out):
            w.writerow(list(row) + [summary[i] if i < len(summary) else ""])
    print(f"{len(out)} 篇 -> {dest}")
    for k, v in sorted(stat.items(), key=lambda x: -x[1]):
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
