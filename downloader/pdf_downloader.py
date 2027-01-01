# downloader/pdf_downloader.py
"""
PMC Open Access PDF 下载器
流程：
  1. 从数据库读取复核通过且带有 PMC ID 的相关文献。
  2. 调用 PMC OA API 获取这些 PMC ID 对应的 PDF 下载链接。
  3. 转换为 HTTPS 链接并下载到指定目录。
  4. 支持断点续传（跳过已存在文件）。
"""

import time
import re
import tarfile
import csv
import json
import subprocess
import requests
from pathlib import Path
from datetime import datetime
from lxml import etree
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from config.settings import (
    DB_PATH, PMC_S3_URL, PDF_DIR,
    REQUEST_INTERVAL, OUTPUT_DIR, PROXY, LOG_DIR,
    SUBDIR_FAILURE, SUBDIR_CACHE,
)
from utils.db import get_conn
from utils.logger import get_logger
from downloader.fulltext_library import existing_fulltext_path, FULLTEXT_SUFFIXES

logger = get_logger("pdf_downloader", log_dir=LOG_DIR)

MIN_VALID_FILE_BYTES = 1024
# PDF 规范要求以 %%EOF 收尾；尾部窗口需覆盖结束注释等附加字节。
PDF_EOF_WINDOW = 2048

OA_FETCH_MAX_WORKERS = 8
DOWNLOAD_MAX_WORKERS = 8
OA_LINKS_CACHE_GLOB = "oa_download_links_*.csv"
ARIA2C_CONNECT_PER_SERVER = "8"
ARIA2C_SPLIT = "8"
ARIA2C_MIN_SPLIT_SIZE = "1M"
PDF_CHECKPOINT_FILENAME = "pdf_download_progress.json"
RETRY_CHECKPOINT_INTERVAL = 10
# 本机 Windows Schannel 损坏时 aria2c 必然失败，首次命中后不再浪费重试时间。
_ARIA2_DISABLED = False


def _output_dir(subdir: str) -> Path:
    """按**调用时**的模块级 OUTPUT_DIR 派生子目录。

    不能写成 `OUTPUT_DIR / subdir` 的模块级常量：测试靠 patch
    模块属性 `OUTPUT_DIR` 重定向输出，常量在 import 期就固化了。
    """
    return Path(OUTPUT_DIR) / subdir


def _existing_fulltext_path(pmid: str) -> Path | None:
    """相关全文库里该 PMID 已有的全文（PDF / 文本 / TDM XML），没有则 None。"""
    return existing_fulltext_path(pmid, Path(PDF_DIR))

# ── API 调用与解析 ───────────────────────────────────────────

def normalize_pmc_asset_url(url: str) -> str:
    """
    将 OA API 返回的资源链接标准化为当前可访问的 HTTPS 路径。
    
    注意：此函数仅用于标准化历史缓存的 URL。NCBI FTP 路径已于 2026-08 删除，
    新的 PMC Cloud Service 使用直接的 S3 URL，无需标准化。
    背景：PMC 在 2026-04 调整了 FTP/Cloud 目录结构，旧路径
    /pub/pmc/... 需迁移到 /pub/pmc/deprecated/...。
    """
    if not url:
        return ""

    normalized = url.strip()
    if normalized.startswith("ftp://"):
        normalized = "https://" + normalized[len("ftp://"):]

    old_prefix = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/"
    new_prefix = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/deprecated/"
    if normalized.startswith(old_prefix) and not normalized.startswith(new_prefix):
        normalized = normalized.replace(old_prefix, new_prefix, 1)

    return normalized


def normalize_pmc_id(value: str) -> str | None:
    """
    规范化并校验 PMC ID。
    - 纯数字：补齐为 `PMC{digits}`
    - `PMC` 前缀：统一转大写
    - 仅接受 `PMC` + 数字格式
    """
    if not value:
        return None

    normalized = value.strip().upper()
    if not normalized:
        return None

    if normalized.isdigit():
        normalized = f"PMC{normalized}"

    if not re.fullmatch(r"PMC\d+", normalized):
        return None

    return normalized

def _request_oa_with_retry(
    url: str, params: dict | list, max_retries: int = 3, timeout: int = 45
) -> requests.Response | None:
    """带指数退避重试的 OA API GET 请求。429/5xx 可重试，其他 4xx 不重试。"""
    kwargs: dict = {"params": params, "timeout": timeout}
    if PROXY:
        kwargs["proxies"] = {"http": PROXY, "https": PROXY}
    for attempt in range(1, max_retries + 1):
        try:
            r = requests.get(url, **kwargs)
            if r.status_code == 429:
                wait = 2 ** attempt
                logger.warning(f"OA API rate limited (429), waiting {wait}s (attempt {attempt}/{max_retries})")
                time.sleep(wait)
                continue
            if 500 <= r.status_code < 600:
                wait = 2 ** attempt
                logger.warning(f"OA API server error ({r.status_code}), waiting {wait}s (attempt {attempt}/{max_retries})")
                time.sleep(wait)
                continue
            r.raise_for_status()
            return r
        except requests.Timeout:
            if attempt == max_retries:
                logger.warning(f"OA API timeout after {max_retries} retries: {url[:60]}...")
                return None
            wait = 2 ** attempt
            logger.warning(f"OA API timeout, waiting {wait}s (attempt {attempt}/{max_retries})")
            time.sleep(wait)
        except requests.ConnectionError as e:
            if attempt == max_retries:
                logger.warning(f"OA API connection error after {max_retries} retries: {e}")
                return None
            wait = 2 ** attempt
            logger.warning(f"OA API connection error, waiting {wait}s (attempt {attempt}/{max_retries}): {e}")
            time.sleep(wait)
        except requests.RequestException as e:
            logger.warning(f"OA API request failed: {e}")
            return None
    return None


