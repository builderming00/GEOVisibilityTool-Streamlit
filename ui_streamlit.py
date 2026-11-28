# -*- coding: utf-8 -*-
"""GEOVisibilityTool · probe 本地封装 UI

侧边栏 = 唯一配置区（品牌 / 别名 / 问句数 / 日期），全局共用，爬虫自动读取。
Tab 1 手动粘贴（网页端 GEO）：粘贴 LLM 网页回答，probe.py 落盘。
Tab 2 API 设置：专门填 API Key / Base URL / 模型（仅会话内存，不写文件）。
Tab 3 API 自动跑：调 chat completions，结果单独落盘。
Tab 4 搜索 / 爬虫自检（Bing）：后台 daemon 线程自动抓；未接入 API 叫「搜索」，
        接入后叫「爬虫自检」并启用 AI 质检对比，写 quality_check 字段。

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
SENTIMENTS = ["null", "positive", "neutral", "negative"]
RECOMMENDATIONS = ["null", "true", "false"]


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


def extract_urls(answer: str, pasted_sources: str) -> list[str]:
    urls: list[str] = []
    _, out, _ = run_probe(["extract-citations"], input_text=answer)
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("- "):
            u = line[2:].strip()
            if u:
                urls.append(u)
    for line in pasted_sources.splitlines():
        u = line.strip()
        if u:
            urls.append(u)
    seen: set[str] = set()
    unique: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique.append(u)
    return unique


def unique_domains(urls: list[str]) -> list[str]:
    domains: list[str] = []
    for u in urls:
        host = urlparse(u).hostname or ""
        if host and host not in domains:
            domains.append(host)
    return domains


def parse_other_brands(raw: str) -> list[dict]:
    rows: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        name = parts[0] if parts else ""
        if not name:
            continue
        mentions = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        sentiment = parts[2] if len(parts) > 2 and parts[2] not in ("", "-") else "null"
        rank = parts[3] if len(parts) > 3 and parts[3].isdigit() else "null"
        recommended = parts[4] if len(parts) > 4 and parts[4] in ("true", "false") else "null"
        rows.append({
            "name": name, "mentions": mentions, "sentiment": sentiment,
            "rank": rank, "recommended": recommended,
        })
    return rows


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


def recipe_for(llm: str) -> str:
    return {
        "DeepSeek": "deepseek", "豆包": "doubao", "Kimi": "kimi", "千问": "qwen",
    }.get(llm, "fallback")


def api_endpoint(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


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
    except Exception:
        parsed = {}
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
st.caption("侧边栏统一配置；爬虫在后台线程自动运行；API 设置单独一个 Tab。")

if not PROBE.exists():
    st.error(f"找不到 probe.py：{PROBE}。请把 skills/geo-probe/probe.py 复制到同目录。")
    st.stop()

# ---------------------------------------------------------------- 侧边栏：唯一配置区
with st.sidebar:
    st.header("全局配置（只填一次）")
    brand = st.text_input("品牌名", key="brand")
    aliases = st.text_input("品牌别名（逗号分隔）", key="aliases")
    llm = st.selectbox("目标 LLM", ["DeepSeek", "豆包", "Kimi", "千问", "自定义"], key="llm")
    llm_name = st.text_input("自定义 LLM 名称", key="custom_llm") if llm == "自定义" else llm
    n_queries = st.number_input("问句条数", min_value=1, max_value=30, value=5, key="n_queries")
    date_tag = st.text_input("日期标识", value=datetime.now().strftime("%Y%m%d"), key="date_tag")
    allow_overwrite = st.checkbox("允许覆盖同名结果文件", value=False, key="allow_overwrite")

    # 品牌或别名一变，就更新持久配置并重启后台爬虫（应用 run 起来即自动抓，不再问用户）
    global_key = (brand.strip(), aliases.strip(), int(n_queries))
    if global_key != st.session_state.get("_global_key"):
        st.session_state["_global_key"] = global_key
        if brand.strip():
            save_json(CRAWL_CONFIG, {
                "brand": brand.strip(), "query": brand.strip(), "aliases": aliases.strip(),
                "count": 10, "timeout": 20,
            })
            start_background_crawl(brand.strip(), brand.strip(), 10, 20, aliases.strip())
            st.session_state["_bg_crawl_started"] = True

    if st.button("初始化手动 run", type="primary"):
        if not brand.strip():
            st.error("请先填品牌名。")
        elif not llm_name.strip():
            st.error("请填目标 LLM 名称。")
        else:
            RUN_DIR.mkdir(parents=True, exist_ok=True)
            slug = {"DeepSeek": "deepseek", "豆包": "doubao", "Kimi": "kimi", "千问": "qwen"}.get(llm, "custom")
            result_path = RUN_DIR / f"probe-results-{slug}-{date_tag}.yaml"
            log_path = RUN_DIR / f"probe-log-{slug}-{date_tag}.jsonl"
            args = [
                "init", str(result_path), "--brand", brand.strip(), "--llm", llm_name.strip(),
                "--total", str(n_queries), "--probed-at", datetime.now().isoformat(timespec="seconds"),
                "--probed-by", "Streamlit UI（人工粘贴浏览器回答）",
            ]
            if allow_overwrite:
                args.append("--overwrite")
            rc, out, err = run_probe(args)
            if rc == 0:
                st.session_state["result_path"] = str(result_path)
                st.session_state["log_path"] = str(log_path)
                st.session_state["llm_name"] = llm_name.strip()
                st.session_state["slug"] = slug
                st.success(f"已创建 {result_path.name}")
            else:
                st.error(err.strip() or out.strip())

    st.divider()
    result_path = Path(st.session_state.get("result_path", "")) if st.session_state.get("result_path") else None
    log_path = Path(st.session_state.get("log_path", "")) if st.session_state.get("log_path") else None
    st.caption(f"手动结果：{result_path.name if result_path else '未初始化'}")

# ---------------------------------------------------------------- 页面启动：按持久配置自动起爬虫
if not st.session_state.get("_bg_crawl_started"):
    _cfg = load_json(CRAWL_CONFIG, {})
    if str(_cfg.get("brand", "")).strip():
        st.session_state["_bg_crawl_started"] = True
        start_background_crawl(
            str(_cfg.get("brand", "")).strip(), str(_cfg.get("query", "")).strip(),
            int(_cfg.get("count", 10)), int(_cfg.get("timeout", 20)),
            str(_cfg.get("aliases", "")).strip(),
        )

# API 接入状态：Key 只在会话内存
API_CONNECTED = bool(st.session_state.get("api_key", "").strip())
crawler_tab_label = "爬虫自检（Bing）" if API_CONNECTED else "搜索（Bing）"
manual_tab, api_setup_tab, api_run_tab, crawler_tab = st.tabs([
    "手动粘贴（网页端 GEO）", "API 设置", "API 自动跑", crawler_tab_label,
])

# ---------------------------------------------------------------- Tab 1 手动粘贴
with manual_tab:
    st.caption("问句在下方填写；回答从目标 LLM 网页复制粘贴。追加一条就立刻写盘。")
    st.caption("DeepSeek 使用提示：先登录网页版，打开「智能搜索」；每条问题开一个新对话。")
    if not result_path or not result_path.exists():
        st.info("请先在左侧填品牌名并点击「初始化手动 run」。")
    else:
        alias_list = [a.strip() for a in aliases.split(",") if a.strip()]
        brand_name = brand.strip()
        target_terms = [brand_name] + alias_list
        for i in range(1, int(n_queries) + 1):
            qid = f"q{i:03d}"
            with st.expander(f"{qid} · 填写与追加", expanded=(i == 1)):
                col_a, col_b = st.columns([3, 1])
                query_text = col_a.text_area(f"{qid} 问句", key=f"text_{i}", height=70)
                intent = col_b.selectbox(f"{qid} 意图", INTENTS, key=f"intent_{i}")
                answer = st.text_area(f"{qid} 粘贴完整回答", key=f"answer_{i}", height=140)
                pasted_sources = st.text_area(f"{qid} 搜索来源 URL（可选，每行一个）", key=f"sources_{i}", height=70)
                gist = st.text_area(f"{qid} 回答摘要 gist", key=f"gist_{i}", height=70)
                m_col, s_col, r_col, rec_col = st.columns([1, 1, 1, 1])
                mentions = m_col.number_input("字面提及次数", min_value=0, value=0, key=f"mentions_{i}")
                if m_col.button("从回答统计", key=f"count_{i}"):
                    hit = sum(answer.count(t) for t in target_terms if t)
                    st.session_state[f"mentions_{i}"] = hit
                    st.rerun()
                sentiment = s_col.selectbox("情感", SENTIMENTS, key=f"sentiment_{i}")
                rank = r_col.number_input("排名（0=不适用）", min_value=0, value=0, key=f"rank_{i}")
                recommended = rec_col.selectbox("是否推荐", RECOMMENDATIONS, key=f"recommended_{i}")
                evidence = st.text_area("命中原句（每行一条）", key=f"evidence_{i}", height=60)
                other_raw = st.text_area("其他品牌（每行：名称,提及数,情感,排名,是否推荐）", key=f"others_{i}", height=60)
                notes = st.text_area("备注", key=f"notes_{i}", height=60)
                panel_col, found_col = st.columns([1, 1])
                panel_opened = panel_col.checkbox("已打开搜索来源面板", key=f"panel_{i}")
                urls_found = found_col.number_input("面板里看到的 URL 数", min_value=0, value=0, key=f"found_{i}")
                urls = extract_urls(answer, pasted_sources)
                domains = unique_domains(urls)
                st.caption(f"将写入 citations：{len(urls)} 条 URL / {len(domains)} 个域名")
                if st.button(f"追加 {qid} 结果", key=f"append_{i}", type="primary"):
                    if not query_text.strip():
                        st.error("问句不能为空。")
                    elif not answer.strip():
                        st.error("请先粘贴 LLM 网页的真实回答。")
                    else:
                        tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", delete=False)
                        tmp.write("\n".join(urls))
                        tmp.close()
                        block = build_block(
                            qid=qid, intent=intent, text=query_text.strip(), answer_chars=len(answer),
                            gist=gist.strip() or "未填写摘要", brand=brand_name, mentions=int(mentions),
                            sentiment=sentiment, rank=int(rank), recommended=recommended,
                            evidence=[line.strip() for line in evidence.splitlines() if line.strip()],
                            other_brands=parse_other_brands(other_raw), notes=notes.strip(),
                        )
                        rc, out, err = run_probe(["append", str(result_path), "--citations-from", tmp.name], input_text=block)
                        Path(tmp.name).unlink(missing_ok=True)
                        if rc != 0:
                            st.error(err.strip() or out.strip())
                        else:
                            run_probe([
                                "log", str(log_path), "--qid", qid, "--intent", intent,
                                "--llm", st.session_state.get("llm_name", llm_name), "--recipe", recipe_for(llm),
                                "--panel-opened", "true" if panel_opened else "false",
                                "--urls-found", str(int(urls_found)), "--domains-unique", str(len(domains)),
                            ])
                            st.success(f"{qid} 已落盘（citations={len(urls)}）。")
        st.header("导出结果")
        st.download_button("下载手动模式结果 YAML", data=result_path.read_text(encoding="utf-8"),
                           file_name=result_path.name, mime="text/yaml")

# ---------------------------------------------------------------- Tab 2 API 设置（专门填 Key）
with api_setup_tab:
    st.header("API 设置")
    st.caption("只存在当前会话内存，不写文件、不进 git。API 自动跑与质检对比都读这里的配置。")
    c1, c2, c3 = st.columns([2, 2, 1])
    st.text_input("API Key", type="password", key="api_key",
                  help="只保存在当前 Streamlit 会话内存；不要发到聊天里，也不要提交到 git。")
    c2.text_input("Base URL", value="https://api.deepseek.com", key="api_base_url")
    c3.text_input("模型", value="deepseek-chat", key="api_model")
    st.number_input("单次超时（秒）", min_value=10, max_value=180, value=60, key="api_timeout")
    if st.button("测试连接"):
        key = st.session_state.get("api_key", "").strip()
        if not key:
            st.error("请先填 API Key。")
        else:
            try:
                reply, usage = call_chat_api(
                    st.session_state["api_base_url"], key, st.session_state["api_model"],
                    "请只回复 OK 两个字母。", int(st.session_state["api_timeout"]),
                )
                st.success(f"连接成功：{reply[:80]}（usage={usage}）")
            except urllib.error.HTTPError as e:
                st.error(f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:300]}")
            except Exception as e:
                st.error(f"连接失败：{type(e).__name__}: {e}")
    st.divider()
    st.write(f"当前状态：{'已接入 API（第三个 Tab 显示「爬虫自检」）' if API_CONNECTED else '未接入 API（第三个 Tab 显示「搜索」）'}")

# ---------------------------------------------------------------- Tab 3 API 自动跑
with api_run_tab:
    st.warning("API 模式没有网页端搜索面板和引用源，citations 为空；结果单独落盘，不能当网页端 GEO 报告。")
    if not API_CONNECTED:
        st.info("请先在「API 设置」Tab 填 API Key。")
    else:
        st.caption(f"品牌与问句数取自侧边栏全局配置：{brand or '（未填品牌）'} · {n_queries} 条。")
        for i in range(1, int(n_queries) + 1):
            c1, c2 = st.columns([3, 1])
            c1.text_area(f"q{i:03d} 问句", key=f"api_text_{i}", height=60)
            c2.selectbox(f"q{i:03d} 意图", INTENTS, key=f"api_intent_{i}")
        api_result_path: Path | None = None
        api_log_path: Path | None = None
        if st.button("初始化 API run"):
            if not brand.strip():
                st.error("请先在侧边栏填品牌名。")
            else:
                RUN_DIR.mkdir(parents=True, exist_ok=True)
                api_result_path = RUN_DIR / f"probe-results-api-{date_tag}.yaml"
                api_log_path = RUN_DIR / f"probe-log-api-{date_tag}.jsonl"
                rc, out, err = run_probe([
                    "init", str(api_result_path), "--brand", brand.strip(), "--llm", "DeepSeek-API",
                    "--total", str(int(n_queries)), "--probed-at", datetime.now().isoformat(timespec="seconds"),
                    "--probed-by", "Streamlit UI（OpenAI-compatible API）", "--overwrite",
                ])
                if rc == 0:
                    st.session_state["api_result_path"] = str(api_result_path)
                    st.session_state["api_log_path"] = str(api_log_path)
                    st.success(f"已创建 {api_result_path.name}")
                else:
                    st.error(err.strip() or out.strip())
        if st.session_state.get("api_result_path"):
            api_result_path = Path(st.session_state["api_result_path"])
            api_log_path = Path(st.session_state["api_log_path"])
            st.caption(f"当前 API 结果文件：{api_result_path.name}")
        if st.button("从手动 Tab 复制问句"):
            for i in range(1, int(n_queries) + 1):
                st.session_state[f"api_text_{i}"] = st.session_state.get(f"text_{i}", "")
            st.rerun()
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
                            st.session_state["api_base_url"], st.session_state["api_key"].strip(),
                            st.session_state["api_model"], text, int(st.session_state["api_timeout"]),
                        )
                        fetched.append({"text": text, "intent": intent, "answer": answer, "usage": usage})
                    except urllib.error.HTTPError as e:
                        fetched.append({"text": text, "intent": intent, "answer": "", "error": f"HTTP {e.code}"})
                    except Exception as e:
                        fetched.append({"text": text, "intent": intent, "answer": "", "error": f"{type(e).__name__}: {e}"})
                    progress.progress(idx / len(queries))
                st.session_state["api_fetched"] = fetched
                st.success(f"拉取完成：成功 {sum(1 for x in fetched if x['answer'])} / {len(fetched)}")
        fetched = st.session_state.get("api_fetched", [])
        if fetched:
            st.subheader("回答预览（机械摘要，需人工复核）")
            terms = [brand.strip()] + [a.strip() for a in aliases.split(",") if a.strip()]
            for idx, item in enumerate(fetched, start=1):
                qid = f"q{idx:03d}"
                with st.expander(f"{qid} · {item['intent']}", expanded=(idx == 1)):
                    if item.get("error"):
                        st.error(item["error"])
                    else:
                        st.session_state[f"api_answer_edit_{idx}"] = item["answer"]
                        edited = st.text_area(f"{qid} API 回答（可编辑后落盘）", key=f"api_answer_edit_{idx}", height=160)
                        summary = auto_summary(edited, terms)
                        st.write(f"提及={summary['mentions']} · 情感={summary['sentiment']} · 推荐={summary['recommended']}")
            if st.button("确认并落盘全部", type="primary"):
                if not api_result_path or not api_result_path.exists():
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
                        rc, out, err = run_probe(["append", str(api_result_path), "--citations-from", tmp.name], input_text=block)
                        if rc != 0:
                            fail += 1
                            st.error(f"{qid} 落盘失败：{err.strip() or out.strip()}")
                            continue
                        run_probe([
                            "log", str(api_log_path), "--qid", qid, "--intent", item["intent"],
                            "--llm", "API", "--recipe", "api", "--panel-opened", "false",
                            "--urls-found", "0", "--domains-unique", "0",
                        ])
                        ok += 1
                    Path(tmp.name).unlink(missing_ok=True)
                    st.success(f"API 模式落盘完成：成功 {ok} / 失败 {fail}")
            if api_result_path and api_result_path.exists():
                st.download_button("下载 API 模式结果 YAML", data=api_result_path.read_text(encoding="utf-8"),
                                   file_name=api_result_path.name, mime="text/yaml")

# ---------------------------------------------------------------- Tab 4 搜索 / 爬虫自检
with crawler_tab:
    if API_CONNECTED:
        st.caption("已接入 API：本页为「爬虫自检」，后台自动抓取 + AI 质检对比。")
    else:
        st.info("未接入 API：本页为「搜索」，后台自动抓取 Bing 收录结果；在「API 设置」填 Key 后自动升级为「爬虫自检」。")
    st.caption("数据在独立后台线程抓取，应用启动即自动跑一次；主线程只读缓存，不阻塞界面。")

    cache = load_json(CRAWL_CACHE, {})
    items = cache.get("items", [])
    cb = str(cache.get("brand", brand)).strip() or brand.strip()
    cq = str(cache.get("query", "")).strip() or cb
    aliases_saved = str(cache.get("aliases", aliases)).strip()
    terms = [t for t in [cb] + [a.strip() for a in aliases_saved.split(",") if a.strip()] if t]

    st.subheader("1. 后台抓取结果")
    st.caption(f"缓存时间：{cache.get('ts', '尚未抓取')} · 状态：{cache.get('status', '等待后台线程')}")
    if cache.get("status", "").startswith("error"):
        st.error(cache["status"])
    elif not items:
        st.info("后台线程还没写入结果；在侧边栏填品牌名即可自动抓取。")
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

        if API_CONNECTED:
            st.subheader("2. AI 质检对比")
            st.caption("把 AI 结论贴进来，与爬虫结论对比；接近写「通过质检」，不一致写「结论不一致，自行甄别」。")
            ai_text = st.text_area("AI 结论（可贴 API/手动模式的 gist 或摘要）", key="qc_ai_text", height=90)
            if st.button("运行质检对比", type="primary", key="qc_run"):
                if not ai_text.strip():
                    st.error("请填写 AI 结论。")
                else:
                    ai_conclusion = {"brand": brand.strip() or cb, "gist": ai_text.strip(), "source": "用户粘贴的 AI 结论"}
                    with st.spinner("调用 API 对比中..."):
                        qc = quality_check_via_api(
                            ai_conclusion, crawl_result, st.session_state["api_base_url"],
                            st.session_state["api_key"], st.session_state["api_model"],
                            int(st.session_state["api_timeout"]),
                        )
                    st.session_state["last_qc"] = qc
                    if qc["verdict"] == "通过质检":
                        st.success(f"通过质检 · {qc['reason']}")
                    else:
                        st.warning(f"结论不一致，自行甄别 · {qc['reason']}")
                    st.json(qc)

        if st.button("确认落盘到 probe 结果", type="primary", key="crawl_persist"):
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
        if st.session_state.get("crawler_result_path"):
            crawler_result = Path(st.session_state["crawler_result_path"])
            st.header("3. 导出结果")
            st.download_button("下载搜索结果 YAML", data=crawler_result.read_text(encoding="utf-8"),
                               file_name=crawler_result.name, mime="text/yaml")
