# 研数 AI · 考研数学极简定制 AI 学习系统

[![Release](https://img.shields.io/github/v/release/ht-64x/kaoyanpartner?label=Windows%20EXE)](https://github.com/ht-64x/kaoyanpartner/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](#从源码运行)
[![FastAPI](https://img.shields.io/badge/FastAPI-SQLite-009688)](#架构与目录结构)

小而精、极度定制化的考研数学个人备考辅助系统，严格落实 [方案.md](./方案.md) 的核心理念：**0 RAG、低维护、白名单防超纲、真值锚定防幻觉、滑动窗口错点诊断**，现已升级为 **Windows 42.5 MB 精简独立桌面客户端（零内置个人数据）+ 23 项全权限 ReAct Agent 管家 + 倒排索引按需注入 + 多核全册 PDF AI 入库引擎 + Codex 风格思考强度滑块 + 离线 KaTeX A4 可打印 PDF 引擎**。

---

## 快速体验（Windows 免配置直装）

1. 前往 **[GitHub Releases (v1.1.1)](https://github.com/ht-64x/kaoyanpartner/releases/latest)** 下载精简版单文件桌面程序 **`研数AI.exe`**（附件直链 `AI.exe`，**42.5 MB**，不含任何内置个人数据）。
2. 将 EXE 放到任意独立文件夹（建议放云盘同步目录方便自动备份），双击直接运行：
   - 弹出无边框一体化独立桌面窗口（基于 Windows WebView2，无黑框、内置单实例防多开冲突）；
   - 所有教材、题库、笔记、设置与聊天记录仅保存在同级 `data/` 目录（**EXE 本身绝不打包个人数据**）。
3. 点击左下角 **「设置」**，填写任意 OpenAI 兼容 API（Base URL / API Key / 模型名，或直接连接本地 Magpie）并按需滑动调节 **「思考强度」**，保存即刻热生效。

---

## 设计初衷与三大痛点解法（基于 `方案.md`）

| 备考痛点 | 本系统解法 |
| :--- | :--- |
| **网课进度与习题册不匹配，容易刷到超纲题** | 绑定本地题库 + 细粒度**前置知识点多标签** + 自然语言维护个人「已学白名单」；仅当一道题的全部前置标签均在白名单内才允许被抽中，彻底防超纲。 |
| **AI 讲题啰嗦、易幻觉、脱离老师课堂体系** | **0 RAG 静态《课堂二级结论》Markdown**（按多标签动态拼装 1–3 份跨章笔记）+ **后台官方解析真值锚定** + **5 块 XML 强隔离**；三态路由（破题 3 行引导 / 分步板书骨架 / 单步追问手术刀）+ **2 轮卡壳逃生阀** + 手写草稿纸三段识读（`【定位】/【病因】/【微推】`）。 |
| **错题本流于抄题背答案，看不清真实薄弱点** | 以细分题型树节点为诊断单位，**仅统计最近 5 次有效做题记录**（纯粗心 1 秒拦截不扣分、`<3` 题冷启动保护），四态分流（`急诊红 / 扫雷黄 / 已打通绿 / 未满3题灰`）；原题余量 `≤ 1` 时自动触发 **AI 同构微调**补题破除背答案假象。 |

---

## 核心功能一览

- **极简两栏布局（唯一讲述 AI）**：左侧仅保留「AI 对话」与「错点地图」两栏及完整历史对话持久化，支持任意拖动调节板书与对话区比例。
- **自适应详解交互式板书 & 实时重构**：
  - 点击题卡、上传题图或直接对话即可在左侧生成按题目复杂度自适应 **3~8 步（上限 10 步）**的详细板书（`破题 3 行引导` / `老师原版解析`按需懒加载、完整展示不折叠）；
  - 题目已有提取文本时默认仅渲染清晰 LaTeX 题干，原卷页图收进折叠按钮「查看原卷页面」；正文/标签内漏写 `$` 的裸 LaTeX 自动兜底渲染；
  - 对话中说「重构板书 / 写详细一点 / 多拆几步」会真实调用 `build_board_skeleton(force_refresh=true)` 刷新左侧板书；说「只给题目 / 不要板书答案」后端硬拦截绝不剧透。
- **全权限 ReAct Agent 管家（23 项真实工具 + 界面实时联动）**：
  - 支持直接通过自然语言执行软件内所有读写与界面控制操作（绝不口头敷衍）：
    - **错题与诊断**：记录错题/纯粗心拦截（`record_attempt`）、**清理/删除/清空全部或单节点错题**（`delete_or_clear_attempts`，全清前自动备份）、查询错点地图（`get_map_status`）、检索全部知识点节点（`list_knowledge_nodes`）、增删改题型节点（`manage_knowledge_nodes`）。
    - **出题、题库、解析册与板书**：白名单抽题/无标签混编小测（`draw_problems`）、AI 同构微调（`generate_isomorphic_problem`）、搜题/搜解析册（`search_problems`）、**读取单题详情与原版解析**（`get_problem_detail`）、录入新题（`add_custom_problem`）、编辑/删题/刷新板书缓存（`manage_problems`）、生成/重构板书（`build_board_skeleton`）。
    - **笔记索引与进度**：基于轻量倒排索引按需检索与增删改 0-RAG 静态《课堂二级结论》笔记（`lookup_notes` / `manage_notes`，`_index.json` 摘要落盘、毫秒级缓存命中）、增删已学白名单（`update_whitelist`）、一键读取系统实时总览（`get_system_overview`）。
    - **软件设置与界面控制**：读取并**热修改软件设置**（`get_app_settings` / `update_app_settings`：深浅色主题、思考强度、前置性格提示词、模型与 API）、**直接操控软件界面**（`control_app_ui`：切换视图、开关板书、展开/收起破题引导与原版解析、聚焦步骤、关闭弹窗、调分栏比例、开设置/导入弹窗）。
    - **PDF、会话与备份**：导出可打印 A4 PDF 练习卷/讲义/混编小测（`export_pdf_worksheet`）、管理已导出 PDF（`manage_exports`）、管理/重命名/清理历史对话（`manage_sessions`）、SQLite 手动快照备份（`backup_database`）。
- **Codex 风格「思考强度」滑动条**：
  - 设置中心内置 5 档平滑滑块：**`关闭` / `低` / `中` / `高` / `极高`**（`off / low / medium / high / xhigh`）；
  - 后端自动透传 `reasoning_effort` 并在高/极高档位适当放宽输出预算与超时；批量 PDF 入库显式使用 `reasoning_effort="none"` 防止网关空回复 502。
- **离线 KaTeX 渲染 & A4 可打印 PDF**：内置本地 KaTeX 字体与脚本（126 个资源），结合本机 Edge/Chrome 无头静默打印（无黑框、不阻塞界面），支持刷题留白、二级结论速览与独立分页答案解析。
- **大文件拖拽 & 全册多核 AI 资料导入**：支持 2 GB 以内分块流式上传（`/api/import/jobs` 后台任务 + 实时进度轮询），导入弹窗内任意位置可拖放防误跳转；导入教材（`.md/.txt/.pdf`）与套题/解析册（`.pdf/.jsonl/.zip`）默认 **8 核并行渲染 + 并发 AI 逐页提炼/识题 + 断点续传 + 自动重试**，套题导入由 AI 自动识别章节与题型节点。

---

## 常用对话指令示例

直接在「AI 对话」输入框发送即可触发对应工具并实时联动界面：

- **记录 / 清理错题**：「帮我把这道题加入错点地图，我卡在泰勒展开阶数没对齐」「把刚才那条错题删掉」「清空全部错题重置错点地图」
- **修改软件设置与操控界面**：「切换成深色模式」「把思考强度调到极高」「把性格提示词改成简洁毒舌的学长」「帮我打开错点地图」
- **白名单抽题与混编小测**：「给我出 2 道泰勒展开求 0/0 型极限的题」「按我当前的薄弱错点出 2 道练习」「给我出 3 道无标签混编小测」
- **导出 A4 可打印 PDF**：「查一下我的薄弱错点，再出 4 道题导出可打印 PDF（附答案解析）」「整理成带二级结论的专题讲义 PDF」
- **维护白名单与笔记**：「我刚学完定积分区间再现，加入白名单」「把这条洛必达使用前提写进二级结论笔记」
- **手写草稿纠错**：直接 `Ctrl+V` 粘贴截图/草稿纸，选择 `草稿纠错` 或 `原题制板书` 发送。

---

## 从源码运行

### 1. 环境准备

- Python 3.10+（推荐 `uv` 管理 `.venv`）
- Microsoft Edge 或 Google Chrome（用于无头导出可打印 A4 PDF）
- 任意 OpenAI 兼容大模型 API（支持多模态视觉与 Tool Calling）或本地 Magpie 服务

```powershell
# 创建虚拟环境并安装依赖
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
```

### 2. 配置环境变量（可选）

复制 `.env.example` 为 `.env`（也可启动后直接在软件左下角「设置」中可视化配置，配置保存于 `data/user_settings.json`）：

```env
LLM_BASE_URL=http://127.0.0.1:3425/v1
LLM_API_KEY=magpie-local
LLM_MODEL=auto/deepseek-v4.1-flash
LLM_TIMEOUT=90
DATA_DIR=./data
APP_HOST=127.0.0.1
APP_PORT=8000
```

### 3. 启动 Web 服务或打包桌面 EXE

```powershell
# 方式一：本地浏览器模式（http://127.0.0.1:8000）
.\start.ps1

# 方式二：打包 Windows 单文件独立桌面程序（输出 dist\研数AI.exe）
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_exe.ps1
```

---

## 架构与目录结构

```text
kaoyanpartner/
├── 方案.md                    # 原始需求基线与防错协议设计文档
├── README.md                  # 项目说明文档
├── launcher.py                # pywebview 无边框桌面端启动器（单实例 + DPI 适配）
├── build_exe.ps1              # PyInstaller 单文件 EXE 打包脚本
├── start.bat / start.ps1      # 本地 Web 模式一键启动脚本
├── pytest.ini                 # Pytest 配置
├── requirements.txt           # Python 依赖清单
├── assets/app.ico             # 桌面应用图标
├── data/                      # ★ 本地数据目录（建议云盘同步或定期备份）
│   ├── kaoyan.db              # SQLite 主库（题库 / 错点记录 / 会话持久化）
│   ├── user_settings.json     # 运行时设置（API / 思考强度 / 主题 / 性格）
│   ├── notes/                 # 0-RAG 静态《课堂二级结论》Markdown 笔记
│   ├── imports/               # 题库 JSONL 导入文件
│   ├── images/                # problems/ 题图 & sketches/ 手写草稿图
│   ├── exports/               # 导出的 A4 可打印 PDF
│   └── backups/               # 每日自动 SQLite 快照备份
├── backend/
│   ├── config.py              # 路径、冻结态资源定位与环境配置
│   ├── user_settings.py       # 运行时设置热加载与原子持久化
│   ├── db.py                  # SQLite 建表、滑动窗口算法与完整 CRUD
│   ├── importer.py            # 固定题型树、动态节点兼容与 JSONL 导入 CLI
│   ├── notes_loader.py        # 0-RAG 多标签笔记拼装与增删改写
│   ├── tiku_bridge.py         # 扫描切题包异步解析与桥接器
│   ├── material_importer.py   # 教材笔记与套题文件导入引擎
│   ├── pdf_exporter.py        # 离线 KaTeX + Edge 无头打印 A4 PDF 引擎
│   ├── llm_client.py          # OpenAI 兼容客户端（多模态 / JSON 修复 / reasoning_effort 降级）
│   ├── prompts.py             # XML 隔离、三态讲题协议、全权限 Agent 路由提示词
│   ├── agent.py               # ReAct 多步编排与 20 个全权限工具实现
│   └── main.py                # FastAPI 路由与静态资源托管
├── frontend/
│   ├── index.html             # 极简两栏界面、Codex 思考强度滑块与设置/导入弹窗
│   ├── styles.css             # 浅色/深色「冰川毛玻璃」视觉系统与桌面标题栏样式
│   ├── app.js                 # 前端状态管理、KaTeX 渲染、板书重开与 Agent UI 联动
│   └── vendor/katex/          # 离线 KaTeX JS/CSS 与完整字体包
└── tests/                     # 单元、全权限工具、回归、桥接、PDF 与 E2E 测试
```

---

## 核心 API 一览

| 方法与路径 | 说明 |
| :--- | :--- |
| `POST /api/chat` | 唯一讲述 AI / 全权限 ReAct Agent 统一入口 |
| `POST /api/problems/{id}/board` | 获取或生成 `MODE_SKELETON` 交互式板书（缓存） |
| `POST /api/problems/{id}/hint` | 触发 `MODE_HINT`（≤3 行破题引导，不剧透） |
| `GET /api/problems/{id}/official` | 点击「老师原版解析」时按需懒加载真值解析 |
| `POST /api/problems/{id}/suggest-review` | AI 自动归因预填（用于 10 秒入库确认） |
| `POST /api/attempts` / `POST /api/attempts/reset` | 提交做题结果 / 备份并清空错点地图记录 |
| `GET /api/map` / `GET /api/nodes` | 错点地图实时统计与全量知识点节点枚举 |
| `GET /api/notes/{note_id}` | 读取单条静态二级结论详情 |
| `GET /api/sessions` / `GET /api/sessions/{id}` / `DELETE /api/sessions/{id}` | 历史对话列表、恢复（含板书上下文）与删除 |
| `GET /api/exports` / `GET /api/exports/{filename}` / `POST .../open` / `POST .../reveal` | 列出、预览/下载、系统打开与定位导出的 PDF |
| `GET /api/settings` / `PUT /api/settings` / `POST /api/settings/models` / `POST /api/settings/test` | 运行时设置读写（含思考强度）、拉取模型列表与联通测试 |
| `POST /api/import/jobs` / `GET /api/import/jobs/{job_id}` | 后台异步多核全量 PDF 导入任务（2 GB 流式上传）与实时进度轮询 |
| `POST /api/import/textbook` / `POST /api/import/problem-set` | 同步导入教材笔记与套题习题册（兼容小文件与测试） |
| `POST /api/upload` / `POST /api/backup` / `GET /api/health` | 图片上传、数据库手动快照备份、健康检查 |

---

## 测试与维护

```powershell
# 运行全部 37 项离线单元、回归、前端运行时与全权限工具测试
.venv\Scripts\pytest.exe -v tests\test_comprehensive_bugfixes.py tests\test_frontend_runtime.py tests\test_agent_full_power.py tests\test_bugfix_regressions.py tests\test_db_health.py tests\test_notes_and_prompts.py tests\test_tiku_bridge.py

# CLI 多核全量入库（示例：指定 DATA_DIR 到桌面端真实目录）
$env:DATA_DIR = ".\dist\data"; .venv\Scripts\python.exe -m backend.material_importer --kind textbook --pdf "你的教材.pdf" --workers 8 --concurrency 6

# 清空错点地图记录（也可直接在对话中让 AI 执行）
.venv\Scripts\python.exe -m backend.importer --reset-attempts

# 手动导入 JSONL 题库
.venv\Scripts\python.exe -m backend.importer --jsonl data\imports\你的题库.jsonl
```