def _list_s3_versions(pmc_id: str) -> list[int]:
    """
    从 S3 列出指定 PMCID 的所有版本号。
    返回排序后的版本号列表，空列表表示不存在或碰撞。
    """
    versions = []
    token = None
    page = 0
    max_pages = 5  # 安全上限
    
    while page < max_pages:
        params = {
            "list-type": "2",
            "prefix": f"{pmc_id}.",
            "delimiter": "/",
            "max-keys": "1000"
        }
        if token:
            params["continuation-token"] = token
        
        kwargs = {"params": params, "timeout": 30}
        if PROXY:
            kwargs["proxies"] = {"http": PROXY, "https": PROXY}
        
        try:
            r = requests.get(PMC_S3_URL, **kwargs)
            r.raise_for_status()
        except requests.RequestException:
            # 网络异常，让调用者处理
            raise
        
        # 解析 XML 响应
        try:
            root = etree.fromstring(r.content)
            namespace = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
            
            # 提取版本号
            for prefix_elem in root.xpath("//s3:CommonPrefixes/s3:Prefix", namespaces=namespace):
                prefix = prefix_elem.text
                # 匹配 PMC123456.1/ 格式，防止 PMC5190450.1/ 这样的碰撞
                match = re.match(re.escape(pmc_id) + r"\.(\d+)/$", prefix)
                if match:
                    versions.append(int(match.group(1)))
            
            # 检查是否有下一页
            token_elem = root.xpath("//s3:NextContinuationToken", namespaces=namespace)
            if token_elem:
                token = token_elem[0].text
                page += 1
            else:
                break
        except Exception as e:
            logger.warning(f"解析 S3 版本列表失败: {pmc_id} -> {e}")
            break
    
    return sorted(versions)


def _fetch_cloud_metadata(pmc_id: str, version: int) -> dict | None:
    """
    获取指定 PMCID 和版本的元数据 JSON。
    返回 None 表示 404，其他异常抛出。
    """
    url = f"{PMC_S3_URL}/{pmc_id}.{version}/{pmc_id}.{version}.json"
    
    kwargs = {"timeout": 30}
    if PROXY:
        kwargs["proxies"] = {"http": PROXY, "https": PROXY}
    
    try:
        r = requests.get(url, **kwargs)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()
    except requests.HTTPError:
        # 只有 404 返回 None，其他 HTTP 错误抛出
        if r.status_code == 404:
            return None
        raise


def _s3_uri_to_https(url: str) -> str:
    """
    将元数据 JSON 中的 `s3://pmc-oa-opendata/...` URI 转为匿名可访问的 HTTPS 直链。
    aria2c 仅支持 http/https/ftp/bt，不识别 s3:// 协议；桶为公开匿名读，无需签名。
    """
    prefix = "s3://pmc-oa-opendata/"
    if url.startswith(prefix):
        return f"{PMC_S3_URL}/{url[len(prefix):]}"
    return url


def _fetch_single_oa_link(pmc_id: str) -> tuple[str, dict[str, str] | None, str]:
    """
    查询单个 PMCID 的 OA 资源链接（使用 PMC Cloud Service）。
    返回 (pmc_id, links | None, status)，status ∈ {"ok", "not_oa", "network_fail"}。
    network_fail 仅表示真实的网络/5xx故障，not_oa 表示无可用资源。
    """
    try:
        versions = _list_s3_versions(pmc_id)
    except requests.RequestException as e:
        logger.warning(f"  单条查询失败（网络）: {pmc_id}（S3 列表失败）-> {e}")
        return pmc_id, None, "network_fail"
    
    if not versions:
        logger.info(f"  {pmc_id} 无可用版本（非 OA 文献）")
        return pmc_id, None, "not_oa"
    
    # 按版本号升序查找最佳资源
    best_candidate = None
    candidate_priority = 0  # 0=无, 1=txt, 2=pdf(手稿), 3=pdf(非手稿)
    
    for version in versions:
        try:
            metadata = _fetch_cloud_metadata(pmc_id, version)
        except requests.RequestException as e:
            logger.warning(f"  {pmc_id} 版本 {version} 元数据获取失败（网络）-> {e}")
            # 网络错误，直接返回 network_fail
            return pmc_id, None, "network_fail"
        
        if metadata is None:
            # 404，继续尝试下一个版本
            continue
        
        # 优先选择非手稿的 PDF
        if metadata.get("pdf_url") and not metadata.get("is_manuscript", False):
            if candidate_priority < 3:
                best_candidate = metadata
                candidate_priority = 3
        # 其次选择手稿的 PDF
        elif metadata.get("pdf_url") and metadata.get("is_manuscript", False):
            if candidate_priority < 2:
                best_candidate = metadata
                candidate_priority = 2
        # 最后选择 TXT
        elif metadata.get("text_url") and candidate_priority < 1:
            best_candidate = metadata
            candidate_priority = 1
    
    if best_candidate:
        links = {}
        if best_candidate.get("pdf_url"):
            links["pdf"] = _s3_uri_to_https(best_candidate["pdf_url"])
        if best_candidate.get("text_url"):
            links["txt"] = _s3_uri_to_https(best_candidate["text_url"])
        
        logger.info(f"  {pmc_id} 获取到资源（优先级 {candidate_priority}）")
        return pmc_id, links, "ok"
    else:
        logger.info(f"  {pmc_id} 所有版本均无可用资源（非 OA 文献）")
        return pmc_id, None, "not_oa"


