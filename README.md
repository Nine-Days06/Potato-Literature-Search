# 马铃薯文献批量下载与清洗系统

基于 NCBI E-utilities 批量获取 PubMed 马铃薯文献，解析到 SQLite，再经过机械规则、LLM 判定和人工复核，输出适合知识图谱或下游分析的结构化数据。

## 处理流程

1. **下载**：按检索式获取 PMID，分批下载 XML。支持日期切分、并发下载和断点恢复。
2. **解析**：把 XML 中的题录、摘要、关键词、MeSH、作者等信息写入 SQLite。
3. **硬过滤**：排除重复标题和空标题，空摘要文献转人工复核。
4. **验证与导出**：LLM 判断相关性并划分研究方向，人工复核后导出 CSV。
5. **可选全文**：按需下载 PMC OA、出版社 TDM 全文，并提供完整性检查与清理工具。

运行 `python main.py`（默认 `--step all`）只执行下载、解析和硬过滤。LLM 验证、人工复核、导出和全文下载需要显式指定步骤。

## 项目结构

```text
config/       settings.py、.env.example
downloader/   PubMed、OA PDF、TDM 下载与全文体检
parser/       XML 解析
cleaner/      硬过滤、LLM 验证、人工复核与导出
scripts/      增量更新、全文维护、补录与交付工具
utils/        数据库、日志、审计与通用函数
tests/        单元测试
data/         原始 XML、SQLite、全文与输出
main.py       主入口
requirements.txt
README.md
```

## 快速开始

```bash
pip install -r requirements.txt

# 复制 config/.env.example 为 config/.env。
# 至少填写对应 LLM 服务的 API Key，再运行核心三步。
python main.py

# LLM 二次验证
python main.py --step validate

# 修改 data/output/review/llm_review_pending_*.csv 后导入人工结论
python main.py --step import-review

# 导出
python main.py --step export
```

## 常用命令

| 用途 | 命令 |
|---|---|
| 仅下载 XML | `python main.py --step download` |
| 仅解析 | `python main.py --step parse --xml-dir data/raw_xml` |
| 仅硬过滤 | `python main.py --step clean` |
| 同步 LLM 验证 | `python main.py --step validate` |
| 智谱 Batch 验证 | `python main.py --step validate --batch` |
| 导入复核结果 | `python main.py --step import-review [--csv <文件>]` |
| 导出结果 | `python main.py --step export` |
| 自定义检索词 | `python main.py --query "potato AND drought"` |
| 下载 PMC OA 全文 | `python main.py --step pdf` |
| 重试失败的 PDF | `python main.py --step pdf-retry` |
| 生成 TDM 计划 | `python main.py --step tdm-plan` |
| 查看 TDM 规模 | `python main.py --step tdm` |
| 执行 TDM 下载 | `python main.py --step tdm --yes [--limit 5]` |

TDM 下载不加 `--yes` 时只打印规模和权限提示，不会发请求。新配置建议先用 `--limit 5` 验证权限。

## 配置

配置统一放在 `config/.env`。空值按未设置处理，使用默认值。

### LLM

`LLM_PROVIDER` 可取 `openai`（默认）、`deepseek` 或 `zhipu`。填入错误的 provider 会在导入配置时直接报错。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `OPENAI_BASE_URL` / `OPENAI_MODEL` | `http://127.0.0.1:3425/v1` / `group/ds4.1` | OpenAI 兼容网关 |
| `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | `https://api.deepseek.com` / `deepseek-v4-flash` | DeepSeek |
| `ZHIPU_MODEL` / `ZHIPU_BATCH_MODEL` | `glm-4-Flash-250414` / `glm-4-flash` | 智谱同步与 Batch 模型 |
| `LLM_BATCH_SIZE` / `LLM_CONCURRENCY` | `5` / `2` | 每次调用的文献数、并发批次数 |
| `LLM_MAX_TOKENS` / `LLM_TIMEOUT` | `8192` / `120` | 输出上限与超时时间 |
| `LLM_MAX_RETRIES` / `LLM_MAX_ROUNDS` | `3` / `2` | 单次调用重试、整轮重试 |
| `LLM_BATCH_POLL_INTERVAL` / `LLM_BATCH_TIMEOUT` | `30` / `86400` | Batch 轮询间隔与超时时间（秒） |

