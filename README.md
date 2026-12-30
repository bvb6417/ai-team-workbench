# AI Team Workbench · AI 员工群

把本机安装的多个 AI 编程助手 CLI 拉进同一个类微信群聊工作台，按项目文件夹或独立临时会话协作，并附带原生 Android 远程伴侣端。

**v2.0.0 起，桌面端已由 Python / Tkinter 全面重构为全 Rust + GPUI 原生架构**：单文件可执行程序，无需 Python 环境或浏览器内核，关闭窗口后仅保留轻量 Rust 后台常驻托盘。

> A full-Rust + [GPUI](https://www.gpui.rs/) native desktop multi-agent group-chat workbench
> that orchestrates local AI CLIs (**Antigravity**, **Codex**, **Claude Code**, **DeepSeek Harness**, and custom CLI templates)
> inside project-scoped or scratch conversations, paired with a native Android companion app secured by Android Keystore ECDSA P-256 keys.

> [!WARNING]
> **关于 Claude Code 的使用风险提示**：**不建议通过本程序使用 Claude Code**。如仍选择通过本程序调用 Claude Code，由此导致的账号封禁或任何其他后果均由使用者自行承担，与本程序及作者无关。

## 界面预览

### Windows 原生桌面端（Rust + GPUI）

| 多 AI 群聊工作台（一体化标题栏 · 过程折叠 · 表格 · 2D LaTeX 公式 · 双窗电池额度） |
| :---: |
| ![桌面端主工作台](docs/screenshots/desktop-chat.png) |

| AI 员工管理、本地 CLI 探测与动态模型 / 思考强度读取 |
| :---: |
| ![AI 员工与引擎配置](docs/screenshots/desktop-employees.png) |

### Android 手机伴侣端

<table>
  <tr>
    <td align="center" width="33%">
      <img src="docs/screenshots/mobile-chat.png" width="260" alt="手机端群聊与离线 KaTeX 渲染" /><br/>
      <sub>群聊流式回复、离线 KaTeX 与快捷 @ 栏</sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/screenshots/mobile-question.png" width="260" alt="手机端同步过程询问弹窗" /><br/>
      <sub>桌面 / 手机双端同步过程询问弹窗</sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/screenshots/mobile-drawer.png" width="260" alt="手机端项目与本机外部会话抽屉" /><br/>
      <sub>项目对话树与本机 CLI/App 会话抽屉</sub>
    </td>
  </tr>
</table>

## 核心特性

### 1. 全 Rust + GPUI 原生桌面端（v2.0.0）
- **单文件、零依赖、常驻轻量**：前后端全部采用 Rust 原生实现（GPUI GPU 加速渲染 + Tokio / SQLite / Rustls 后台），不依赖 Python、Electron 或 WebView2。关闭主窗口后自动释放渲染界面，仅保留后台服务常驻系统托盘（本机实测后台工作集约 16–22 MB，打开窗口冷启 < 1 秒），再次双击 EXE 或托盘点击即可唤回。
- **单文件自包含运行**：默认图标与模型头像已内嵌至可执行文件，下载单个 EXE 放到任意目录即可双击启动；全部运行数据与 SQLite 数据库（`data/app.db`）保存在程序同目录 `data/` 下，不向 C 盘写入残留。
- **多模式工作区导航**：支持「会话平铺视图（按运行中 / 未读 / 置顶 / 最近排序，展示最后回复模型图标与右侧未读计数）」与「项目目录树视图」一键切换；支持有项目绑定对话与隔离临时目录的「无项目对话」。
- **高可读富文本与工程协作**：
  - 原生 Markdown 渲染（自适应宽表格、代码块语法高亮与一键复制、2D 矢量 LaTeX 公式渲染）；
  - 正常框选 + `Ctrl+C` 复制表格自动附带 `CF_HTML` + TSV 可直接带格式粘贴到 Excel，选中含公式文本自动附带 MathML 可直接粘贴为 Word 原生公式；
  - 正文文件引用自动挂载 Windows 系统默认文件类型图标，左键打开/预览、右键零闪现弹出文件操作菜单（复制文件实体、打开文件/文件夹、定位所在目录、复制路径）；
  - 内置仿 Codex 风格浮层图片/视频预览器，支持滚轮定点缩放、鼠标拖拽平移、右键操作与点击空白处直接关闭。

### 2. 多 AI CLI 群聊编排
- **开箱自动探测本地 CLI 配置**：自动发现本机安装的 `Antigravity (agy)`、`Codex`、`Claude Code`、`DeepSeek Harness (dsh)` 及自定义 CLI，直接从各工具本地配置文件与 CLI 动态读取可用模型与思考强度档位。
- **群聊 `@` 调度、实时插话与会话续接**：点击输入栏员工头像或输入 `@` 呼唤单个或多个 AI 员工；支持运行中随时停止、中途实时插话（Steer）、排队插队与自动接力；跨轮自动复用各 CLI 原生 Session ID 实现上下文续接；Claude Code 在 Windows 上采用原生 ConPTY 交互模式执行。
- **双重折叠过程时间线**：实时流式展示思考过程、文件读取与命令调用，过长步骤自动收起较早记录，正文输出完成后自动折叠并保留完整展开能力。
- **缓存 + 周期刷新双窗电池额度**：输入栏直接以 `5h` / `7d` 电池百分比（及 DeepSeek API 余额）展示本地缓存额度，点击展开浮层明细并支持手动刷新。
- **双端同步审批 / 过程提问与外部会话导入**：支持在桌面端与 Android 手机端同步确认工具审批与多选询问，并支持只读扫描导入本机 Codex / Antigravity / Claude 历史对话。

### 3. 原生 Android 手机端远程控制（v1.4.4）
- **局域网 + 公网穿透**：桌面端内置 HTTP + SSE 远程服务，已配置时随启动自动拉起；支持局域网直连、自定义固定 HTTPS 域名、自建 VPS SSH 反向隧道及 Cloudflare / OpenSSH 公网隧道并行竞速（IP-literal DoH 探测规避负 DNS 缓存）。
- **硬件级设备信任**：Android 端首次配对在 **Android Keystore** 中生成硬件绑定 ECDSA P-256 密钥对，桌面端扫码人工批准后，所有请求均附带时间戳与 nonce 签名校验。
- **移动端原生体验**：支持 SSE 实时流式输出与断网快速重连（v1.4.4 优化切网与亮屏恢复）、双端同步过程询问、手机端额度查询、离线 KaTeX 公式渲染、电脑文件浏览与 UDP 直连分片传输。

## 快速开始

### 方式一：直接下载发布版（推荐）

前往 [Releases](https://github.com/bvb6417/ai-team-workbench/releases) 下载对应安装包：

- **Windows 桌面端**：下载 `AI-Team-Workbench-Windows-x64-v2.0.0.exe`，放到任意本地目录直接双击启动（无需安装 Python 或额外运行库）。
- **Android 手机端**：下载 `AI-Team-Workbench-Android-v1.4.4.apk` 安装到手机，在桌面端「手机」页面扫码配对。

> 前置条件：本机至少安装并登录一种 AI CLI（如 `codex`、`agy`、`claude`、`dsh`），或开启软件「设置 → 模拟演示模式」免 CLI 体验界面。
> 如需使用内置 `cloudflared` 公网穿透，可将 `cloudflared.exe` 放在程序同目录或系统 `PATH` 中；未放置时自动回退内置 OpenSSH 隧道或自建 SSH 隧道。

### 方式二：从源码编译桌面端（Rust）

#### 环境要求
- Rust 工具链（支持 `edition = 2024`，建议 Rust 1.85+）
- Windows 10 / 11 + Visual Studio C++ Build Tools（包含 Windows SDK `rc.exe` 用于嵌入程序图标与版本信息）

仓库已包含本地打补丁的 `vendor/gpui` 与 `vendor/gpui-component`，克隆后直接编译即可：

```bash
git clone https://github.com/bvb6417/ai-team-workbench.git
cd ai-team-workbench
cargo test
cargo build --release
```

编译产物位于 `target/release/team-native.exe`，可直接运行或重命名为 `AI员工群.exe` 放到任意目录双击启动。

### 方式三：从源码编译 Android 手机端（可选）

`mobile_android/` 采用纯官方 Android SDK 34 工具链（`aapt2`、`javac`、`d8`、`zipalign`、`apksigner`）直出 APK，**不依赖 Gradle**。

1. 安装 JDK 17+ 与 Android SDK 34（确保 `ANDROID_HOME` 或 `%LOCALAPPDATA%\Android\Sdk` 下包含 `platforms/android-34/android.jar` 及 `build-tools`）。
2. 下载 [ZXing Core 3.5.3](https://repo1.maven.org/maven2/com/google/zxing/core/3.5.3/core-3.5.3.jar) 保存为 `mobile_android/libs/zxing-core-3.5.3.jar`（或通过环境变量 `ZXING_CORE_JAR` 指定）。

```bash
# 可选：自定义本地签名密钥路径与口令（首次运行自动生成本地 jks）
set AITEAM_KEYSTORE=mobile_android/release_keystore.jks
set AITEAM_KEY_ALIAS=aiteam_release
set AITEAM_KEY_PASS=your_secure_password

python mobile_android/build_apk.py
```

构建完成后会在根目录生成 `AI员工群手机端.apk`。请勿将个人签名文件 `*.jks` 提交至公开仓库。

## 目录结构

```text
ai-team-workbench/
├── Cargo.toml                  # Rust 工程配置与本地 vendor patch 声明
├── Cargo.lock                  # 锁定依赖版本
├── build.rs                    # Windows 程序图标与 VERSIONINFO 资源嵌入
├── src/
│   ├── main.rs                 # 双进程入口（后台宿主 / GPUI 窗口）
│   ├── host.rs                 # 后台常驻宿主、状态快照、单实例与内嵌资源释放
│   ├── scheduler.rs            # 多员工并发调度、排队、插话与接力
│   ├── engines.rs              # AGY / Codex / Claude / DeepSeek CLI 流式协议适配
│   ├── claude_pty.rs           # Windows ConPTY 伪终端交互模式驱动
│   ├── tools.rs                # CLI 自动探测、动态模型/强度读取、额度查询与路径清洗
│   ├── storage.rs              # SQLite 持久化层（兼容旧版 app.db 迁移）
│   ├── timeline.rs             # 双重折叠时间线归并与摘要
│   ├── math.rs                 # 2D LaTeX 矢量公式渲染与 MathML 转换
│   ├── mobile.rs               # 手机伴侣端鉴权、配对、SSE 推送与远程文件访问
│   ├── http_srv.rs             # 轻量原生 HTTP / SSE 服务
│   ├── peer.rs                 # STUN 探测与加密 UDP 直连分片传输
│   ├── tunnel.rs               # Cloudflare / OpenSSH / 自定义隧道管理与 DoH 探活
│   ├── desktop.rs              # 系统托盘、通知、单实例唤醒与窗口宿主管理
│   ├── ui.rs                   # GPUI 主视图、一体化标题栏、电池额度与弹窗浮层
│   └── ui/                     # chat / nav / preview / files / native / panels / editor / video
├── vendor/
│   ├── gpui/                   # GPUI 0.2.2（含 DirectX 字形图集内存回收与路径定位修复）
│   └── gpui-component/         # gpui-component 0.5.1（含跨行选区、富文本剪贴板与链接交互修复）
├── fixtures/                   # 自动化测试用模拟 CLI 夹具
├── assets/                     # 应用图标与默认引擎头像
├── docs/screenshots/           # README 展示用脱敏截图
└── mobile_android/             # 原生 Android 伴侣端源码（v1.4.4）、离线 KaTeX 与构建脚本
```

## 数据与隐私说明

- 本地会话记录、SQLite 数据库（`data/app.db`）、个人头像、附件、上传文件与签名密钥均在 `.gitignore` 中排除，不随源码发布。
- 桌面端远程服务默认关闭；配对前请确认设备归属。**已授权的手机可以浏览和下载电脑当前用户可读取的文件，范围包括项目目录以外的文件。** 设备停用后请及时在桌面端撤销授权。
- UDP 直连协商会向公共 STUN 服务请求外网地址，并与已配对设备交换连接候选地址。

## 致谢与许可

- 本项目以 [MIT License](LICENSE) 开源。
- 桌面端基于 [GPUI](https://github.com/zed-industries/zed)（Apache-2.0）与 [gpui-component](https://github.com/longbridge/gpui-component)（Apache-2.0）构建。
- 手机端离线公式渲染内置 [KaTeX](https://katex.org/)（MIT），二维码离线识别依赖 [ZXing](https://github.com/zxing/zxing)（Apache-2.0）。
