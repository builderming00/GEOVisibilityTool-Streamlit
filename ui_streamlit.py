# -*- coding: utf-8 -*-
"""GEOVisibilityTool · probe 本地封装 UI

侧边栏 = 唯一配置区（品牌 / 别名 / 问句数 / 日期）+ RUN 按钮，全局共用。
Tab 1 探测（搜索 / 自检）：爬虫只在点侧边栏 RUN 后才抓，daemon 线程后台抓取；
        未接入 API 叫「搜索」，接入后叫「自检」；AI 回答落盘后自动与爬虫结论质检对比。
Tab 2 API 设置：填 Key / Base URL / 模型（仅会话内存，不写文件）。

人工粘贴回答、手工填判断字段属于脚本之外的检测动作，界面里不提供。

启动：
    "D:\\python\\unll 1\\.venv\\Scripts\\python.exe" -m streamlit run "D:\\python\\unll 1\\ui_streamlit.py"
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
import streamlit as st
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "probe.py"
RUN_DIR = ROOT / "selftest_runs"
CRAWL_CACHE = RUN_DIR / "crawler-cache.json"   # 后台爬虫线程的落盘缓存
CRAWL_CONFIG = RUN_DIR / "crawler-config.json"  # 持久配置：开应用时后台线程据此自动抓
_crawl_lock = threading.Lock()

INTENTS = ["品牌识别", "探索发现", "选型推荐", "竞品对比", "口碑评价", "其他"]


# ---------------------------------------------------------------- 工具函数
def q(value: str) -> str:
    """用 JSON 字符串写 YAML，规避中文/换行/引号破坏 YAML。"""
    return json.dumps(value if value is not None else "", ensure_ascii=False)


def run_probe(args: list[str], input_text: str | None = None) -> tuple[int, str, str]:
    cmd = [sys.executable, str(PROBE), *args]
    proc = subprocess.run(
        cmd, input=input_text, text=True, encoding="utf-8",
        capture_output=True, cwd=str(ROOT),
    )
    return proc.returncode, proc.stdout, proc.stderr


def quality_check_lines(qc: dict) -> list[str]:
    return [
        "  quality_check:",
        f"    verdict: {q(qc['verdict'])}",
        f"    ai_conclusion: {q(json.dumps(qc['ai_conclusion'], ensure_ascii=False))}",
        f"    crawler_conclusion: {q(json.dumps(qc['crawler_conclusion'], ensure_ascii=False))}",
        f"    reason: {q(qc['reason'])}",
    ]


def build_block(
    qid: str, intent: str, text: str, answer_chars: int, gist: str, brand: str,
    mentions: int, sentiment: str, rank: int, recommended: str,
    evidence: list[str], other_brands: list[dict], notes: str,
    quality_check: dict | None = None,
) -> str:
    lines = [
        f"- query_id: {qid}",
        f"  intent: {q(intent)}",
        f"  text: {q(text)}",
        "  status: success",
        f"  answer_chars: {answer_chars}",
        "  summary:",
        f"    gist: {q(gist)}",
        "    target_brand:",
        f"      mentions: {mentions}",
        f"      sentiment: {sentiment}",
        f"      rank: {rank if rank > 0 else 'null'}",
        f"      recommended: {recommended}",
    ]
    if evidence:
        lines.append("      evidence:")
        lines.extend(f"        - {q(e)}" for e in evidence)
    else:
        lines.append("      evidence: []")
    if other_brands:
        lines.append("    other_brands:")
        for b in other_brands:
            lines.append(f"      - name: {q(b['name'])}")
            lines.append(f"        mentions: {b['mentions']}")
            lines.append(f"        sentiment: {b['sentiment']}")
            lines.append(f"        rank: {b['rank']}")
            lines.append(f"        recommended: {b['recommended']}")
    else:
        lines.append("    other_brands: []")
    lines.append("  citations: !INJECT!")
    if quality_check:
        lines.extend(quality_check_lines(quality_check))
    lines.append(f"  notes: {q(notes)}")
    return "\n".join(lines) + "\n"


def api_endpoint(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def classify_api_error(exc: Exception) -> tuple[str, str]:
    """把 API 异常归类成 (短标记, 界面文案)。欠费/鉴权单独识别，不冒充结论。"""
    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        if code in (401, 403):
            return "auth", f"API 鉴权失败（HTTP {code}）：Key 无效或已过期。{raw}"
        if code == 402:
            return "billing", f"API 欠费（HTTP 402）：账户余额不足。{raw}"
        if code == 429:
            return "rate", f"API 限流（HTTP 429）：请求过于频繁或额度用尽。{raw}"
        if 400 <= code < 500:
            return "request", f"API 请求错误（HTTP {code}）：{raw}"
        return "server", f"API 服务错误（HTTP {code}）：{raw}"
    if isinstance(exc, urllib.error.URLError):
        return "network", f"网络连接失败：{getattr(exc, 'reason', exc)}"
    if isinstance(exc, TimeoutError):
        return "timeout", "请求超时：请增大超时秒数或稍后重试。"
    return "unknown", f"{type(exc).__name__}: {exc}"


def call_chat_api(base_url: str, api_key: str, model: str, prompt: str, timeout: int) -> tuple[str, dict]:
    """OpenAI-compatible chat completions，仅 stdlib。"""
    endpoint = api_endpoint(base_url)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "stream": False,
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read().decode("utf-8"))
    answer = body["choices"][0]["message"]["content"]
    return answer, body.get("usage", {})


def auto_summary(answer: str, brand_terms: list[str]) -> dict:
    """API 模式的机械摘要：只做字面统计与关键词推断，判断需人工复核。"""
    terms = [t for t in brand_terms if t]
    mentions = sum(answer.count(t) for t in terms)
    flat = re.sub(r"\s+", " ", answer).strip()
    gist = flat[:120]
    negative_hit = any(k in answer for k in ("不推荐", "缺点", "不值得", "较差", "劣势"))
    positive_hit = any(k in answer for k in ("推荐", "值得", "优先", "优势"))
    if mentions and negative_hit:
        sentiment = "negative"
    elif mentions and positive_hit:
        sentiment = "positive"
    elif mentions:
        sentiment = "neutral"
    else:
        sentiment = "null"
    recommended = "true" if mentions and positive_hit and not negative_hit else "null"
    sentences = re.split(r"[。！？\n]", answer)
    evidence = [s.strip() for s in sentences if s.strip() and any(t in s for t in terms)][:5]
    return {
        "mentions": mentions, "gist": gist, "sentiment": sentiment,
        "recommended": recommended, "evidence": evidence,
    }


BING_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}


def crawl_bing(query: str, count: int, timeout: int) -> list[dict]:
    """抓 Bing 公开搜索结果页，返回 [{rank,title,url,snippet,domain}]。"""
    response = requests.get(
        "https://www.bing.com/search", params={"q": query, "count": count},
        headers=BING_HEADERS, timeout=timeout,
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    items: list[dict] = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a")
        if not a:
            continue
        snippet_el = li.select_one(".b_caption p") or li.select_one(".b_snippet") or li.select_one("p")
        url = a.get("href", "").strip()
        items.append({
            "rank": len(items) + 1,
            "title": a.get_text(" ", strip=True),
            "url": url,
            "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
            "domain": urlparse(url).hostname or "",
        })
        if len(items) >= count:
            break
    return items


CRAWLER_NOTES = (
    "Bing 公开搜索结果页机械抓取，非 LLM 回答；"
    "URL/域名来自搜索引擎，只用于网络收录核对，不进网页端 GEO 报告。"
)
API_NOTES = (
    "API 模式（OpenAI-compatible chat completions）：无网页端搜索面板与引用源；"
    "摘要/情感由关键词自动推断，需人工复核。不可与网页端 GEO 结果混用。"
)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def start_background_crawl(brand: str, query: str, count: int, timeout: int, aliases: str = "") -> None:
    """daemon 线程抓一次 Bing，结果写 CRAWL_CACHE；主线程只读缓存，不阻塞。"""
    def worker():
        try:
            items = crawl_bing(query or brand, int(count), int(timeout))
            payload = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "brand": brand, "query": query or brand, "aliases": aliases,
                "items": items, "status": "ok",
            }
        except Exception as exc:
            payload = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "brand": brand, "query": query or brand, "aliases": aliases,
                "items": [], "status": f"error: {type(exc).__name__}: {exc}",
            }
        with _crawl_lock:
            save_json(CRAWL_CACHE, payload)

    threading.Thread(target=worker, daemon=True, name="geo-crawler").start()


def run_crawl_sync(brand: str, query: str, count: int, timeout: int, aliases: str = "") -> dict:
    """点 RUN 用：起后台线程后同步等到缓存写完（最多 timeout+5 秒），返回最新缓存。"""
    before = load_json(CRAWL_CACHE, {})
    old_ts = before.get("ts", "")
    start_background_crawl(brand, query, count, timeout, aliases)
    deadline = time.time() + int(timeout) + 5
    while time.time() < deadline:
        time.sleep(0.3)
        cache = load_json(CRAWL_CACHE, {})
        if cache.get("ts") and cache.get("ts") != old_ts:
            return cache
    return load_json(CRAWL_CACHE, {})


def crawler_summary(cache: dict, brand: str) -> dict:
    """把爬虫缓存压成一份可对比的结论。"""
    items = cache.get("items", [])
    terms = [t for t in [brand] + [a.strip() for a in str(cache.get("aliases", "")).split(",") if a.strip()] if t]
    hits = 0
    for it in items:
        blob = f"{it.get('title', '')} {it.get('snippet', '')} {it.get('url', '')}"
        if any(t in blob for t in terms):
            hits += 1
    domains = sorted({it.get("domain", "") for it in items if it.get("domain")})
    return {
        "brand": brand, "total": len(items), "brand_hits": hits,
        "unique_domains": len(domains), "domains": domains[:10],
        "top_titles": [it.get("title", "") for it in items[:5]],
        "status": cache.get("status", ""), "crawled_at": cache.get("ts", ""),
    }


def quality_check_via_api(ai_conclusion: dict, crawler_conclusion: dict,
                          base_url: str, api_key: str, model: str, timeout: int) -> dict:
    """用已配置的 API 对比两份结论；返回结构化质检结果。"""
    prompt = (
        "你是质检员。下面是对同一品牌的两份结论，请判断它们是否一致（接近）。\n"
        "【AI 回答结论】\n" + json.dumps(ai_conclusion, ensure_ascii=False) + "\n"
        "【搜索引擎收录结论】\n" + json.dumps(crawler_conclusion, ensure_ascii=False) + "\n"
        "判定标准：品牌是否出现、整体评价方向、是否被推荐大体相符即为一致；明显矛盾即为不一致。\n"
        '只输出一行 JSON：{"verdict":"通过质检" 或 "结论不一致，自行甄别","reason":"一句话理由"}。'
        "不要输出任何其他内容。"
    )
    try:
        reply, _ = call_chat_api(base_url, api_key, model, prompt, timeout)
        match = re.search(r"\{[\s\S]*\}", reply)
        parsed = json.loads(match.group(0)) if match else {}
    except Exception as e:
        tag, msg = classify_api_error(e)
        return {
            "verdict": "质检未完成：API 不可用",
            "ai_conclusion": ai_conclusion,
            "crawler_conclusion": crawler_conclusion,
            "reason": f"质检调用失败（{tag}），未做一致性判定：{msg}",
        }
    verdict = parsed.get("verdict", "")
    if verdict not in ("通过质检", "结论不一致，自行甄别"):
        verdict = "结论不一致，自行甄别"
    return {
        "verdict": verdict,
        "ai_conclusion": ai_conclusion,
        "crawler_conclusion": crawler_conclusion,
        "reason": parsed.get("reason", "API 未返回有效判定，按不一致处理"),
    }


# ---------------------------------------------------------------- 页面
st.set_page_config(page_title="GEO Probe", layout="wide")
st.title("GEOVisibilityTool · Probe")

if not PROBE.exists():
    st.error(f"找不到 probe.py：{PROBE}。请把 skills/geo-probe/probe.py 复制到同目录。")
    st.stop()

# 侧边栏：全局配置 + RUN 按钮（不点就不抓）
with st.sidebar:
    st.header("全局配置（只填一次）")
    brand = st.text_input("品牌名", key="brand")
    aliases = st.text_input("品牌别名（逗号分隔）", key="aliases")
    n_queries = st.number_input("问句条数", min_value=1, max_value=30, value=5, key="n_queries")

    # 抓取时间：本轮 RUN 的时间优先（会话状态），没有才读缓存；落盘日期也由此派生
    _last_ts = str(st.session_state.get("last_run_ts", "")).strip()
    _crawl_ts = _last_ts or str(load_json(CRAWL_CACHE, {}).get("ts", "")).strip()
    st.sidebar.write(f"抓取时间：{_crawl_ts or '尚未抓取'}")
    date_tag = _crawl_ts[:10].replace("-", "") if _crawl_ts else datetime.now().strftime("%Y%m%d")

    st.divider()
    st.subheader("运行")
    _run_msg = st.session_state.get("run_message")
    if _run_msg:
        _kind, _text = _run_msg
        if _kind == "error":
            st.sidebar.error(_text)
        elif _kind == "success":
            st.sidebar.success(_text)
        else:
            st.sidebar.warning(_text)
    run_clicked = st.button("▶ RUN", type="primary", use_container_width=True, key="run_crawl")
    st.caption("点 RUN 才抓取搜索结果；不点就不跑。抓完自动显示。")

if run_clicked:
    if not brand.strip():
        st.sidebar.error("请先在侧边栏填品牌名。")
    else:
        save_json(CRAWL_CONFIG, {
            "brand": brand.strip(), "query": brand.strip(), "aliases": aliases.strip(),
            "count": 10, "timeout": 20,
        })
        with st.spinner("正在抓取 Bing 搜索结果…"):
            new_cache = run_crawl_sync(brand.strip(), brand.strip(), 10, 20, aliases.strip())
        _new_ts = str(new_cache.get("ts", "")).strip()
        st.session_state["last_run_ts"] = _new_ts
        if _new_ts:
            date_tag = _new_ts[:10].replace("-", "")  # 落盘文件名用本轮抓取日期
        if str(new_cache.get("status", "")).startswith("error"):
            st.session_state["run_message"] = ("error", new_cache["status"])
        elif new_cache.get("items"):
            st.session_state["run_message"] = ("success", f"抓取完成：{len(new_cache['items'])} 条")
        else:
            st.session_state["run_message"] = ("warning", "本轮没抓到结果，请稍后重试。")
        st.rerun()  # 重绘：让侧边栏抓取时间立刻显示本轮，不必手动刷新


def current_profiles() -> list[dict]:
    """从会话 widget 值重建 AI 配置列表（Key 只在内存）。"""
    out: list[dict] = []
    for i in range(1, int(st.session_state.get("n_ai", 1)) + 1):
        out.append({
            "name": str(st.session_state.get(f"ai_name_{i}", f"AI{i}")).strip() or f"AI{i}",
            "api_key": str(st.session_state.get(f"ai_key_{i}", "")).strip(),
            "base_url": str(st.session_state.get(f"ai_base_{i}", "https://api.deepseek.com")).strip(),
            "model": str(st.session_state.get(f"ai_model_{i}", "deepseek-chat")).strip(),
            "timeout": int(st.session_state.get(f"ai_timeout_{i}", 60)),
        })
    return out


profiles = current_profiles()
configured = [p for p in profiles if p["api_key"]]
active_name = st.session_state.get("active_ai", "")
active = next((p for p in configured if p["name"] == active_name), configured[0] if configured else None)
API_CONNECTED = active is not None

probe_tab, api_tab = st.tabs(["探测（搜索 / 自检）", "API 设置"])

# ---------------------------------------------------------------- Tab 2 API 设置
with api_tab:
    st.header("API 设置（支持多个 AI）")
    st.caption("配置只存在当前会话内存，不写文件、不进 git。可以在这里登记多个 AI，探测页切换使用。")
    st.number_input("要配置的 AI 数量（1–5）", min_value=1, max_value=5, value=1, key="n_ai")

    for i in range(1, int(st.session_state.get("n_ai", 1)) + 1):
        with st.expander(f"AI {i}：{st.session_state.get(f'ai_name_{i}', '') or '未命名'}", expanded=(i == 1)):
            c1, c2 = st.columns([1, 2])
            c1.text_input("名称（用于区分，如 DeepSeek / 豆包 / Kimi）", value=f"AI{i}", key=f"ai_name_{i}")
            c2.text_input("API Key", type="password", key=f"ai_key_{i}",
                          help="只保存在当前 Streamlit 会话内存；不要发到聊天里，也不要提交到 git。")
            c3, c4 = st.columns([3, 1])
            c3.text_input("Base URL", value="https://api.deepseek.com", key=f"ai_base_{i}")
            c4.text_input("模型", value="deepseek-chat", key=f"ai_model_{i}")
            st.number_input("超时（秒）", min_value=10, max_value=180, value=60, key=f"ai_timeout_{i}")

    if configured:
        st.selectbox("探测页使用哪个 AI", [p["name"] for p in configured], key="active_ai")
        st.caption(f"已登记 {len(configured)} 个 AI；当前使用：**{active['name']}**（{active['model']}）")
        if st.button("测试当前 AI 连接"):
            try:
                reply, usage = call_chat_api(
                    active["base_url"], active["api_key"], active["model"],
                    "请只回复 OK 两个字母。", active["timeout"],
                )
                st.success(f"连接成功：{reply[:80]}（usage={usage}）")
            except Exception as e:
                tag, msg = classify_api_error(e)
                st.error(f"连接失败 · {msg}")
    else:
        st.info("至少填一个 AI 的 API Key，探测页才会出现自检模式。")

# ---------------------------------------------------------------- Tab 1 探测
with probe_tab:
    if API_CONNECTED:
        st.success(f"自检模式：当前 AI = **{active['name']}**（{active['model']}）。爬虫结果与 AI 回答同屏，落盘时自动质检。")
    else:
        st.info("搜索模式：只展示后台爬虫的 Bing 收录结果。到「API 设置」填 Key 即升级为自检模式。")

    # 爬虫结果（始终显示）
    cache = load_json(CRAWL_CACHE, {})
    items = cache.get("items", [])
    cb = str(cache.get("brand", brand)).strip() or brand.strip()
    cq = str(cache.get("query", "")).strip() or cb
    aliases_saved = str(cache.get("aliases", aliases)).strip()
    terms = [t for t in [cb] + [a.strip() for a in aliases_saved.split(",") if a.strip()] if t]

    st.header("搜索结果（后台自动抓取）")
    st.caption(f"缓存时间：{cache.get('ts', '尚未抓取')} · 状态：{cache.get('status', '等待后台线程')}")
    if cache.get("status", "").startswith("error"):
        st.error(cache["status"])
    elif not items:
        st.info("还没有搜索结果；填好侧边栏品牌名后点「▶ RUN」开始抓取。")
    else:
        rows = []
        for it in items:
            blob = f"{it['title']} {it['snippet']} {it['url']}"
            hits = sum(blob.count(t) for t in terms if t)
            rows.append({"排名": it["rank"], "标题": it["title"][:60], "域名": it["domain"], "品牌命中": hits})
        st.dataframe(rows, width="stretch", hide_index=True)
        hit_count = sum(1 for r in rows if r["品牌命中"] > 0)
        domain_count = len({it["domain"] for it in items if it["domain"]})
        crawl_result = crawler_summary(cache, cb)
        st.caption(f"共 {len(items)} 条 · 品牌命中 {hit_count} 条 · 独立域名 {domain_count} 个")
        st.json(crawl_result)

        if st.button("确认落盘搜索结果", type="primary", key="crawl_persist"):
            result_path_r = RUN_DIR / f"probe-results-crawler-{date_tag}.yaml"
            log_path_r = RUN_DIR / f"probe-log-crawler-{date_tag}.jsonl"
            rc, out, err = run_probe([
                "init", str(result_path_r), "--brand", cb, "--llm", "Bing-Crawler",
                "--total", str(len(items)), "--probed-at", datetime.now().isoformat(timespec="seconds"),
                "--probed-by", "Streamlit UI（Bing 搜索收录）", "--overwrite",
            ])
            if rc != 0:
                st.error(err.strip() or out.strip())
            else:
                urls = list(dict.fromkeys(it["url"] for it in items if it["url"]))
                tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False)
                tmp.write("\n".join(urls))
                tmp.close()
                ok = 0
                qc = st.session_state.get("last_qc") if API_CONNECTED else None
                for it in items:
                    qid = f"q{it['rank']:03d}"
                    blob = f"{it['title']} {it['snippet']} {it['url']}"
                    hits = sum(blob.count(t) for t in terms if t)
                    gist = f"第 {it['rank']} 条：{it['title']}。{it['snippet'][:80]}".strip()[:120]
                    evidence = [f"{it['title']} — {it['snippet']}"] if hits else []
                    block = build_block(
                        qid=qid, intent="搜索收录", text=cq, answer_chars=len(it["title"]) + len(it["snippet"]),
                        gist=gist, brand=cb, mentions=hits, sentiment="null", rank=it["rank"],
                        recommended="null", evidence=evidence, other_brands=[], notes=CRAWLER_NOTES,
                        quality_check=qc,
                    )
                    rc, out, err = run_probe(["append", str(result_path_r), "--citations-from", tmp.name], input_text=block)
                    if rc != 0:
                        st.error(f"{qid} 落盘失败：{err.strip() or out.strip()}")
                        continue
                    run_probe([
                        "log", str(log_path_r), "--qid", qid, "--intent", "搜索收录", "--llm", "crawler",
                        "--recipe", "crawler", "--panel-opened", "true", "--urls-found", "1", "--domains-unique", "1",
                    ])
                    ok += 1
                Path(tmp.name).unlink(missing_ok=True)
                st.session_state["crawler_result_path"] = str(result_path_r)
                st.success(f"落盘完成：{ok}/{len(items)} 条；质检={qc['verdict'] if qc else '未启用'}")

    # AI 回答与质检（有 Key 才出现）
    if API_CONNECTED:
        st.header(f"AI 回答与质检（{active['name']}）")
        st.warning("API 模式没有网页端搜索面板和引用源，citations 为空；结果单独落盘，不能当网页端 GEO 报告。")
        st.caption(f"品牌与问句数取自侧边栏：{brand or '（未填品牌）'} · {n_queries} 条。")

        ai_slug = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "-", active["name"]).strip("-") or "ai"
        for i in range(1, int(n_queries) + 1):
            c1, c2 = st.columns([3, 1])
            c1.text_area(f"q{i:03d} 问句", key=f"api_text_{i}", height=60)
            c2.selectbox(f"q{i:03d} 意图", INTENTS, key=f"api_intent_{i}")

        if st.button("初始化 API run"):
            if not brand.strip():
                st.error("请先在侧边栏填品牌名。")
            else:
                RUN_DIR.mkdir(parents=True, exist_ok=True)
                api_result_path = RUN_DIR / f"probe-results-api-{ai_slug}-{date_tag}.yaml"
                api_log_path = RUN_DIR / f"probe-log-api-{ai_slug}-{date_tag}.jsonl"
                rc, out, err = run_probe([
                    "init", str(api_result_path), "--brand", brand.strip(), "--llm", active["name"],
                    "--total", str(int(n_queries)), "--probed-at", datetime.now().isoformat(timespec="seconds"),
                    "--probed-by", f"Streamlit UI（{active['name']} · OpenAI-compatible API）", "--overwrite",
                ])
                if rc == 0:
                    st.session_state["api_result_path"] = str(api_result_path)
                    st.session_state["api_log_path"] = str(api_log_path)
                    st.success(f"已创建 {api_result_path.name}")
                else:
                    st.error(err.strip() or out.strip())

        if st.button("拉取全部回答（预览，不落盘）", type="primary"):
            queries = [(st.session_state.get(f"api_text_{i}", "").strip(), st.session_state.get(f"api_intent_{i}", "其他")) for i in range(1, int(n_queries) + 1)]
            if not all(t for t, _ in queries):
                st.error("请先把所有问句填完整。")
            else:
                progress = st.progress(0)
                fetched: list[dict] = []
                for idx, (text, intent) in enumerate(queries, start=1):
                    try:
                        answer, usage = call_chat_api(
                            active["base_url"], active["api_key"], active["model"], text, active["timeout"],
                        )
                        fetched.append({"text": text, "intent": intent, "answer": answer, "usage": usage})
                    except Exception as e:
                        _tag, msg = classify_api_error(e)
                        fetched.append({"text": text, "intent": intent, "answer": "", "error": msg, "error_tag": _tag})
                    progress.progress(idx / len(queries))
                st.session_state["api_fetched"] = fetched
                ok_n = sum(1 for x in fetched if x["answer"])
                if ok_n == 0:
                    # 全失败：绝不用绿色成功提示，明确报出失败原因
                    tags = {x.get("error_tag") for x in fetched if x.get("error_tag")}
                    if tags == {"billing"}:
                        st.error("API 欠费：全部问句拉取失败，账户余额不足，请先充值。")
                    elif tags and tags <= {"auth", "billing", "rate"}:
                        st.error(f"API 不可用（{', '.join(sorted(tags))}）：全部问句拉取失败，请到「API 设置」检查 Key 与账户状态。")
                    else:
                        st.error(f"拉取失败：0 / {len(fetched)} 成功。请检查下方每条错误原因。")
                elif ok_n < len(fetched):
                    st.warning(f"部分成功：{ok_n} / {len(fetched)}；失败 {len(fetched) - ok_n} 条，见下方预览。")
                else:
                    st.success(f"拉取完成：成功 {ok_n} / {len(fetched)}")

        fetched = st.session_state.get("api_fetched", [])
        terms = [brand.strip()] + [a.strip() for a in aliases.split(",") if a.strip()]
        if fetched:
            st.subheader("回答预览（机械摘要，需人工复核）")
            for idx, item in enumerate(fetched, start=1):
                qid = f"q{idx:03d}"
                with st.expander(f"{qid} · {item['intent']}", expanded=(idx == 1)):
                    if item.get("error"):
                        st.error(item["error"])
                    else:
                        edited = st.text_area(f"{qid} API 回答（可编辑后落盘）", key=f"api_answer_edit_{idx}", height=160, value=item["answer"])
                        summary = auto_summary(edited, terms)
                        st.write(f"提及={summary['mentions']} · 情感={summary['sentiment']} · 推荐={summary['recommended']}")

            if st.button("确认并落盘全部", type="primary"):
                result_path = Path(st.session_state["api_result_path"]) if st.session_state.get("api_result_path") else None
                log_path = Path(st.session_state["api_log_path"]) if st.session_state.get("api_log_path") else None
                if not result_path or not result_path.exists():
                    st.error("请先点击「初始化 API run」。")
                else:
                    ok = fail = 0
                    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False)
                    tmp.close()
                    for idx, item in enumerate(fetched, start=1):
                        qid = f"q{idx:03d}"
                        answer = st.session_state.get(f"api_answer_edit_{idx}", item["answer"])
                        if not answer.strip():
                            fail += 1
                            continue
                        summary = auto_summary(answer, terms)
                        block = build_block(
                            qid=qid, intent=item["intent"], text=item["text"], answer_chars=len(answer),
                            gist=summary["gist"], brand=brand.strip(), mentions=summary["mentions"],
                            sentiment=summary["sentiment"], rank=0, recommended=summary["recommended"],
                            evidence=summary["evidence"], other_brands=[], notes=API_NOTES,
                        )
                        rc, out, err = run_probe(["append", str(result_path), "--citations-from", tmp.name], input_text=block)
                        if rc != 0:
                            fail += 1
                            st.error(f"{qid} 落盘失败：{err.strip() or out.strip()}")
                            continue
                        run_probe([
                            "log", str(log_path), "--qid", qid, "--intent", item["intent"],
                            "--llm", active["name"], "--recipe", "api", "--panel-opened", "false",
                            "--urls-found", "0", "--domains-unique", "0",
                        ])
                        ok += 1
                    Path(tmp.name).unlink(missing_ok=True)
                    st.success(f"API 模式落盘完成：成功 {ok} / 失败 {fail}")

                    cache = load_json(CRAWL_CACHE, {})
                    if cache.get("items"):
                        ai_conclusion = {
                            "brand": brand.strip(), "ai": active["name"], "queries": len(fetched),
                            "mentions": sum(auto_summary(
                                st.session_state.get(f"api_answer_edit_{i}", it["answer"]), terms
                            )["mentions"] for i, it in enumerate(fetched, start=1)),
                            "gists": [auto_summary(
                                st.session_state.get(f"api_answer_edit_{i}", it["answer"]), terms
                            )["gist"] for i, it in enumerate(fetched, start=1)],
                            "source": f"API 自动跑（{active['name']}）",
                        }
                        crawl_result = crawler_summary(cache, str(cache.get("brand", brand)).strip() or brand.strip())
                        with st.spinner("自动质检中..."):
                            qc = quality_check_via_api(
                                ai_conclusion, crawl_result, active["base_url"], active["api_key"],
                                active["model"], active["timeout"],
                            )
                        st.session_state["last_qc"] = qc
                    else:
                        st.info("爬虫缓存还没有结果，质检将在爬虫抓完后进行。")

        qc = st.session_state.get("last_qc")
        if qc:
            st.subheader("质检判定")
            if qc["verdict"] == "通过质检":
                st.success(f"通过质检 · {qc['reason']}")
            elif qc["verdict"] == "质检未完成：API 不可用":
                st.error(f"质检未完成：API 不可用 · {qc['reason']}")
            else:
                st.warning(f"结论不一致，自行甄别 · {qc['reason']}")
            st.json(qc)
        elif items:
            st.info("请先在上方拉取并落盘 API 回答，质检会自动进行。")

    # 导出
    st.header("导出结果")
    ex1, ex2 = st.columns(2)
    with ex1:
        p = Path(st.session_state["crawler_result_path"]) if st.session_state.get("crawler_result_path") else None
        if p and p.exists():
            st.download_button("下载搜索结果 YAML", data=p.read_text(encoding="utf-8"),
                               file_name=p.name, mime="text/yaml")
    with ex2:
        p = Path(st.session_state["api_result_path"]) if st.session_state.get("api_result_path") else None
        if p and p.exists():
            st.download_button("下载 API 模式结果 YAML", data=p.read_text(encoding="utf-8"),
                               file_name=p.name, mime="text/yaml")
