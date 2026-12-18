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


# ---------------------------------------------------------------- 候选项目

SKIP_WORDS = re.compile(
    r"(awesome|curated list|roadmap|interview|cheatsheet|cheat sheet|"
    r"读书笔记|面试题|学习路线)",
    re.I,
)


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
        out.append({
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
        })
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

ANGLES = [
    "从“这玩意儿到底解决了谁的什么麻烦”切入：先讲一个具体到能对号入座的使用场景，再说它为什么值得看",
    "从“同类东西为什么都不顺手”切入：用对比的方式讲清楚它做对了哪一两件事",
    "从“普通人能不能自己上手”切入：重点讲门槛、依赖、容易踩的坑",
    "从“一个很小的设计决定了体验”切入：抓一个细节放大讲，再带出整体",
]

PROMPT_TMPL = """你在给一个中文公众号写图文草稿，读者是对新工具感兴趣的普通人和小团队。

下面是一个最近在 GitHub 上 star 增长较快的新项目：

项目名：{name}
一句话简介：{desc}
主要语言：{lang}
相关标签：{topics}

写作要求（逐条遵守）：
1. 标题：中文，14 到 24 个字，具体、有信息量。不要用“震惊/必看/天花板/封神/炸裂/YYDS/速看”这类夸张词，标题结尾不要带标点。
2. 正文：中文，700 到 1000 字，分成 5 到 7 个自然段，段落之间空一行。
3. 正文里绝对不能出现任何网址、链接、域名、二维码，也不要写“点击阅读原文”“详见官网”这类引导。提到项目只用项目名，不写地址。
4. 不要出现“首先/其次/最后/综上所述/总的来说/值得注意的是/在当今这个时代/在这个信息爆炸的时代”这类套话。
5. 不要用“赋能/闭环/抓手/颗粒度/底层逻辑/生态位”这类空词。
6. 不要写 star 数、不要写英文长句、不要罗列技术名词清单。
7. 不要写“以上就是”“希望能帮到你”这类收尾总结。
8. 最后一段必须是一个有立场、能引发评论区讨论的具体问题，不要问“你怎么看”。
9. 语气是“一个人用大白话跟朋友讲他刚发现的东西”，允许短句、允许转折、允许一点点自嘲，但别油腻。
10. 切入角度：{angle}

只输出 JSON，不要解释，不要 markdown 代码块，格式严格如下：
{{"title": "标题", "body": "正文，段落之间用两个换行分隔"}}
"""

URL_RE = re.compile(
    r"(https?://\S+|www\.\S+|"
    r"[A-Za-z0-9_.\-]+\.(?:com|cn|net|org|io|dev|ai|app|co|me|xyz|top|info|cc|tv|so)"
    r"(?:/\S*)?)",
    re.I,
)
MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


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
    if re.search(r"/v\d+$", b):
        return [b + "/chat/completions"]
    return [b + "/v1/chat/completions", b + "/chat/completions"]


def llm_chat(messages, max_tokens=2200):
    if not (LLM_KEY and LLM_BASE and LLM_MODEL):
        log("LLM 三件套不全，跳过调用")
        return None
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": 0.9,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {"Authorization": "Bearer " + LLM_KEY, "Content-Type": "application/json"}

    for url in norm_chat_urls(LLM_BASE):
        for attempt in range(3):
            try:
                r = requests.post(url, json=payload, headers=headers, timeout=120)
            except requests.RequestException as e:
                log("LLM 网络异常(%s): %s" % (url, e))
                time.sleep(3 * (attempt + 1))
                continue

            if r.status_code == 404 and attempt == 0:
                log("LLM 404，换下一个地址试")
                break
            if r.status_code in (429, 500, 502, 503, 504):
                log("LLM %s，退避重试" % r.status_code)
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code != 200:
                log("LLM 报错 %s: %s" % (r.status_code, (r.text or "")[:300]))
                break

            try:
                data = r.json()
            except ValueError:
                log("LLM 返回不是 JSON")
                break

            content = ""
            try:
                content = data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError):
                content = ""
            if content.strip():
                return content.strip()
            log("LLM 返回空内容，重试")
            time.sleep(2)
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
    if not title or not body:
        return None
    return title, body


def fallback_draft(repo):
    """LLM 挂了也要出稿：用模板兜底，保证流水线不空转。"""
    name = repo["name"]
    title = "%s 这个新项目，解决了同类东西最烦的那一步" % name
    body = (
        "最近翻到一个新项目，叫 %s。\n\n"
        "%s\n\n"
        "同类的东西我也用过几个，最大的毛病通常不是功能少，而是上手这一步太折腾。"
        "它把这一层包掉了，装完能直接用，不用先研究半天配置。\n\n"
        "当然也别指望它什么都能干。它更适合当一个顺手的工具，而不是万能的方案。"
        "如果你的场景刚好对得上，会比较省事；如果对不上，就还是老办法更靠谱。\n\n"
        "你现在遇到这类需求，是习惯自己拼一套，还是直接找个现成的用？"
    ) % (name, repo["description"])
    return title, body


