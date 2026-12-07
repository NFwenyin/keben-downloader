# -*- coding: utf-8 -*-
"""
国家中小学智慧教育平台 · 电子课本 PDF 下载器

数据来源：https://basic.smartedu.cn/tchMaterial
- 目录：s-file-2.ykt.cbern.com.cn/zxx/ndrs/resources/tch_material/part_*.json
- 详情：s-file-1.ykt.cbern.com.cn/zxx/ndrv2/resources/tch_material/details/<id>.json
- PDF ：ndr-private CDN 上的源文件（配合 X-ND-AUTH 头）

仅使用 Python 标准库，双击运行或 `python 电子课本下载器.py`。
"""

import ctypes
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "国家中小学智慧教育平台 · 电子课本下载器"
VERSION = "1.4.8"
# 自动更新源：GitHub 仓库（"owner/repo"）。留空则默认不检查更新；
# 也可在程序目录放置 update_config.json 覆盖：{"repo": "owner/repo", "check": true}
GITHUB_REPO = "NFwenyin/keben-downloader"
# Release 里 exe 资产的固定文件名，下载时用 latest/download/<该名字> 永远取最新
ASSET_NAME = "keben-downloader.exe"


def app_root() -> Path:
    """软件根目录：打包后取 exe 所在目录，源码运行时取脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent
TAG_URL = "https://s-file-2.ykt.cbern.com.cn/zxx/ndrs/tags/tch_material_tag.json"
# 目录分片：平台把整份目录拆成 part_100.json、part_101.json … 存放（s-file-1/2/3 三个镜像同源）。
# 分片数量会随平台更新增加，所以启动时先并发取已知的 3 个，再向后批量探测：
# 按批向后取，连续缺失达到上限才停止，这样即使中间某个分片暂时缺失也不会截断；
# 单个主机网络异常时自动切换到其它镜像。
CATALOG_HOSTS = ("s-file-2", "s-file-1", "s-file-3")
CATALOG_PART_BASE = 100
CATALOG_KNOWN_PARTS = 3   # 已知必定存在的分片数量（并发拉取）
CATALOG_PROBE_BATCH = 3   # 每次向后探测的分片数
CATALOG_MAX_MISS = 3      # 连续缺失多少个分片才判定“没有更多”
CATALOG_MAX_PARTS = 60    # 探测上限，防止接口异常时无限请求
DETAIL_URL = "https://s-file-1.ykt.cbern.com.cn/zxx/ndrv2/resources/tch_material/details/{id}.json"


def catalog_url(index, host="s-file-2"):
    return (f"https://{host}.ykt.cbern.com.cn/zxx/ndrs/resources/"
            f"tch_material/part_{index}.json")

HEADERS = {
    "Authorization": "Bearer 0",
    "Origin": "https://basic.smartedu.cn",
    "Referer": "https://basic.smartedu.cn/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "X-ND-AUTH": 'MAC id="0",nonce="0",mac="0"',
}
TIMEOUT = 60
CHUNK = 256 * 1024

DIM_FIELDS = {
    "zxxxd": "xd",  # 学段
    "zxxxk": "xk",  # 学科
    "zxxbb": "bb",  # 版本
    "zxxnj": "nj",  # 年级
    "zxxcc": "cc",  # 册次
    "zxxlb": "lb",  # 盲/聋/培智
}


# ---------------------------------------------------------------- 网络与解析

def http_get(url, timeout=TIMEOUT):
    url = urllib.parse.quote(url, safe=":/?&=%@+,;")
    req = urllib.request.Request(url, headers=HEADERS)
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_json(url, retries=3):
    last_error = None
    for attempt in range(retries):
        try:
            with http_get(url) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < retries - 1:
                time.sleep(1 + attempt)
    raise last_error


# ---------------------------------------------------------------- 自动更新

def http_get_raw(url, timeout=TIMEOUT):
    """不带教材平台专用头的普通请求，用于访问 GitHub API。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "keben-downloader-updater",
        "Accept": "application/vnd.github+json",
    })
    return urllib.request.urlopen(req, timeout=timeout)


def load_update_config():
    """读取程序目录下的 update_config.json，用于覆盖更新源配置。

    返回 dict，可能为空。支持字段：repo（"owner/repo"）、check（bool）。
    """
    path = app_root() / "update_config.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def parse_version(s):
    """把 "v1.2.3" / "1.2.3" 解析为可比较的整数元组。"""
    return tuple(int(x) for x in re.findall(r"\d+", s or "")) or (0,)


def is_newer(remote, local):
    """remote 是否严格新于 local。"""
    return parse_version(remote) > parse_version(local)


def fetch_release_api(repo, retries=1):
    """调用官方 API 获取最新 Release，返回 dict；失败（含限流）抛异常。"""
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    last_error = None
    for attempt in range(retries):
        try:
            with http_get_raw(url, timeout=8) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # 限流(403)/404 等直接交给后备方案，重试没有意义
            raise exc
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < retries - 1:
                time.sleep(1)
    raise last_error


def latest_tag_via_download(repo):
    """从下载地址的 302 跳转里解析 tag，比 releases/latest 页面快很多。

    /releases/latest/download/<资产> 会 302 到
    /releases/download/<tag>/<资产>，据此拿到版本号。
    """
    url = (f"https://github.com/{repo}/releases/latest/download/"
           f"{ASSET_NAME}?cb={int(time.time())}")
    location = _no_redirect_location(url, timeout=25)
    m = re.search(r"/releases/download/([^/?#]+)/", location or "")
    return m.group(1) if m else ""


def _no_redirect_location(url, timeout=25):
    """请求 URL 但不跟随跳转，返回 Location 头（失败返回空串）。"""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "keben-downloader-updater"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            return ""
        return exc.headers.get("Location") or ""
    except Exception:  # noqa: BLE001
        return ""


def check_latest_release(repo):
    """查询 GitHub 最新 release，返回 (tag_name, exe下载地址, 更新说明)。

    依次尝试三种方式，任一成功即可：
    1. 官方 API —— 能拿到标签、更新说明和资产直链（匿名限额 60 次/小时）；
    2. 下载地址的 302 跳转 —— 最快，且不受 API 限流影响；
    3. releases/latest 网页跳转 —— 最后的兜底。
    全部失败才抛异常，由调用方静默处理。
    """
    try:
        data = fetch_release_api(repo)
        tag = data.get("tag_name") or ""
        notes = data.get("body") or ""
        exe_url = ""
        for a in data.get("assets") or []:
            if (a.get("name") or "").lower().endswith(".exe"):
                exe_url = a.get("browser_download_url") or ""
                break
        if tag and exe_url:
            # 带随机参数，避开 CDN 缓存拿到上一版的文件
            return tag, f"{exe_url}?cb={int(time.time())}", notes
    except Exception:  # noqa: BLE001
        pass

    for finder in (latest_tag_via_download, latest_tag_via_redirect):
        tag = finder(repo)
        if tag:
            url = (f"https://github.com/{repo}/releases/latest/download/"
                   f"{ASSET_NAME}?cb={int(time.time())}")
            return tag, url, ""
    raise RuntimeError("无法获取最新版本信息（API、下载跳转与网页跳转均失败）")