def load_cached_oa_links(
    pmc_ids: list[str],
    out_dir: Path | None = None,
) -> dict[str, dict[str, str]]:
    """
    从历史导出的 OA 链接清单中加载可复用链接。
    只返回当前 `pmc_ids` 范围内的记录。
    跳过已失效的 FTP 链接（NCBI FTP 路径已于 2026-08 删除）。

    out_dir 省略时取 OUTPUT_DIR/cache（OA 链接清单属于中间件，不是交付件）。
    """
    if not pmc_ids:
        return {}

    out_dir = Path(out_dir) if out_dir else _output_dir(SUBDIR_CACHE)
    target_ids = set(pmc_ids)
    cached_links: dict[str, dict[str, str]] = {}
    csv_files = sorted(out_dir.glob(OA_LINKS_CACHE_GLOB), reverse=True)

    for csv_file in csv_files:
        if len(cached_links) >= len(target_ids):
            break

        try:
            with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    pmc_id = normalize_pmc_id(row.get("pmc_id", ""))
                    if not pmc_id or pmc_id not in target_ids or pmc_id in cached_links:
                        continue

                    links: dict[str, str] = {}
                    pdf_url = normalize_pmc_asset_url(row.get("pdf_url", "")) if row.get("pdf_url") else ""
                    tgz_url = normalize_pmc_asset_url(row.get("tgz_url", "")) if row.get("tgz_url") else ""
                    
                    # 跳过已失效的 FTP 链接
                    if pdf_url and (pdf_url.startswith("ftp://") or "ftp.ncbi.nlm.nih.gov" in pdf_url):
                        continue
                    if tgz_url and (tgz_url.startswith("ftp://") or "ftp.ncbi.nlm.nih.gov" in tgz_url):
                        continue
                    
                    if pdf_url:
                        links["pdf"] = pdf_url
                    if tgz_url:
                        links["tgz"] = tgz_url

                    if links:
                        cached_links[pmc_id] = links
        except Exception as e:
            logger.warning(f"读取历史链接清单失败，已跳过: {csv_file} -> {e}")

    return cached_links


def fetch_oa_links(
    pmc_ids: list[str],
    cached_links: dict[str, dict[str, str]] | None = None,
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """
    获取 PMCID 对应的 OA 资源链接（pdf/txt）。
    使用 PMC Cloud Service (2026-08) 替代已下线的 oa.fcgi API。
    返回 (链接字典, 网络失败 PMCID 列表)；非 OA 的 PMCID 不进任何结果。
    network_fail 表示真实的网络/5xx故障，not_oa 表示无可用资源（不进失败列表）。
    """
    if not pmc_ids:
        return {}, []

    uniq_pmc_ids = list(dict.fromkeys(pmc_ids))
    cached_links = cached_links or {}
    oa_map: dict[str, dict[str, str]] = {
        pmc_id: cached_links[pmc_id]
        for pmc_id in uniq_pmc_ids
        if pmc_id in cached_links
    }

    missing = [pmc_id for pmc_id in uniq_pmc_ids if pmc_id not in oa_map]
    if not missing:
        return oa_map, []

    logger.info(f"需要远程查询 {len(missing)} 个 PMCID（并发 {OA_FETCH_MAX_WORKERS} 线程，请求间隔 {REQUEST_INTERVAL}s）...")

    rate_lock = threading.Lock()
    last_ts = [0.0]

    def _rate_limited_fetch(pmc_id: str):
        with rate_lock:
            now = time.time()
            gap = REQUEST_INTERVAL - (now - last_ts[0])
            if gap > 0:
                time.sleep(gap)
            last_ts[0] = time.time()
        return _fetch_single_oa_link(pmc_id)

    network_failed: list[str] = []
    not_oa_count = 0

    with ThreadPoolExecutor(max_workers=OA_FETCH_MAX_WORKERS) as executor:
        future_to_pmc = {
            executor.submit(_rate_limited_fetch, pid): pid
            for pid in missing
        }

        for i, future in enumerate(as_completed(future_to_pmc), 1):
            pid, links, status = future.result()
            if status == "ok" and links:
                oa_map[pid] = links
            elif status == "network_fail":
                network_failed.append(pid)
            else:
                not_oa_count += 1
            if i % 20 == 0 or i == len(missing):
                logger.info(f"  获取 OA 链接进度: {i}/{len(missing)}")

    if not_oa_count:
        logger.info(f"  其中 {not_oa_count} 篇为非 OA 文献（无 OA 全文，正常跳过）。")
    if network_failed:
        logger.warning(f"  网络失败 {len(network_failed)} 篇，将进入待重试清单（可 --step pdf-retry 续跑）。")

    return oa_map, network_failed


def export_oa_links_csv(
    oa_links: dict[str, dict[str, str]],
    pmc_to_info: dict[str, dict[str, str]],
    out_dir: Path | None = None,
) -> Path:
    """
    导出本次获取到的 OA 下载链接清单（CSV）。

    默认写入 OUTPUT_DIR/cache：这份清单的唯一用途是被
    `load_cached_oa_links` 复用，不是交付给用户的产物。
    """
    out_dir = Path(out_dir) if out_dir else _output_dir(SUBDIR_CACHE)
    out_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = out_dir / f"oa_download_links_{timestamp}.csv"

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["pmid", "pmc_id", "pdf_url", "tgz_url"])

        for pmc_id in sorted(oa_links.keys()):
            info = pmc_to_info.get(pmc_id, {})
            links = oa_links[pmc_id]
            writer.writerow([
                info.get("pmid", ""),
                pmc_id,
                links.get("pdf", ""),
                links.get("tgz", ""),
            ])

    return csv_path

