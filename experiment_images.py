# -*- coding: utf-8 -*-
"""
experiment_images.py — ai.cqzuxia.com「实验平台」章节实验图片下载
=====================================================================

用法：
    # A 单个 id 调试
    python experiment_images.py --id ed82104396eb46e79ba52f9f1c4c644a \
        --label "第一章/实验一"

    # B id 清单（每行 `id` 或 `章节,实验,id`，支持 # 注释）
    python experiment_images.py --ids data/ids.csv

    # C 从浏览器导出的 HAR 里把所有 ImageViewer id 抽出来下载
    python experiment_images.py --har 日志/实验.har

    # D 先验凭据
    python experiment_images.py --id ed82104396eb46e79ba52f9f1c4c644a --check

"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("缺少依赖，请先执行：  pip install requests")

from login import AuthError, ApiError, resolve_token, make_session, log

# ══════════════════════ 配置区 ══════════════════════

BASE_URL = "https://ai.cqzuxia.com"
IMAGE_PATH = "/oss/api/ImageViewer/{file_id}{ext}"
COOKIE_NAME = "smartedu.admin.token"      # 前端把 access_token 存在这个 Cookie 里

# 实测确定的图片参数；不要随意改，否则可能拿到被压缩/裁切的版本
IMG_PERCENT = "0.6"
IMG_QUALITY = "80"
IMG_OD = "true"

OUT_DIR = "images"
DATA_DIR = "data"
MANIFEST = "experiment_manifest.jsonl"
INDEX_CSV = "experiment_index.csv"

EXT_CANDIDATES = (".jpg", ".png", ".jpeg", "")
KNOWN_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
DELAY = 0.4
RETRIES = 3

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0")
ACCEPT_IMG = "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"

FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$", re.I)

ROOT = Path(__file__).resolve().parent

# ══════════════════════ 配置区结束 ══════════════════════


# ------------------------- 凭据 -------------------------
def clean_token(raw: str) -> str:
    """允许直接粘贴整段 Cookie 头或 `smartedu.admin.token=xxx`。"""
    raw = (raw or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    if COOKIE_NAME + "=" in raw:
        raw = raw.split(COOKIE_NAME + "=", 1)[1]
    raw = raw.split(";", 1)[0].strip()
    return raw


def get_token(force_login: bool = False) -> str:
    import os
    paste = clean_token(os.environ.get("ZUXIA_COOKIE_TOKEN", ""))
    if paste and not force_login:
        exp = _jwt_exp(paste)
        if exp and exp < time.time() + 60:
            log("WARN", "粘贴的 Cookie token 已过期，改用自动登录")
        else:
            log("INFO", "使用 ZUXIA_COOKIE_TOKEN", expire_in_min=(exp - int(time.time())) // 60
                if exp else "未知")
            return paste
    session = make_session()
    try:
        return resolve_token(session)
    finally:
        session.close()


def _jwt_exp(token: str) -> int:
    import base64
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp", 0))
    except Exception:
        return 0


def build_session(token: str) -> requests.Session:
    """Cookie + Authorization 双保险；不发条件请求头（否则 304 拿不到图）。"""
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": ACCEPT_IMG,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": BASE_URL + "/",
        "Priority": "u=1, i",
    })
    s.headers["Authorization"] = "Bearer " + token       # 部分接口认 Bearer
    s.cookies.set(COOKIE_NAME, token, domain="ai.cqzuxia.com", path="/")
    return s


# ------------------------- 下载 -------------------------
MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"),
         (b"RIFF", ".webp"), (b"GIF8", ".gif"), (b"BM", ".bmp"))


def sniff_ext(head: bytes) -> str:
    for magic, ext in MAGIC:
        if head.startswith(magic):
            return ext
    return ""


def safe_name(text: str) -> str:
    text = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", (text or "").strip())
    return text.strip("._ ") or "未命名"


def target_base(out_root: Path, section: str, label: str, file_id: str) -> Path:
    """images/{章节}/{实验}_{id前8}；没有章节就放 images/_unsorted/。"""
    folder = out_root / (safe_name(section) if section else "_unsorted")
    prefix = f"{safe_name(label)}_" if label else ""
    return folder / f"{prefix}{file_id[:8]}"


def find_existing(base: Path) -> Path | None:
    for ext in KNOWN_EXTS:
        p = base.with_name(base.name + ext)
        if p.exists() and p.stat().st_size > 0:
            return p
    return None


def download_one(session, file_id: str, base: Path, *, percent: str = IMG_PERCENT,
                 quality: str = IMG_QUALITY, od: str = IMG_OD) -> tuple[str, int, str, Path | None]:
    """返回 (状态, 字节数, 说明, 路径)；状态 ∈ ok / skip / fail。"""
    existing = find_existing(base)
    if existing:
        return "skip", existing.stat().st_size, "已存在", existing

    base.parent.mkdir(parents=True, exist_ok=True)
    params = {"percent": percent, "quality": quality, "od": od}
    last_err = ""

    for attempt in range(1, RETRIES + 1):
        rate_limited = False
        for ext in EXT_CANDIDATES:
            url = BASE_URL + IMAGE_PATH.format(file_id=file_id, ext=ext)
            try:
                resp = session.get(url, params=params, timeout=30, stream=True)
            except requests.RequestException as exc:
                last_err = f"网络异常 {type(exc).__name__}"
                continue

            try:
                if resp.status_code in (401, 403):
                    raise AuthError(f"HTTP {resp.status_code}：token 无效或已过期")
                if resp.status_code == 304:
                    last_err = "304 未修改（不该出现：我们不发条件头，请检查中间代理）"
                    continue
                if resp.status_code == 404:
                    last_err = "404 所有扩展名都不存在"
                    continue
                if resp.status_code == 429:
                    last_err = "429 速率限制"
                    rate_limited = True
                    break
                if not resp.ok:
                    last_err = f"HTTP {resp.status_code}"
                    continue

                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if "html" in ctype or ctype.startswith("text/"):
                    raise AuthError("返回 HTML（登录页），Cookie token 失效")

                body = resp.content
                if not body:
                    last_err = "响应体为空"
                    continue
                suffix = sniff_ext(body[:16]) or (".png" if "png" in ctype else ".jpg")
                if ctype and not ctype.startswith("image/"):
                    last_err = f"Content-Type 非图片：{ctype}"
                    continue

                final = base.with_name(base.name + suffix)
                tmp = final.with_name(final.name + ".part")
                tmp.write_bytes(body)
                tmp.replace(final)
                return "ok", len(body), ctype or suffix, final
            finally:
                resp.close()

        if rate_limited:
            wait = 30 * attempt
            log("WARN", "触发速率限制，等待后重试", seconds=wait)
            time.sleep(wait)
            continue
        if attempt < RETRIES and (last_err.startswith("网络异常") or "HTTP 5" in last_err):
            time.sleep(0.8 * 2 ** (attempt - 1))
            continue
        break

    return "fail", 0, last_err or "未知原因", None


# ------------------------- id 来源 -------------------------
def read_ids_file(path: Path) -> list[dict]:
    """每行：`id` 或 `章节,实验,id`；也接受逗号/制表符分隔、# 注释。"""
    rows: list[dict] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,\t]", line) if p.strip()]
        fid = next((p for p in parts if FILE_ID_RE.fullmatch(p)), "")
        if not fid:
            continue
        fid = fid.lower()
        labels = [p for p in parts if p != fid and not FILE_ID_RE.fullmatch(p)]
        rows.append({"file_id": fid,
                     "section": labels[0] if len(labels) > 1 else "",
                     "label": labels[-1] if labels else ""})
    return rows


