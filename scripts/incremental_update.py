#!/usr/bin/env python3
# scripts/incremental_update.py
"""
增量更新流水线
用于搜索词/年份范围变更后的增量处理

与主流水线对齐：
- 默认 (无参数)：仅跑步骤 1-3（下载 → 解析 → 硬过滤）
- --validate：先跑 1-3，再跑 LLM 二次验证（步骤 5）
- --export：增量导出本次运行新增的复核通过文献（步骤 6）
- --export-since "TIMESTAMP"：**仅**导出该时间后新增的复核通过文献（不跑 1-3）

注意：--export/ --export-since 未搭配 --validate 时为"仅导出"模式，不会执行步骤 1-3。
--export-since 的时间戳必须晚于上一次 LLM 验证时间，否则会导出全部历史文献
（运行时会打印告警）。

用法：
    python scripts/incremental_update.py                          # 仅 1-3 步（下载/解析/硬过滤）
    python scripts/incremental_update.py --validate               # 1-3 步 + LLM 验证
    python scripts/incremental_update.py --export                 # 仅增量导出（本次运行新增）
    python scripts/incremental_update.py --validate --export      # 1-3 步 + 验证 + 导出（完整增量）
    python scripts/incremental_update.py --query "new" --year-min 2015 --validate --export  # 完整增量
    python scripts/incremental_update.py --skip-download --validate  # 跳过下载，只跑验证
    python scripts/incremental_update.py --export-since "2026-08-09T00:00:00"  # 仅导出该时间后新增
    python scripts/incremental_update.py --mark-removed           # 标记被排除的旧 PMID
"""

import argparse
import sys
from pathlib import Path

# 确保项目根目录在 Python 路径中
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from downloader.incremental_downloader import run_incremental_download, get_removed_pmids, pending_xml_files
from parser.xml_parser import run_parse
from cleaner.hard_filter import run_incremental_hard_filter, mark_removed_pmids, restore_matching_pmids
from cleaner.llm_validator import (
    run_validation,
    export_incremental_raw_csv,
    export_incremental_filtered_csv,
    export_by_research_field,
)
from config.settings import RAW_XML_DIR, DB_PATH, LOG_DIR
from utils.db import init_db
from utils.logger import get_logger

logger = get_logger("incremental_update", log_dir=LOG_DIR)


