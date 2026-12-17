/**
 * Android 手机端系统能力插件：给 DSQ 提供结构化、语义化的系统操作工具。
 *
 * 覆盖：包管理（安装/卸载/清数据/授权）、应用管理（启动/强制停止）、
 *       系统设置读写、截图、模拟输入（点击/滑动/文本/按键）、使用时长、悬浮窗控制。
 *
 * 特权通道由 App 进程持有（root su 或 Shizuku，由 App 探测后通过环境变量告知）：
 *   - ROOT_AVAILABLE=1  ：设备有 root
 *   - SHIZUKU_AVAILABLE=1：Shizuku 已授权
 * 两者都未授予时**不注册任何特权工具**：AI 工具列表里没有 android_*，
 * 自然不会反复尝试系统操作；此时文件读写走 DSH 自带 fs/bash 工具。
 *
 * 为什么不在插件里 spawn su/app_process：DSH 引擎跑在 proot Ubuntu 里，看不到 Android 的
 * /system/bin，也不能在 proot 内加载 Android dex。特权命令统一走 App 进程的本地 HTTP 桥：
 * POST 127.0.0.1:${APP_NOTIFY_PORT||3081}/shell
 * （body {command, timeout_ms, token}，X-DSH-Token 校验）。
 *
 * 审批策略：默认自动执行（已授权通道）。设环境变量 SHIZUKU_APPROVE=ask
 * 时，危险操作（安装/卸载/清数据/授权/改设置/输入）会逐次弹审批框。
 */
import { defineTool } from "@deepseek-ai/dsh-tools";
import { get as httpGet, request as httpRequest } from "node:http";
import { spawn } from "node:child_process";
import { createSocket } from "node:dgram";
import { connect as netConnect } from "node:net";
import { networkInterfaces } from "node:os";

const name = "tool-android";
const inject = ["tools"];

/* ===== 无线调试 ADB 自动重连 =====
 * DSQ 的 rootfs 里如果装了 adb（尚未随镜像内置，可在终端 apt-get install adb），
 * AI 就能用无线调试 adb shell（uid 2000）作为 root/Shizuku 之外的第三条特权通道。
 * 每次 DSH 引擎启动后 adb server 都没了；这里在后台定期用 mDNS 找到无线调试端口并
 * adb connect，让 App 的 ShellBridge/VsreenBridge 能直接复用这个连接。
 * 一次性配对（adb pair）仍需用户/AI 手动完成；配对密钥保存在 /root/.android。 */
let adbBootstrapStarted = false;
let adbBootstrapping = false;
let adbMissingLogged = false;
let adbServerChild = null;

function adbDelay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function adbPortListening() {
  return new Promise((resolve) => {
    const socket = netConnect({ host: "127.0.0.1", port: 5037 });
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      try { socket.destroy(); } catch (_) {}
      resolve(value);
    };
    socket.setTimeout(500, () => finish(false));
    socket.once("connect", () => finish(true));
    socket.once("error", () => finish(false));
  });
}

/**
 * Android 12+ reaps the orphaned adb server that `adb devices` daemonizes, so
 * the daemonized server disappears every few seconds. Keep the server as a
 * foreground child of this long-lived Node process instead. The plugin's
 * interval then only needs to connect the device.
 */
async function ensurePersistentAdbServer() {
  if (adbServerChild && adbServerChild.exitCode === null
      && adbServerChild.signalCode === null) {
    return adbPortListening();
  }
  try {
    await adbRun("adb", ["kill-server"], 5000);
  } catch (_) {}
  await adbDelay(300);
  let child;
  try {
    child = spawn("adb", ["nodaemon", "server"],
      { stdio: ["ignore", "ignore", "ignore"] });
  } catch (_) {
    return false;
  }
  adbServerChild = child;
  child.on("exit", () => {
    if (adbServerChild === child) adbServerChild = null;
  });
  child.on("error", () => {
    if (adbServerChild === child) adbServerChild = null;
  });
  for (let i = 0; i < 15; i++) {
    await adbDelay(200);
    if (await adbPortListening()) {
      return adbServerChild !== null;
    }
  }
  return false;
}

function adbRun(command, args, timeoutMs) {
  return new Promise((resolve) => {
    let child;
    let timer = null;
    let settled = false;
    let stdout = "";
    let stderr = "";
    const finish = (code) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve({ code, stdout, stderr });
    };
    try {
      child = spawn(command, args, { stdio: ["ignore", "pipe", "pipe"] });
    } catch (e) {
      resolve({ code: -1, stdout: "", stderr: String((e && e.message) || e) });
      return;
    }
    timer = setTimeout(() => {
      try { child.kill("SIGKILL"); } catch (_) {}
      finish(-1);
    }, Math.max(1000, timeoutMs || 8000));
    if (timer && timer.unref) timer.unref();
    child.stdout.on("data", (chunk) => {
      if (stdout.length < 65536) stdout += chunk.toString("utf8");
    });
    child.stderr.on("data", (chunk) => {
      if (stderr.length < 65536) stderr += chunk.toString("utf8");
    });
    child.on("error", (e) => {
      stderr += String((e && e.message) || e);
      finish(-1);
    });
    child.on("close", (code) => finish(typeof code === "number" ? code : -1));
  });
}

function localIPv4s() {
  const result = [];
  try {
    const interfaces = networkInterfaces();
    for (const key of Object.keys(interfaces)) {
      for (const info of interfaces[key] || []) {
        if (info && info.family === "IPv4" && !info.internal) {
          result.push(info.address);
        }
      }
    }
  } catch (_) {}
  return [...new Set(result)];
}

