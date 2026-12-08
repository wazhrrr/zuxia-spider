# -*- coding: utf-8 -*-
"""
course_images.py — 实验平台：课程 → 章节 → 实验 → 图片全量/按选下载
=====================================================================
接口：
    课程      /labroom/api/CourseInfo/GetUserLabCourse
    章节+实验 /labroom/api/CourseInfo/GetCoursInfoByID?coursid=
    实验图片  /labroom/api/CourseInfo/GetLabTaskResult?...&taskType=4

用法：
    python course_images.py --list-courses      # 看看有几门课
    python course_images.py                     # 交互选择
    python course_images.py --all               # 全部课程 × 全部章节
    python course_images.py --courses 1,3 --chapters 2-5
    python course_images.py --all --dry-run     # 只打印计划（不发图片请求）
    python course_images.py --demo              # 离线演示，不需要凭据

"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("缺少依赖，请先执行：  pip install requests")

import platform_api as api
from experiment_images import build_session, download_one, get_token, safe_name
from login import ApiError, AuthError, log

ROOT = Path(__file__).resolve().parent
DATA_DIR = "data"
MANIFEST = "course_manifest.jsonl"
INDEX_CSV = "course_index.csv"
DELAY = 0.4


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
        key = rec.get("key") or rec.get("file_id")
        if key:
            out[key] = rec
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
    cols = ["course", "chapter", "experiment", "stem", "file_id", "path",
            "bytes", "mime", "downloaded_at"]
    rows = [r for r in recs.values() if r.get("status") == "ok"]
    rows.sort(key=lambda r: (r.get("course", ""), r.get("chapter", ""), r.get("stem", "")))
    with p.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return p


# ------------------------- 演示数据 -------------------------
DEMO_TREE = {"courses": [
    {"name": "计算机组装与维护（演示）", "chapters": [
        {"name": "第 1 章", "subtitle": "认识计算机", "labs": [
            {"name": "实验1：计算机五大部件观察与识别",
             "images": ["11111111111111111111111111111111", "22222222222222222222222222222222"]},
            {"name": "实验2：Windows系统信息盘点", "images": ["33333333333333333333333333333333"]},
        ]},
        {"name": "第 10 章", "subtitle": "认识和选购电源与机箱", "labs": [
            {"name": "实验1：整机功耗估算与电源选型", "images": ["44444444444444444444444444444444"]},
        ]},
    ]},
    {"name": "前端开发框架技术（演示）", "chapters": [
        {"name": "项目3", "subtitle": "图像类网页设计", "labs": [
            {"name": "实验3-1：背景应用：图文卡片", "images": ["55555555555555555555555555555555"]},
            {"name": "实验3-2：边框美化：圆角卡片", "images": ["66666666666666666666666666666666"]},
        ]},
    ]},
]}


class DemoSession:
    """离线演示用：任何 id 都返回一张合法的小 JPEG。"""

    headers = {"Authorization": "Bearer demo"}

    class _Resp:
        def __init__(self):
            self.status_code = 200
            self.headers = {"Content-Type": "image/jpeg"}
            self.ok = True
            self.content = b"\xff\xd8\xff\xe0" + b"\x00" * 2048

        def close(self):
            pass

    def get(self, url, params=None, timeout=None, stream=False):
        return self._Resp()

    def close(self):
        pass


# ------------------------- 计划 -------------------------
def chapter_label(ch: dict) -> str:
    name, sub = (ch.get("name") or "").strip(), (ch.get("subtitle") or "").strip()
    return f"{name} {sub}".strip() if sub else name


def build_plan(session, ep: dict, *, demo: bool, courses_pick: str, chapters_pick: str,
               all_yes: bool, fetch_ids: bool,
               task_types: list[str] | None) -> list[dict]:
    plan: list[dict] = []
    if demo:
        courses = [{"id": str(i), "name": c["name"], "class_id": "demo",
                    "_chapters": c["chapters"]} for i, c in enumerate(DEMO_TREE["courses"], 1)]
    else:
        courses = api.list_courses(session, ep)

    print(f"\n发现 {len(courses)} 门课程：")
    if courses_pick:                       # 显式编号优先于 --all
        picked_courses = [courses[i] for i in api.parse_selection(courses_pick, len(courses))]
        print(f"  （--courses 选中 {len(picked_courses)} 门）")
    elif all_yes:
        picked_courses = courses
    else:
        picked_courses = api.choose(courses, "课程")

    for ci, course in enumerate(picked_courses, 1):
        if demo:
            chapters = [{"id": f"{course['id']}-{j}", "name": ch["name"],
                         "subtitle": ch.get("subtitle", ""),
                         "labs": [{"id": f"{course['id']}-{j}-{k}", "name": lb["name"],
                                   "order": k, "raw": {}, "_images": lb["images"]}
                                  for k, lb in enumerate(ch["labs"], 1)],
                         "raw": ch}
                        for j, ch in enumerate(course["_chapters"], 1)]
        else:
            chapters = api.course_tree(session, ep, course)

        print(f"\n[{ci}/{len(picked_courses)}] {course['name']} —— {len(chapters)} 个章节")
        if not chapters:
            log("WARN", "章节为空，跳过", course=course["name"])
            continue

        if chapters_pick:                  # 显式编号优先
            picked_chapters = [chapters[i]
                               for i in api.parse_selection(chapters_pick, len(chapters))]
        elif all_yes:
            picked_chapters = chapters
        else:
            picked_chapters = api.choose(chapters, "章节")

        for chi, chapter in enumerate(picked_chapters, 1):
            label = chapter_label(chapter)
            labs = chapter.get("labs") or []
            print(f"    {label} —— {len(labs)} 个实验")
            for ei, lab in enumerate(labs, 1):
                stem = api.file_stem(chapter.get("name", ""), lab["name"], chi,
                                     lab.get("order") or ei)
                ids: list[str] = []
                if fetch_ids:
                    if demo:
                        ids = list(lab.get("_images") or [])
                    else:
                        ids = api.lab_image_ids(session, ep, course, chapter, lab, task_types)
                        if not ids:
                            log("INFO", "该实验没有已提交图片", experiment=lab["name"][:24])
                plan.append({"course": course["name"], "chapter": label,
                             "experiment": lab["name"], "stem": stem, "image_ids": ids})
    return plan


def target_base(out_root: Path, item: dict, k: int = 0, total: int = 1) -> Path:
    """根/课程/章节/章节号-实验号；一个实验多张图时追加 _k。"""
    folder = out_root / safe_name(item["course"]) / safe_name(item["chapter"])
    stem = item["stem"] + (f"_{k + 1}" if total > 1 else "")
    return folder / stem


# ------------------------- 主流程 -------------------------
def run(args) -> int:
    ep = api.load_endpoints()
    missing = api.missing_paths(ep)
    if missing and not args.demo:
        print("接口还没配置：" + "、".join(missing) + "（config/endpoints.json 的 path 为空）",
              file=sys.stderr)
        return 2

    session = None
    if args.demo:
        session = DemoSession()
        log("INFO", "演示模式：内置课程树，图片为占位 JPEG，不联网")
    else:
        try:
            token = get_token(force_login=args.relogin)
            session = build_session(token)
        except (AuthError, ApiError) as exc:
            log("ERROR", "拿不到 token", detail=str(exc))
            print("请设置 ZUXIA_COOKIE_TOKEN（粘 smartedu.admin.token 的值）或登录凭据。",
                  file=sys.stderr)
            return 3

    out_root = Path(args.out).expanduser() if args.out else ROOT / ("demo_out" if args.demo
                                                                   else "images")
    try:
        plan = build_plan(session, ep, demo=args.demo, courses_pick=args.courses,
                          chapters_pick=args.chapters, all_yes=args.all or args.demo,
                          fetch_ids=not args.dry_run,
                          task_types=api.parse_task_types(args.task_types))
    except (AuthError, ApiError) as exc:
        log("ERROR", "取列表失败", detail=str(exc))
        return 4

    total_imgs = sum(len(p["image_ids"]) for p in plan)
    print(f"\n计划：{len(plan)} 个实验，{total_imgs} 张图片 → {out_root}")

    if args.dry_run:
        for item in plan:
            print(f"  {item['course']} / {item['chapter']} / {item['experiment'][:40]}"
                  f" → {item['stem']}")
        print("\n（--dry-run 不请求图片，故图片数为 0；去掉即可下载）")
        return 0
    if not total_imgs:
        print("没有可下载的图片：这些实验可能还没提交过作业。", file=sys.stderr)
        return 4

    stats = {"ok": 0, "skip": 0, "fail": 0}
    size_total = 0
    pending: list[dict] = []
    failures: list[tuple[str, str]] = []
    seen: dict[str, str] = {}

    for item in plan:
        ids = item["image_ids"]
        for k, fid in enumerate(ids):
            base = target_base(out_root, item, k, len(ids))
            key = f"{item['course']}|{item['chapter']}|{item['stem']}|{fid}"
            if fid in seen:
                log("INFO", "同一图片已下过，跳过", file_id=fid, first=seen[fid])
                stats["skip"] += 1
                continue
            seen[fid] = f"{item['course']}/{item['chapter']}/{base.name}"
            try:
                status, size, mime, real = download_one(session, fid, base,
                                                        percent=args.percent,
                                                        quality=args.quality, od=args.od)
            except AuthError as exc:
                log("ERROR", "鉴权失效", detail=str(exc))
                append_manifest(pending)
                return 3

            stats[status] += 1
            if status == "ok" and real is not None:
                size_total += size
                try:
                    rel = real.relative_to(ROOT).as_posix()
                except ValueError:
                    rel = str(real)
                pending.append({"key": key, "course": item["course"], "chapter": item["chapter"],
                                "experiment": item["experiment"], "stem": base.name,
                                "file_id": fid, "path": rel, "bytes": size, "mime": mime,
                                "status": "ok",
                                "downloaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
                log("INFO", "已保存", file=rel, bytes=size)
            elif status == "fail":
                failures.append((fid, mime or "未知"))
                log("WARN", "下载失败", file_id=fid, reason=mime)

            if len(pending) >= 20:
                append_manifest(pending)
                pending.clear()
            if args.delay > 0:
                time.sleep(args.delay)

    append_manifest(pending)
    index_path = rebuild_index()

    print("\n" + "=" * 56)
    print(f"新下载 {stats['ok']} 张 | 已存在/重复跳过 {stats['skip']} 张 | 失败 {stats['fail']} 张")
    print(f"本次体积：{size_total / 1024 / 1024:.1f} MB")
    print(f"输出根目录：{out_root}")
    print(f"索引：{index_path}")
    if failures:
        print(f"\n失败 {len(failures)} 条（列前 10）：")
        for fid, why in failures[:10]:
            print(f"  {fid} → {why}")
        return 5
    return 0


def list_courses(args) -> int:
    ep = api.load_endpoints()
    if api.missing_paths(ep, ("courses",)):
        print("课程接口未配置（config/endpoints.json → courses.path）。", file=sys.stderr)
        return 2
    try:
        session = build_session(get_token(force_login=args.relogin))
    except (AuthError, ApiError) as exc:
        print(f"凭据问题：{exc}", file=sys.stderr)
        return 3
    try:
        courses = api.list_courses(session, ep)
    except (AuthError, ApiError) as exc:
        print(f"取课程失败：{exc}", file=sys.stderr)
        return 4
    print(f"共 {len(courses)} 门课程：")
    for i, c in enumerate(courses, 1):
        print(f"  {i:>3}. {c['name'] or '(未命名)'}")
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="实验平台：课程→章节→实验 图片下载")
    ap.add_argument("--list-courses", action="store_true", help="只列出课程，不下载")
    ap.add_argument("--all", action="store_true", help="全部课程 × 全部章节，不提问")
    ap.add_argument("--courses", default="", help="预选课程编号：1,3 或 2-5（回车=全部）")
    ap.add_argument("--chapters", default="", help="预选每门课的章节编号：1,3 / 2-5")
    ap.add_argument("--demo", action="store_true", help="离线演示（内置课程树）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不请求图片、不下载")
    ap.add_argument("--out", default=None, help="输出根目录（默认 images，demo 为 demo_out）")
    ap.add_argument("--relogin", action="store_true", help="忽略粘贴的 Cookie，走 /connect/token")
    ap.add_argument("--task-types", default="",
                    help="实验图片的 taskType 候选：4 或 1-4（默认走配置=4）")
    ap.add_argument("--percent", default="0.6", help="图片压缩比例（实测 0.6）")
    ap.add_argument("--quality", default="80", help="图片画质（实测 80）")
    ap.add_argument("--od", default="true", help="原图标记（实测 true）")
    ap.add_argument("--delay", type=float, default=DELAY, help=f"下载间隔秒数（默认 {DELAY}）")
    args = ap.parse_args()

    if args.list_courses:
        return list_courses(args)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