对应服务的 API Key 写在同文件中，例如 `OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`ZHIPU_API_KEY`。

### TDM 全文

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `WILEY_TDM_TOKEN` | 空 | Wiley TDM Client Token，按请求 IP 判断订阅权限 |
| `ELSEVIER_API_KEY` | 空 | Elsevier API Key，单独持有不包含正文访问权限 |
| `ELSEVIER_INSTTOKEN` | 空 | Elsevier 机构 token |
| `WILEY_TDM_INTERVAL` / `ELSEVIER_TDM_INTERVAL` | `10` / `2` | 请求间隔（秒） |
| `TDM_MAX_BYTES` / `TDM_TIMEOUT` | `52428800` / `120` | 单篇大小上限（50 MB）与请求超时 |

Springer 不需要 token：程序先查 Crossref 的 text-mining 链接，再从相应地址下载 PDF。能否取得正文取决于请求 IP 是否属于订阅机构。Elsevier 请求若没有机构 IP 或 `ELSEVIER_INSTTOKEN`，只会返回书目信息，程序会记为 `no_entitlement`。如需代理访问 NCBI，可设置 `PROXY`。

## 过滤与复核

硬过滤只处理记录完整性问题：

- 同一标题、期刊、年份的重复记录保留最小 PMID。
- 标题为空则排除。
- 摘要为空时不排除、不送 LLM，写入 `needs_review` 等待人工判断。

判定优先级为重复标题、空标题、空摘要。语言、摘要长度、年份和文章类型不再作为机械排除条件。

LLM 只输出 `RELEVANT` 或 `NOT_RELEVANT`。相关性口径是文献是否与马铃薯有关，包括以马铃薯为研究对象、材料、样品或背景的跨学科研究。研究马铃薯病原物、害虫或它们与寄主互作的文献，即使实验寄主写成番茄、烟草或本氏烟，也判为相关。物种认错、完全找不到马铃薯线索或仅同名异物时判为不相关；不确定时判为相关。

`RELEVANT` 文献同时从以下 16 个方向中选择一个 `research_field`：

分子生物学、遗传育种、栽培生理、植物保护、加工储藏、品质营养、产后处理、食品科学、营养与健康、生物医学与药理、材料与能源、环境与生态、机械与智能装备、产业经济、综述评论、其他。`NOT_RELEVANT` 的方向为空，缺失或越界时回落为“其他”。

待复核文件为 `data/output/review/llm_review_pending_*.csv`。在 `human_review` 列填写 `Y` 或 `N` 后运行 `--step import-review`。空摘要文献判 `Y` 后会建立 `llm_validation` 记录并进入正常导出流程。

提示词基准工具位于根目录：`bench_prompts.py`、`bench_run.py` 和 `bench_analyze.py`。比较提示词版本时每个版本运行 3 次取多数票：

```bash
python bench_run.py --repeat=3
python bench_analyze.py
```

## 全文获取与体检

全文步骤只处理复核通过的相关文献，使用前应先完成验证和人工复核。检索获取的是 XML 元数据，不是论文 PDF。

### 下载

- `--step pdf`：从 PMC S3 获取 OA PDF；没有 PDF 但有文本时保存 `.txt`。相关全文存到 `data/pdfs_relevant/<pmid>.pdf|.xml|.txt`。
- `--step pdf-retry`：从检查点或最新失败清单继续下载，网络失败项会重新查链接。
- `--step tdm`：通过 Wiley、Elsevier、Springer 的 TDM 接口获取订阅全文。下载前必须加 `--yes`。

### 完整性检查

```bash
# 默认只写体检 CSV；加 --apply 才隔离硬失败文件
python scripts/check_fulltext_integrity.py
python scripts/check_fulltext_integrity.py --limit 200
python scripts/check_fulltext_integrity.py --apply

# 单独重判 unparsed / no_text；主流程默认会调用 Docling
python scripts/recheck_with_docling.py