function encodeDnsName(name) {
  const parts = [];
  for (const label of String(name).split(".").filter(Boolean)) {
    const bytes = Buffer.from(label, "utf8");
    parts.push(Buffer.from([bytes.length]), bytes);
  }
  parts.push(Buffer.from([0]));
  return Buffer.concat(parts);
}

function buildMdnsQuery(name) {
  const header = Buffer.alloc(12);
  header.writeUInt16BE(0x1234, 0);
  header.writeUInt16BE(0, 2);
  header.writeUInt16BE(1, 4);
  const question = Buffer.alloc(4);
  question.writeUInt16BE(12, 0); // PTR
  question.writeUInt16BE(1, 2);  // IN
  return Buffer.concat([header, encodeDnsName(name), question]);
}

function readDnsName(buffer, start) {
  const labels = [];
  let offset = start;
  let next = start;
  let jumped = false;
  let guard = 0;
  while (offset >= 0 && offset < buffer.length && guard++ < 128) {
    const len = buffer[offset];
    if (len === 0) {
      offset += 1;
      if (!jumped) next = offset;
      break;
    }
    if ((len & 0xc0) === 0xc0) {
      if (offset + 1 >= buffer.length) break;
      const pointer = ((len & 0x3f) << 8) | buffer[offset + 1];
      if (!jumped) next = offset + 2;
      jumped = true;
      offset = pointer;
      continue;
    }
    if (offset + 1 + len > buffer.length) break;
    labels.push(buffer.toString("utf8", offset + 1, offset + 1 + len));
    offset += 1 + len;
    if (!jumped) next = offset;
  }
  return { name: labels.join("."), next };
}

function parseMdnsResponse(buffer, result) {
  if (!buffer || buffer.length < 12) return;
  const questions = buffer.readUInt16BE(4);
  const answers = buffer.readUInt16BE(6);
  const authority = buffer.readUInt16BE(8);
  const additional = buffer.readUInt16BE(10);
  let offset = 12;
  for (let i = 0; i < questions; i++) {
    const q = readDnsName(buffer, offset);
    offset = q.next + 4;
    if (offset > buffer.length) return;
  }
  const records = answers + authority + additional;
  for (let i = 0; i < records; i++) {
    if (offset + 10 > buffer.length) return;
    const name = readDnsName(buffer, offset);
    offset = name.next;
    if (offset + 10 > buffer.length) return;
    const type = buffer.readUInt16BE(offset);
    const length = buffer.readUInt16BE(offset + 8);
    const rdataStart = offset + 10;
    const rdataEnd = rdataStart + length;
    if (rdataEnd > buffer.length) return;
    if (type === 33 && length >= 6) { // SRV
      const port = buffer.readUInt16BE(rdataStart + 4);
      if (port > 0) result.ports.add(port);
    } else if (type === 1 && length === 4) { // A
      result.ips.add(
        buffer[rdataStart] + "." + buffer[rdataStart + 1] + "." +
        buffer[rdataStart + 2] + "." + buffer[rdataStart + 3]
      );
    }
    offset = rdataEnd;
  }
}

function mdnsLookup(name, timeoutMs) {
  return new Promise((resolve) => {
    const result = { ports: new Set(), ips: new Set() };
    let socket = null;
    let timer = null;
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      if (timer) clearTimeout(timer);
      try { if (socket) socket.close(); } catch (_) {}
      resolve(result);
    };
    try {
      socket = createSocket("udp4");
    } catch (_) {
      resolve(result);
      return;
    }
    socket.on("error", finish);
    socket.on("message", (message) => {
      try { parseMdnsResponse(message, result); } catch (_) {}
    });
    socket.bind(0, () => {
      try {
        const query = buildMdnsQuery(name);
        const targets = new Set(["224.0.0.251", ...localIPv4s()]);
        for (const host of targets) {
          socket.send(query, 0, query.length, 5353, host, () => {});
        }
      } catch (_) {
        finish();
      }
    });
    timer = setTimeout(finish, Math.max(500, timeoutMs || 1600));
    if (timer.unref) timer.unref();
  });
}

async function adbEnsureConnected() {
  if (adbBootstrapping) return false;
  adbBootstrapping = true;
  try {
    const hasAdb = await adbRun("sh", ["-c", "command -v adb >/dev/null 2>&1"], 5000);
    if (hasAdb.code !== 0) {
      if (!adbMissingLogged) {
        adbMissingLogged = true;
        console.warn("[dsh-tool-android] 未找到 adb；rootfs 里先 apt-get install -y adb 后无线调试通道才能自动建立");
      }
      return false;
    }
    if (!(await ensurePersistentAdbServer())) {
      return false;
    }
    const devices = await adbRun("adb", ["devices"], 10000);
    if (/(^|\n)[^\n]*\tdevice(\s|$)/.test(devices.stdout || "")) {
      return true;
    }
    const mdns = await mdnsLookup("_adb-tls-connect._tcp.local", 1600);
    const hosts = [...new Set([...mdns.ips, ...localIPv4s()])];
    const ports = [...mdns.ports];
    if (hosts.length === 0 || ports.length === 0) return false;
    for (const host of hosts) {
      for (const port of ports) {
        const target = host + ":" + port;
        const result = await adbRun("adb", ["connect", target], 7000);
        const text = ((result.stdout || "") + (result.stderr || "")).toLowerCase();
        if (text.includes("connected to") || text.includes("already connected")) {
          if (!text.includes("already connected")) {
            console.log("[dsh-tool-android] 已自动连接无线调试 ADB: " + target);
          }
          return true;
        }
      }
    }
    return false;
  } finally {
    adbBootstrapping = false;
  }
}

