# -*- coding: utf-8 -*-
"""
login.py — ai.cqzuxia.com OAuth2 登录模块
=====================================================================
    python login.py --check        校验当前凭据是否可用（会打一次业务接口）
    python login.py --login        强制用账号密码重新登录
    python login.py --print-token  打印当前 access_token 与剩余有效期
    python login.py --whoami       打印 JWT 里的身份信息（stuID / 昵称 / 租户）

凭据优先级：本地缓存 → 配置区 ACCESS_TOKEN → refresh_token → 账号密码。

"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("缺少依赖，请先执行：  pip install requests")

# ══════════════════════ 配置区 ══════════════════════
#   ZUXIA_REFRESH_TOKEN / ZUXIA_USERNAME / ZUXIA_PASSWORD / ZUXIA_ACCESS_TOKEN

# ① refresh_token：长期可用。来自抓包 POST /connect/token 的响应。
REFRESH_TOKEN = ""

# ② 账号密码：refresh_token
USERNAME = ""
PASSWORD = ""
LOGIN_CODE = ""

# ③ 一次性 access_token：5 小时有效
ACCESS_TOKEN = ""

# 站点前端内置的 OAuth 客户端
CLIENT_ID = "43215cdff2d5407f8af074d2d7e589ee"
CLIENT_SECRET = "DBqEL1YfBmKgT9O491J1YnYoq84lYtB/LwMabAS2JEqa8I+r3z1VrDqymjisqJn3"
TENANT_ID = "32"

BASE_URL = "https://ai.cqzuxia.com"
TOKEN_PATH = "/connect/token"
LIST_PATH = "/growing/api/StuTask/GetStuDailyList"   # 仅用于 --check

TOKEN_CACHE = "data/token_cache.json"
LOG_FILE = "logs/login.log"
TIMEOUT = 20
MAX_RETRIES = 3
EXPIRY_MARGIN = 60        # 提前多少秒视为过期
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0")

# ══════════════════════ 配置区结束 ══════════════════════


class AuthError(Exception):
    """凭据缺失、过期、换取失败。"""


class ApiError(Exception):
    """接口返回错误。"""


# ------------------------- 日志 -------------------------
_LOG_PATH: Path | None = None


def _local_path(name: str) -> Path:
    p = Path(name)
    return p if p.is_absolute() else Path(__file__).resolve().parent / p


def _init_log() -> None:
    global _LOG_PATH
    if LOG_FILE:
        _LOG_PATH = _local_path(LOG_FILE)
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)


def log(level: str, event: str, **fields) -> None:
    record = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"),
              "level": level, "event": event}
    for k, v in fields.items():
        record[k] = "***" if any(s in k.lower() for s in
                                 ("cookie", "token", "password", "secret", "username")) else v
    if _LOG_PATH:
        with _LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    extra = " ".join(f"{k}={v}" for k, v in record.items() if k not in ("ts", "level", "event"))
    line = f"[{record['ts'][11:19]}] {level:<5} {event}"
    if extra:
        line += f" | {extra}"
    print(line, file=sys.stderr if level == "ERROR" else sys.stdout, flush=True)


# ------------------------- 凭据读取 -------------------------
def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _refresh_value() -> str:
    return _env("ZUXIA_REFRESH_TOKEN") or REFRESH_TOKEN


def _username_value() -> str:
    return _env("ZUXIA_USERNAME") or USERNAME


def _password_value() -> str:
    return _env("ZUXIA_PASSWORD") or PASSWORD


def _access_value() -> str:
    return _env("ZUXIA_ACCESS_TOKEN") or ACCESS_TOKEN


# ------------------------- HTTP -------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": BASE_URL,
        "Referer": BASE_URL + "/",
    })
    return s


def request(session, method: str, path: str, *, data=None, params=None,
            label: str = "") -> dict:
    """发请求并解析 JSON。5xx / 网络异常重试 3 次。"""
    url = BASE_URL + path
    resp = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.request(method, url, data=data, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            log("WARN", "网络异常，准备重试", attempt=attempt, error=type(exc).__name__)
            if attempt < MAX_RETRIES:
                time.sleep(0.8 * 2 ** (attempt - 1))
                continue
            raise ApiError(f"网络请求失败（已重试 {MAX_RETRIES} 次）：{type(exc).__name__}") from exc
        if resp.status_code >= 500 and attempt < MAX_RETRIES:
            log("WARN", "服务端 5xx，准备重试", status=resp.status_code, attempt=attempt)
            time.sleep(0.8 * 2 ** (attempt - 1))
            continue
        break

    if resp is None:
        raise ApiError("请求未发出")
    if resp.status_code in (401, 403):
        raise AuthError(f"HTTP {resp.status_code}：凭据无效或已失效")
    if not resp.ok:
        # 登录接口失败通常是 400 + {"error": ...}，先尝试读出原因
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("error"):
            raise AuthError(f"{body.get('error')}：{body.get('error_description', '')}".strip("："))
        raise ApiError(f"请求失败：HTTP {resp.status_code} {label}")
    if "json" not in resp.headers.get("Content-Type", "").lower():
        raise AuthError("返回的不是 JSON（通常是被重定向到登录页），请检查凭据")
    try:
        obj = resp.json()
    except ValueError as exc:
        raise ApiError(f"响应不是合法 JSON：{label}") from exc
    # OAuth 错误体（invalid_grant / invalid_client / unsupported_grant_type ...）
    if isinstance(obj, dict) and obj.get("error"):
        raise AuthError(f"{obj['error']}：{obj.get('error_description', '')}".strip("："))
    return obj


# ------------------------- 令牌存取 -------------------------
def _b64_payload(token: str) -> dict:
    """解出 JWT 的 payload（不验签，只看字段）。解不出返回 {}。"""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def jwt_exp(token: str) -> int:
    """从 JWT 里读出 exp（unix 秒），读不出返回 0。"""
    try:
        return int(_b64_payload(token).get("exp", 0))
    except (TypeError, ValueError):
        return 0


def jwt_payload(token: str) -> dict:
    """JWT 里的身份信息：sub(stuID) / name / nickname / tenantid ..."""
    return _b64_payload(token)


def load_cache() -> dict:
    if not TOKEN_CACHE:
        return {}
    try:
        return json.loads(_local_path(TOKEN_CACHE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_cache(obj: dict) -> None:
    if not TOKEN_CACHE:
        return
    p = _local_path(TOKEN_CACHE)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        p.chmod(0o600)          # 仅所有者可读写（Linux / Termux 有效）
    except OSError:
        pass


def store_token(obj: dict) -> str:
    """保存并返回 access_token；refresh_token 有则覆盖、无则沿用。"""
    access = obj.get("access_token")
    if not access:
        raise AuthError(f"登录接口未返回 access_token（响应字段：{sorted(obj)}）")
    cache = {
        "access_token": access,
        "refresh_token": (obj.get("refresh_token")
                          or load_cache().get("refresh_token")
                          or _refresh_value()),
        "exp": int(time.time()) + int(obj.get("expires_in") or 18000),
        "obtained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_cache(cache)
    return access


# ------------------------- 两种登录方式 -------------------------
def refresh_access_token(session, refresh: str) -> str:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    session.headers.pop("Authorization", None)      # 关键：换 token 时不带旧 Bearer
    try:
        obj = request(session, "POST", TOKEN_PATH, data=form, label="refresh_token")
    except (ApiError, AuthError) as exc:
        raise AuthError(f"refresh_token 换发失败（{exc}）；可能已失效，请重新抓登录包") from exc
    return store_token(obj)


def login_password(session) -> str:
    username, password = _username_value(), _password_value()
    if not (username and password):
        raise AuthError("未配置 USERNAME / PASSWORD，无法走密码登录")
    form = {
        "username": username,
        "password": password,
        "code": LOGIN_CODE,
        "vid": "",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "password",
        "tenant_id": TENANT_ID,
    }
    session.headers.pop("Authorization", None)
    try:
        obj = request(session, "POST", TOKEN_PATH, data=form, label="password_login")
    except (ApiError, AuthError) as exc:
        raise AuthError(f"账号密码登录失败（{exc}）；请检查 USERNAME / PASSWORD / code") from exc
    return store_token(obj)


def resolve_token(session, *, force_password: bool = False) -> str:
    """缓存 → ACCESS_TOKEN → refresh_token → 账号密码。"""
    if force_password:
        return login_password(session)
    now = time.time()

    cache = load_cache()
    if cache.get("access_token") and cache.get("exp", 0) > now + EXPIRY_MARGIN:
        log("INFO", "复用缓存 access_token", expire_in_min=round((cache["exp"] - now) / 60))
        return cache["access_token"]

    access = _access_value()
    if access:
        exp = jwt_exp(access)
        if exp > now + EXPIRY_MARGIN:
            log("INFO", "使用配置区 ACCESS_TOKEN", expire_in_min=round((exp - now) / 60))
            return access
        log("WARN", "配置区 ACCESS_TOKEN 已过期，尝试自动续期")

    refresh = cache.get("refresh_token") or _refresh_value()
    if refresh:
        try:
            token = refresh_access_token(session, refresh)
            log("INFO", "refresh_token 换发成功")
            return token
        except AuthError as exc:
            log("WARN", "刷新失败", detail=str(exc))

    if _username_value() and _password_value():
        return login_password(session)

    raise AuthError("没有可用的登录凭据：请填 REFRESH_TOKEN（推荐）或 USERNAME/PASSWORD")


def authorized_session(*, force_password: bool = False) -> requests.Session:
    """拿到已带 Authorization 头的 session，业务代码直接用这个。

        session = authorized_session()
        request(session, "GET", LIST_PATH, params={...})
    """
    session = make_session()
    token = resolve_token(session, force_password=force_password)
    session.headers["Authorization"] = "Bearer " + token
    return session


# ------------------------- 登录态校验 -------------------------
def check_login(session) -> tuple[list[dict], int]:
    now = datetime.now()
    obj = request(session, "GET", LIST_PATH,
                  params={"Year": now.year, "Month": now.month},
                  label="GetStuDailyList")
    if obj.get("success") is False or obj.get("code") not in (None, 0, "0"):
        raise ApiError(f"校验接口返回业务错误：{obj.get('msg') or obj}")
    days = obj.get("data") or []
    prefix = now.strftime("%Y-%m-%d")
    today: list[dict] = []
    for day in days:
        if str(day.get("date", "")).startswith(prefix):
            today = day.get("stuDailyAssList") or []
            break
    return today, len(days)


# ------------------------- 入口 -------------------------
def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="OAuth2 登录自测")
    ap.add_argument("--check", action="store_true", help="校验凭据（调用业务接口）")
    ap.add_argument("--login", action="store_true", help="强制账号密码重新登录")
    ap.add_argument("--print-token", action="store_true", help="打印 access_token 与剩余有效期")
    ap.add_argument("--whoami", action="store_true", help="打印 JWT 里的身份信息")
    args = ap.parse_args()
    _init_log()

    session = make_session()
    try:
        token = resolve_token(session, force_password=args.login)
        session.headers["Authorization"] = "Bearer " + token
        log("INFO", "认证就绪", scheme="Bearer")

        if args.print_token:
            remain = max(0, jwt_exp(token) - int(time.time()))
            print(f"access_token = {token}")
            print(f"剩余有效期   = {remain // 60} 分 {remain % 60} 秒")

        if args.whoami:
            info = jwt_payload(token)
            for key in ("sub", "name", "nickname", "tenantid", "client_id", "exp"):
                if key in info:
                    print(f"{key:<10} = {info[key]}")

        if args.check:
            today, days = check_login(session)
            print(f"登录态有效：当月返回 {days} 天数据，当天已有 {len(today)} 条每日任务记录")
            for r in today:
                print(f"  - assType={r.get('assType')} 文字={r.get('comment')!r} "
                      f"图片={r.get('imgJson')} 积分={r.get('score')}")
        return 0
    except AuthError as exc:
        log("ERROR", "登录失败", detail=str(exc))
        print("请更新 REFRESH_TOKEN / 账号密码，或重新抓一次登录包。", file=sys.stderr)
        return 3
    except ApiError as exc:
        log("ERROR", "执行失败", error_type=type(exc).__name__, detail=str(exc))
        return 4
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
