#!/usr/bin/env python3
"""极端自定义文件上传控件兜底脚本（依托 ego-browser / Ego Lite）。

日常网页文件上传请直接使用 ego-browser 原生通道（`page.setInputFiles()` 或
`page.waitForFileChooser()` + `chooser.setFiles()`），无需调用本脚本。
本脚本用于原生直传失效、需要多 input 盘点打标与 `--expect-url` 防误传，或需要分块
SHA-256 注入 / 同源 iframe 构造 / 自定义文件名与 MIME 等极端兜底场景。

支持三种模式（省略 --mode 时按参数自动选择，失败不静默重复上传）：
  1. native  （提供 --selector）：对 `page.setInputFiles(selector, paths)` 的受控封装，
     附加 `--expect-url` 校验与本地文件 SHA-256 统一 JSON 回执。
  2. chooser （提供 --trigger）：对 `page.waitForFileChooser()` + `chooser.setFiles(paths)` 的受控封装，
     适用于点击后才动态创建 file input 的上传控件。
  3. inject  （兜底核心；提供 --iframe / --stage-only / --name / --type / --key，或省略 --selector，
     或显式 --mode inject）：在 ego-browser 内置 Node.js 中读文件，分块经 `page.evaluate()` 写入
     `window.__cfu.buf[key]`，页面内拼回 `File` 并核对 SHA-256，再通过 `DataTransfer` 注入并异步派发
     `input`/`change` 事件，适用于同源 iframe、原生 `setInputFiles` 未触发上传逻辑、同步 `change` 超时，
     或需要自定义文件名/MIME/仅暂存的极端自定义控件。

另提供两个辅助动作：
  - --list-inputs：列出当前页（或同源 --iframe 内）所有 input[type=file] 及其上下文。
  - --tag INDEX=VALUE：给指定下标的 input[type=file] 打上 `data-cfu="<VALUE>"` 稳定标记。

用法示例：
    # 1) 列出页面上的 file input，并给第 0 个打标记
    python3 ego_upload.py --space 7 --page p1 --list-inputs
    python3 ego_upload.py --space 7 --page p1 --tag 0=apk

    # 2) 原生直传（默认 native 模式）
    python3 ego_upload.py --space 7 --page p1 --file /abs/app.apk \\
        --expect-url open.lenovomm.com --selector '[data-cfu="apk"]'

    # 3) 点击按钮触发动态文件选择框（chooser 模式）
    python3 ego_upload.py --space 7 --page p1 --file /abs/app.apk \\
        --expect-url developer.huawei.com --trigger 'button.upload'

    # 4) 分块注入 + 页面侧 SHA-256 核对（inject 模式 / 同源 iframe / 仅暂存）
    python3 ego_upload.py --space 7 --page p1 --file /abs/a.png \\
        --mode inject --iframe 'iframe#main' --selector '#uploadapk_btn input[type=file]'

输出一行 JSON，任一步失败输出 `{"error": ...}` 并以非 0 退出。

依赖：python3 标准库 + 已安装的 ego-browser CLI（Ego Lite）。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys

DEFAULT_CHUNK = 1_000_000  # base64 字符数（必须是 4 的倍数；1_000_000 ≈ 750KB 原始字节）
RESULT_PREFIX = "__CFU_RESULT__:"
NOTICE_PREFIX = "[ego-browser:notice]"

EXTRA_TYPES = {
    ".apk": "application/vnd.android.package-archive",
    ".aab": "application/octet-stream",
    ".hap": "application/octet-stream",
    ".app": "application/octet-stream",
    ".ipa": "application/octet-stream",
}


def find_ego_browser() -> str:
    candidates = (
        os.environ.get("EGO_BROWSER_BIN"),
        shutil.which("ego-browser"),
        os.path.expanduser("~/.local/bin/ego-browser"),
        "/opt/homebrew/bin/ego-browser",
        "/usr/local/bin/ego-browser",
    )
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError("ego-browser not found: install Ego Lite or set EGO_BROWSER_BIN")


def guess_mime(name: str, explicit: str | None = None) -> str:
    if explicit:
        return explicit
    ext = os.path.splitext(name)[1].lower()
    return EXTRA_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def parse_space_arg(raw: str) -> int | str:
    stripped = raw.strip()
    if not stripped:
        raise ValueError("--space cannot be empty")
    if re.fullmatch(r"\d+", stripped):
        return int(stripped)
    return stripped


def parse_tag_arg(raw: str) -> tuple[int, str]:
    if "=" not in raw:
        raise ValueError("--tag must be INDEX=VALUE (e.g. 0=apk)")
    idx_s, val = raw.split("=", 1)
    if not re.fullmatch(r"\d+", idx_s):
        raise ValueError(f"--tag index must be a non-negative integer, got {idx_s!r}")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", val):
        raise ValueError(f"--tag value must match [A-Za-z0-9_-]+, got {val!r}")
    return int(idx_s), val


def normalize_chunk_size(raw: int) -> int:
    if raw < 4:
        raise ValueError("--chunk must be >= 4")
    return (raw // 4) * 4


def resolve_mode(args: argparse.Namespace) -> str:
    if args.mode:
        return args.mode
    if args.trigger:
        return "chooser"
    if (
        args.stage_only
        or not args.selector
        or args.iframe
        or args.name
        or args.type
        or args.key
    ):
        return "inject"
    return "native"


def build_config(args: argparse.Namespace) -> dict:
    space = parse_space_arg(args.space)
    action_count = sum(bool(x) for x in (args.list_inputs, args.tag, args.file))
    if action_count == 0:
        raise ValueError("specify one of --list-inputs, --tag INDEX=VALUE, or --file PATH")
    if args.list_inputs and (args.tag or args.file):
        raise ValueError("--list-inputs cannot be combined with --tag or --file")
    if args.tag and args.file:
        raise ValueError("--tag cannot be combined with --file")

    cfg: dict = {
        "space": space,
        "page": args.page,
        "takeOver": bool(args.take_over),
        "claim": bool(args.claim),
        "expectUrl": args.expect_url,
        "iframe": args.iframe,
        "timeout": args.timeout,
    }

    if args.list_inputs:
        cfg["action"] = "list_inputs"
        return cfg

    if args.tag:
        idx, val = parse_tag_arg(args.tag)
        cfg["action"] = "tag"
        cfg["tagIndex"] = idx
        cfg["tagValue"] = val
        return cfg

    mode = resolve_mode(args)
    file_specs = []
    for raw_path in args.file:
        abs_path = os.path.abspath(raw_path)
        if not os.path.isfile(abs_path):
            raise ValueError(f"no such file: {abs_path}")
        base_name = os.path.basename(abs_path)
        file_specs.append({"path": abs_path, "baseName": base_name})

    if len(file_specs) > 1 and any((args.name, args.type, args.key)):
        raise ValueError("--name, --type, and --key can only be used with a single --file")

    if mode == "native":
        if not args.selector:
            raise ValueError("native mode requires --selector")
        if args.iframe:
            raise ValueError("native mode does not use --iframe; use a snapshot ref or --mode inject")
        if args.stage_only:
            raise ValueError("--stage-only is only valid in inject mode")
        if any((args.name, args.type, args.key)):
            raise ValueError("--name, --type, and --key are only valid in inject mode")
    elif mode == "chooser":
        trigger = args.trigger or args.selector
        if not trigger:
            raise ValueError("chooser mode requires --trigger (or --selector)")
        if args.iframe:
            raise ValueError("chooser mode does not use --iframe; pass an ego-browser ref/selector as --trigger")
        if args.stage_only:
            raise ValueError("--stage-only is only valid in inject mode")
        if any((args.name, args.type, args.key)):
            raise ValueError("--name, --type, and --key are only valid in inject mode")
        cfg["trigger"] = trigger
    elif mode == "inject":
        cfg["chunk"] = normalize_chunk_size(args.chunk)
        cfg["stageOnly"] = bool(args.stage_only or not args.selector)
    else:
        raise ValueError(f"unsupported mode: {mode}")

    for spec in file_specs:
        name = args.name or spec["baseName"]
        spec["name"] = name
        spec["type"] = guess_mime(name, args.type)
        spec["key"] = args.key or re.sub(r"[^A-Za-z0-9_-]", "_", name)

    cfg["action"] = "upload"
    cfg["mode"] = mode
    cfg["selector"] = args.selector
    cfg["files"] = file_specs
    return cfg


def build_node_script(cfg: dict) -> str:
    cfg_json = json.dumps(cfg, ensure_ascii=False)
    prefix_json = json.dumps(RESULT_PREFIX)
    return f"""const CFG = {cfg_json};
