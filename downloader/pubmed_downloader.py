# downloader/pubmed_downloader.py
"""
NCBI E-utilities 批量下载器
流程：
  1. esearch  — 按日期切片探数，命中超阈值时对半递归细分（年→月→日）
  2. efetch   — 叶子切片内翻页取全 PMID，规避单查询 10k retstart 硬上限
  3. efetch   — 按批次下载 XML，保存到 raw_xml 目录
  4. 断点续传 — 已下载的批次自动跳过
"""

import re
import time
import json
import threading
import requests
from lxml import etree
from datetime import date, datetime, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from config.settings import (
    NCBI_API_KEY, NCBI_EMAIL,
    REQUEST_INTERVAL, EFETCH_BATCH_SIZE,
    PUBMED_QUERY, RAW_XML_DIR,
    SEARCH_YEAR_MIN, SEARCH_YEAR_MAX, SEARCH_SLICE_YEARS,
    LOG_DIR,
)
from utils.logger import get_logger

logger = get_logger("downloader", log_dir=LOG_DIR)

# 全局速率限制器，保证并发请求不超出 NCBI API 频率限制
class _RateLimiter:
    def __init__(self, interval: float):
        self.interval = interval
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self):
        with self._lock:
            now = time.time()
            elapsed = now - self._last
            if elapsed < self.interval:
                time.sleep(self.interval - elapsed)
            self._last = time.time()

_rate_limiter = _RateLimiter(REQUEST_INTERVAL)

EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


# ── 内部工具函数 ──────────────────────────────────────────────

def _base_params() -> dict:
    p = {"email": NCBI_EMAIL, "tool": "potato_lit_pipeline"}
    if NCBI_API_KEY:
        p["api_key"] = NCBI_API_KEY
    return p


def _request_with_retry(send, url: str, params: dict, retries: int = 5) -> requests.Response:
    """带重试的 HTTP 请求（处理 429 / 5xx）

    send: 接收 (url, params) 并返回 Response 的可调用对象
    """
    for attempt in range(1, retries + 1):
        try:
            r = send(url, params)
            if r.status_code == 429:
                wait = 2 ** attempt
                logger.warning(f"Rate limited, waiting {wait}s (attempt {attempt})")
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if attempt == retries:
                raise
            logger.warning(f"Request failed ({e}), retrying {attempt}/{retries}")
            time.sleep(2 ** attempt)


def _get(url: str, params: dict, retries: int = 5) -> requests.Response:
    """带重试的 GET 请求（处理 429 / 5xx）"""
    return _request_with_retry(
        lambda u, p: requests.get(u, params=p, timeout=60), url, params, retries
    )


def _post(url: str, params: dict, retries: int = 5) -> requests.Response:
    """带重试的 POST 请求（避免 URL 过长 414 错误）"""
    return _request_with_retry(
        lambda u, p: requests.post(u, data=p, timeout=60), url, params, retries
    )


def _safe_json(r: requests.Response) -> dict:
    """处理 NCBI 可能返回的带非法控制字符的 JSON"""
    try:
        return r.json()
    except (json.JSONDecodeError, requests.exceptions.JSONDecodeError) as e:
        logger.warning(f"检测到非法 JSON 响应，尝试修复... ({e})")
        # 常见问题：JSON 字符串中包含未转义的换行符
        # 将原始控制字符替换为转义后的（特别是换行符）
        # 这里简单起见，先把 \n \r 替换掉，因为它们最常导致解析失败
        text = r.text.replace('\n', '\\n').replace('\r', '\\r')
        # 同时也移除其他不可见控制字符
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
        try:
            return json.loads(text)
        except Exception as e2:
            logger.error(f"修复后仍无法解析 JSON。原始片段: {r.text[:500]}")
            raise e2


# ── Step 1 & 2：esearch 获取 PMID 列表 ───────────────────────

# NCBI retstart 硬上限 10000；叶子阈值留余量防切分期间新文献入库顶破
SAFE_LEAF_COUNT = 9500
PMID_PAGE_SIZE = 5000
FETCH_HARD_LIMIT = 10000


def _generate_year_slices(slice_size: int = 5) -> list[tuple[int, int]]:
    """将全局年份范围按 slice_size 切分为多个子区间"""
    slices = []
    start = SEARCH_YEAR_MIN
    while start <= SEARCH_YEAR_MAX:
        end = min(start + slice_size - 1, SEARCH_YEAR_MAX)
        slices.append((start, end))
        start = end + 1
    return slices


def _year_range_to_dates(lo: int, hi: int) -> tuple[date, date]:
    return date(lo, 1, 1), date(hi, 12, 31)


