# DSQ — DeepSeek Harness on Android (unofficial wrapper)

在 Android 手机上**免 root、免 Termux** 直接运行官方 DeepSeek Harness（DSH）Web 界面的自包含 APK。

本项目只新增 Android 外壳和 Linux 运行环境，**不修改官方 DSH 源码，也不重写官方 UI**：

- APK 内打包一个最小的 Ubuntu 24.04 arm64 rootfs（用户态）；
- rootfs 中放入**官方未修改**的 `deepseek-harness-runtime-bin` Linux arm64 单文件运行时；
- App 用 `proot`（Termux 的 arm64 版本）以普通应用权限启动该运行时，执行 `dsh web --host 127.0.0.1 --port 0 --no-open`；
- App 的 WebView 直接加载官方启动时打印的本地 Web UI 地址（含一次性 token）；
- 用户数据（`~/.dsh`）与工作区放在 rootfs 之外的 App 目录，更新 rootfs 不会丢失。

## 获取 APK

每次 `main` 分支更新都会由 GitHub Actions 自动构建并发布：

- 下载：[apk-latest / dsh-android.apk](https://github.com/JiuRongZhaozs/dsq/releases/tag/apk-latest)
- 同一个构建也能在 Actions 的 `dsh-android-apk` 产物中下载。

要求：**Android 10+（API 29）、arm64-v8a**。

## 使用

1. 安装 APK 并打开。首次启动会解压内置运行环境（约 300 MB 数据），需要一点时间和存储空间。
2. 启动完成后会直接显示官方 DSH Web 界面。在界面的设置中配置 API Key / 模型等。
3. 运行期间会有前台通知；点通知里的“停止”可以结束运行时。
4. 工作区位于 App 外部文件目录的 `workspace` 子目录，`~/.dsh` 数据保存在 App 私有目录的 `home` 下。
5. DeepSeek 账号登录会在 App 内弹出一个授权页 WebView（对应官方 Web 的“新标签页”登录流程），登录完成后自动关闭；也可以按系统返回键关闭授权页。
6. 运行环境优先从 APK 资源读取；若个别设备无法通过 AssetManager 打开大资源，会回退为直接读取 APK 内的 zip 条目；若 APK 本身缺少该资源（例如不完整安装包），会尝试从 GitHub Release 下载对应的 `rootfs-<sha256>.bin` 并做 SHA-256 校验。
7. 对较旧系统 WebView 注入 AbortSignal.any / AbortSignal.timeout / structuredClone / Object.hasOwn / crypto.randomUUID / Promise.withResolvers / Iterator / URL.canParse 等兼容补齐，避免旧 WebView 打开官方界面时白屏；空白登录弹窗在拿到授权 URL 前不会覆盖主界面。若系统 WebView 不支持 document-start 注入（例如部分 Chromium 83–100 的 ColorOS 11 设备），会退回到由 App 拦截本机页面 HTML 并在 `<head>` 注入兼容脚本。
8. 启动前会检查工作区会话索引：如果某个会话从未落盘（空会话被系统杀进程）或日志文件已丢失，会在启动 DSH 前把无效引用从 `workspace.json` 移除并清理对应的投影缓存，避免打开时出现 `ENOENT: ... session.v4.jsonl.zstd`；原始索引会备份为 `workspace.json.bak`，有日志的会话不会被触碰。
9. 启动状态页会显示应用版本；v1.0.7 起会话修复还会删除只有 `session.lock` 而没有日志文件的空会话目录，并修正 proot `link2symlink` 回退时 `PROOT_L2S_DIR` 的规范路径绑定，避免部分设备上会话日志因硬链接模拟失败而始终无法落盘。
45. v1.29.0 虚拟屏调用不做特权预检：`ShellBridge.pushFile` 与 `startLongRunning` 不再按缓存的 root/Shizuku 标记提前拦截，直接尝试 root / Shizuku 通道，失败才返回实际错误；配合 v1.28.0 的工具始终显示与核心按需启动，虚拟屏工具从注册到实际调用都不再检查 root/Shizuku/无障碍状态，只要有无线调试启动的 Shizuku（或 root）通道即可用。

44. v1.28.0 虚拟屏工具按需加载：`dsh-tool-vscreen` 启动阶段不再检查 root/Shizuku/无障碍，`android_vscreen_*` 工具始终注册显示、不隐藏；只有实际调用工具时才按需启动虚拟屏核心（8998），移除 `VsreenBridge.ensureCore` 的特权预检查，由实际启动尝试返回错误；工具说明改为“无线调试启动的 Shizuku（或 root）”。

43. v1.26.0 项目收尾：整理最终能力/使用方式/已知限制（见“项目收尾”章节）；功能代码与 v1.25.0 一致，仅版本号与文档更新。
10. v1.0.8 继续修复旧版 `link2symlink` 留下的会话日志：这些日志是软链接，旧版本指向非规范路径 `/data/user/0/.../rootfs/.l2s/...`，而新版只绑定了 `/data/data/...`，导致文件在宿主存在、在 proot 内却报 ENOENT。启动时会把此类软链接改写到规范路径，并在 proot 中同时绑定新旧 `.l2s` 路径，旧会话无需删除即可恢复打开。
11. v1.0.9 修复手机窄屏下官方目录选择器的显示问题：官方对话框是双栏 Miller 浏览器，两栏最小宽度合计超过手机宽度时会横向滚动；新建文件夹后界面自动滚动到右侧“新建文件夹的内容（空）”一栏，把左侧“主目录”列表挤出屏幕，看起来像文件夹没创建。兼容脚本在窄屏下让两栏按可用宽度收缩并保持可见，同时把选中的新文件夹滚动到可视区域。
12. 官方 Web 前端大量使用现代 CSS（`@scope`、CSS anchor positioning、`light-dark()`、`dvh`、`:has()`、container queries、`color-mix()` 等）和较新的 JS API；旧版系统 WebView 无法完全靠 JS polyfill 补齐，会出现菜单错位、弹窗高度异常、目录列表显示不全等问题。v1.0.10 起启动页显示系统 WebView 版本，Chromium < 125 时弹窗提示并可直接打开 WebView 应用信息；兼容脚本补充 `String.prototype.toWellFormed`/`isWellFormed`/`at`，并在不支持 `dvh` 的旧 WebView 上自动把注入样式中的动态视口单位降级为 `vh/vw`，并给目录选择器补上明确的弹窗高度回退。
13. v1.0.11 修复旧 WebView（如 Chromium 97）上设置界面“很拥挤”的布局问题：官方设置面板用 `@media (width<=767px)` 这种 Level 4 范围语法切换到手机全屏布局，而该语法需要 Chromium 104+；旧内核直接忽略整段规则，设置面板仍按 824px 桌面双栏布局塞在手机屏幕里。兼容脚本检测到不支持时自动把媒体查询范围语法改写为经典 `(max-width: ...)`/`(min-width: ...)`，并把仅按宽度判断的 `@container` 规则降级为等效 `@media`，使设置导航变成手机横向条、内容区占满屏幕，同时改善模型/插件等内页的窄屏排版。
14. v1.0.12 为旧 WebView 补齐 CSS anchor positioning 的运行时回退：官方菜单（账号菜单、设置里的下拉菜单、模型选择器、子菜单等）依赖 Chromium 125+ 的 CSS anchor positioning 定位；不支持时按最近一次点击/键盘操作的触发器（或上下文菜单坐标）自行计算并设置菜单坐标，避免菜单落到屏幕右下角或错位。现代 WebView 继续使用原生 CSS 定位；旧 WebView 菜单也能贴近触发器并保持在视口内。
15. v1.0.13 补回旧 WebView 丢失的视觉/动效并扩大选择类弹框覆盖：按 CSS Color 5（预乘 alpha 的 srgb 混合）在运行时解析 `color-mix()`，按当前 `color-scheme` 解析 `light-dark()`，恢复悬停底色、状态色、半透明描边和阴影；把 `translate`/`scale`/`rotate` 单独变换属性降级为 `transform`（修复提示气泡居中/箭头及部分关键帧动效）；anchor 回退额外覆盖定时任务选择/时间选择、插件源选择、子代理面板、菜单和弹出层，并把触发记录扩展到非按钮的自定义点击区域。
16. v1.0.14 修复登录和外部链接不跳系统浏览器：官方登录会先 `window.open('about:blank')` 预开一个弹窗，拿到授权地址后再把弹窗导航到 DeepSeek 授权页；此前弹窗里的外链被应用内隐藏 WebView 接管，所以登录留在应用内。现在弹窗只把 `127.0.0.1`/`localhost` 的本地页面留在应用内，授权页和其他外部 URL 一律交给系统浏览器打开（系统没有浏览器时回退应用内），并在切换后自动关闭隐藏弹窗；“意见反馈”等 `window.open` 外链也会走系统浏览器。OAuth 回调仍请求本机 DSH 的 `/oauth/callback`，主 WebView 收到登录状态后自动完成登录，返回应用即可使用。
17. v1.0.15 让顶部状态栏和底部导航栏像浏览器一样跟随页面配色：此前主题把状态栏固定为深色 `#0B1220`，而 DSH 默认是白底，所以顶部出现一条黑块。现在兼容脚本把页面解析后的背景色和明暗主题通过 `[dsq-theme]` 上报，安卓壳同步设置状态栏/导航栏颜色和图标深浅；浅色页面为白底深色图标，深色主题自动切为 `#151517` 浅色图标，设置里切换主题时实时跟随；启动加载页仍保持深色状态栏。
18. v1.1.0 开始补 Android 12 系统能力（第一阶段）：声明 `resizeableActivity` 支持分屏/小窗/自由窗口，`supportsPictureInPicture` 支持画中画（Android 12+ 用 `setAutoEnterEnabled`，Android 10/11 在 `onUserLeaveHint` 进入 9:16 画中画；打开外部浏览器、文件选择或悬浮窗时不误触发）；新增系统悬浮窗服务 `DshOverlayService`（悬浮球 + 可拖动/最小化/展开/关闭的 DSH 悬浮 WebView，需要“显示在其他应用上层”权限，首次启动有引导，也可从通知栏“悬浮窗”按钮打开，悬浮 WebView 共享 DSH 服务和 Cookie 并带兼容脚本）；补充 `values-v31` 的 Android 12 SplashScreen 主题。Shizuku + 无障碍 + vscreen 后台虚拟屏 + DSH 工具层在下一阶段接入。
19. v1.2.0 Android 12 能力第二阶段（手机操控基础）：接入 Shizuku SDK（本地 AAR，`ShizukuProvider` + 授权请求）；新增 App 侧特权 shell 桥 `ShellBridge`（127.0.0.1:3081，`X-DSH-Token`/body token 校验，优先 root，其次 Shizuku `newProcess`，统一执行 proot 内插件无法直接 spawn 的 Android 命令）；移植无障碍服务 `AccessibilityService`（固定端口 3181，读屏/点击/手势/全局操作/Android 11+ 截图，截图写入外部文件目录并同路径绑定进 proot）；自动安装 3 个基础 DSH 工具插件（`tool-accessibility`、`tool-android`、`tool-shizuku`；`tool-vscreen` 留到虚拟屏阶段）到持久 `$DSH_HOME` 的 profile 并合并 `cordis.patch.yml`，插件通过 App `/shell` 桥和 3181 无障碍服务工作；通知栏新增“工具”按钮显示 root/Shizuku/无障碍/悬浮窗状态并引导授权。vscreen 后台虚拟屏核心与 8999 桥在下一阶段接入。
20. v1.3.0 接入后台虚拟屏 vscreen：移植 shell/root 侧虚拟屏核心（`vscreen/{Main,FakeContext,Workarounds}.java`，由 `scripts/build-vscreen.sh` 打成 `assets/vscreen_shizuku.jar`），通过 `app_process` 以 shell 身份创建独立 `VirtualDisplay`、启动任意 App 到虚拟屏、注入点击/滑动/按键、ImageReader 抓帧；新增 App 侧 `VsreenBridge`（127.0.0.1:8999，token 校验）：按需把 jar 通过 root/Shizuku 写入 `/data/local/tmp`，拉起 8998 核心并代理请求；`/vscreen/see` 改为向核心取 base64 图片并写入 App 外部目录、返回 proot 可见路径，避免 shell 与 proot 存储权限不一致；启用 `tool-vscreen` 插件，AI 可用 `android_vscreen_*` 工具在虚拟屏操作其他 App（也可把 DSH 自身启动到虚拟屏），主屏可继续使用；悬浮窗/无障碍/画中画保持上一版能力。
21. v1.4.0 补齐工具链体验：虚拟屏创建后自动弹出可拖动的实时预览悬浮窗（`VsreenPreview`，轮询 8998 `/vscreen/preview` 显示 JPEG，带关闭按钮，关闭虚拟屏或重复失败自动隐藏；未授权悬浮窗时只跳过预览，AI 仍可截图）；`/vscreen/close` 时同步隐藏预览；App 本地服务补齐 `/overlay`（控制 DSH 悬浮窗）、`/clipboard`（读写剪贴板）、`/notify`（发送通知）、`/setting`（写系统设置和音量，需特殊权限）、`/usage`（UsageStats 使用时长，需“使用情况访问”权限），`tool-android` / `tool-shizuku` 不再对这些接口报“暂未实现”；根清单声明 `PACKAGE_USAGE_STATS`、`WRITE_SETTINGS`。虚拟屏预览已在云手机用 mock 核心验证出图与关闭；真实 VirtualDisplay、root/Shizuku 路径仍需 Android 12 真机验证。
22. v1.5.0 提升虚拟屏核心启动可靠性：改为像参考实现一样持有常驻 shell 包装进程（root `su` 或 Shizuku `newProcess`），不再依赖 `nohup ... &` 后台脱离；核心日志仍写 `/data/local/tmp/vscreen.log`；`findSu` 增加 `/debug_ramdisk/su`（Magisk 常见路径）；DshService 停止时同步终止常驻包装进程；其余接口/预览行为不变。云手机 ROM 限制 `app_process`/`dalvikvm` 无法真正执行 dex 启动类（即使使用完整环境也只会停在 RuntimeInit），因此真实 VirtualDisplay 与 Shizuku 路径的最终验证仍需 Android 12 真机。
23. v1.6.0 悬浮球外观与设置页重做：新增 `OverlaySettingsActivity`（深色卡片风格，顶部实时预览悬浮球）——可选 6 种配色（海蓝/靛紫/青绿/日落橙/樱粉/石墨）、小/中/大三档尺寸、40%–100% 透明度、D/DS/鲸 三种文字、拖动后自动贴边、打开窗口时是否隐藏悬浮球、重置位置、恢复默认；设置即时保存并通过 `ACTION_REFRESH` 刷新正在运行的悬浮球；悬浮球改为自绘渐变+高光+描边+粗体文字（`OverlayBubbleView`），支持记录拖动后的位置与贴边，长按悬浮球直接打开设置页；悬浮窗标题栏改为圆角卡片并新增“设置”按钮，通知栏增加“悬浮球设置”操作；主应用“工具与权限”对话框也改为深色卡片布局，并增加“悬浮球设置”入口。
24. v1.7.0 虚拟屏预览小窗重做：从原来的黑底矩形升级为圆角玻璃卡片（渐变背景、描边、阴影、淡入动画），标题栏含状态圆点 + “实时/等待画面”状态 + 圆形关闭按钮；画面区域按虚拟屏真实宽高比自适应窗口尺寸（竖屏 9:16 不再上下黑边，横屏自动变矮），首次出图前显示“等待虚拟屏画面…”占位；拖动保持位置并限制在屏幕内；保留 600ms 轮询、重复失败自动隐藏、关闭虚拟屏同步隐藏等行为。
25. v1.8.0 画中画（PiP）界面重做：进入 PiP 时不再把 DSH 网页直接压进窄窗，而是切换为品牌化深色迷你卡片——渐变背景 + 蓝紫柔光、渐变 D 标、DSH/DeepSeek Harness 标题、运行状态圆点（运行中/启动中）、当前页面标题（自动截断并去掉站点后缀）、后台运行提示；退出 PiP 自动恢复 WebView。PiP 参数新增“全屏”“悬浮窗”两个 RemoteAction（自绘图标，Android 10+ 可用）以及 Android 12+ 的标题/副标题（`setTitle`/`setSubtitle`），`setSeamlessResizeEnabled` 保持开启；PiP 内仍支持系统自带展开/关闭/调整大小。
26. v1.9.0 画中画显示精简版对话：进入 PiP 后每秒在 WebView 内只读抓取 DSH 对话 DOM（`[data-chat-flow-kind]` 的 user/steering/question-reply 与 assistant-step response，过滤隐藏的推理/工具行、时间戳和操作按钮），在深色卡片中展示当前会话标题、最近一条用户消息（2 行）和最新助手回复（4 行，超长省略）；尚未回复时显示“正在回复…”，无消息时显示“暂无对话/正在读取对话…”。只读不改 DSH 页面/数据，退出 PiP 恢复原 WebView；继续保留 PiP 全屏/悬浮窗操作与 Android 12 标题/副标题。
27. v1.10.0 画中画改回实时预览：PiP 内直接显示真实 DSH WebView 页面并实时更新（不再显示品牌卡片或精简文字），保留 PiP 的“全屏/悬浮窗”操作、Android 12 标题/副标题与无缝缩放；进入 PiP 时自动隐藏启动/错误遮罩，退出后恢复系统栏与页面状态。
28. v1.11.0 画中画采用与 DSH 悬浮窗一致的样式：PiP 顶部增加 24dp 深色标题栏（D 标 + “DSH 悬浮窗” + 绿色状态点/“实时”），下方仍是真实 DSH WebView 的实时页面预览；进入 PiP 时给 WebView 留出顶部空间、退出时恢复，继续保留 PiP 全屏/悬浮窗操作与 Android 12 标题/副标题。
29. v1.12.0 两项修正：① 画中画按用户确认改回“直接显示原页面”——移除 PiP 顶部的自定义标题栏和 WebView 顶边距，只保留系统 PiP 容器与“全屏/悬浮窗”操作；② 修复 DSH 悬浮窗在旧 WebView（如 ColorOS 12 / WebView 97）上的 `structuredClone is not defined` / “Failed to load plugins”：悬浮窗原先只走 `addDocumentStartJavaScript`（旧 WebView 不支持，且没有主页面已有的回退），现在改为对本地 DSH 主文档做 HTML 注入，在 `<head>` 后、页面脚本前注入 `dsh_compat.js` 兼容垫片（structuredClone / Iterator / Set 方法等），并在首次未注入时自动 reload 一次；与主 WebView 的回退逻辑一致。
30. v1.13.0 按用户要求“画中画和悬浮窗都直接调用系统默认”：移除自绘 DSH 悬浮窗/悬浮球/悬浮球设置页与 DshOverlayService，PiP 仅保留系统画中画容器和原页面（不再有自定义标题栏、RemoteAction、副标题等）；通知栏“画中画”按钮、工具弹窗“进入画中画（系统默认）”、AI `/overlay` 工具均改为触发系统 PiP；退出 PiP 恢复原页面。系统悬浮窗权限仅保留给虚拟屏预览浮窗（`VsreenPreview`），工具弹窗提供“虚拟屏预览权限”入口。
31. v1.14.0 画中画改为“全屏缩略”：进入 PiP 时把 WebView 按全屏尺寸布局并用 View 缩放整体缩到系统 PiP 窗口内（等比例、居中、保持全屏布局与滚动位置），仍由系统 PiP 提供窗口与控件，不添加自定义标题栏；退出 PiP 恢复 WebView 为 MATCH_PARENT 并还原缩放/平移，页面状态不变。已用全屏截图等比缩放对比验证 PiP 内是完整整页缩略（不是裁剪/局部）；并修复退出 PiP 后短暂把半屏高度当成全屏尺寸导致上下留黑的问题。
32. v1.15.0 画中画缩略自适应：重写 `onConfigurationChanged`，PiP 窗口被调整/旋转时重新计算整页缩略的缩放与居中，适配系统 PiP 尺寸变化；全屏旋转时重新捕获全屏尺寸（云手机实测横屏全屏捕获 1280x672）。画中画窗口的点击/展开/关闭由系统 PiP 默认处理，App 不接管 PiP 内页面点击；进入/退出/尺寸变化时恢复或重算缩略。
33. v1.16.0 修复 PiP/悬浮窗边缘黑边：原因一是 PiP 比例原先固定 9:16，而全屏页面实际为 720x1232（约 45:77），等比缩略后上下留出约 7px 暗色 letterbox；原因二是 PiP 根背景写死为深蓝 #0B1220。现在 `buildPipParams` 按全屏内容实际宽高比设置 PiP 比例（如 45:77），进入 PiP 前先捕获全屏尺寸并更新参数；缩略居中背景改用页面主题背景色（light/dark 自适应），退出时恢复。窗口被调整/旋转时仍会重算缩放。
34. v1.17.0 加回交互式悬浮窗并调整悬浮窗/悬浮球行为：恢复 `DshOverlayService`、`OverlayBubbleView`、`OverlayPrefs`、`OverlaySettingsActivity` 与 Manifest 登记；悬浮窗显示真实 DSH 页面，可点击/输入/滚动，标题栏保留“设置 / 最小化 / 展开 / 关闭”。打开悬浮窗时直接进入窗口模式，不自动进入悬浮球；只有当**悬浮窗被拖到屏幕最左/最右侧（贴边松手）**或主动点“最小化”时才收成悬浮球，且悬浮球吸附在对应侧边；点悬浮球即重新打开悬浮窗模式。通知栏恢复“悬浮窗 / 画中画 / 停止”三个操作：悬浮窗=交互悬浮窗，画中画=系统 PiP；工具弹窗恢复“悬浮球设置”“打开悬浮窗”，并保留“进入画中画（系统默认）”；AI `/overlay` 工具恢复控制交互悬浮窗（show 默认打开窗口）。旧 WebView 的 `dsh_compat.js` HTML 注入回退也随悬浮窗恢复；PiP 仍为系统默认全屏缩略。
35. v1.18.0 交互悬浮窗两项增强：① 标题栏“展开”不再是打开全屏，而是把悬浮窗放大到接近全屏的浮窗尺寸（屏幕宽-16dp、高-72dp），再点“还原”恢复普通尺寸；长按“展开”才打开主应用全屏。② 悬浮窗内文字输入：overlay 窗口设置 `SOFT_INPUT_ADJUST_RESIZE`，WebView 设为可聚焦，并在 `onCreateInputConnection` 时主动 `showSoftInput`；不设置会抑制输入法的 `FLAG_ALT_FOCUSABLE_IM`，点 DSH 输入框应弹出系统键盘。
36. v1.19.0 去掉悬浮窗顶部黑色标题栏：窗口内只显示 DSH 原页面（圆角全铺），顶部只保留一个很小的蓝色抓取条。抓取条：拖动=移动悬浮窗，拖到最左/最右侧松手=收成悬浮球；点一下=放大/还原悬浮窗（不是全屏）；长按=弹出紧凑操作菜单（设置/最小化/展开或还原/全屏/关闭，4 秒自动收起）。最小化仍可用拖动贴边、通知栏“收起”或菜单；关闭仍可用通知栏“关闭悬浮窗”或菜单。 另修复“悬浮窗无限重启”：`DshOverlayService` 被系统以空 Intent 重启时不再自动 `showWindow`，而是打前台通知后立即 `stopSelf`；只有明确的 `ACTION_SHOW` 才会打开窗口，避免“重开→崩溃→重启→重开”的循环。
42. v1.25.0 虚拟屏输入增强：① 建屏 flags 改为多级回退：先尝试 `TRUSTED|OWN_DISPLAY_GROUP|ALWAYS_UNLOCKED|TOUCH_FEEDBACK_DISABLED`（Android 14+再加 OWN_FOCUS/DEVICE_DISPLAY_GROUP），若 Android 12/OEM 因缺少 ADD_TRUSTED_DISPLAY 等权限抛 SecurityException 则逐级回退到原始公开 flags，避免 Android 12 上建屏失败；② 新增 `/vscreen/text` 与 AI 工具 `android_vscreen_text`，用 `input -d <displayId> text` 向虚拟屏输入文字（英文/数字/符号可用；中文等 Unicode 受 shell input 限制）。

41. v1.24.0 虚拟屏输入探索性修复：直接使用 AOSP 隐藏常量数值添加 `TRUSTED(1<<10) / OWN_DISPLAY_GROUP(1<<11) / ALWAYS_UNLOCKED(1<<12) / TOUCH_FEEDBACK_DISABLED(1<<13)`，并去掉 `PRESENTATION` 标志（原反射只取到公开常量，实际 flags 仍是 0x1cb；现在云 Android 10 建屏 flags=0x3dc9）。云 Android 10 实测：建屏、启动设置、抓帧正常；但 `dumpsys input` 显示 `FocusedDisplayId: 0`、`FocusedWindows` 只有主屏窗口（虚拟屏只有 FocusedApplication 无 FocusedWindow），`input -d <displayId>` 的 tap/swipe 仍被 InputDispatcher 丢弃，画面不变；需要在 Android 12+ 真机验证，或后续实现虚拟屏焦点切换/无障碍节点桥来实现真正可操作。

40. v1.23.0 云手机 root 修复与虚拟屏：`ShellBridge.readStream` 用了 Java 10+ 的 `ByteArrayOutputStream.toString(Charset)`，在 API 29 抛 `NoSuchMethodError`，一旦 root 授权成功就会让 App 崩溃/被系统杀掉（表现为 root 不可用、服务反复重启、root 后无法拉虚拟屏）。改为 `new String(buffer.toByteArray(), UTF_8)` 后 root 探测可正常返回，虚拟屏核心/特权 shell 才能继续。 虚拟屏核心改为以 shell(uid 2000) 运行（`su 2000 sh -c`），因为 `createVirtualDisplay` 要求 `packageName=com.android.shell` 与调用 uid 匹配；以 root(uid 0) 运行会报 `packageName must match the calling uid`，改后真实 `VirtualDisplay` 可创建。

39. v1.22.0 修复“手机上找不到工具与授权页面”：该页面不在 DSH 网页里（保持官方 UI 未修改），原先只能从通知栏“工具”按钮进入，低优先级前台通知在 ColorOS 上容易被折叠/隐藏，导致看不到入口。现在新增长按桌面 DSH 图标的静态快捷方式“工具与权限”（直接打开该弹窗），通知栏“工具”按钮保留；同时工具弹窗内保留“进入后台自动画中画”开关、Shizuku、无障碍、虚拟屏预览权限。

38. v1.21.0 新增“进入后台自动画中画”开关（工具与权限弹窗内，默认开启）：关闭后按 Home 不会自动进入系统画中画，开启后恢复自动；只自定义这个开关与持久化偏好，画中画窗口/比例/控件/生命周期仍全部由系统默认管理。悬浮窗/悬浮球保持移除。

37. v1.20.0 按用户要求“窗口全部接系统默认，只保留 AI 工具”：移除全部自绘 DSH 悬浮窗/悬浮球/悬浮球设置（`DshOverlayService`、`OverlayBubbleView`、`OverlayPrefs`、`OverlaySettingsActivity`）、AI `android_overlay` 工具、通知栏“悬浮窗/画中画”入口和工具弹窗里的悬浮窗/画中画入口。PiP 改为**纯系统默认**：Android 12+ 用 `setAutoEnterEnabled(true)` 由系统自动进入/退出，Android 11 及以下在 `onUserLeaveHint` 调用默认 `enterPictureInPictureMode()`；不再自定义比例/缩略图/标题/操作/缩放，交给系统管理 PiP 窗口与生命周期。通知栏变为“工具 / 停止”；工具弹窗保留 Shizuku、无障碍、虚拟屏预览权限。Shizuku、无障碍、虚拟屏、DSH 后台运行服务均保留。 另修复“悬浮窗无限重启”：`DshOverlayService` 被系统以空 Intent 重启时不再自动 `showWindow`，而是打个前台通知后立即 `stopSelf`；只有明确的 `ACTION_SHOW`（通知栏/工具/悬浮球点击）才会打开窗口，避免“重开→崩溃→重启→重开”的循环。

## v1.30.5 更新

- **设置页下拉菜单错位修复**：Chromium WebView 即使支持 CSS anchor positioning，也可能错误采用 `position-try` 窗口回退或丢失锚点，把“工作步骤展示”等下拉菜单放到屏幕顶部。兼容脚本新增 anchor 保护层：优先按菜单的 `position-anchor` 找到原生锚点，比较菜单与触发按钮的位置；原生位置贴近触发器时不动，偏离时接管定位并清除 `position-try`/`position-area`/`position-anchor` 干扰。旧 WebView 的 JS 回退路径继续保留。
- **锚点菜单测试**：新增 `scripts/test-dsh-anchor.mjs` 并接入 CI，覆盖“原生正常时不覆盖”“原生错位时修复”“旧 WebView 继续走 JS 回退”三类场景。

## v1.30.4 更新

- **复制按钮修复**：补齐 Android WebView 的剪贴板兼容桥（`androidBridge.copyText`）和全局 `navigator.clipboard.writeText` 回落；WebView 拒绝异步剪贴板 API 时，依次走原生桥和 `execCommand('copy')`，代码块/消息复制按钮不再静默失效。
- **旧内核兼容垫片纠错**：修正 `structuredClone`（支持 Map/Set/Date/ArrayBuffer/TypedArray/循环引用）、`AbortSignal.any`（保留 abort reason、支持任意可迭代对象）、`Promise.any`（AggregateError 与 errors 数组）、`String.prototype.replaceAll`（全局正则和替换函数）、`Array/String.prototype.at` 和 `Array.prototype.with` 的截断索引语义、`Iterator.from` 包装与 `reduce` 索引。
- **CSS 兼容脚本**：取消一次性 style 标记，动态修改的样式会重新降级；`color-mix()`/`light-dark()` 变量按表达式去重并支持嵌套；anchor 菜单回退会清理已隐藏菜单的过期锚点，并补齐左侧/居中对齐定位。
- **旧内核 HTML 回退**：拦截页面 HTML 注入兼容脚本时，保存响应里的 `Set-Cookie` 到 CookieManager，避免会话/登录 cookie 丢失。
- **测试**：新增 `scripts/test-dsh-compat.mjs` 和 `scripts/test-dsh-css.mjs`，在 CI 中运行兼容垫片、剪贴板回落和 CSS 降级回归。

## v1.30.3 更新

- **adb 内置 rootfs**：内置 rootfs 现在直接带 `adb` 及所需运行库（Ubuntu 24.04 arm64 的 `adb`、`android-libbase/boringssl/cutils/log/ziparchive`、`libbrotli1`、`libprotobuf32t64`、`libusb-1.0-0`、`libbsd0`）。全新安装无需再 `apt-get install adb`；旧 rootfs 若缺少 `/usr/bin/adb`，启动时会自动重新解压内置 rootfs。需要重新生成追加包时，在 arm64 Ubuntu 24.04（已安装 adb）上运行 `scripts/build-rootfs-adb.sh`。
- **工具页 ADB 状态文案缩短**：由“已连接（App 可直接使用）”改为“已连接”，避免“无线调试 ADB”标签换行。

## v1.30.2 更新

- **ADB server 常驻化**：无线调试插件不再使用会被 Android 回收的后台 adb daemon，而是持有 `adb nodaemon server` 子进程，父进程随 DSH 引擎存活；每 45 秒只做设备检查/重连，虚拟屏通道不再出现十几秒可用、随后失效的窗口。
- **工具页 ADB 状态修正**：`LocalAdb.available()` 改为后台线程检测并异步更新状态行；此前在 UI 线程探测会被 Android 的 `NetworkOnMainThreadException` 吞掉，导致实际已连接时仍显示“未连接”。

## v1.30.1 更新

- **虚拟屏核心空闲回收**：心跳只在确有虚拟屏时保活；`android_vscreen_close` 之后不再继续 ping，核心会在自身 60 秒空闲超时后退出，不再常驻。
- **重启诊断更准确**：`/root/.dsq-engine.log` 会记录系统 `ApplicationExitInfo` 的上次退出原因（如最近任务清理、系统杀进程、崩溃、OOM 等），配合 boot_id、WebView/App 版本变化，能快速区分责任方。
- **后台运行入口**：工具与权限页新增“后台运行（电池优化）”状态和“后台运行保护”按钮（申请忽略电池优化），并提示在 ColorOS 最近任务中锁定 DSQ 卡片。
- **说明**：ColorOS 划掉最近任务卡片/一键清理会结束整个进程（即使有前台服务）；App 的 `START_STICKY` 会在之后重新拉起引擎，但 UI 仍需要重新打开。建议锁定卡片。

## v1.30.0 更新

- **无线调试 ADB 第三通道**：`ShellBridge` 在 root/Shizuku 之外，复用 DSQ 终端里已连接的 adb server（`127.0.0.1:5037`，uid 2000）执行特权命令；`dsh-tool-android` 插件每次引擎启动后自动用 mDNS 发现无线调试端口并 `adb connect`（v1.30.3 起 adb 运行时已内置 rootfs，不再需要手动安装；更早版本可在终端里 `apt-get install -y adb`）。首次配对仍需一次 `adb pair`（配对密钥保存在 `/root/.android`）。
- **虚拟屏不再依赖 root/Shizuku**：`android_vscreen_*` 走 ADB 通道即可建真实 `VirtualDisplay`；新增 20 秒心跳保活，解决虚拟屏核心 60 秒无请求自退；root / Shizuku / ADB 通道统一以 uid 2000 启动核心。
- **AI 操作主屏期间自动暂停画中画**：无障碍点击/读屏、`/shell` 命令等 AI 操作触发后 2 分钟内不自动进入 PiP，避免 DSQ 浮窗抢焦点或挡住目标 App；用户离开 App 自动画中画仍保留，2 分钟后自动恢复。
- **无障碍稳定性**：刚开启服务的 `not sealed instance` 自动重试；短按/滑动手势被系统取消时自动重试一次；息屏时先尽力点亮（无法绕过锁屏密码）；无障碍被关闭后通知栏提醒重新开启，App/引擎启动时也会检查。
- **引擎重启恢复与诊断**：`DshService` 改为 `START_STICKY`（系统杀进程后自动拉起引擎），并记录 `/root/.dsq-engine.log`（启动/就绪/退出时间、boot_id、WebView 与 App 版本变化），便于判断是否 WebView 更新、设备重启或系统杀进程。
- **插件升级不再被覆盖**：`PluginInstaller` 现在比较版本并只在本 App 上次安装的树未被改动时更新；保留用户/DSH 更新的同名较新插件，不再每次启动无条件覆盖。

## 两个构建：官方版 vs HELIX 版（可并存）

| | 官方版 | HELIX 版（本仓库默认） |
|---|---|---|
| applicationId | `com.jiurongzhaozs.dsq` | **`com.jiurongzhaozs.dsq.helix`** |
| 桌面名称 | DSH | **DSH HELIX** |
| 签名 | `keystore/dsq.jks` | **`keystore/helix.jks`** |
| 内置模型 | 无 | **Qwen2.5-1.5B Q4_K_M（~1GB）** |
| 与官方版 | — | **可同时安装，互不覆盖** |

**为什么换包名而不是只换签名**：Android 判断"是不是同一个应用"只看 `applicationId`。
同包名 + 不同签名 = 直接装不上（Signature mismatch）；不同包名 = 无论签名如何都能并存。
只改签名反而会制造"App not installed"。

构建官方版（会覆盖官方安装）：

```sh
gradle :app:assembleRelease -PdsqNoCoexist -PdsqLegacyKeystore
```

内置模型来自 release 资产 `model-*.gguf`，CI 在构建前拉取并校验 sha256；
仓库不提交 ~1GB 的模型本体。

## 构建

工作流：[`.github/workflows/build-apk.yml`](.github/workflows/build-apk.yml)

本地有 Android SDK 时也可以：

```sh
bash scripts/prepare-proot.sh
bash scripts/build-runtime.sh
gradle :app:assembleRelease
```

需要 JDK 17、Android SDK 35、Gradle 8.9、`patchelf`、`unzip`、`python3`。

无线调试所需的 adb 运行时由仓库内 `scripts/rootfs-adb.tar.gz` 提供；如需更新，请在 arm64 Ubuntu 24.04（已安装 `adb`）上运行 `scripts/build-rootfs-adb.sh`。

前端兼容单测：`node scripts/test-dsh-compat.mjs`、`node scripts/test-dsh-css.mjs`、`node scripts/test-dsh-anchor.mjs`。

## 项目状态（v1.30.5）

### 保留的能力

- **DSH 外壳**：未修改官方 Web UI，WebView + `DshService` 前台服务跑 proot Ubuntu 运行时；通知栏保留 `工具 / 停止`。
- **系统默认画中画**：Android 12+ 用 `setAutoEnterEnabled` 自动进入；Android 11 及以下在 `onUserLeaveHint` 调用默认 `enterPictureInPictureMode()`；不自定义比例/缩略/标题/按钮。
- **进入后台自动画中画开关**：工具与权限弹窗内，默认开启；关闭后按 Home 不进画中画。
- **工具与权限页**：长按桌面 DSH 图标 →“工具与权限”，或通知栏“工具”；内含自动画中画开关、授权 Shizuku、开启无障碍、虚拟屏预览权限。
- **主屏操作（AI 控制手机）**：`ShellBridge`（root / Shizuku / 无线调试 ADB，127.0.0.1:3081）+ `AccessibilityService`（127.0.0.1:3181，读屏/点击/滑动/输入/截图）；AI 操作期间自动暂停画中画，避免打断目标 App。
- **虚拟屏（vscreen）**：root / Shizuku / 无线调试 ADB 建真实 `VirtualDisplay`、启动应用、抓帧、预览、AI 工具（create/launch/see/tap/swipe/key/text/close）；**工具始终注册显示，启动与实际调用都不做特权/无障碍预检；核心仅在实际调用工具时按需加载，并用心跳保活**；预览浮窗可拖动、按比例自适应。
- **已移除**：自绘 DSH 悬浮窗、悬浮球、悬浮球设置页、自定义 PiP 标题/缩略/操作、AI `android_overlay` 工具。

### 使用建议

1. 首次启动等待 DSH 页面加载；需要权限时长按桌面 DSH 图标 →“工具与权限”。
2. Shizuku：无线调试启动后到工具页授权；无障碍：工具页开启 DSQ 屏幕助手；root 设备直接可用。
3. **Android 10 想让 AI 操作应用**：直接用主屏操作（无障碍/Shizuku/root/ADB），不依赖虚拟屏输入。
4. **虚拟屏**：需要 root、Shizuku 或无线调试 ADB（Android 11+ 才能 `createVirtualDisplay`）；已在 Android 12 的 OPPO 真机上验证 ADB shell 建屏、抓帧、`input -d` 点击滑动可用。
5. **无线调试 ADB**：开发者选项 → 无线调试 → 打开；rootfs 已内置 adb，只需 `adb pair <ip>:<port> <配对码>` 一次。之后 `dsh-tool-android` 会每 45 秒自动发现并 `adb connect`，无需手工维持端口。
6. **防误划/后台保活**：在最近任务里锁定 DSQ 卡片（避免一键清理结束进程）；在“工具与权限”中查看电池优化状态并申请忽略优化。ColorOS 的一键清理即使前台服务也可能被杀，`START_STICKY` 只负责事后恢复引擎。

### 已知限制

- Android 10（含云手机）默认关闭每屏焦点：`FocusedDisplayId=0`，虚拟屏窗口 `hasFocus=false`，`input -d <displayId>` 的点击/滑动/文字会被 InputDispatcher 丢弃；App 无法单独开启（framework overlay 需预装/平台签名，改系统需 root + 重启）。
- Android 14+ 才有 `VIRTUAL_DISPLAY_FLAG_OWN_FOCUS`；Android 12 需看 ROM。
- `/vscreen/text` 走 shell `input text`，英文/数字可用，中文等 Unicode 受 `KeyCharacterMap` 限制。
- 云手机自动化会抢焦点并触发 `ForceHideNonSystemOverlayWindow`，导致虚拟屏预览浮窗在云上可能被系统隐藏；真机正常。
- 无障碍刚开启/重连的瞬间偶发 `not sealed`，App 现在会自动重试约 1.5 秒；若仍失败，把无障碍关闭再打开一次即可。
- 无线调试的 `adb pair` 需要用户/AI 手动完成一次（App 不能替用户输入配对码）；配对后由插件自动维护连接。
- ColorOS 的最近任务划卡/一键清理会结束应用进程（`OplusClearSystemService`），表现为引擎日志“进程被杀/系统回收”并自动重启；这不是 App 崩溃，锁定最近任务卡片并允许后台运行可避免。
- 公开签名密钥仅用于覆盖安装，不是正式发布者签名；本项目是第三方外壳，非 DeepSeek 官方发行物。

## 版本与限制

- 内置官方 DSH 运行时：`0.3.0-rc.2`（来自 PyPI `deepseek-harness-runtime-bin==0.3.0rc2` 的 Linux arm64 wheel，文件保持原样）。
- 官方目前不提供 Android 应用；本仓库是第三方外壳，非 DeepSeek 官方发行物。
- 内置 rootfs 是精简 Ubuntu 基础系统（bash/coreutils 等），已包含无线调试所需的 adb 运行时；未预装 git/python。
- 不包含 pnpm，因此 Web UI 中依赖 pnpm 的插件安装管理可能不可用；核心对话、工具、文件读写、shell 均可使用。
- 运行时以 `proot` 模拟 root，**不是安全沙箱**；它对 `/workspace` 和 rootfs 有完整读写权限。请只运行你信任的任务，API Key 保存在 App 私有目录。
- 构建签名密钥固定放在仓库 `keystore/dsq.jks`（公开），用于后续版本可覆盖安装；不要把它用于需要真正发布者身份的场景。

## 第三方组件

见 [NOTICE.md](NOTICE.md)。