def latest_tag_via_redirect(repo):
    """通过 /releases/latest 的 302 跳转解析最新 tag，不消耗 API 配额。

    必须带一个随机参数，否则 GitHub 的 CDN 会缓存跳转目标，
    刚发布新版本时可能仍返回上一个版本号。国内网络访问该页面较慢，
    因此超时给到 40 秒。
    """
    url = f"https://github.com/{repo}/releases/latest?cb={int(time.time())}"
    location = _no_redirect_location(url, timeout=40)
    m = re.search(r"/releases/tag/([^/?#]+)", location or "")
    return m.group(1) if m else ""


def load_tag_names():
    """构建完整标签路径 -> [(维度, 名称), ...] 映射。

    同一个 tag_id 在不同分支下可能对应不同名称（例如多个“统编版”），
    因此必须按完整路径解析，不能只按 id 建表。
    """
    data = fetch_json(TAG_URL)
    mapping = {}

    def walk(node, parent_key, names):
        if not isinstance(node, dict):
            return
        tid = node.get("tag_id") or node.get("tag_path")
        if tid:
            key = f"{parent_key}/{tid}" if parent_key else tid
            current = names + [(node.get("tag_dimension_id"), node.get("tag_name"))]
            mapping[key] = current
        else:
            key, current = parent_key, names
        for child in (node.get("children") or []) + (node.get("hierarchies") or []):
            walk(child, key, current)

    walk(data, "", [])
    return mapping


def parse_tag_path(path, tags):
    info = {"xd": "", "xk": "", "bb": "", "nj": "", "cc": "", "lb": ""}
    # 部分旧资源的末级（册次）标签不在标签树里，按最长可匹配前缀解析
    key = path
    while key and key not in tags:
        key = key.rsplit("/", 1)[0]
    for dim, name in tags.get(key, []):
        field = DIM_FIELDS.get(dim)
        if name and field:
            info[field] = name
    return info


def extract_thumb(item):
    """从目录项提取封面缩略图 URL（优先 thumbnails，退回 preview.Slide1）。"""
    cp = item.get("custom_properties") or {}
    thumbs = cp.get("thumbnails") or []
    if thumbs:
        return thumbs[0]
    preview = cp.get("preview") or {}
    return preview.get("Slide1", "")


def normalize_for_search(s):
    """去掉空格、标点与分隔符后小写，用于宽松匹配。

    例如“世界历史 九年级 下册”和“世界历史·九年级下册”都会归一到
    “世界历史九年级下册”，从而能被同一条目命中。
    """
    return re.sub(r"[\s·、，,。.（）()《》<>\[\]【】\-—_/\\:：]+", "", s or "").casefold()


def infer_ce_from_title(title):
    """当目录标签缺失册次时，从标题兜底推断上册/下册。"""
    if not title:
        return ""
    if "下册" in title or "第二册" in title or "第2册" in title:
        return "下册"
    if "上册" in title or "第一册" in title or "第1册" in title:
        return "上册"
    return ""


def derive_year_term(update_time, cc):
    """根据更新时间年份 + 册次推断“26春/26秋”之类的年份版本。

    规则：年份取 update_time 的年份后两位；册次含“下/第二”为春（春季学期），
    含“上/第一”为秋（秋季学期），否则按月份（2-7 月春、其余秋）兜底。
    """
    year = ""
    m = re.match(r"(\d{4})", update_time or "")
    if m:
        year = m.group(1)[2:]
    if not year:
        return ""
    cc = cc or ""
    if "下" in cc or "第二" in cc:
        term = "春"
    elif "上" in cc or "第一" in cc:
        term = "秋"
    else:
        m2 = re.search(r"-(\d{2})-", update_time or "")
        month = int(m2.group(1)) if m2 else 0
        term = "春" if 2 <= month <= 7 else "秋"
    return f"{year}{term}"


def fetch_catalog_part(index, retries=3):
    """拉取单个目录分片；分片不存在返回 None，网络异常时在镜像间切换。

    平台对不存在的分片返回 403（对象存储 AccessDenied），不是 404，
    两者都视为“该分片不存在”；三个镜像同源，故 403 不再换主机重试。
    """
    last_error = None
    for host in CATALOG_HOSTS:
        try:
            return fetch_json(catalog_url(index, host), retries=retries)
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                return None
            last_error = exc
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise last_error


def load_catalog_shards():
    """拉取全部目录分片：先并发取已知分片，再向后批量探测新增分片。"""
    results = []
    with ThreadPoolExecutor(max_workers=CATALOG_KNOWN_PARTS) as pool:
        futures = [pool.submit(fetch_catalog_part, CATALOG_PART_BASE + i)
                   for i in range(CATALOG_KNOWN_PARTS)]
        for future in futures:
            results.append(future.result())

    # 向后按批探测：连续 CATALOG_MAX_MISS 个分片缺失才停止，
    # 这样平台即使中间少了一个分片，也不会把后面的分片一起截断。
    limit = CATALOG_PART_BASE + CATALOG_MAX_PARTS
    index = CATALOG_PART_BASE + CATALOG_KNOWN_PARTS
    misses = 0
    while index < limit and misses < CATALOG_MAX_MISS:
        batch = list(range(index, min(index + CATALOG_PROBE_BATCH, limit)))
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            parts = list(pool.map(lambda i: fetch_catalog_part(i, retries=1), batch))
        for part in parts:
            if part is None:
                misses += 1
            else:
                misses = 0
                results.append(part)
        index += len(batch)

    results = [part for part in results if part is not None]
    if not results:
        raise RuntimeError("目录分片全部获取失败（可能是平台接口调整或网络异常）")
    return results


def load_catalog(tags):
    """并发拉取目录分片，合并去重。"""
    books = {}
    results = load_catalog_shards()
    for items in results:
        if not isinstance(items, list):
            continue
        for item in items:
            bid = item.get("id")
            if not bid or bid in books:
                continue
            title = (item.get("title") or "").strip()
            info = {"id": bid, "title": title,
                    "thumb": extract_thumb(item),
                    "xd": "", "xk": "", "bb": "", "nj": "", "cc": "", "lb": "",
                    "year_term": ""}
            paths = item.get("tag_paths") or []
            if paths:
                info.update(parse_tag_path(paths[0], tags))
            # 册次缺失时从标题兜底
            if not info["cc"]:
                info["cc"] = infer_ce_from_title(title)
            # 搜索文本：标题 + 全局标签名（去掉空格/标点后拼接，便于宽松匹配）
            glabel = item.get("global_label") or {}
            names = [title] + list(glabel.get("zh-CN") or [])
            info["search_text"] = " ".join(normalize_for_search(n) for n in names if n)
            info["year_term"] = derive_year_term(item.get("update_time") or "", info["cc"])
            books[bid] = info
    return sorted(
        books.values(),
        # 未识别分类的资源排在最后
        key=lambda b: tuple(b[k] or "\uffff" for k in ("xd", "xk", "bb", "nj", "cc")) + (b["title"],),
    )


def parse_book_reference(text):
    """从详情页链接、图片地址或裸 ID 中提取课本 ID。"""
    text = (text or "").strip()
    if not text:
        return None
    m = re.search(r"[?&]contentId=([0-9a-fA-F-]{36})", text)
    if m:
        return m.group(1)
    m = re.search(r"/assets(?:s_document)?/([0-9a-fA-F-]{36})\.(?:pkg|t)", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9a-fA-F-]{36}", text):
        return text
    return None


def find_pdf_item(detail):
    """在 ti_items 中挑选 PDF 源文件。"""
    items = detail.get("ti_items") or []
    for item in items:
        if item.get("ti_format") == "pdf" and item.get("ti_is_source_file"):
            return item
    for item in items:
        if item.get("ti_format") == "pdf":
            return item
    for item in items:
        if str(item.get("ti_format", "")).lower() == "pdf":
            return item
    return None