def main():
    parser = argparse.ArgumentParser(
        description="马铃薯文献增量更新流水线（与主流水线步骤对齐）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
步骤对齐说明（同 main.py --step）：
  默认 (无参数)     → 仅 1-3 步：下载 → 解析 → 硬过滤
  --validate       → 步骤 5：LLM 二次验证（增量，跳过已验证/已过滤）
  --export         → 步骤 6：增量导出本次运行新增的复核通过文献
  --export-since   → 步骤 6：增量导出指定时间后的复核通过文献

示例：
  # 1. 仅核心三步（下载/解析/硬过滤）——最常用
  python scripts/incremental_update.py

  # 2. 核心三步 + LLM 验证
  python scripts/incremental_update.py --validate

  # 3. 核心三步 + 验证 + 导出（完整增量）
  python scripts/incremental_update.py --validate --export

  # 4. 搜索词优化 + 年份扩大 + 完整增量
  python scripts/incremental_update.py --query "NEW_QUERY" --year-min 2015 --validate --export

  # 5. 下载解析已手动跑过，只跑验证
  python scripts/incremental_update.py --skip-download --skip-parse --validate

  # 6. 使用智谱 Batch API 加速验证
  python scripts/incremental_update.py --validate --batch

  # 7. 仅增量导出（指定时间戳后新增的复核通过文献）
  python scripts/incremental_update.py --export-since "2026-08-09T00:00:00"

  # 8. 标记因查询词变化不再匹配的旧 PMID（可选，软保留不删除）
  python scripts/incremental_update.py --mark-removed
        """
    )

    # 查询参数
    parser.add_argument(
        "--query", default=None,
        help="新搜索词（默认用 settings.PUBMED_QUERY）"
    )
    parser.add_argument(
        "--year-min", type=int, default=None,
        help="新最小年份（默认用 settings.SEARCH_YEAR_MIN）"
    )
    parser.add_argument(
        "--year-max", type=int, default=None,
        help="新最大年份（默认用 settings.SEARCH_YEAR_MAX）"
    )

    # 阶段控制（skip-* 用于跳过默认步骤）
    parser.add_argument(
        "--skip-download", action="store_true",
        help="跳过下载阶段（假设 XML 已就绪）"
    )
    parser.add_argument(
        "--skip-parse", action="store_true",
        help="跳过解析阶段"
    )
    parser.add_argument(
        "--skip-filter", action="store_true",
        help="跳过硬过滤阶段"
    )

    # 显式启用的额外步骤（对齐 main.py --step）
    parser.add_argument(
        "--validate", action="store_true",
        help="运行 LLM 二次验证（步骤 5，增量模式）"
    )
    parser.add_argument(
        "--batch", action="store_true",
        help="LLM 验证使用智谱 Batch API（仅 zhipu provider 有效，需配合 --validate）"
    )
    parser.add_argument(
        "--export", action="store_true",
        help="增量导出本次运行新增的复核通过文献（步骤 6）"
    )
    parser.add_argument(
        "--export-since", default=None,
        help="仅导出该时间后新增的复核通过文献，不执行步骤 1-3 "
             "(ISO 格式，如 2026-08-09T00:00:00；须晚于上次验证时间)"
    )

    # 可选：标记被排除的 PMID
    parser.add_argument(
        "--mark-removed", action="store_true",
        help="标记因查询词/年份变化而不再匹配的旧 PMID（写入 filter_log，stage=query_removed）"
    )

    args = parser.parse_args()

    # 初始化数据库
    init_db(DB_PATH)

    # 步骤选择：--export / --export-since 若未搭配 --validate，视为"仅导出"模式，
    # 不执行默认的 1-3 步。此前这段判断只体现在日志里而未用于控制流程，
    # 导致 --export-since（文档定义为"仅增量导出"）仍会先跑下载/解析/硬过滤。
    export_only = bool(args.export or args.export_since) and not args.validate

    logger.info("=" * 60)
    logger.info("增量更新流水线启动")
    logger.info(f"数据库: {DB_PATH}")
    logger.info(f"参数: query={args.query}, year_min={args.year_min}, year_max={args.year_max}")
    logger.info(f"模式: {'仅导出（跳过步骤 1-3）' if export_only else '默认步骤(1-3)=是'}, "
                f"validate={'是' if args.validate else '否'}, "
                f"export={'是' if args.export or args.export_since else '否'}")
    logger.info(f"跳过: download={args.skip_download}, parse={args.skip_parse}, filter={args.skip_filter}")
    logger.info("=" * 60)

    # 记录开始时间（用于 --export 默认增量导出）
    from utils import now_iso
    start_time = now_iso()

    # 1. 增量下载（默认步骤 1）
    new_xml_files = []
    if args.skip_download:
        logger.info("跳过下载阶段")
    elif export_only:
        logger.info("仅导出模式，跳过下载阶段")
    else:
        new_xml_files = run_incremental_download(
            new_query=args.query,
            new_year_min=args.year_min,
            new_year_max=args.year_max
        )
        if not new_xml_files:
            logger.info("无新增 PMID 下载，检查后续是否有增量数据...")

    # 2. 解析 XML -> SQLite（默认步骤 2）
    if args.skip_parse:
        logger.info("跳过解析阶段")
    elif export_only:
        logger.info("仅导出模式，跳过解析阶段")
    else:
        logger.info("开始解析 XML...")
        run_parse(
            xml_dir=RAW_XML_DIR,
            db_path=DB_PATH,
            xml_files=(None if args.skip_download else sorted(
                set(new_xml_files) | set(pending_xml_files(RAW_XML_DIR, DB_PATH))
            )),
        )
        logger.info("解析完成")

    # 同步检索范围后再过滤，避免已移除的旧记录继续占据重复组的保留名额。
    if args.mark_removed:
        removed = getattr(new_xml_files, "removed_pmids", None)
        if removed is None:
            removed = get_removed_pmids(
                new_query=args.query,
                new_year_min=args.year_min,
                new_year_max=args.year_max
            )
        if removed:
            mark_removed_pmids(DB_PATH, removed)
            logger.info(f"已标记 {len(removed)} 篇旧 PMID 为 query_removed")

    matched = getattr(new_xml_files, "matched_pmids", None)
    if matched is not None:
        restored = restore_matching_pmids(DB_PATH, matched)
        logger.info(f"恢复重新命中的 PMID {restored} 篇")

    # 3. 增量硬过滤（默认步骤 3）
    if args.skip_filter:
        logger.info("跳过硬过滤阶段")
    elif export_only:
        logger.info("仅导出模式，跳过硬过滤阶段")
    else:
        logger.info("开始增量硬过滤...")
        run_incremental_hard_filter(DB_PATH)
        logger.info("硬过滤完成")


    # 5. LLM 验证（--validate 显式启用，对齐 main.py --step validate）
    if args.validate:
        logger.info("开始 LLM 验证（增量模式）...")
        run_validation(batch_mode=args.batch)
        logger.info("LLM 验证完成")
    else:
        logger.info("跳过 LLM 验证阶段（使用 --validate 启用）")

    # 6. 增量导出（--export 或 --export-since 显式启用，对齐 main.py --step export）
    if args.export_since or args.export:
        if args.export_since:
            logger.info(f"开始增量导出 (since={args.export_since})...")
            since = args.export_since
        else:
            # --export：导出本次运行开始时间后新增的复核通过文献
            logger.info("开始增量导出（本次运行新增）...")
            since = start_time
        path = export_incremental_raw_csv(since)
        exported = bool(path)
        if path:
            logger.info(f"增量导出完成: {path}")
        else:
            logger.info("增量导出: 无新增数据")

        filtered_path = export_incremental_filtered_csv(since)
        exported = exported or bool(filtered_path)
        if filtered_path:
            logger.info(f"增量导出（含研究方向）完成: {filtered_path}")

        field_paths = export_by_research_field(since_timestamp=since)
        exported = exported or bool(field_paths)
        if field_paths:
            logger.info(f"按研究方向拆分导出: {len(field_paths)} 个文件")

        if exported:
            from downloader.fulltext_library import prune_relevant_fulltext
            prune_relevant_fulltext()

    logger.info("=" * 60)
    logger.info("✅ 增量更新流水线完成")
    logger.info(f"输出目录: {RAW_XML_DIR.parent / 'output'}")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