def export_failed_links_csv(
    failed_items: list[dict],
    out_dir: Path | None = None,
) -> Path:
    """
    导出下载失败的链接清单（CSV），方便人工核查或补下载。
    每行包含 pmid、pmc_id、pdf_url、tgz_url、error 类型。

    默认写入 OUTPUT_DIR/failures（与 LLM 验证失败清单同目录）。
    """
    out_dir = Path(out_dir) if out_dir else _output_dir(SUBDIR_FAILURE)
    out_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = out_dir / f"failed_downloads_{timestamp}.csv"

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["pmid", "pmc_id", "pdf_url", "tgz_url"])
        for item in failed_items:
            links = item["links"]
            writer.writerow([
                item.get("pmid", ""),
                item.get("pmc_id", ""),
                links.get("pdf", "") if links else "",
                links.get("tgz", "") if links else "",
            ])

    return csv_path


# ── PDF 下载 checkpoint ──────────────────────────────────────

def _pdf_checkpoint_path() -> Path:
    return _output_dir(SUBDIR_CACHE) / PDF_CHECKPOINT_FILENAME


def _save_pdf_checkpoint(pending: list[dict]) -> None:
    """保存待重试清单快照，崩溃后可恢复。"""
    data = {"pending": pending, "updated_at": datetime.now().isoformat()}
    path = _pdf_checkpoint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    logger.info(f"检查点已保存: 待重试 {len(pending)} 篇")


def _load_pdf_checkpoint() -> list[dict]:
    """加载待重试清单；文件缺失或损坏返回空列表。"""
    path = _pdf_checkpoint_path()
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("pending", [])
    except Exception as e:
        logger.warning(f"PDF 检查点读取失败，将从头开始: {e}")
        return []


def _clear_pdf_checkpoint():
    """全部完成后删除检查点。"""
    path = _pdf_checkpoint_path()
    if path.exists():
        path.unlink()
        logger.info("PDF 检查点已清除（全部重试完成）")


def load_failed_items_from_csv(out_dir: Path | None = None) -> list[dict]:
    """从最新 failed_downloads_*.csv 加载待重试清单（默认找 OUTPUT_DIR/failures）。"""
    out_dir = Path(out_dir) if out_dir else _output_dir(SUBDIR_FAILURE)
    csv_files = sorted(Path(out_dir).glob("failed_downloads_*.csv"), reverse=True)
    if not csv_files:
        logger.info(f"未找到失败下载清单 failed_downloads_*.csv（查找目录: {out_dir}）")
        return []

    csv_file = csv_files[0]
    logger.info(f"从失败清单加载重试项: {csv_file}")
    items: list[dict] = []
    try:
        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                links: dict[str, str] = {}
                pdf_url = normalize_pmc_asset_url(row.get("pdf_url", ""))
                tgz_url = normalize_pmc_asset_url(row.get("tgz_url", ""))
                if pdf_url:
                    links["pdf"] = pdf_url
                if tgz_url:
                    links["tgz"] = tgz_url
                items.append({
                    "pmid": row.get("pmid", ""),
                    "pmc_id": normalize_pmc_id(row.get("pmc_id", "")) or "",
                    "links": links,
                })
    except Exception as e:
        logger.warning(f"读取失败清单 CSV 失败: {csv_file} -> {e}")
        return []
    return items


# ── 下载核心 ──────────────────────────────────────────────────

def _run_aria2c_download(url: str, output_path: Path, timeout_sec: int = 300) -> bool:
    global _ARIA2_DISABLED
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if _ARIA2_DISABLED:
        return _run_requests_download(url, output_path, timeout_sec)

    cmd = [
        "aria2c",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--file-allocation=none",
        "--summary-interval=0",
        "--console-log-level=warn",
        "--max-tries=3",
        "--retry-wait=2",
        "--connect-timeout=30",
        "--timeout=60",
        "-x", ARIA2C_CONNECT_PER_SERVER,
        "-s", ARIA2C_SPLIT,
        "-k", ARIA2C_MIN_SPLIT_SIZE,
        "-d", str(output_path.parent),
        "-o", output_path.name,
    ]
    if PROXY:
        cmd.append(f"--all-proxy={PROXY}")
    cmd.append(url)

    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except FileNotFoundError:
        logger.error("未检测到 aria2c，请先安装并确保其在系统 PATH 中。")
        return False
    except subprocess.TimeoutExpired:
        logger.error(f"aria2c 下载超时: {url}")
        return False
    except Exception as e:
        logger.error(f"aria2c 执行异常: {url} -> {e}")
        return False

    if completed.returncode != 0:
        err_msg = (completed.stderr or completed.stdout or "").strip()
        if len(err_msg) > 300:
            err_msg = err_msg[-300:]
        logger.error(f"aria2c 下载失败: {url} -> {err_msg}")
        if _run_requests_download(url, output_path, timeout_sec):
            _ARIA2_DISABLED = True
            logger.warning("aria2c 不可用，后续下载改用 requests。")
            return True
        return False

    return output_path.exists()