function startAdbBootstrap() {
  if (adbBootstrapStarted) return;
  adbBootstrapStarted = true;
  const kick = () => { adbEnsureConnected().catch(() => {}); };
  const initial = setTimeout(kick, 2000);
  if (initial.unref) initial.unref();
  const interval = setInterval(kick, 45000);
  if (interval.unref) interval.unref();
}

/** 特权通道是否可用（root 或 Shizuku 任一授予即可）。 */
function privilegedAvailable() {
  return process.env.ROOT_AVAILABLE === "1" || process.env.SHIZUKU_AVAILABLE === "1";
}

/** 危险操作白名单：SHIZUKU_APPROVE=ask 时这些 action 需要审批。 */
const DANGEROUS_ACTIONS = new Set([
  "install", "uninstall", "clear", "grant", "revoke", "force_stop",
  "put", "tap", "swipe", "text", "keyevent"
]);

/** 只允许安全的 shell 令牌字符，防止命令注入。 */
function safe(s) {
  return String(s ?? "").replace(/[^a-zA-Z0-9._\/:=-]/g, "");
}

/** 单引号包裹的 shell 字面量：保留任意字符（中文路径、空格、标点）。
 *  用户提供的路径/文本绝不能用 safe() —— 它会把非 ASCII 字符直接删掉（静默改坏入参）。 */
function shq(s) {
  return "'" + String(s ?? "").replace(/'/g, "'\\''") + "'";
}

/** App 本地 HTTP 服务端口（MainActivity 注入环境变量 APP_NOTIFY_PORT，默认 3081）。 */
const appPort = () => parseInt(process.env.APP_NOTIFY_PORT || "3081", 10);

/** 调 App 本地 HTTP 端点（GET）。用于 usage/overlay 等 App 层能力，无需特权通道。
 *  返回解析后的 JSON 对象（DSH 工具运行时要求 execute 返回对象，字符串会被 schema 校验拒绝）。 */
function appRequest(path, params) {
  return new Promise((resolve) => {
    const qs = params
      ? "?" + Object.entries(params).map(([k, v]) =>
          encodeURIComponent(k) + "=" + encodeURIComponent(v)).join("&")
      : "";
    const req = httpGet({
      host: "127.0.0.1",
      port: appPort(),
      path: path + qs,
      timeout: 8000,
      // v1.18.0：App 侧本地服务要校验调用方
      headers: { "X-DSH-Token": process.env.APP_LOCAL_TOKEN || "" }
    }, (res) => {
      let data = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { data += c; if (data.length > 65536) req.destroy(); });
      res.on("end", () => {
        if (!data) return resolve({ ok: false, error: "empty response" });
        try {
          resolve(JSON.parse(data));
        } catch (e) {
          resolve({ ok: false, error: "App 响应解析失败: " + String(data).slice(0, 120) });
        }
      });
    });
    req.on("error", () => resolve({ ok: false, error: "App 本地服务不可用（请先启动 DSQ）" }));
    req.on("timeout", () => { req.destroy(); resolve({ ok: false, error: "App 本地服务超时" }); });
    req.end();
  });
}

/** 调 App 本地 HTTP 端点（POST + JSON body）。
 *  /clipboard 与 /schedule 必须用 POST：App 侧会把请求行的 query 丢掉（path.substring(0,'?')），
 *  只把 body 交给处理器，所以 GET?action=write 会被当成 action=read 静默返回读结果。 */
function appPost(path, obj, timeoutMs) {
  return new Promise((resolve) => {
    const payload = JSON.stringify(obj ?? {});
    const req = httpRequest({
      host: "127.0.0.1",
      port: appPort(),
      path,
      method: "POST",
      timeout: timeoutMs || 8000,
      headers: {
        "Content-Type": "application/json",
        "Content-Length": Buffer.byteLength(payload),
        // v1.18.0：本地服务鉴权令牌
        "X-DSH-Token": process.env.APP_LOCAL_TOKEN || ""
      }
    }, (res) => {
      let data = "";
      res.setEncoding("utf8");
      res.on("data", (c) => { data += c; if (data.length > 65536) req.destroy(); });
      res.on("end", () => {
        if (!data) return resolve({ ok: false, error: "empty response" });
        try {
          resolve(JSON.parse(data));
        } catch (e) {
          resolve({ ok: false, error: "App 响应解析失败: " + String(data).slice(0, 120) });
        }
      });
    });
    req.on("error", () => resolve({ ok: false, error: "App 本地服务不可用（请先启动 DSQ）" }));
    req.on("timeout", () => { req.destroy(); resolve({ ok: false, error: "App 本地服务超时" }); });
    req.write(payload);
    req.end();
  });
}

/**
 * 经 **App 进程** 的特权 shell 桥执行命令：POST 127.0.0.1:<APP_NOTIFY_PORT>/shell。
 * 返回统一结构 { ok, exit_code, stdout, stderr, error? }（不携带额外内部字段：
 * DSH 工具输出 schema 是 additionalProperties:false）。
 */
