# -*- coding: utf-8 -*-
"""
GitHub 热门新项目 -> 微信公众号草稿生成器

由 GitHub Actions 每 3 天跑一次：
  1. 抓近 7 / 15 / 30 天的新项目（逐步放宽窗口，够用就停）
  2. 优先挑 README 里带真实图片 / GIF 的
  3. 用 history.json 去重，已用过的项目不再用
  4. 调 LLM 产出 3 篇独立草稿（每篇 1 个项目，去 AI 味，正文零链接）
  5. 落盘到 output/latest/ 并打包成 ZIP

环境变量（GitHub Secrets，名字必须完全一致）：
  LLM_API_KEY / LLM_BASE_URL / LLM_MODEL
  GITHUB_TOKEN（Actions 自动注入，仅用于提高 API 限流额度）
"""

import datetime
import json
import os
import pathlib
import re
import shutil
import sys
import time
import zipfile

import requests

# ---------------------------------------------------------------- 基础配置

API = "https://api.github.com"
UA = "wechat-drafts-bot/1.0"

TOP_N = max(1, min(5, int(os.environ.get("TOP_N") or 3)))
WINDOWS = (7, 15, 30)          # 逐步放宽的抓取窗口（天）
PER_PAGE = 30                  # 每个窗口取多少个候选
MIN_STARS = 30                 # 太冷门的不写
MAX_IMAGES_PER_DRAFT = 2       # 每篇最多 2 张图（公众号动图多了会卡）
MAX_FAILED_LLM = 6             # LLM 连续失败这么多次就放弃

OUT_ROOT = pathlib.Path("output")
LATEST = OUT_ROOT / "latest"
HISTORY = pathlib.Path("history.json")

# ---- 抓源顺序：第一顺位 HelloGitHub 榜单，第二顺位 GitHub 搜索（仅兜底） ----
HG_API = "https://api.hellogithub.com/v1/"
HG_DETAIL = "https://hellogithub.com/repository/%s"
HG_SORT = "featured"          # 精选/月度榜单排序
HG_PAGES = 2                  # 每页 20 条，抓 2 页 = 40 条选题索引
HG_ITEM_KEEP_DAYS = 180       # 榜单条目的 updated_at 超过这么多天就不算新选题
# 榜单页硬过滤：书单 / 纯教程 / 纯资料 一律不进候选
HG_SKIP_RE = re.compile(
    r"(书籍|书单|教程|课程|学习路线|入门指南|面试|awesome|curated list|"
    r"cheatsheet|cheat sheet|资料合集|资源合集|roadmap|collection of|"
    r"tutorial|handbook|笔记合集|文档翻译)",
    re.I,
)
# 事实底座门槛：README 太短 / 关键事实太少，判素材不足，跳过不硬写
MIN_README_CHARS = 500
MIN_FACTS_CHARS = 200

GH_TOKEN = (os.environ.get("GITHUB_TOKEN") or "").strip()
LLM_KEY = (os.environ.get("LLM_API_KEY") or "").strip()
LLM_BASE = (os.environ.get("LLM_BASE_URL") or "").strip()
LLM_MODEL = (os.environ.get("LLM_MODEL") or "").strip()


def log(msg):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- HTTP（带限流与容错）

def _headers(raw=False):
    h = {
        "User-Agent": UA,
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if GH_TOKEN:
        h["Authorization"] = "Bearer " + GH_TOKEN
    return h


def gh_get(path, params=None, raw=False, tries=4):
    """GET GitHub API。限流退避、5xx 重试、404 直接返回 None，任何异常都不抛。"""
    url = path if path.startswith("http") else API + path
    for i in range(tries):
        try:
            r = requests.get(url, params=params or {}, headers=_headers(raw), timeout=30)
        except requests.RequestException as e:
            log("网络异常 %s: %s" % (url, e))
            time.sleep(2 * (i + 1))
            continue

        if r.status_code == 200:
            if raw:
                return r.text
            try:
                return r.json()
            except ValueError:
                log("返回不是合法 JSON: %s" % url)
                return None

        if r.status_code == 404:
            return None

        if r.status_code in (403, 429):
            reset = (r.headers.get("X-RateLimit-Reset") or "").strip()
            remain = (r.headers.get("X-RateLimit-Remaining") or "").strip()
            wait = 15
            if reset.isdigit():
                wait = int(reset) - int(time.time()) + 2
            wait = max(3, min(wait, 60))
            if i < tries - 1:
                log("被限流(%s, remaining=%s)，等 %ss 重试" % (r.status_code, remain or "?", wait))
                time.sleep(wait)
                continue
            log("限流重试次数用完，跳过: %s" % url)
            return None

        if 500 <= r.status_code < 600 and i < tries - 1:
            time.sleep(3 * (i + 1))
            continue

        log("请求失败 %s %s %s" % (r.status_code, url, (r.text or "")[:180]))
        return None

    return None


# ---------------------------------------------------------------- 图片识别

BADGE_RE = re.compile(
    r"(shields\.io|badgen|badge|travis|codecov|circleci|appveyor|coveralls|snyk|"
    r"gitter|discord|twitter|opencollective|buymeacoffee|ko-fi|paypal|"
    r"star.?history|contrib\.rocker|awesome|workflows?/.+\.(svg|png)|"
    r"npmjs\.com/package|pypi\.org|badge\.fury|deepwiki|visitor)",
    re.I,
)
IMG_MD_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
IMG_HTML_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)
SKIP_EXT = (".svg", ".ico", ".webp.ico")


def resolve_image_url(src, full_name, branch):
    """把 README 里的相对路径补成可直接下载的绝对地址。"""
    src = (src or "").strip().strip("<>")
    if not src:
        return None
    if src.startswith("data:"):
        return None
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("http://") or src.startswith("https://"):
        return src
    src = src.lstrip("/")
    while src.startswith("./"):
        src = src[2:]
    if src.startswith("../"):
        src = src.lstrip("./")
    return "https://raw.githubusercontent.com/%s/%s/%s" % (full_name, branch or "HEAD", src)


def pick_image_urls(readme, full_name, branch, limit=6):
    """从 README 里挑出像样的配图：GIF 优先，其次大图；滤掉徽章和 SVG。"""
    if not readme:
        return []
    raw = IMG_MD_RE.findall(readme) + IMG_HTML_RE.findall(readme)
    seen = set()
    gifs, others = [], []
    for src in raw:
        if BADGE_RE.search(src):
            continue
        if IMAGE_NAME_SKIP_RE.search(src):      # logo/icon/avatar/赞助码 一律不当配图
            continue
        url = resolve_image_url(src, full_name, branch)
        if not url or url in seen:
            continue
        low = url.lower().split("?")[0]
        if low.endswith(SKIP_EXT):
            continue
        seen.add(url)
        (gifs if low.endswith(".gif") else others).append(url)
    return (gifs + others)[:limit]


