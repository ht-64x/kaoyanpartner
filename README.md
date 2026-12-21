# 研数 AI · 考研数学极简定制 AI 学习系统

个人定制的考研数学辅助学习系统，严格遵循 [方案.md](./方案.md) 设计理念：**0 RAG、低维护、白名单防超纲、真值锚定防幻觉、滑动窗口错点诊断**，并内置 **ReAct 多步 Agent 工具链** 与 **离线 KaTeX A4 可打印 PDF 出题引擎**。

---

## 核心特性

- **严格防超纲出题**：按题目的全部前置知识点标签与个人「已学白名单」做硬约束过滤，白名单通过自然语言对话维护。
- **0-RAG 课堂二级结论动态注入**：教材/笔记以结构化 Markdown（`结论名称 / 触发特征 / 核心公式 / 典型反例`）存储在 `data/notes/`，答疑与制板书时自动按多标签拼装 1–3 份章节笔记注入上下文。
- **苏格拉底防错协议与交互式板书**：5 块 XML 强隔离 + 三态路由（破题 3 行引导 / 分步板书骨架 / 单步追问手术刀），自带 2 轮卡壳逃生阀与手写草稿纸三段识读（`【定位】/【病因】/【微推】`）。
- **ReAct 多步 Agent（11 个真实工具）**：支持在对话中真实执行记录错题、查询错点地图、抽题、生成同构微调题、导出可打印 A4 PDF、搜索题库、查笔记、更新白名单、录入新题与数据库备份，绝不口头捏造已执行。
- **可打印 A4 考研数学 PDF 导出**：使用本地离线 KaTeX + 本机 Edge/Chrome 无头打印，支持 `刷题练习卷`（含演算留白）、`专题讲义版`（含二级结论速览）、`无标签混编小测`（隐藏来源与标签），末尾可独立分页附《参考答案与老师原版解析》。
- **实时滑动窗口错点地图**：每个固定题型节点仅统计最近 5 次有效做题记录（`pure careless` 纯粗心拦截不扣分，有效样本 `<3` 题冷启动保护），四态分流：`急诊（红） / 扫雷（黄） / 已打通（绿） / 未满3题（灰）`。
- **内置设置中心**：左下角「设置」支持**自填任意 OpenAI 兼容 API**（Base URL / API Key / 模型名 + 一键测试连接）、**前置性格提示词**与**浅色/深色（暗夜冰川毛玻璃）模式切换**，保存后立即热生效无需重启。
- **极简资料导入入口**：首页直接提供 **「导入教材 / 二级结论」** 与 **「导入套题 / 习题册」** 两个按钮，一键选文件导入。
- **100% 离线数学公式渲染**：内置本地打包 KaTeX（`frontend/vendor/katex/`）。

---

## 快速开始

### 1. 环境准备

- Python 3.10+（推荐 `uv` 管理 `.venv`）
- Microsoft Edge 或 Google Chrome（用于导出可打印 A4 PDF）
- 本地 Magpie（默认 `http://127.0.0.1:3425/v1`）或任意 OpenAI 兼容大模型 API

```powershell
# 首次创建虚拟环境并安装依赖
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
```

### 2. 配置环境变量（可选）

复制 `.env.example` 为 `.env`（默认已配置好本地 Magpie `auto/deepseek-v4.1-flash`）：

```env
LLM_BASE_URL=http://127.0.0.1:3425/v1
LLM_API_KEY=magpie-local
LLM_MODEL=auto/deepseek-v4.1-flash
LLM_TIMEOUT=90
DATA_DIR=./data
JIAJIAO_DIR=C:\Users\lenovo\Desktop\家教
JIAJIAO_PYTHON=python
APP_HOST=127.0.0.1
APP_PORT=8000
```

> 启动后也可以直接在网页左下角 **「设置」** 中随时修改 API、前置性格提示词和深色模式，配置保存在 `data/user_settings.json`（已加入 `.gitignore`，不会误提交 API Key）。

### 3. 一键启动

双击运行 **`start.bat`**，或在 PowerShell 中执行：

```powershell
.\start.ps1
```

启动后浏览器访问：`http://127.0.0.1:8000`

### 4. 单文件独立桌面程序（`.exe`）封装

