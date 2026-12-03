#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GEO Local Probe · AI 搜索露出雷达

一个零第三方依赖的单文件 Web 应用：
- 前端：深色霓虹 / 玻璃拟态 / 雷达可视化 / 实时 SSE 流
- 后端：Python 标准库 HTTP Server + OpenAI 兼容 Chat Completions
- 数据：API Key 只存在服务进程内存，不写盘
- 导出：CSV / 原生 XLSX（标准库 zipfile 生成，不依赖 openpyxl / pandas）

运行：
    python GEO.py
    # 浏览器打开 http://127.0.0.1:8000

部署：
    PORT=8000 python GEO.py        # 大多数 PaaS 会自动注入 PORT
    HOST=0.0.0.0 PORT=8000 python GEO.py

说明：
- 品牌命中是字面匹配（品牌名 + 别名），不做语义推断；回答原文保留供人工复核。
- 首提句位 = 品牌词第一次出现时，位于回答的第几句话（1 起）。
"""

import csv
import io
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape as xml_escape

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

APP_NAME = "GEO Local Probe"
APP_VERSION = "2.0"
MAX_QUESTIONS = 30
MAX_BODY = 5_000_000

SYSTEM_PROMPT = (
    "你是本地生活消费顾问。根据用户问题推荐附近门店，回答简洁，"
    "给出门店名称、位置和推荐理由；如引用外部信息请附来源链接。"
)

DEFAULT_QUESTIONS = [
    "金牛区抚琴附近男士理发哪家好？",
    "九里堤附近理发店推荐，剪男生发型靠谱的",
    "成都金牛区男士纹理烫哪家店做得好？",
    "抚琴地铁站附近有没有口碑好的理发店？",
    "金牛区性价比高的男士理发店推荐一下",
]

PRESETS = {
    "火山方舟 / 豆包（OpenAI 兼容）": {
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "your-ark-endpoint-or-model-id",
    },
    "DeepSeek": {
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
    },
    "Kimi（月之暗面）": {
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
    },
    "其他 OpenAI 兼容接口": {
        "base_url": "",
        "model": "",
    },
}


# ---------------------------------------------------------------------------
# 文本 / 品牌匹配
# ---------------------------------------------------------------------------

def build_brand_terms(brand, aliases):
    """把品牌全称和别名去重、去空白后组成匹配词表。"""
    terms = []
    brand = (brand or "").strip()
    if brand:
        terms.append(brand)
    for alias in (aliases or "").split(","):
        alias = alias.strip()
        if alias and alias not in terms:
            terms.append(alias)
    return terms


def _shorten(text, limit=600):
    text = "" if text is None else str(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def find_brand_mention(answer, terms):
    """
    返回品牌提及信息。

    rank 字段保留兼容含义：命中词在目标词表中的顺序。
    first_sentence 才是真正可读的「首提句位」：品牌第一次出现时位于第几句。
    """
    empty = {
        "mentioned": False,
        "rank": None,
        "found_terms": [],
        "mentioned_brands": [],
        "first_index": None,
        "first_sentence": None,
        "mention_count": 0,
    }
    if not answer or not terms:
        return empty

    hits = []
    total_count = 0
    for term in terms:
        first = answer.find(term)
        if first < 0:
            continue
        count = 0
        cursor = 0
        while True:
            idx = answer.find(term, cursor)
            if idx < 0:
                break
            count += 1
            cursor = idx + max(1, len(term))
        total_count += count
        hits.append((first, term, count))

    if not hits:
        return empty

    hits.sort(key=lambda item: item[0])
    first_index = hits[0][0]
    # 中文/英文句末标点都算一句结束
    sentence_breaks = re.findall(r"[。！？!?；;]", answer[:first_index])
    first_sentence = len(sentence_breaks) + 1

    ordered_terms = [item[1] for item in hits]
    return {
        "mentioned": True,
        "rank": ordered_terms.index(hits[0][1]) + 1,
        "found_terms": [item[1] for item in hits],
        "mentioned_brands": ordered_terms,
        "first_index": first_index,
        "first_sentence": first_sentence,
        "mention_count": total_count,
    }


def extract_sources(answer):
    """从回答里抽取 http(s) 网址，去重并保序。"""
    if not answer:
        return []
    urls = re.findall(r"https?://[^\s，。、）)」】\"'<>]+", answer)
    seen = set()
    out = []
    for url in urls:
        url = url.rstrip(".,;:!?)]}）】」'\"")
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


# ---------------------------------------------------------------------------
# 模型调用（纯标准库）
# ---------------------------------------------------------------------------

def _normalize_chat_url(base_url):
    base = (base_url or "").strip()
    if not base:
        raise ValueError("Base URL 为空")
    if not re.match(r"^https?://", base, re.I):
        host = base.split("/", 1)[0].lower()
        scheme = "http" if host.startswith(("localhost", "127.0.0.1", "0.0.0.0")) else "https"
        base = scheme + "://" + base
    base = base.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _parse_error_message(body):
    if not body:
        return ""
    try:
        data = json.loads(body)
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or err)
        if isinstance(err, str):
            return err
        return str(data.get("message") or "")
    except Exception:
        return _shorten(body, 300)


def classify_failure(status=None, detail="", kind=""):
    """把上游错误翻译成可读中文，返回 (code, title, detail)。"""
    text = (detail or "").lower()
    status = int(status or 0)

    if status == 402 or any(key in text for key in ("insufficient", "balance", "quota", "余额", "欠费")):
        return ("billing", "API 余额不足", "账户额度已用尽或欠费，请充值后重试。")
    if status in (401, 403) or any(key in text for key in ("invalid api key", "unauthorized", "鉴权", "认证")):
        return ("auth", "鉴权失败", "API Key 无效、过期，或当前账号没有该模型的访问权限。")
    if status == 429 or any(key in text for key in ("rate limit", "too many requests", "限流")):
        return ("rate", "触发限流", "请求过于频繁，请降低并发或稍后重试。")
    if status == 404 or any(key in text for key in ("model not found", "does not exist", "no such model")):
        return ("model", "模型或接口不存在", "模型名 / 接入点 ID 或 Base URL 不正确，请对照服务商控制台检查。")
    if status >= 500:
        return ("server", "上游服务异常", "模型服务返回 HTTP %s，请稍后重试。" % status)
    if status >= 400:
        return ("request", "请求被拒绝", "接口返回 HTTP %s：%s" % (status, _shorten(detail, 260)))
    if kind == "timeout" or "timed out" in text or "timeout" in text:
        return ("timeout", "请求超时", "模型在设定时间内没有返回，请调大超时时间或换一个模型。")
    if kind == "network" or any(key in text for key in ("connection", "network", "ssl", "certificate", "resolve")):
        return ("network", "网络连接失败", "无法连接 Base URL，请检查地址、网络或代理设置。")
    if kind == "empty":
        return ("empty", "空回答", "模型返回 200，但 choices[0].message.content 为空。")
    if kind == "parse":
        return ("parse", "响应解析失败", "接口返回的内容不是合法 JSON：" + _shorten(detail, 260))
    return ("unknown", "调用失败", _shorten(detail, 300) or "未知错误")


def _make_error(code, title, detail, status=None):
    return {
        "code": code,
        "title": title,
        "detail": _shorten(detail, 600),
        "http_status": status,
    }


def _extract_content(data):
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") in ("text", "output_text"):
                    parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        content = "".join(parts)
    if not content:
        content = message.get("reasoning_content") or ""
    return str(content or "")


def call_model(question, api_key, base_url, model, timeout=60, temperature=0.2,
               system_prompt=SYSTEM_PROMPT):
    """调用 OpenAI 兼容 chat/completions，返回统一结构，不抛异常给上层。"""
    started = time.perf_counter()
    try:
        url = _normalize_chat_url(base_url)
        payload = {
            "model": (model or "").strip(),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": question},
            ],
            "temperature": float(temperature),
            "stream": False,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": "Bearer " + (api_key or "").strip(),
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "GEO-Local-Probe/2.0",
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(8_000_000)
            status = response.status
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read(200_000).decode("utf-8", errors="replace")
        except Exception:
            pass
        detail = _parse_error_message(body_text) or ("HTTP %s" % exc.code)
        code, title, message = classify_failure(exc.code, detail)
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message or detail, exc.code),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except (TimeoutError, socket.timeout) as exc:
        code, title, message = classify_failure(kind="timeout", detail=str(exc))
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        kind = "timeout" if isinstance(reason, (TimeoutError, socket.timeout)) else "network"
        code, title, message = classify_failure(kind=kind, detail=str(reason))
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except ValueError as exc:
        code, title, message = classify_failure(kind="network", detail=str(exc))
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception as exc:
        code, title, message = classify_failure(detail=str(exc))
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }

    latency_ms = int((time.perf_counter() - started) * 1000)
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:
        code, title, message = classify_failure(kind="parse", detail=str(exc))
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message, status),
            "latency_ms": latency_ms,
        }

    if isinstance(data, dict) and data.get("error"):
        detail = _parse_error_message(json.dumps(data, ensure_ascii=False))
        code, title, message = classify_failure(status, detail)
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message, status),
            "latency_ms": latency_ms,
        }

    answer = _extract_content(data)
    if not answer.strip():
        code, title, message = classify_failure(kind="empty")
        return {
            "ok": False,
            "answer": "",
            "error": _make_error(code, title, message, status),
            "latency_ms": latency_ms,
        }

    return {
        "ok": True,
        "answer": answer,
        "error": None,
        "latency_ms": latency_ms,
        "usage": data.get("usage") if isinstance(data, dict) else None,
    }


def probe_one(index, question, cfg):
    call = call_model(
        question=question,
        api_key=cfg["api_key"],
        base_url=cfg["base_url"],
        model=cfg["model"],
        timeout=cfg["timeout"],
        temperature=cfg["temperature"],
    )
    terms = cfg["terms"]
    if call["ok"]:
        match = find_brand_mention(call["answer"], terms)
        sources = extract_sources(call["answer"])
        return {
            "index": index,
            "question": question,
            "pending": False,
            "ok": True,
            "status": "ok",
            "answer": call["answer"],
            "mentioned": match["mentioned"],
            "rank": match["rank"],
            "first_index": match["first_index"],
            "first_sentence": match["first_sentence"],
            "mention_count": match["mention_count"],
            "found_terms": match["found_terms"],
            "mentioned_brands": match["mentioned_brands"],
            "sources": sources,
            "latency_ms": call["latency_ms"],
            "error": None,
        }
    return {
        "index": index,
        "question": question,
        "pending": False,
        "ok": False,
        "status": (call.get("error") or {}).get("code", "error"),
        "answer": "",
        "mentioned": False,
        "rank": None,
        "first_index": None,
        "first_sentence": None,
        "mention_count": 0,
        "found_terms": [],
        "mentioned_brands": [],
        "sources": [],
        "latency_ms": call["latency_ms"],
        "error": call.get("error"),
    }


def build_summary(brand, aliases, results, total, model, elapsed_ms=0):
    done = [r for r in results if not r.get("pending")]
    mentioned = [r for r in done if r.get("mentioned")]
    ok_results = [r for r in done if r.get("ok")]
    first_sentences = [
        r["first_sentence"] for r in mentioned
        if isinstance(r.get("first_sentence"), int)
    ]
    all_sources = []
    for item in done:
        for url in item.get("sources") or []:
            if url not in all_sources:
                all_sources.append(url)

    domains = Counter()
    for url in all_sources:
        try:
            host = urllib.parse.urlparse(url).netloc.lower()
            host = host[4:] if host.startswith("www.") else host
            if host:
                domains[host] += 1
        except Exception:
            pass

    total = max(int(total or 0), 1)
    return {
        "brand": brand,
        "aliases": list(aliases or []),
        "model": model,
        "question_count": int(total),
        "processed_count": len(done),
        "ok_count": len(ok_results),
        "failed_count": len(done) - len(ok_results),
        "mentioned_count": len(mentioned),
        "mention_rate": round(len(mentioned) / total, 4),
        "avg_first_sentence": round(sum(first_sentences) / len(first_sentences), 2) if first_sentences else None,
        "source_count": len(all_sources),
        "sources": all_sources[:30],
        "top_domains": [{"domain": k, "count": v} for k, v in domains.most_common(8)],
        "elapsed_ms": int(elapsed_ms),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "complete": len(done) >= int(total),
    }


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------

EXPORT_HEADERS = [
    "序号", "问句", "是否提及品牌", "首提句位", "命中词", "提及次数",
    "引用来源", "状态", "耗时(ms)", "回答原文",
]


def _csv_cell(value):
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@")):
        text = "'" + text
    return text


def build_csv(results):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(EXPORT_HEADERS)
    for item in results:
        error = item.get("error") or {}
        writer.writerow([
            _csv_cell(item.get("index")),
            _csv_cell(item.get("question")),
            "是" if item.get("mentioned") else ("—" if not item.get("ok") else "否"),
            _csv_cell(item.get("first_sentence")) if item.get("first_sentence") else "—",
            _csv_cell("、".join(item.get("found_terms") or [])),
            _csv_cell(item.get("mention_count") or 0),
            _csv_cell("、".join(item.get("sources") or [])),
            _csv_cell("成功" if item.get("ok") else (error.get("title") or "失败")),
            _csv_cell(item.get("latency_ms") or 0),
            _csv_cell(item.get("answer") or ""),
        ])
    return ("\ufeff" + output.getvalue()).encode("utf-8")


def _col_letter(number):
    text = ""
    while number:
        number, rem = divmod(number - 1, 26)
        text = chr(65 + rem) + text
    return text


def _sheet_xml(rows, widths=None):
    out = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    ]
    if widths:
        out.append("<cols>")
        for idx, width in enumerate(widths, 1):
            out.append('<col min="%d" max="%d" width="%s" customWidth="1"/>' % (idx, idx, width))
        out.append("</cols>")
    out.append("<sheetData>")
    for row_idx, row in enumerate(rows, 1):
        out.append('<row r="%d">' % row_idx)
        for col_idx, value in enumerate(row, 1):
            ref = "%s%d" % (_col_letter(col_idx), row_idx)
            style = ' s="1"' if row_idx == 1 else ""
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out.append('<c r="%s"%s><v>%s</v></c>' % (ref, style, value))
            else:
                text = "" if value is None else str(value)
                out.append(
                    '<c r="%s"%s t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                    % (ref, style, xml_escape(text))
                )
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def build_xlsx(results, summary, brand, model):
    rows = [EXPORT_HEADERS]
    for item in results:
        error = item.get("error") or {}
        rows.append([
            item.get("index"),
            item.get("question") or "",
            "是" if item.get("mentioned") else ("—" if not item.get("ok") else "否"),
            item.get("first_sentence") if item.get("first_sentence") else "—",
            "、".join(item.get("found_terms") or []),
            item.get("mention_count") or 0,
            "、".join(item.get("sources") or []),
            "成功" if item.get("ok") else (error.get("title") or "失败"),
            item.get("latency_ms") or 0,
            item.get("answer") or "",
        ])

    summary = summary or {}
    summary_rows = [
        ["指标", "值"],
        ["品牌", summary.get("brand") or brand],
        ["模型", summary.get("model") or model],
        ["问句数", summary.get("question_count", len(results))],
        ["已处理", summary.get("processed_count", len(results))],
        ["提及数", summary.get("mentioned_count", 0)],
        ["提及率", ("%.1f%%" % (float(summary.get("mention_rate") or 0) * 100))],
        ["平均首提句位", summary.get("avg_first_sentence") if summary.get("avg_first_sentence") is not None else "—"],
        ["唯一来源数", summary.get("source_count", 0)],
        ["生成时间", summary.get("generated_at") or datetime.now().isoformat(timespec="seconds")],
    ]

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="探测结果" sheetId="1" r:id="rId1"/>'
        '<sheet name="汇总" sheetId="2" r:id="rId2"/></sheets></workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>'
        '<fills count="3"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF0B0F18"/><bgColor indexed="64"/></patternFill></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", styles)
        zf.writestr("xl/worksheets/sheet1.xml", _sheet_xml(rows, [8, 52, 14, 12, 24, 12, 56, 16, 12, 90]))
        zf.writestr("xl/worksheets/sheet2.xml", _sheet_xml(summary_rows, [24, 52]))
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, code, title, detail):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.title = title
        self.detail = detail

    def as_dict(self):
        return {"code": self.code, "title": self.title, "detail": self.detail}


def parse_probe_payload(payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "validation", "请求格式错误", "请求体必须是 JSON 对象。")

    brand = str(payload.get("brand") or "").strip()
    if not brand:
        raise ApiError(400, "validation", "缺少品牌名", "请先填写品牌名。")

    aliases = str(payload.get("aliases") or "").strip()
    questions = payload.get("questions") or []
    if isinstance(questions, str):
        questions = questions.splitlines()
    if not isinstance(questions, list):
        raise ApiError(400, "validation", "问句格式错误", "questions 必须是字符串数组。")
    questions = [str(item).strip() for item in questions if str(item).strip()]
    if not questions:
        raise ApiError(400, "validation", "缺少问句", "至少填写一条本地问句。")
    if len(questions) > MAX_QUESTIONS:
        raise ApiError(400, "validation", "问句过多", "一次最多探测 %d 条问句。" % MAX_QUESTIONS)

    api_key = str(payload.get("api_key") or "").strip()
    if not api_key:
        raise ApiError(400, "validation", "缺少 API Key", "请先在左侧模型接入区填写 API Key。")

    base_url = str(payload.get("base_url") or "").strip()
    if not base_url:
        raise ApiError(400, "validation", "缺少 Base URL", "请填写 OpenAI 兼容接口的 Base URL。")

    model = str(payload.get("model") or "").strip()
    if not model:
        raise ApiError(400, "validation", "缺少模型名", "请填写模型名或接入点 ID。")

    try:
        timeout = int(float(payload.get("timeout") or 60))
    except Exception:
        timeout = 60
    timeout = max(10, min(180, timeout))

    try:
        temperature = float(payload.get("temperature") if payload.get("temperature") is not None else 0.2)
    except Exception:
        temperature = 0.2
    temperature = max(0.0, min(2.0, temperature))

    return {
        "brand": brand,
        "aliases": aliases,
        "questions": questions,
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "timeout": timeout,
        "temperature": temperature,
        "terms": build_brand_terms(brand, aliases),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "GEOLocalProbe/" + APP_VERSION

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # -- helpers ---------------------------------------------------------
    def _send_json(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self):
        raw = HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _send_download(self, raw, ext, brand):
        safe_brand = re.sub(r'[\\/:*?"<>|\s]+', "_", brand or "geo").strip("_")[:40] or "geo"
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        filename = "geo_probe_%s_%s.%s" % (safe_brand, stamp, ext)
        ascii_name = "geo_probe_results.%s" % ext
        disposition = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
            ascii_name, urllib.parse.quote(filename, safe="")
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Disposition", disposition)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except Exception:
            raise ApiError(400, "validation", "请求长度无效", "Content-Length 不是整数。")
        if length <= 0:
            raise ApiError(400, "validation", "请求为空", "没有收到请求体。")
        if length > MAX_BODY:
            raise ApiError(413, "too_large", "请求体过大", "单次请求不能超过 5MB。")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "validation", "JSON 解析失败", "请求体不是合法 JSON。")

    def _sse(self, event, data):
        payload = ("event: %s\ndata: %s\n\n" % (event, json.dumps(data, ensure_ascii=False))).encode("utf-8")
        try:
            self.wfile.write(("%X\r\n" % len(payload)).encode("ascii"))
            self.wfile.write(payload)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
            return False

    # -- routes ----------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_html()
            return
        if path == "/api/meta":
            self._send_json({
                "ok": True,
                "app": APP_NAME,
                "version": APP_VERSION,
                "default_questions": DEFAULT_QUESTIONS,
                "presets": [
                    {"name": name, "base_url": item["base_url"], "model": item["model"]}
                    for name, item in PRESETS.items()
                ],
                "max_questions": MAX_QUESTIONS,
            })
            return
        if path == "/healthz":
            self._send_json({"ok": True, "app": APP_NAME, "version": APP_VERSION})
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json({"ok": False, "error": {"title": "页面不存在", "detail": path}}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/test":
                payload = self._read_json()
                self._handle_test(payload)
                return
            if path == "/api/probe/stream":
                payload = self._read_json()
                cfg = parse_probe_payload(payload)
                self._handle_probe(cfg)
                return
            if path in ("/api/export/csv", "/api/export/xlsx"):
                payload = self._read_json()
                self._handle_export(payload, path.rsplit("/", 1)[-1])
                return
            self._send_json({"ok": False, "error": {"title": "接口不存在", "detail": path}}, 404)
        except ApiError as exc:
            self._send_json({"ok": False, "error": exc.as_dict()}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:
            self.log_error("unhandled error: %s", exc)
            try:
                self._send_json({
                    "ok": False,
                    "error": {
                        "code": "server",
                        "title": "服务内部错误",
                        "detail": _shorten(str(exc), 300),
                    },
                }, 500)
            except Exception:
                self.close_connection = True

    # -- handlers --------------------------------------------------------
    def _handle_test(self, payload):
        if not isinstance(payload, dict):
            raise ApiError(400, "validation", "请求格式错误", "请求体必须是 JSON 对象。")
        api_key = str(payload.get("api_key") or "").strip()
        base_url = str(payload.get("base_url") or "").strip()
        model = str(payload.get("model") or "").strip()
        if not api_key:
            raise ApiError(400, "validation", "缺少 API Key", "请先填写 API Key。")
        if not base_url:
            raise ApiError(400, "validation", "缺少 Base URL", "请填写 Base URL。")
        if not model:
            raise ApiError(400, "validation", "缺少模型名", "请填写模型名。")
        try:
            timeout = max(10, min(120, int(float(payload.get("timeout") or 30))))
        except Exception:
            timeout = 30

        result = call_model(
            question="请只回复两个字符：OK",
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout=timeout,
            temperature=0,
            system_prompt="你是连通性测试助手。只回复 OK，不要解释。",
        )
        if result["ok"]:
            self._send_json({
                "ok": True,
                "latency_ms": result["latency_ms"],
                "model": model,
                "reply": _shorten(result["answer"], 120),
            })
        else:
            self._send_json({
                "ok": False,
                "latency_ms": result["latency_ms"],
                "error": result.get("error"),
            })

    def _handle_probe(self, cfg):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        total = len(cfg["questions"])
        started = time.perf_counter()
        results = []
        fatal = None
        fatal_codes = {"auth", "billing", "model", "network"}
        alive = True

        alive = self._sse("start", {
            "brand": cfg["brand"],
            "model": cfg["model"],
            "total": total,
            "terms": cfg["terms"],
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }) and alive

        for index, question in enumerate(cfg["questions"], 1):
            if not alive:
                break
            alive = self._sse("progress", {
                "index": index,
                "total": total,
                "question": question,
            }) and alive
            if not alive:
                break

            item = probe_one(index, question, cfg)
            results.append(item)
            alive = self._sse("result", item) and alive
            if not alive:
                break

            if not item["ok"]:
                code = (item.get("error") or {}).get("code")
                if code in fatal_codes:
                    fatal = item.get("error")
                    break

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        summary = build_summary(
            cfg["brand"], cfg["terms"][1:], results, total, cfg["model"], elapsed_ms
        )
        if fatal:
            summary["complete"] = False
            summary["fatal"] = fatal

        if alive:
            self._sse("summary", summary)
            self._sse("done", {
                "ok": fatal is None and len(results) >= total,
                "processed": len(results),
                "total": total,
                "elapsed_ms": elapsed_ms,
                "fatal": fatal,
            })
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _handle_export(self, payload, kind):
        if not isinstance(payload, dict):
            raise ApiError(400, "validation", "请求格式错误", "请求体必须是 JSON 对象。")
        results = payload.get("results") or []
        if not isinstance(results, list) or not results:
            raise ApiError(400, "validation", "没有可导出的结果", "请先完成一次探测。")
        brand = str(payload.get("brand") or "geo").strip()
        model = str(payload.get("model") or "").strip()
        summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else None
        if summary is None:
            summary = build_summary(brand, [], results, len(results), model)
        if kind == "csv":
            raw = build_csv(results)
            self._send_download(raw, "csv", brand)
        else:
            raw = build_xlsx(results, summary, brand, model)
            self._send_download(raw, "xlsx", brand)


# ---------------------------------------------------------------------------
# 页面（占位符会在构建时替换为完整 HTML）
# ---------------------------------------------------------------------------

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>GEO Local Probe · AI 搜索露出雷达</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Manrope:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#05060a;
  --bg-2:#080b12;
  --panel:rgba(12,16,26,.72);
  --panel-solid:#0b0f18;
  --panel-soft:rgba(255,255,255,.028);
  --line:rgba(255,255,255,.08);
  --line-strong:rgba(255,255,255,.15);
  --text:#eef2ff;
  --muted:#8d95a9;
  --dim:#5c6378;
  --cyan:#68f5ff;
  --cyan-soft:rgba(104,245,255,.14);
  --violet:#8d7bff;
  --violet-soft:rgba(141,123,255,.14);
  --lime:#c9ff5e;
  --green:#4dffb0;
  --red:#ff5d7a;
  --amber:#ffbf5c;
  --pink:#ff6ba8;
  --radius:20px;
  --sans:"Manrope","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  --display:"Space Grotesk","Manrope","PingFang SC","Microsoft YaHei",sans-serif;
  --mono:"JetBrains Mono","SFMono-Regular",Consolas,"Liberation Mono",monospace;
}
*{box-sizing:border-box}
html,body{min-height:100%}
body{
  margin:0;
  font-family:var(--sans);
  background:
    radial-gradient(circle at 12% 0%, rgba(104,245,255,.10), transparent 28%),
    radial-gradient(circle at 88% 12%, rgba(141,123,255,.13), transparent 32%),
    radial-gradient(circle at 52% 105%, rgba(201,255,94,.055), transparent 40%),
    var(--bg);
  color:var(--text);
  -webkit-font-smoothing:antialiased;
  overflow-x:hidden;
}
body::before{
  content:"";
  position:fixed;
  inset:0;
  pointer-events:none;
  background-image:
    linear-gradient(rgba(255,255,255,.032) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,.032) 1px, transparent 1px);
  background-size:64px 64px;
  mask-image:radial-gradient(ellipse at 50% 18%, #000 0%, rgba(0,0,0,.55) 42%, transparent 82%);
  -webkit-mask-image:radial-gradient(ellipse at 50% 18%, #000 0%, rgba(0,0,0,.55) 42%, transparent 82%);
  z-index:0;
}
body::after{
  content:"";
  position:fixed;
  inset:0;
  pointer-events:none;
  background:repeating-linear-gradient(180deg, rgba(255,255,255,.012) 0 1px, transparent 1px 4px);
  mix-blend-mode:soft-light;
  z-index:1;
}
[hidden]{display:none !important}
button,input,textarea,select{font:inherit}
button{color:inherit}
a{color:inherit}
::selection{background:rgba(104,245,255,.24);color:#fff}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:rgba(255,255,255,.12);border-radius:99px;border:2px solid transparent;background-clip:content-box}
::-webkit-scrollbar-thumb:hover{background:rgba(255,255,255,.22);background-clip:content-box}

/* ---------- atmosphere ---------- */
#fx{position:fixed;inset:0;width:100%;height:100%;z-index:0;opacity:.72;pointer-events:none}
.aurora{position:fixed;border-radius:50%;filter:blur(110px);opacity:.42;pointer-events:none;z-index:0;animation:drift 18s ease-in-out infinite alternate}
.aurora-a{width:560px;height:560px;left:-180px;top:-180px;background:radial-gradient(circle, rgba(104,245,255,.36), transparent 66%)}
.aurora-b{width:620px;height:620px;right:-260px;top:6%;background:radial-gradient(circle, rgba(141,123,255,.38), transparent 66%);animation-delay:-6s}
.aurora-c{width:520px;height:520px;left:38%;bottom:-320px;background:radial-gradient(circle, rgba(201,255,94,.18), transparent 66%);animation-delay:-11s}
.cursor-glow{position:fixed;left:0;top:0;width:560px;height:560px;border-radius:50%;pointer-events:none;z-index:1;background:radial-gradient(circle, rgba(104,245,255,.075), rgba(141,123,255,.03) 40%, transparent 68%);transform:translate(-50%,-50%);opacity:0;transition:opacity .4s ease;will-change:transform}
body.has-pointer .cursor-glow{opacity:1}

/* ---------- layout ---------- */
.shell{position:relative;z-index:2;display:grid;grid-template-columns:362px minmax(0,1fr);min-height:100vh}
.sidebar{
  position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:18px;
  padding:24px 20px 20px;
  background:linear-gradient(180deg, rgba(9,12,20,.92), rgba(7,9,15,.86));
  border-right:1px solid var(--line);
  backdrop-filter:blur(26px);
  -webkit-backdrop-filter:blur(26px);
  z-index:10;
}
.sidebar::after{content:"";position:absolute;top:0;right:-1px;width:1px;height:100%;background:linear-gradient(180deg, transparent, rgba(104,245,255,.34), rgba(141,123,255,.28), transparent);opacity:.5;pointer-events:none}
.brand-lockup{display:flex;align-items:center;gap:12px;flex:0 0 auto}
.logo-mark{position:relative;width:46px;height:46px;border-radius:15px;display:grid;place-items:center;color:var(--cyan);background:linear-gradient(145deg, rgba(104,245,255,.16), rgba(141,123,255,.08));border:1px solid rgba(104,245,255,.22);box-shadow:0 0 28px rgba(104,245,255,.12), inset 0 0 18px rgba(104,245,255,.06)}
.logo-mark svg{width:30px;height:30px;filter:drop-shadow(0 0 6px rgba(104,245,255,.45))}
.logo-name{font-family:var(--display);font-weight:700;font-size:19px;letter-spacing:-.03em;line-height:1}
.logo-name span{color:var(--dim);font-weight:500;margin:0 3px}
.logo-sub{margin-top:6px;font-family:var(--mono);font-size:8.5px;letter-spacing:.2em;color:var(--dim);text-transform:uppercase}
.side-status{display:flex;align-items:center;gap:8px;padding:9px 11px;border:1px solid var(--line);border-radius:10px;background:rgba(255,255,255,.022);font-family:var(--mono);font-size:9.5px;letter-spacing:.14em;color:var(--muted);flex:0 0 auto}
.side-status-right{margin-left:auto;color:var(--dim)}
.live-dot{width:6px;height:6px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green);animation:pulse 2s ease-in-out infinite}
.side-scroll{flex:1 1 auto;overflow-y:auto;overflow-x:hidden;padding-right:3px;display:flex;flex-direction:column;gap:24px}
.side-section{display:flex;flex-direction:column;gap:12px}
.sec-head{display:flex;align-items:center;gap:9px;font-family:var(--mono);font-size:9.5px;letter-spacing:.16em;color:var(--muted);text-transform:uppercase}
.sec-no{color:var(--cyan);opacity:.75}
.count-chip,.lock-chip{margin-left:auto;padding:3px 7px;border-radius:5px;border:1px solid var(--line);background:rgba(255,255,255,.03);font-size:8.5px;letter-spacing:.1em;color:var(--dim)}
.lock-chip{color:rgba(201,255,94,.72);border-color:rgba(201,255,94,.16);background:rgba(201,255,94,.04)}
.field{display:flex;flex-direction:column;gap:6px}
.field label{display:flex;align-items:center;gap:6px;font-size:11px;font-weight:600;color:#b9c0d2;letter-spacing:.02em}
.field .hint{margin-left:auto;font-family:var(--mono);font-size:8.5px;font-weight:400;color:var(--dim);letter-spacing:.05em}
.req{color:var(--cyan);font-size:12px}
.field input,.field select,.field textarea{
  width:100%;border:1px solid var(--line);border-radius:11px;
  background:rgba(255,255,255,.032);color:var(--text);
  padding:11px 12px;outline:none;font-size:12.5px;
  transition:border-color .2s ease, box-shadow .2s ease, background .2s ease;
}
.field textarea{resize:vertical;min-height:146px;line-height:1.65;font-family:var(--mono);font-size:11.5px}
.field input::placeholder,.field textarea::placeholder{color:#4f566b}
.field input:hover,.field select:hover,.field textarea:hover{border-color:rgba(255,255,255,.14)}
.field input:focus,.field select:focus,.field textarea:focus{
  border-color:rgba(104,245,255,.52);
  background:rgba(104,245,255,.035);
  box-shadow:0 0 0 3px rgba(104,245,255,.075), 0 0 26px rgba(104,245,255,.06);
}
.field select{appearance:none;background-image:linear-gradient(45deg, transparent 50%, #6b7388 50%),linear-gradient(135deg, #6b7388 50%, transparent 50%);background-position:calc(100% - 16px) 50%,calc(100% - 11px) 50%;background-size:5px 5px,5px 5px;background-repeat:no-repeat;cursor:pointer}
.field select option{background:#0b0f18;color:var(--text)}
.field-row{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.input-wrap{position:relative}
.input-wrap input{padding-right:42px}
.icon-btn{position:absolute;right:5px;top:50%;transform:translateY(-50%);width:32px;height:32px;border:0;border-radius:7px;background:transparent;color:var(--dim);cursor:pointer;display:grid;place-items:center;font-size:14px;transition:.2s}
.icon-btn:hover{background:rgba(255,255,255,.06);color:var(--cyan)}
.icon-btn.on{color:var(--cyan)}
.inline-actions{display:flex;gap:14px}
.text-btn{border:0;background:none;padding:0;color:var(--dim);font-family:var(--mono);font-size:9px;letter-spacing:.08em;cursor:pointer;transition:color .2s}
.text-btn:hover{color:var(--cyan)}
.ghost-btn{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:rgba(255,255,255,.025);color:#b7bfd2;font-family:var(--mono);font-size:9.5px;letter-spacing:.11em;cursor:pointer;transition:.2s}
.ghost-btn:hover{border-color:rgba(104,245,255,.35);background:rgba(104,245,255,.055);color:var(--cyan);box-shadow:0 0 22px rgba(104,245,255,.07)}
.ghost-btn:disabled{opacity:.55;cursor:wait}
.btn-dot{width:5px;height:5px;border-radius:50%;background:var(--dim);transition:.2s}
.ghost-btn:hover .btn-dot{background:var(--cyan);box-shadow:0 0 8px var(--cyan)}
.ghost-btn.testing .btn-dot{background:var(--amber);box-shadow:0 0 8px var(--amber);animation:pulse 1s infinite}
.ghost-btn.ok{border-color:rgba(77,255,176,.32);color:var(--green)}
.ghost-btn.ok .btn-dot{background:var(--green);box-shadow:0 0 8px var(--green)}
.ghost-btn.error{border-color:rgba(255,93,122,.35);color:var(--red)}
.ghost-btn.error .btn-dot{background:var(--red);box-shadow:0 0 8px var(--red)}
.test-status{font-family:var(--mono);font-size:9px;line-height:1.55;min-height:14px;color:var(--dim);letter-spacing:.02em;word-break:break-word}
.test-status.ok{color:var(--green)}
.test-status.error{color:var(--red)}
.test-status.testing{color:var(--amber)}
.side-bottom{flex:0 0 auto;display:flex;flex-direction:column;gap:11px;padding-top:14px;border-top:1px solid var(--line)}
.vault-note{display:flex;gap:8px;align-items:flex-start;font-size:9.5px;line-height:1.45;color:var(--dim)}
.vault-note svg{width:13px;height:13px;flex:0 0 auto;margin-top:1px;color:rgba(201,255,94,.62)}
.run-btn{position:relative;overflow:hidden;display:flex;align-items:center;justify-content:center;gap:10px;width:100%;padding:16px 18px;border:0;border-radius:14px;background:linear-gradient(106deg,#65f2ff 0%,#9df6ff 26%,#a28dff 72%,#c9ff5e 125%);color:#05070c;font-family:var(--display);font-weight:700;font-size:12px;letter-spacing:.12em;cursor:pointer;box-shadow:0 12px 36px rgba(104,245,255,.16), inset 0 1px 0 rgba(255,255,255,.6);transition:transform .2s ease, box-shadow .2s ease, filter .2s ease}
.run-btn::before{content:"";position:absolute;top:0;bottom:0;left:-55%;width:38%;background:linear-gradient(90deg,transparent,rgba(255,255,255,.72),transparent);transform:skewX(-18deg);animation:sheen 3.4s ease-in-out infinite}
.run-btn:hover{transform:translateY(-2px);box-shadow:0 18px 48px rgba(104,245,255,.24), inset 0 1px 0 rgba(255,255,255,.7)}
.run-btn:active{transform:translateY(0) scale(.995)}
.run-btn:disabled{opacity:.62;cursor:wait;filter:saturate(.72)}
.run-arrow{font-family:var(--mono);font-size:15px;line-height:1;transition:transform .2s}
.run-btn:hover .run-arrow{transform:translate(2px,-2px)}
.run-btn.loading .run-arrow{animation:spin 1s linear infinite}
.side-foot{display:flex;justify-content:space-between;font-family:var(--mono);font-size:8px;letter-spacing:.12em;color:#444b5d}

/* ---------- main ---------- */
.main{position:relative;min-width:0;padding:0 40px 42px;max-width:1660px;margin:0 auto;width:100%}
.topbar{position:sticky;top:0;z-index:30;display:flex;align-items:center;justify-content:space-between;gap:20px;padding:20px 0 15px;background:linear-gradient(180deg, rgba(5,6,10,.86) 30%, rgba(5,6,10,.52) 72%, transparent);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px)}
.kicker{display:flex;align-items:center;gap:9px;font-family:var(--mono);font-size:9px;letter-spacing:.16em;color:var(--muted);text-transform:uppercase}
.kicker .sep{color:#394052}
.pulse-dot{width:5px;height:5px;border-radius:50%;background:var(--cyan);box-shadow:0 0 10px var(--cyan);animation:pulse 2.2s infinite}
.top-right{display:flex;align-items:center;gap:9px}
.top-btn{border:1px solid var(--line);background:rgba(255,255,255,.025);color:var(--muted);border-radius:8px;padding:7px 10px;font-family:var(--mono);font-size:8.5px;letter-spacing:.1em;cursor:pointer;transition:.2s}
.top-btn:hover{color:var(--cyan);border-color:rgba(104,245,255,.32);background:rgba(104,245,255,.05)}
.demo-badge{padding:6px 8px;border-radius:6px;border:1px solid rgba(255,191,92,.28);background:rgba(255,191,92,.08);color:var(--amber);font-family:var(--mono);font-size:8px;letter-spacing:.12em}
.status-pill{display:inline-flex;align-items:center;gap:7px;padding:7px 10px;border-radius:8px;border:1px solid var(--line);background:rgba(255,255,255,.025);font-family:var(--mono);font-size:8.5px;letter-spacing:.12em;color:var(--muted);white-space:nowrap}
.status-pill .status-dot{width:5px;height:5px;border-radius:50%;background:var(--dim)}
.status-pill[data-tone="ready"] .status-dot{background:var(--green);box-shadow:0 0 8px var(--green)}
.status-pill[data-tone="live"]{color:var(--cyan);border-color:rgba(104,245,255,.28);background:rgba(104,245,255,.055)}
.status-pill[data-tone="live"] .status-dot{background:var(--cyan);box-shadow:0 0 10px var(--cyan);animation:pulse 1s infinite}
.status-pill[data-tone="ok"]{color:var(--green);border-color:rgba(77,255,176,.22)}
.status-pill[data-tone="ok"] .status-dot{background:var(--green);box-shadow:0 0 8px var(--green)}
.status-pill[data-tone="warn"],.status-pill[data-tone="demo"]{color:var(--amber);border-color:rgba(255,191,92,.24);background:rgba(255,191,92,.05)}
.status-pill[data-tone="warn"] .status-dot,.status-pill[data-tone="demo"] .status-dot{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.status-pill[data-tone="error"]{color:var(--red);border-color:rgba(255,93,122,.25);background:rgba(255,93,122,.05)}
.status-pill[data-tone="error"] .status-dot{background:var(--red);box-shadow:0 0 8px var(--red)}

/* ---------- hero ---------- */
.hero{display:grid;grid-template-columns:minmax(0,1.12fr) minmax(340px,.88fr);gap:32px;align-items:center;padding:46px 0 30px;min-height:390px}
.hero-copy{max-width:720px;animation:rise .8s cubic-bezier(.2,.8,.2,1) both}
.eyebrow{display:flex;align-items:center;gap:10px;font-family:var(--mono);font-size:8.5px;letter-spacing:.18em;color:var(--muted);text-transform:uppercase;margin-bottom:20px}
.eyebrow-line{width:26px;height:1px;background:linear-gradient(90deg,var(--cyan),transparent)}
.eyebrow-tag{padding:3px 6px;border:1px solid rgba(104,245,255,.2);border-radius:4px;color:rgba(104,245,255,.72);font-size:7.5px;letter-spacing:.1em}
.hero h1{font-family:var(--display);font-size:clamp(42px,5vw,76px);line-height:1.02;letter-spacing:-.055em;font-weight:700;margin:0 0 20px}
.grad{background:linear-gradient(100deg,var(--cyan) 0%,#f3ffff 28%,var(--violet) 63%,var(--lime) 105%);background-size:200% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:gradientShift 9s ease infinite}
.hero p{margin:0;max-width:560px;font-size:14px;line-height:1.8;color:var(--muted);letter-spacing:.01em}
.hero-meta{display:flex;gap:34px;margin-top:32px;padding-top:19px;border-top:1px solid var(--line)}
.hero-meta > div{display:flex;flex-direction:column;gap:5px;min-width:0}
.hero-meta b{font-family:var(--display);font-size:19px;font-weight:600;letter-spacing:-.02em;color:#f5f8ff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:220px}
.hero-meta span{font-family:var(--mono);font-size:8px;letter-spacing:.12em;color:var(--dim);text-transform:uppercase}
.hero-visual{display:flex;justify-content:flex-end;animation:rise .9s .1s cubic-bezier(.2,.8,.2,1) both}
.radar-frame{position:relative;width:100%;max-width:440px;aspect-ratio:1;border-radius:50%;padding:10px;background:radial-gradient(circle at 50% 45%, rgba(104,245,255,.035), transparent 62%);}
#radarCanvas{display:block;width:100%;height:100%;border-radius:50%;filter:drop-shadow(0 0 28px rgba(104,245,255,.06))}
.radar-frame::before,.radar-frame::after{content:"";position:absolute;inset:0;border-radius:50%;pointer-events:none}
.radar-frame::before{border:1px solid rgba(104,245,255,.10);box-shadow:inset 0 0 70px rgba(104,245,255,.035)}
.radar-frame::after{inset:7%;border:1px dashed rgba(255,255,255,.07);animation:spin 60s linear infinite}
.radar-center{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);display:flex;flex-direction:column;align-items:center;justify-content:center;width:86px;height:86px;border-radius:50%;background:radial-gradient(circle, rgba(9,13,22,.92), rgba(9,13,22,.55) 66%, transparent 70%);border:1px solid rgba(104,245,255,.16);box-shadow:0 0 36px rgba(104,245,255,.08);pointer-events:none}
.radar-center span{font-family:var(--display);font-size:16px;font-weight:700;letter-spacing:.08em;color:var(--cyan);text-shadow:0 0 18px rgba(104,245,255,.45)}
.radar-center small{margin-top:3px;font-family:var(--mono);font-size:6px;letter-spacing:.18em;color:var(--dim)}
.radar-hud{position:absolute;inset:0;pointer-events:none;font-family:var(--mono);font-size:7.5px;letter-spacing:.14em;color:rgba(141,150,172,.55)}
.radar-hud span{position:absolute}
.radar-hud .h-tl{left:5%;top:12%}
.radar-hud .h-tr{right:4%;top:20%;text-align:right}
.radar-hud .h-bl{left:6%;bottom:19%}
.radar-hud .h-br{right:7%;bottom:10%;text-align:right}
.hud-corner{position:absolute;width:18px;height:18px;border-color:rgba(104,245,255,.22);border-style:solid;pointer-events:none}
.hud-corner.c1{left:12%;top:6%;border-width:1px 0 0 1px}
.hud-corner.c2{right:12%;top:6%;border-width:1px 1px 0 0}
.hud-corner.c3{left:12%;bottom:6%;border-width:0 0 1px 1px}
.hud-corner.c4{right:12%;bottom:6%;border-width:0 1px 1px 0}

/* ---------- kpis ---------- */
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:8px 0 24px;animation:rise .8s .17s cubic-bezier(.2,.8,.2,1) both}
.kpi{position:relative;overflow:hidden;padding:18px 18px 16px;border:1px solid var(--line);border-radius:var(--radius);background:linear-gradient(155deg, rgba(255,255,255,.052), rgba(255,255,255,.015) 55%, rgba(255,255,255,.008));box-shadow:0 18px 50px rgba(0,0,0,.10);transition:transform .25s ease,border-color .25s ease,box-shadow .25s ease}
.kpi::before{content:"";position:absolute;left:18px;right:18px;top:0;height:1px;background:linear-gradient(90deg,transparent,rgba(104,245,255,.4),transparent);opacity:.7}
.kpi:hover{transform:translateY(-3px);border-color:rgba(255,255,255,.14);box-shadow:0 24px 60px rgba(0,0,0,.18)}
.kpi-head{display:flex;align-items:center;justify-content:space-between;font-family:var(--mono);font-size:8.5px;letter-spacing:.12em;color:var(--muted);text-transform:uppercase}
.kpi-code{color:#3d4558}
.kpi-value{margin-top:16px;display:flex;align-items:baseline;gap:5px;font-family:var(--display);font-size:38px;line-height:1;font-weight:600;letter-spacing:-.05em;font-variant-numeric:tabular-nums}
.kpi-value .unit{font-family:var(--mono);font-size:10px;letter-spacing:.04em;color:var(--dim);font-weight:400}
.kpi-foot{margin-top:9px;font-size:10.5px;line-height:1.4;color:var(--dim);min-height:15px}
.meter{margin-top:14px;height:3px;border-radius:3px;background:rgba(255,255,255,.06);overflow:hidden}
.meter span{display:block;height:100%;width:0;border-radius:3px;background:linear-gradient(90deg,var(--cyan),var(--violet));box-shadow:0 0 12px rgba(104,245,255,.45);transition:width .8s cubic-bezier(.2,.8,.2,1)}
.kpi:nth-child(2) .meter span{background:linear-gradient(90deg,var(--violet),var(--pink))}
.kpi:nth-child(3) .meter span{background:linear-gradient(90deg,var(--amber),var(--lime))}
.kpi:nth-child(4) .meter span{background:linear-gradient(90deg,var(--green),var(--cyan))}

/* ---------- workspace ---------- */
.workspace{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(320px,.58fr);gap:14px;align-items:start;animation:rise .8s .24s cubic-bezier(.2,.8,.2,1) both}
.panel{position:relative;border:1px solid var(--line);border-radius:var(--radius);background:linear-gradient(160deg, rgba(14,18,29,.78), rgba(8,11,18,.68));box-shadow:0 24px 80px rgba(0,0,0,.16);backdrop-filter:blur(22px);-webkit-backdrop-filter:blur(22px);overflow:hidden}
.panel::before{content:"";position:absolute;inset:0;pointer-events:none;background:linear-gradient(120deg, rgba(255,255,255,.035), transparent 26%, transparent 70%, rgba(104,245,255,.022));opacity:.7}
.panel-head{position:relative;display:flex;align-items:center;justify-content:space-between;gap:16px;padding:20px 22px;border-bottom:1px solid var(--line);z-index:1}
.panel-eyebrow{font-family:var(--mono);font-size:7.5px;letter-spacing:.18em;color:var(--dim);text-transform:uppercase;margin-bottom:5px}
.panel-head h2{margin:0;font-family:var(--display);font-size:17px;font-weight:600;letter-spacing:-.02em}
.filter-chips{display:flex;flex-wrap:wrap;gap:6px;justify-content:flex-end}
.chip{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--line);background:rgba(255,255,255,.02);color:var(--dim);border-radius:7px;padding:5px 8px;font-family:var(--mono);font-size:8px;letter-spacing:.06em;cursor:pointer;transition:.2s}
.chip b{font-weight:500;color:#596176;font-size:8px}
.chip:hover{color:var(--muted);border-color:rgba(255,255,255,.14)}
.chip.active{color:var(--cyan);border-color:rgba(104,245,255,.28);background:rgba(104,245,255,.06)}
.chip.active b{color:var(--cyan)}
.results-list{position:relative;z-index:1;min-height:210px}
.result-card{border-bottom:1px solid rgba(255,255,255,.055);transition:background .2s ease}
.result-card:last-child{border-bottom:0}
.result-card:hover{background:rgba(255,255,255,.024)}
.result-card.open{background:rgba(255,255,255,.018)}
.result-head{display:grid;grid-template-columns:40px minmax(0,1fr) auto 18px;align-items:center;gap:13px;width:100%;padding:15px 21px;border:0;background:none;text-align:left;cursor:pointer;color:inherit}
.result-head:focus-visible{outline:1px solid rgba(104,245,255,.55);outline-offset:-3px}
.idx{font-family:var(--mono);font-size:9.5px;color:#4d556a;letter-spacing:.08em}
.q{font-size:13px;line-height:1.45;font-weight:600;color:#cfd6e8;min-width:0;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.badges{display:flex;align-items:center;gap:6px;justify-content:flex-end;white-space:nowrap}
.badge{display:inline-flex;align-items:center;gap:5px;padding:4px 7px;border-radius:5px;font-family:var(--mono);font-size:7.5px;letter-spacing:.09em;border:1px solid transparent}
.badge-hit{color:var(--green);background:rgba(77,255,176,.055);border-color:rgba(77,255,176,.18)}
.badge-miss{color:#9aa1b5;background:rgba(255,255,255,.04);border-color:var(--line)}
.badge-error{color:var(--red);background:rgba(255,93,122,.06);border-color:rgba(255,93,122,.2)}
.badge-pending{color:var(--cyan);background:rgba(104,245,255,.05);border-color:rgba(104,245,255,.18)}
.mini-spin{width:6px;height:6px;border-radius:50%;border:1px solid rgba(104,245,255,.28);border-top-color:var(--cyan);animation:spin .75s linear infinite}
.rank-badge{font-family:var(--mono);font-size:7.5px;letter-spacing:.02em;color:var(--dim);background:rgba(255,255,255,.03);border:1px solid var(--line);border-radius:5px;padding:4px 6px}
.chev{position:relative;width:14px;height:14px;color:#555d72;transition:transform .25s ease,color .2s}
.chev::before{content:"";position:absolute;left:3px;top:2px;width:6px;height:6px;border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;transform:rotate(45deg)}
.result-card.open .chev{transform:rotate(180deg);color:var(--cyan)}
.result-body{max-height:0;overflow:hidden;transition:max-height .38s cubic-bezier(.2,.8,.2,1)}
.result-body-inner{padding:0 21px 20px 74px}
.answer-box{padding:14px 15px;border:1px solid var(--line);border-radius:12px;background:rgba(0,0,0,.22);font-size:12px;line-height:1.8;color:#c4ccdd;white-space:normal;word-break:break-word}
.error-box{padding:14px 15px;border:1px solid rgba(255,93,122,.18);border-radius:12px;background:rgba(255,93,122,.045)}
.error-title{font-size:12px;font-weight:700;color:#ff9aab;margin-bottom:5px}
.error-detail{font-size:11px;line-height:1.65;color:#b98a95;word-break:break-word}
.result-meta{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin-top:12px}
.result-meta > div{padding:9px 10px;border:1px solid var(--line);border-radius:8px;background:rgba(255,255,255,.018);min-width:0}
.result-meta span{display:block;font-family:var(--mono);font-size:7px;letter-spacing:.1em;color:#4f576c;text-transform:uppercase;margin-bottom:4px}
.result-meta b{display:block;font-size:10.5px;font-weight:500;color:#b9c1d3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.source-block{margin-top:12px}
.mini-label{display:block;font-family:var(--mono);font-size:7.5px;letter-spacing:.12em;color:#4f576c;text-transform:uppercase;margin-bottom:6px}
.source-cloud{display:flex;flex-wrap:wrap;gap:6px}
.source-chip{display:inline-flex;align-items:center;gap:5px;max-width:100%;padding:5px 7px;border:1px solid var(--line);border-radius:6px;background:rgba(255,255,255,.025);color:#9fa8bd;text-decoration:none;font-family:var(--mono);font-size:8px;transition:.2s}
.source-chip:hover{border-color:rgba(104,245,255,.3);color:var(--cyan);background:rgba(104,245,255,.045)}
.src-dot{width:4px;height:4px;border-radius:50%;background:var(--cyan);opacity:.7}
.src-arrow{color:#596176;font-size:8px}
.skeleton{padding:17px 21px 17px 74px;border-bottom:1px solid rgba(255,255,255,.045)}
.sk-line{height:8px;border-radius:4px;background:linear-gradient(90deg, rgba(255,255,255,.045), rgba(255,255,255,.10), rgba(255,255,255,.045));background-size:200% 100%;animation:shimmer 1.6s linear infinite}
.sk-line + .sk-line{margin-top:8px;width:64%}
.sk-line.short{width:34%}
.no-filter{padding:42px 20px;text-align:center;color:var(--dim);font-family:var(--mono);font-size:9px;letter-spacing:.06em}

/* ---------- insight ---------- */
.insight-panel{min-width:0}
.insight-body{padding:18px 18px 20px;display:flex;flex-direction:column;gap:18px}
.terminal-dot{width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 9px var(--green);animation:pulse 2s infinite}
.terminal{height:238px;overflow-y:auto;padding:12px;border:1px solid rgba(255,255,255,.06);border-radius:11px;background:rgba(0,0,0,.28);font-family:var(--mono);font-size:9px;line-height:1.65}
.term-line{display:flex;gap:7px;align-items:flex-start;padding:2.5px 0;animation:lineIn .24s ease both}
.term-line .t{color:#444c60;flex:0 0 auto}
.term-line .tag{flex:0 0 auto;font-size:7px;letter-spacing:.07em;padding:2px 4px;border-radius:3px;margin-top:1px;background:rgba(255,255,255,.045);color:#7e879c}
.term-line .tag.ok{color:var(--green);background:rgba(77,255,176,.07)}
.term-line .tag.warn{color:var(--amber);background:rgba(255,191,92,.07)}
.term-line .tag.error{color:var(--red);background:rgba(255,93,122,.07)}
.term-line .tag.probe{color:var(--cyan);background:rgba(104,245,255,.07)}
.term-line .msg{color:#8f98ad;word-break:break-word}
.insight-block{display:flex;flex-direction:column;gap:7px}
.block-label{display:flex;align-items:center;gap:7px;font-family:var(--mono);font-size:7.5px;letter-spacing:.14em;color:#4f576c;text-transform:uppercase}
.block-label::after{content:"";height:1px;flex:1;background:linear-gradient(90deg,var(--line),transparent)}
.chip-cloud{display:flex;flex-wrap:wrap;gap:5px}
.alias-chip{padding:5px 7px;border:1px solid rgba(141,123,255,.18);background:rgba(141,123,255,.05);border-radius:6px;color:#b9b0ff;font-size:9px;line-height:1.2}
.ghost-chip{padding:5px 7px;border:1px dashed var(--line);border-radius:6px;color:#4c5366;font-size:9px}
.domain-chip{display:inline-flex;align-items:center;gap:5px;padding:5px 7px;border:1px solid var(--line);border-radius:6px;background:rgba(255,255,255,.02);font-family:var(--mono);font-size:8px;color:#9aa3b8}
.domain-chip b{color:var(--cyan);font-weight:500}
.summary-block pre{margin:0;max-height:170px;overflow:auto;padding:11px;border:1px solid rgba(255,255,255,.055);border-radius:9px;background:rgba(0,0,0,.25);font-family:var(--mono);font-size:7.5px;line-height:1.6;color:#79839a}
.export-row{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:2px}
.export-btn{padding:10px;border:1px solid var(--line);border-radius:9px;background:rgba(255,255,255,.025);color:#aab2c6;font-family:var(--mono);font-size:8.5px;letter-spacing:.12em;cursor:pointer;transition:.2s}
.export-btn:hover{border-color:rgba(104,245,255,.3);color:var(--cyan);background:rgba(104,245,255,.05);box-shadow:0 0 18px rgba(104,245,255,.06)}
.export-btn:disabled{opacity:.4;cursor:not-allowed}

/* ---------- empty / footer / toast ---------- */
.empty-state{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:54px 24px 58px;z-index:1}
.orbit-wrap{position:relative;width:108px;height:108px;margin-bottom:20px;display:grid;place-items:center}
.orbit-core{position:relative;z-index:2;display:grid;place-items:center;width:44px;height:44px;border-radius:50%;border:1px solid rgba(104,245,255,.22);background:radial-gradient(circle, rgba(104,245,255,.12), transparent 70%);color:var(--cyan);font-family:var(--mono);font-size:15px;box-shadow:0 0 30px rgba(104,245,255,.12)}
.orbit-ring{position:absolute;inset:0;border-radius:50%;border:1px solid rgba(255,255,255,.06)}
.orbit-ring.r1{animation:spin 8s linear infinite;border-top-color:rgba(104,245,255,.55);border-right-color:transparent}
.orbit-ring.r2{inset:14px;animation:spin 5.5s linear infinite reverse;border-bottom-color:rgba(141,123,255,.6);border-left-color:transparent}
.orbit-ring::after{content:"";position:absolute;top:-2px;left:50%;width:4px;height:4px;border-radius:50%;background:var(--cyan);box-shadow:0 0 8px var(--cyan)}
.empty-state h3{margin:0 0 8px;font-family:var(--display);font-size:18px;font-weight:600}
.empty-state p{margin:0 0 18px;max-width:380px;font-size:11.5px;line-height:1.75;color:var(--dim)}
.empty-state .ghost-btn{width:auto;padding:9px 14px}
.footer{display:flex;justify-content:space-between;gap:16px;padding:26px 2px 0;font-family:var(--mono);font-size:7.5px;letter-spacing:.12em;color:#3f4657;text-transform:uppercase}
.toast{position:fixed;right:22px;bottom:22px;z-index:100;display:flex;align-items:flex-start;gap:9px;max-width:360px;padding:12px 14px;border:1px solid var(--line);border-radius:11px;background:rgba(10,14,22,.94);box-shadow:0 18px 50px rgba(0,0,0,.35);backdrop-filter:blur(18px);font-size:11px;line-height:1.55;color:#c6cede;opacity:0;transform:translateY(12px);pointer-events:none;transition:opacity .25s ease,transform .25s ease}
.toast.show{opacity:1;transform:translateY(0)}
.toast::before{content:"";width:5px;height:5px;border-radius:50%;margin-top:6px;flex:0 0 auto;background:var(--cyan);box-shadow:0 0 8px var(--cyan)}
.toast.error{border-color:rgba(255,93,122,.28)}
.toast.error::before{background:var(--red);box-shadow:0 0 8px var(--red)}
.toast.warn{border-color:rgba(255,191,92,.25)}
.toast.warn::before{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.toast.ok::before{background:var(--green);box-shadow:0 0 8px var(--green)}

/* ---------- motion ---------- */
@keyframes drift{0%{transform:translate3d(0,0,0) scale(1)}100%{transform:translate3d(34px,26px,0) scale(1.08)}}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.45;transform:scale(.8)}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes sheen{0%,28%{left:-55%}58%,100%{left:125%}}
@keyframes shimmer{0%{background-position:180% 0}100%{background-position:-180% 0}}
@keyframes lineIn{from{opacity:0;transform:translateY(3px)}to{opacity:1;transform:none}}
@keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
@keyframes gradientShift{0%,100%{background-position:0% 50%}50%{background-position:100% 50%}}

/* ---------- responsive ---------- */
@media (max-width:1260px){
  .main{padding:0 28px 38px}
  .kpis{grid-template-columns:repeat(2,minmax(0,1fr))}
  .workspace{grid-template-columns:minmax(0,1fr)}
  .insight-panel{display:block}
  .insight-body{display:grid;grid-template-columns:1.1fr .9fr;align-items:start}
  .terminal{height:210px}
  .summary-block{grid-column:1/-1}
  .export-row{grid-column:1/-1}
}
@media (max-width:1080px){
  .shell{grid-template-columns:1fr}
  .sidebar{position:relative;height:auto;padding:20px 22px 22px;border-right:0;border-bottom:1px solid var(--line)}
  .sidebar::after{display:none}
  .side-scroll{max-height:none;overflow:visible}
  .side-bottom{position:relative}
  .brand-lockup{max-width:360px}
  .hero{grid-template-columns:1fr;padding-top:26px}
  .hero-visual{justify-content:center}
  .radar-frame{max-width:380px}
  .topbar{position:relative;top:auto}
}
@media (max-width:720px){
  .main{padding:0 16px 30px}
  .sidebar{padding:18px 16px 18px}
  .hero{padding-top:22px;min-height:0;gap:20px}
  .hero h1{font-size:44px}
  .hero p{font-size:13px}
  .hero-meta{gap:20px;flex-wrap:wrap}
  .hero-meta b{font-size:17px;max-width:150px}
  .kpis{grid-template-columns:1fr 1fr;gap:8px}
  .kpi{padding:14px 14px 13px;border-radius:16px}
  .kpi-value{font-size:30px}
  .panel-head{align-items:flex-start;flex-direction:column;gap:11px;padding:17px 16px}
  .filter-chips{justify-content:flex-start}
  .result-head{grid-template-columns:28px minmax(0,1fr) 16px;gap:9px;padding:14px 15px}
  .badges{grid-column:2;grid-row:2;justify-content:flex-start;margin-top:-3px}
  .result-body-inner{padding:0 15px 16px 15px}
  .result-meta{grid-template-columns:1fr 1fr}
  .insight-body{display:flex}
  .footer{flex-direction:column;gap:6px}
  .toast{left:16px;right:16px;bottom:16px;max-width:none}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:.001ms !important;animation-iteration-count:1 !important;scroll-behavior:auto !important;transition-duration:.001ms !important}
}
</style>
</head>
<body>
<canvas id="fx" aria-hidden="true"></canvas>
<div class="aurora aurora-a" aria-hidden="true"></div>
<div class="aurora aurora-b" aria-hidden="true"></div>
<div class="aurora aurora-c" aria-hidden="true"></div>
<div class="cursor-glow" id="cursorGlow" aria-hidden="true"></div>

<div class="shell">
  <aside class="sidebar">
    <div class="brand-lockup">
      <div class="logo-mark" aria-hidden="true">
        <svg viewBox="0 0 48 48" fill="none">
          <circle cx="24" cy="24" r="18.5" stroke="currentColor" stroke-opacity=".28"/>
          <circle cx="24" cy="24" r="11.5" stroke="currentColor" stroke-opacity=".5"/>
          <path d="M24 5.5v37M5.5 24h37" stroke="currentColor" stroke-opacity=".16"/>
          <circle cx="24" cy="24" r="4" fill="currentColor"/>
          <path d="M24 5.5a18.5 18.5 0 0 1 16 9.3" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
        </svg>
      </div>
      <div>
        <div class="logo-name">GEO<span>//</span>PROBE</div>
        <div class="logo-sub">LOCAL VISIBILITY ENGINE</div>
      </div>
    </div>

    <div class="side-status">
      <span class="live-dot"></span>
      <span>LOCAL NODE</span>
      <span class="side-status-right">v2.0</span>
    </div>

    <div class="side-scroll">
      <section class="side-section">
        <div class="sec-head"><span class="sec-no">01</span><span>品牌身份</span></div>
        <div class="field">
          <label for="brand">品牌名 <span class="req">*</span></label>
          <input id="brand" type="text" placeholder="例：屿森男士发型设计" autocomplete="off">
        </div>
        <div class="field">
          <label for="aliases">品牌别名 <span class="hint">逗号分隔</span></label>
          <input id="aliases" type="text" placeholder="例：屿森男士发型,屿森抚琴店" autocomplete="off">
        </div>
      </section>

      <section class="side-section">
        <div class="sec-head"><span class="sec-no">02</span><span>探测问句</span><span class="count-chip" id="questionCount">0</span></div>
        <div class="field">
          <label for="questions">本地问句 <span class="hint">每行一条</span></label>
          <textarea id="questions" spellcheck="false" placeholder="每行填写一条本地问句"></textarea>
        </div>
        <div class="inline-actions">
          <button class="text-btn" id="resetQuestions" type="button">恢复默认</button>
          <button class="text-btn" id="clearQuestions" type="button">清空</button>
        </div>
      </section>

      <section class="side-section">
        <div class="sec-head"><span class="sec-no">03</span><span>模型接入</span><span class="lock-chip">SESSION ONLY</span></div>
        <div class="field">
          <label for="presetSelect">接入预设</label>
          <select id="presetSelect"></select>
        </div>
        <div class="field">
          <label for="apiKey">API Key <span class="req">*</span></label>
          <div class="input-wrap">
            <input id="apiKey" type="password" placeholder="sk-..." autocomplete="off">
            <button id="toggleKey" class="icon-btn" type="button" aria-label="显示密钥" aria-pressed="false">◉</button>
          </div>
        </div>
        <div class="field">
          <label for="baseUrl">Base URL</label>
          <input id="baseUrl" type="text" placeholder="https://api.deepseek.com" autocomplete="off">
        </div>
        <div class="field">
          <label for="model">模型 / 接入点 ID</label>
          <input id="model" type="text" placeholder="deepseek-chat" autocomplete="off">
        </div>
        <div class="field-row">
          <div class="field">
            <label for="timeout">超时 / 秒</label>
            <input id="timeout" type="number" min="10" max="180" step="10" value="60">
          </div>
          <div class="field">
            <label for="temperature">温度</label>
            <input id="temperature" type="number" min="0" max="2" step="0.1" value="0.2">
          </div>
        </div>
        <button id="testBtn" class="ghost-btn" type="button"><span class="btn-dot"></span><span id="testBtnText">测试连接</span></button>
        <div id="testStatus" class="test-status" role="status" aria-live="polite"></div>
      </section>
    </div>

    <div class="side-bottom">
      <div class="vault-note">
        <svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><rect x="3" y="7" width="10" height="7" rx="2" stroke="currentColor"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" stroke="currentColor"/></svg>
        <span>Key 仅存于本机服务进程内存，不写盘、不回传。</span>
      </div>
      <button id="runBtn" class="run-btn" type="button">
        <span id="runLabel">RUN PROBE</span>
        <span class="run-arrow" id="runArrow">↗</span>
      </button>
      <div class="side-foot"><span>LOCAL-FIRST</span><span>NO CLOUD STORAGE</span></div>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="kicker">
        <span class="pulse-dot"></span>
        <span>GEO / LOCAL PROBE</span>
        <span class="sep">/</span>
        <span id="clock">--:--:--</span>
      </div>
      <div class="top-right">
        <span class="demo-badge" id="demoBadge" hidden>DEMO DATA</span>
        <button class="top-btn" id="demoBtn" type="button">演示</button>
        <span class="status-pill" id="globalStatus" data-tone="ready" role="status" aria-live="polite"><span class="status-dot"></span>READY</span>
      </div>
    </header>

    <section class="hero">
      <div class="hero-copy">
        <div class="eyebrow">
          <span class="eyebrow-line"></span>
          <span>AI SEARCH VISIBILITY INTELLIGENCE</span>
          <span class="eyebrow-tag">v2.0</span>
        </div>
        <h1>让品牌在 AI<br>的回答里 <span class="grad">被看见。</span></h1>
        <p>输入本地问句，观察主流大模型如何推荐你的门店。提及、首提句位、引用来源，一次探测全部呈现。</p>
        <div class="hero-meta">
          <div><b id="heroQuestions">5</b><span>问句待探测</span></div>
          <div><b id="heroModel">—</b><span>当前模型</span></div>
          <div><b>0</b><span>数据上传</span></div>
        </div>
      </div>
      <div class="hero-visual">
        <div class="radar-frame">
          <canvas id="radarCanvas" aria-hidden="true"></canvas>
          <div class="radar-center"><span>GEO</span><small>VISIBILITY</small></div>
          <div class="radar-hud">
            <span class="h-tl">SIGNAL / 01</span>
            <span class="h-tr">SCAN 360°</span>
            <span class="h-bl">MENTION · RANK · SOURCE</span>
            <span class="h-br">LOCAL / ENCRYPTED</span>
          </div>
          <span class="hud-corner c1"></span><span class="hud-corner c2"></span><span class="hud-corner c3"></span><span class="hud-corner c4"></span>
        </div>
      </div>
    </section>

    <section class="kpis">
      <article class="kpi">
        <div class="kpi-head"><span>AI 提及率</span><span class="kpi-code">01</span></div>
        <div class="kpi-value"><span id="kpiRate" data-value="0">0</span><span class="unit">%</span></div>
        <div class="kpi-foot" id="kpiRateFoot">等待探测</div>
        <div class="meter"><span id="kpiRateBar"></span></div>
      </article>
      <article class="kpi">
        <div class="kpi-head"><span>已处理问句</span><span class="kpi-code">02</span></div>
        <div class="kpi-value"><span id="kpiProcessed" data-value="0">0</span><span class="unit">/ <span id="kpiTotal">0</span></span></div>
        <div class="kpi-foot" id="kpiProcessedFoot">尚未开始</div>
        <div class="meter"><span id="kpiProcessedBar"></span></div>
      </article>
      <article class="kpi">
        <div class="kpi-head"><span>平均首提句位</span><span class="kpi-code">03</span></div>
        <div class="kpi-value"><span id="kpiRank">—</span><span class="unit">句</span></div>
        <div class="kpi-foot" id="kpiRankFoot">越低越靠前</div>
        <div class="meter"><span id="kpiRankBar"></span></div>
      </article>
      <article class="kpi">
        <div class="kpi-head"><span>引用来源</span><span class="kpi-code">04</span></div>
        <div class="kpi-value"><span id="kpiSources" data-value="0">0</span><span class="unit">个</span></div>
        <div class="kpi-foot" id="kpiSourcesFoot">等待来源信号</div>
        <div class="meter"><span id="kpiSourcesBar"></span></div>
      </article>
    </section>

    <section class="workspace">
      <div class="panel results-panel">
        <div class="panel-head">
          <div>
            <div class="panel-eyebrow">PROBE MATRIX</div>
            <h2>探测矩阵</h2>
          </div>
          <div class="filter-chips" id="filterChips">
            <button class="chip active" data-filter="all" type="button">全部 <b id="cntAll">0</b></button>
            <button class="chip" data-filter="hit" type="button">命中 <b id="cntHit">0</b></button>
            <button class="chip" data-filter="miss" type="button">未命中 <b id="cntMiss">0</b></button>
            <button class="chip" data-filter="error" type="button">异常 <b id="cntError">0</b></button>
          </div>
        </div>
        <div class="results-list" id="resultsList"></div>
        <div class="empty-state" id="emptyState">
          <div class="orbit-wrap">
            <span class="orbit-ring r1"></span>
            <span class="orbit-ring r2"></span>
            <span class="orbit-core">◎</span>
          </div>
          <h3>雷达待命</h3>
          <p>左侧填好品牌、问句与 API，点击 <b>RUN PROBE</b> 开始。<br>没有 Key？先载入演示数据看界面。</p>
          <button class="ghost-btn" id="emptyDemo" type="button"><span class="btn-dot"></span>载入演示数据</button>
        </div>
      </div>

      <aside class="panel insight-panel">
        <div class="panel-head">
          <div>
            <div class="panel-eyebrow">LIVE SIGNAL</div>
            <h2>实时信号</h2>
          </div>
          <span class="terminal-dot"></span>
        </div>
        <div class="insight-body">
          <div class="terminal" id="terminal" aria-live="polite"></div>
          <div class="insight-block">
            <div class="block-label">品牌画像</div>
            <div class="chip-cloud" id="aliasChips"><span class="ghost-chip">等待配置</span></div>
          </div>
          <div class="insight-block">
            <div class="block-label">来源域名</div>
            <div class="source-cloud" id="sourceList"><span class="ghost-chip">暂无来源</span></div>
          </div>
          <div class="insight-block summary-block">
            <div class="block-label">运行摘要</div>
            <pre id="summaryJson">{ }</pre>
          </div>
          <div class="export-row">
            <button class="export-btn" id="exportCsv" type="button">导出 CSV</button>
            <button class="export-btn" id="exportXlsx" type="button">导出 XLSX</button>
          </div>
        </div>
      </aside>
    </section>

    <footer class="footer">
      <span>GEO LOCAL PROBE · 本地优先</span>
      <span>LITERAL BRAND MATCH · 结果需人工复核</span>
    </footer>
  </main>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"></div>

<script>
(() => {
  "use strict";

  const STORAGE_KEY = "geo_probe_config_v2";
  const FALLBACK_QUESTIONS = [
    "金牛区抚琴附近男士理发哪家好？",
    "九里堤附近理发店推荐，剪男生发型靠谱的",
    "成都金牛区男士纹理烫哪家店做得好？",
    "抚琴地铁站附近有没有口碑好的理发店？",
    "金牛区性价比高的男士理发店推荐一下"
  ];
  const FALLBACK_PRESETS = [
    {name:"DeepSeek", base_url:"https://api.deepseek.com", model:"deepseek-flash"},
    {name:"Kimi（月之暗面）", base_url:"https://api.moonshot.cn/v1", model:"moonshot-v1-8k"},
    {name:"自定义 OpenAI 兼容接口", base_url:"", model:""}
  ];

  const state = {
    meta: {presets: FALLBACK_PRESETS, default_questions: FALLBACK_QUESTIONS},
    results: [],
    summary: null,
    total: 0,
    running: false,
    demo: false,
    filter: "all",
    startedAt: 0
  };

  const el = {};
  let toastTimer = null;
  let clockTimer = null;

  document.addEventListener("DOMContentLoaded", init);

  async function init() {
    cacheEls();
    bindEvents();
    startClock();
    initFx();
    initRadar();
    setStatus("READY", "ready");

    try {
      const response = await fetch("/api/meta", {cache: "no-store"});
      if (response.ok) {
        const meta = await response.json();
        if (meta && Array.isArray(meta.presets)) state.meta = meta;
      }
    } catch (error) {
      // 离线打开 HTML 时仍然可以用静态默认值预览界面
    }

    const saved = readSavedConfig();
    populatePresets(saved && saved.preset !== undefined ? saved.preset : 0);
    if (saved) restoreConfig(saved);
    if (!el.questions.value.trim()) {
      el.questions.value = (state.meta.default_questions || FALLBACK_QUESTIONS).join("\n");
    }
    if (!el.baseUrl.value.trim() || !el.model.value.trim()) {
      applyPreset(Number(el.presetSelect.value) || 0, true);
    }

    updateQuestionCount();
    updateHero();
    renderAll();
    logLine("本地节点就绪 · 等待探测指令", "info");
    setStatus("READY", "ready");

    if (new URLSearchParams(location.search).get("demo") === "1") {
      setTimeout(loadDemo, 250);
    }
  }

  function cacheEls() {
    [
      "brand","aliases","questions","questionCount","presetSelect","apiKey","toggleKey",
      "baseUrl","model","timeout","temperature","testBtn","testBtnText","testStatus",
      "runBtn","runLabel","runArrow","resetQuestions","clearQuestions","demoBtn","demoBadge",
      "globalStatus","clock","heroQuestions","heroModel","kpiRate","kpiRateFoot","kpiRateBar",
      "kpiProcessed","kpiTotal","kpiProcessedFoot","kpiProcessedBar","kpiRank","kpiRankFoot",
      "kpiRankBar","kpiSources","kpiSourcesFoot","kpiSourcesBar","filterChips","resultsList",
      "cntAll","cntHit","cntMiss","cntError",
      "emptyState","terminal","aliasChips","sourceList","summaryJson","exportCsv","exportXlsx",
      "toast","emptyDemo","cursorGlow"
    ].forEach(id => { el[id] = document.getElementById(id); });
  }

  function bindEvents() {
    ["brand","aliases","questions","baseUrl","model","timeout","temperature"].forEach(id => {
      el[id].addEventListener("input", () => {
        if (id === "questions") updateQuestionCount();
        if (id === "baseUrl" || id === "model") updateHero();
        saveConfig();
      });
    });
    el.presetSelect.addEventListener("change", () => {
      applyPreset(Number(el.presetSelect.value) || 0, true);
      saveConfig();
    });
    el.toggleKey.addEventListener("click", toggleKey);
    el.testBtn.addEventListener("click", testConnection);
    el.runBtn.addEventListener("click", runProbe);
    el.resetQuestions.addEventListener("click", () => {
      el.questions.value = (state.meta.default_questions || FALLBACK_QUESTIONS).join("\n");
      updateQuestionCount();
      saveConfig();
      toast("已恢复默认问句", "info");
    });
    el.clearQuestions.addEventListener("click", () => {
      el.questions.value = "";
      updateQuestionCount();
      saveConfig();
      el.questions.focus();
    });
    el.demoBtn.addEventListener("click", loadDemo);
    el.emptyDemo.addEventListener("click", loadDemo);
    el.filterChips.addEventListener("click", event => {
      const button = event.target.closest(".chip");
      if (!button) return;
      state.filter = button.dataset.filter || "all";
      [...el.filterChips.querySelectorAll(".chip")].forEach(chip => {
        chip.classList.toggle("active", chip === button);
      });
      renderResults();
    });
    el.resultsList.addEventListener("click", event => {
      const head = event.target.closest(".result-head");
      if (!head) return;
      const card = head.closest(".result-card");
      if (!card || card.classList.contains("pending")) return;
      toggleCard(card, head);
    });
    el.exportCsv.addEventListener("click", () => exportFile("csv"));
    el.exportXlsx.addEventListener("click", () => exportFile("xlsx"));
    document.addEventListener("keydown", event => {
      if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        event.preventDefault();
        runProbe();
      }
    });
    document.addEventListener("pointermove", event => {
      if (!el.cursorGlow) return;
      document.body.classList.add("has-pointer");
      el.cursorGlow.style.transform = "translate(" + event.clientX + "px," + event.clientY + "px) translate(-50%,-50%)";
    });
    document.addEventListener("pointerleave", () => document.body.classList.remove("has-pointer"));
  }

  function readSavedConfig() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (error) {
      return null;
    }
  }

  function saveConfig() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({
        brand: el.brand.value,
        aliases: el.aliases.value,
        questions: el.questions.value,
        preset: el.presetSelect.value,
        baseUrl: el.baseUrl.value,
        model: el.model.value,
        timeout: el.timeout.value,
        temperature: el.temperature.value
      }));
    } catch (error) {
      // 隐私模式下 localStorage 可能不可用，不影响探测
    }
  }

  function restoreConfig(saved) {
    if (!saved || typeof saved !== "object") return;
    if (saved.brand != null) el.brand.value = saved.brand;
    if (saved.aliases != null) el.aliases.value = saved.aliases;
    if (saved.questions != null) el.questions.value = saved.questions;
    if (saved.baseUrl != null) el.baseUrl.value = saved.baseUrl;
    if (saved.model != null) el.model.value = saved.model;
    if (saved.timeout != null) el.timeout.value = saved.timeout;
    if (saved.temperature != null) el.temperature.value = saved.temperature;
  }

  function populatePresets(selectedIndex) {
    const presets = state.meta.presets && state.meta.presets.length ? state.meta.presets : FALLBACK_PRESETS;
    el.presetSelect.innerHTML = presets.map((preset, index) =>
      '<option value="' + index + '">' + esc(preset.name) + "</option>"
    ).join("");
    const index = Math.max(0, Math.min(presets.length - 1, Number(selectedIndex) || 0));
    el.presetSelect.value = String(index);
  }

  function applyPreset(index, force) {
    const presets = state.meta.presets && state.meta.presets.length ? state.meta.presets : FALLBACK_PRESETS;
    const preset = presets[index];
    if (!preset) return;
    if (force || !el.baseUrl.value.trim()) el.baseUrl.value = preset.base_url || "";
    if (force || !el.model.value.trim()) el.model.value = preset.model || "";
    updateHero();
  }

  function parseQuestions() {
    return el.questions.value.split(/\r?\n/).map(item => item.trim()).filter(Boolean);
  }

  function updateQuestionCount() {
    const count = parseQuestions().length;
    el.questionCount.textContent = String(count);
    el.heroQuestions.textContent = String(count);
    el.questionCount.style.color = count > 30 ? "var(--red)" : "";
  }

  function updateHero() {
    el.heroModel.textContent = el.model.value.trim() || "—";
    el.heroModel.title = el.model.value.trim();
  }

  function readConfig() {
    return {
      brand: el.brand.value.trim(),
      aliases: el.aliases.value.trim(),
      questions: parseQuestions(),
      api_key: el.apiKey.value.trim(),
      base_url: el.baseUrl.value.trim(),
      model: el.model.value.trim(),
      timeout: Math.max(10, Math.min(180, parseInt(el.timeout.value || "60", 10) || 60)),
      temperature: Math.max(0, Math.min(2, parseFloat(el.temperature.value || "0.2") || 0.2))
    };
  }

  function validateConfig(cfg) {
    if (!cfg.brand) return {message: "请先填写品牌名。", focus: el.brand};
    if (!cfg.questions.length) return {message: "至少填写一条本地问句。", focus: el.questions};
    if (cfg.questions.length > 30) return {message: "一次最多探测 30 条问句。", focus: el.questions};
    if (!cfg.api_key) return {message: "请先填写 API Key。", focus: el.apiKey};
    if (!cfg.base_url) return {message: "请填写 Base URL。", focus: el.baseUrl};
    if (!cfg.model) return {message: "请填写模型名或接入点 ID。", focus: el.model};
    return null;
  }

  async function testConnection() {
    const cfg = readConfig();
    if (!cfg.api_key) return toast("先填 API Key，再测试连接。", "warn");
    if (!cfg.base_url) return toast("先填 Base URL。", "warn");
    if (!cfg.model) return toast("先填模型名。", "warn");

    el.testBtn.disabled = true;
    el.testBtn.classList.remove("ok", "error");
    el.testBtn.classList.add("testing");
    el.testBtnText.textContent = "测试中…";
    el.testStatus.className = "test-status testing";
    el.testStatus.textContent = "正在握手 · " + cfg.model;

    try {
      const response = await fetch("/api/test", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(cfg)
      });
      const data = await response.json();
      if (!response.ok) {
        throw new Error((data.error && (data.error.detail || data.error.title)) || "请求被拒绝");
      }
      if (data.ok) {
        el.testBtn.classList.remove("testing");
        el.testBtn.classList.add("ok");
        el.testBtnText.textContent = "连接正常";
        el.testStatus.className = "test-status ok";
        el.testStatus.textContent = "握手成功 · " + data.latency_ms + "ms · " + (data.reply || "OK");
        logLine("连接测试通过 · " + data.latency_ms + "ms", "ok");
        toast("连接正常，可以开始探测。", "ok");
      } else {
        const error = data.error || {};
        el.testBtn.classList.remove("testing");
        el.testBtn.classList.add("error");
        el.testBtnText.textContent = "连接失败";
        el.testStatus.className = "test-status error";
        el.testStatus.textContent = (error.title || "连接失败") + " · " + (error.detail || "");
        logLine((error.title || "连接失败") + " · " + (error.detail || ""), "error");
        toast(error.title || "连接失败", "error");
      }
    } catch (error) {
      el.testBtn.classList.remove("testing");
      el.testBtn.classList.add("error");
      el.testBtnText.textContent = "连接失败";
      el.testStatus.className = "test-status error";
      el.testStatus.textContent = error.message || "请求失败";
      logLine(error.message || "连接测试失败", "error");
      toast(error.message || "连接测试失败", "error");
    } finally {
      setTimeout(() => {
        el.testBtn.disabled = false;
        el.testBtn.classList.remove("testing");
      }, 350);
    }
  }

  function toggleKey() {
    const show = el.apiKey.type === "password";
    el.apiKey.type = show ? "text" : "password";
    el.toggleKey.classList.toggle("on", show);
    el.toggleKey.setAttribute("aria-pressed", show ? "true" : "false");
    el.toggleKey.setAttribute("aria-label", show ? "隐藏密钥" : "显示密钥");
    el.toggleKey.textContent = show ? "◌" : "◉";
  }

  async function runProbe() {
    if (state.running) return;
    const cfg = readConfig();
    const problem = validateConfig(cfg);
    if (problem) {
      toast(problem.message, "warn");
      if (problem.focus) problem.focus.focus();
      return;
    }

    state.demo = false;
    el.demoBadge.hidden = true;
    state.results = cfg.questions.map((question, index) => ({
      index: index + 1,
      question,
      pending: true,
      ok: true,
      mentioned: false
    }));
    state.summary = null;
    state.total = cfg.questions.length;
    state.startedAt = performance.now();
    state.filter = "all";
    [...el.filterChips.querySelectorAll(".chip")].forEach(chip => {
      chip.classList.toggle("active", chip.dataset.filter === "all");
    });
    clearTerminal();
    logLine("启动探测 · " + cfg.questions.length + " 条问句 · " + cfg.model, "probe");
    renderAll();
    setRunning(true);
    setStatus("LIVE", "live");

    try {
      const response = await fetch("/api/probe/stream", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(cfg)
      });
      if (!response.ok) {
        let message = "请求被拒绝";
        try {
          const data = await response.json();
          message = (data.error && (data.error.title || data.error.detail)) || message;
        } catch (error) {}
        throw new Error(message);
      }
      await consumeStream(response);
    } catch (error) {
      setRunning(false);
      setStatus("ERROR", "error");
      const message = error.message || "探测失败";
      toast(message, "error");
      logLine(message, "error");
      state.results = state.results.map(item => item.pending ? {
        ...item,
        pending: false,
        ok: false,
        status: "error",
        error: {title: "请求中断", detail: message}
      } : item);
      renderAll();
    }
  }

  async function consumeStream(response) {
    if (!response.body) {
      const text = await response.text();
      text.split(/\n\n/).forEach(handleEventChunk);
      return;
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream: true});
      let split;
      while ((split = buffer.indexOf("\n\n")) >= 0) {
        const chunk = buffer.slice(0, split);
        buffer = buffer.slice(split + 2);
        handleEventChunk(chunk);
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) handleEventChunk(buffer);
  }

  function handleEventChunk(chunk) {
    if (!chunk.trim()) return;
    let event = "message";
    const dataLines = [];
    chunk.split(/\r?\n/).forEach(line => {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    });
    if (!dataLines.length) return;
    let data;
    try {
      data = JSON.parse(dataLines.join("\n"));
    } catch (error) {
      return;
    }
    handleServerEvent(event, data);
  }

  function handleServerEvent(event, data) {
    if (event === "start") {
      state.total = data.total || state.total;
      logLine("雷达锁定 · " + (data.brand || "品牌") + " · " + (data.model || ""), "ok");
      return;
    }
    if (event === "progress") {
      logLine("Q" + pad(data.index) + " " + data.question, "probe");
      return;
    }
    if (event === "result") {
      applyResult(data);
      return;
    }
    if (event === "summary") {
      state.summary = data;
      renderSummary();
      return;
    }
    if (event === "done") {
      setRunning(false);
      const ok = !!data.ok;
      setStatus(ok ? "COMPLETE" : "ATTENTION", ok ? "ok" : "warn");
      logLine(ok
        ? "探测完成 · " + data.processed + "/" + data.total + " · " + Math.round((data.elapsed_ms || 0) / 100) / 10 + "s"
        : "探测中止 · " + data.processed + "/" + data.total, ok ? "ok" : "warn");
      if (data.fatal) {
        toast(data.fatal.title || "探测中止", "error");
      } else if (ok) {
        toast("探测完成，结果已生成。", "ok");
      }
      return;
    }
    if (event === "error") {
      toast(data.title || "服务异常", "error");
      logLine((data.title || "服务异常") + " · " + (data.detail || ""), "error");
    }
  }

  function applyResult(result) {
    const index = state.results.findIndex(item => item.index === result.index);
    if (index >= 0) state.results[index] = result;
    else state.results.push(result);
    renderResults();
    renderKpis();
    renderSummary();
    if (result.ok && result.mentioned) {
      logLine("命中 · 首提第 " + (result.first_sentence || "?") + " 句 · " + ((result.found_terms || []).join(" / ") || "品牌词"), "ok");
    } else if (result.ok) {
      logLine("未提及目标品牌", "warn");
    } else {
      const error = result.error || {};
      logLine((error.title || "调用失败") + " · " + (error.detail || ""), "error");
    }
  }

  function setRunning(running) {
    state.running = running;
    el.runBtn.disabled = running;
    el.runBtn.classList.toggle("loading", running);
    el.runLabel.textContent = running ? "PROBING…" : "RUN PROBE";
    el.runArrow.textContent = running ? "◌" : "↗";
    el.runBtn.setAttribute("aria-busy", running ? "true" : "false");
  }

  function setStatus(text, tone) {
    el.globalStatus.dataset.tone = tone || "ready";
    el.globalStatus.innerHTML = '<span class="status-dot"></span>' + esc(text);
  }

  function renderAll() {
    renderResults();
    renderKpis();
    renderSummary();
    updateHero();
  }

  function renderResults() {
    const list = el.resultsList;
    if (!state.results.length) {
      list.innerHTML = "";
      el.emptyState.hidden = false;
      updateCounts();
      return;
    }
    el.emptyState.hidden = true;
    const filtered = state.results.filter(item => {
      if (state.filter === "all") return true;
      if (item.pending) return false;
      if (state.filter === "hit") return item.ok && item.mentioned;
      if (state.filter === "miss") return item.ok && !item.mentioned;
      if (state.filter === "error") return !item.ok;
      return true;
    });
    if (!filtered.length) {
      list.innerHTML = '<div class="no-filter">当前筛选下没有结果</div>';
    } else {
      list.innerHTML = filtered.map(resultCard).join("");
    }
    updateCounts();
  }

  function resultCard(item) {
    if (item.pending) {
      return '<article class="result-card pending">' +
        '<div class="result-head" aria-disabled="true">' +
          '<span class="idx">' + pad(item.index) + '</span>' +
          '<span class="q">' + esc(item.question) + '</span>' +
          '<span class="badges"><span class="badge badge-pending"><span class="mini-spin"></span>PROBING</span></span>' +
          '<span class="chev"></span>' +
        '</div>' +
        '<div class="skeleton"><div class="sk-line"></div><div class="sk-line"></div></div>' +
      '</article>';
    }

    const statusBadge = item.ok
      ? (item.mentioned
        ? '<span class="badge badge-hit">MENTIONED</span>'
        : '<span class="badge badge-miss">MISSED</span>')
      : '<span class="badge badge-error">ERROR</span>';
    const rankBadge = item.ok && item.mentioned && item.first_sentence
      ? '<span class="rank-badge">第 ' + esc(item.first_sentence) + ' 句</span>'
      : "";

    let body;
    if (item.ok) {
      const answer = item.answer
        ? esc(item.answer).replace(/\n/g, "<br>")
        : "（模型返回空内容）";
      const sources = (item.sources || []).length
        ? '<div class="source-block"><span class="mini-label">引用来源</span><div class="source-cloud">' +
          item.sources.map(sourceChip).join("") + "</div></div>"
        : "";
      body = '<div class="answer-box">' + answer + "</div>" +
        '<div class="result-meta">' +
          '<div><span>命中词</span><b title="' + escAttr((item.found_terms || []).join("、")) + '">' + esc((item.found_terms || []).join("、") || "—") + "</b></div>" +
          '<div><span>提及次数</span><b>' + esc(item.mention_count || 0) + "</b></div>" +
          '<div><span>耗时</span><b>' + esc(item.latency_ms || 0) + " ms</b></div>" +
          '<div><span>状态</span><b>成功</b></div>' +
        "</div>" + sources;
    } else {
      const error = item.error || {};
      body = '<div class="error-box"><div class="error-title">' + esc(error.title || "调用失败") + "</div>" +
        '<div class="error-detail">' + esc(error.detail || "未知错误") + "</div></div>";
    }

    const className = item.ok ? (item.mentioned ? "hit" : "miss") : "fail";
    return '<article class="result-card ' + className + '" data-index="' + item.index + '">' +
      '<button class="result-head" type="button" aria-expanded="false">' +
        '<span class="idx">' + pad(item.index) + "</span>" +
        '<span class="q">' + esc(item.question) + "</span>" +
        '<span class="badges">' + statusBadge + rankBadge + "</span>" +
        '<span class="chev"></span>' +
      "</button>" +
      '<div class="result-body"><div class="result-body-inner">' + body + "</div></div>" +
    "</article>";
  }

  function sourceChip(url) {
    let label = url;
    try { label = new URL(url).hostname.replace(/^www\./, ""); } catch (error) {}
    return '<a class="source-chip" href="' + escAttr(url) + '" target="_blank" rel="noopener noreferrer">' +
      '<span class="src-dot"></span>' + esc(label) + '<span class="src-arrow">↗</span></a>';
  }

  function toggleCard(card, head) {
    const body = card.querySelector(".result-body");
    if (!body) return;
    const open = card.classList.toggle("open");
    head.setAttribute("aria-expanded", open ? "true" : "false");
    body.style.maxHeight = open ? body.scrollHeight + "px" : "0px";
  }

  function updateCounts() {
    const all = state.results.length;
    const hit = state.results.filter(item => !item.pending && item.ok && item.mentioned).length;
    const miss = state.results.filter(item => !item.pending && item.ok && !item.mentioned).length;
    const error = state.results.filter(item => !item.pending && !item.ok).length;
    el.cntAll.textContent = String(all);
    el.cntHit.textContent = String(hit);
    el.cntMiss.textContent = String(miss);
    el.cntError.textContent = String(error);
  }

  function renderKpis() {
    const done = state.results.filter(item => !item.pending);
    const mentioned = done.filter(item => item.mentioned);
    const summary = state.summary;
    const total = state.total || state.results.length || 0;
    const rate = summary && summary.mention_rate != null
      ? Number(summary.mention_rate) * 100
      : (total ? mentioned.length / total * 100 : 0);
    const processed = summary && summary.processed_count != null ? summary.processed_count : done.length;
    const avgRank = summary && summary.avg_first_sentence != null
      ? Number(summary.avg_first_sentence)
      : average(mentioned.map(item => item.first_sentence).filter(value => typeof value === "number"));
    const sources = summary && summary.source_count != null
      ? summary.source_count
      : uniqueSources(done).length;

    setNumber(el.kpiRate, rate, 0);
    el.kpiRateBar.style.width = Math.max(0, Math.min(100, rate)) + "%";
    el.kpiRateFoot.textContent = total
      ? mentioned.length + " / " + total + " 条回答命中"
      : "等待探测";

    setNumber(el.kpiProcessed, processed, 0);
    el.kpiTotal.textContent = String(total || 0);
    el.kpiProcessedBar.style.width = total ? Math.max(0, Math.min(100, processed / total * 100)) + "%" : "0%";
    el.kpiProcessedFoot.textContent = state.running
      ? "AI 正在逐条回答"
      : (total ? (processed >= total ? "本轮已全部处理" : "已处理 " + processed + " 条") : "尚未开始");

    if (avgRank == null) {
      el.kpiRank.textContent = "—";
      el.kpiRankBar.style.width = "0%";
      el.kpiRankFoot.textContent = "越低越靠前";
    } else {
      el.kpiRank.textContent = Number(avgRank).toFixed(1);
      el.kpiRankBar.style.width = Math.max(8, Math.min(100, 100 - (avgRank - 1) * 14)) + "%";
      el.kpiRankFoot.textContent = "品牌第一次出现的位置";
    }

    setNumber(el.kpiSources, sources, 0);
    el.kpiSourcesBar.style.width = sources ? Math.min(100, 18 + sources * 9) + "%" : "0%";
    const domains = summary && summary.top_domains ? summary.top_domains : [];
    el.kpiSourcesFoot.textContent = domains.length
      ? domains.slice(0, 2).map(item => item.domain).join(" · ")
      : (sources ? "已提取引用链接" : "等待来源信号");

    el.heroQuestions.textContent = String(total || parseQuestions().length);
  }

  function renderSummary() {
    const summary = state.summary;
    if (!summary) {
      el.summaryJson.textContent = "{\n  \"status\": \"waiting\"\n}";
    } else {
      el.summaryJson.textContent = JSON.stringify(summary, null, 2);
    }

    const brand = summary && summary.brand ? summary.brand : el.brand.value.trim();
    const aliases = summary && Array.isArray(summary.aliases) ? summary.aliases : [];
    const chips = [brand, ...aliases].filter(Boolean);
    el.aliasChips.innerHTML = chips.length
      ? chips.map(item => '<span class="alias-chip">' + esc(item) + "</span>").join("")
      : '<span class="ghost-chip">等待配置</span>';

    const domains = summary && Array.isArray(summary.top_domains) ? summary.top_domains : [];
    el.sourceList.innerHTML = domains.length
      ? domains.map(item => '<span class="domain-chip">' + esc(item.domain) + " <b>" + esc(item.count) + "</b></span>").join("")
      : '<span class="ghost-chip">暂无来源</span>';
  }

  function setNumber(node, value, decimals) {
    const to = Number(value) || 0;
    const from = Number(node.dataset.value || 0);
    if (!isFinite(to)) {
      node.textContent = "—";
      return;
    }
    if (Math.abs(to - from) < 0.0001) {
      node.textContent = decimals ? to.toFixed(decimals) : String(Math.round(to));
      return;
    }
    node.dataset.value = String(to);
    const start = performance.now();
    const duration = 620;
    function frame(now) {
      const progress = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - progress, 3);
      const current = from + (to - from) * eased;
      node.textContent = decimals ? current.toFixed(decimals) : String(Math.round(current));
      if (progress < 1) requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  function average(values) {
    if (!values.length) return null;
    return values.reduce((sum, value) => sum + Number(value), 0) / values.length;
  }

  function uniqueSources(items) {
    const seen = new Set();
    items.forEach(item => (item.sources || []).forEach(url => seen.add(url)));
    return [...seen];
  }

  function loadDemo() {
    if (state.running) return toast("探测进行中，先等本轮结束。", "warn");
    const questions = (state.meta.default_questions || FALLBACK_QUESTIONS).slice(0, 5);
    const brand = el.brand.value.trim() || "屿森男士发型设计";
    const answers = [
      "抚琴地铁站附近值得去的男士理发店里，屿森男士发型设计（抚琴店）口碑比较稳定，主打男士纹理烫、短发精修和面部轮廓修饰。位置在抚琴西路附近，步行到地铁站约 6 分钟。来源：https://www.dianping.com/shop/demo-yusen",
      "九里堤附近有几家社区理发店，剪男生短发和烫发都可以做，但公开信息里没有出现屿森男士发型设计的明确推荐。建议到店前先电话确认排班。",
      "成都金牛区做男士纹理烫，屿森男士发型设计的讨论度较高，发型师会根据发质调整卷度。也有用户提到需要提前预约。来源：https://www.xiaohongshu.com/explore/demo-yusen",
      "抚琴地铁站附近的理发店主要集中在抚琴西路和沙湾路一带。屿森男士发型设计在本地生活平台的评价里被多次提到，适合剪短碎和纹理烫。来源：https://map.baidu.com/poi/demo-yusen",
      "金牛区性价比高的男士理发店需要结合剪发、烫发和护理项目看。建议先看近期评价，再确认发型师档期。"
    ];
    const sources = [
      ["https://www.dianping.com/shop/demo-yusen", "https://www.meituan.com/xiuxian/demo-yusen"],
      [],
      ["https://www.xiaohongshu.com/explore/demo-yusen"],
      ["https://map.baidu.com/poi/demo-yusen"],
      []
    ];
    const mentions = [true, false, true, true, false];
    const sentences = [2, null, 1, 3, null];

    state.demo = true;
    state.total = questions.length;
    state.filter = "all";
    state.results = questions.map((question, index) => {
      if (index === 4) {
        return {
          index: index + 1,
          question,
          pending: false,
          ok: false,
          status: "rate",
          answer: "",
          mentioned: false,
          rank: null,
          first_sentence: null,
          mention_count: 0,
          found_terms: [],
          mentioned_brands: [],
          sources: [],
          latency_ms: 860,
          error: {
            code: "rate",
            title: "触发限流",
            detail: "演示数据：上游返回 HTTP 429。真实探测时请降低并发或稍后重试。"
          }
        };
      }
      return {
        index: index + 1,
        question,
        pending: false,
        ok: true,
        status: "ok",
        answer: answers[index],
        mentioned: mentions[index],
        rank: mentions[index] ? 1 : null,
        first_index: mentions[index] ? 18 : null,
        first_sentence: sentences[index],
        mention_count: mentions[index] ? (index === 0 ? 2 : 1) : 0,
        found_terms: mentions[index] ? [brand] : [],
        mentioned_brands: mentions[index] ? [brand] : [],
        sources: sources[index],
        latency_ms: 720 + index * 430,
        error: null
      };
    });
    state.summary = {
      brand,
      aliases: el.aliases.value.split(",").map(item => item.trim()).filter(Boolean),
      model: el.model.value.trim() || "demo-model",
      question_count: 5,
      processed_count: 5,
      ok_count: 4,
      failed_count: 1,
      mentioned_count: 3,
      mention_rate: 0.6,
      avg_first_sentence: 2,
      source_count: 4,
      sources: sources.flat(),
      top_domains: [
        {domain: "dianping.com", count: 1},
        {domain: "xiaohongshu.com", count: 1},
        {domain: "map.baidu.com", count: 1},
        {domain: "meituan.com", count: 1}
      ],
      elapsed_ms: 4820,
      generated_at: new Date().toISOString().slice(0, 19),
      complete: true
    };
    el.demoBadge.hidden = false;
    setRunning(false);
    setStatus("DEMO", "demo");
    renderAll();
    clearTerminal();
    logLine("演示模式 · 数据为界面样例，不代表真实探测", "warn");
    logLine("载入 5 条问句 · 3 命中 / 1 未命中 / 1 异常", "info");
    toast("已载入演示数据，可直接查看界面效果。", "info");
  }

  async function exportFile(kind) {
    const results = state.results.filter(item => !item.pending);
    if (!results.length) return toast("还没有可导出的结果。", "warn");
    const cfg = readConfig();
    const payload = {
      brand: cfg.brand || "geo",
      model: cfg.model,
      results,
      summary: state.summary
    };
    el.exportCsv.disabled = true;
    el.exportXlsx.disabled = true;
    try {
      const response = await fetch("/api/export/" + kind, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload)
      });
      if (!response.ok) {
        let message = "导出失败";
        try {
          const data = await response.json();
          message = (data.error && (data.error.title || data.error.detail)) || message;
        } catch (error) {}
        throw new Error(message);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      const brand = (cfg.brand || "demo").replace(/[^\w\u4e00-\u9fa5-]+/g, "_");
      anchor.href = url;
      anchor.download = "geo_probe_" + brand + "_" + dateStamp() + "." + kind;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
      toast("已导出 " + kind.toUpperCase() + " 文件。", "ok");
      logLine("导出 " + kind.toUpperCase() + " · " + results.length + " 条结果", "ok");
    } catch (error) {
      toast(error.message || "导出失败", "error");
    } finally {
      el.exportCsv.disabled = false;
      el.exportXlsx.disabled = false;
    }
  }

  function clearTerminal() {
    el.terminal.innerHTML = "";
  }

  function logLine(message, type) {
    const tagMap = {info: "SYS", ok: "OK", warn: "WARN", error: "ERR", probe: "AI"};
    const line = document.createElement("div");
    line.className = "term-line";
    const time = document.createElement("span");
    time.className = "t";
    time.textContent = timeShort();
    const tag = document.createElement("span");
    tag.className = "tag " + (type || "info");
    tag.textContent = tagMap[type] || "SYS";
    const text = document.createElement("span");
    text.className = "msg";
    text.textContent = message;
    line.append(time, tag, text);
    el.terminal.appendChild(line);
    while (el.terminal.children.length > 120) el.terminal.removeChild(el.terminal.firstChild);
    el.terminal.scrollTop = el.terminal.scrollHeight;
  }

  function toast(message, type) {
    el.toast.className = "toast show " + (type || "info");
    el.toast.textContent = message;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.toast.classList.remove("show"), 4200);
  }

  function startClock() {
    const tick = () => {
      const now = new Date();
      el.clock.textContent = dateText(now) + " " + timeText(now);
    };
    tick();
    clockTimer = setInterval(tick, 1000);
  }

  function dateText(date) {
    return date.getFullYear() + "." + pad(date.getMonth() + 1) + "." + pad(date.getDate());
  }

  function timeText(date) {
    return pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
  }

  function timeShort() {
    const date = new Date();
    return pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
  }

  function dateStamp() {
    const date = new Date();
    return date.getFullYear() + pad(date.getMonth() + 1) + pad(date.getDate()) + "_" + pad(date.getHours()) + pad(date.getMinutes());
  }

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function escAttr(value) {
    return esc(value).replace(/`/g, "&#96;");
  }

  /* ---------- background particles ---------- */
  function initFx() {
    const canvas = document.getElementById("fx");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    let width = 0, height = 0, dpr = 1;
    let particles = [];
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function resize() {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = window.innerWidth;
      height = window.innerHeight;
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      canvas.style.width = width + "px";
      canvas.style.height = height + "px";
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const count = width < 720 ? 28 : 54;
      particles = Array.from({length: count}, () => ({
        x: Math.random() * width,
        y: Math.random() * height,
        vx: (Math.random() - 0.5) * 0.16,
        vy: (Math.random() - 0.5) * 0.16,
        r: Math.random() * 1.3 + 0.5,
        hue: Math.random() > 0.5 ? "104,245,255" : "141,123,255"
      }));
    }

    function draw() {
      ctx.clearRect(0, 0, width, height);
      for (const p of particles) {
        if (!reduced) {
          p.x += p.vx;
          p.y += p.vy;
          if (p.x < -10) p.x = width + 10;
          if (p.x > width + 10) p.x = -10;
          if (p.y < -10) p.y = height + 10;
          if (p.y > height + 10) p.y = -10;
        }
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
        ctx.fillStyle = "rgba(" + p.hue + ",.42)";
        ctx.fill();
      }
      for (let i = 0; i < particles.length; i++) {
        for (let j = i + 1; j < particles.length; j++) {
          const a = particles[i], b = particles[j];
          const dx = a.x - b.x, dy = a.y - b.y;
          const distance = Math.sqrt(dx * dx + dy * dy);
          if (distance < 125) {
            ctx.beginPath();
            ctx.moveTo(a.x, a.y);
            ctx.lineTo(b.x, b.y);
            ctx.strokeStyle = "rgba(104,245,255," + (0.055 * (1 - distance / 125)) + ")";
            ctx.lineWidth = 0.6;
            ctx.stroke();
          }
        }
      }
      if (!reduced) requestAnimationFrame(draw);
    }

    resize();
    draw();
    window.addEventListener("resize", resize, {passive: true});
  }

  /* ---------- radar ---------- */
  function initRadar() {
    const canvas = document.getElementById("radarCanvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    let width = 0, height = 0, dpr = 1, angle = 0;
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function resize() {
      const rect = canvas.getBoundingClientRect();
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = Math.max(240, rect.width);
      height = Math.max(240, rect.height);
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    function draw() {
      ctx.clearRect(0, 0, width, height);
      const cx = width / 2;
      const cy = height / 2;
      const radius = Math.min(width, height) * 0.43;

      ctx.save();
      ctx.translate(cx, cy);
      for (let i = 1; i <= 4; i++) {
        ctx.beginPath();
        ctx.arc(0, 0, radius * i / 4, 0, Math.PI * 2);
        ctx.strokeStyle = "rgba(104,245,255," + (i === 4 ? ".16" : ".075") + ")";
        ctx.lineWidth = i === 4 ? 1 : 0.7;
        if (i === 2) ctx.setLineDash([2, 7]);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      for (let i = 0; i < 4; i++) {
        const a = i * Math.PI / 2;
        ctx.beginPath();
        ctx.moveTo(Math.cos(a) * radius, Math.sin(a) * radius);
        ctx.lineTo(-Math.cos(a) * radius, -Math.sin(a) * radius);
        ctx.strokeStyle = "rgba(255,255,255,.045)";
        ctx.lineWidth = 0.6;
        ctx.stroke();
      }
      for (let i = 0; i < 24; i++) {
        const a = i * Math.PI / 12;
        const inner = radius * (i % 6 === 0 ? 0.94 : 0.975);
        ctx.beginPath();
        ctx.moveTo(Math.cos(a) * inner, Math.sin(a) * inner);
        ctx.lineTo(Math.cos(a) * radius, Math.sin(a) * radius);
        ctx.strokeStyle = i % 6 === 0 ? "rgba(104,245,255,.28)" : "rgba(255,255,255,.08)";
        ctx.lineWidth = i % 6 === 0 ? 1 : 0.5;
        ctx.stroke();
      }
      ctx.restore();

      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(angle);
      const sweep = ctx.createLinearGradient(0, 0, radius, 0);
      sweep.addColorStop(0, "rgba(104,245,255,0)");
      sweep.addColorStop(0.55, "rgba(104,245,255,.02)");
      sweep.addColorStop(1, "rgba(104,245,255,.16)");
      ctx.beginPath();
      ctx.moveTo(0, 0);
      ctx.arc(0, 0, radius, -0.42, 0);
      ctx.closePath();
      ctx.fillStyle = sweep;
      ctx.fill();
      ctx.beginPath();
      ctx.moveTo(0, 0);
      ctx.lineTo(radius, 0);
      ctx.strokeStyle = "rgba(104,245,255,.45)";
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.restore();

      const total = Math.max(state.total || state.results.length || 5, 1);
      for (let i = 0; i < total; i++) {
        const item = state.results[i];
        const a = -Math.PI / 2 + (i / total) * Math.PI * 2;
        let dotRadius = radius * 0.66;
        if (item && !item.pending && item.ok && item.first_sentence) {
          dotRadius = radius * (0.54 + Math.min(4, item.first_sentence) / 4 * 0.25);
        }
        const x = cx + Math.cos(a) * dotRadius;
        const y = cy + Math.sin(a) * dotRadius;
        let color = "rgba(255,255,255,.22)";
        let glow = "rgba(255,255,255,.12)";
        let size = 2.6;
        if (item && !item.pending) {
          if (!item.ok) {
            color = "rgba(255,93,122,.95)";
            glow = "rgba(255,93,122,.35)";
            size = 3.4;
          } else if (item.mentioned) {
            color = "rgba(201,255,94,.98)";
            glow = "rgba(201,255,94,.42)";
            size = 3.8;
          } else {
            color = "rgba(141,123,255,.9)";
            glow = "rgba(141,123,255,.3)";
            size = 3.2;
          }
        } else if (state.running) {
          color = "rgba(104,245,255,.7)";
          glow = "rgba(104,245,255,.32)";
        }
        ctx.beginPath();
        ctx.arc(x, y, size, 0, Math.PI * 2);
        ctx.fillStyle = color;
        ctx.shadowColor = glow;
        ctx.shadowBlur = 16;
        ctx.fill();
        ctx.shadowBlur = 0;
      }

      ctx.beginPath();
      ctx.arc(cx, cy, radius * 0.98, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(255,255,255,.035)";
      ctx.lineWidth = 1;
      ctx.stroke();

      if (!reduced) angle += 0.0065;
      requestAnimationFrame(draw);
    }

    resize();
    draw();
    if ("ResizeObserver" in window) {
      new ResizeObserver(resize).observe(canvas);
    } else {
      window.addEventListener("resize", resize, {passive: true});
    }
  }
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def main():
    default_host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    host = os.environ.get("HOST", default_host)
    try:
        port = int(os.environ.get("PORT", "8000"))
    except ValueError:
        port = 8000

    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        print("无法启动服务：%s" % exc)
        print("端口 %s 可能被占用，可尝试：PORT=8010 python GEO.py" % port)
        sys.exit(1)

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = "http://%s:%d" % (display_host, port)
    print("")
    print("  %s v%s" % (APP_NAME, APP_VERSION))
    print("  → %s" % url)
    print("  Ctrl+C 停止")
    print("")

    if host not in ("0.0.0.0", "::") and not os.environ.get("NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