def _run_requests_download(url: str, output_path: Path, timeout_sec: int = 300) -> bool:
    """aria2c 不可用时的回退下载，支持从 `.part` 文件断点续传。"""
    headers = {}
    mode = "wb"
    if output_path.exists() and output_path.stat().st_size > 0:
        headers["Range"] = f"bytes={output_path.stat().st_size}-"
        mode = "ab"

    proxies = {"http": PROXY, "https": PROXY} if PROXY else None
    try:
        with requests.get(
            url, headers=headers, stream=True, timeout=(30, timeout_sec), proxies=proxies
        ) as response:
            response.raise_for_status()
            if mode == "ab" and response.status_code != 206:
                mode = "wb"
            with open(output_path, mode) as f:
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        f.write(chunk)
    except Exception as e:
        logger.error(f"requests 下载失败: {url} -> {e}")
        return False
    return output_path.exists() and output_path.stat().st_size > 0


def _cleanup_aria2_temp_files(temp_path: Path) -> None:
    """删除 aria2 下载中断残留的临时文件（含 .part.aria2 控制文件）。"""
    if temp_path.exists():
        temp_path.unlink()
    aria2_control = temp_path.with_name(temp_path.name + ".aria2")
    if aria2_control.exists():
        aria2_control.unlink()


def _is_valid_pdf_bytes(data: bytes) -> bool:
    """挡住 Cloudflare/登录页等 HTML、截断下载与空壳文件。"""
    return (
        len(data) > MIN_VALID_FILE_BYTES
        and data.startswith(b"%PDF")
        and b"%%EOF" in data[-PDF_EOF_WINDOW:]
    )


def is_valid_pdf_file(path: Path) -> bool:
    try:
        size = path.stat().st_size
        if size <= MIN_VALID_FILE_BYTES:
            return False
        with path.open("rb") as f:
            head = f.read(5)
            f.seek(max(0, size - PDF_EOF_WINDOW))
            return head == b"%PDF-" and b"%%EOF" in f.read()
    except OSError:
        return False


def download_pdf_file(url: str, dest_path: Path, expect_pdf: bool = True) -> bool:
    """
    下载单个 PDF 文件，支持断点续传（检查是否存在）。
    成功返回 True，失败返回 False。
    """
    valid = is_valid_pdf_file if expect_pdf else (
        lambda p: p.exists() and p.stat().st_size > MIN_VALID_FILE_BYTES
    )
    if valid(dest_path):
        return True

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_suffix(".pdf.part")

    try:
        if not _run_aria2c_download(url, temp_path):
            raise RuntimeError("aria2c 执行失败")

        if not valid(temp_path):
            raise RuntimeError("下载内容不是完整 PDF（多为登录页/挑战页/截断）")

        temp_path.replace(dest_path)
        return True

    except Exception as e:
        logger.error(f"  下载失败: {url} -> {e}")

        _cleanup_aria2_temp_files(temp_path)
        if dest_path.exists() and not valid(dest_path):
            dest_path.unlink(missing_ok=True)

        return False


def _select_article_pdf_member(members: list) -> tarfile.TarInfo | None:
    """
    从 OA tgz 包成员中选择正文 PDF。

    PMC OA 包中正文 PDF 通常与 .nxml/.xml 文件同名（如 BCR-**.pdf 对应 BCR-**.nxml），
    而配图/表格等补充材料 PDF 命名不同（如 *-s001.pdf）。按 stem 优先匹配可避免取错。
    """
    pdf_members = [
        m for m in members if m.isfile() and m.name.lower().endswith(".pdf")
    ]
    if not pdf_members:
        return None
    if len(pdf_members) == 1:
        return pdf_members[0]

    xml_stems = {
        Path(m.name).stem
        for m in members
        if m.isfile() and m.name.lower().endswith((".nxml", ".xml"))
    }
    if xml_stems:
        for pdf in pdf_members:
            if Path(pdf.name).stem in xml_stems:
                return pdf

    return pdf_members[0]