function appShellCmd(command, timeoutMs) {
  const token = process.env.APP_LOCAL_TOKEN || "";
  const timeout = Math.max(1000, Math.min(timeoutMs || 30000, 120000));
  const payload = JSON.stringify({ command, timeout_ms: timeout, token });
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    try {
      const req = httpRequest({
        host: "127.0.0.1",
        port: appPort(),
        path: "/shell",
        method: "POST",
        timeout: timeout + 10000,
        headers: {
          "Content-Type": "application/json",
          "Content-Length": Buffer.byteLength(payload),
          "X-DSH-Token": token
        }
      }, (res) => {
        let data = "";
        res.setEncoding("utf8");
        res.on("data", (c) => { data += c; if (data.length > 262144) req.destroy(); });
        res.on("end", () => {
          let v;
          try { v = JSON.parse(data || "{}"); }
          catch (e) {
            finish({ ok: false, exit_code: -1, stdout: "", stderr: "", error: "App /shell 响应解析失败：" + String(data).slice(0, 200) });
            return;
          }
          finish({
            ok: v.ok === true,
            exit_code: typeof v.exit_code === "number" ? v.exit_code : (v.ok === true ? 0 : -1),
            stdout: String(v.stdout == null ? "" : v.stdout),
            stderr: String(v.stderr == null ? "" : v.stderr),
            ...(v.error ? { error: String(v.error) } : {})
          });
        });
      });
      req.on("timeout", () => {
        req.destroy();
        finish({ ok: false, exit_code: -1, stdout: "", stderr: "", error: "App /shell 请求超时" });
      });
      req.on("error", (e) => {
        finish({ ok: false, exit_code: -1, stdout: "", stderr: "", error: "连不上 App 本地特权服务：" + String(e && e.message || e) });
      });
      req.write(payload);
      req.end();
    } catch (e) {
      finish({ ok: false, exit_code: -1, stdout: "", stderr: "", error: "构造 App /shell 请求失败：" + String(e && e.message || e) });
    }
  });
}

/** 兼容旧函数名：root(su) 通道现在同样经 App 特权桥执行。 */
function suCmd(command, timeoutMs) {
  return appShellCmd(command, timeoutMs);
}

