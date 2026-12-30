// 切换会话重放（applyInit）的 headless 基准。
// 用一个最小 DOM shim 跑 out/webview.js，模拟 webview 收到 init 消息后的重放，
// 统计同步耗时、DOM 写入、强制 layout 读取（scrollHeight）与 Markdown 渲染次数。
//
// 用法: node scripts/perf-replay-bench.mjs [conversationId] [--json]
//   不传 conversationId 时默认选 .agents/logs/promptbook 下 events.jsonl 最大的会话。
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";

const stats = {
  elementsCreated: 0,
  appended: 0,
  textContentWrites: 0,
  innerHTMLWrites: 0,
  mdRenders: 0,
  scrollHeightReads: 0,
  rafCallbacks: 0,
  byTag: {},
};

let layoutDirty = false;

class FakeClassList {
  constructor() {
    this.set = new Set();
  }
  add(...names) {
    for (const name of names) this.set.add(name);
  }
  remove(...names) {
    for (const name of names) this.set.delete(name);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) {
        this.set.delete(name);
        return false;
      }
      this.set.add(name);
      return true;
    }
    if (force) this.set.add(name);
    else this.set.delete(name);
    return Boolean(force);
  }
  contains(name) {
    return this.set.has(name);
  }
}

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.classList = new FakeClassList();
    this.listeners = new Map();
    this.attributes = new Map();
    this.style = {};
    this._text = "";
    this._html = "";
    this.scrollTop = 0;
    this.clientHeight = 600;
    this.value = "";
    this.disabled = false;
    this.title = "";
    this.type = "";
    this.src = "";
    this.alt = "";
    this.placeholder = "";
    this.selectionStart = 0;
    this.selectionEnd = 0;
    stats.elementsCreated += 1;
    stats.byTag[this.tagName] = (stats.byTag[this.tagName] ?? 0) + 1;
  }
  get className() {
    return [...this.classList.set].join(" ");
  }
  set className(value) {
    this.classList.set = new Set(
      String(value)
        .split(/\s+/)
        .filter(Boolean),
    );
    layoutDirty = true;
  }
  get textContent() {
    return this._text;
  }
  set textContent(value) {
    this._text = String(value);
    stats.textContentWrites += 1;
    layoutDirty = true;
  }
  get innerHTML() {
    return this._html;
  }
  set innerHTML(value) {
    this._html = String(value);
    stats.innerHTMLWrites += 1;
    if (this._html === "") this.children = [];
    if (this.className.split(" ").includes("md")) stats.mdRenders += 1;
    layoutDirty = true;
  }
  get scrollHeight() {
    stats.scrollHeightReads += 1;
    layoutDirty = false;
    // 粗略模拟：子节点越多，布局越贵。
    return 400 + this.children.length * 40;
  }
  set scrollHeight(_value) {
    // no-op
  }
  append(...nodes) {
    for (const node of nodes) {
      if (!node) continue;
      node.parentNode = this;
      this.children.push(node);
      stats.appended += 1;
    }
    layoutDirty = true;
  }
  appendChild(node) {
    this.append(node);
    return node;
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  remove() {
    if (this.parentNode) {
      const index = this.parentNode.children.indexOf(this);
      if (index >= 0) this.parentNode.children.splice(index, 1);
    }
  }
  querySelector(selector) {
    for (const child of this.children) {
      if (matches(child, selector)) return child;
      const nested = child.querySelector(selector);
      if (nested) return nested;
    }
    return null;
  }
  querySelectorAll(selector) {
    const out = [];
    for (const child of this.children) {
      if (matches(child, selector)) out.push(child);
      out.push(...child.querySelectorAll(selector));
    }
    return out;
  }
  closest() {
    return null;
  }
  scrollIntoView() {}
  focus() {}
  select() {}
}

function matches(element, selector) {
  const parts = selector.trim().split(".");
  const tag = parts[0];
  const classes = parts.slice(1).filter(Boolean);
  if (tag && element.tagName !== tag.toUpperCase()) return false;
  for (const cls of classes) if (!element.classList.contains(cls)) return false;
  return true;
}

