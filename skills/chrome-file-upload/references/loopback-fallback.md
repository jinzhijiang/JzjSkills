# 备用方案：本地 CORS 服务 + 页面 fetch（回环）

> **默认不用。** 日常网页文件上传请直接走 `ego-browser` 原生通道（`page.setInputFiles()` / `page.waitForFileChooser()` + `chooser.setFiles()`）；极端自定义控件优先走 `SKILL.md` 中的 `scripts/ego_upload.py --mode inject`（分块写入 + SHA-256 校验）。只有在上述路径都不可用（例如目标控件只能接受页面 JS 构造的 `File` 且文件极大不适合 base64 分块，或所处环境仅支持执行页面 JS、没有 `ego-browser` 文件绑定能力）时，才退回这里。

让页面**自己**从本地 HTTP 服务拉取文件，再用 JS 构造 `File` 塞进 `<input type=file>`，文件字节不经过脚本参数或 base64 编码。

## 前提与限制

- 从 HTTPS 页面发往 `http://127.0.0.1:<port>` 属于跨私有网络请求（Chrome Private Network Access）。
- Chromium 可能会在地址栏弹出「访问本地网络设备」权限提示，必须由用户在浏览器中点击「允许」后才能连通；若在部分浏览器配置下被策略直接拒绝（`TypeError: Failed to fetch` 且不弹框），本方案不可用，请回到 `SKILL.md` 的 `ego-browser` 原生直传或 `inject` 模式。

## 步骤

### 1. 把文件收进临时目录，起本地服务

```bash
SP="${TMPDIR:-/tmp}/cfu-upload"   # 会话级临时目录，不要放进项目仓库
mkdir -p "$SP" && cp /abs/path/app.apk "$SP/"
python3 scripts/cors_server.py 8912 --root "$SP" &
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8912/app.apk   # 期望 200
```

`scripts/cors_server.py` 仅监听 `127.0.0.1`，并附带 `Access-Control-Allow-Origin: *` 和 `Access-Control-Allow-Private-Network: true`。

### 2. 首次放行本地源（探活）

先用小文件发一次异步 `fetch` 探测权限（以 `ego-browser nodejs` 为例）：

```bash
ego-browser nodejs <<'EOF'
const task = await taskSpace(7);
const page = task.page("p1");
await page.evaluate(() => {
  window.__probe = { state: "start" };
  fetch("http://127.0.0.1:8912/<小文件>?r=" + Date.now())
    .then((r) => r.blob())
    .then((b) => { window.__probe = { state: "blob", size: b.size }; })
    .catch((e) => { window.__probe = { state: "error", msg: String(e) }; });
  return "kicked";
});
EOF
```

若请求一直停在 `start` 且服务端无日志，说明浏览器正在等待本地网络访问授权：调用 `await task.handOff()` 请用户在地址栏点击「允许」，确认后再 `takeOverTaskSpace(7)` 检查 `window.__probe` 是否变为 `blob`。

### 3. 异步拉取并注入（分两轮，避免触发 eval 超时）

第一轮异步启动拉取与注入：

```bash
ego-browser nodejs <<'EOF'
const task = await taskSpace(7);
const page = task.page("p1");
await page.evaluate(() => {
  window.__up = { state: "running" };
  (async () => {
    try {
      const r = await fetch("http://127.0.0.1:8912/app.apk?r=" + Date.now());
      if (!r.ok) throw new Error("HTTP " + r.status);
      const b = await r.blob();
      const input = document.querySelector('[data-cfu="apk"]');
      if (!input) throw new Error("input not found");
      const dt = new DataTransfer();
      dt.items.add(new File([b], "app.apk", { type: "application/vnd.android.package-archive" }));
      input.files = dt.files;
      setTimeout(() => {
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }, 0);
      window.__up = { state: "done", size: b.size };
    } catch (e) {
      window.__up = { state: "error", msg: String(e) };
    }
  })();
  return "kicked";
});
EOF
```

第二轮读回 `window.__up` 确认状态为 `done`（不要在单次 `page.evaluate()` 里顶层 `await` 大文件拉取，以免触发安全超时）。表单在同源 iframe 里时，`File` / `DataTransfer` / `Event` 必须使用 iframe 自己的 `contentWindow` 构造。

### 4. 收尾

```bash
pkill -f cors_server.py
rm -rf "$SP"
```

## 常见坑

| 坑 | 处理 |
|----|------|
| 第一个跨源请求永远 pending | 本地网络访问未放行，调 `task.handOff()` 请用户点「允许」；服务端日志空白说明请求未出浏览器 |
| 直接报 `TypeError: Failed to fetch` 且不弹框 | 当前浏览器配置拒绝回环请求，改用 `SKILL.md` 的 `ego-browser` 原生 `setInputFiles()` 或 `ego_upload.py --mode inject` |
| 顶层 `await` 触发 `page.evaluate()` 安全超时 | 用 IIFE 异步启动并写 `window.__up`，下一轮再读结果 |
| 注入后 `input.files.length === 0` | 前端组件已读走并清空，属正常现象，以页面回显与上传请求为准 |
| 重启服务提示端口被占 | 起服务前先执行 `pkill -f cors_server.py` |
