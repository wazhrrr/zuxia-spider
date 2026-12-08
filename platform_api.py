# -*- coding: utf-8 -*-
"""
platform_api.py — 实验平台取数层 + 名称编号解析 + 交互选择
=====================================================================
    GET /labroom/api/CourseInfo/GetUserLabCourse?PageIndex=1&PageSize=10000&KeyWord=
        → data.data[] = 课程（id / courseName / classID）
    GET /labroom/api/CourseInfo/GetCoursInfoByID?coursid=<courseId>
        → data.courseChapters[] = 章节（id / title / titleContent）
          章节内 labClasses[] = 实验（id / title / paiXu）—— 章节与实验一次拿全
    GET /labroom/api/CourseInfo/GetLabTaskResult?courseID&chapterID&labID&taskType=4&classID
        → data.stuImgs = JSON 字符串 [{"id","fileName","fileUrl"}] = 该实验提交的图片

命名规则：图片名 = 章节号-实验号（第三章实验二 → 3-2，第10章实验一 → 10-1）。
    实验标题自带 `实验1-2` 这种编号时直接用；否则用「章节号 + paiXu」。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from login import ApiError, request

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config" / "endpoints.json"

CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CN_NUM = "零〇一二两三四五六七八九十"


# ══════════════════════ 配置 ══════════════════════
def load_endpoints(path: Path | None = None) -> dict:
    return json.loads((path or CONFIG).read_text(encoding="utf-8"))


def missing_paths(ep: dict, need: tuple[str, ...] = ("courses", "detail", "images")) -> list[str]:
    return [k for k in need if not (ep.get(k) or {}).get("path")]


def fill_params(spec: dict, ctx: dict) -> dict:
    out = {}
    for k, v in (spec.get("params") or {}).items():
        if isinstance(v, str) and v.startswith("{") and v.endswith("}"):
            val = ctx.get(v[1:-1])
            if val in (None, ""):
                continue
            out[k] = val
        else:
            out[k] = v
    return out


# ══════════════════════ 名称 → 编号 ══════════════════════
def cn2int(text: str) -> int | None:
    """「三」→3、「十」→10、「二十一」→21、「3」→3；转不了返回 None。"""
    s = (text or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if any(ch not in CN_DIGITS and ch != "十" for ch in s):
        return None
    if "十" in s:
        left, _, right = s.partition("十")
        if left and left not in CN_DIGITS:
            return None
        if right and right not in CN_DIGITS:
            return None
        tens = CN_DIGITS.get(left, 1) if left else 1
        ones = CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    total = ""
    for ch in s:
        if ch not in CN_DIGITS:
            return None
        total += str(CN_DIGITS[ch])
    return int(total) if total else None


_CHAP_RE = re.compile(rf"第\s*([0-9]+|[{CN_NUM}]+)\s*(?:章|单元|模块|部分|讲|课)")
_EXP_RE = re.compile(rf"(?:实验|实训|任务|练习|活动)\s*([0-9]+|[{CN_NUM}]+)")
_LAB_PAIR_RE = re.compile(rf"(?:实验|实训|任务|练习)\s*([0-9]+)\s*[-－_—]\s*([0-9]+)")
_LEAD_NUM_RE = re.compile(r"^\s*(\d+)\s*[-–—_.、]?\s*")
_PROJECT_RE = re.compile(rf"(?:项目|单元|模块|专题|任务组)\s*([0-9]+|[{CN_NUM}]+)")


def chapter_no(name: str) -> int | None:
    """「第 3 章」「第三章」「第一单元」「第10章」「项目2」→ 数字；都没有 → None。"""
    m = _CHAP_RE.search(name or "")
    if m:
        return cn2int(m.group(1))
    m = _LEAD_NUM_RE.match(name or "")
    if m:
        return int(m.group(1))
    m = _PROJECT_RE.search(name or "")
    return cn2int(m.group(1)) if m else None


def lab_pair(name: str) -> tuple[int, int] | None:
    """「实验1-2：…」→ (1, 2)；「实训3-2」「任务2-1」同样认；没有这种写法返回 None。"""
    m = _LAB_PAIR_RE.search(name or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def experiment_no(name: str) -> int | None:
    """「实验二 平面镜成像」→ 2；「实验10」「任务2」「实训三」→ 对应数字。"""
    m = _EXP_RE.search(name or "")
    if m:
        return cn2int(m.group(1))
    m = _LEAD_NUM_RE.match(name or "")
    return int(m.group(1)) if m else None


def file_stem(chapter_name: str, lab_name: str,
              chapter_idx: int, lab_order: int) -> str:
    """图片名：章节号在前、实验号在后。"""
    pair = lab_pair(lab_name)
    if pair:
        return f"{pair[0]}-{pair[1]}"
    c = chapter_no(chapter_name) or chapter_idx
    e = experiment_no(lab_name) or lab_order
    return f"{c}-{e}"


# ══════════════════════ 取数 ══════════════════════
def pick_field(item: dict, keys) -> str:
    if isinstance(keys, str):
        keys = [keys]
    for k in keys or []:
        v = item.get(k)
        if v not in (None, "", [], {}):
            return str(v)
    return ""


def dig(payload, dotted: str):
    node = payload
    for part in (dotted or "").split("."):
        if not part:
            continue
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list) and part.isdigit():
            node = node[int(part)] if int(part) < len(node) else None
        else:
            return None
    if isinstance(node, dict):
        for key in ("data", "list", "items", "rows", "records"):
            if isinstance(node.get(key), list):
                return node[key]
    return node


def fetch(session, spec: dict, ctx: dict, label: str) -> dict:
    if not spec.get("path"):
        raise ApiError(f"{label} 接口未配置（config/endpoints.json → path）")
    payload = request(session, spec.get("method", "GET"), spec["path"],
                      params=fill_params(spec, ctx), label=label)
    if isinstance(payload, dict) and payload.get("code") not in (None, 0, "0", True):
        raise ApiError(f"{label} 业务错误：{payload.get('msg') or payload.get('message') or payload}")
    return payload if isinstance(payload, dict) else {}


def list_courses(session, ep: dict) -> list[dict]:
    spec = ep["courses"]
    payload = fetch(session, spec, {}, "课程列表")
    items = dig(payload, spec.get("items", "data")) or []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        node = {"id": pick_field(it, spec.get("id")), "name": pick_field(it, spec.get("name")),
                "raw": it}
        for key, keys in (spec.get("extra") or {}).items():
            node[key] = pick_field(it, keys)
        out.append(node)
    return out


def course_tree(session, ep: dict, course: dict) -> list[dict]:
    """章节列表，每个章节带 labs[]。"""
    spec = ep["detail"]
    payload = fetch(session, spec, {"course_id": course["id"]}, "章节/实验")
    chapters = dig(payload, spec.get("items", "data.courseChapters")) or []
    out: list[dict] = []
    for ch in chapters:
        if not isinstance(ch, dict):
            continue
        labs_raw = ch.get(spec.get("children", "labClasses")) or []
        labs = []
        for lb in labs_raw:
            if not isinstance(lb, dict):
                continue
            order = pick_field(lb, spec.get("child_order") or ["paiXu", "level"])
            labs.append({"id": pick_field(lb, spec.get("child_id") or ["id"]),
                         "name": pick_field(lb, spec.get("child_name") or ["title"]),
                         "order": int(order) if order.isdigit() else 0,
                         "raw": lb})
        out.append({"id": pick_field(ch, spec.get("id")),
                    "name": pick_field(ch, spec.get("name")),
                    "subtitle": pick_field(ch, spec.get("subtitle") or []),
                    "labs": labs,
                    "raw": ch})
    return out


def parse_image_ids(value) -> list[str]:
    """兼容 JSON 字符串数组、[{id,fileName,fileUrl}]、原生数组、逗号分隔。"""
    if not value:
        return []
    items = value
    if isinstance(value, str):
        try:
            items = json.loads(value)
        except ValueError:
            items = re.split(r"[,;\s]+", value)
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for it in items:
        if isinstance(it, dict):
            fid = str(it.get("id") or it.get("fileId") or "").strip()
        else:
            fid = str(it).strip()
        if fid and fid not in out:
            out.append(fid)
    return out


def parse_task_types(text: str | None) -> list[str]:
    """「4」→['4']；「1-4」→['1','2','3','4']；空 → []。"""
    text = (text or "").strip()
    if not text:
        return []
    out: list[str] = []
    for part in re.split(r"[,，、\s]+", text):
        m = re.fullmatch(r"(\d+)\s*[-–~]\s*(\d+)", part)
        if m:
            a, b = sorted((int(m.group(1)), int(m.group(2))))
            out.extend(str(i) for i in range(a, b + 1))
        elif part.isdigit():
            out.append(part)
    return list(dict.fromkeys(out))


def lab_image_ids(session, ep: dict, course: dict, chapter: dict, lab: dict,
                  task_types: list[str] | None = None) -> list[str]:
    """调 GetLabTaskResult，把 data.stuImgs 解析成图片 id 列表。

    task_types 可给多个候选（有些课件的附件挂在别的 taskType 下）：
    按顺序问，**首个有结果的类型即停止**，避免无谓请求。
    """
    spec = ep.get("images") or {}
    if not spec.get("path"):
        return parse_image_ids(lab.get("raw", {}).get("imgs"))
    types = list(task_types or [str(spec.get("task_type", "4"))])
    ids: list[str] = []
    for tt in types:
        ctx = {"course_id": course["id"], "chapter_id": chapter["id"],
               "experiment_id": lab["id"], "class_id": course.get("class_id", ""),
               "task_type": tt}
        payload = fetch(session, spec, ctx, f"实验图片 {lab['name'][:16]}#{tt}")
        for fid in parse_image_ids(dig(payload, spec.get("items", "data.stuImgs"))):
            if fid not in ids:
                ids.append(fid)
        if ids:
            break
    if ids:
        return ids
    # 兜底：个别实验的图片写在详情 imgs 字段里
    return parse_image_ids(lab.get("raw", {}).get("imgs"))


# ══════════════════════ 交互选择 ══════════════════════
def parse_selection(text: str, total: int) -> list[int]:
    """`1,3` / `2-5` / `1,3-4` / 空=全部；返回 0 基下标，越界忽略。"""
    text = (text or "").strip()
    if not text or text in ("*", "all", "全部"):
        return list(range(total))
    picked: list[int] = []
    for part in re.split(r"[,，、\s]+", text):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-–~]\s*(\d+)", part)
        if m:
            a, b = sorted((int(m.group(1)), int(m.group(2))))
            picked.extend(range(a, b + 1))
        elif part.isdigit():
            picked.append(int(part))
        elif part in ("*", "all", "全部"):
            return list(range(total))
    out: list[int] = []
    for i in picked:
        idx = i - 1
        if 0 <= idx < total and idx not in out:
            out.append(idx)
    return out


def choose(nodes: list[dict], what: str, *, prompt_in=None, out=None) -> list[dict]:
    """打印编号并询问；回车=全部；无 stdin 时全选。"""
    import sys
    prompt_in = prompt_in or (lambda msg: input(msg))
    out = out or sys.stdout
    if not nodes:
        return []
    width = len(str(len(nodes)))
    for i, n in enumerate(nodes, 1):
        extra = n.get("subtitle") or ""
        line = f"  {i:>{width}}. {n.get('name') or '(未命名)'}"
        if extra:
            line += f"  —— {extra}"
        print(line, file=out)
    try:
        answer = prompt_in(f"选择{what}（回车=全部，可 1,3 或 2-5）：").strip()
    except EOFError:
        answer = ""
    return [nodes[i] for i in parse_selection(answer, len(nodes))]
