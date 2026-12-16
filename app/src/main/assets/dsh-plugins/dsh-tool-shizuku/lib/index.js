/**
 * Android Shizuku / Root 特权工具插件：给 DSQ 提供特权 shell 能力。
 *
 * 特权通道由 App 进程持有（root su 或 Shizuku，由 App 探测后通过环境变量告知）：
 *   - ROOT_AVAILABLE=1  ：设备有 root
 *   - SHIZUKU_AVAILABLE=1：Shizuku 已授权
 * 两者都未授予时（ROOT_AVAILABLE != 1 且 SHIZUKU_AVAILABLE != 1），
 * **不注册特权工具** —— AI 的工具列表里没有 shizuku_shell，自然不会反复尝试调用；
 * 此时文件读写走 DSH 自带的 fs/bash 工具（只需"所有文件访问权限"，无需特权）。
 *
 * 为什么不在插件里直接 spawn su / app_process：DSH 引擎跑在 proot Ubuntu 里，
 * 看不到 Android 的 /system/bin，也不能在 proot 内加载 Android dex。所有特权命令统一走
 * App 进程的本地 HTTP 桥：POST 127.0.0.1:${APP_NOTIFY_PORT||3081}/shell
 * （body {command, timeout_ms, token}，X-DSH-Token 校验）。
 *
 * 默认在已授权的通道下自动执行（无需逐次审批）。
 * 如需恢复"每次确认"，给引擎设置环境变量 SHIZUKU_APPROVE=ask。
 */
import { defineTool } from "@deepseek-ai/dsh-tools";
import { request as httpRequest } from "node:http";

const name = "tool-shizuku";
const inject = ["tools"];

const appPort = () => Number(process.env.APP_NOTIFY_PORT) || 3081;

/** 特权通道是否可用（root 或 Shizuku 任一授予即可）。 */
function privilegedAvailable() {
  return process.env.ROOT_AVAILABLE === "1" || process.env.SHIZUKU_AVAILABLE === "1";
}

