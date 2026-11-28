# GEOVisibilityTool · Probe Streamlit UI

把 GEO 探测的机械步骤封装成 Streamlit 界面。两个模式：

1. **手动粘贴（网页端 GEO）**：你在 DeepSeek / 豆包等网页端逐条提问，把回答粘贴回界面；程序调用同目录 `probe.py` 完成 `init / extract-citations / append / log / verify-log`，结果落盘 `selftest_runs/`。这是真正对应网页端可见度的模式。
2. **API 配置与自动跑**：填 OpenAI-compatible API Key / Base URL / 模型，程序直接调用 `chat completions` 自动跑问句。**API 模式没有网页端搜索面板和“N 个网页”引用源，citations 为空；结果单独落盘，不能与网页端 GEO 结果混用。**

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