def _split_date_range(lo: date, hi: date) -> tuple[tuple[date, date], tuple[date, date]] | None:
    """对半拆分为互斥相邻两段；已细到单日返回 None 终止递归"""
    if lo >= hi:
        return None
    mid = lo + (hi - lo) // 2
    return (lo, mid), (mid + timedelta(days=1), hi)


def _esearch_count(query: str, mindate: str, maxdate: str) -> int:
    """只取命中总数（retmax=0，POST），供切分决策"""
    params = {
        **_base_params(),
        "db": "pubmed",
        "term": query,
        "datetype": "pdat",
        "mindate": mindate,
        "maxdate": maxdate,
        "retmax": 0,
        "retmode": "json",
    }
    _rate_limiter.wait()
    r = _post(f"{EUTILS_BASE}/esearch.fcgi", params)
    result = _safe_json(r)["esearchresult"]
    if "ERROR" in result:
        logger.error(f"NCBI Search Error: {result['ERROR']}")
        raise RuntimeError(result["ERROR"])
    return int(result["count"])


def _fetch_page_by_date(query: str, mindate: str, maxdate: str) -> list[str]:
    """叶子切片内翻页取全 PMID（usehistory + efetch uilist，GET 不带 term）"""
    params = {
        **_base_params(),
        "db": "pubmed",
        "term": query,
        "datetype": "pdat",
        "mindate": mindate,
        "maxdate": maxdate,
        "usehistory": "y",
        "retmax": 0,
        "retmode": "json",
    }
    _rate_limiter.wait()
    r = _post(f"{EUTILS_BASE}/esearch.fcgi", params)
    result = _safe_json(r)["esearchresult"]

    if "ERROR" in result:
        logger.error(f"NCBI Search Error: {result['ERROR']}")
        raise RuntimeError(result["ERROR"])

    total = int(result["count"])
    webenv = result["webenv"]
    querykey = result["querykey"]
    if total == 0:
        return []

    pmids = []
    for start in range(0, total, PMID_PAGE_SIZE):
        if start >= FETCH_HARD_LIMIT:
            logger.error(
                f"触及 NCBI {FETCH_HARD_LIMIT} 条 retstart 硬限制 "
                f"(mindate={mindate}, maxdate={maxdate}, total={total})，"
                "切片未被正确细分，请检查递归切分逻辑"
            )
            break
        p = {
            **_base_params(),
            "db": "pubmed",
            "webenv": webenv,
            "query_key": querykey,
            "retstart": start,
            "retmax": PMID_PAGE_SIZE,
            "rettype": "uilist",
            "retmode": "text",
        }
        try:
            _rate_limiter.wait()
            batch_r = _get(f"{EUTILS_BASE}/efetch.fcgi", p)
            batch_ids = [line.strip() for line in batch_r.text.splitlines() if line.strip()]
            pmids.extend(batch_ids)
            logger.info(f"  PMID 翻页进度: {len(pmids)}/{total} ({mindate}~{maxdate})")
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:
                logger.warning(
                    f"分页请求失败 (retstart={start})，可能触发 10k 限制，停止本切片翻页"
                )
                break
            raise
        time.sleep(REQUEST_INTERVAL)

    return pmids


def _collect_range(query: str, lo: date, hi: date, depth: int = 0) -> list[str]:
    """日期区间内取全 PMID：≤阈值翻页取全，超阈值对半递归细分"""
    count = _esearch_count(query, lo.isoformat(), hi.isoformat())
    label = f"{lo.isoformat()}~{hi.isoformat()}"
    indent = "  " * depth

    if count <= SAFE_LEAF_COUNT:
        logger.info(f"{indent}切片 {label}: {count} 篇（≤{SAFE_LEAF_COUNT}，直接取全）")
        return _fetch_page_by_date(query, lo.isoformat(), hi.isoformat())

    parts = _split_date_range(lo, hi)
    if parts is None:
        logger.warning(
            f"{indent}切片 {label}: 单日命中 {count} 篇仍超 {SAFE_LEAF_COUNT}，"
            "降级截断取前 10,000 条"
        )
        return _fetch_page_by_date(query, lo.isoformat(), hi.isoformat())

    logger.info(f"{indent}切片 {label}: {count} 篇超阈值，对半细分")
    left, right = parts
    return (
        _collect_range(query, *left, depth + 1)
        + _collect_range(query, *right, depth + 1)
    )