def build_pdf_urls(item):
    """生成候选下载地址：三家私有 CDN + 对应公开 CDN，按可靠性排序。"""
    paths = []
    storage = item.get("ti_storage") or ""
    if storage:
        storage = storage.replace("cs_path:${ref-path}", "")
        if storage.startswith("http"):
            paths.append(urlsplit(storage).path)
        elif storage.startswith("/"):
            paths.append(storage)
    for url in item.get("ti_storages") or []:
        if url and url.startswith("http"):
            paths.append(urlsplit(url).path)
    paths = list(dict.fromkeys(paths))

    urls = []
    for path in paths:
        for host in ("r1", "r2", "r3"):
            urls.append(f"https://{host}-ndr-private.ykt.cbern.com.cn{path}")
        for host in ("r1", "r2", "r3"):
            urls.append(f"https://{host}-ndr.ykt.cbern.com.cn{path}")
    return urls


def sanitize_filename(name):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:120] or "课本"


def format_size(n):
    """字节数格式化为可读大小，空值返回占位符。"""
    if not n:
        return "—"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1048576:.1f} MB"


def wrap_text_fit(text, max_px, font):
    """按像素宽度精确换行，最多两行；超出部分在第二行末尾加省略号。

    font 为 tkinter.font.Font 对象，measure() 按真实字形宽度测量，
    避免中英文混排时按字符数估算导致的横向溢出。
    """
    if not text or font.measure(text) <= max_px:
        return text
    lines = []
    start = 0
    n = len(text)
    while start < n and len(lines) < 2:
        lo, hi = start + 1, n
        best = start + 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if font.measure(text[start:mid]) <= max_px:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        lines.append(text[start:best])
        start = best
    if start < n:
        # 仍有剩余字符未显示，第二行末尾加省略号
        tail = lines[1][:-1] + "…"
        while tail and font.measure(tail) > max_px:
            tail = tail[:-2] + "…"
        lines[1] = tail
    return "\n".join(lines)


def resolve_pdf_url(book_id):
    """查询详情，返回 (标题, PDF 地址候选列表)。"""
    detail = None
    last_error = None
    for host in ("s-file-1", "s-file-2"):
        try:
            detail = fetch_json(DETAIL_URL.format(id=book_id).replace("s-file-1", host))
            break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    if detail is None:
        raise RuntimeError(f"获取课本详情失败：{last_error}")

    item = find_pdf_item(detail)
    if not item:
        raise RuntimeError("该资源没有提供 PDF 源文件（可能仅支持在线阅读）")

    urls = build_pdf_urls(item)
    if not urls:
        raise RuntimeError("未找到可用的 PDF 下载地址")
    title = (detail.get("title") or "").strip() or book_id
    return title, urls


HTTP_HINTS = {
    400: "平台还没上传这本书的文件，只有书名",
    403: "平台未开放该文件（无权限或文件不存在）",
    404: "平台没有这个文件",
}   # 状态码 -> 给用户看得懂的说明


def describe_download_error(exc):
    """把下载异常整理成便于阅读的说明：原因 + 候选地址统计 + 状态码含义。"""
    text = str(exc)
    if isinstance(exc, DownloadError) and exc.attempts:
        summary = exc.summary()
        if summary:
            text += f"\n    候选地址：{summary}"
        codes = sorted({s for _h, s in exc.attempts
                        if isinstance(s, int) and s in HTTP_HINTS})
        if codes:
            text += "\n    " + "；".join(f"HTTP {c} = {HTTP_HINTS[c]}" for c in codes)
    return text


class DownloadError(RuntimeError):
    """下载失败，并记录每个候选地址的失败情况（主机 + 状态码/异常）。"""

    def __init__(self, message, attempts=None):
        super().__init__(message)
        self.attempts = attempts or []   # [(主机, 状态码或异常名), ...]

    def summary(self):
        """把各候选地址的失败状态汇总成“HTTP 400×3、HTTP 403×3”。"""
        counts = {}
        for _host, status in self.attempts:
            label = f"HTTP {status}" if isinstance(status, int) else status
            counts[label] = counts.get(label, 0) + 1
        return "、".join(f"{k}×{v}" for k, v in counts.items()) if counts else ""


def download_pdf(urls, dest, progress_cb, cancel_event):
    """依次尝试候选地址下载，成功返回文件大小；全部失败时带明细抛 DownloadError。"""
    last_error = None
    missing = 0
    attempts = []
    for url in urls:
        if cancel_event.is_set():
            raise RuntimeError("已取消")
        try:
            with http_get(url) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                with open(dest, "wb") as fh:
                    while True:
                        if cancel_event.is_set():
                            raise RuntimeError("已取消")
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        done += len(chunk)
                        progress_cb(done, total)
                if done == 0:
                    raise RuntimeError("下载内容为空")
                with open(dest, "rb") as fh:
                    if fh.read(5) != b"%PDF-":
                        raise RuntimeError("返回内容不是 PDF")
                return done
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if isinstance(exc, urllib.error.HTTPError):
                status = exc.code
                # 400/403/404 表示该地址确实没有文件（平台未上传或已下架）
                if status in (400, 403, 404):
                    missing += 1
            else:
                status = type(exc).__name__
            attempts.append((urlsplit(url).netloc, status))
            Path(dest).unlink(missing_ok=True)
    if urls and missing == len(urls):
        raise DownloadError("该资源暂时无法下载", attempts)
    raise DownloadError(f"下载失败：{last_error}", attempts)


def unique_path(directory, filename):
    path = directory / filename
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(1, 1000):
        candidate = directory / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    return path


# ---------------------------------------------------------------- 图形界面

# 浅色主题配色（单一强调色）
COLOR_BG = "#F5F6F8"          # 窗口底色
COLOR_SURFACE = "#FFFFFF"     # 卡片/列表底色
COLOR_BORDER = "#E7E9EE"      # 分割线/描边
COLOR_DIVIDER = "#F1F3F6"     # 行分隔线
COLOR_TEXT = "#1F2937"        # 主文字
COLOR_MUTED = "#6B7280"       # 次要文字
COLOR_FAINT = "#9CA3AF"       # 更弱的文字
COLOR_ACCENT = "#2563EB"      # 强调色
COLOR_ACCENT_DARK = "#1D4ED8"
COLOR_ACCENT_SOFT = "#EFF4FF"  # 选中行底色
COLOR_HOVER = "#FAFBFD"       # 悬停行底色
COLOR_TAG_BG = "#F1F3F7"      # 标签底色

# 列表尺寸（像素）
ROW_H = 78
THUMB_W = 44
THUMB_H = 60
ROW_INSET = 16
HEADER_H = 36
COVER_W = THUMB_W + 18
# 右侧固定列：(字段, 表头, 列宽)
FIXED_COLS = [
    ("publisher", "出版社", 152),
    ("size", "大小", 86),
]