def extract_nxml_to_txt(tgz_path: Path, txt_path: Path) -> bool:
    """
    从 OA tgz 包中提取 nxml 正文全文并转存为纯文本 txt。
    包内无 nxml 时返回 False（极端情况，视为失败）。
    """
    try:
        nxml_name = None
        with tarfile.open(tgz_path, mode="r:gz") as tar:
            for m in tar.getmembers():
                if m.isfile() and m.name.lower().endswith(".nxml"):
                    nxml_name = m.name
                    break
            if nxml_name is None:
                logger.warning(f"  tgz 包内未找到 nxml: {tgz_path}")
                return False
            nxml_bytes = tar.extractfile(nxml_name).read()

        root = etree.fromstring(nxml_bytes, parser=etree.XMLParser(recover=True))
        lines: list[str] = []

        title_el = root.find(".//article-title")
        if title_el is not None:
            lines.append("TITLE: " + "".join(title_el.itertext()).strip())
            lines.append("")

        body = root.find(".//body")
        if body is not None:
            for sec in body.iter():
                tag = etree.QName(sec).localname if isinstance(sec.tag, str) else ""
                if tag == "title":
                    lines.append("")
                    lines.append("### " + "".join(sec.itertext()).strip())
                elif tag == "p":
                    text = "".join(sec.itertext()).strip()
                    if text:
                        lines.append(text)
                elif tag == "table-wrap":
                    for tr in sec.findall(".//tr"):
                        cells = [
                            "".join(td.itertext()).strip()
                            for td in tr.findall("td")
                        ]
                        if cells:
                            lines.append(" | ".join(cells))

        if not lines:
            return False

        txt_path.parent.mkdir(parents=True, exist_ok=True)
        txt_path.write_text("\n".join(lines), encoding="utf-8")
        return True
    except Exception as e:
        logger.error(f"  NXML->TXT 提取失败: {tgz_path} -> {e}")
        return False


def download_pdf_from_tgz(url: str, dest_path: Path) -> bool:
    """
    从 OA tgz 包中提取 PDF，并保存为 .pdf。
    当 `oa.fcgi` 未返回 pdf 直链但包内已有 PDF 时可作为回退策略。
    包内有多个 PDF 时优先选择与 .nxml/.xml 同名的正文 PDF。
    """
    if is_valid_pdf_file(dest_path):
        return True

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_suffix(".pdf.part")
    tgz_temp_path = dest_path.with_suffix(".tgz.part")

    try:
        pdf_bytes = None
        if not _run_aria2c_download(url, tgz_temp_path):
            raise RuntimeError("aria2c 下载 tgz 失败")

        with tarfile.open(tgz_temp_path, mode="r:gz") as tar:
            pdf_member = _select_article_pdf_member(tar.getmembers())

            if pdf_member is None:
                # 包内无 PDF（仅 nxml）时回退：提取 XML 全文转 txt
                txt_path = dest_path.with_suffix(".txt")
                logger.info(f"  tgz 包内无 PDF，尝试提取 XML 全文: {txt_path.name}")
                tar.close()
                if extract_nxml_to_txt(tgz_temp_path, txt_path):
                    logger.info(f"  该文献无 PDF 全文，已提取 XML 全文: {txt_path}")
                    return True
                raise RuntimeError("tgz 包内未找到 PDF 且 XML 全文提取失败")

            extracted = tar.extractfile(pdf_member)
            if extracted is None:
                raise RuntimeError("无法读取 tgz 包内 PDF 文件")
            pdf_bytes = extracted.read()

        if not pdf_bytes or not _is_valid_pdf_bytes(pdf_bytes):
            raise RuntimeError("提取到的 PDF 不是完整文件（过小/截断/无 %%EOF）")

        with open(temp_path, "wb") as f:
            f.write(pdf_bytes)

        if not is_valid_pdf_file(temp_path):
            raise RuntimeError("PDF 文件不完整（过小/截断/无 %%EOF）")

        temp_path.replace(dest_path)
        return True
    except Exception as e:
        logger.error(f"  TGZ->PDF 提取失败: {url} -> {e}")
        _cleanup_aria2_temp_files(temp_path)
        if dest_path.exists() and not is_valid_pdf_file(dest_path):
            dest_path.unlink(missing_ok=True)
        return False
    finally:
        _cleanup_aria2_temp_files(tgz_temp_path)


def download_oa_pdf(links: dict[str, str], pdf_path: Path) -> bool:
    """
    下载整篇正文 PDF，支持 txt 回退。
    优先 pdf 直链；无直链或直链失败时从 tgz 包内提取正文 PDF；
    无 pdf/tgz 但有 txt 时下载 txt 文件。
    返回是否成功。
    """
    pdf_url = links.get("pdf")
    tgz_url = links.get("tgz")
    txt_url = links.get("txt")

    if pdf_url and download_pdf_file(pdf_url, pdf_path):
        return True

    if tgz_url and download_pdf_from_tgz(tgz_url, pdf_path):
        return True

    # 新增：TXT 回退路径
    if txt_url and download_pdf_file(txt_url, pdf_path.with_suffix(".txt"), expect_pdf=False):
        return True

    return False

# ── 业务流程 ──────────────────────────────────────────────────