已提供打包脚本 [build_exe.ps1](./build_exe.ps1) 与桌面启动器 [launcher.py](./launcher.py)，基于 `pywebview` + Windows 内置 Edge WebView2 封装为**单个独立桌面窗口程序**（无浏览器标签页、无黑色控制台窗口）：

```powershell
# 一键打包生成单个独立桌面可执行文件（dist\研数AI.exe）
powershell -NoProfile -ExecutionPolicy Bypass -File .\build_exe.ps1
```

双击 **`dist\研数AI.exe`** 即可开箱即用：
- 直接弹出独立原生桌面窗口（`研数 AI · 考研数学定制学习系统`），不打开浏览器、不弹黑框；
- 自动在本地寻找空闲端口运行内置引擎（默认从 `18321` 起顺延，不占用常用端口）；
- 首次运行自动把内置初始笔记与题库复制到同级 **`data/`** 目录（方便备份或云盘同步），运行日志写入 `data/app.log`；
- 导出的 PDF 点击「预览 / 打印」直接调用系统默认 PDF 阅读器打开，点击「打开位置」在资源管理器中定位文件；
- 关闭桌面窗口即可干净退出内置服务。

---

## 导入教材与套题

严格按 [方案.md](./方案.md) 划分两类资料职责：

### 1. 教材 / 课堂二级结论 → 0-RAG 静态注入（`data/notes/`）

点击首页 **「导入教材 / 二级结论」**，选择 `.md` / `.txt` / `.pdf` 文件：
- 若为标准 4 字段 Markdown（含 `## note-xxx | 标题`），直接落盘注入；
- 若为普通教材/讲义文字或文字型 PDF，勾选「AI 自动提炼」即可自动整理为标准 4 字段笔记写入 `data/notes/user_*.md`，下次答疑、制板书或导出讲义 PDF 时立即生效。

### 2. 套题 / 习题册 → 本地题库源资料（`data/kaoyan.db`）

点击首页 **「导入套题 / 习题册」**，选择 `.pdf` / `.jsonl` / `.zip` 文件：
- `.jsonl`：直接按标准格式幂等写入 `problems` 表；
- `.zip`：支持桌面「家教」扫描引擎产出的 `scan_bundle_v1` 包（自动复制题图并可选 AI 自动打标与补全后台解析）；
- `.pdf`：默认文字型 PDF 按题号切分、扫描页整页转图；也可切换为调用桌面「家教」扫描套题多进程引擎切题。

### 3. 命令行对接桌面「家教」PDF 切题工作流（只读复用）

```powershell
# 导入家教扫描引擎生成的 scan_bundle_v1 zip 包
.venv\Scripts\python.exe -m backend.tiku_bridge from-bundle --bundle "路径\bundle_xxx.zip" --prefix wzx-ch01 --auto-tag --import-db

# 直接调用桌面「家教」扫描引擎切一本考研数学 PDF 并入库
.venv\Scripts\python.exe -m backend.tiku_bridge ingest-pdf --pdf "路径\严选题.pdf" --prefix wzx-ch01 --mode scan --auto-tag
```

---

## 常用对话指令示例（Agent）

直接在 `AI 对话` 输入框发送：

- **记错题 / 同步状态**：「帮我把这道题加入错点地图，我卡在泰勒展开阶数没对齐」「这题我纯粗心算错了」
- **按白名单出题**：「给我出 2 道泰勒展开求 0/0 型极限的题」「按我当前的薄弱错点出 2 道练习」
- **脱拐杖混编小测**：「给我出 3 道无标签混编小测」
- **导出可打印 A4 PDF**：
  - 「查一下我的薄弱错点，再帮我出 4 道题生成可打印 PDF（附答案解析）」
  - 「给我出一份 5 道题的无标签混编小测 PDF」
  - 「把刚才这几道题整理成带课堂二级结论的专题讲义 PDF」
- **维护已学白名单**：「我刚学完定积分区间再现，加入白名单」
- **直拍手写草稿纠错**：直接 `Ctrl+V` 粘贴截图/草稿纸，或点左下角「上传题图 / 草稿」，切换 `草稿纠错` / `原题制板书` 后发送。
- **备份数据库**：「帮我备份一下数据库」

---

## 目录结构

