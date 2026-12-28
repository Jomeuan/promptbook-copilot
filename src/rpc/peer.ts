import { createInterface } from "node:readline";
import type { ChildProcessWithoutNullStreams } from "node:child_process";

export class RpcError extends Error {
  readonly code: number;
  readonly data: unknown;

  constructor(code: number, message: string, data?: unknown) {
    super(message);
    this.name = "RpcError";
    this.code = code;
    this.data = data;
  }
}

interface Pending {
  resolve(value: unknown): void;
  reject(error: Error): void;
  timer: NodeJS.Timeout;
}

export type RpcHandler = (params: unknown) => unknown | Promise<unknown>;

/**
 * NDJSON 帧的 JSON-RPC 2.0 对等端点。
 *
 * 约定：子进程 stdout 是**协议通道**，stderr 是日志通道。
 * `request()` 供扩展调用内核；`handle()` 让扩展能处理内核反向发来的请求
 * （如 `apply_edit`/`run_in_terminal`，P2 接入）。
 */
export class RpcPeer {
  readonly #proc: ChildProcessWithoutNullStreams;
  readonly #pending = new Map<number, Pending>();
  readonly #handlers = new Map<string, RpcHandler>();
  #nextId = 1;
  #closed = false;

  onNotification?: (method: string, params: unknown) => void;

  constructor(proc: ChildProcessWithoutNullStreams) {
    this.#proc = proc;
    const rl = createInterface({ input: proc.stdout, crlfDelay: Infinity });
    rl.on("line", (line) => this.#onLine(line));
    proc.once("exit", (code, signal) => {
      this.dispose(new Error(`内核进程退出（code=${code ?? "-"} signal=${signal ?? "-"}）`));
    });
  }

  get closed(): boolean {
    return this.#closed;
  }

  handle(method: string, handler: RpcHandler): void {
    this.#handlers.set(method, handler);
  }

  notify(method: string, params?: unknown): void {
    if (this.#closed) return;
    this.#write({ jsonrpc: "2.0", method, params });
  }

  request<T = unknown>(method: string, params?: unknown, timeoutMs = 30_000): Promise<T> {
    if (this.#closed) return Promise.reject(new Error("RPC 通道已关闭"));
    const id = this.#nextId++;
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.#pending.delete(id);
        reject(new RpcError(-32000, `rpc "${method}" 超时（${timeoutMs}ms）`));
      }, timeoutMs);
      this.#pending.set(id, { resolve: resolve as (value: unknown) => void, reject, timer });
      this.#write({ jsonrpc: "2.0", id, method, params });
    });
  }

  dispose(reason: Error = new Error("RPC 通道已关闭")): void {
    if (this.#closed) return;
    this.#closed = true;
    for (const pending of this.#pending.values()) {
      clearTimeout(pending.timer);
      pending.reject(reason);
    }
    this.#pending.clear();
  }

  #write(frame: unknown): void {
    if (this.#closed) return;
    this.#proc.stdin.write(`${JSON.stringify(frame)}\n`);
  }

  #onLine(line: string): void {
    const text = line.trim();
    if (!text) return;

    let frame: Record<string, unknown>;
    try {
      frame = JSON.parse(text) as Record<string, unknown>;
    } catch {
      return; // 非协议帧（理论上不该出现在 stdout）直接忽略
    }

    const id = frame["id"];
    const isResponse = frame["result"] !== undefined || frame["error"] !== undefined;
    if (typeof id === "number" && isResponse) {
      const pending = this.#pending.get(id);
      if (!pending) return;
      this.#pending.delete(id);
      clearTimeout(pending.timer);
      const error = frame["error"] as { code?: number; message?: string; data?: unknown } | undefined;
      if (error) {
        pending.reject(new RpcError(error.code ?? -32603, error.message ?? "rpc error", error.data));
      } else {
        pending.resolve(frame["result"]);
      }
      return;
    }

    const method = frame["method"];
    if (typeof method !== "string") return;

    const handler = this.#handlers.get(method);
    if (!handler) {
      this.onNotification?.(method, frame["params"]);
      return;
    }

    void Promise.resolve()
      .then(() => handler(frame["params"]))
      .then(
        (result) => {
          if (typeof id === "number") this.#write({ jsonrpc: "2.0", id, result });
        },
        (error: unknown) => {
          if (typeof id !== "number") return;
          this.#write({
            jsonrpc: "2.0",
            id,
            error: { code: -32603, message: error instanceof Error ? error.message : String(error) },
          });
        },
      );
  }
}
