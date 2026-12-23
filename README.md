# AI Team Workbench · AI 员工群

把本机安装的多个 AI 编程助手 CLI 拉进同一个类微信群聊工作台，按项目文件夹协作，并附带原生 Android 远程伴侣端。

> A lightweight Windows desktop multi-agent group-chat workbench (Tkinter + [TkWebUI](https://github.com/bvb6417/tkwebui))
> that orchestrates local AI CLIs (**Antigravity**, **Codex**, **Claude Code**, **DeepSeek Harness**, and custom CLI templates)
> inside project-scoped conversations, paired with a native Android companion app secured by Android Keystore ECDSA P-256 keys.

> [!WARNING]
> **关于 Claude Code 的使用风险提示**：**不建议通过本程序使用 Claude Code**。如仍选择通过本程序调用 Claude Code，由此导致的账号封禁或任何其他后果均由使用者自行承担，与本程序及作者无关。

## 核心特性

### 1. 多 AI CLI 群聊编排
- **开箱自动发现**：免配置探测本机已安装的 `Antigravity (agy)`、`Codex`（支持 MSIX 桌面版内置 `codex.exe` 与独立 CLI）、`Claude Code`、`DeepSeek Harness (dsh)` 以及自定义 CLI 命令模板，直接读取各工具本地默认模型与登录态。
- **群聊 `@` 调度与续聊**：通过输入栏点击头像或 `@` 呼唤单个或多个 AI 员工（支持串行 / 并行派发与自动回复接力）；后续不带 `@` 的追问自动延续上次对话的员工，并在对话内保留各 CLI 原生会话 ID（Session Resume）实现增量上下文同步。
- **双端同步审批与过程提问**：支持 **Antigravity**、**Codex**、**Claude Code**（ConPTY + Hooks 交互模式）与 **DeepSeek Harness**（Cordis 桥接插件）在运行中途发起工具审批或多项选择题/自由输入询问；电脑端与 Android 手机端实时同步弹窗，任一端确认后自动同步关闭另一端。
- **时间线过程展示、额度查询与实时纠偏**：按时间顺序折叠展示思考过程、工具调用与耗时摘要；支持免开对话直查 Codex / Antigravity 账号剩余额度、支持 Codex 速度档位切换、运行中随时中断、中途追加纠偏指令（Steer）以及多轮请求队列调度。
- **本机外部会话导入**：只读扫描本机 Codex / Antigravity / Claude App 与 CLI 的历史对话，一键引入工作台继续推进。

### 2. 项目工作区与类微信桌面端
- **项目 → 对话两级树**：每个项目可绑定一个主工作目录及多个附加目录，消息、会话、项目与信任设备全部保存在项目根目录下的 `data/app.db`（SQLite），运行数据与源码完全隔离。
- **富文本与工程协作体验**：基于 `Tkinter` + `tkwebui` 构建，支持 Markdown 代码块与表格、高分屏 LaTeX 数学公式渲染（`matplotlib` mathtext）、图片粘贴/拖放与内联缩略图预览、可点击本地文件链接，以及不调用真实 CLI 的模拟演示模式。

### 3. 原生 Android 手机端远程控制
- **局域网 + 公网穿透**：桌面端内置 HTTP + SSE 远程服务；公网模式并行竞速 `cloudflared` 与 Windows 内置 OpenSSH 隧道（`localhost.run` / `serveo` / `pinggy`），并通过 DoH 固定 IP 探测验证外网可达性，避免系统负 DNS 缓存。
- **硬件级设备信任**：Android 端首次配对时在 **Android Keystore** 中生成硬件绑定 ECDSA P-256 密钥对，并结合 `ANDROID_ID` 上报公钥指纹；桌面端扫码并人工确认后方可访问，所有请求均附带时间戳与 nonce 签名校验。
- **移动端原生能力**：支持 SSE 实时流式输出与过程时间线折叠、双端同步工具审批与过程选择询问、手机端额度查询、离线 KaTeX 公式与本地图片/消息 LRU 磁盘缓存、文件分片上传与预览、语音朗读模式（电脑端 Edge Neural TTS 合成 + 手机端前台服务保活播报）。

## 快速开始（Windows 桌面端）

### 环境要求
- Windows 10 / 11
- Python 3.10+（推荐 3.11+）
- 至少安装一种本地 AI CLI（如 `codex`、`claude`、`agy`、`dsh`），或开启软件设置中的「模拟演示模式」先体验界面

### 安装依赖与启动

```bash
git clone https://github.com/bvb6417/ai-team-workbench.git
cd ai-team-workbench
pip install -r requirements.txt
python main.py
```

在 Windows 上安装依赖后，也可直接双击 `main.py` 启动。

> 说明：
> - `tkwebui[native]` 用于桌面端现代控件样式与高分屏适配；若在非 AMD64 或 Python 3.14+ 环境，可直接安装 `tkwebui`。
> - `pywinpty` 用于启用 Claude Code 原生交互模式（ConPTY + Hooks）；未安装时会自动降级为流式 JSON 模式。
> - `matplotlib` / `numpy` 用于桌面端 LaTeX 公式渲染，`edge-tts` 用于手机端语音播报合成；未安装时对应功能会自动降级，不影响主聊天流程。
> - 如需手机端公网直连，可将 `cloudflared.exe` 放在程序根目录、`bin/` 目录或系统 `PATH` 中；未放置时会自动回退内置 OpenSSH 隧道。

## 构建 Android 手机端（可选）

`mobile_android/` 采用纯官方 Android SDK 34 工具链（`aapt2`、`javac`、`d8`、`zipalign`、`apksigner`）直出 APK，**不依赖 Gradle**。

### 前置准备
1. 安装 JDK 17+（确保 `java`、`javac`、`keytool` 在 `PATH` 中）与 Android SDK 34（`ANDROID_HOME` 或 `%LOCALAPPDATA%\Android\Sdk` 下包含 `platforms/android-34/android.jar` 及对应 `build-tools`）。
2. 下载 [ZXing Core 3.5.3](https://repo1.maven.org/maven2/com/google/zxing/core/3.5.3/core-3.5.3.jar) 并保存为 `mobile_android/libs/zxing-core-3.5.3.jar`（或通过环境变量 `ZXING_CORE_JAR` 指定路径）。

### 编译与签名

```bash
# 可选：自定义本地签名密钥路径与口令（首次运行若不存在会自动生成本地 jks）
set AITEAM_KEYSTORE=mobile_android/release_keystore.jks
set AITEAM_KEY_ALIAS=aiteam_release
set AITEAM_KEY_PASS=your_secure_password

python mobile_android/build_apk.py
```

构建完成后会在项目根目录生成 `AI员工群手机端.apk`。请勿将个人签名文件 `*.jks` 提交至公开仓库。

## 目录结构

```text
ai-team-workbench/
├── main.py                     # 桌面端入口（双击 / python main.py）
├── requirements.txt            # Python 依赖清单
├── app/
│   ├── engines.py              # CLI / App 自动探测、流式执行与交互审批/提问适配层
│   ├── dsh_bridge.mjs          # DeepSeek Harness (dsh) 过程提问与审批 Cordis 桥接插件
│   ├── quota.py                # Codex / Antigravity 本地账号剩余额度查询
│   ├── orchestrator.py         # 群聊调度、接力、排队、实时纠偏与朗读双轨编排
│   ├── external_history.py     # 本地 Codex / Antigravity / Claude 历史对话只读扫描
│   ├── storage.py              # SQLite 持久化层（data/app.db）
│   ├── models.py               # 项目、对话、消息、员工、信任设备与设置模型
│   ├── paths.py                # 源码 / 打包兼容路径与数据目录隔离
│   ├── remote_server.py        # Android 伴侣端 HTTP + SSE 鉴权服务
│   ├── remote_tunnel.py        # Cloudflare / OpenSSH 并行竞速公网 HTTPS 隧道桥接
│   ├── tts_engine.py           # 宿主端 Edge Neural TTS 合成与 LRU 缓存
│   ├── ui_main.py              # 主窗口（项目树、聊天区、员工配置、手机互联、额度与设置）
│   ├── ui_chat_area.py         # 虚拟化聊天画布、过程时间线、气泡、代码块、表格与内联预览
│   ├── ui_project_tree.py      # 单画布项目→对话树侧边栏
│   ├── ui_dialogs.py           # 新建项目、员工编辑、审批/提问弹窗、@弹窗与外部会话导入
│   ├── ui_icons.py             # 抗锯齿图标、头像合成与配对二维码生成
│   ├── markdown_render.py      # Markdown 块级解析器
│   └── latex_render.py         # LaTeX 高分屏公式渲染器
├── assets/                     # 应用图标与默认引擎头像
└── mobile_android/             # 原生 Android 伴侣端源码、WebView UI、离线 KaTeX 与构建脚本
```

## 数据与隐私说明

- 所有对话记录、SQLite 数据库、托管工作区、信任设备记录及手机端上传文件均仅存储在本地 `data/` 目录（已在 `.gitignore` 中排除），程序不设任何云端中转或遥测上报。
- 手机端远程连接默认关闭，需手动开启并通过本机扫码审批绑定硬件密钥。

## 致谢与许可

- 本项目以 [MIT License](LICENSE) 开源。
- 桌面端界面使用 [TkWebUI](https://github.com/bvb6417/tkwebui)（MIT）。
- 手机端离线公式渲染内置 [KaTeX](https://katex.org/)（MIT），二维码离线识别依赖 [ZXing](https://github.com/zxing/zxing)（Apache-2.0）。