# weak 文件送入 LLM 独立复核
python scripts/llm_check_fulltext.py
```

体检判定包括 `ok`、`weak`、`unparsed`、`no_text`、`mismatch`、`non_english`。程序比较数据库标题与 PDF 前几页文本，结合字符 n-gram 处理老 PDF 丢失词间距的情况。解析失败的 PDF 会用 Docling 重判，扫描件使用 OCR 模式。

常用维护命令：

```bash
python scripts/export_fulltext_review.py
python scripts/check_doi_metadata.py
python scripts/build_redownload_targets.py
python scripts/build_delivery_package.py
python scripts/prune_bad_fulltext.py            # 默认 dry-run
python scripts/exclude_notice_fulltext.py       # 默认 dry-run
python scripts/export_missing_fulltext.py
```

`prune_bad_fulltext.py` 加 `--apply` 才会移动文件，同时写入排除名单，避免后续下载重新抓回。`exclude_notice_fulltext.py` 用于撤稿、撤稿声明和勘误文献，加 `--apply` 才执行。全文文件发生移动或替换前会记录到 `data/output/logs/fulltext_audit.jsonl`。

导出完成后会隔离判定已翻转的全文副本，空相关集合不会触发清理。

## 输出

数据库位于 `data/processed/potato_lit.db`，包含 `articles`、`filter_log`、`llm_validation` 和 `doi_backfill` 四张表。

`data/output/` 分为 6 个子目录：

| 目录 | 内容 |
|---|---|
| `exports/full/` | 全量交付 CSV |
| `exports/incremental/` | 增量交付 CSV |
| `review/` | 人工复核清单 |
| `failures/` | LLM、PDF、TDM 失败清单 |
| `cache/` | 检查点、批次结果和 OA 链接缓存 |
| `tdm/` | TDM 申请清单与下载计划 |

复核通过后的交付文件：

| 文件 | 说明 |
|---|---|
| `articles_raw_*.csv` | 15 个原始字段 |
| `llm_filtered_*.csv` | 17 列，附 `llm_verdict`、`llm_reason`、`research_field`、`human_review` |
| `by_field/<方向>/llm_filtered_by_field_*.csv` | 与 `llm_filtered_*.csv` 同结构 |
| `by_field/<方向>/articles_raw_by_field_*.csv` | 与 `articles_raw_*.csv` 同结构，不含 LLM 信息 |
| `llm_filtered_by_field_index_*.csv` | 各方向篇数、目录与文件名 |
| `articles_external_*.csv` | `source='potato_ai'` 的站点补录文献，无 PMID 列，附研究方向 |

三条 PubMed 导出路径（`articles_raw_*`、`llm_filtered_*`、`by_field/`）要求摘要非空，人工复核为 `Y` 的文献除外。站点补录文献只在 `articles_external_*.csv` 中导出。所有 CSV 使用带 BOM 的 `utf-8-sig` 编码。

## 增量更新

检索词或年份范围变化后，使用增量脚本只处理新增文献：

```bash
python scripts/incremental_update.py
python scripts/incremental_update.py --validate
python scripts/incremental_update.py --validate --export
python scripts/incremental_update.py --query "NEW_QUERY" --year-min 2015 --validate --export
python scripts/incremental_update.py --validate --batch
python scripts/incremental_update.py --export-since "2026-08-09T00:00:00"
python scripts/incremental_update.py --mark-removed
python scripts/incremental_update.py --skip-download --skip-parse --validate
```

增量下载把新旧 PMID 的差集写入 XML 批次，只提交完整成功的批次。未成功的 PMID 不并入累计清单，下次运行会继续重试。解析只处理本次新增批次，硬过滤只处理 `filter_log` 中尚无记录的新 PMID。

`--validate` 只验证尚未处理的文献；`--export` 导出本次运行开始后新增的复核通过文献。单独使用 `--export-since` 只执行导出。`--mark-removed` 将不再匹配检索条件的旧 PMID 记为 `query_removed`，这些记录会保留在库中，但不会进入后续验证、全文下载和交付导出。

## 测试

```bash
python -m unittest discover -s tests -q
```

测试使用临时数据库和模拟响应，不访问生产库或真实外部服务。