def read_har(path: Path) -> list[dict]:
    """从 HAR 里抽 ImageViewer 的 file_id（按出现顺序去重）。"""
    har = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    rows: list[dict] = []
    seen: set[str] = set()
    for e in har.get("log", {}).get("entries", []):
        url = e.get("request", {}).get("url", "")
        m = re.search(r"/ImageViewer/([0-9a-fA-F]{32})", url)
        if not m:
            continue
        fid = m.group(1).lower()
        if fid in seen:
            continue
        seen.add(fid)
        rows.append({"file_id": fid, "section": "", "label": ""})
    return rows


# ------------------------- 清单 -------------------------
def data_path(name: str) -> Path:
    return ROOT / DATA_DIR / name


def load_manifest() -> dict[str, dict]:
    out: dict[str, dict] = {}
    p = data_path(MANIFEST)
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("file_id"):
            out[rec["file_id"]] = rec
    return out


def append_manifest(records: list[dict]) -> None:
    if not records:
        return
    p = data_path(MANIFEST)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def rebuild_index() -> Path:
    recs = load_manifest()
    p = data_path(INDEX_CSV)
    p.parent.mkdir(parents=True, exist_ok=True)
    cols = ["section", "label", "file_id", "path", "bytes", "mime",
            "percent", "quality", "downloaded_at"]
    rows = [r for r in recs.values() if r.get("status") == "ok"]
    rows.sort(key=lambda r: (r.get("section", ""), r.get("label", ""), r.get("file_id", "")))
    with p.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return p


