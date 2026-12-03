# GEO Local Probe · v2（单文件版）

`GEO.py` 是纯 Python 标准库实现的单文件 Web 应用：自带 HTTP 服务 + 前端界面，SSE 实时推送探测进度，统计品牌提及 / 首句位置 / 引用来源，支持 CSV / XLSX 导出与 API 错误分类。无第三方依赖。

## 部署（拿到公网网址）

```bash
python GEO.py                 # 本地：127.0.0.1:8000，自动打开浏览器
PORT=8000 python GEO.py       # Render / Railway / Zeabur 等平台（自动注入 PORT）
```

健康检查：`GET /healthz`。API Key 只在浏览器端填写与传输，不落盘、不进仓库。

---
# GEOVisibilityTool · Probe Streamlit UI

把 GEO 探测的机械步骤封装成 Streamlit 界面。

**配置只填一次**：左侧侧边栏是唯一全局配置区（品牌 / 别名 / 问句数）+「▶ RUN」按钮；抓取时间只读显示，落盘日期由抓取时间自动派生。

**两个 Tab**：

1. **探测（搜索 / 自检）**：没选 AI = 搜索模式，只展示后台爬虫的 Bing 收录结果；选了 AI = 自检模式，同一页里爬虫结果 + AI 回答同屏，落盘后自动质检对比，不用切页。
2. **API 设置**：登记多个 AI（DeepSeek / 豆包 / Kimi 等），每个填名称 / Key / Base URL / 模型 / 超时，并选「探测页使用哪个 AI」。Key 只存会话内存，不写文件、不进 git。带测试连接。

**界面里没有「粘贴回答」**：在网页端手动问 LLM、复制回答属于脚本之外的检测动作，不是这个 app 的功能。

探测页从上到下：
1. 模式状态条（当前 AI / 搜索 or 自检）
2. **搜索结果（始终显示）**：必须点侧边栏「▶ RUN」才抓（不点不跑），daemon 线程后台抓完同步显示，结果写 `selftest_runs/crawler-cache.json`。属网络收录查询（SEO 口径），不等于网页端 GEO。
3. **AI 回答与质检（选了 AI 才出现）**：程序调 `chat completions` 自动跑问句，结果落盘 `selftest_runs/probe-results-api-<AI名>-<日期>.yaml`，按 AI 分文件不互相覆盖。**没有网页端搜索面板和引用源，citations 为空；不能与网页端 GEO 结果混用。** 落盘后自动把 AI 结论与爬虫结论发给当前 AI 判定：接近写「通过质检」，不一致写「结论不一致，自行甄别」，两份结论与理由一起写进结果 YAML 的 `quality_check` 字段——全程不需要人贴任何东西。
4. **导出结果**：下载搜索结果 / API 结果 YAML。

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