def fetch_pmid_list(query: str = PUBMED_QUERY,
                    mindate: int | None = None,
                    maxdate: int | None = None) -> list[str]:
    """
    获取日期范围内匹配查询的全部 PMID。
    5 年初分段 → 每段 retmax=0 探数 → 超 9500 对半递归 → 叶子内翻页取全，
    规避 NCBI retstart 10000 硬上限导致的静默截断。
    """
    lo_year = mindate if mindate is not None else SEARCH_YEAR_MIN
    hi_year = maxdate if maxdate is not None else SEARCH_YEAR_MAX
    logger.info(f"开始获取 PMID（{lo_year}-{hi_year}，自适应日期切分）...")

    slices = _generate_year_slices(SEARCH_SLICE_YEARS)
    slices = [(lo, hi) for lo, hi in slices if not (hi < lo_year or lo > hi_year)]

    all_pmids = []
    for idx, (lo, hi) in enumerate(slices, 1):
        logger.info(f"--- 年度切片 {idx}/{len(slices)}: {lo}-{hi} ---")
        d_lo, d_hi = _year_range_to_dates(
            max(lo, lo_year), min(hi, hi_year)
        )
        all_pmids.extend(_collect_range(query, d_lo, d_hi))

    all_pmids = list(dict.fromkeys(all_pmids))
    logger.info(f"PMID 列表获取完毕，去重后共 {len(all_pmids)} 条")
    return all_pmids


# ── Step 3：efetch 批量下载 XML ───────────────────────────────

def _xml_pmids(content: bytes) -> set[str] | None:
    """校验 PubmedArticleSet 根节点并返回其中真正的 PubMed PMID。"""
    try:
        root = etree.fromstring(content)
    except (etree.XMLSyntaxError, ValueError):
        return None
    if etree.QName(root).localname != "PubmedArticleSet":
        return None
    values = root.xpath(
        ".//PubmedArticle/MedlineCitation/PMID/text()"
        " | .//PubmedBookArticle/BookDocument/PMID/text()"
    )
    return {str(value).strip() for value in values if str(value).strip()}


def _read_batch_pmids(path: Path) -> set[str] | None:
    try:
        return _xml_pmids(path.read_bytes())
    except OSError:
        return None


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _download_single_batch(
    batch_idx: int,
    chunk: list[str],
    out_dir: Path,
    batch_size: int,
    total_batches: int,
    seq: int | None = None,
) -> Path | None:
    """下载单个批次，由线程池调用，受全局速率限制器控制。

    batch_idx 决定文件名（增量续写时可能不从 0 开始），
    seq 仅用于进度日志的「第几批 / 共几批」，省略时等于 batch_idx。
    """
    seq = batch_idx if seq is None else seq
    batch_file = out_dir / f"batch_{batch_idx:05d}.xml"

    if batch_file.exists() and batch_file.stat().st_size > 0:
        found = _read_batch_pmids(batch_file)
        if found is not None and set(chunk) <= found:
            logger.info(f"  [批次 {seq+1}/{total_batches}] 已存在且完整，跳过")
            return batch_file

    params = {
        **_base_params(),
        "db": "pubmed",
        "id": ",".join(chunk),
        "rettype": "xml",
        "retmode": "xml",
    }

    _rate_limiter.wait()
    tmp_file = batch_file.with_name(batch_file.name + ".tmp")
    try:
        r = _get(f"{EUTILS_BASE}/efetch.fcgi", params)
        found = _xml_pmids(r.content)
        missing = set(chunk) - (found or set())
        if found is None:
            raise ValueError("响应不是有效的 PubmedArticleSet XML")
        if missing:
            raise ValueError(f"返回 XML 缺少 PMID: {','.join(sorted(missing))}")
        tmp_file.write_bytes(r.content)
        tmp_file.replace(batch_file)
        logger.info(
            f"  [批次 {seq+1}/{total_batches}] "
            f"下载 {len(chunk)} 篇 → {batch_file.name} "
            f"({batch_file.stat().st_size / 1024:.1f} KB)"
        )
        return batch_file
    except Exception as e:
        logger.error(f"  [批次 {seq+1}] 下载失败: {e}")
        return None
    finally:
        if tmp_file.exists():
            tmp_file.unlink()


def _archive_stale_batches(out_dir: Path, current_query: str) -> None:
    """检索词变化时，把旧批次文件移入 `_archive_<时间戳>/` 子目录。

    断点续传只判断 `batch_NNNNN.xml` 是否存在，不看内容来自哪条检索式。
    检索词一改，同名批次装的就是另一批 PMID，直接跳过会让新旧数据静默混在一起
    （实测：换检索式后重下，105 个旧批次全被跳过，实际一篇都没更新）。
    归档而不是删除——旧 XML 可能还要复查；解析器只 glob 当前目录，不会读到子目录。
    """
    pmid_list_path = out_dir / "pmid_list.json"
    if not pmid_list_path.exists():
        return
    try:
        with open(pmid_list_path, encoding="utf-8") as f:
            old_query = json.load(f).get("query") or ""
    except (OSError, ValueError) as e:
        logger.warning(f"读取旧 pmid_list.json 失败，无法判断检索词是否变化: {e}")
        return

    if old_query == current_query:
        return

    stale = sorted(out_dir.glob("batch_*.xml"))
    if not stale:
        return

    dest = out_dir / f"_archive_{datetime.now():%Y%m%d_%H%M%S}"
    dest.mkdir(parents=True, exist_ok=True)
    for path in stale:
        path.replace(dest / path.name)
    logger.warning(
        f"检索词已变化，{len(stale)} 个旧批次文件已归档至 {dest.name}/（不参与解析）"
    )