def run_pdf_download(db_path: Path = DB_PATH, pmids: set[str] | None = None):
    """
    执行 PDF 下载主流程。
    """
    logger.info("=" * 60)
    logger.info("阶段四：下载 OA 全文（仅 PDF）")
    logger.info("=" * 60)

    prior_checkpoint = _load_pdf_checkpoint() if pmids is not None else []
    resolved_pmids: set[str] = set()

    # 1. 查找复核通过且有 PMC ID 的相关文献
    query = """
    SELECT a.pmid, a.pmc_id
    FROM articles a
    WHERE a.pmc_id IS NOT NULL AND a.pmc_id != ''
    """
    
    from downloader.fulltext_library import relevant_pmids

    with get_conn(db_path) as conn:
        records = conn.execute(query).fetchall()
    relevant = relevant_pmids(db_path)
    records = [r for r in records if r["pmid"] in relevant]
    if pmids is not None:
        records = [r for r in records if r["pmid"] in pmids]

    if not records:
        logger.info("未发现符合下载条件的文献（需复核通过且有 PMC ID）。")
        return

    logger.info(f"符合条件的文献共 {len(records)} 篇，开始获取下载链接...")

    # 2. 批量获取 PDF 链接
    pmc_to_info = {}
    invalid_pmc_count = 0
    for r in records:
        pid = normalize_pmc_id(r["pmc_id"])
        if not pid:
            invalid_pmc_count += 1
            continue
        pmc_to_info[pid] = {"pmid": r["pmid"]}

    if invalid_pmc_count:
        logger.warning(f"已跳过 {invalid_pmc_count} 条格式无效的 PMC ID。")
    
    pmc_ids = list(pmc_to_info.keys())
    cached_oa_links = load_cached_oa_links(pmc_ids)
    if cached_oa_links:
        logger.info(f"复用历史已获取链接 {len(cached_oa_links)} 条。")

    oa_links, network_failed = fetch_oa_links(pmc_ids, cached_links=cached_oa_links)
    pdf_link_count = sum(1 for links in oa_links.values() if "pdf" in links)
    tgz_link_count = sum(1 for links in oa_links.values() if "tgz" in links)

    logger.info(
        f"成功获取 {len(oa_links)} 条 OA 资源（PDF: {pdf_link_count}, TGZ: {tgz_link_count}）。"
    )

    links_csv = export_oa_links_csv(oa_links=oa_links, pmc_to_info=pmc_to_info)
    logger.info(f"已导出下载链接清单: {links_csv}")

    # 3. 执行下载
    pdf_success_count = 0
    failed_count = 0
    skip_count = 0
    failed_items: list[dict] = []

    # 网络失败项并入 failed_items，后续 --step pdf-retry 重新查链并下载。
    # 注意：取链整体失败时 oa_links 为空，下方"已下载则跳过"的循环体一次都不会执行，
    # 因此必须在此处单独过滤本地已存在的 PDF/TXT，否则早已下载成功的文献会被误标为失败
    # （与 run_pdf_retry 的过滤条件保持一致）。
    network_failed_items: list[dict] = []
    for pid in network_failed:
        info = pmc_to_info.get(pid, {})
        pmid = info.get("pmid", "")
        if _existing_fulltext_path(pmid):
            skip_count += 1
            resolved_pmids.add(pmid)
            continue
        network_failed_items.append({
            "pmc_id": pid,
            "links": {},
            "pdf_path": PDF_DIR / f"{pmid}.pdf",
            "pmid": pmid,
        })

    # 使用线程池并发下载，提高效率
    with ThreadPoolExecutor(max_workers=DOWNLOAD_MAX_WORKERS) as executor:
        future_to_meta: dict = {}
        for pmc_id, links in oa_links.items():
            info = pmc_to_info[pmc_id]
            dest_dir = PDF_DIR
            pdf_path = dest_dir / f"{info['pmid']}.pdf"

            if _existing_fulltext_path(info["pmid"]):
                skip_count += 1
                resolved_pmids.add(info["pmid"])
                continue

            meta = {
                "pmc_id": pmc_id,
                "links": links,
                "pdf_path": pdf_path,
                "pmid": info["pmid"],
                }
            future = executor.submit(
                download_oa_pdf,
                links,
                pdf_path,
            )
            future_to_meta[future] = meta

        for future in as_completed(future_to_meta):
            ok = future.result()
            meta = future_to_meta[future]
            if ok:
                pdf_success_count += 1
                resolved_pmids.add(meta["pmid"])
            else:
                failed_count += 1
                failed_items.append(meta)

            if pdf_success_count > 0 and pdf_success_count % 10 == 0:
                logger.info(f"  已下载 {pdf_success_count} 篇 PDF...")

    # 网络失败项（无链接）计入失败清单，待 --step pdf-retry 重查链接
    failed_items = network_failed_items + failed_items
    failed_count += len(network_failed_items)

    logger.info(
        f"首次下载完成：PDF {pdf_success_count} 篇，"
        f"失败 {failed_count} 篇，跳过 {skip_count} 篇。"
    )

    # 4. 重试下载失败的链接（最多 2 次）
    # 网络失败项无链接，跳过自动重试，交由 --step pdf-retry 重查链接
    retryable = [item for item in failed_items if item["links"]]
    non_retryable = [item for item in failed_items if not item["links"]]
    MAX_RETRIES = 2
    retry_round = 0
    while retryable and retry_round < MAX_RETRIES:
        retry_round += 1
        retry_success_pdf = 0
        retry_fail: list[dict] = []

        logger.info(
            f"重试第 {retry_round}/{MAX_RETRIES} 轮，剩余 {len(retryable)} 篇（有链接）待重试..."
        )

        with ThreadPoolExecutor(max_workers=DOWNLOAD_MAX_WORKERS) as executor:
            retry_future_to_meta = {
                executor.submit(
                    download_oa_pdf,
                    item["links"],
                    item["pdf_path"],
                ): item
                for item in retryable
            }

            for future in as_completed(retry_future_to_meta):
                ok = future.result()
                if ok:
                    retry_success_pdf += 1
                    resolved_pmids.add(retry_future_to_meta[future]["pmid"])
                else:
                    retry_fail.append(retry_future_to_meta[future])

        failed_items = non_retryable + retry_fail
        retryable = retry_fail
        logger.info(
            f"重试第 {retry_round} 轮完成：PDF {retry_success_pdf} 篇，"
            f"仍失败 {len(failed_items)} 篇。"
        )

    # 5. 导出最终失败链接列表
    checkpoint_items = []
    if pmids is not None:
        checkpoint_by_pmid = {
            item["pmid"]: item
            for item in prior_checkpoint
            if item.get("pmid") not in resolved_pmids
        }
        checkpoint_by_pmid.update({
            item["pmid"]: {
                "pmid": item["pmid"],
                "pmc_id": item["pmc_id"],
                "links": item["links"],
            }
            for item in failed_items
        })
        checkpoint_items = list(checkpoint_by_pmid.values())
    elif failed_items:
        checkpoint_items = [
            {"pmid": item["pmid"], "pmc_id": item["pmc_id"], "links": item["links"]}
            for item in failed_items
        ]

    if failed_items:
        failed_csv = export_failed_links_csv(failed_items)
    if checkpoint_items:
        _save_pdf_checkpoint(checkpoint_items)
        if failed_items:
            logger.info(f"仍有 {len(failed_items)} 篇下载失败，失败链接清单: {failed_csv}，运行 --step pdf-retry 可续跑。")
        else:
            logger.info(f"本次下载完成，保留范围外待重试 {len(checkpoint_items)} 篇。")
    elif pdf_success_count + failed_count + skip_count > 0:
        _clear_pdf_checkpoint()
        logger.info("所有下载任务均已成功完成。")
    else:
        logger.info("本次无下载任务执行，保留既有检查点。")

    logger.info(f"存储位置: {PDF_DIR}")