/**
 * 经 **App 进程** 的特权 shell 桥执行命令：POST 127.0.0.1:<APP_NOTIFY_PORT>/shell。
 * 返回统一结构 { ok, exit_code, stdout, stderr, error? }，不携带额外的内部字段
 * （工具输出 schema 是 additionalProperties:false）。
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

/** shell 单引号字面量（中文/空格/标点安全；v1.20.1 通知校验用）。 */
function shq(s) {
  return "'" + String(s == null ? "" : s).replace(/'/g, "'\\''") + "'";
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function apply(ctx) {
  const approval = () => ctx.get("approval");
  const available = privilegedAvailable();

  // 1) 特权 shell（默认自动执行，SHIZUKU_APPROVE=ask 时逐次审批）
  // 未授予 root 且未授予 Shizuku 时**不注册**本工具：AI 工具列表里没有它，
  // 就不会反复尝试特权命令；此时文件读写应使用 DSH 自带的 fs/bash 工具。
  if (available) {
    ctx.tools.register(defineTool({
      name: "shizuku_shell",
      description:
        "通过特权通道（root su 或 Shizuku，二选一，自动选择可用者）以系统 shell 权限执行一条命令，用于普通 bash 工具做不到的、需要系统/root 级权限的操作（例如 pm install/uninstall、am 启动/停止应用、settings 修改系统设置、dumpsys 查询系统状态、grant/revoke 运行时权限等）。" +
        "命令会在已授权的通道下自动执行（默认无需逐次确认）；仅当环境变量 SHIZUKU_APPROVE=ask 时才需要逐次审批。优先用普通 `bash` 工具，只有确实需要系统特权时才用本工具。",
      parameters: {
        command: {
          type: "string",
          required: true,
          description: "要执行的 shell 命令。会以系统/root 权限运行，请写清楚、可审计。"
        },
        timeout_ms: {
          type: "number",
          description: "超时毫秒，默认 30000，最大 120000。"
        }
      },
      output: {
        schema: {
          type: "object",
          additionalProperties: false,
          properties: {
            ok: { type: "boolean", required: true },
            exit_code: { type: "number" },
            stdout: { type: "string" },
            stderr: { type: "string" },
            error: { type: "string" }
          }
        },
        render: (_args, value) => [{
          type: "text",
          text: (value.ok ? "" : "执行失败：" + (value.error || value.stderr || "未知错误") + "\n\n") +
            "exit_code: " + value.exit_code + "\n" +
            (value.stdout ? "stdout:\n" + value.stdout : "") +
            (value.stderr ? "\nstderr:\n" + value.stderr : "")
        }]
      },
      async execute(args, exec) {
        // 审批：默认自动允许。如需每次确认，设 SHIZUKU_APPROVE=ask。
        if (process.env.SHIZUKU_APPROVE === "ask") {
          const approver = approval();
          if (approver === undefined) {
            throw new Error("审批服务未挂载，无法安全执行特权命令");
          }
          const reason = "特权命令：" + args.command;
          const outcome = await approver.request({
            agent: exec.agent,
            toolName: "shizuku_shell",
            callId: exec.callId,
            reason,
            signal: exec.signal
          });
          if (outcome !== "allowed-once") {
            throw new Error(`特权命令未获批准（${outcome}）：${args.command}`);
          }
        }
        return await privCmd(args.command, args.timeout_ms);
      }
    }));
  }

  // 2) 授权状态探测（只读，不审批）。未授权时仍注册：AI 能自查"为什么没有特权工具"，
  //    得到"未授权"后就不会反复尝试特权命令；此时文件操作用 fs/bash 工具。
  ctx.tools.register(defineTool({
    name: "shizuku_status",
    description: "检查特权通道（root/Shizuku）是否可用且已授权。返回是否可用，以及失败时的原因。未授权时文件读写请使用 fs/bash 工具（只需所有文件访问权限），无需特权。",
    parameters: {},
    output: {
      schema: {
        type: "object",
        additionalProperties: false,
        properties: {
          available: { type: "boolean", required: true },
          channel: { type: "string" },
          detail: { type: "string" }
        }
      },
      render: (_args, value) => [{
        type: "text",
        text: value.available
          ? "特权通道可用（" + value.channel + "）"
          : "特权通道不可用：" + (value.detail || "未知原因") + "；文件读写请用 fs/bash 工具"
      }]
    },
    async execute() {
      const appId = process.env.SHIZUKU_APP_ID || "";
      // 声称的通道必须实跑一次验证：App 侧环境变量只表示“探测时已授权”，
      // 实际命令仍可能因 Shizuku 服务被杀/未授权/App 桥未启动而失败。
      if (process.env.ROOT_AVAILABLE === "1") {
        const rr = await appShellCmd("id", 10000);
        if (rr.ok && /uid=0/.test(rr.stdout || "")) {
          return { available: true, channel: "root(su)", detail: "已授予 root 权限" };
        }
        if (process.env.SHIZUKU_AVAILABLE !== "1") {
          return {
            available: false,
            channel: "root(su)",
            detail: "root 通道实测失败：" + (rr.error || rr.stderr || rr.stdout || "未知错误")
          };
        }
      }
      if (process.env.SHIZUKU_AVAILABLE === "1") {
        const ra = await appShellCmd("echo __SHIZUKU_OK__", 10000);
        if (ra.ok && String(ra.stdout || "").includes("__SHIZUKU_OK__")) {
          return { available: true, channel: "shizuku(App 进程 / Shizuku API)", detail: "Shizuku 已授权（appId=" + appId + "）" };
        }
        return {
          available: false,
          channel: "shizuku(App 进程 / Shizuku API)",
          detail: "Shizuku 通道实测失败（appId=" + appId + "）：" + (ra.error || ra.stderr || ra.stdout || "未知错误")
        };
      }
      return { available: false, channel: "none", detail: "root 与 Shizuku 均未授予" };
    }
  }));

  // 3) AI 发通知（**不依赖特权**：只需 App 通知权限，走本地 127.0.0.1:3081）
  // 始终注册：即使没有 root/Shizuku，只要用户在系统设置里给了通知权限就能发。
  ctx.tools.register(defineTool({
    name: "android_notify",
    description: "向用户手机发送一条系统通知（标题 + 正文）。**只需要通知权限（POST_NOTIFICATIONS），不需要 Shizuku/root**。用于：后台任务完成、需要用户关注、长时间任务的进度提醒等。如果返回 ok:false 且提示通知权限未授予，请让用户在系统设置里为本应用开启通知权限后重试。",
    parameters: {
      title: {
        type: "string",
        required: true,
        description: "通知标题，简短（建议不超过 20 字）。"
      },
      text: {
        type: "string",
        required: true,
        description: "通知正文，说明发生了什么或需要用户做什么。"
      }
    },
    output: {
      schema: {
        type: "object",
        additionalProperties: false,
        properties: {
          ok: { type: "boolean", required: true },
          error: { type: "string" },
          posted: { type: "boolean" },
          visible: { type: "boolean" },
          evidence: { type: "string" }
        }
      },
      render: (_args, value) => [{
        type: "text",
        text: value.ok
          ? "通知已发送 ✅" + (typeof value.visible === "boolean"
              ? "（通知栏可见：" + (value.visible ? "是" : "**否**") + "）" : "")
          : "通知发送失败：" + (value.error || "未知错误")
      }]
    },
    async execute(args) {
      try {
        const http = await import("node:http");
        const port = Number(process.env.APP_NOTIFY_PORT) || 3081;
        const body = JSON.stringify({ title: String(args.title || ""), text: String(args.text || "") });
        const result = await new Promise((resolve) => {
          const req = http.request({
            host: "127.0.0.1",
            port,
            path: "/notify",
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Content-Length": Buffer.byteLength(body),
              // v1.18.0：本地服务全路由鉴权，通知也必须带令牌
              "X-DSH-Token": process.env.APP_LOCAL_TOKEN || ""
            }
          }, (res) => {
            let d = "";
            res.on("data", (c) => d += c);
            res.on("end", () => {
              try { resolve(JSON.parse(d || "{}")); }
              catch (e) { resolve({ ok: false, error: "响应解析失败" }); }
            });
          });
          req.setTimeout(5000, () => { req.destroy(); resolve({ ok: false, error: "通知服务超时" }); });
          req.on("error", (e) => resolve({ ok: false, error: String(e && e.message || e) }));
          req.write(body);
          req.end();
        });
        if (!result || result.ok !== true) return { ...result, posted: false };
        // v1.20.1（AI 建议③）：发完立刻用特权 shell 校验标题/正文是否真的在通知栏里，
        // 别让"App 说发送成功、系统其实静默拦截"变成假成功（标题/正文在 dumpsys 里是两行）。
        await sleep(700);
        const title = String(args.title || "");
        const text = String(args.text || "");
        const vt = await privCmd("dumpsys notification --noredact 2>/dev/null | grep -F " + shq(title) + " | head -2", 15000);
        const vx = await privCmd("dumpsys notification --noredact 2>/dev/null | grep -F " + shq(text) + " | head -2", 15000);
        const lines = [vt.stdout, vx.stdout].map((s) => String(s || "").trim()).filter(Boolean);
        const visible = lines.length >= 2;
        return {
          ok: true,
          posted: true,
          visible,
          evidence: lines.join(" | ").slice(0, 500)
        };
      } catch (e) {
        return { ok: false, posted: false, error: String(e && e.message || e) };
      }
    }
  }));

  // 4) 本地设置（**不依赖特权写入**：走 App 的 WRITE_SETTINGS；读值走特权 shell）
  ctx.tools.register(defineTool({
    name: "android_setting_app",
    description:
      "读写 App 自身的 Settings.System 设置。**写入不需要 Shizuku/root**（只需「修改系统设置」WRITE_SETTINGS 权限）；" +
      "读取走特权 shell 的 settings get（需要 Shizuku/root 任一）。" +
      "常用 key：screen_brightness（亮度 0-255）、screen_brightness_mode（0=手动 1=自动）、screen_off_timeout（屏幕超时毫秒，如 60000）、" +
      "accelerometer_rotation（自动旋转 0/1）、font_scale（字体大小，如 1.0/1.3）、volume_music/volume_ring/volume_alarm/volume_notification（音量 0-15）、" +
      "sound_effects_enabled（触摸音 0/1）、haptic_feedback_enabled（震动反馈 0/1）、notification_light_pulse（通知灯 0/1）、ringtone（铃声 Uri）。" +
      "put 会带回 oldValue/newValue（一次调用就能确认翻转与还原）；改 Global/Secure 命名空间请用 shizuku_shell 的 settings 命令。",
    parameters: {
      action: {
        type: "string", enum: ["get", "put"],
        description: "get=读当前值（走特权 shell）；put=写入（缺省，走 App WRITE_SETTINGS）"
      },
      key: {
        type: "string", required: true,
        description: "Settings.System 的 key（见工具描述常用清单）"
      },
      value: {
        type: "string",
        description: "put 时要写入的值（数字或字符串）；action=get 时可省略"
      }
    },
    output: {
      schema: {
        type: "object",
        additionalProperties: false,
        properties: {
          ok: { type: "boolean", required: true },
          error: { type: "string" },
          namespace: { type: "string" },
          key: { type: "string" },
          value: { type: "string" },
          oldValue: { type: "string" },
          newValue: { type: "string" },
          stream: { type: "string" },
          level: { type: "number" },
          max: { type: "number" }
        }
      },
      render: (_args, value) => [{
        type: "text",
        text: value.ok
          ? (value.action === "get" || (value.value !== undefined && value.newValue === undefined)
              ? (value.key || "?") + " = " + (value.value === "" ? "(空)" : value.value)
              : (value.stream
                  ? "已设置 " + value.stream + " = " + value.level + "（最大 " + value.max + "）✅"
                  : "已设置 " + (value.key || "?") + "：" + (value.oldValue ?? "?") + " → " + (value.newValue ?? "?") + " ✅"))
          : "设置失败：" + (value.error || "未知错误")
      }]
    },
    async execute(args) {
      const action = String(args.action || "put").toLowerCase();
      const key = String(args.key || "");
      if (!key) return { ok: false, error: "缺少 key 参数" };
      try {
        // 读当前值：特权 shell（输出可能落在 stdout 或 stderr，统一取非空的那个）
        const readKey = async () => {
          const r = await privCmd("settings get system " + shq(key), 15000);
          const v = String(r.stdout || "").trim() || String(r.stderr || "").trim();
          return { ok: r.ok && v !== "" && v !== "null", value: v, raw: r };
        };
        if (action === "get") {
          const cur = await readKey();
          return {
            ok: cur.ok,
            namespace: "system",
            key,
            value: cur.value,
            ...(cur.ok ? {} : { error: cur.raw.error || ("读不到 " + key) })
          };
        }
        const before = await readKey();
        const val = String(args.value == null ? "" : args.value);
        const http = await import("node:http");
        const port = Number(process.env.APP_NOTIFY_PORT) || 3081;
        const body = JSON.stringify({ key, value: val });
        const posted = await new Promise((resolve) => {
          const req = http.request({
            host: "127.0.0.1", port, path: "/setting", method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Content-Length": Buffer.byteLength(body),
              // v1.18.0：本地服务全路由鉴权
              "X-DSH-Token": process.env.APP_LOCAL_TOKEN || ""
            }
          }, (res) => {
            let d = "";
            res.on("data", (c) => d += c);
            res.on("end", () => {
              try { resolve(JSON.parse(d || "{}")); }
              catch (e) { resolve({ ok: false, error: "响应解析失败" }); }
            });
          });
          req.setTimeout(5000, () => { req.destroy(); resolve({ ok: false, error: "本地服务超时" }); });
          req.on("error", (e) => resolve({ ok: false, error: String(e && e.message || e) }));
          req.write(body);
          req.end();
        });
        if (!posted || posted.ok !== true) {
          return { ...posted, ok: false, namespace: "system", key, oldValue: before.value };
        }
        await sleep(250);
        const after = await readKey();
        // 音量类由 App 返回 stream/level/max；普通 key 由回读得到 newValue
        return {
          ...posted,
          ok: true,
          namespace: "system",
          key,
          oldValue: before.value,
          newValue: after.value,
          ...(typeof posted.level === "number" ? { newValue: String(posted.level) } : {})
        };
      } catch (e) {
        return { ok: false, error: String(e && e.message || e) };
      }
    }
  }));

  // 5) 剪贴板（**不依赖特权**：读写系统剪贴板，无需任何特殊权限）
  ctx.tools.register(defineTool({
    name: "android_clipboard",
    description: "读写手机剪贴板。**不需要 Shizuku/root 和任何特殊权限**。action=read 读取当前剪贴板内容；action=write 把 content 写入剪贴板（如 AI 生成代码/文本后让用户粘贴）。",
    parameters: {
      action: {
        type: "string", required: true,
        enum: ["read", "write"],
        description: "read=读取剪贴板内容；write=写入剪贴板（需带 content）"
      },
      content: { type: "string", description: "write 时要写入的文本内容" }
    },
    output: {
      schema: {
        type: "object",
        additionalProperties: false,
        properties: {
          ok: { type: "boolean", required: true },
          content: { type: "string" },
          error: { type: "string" }
        }
      },
      render: (_args, value) => [{
        type: "text",
        text: value.ok
          ? (value.content !== undefined ? "剪贴板内容：\n" + value.content : "已写入剪贴板 ✅")
          : "剪贴板操作失败：" + (value.error || "未知错误")
      }]
    },
    async execute(args) {
      try {
        const http = await import("node:http");
        const port = Number(process.env.APP_NOTIFY_PORT) || 3081;
        const body = JSON.stringify({
          action: String(args.action || "read"),
          content: String(args.content == null ? "" : args.content)
        });
        const result = await new Promise((resolve) => {
          const req = http.request({
            host: "127.0.0.1", port, path: "/clipboard", method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Content-Length": Buffer.byteLength(body),
              // v1.18.0：本地服务全路由鉴权
              "X-DSH-Token": process.env.APP_LOCAL_TOKEN || ""
            }
          }, (res) => {
            let d = "";
            res.on("data", (c) => d += c);
            res.on("end", () => {
              try { resolve(JSON.parse(d || "{}")); }
              catch (e) { resolve({ ok: false, error: "响应解析失败" }); }
            });
          });
          req.setTimeout(5000, () => { req.destroy(); resolve({ ok: false, error: "本地服务超时" }); });
          req.on("error", (e) => resolve({ ok: false, error: String(e && e.message || e) }));
          req.write(body);
          req.end();
        });
        return result;
      } catch (e) {
        return { ok: false, error: String(e && e.message || e) };
      }
    }
  }));
}

export { apply, inject, name };