```text
kaoyanpartner/
├── 方案.md                    # 原始需求与架构蓝图
├── README.md                  # 项目说明文档
├── .env / .env.example        # 环境变量与模型默认配置
├── requirements.txt           # Python 依赖
├── start.bat / start.ps1      # Windows 一键启动脚本
├── data/                      # ★ 建议放云盘同步目录或定期备份
│   ├── kaoyan.db              # SQLite 主库
│   ├── user_settings.json     # 前端设置中心持久化（不入库）
│   ├── notes/                 # 0-RAG 静态《课堂二级结论》Markdown
│   ├── imports/               # 题库 JSONL 文件
│   ├── images/                # problems/ 题图 & sketches/ 草稿图
│   ├── exports/               # 生成的可打印 A4 PDF
│   └── backups/               # 每日自动 SQLite 快照备份
├── backend/
│   ├── config.py              # 路径与环境配置
│   ├── user_settings.py       # 运行时设置热加载与持久化
│   ├── db.py                  # SQLite 建表、滑动窗口算法与白名单查询
│   ├── importer.py            # 固定题型树与 JSONL 导入 CLI
│   ├── notes_loader.py        # 0-RAG 多标签笔记动态拼装
│   ├── tiku_bridge.py         # 桌面「家教」切题流只读桥接器
│   ├── material_importer.py   # 首页教材 / 套题文件导入引擎
│   ├── pdf_exporter.py        # 离线 KaTeX + Edge 无头打印 A4 PDF 引擎
│   ├── llm_client.py          # OpenAI 兼容多模态/JSON/Tools 客户端
│   ├── prompts.py             # XML 隔离、三态协议与前置性格注入
│   ├── agent.py               # ReAct 多步 Agent 编排与 11 个工具
│   └── main.py                # FastAPI 入口与静态托管
├── frontend/
│   ├── index.html             # 极简两栏界面 + 设置与导入弹窗
│   ├── styles.css             # 浅色/深色「冰川毛玻璃」主题系统
│   ├── app.js                 # 前端交互、KaTeX 渲染、导入与设置对接
│   └── vendor/katex/          # 离线 KaTeX JS/CSS 与 60 个字体文件
└── tests/                     # 单元、桥接、PDF、设置、导入与 E2E 测试
```

---

## 核心 API 一览

| 方法与路径 | 说明 |
| :--- | :--- |
| `POST /api/chat` | 唯一讲述 AI / ReAct Agent 统一入口 |
| `POST /api/problems/{id}/board` | 获取或生成 `MODE_SKELETON` 交互式板书（缓存） |
| `POST /api/problems/{id}/hint` | 触发 `MODE_HINT`（≤3 行破题引导，不剧透） |
| `GET /api/problems/{id}/official` | 点击「老师原版解析」时按需懒加载真值解析 |
| `POST /api/problems/{id}/suggest-review` | AI 自动归因预填（用于 10 秒入库确认） |
| `POST /api/attempts` | 提交做题结果（`ok / warn / bad / careless`） |
| `POST /api/attempts/reset` | 先自动备份，再清空错点地图记录 |
| `GET /api/map` | 错点地图实时统计与节点详情 |
| `GET /api/notes/{note_id}` | 读取单条静态二级结论详情 |
| `GET /api/exports` / `GET /api/exports/{filename}` | 列出、预览（`?inline=1`）或下载导出的 A4 PDF |
| `GET /api/settings` / `PUT /api/settings` | 读取与保存运行时设置（API / 性格 / 主题） |
| `POST /api/settings/test` | 测试 API Base URL / Key / Model 联通性 |
| `POST /api/import/textbook` | 上传教材/笔记并注入 `data/notes/` |
| `POST /api/import/problem-set` | 上传套题/习题册并入库 `kaoyan.db` |
| `POST /api/upload` / `POST /api/backup` / `GET /api/health` | 图片上传、数据库手动快照备份、健康检查 |

---

## 常用维护与测试

```powershell
# 运行全套自动化测试
.venv\Scripts\python.exe -m pytest -v

# 清空错点地图记录（重新开始统计）
.venv\Scripts\python.exe -m backend.importer --reset-attempts

# 手动导入指定 JSONL 题库
.venv\Scripts\python.exe -m backend.importer --jsonl data\imports\你的题库.jsonl
```

**数据备份建议**：直接将 `data/` 放入云盘同步目录（SQLite 已采用 `DELETE` journal 短事务模式减少锁冲突）；服务每天首次启动也会自动使用 SQLite `backup` API 在 `data/backups/` 生成快照。
