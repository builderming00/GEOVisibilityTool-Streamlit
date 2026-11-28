# GEOVisibilityTool · Probe Streamlit UI

把 GEO 探测的机械步骤封装成 Streamlit 界面。核心是两个模式：

1. **手动粘贴（网页端 GEO）**：你在 DeepSeek / 豆包等网页端逐条提问，把回答粘贴回界面；程序调用同目录 `probe.py` 完成 `init / extract-citations / append / log`，结果落盘 `selftest_runs/`。这是真正对应网页端可见度的模式。
2. **API 配置与自动跑**：填 OpenAI-compatible API Key / Base URL / 模型，程序直接调用 `chat completions` 自动跑问句。**API 模式没有网页端搜索面板和“N 个网页”引用源，citations 为空；结果单独落盘，不能与网页端 GEO 结果混用。**

第三个 Tab 是 Bing 收录查询，跑在独立 daemon 线程里：首次填品牌并保存配置后，应用每次启动都会自动抓一次，结果缓存到 `selftest_runs/crawler-cache.json`，界面只读缓存不阻塞。未填 API Key 时叫「搜索（Bing）」；填入后自动切换为「爬虫自检（Bing）」，并启用 **AI 质检对比**——把 AI 结论与爬虫结论发给已配置的 API 判定，接近写「通过质检」，不一致写「结论不一致，自行甄别」，两份结论与理由一起写进结果 YAML 的 `quality_check` 字段。落盘为 `probe-results-crawler-*.yaml`，属于网络收录查询（SEO 口径），不是 LLM 回答，也不等于网页端 GEO。

## 本地运行

```bash
pip install -r requirements.txt
streamlit run ui_streamlit.py
```

## Streamlit Cloud 部署

- Repository: `builderming00/GEOVisibilityTool-Streamlit`
- Branch: `main`
- Main file path: `ui_streamlit.py`

## 安全说明

- API Key 只保存在 Streamlit 会话内存中，不写入文件、不进 git。
- 不要把任何 token / API Key 提交到仓库或粘贴到公开 Issue。
- `probe.py` 来自 GEOVisibilityTool 的 `skills/geo-probe/`，仅使用 Python 标准库。