# ------------------------- 主流程 -------------------------
def run(args) -> int:
    if args.id:
        todo = [{"file_id": clean_id(i), "section": args.section or "", "label": args.label or ""}
                for i in args.id]
    elif args.ids:
        todo = read_ids_file(Path(args.ids).expanduser())
    elif args.har:
        todo = read_har(Path(args.har).expanduser())
    else:
        print("请用 --id / --ids / --har 指定要下载的图片 id。", file=sys.stderr)
        return 2

    bad = [t["file_id"] for t in todo if not FILE_ID_RE.fullmatch(t["file_id"])]
    if bad:
        print(f"以下 id 不是 32 位十六进制，已剔除：{bad[:5]}", file=sys.stderr)
        todo = [t for t in todo if FILE_ID_RE.fullmatch(t["file_id"])]
    if not todo:
        print("没有可下载的 id。", file=sys.stderr)
        return 2

    try:
        token = get_token(force_login=args.relogin)
    except (AuthError, ApiError) as exc:
        log("ERROR", "拿不到 token", detail=str(exc))
        print("请设置 ZUXIA_COOKIE_TOKEN（粘贴 smartedu.admin.token 的值）或配置登录凭据。",
              file=sys.stderr)
        return 3

    session = build_session(token)
    out_root = Path(args.out).expanduser() if args.out else ROOT / OUT_DIR
    log("INFO", "准备下载", ids=len(todo), out=str(out_root),
        params=f"percent={args.percent},quality={args.quality},od={args.od}")

    if args.check:
        first = todo[0]
        base = ROOT / "_probe" / first["file_id"][:8]
        status, size, note, real = download_one(session, first["file_id"], base,
                                                percent=args.percent,
                                                quality=args.quality, od=args.od)
        print(f"[check] {status} {size}B {note} {real}")
        for p in (ROOT / "_probe").rglob("*"):
            if p.is_file():
                p.unlink()
        return 0 if status != "fail" else 5

    stats = {"ok": 0, "skip": 0, "fail": 0}
    total = 0
    pending: list[dict] = []
    failures: list[tuple[str, str]] = []

    for idx, item in enumerate(todo, 1):
        base = target_base(out_root, item["section"], item["label"], item["file_id"])
        try:
            status, size, note, real = download_one(session, item["file_id"], base,
                                                    percent=args.percent,
                                                    quality=args.quality, od=args.od)
        except AuthError as exc:
            log("ERROR", "鉴权失效", detail=str(exc))
            print("token 失效：重新粘贴 ZUXIA_COOKIE_TOKEN，或配置 ZUXIA_REFRESH_TOKEN 自动续。",
                  file=sys.stderr)
            append_manifest(pending)
            return 3

        stats[status] += 1
        if status == "ok" and real is not None:
            total += size
            try:
                rel = real.relative_to(ROOT).as_posix()
            except ValueError:
                rel = str(real)
            pending.append({"file_id": item["file_id"], "section": item["section"],
                            "label": item["label"], "path": rel, "bytes": size,
                            "mime": note, "percent": args.percent, "quality": args.quality,
                            "status": "ok", "downloaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            log("INFO", "已保存", n=f"{idx}/{len(todo)}", file=rel, bytes=size)
        elif status == "fail":
            failures.append((item["file_id"], note))
            log("WARN", "下载失败", n=f"{idx}/{len(todo)}", file_id=item["file_id"], reason=note)

        if len(pending) >= 20:
            append_manifest(pending)
            pending.clear()
        if args.delay > 0:
            time.sleep(args.delay)

    append_manifest(pending)
    index_path = rebuild_index()

    print("\n" + "=" * 56)
    print(f"新下载 {stats['ok']} 张 | 已存在跳过 {stats['skip']} 张 | 失败 {stats['fail']} 张")
    print(f"本次体积：{total / 1024 / 1024:.1f} MB")
    print(f"图片目录：{out_root}")
    print(f"索引表格：{index_path}")
    if failures:
        print(f"\n失败 {len(failures)} 条（列前 10 条）：")
        for fid, reason in failures[:10]:
            print(f"  {fid} → {reason}")
        return 5
    return 0


def clean_id(raw: str) -> str:
    raw = (raw or "").strip()
    m = re.search(r"([0-9a-fA-F]{32})", raw)
    return m.group(1).lower() if m else raw


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="实验平台章节实验图片下载")
    ap.add_argument("--id", action="append", help="图片 file_id，可重复（支持直接粘贴整条图片 URL）")
    ap.add_argument("--ids", help="id 清单文件：每行 id 或 章节,实验,id")
    ap.add_argument("--har", help="浏览器导出的 HAR，自动抽取所有 ImageViewer id")
    ap.add_argument("--section", default="", help="配合 --id：章节名（决定子目录）")
    ap.add_argument("--label", default="", help="配合 --id：实验名（进入文件名）")
    ap.add_argument("--check", action="store_true", help="只下 1 张验证凭据，不落盘")
    ap.add_argument("--relogin", action="store_true", help="忽略粘贴的 Cookie，走自动登录")
    ap.add_argument("--out", default=None, help=f"图片根目录（默认 {OUT_DIR}）")
    ap.add_argument("--percent", default=IMG_PERCENT, help=f"压缩比例（默认 {IMG_PERCENT}）")
    ap.add_argument("--quality", default=IMG_QUALITY, help=f"画质（默认 {IMG_QUALITY}）")
    ap.add_argument("--od", default=IMG_OD, help=f"原图标记（默认 {IMG_OD}）")
    ap.add_argument("--delay", type=float, default=DELAY, help=f"下载间隔秒数（默认 {DELAY}）")
    return run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