const RESULT_PREFIX = {prefix_json};

async function resolvePage(cfg) {{
  const spaces = await listTaskSpaces();
  const entry = spaces.find((s) =>
    typeof cfg.space === "number" ? s.id === cfg.space : s.name === cfg.space
  );
  if (!entry) {{
    const summary = spaces.map((s) => `${{s.id}}:${{s.name}}(${{s.ownership}})`).join(", ") || "none";
    throw new Error(`task space not found: ${{JSON.stringify(cfg.space)}}; available: ${{summary}}`);
  }}

  let task;
  if (entry.ownership === "agent") {{
    task = await taskSpace(entry.id);
  }} else if (entry.ownership === "agentDelegatedToUser") {{
    if (!cfg.takeOver) {{
      throw new Error(
        `task space ${{entry.id}} (${{entry.name}}) is delegated to user; wait for user confirmation and pass --take-over`
      );
    }}
    task = await takeOverTaskSpace(entry.id);
  }} else if (entry.ownership === "user") {{
    if (!cfg.claim) {{
      throw new Error(
        `task space ${{entry.id}} (${{entry.name}}) is user-owned; pass --claim only with user approval or to resume a space you finished with kept Pages`
      );
    }}
    task = await claimTaskSpace(entry.id);
  }} else {{
    throw new Error(`task space ${{entry.id}} (${{entry.name}}) has unexpected ownership: ${{entry.ownership}}`);
  }}

  let managed = await task.pages();
  if (managed.length === 0 && (cfg.claim || cfg.takeOver)) {{
    const tabs = await task.tabs();
    const targetTab = tabs.find((t) => t.active) ?? tabs[0];
    if (targetTab && !targetTab.label) {{
      await task.adopt(targetTab.page);
      managed = await task.pages();
    }}
  }}

  let page;
  if (cfg.page) {{
    page = managed.find((p) => p.label === cfg.page);
    if (!page) {{
      const labels = managed.map((p) => p.label).join(", ") || "none";
      throw new Error(`page label ${{JSON.stringify(cfg.page)}} not found in space ${{task.spaceId}}; managed pages: ${{labels}}`);
    }}
  }} else if (managed.length === 1) {{
    page = managed[0];
  }} else if (managed.length === 0) {{
    const tabs = await task.tabs();
    throw new Error(`no managed pages in space ${{task.spaceId}} (tabs: ${{tabs.length}}); adopt a tab first`);
  }} else {{
    const desc = [];
    for (const p of managed) {{
      desc.push(`${{p.label}}=${{await p.url()}}`);
    }}
    throw new Error(`multiple managed pages in space ${{task.spaceId}}; specify --page (${{desc.join(", ")}})`);
  }}

  const url = await page.url();
  if (cfg.expectUrl && !url.includes(cfg.expectUrl)) {{
    throw new Error(`page URL ${{JSON.stringify(url.slice(0, 160))}} does not contain expected ${{JSON.stringify(cfg.expectUrl)}}`);
  }}
  return {{ task, page, url }};
}}

