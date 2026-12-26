"""摘要为空但有全文的文献：Docling 抽首页 → LLM 只做摘录 → 回填 articles.abstract。

只处理满足 _REVIEW_PASS_PREDICATE 的文献；LLM 被要求逐字照抄，不改写不翻译。
默认 dry-run，`--apply` 才写库。回填失败/被判定不合格的文献保持空摘要，
继续走「摘要为空转人工」的路径（导出层已排除空摘要）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import (  # noqa: E402
    DB_PATH, EXTERNAL_PDF_DIR, OUTPUT_DIR, PDF_DIR,
)
from utils.db import get_conn  # noqa: E402
from utils.audit import record  # noqa: E402
from utils.logger import get_logger  # noqa: E402
from cleaner.llm_validator import _REVIEW_PASS_PREDICATE  # noqa: E402
from downloader.fulltext_library import build_docling_command, existing_fulltext_path  # noqa: E402
from scripts.import_missing_fulltext import doi_to_stem  # noqa: E402

logger = get_logger(__name__)

MAX_CHARS = 7000
MIN_ABSTRACT_CHARS = 100

SYSTEM_PROMPT = """你是文献元数据抽取工具。输入是一篇论文的首页文本。
只做一件事：把其中的摘要（Abstract / Summary）原文逐字照抄出来。
规则：
- 逐字照抄，不改写、不翻译、不概括、不补全。
- 只输出正文摘要，不要带 "Abstract" 标题、关键词、作者单位、参考文献。
- 输入里没有摘要时返回空字符串，绝不臆造。
输出 JSON：{"abstract": "..."}"""


def clean_markdown(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    return re.sub(r"<[^>]+>", " ", text)


def targets(db_path: Path) -> list[dict]:
    sql = f"""
        SELECT a.pmid, a.doi, COALESCE(a.source, 'pubmed'), a.title, a.journal
        FROM articles a JOIN llm_validation v ON a.pmid = v.pmid
        WHERE {_REVIEW_PASS_PREDICATE}
          AND TRIM(COALESCE(a.abstract, '')) = ''
    """
    with get_conn(db_path) as conn:
        rows = conn.execute(sql).fetchall()
    out = []
    for pmid, doi, source, title, journal in rows:
        if source == "potato_ai":
            stem = doi_to_stem(doi or "")
            hits = sorted(EXTERNAL_PDF_DIR.glob(stem + ".*")) if stem else []
        else:
            path = existing_fulltext_path(pmid)
            hits = [path] if path else []
        if hits:
            out.append({"pmid": pmid, "title": title or "", "journal": journal or "",
                        "path": hits[0]})
    return out


def extract_texts(rows: list[dict], pages: str = "1-3",
                  ocr_mode: str = "auto") -> dict[str, str]:
    """Docling 抽文本，返回 {pmid: 文本}；解析失败的不出现在结果里。"""
    workdir = Path(tempfile.mkdtemp(prefix="abs_in_"))
    outdir = Path(tempfile.mkdtemp(prefix="abs_out_"))
    started = time.time()
    try:
        for row in rows:
            dest = workdir / row["path"].name
            try:
                os.link(row["path"], dest)
            except OSError:
                shutil.copy2(row["path"], dest)
        cmd = build_docling_command(workdir, outdir, pages, ocr_mode)
        logger.info("Docling: " + " ".join(cmd))
        subprocess.run(cmd, check=True)

        texts = {}
        for row in rows:
            md = next(outdir.rglob(row["path"].stem + ".md"), None)
            if md is None:
                logger.warning(f"Docling 无输出: {row['pmid']} {row['path'].name}")
                continue
            body = clean_markdown(md.read_text(encoding="utf-8", errors="replace"))
            texts[row["pmid"]] = body[:MAX_CHARS]
        logger.info(f"Docling 抽取完成 {len(texts)}/{len(rows)} 篇，{time.time() - started:.0f}s")
        return texts
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(outdir, ignore_errors=True)


def ask_llm(title: str, body: str) -> str:
    from cleaner.llm_validator import _build_client

    client, model, kwargs, _ = _build_client()
    if client is None:
        raise RuntimeError("LLM 客户端未配置")
    prompt = f"Title: {title}\n\n--- 首页文本 ---\n{body}"
    for attempt in range(1, 3):
        try:
            resp = client.chat.completions.create(
                messages=[{"role": "system", "content": SYSTEM_PROMPT},
                          {"role": "user", "content": prompt}],
                **{**kwargs, "model": model},
            )
            raw = (resp.choices[0].message.content or "").strip()
            raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
            data = json.loads(raw)
            return (data.get("abstract") or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"LLM 第 {attempt} 次失败: {exc}")
    return ""


def plausible(text: str) -> str | None:
    """抽出明显不合格的结果（太短、含目录/参考文献特征）。"""
    if len(text) < MIN_ABSTRACT_CHARS:
        return None
    low = text.lower()
    if low.count("references") > 2 or low.count("doi.org") > 3:
        return None
    return text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认 dry-run）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--pmids", default="", help="逗号分隔，只处理这些")
    ap.add_argument("--ocr-mode", default="auto", choices=("auto", "ocr", "none"))
    ap.add_argument("--pages", default="1-3")
    ap.add_argument("--from-report", default="",
                    help="跳过抽取，直接用已有 JSON 报告写库")
    args = ap.parse_args()

    if args.from_report:
        results = json.loads(Path(args.from_report).read_text(encoding="utf-8"))
        done = [r for r in results if r.get("status") == "ok"]
        if not args.apply:
            logger.info(f"dry-run：报告里 {len(done)} 篇可回填（加 --apply 写库）")
            return 0
        with get_conn(DB_PATH) as conn:
            for r in done:
                conn.execute("UPDATE articles SET abstract = ? WHERE pmid = ?",
                             (r["abstract"], r["pmid"]))
        with get_conn(DB_PATH) as conn:
            for r in done:
                record("abstract_backfill", r["pmid"], chars=r["chars"])
        logger.info(f"已写库 {len(done)} 篇")
        return 0

    rows = targets(DB_PATH)
    if args.pmids:
        keep = {x.strip() for x in args.pmids.split(",") if x.strip()}
        rows = [r for r in rows if r["pmid"] in keep]
    if args.limit:
        rows = rows[: args.limit]
    logger.info(f"待补摘要 {len(rows)} 篇（有全文、摘要为空、复核通过）")
    if not rows:
        return 0

    texts = extract_texts(rows, pages=args.pages, ocr_mode=args.ocr_mode)
    results, ok = [], 0
    for row in rows:
        body = texts.get(row["pmid"])
        if not body:
            results.append({**{k: row[k] for k in ("pmid", "title", "journal")},
                            "abstract": "", "status": "no_text"})
            continue
        text = plausible(ask_llm(row["title"], body))
        status = "ok" if text else "no_abstract"
        if text:
            ok += 1
        results.append({**{k: row[k] for k in ("pmid", "title", "journal")},
                        "abstract": text or "", "status": status,
                        "chars": len(text or "")})
        logger.info(f"{row['pmid']} {status} {len(text or '')} 字符")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(OUTPUT_DIR) / "handoff"
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / f"abstract_backfill_{ts}.json"
    report.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    logger.info(f"{'回填' if args.apply else 'dry-run'}：成功 {ok}/{len(rows)}，清单 {report}")

    if args.apply and ok:
        with get_conn(DB_PATH) as conn:
            for r in results:
                if r["status"] != "ok":
                    continue
                conn.execute("UPDATE articles SET abstract = ? WHERE pmid = ?",
                             (r["abstract"], r["pmid"]))
                record("abstract_backfill", r["pmid"], chars=r["chars"])
        logger.info(f"已写库 {ok} 篇")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
