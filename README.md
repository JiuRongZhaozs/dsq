# DSQ — DeepSeek Harness on Android

> 在 Android 手机上**免 root、免 Termux**，直接运行官方 DeepSeek Harness（DSH）完整 Web 界面的自包含 APK。

## 项目介绍

DSQ 是一个第三方 Android 外壳。它把官方 DSH 运行时连同精简的 Ubuntu 运行环境一起打包进 APK，让你在手机上像装普通 App 一样使用完整的 DeepSeek Harness——包括对话、工具调用、文件读写、shell、插件等。

核心原则：**不修改官方前后端**。DSQ 只负责"把官方 DSH 在手机上跑起来"，并额外提供一层手机操控能力（让 DSH 里的 AI 能反过来控制这台手机）。

## 亮点

- **免 root、免 Termux**：APK 自带 proot + Ubuntu rootfs，普通应用权限即可跑完整 DSH。
- **AI 控制手机**：通过无障碍 + Shizuku + 无线调试 ADB，让 DSH 里的 AI 读屏、点击、滑动、输入、截图，操作手机上的其他 App。
- **后台虚拟屏**：在独立 VirtualDisplay 里启动任意 App，AI 在虚拟屏截图/点击/滑动/按键，主屏不受影响，还能悬浮窗实时预览。
- **画中画 + 后台保活**：系统级画中画，回桌面/切后台不打断 AI 任务。
- **旧 WebView 完整兼容**：官方 UI 用了大量现代 CSS/JS，DSQ 内置兼容层，让旧系统 WebView 也能正常显示。

## 功能列表

- **官方 DSH 完整能力**：对话、工具调用、文件读写、shell、插件、会话管理。
- **主屏操控（AI 操作手机）**：
  - 无障碍服务：读屏、点击、滑动、输入、截图；
  - Shizuku / root / 无线调试 ADB 特权 shell 桥；
  - 剪贴板、通知、系统设置、使用时长等接口。
- **虚拟屏（vscreen）**：建真实 VirtualDisplay、启动 App、抓帧、预览浮窗、AI 工具注入点击/滑动/按键/文字。
- **画中画（PiP）**：系统默认画中画，进入后台自动切换，AI 操作期间自动暂停。
- **工具与权限页**：长按桌面图标进入，统一管理 Shizuku / 无障碍 / 虚拟屏 / 画中画授权。
- **会话修复**：启动时清理无效会话引用、修复旧版软链接、恢复空会话目录。

## 技术介绍

### 架构

```
┌─────────────────────────────────────────────┐
│  Android App（WebView 外壳 + 前台服务）        │
│  ├─ MainActivity：WebView 加载官方 DSH UI    │
│  ├─ DshService：前台服务，跑 proot 运行时      │
│  ├─ ShellBridge(3081)：root/Shizuku/ADB 桥    │
│  ├─ AccessibilityService(3181)：无障碍操控     │
│  └─ VsreenBridge(8999)：虚拟屏                 │
└─────────────────────────────────────────────┘
         │ proot 启动
         ▼
┌─────────────────────────────────────────────┐
│  内置 Ubuntu 24.04 arm64 rootfs（用户态）      │
│  官方 deepseek-harness-runtime-bin（未修改）   │
│  └─ dsh web --host 127.0.0.1（serve 官方 UI）  │
└─────────────────────────────────────────────┘
```

### 关键实现

- **运行环境**：APK 内打包精简 Ubuntu 24.04 arm64 rootfs；用 `proot`（Termux arm64 版）以普通应用权限启动官方 DSH 单文件运行时。
- **前端加载**：App 的 WebView 直接加载官方启动时打印的本地 Web UI 地址（含一次性 token）。
- **手机操控**：`ShellBridge`（优先 root，其次 Shizuku `newProcess`，统一执行 proot 内插件无法直接 spawn 的 Android 命令）+ 无障碍服务（读屏/手势/截图）+ 无线调试 ADB。
- **虚拟屏**：通过 `app_process` 以 shell 身份 `createVirtualDisplay`，用 ImageReader 抓帧，`input -d <displayId>` 注入点击/滑动。
- **WebView 兼容**：`dsh_compat.js` 补齐 AbortSignal / structuredClone / CSS anchor positioning / `color-mix()` / `light-dark()` 等旧 WebView 缺失能力。
- **数据持久化**：用户数据（`~/.dsh`）与工作区放在 rootfs 之外的 App 目录，更新 rootfs 不丢数据。

## 解决了什么问题

1. **手机跑不了官方 DSH**：官方只提供 Linux 运行时，没有 Android 版。DSQ 用 proot + rootfs 把完整环境塞进 APK，免 root 免 Termux。
2. **旧 WebView 打不开官方 UI**：官方前端依赖 Chromium 125+ 的现代 CSS/JS，老手机 WebView 会白屏/错位。DSQ 内置兼容层逐项降级补齐。
3. **AI 只能"说"不能"做"**：普通聊天 AI 碰不到手机。DSQ 接入无障碍 + Shizuku + ADB + 虚拟屏，让 AI 真正操作这台手机和它上面的 App。
4. **切后台任务就断**：前台服务 + 画中画 + 启动保活，让长任务在后台继续跑。
5. **会话数据容易丢**：启动时自动修复无效会话引用、软链接、空会话目录。

## 使用

1. 安装 APK 并打开。首次启动解压内置运行环境（约 300 MB），需要一点时间和存储。
2. 启动完成后直接显示官方 DSH Web 界面，在设置里配 API Key / 模型。
3. 需要手机操控权限时，长按桌面图标 →「工具与权限」，授权 Shizuku / 无障碍。
4. 无线调试 ADB：开发者选项 → 无线调试 → 打开，`adb pair` 配对一次后由插件自动维护连接。

要求：**Android 10+（API 29）、arm64-v8a**。

## 构建

工作流：[`.github/workflows/build-apk.yml`](.github/workflows/build-apk.yml)，每次 `main` 更新自动构建发布。

本地构建（需 JDK 17、Android SDK 35、Gradle 8.9、`patchelf`、`unzip`、`python3`）：

```sh
bash scripts/prepare-proot.sh
bash scripts/build-runtime.sh
gradle :app:assembleRelease
```

前端兼容单测：`node scripts/test-dsh-compat.mjs`、`node scripts/test-dsh-css.mjs`、`node scripts/test-dsh-anchor.mjs`。

## 已知限制

- Android 10（含云手机）默认关闭每屏焦点，虚拟屏的 `input -d` 点击/滑动会被 InputDispatcher 丢弃；Android 12 真机已验证可用。
- `/vscreen/text` 走 shell `input text`，中文等 Unicode 受限制。
- proot 是**用户态模拟 root，不是安全沙箱**；请只运行你信任的任务，API Key 保存在 App 私有目录。
- 公开签名密钥仅用于覆盖安装，不是正式发布者签名；本项目是第三方外壳，非 DeepSeek 官方发行物。

## 第三方组件

见 [NOTICE.md](NOTICE.md)。
