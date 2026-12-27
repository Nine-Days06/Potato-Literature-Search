"""把浏览器下载目录里的 PDF 回填到 data/pdfs_relevant/<pmid>.pdf。

身份判定用标题比对（PDF 前 1500 字符 vs 库内标题），因为文件名里的 PII/DOI
抽取顺序不可靠、参考文献 DOI 会把文件配到被引论文上。命中要求 cover>=0.8 且领先第二名 0.1。

候选集 = 复核通过但本地缺文件的文献。默认 dry-run，--apply 才复制；已有目标文件不覆盖。
"""
from __future__ import annotations

import argparse
import collections
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import DB_PATH  # noqa: E402
from utils.audit import record  # noqa: E402
from utils.db import get_conn  # noqa: E402
from scripts.llm_check_fulltext import extract_pdf_text  # noqa: E402

DOWNLOAD_DIR = Path.home() / "Downloads"
PDF_DIR = ROOT / "data/pdfs_relevant"
DOI_BYTES = re.compile(rb"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
STOP = {"a", "an", "the", "of", "and", "in", "on", "for", "to", "with", "by", "from", "at", "via", "using"}


def doi_in_bytes(path: Path) -> str:
    """PDF 元数据里反复出现的 DOI 比正文抽取可靠：pypdf 的阅读顺序常把参考文献排到前 1500 字符。"""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    counts = collections.Counter(d.decode("ascii").lower().rstrip(".,;") for d in DOI_BYTES.findall(data))
    return counts.most_common(1)[0][0] if counts else ""
NAME_DOI = (
    (re.compile(r"^(s\d{4,5}-\d{3}-\d{5}-[\dx])$"), "10.1007/{}"),  # Springer: s11274-026-05302-4
    (re.compile(r"^(acs\.[a-z]+\.\w+)$"), "10.1021/{}"),            # ACS: acs.jafc.6c06560
    (re.compile(r"^(jacs|est|jafc)\.(\w+)$"), "10.1021/acs.{}.{}"),  # 老版 ACS 文件名
)


def doi_from_name(stem: str) -> str:
    s = stem.lower()
    for pat, fmt in NAME_DOI:
        m = pat.match(s)
        if m:
            return fmt.format(*m.groups())
    return ""


def norm(text: str) -> str:
    return " " + " ".join(re.findall(r"[a-z0-9]+", (text or "").lower())) + " "


def cover(title: str, body: str) -> float:
    toks = {t for t in norm(title).split() if t not in STOP and len(t) > 2}
    return sum(1 for t in toks if f" {t} " in body) / len(toks) if toks else 0.0


def candidates() -> list[tuple[str, str, str]]:
    with get_conn(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT a.pmid, a.title, COALESCE(a.doi, '') FROM articles a JOIN llm_validation v ON v.pmid = a.pmid "
            "WHERE (v.human_review = 'Y' OR (v.human_review IS NULL AND v.llm_verdict = 'RELEVANT')) "
            "AND NOT EXISTS (SELECT 1 FROM filter_log f WHERE f.pmid = v.pmid AND f.stage = 'query_removed') "
            "AND COALESCE(a.source, 'pubmed') != 'potato_ai' AND a.title != ''"
        ).fetchall()
    return [(p, t, d.lower()) for p, t, d in rows if not any((PDF_DIR / f"{p}{e}").exists() for e in (".pdf", ".txt", ".xml"))]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-cover", type=float, default=0.95)
    ap.add_argument("--only", default="", help="逗号分隔的 PMID 白名单；候选集缩小到这几篇时标题匹配才可靠")
    args = ap.parse_args()

    subs = candidates()
    if args.only:
        keep = set(args.only.split(","))
        subs = [s for s in subs if s[0] in keep]
    print(f"缺全文的相关文献 {len(subs)} 篇")
    files = [p for p in sorted(DOWNLOAD_DIR.glob("*.pdf")) if not re.search(r"_si(_\d+)?$", p.stem)]
    print(f"下载目录 PDF {len(files)} 个")

    results = []
    for f in files:
        body = norm(extract_pdf_text(f, 6000)[0][:1500])
        name_doi = doi_from_name(f.stem) or doi_in_bytes(f)
        by_doi = next((p for p, _, d in subs if name_doi and d == name_doi), None)
        scored = sorted(((cover(t, body), p) for p, t, _ in subs), reverse=True)[:2]
        top = scored[0] if scored else (0.0, None)
        second = scored[1][0] if len(scored) > 1 else 0.0
        if by_doi:
            results.append((f, by_doi, 1.0, True))
            continue
        ok = top[0] >= args.min_cover and top[0] - second >= 0.1
        results.append((f, top[1], top[0], ok))

    seen = set()
    for f, pmid, c, ok in results:
        if ok and pmid not in seen:
            seen.add(pmid)
            print(f"{'COPY' if args.apply else 'WOULD'} {f.name[:70]} -> {pmid}.pdf  cover={c:.2f}")
        else:
            print(f"SKIP {f.name[:60]}  best={pmid} cover={c:.2f}")

    if args.apply:
        for f, pmid, _, ok in results:
            dest = PDF_DIR / f"{pmid}.pdf"
            if ok and not dest.exists():
                shutil.copy2(f, dest)
                record("downloads_backfill", pmid, path=dest, src=f.name)
    print(f"可回填 {len(seen)}" + ("" if args.apply else "（dry-run，加 --apply 落盘）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