def make_draft(repo, index):
    prompt = PROMPT_TMPL.format(
        name=repo["name"],
        desc=repo["description"],
        lang=repo["language"],
        topics="、".join(repo["topics"]) or "无",
        angle=ANGLES[index % len(ANGLES)],
    )
    title = body = ""
    for _ in range(2):
        raw = llm_chat([{"role": "user", "content": prompt}])
        parsed = parse_draft_json(raw)
        if not parsed:
            log("LLM 输出解析失败，重试一次")
            continue
        t, b = parsed
        b = scrub_links(b)
        t = scrub_links(t)
        if len(b) < 300:
            log("正文太短(%d字)，重试" % len(b))
            continue
        if URL_RE.search(b) or URL_RE.search(t):
            log("正文still含链接，二次清洗")
            b, t = scrub_links(b), scrub_links(t)
        title, body = t, b
        break

    if not body:
        log("改用模板兜底：%s" % repo["name"])
        title, body = fallback_draft(repo)

    title = title.strip().strip("《》\"'“”").strip()
    if len(title) > 30:
        title = title[:30]
    return title, body


# ---------------------------------------------------------------- 主流程

def safe_slug(full_name):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", full_name.replace("/", "--"))
    return s.strip("-")[:48] or "repo"


def main():
    log("开始：TOP_N=%d，窗口=%s" % (TOP_N, WINDOWS))

    if LATEST.exists():
        for p in sorted(LATEST.rglob("*"), reverse=True):
            if p.is_file():
                p.unlink()
    LATEST.mkdir(parents=True, exist_ok=True)

    history = load_history()
    used_before = {str(r.get("full_name") or "") for r in history.get("repos", [])
                   if isinstance(r, dict)}
    log("history 里已有 %d 个用过的项目" % len(used_before))

    # 1) 逐级放宽窗口收集候选
    candidates, seen, window_used = [], set(), None
    for days in WINDOWS:
        for repo in search_repos(days):
            key = repo["full_name"]
            if key in seen or key in used_before:
                continue
            seen.add(key)
            candidates.append(repo)
        log("累计候选 %d 个（窗口 %d 天）" % (len(candidates), days))
        if len(candidates) >= TOP_N * 5:
            window_used = days
            break
    if window_used is None:
        window_used = WINDOWS[-1]
    log("实际使用窗口：%s 天，候选池 %d 个" % (window_used, len(candidates)))

    # 2) 逐个尝试：要有图 + 能写出稿
    drafts, failed_llm = [], 0
    for repo in candidates:
        if len(drafts) >= TOP_N or failed_llm >= MAX_FAILED_LLM:
            break

        log("--- 处理 %s（%d star）" % (repo["full_name"], repo["stars"]))
        readme = fetch_readme(repo["full_name"])
        urls = pick_image_urls(readme, repo["full_name"], repo["default_branch"])
        if not urls:
            log("  README 没有可用配图，跳过")
            continue

        slot = LATEST / ("%02d-%s" % (len(drafts) + 1, safe_slug(repo["full_name"])))
        slot.mkdir(parents=True, exist_ok=True)
        saved = []
        for i, u in enumerate(urls):
            if len(saved) >= MAX_IMAGES_PER_DRAFT:
                break
            p = download_image(u, slot / ("image-%02d" % (len(saved) + 1)))
            if p:
                saved.append(p)
                log("  配图 %s (%d KB)" % (p.name, p.stat().st_size // 1024))
            if saved and i >= 2:      # 前 2 张里拿到 1 张就先出稿，别耗太久
                break
        if not saved:
            log("  图片全部下载失败，跳过")
            continue

        try:
            title, body = make_draft(repo, len(drafts))
        except Exception as e:                      # 单篇失败不影响整体
            log("  写稿异常，跳过：%s" % e)
            continue
        if not title or not body:
            log("  写稿为空，跳过")
            failed_llm += 1
            continue

        (slot / "title.txt").write_text(title + "\n", encoding="utf-8")
        (slot / "body.txt").write_text(body + "\n", encoding="utf-8")
        meta = {
            "index": len(drafts) + 1,
            "title": title,
            "title_len": len(title),
            "body_len": len(body),
            "body_has_url": bool(URL_RE.search(body)),
            "project": repo["full_name"],
            "project_desc": repo["description"],
            "stars": repo["stars"],
            "language": repo["language"],
            "window_days": window_used,
            "images": [p.name for p in saved],
            "image_tip": "按顺序插在正文第 1 段之后，GIF 若超 10MB 公众号会转成静态图",
            "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        (slot / "draft.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        drafts.append(repo)
        log("  成稿：%s（正文 %d 字）" % (title, len(body)))

    # 3) README 说明
    (LATEST / "README.txt").write_text(
        "本次自动生成 %d 篇公众号草稿，每篇一个文件夹。\n\n"
        "每个文件夹里：\n"
        "  title.txt   标题，复制到公众号标题栏\n"
        "  body.txt    正文纯文本，全选粘贴即可，已去掉所有网址链接\n"
        "  image-0X    配图，按序号顺序插在正文中间\n"
        "  draft.json  机器可读信息（项目来源、字数、生成时间）\n\n"
        "注意：正文里没有任何链接和域名，发布前不需要再清洗。\n" % len(drafts),
        encoding="utf-8",
    )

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
    return 0 if drafts else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                 # 任何意外都要有明确退出码，别让日志只剩红字
        log("致命错误：%r" % (exc,))
        import traceback
        traceback.print_exc()
        sys.exit(1)