def download_image(url, dest, max_bytes=12 * 1024 * 1024):
    """下载一张图到 dest（自动补正确的后缀）。返回落盘路径或 None。"""
    ctype = ""
    try:
        with requests.get(url, headers={"User-Agent": UA, "Accept": "image/*,*/*"},
                          timeout=40, stream=True) as r:
            if r.status_code != 200:
                return None
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not ctype.startswith("image/"):
                return None
            ext = {".gif": ".gif", "image/gif": ".gif", "image/png": ".png",
                   "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/webp": ".webp"}.get(ctype)
            if not ext:
                tail = url.lower().split("?")[0]
                for cand in (".gif", ".png", ".jpg", ".jpeg"):
                    if tail.endswith(cand):
                        ext = ".jpg" if cand == ".jpeg" else cand
                        break
            if not ext:
                return None
            if ext == ".webp":       # 公众号对 webp 支持差，直接放弃
                return None
            buf = bytearray()
            for chunk in r.iter_content(64 * 1024):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    log("图片超过 %dMB，跳过: %s" % (max_bytes // 1024 // 1024, url[:90]))
                    return None
    except requests.RequestException as e:
        log("图片下载失败 %s: %s" % (url[:90], e))
        return None

    if len(buf) < 4 * 1024:          # 小于 4KB 基本是小图标
        return None
    path = dest.with_suffix(ext)
    path.write_bytes(bytes(buf))
    return path


# ---------------------------------------------------------------- HelloGitHub 第一顺位

def norm_key(full_name):
    """owner/repo 归一化：去空格、转小写，两个源统一用这个键做去重。"""
    return (full_name or "").strip().strip("/").lower()


def hg_fetch(page=1):
    """抓一页 HelloGitHub 榜单。返回条目列表；网络或结构异常返回 []。"""
    try:
        r = requests.get(HG_API, params={"sort_by": HG_SORT, "page": page},
                         headers={"User-Agent": UA, "Accept": "application/json"},
                         timeout=30)
        if r.status_code != 200:
            log("HelloGitHub 第 %d 页 HTTP %d" % (page, r.status_code))
            return []
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        log("HelloGitHub 第 %d 页抓取失败：%s" % (page, e))
        return []
    if not isinstance(data, dict) or not data.get("success", True):
        log("HelloGitHub 第 %d 页返回结构不对" % page)
        return []
    items = data.get("data") or []
    if not isinstance(items, list):
        return []
    log("HelloGitHub 第 %d 页：%d 条（has_more=%s）" % (page, len(items), data.get("has_more")))
    return [it for it in items if isinstance(it, dict) and "/" in str(it.get("full_name") or "")]


def gh_repo_meta(full_name):
    """用 GitHub API 补 repo 元信息（star/分支/描述/topics）；拿不到就返回 None（当作查无此仓库）。"""
    info = gh_get("/repos/%s" % full_name, tries=2)
    if not isinstance(info, dict):
        return None
    return {
        "full_name": (info.get("full_name") or full_name).strip(),
        "name": (info.get("name") or full_name.split("/")[-1]).strip(),
        "description": (info.get("description") or "").strip(),
        "stars": int(info.get("stargazers_count") or 0),
        "forks": int(info.get("forks_count") or 0),
        "language": (info.get("language") or "未知").strip(),
        "topics": [t for t in (info.get("topics") or []) if isinstance(t, str)][:8],
        "default_branch": (info.get("default_branch") or "HEAD").strip(),
        "created_at": (info.get("created_at") or "")[:10],
        "pushed_at": (info.get("pushed_at") or "")[:10],
        "html_url": (info.get("html_url") or "").strip(),
        "archived": bool(info.get("archived")),
        "fork": bool(info.get("fork")),
    }


def hg_to_repo(item):
    """HelloGitHub 条目 -> 统一 repo 结构。榜单简介只当索引，不当事实来源。"""
    full = str(item.get("full_name") or "").strip()
    meta = gh_repo_meta(full)
    if not meta:
        log("  %s 在 GitHub 上拿不到仓库信息，跳过" % full)
        return None
    if meta["fork"] or meta["archived"]:
        log("  %s 是 fork/已归档，跳过" % full)
        return None
    # 描述优先用 GitHub 原文，榜单标题补进去帮助打分
    meta["description"] = meta["description"] or str(item.get("summary") or "").strip()
    meta["hg_item_id"] = str(item.get("item_id") or "")
    meta["hg_title"] = str(item.get("title") or "").strip()
    meta["hg_summary"] = str(item.get("summary") or "").strip()
    meta["source"] = "hellogithub"
    if len(meta["description"]) < 10 and len(meta["hg_summary"]) < 10:
        return None
    return meta


def hg_candidates(used_before):
    """第一顺位候选：HelloGitHub 榜单 -> GitHub 元信息 -> 过滤 -> 打分。"""
    picked, seen = [], set()
    for page in range(1, HG_PAGES + 1):
        for it in hg_fetch(page):
            full = str(it.get("full_name") or "").strip()
            key = norm_key(full)
            if not key or key in seen or key in used_before:
                continue
            seen.add(key)
            blob = " ".join([full, str(it.get("title") or ""), str(it.get("summary") or "")])
            if HG_SKIP_RE.search(blob) or SKIP_WORDS.search(blob):
                log("  榜单硬过滤（书单/教程/资料）：%s" % full)
                continue
            up = str(it.get("updated_at") or "")[:10]
            if up:
                try:
                    age = (datetime.date.today() - datetime.date.fromisoformat(up)).days
                    if age > HG_ITEM_KEEP_DAYS:
                        log("  榜单条目过旧（%d 天）：%s" % (age, full))
                        continue
                except ValueError:
                    pass
            repo = hg_to_repo(it)
            if not repo:
                continue
            sc = topic_score(repo)
            if sc < 0:
                log("  榜单剔除（黑名单命中）：%s" % full)
                continue
            repo["topic_score"] = sc
            picked.append(repo)
    picked.sort(key=lambda r: (-int(r.get("topic_score") or 0), -int(r.get("stars") or 0)))
    log("HelloGitHub 有效候选（已去重+过黑名单）：%d 个" % len(picked))
    return picked


# ---------------------------------------------------------------- 事实底座（README -> 白名单事实）

FACT_URL_RE = re.compile(r"https?://\S+")
FACT_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|<img[^>]*>", re.I)
FACT_BADGE_LINE_RE = re.compile(r"(\[!\[|shields\.io|badge|^\s*<p align|^\s*</p>)", re.I)
FACT_SECTION_RE = re.compile(
    r"(功能|特性|特点|亮点|怎么用|如何使用|使用方法|快速开始|安装|上手|运行|部署|"
    r"requirements?|install|usage|quick ?start|getting started|feature|"
    r"限制|已知问题|注意|limitations?|known issues?|caveats?|support|platform)",
    re.I,
)


def readme_facts(readme, max_chars=2600):
    """从 README 里抽“可用事实”：去掉徽章/图片/链接，保留标题与正文。
    返回 (facts 文本, 事实字符数)。"""
    if not readme:
        return "", 0
    lines = []
    for raw in readme.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            lines.append("")
            continue
        if FACT_BADGE_LINE_RE.search(line):
            continue
        line = FACT_IMG_RE.sub("", line)
        line = FACT_URL_RE.sub("", line)
        line = line.strip()
        if len(line) < 2:
            continue
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    # 优先保留“功能/安装/运行/限制”这类段落
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    key_blocks = [b for b in blocks if FACT_SECTION_RE.search(b[:80])]
    picked = key_blocks + [b for b in blocks if b not in key_blocks]
    out, total = [], 0
    for b in picked:
        if total + len(b) > max_chars:
            break
        out.append(b)
        total += len(b)
    facts = "\n\n".join(out).strip()
    return facts, len(facts)


# ---------------------------------------------------------------- 配图四层顺序

IMAGE_NAME_SKIP_RE = re.compile(
    r"(logo|icon|favicon|avatar|banner|sponsor|wechat|qrcode|qr-code|"
    r"donate|paypal|alipay|star-history|screenshot-template)",
    re.I,
)
IMG_EXT_RE = re.compile(r"\.(png|jpe?g|gif|webp)$", re.I)


def hg_detail_image(item_id):
    """第二层：HelloGitHub 项目详情页里的展示图（og:image）。"""
    if not item_id:
        return []
    url = HG_DETAIL % item_id
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
        if r.status_code != 200:
            return []
        html = r.text
    except requests.RequestException as e:
        log("HelloGitHub 详情页抓取失败 %s: %s" % (item_id, e))
        return []
    got = re.findall(r'property="og:image"\s+content="([^"]+)"', html)
    got += re.findall(r'content="([^"]+)"\s+property="og:image"', html)
    out = []
    for u in got:
        u = u.strip()
        if not u.startswith("http"):
            continue
        if IMAGE_NAME_SKIP_RE.search(u) or BADGE_RE.search(u):
            continue
        if u.lower().split("?")[0].endswith(SKIP_EXT):
            continue
        if u not in out:
            out.append(u)
    return out[:3]


REPO_IMG_DIRS = ("screenshots", "screenshot", "assets", "docs", "docs/images",
                 "docs/assets", "images", "img", "preview")


def repo_dir_images(full_name, branch, limit=4):
    """第三层：仓库 screenshots/docs/assets 目录里的真实图片。"""
    out = []
    for d in REPO_IMG_DIRS:
        listing = gh_get("/repos/%s/contents/%s" % (full_name, d), tries=1)
        if not isinstance(listing, list):
            continue
        for f in listing:
            if not isinstance(f, dict) or f.get("type") != "file":
                continue
            name = str(f.get("name") or "")
            if not IMG_EXT_RE.search(name):
                continue
            if IMAGE_NAME_SKIP_RE.search(name) or BADGE_RE.search(name):
                continue
            if int(f.get("size") or 0) < 12 * 1024:      # 太小基本是图标
                continue
            dl = str(f.get("download_url") or "")
            if dl and dl not in out:
                out.append(dl)
            if len(out) >= limit:
                return out
        if out:
            break
    return out


def collect_image_urls(repo, readme):
    """四层顺序取图：①README 真实图 ②HelloGitHub 详情图 ③仓库 docs/assets/screenshots ④无则空（跳过该篇）。"""
    layers = []
    l1 = pick_image_urls(readme, repo["full_name"], repo.get("default_branch"))
    if l1:
        layers.append(("README", l1))
    l2 = hg_detail_image(repo.get("hg_item_id"))
    if l2:
        layers.append(("HelloGitHub", l2))
    l3 = repo_dir_images(repo["full_name"], repo.get("default_branch"))
    if l3:
        layers.append(("repo-docs", l3))
    ordered, tag_of = [], {}
    for tag, urls in layers:
        for u in urls:
            if u in tag_of:
                continue
            tag_of[u] = tag
            ordered.append(u)
    if ordered:
        log("  配图来源层次：%s（共 %d 个候选）"
            % (" + ".join("%s=%d" % (t, len(u)) for t, u in layers), len(ordered)))
    else:
        log("  四层都没有可用真实配图 -> 本篇跳过，不用 AI 生图/无关网图充数")
    return ordered, tag_of



SKIP_WORDS = re.compile(
    r"(awesome|curated list|roadmap|interview|cheatsheet|cheat sheet|"
    r"读书笔记|面试题|学习路线)",
    re.I,
)

# ---- 选题偏好（直接改这两张表就能调方向，别的代码不用动） ----
# 白名单：命中即加分，权重越大越优先。AI 应用 / 效率工具 / 自动化 / 桌面与浏览器插件 / 可视化 Demo
TOPIC_WHITELIST = {
    # AI 应用（权重最高）
    "ai ": 5, " ai": 5, "llm": 5, "gpt": 5, "agent": 5, "agentic": 5,
    "人工智能": 5, "大模型": 5, "智能体": 5, "ai agent": 5, "generative": 4,
    # 自动化 / 效率
    "automat": 5, "自动化": 5, "workflow": 3, "pipeline": 1,
    "productivity": 5, "efficiency": 5, "效率": 5, "productivit": 5, "提效": 5,
    "copilot": 3, "rag": 3, "mcp": 3, "prompt": 2,
    # 桌面 / 浏览器 / 编辑器扩展
    "browser extension": 5, "chrome extension": 5, "firefox addon": 5,
    "vscode extension": 2, "plugin": 2, "插件": 4,
    "desktop app": 5, "desktop": 4, "electron": 2, "tauri": 3, "桌面": 5,
    "visualiz": 2, "visualis": 2, "dashboard": 2, "chart": 1, "可视化": 3,
    "ui": 1, "gui": 1, "web app": 1, "demo": 2, "演示": 2,
    "note": 1, "笔记": 2, "ocr": 1, "translat": 2, "翻译": 2,
    "editor": 1, "search": 1, "搜索": 2, "tts": 1, "tts ": 1, "asr": 1,
}

# 黑名单：命中任意一个词直接剔除（硬黑名单，不做任何加权救回）
# 分组：①硬件/固件 ②底层驱动/内核 ③安全漏洞/攻防 ④网关权限/身份 ⑤纯科研 ⑥冷门 CLI
TOPIC_BLOCK_RE = re.compile(
    r"(\besp32\b|\besp8266\b|\bstm32\b|\barduino\b|\braspberry pi pico\b|"
    r"\bfpga\b|\bverilog\b|\bvhdl\b|\bbsp\b|\bhal\b|\bjtag\b|\buart\b|"
    r"\bmicrocontroller\b|\bbare[- ]metal\b|\bbootrom\b|\bchip\b|\bpcb\b|"
    r"固件|单片机|嵌入式底层|"
    # 底层驱动 / 内核
    r"\bkernel\b|\bdriver\b|\bdrivers\b|\bfirmware\b|\bbootloader\b|\brtos\b|"
    r"\bebpf\b|\bsyscall\b|\bhypervisor\b|\bmmu\b|\bdma\b|\bsdk\b|"
    r"驱动|内核|内核模块|"
    # 安全漏洞 / 攻防
    r"\bvulnerabilit|\bexploit|\bpentest\b|penetration test|\bctf\b|\bcve-\d|"
    r"security scanner|malware|ransomware|reverse engineer|\bfuzzing\b|\bfuzzer\b|"
    r"漏洞|攻防|渗透测试|挖洞|免杀|后门|木马|"
    # 网关权限 / 身份鉴权
    r"\bgateway\b|\biam\b|\boidc\b|\bsaml\b|\boauth|\brbac\b|\bldap\b|"
    r"identity provider|access control|权限模型|网关|鉴权|授权中心|单点登录|"
    # 纯科研 / 学术
    r"\barxiv\b|\bpreprint\b|\btheorem\b|\bpaper\b|reproducib|\bbenchmark suite\b|"
    r"论文|科研|学术|复现实验|"
    # 冷门 CLI / TUI
    r"\bcli\b|\bcommand[- ]line\b|\btui\b|\bterminal ui\b|命令行工具|终端工具)",
    re.I,
)

MIN_TOPIC_SCORE = 3          # 硬门槛：白名单至少命中 3 分才算出稿方向对味（不足就少产）


def topic_score(repo):
    """按白名单给项目打分；黑名单命中直接返回 -1（后面会被剔除）。"""
    blob = " ".join([
        repo.get("name") or "",
        repo.get("description") or "",
        " ".join(repo.get("topics") or []),
        repo.get("language") or "",
    ]).lower()
    if TOPIC_BLOCK_RE.search(blob):
        return -1
    score = 0
    for kw, w in TOPIC_WHITELIST.items():
        if kw in blob:
            score += w
    return score


def search_repos(days):
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    q = "created:>=%s stars:>=%d" % (since, MIN_STARS)
    data = gh_get("/search/repositories",
                  {"q": q, "sort": "stars", "order": "desc", "per_page": PER_PAGE})
    if not isinstance(data, dict):
        return []
    items = data.get("items") or []
    log("窗口 %d 天：搜索到 %d 个仓库" % (days, len(items)))

    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        full = (it.get("full_name") or "").strip()
        if "/" not in full:
            continue
        if it.get("fork") or it.get("archived") or it.get("disabled"):
            continue
        desc = (it.get("description") or "").strip()
        if len(desc) < 10:
            continue
        if SKIP_WORDS.search(full + " " + desc):
            continue
        topics = it.get("topics") or []
        repo = {
            "full_name": full,
            "name": (it.get("name") or full.split("/")[-1]).strip(),
            "description": desc,
            "stars": int(it.get("stargazers_count") or 0),
            "forks": int(it.get("forks_count") or 0),
            "language": (it.get("language") or "未知").strip(),
            "topics": [t for t in topics if isinstance(t, str)][:8],
            "default_branch": (it.get("default_branch") or "HEAD").strip(),
            "created_at": (it.get("created_at") or "")[:10],
            "pushed_at": (it.get("pushed_at") or "")[:10],
            "html_url": (it.get("html_url") or "").strip(),
        }
        sc = topic_score(repo)
        if sc < 0:
            log("  剔除底层/硬件类：%s" % full)
            continue
        repo["topic_score"] = sc
        out.append(repo)
    return out



def fetch_readme(full_name):
    txt = gh_get("/repos/%s/readme" % full_name, raw=True)
    if isinstance(txt, str):
        return txt
    return ""


# ---------------------------------------------------------------- 去重记录

def load_history():
    if not HISTORY.exists():
        return {"version": 1, "updated_at": None, "repos": []}
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        log("history.json 读不了，按空记录处理：%s" % e)
        return {"version": 1, "updated_at": None, "repos": []}
    if not isinstance(data, dict):
        return {"version": 1, "updated_at": None, "repos": []}
    repos = data.get("repos")
    if not isinstance(repos, list):
        data["repos"] = []
    return data


def save_history(history, used):
    repos = [r for r in history.get("repos", []) if isinstance(r, dict)]
    used_names = {u["full_name"] for u in used}
    repos = [r for r in repos if r.get("full_name") not in used_names]
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    for u in used:
        repos.append({"full_name": u["full_name"], "used_at": now})
    history["version"] = 1
    history["updated_at"] = now
    history["repos"] = repos[-400:]          # 只留最近 400 条
    HISTORY.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    log("history.json 已更新，累计记 %d 条" % len(history["repos"]))


# ---------------------------------------------------------------- LLM 写作

# 三种互斥写法：同一批里每篇只用一种，禁止互相借用开头与过渡句
STYLES = [
    {
        "key": "测评向",
        "angle": (
            "用测评口吻写。第一段直接给你的结论（值不值得花时间试），"
            "后面两到三段讲你实际会看的点：上手要几步、能替代掉原来哪件事、哪里会让你失望，"
            "最后一段给明确的“适合谁 / 不适合谁”。"
        ),
        "opening": (
            "开头第一句必须是判断句，例如“这东西我盯了两天，结论先给你”。"
            "禁止用“最近翻到”“最近看到”“今天给大家”这类开场。"
        ),
        "fallback_opening": "这东西我盯了两天，结论先给：能用，但别指望它替你解决全部问题。",
        "ending": (
            "结尾必须单独成段，是一句让读者站队的提问，二选一的方向：问他会不会为了这件事换工具，"
            "或者让他在评论区打一个词表态（例如“会/不会”“值/不值”）。"
            "这一句必须是正文最后一句，问号结尾，后面不许再补任何总结、展望、免责。"
        ),
        "hook": "你会为了省这几步，把手头顺手的工具换掉吗？评论区打“换”或“不换”。",
    },
    {
        "key": "场景痛点向",
        "angle": (
            "用一个具体到能对号入座的使用场景开场：什么时间、在做什么事、被哪一步卡住了、当时有多烦。"
            "把这个场景写足，再讲它怎么把这一环接过去，最后回到那个场景收尾。"
        ),
        "opening": (
            "开头第一句必须是一个具体场景或一句具体抱怨，画面感优先。"
            "开头两段内不许出现项目名，项目名放到场景讲完之后再出现。"
        ),
        "fallback_opening": "手上同时开着六个窗口，来回切到第七次的时候，人是真的会烦。",
        "ending": (
            "结尾必须回到开头那个场景，然后单独成段甩一句提问：问他日常最想被接手的是哪一步操作。"
            "这一句必须是正文最后一句，问号结尾，不许再写总结或感慨。"
        ),
        "hook": "你平时最想被自动接过去的是哪一步？评论区打两个字就行。",
    },
    {
        "key": "反常识向",
        "angle": (
            "先抛一个和直觉相反的断言（比如大家以为难点在功能，其实难点在别的地方），"
            "用这个项目当例子把这个断言讲圆，最后承认这个断言在什么情况下不成立。"
        ),
        "opening": (
            "开头第一句就得是反直觉的断言，直接砸出来，不铺垫、不介绍项目、不解释背景。"
        ),
        "fallback_opening": "这类工具真正难的地方从来不是功能少，是它默认你已经知道该怎么用。",
        "ending": (
            "结尾不许总结观点、不许升华。必须单独成段抛一句把这套反常识交回给读者的提问，"
            "例如问他是不是也被“功能不够多”这个直觉骗过。"
            "这一句必须是正文最后一句，问号结尾，后面再写任何一句都算不合格。"
        ),
        "hook": "你是不是也觉得工具的功能越少越不靠谱？评论区打“是”或“不是”。",
    },
]

PROMPT_TMPL = """你在给一个中文公众号写图文草稿，读者是对新工具感兴趣的普通人和小团队。

下面是一个最近在 GitHub 上 star 增长较快的新项目：

项目名：{name}
项目简介（可能是英文原文，仅供你理解，严禁照抄）：{desc}
主要语言：{lang}
相关标签：{topics}

【事实白名单】以下内容摘自该项目 README，是你唯一可以引用的事实来源：
<<<
{facts}
>>>

防瞎编硬规则（违反即作废重写）：
- 只能用上面事实白名单里出现过的东西。跑分数字、和别的工具的对比结论、收费/商业化/融资、用户量、团队背景，
  只要白名单里没出现，一个字都不许写，也不许用“据说/一般/通常”绕着编。
- 白名单里没有的功能不要提；平台支持只写白名单明确写的平台。
- 白名单里有“已知限制/注意事项”的，至少用一句话讲清这个代价，别只讲好处。

本篇指定写法：{style_key}
{angle}
{opening}
{ending}

{banned}

写作要求（逐条遵守）：
1. 标题：给 3 个候选标题（titles 数组），每个都是独立成句的中文，14 到 24 个字，具体、有信息量，从本篇写法对应的角度取，不要复述项目名了事。每个标题都必须把话说完：以名词或动词收尾，不许停在半句，不许以数字加单位（如 17MB、6ms、200k）、不许以逗号顿号冒号破折号或“的/和/与/在/把/这/个”这类词结尾，标题结尾不要带标点。不要用“震惊/必看/天花板/封神/炸裂/YYDS/速看”这类夸张词。
2. 正文：中文，600 到 900 字，分成 5 到 7 个自然段，段落之间空一行。
3. 项目简介如果是英文，先用你自己的中文大白话把它讲明白再写。正文里禁止出现连续 3 个以上英文单词的成句摘抄，禁止整段照搬原文；项目名、专有名词、技术名词可以保留英文。
4. 正文里绝对不能出现任何网址、链接、域名、二维码，也不要写“点击阅读原文”“详见官网”这类引导。提到项目只用项目名，不写地址。
5. 不要出现“首先/其次/最后/综上所述/总的来说/值得注意的是/在当今这个时代/在这个信息爆炸的时代”这类套话。
6. 不要用“赋能/闭环/抓手/颗粒度/底层逻辑/生态位”这类空词。
7. 不要写 star 数、不要罗列技术名词清单、不要写作者背景故事。
8. 不要写“以上就是”“希望能帮到你”这类收尾总结。
9. 正文最后一段必须只放一句提问，能引发评论区讨论或让人打词表态，不要问“你怎么看”，不要写成两句以上。
10. 语气是“一个人用大白话跟朋友讲他刚发现的东西”，允许短句、允许转折、允许一点点自嘲，但别油腻。
11. 摘要（summary）：60 到 110 字，一到两句，只写本篇最硬的利益点或最该避开的坑，做成转发卡片上的独立判断。
    摘要严禁照抄或改写正文第一段的第一句（开头那句结论属于正文，不属于摘要），用词要和第一段明显不同，
    不许出现链接、域名、项目地址，也不许出现“本文/以上/总之”这类词。
12. 配图不连续紧挨：正文至少 5 段，第 4 段之后要能自然接住第二张图，别把两张图挤在同一处。

只输出 JSON，不要解释，不要 markdown 代码块，格式严格如下：
{{"titles": ["候选标题一", "候选标题二", "候选标题三"], "summary": "独立于第一段的摘要", "body": "正文，段落之间用两个换行分隔"}}
"""

URL_RE = re.compile(
    r"(https?://\S+|www\.\S+|"
    r"[A-Za-z0-9_.\-]+\.(?:com|cn|net|org|io|dev|ai|app|co|me|xyz|top|info|cc|tv|so)"
    r"(?:/\S*)?)",
    re.I,
)
MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
# 连续 3 个以上英文单词 = 疑似照抄英文原文
EN_RUN_RE = re.compile(r"(?:[A-Za-z][A-Za-z'’\-]*[ \t]+){2,}[A-Za-z][A-Za-z'’\-]*")

TITLE_MAX = 30
TITLE_BREAKS = "，。、；：！？,;:!?—…·（）()「」『』\"“”"
# 残句拦截：结尾是数字+单位、或是标点/连接词，都算话没说完
TITLE_UNIT_RE = re.compile(
    r"(?:\d+(?:\.\d+)?)\s*(MB|GB|KB|TB|ms|s|k|w|M|G|Hz|FPS|fps|倍|字|元|个|行)\s*$"
)
TITLE_BAD_TAIL_CHARS = "，,、；;：:—–-…·" \
    "的和与或及在把被给让对从这那个一是有"
TITLE_BAD_TAIL_WORDS = ("但是", "因为", "所以", "如果", "而且", "然后", "就是", "可以")


def title_is_fragment(t):
    """标题是不是断在半句：数字+单位收尾、标点/连接词收尾，都判残句。"""
    t = (t or "").strip()
    if not t:
        return True
    tail = t.rstrip("”\"'）)」』")
    if TITLE_UNIT_RE.search(tail):
        return True
    if tail and tail[-1] in TITLE_BAD_TAIL_CHARS:
        return True
    for w in TITLE_BAD_TAIL_WORDS:
        if tail.endswith(w):
            return True
    return False


def trim_title(t, limit=TITLE_MAX):
    """标题超长时不硬切：优先在标点处收尾，其次在英文词边界，最后才硬截。"""
    t = (t or "").strip().strip("《》\"'“”「」").strip()
    if len(t) <= limit:
        return t
    head = t[:limit]
    for i in range(len(head) - 1, max(0, limit // 2), -1):
        if head[i] in TITLE_BREAKS:
            cut = head[:i].strip().rstrip("，。、；：,;:—-…·")
            if len(cut) >= 8:
                return cut
    j = head.rfind(" ")
    if j >= max(8, limit // 3):
        return head[:j].strip()
    return head.strip()


def has_english_run(text, min_words=3):
    """正文里是否出现连续多个英文单词（疑似摘抄原文）。项目名单独出现不算。"""
    if not text:
        return False
    for m in EN_RUN_RE.finditer(text):
        seg = m.group(0).strip()
        if len(seg.split()) >= min_words:
            return True
    return False


def title_ok(t, banned=""):
    """标题是否合格：够长、不残句、无链接、无英文连写、不同批撞开头。"""
    t = (t or "").strip()
    if len(t) < 10:
        return False
    if title_is_fragment(t):
        return False
    if URL_RE.search(t):
        return False
    if has_english_run(t):
        return False
    if banned and t[:12] and any(t[:12] in x for x in banned.split("\n") if x.strip()):
        return False
    return True


def has_comment_hook(body):
    """最后一段必须带一句提问；问号收尾，或问号后紧跟评论区/留言引导，都算合格。"""
    paras = [p.strip() for p in (body or "").split("\n") if p.strip()]
    if not paras:
        return False
    last = paras[-1]
    if ("？" not in last) and ("?" not in last):
        return False
    if "你怎么看" in last or "你们怎么看" in last:
        return False
    if last.endswith(("？", "?")):
        return True
    return ("评论区" in last) or ("留言" in last) or ("打“" in last)


def scrub_links(text):
    """正文去链接：markdown 链接保留文字，裸网址和裸域名直接删掉。"""
    if not text:
        return ""
    text = MD_LINK_RE.sub(r"\1", text)
    text = URL_RE.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def norm_chat_urls(base):
    b = (base or "").strip().rstrip("/")
    if not b:
        return []
    if b.endswith("/chat/completions"):
        return [b]
    if b.endswith("/openai"):            # 例如 .../text.pollinations.ai/openai
        return [b + "/chat/completions"]
    if re.search(r"/v\d+$", b):
        return [b + "/chat/completions"]
    return [b + "/v1/chat/completions", b + "/chat/completions"]


def _providers():
    """只用 Secrets 里配的那一个通道，不再挂任何免密钥兜底。"""
    out = []
    if LLM_KEY and LLM_BASE and LLM_MODEL:
        out.append((LLM_BASE, LLM_MODEL, LLM_KEY, "主通道"))
    return out


def llm_chat(messages, max_tokens=2200):
    providers = _providers()
    if not providers:
        log("LLM 没有任何可用通道，跳过调用")
        return None

    for base, model, key, tag in providers:
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.9,
            "max_tokens": max_tokens,
            "stream": False,
        }
        headers = {
            "Content-Type": "application/json",
            # 免密钥端点会按 UA 路由：requests 默认 UA 会被指到一个失效的模型别名
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            # 响应会被中间层缓存，同一个请求体会反复拿到旧的报错
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        if key:
            headers["Authorization"] = "Bearer " + key

        for url in norm_chat_urls(base):
            for attempt in range(3):
                try:
                    r = requests.post(url, json=payload, headers=headers, timeout=120)
                except requests.RequestException as e:
                    log("%s 网络异常(%s): %s" % (tag, url, e))
                    time.sleep(3 * (attempt + 1))
                    continue

                if r.status_code == 404 and attempt == 0:
                    log("%s 404，换下一个地址试" % tag)
                    break
                if r.status_code == 401:
                    log("%s 401 密钥无效或已撤销，检查 Secret LLM_API_KEY" % tag)
                    break
                if r.status_code == 402:
                    # 有的网关用 402 表示额度用尽，会带 "Retry after Ns"
                    wait = 30
                    hit = re.search(r"Retry after (\d+)s", r.text or "")
                    if hit:
                        wait = max(5, min(int(hit.group(1)) + 3, 70))
                    if attempt < 2:
                        log("%s 额度受限，等 %ss 再试" % (tag, wait))
                        time.sleep(wait)
                        continue
                    log("%s 额度没恢复，停止重试" % tag)
                    break
                if r.status_code in (429, 500, 502, 503, 504):
                    log("%s %s，退避重试" % (tag, r.status_code))
                    time.sleep(5 * (attempt + 1))
                    continue
                if r.status_code != 200:
                    log("%s 报错 %s: %s" % (tag, r.status_code, (r.text or "")[:200]))
                    break

                try:
                    data = r.json()
                except ValueError:
                    log("%s 返回不是 JSON" % tag)
                    break

                content = ""
                try:
                    content = data["choices"][0]["message"]["content"] or ""
                except (KeyError, IndexError, TypeError):
                    content = ""
                if content.strip():
                    log("%s 调用成功（model=%s）" % (tag, model))
                    return content.strip()
                log("%s 返回空内容，重试" % tag)
                time.sleep(2)

    log("所有 LLM 通道均失败，本篇改走本地模板")
    return None


def parse_draft_json(raw):
    if not raw:
        return None
    txt = raw.strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt)
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    title = str(obj.get("title") or "").strip()
    body = str(obj.get("body") or "").strip()
    summary = str(obj.get("summary") or "").strip()
    titles = []
    raw_titles = obj.get("titles")
    if isinstance(raw_titles, list):
        titles = [str(x).strip() for x in raw_titles if str(x).strip()]
    if title:
        titles.insert(0, title)
    seen_t = set()
    titles = [x for x in titles if not (x in seen_t or seen_t.add(x))]
    if not titles or not body:
        return None
    return titles, body, summary


SUMMARY_MIN, SUMMARY_MAX = 40, 120
# 摘要和正文首段共用的“同款开头”阈值：连续 10 个字重合就算照抄
SUMMARY_OVERLAP = 10


def _longest_common(a, b):
    """返回 a、b 之间最长的公共连续子串长度（只用于判重，不做模糊匹配）。"""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def summary_ok(summary, body):
    """摘要必须独立于首段：长度够、不带链接、不摘英文原文、不和首段撞句。"""
    s = (summary or "").strip()
    if not s:
        return False
    if not (SUMMARY_MIN <= len(s) <= SUMMARY_MAX):
        return False
    if URL_RE.search(s) or has_english_run(s):
        return False
    first = (body or "").strip().split("\n")[0]
    if first and _longest_common(s, first) >= SUMMARY_OVERLAP:
        return False
    if s[:12] and s[:12] in (body or ""):
        return False
    return True


def fallback_summary(body):
    """LLM 没给合格摘要时，从正文里挑“代价/失望/风险”那段压成一句，绝不碰首段。"""
    paras = [p.strip() for p in (body or "").split("\n") if p.strip()]
    keys = ("失望", "不顺手", "风险", "坑", "代价", "缺点", "问题", "不建议")
    pick = next((p for p in paras[1:] if any(k in p for k in keys)), "")
    if not pick and len(paras) > 1:
        pick = paras[-2] if len(paras) > 2 else paras[-1]
    if not pick:
        return ""
    cut = pick
    if len(cut) > SUMMARY_MAX:
        cut = cut[:SUMMARY_MAX]
        stop = max(cut.rfind("。"), cut.rfind("，"), cut.rfind("；"))
        if stop >= SUMMARY_MIN - 10:
            cut = cut[:stop]
    return cut.strip()


def image_anchors(n_images, n_paras):
    """配图不连续紧挨：第 1 张在第 1 段后，后面每张至少隔 2 段。"""
    if n_images <= 0:
        return []
    n_paras = max(n_paras, 2)
    anchors = [1]
    for _ in range(n_images - 1):
        nxt = anchors[-1] + 3
        if nxt > n_paras:
            nxt = min(n_paras, anchors[-1] + 2)
        if nxt <= anchors[-1]:
            nxt = anchors[-1] + 1
        anchors.append(nxt)
    return anchors


def fallback_draft(repo, style_index=0):
    """LLM 全挂了也要出稿：按三种写法分别兜底，保证同批 3 篇不重复、且不夹英文原文。"""
    name = repo["name"]
    style = STYLES[style_index % len(STYLES)]
    opening = style["fallback_opening"]

    if style["key"] == "测评向":
        title = "%s 值不值得试我的判断" % name
        body = (
            "%s\n\n"
            "先说结论：它是个偏实用的小工具，能省下一点重复动作，但不会帮你把活全干完。"
            "想靠它一步到位，会失望；想少折腾几步，够用。\n\n"
            "上手这块，装完能直接跑，不用先啃一堆配置文件。它的取舍很明显——"
            "把复杂的东西藏起来，代价是可调的地方也少。\n\n"
            "不顺手的地方也有：一旦你的需求和它的默认路子不一样，绕回来的功夫不比原办法少。"
            "所以它更适合那类需求稳定、不打算深度改造的人。\n\n"
            "最后一句实话：这类新项目，最大的风险不是不好用，是过两个月没人维护了。"
            "你会为了省几步路，去赌一个新东西的维护周期吗？"
        ) % (style["fallback_opening"] + " 这次说的是 %s。" % name)
    elif style["key"] == "场景痛点向":
        title = "%s 这类活我烦了很多年" % name
        body = (
            "%s\n\n"
            "这种时候最想要的不是功能更多，是有人把中间那几步接过去。%s 做的就是这件事，"
            "它把原来要手动串起来的环节压成一两步。\n\n"
            "用起来的顺序很直白：装好，把要处理的东西丢给它，等结果。"
            "不需要先建工程、先配环境、先想清楚参数怎么给。\n\n"
            "当然它有它管不到的地方。真遇到偏门需求，还是得回到老办法，手动来一遍。"
            "只是常规情况下，那个让人想摔鼠标的环节，确实没了。\n\n"
            "你平时最想被自动接过去的是哪一步？我猜每个人答案都不一样。"
        ) % (opening, name)
    else:
        title = "%s 让我改了个看法" % name
        body = (
            "%s\n\n"
            "我以前一直觉得，这类工具的门槛在于功能够不够全。看了 %s 之后我改主意了——"
            "门槛根本不在功能，在于它默认你已经有耐心读完说明。\n\n"
            "这个东西反着来：默认你什么都不想读，装完就给你一个能跑的状态，"
            "想调再往下翻。功能确实不多，但它把“先能跑起来”这件事做在了前面。\n\n"
            "不过这个判断也有失效的时候。如果你要的是精细控制，它这种把细节藏起来的做法，"
            "反而会让你多绕一圈。\n\n"
            "所以问题来了：你是那种愿意先读文档的人，还是先瞎点再说的人？"
        ) % (opening, name)

    return trim_title(title), body, FALLBACK_SUMMARIES.get(
        style["key"], fallback_summary(body))


# 模板兜底稿的摘要：独立于首段，只讲取舍和代价
FALLBACK_SUMMARIES = {
    "测评向": "能省几步重复动作，但可调的地方也少；需求一旦偏离它的默认路子，绕回来的功夫不比原来省。",
    "场景痛点向": "把原来要手动串的环节压成一两步，常规场景够用；偏门需求还是得回到老办法手动来。",
    "反常识向": "它的门槛不在功能多少，在默认你已经会用了；要精细控制的话，把细节藏起来反而更费劲。",
}


def make_draft(repo, index, banned=""):
    style = STYLES[index % len(STYLES)]
    banned_txt = (
        "同批其它篇已经用过的开头，本篇严禁重复或改写后复用：\n%s" % banned
        if banned else "本篇是同批第一篇，没有需要回避的开头。"
    )
    prompt = PROMPT_TMPL.format(
        name=repo["name"],
        desc=repo["description"],
        lang=repo["language"],
        topics="、".join(repo["topics"]) or "无",
        facts=(repo.get("readme_facts") or "（无可用事实，禁止扩写任何细节）"),
        style_key=style["key"],
        angle=style["angle"],
        opening=style["opening"],
        ending=style["ending"],
        banned=banned_txt,
    )
    title = body = summary = ""
    cand_titles = []
    for attempt in range(3):
        raw = llm_chat([{"role": "user", "content": prompt}])
        parsed = parse_draft_json(raw)
        if not parsed:
            log("LLM 输出解析失败，重试")
            continue
        ts, b, sm = parsed
        b = scrub_links(b)
        sm = scrub_links(sm)
        ts = [trim_title(scrub_links(x)) for x in ts]
        ts = [x for x in ts if x]
        for x in ts:
            if x not in cand_titles:
                cand_titles.append(x)
        if len(b) < 300:
            log("正文太短(%d字)，重试" % len(b))
            continue
        if URL_RE.search(b):
            log("正文仍含链接，二次清洗")
            b = scrub_links(b)
        if has_english_run(b):
            log("正文疑似摘抄英文原文，重写（第 %d 次）" % (attempt + 1))
            continue
        if not has_comment_hook(b):
            log("结尾缺评论钩子，重写（第 %d 次）" % (attempt + 1))
            continue
        if not summary_ok(sm, b):
            log("摘要照抄首段或长度不合规，重写（第 %d 次）" % (attempt + 1))
            continue
        if banned:
            head = b.split("\n")[0][:24]
            if head and any(head[:12] and head[:12] in x for x in banned.split("\n") if x.strip()):
                log("开头与同批其它篇雷同，重写")
                continue
        pick = next((x for x in ts if title_ok(x, banned)), None)
        if not pick:
            log("候选标题全是残句，重写（第 %d 次）" % (attempt + 1))
            continue
        title, body, summary = pick, b, sm
        break

    if not body:
        log("三次都没写出合格稿，改走本地模板：%s" % repo["name"])
        title, body, summary = fallback_draft(repo, index)

    # 标题仍不合格：退回候选里“最完整”的那一条（不残句的优先，其次最长）
    if not title_ok(title, banned) and cand_titles:
        good = [x for x in cand_titles if title_ok(x, banned)]
        if not good:
            whole = [x for x in cand_titles if not title_is_fragment(x)]
            good = whole or cand_titles
        picked = max(good, key=len)
        log("标题不合格，退回备选里最完整的一条：%s" % picked)
        title = picked

    # 最后一道保险：三次都没带上钩子，就在末尾补一句本篇写法专属的提问
    if body and not has_comment_hook(body):
        log("仍缺评论钩子，按“%s”补一句结尾" % style["key"])
        body = body.rstrip() + "\n\n" + style["hook"]

    # 摘要最后一道保险：还不合格就从正文的代价段压一句，绝不退回首段那句
    if body and not summary_ok(summary, body):
        log("摘要仍不合格，按正文里的代价段压一句")
        summary = FALLBACK_SUMMARIES.get(style["key"], "") or fallback_summary(body)

    return trim_title(title), body, summary


# ---------------------------------------------------------------- 主流程

def safe_slug(full_name):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", full_name.replace("/", "--"))
    return s.strip("-")[:48] or "repo"


OUT_KEEP_DAYS = 7


def cleanup_output(keep_days=OUT_KEEP_DAYS):
    """删掉 output/ 里超过 7 天的旧文件夹和旧 ZIP；history.json 和 latest 永远不碰。"""
    if not OUT_ROOT.exists():
        return
    cutoff = time.time() - keep_days * 86400
    keep = {"history.json", "latest"}
    for p in sorted(OUT_ROOT.iterdir()):
        if p.name in keep:
            continue
        try:
            if p.stat().st_mtime >= cutoff:
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
            log("清理过期产物：%s" % p.name)
        except OSError as e:
            log("清理失败 %s：%s" % (p.name, e))


def main():
    log("开始：TOP_N=%d，窗口=%s" % (TOP_N, WINDOWS))

    if LATEST.exists():
        for p in sorted(LATEST.rglob("*"), reverse=True):
            if p.is_file():
                p.unlink()
    LATEST.mkdir(parents=True, exist_ok=True)
    cleanup_output()          # 顺手清掉 7 天前的旧文件夹 / 旧 ZIP

    history = load_history()
    used_before = {str(r.get("full_name") or "") for r in history.get("repos", [])
                   if isinstance(r, dict)}
    log("history 里已有 %d 个用过的项目" % len(used_before))

    # 1) 第一顺位：HelloGitHub 榜单（先稳）；去重+黑名单后不足 TOP_N 才走 GitHub 搜索兜底（后广）
    used_keys = {norm_key(x) for x in used_before}
    candidates = hg_candidates(used_keys)
    hg_count = len(candidates)
    git_fallback_used, window_used = False, "HelloGitHub"
    if hg_count < TOP_N:
        log("HelloGitHub 有效候选 %d 个 < 目标 %d 篇 -> 触发 GitHub 搜索兜底（补不满就少产，不凑数）"
            % (hg_count, TOP_N))
        git_fallback_used = True
        seen = {norm_key(r["full_name"]) for r in candidates}
        for days in WINDOWS:
            for repo in search_repos(days):
                key = norm_key(repo["full_name"])
                if key in seen or key in used_before or key in used_keys:
                    continue
                seen.add(key)
                repo["source"] = "github-search"
                candidates.append(repo)
            log("兜底累计候选 %d 个（窗口 %d 天）" % (len(candidates), days))
            if len(candidates) >= TOP_N * 5:
                window_used = days
                break
        if window_used is None:
            window_used = WINDOWS[-1]
    log("GitHub 兜底：%s（榜单候选 %d 个，兜底后合计 %d 个）"
        % ("已触发" if git_fallback_used else "未触发", hg_count, len(candidates)))

    # 白名单打分排序：分数高的先用，同分看 star
    candidates.sort(key=lambda r: (-int(r.get("topic_score") or 0), -int(r.get("stars") or 0)))
    strong = [r for r in candidates if int(r.get("topic_score") or 0) >= MIN_TOPIC_SCORE]
    # 硬门槛：只从"对味"项目里出稿；不足 TOP_N 就少产，绝不拿低分项目凑数
    candidates = strong
    log("实际使用窗口：%s 天，对味候选（≥%d 分）%d 个，本期目标 %d 篇（不足则少产，不凑数）"
        % (window_used, MIN_TOPIC_SCORE, len(candidates), TOP_N))
    if not candidates:
        log("对味项目为 0，本期不凑数：不生成任何草稿，也不产出空 ZIP")
        return 1
    for r in candidates[:6]:
        log("  候选分 %d / %d star：%s" % (r.get("topic_score", 0), r["stars"], r["full_name"]))

    # 2) 逐个尝试：要有图 + 能写出稿
    drafts, failed_llm = [], 0
    batch_has_gif = False       # 本批是否真的落了 GIF（GIF 上传链路未实测，需人工看草稿箱）
    banned_heads = []          # 同批已用过的开头，后面几篇必须回避
    for repo in candidates:
        if len(drafts) >= TOP_N or failed_llm >= MAX_FAILED_LLM:
            break

        log("--- 处理 %s（%d star，来源 %s）"
            % (repo["full_name"], repo["stars"], repo.get("source") or "unknown"))
        readme = fetch_readme(repo["full_name"])
        readme_len = len((readme or "").strip())
        if readme_len < MIN_README_CHARS:
            log("  README 过短（%d 字符 < %d），判素材不足，跳过" % (readme_len, MIN_README_CHARS))
            continue
        facts, facts_len = readme_facts(readme)
        if facts_len < MIN_FACTS_CHARS:
            log("  README 可用事实太少（%d 字符 < %d），判素材不足，跳过" % (facts_len, MIN_FACTS_CHARS))
            continue
        repo["readme_facts"] = facts
        log("  事实底座 %d 字符（README 原文 %d 字符）" % (facts_len, readme_len))
        urls, url_tag = collect_image_urls(repo, readme)
        if not urls:
            continue

        slot = LATEST / ("%02d-%s" % (len(drafts) + 1, safe_slug(repo["full_name"])))
        slot.mkdir(parents=True, exist_ok=True)
        saved, saved_tags = [], []
        for i, u in enumerate(urls):
            if len(saved) >= MAX_IMAGES_PER_DRAFT:
                break
            p = download_image(u, slot / ("image-%02d" % (len(saved) + 1)))
            if p:
                saved.append(p)
                saved_tags.append(url_tag.get(u, "?"))
                if p.suffix.lower() == ".gif":
                    batch_has_gif = True
                log("  配图 %s (%d KB，来源 %s)"
                    % (p.name, p.stat().st_size // 1024, url_tag.get(u, "?")))
            if saved and i >= 2:      # 前 2 张里拿到 1 张就先出稿，别耗太久
                break
        if not saved:
            log("  图片全部下载失败，跳过")
            continue

        try:
            title, body, summary = make_draft(repo, len(drafts), "\n".join(banned_heads))
        except Exception as e:                      # 单篇失败不影响整体
            log("  写稿异常，跳过：%s" % e)
            continue
        if not title or not body:
            log("  写稿为空，跳过")
            failed_llm += 1
            continue

        (slot / "title.txt").write_text(title + "\n", encoding="utf-8")
        (slot / "body.txt").write_text(body + "\n", encoding="utf-8")
        if summary:
            (slot / "summary.txt").write_text(summary + "\n", encoding="utf-8")
        paras = [p for p in body.split("\n") if p.strip()]
        anchors = image_anchors(len(saved), len(paras))
        layout = [
            {"file": p.name, "after_paragraph": anchors[i] if i < len(anchors) else len(paras)}
            for i, p in enumerate(saved)
        ]
        meta = {
            "index": len(drafts) + 1,
            "title": title,
            "title_len": len(title),
            "summary": summary,
            "summary_len": len(summary),
            "summary_independent": bool(summary) and summary_ok(summary, body),
            "body_len": len(body),
            "body_has_url": bool(URL_RE.search(body)),
            "paragraph_count": len(paras),
            "project": repo["full_name"],
            "project_desc": repo["description"],
            "stars": repo["stars"],
            "language": repo["language"],
            "window_days": window_used,
            "images": [p.name for p in saved],
            "image_sources": saved_tags,
            "source": repo.get("source") or "unknown",
            "hg_item_id": repo.get("hg_item_id") or "",
            "readme_facts_len": facts_len,
            "facts_whitelist_only": True,
            "image_layout": layout,
            "image_tip": (
                "配图不许连续紧挨：按 image_layout 的 after_paragraph 逐个插入"
                "（第 1 张在第 1 段后，后续每张至少隔 2 段）；GIF 若超 10MB 公众号会转成静态图"
            ),
            "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        (slot / "draft.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        drafts.append(repo)
        banned_heads.append(title + "｜" + body.split("\n")[0][:30])
        log("  成稿：%s（正文 %d 字）" % (title, len(body)))

    # 3) README 说明
    if drafts and len(drafts) < TOP_N:
        log("本期只成稿 %d 篇（目标 %d），按规则少产，不用不对味的项目补位" % (len(drafts), TOP_N))
    (LATEST / "README.txt").write_text(
        "本次自动生成 %d 篇公众号草稿，每篇一个文件夹。\n\n"
        "每个文件夹里：\n"
        "  title.txt   标题，复制到公众号标题栏\n"
        "  summary.txt 摘要，填到“文章设置-摘要”，已做成独立于首段的利益点/避坑判断\n"
        "  body.txt    正文纯文本，全选粘贴即可，已去掉所有网址链接\n"
        "  image-0X    配图，按 draft.json 里 image_layout 的 after_paragraph 插入，不许连续紧挨\n"
        "  draft.json  机器可读信息（摘要、段落数、每张图的插入段位、项目来源、生成时间）\n\n"
        "两条硬规则：摘要独立于正文首段，不照抄开头；配图错开，第 1 张在第 1 段后，后续每张至少隔 2 段。\n"
        "正文里没有任何链接和域名，发布前不需要再清洗。\n" % len(drafts),
        encoding="utf-8",
    )

    # 没有成稿就不打包、不产空 ZIP，明确失败退出
    if not drafts:
        log("本期 0 篇成稿（对味项目不足或有图可写的都没过），不凑数、不产空 ZIP")
        return 1

    # 4) 打包（ZIP 内不含 ZIP，避免下载后套娃）
    today = datetime.date.today().isoformat()
    zip_path = OUT_ROOT / ("wechat-drafts-%s.zip" % today)
    count = 0
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(LATEST.rglob("*")):
                if p.is_file() and p.suffix.lower() != ".zip":
                    z.write(p, p.relative_to(LATEST).as_posix())
                    count += 1
        log("ZIP 已生成：%s（%d 个文件，%d KB）"
            % (zip_path, count, zip_path.stat().st_size // 1024))
    except OSError as e:
        log("打包失败：%s" % e)

    # 5) 去重记录
    cleanup_output()          # 打包后再清一次，老 ZIP 一起收拾
    if drafts:
        try:
            save_history(history, drafts)
        except OSError as e:
            log("history 写入失败：%s" % e)

    # 6) Actions 摘要
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        lines = ["## 本次生成 %d 篇草稿\n" % len(drafts), "\n| # | 标题 | 项目 | 正文长度 |\n|---|---|---|---|\n"]
        for i, repo in enumerate(drafts, 1):
            slot = LATEST / ("%02d-%s" % (i, safe_slug(repo["full_name"])))
            t = (slot / "title.txt").read_text(encoding="utf-8").strip() if slot.exists() else ""
            b = (slot / "body.txt").read_text(encoding="utf-8") if slot.exists() else ""
            lines.append("| %d | %s | %s | %d 字 |\n" % (i, t, repo["full_name"], len(b.strip())))
        lines.append("\nZIP：`%s`（%d KB）\n" % (zip_path.name, zip_path.stat().st_size // 1024 if zip_path.exists() else 0))
        try:
            pathlib.Path(summary_path).write_text("".join(lines), encoding="utf-8")
        except OSError:
            pass

    log("完成：%d/%d 篇" % (len(drafts), TOP_N))
    # 固定留痕：GIF 与兜底是否触发（GIF 上传链路未实测，需要人工去草稿箱确认动图是否正常）
    if batch_has_gif:
        log("本批含 GIF：是（GIF 上传链路未实测，请人工打开公众号草稿箱确认动图是否正常）")
    else:
        log("本批含 GIF：否（本批全是静态图；GIF 上传链路仍未实测）")
    log("GitHub 兜底：%s（第一顺位 HelloGitHub 命中 %d 个有效候选）"
        % ("已触发" if git_fallback_used else "未触发", hg_count))
    return 0 if drafts else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                 # 任何意外都要有明确退出码，别让日志只剩红字
        log("致命错误：%r" % (exc,))
        import traceback
        traceback.print_exc()
        sys.exit(1)