# ── 失败重试（断点续传） ─────────────────────────────────────

def run_pdf_retry(db_path: Path = DB_PATH):
    """
    仅重试之前失败的 PDF 下载，支持断点续传。
    优先恢复 checkpoint；无 checkpoint 时读取最新失败清单 CSV。
    """
    logger.info("=" * 60)
    logger.info("阶段四补：重试失败的 OA 全文下载")
    logger.info("=" * 60)

    pending = _load_pdf_checkpoint()
    if pending:
        logger.info(f"从检查点恢复 {len(pending)} 篇待重试项。")
    else:
        pending = load_failed_items_from_csv()
        if not pending:
            logger.info("无检查点且无失败清单，没有可重试项。")
            return

    from downloader.fulltext_library import relevant_pmids

    relevant = relevant_pmids(db_path)
    before = len(pending)
    pending = [item for item in pending if item.get("pmid") in relevant]
    if len(pending) < before:
        logger.info(f"过滤已翻转为不相关的待重试项 {before - len(pending)} 篇。")

    pending = [
        item for item in pending
        if not _existing_fulltext_path(item["pmid"])
    ]
    logger.info(f"过滤已下载后待重试 {len(pending)} 篇。")

    if not pending:
        _clear_pdf_checkpoint()
        logger.info("所有待重试项均已存在，无需下载。")
        return

    # 混合取链：已有链接的直接用；链接缺失的重新查 OA API
    missing = [item for item in pending if not item.get("links")]
    if missing:
        missing_pmcs = [item["pmc_id"] for item in missing if item.get("pmc_id")]
        if missing_pmcs:
            logger.info(f"需重新查询 OA 链接 {len(missing_pmcs)} 篇...")
            oa_links, network_failed = fetch_oa_links(missing_pmcs)
            for item in pending:
                if not item.get("links"):
                    item["links"] = oa_links.get(item.get("pmc_id"), {})
            # 查不到链接且不是网络故障 = 非 OA，重试也没有意义
            retryable = set(network_failed)
            not_oa = [item for item in pending if not item["links"] and item["pmc_id"] not in retryable]
            if not_oa:
                logger.info(f"跳过 {len(not_oa)} 篇无 OA 全文的文献（非网络故障）。")
                pending = [item for item in pending if item not in not_oa]

    success_count = 0
    failed_items: list[dict] = []
    remaining = {item["pmid"]: item for item in pending}

    with ThreadPoolExecutor(max_workers=DOWNLOAD_MAX_WORKERS) as executor:
        future_to_item: dict = {}
        for item in remaining.values():
            pmid = item["pmid"]
            pdf_path = PDF_DIR / f"{pmid}.pdf"
            future = executor.submit(download_oa_pdf, item.get("links") or {}, pdf_path)
            future_to_item[future] = item

        for future in as_completed(future_to_item):
            item = future_to_item[future]
            if future.result():
                success_count += 1
                remaining.pop(item["pmid"], None)
            else:
                failed_items.append(item)

            if success_count > 0 and success_count % RETRY_CHECKPOINT_INTERVAL == 0:
                _save_pdf_checkpoint(list(remaining.values()))

    logger.info(f"重试完成：成功 {success_count} 篇，失败 {len(failed_items)} 篇。")

    if failed_items:
        _save_pdf_checkpoint(failed_items)
        export_failed_links_csv(failed_items)
        logger.info(f"仍有 {len(failed_items)} 篇失败，检查点已保留，可再次运行 --step pdf-retry。")
    else:
        _clear_pdf_checkpoint()
        logger.info("全部重试成功。")