function createDocument() {
  const byId = new Map();
  return {
    body: new FakeElement("body"),
    getElementById(id) {
      if (!byId.has(id)) byId.set(id, new FakeElement("div"));
      return byId.get(id);
    },
    createElement(tag) {
      return new FakeElement(tag);
    },
    querySelector() {
      return null;
    },
  };
}

function resolveSessionId() {
  const args = process.argv.slice(2).filter((item) => item && !item.startsWith("--"));
  if (args.length > 0) return args[0];
  const root = ".agents/logs/promptbook";
  const listing = execFileSync(
    ".venv/bin/python",
    [
      "-c",
      `import os\nroot=${JSON.stringify(root)}\nbest=('',0)\nfor n in os.listdir(root):\n    p=os.path.join(root,n,'events.jsonl')\n    if os.path.isfile(p) and os.path.getsize(p)>best[1]: best=(n,os.path.getsize(p))\nprint(best[0])`,
    ],
    { encoding: "utf8" },
  ).trim();
  return listing;
}

function loadView(sessionId) {
  const script = [
    "import json",
    "from promptbook_copilot.session import storage",
    `cid = ${JSON.stringify(sessionId)}`,
    `view = storage.load_session_view(f'.agents/logs/promptbook/{cid}', cid)`,
    "print(json.dumps({'view': view}, ensure_ascii=False))",
  ].join("\n");
  const raw = execFileSync(".venv/bin/python", ["-c", script], {
    encoding: "utf8",
    maxBuffer: 128 * 1024 * 1024,
  });
  return JSON.parse(raw).view;
}

const sessionId = resolveSessionId();
const view = loadView(sessionId);

// ---- 最小全局环境 ----
const document = createDocument();
const windowListeners = new Map();
const window = {
  addEventListener(type, fn) {
    if (!windowListeners.has(type)) windowListeners.set(type, []);
    windowListeners.get(type).push(fn);
  },
  setTimeout: (...args) => setTimeout(...args),
  clearTimeout: (...args) => clearTimeout(...args),
  // main.ts 的终端条用了 window.setInterval 做 1s 计时；基准里不真的定时（避免挂住进程）。
  setInterval: () => 0,
  clearInterval: () => undefined,
};
const rafQueue = [];
globalThis.document = document;
globalThis.window = window;
globalThis.requestAnimationFrame = (cb) => {
  rafQueue.push(cb);
  return rafQueue.length;
};
globalThis.acquireVsCodeApi = () => ({
  postMessage() {},
  getState() {},
  setState() {},
});
if (!globalThis.navigator?.clipboard) {
  Object.defineProperty(globalThis, "navigator", {
    value: { clipboard: { writeText: async () => {} } },
    configurable: true,
  });
}

const code = readFileSync("out/webview.js", "utf8");
new Function(code)();

const message = {
  type: "init",
  conversationId: sessionId,
  title: view.title ?? "",
  running: false,
  turns: view.turns ?? [],
  sessions: [],
  agent: "default",
  model: "deepseek-chat",
  workspace: ".",
  hasApiKey: true,
  reasoningEffort: "none",
  contextWindowTokens: 128000,
};

const handlers = windowListeners.get("message") ?? [];
const start = performance.now();
for (const handler of handlers) handler({ data: message });
const syncMs = performance.now() - start;

const rafStart = performance.now();
let frames = 0;
while (rafQueue.length > 0) {
  const batch = rafQueue.splice(0);
  frames += 1;
  for (const cb of batch) {
    stats.rafCallbacks += 1;
    cb(performance.now());
  }
}
const rafMs = performance.now() - rafStart;

const result = {
  sessionId,
  turns: (view.turns ?? []).length,
  events: (view.turns ?? []).reduce((n, t) => n + t.events.length, 0),
  syncMs: Math.round(syncMs * 10) / 10,
  rafMs: Math.round(rafMs * 10) / 10,
  frames,
  ...stats,
};

if (process.argv.includes("--json")) console.log(JSON.stringify(result));
else console.log(JSON.stringify(result, null, 2));