/** 执行特权命令：root/Shizuku 的选择由 App 侧完成，插件只调 App /shell。 */
function privCmd(command, timeoutMs) {
  return appShellCmd(command, timeoutMs);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ── v1.20.1（AI 测试员建议②③）：结构化返回需要的事实查询 ──────────────────

/** 屏幕尺寸（wm size；缓存 60 秒）。拿不到回 null。 */
let _screenCache = null;
let _screenAt = 0;
async function screenSize() {
  const now = Date.now();
  if (_screenCache && now - _screenAt < 60000) return _screenCache;
  const r = await privCmd("wm size", 8000);
  const m = /(\d+)\s*x\s*(\d+)/.exec(String(r.stdout || ""));
  if (m) {
    _screenCache = { w: parseInt(m[1], 10), h: parseInt(m[2], 10) };
    _screenAt = now;
  }
  return _screenCache;
}

/** 当前前台包名（dumpsys window）。拿不到回 ""。 */
async function currentPackage() {
  const r = await privCmd("dumpsys window | grep -m2 -E 'mCurrentFocus|mFocusedApp'", 8000);
  const s = String(r.stdout || "");
  const m = /u0 ([A-Za-z0-9_.]+)\//.exec(s) || /u0 ([A-Za-z0-9_.]+)/.exec(s);
  return m ? m[1] : "";
}

/**
 * harness 的悬浮窗是否**真的可见**（v1.20.1 · AI 建议①）。
 * App 的 /overlay 只回 running/engineUp/granted，区分不了 show 和 hide ——
 * 这里用特权 shell 查窗口状态：APPLICATION_OVERLAY 窗口里出现 mViewVisibility=0x0 即算可见。
 * ⚠ 同屏查看（browser 面板）也是 APPLICATION_OVERLAY；它开着时这里也会是 true，属已知边界。
 */
async function overlayVisible() {
  const r = await privCmd("dumpsys window windows | grep -A18 'appop=SYSTEM_ALERT_WINDOW' | grep -E 'mViewVisibility'", 10000);
  const s = String(r.stdout || "");
  if (!s.trim()) return null;
  return /mViewVisibility=0x0/.test(s);
}

/** 已知系统设置项的量纲提示（AI 建议③：别让 "8" 被读成 8%）。 */
const SETTING_RANGE = {
  screen_brightness: "0-255 原始值（不是百分比）",
  screen_off_timeout: "毫秒",
  volume_music: "设备音量档位（具体上限随机型）",
  volume_alarm: "设备音量档位（具体上限随机型）",
  volume_ring: "设备音量档位（具体上限随机型）",
  screen_brightness_mode: "0=手动 / 1=自动",
  navigation_mode: "0=三键 / 1=双键 / 2=手势",
};

/** 会话式安装 APK。必须绕开两个坑：
 *  ① system_server 无权读 FUSE 挂载的 /storage/emulated/0，pm 直接报 "Can't open file"；
 *  ② ColorOS 上单发 `pm install -r` 会卡死无输出。
 *  所以先由特权 shell 把 APK 拷到 /data/local/tmp，再走 install-create/write/commit，
 *  并校验输出确实含 Success，否则如实报错（旧实现不看输出，失败也返回 exit_code:0）。 */
async function installApk(apkPath, expectPkg) {
  const tmp = "/data/local/tmp/dsh-install-" + Date.now() + ".apk";
  const before = "/data/local/tmp/dsh-pkgs-before.txt";
  const script = [
    `APK=${shq(apkPath)}`,
    `TMP=${shq(tmp)}`,
    `BEFORE=${shq(before)}`,
    'if [ ! -f "$APK" ]; then echo "找不到 APK: $APK" >&2; exit 21; fi',
    'cp -f "$APK" "$TMP" || { echo "复制到 /data/local/tmp 失败" >&2; exit 22; }',
    'pm list packages | sort > "$BEFORE"',
    "SID=$(pm install-create -r -t 2>&1 | grep -oE '[0-9]+' | head -1)",
    'if [ -z "$SID" ]; then echo "install-create 未返回 session id" >&2; rm -f "$TMP"; exit 23; fi',
    'pm install-write "$SID" base.apk "$TMP" 2>&1 || { echo "install-write 失败" >&2; rm -f "$TMP"; exit 24; }',
    'OUT=$(pm install-commit "$SID" 2>&1); RC=$?',
    'rm -f "$TMP"',
    'echo "$OUT"',
    '[ "$RC" -eq 0 ] || exit 25',
    'case "$OUT" in *Success*) ;; *) echo "install-commit 未返回 Success" >&2; exit 26;; esac',
    'pm list packages | sort > "$BEFORE.after"',
    'echo "本次新增包:"',
    'grep -vxFf "$BEFORE" "$BEFORE.after" || true',
    'rm -f "$BEFORE" "$BEFORE.after"'
  ].join("\n");
  const r = await privCmd(script, 120000);
  const stdout = String(r.stdout || "");
  const stderr = String(r.stderr || "");
  if (!r.ok || !/Success/.test(stdout)) {
    return {
      ok: false,
      exit_code: r.exit_code,
      stdout,
      stderr,
      error: r.error || "安装未成功（pm 未返回 Success）"
    };
  }
  if (expectPkg) {
    // 二次校验：commit 报 Success 也可能没真正生效，以 pm path 能否查到为准
    const v = await privCmd("pm path " + shq(expectPkg), 15000);
    const p = String(v.stdout || "");
    if (!/package:/.test(p)) {
      return {
        ok: false, exit_code: r.exit_code, stdout, stderr,
        error: "pm 返回 Success，但 pm path 查不到 " + expectPkg + "，安装未真正生效"
      };
    }
    return { ok: true, exit_code: 0, stdout: stdout + "\npm path: " + p.trim(), stderr };
  }
  return { ok: true, exit_code: 0, stdout, stderr };
}

/** 通用结果 schema（所有工具共用，避免 exit_code/exitCode 不匹配的坑）。 */
function resultSchema(extraProps = {}) {
  return {
    type: "object",
    additionalProperties: false,
    properties: {
      ok: { type: "boolean", required: true },
      exit_code: { type: "number" },
      stdout: { type: "string" },
      stderr: { type: "string" },
      error: { type: "string" },
      ...extraProps
    }
  };
}

function renderResult(value) {
  return [{
    type: "text",
    text: (value.ok ? "" : "执行失败：" + (value.error || value.stderr || "未知错误") + "\n\n") +
      "exit_code: " + value.exit_code + "\n" +
      (value.stdout ? "stdout:\n" + value.stdout : "") +
      (value.stderr ? "\nstderr:\n" + value.stderr : "")
  }];
}

/** android_usage 专用渲染：把 apps 数组展示出来（通用 renderResult 只读 shell 字段，会吞掉数据）。 */
function renderUsage(value) {
  if (!value.ok) return renderResult(value);
  const apps = Array.isArray(value.apps) ? value.apps : [];
  const lines = [`应用使用时长（最近 ${value.days ?? 1} 天，共 ${value.count ?? apps.length} 个应用，按时长降序）：`];
  if (apps.length === 0) {
    lines.push("（无数据：可能未授予「使用情况访问」权限，或该时段无使用记录）");
  }
  for (const a of apps) {
    const label = (a && a.name) || (a && a.pkg) || "未知应用";
    const min = a && typeof a.min === "number" ? a.min : Math.round((a && a.ms || 0) / 60000);
    lines.push(`- ${label} (${a.pkg || ""}): ${min} 分钟`);
  }
  return [{ type: "text", text: lines.join("\n") }];
}

/** android_overlay 专用渲染：展示真实可见性/是否变化（v1.20.1 · AI 建议①）。 */
function renderOverlay(value) {
  if (!value.ok) return renderResult(value);
  const parts = [];
  if (typeof value.visible === "boolean") parts.push("悬浮窗可见: " + (value.visible ? "是" : "否"));
  if (typeof value.changed === "boolean") parts.push("本次" + (value.changed ? "已改变" : "无变化"));
  if (typeof value.engineUp === "boolean") parts.push("引擎在线: " + value.engineUp);
  if (typeof value.granted === "boolean") parts.push("悬浮窗权限: " + (value.granted ? "已授予" : "未授予"));
  if (typeof value.running === "boolean") parts.push("悬浮窗服务运行中: " + value.running);
  if (parts.length === 0) parts.push("操作成功。");
  return [{ type: "text", text: parts.join("，") }];
}

/** 在 SHIZUKU_APPROVE=ask 时对危险操作做审批。 */
async function maybeApprove(ctx, exec, toolName, action, reason) {
  if (process.env.SHIZUKU_APPROVE !== "ask") return;
  const approver = ctx.get("approval");
  if (approver === undefined) throw new Error("审批服务未挂载，无法安全执行");
  const outcome = await approver.request({
    agent: exec.agent,
    toolName,
    callId: exec.callId,
    reason: `${action}: ${reason}`,
    signal: exec.signal
  });
  if (outcome !== "allowed-once") throw new Error(`操作未获批准（${outcome}）：${reason}`);
}

function apply(ctx) {
  // 后台维护无线调试 ADB 连接（即使没有 root/Shizuku 也运行）。虚拟屏与
  // ShellBridge 会复用这个 adb server 作为第三条特权通道。
  try { startAdbBootstrap(); } catch (_) {}

  // ===== App 层工具（无需 root/Shizuku，走 App 本地 HTTP 服务）=====
  // 这些能力由 DSQ App 自身实现（UsageStats/悬浮窗权限），
  // 不依赖特权通道，因此即使未授权 root/Shizuku 也注册。

  // 应用使用时长（UsageStats：需用户在系统设置授予「使用情况访问」权限）
  ctx.tools.register(defineTool({
    name: "android_usage",
    description:
      "查询手机各应用的使用时长（UsageStats）：返回最近 N 天每个应用的前台使用时长（毫秒/分钟），按时长降序。" +
      "可用于回答「今天/本周哪些应用用得最多」「某应用用了多久」等问题。App 需已授予「使用情况访问」权限。",
    parameters: {
      days: { type: "number", description: "查询最近几天（默认 1，上限 30）" }
    },
    output: {
      schema: {
        type: "object",
        additionalProperties: false,
        properties: {
          ok: { type: "boolean", required: true },
          error: { type: "string" },
          days: { type: "number" },
          count: { type: "number" },
          apps: {
            type: "array",
            items: {
              type: "object",
              additionalProperties: false,
              properties: {
                pkg: { type: "string" },
                name: { type: "string" },
                ms: { type: "number" },
                min: { type: "number" }
              }
            }
          }
        }
      },
      render: (_a, v) => renderUsage(v)
    },
    async execute(args, exec) {
      const r = await appRequest("/usage", args.days ? { days: String(Math.max(1, Math.min(30, Number(args.days) || 1))) } : undefined);
      const apps = Array.isArray(r.apps) ? r.apps : [];
      return { ...r, count: apps.length };
    }
  }));

  // 未授予 root 且未授予 Shizuku 时：不注册下面这些系统操作工具（android_package 等），
  // AI 工具列表里没有特权工具，就不会反复尝试系统操作；
  // 此时文件读写用 DSH 自带的 fs/bash 工具（只需所有文件访问权限）。
  if (!privilegedAvailable()) return;

  // 1) 包管理
  ctx.tools.register(defineTool({
    name: "android_package",
    description:
      "Android 包管理：列出已安装应用、安装 APK、卸载应用、清除应用数据、授予/撤销运行时权限。" +
      "底层走 pm 命令（root su 或 Shizuku 特权通道）。" +
      "install 会自动把 APK 拷到 /data/local/tmp 并用 install-create/install-write/install-commit 会话式安装" +
      "（单发 pm install 在 ColorOS 上会卡死，且 system_server 读不了 /storage/emulated/0），" +
      "并校验 pm 输出确实含 Success，失败会如实报错而不是静默假成功。",
    parameters: {
      action: {
        type: "string", required: true,
        enum: ["list", "install", "uninstall", "clear", "grant", "revoke"],
        description: "操作类型：list=列出应用；install=安装APK(需apk_path)；uninstall=卸载(需package)；clear=清数据(需package)；grant/revoke=授权/撤销(需package+permission)"
      },
      package: { type: "string", description: "包名，如 com.example.app" },
      apk_path: { type: "string", description: "install 时的 APK 绝对路径" },
      permission: { type: "string", description: "grant/revoke 时的权限名，如 android.permission.CAMERA" },
      third_party_only: { type: "boolean", description: "list 时是否只列第三方应用" },
      filter: { type: "string", description: "list 时按关键字过滤包名" }
    },
    output: {
      schema: resultSchema({
        count: { type: "number" },
        thirdPartyOnly: { type: "boolean" },
        packages: { type: "array", items: { type: "string" } }
      }),
      render: (_a, v) => renderResult(v)
    },
    async execute(args, exec) {
      await maybeApprove(ctx, exec, "android_package", args.action, args.package || args.apk_path || "");
      const a = safe(args.action);
      const pkg = safe(args.package);
      // 路径不能过 safe()：它会把中文目录名（如 "APK安装包"）整段删掉
      const apk = String(args.apk_path ?? "").trim();
      const perm = safe(args.permission);
      let cmd = "";
      switch (a) {
        case "list":
          cmd = "pm list packages" + (args.third_party_only ? " -3" : "") +
                (args.filter ? " | grep " + safe(args.filter) : "");
          break;
        case "install":
          if (!apk) throw new Error("install 需要 apk_path 参数");
          return await installApk(apk, pkg);
        case "uninstall": cmd = "pm uninstall " + pkg; break;
        case "clear": cmd = "pm clear " + pkg; break;
        case "grant": cmd = "pm grant " + pkg + " " + perm; break;
        case "revoke": cmd = "pm revoke " + pkg + " " + perm; break;
        default: throw new Error("未知 action: " + a);
      }
      const r = await privCmd(cmd, 60000);
      if (a === "list") {
        // v1.20.1（AI 建议③）：把 pm 的纯文本收敛成 count + packages 数组，别再让调用方逐行数
        const pkgs = String(r.stdout || "").split(/\r?\n/)
          .map((s) => s.trim())
          .filter((s) => s.startsWith("package:"))
          .map((s) => s.slice("package:".length).trim());
        return { ...r, count: pkgs.length, thirdPartyOnly: !!args.third_party_only, packages: pkgs.slice(0, 200) };
      }
      return r;
    }
  }));

  // 2) 应用管理
  ctx.tools.register(defineTool({
    name: "android_app",
    description: "Android 应用管理：启动应用、强制停止应用、查看当前前台应用。底层走 am/dumpsys（root su 或 Shizuku 特权通道）。",
    parameters: {
      action: {
        type: "string", required: true,
        enum: ["launch", "force_stop", "current"],
        description: "launch=启动应用(需package)；force_stop=强制停止(需package)；current=查看当前前台应用"
      },
      package: { type: "string", description: "目标包名" },
      activity: { type: "string", description: "launch 时指定 activity 组件名（可选，留空自动用 launcher 入口）" }
    },
    output: { schema: resultSchema(), render: (_a, v) => renderResult(v) },
    async execute(args, exec) {
      await maybeApprove(ctx, exec, "android_app", args.action, args.package || "");
      const a = safe(args.action);
      const pkg = safe(args.package);
      let cmd = "";
      switch (a) {
        case "launch":
          cmd = args.activity
            ? "am start -n " + pkg + "/" + safe(args.activity)
            : "monkey -p " + pkg + " -c android.intent.category.LAUNCHER 1";
          break;
        case "force_stop": cmd = "am force-stop " + pkg; break;
        case "current": cmd = "dumpsys activity activities | grep -E 'mResumedActivity|mFocusedApp' | head -5"; break;
        default: throw new Error("未知 action: " + a);
      }
      return await privCmd(cmd, 30000);
    }
  }));

  // 3) 系统设置
  ctx.tools.register(defineTool({
    name: "android_setting",
    description: "Android 系统设置读写：settings get/put/list，namespace 为 global/system/secure。改设置影响系统行为，请谨慎。",
    parameters: {
      action: { type: "string", required: true, enum: ["get", "put", "list"], description: "get=读；put=写；list=列出某 namespace 全部" },
      namespace: { type: "string", enum: ["global", "system", "secure"], description: "设置命名空间" },
      key: { type: "string", description: "设置项 key" },
      value: { type: "string", description: "put 时写入的值" }
    },
    output: {
      schema: resultSchema({
        namespace: { type: "string" },
        key: { type: "string" },
        value: { type: "string" },
        range: { type: "string" }
      }),
      render: (_a, v) => renderResult(v)
    },
    async execute(args, exec) {
      await maybeApprove(ctx, exec, "android_setting", args.action, (args.namespace || "") + " " + (args.key || ""));
      const a = safe(args.action);
      const ns = safe(args.namespace);
      const key = safe(args.key);
      const val = safe(args.value);
      let cmd = "";
      switch (a) {
        case "get": cmd = "settings get " + ns + " " + key; break;
        case "put": cmd = "settings put " + ns + " " + key + " " + val; break;
        case "list": cmd = "settings list " + ns; break;
        default: throw new Error("未知 action: " + a);
      }
      const r = await privCmd(cmd, 30000);
      if (a === "get") {
        // v1.20.1（AI 建议③）：回 namespace/key/value + 量纲提示；读不到明确报 not found。
        // ⚠ AI 实测：同一个 settings get，值有时落 stdout、有时落 stderr（特权通道实现差异）——
        // 所以取值必须 stdout || stderr，否则会把成功读取误判成失败。
        const value = String(r.stdout || "").trim() || String(r.stderr || "").trim();
        const found = r.ok && value !== "" && value !== "null";
        return {
          ...r,
          ok: found,
          namespace: ns,
          key,
          value,
          range: SETTING_RANGE[key] || "",
          ...(found ? {} : { error: r.error || ("not found: " + ns + "/" + key) })
        };
      }
      return r;
    }
  }));

  // 4) 截图
  ctx.tools.register(defineTool({
    name: "android_screenshot",
    description: "截取当前屏幕，保存为 PNG，返回文件路径。默认存到 /storage/emulated/0/Android/data/com.jiurongzhaozs.dsq/files/screenshots/。",
    parameters: {
      save_path: { type: "string", description: "可选，完整保存路径；留空自动生成" }
    },
    output: {
      schema: resultSchema({ path: { type: "string" } }),
      render: (_a, v) => [{
        type: "text",
        text: v.ok ? "截图已保存：\n" + v.path : "截图失败：" + (v.error || v.stderr || "未知错误")
      }]
    },
    async execute(args, exec) {
      await maybeApprove(ctx, exec, "android_screenshot", "screenshot", "");
      const ts = new Date().toISOString().replace(/[:.]/g, "-");
      const path = args.save_path
        ? safe(args.save_path)
        : "/storage/emulated/0/Android/data/com.jiurongzhaozs.dsq/files/screenshots/shot-" + ts + ".png";
      const r = await privCmd("mkdir -p " + path.substring(0, path.lastIndexOf("/")) + "; screencap -p " + path + " && echo __SHOT_OK__", 30000);
      return { ...r, path: r.ok ? path : "" };
    }
  }));

  // 5) 模拟输入
  ctx.tools.register(defineTool({
    name: "android_input",
    description: "模拟用户输入（需特权通道 root/Shizuku）：点击坐标、滑动、输入文本、发送按键事件。用于自动化操作当前屏幕。坐标以屏幕像素为单位。" +
      "text 动作：纯 ASCII 走系统 input text；含中文/emoji 等非 ASCII 字符时自动改为「写剪贴板 + 粘贴」——" +
      "input text 通道会静默丢弃非 ASCII 字符且不报错，绝不能用它输入中文。中文也可直接用无障碍版 android_type。",
    parameters: {
      action: { type: "string", required: true, enum: ["tap", "swipe", "text", "keyevent"], description: "tap=点击；swipe=滑动；text=输入文本；keyevent=按键" },
      x: { type: "number", description: "tap 的 x 坐标 / swipe 起点 x" },
      y: { type: "number", description: "tap 的 y 坐标 / swipe 起点 y" },
      x2: { type: "number", description: "swipe 终点 x" },
      y2: { type: "number", description: "swipe 终点 y" },
      duration: { type: "number", description: "swipe 持续时间(毫秒，默认 300)" },
      text: { type: "string", description: "text 动作要输入的文本（支持中文：非 ASCII 会自动走剪贴板粘贴）" },
      keycode: { type: "number", description: "keyevent 的按键码，如 3=HOME, 4=BACK, 26=POWER" }
    },
    output: {
      schema: resultSchema({
        action: { type: "string" },
        injected: { type: "boolean" },
        x: { type: "number" }, y: { type: "number" },
        screenW: { type: "number" }, screenH: { type: "number" },
        targetPackage: { type: "string" }
      }),
      render: (_a, v) => [{
        type: "text",
        text: v.ok
          ? `已执行 ${v.action || "?"}${v.injected ? "（已注入）" : "（未注入）"}` +
            (typeof v.x === "number" ? ` @(${v.x},${v.y}) 屏幕 ${v.screenW}x${v.screenH}` : "") +
            (v.targetPackage ? ` → 前台 ${v.targetPackage}` : "") +
            (v.stdout ? "\n" + v.stdout : "")
          : "执行失败：" + (v.error || v.stderr || "未知错误")
      }]
    },
    async execute(args, exec) {
      await maybeApprove(ctx, exec, "android_input", args.action, args.text || "");
      const a = safe(args.action);
      const sz = await screenSize();
      // ⚠ 输出 schema 是 additionalProperties:false 且 x/y 声明为 number ——
      //   text/keyevent 没有坐标，**不能**把 x/y 放成 null（会被判非法输出：value.x 必须为数字）。
      const base = {
        action: a, injected: false,
        screenW: sz ? sz.w : 0, screenH: sz ? sz.h : 0, targetPackage: ""
      };
      const withXY = (x, y) => { base.x = x; base.y = y; return base; };
      const bad = (msg, extra) => ({ ...base, ok: false, exit_code: -1, stdout: "", stderr: "", error: msg, ...(extra || {}) });
      let cmd = "";
      switch (a) {
        case "tap": {
          const x = Math.round(Number(args.x) || 0);
          const y = Math.round(Number(args.y) || 0);
          // v1.20.1（AI 建议②）：越界必须明确失败，不能给一个 exit_code=0 的"静默成功"
          if (!sz) return bad("拿不到屏幕尺寸（wm size 无返回），拒绝盲点");
          if (x < 0 || y < 0 || x >= sz.w || y >= sz.h) {
            return bad(`坐标越界：(${x},${y}) 不在 0..${sz.w - 1} × 0..${sz.h - 1}`, { x, y });
          }
          withXY(x, y);
          cmd = "input tap " + x + " " + y;
          break;
        }
        case "swipe": {
          const nums = [args.x, args.y, args.x2, args.y2].map((v) => Math.round(Number(v) || 0));
          if (!sz) return bad("拿不到屏幕尺寸（wm size 无返回），拒绝盲滑");
          for (const [i, n] of nums.entries()) {
            const lim = i % 2 === 0 ? sz.w : sz.h;
            if (n < 0 || n >= lim) return bad(`swipe 坐标越界：${n} 不在 0..${lim - 1}`, { x: nums[0], y: nums[1] });
          }
          withXY(nums[0], nums[1]);
          cmd = "input swipe " + nums[0] + " " + nums[1] + " " + nums[2] + " " + nums[3] + " " +
                Math.max(50, Math.round(Number(args.duration) || 300));
          break;
        }
        case "text": {
          const text = String(args.text ?? "");
          if (!/^[\x20-\x7e]*$/.test(text)) {
            // 非 ASCII（中文/emoji 等）：input text 会静默丢弃这些字符且 exit_code 仍为 0，
            // 所以改走「剪贴板 + 粘贴」；写剪贴板走 App 本地 HTTP POST（GET 会被当成 read，见 appPost）。
            const wrote = await appPost("/clipboard", { action: "write", content: text });
            if (!wrote || wrote.ok !== true) {
              return bad("文本含非 ASCII 字符，需经剪贴板粘贴，但写入剪贴板失败：" +
                ((wrote && wrote.error) || "未知错误"));
            }
            const pasted = await privCmd("input keyevent 279", 15000); // 279 = KEYCODE_PASTE
            const pkg = await currentPackage();
            return {
              ...base, ...pasted, injected: !!pasted.ok, targetPackage: pkg,
              stdout: pasted.ok ? ("已通过剪贴板粘贴输入（" + text.length + " 字符，含非 ASCII）" + (pasted.stdout ? "\n" + pasted.stdout : "")) : pasted.stdout
            };
          }
          // ASCII：空格必须转成 %s，否则会被命令解析当成参数分隔符吃掉
          cmd = "input text " + shq(text.replace(/ /g, "%s"));
          break;
        }
        case "keyevent":
          cmd = "input keyevent " + Math.round(Number(args.keycode) || 0);
          break;
        default: throw new Error("未知 action: " + a);
      }
      const r = await privCmd(cmd, 15000);
      const pkg = await currentPackage();
      // v1.20.1（AI 建议②）：把"注入到底有没有发生"变成可判定字段，而不是空 stdout
      return { ...base, ...r, injected: !!r.ok, targetPackage: pkg };
    }
  }));
}

export { apply, inject, name };