def _next_batch_index(out_dir: Path) -> int:
    """已有批次文件的最大编号 +1。

    增量下载只传新增 PMID，若编号仍从 0 开始，`batch_00000.xml` 等旧文件会被
    断点续传判定为「已存在」直接跳过——新增文献静默丢失。编号必须接续。
    """
    max_idx = -1
    for path in out_dir.glob("batch_*.xml"):
        m = re.fullmatch(r"batch_(\d+)\.xml", path.name)
        if m:
            max_idx = max(max_idx, int(m.group(1)))
    return max_idx + 1


def download_xml_batches(
    pmids: list[str],
    out_dir: Path = RAW_XML_DIR,
    batch_size: int = EFETCH_BATCH_SIZE,
    query: str | None = None,
    failed_pmids: list[str] | None = None,
) -> list[Path]:
    """
    将 PMID 列表分批，通过 efetch 并发下载 PubmedArticleSet XML。
    已存在的批次文件自动跳过（断点续传）。
    返回所有成功下载的批次文件路径。

    query 只用于写入 pmid_list.json 的来源记录；省略则记 PUBMED_QUERY。
    自定义 --query 时必须传入，否则记录的来源与实际检索不符，
    后续增量对比会误判「移除/新增」。

    pmids 列表中只有已恢复完整批次或本次下载完整的 PMID 才写入 pmid_list.json；
    failed_pmids 可传入列表以取回未完成的 PMID，供增量调用方保留待重试项。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    resolved_query = query or PUBMED_QUERY

    _archive_stale_batches(out_dir, resolved_query)

    requested = list(dict.fromkeys(pmids))
    requested_set = set(requested)
    covered: set[str] = set()
    reused: list[Path] = []
    for path in sorted(out_dir.glob("batch_*.xml")):
        found = _read_batch_pmids(path)
        if not found:
            continue
        overlap = requested_set & found
        if overlap:
            reused.append(path)
            covered.update(overlap)

    remaining = [pmid for pmid in requested if pmid not in covered]
    total_batches = (len(remaining) + batch_size - 1) // batch_size
    max_workers = 3 if not NCBI_API_KEY else 8
    first_index = _next_batch_index(out_dir)
    if first_index:
        logger.info(f"续写批次文件，从 batch_{first_index:05d}.xml 开始编号")

    chunks = [
        remaining[i * batch_size : (i + 1) * batch_size]
        for i in range(total_batches)
    ]

    xml_files: list[Path] = []
    failed: list[str] = []
    futures = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for offset, chunk in enumerate(chunks):
            future = executor.submit(
                _download_single_batch, first_index + offset, chunk,
                out_dir, batch_size, total_batches, offset
            )
            futures[future] = offset

        for future in as_completed(futures):
            chunk = chunks[futures[future]]
            try:
                result = future.result()
            except Exception as e:
                logger.error(f"  [批次 {futures[future]+1}] 异常: {e}")
                result = None
            if result is not None:
                xml_files.append(result)
                covered.update(chunk)
            else:
                failed.extend(chunk)

    successful = [pmid for pmid in requested if pmid in covered]
    pmid_list_path = out_dir / "pmid_list.json"
    _write_json_atomic(
        pmid_list_path,
        {"query": resolved_query, "total": len(successful), "pmids": successful},
    )
    logger.info(f"PMID 列表已保存至 {pmid_list_path}（成功 {len(successful)} 篇）")
    if failed_pmids is not None:
        failed_pmids[:] = failed

    result_files = sorted(set(reused + xml_files))
    logger.info(
        f"下载完成：返回 {len(result_files)} 个批次文件，"
        f"待重试 {len(failed)} 篇"
    )
    return result_files


# ── 公开入口 ──────────────────────────────────────────────────

def run_download(query: str = PUBMED_QUERY) -> list[Path]:
    """完整下载流程入口，返回所有 XML 文件路径"""
    logger.info("=" * 60)
    logger.info("阶段一：批量下载 PubMed 文献")
    logger.info(f"搜索词: {query[:80]}...")
    logger.info("=" * 60)

    all_pmids = fetch_pmid_list(query)
    logger.info(f"共 {len(all_pmids)} 篇待下载")

    xml_files = download_xml_batches(all_pmids, query=query)
    return xml_files