class PillProgress(tk.Canvas):
    """细圆角进度条，替代默认绿色 ttk 进度条以统一浅色风格。"""

    def __init__(self, master, height=6, **kwargs):
        super().__init__(master, height=height, bg=COLOR_SURFACE,
                         highlightthickness=0, bd=0, **kwargs)
        self._value = 0.0
        self.bind("<Configure>", lambda _e: self._draw())

    def set(self, percent):
        self._value = max(0.0, min(100.0, float(percent)))
        self._draw()

    def _pill(self, x1, y1, x2, y2, radius, fill):
        pts = [
            x1 + radius, y1, x2 - radius, y1, x2, y1,
            x2, y1 + radius, x2, y2 - radius, x2, y2,
            x2 - radius, y2, x1 + radius, y2, x1, y2,
            x1, y2 - radius, x1, y1 + radius, x1, y1,
        ]
        self.create_polygon(pts, smooth=True, fill=fill, outline="")

    def _draw(self):
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 2:
            return
        r = h / 2
        self._pill(0, 0, w, h, r, "#E8EBF0")
        if self._value > 0:
            fw = max(h, w * self._value / 100.0)
            self._pill(0, 0, fw, h, r, COLOR_ACCENT)


class App:
    def __init__(self, root):
        self.root = root
        self.books = []
        self.filtered = []
        self.events = queue.Queue()
        self.cancel_event = threading.Event()
        self.downloading = False
        self.tags = {}

        # 封面网格相关状态
        self._thumb_cache = {}    # book_id -> ImageTk.PhotoImage / None(失败占位)
        self._thumb_loading = set()  # 正在后台下载的 book_id
        self._selected = set()    # 选中的 book_id
        self._grid = {}           # book_id -> canvas item 信息
        self._rows = {}           # 行号 -> canvas item 信息
        self._hover_idx = None    # 当前悬停行号
        self._last_width = 0      # 上次渲染时的画布宽度
        self._resize_job = None   # 防抖重绘的 after 句柄

        # 右侧信息面板相关状态
        self._detail_cache = {}    # book_id -> (publisher, size)
        self._detail_loading = set()

        root.title(f"{APP_TITLE}  v{VERSION}")
        root.geometry("1180x760")
        root.minsize(900, 600)
        self._set_window_icon()
        self._build_ui()
        self._load_catalog()
        self._check_updates()
        self.root.after(100, self._drain_events)
        self.root.after(400, self._show_updated_notice)

    def _show_updated_notice(self):
        """更新替换完成后，由新版在启动时提示一次。"""
        marker = Path(tempfile.gettempdir()) / UPDATE_DONE_MARK
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            marker.unlink(missing_ok=True)
        except (OSError, ValueError):
            return
        # 超过 10 分钟的旧标记不提示（例如上次替换后用户一直没启动）
        if time.time() - float(data.get("time") or 0) > 600:
            return
        messagebox.showinfo(
            "更新完成",
            f"已更新到 v{data.get('version') or VERSION}，本次启动即生效。")

    def _set_window_icon(self):
        """设置窗口/任务栏图标；打包后从临时解包目录读取，源码运行时读同目录。"""
        base = Path(getattr(sys, "_MEIPASS", str(app_root())))
        ico = base / "app.ico"
        if not ico.exists():
            return
        try:
            self.root.iconbitmap(default=str(ico))
        except tk.TclError:
            pass

    # ------------------------------------------------------------ 界面搭建

    def _build_ui(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        self.root.configure(background=COLOR_BG)
        self.root.option_add("*Font", ("Microsoft YaHei UI", 10))

        self._font_title = tkfont.Font(root=self.root, family="Microsoft YaHei UI", size=11)
        self._font_meta = tkfont.Font(root=self.root, family="Microsoft YaHei UI", size=9)
        self._font_cell = tkfont.Font(root=self.root, family="Microsoft YaHei UI", size=10)
        self._font_head = tkfont.Font(root=self.root, family="Microsoft YaHei UI", size=9)

        self._build_action_bar()
        self._build_toolbar()
        self._build_list()

    def _build_toolbar(self):
        wrap = tk.Frame(self.root, bg=COLOR_BG)
        wrap.pack(fill="x", padx=18, pady=(14, 0))

        # 搜索框（占满整行，主要操作优先）
        box = tk.Frame(wrap, bg=COLOR_SURFACE, highlightbackground=COLOR_BORDER,
                       highlightthickness=1)
        box.pack(fill="x")
        tk.Label(box, text="搜索", bg=COLOR_SURFACE, fg=COLOR_FAINT,
                 font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(14, 0), pady=9)
        self.search_var = tk.StringVar()
        tk.Entry(box, textvariable=self.search_var, bd=0, bg=COLOR_SURFACE,
                 fg=COLOR_TEXT, insertbackground=COLOR_ACCENT, relief="flat",
                 font=("Microsoft YaHei UI", 11)).pack(
            side="left", fill="x", expand=True, padx=(10, 14), pady=9)

        # 筛选行
        filters = tk.Frame(self.root, bg=COLOR_BG)
        filters.pack(fill="x", padx=18, pady=(10, 0))

        tk.Label(filters, text="学段", bg=COLOR_BG, fg=COLOR_MUTED,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.xd_box = ttk.Combobox(filters, width=9, state="readonly", values=["全部"])
        self.xd_box.pack(side="left", padx=(6, 16))
        self.xd_box.set("全部")

        tk.Label(filters, text="学科", bg=COLOR_BG, fg=COLOR_MUTED,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.xk_box = ttk.Combobox(filters, width=11, state="readonly", values=["全部"])
        self.xk_box.pack(side="left", padx=(6, 16))
        self.xk_box.set("全部")

        self.refresh_btn = tk.Button(filters, text="刷新目录", command=self._load_catalog,
                                     bg=COLOR_BG, fg=COLOR_MUTED, activebackground=COLOR_BG,
                                     activeforeground=COLOR_ACCENT, relief="flat", bd=0,
                                     cursor="hand2", font=("Microsoft YaHei UI", 9),
                                     padx=6, pady=2)
        self.refresh_btn.pack(side="left")

        self.count_label = tk.Label(filters, text="正在加载目录…", bg=COLOR_BG,
                                    fg=COLOR_MUTED, font=("Microsoft YaHei UI", 9))
        self.count_label.pack(side="right")

        # 选择操作
        tk.Button(filters, text="清空选择", command=self._clear_selection,
                  bg=COLOR_BG, fg=COLOR_MUTED, activebackground=COLOR_BG,
                  activeforeground=COLOR_ACCENT, relief="flat", bd=0, cursor="hand2",
                  font=("Microsoft YaHei UI", 9), padx=6).pack(side="right", padx=(0, 4))
        tk.Button(filters, text="全选", command=self._select_all,
                  bg=COLOR_BG, fg=COLOR_MUTED, activebackground=COLOR_BG,
                  activeforeground=COLOR_ACCENT, relief="flat", bd=0, cursor="hand2",
                  font=("Microsoft YaHei UI", 9), padx=6).pack(side="right")

        self.search_var.trace_add("write", lambda *_: self._apply_filter())
        self.xd_box.bind("<<ComboboxSelected>>", lambda _e: self._apply_filter())
        self.xk_box.bind("<<ComboboxSelected>>", lambda _e: self._apply_filter())

    def _build_list(self):
        wrap = tk.Frame(self.root, bg=COLOR_BG)
        wrap.pack(fill="both", expand=True, padx=18, pady=(12, 12))

        card = tk.Frame(wrap, bg=COLOR_SURFACE, highlightbackground=COLOR_BORDER,
                        highlightthickness=1)
        card.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(card, bg=COLOR_SURFACE, highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(card, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True, padx=(0, 1), pady=1)
        vsb.pack(side="right", fill="y", pady=1)

        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Button-1>", self._on_card_click)
        self.canvas.bind("<Double-1>", self._on_card_double)
        self.canvas.bind("<Button-3>", self._on_card_right_click)
        self.canvas.bind("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", self._on_leave)

    def _build_action_bar(self):
        bar = tk.Frame(self.root, bg=COLOR_SURFACE)
        bar.pack(side="bottom", fill="x")
        tk.Frame(bar, bg=COLOR_BORDER, height=1).pack(side="bottom", fill="x")

        inner = tk.Frame(bar, bg=COLOR_SURFACE)
        inner.pack(fill="x", padx=18, pady=(12, 10))

        # 保存路径
        row1 = tk.Frame(inner, bg=COLOR_SURFACE)
        row1.pack(fill="x")
        tk.Label(row1, text="保存到", bg=COLOR_SURFACE, fg=COLOR_MUTED,
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        path_box = tk.Frame(row1, bg=COLOR_SURFACE, highlightbackground=COLOR_BORDER,
                            highlightthickness=1)
        path_box.pack(side="left", fill="x", expand=True, padx=(10, 8))
        self.dir_var = tk.StringVar(value=str(app_root() / "DOWN"))
        tk.Entry(path_box, textvariable=self.dir_var, bd=0, bg=COLOR_SURFACE,
                 fg=COLOR_TEXT, relief="flat", font=("Microsoft YaHei UI", 10),
                 insertbackground=COLOR_ACCENT).pack(fill="x", padx=10, pady=7)
        tk.Button(row1, text="浏览…", command=self._choose_dir, bg=COLOR_TAG_BG,
                  fg=COLOR_TEXT, activebackground="#E6EAF1", relief="flat", bd=0,
                  cursor="hand2", font=("Microsoft YaHei UI", 9), padx=12, pady=6).pack(side="left")
        self.open_dir_var = tk.BooleanVar(value=True)
        tk.Checkbutton(row1, text="完成后打开文件夹", variable=self.open_dir_var,
                       bg=COLOR_SURFACE, fg=COLOR_MUTED, activebackground=COLOR_SURFACE,
                       activeforeground=COLOR_TEXT, selectcolor=COLOR_SURFACE,
                       font=("Microsoft YaHei UI", 9), bd=0,
                       highlightthickness=0).pack(side="left", padx=(12, 0))

        # 操作按钮
        row2 = tk.Frame(inner, bg=COLOR_SURFACE)
        row2.pack(fill="x", pady=(10, 0))
        self.download_btn = tk.Button(row2, text="下载选中", command=self._download_selected,
                                      bg=COLOR_ACCENT, fg="#FFFFFF", activebackground=COLOR_ACCENT_DARK,
                                      activeforeground="#FFFFFF", relief="flat", bd=0,
                                      cursor="hand2", font=("Microsoft YaHei UI", 10, "bold"),
                                      padx=22, pady=7, disabledforeground="#C7D2FE")
        self.download_btn.pack(side="left")
        self.download_all_btn = tk.Button(row2, text="下载筛选结果",
                                          command=self._download_all_filtered,
                                          bg=COLOR_TAG_BG, fg=COLOR_TEXT,
                                          activebackground="#E6EAF1", relief="flat", bd=0,
                                          cursor="hand2", font=("Microsoft YaHei UI", 10),
                                          padx=18, pady=7, disabledforeground=COLOR_FAINT)
        self.download_all_btn.pack(side="left", padx=(8, 0))
        self.cancel_btn = tk.Button(row2, text="取消", command=self._cancel,
                                    bg=COLOR_SURFACE, fg=COLOR_MUTED,
                                    activebackground=COLOR_SURFACE, activeforeground="#DC2626",
                                    relief="flat", bd=0, cursor="hand2",
                                    font=("Microsoft YaHei UI", 10), padx=12, pady=7,
                                    state="disabled", disabledforeground="#D1D5DB")
        self.cancel_btn.pack(side="left", padx=(8, 0))

        tk.Label(row2, text="或粘贴详情页链接 / 资源 ID", bg=COLOR_SURFACE,
                 fg=COLOR_FAINT, font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(20, 8))
        url_box = tk.Frame(row2, bg=COLOR_SURFACE, highlightbackground=COLOR_BORDER,
                           highlightthickness=1)
        url_box.pack(side="left", fill="x", expand=True)
        self.url_var = tk.StringVar()
        tk.Entry(url_box, textvariable=self.url_var, bd=0, bg=COLOR_SURFACE,
                 fg=COLOR_TEXT, relief="flat", font=("Microsoft YaHei UI", 9),
                 insertbackground=COLOR_ACCENT).pack(fill="x", padx=10, pady=6)
        tk.Button(row2, text="解析下载", command=self._download_by_input,
                  bg=COLOR_SURFACE, fg=COLOR_ACCENT, activebackground=COLOR_SURFACE,
                  activeforeground=COLOR_ACCENT_DARK, relief="flat", bd=0,
                  cursor="hand2", font=("Microsoft YaHei UI", 9), padx=10).pack(side="left")

        # 进度与状态
        row3 = tk.Frame(inner, bg=COLOR_SURFACE)
        row3.pack(fill="x", pady=(10, 0))
        self.progress = PillProgress(row3, height=6)
        self.progress.pack(side="left", fill="x", expand=True, pady=(4, 0))
        self.status = tk.Label(row3, text="就绪", bg=COLOR_SURFACE, fg=COLOR_MUTED,
                               font=("Microsoft YaHei UI", 9), width=34, anchor="e")
        self.status.pack(side="left", padx=(12, 0))

    # ------------------------------------------------------------ 目录加载

    def _load_catalog(self):
        self.refresh_btn.configure(state="disabled")
        self.count_label.configure(text="正在加载目录…")

        def worker():
            try:
                tags = load_tag_names()
                books = load_catalog(tags)
                self.events.put(("catalog", books, tags))
            except Exception as exc:  # noqa: BLE001
                self.events.put(("error", f"目录加载失败：{exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_filter(self):
        xd = self.xd_box.get()
        xk = self.xk_box.get()
        keyword = normalize_for_search(self.search_var.get())
        result = [
            b for b in self.books
            if (xd == "全部" or b["xd"] == xd)
            and (xk == "全部" or b["xk"] == xk)
            and (not keyword or keyword in b["search_text"])
        ]
        self._selected.clear()
        self._render_grid(result)
        self.count_label.configure(text=f"共 {len(self.books)} 本，筛选出 {len(result)} 本")

    # ------------------------------------------------------------ 封面网格

    def _on_canvas_configure(self, _event):
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(200, self._do_resize_render)

    def _do_resize_render(self):
        self._resize_job = None
        width = self.canvas.winfo_width()
        if width != self._last_width:
            self._last_width = width
            self._render_grid(self.filtered)

    def _on_mousewheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / 120), "units")
        self._load_visible_thumbs()

    # ------------------------------------------------------------ 列表绘制

    def _col_xs(self, row_w):
        """计算列坐标：右侧固定列贴右，书名占据剩余弹性空间。"""
        cur = row_w - ROW_INSET
        right_cols = {}
        for key, _hdr, width in reversed(FIXED_COLS):
            cur -= width
            right_cols[key] = cur
        title_left = ROW_INSET + COVER_W
        return {
            "title": title_left,
            "title_w": max(80, right_cols["publisher"] - title_left - 18),
            **right_cols,
        }

    def _draw_header(self, row_w):
        xs = self._col_xs(row_w)
        cy = HEADER_H // 2
        font = ("Microsoft YaHei UI", 9)
        self.canvas.create_text(ROW_INSET + THUMB_W // 2, cy, text="封面",
                                font=font, fill=COLOR_FAINT)
        self.canvas.create_text(xs["title"], cy, text="书名 / 教材信息", anchor="w",
                                font=font, fill=COLOR_FAINT)
        for key, hdr, _width in FIXED_COLS:
            self.canvas.create_text(xs[key], cy, text=hdr, anchor="w",
                                    font=font, fill=COLOR_FAINT)
        self.canvas.create_line(0, HEADER_H, row_w, HEADER_H, fill=COLOR_BORDER)

    def _render_grid(self, books):
        self.filtered = books
        self.canvas.delete("all")
        self._grid.clear()
        self._rows = {}
        self._hover_idx = None

        width = max(self.canvas.winfo_width(), 480)
        self._last_width = width

        self._draw_header(width)
        xs = self._col_xs(width)
        for idx, book in enumerate(books):
            y = HEADER_H + idx * ROW_H
            self._draw_row(book, xs, width, y, idx)

        if not books:
            self.canvas.create_text(width // 2, 150, text="没有找到匹配的课本",
                                    font=("Microsoft YaHei UI", 13), fill=COLOR_TEXT)
            self.canvas.create_text(width // 2, 182,
                                    text="试试更换学段 / 学科，或清空搜索关键词",
                                    font=("Microsoft YaHei UI", 9), fill=COLOR_FAINT)

        total_h = HEADER_H + len(books) * ROW_H + 8
        self.canvas.configure(scrollregion=(0, 0, width, total_h))
        self._load_visible_thumbs()

    def _meta_text(self, book):
        parts = [book.get(k) for k in ("xd", "xk", "bb", "nj", "cc", "year_term")]
        return " · ".join(p for p in parts if p)

    def _fit_text(self, text, max_px, font):
        if font.measure(text) <= max_px:
            return text
        cut = text
        while cut and font.measure(cut + "…") > max_px:
            cut = cut[:-1]
        return (cut + "…") if cut else ""

    def _draw_row(self, book, xs, row_w, y, idx):
        bid = book["id"]
        selected = bid in self._selected
        fill = COLOR_ACCENT_SOFT if selected else COLOR_SURFACE
        rect = self.canvas.create_rectangle(
            0, y, row_w, y + ROW_H, fill=fill, outline=fill)
        divider = self.canvas.create_line(
            0, y + ROW_H - 1, row_w, y + ROW_H - 1, fill=COLOR_DIVIDER)

        # 封面
        tx = ROW_INSET
        ty = y + (ROW_H - THUMB_H) // 2
        photo = self._thumb_cache.get(bid)
        if photo is not None:
            ph = None
            img = self.canvas.create_image(tx + THUMB_W // 2, ty + THUMB_H // 2,
                                           image=photo)
        else:
            ph = self.canvas.create_rectangle(
                tx, ty, tx + THUMB_W, ty + THUMB_H,
                fill="#F3F4F6", outline="#E5E7EB")
            img = self.canvas.create_image(tx + THUMB_W // 2, ty + THUMB_H // 2)

        # 书名（最多两行，按像素宽度折行）
        title_text = wrap_text_fit(book["title"], xs["title_w"], self._font_title)
        title = self.canvas.create_text(
            xs["title"], y + 14, text=title_text, anchor="nw", justify="left",
            font=self._font_title, fill=COLOR_TEXT)

        # 教材信息（学段 / 学科 / 版本 / 年级 / 册次 / 年份）
        meta = self._fit_text(self._meta_text(book), xs["title_w"], self._font_meta)
        meta_item = self.canvas.create_text(
            xs["title"], y + ROW_H - 24, text=meta, anchor="nw",
            font=self._font_meta, fill=COLOR_MUTED)

        # 右列：出版社 / 大小
        publisher, size = self._detail_cache.get(bid, (None, None))
        cells = {}
        for key, _hdr, _w in FIXED_COLS:
            val = publisher if key == "publisher" else format_size(size)
            cells[key] = self.canvas.create_text(
                xs[key], y + ROW_H // 2, text=val or "—", anchor="w",
                font=self._font_cell, fill="#4B5563")

        tag = f"card_{idx}"
        items = [rect, divider, img, title, meta_item, *cells.values()]
        if ph:
            items.append(ph)
        for item_id in items:
            self.canvas.addtag_withtag(tag, item_id)

        info = {"rect": rect, "img": img, "ph": ph, "cells": cells,
                "title_item": title, "bar": None, "bid": bid}
        self._grid[bid] = info
        self._rows[idx] = info

    def _index_at(self, event):
        cy = self.canvas.canvasy(event.y)
        if cy < HEADER_H:
            return None
        found = self.canvas.find_closest(self.canvas.canvasx(event.x), cy)
        if not found:
            return None
        idx = None
        for tag in self.canvas.gettags(found[0]):
            if tag.startswith("card_"):
                try:
                    idx = int(tag[5:])
                except ValueError:
                    idx = None
                break
        if idx is None or not (0 <= idx < len(self.filtered)):
            return None
        top = HEADER_H + idx * ROW_H
        if not (top <= cy <= top + ROW_H):
            return None
        return idx

    def _card_at(self, event):
        idx = self._index_at(event)
        return self.filtered[idx] if idx is not None else None

    # ------------------------------------------------------------ 悬停与选中

    def _paint_row(self, idx):
        info = self._rows.get(idx)
        if not info:
            return
        selected = info["bid"] in self._selected
        hovered = idx == getattr(self, "_hover_idx", None)
        if selected:
            fill = COLOR_ACCENT_SOFT
        elif hovered:
            fill = COLOR_HOVER
        else:
            fill = COLOR_SURFACE
        self.canvas.itemconfig(info["rect"], fill=fill, outline=fill)
        if selected:
            if not info.get("bar"):
                top = HEADER_H + idx * ROW_H
                info["bar"] = self.canvas.create_rectangle(
                    0, top, 3, top + ROW_H, fill=COLOR_ACCENT, outline=COLOR_ACCENT)
        elif info.get("bar"):
            self.canvas.delete(info["bar"])
            info["bar"] = None

    def _on_motion(self, event):
        idx = self._index_at(event)
        if idx == getattr(self, "_hover_idx", None):
            return
        prev = getattr(self, "_hover_idx", None)
        self._hover_idx = idx
        if prev is not None:
            self._paint_row(prev)
        if idx is not None:
            self._paint_row(idx)

    def _on_leave(self, _event):
        prev = getattr(self, "_hover_idx", None)
        if prev is None:
            return
        self._hover_idx = None
        self._paint_row(prev)

    def _refresh_selection_style(self):
        for idx in range(len(self.filtered)):
            self._paint_row(idx)

    def _select_all(self):
        self._selected = {b["id"] for b in self.filtered}
        self._refresh_selection_style()

    def _clear_selection(self):
        self._selected.clear()
        self._refresh_selection_style()

    def _on_card_click(self, event):
        book = self._card_at(event)
        if not book:
            return
        ctrl = (event.state & 0x0004) != 0
        if ctrl:
            if book["id"] in self._selected:
                self._selected.discard(book["id"])
            else:
                self._selected.add(book["id"])
        else:
            self._selected = {book["id"]}
        self._refresh_selection_style()
        self._load_detail(book)

    def _on_card_right_click(self, event):
        self._on_card_click(event)

    def _on_card_double(self, event):
        book = self._card_at(event)
        if not book:
            return
        self._selected = {book["id"]}
        self._refresh_selection_style()
        self._load_detail(book)
        self._start_download([book])

    # ------------------------------------------------------------ 封面加载

    def _load_visible_thumbs(self):
        if not self.filtered:
            return
        top = self.canvas.canvasy(0)
        bottom = self.canvas.canvasy(self.canvas.winfo_height())
        first = max(0, int((top - HEADER_H) // ROW_H) - 1)
        last = int((bottom - HEADER_H) // ROW_H) + 1
        for idx in range(first, last + 1):
            if not (0 <= idx < len(self.filtered)):
                continue
            book = self.filtered[idx]
            self._load_thumb(book)
            # 顺带拉取可见行的出版社 / PDF 大小，避免整列都是占位符
            if len(self._detail_loading) < 6:
                self._load_detail(book)

    def _load_thumb(self, book):
        bid = book["id"]
        if bid in self._thumb_cache or bid in self._thumb_loading:
            return
        if not book.get("thumb"):
            self._thumb_cache[bid] = None
            return
        self._thumb_loading.add(bid)
        threading.Thread(target=self._thumb_worker, args=(book,), daemon=True).start()

    def _thumb_worker(self, book):
        try:
            with http_get(book["thumb"]) as resp:
                data = resp.read()
            from PIL import Image  # noqa: PLC0415
            im = Image.open(io.BytesIO(data)).convert("RGB")
            im.thumbnail((THUMB_W, THUMB_H))
            self.events.put(("thumb", book["id"], im))
        except Exception:  # noqa: BLE001
            self.events.put(("thumb", book["id"], None))

    # ------------------------------------------------------------ 详情加载

    def _load_detail(self, book):
        bid = book["id"]
        if bid in self._detail_cache or bid in self._detail_loading:
            return
        self._detail_loading.add(bid)
        threading.Thread(target=self._detail_worker, args=(book,), daemon=True).start()

    def _detail_worker(self, book):
        try:
            detail = fetch_json(DETAIL_URL.format(id=book["id"]))
            publisher = ""
            for p in detail.get("provider_list") or []:
                if p.get("name"):
                    publisher = p["name"]
                    break
            size = 0
            for it in detail.get("ti_items") or []:
                if it.get("ti_format") == "pdf" and it.get("ti_is_source_file"):
                    size = it.get("ti_size") or 0
                    break
            self.events.put(("detail", book["id"], publisher, size))
        except Exception:  # noqa: BLE001
            self.events.put(("detail", book["id"], "", 0))

    # ------------------------------------------------------------ 下载

    def _choose_dir(self):
        path = filedialog.askdirectory(initialdir=self.dir_var.get() or str(Path.home()))
        if path:
            self.dir_var.set(path)

    def _download_by_input(self):
        book_id = parse_book_reference(self.url_var.get())
        if not book_id:
            messagebox.showwarning("提示", "无法识别课本 ID，请粘贴详情页链接或资源地址。")
            return
        book = next((b for b in self.books if b["id"] == book_id), None)
        if not book:
            book = {"id": book_id, "title": "", "thumb": "",
                    "xd": "", "xk": "", "bb": "", "nj": "", "cc": ""}
        self._start_download([book])

    def _download_selected(self):
        selected = [b for b in self.filtered if b["id"] in self._selected]
        if not selected:
            messagebox.showinfo("提示", "请先点击封面选中课本（Ctrl 点击可多选）。")
            return
        self._start_download(selected)

    def _download_all_filtered(self):
        if self.downloading:
            messagebox.showinfo("提示", "当前还有下载任务在进行。")
            return
        if not self.filtered:
            messagebox.showinfo("提示", "当前筛选没有课本，请先选择学科或搜索。")
            return
        n = len(self.filtered)
        if not messagebox.askyesno("确认下载", f"将下载当前筛选的全部 {n} 本课本，是否继续？"):
            return
        self._start_download(list(self.filtered))

    def _start_download(self, books):
        if self.downloading:
            messagebox.showinfo("提示", "当前还有下载任务在进行。")
            return
        directory = Path(self.dir_var.get()).expanduser()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("错误", f"无法创建保存目录：{exc}")
            return

        self.downloading = True
        self.cancel_event.clear()
        self.download_btn.configure(state="disabled")
        self.download_all_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress.set(0)
        self.status.configure(text="准备下载…")

        def worker():
            done_files = []
            failed = []
            reasons = {}
            try:
                total = len(books)
                for index, book in enumerate(books, 1):
                    if self.cancel_event.is_set():
                        break
                    self.events.put(("status", f"[{index}/{total}] 解析 {book['title'] or book['id']} …"))
                    try:
                        title, urls = resolve_pdf_url(book["id"])
                    except Exception as exc:  # noqa: BLE001
                        name = book["title"] or book["id"]
                        failed.append(name)
                        reasons[name] = describe_download_error(exc)
                        self.events.put(("log", f"✗ {name}：{reasons[name]}"))
                        continue

                    filename = sanitize_filename(title) + ".pdf"
                    dest = unique_path(directory, filename)

                    def progress(done, size):
                        self.events.put(("progress", done, size, title))

                    self.events.put(("status", f"[{index}/{total}] 下载 {filename}"))
                    try:
                        download_pdf(urls, str(dest), progress, self.cancel_event)
                        done_files.append(dest)
                        self.events.put(("log", f"✓ 已保存：{dest}"))
                    except Exception as exc:  # noqa: BLE001
                        failed.append(title)
                        reasons[title] = describe_download_error(exc)
                        self.events.put(("log", f"✗ {title}：{reasons[title]}"))
                self.events.put(("finished", done_files, len(books), failed, reasons))
            finally:
                self.downloading = False

        threading.Thread(target=worker, daemon=True).start()

    def _cancel(self):
        self.cancel_event.set()
        self.status.configure(text="正在取消…")

    # ------------------------------------------------------------ 自动更新

    def _check_updates(self):
        cfg = load_update_config()
        repo = (cfg.get("repo") or GITHUB_REPO).strip()
        if not repo:
            return
        threading.Thread(target=self._update_worker, args=(repo,), daemon=True).start()

    def _update_worker(self, repo):
        try:
            tag, exe_url, notes = check_latest_release(repo)
        except Exception:  # noqa: BLE001
            return
        if tag and exe_url and is_newer(tag, VERSION):
            self.events.put(("update", tag, exe_url, notes))

    def _download_update(self, tag, exe_url):
        threading.Thread(target=self._download_update_worker,
                         args=(tag, exe_url), daemon=True).start()

    def _download_update_worker(self, tag, exe_url):
        # 下载到系统临时目录：程序目录可能是只读的（如 Program Files）
        tmp_path = Path(tempfile.gettempdir()) / f"keben_update_{int(time.time())}.exe"
        last_error = None
        for attempt in range(3):
            url = exe_url if attempt == 0 else (
                exe_url + ("&" if "?" in exe_url else "?") + f"r={attempt}")
            try:
                with http_get_raw(url, timeout=300) as resp:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    with open(tmp_path, "wb") as f:
                        while True:
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            self.events.put(("update_progress", done, total))
                if total and done != total:
                    raise RuntimeError(f"下载不完整（{done}/{total} 字节）")
                if tmp_path.stat().st_size < 1048576:
                    raise RuntimeError("下载文件异常（体积过小）")
                self.events.put(("update_done", tag, str(tmp_path)))
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if attempt < 2:
                    self.events.put(("status", f"下载中断，2 秒后重试（{attempt + 2}/3）…"))
                    time.sleep(2)
        self.events.put(("update_failed", str(last_error)))

    def _apply_update(self, tag, tmp_path):
        exe_path = Path(sys.executable).resolve()
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(
                "更新已下载",
                f"新版本 {tag} 已下载到：\n{tmp_path}\n\n当前为源码运行环境，请手动替换。",
            )
            return
        # 程序目录不可写（如装在 Program Files）时需要管理员权限
        if not dir_writable(exe_path.parent):
            if not messagebox.askyesno(
                    "需要管理员权限",
                    f"程序所在目录没有写入权限：\n{exe_path.parent}\n\n是否以管理员身份完成更新？"):
                messagebox.showinfo("已取消", "更新已取消，下次启动会重新提示。")
                return
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", str(tmp_path), f'--apply-update "{exe_path}"', None, 1)
            if rc <= 32:
                messagebox.showerror(
                    "更新失败",
                    "申请管理员权限失败。\n请右键程序选择“以管理员身份运行”后重试，"
                    "或把程序放到有写权限的目录。")
                return
            self.root.destroy()
            return
        # 用“新版程序自己”做更新器：等旧进程退出后覆盖文件，再启动。
        # 不走 cmd 批处理，避免中文路径在批处理里的编码问题。
        subprocess.Popen([str(tmp_path), "--apply-update", str(exe_path)], close_fds=True)
        self.root.destroy()

    def _drain_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "catalog":
                    _, books, tags = event
                    self.books, self.tags = books, tags
                    xds = sorted({b["xd"] for b in books if b["xd"]})
                    xks = sorted({b["xk"] for b in books if b["xk"]})
                    self.xd_box.configure(values=["全部"] + xds)
                    self.xk_box.configure(values=["全部"] + xks)
                    self._apply_filter()
                    self.refresh_btn.configure(state="normal")
                elif kind == "status":
                    self.status.configure(text=event[1][:60])
                elif kind == "progress":
                    _, done, size, title = event
                    if size:
                        percent = min(100, done * 100 / size)
                        self.progress.set(percent)
                        self.status.configure(text=f"{percent:5.1f}%  {done / 1048576:.1f}/{size / 1048576:.1f} MB")
                    else:
                        self.status.configure(text=f"已下载 {done / 1048576:.1f} MB")
                elif kind == "log":
                    print(event[1])
                elif kind == "thumb":
                    _, bid, im = event
                    self._thumb_loading.discard(bid)
                    if im is None:
                        self._thumb_cache[bid] = None
                        continue
                    from PIL import ImageTk  # noqa: PLC0415
                    photo = ImageTk.PhotoImage(im)
                    self._thumb_cache[bid] = photo
                    info = self._grid.get(bid)
                    if info:
                        self.canvas.itemconfig(info["img"], image=photo)
                        if info.get("ph"):
                            self.canvas.delete(info["ph"])
                            info["ph"] = None
                elif kind == "detail":
                    _, bid, publisher, size = event
                    self._detail_loading.discard(bid)
                    self._detail_cache[bid] = (publisher, size)
                    info = self._grid.get(bid)
                    if info and "cells" in info:
                        self.canvas.itemconfig(info["cells"]["publisher"], text=publisher or "—")
                        self.canvas.itemconfig(info["cells"]["size"], text=format_size(size))
                elif kind == "update":
                    _, tag, exe_url, notes = event
                    if messagebox.askyesno(
                        "发现新版本",
                        f"当前版本：{VERSION}\n最新版本：{tag}\n\n"
                        + (notes[:300] + "\n\n" if notes else "")
                        + "是否立即下载更新？",
                    ):
                        self._download_update(tag, exe_url)
                elif kind == "update_progress":
                    _, done, total = event
                    if total:
                        pct = min(100, done * 100 / total)
                        self.progress.set(pct)
                        self.status.configure(
                            text=f"更新下载 {pct:5.1f}%  {done / 1048576:.1f}/{total / 1048576:.1f} MB")
                    else:
                        self.status.configure(text=f"更新下载中 {done / 1048576:.1f} MB")
                elif kind == "update_done":
                    _, tag, tmp_path = event
                    self.progress.set(100)
                    self.status.configure(text="更新已下载完成")
                    self._apply_update(tag, tmp_path)
                elif kind == "update_failed":
                    _, msg = event
                    self.status.configure(text="更新下载失败")
                    messagebox.showerror("更新失败", f"下载更新失败：{msg}")
                elif kind == "finished":
                    _, files, total, failed, reasons = event
                    self.download_btn.configure(state="normal")
                    self.download_all_btn.configure(state="normal")
                    self.cancel_btn.configure(state="disabled")
                    self.progress.set(100 if files else 0)
                    if self.cancel_event.is_set():
                        self.status.configure(text="已取消")
                    else:
                        self.status.configure(text=f"完成 {len(files)}/{total}")
                    if files and self.open_dir_var.get():
                        try:
                            os.startfile(str(Path(self.dir_var.get()).expanduser()))
                        except OSError:
                            pass
                    if failed:
                        lines = []
                        for name in failed[:10]:
                            reason = reasons.get(name, "")
                            lines.append(f"· {name}" + (f"\n    {reason}" if reason else ""))
                        messagebox.showwarning(
                            "下载失败" if not files else "部分失败",
                            f"成功 {len(files)} 个，失败 {len(failed)} 个。\n\n"
                            + "\n".join(lines),
                        )
                    elif files:
                        messagebox.showinfo("完成", f"已成功下载 {len(files)} 个文件。")
                elif kind == "error":
                    self.refresh_btn.configure(state="normal")
                    self.count_label.configure(text="加载失败")
                    messagebox.showerror("错误", event[1])
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)


UPDATE_DONE_MARK = "keben_update_done.json"


def dir_writable(path):
    """检测目录是否可写（用于判断更新是否需要管理员权限）。"""
    probe = Path(path) / f".write_test_{os.getpid()}"
    try:
        probe.write_bytes(b"0")
        probe.unlink()
        return True
    except OSError:
        return False


def replace_self_and_restart(target):
    """以“新版本自己”的身份覆盖旧程序并重启。

    旧进程退出前目标文件被系统锁定，写入会失败，因此按 0.5 秒间隔重试，
    最多等待 60 秒。整个替换由 Python 完成，不经过 cmd 批处理，
    避免中文路径在批处理中被错误解码（旧版本更新失败的根本原因）。
    """
    me = Path(sys.executable).resolve()
    target = Path(target)
    if me == target:
        return
    size = me.stat().st_size
    replaced = False
    for _ in range(120):
        try:
            shutil.copy2(str(me), str(target))
            if target.stat().st_size == size:
                replaced = True
                break
        except OSError:
            pass
        time.sleep(0.5)
    if replaced:
        # 留给新版启动时提示一次“更新完成”
        try:
            (Path(tempfile.gettempdir()) / UPDATE_DONE_MARK).write_text(
                json.dumps({"version": VERSION, "time": time.time()}), encoding="utf-8")
        except OSError:
            pass
    # 替换成功则启动新程序；失败则启动原程序，保证用户仍有可用程序
    subprocess.Popen([str(target if replaced else me)])


def main():
    argv = sys.argv[1:]
    if "--apply-update" in argv:
        i = argv.index("--apply-update")
        target = argv[i + 1] if len(argv) > i + 1 else ""
        if target:
            replace_self_and_restart(target)
            return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
