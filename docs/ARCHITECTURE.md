# 项目框架与运行说明

> 本文面向"想快速看懂这个项目"的开发者，只讲**整体框架、运行逻辑、运行方法**，不展开识别算法、判定规则和配置字段的细节。
> 需要细节时，请按第 9 节的"代码阅读路线"进入具体模块。

---

## 1. 项目定位与总体架构

### 1.1 一句话概括

这是一个 **Windows 桌面应用**：Python 进程既是本地后端（FastAPI），又通过 `pywebview` 内嵌一个 WebView2 窗口承载 Vue 前端；后端用 **OpenCV 模板匹配 + 色相/亮度检测**"看"游戏画面，用 **pyautogui / pywin32** "点"游戏窗口，从而实现"识别当前基质 → 判断宝藏还是养成材料 → 自动锁定/弃用"。

它不是"前端 + 远程服务器"，而是**单进程、前后端同机的本地 Web 应用**：前端页面通过 `http://localhost:325` 访问后端，后端再操作游戏窗口。

### 1.2 技术栈

| 层 | 技术 |
| --- | --- |
| 后端语言 | Python 3.12+，依赖与虚拟环境用 [uv](https://docs.astral.sh/uv/) 管理 |
| Web 框架 | FastAPI + uvicorn（本地端口默认 `325`） |
| 桌面外壳 | `pywebview`（WebView2），使用上游 fork 版本 |
| 图像与输入 | `opencv-python`、`pyautogui`、`pywin32`、`pygetwindow` |
| 全局热键 | `keyboard` |
| 日志 | `loguru`（控制台 + 文件 + WebSocket 推送） |
| 前端 | Vue 3 + Vite + Vuetify 3 + TypeScript + vue-router |
| 前端测试 | Vitest；后端测试 pytest |
| 更新器 | Rust（`updater/`，编译为 `_internal/eer_updater.exe`） |
| 打包 | PyInstaller（`main.spec`）+ GitHub Actions |

### 1.3 进程模型

```mermaid
flowchart LR
    Game["终末地游戏窗口<br/>（武器基质页面）"]
    subgraph Proc["Python 主进程（需管理员权限）"]
        WV["pywebview 窗口<br/>WebView2"]
        FE["前端 SPA<br/>Vue + Vuetify"]
        API["FastAPI / uvicorn<br/>localhost:325"]
        HK["热键线程<br/>keyboard"]
        ENG["扫描 / 抢单引擎<br/>后台线程"]
        Core["core 层<br/>识别 + 布局 + 窗口操作"]
    end
    WV -->|加载页面| FE
    FE <-->|REST / WebSocket| API
    HK -->|HTTP 调用本地 API| API
    API --> ENG
    ENG --> Core
    Core -->|截图、点击、拖拽| Game
```

要点：

- **主线程**跑 `pywebview` 的事件循环（GUI 必须占主线程）；
- **后台线程**跑 uvicorn（`daemon=True`）；
- 按键触发的不是一个 Python 函数调用，而是**热键 → 本地 HTTP → FastAPI 路由 → 服务层 → 后台扫描线程**这条链路，保证 UI、HTTP、扫描三类操作互不阻塞；
- 扫描本身又是一个**独立线程**，用 `threading.Event` 作为停止信号。

---

## 2. 顶层目录结构

| 路径 | 作用 |
| --- | --- |
| `src/endfield_essence_recognizer/` | 后端主体（Python 包，也是 PyInstaller 打包入口） |
| `frontend/` | 前端工程（Vue 3 + Vite），构建产物 `frontend/dist` |
| `updater/` | Rust 独立更新器，负责退出主程序后替换文件 |
| `scripts/` | 数据转换、模板生成、manifest/增量包生成等工具脚本 |
| `tests/` | 后端测试（`unit/`、`integration/`，含 `fixtures/` 截图） |
| `resources/` | **Git submodule**（`eer-resource`），放图片、文本和 `resources/data/v2` 静态游戏数据 |
| `main.spec` | PyInstaller 打包配置（含 UAC 提权、复制前端产物到 `webui_dist`） |
| `pyproject.toml` | 项目元信息、依赖、`eer` 命令入口、pytest 配置 |
| `.env.example` | 服务配置模板 |
| `CONTRIBUTING.md` | 贡献流程、开发/打包/发版命令 |
| `HOT_UPDATE_GUIDE.md` | 应用内热更新的设计与发布细节 |

---

## 3. 后端分层

后端刻意做成"入口 → 接口 → 依赖注入 → 服务 → 领域核心 → 数据"的单向依赖，越往下越"纯粹"（`core/` 基本不关心 HTTP 与前端）。

```mermaid
flowchart TD
    A["入口层<br/>__main__ · webui.py · server.py · lifespan.py · hotkey_entrypoints.py"]
    B["接口层 api/<br/>routes（REST） + websockets（WS）"]
    C["依赖注入 dependencies/<br/>lru_cache 单例工厂 + FastAPI Depends"]
    D["服务层 services/<br/>ScannerService · UserSettingManager · ProfileManager · LogService ..."]
    E["领域核心 core/<br/>scanner · recognition · layout · window · delivery_claimer"]
    F["数据层<br/>game_data · schemas · resources/data/v2 · templates/"]
    A --> B --> C --> D --> E --> F
```

### 3.1 各层职责

| 层 | 关键文件 | 职责 |
| --- | --- | --- |
| 入口层 | `__main__.py` | 起后端线程 → 起 pywebview → 退出时停扫描、停服务 |
| | `webui.py` | 创建窗口、读取窗口尺寸、关闭时记住尺寸 |
| | `server.py` | FastAPI 实例、CORS、异常映射（404/400）、挂载 `/api/data`、`/api/assets`、`/api/images` |
| | `lifespan.py` | 启动/关闭钩子：启动日志与事件服务、挂载前端产物、加载配置与账号、注册全局热键 |
| | `hotkey_entrypoints.py` | 全局热键 → 调用本地 API 的薄封装 |
| 接口层 | `api/router.py` | 汇总 `/api`（REST）与 `/ws`（WebSocket）两个路由组 |
| | `api/routes/*.py` | 配置、账号、扫描、截图、静态数据、导出、更新、系统控制 |
| | `api/websockets/*.py` | 日志推送、结构事件推送、更新进度推送 |
| 依赖注入 | `dependencies/*.py` | 用 `lru_cache` 实现"单例服务"；提供 FastAPI 依赖函数；提供"窗口存在/在前台"的前置校验 |
| 服务层 | `services/*.py` | 有状态、跨线程的东西都在这里：扫描线程生命周期、配置读写、账号管理、日志广播、事件广播、截图、音频、系统控制 |
| 领域核心 | `core/scanner/` | 扫描引擎、分类、认领、动作决策、日志组装 |
| | `core/recognition/` | 识别器与识别任务（属性文本、等级、稀有度、锁定/弃用状态、UI 场景、抢单场景） |
| | `core/layout/` | 1080p 基准布局 + 按分辨率动态推导 ROI / 点击坐标 |
| | `core/window/` | 窗口查找、截图、点击、渐进拖拽；分辨率缩放中间件 |
| | `core/delivery_claimer/` | "抢单"（武陵调度券）自动化引擎 |
| 数据层 | `game_data/` | 加载 `resources/data/v2/*.json`，建立武器/词条/稀有度索引 |
| | `schemas/` | Pydantic 模型：用户设置、账号、扫描结果、导出、截图等接口契约 |

### 3.2 三个关键"边界"

1. **依赖注入负责组装**：引擎不自己 `new` 识别器，一律由 `dependencies/core.py` 按请求组装（`ScannerContext` = 一堆识别器 + 静态数据）。
2. **服务层负责跨线程状态**：扫描线程与 HTTP 线程共享的东西（扫描结果、配置、日志连接）都收敛在 `services/`，并用锁保护。
3. **core 层可离线测试**：`tests/unit/core/**` 直接用 `InMemoryImageSource` 喂截图，不需要真实游戏窗口。

---

## 4. 前端结构

前端是标准的"小 SPA"，没有引入 Pinia，状态放在 **composable** 里。

| 路径 | 作用 |
| --- | --- |
| `src/main.ts` | 创建 app，注册插件，挂载 `App.vue` |
| `src/plugins/` | Vuetify（自动导入 + 自定义 SCSS 变量）与 vue-router 注册 |
| `src/App.vue` | 整体布局：侧边导航 + 顶栏（账号选择、检查更新、主题切换）+ `<router-view>` |
| `src/router/index.ts` | 8 个页面路由，`meta.title/icon` 驱动导航栏与页面标题 |
| `src/pages/` | 日志（`index`）、宝藏基质、基质规划、设置、监控、文档、友情链接、一图流 |
| `src/components/` | 对话框（导入/导出、冗余检测、自定义基质、更新）、武器总览、Toast、图标等 |
| `src/composables/` | 与后端交互的状态逻辑：日志 WS、扫描状态轮询、账号、宝藏基质、规划、更新检查…… |
| `src/utils/gameData/` | 前端侧的静态数据访问（武器、词条、基质）与纯函数工具 |
| `src/styles/` | 全局样式与 Vuetify 主题变量 |

页面与后端的关系很简单：**页面 = 组合式函数 + REST/WS**。例如日志页订阅 `/ws/logs`，宝藏基质页读写 `/api/profiles/treasure_matrix`，并在收到 `/ws/events` 的 `profiles_changed` 后自动刷新。

---

## 5. 运行逻辑

### 5.1 启动时序

```mermaid
sequenceDiagram
    participant M as main()
    participant T as uvicorn 线程
    participant L as lifespan
    participant W as pywebview 窗口
    participant F as 前端页面

    M->>T: 启动 server.run()（daemon 线程）
    T->>L: FastAPI 启动
    L->>L: 启动日志服务、事件广播服务
    L->>L: 非开发模式：挂载前端静态目录到 "/"
    L->>L: 加载 config.json（UserSetting，含版本迁移）
    L->>L: 加载 profiles.json（账号 + 宝藏基质，含 ID 迁移）
    L->>L: 注册全局热键
    M->>W: start_pywebview()（阻塞主线程）
    W->>F: 打开 dev_url 或 http://localhost:<api_port>
    F->>T: 建立 /ws/logs、/ws/events，并请求 /api/*
```

关闭时反向执行：窗口关闭 → 停止扫描线程 → `server.should_exit = True` → lifespan 退出 → 注销热键、关闭 WS 连接。

### 5.2 三种入口，一条执行链

| 触发方式 | 入口 | 走向 |
| --- | --- | --- |
| 全局热键 | `hotkey_entrypoints.py` | 本地 HTTP 调用 `/api/recognize_once`、`/api/toggle_scanning`、`/api/exit` 等 |
| 前端按钮 | Vue 页面 / composable | 直接 `fetch('/api/...')` |
| 程序自身 | `lifespan.py` | 启动时加载数据、注册热键、挂载静态资源 |

也就是说：**热键和前端按钮最终走的是同一套 API**，行为完全一致，只是触发者不同。

### 5.3 一次扫描的完整链路（核心）

```mermaid
sequenceDiagram
    participant U as 用户
    participant HK as 全局热键
    participant API as FastAPI
    participant S as ScannerService
    participant E as ScannerEngine
    participant G as 游戏窗口

    U->>HK: 按 "]"（"[": 只识别当前基质）
    HK->>API: POST /api/toggle_scanning
    API->>API: 前置校验：窗口存在、且游戏或本程序在前台
    API->>S: toggle_scan()
    S->>E: 新线程执行 execute(stop_event)
    E->>G: restore / activate / show，并校验分辨率与场景
    E->>G: 整页截图，先检测"已锁定 / 已弃用"角标
    loop 逐页 × 9 列 × 5 行
        E->>G: 点击卡片
        E->>G: 截图并识别（词条、等级、稀有度、锁定/弃用状态）
        E->>E: 分类 → 认领 → 生成日志 → 决定动作
        E->>G: 需要时点击"锁定"或"弃用"
    end
    E->>G: 拖拽翻页（可选，含滚动条到底检测与过冲校正）
    S->>S: 扫描结果同步进 profiles.json（宝藏基质等级）
    S-->>API: 发布 profiles_changed 事件
    API-->>U: 前端经 /ws/events 收到后刷新页面
```

扫描过程中的几个"骨架性"设计：

- **一次扫描 = 一个引擎实例 + 一个 `stop_event`**；再次按 `]` 就 `set()` 掉事件，线程自然退出（`ScannerService` 负责 join 与音频提示）。
- **网格是数据驱动的**：列/行坐标来自 `ResolutionProfile`，引擎只做双重循环，不硬编码坐标。
- **翻页是"渐进拖拽 + 中途检测"**：边拖边看滚动条是否到底，再配合翻页后首行去重、行对齐、过冲校正，避免重复扫描或漏扫。
- **先预检、再逐格**：整页截一次图就能识别出"已锁定/已弃用"的角标，直接跳过这些格子；识别不确定（状态为 `MAYBE_*`）时也跳过，宁可少判不可错判。
- **收尾会自动同步**：扫描结束后把"每把武器当前的词条等级"写回当前账号的宝藏基质配置，前端随后刷新。

### 5.4 识别原理（只讲到能看懂架构为止）

- **坐标**：所有 ROI 与点击点都以 1920×1080 为基准定义；运行时用"缩放中间件"把实际窗口截图缩放到"逻辑分辨率"（宽屏归一到高 1080，窄屏归一到宽 1920），再把逻辑点击坐标反算回物理坐标。
- **画面识别**：属性文字走**模板匹配**（灰度 + `cv2.matchTemplate`，双阈值：高分直接采纳、低分仅告警、低于下限判为未识别）；稀有度走**色相**；词条等级走**亮度点**检测；UI 场景、锁定/弃用按钮同样走模板匹配。
- **不改游戏**：全部通过"截图 + 模拟鼠标点击"实现，不读写游戏内存、不注入进程。

### 5.5 判定分三层（`core/scanner/` 的核心抽象）

| 层 | 模块 | 输入 | 输出 | 特点 |
| --- | --- | --- | --- | --- |
| Layer 1 分类 | `classifier.py` | 识别数据 + 用户设置 + 静态数据 | `ClassificationResult`（宝藏 / 养成材料 / 跳过，及匹配武器） | **纯函数**，无副作用 |
| Layer 2 认领 | `claimer.py` | 分类结果 + 扫描批次上下文 | `ClaimResult`（哪把武器接受、等级如何更新） | 维护**批次内**状态（数量上限、留大弃小、非降级、级联转移） |
| Layer 3 输出 | `log_builder.py` + `action_logic.py` | 分类 + 认领 + 当前锁定/弃用状态 | 日志文本 + 待执行动作列表 | 动作是**幂等**的：只把"当前状态"推向"目标状态" |

这一层拆分是理解整个项目行为的钥匙：**"该不该留"和"具体怎么点"被彻底分开**，所以设置项再多也只在 Layer 1/2 生效，而点击逻辑始终只有"锁定/解锁/弃用/取消弃用"四种。

### 5.6 前后端通信

**REST（前缀 `/api`）**

| 模块 | 典型接口 | 用途 |
| --- | --- | --- |
| `config` | `GET/POST /api/config`、`POST /api/config/reset` | 读写用户设置 |
| `scanner` | `/api/recognize_once`、`/api/toggle_scanning`、`/api/weapon_essence_data`、`/api/scanning_status` | 触发识别/扫描、取实时结果 |
| `profiles` | `/api/profiles/*`（账号 CRUD、`treasure_matrix`、规划与刷取建议） | 多账号与宝藏基质配置 |
| `static_data` | `/api/static/weapons`、`/essences`、`/energy_alluviums` 等 | 前端获取静态游戏数据 |
| `screenshot` | `/api/screenshot`、`/api/take_and_save_screenshot` | 监控页预览、调试截图 |
| `export` | `/api/export/*` | 宝藏基质图/表导入导出 |
| `update` | `/api/update/check`、`/install`、`/cancel` | 应用内更新 |
| `system` | `/api/version`、`/api/exit`、`/api/window/resize` | 版本、退出、窗口尺寸 |

**WebSocket（前缀 `/ws`）**

| 端点 | 方向 | 用途 |
| --- | --- | --- |
| `/ws/logs` | 后端 → 前端 | 实时日志（含历史回放，前端做 ANSI 转 HTML 与行数上限） |
| `/ws/events` | 后端 → 前端 | 结构事件，如 `profiles_changed` |
| `/ws/update/progress` | 后端 → 前端 | 更新下载/安装进度 |

静态资源另外挂了三处：`/api/data`（`resources/data`）、`/api/assets`（`resources/assets`）、`/api/images`（`resources/images`）。

---

## 6. 数据与配置文件

### 6.1 运行时用户数据（都在"根目录"，开发时是项目根，打包后是 exe 所在目录）

| 文件/目录 | 内容 | 写入方 |
| --- | --- | --- |
| `config.json` | 用户设置（动作策略、判定规则、更新源等），带 `version` 与链式迁移 | `UserSettingManager`（唯一写者） |
| `profiles.json` | 多账号 + 每账号的宝藏基质等级、优先级等 | `ProfileManager` |
| `custom_alluviums.json` | 自定义能量淤积点 | 对应服务 |
| `.env` | 服务配置（开发模式、端口、前端目录等） | 用户手工 |
| `logs/` | `log_YYYY-MM-DD.log`（文件日志恒为 TRACE）与更新状态文件 | 日志服务 / 更新器 |
| `screenshots/` | 调试与监控截图 | 截图服务 |
| `exports/` | 导出的基质图片/表格 | 导出接口 |

### 6.2 静态游戏数据（只读）

- 位置：`resources/data/v2/`（`Weapon.json`、`EssenceStat.json`、`WeaponType.json`、`RarityColor.json`、`EnergyAlluviums.json`），由 `scripts/transform_weapon_data.py` 从原始 `TableCfg` 生成。
- 加载方式：进程内**单例**，启动后首次使用时读取并建索引（按武器类型、按词条三元组）。
- 识别模板：`src/endfield_essence_recognizer/templates/`（`screenshot/` 为界面模板，`generated/` 为按词条名生成的文字模板）。

### 6.3 `.env` 配置项（前缀 `EER_`）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `EER_DEV_MODE` | `false` | `true` 时 pywebview 打开 `EER_DEV_URL`，且不挂载本地前端产物 |
| `EER_LOG_LEVEL` | `INFO` | 控制台与 WS 日志等级（文件恒 TRACE） |
| `EER_DEV_URL` | `http://localhost:3000` | 开发模式前端地址 |
| `EER_DIST_DIR` | 空 | 生产模式前端目录；为空则用包内 `webui_dist` |
| `EER_API_HOST` / `EER_API_PORT` | `localhost` / `325` | 本地 API 监听地址 |

---

## 7. 运行方法

### 7.1 前置条件

- **Windows**（项目只支持 Windows 开发与运行）；
- Python 3.12+ 与 [uv](https://docs.astral.sh/uv/)；
- Node.js LTS（前端）；
- WebView2 运行时（Win11 一般自带，缺失会白屏）；
- 运行时要**管理员权限**（否则捕获不到全局热键）；
- 游戏侧：简体中文、关闭 HDR、窗口完整可见、切到"贵重品库 → 武器基质"页面并保持前台；
- Rust 工具链：**仅打包**或修改更新器时需要。

### 7.2 安装依赖

```bash
uv sync --all-groups          # 后端 + 开发 + 构建依赖
cd frontend && npm install    # 前端依赖
```

### 7.3 准备静态游戏数据

`resources/` 是 submodule，且其中的 `data/v2` 体积较大：

```bash
git submodule update --init --recursive
```

如果该目录为空，可从[发行版](https://github.com/Logical-Byte/endfield-essence-recognizer/releases)下载资源，或按 `CONTRIBUTING.md` 用 `scripts/transform_weapon_data.py` 从游戏 `TableCfg` 生成到 `resources/data/v2/`。

> ⚠️ 数据缺失时，后端会在需要静态数据的地方报错（`StaticGameData` 加载失败 → `RuntimeError`），扫描与宝藏基质页无法正常工作。

### 7.4 开发模式（推荐日常开发）

```
.env:
EER_DEV_MODE=true
EER_DEV_URL=http://localhost:3000
```

```bash
# 终端 1：前端热更新
cd frontend && npm run dev

# 终端 2：后端 + pywebview（会打开窗口，也可以直接用浏览器访问 3000）
uv run eer
```

- Vite 已配置代理：`/api` 与 `/ws` 转发到 `127.0.0.1:325`；
- 开发模式下额外注册 `=` 热键，用于保存调试截图（`EER_DEV_MODE=true` 才生效）。

### 7.5 生产模式（本地验证打包效果）

```bash
cd frontend && npm run build && cd ..
# .env: EER_DEV_MODE=false，EER_DIST_DIR=frontend/dist
uv run eer
```

此时后端在 `/` 挂载前端产物，pywebview（或浏览器）访问 `http://localhost:325`。若 `EER_DIST_DIR` 为空，则使用包内 `webui_dist`——这也是 PyInstaller 打包后的运行方式。

### 7.6 基本使用方式

| 操作 | 效果 |
| --- | --- |
| `[` | 只识别当前选中的基质（分类 + 日志，不做任何点击） |
| `]` | 扫描全部基质并按设置自动锁定/弃用；扫描中再按一次可中断 |
| `\` | 切换"抢单"（武陵调度券）自动领取，仅支持 1920×1080 |
| `Alt+Delete` | 退出程序 |
| `=` | 仅开发模式：保存调试截图 |

`[` / `]` 注册失败时会回退到 `,` / `.`。

### 7.7 测试与代码检查

```bash
uv run pytest                        # 后端全部测试
uv run pytest tests -v --ci -ra      # 模拟 CI（跳过标了 skip_in_ci 的用例）
uv run ruff check .                  # 后端 lint
uv run ruff format --check .         # 后端格式
cd frontend && npm run test          # 前端单元测试
cd frontend && npm run type-check    # 前端类型检查
uv run pre-commit run --all-files    # 一次性跑 Python + 前端 + Rust 钩子
```

### 7.8 打包与发布（摘要）

```bash
uv sync --group build --no-dev
cd frontend && npm run build && cd ..
cargo build --release --manifest-path updater/Cargo.toml
uv run pyinstaller main.spec -y
uv run python scripts/generate_manifest.py --dist-dir dist/endfield-essence-recognizer
```

产物在 `dist/endfield-essence-recognizer`。正式发版由 `build-and-release.yml` 在打 tag 时自动完成（构建 → 生成完整包/增量包 → Release → 上传 CDN → 生成 `version.json`）。

**应用内更新链路**：前端调 `/api/update/install` → Python 下载并校验 → 生成 `_plan.json` → 启动 `_internal/eer_updater.exe` → 主程序退出后由 Rust 更新器按计划备份/替换文件（失败尽量回滚），用户数据（`config.json`、`profiles.json`、`logs/`、`screenshots/`、`.env`）受保护。细节见 `HOT_UPDATE_GUIDE.md`。

---

## 8. 常见改动的落点

| 想做什么 | 从哪里改 |
| --- | --- |
| 加一个设置项 | `schemas/user_setting.py`（别忘了升 `_VERSION` + 迁移 + 测试）→ `frontend/src/pages/settings.vue` → 使用该设置的判定/动作逻辑 |
| 改判定规则（怎么算宝藏） | `core/scanner/classifier.py`（Layer 1） |
| 改认领/数量上限策略 | `core/scanner/claimer.py`（Layer 2） |
| 改点击行为 | `core/scanner/action_logic.py` |
| 支持新分辨率/界面改动 | `core/layout/`（基准值 `res_1080p.py`，动态推导 `dynamic.py`） |
| 加一种识别目标 | `core/recognition/tasks/` 新增模板 profile + `dependencies/recognition.py` 注册 |
| 加一个接口 | `api/routes/*.py` + `api/router.py`；服务放 `services/`，依赖放 `dependencies/` |
| 加一个页面 | `frontend/src/pages/` + `router/index.ts`（导航栏由 `meta` 自动生成） |
| 改热键 | `hotkey_entrypoints.py` |

---

## 9. 代码阅读路线（建议顺序）

1. `src/endfield_essence_recognizer/__main__.py` → `server.py` → `lifespan.py`：搞清进程与启动顺序；
2. `api/router.py` 与 `api/routes/scanner.py`：看请求如何进入；
3. `services/scanner_service.py`：看线程生命周期；
4. `core/scanner/engine.py`：**最重要的文件**，一次扫描的全流程；
5. `core/scanner/classifier.py` → `claimer.py` → `action_logic.py`：判定三层；
6. `core/window/scaling.py` + `core/layout/dynamic.py`：为什么要"逻辑分辨率"；
7. `frontend/src/App.vue` + `router/index.ts` + 任意一个 `composables/*.ts`：前端如何连后端。

---

## 10. 注意事项与已知边界

- **平台与权限**：仅 Windows；需管理员权限；热键是全局的，可能与其它软件冲突（失败会回退或告警）。
- **游戏设置敏感**：HDR、非简体中文、窗口被遮挡、缩放比例非 100%、多显示器混用等都会导致大面积识别错误（README 的 FAQ 里都有对应条目）。
- **识别策略偏保守**：分数落在模糊区间或状态不确定时按"未识别/不操作"处理，因此可能出现"漏锁"，但尽量避免"错锁"。
- **抢单功能只支持 1920×1080**（引擎内有硬性检查）。
- **配置只有一个写者**：`config.json` 由 `UserSettingManager` 统一读写（含原子替换与备份），不要绕过它直接改文件，否则会与窗口尺寸写回等逻辑互相覆盖。
- **静态数据与模板是"版本耦合"的**：游戏界面或数据更新后，需要同步更新模板图与 `resources/data/v2`，否则识别会退化。