async function hashFile(fs, crypto, absPath) {{
  const buf = await fs.readFile(absPath);
  const sha256 = crypto.createHash("sha256").update(buf).digest("hex");
  return {{ buf, size: buf.length, sha256 }};
}}

const {{ task, page, url }} = await resolvePage(CFG);

if (CFG.action === "list_inputs") {{
  const inspected = await page.evaluate(({{ iframeSelector }}) => {{
    let d = document;
    if (iframeSelector) {{
      const frameEl = document.querySelector(iframeSelector);
      if (!frameEl) return {{ error: `iframe selector matched nothing: ${{iframeSelector}}` }};
      try {{
        d = frameEl.contentDocument;
      }} catch (err) {{
        return {{ error: `cannot access iframe (cross-origin?): ${{String(err)}}` }};
      }}
      if (!d) return {{ error: `iframe has no accessible contentDocument (cross-origin?): ${{iframeSelector}}` }};
    }}
    const inputs = Array.from(d.querySelectorAll('input[type="file"]')).map((el, i) => ({{
      i,
      id: el.id || "",
      name: el.name || "",
      accept: el.accept || "",
      multiple: Boolean(el.multiple),
      dataCfu: el.getAttribute("data-cfu") || "",
      visible: Boolean(el.offsetParent || el.getClientRects().length),
      ctx: ((el.closest(".ant-form-item, .el-form-item, [class*=upload], label, td, div") || {{}}).innerText || "")
        .replace(/\\s+/g, " ")
        .trim()
        .slice(0, 60),
    }}));
    return {{ inputs }};
  }}, {{ iframeSelector: CFG.iframe }});

  if (inspected.error) throw new Error(inspected.error);
  console.log(RESULT_PREFIX + JSON.stringify({{
    spaceId: task.spaceId,
    page: page.label,
    url: url.split("?")[0],
    iframe: CFG.iframe || null,
    inputs: inspected.inputs,
  }}));
}} else if (CFG.action === "tag") {{
  const tagged = await page.evaluate(({{ iframeSelector, index, value }}) => {{
    let d = document;
    if (iframeSelector) {{
      const frameEl = document.querySelector(iframeSelector);
      if (!frameEl) return {{ error: `iframe selector matched nothing: ${{iframeSelector}}` }};
      try {{
        d = frameEl.contentDocument;
      }} catch (err) {{
        return {{ error: `cannot access iframe (cross-origin?): ${{String(err)}}` }};
      }}
      if (!d) return {{ error: `iframe has no accessible contentDocument (cross-origin?): ${{iframeSelector}}` }};
    }}
    const list = d.querySelectorAll('input[type="file"]');
    const el = list[index];
    if (!el) return {{ error: `input[type=file] index ${{index}} out of range (found ${{list.length}})` }};
    el.setAttribute("data-cfu", value);
    return {{
      index,
      value,
      selector: `[data-cfu="${{value}}"]`,
      accept: el.accept || "",
      multiple: Boolean(el.multiple),
    }};
  }}, {{ iframeSelector: CFG.iframe, index: CFG.tagIndex, value: CFG.tagValue }});

  if (tagged.error) throw new Error(tagged.error);
  console.log(RESULT_PREFIX + JSON.stringify({{
    spaceId: task.spaceId,
    page: page.label,
    url: url.split("?")[0],
    iframe: CFG.iframe || null,
    tagged,
  }}));
}} else if (CFG.action === "upload") {{
  const fs = await import("node:fs/promises");
  const crypto = await import("node:crypto");
  const absPaths = CFG.files.map((f) => f.path);

  if (CFG.mode === "native") {{
    const meta = [];
    for (const f of CFG.files) {{
      const {{ size, sha256 }} = await hashFile(fs, crypto, f.path);
      meta.push({{ file: f.path, name: f.name, size, sha256 }});
    }}
    await page.setInputFiles(CFG.selector, absPaths);
    const out = {{
      spaceId: task.spaceId,
      page: page.label,
      url: url.split("?")[0],
      mode: "native",
      selector: CFG.selector,
      files: meta,
      injected: true,
    }};
    if (meta.length === 1) {{
      Object.assign(out, meta[0]);
    }}
    console.log(RESULT_PREFIX + JSON.stringify(out));
  }} else if (CFG.mode === "chooser") {{
    const meta = [];
    for (const f of CFG.files) {{
      const {{ size, sha256 }} = await hashFile(fs, crypto, f.path);
      meta.push({{ file: f.path, name: f.name, size, sha256 }});
    }}
    const chooserPromise = page.waitForFileChooser({{ timeout: CFG.timeout }});
    await page.click(CFG.trigger, {{ label: "open file chooser" }});
    const chooser = await chooserPromise;
    const isMultiple = chooser.isMultiple();
    if (absPaths.length > 1 && !isMultiple) {{
      throw new Error("file chooser does not accept multiple files");
    }}
    const chooserResult = await chooser.setFiles(absPaths.length === 1 ? absPaths[0] : absPaths);
    const out = {{
      spaceId: task.spaceId,
      page: page.label,
      url: url.split("?")[0],
      mode: "chooser",
      trigger: CFG.trigger,
      isMultiple,
      dialog: chooserResult?.dialog ?? null,
      files: meta,
      injected: true,
    }};
    if (meta.length === 1) {{
      Object.assign(out, meta[0]);
    }}
    console.log(RESULT_PREFIX + JSON.stringify(out));
  }} else if (CFG.mode === "inject") {{
    const staged = [];
    for (const f of CFG.files) {{
      const {{ buf, size, sha256 }} = await hashFile(fs, crypto, f.path);
      const b64 = buf.toString("base64");
      const chunks = [];
      for (let i = 0; i < b64.length; i += CFG.chunk) {{
        chunks.push(b64.slice(i, i + CFG.chunk));
      }}
      if (chunks.length === 0) chunks.push("");

      await page.evaluate(({{ key, total }}) => {{
        const g = (window.__cfu = window.__cfu || {{ buf: {{}}, files: {{}} }});
        g.buf[key] = new Array(total);
      }}, {{ key: f.key, total: chunks.length }});

      const t0 = Date.now();
      for (let i = 0; i < chunks.length; i++) {{
        const ack = await page.evaluate(({{ key, index, part }}) => {{
          window.__cfu.buf[key][index] = part;
          return index;
        }}, {{ key: f.key, index: i, part: chunks[i] }});
        if (ack !== i) {{
          throw new Error(`chunk ${{i}} not acknowledged: ${{String(ack)}}`);
        }}
      }}
      const pushSeconds = Math.round(((Date.now() - t0) / 1000) * 10) / 10;

      const built = await page.evaluate(async ({{ key, name, mime }}) => {{
        const g = window.__cfu;
        const parts = g?.buf?.[key];
        if (!parts || parts.some((p) => typeof p !== "string")) {{
          return {{ error: "missing chunks" }};
        }}
        const arrays = [];
        let totalLen = 0;
        for (let i = 0; i < parts.length; i++) {{
          const bin = atob(parts[i]);
          const arr = new Uint8Array(bin.length);
          for (let j = 0; j < bin.length; j++) arr[j] = bin.charCodeAt(j);
          arrays.push(arr);
          totalLen += arr.length;
          parts[i] = "";
        }}
        const u8 = new Uint8Array(totalLen);
        let offset = 0;
        for (const arr of arrays) {{
          u8.set(arr, offset);
          offset += arr.length;
        }}
        let pageSha = null;
        if (window.crypto && crypto.subtle) {{
          const digest = await crypto.subtle.digest("SHA-256", u8);
          pageSha = Array.from(new Uint8Array(digest))
            .map((x) => x.toString(16).padStart(2, "0"))
            .join("");
        }}
        g.files[key] = new File([u8], name, {{ type: mime, lastModified: Date.now() }});
        delete g.buf[key];
        return {{ size: u8.length, sha256: pageSha }};
      }}, {{ key: f.key, name: f.name, mime: f.type }});

      if (built.error) throw new Error(built.error);
      if (built.size !== size) {{
        throw new Error(`size mismatch for ${{f.name}}: page ${{built.size}} != local ${{size}}`);
      }}
      if (built.sha256 !== null && built.sha256 !== sha256) {{
        throw new Error(`sha256 mismatch for ${{f.name}}: page ${{built.sha256}} != local ${{sha256}}`);
      }}

      staged.push({{
        file: f.path,
        name: f.name,
        type: f.type,
        key: f.key,
        size,
        sha256,
        page_sha256_verified: built.sha256 !== null,
        chunks: chunks.length,
        push_seconds: pushSeconds,
      }});
    }}

    let injected = false;
    let accept = "";
    if (!CFG.stageOnly && CFG.selector) {{
      const keys = staged.map((s) => s.key);
      // 异步派发 input/change：上传组件常在 change 里同步做摘要或校验，同步派发会把 eval 拖到超时
      const inj = await page.evaluate(({{ iframeSelector, selector, keys }}) => {{
        let d = document;
        let w = window;
        if (iframeSelector) {{
          const frameEl = document.querySelector(iframeSelector);
          if (!frameEl) return {{ error: `iframe selector matched nothing: ${{iframeSelector}}` }};
          try {{
            d = frameEl.contentDocument;
            w = frameEl.contentWindow;
          }} catch (err) {{
            return {{ error: `cannot access iframe (cross-origin?): ${{String(err)}}` }};
          }}
          if (!d || !w) return {{ error: `iframe has no accessible document/window (cross-origin?): ${{iframeSelector}}` }};
        }}
        const el = d.querySelector(selector);
        if (!el) return {{ error: `selector matched nothing: ${{selector}}` }};
        if (el.tagName !== "INPUT" || el.type !== "file") {{
          return {{ error: "not input[type=file]", tag: el.tagName, type: el.type || "" }};
        }}
        const dt = new w.DataTransfer();
        for (const key of keys) {{
          const src = window.__cfu.files[key];
          if (!src) return {{ error: `staged file missing: ${{key}}` }};
          const file = new w.File([src], src.name, {{ type: src.type, lastModified: Date.now() }});
          dt.items.add(file);
        }}
        el.files = dt.files;
        setTimeout(() => {{
          el.dispatchEvent(new w.Event("input", {{ bubbles: true }}));
          el.dispatchEvent(new w.Event("change", {{ bubbles: true }}));
        }}, 0);
        return {{ injected: true, accept: el.accept || "" }};
      }}, {{ iframeSelector: CFG.iframe, selector: CFG.selector, keys }});

      if (inj.error) throw new Error(`inject failed: ${{JSON.stringify(inj)}}`);
      injected = true;
      accept = inj.accept || "";
    }}

    const out = {{
      spaceId: task.spaceId,
      page: page.label,
      url: url.split("?")[0],
      mode: "inject",
      selector: CFG.selector || null,
      iframe: CFG.iframe || null,
      accept,
      files: staged,
      injected,
    }};
    if (staged.length === 1) {{
      Object.assign(out, staged[0]);
    }}
    console.log(RESULT_PREFIX + JSON.stringify(out));
  }}
}}
"""


def parse_output(stdout: str, stderr: str) -> tuple[dict | None, list[str]]:
    """从 stdout + stderr 提取标记结果 JSON，并分离 [ego-browser:notice] 提示行。

    ego-browser nodejs 当前会将 console.log 与 notice 一并输出到 stderr；
    合并两边按行扫描可兼容未来改动。
    """
    notices: list[str] = []
    result: dict | None = None
    combined = "\n".join(part for part in (stdout, stderr) if part)
    for line in combined.splitlines():
        stripped = line.strip()
        if stripped.startswith(NOTICE_PREFIX):
            notices.append(stripped)
        elif stripped.startswith(RESULT_PREFIX):
            payload = stripped[len(RESULT_PREFIX):]
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                result = parsed
    return result, notices


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="极端自定义文件上传控件兜底脚本（依托 ego-browser；日常上传请直接使用原生 setInputFiles / waitForFileChooser）"
    )
    ap.add_argument("--space", required=True, help="ego-browser TaskSpace 数字 ID 或精确名称（如 7）")
    ap.add_argument("--page", help="TaskSpace 内的托管 Page 标签（如 p1）；仅 1 个托管页时可省略")
    ap.add_argument("--take-over", action="store_true", help="空间处于 agentDelegatedToUser 时接管（须等用户确认操作完成）")
    ap.add_argument("--claim", action="store_true", help="空间处于 user 状态时认领（如恢复上次保留页面的空间）")
    ap.add_argument("--ego-server-name", help="透传给 ego-browser 的 --ego-server-name=<name>")

    ap.add_argument("--list-inputs", action="store_true", help="列出页面（或 --iframe 内）所有 input[type=file]")
    ap.add_argument("--tag", metavar="INDEX=VALUE", help="给第 INDEX 个 input[type=file] 打 data-cfu=VALUE 标记")

    ap.add_argument("--file", action="append", help="本地文件路径（多选上传可重复传入）")
    ap.add_argument("--mode", choices=("native", "chooser", "inject"),
                    help="上传方式：native=setInputFiles / chooser=waitForFileChooser / inject=分块注入+SHA-256")
    ap.add_argument("--selector", help="目标 input[type=file] 选择器（native 支持 ego-browser 选择器/ref；inject 用 CSS）")
    ap.add_argument("--trigger", help="chooser 模式下触发文件选择框的点击目标（ego-browser 选择器或 ref）")
    ap.add_argument("--iframe", help="同源 iframe 的 CSS 选择器（用于 --list-inputs / --tag / inject 模式）")
    ap.add_argument("--expect-url", help="当前页面 URL 必须包含这段文本，否则中止上传")
    ap.add_argument("--stage-only", action="store_true", help="inject 模式下只写入并校验，暂存在 window.__cfu.files[key]")
    ap.add_argument("--name", help="inject 模式下页面看到的文件名（默认取本地文件名）")
    ap.add_argument("--type", help="inject 模式下的 MIME 类型（默认按扩展名推断）")
    ap.add_argument("--key", help="inject 模式下 window.__cfu 的暂存键名")
    ap.add_argument("--chunk", type=int, default=DEFAULT_CHUNK,
                    help=f"inject 模式每次 evaluate 写入的 base64 字符数（默认 {DEFAULT_CHUNK}）")
    ap.add_argument("--timeout", type=int, default=10_000,
                    help="chooser 模式等待文件选择框超时毫秒数（默认 10000）")
    ap.add_argument("--print-script", action="store_true", help="仅打印生成的 Node.js 脚本不执行（便于检查）")
    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    cfg = build_config(args)
    script = build_node_script(cfg)

    if args.print_script:
        print(script)
        return 0

    ego_bin = find_ego_browser()
    cmd = [ego_bin]
    if args.ego_server_name:
        cmd.append(f"--ego-server-name={args.ego_server_name}")
    cmd.append("nodejs")

    # 给大文件分块/读取留足进程总超时（至少 300s，或 chooser 超时 + 120s）
    proc_timeout = max(300, int(args.timeout / 1000) + 120)
    proc = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=proc_timeout)
    result, notices = parse_output(proc.stdout, proc.stderr)
    for notice in notices:
        print(notice, file=sys.stderr)

    if proc.returncode != 0 or result is None:
        raw_err = "\n".join(
            line for line in (proc.stderr + "\n" + proc.stdout).splitlines()
            if line.strip() and not line.strip().startswith(NOTICE_PREFIX)
        ).strip()
        raise RuntimeError(f"ego-browser nodejs failed (exit {proc.returncode}): {raw_err[-800:] or 'no output'}")

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)
