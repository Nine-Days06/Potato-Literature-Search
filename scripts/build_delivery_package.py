"""生成给接收方的清理包：删除/替换清单 + 替换用的新文件 + 执行脚本 + 用法说明。"""

import csv
import hashlib
import shutil
import sys
import tempfile
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from config.settings import OUTPUT_DIR, PDF_DIR
from downloader.fulltext_library import logger
from utils.audit import record

HANDOFF = Path(OUTPUT_DIR) / "handoff"
DEST = HANDOFF / "delivery"
PENDING = HANDOFF / "pending_recipient_cleanup.csv"

APPLY_PY = '''"""按 manifest.csv 清理全文库：delete 移到 _deleted/，replace 用 replace/ 里的新文件覆盖。用法：python apply_cleanup.py <全文库目录> [--dry-run]"""
import csv, hashlib, shutil, sys
from pathlib import Path

here = Path(__file__).resolve().parent

def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def targets(root, pmid, filename):
    path = root / filename
    if path.exists():
        return [path]
    return [p for p in sorted(root.glob(pmid + ".*")) if p.suffix in (".pdf", ".txt", ".xml")]

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = Path(args[0] if args else ".")
    dry = "--dry-run" in sys.argv
    rows = list(csv.DictReader(open(here / "manifest.csv", encoding="utf-8-sig")))
    errors = []
    for row in rows:
        if row["action"] != "replace":
            continue
        new = here / "replace" / row["filename"]
        if not new.is_file():
            errors.append(f"缺新文件 {row['filename']}")
        elif md5(new) != row["md5"]:
            errors.append(f"新文件校验失败 {row['filename']}")
    if errors:
        for error in errors:
            print(error)
        return 1

    done = 0
    for row in rows:
        if row["action"] == "delete":
            old = targets(root, row["pmid"], row["filename"])
            if not old:
                print(f"已不存在 {row['filename']}")
                continue
            if dry:
                print(f"将删除 {' '.join(p.name for p in old)}")
                continue
            (root / "_deleted").mkdir(exist_ok=True)
            for path in old:
                shutil.move(str(path), str(root / "_deleted" / path.name))
                done += 1
            continue
        old = root / row["filename"]
        new = here / "replace" / row["filename"]
        if old.exists() and md5(old) == row["md5"]:
            print(f"已是新版 {row['filename']}")
            continue
        if dry:
            print(f"将替换 {row['filename']}")
            continue
        (root / "_replaced_backup").mkdir(exist_ok=True)
        backup = root / "_replaced_backup" / old.name
        if old.exists() and not backup.exists():
            shutil.copy2(old, backup)
        temp = old.with_name(old.name + ".tmp")
        try:
            shutil.copy2(new, temp)
            temp.replace(old)
        finally:
            if temp.exists():
                temp.unlink()
        done += 1

    if dry:
        print(f"以上为待处理项，去掉 --dry-run 再跑一次即执行")
        return 0
    left = [r["pmid"] for r in rows
            if r["action"] == "delete" and targets(root, r["pmid"], r["filename"])]
    stale = [r["pmid"] for r in rows
            if r["action"] == "replace"
            and (not (root / r["filename"]).exists() or md5(root / r["filename"]) != r["md5"])]
    print(f"已处理 {done}/{len(rows)}")
    print(f"该删未删 {len(left)} 篇" + (f": {' '.join(left)}" if left else ""))
    print(f"替换不符 {len(stale)} 篇" + (f": {' '.join(stale)}" if stale else ""))
    return 1 if left or stale else 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"清理失败: {exc}")
        raise SystemExit(1)
'''

README = r"""# 全文替换包

{counts}。替换件均已校验为完整正文，旧版不可用或内容不符。

## 用法

在同一台机器上打开本目录，执行：

```powershell
python apply_cleanup.py <全文库目录>
```

先看会动哪些文件（不实际修改）：

```powershell
python apply_cleanup.py <全文库目录> --dry-run
```

例如全文库在 `D:\project\pdfs`：

```powershell
python apply_cleanup.py D:\project\pdfs --dry-run
python apply_cleanup.py D:\project\pdfs
```

删除的文件移到 `<全文库目录>/_deleted/`，被替换的旧文件备份到 `_replaced_backup/`。
脚本结束会核对：删除项是否已不存在、替换项 md5 是否一致，两项都是 0 篇即完成。

需要 Python 3.8+，无第三方依赖。
"""


def md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def merged_rows() -> list[dict]:
    with open(HANDOFF / "recipient_cleanup.csv", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    if not PENDING.exists():
        return rows
    by_pmid = {row["pmid"]: row for row in rows}
    with open(PENDING, encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            by_pmid[row["pmid"]] = row
    return list(by_pmid.values())


def main() -> int:
    rows = merged_rows()
    missing = []
    for row in rows:
        src = Path(PDF_DIR) / row["filename"]
        if row["action"] == "replace" and not src.is_file():
            missing.append(f"{row['pmid']}: {src}")
    if missing:
        logger.error("缺少替换文件，未改动现有清理包: " + "; ".join(missing))
        return 1

    HANDOFF.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".delivery_staging_", dir=str(HANDOFF)))
    backup = DEST.with_name(DEST.name + "_previous")
    try:
        (staging / "replace").mkdir()
        manifest = []
        for row in rows:
            src = Path(PDF_DIR) / row["filename"]
            entry = {"pmid": row["pmid"], "action": row["action"],
                     "filename": row["filename"], "size": "", "md5": ""}
            if row["action"] == "replace":
                shutil.copy2(src, staging / "replace" / row["filename"])
                entry.update(size=src.stat().st_size, md5=md5(src))
            manifest.append(entry)

        for entry in manifest:
            if entry["action"] != "replace":
                continue
            copied = staging / "replace" / entry["filename"]
            if (not copied.is_file() or copied.stat().st_size != entry["size"]
                    or md5(copied) != entry["md5"]):
                raise RuntimeError(f"替换件复制校验失败: {entry['filename']}")
        if len(manifest) != len(rows):
            raise RuntimeError(f"清单数量不符: {len(manifest)}/{len(rows)}")

        fields = ["pmid", "action", "filename", "size", "md5"]
        with open(staging / "manifest.csv", "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(manifest)
        counts = (f"{sum(m['action'] == 'delete' for m in manifest)} 篇删除 + "
                  f"{sum(m['action'] == 'replace' for m in manifest)} 篇替换")
        with open(staging / "apply_cleanup.py", "w", encoding="utf-8") as fh:
            fh.write(APPLY_PY)
        with open(staging / "README.md", "w", encoding="utf-8") as fh:
            fh.write(README.replace("{counts}", counts))

        if backup.exists():
            shutil.rmtree(backup)
        if DEST.exists():
            DEST.replace(backup)
        try:
            staging.replace(DEST)
        except Exception:
            if backup.exists() and not DEST.exists():
                backup.replace(DEST)
            raise
        if backup.exists():
            shutil.rmtree(backup)
    except Exception as exc:
        if staging.exists():
            shutil.rmtree(staging)
        logger.error(f"构建清理包失败，保留原有清理包: {exc}")
        return 1

    for row in rows:
        src = Path(PDF_DIR) / row["filename"]
        record(f"package_{row['action']}", row["pmid"],
               src if row["action"] == "replace" else None, package=DEST.name)

    logger.info(f"清理包 {len(manifest)} 篇（删 {sum(m['action'] == 'delete' for m in manifest)}，"
                f"换 {sum(m['action'] == 'replace' for m in manifest)}）-> {DEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
