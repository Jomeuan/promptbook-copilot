"""会话编排：把约定、装配、运行器、会话管理与 RPC 接起来。"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from typing import Any

from ..config import Config
from ..conventions import CRITIC, ConventionError
from ..conventions.hooks import HookSpec
from ..conventions.mcp import load_mcp_config
from ..host import HostBridge
from ..mcp import McpManager, mcp_tool_specs
from ..prompts import ContextLedger
from ..rpc import RpcError, RpcPeer
from ..store import EventLog, JourneyStore
from ..tasks import Notifier, default_log_dir
from ..tools import ToolSpec, build_registry, policy_for
from ..tools.search import SearchIndex
from ..workspace import Workspace
from . import assembly, context, runner, storage
from .assembly import TurnRouter
from .management import SessionFiles
from .models import ConversationState, PreparedRun
from .runner import RunDeps

log = logging.getLogger("promptbook_copilot.session.manager")


class SessionManager:
    def __init__(self, peer: RpcPeer, config: Config) -> None:
        self._peer = peer
        self._config = config
        self._runs: dict[str, threading.Event] = {}
        self._conversation_by_run: dict[str, str] = {}
        self._states: dict[str, ConversationState] = {}
        self._local = threading.local()
        self._lock = threading.Lock()
        self._workspace = Workspace(config.workspace)
        self._search_index = SearchIndex(self._workspace)
        self._files = SessionFiles(config.sessions_dir)
        self._host = HostBridge(peer)
        self._policy = policy_for(config.tool_scope)
        # 后台任务归属 Conversation：steering 换 Run 时任务不能丢（§13）。
        self._notifier = Notifier(
            max_pending=config.max_background_tasks,
            max_wallclock_s=config.background_wallclock_s,
        )
        self._run_by_conversation: dict[str, str] = {}
        self._registry = build_registry(
            self._workspace,
            self._host,
            self._policy,
            notifier_getter=lambda: self._notifier,
            conversation_getter=self._current_conversation_id,
            log_dir_getter=lambda: default_log_dir(
                self._current_conversation_id(), self._config.sessions_dir
            ),
            journey_getter=self._current_journey,
            search_index=self._search_index,
        )
        self._mcp = McpManager()
        self._mcp_warnings: list[str] = []
        self._conversation_id = ""
        self._agent_name = ""
        self._router = TurnRouter(config)
        self._deps = RunDeps(
            config=config,
            workspace=self._workspace,
            registry=self._registry,
            notifier=self._notifier,
            lock=self._lock,
            emit=self._emit,
            render_auxiliary_agent=self._render_auxiliary_agent,
            cancel_tasks_async=self._cancel_tasks_async,
            search_index=self._search_index,
        )

    # ---------------------------------------------------------------- 每会话状态

    @property
    def _resume_note(self) -> str:
        with self._lock:
            state = self._states.get(self._conversation_id)
        return state.resume_note if state is not None else ""

    def _current_state(self) -> ConversationState | None:
        state = getattr(self._local, "state", None)
        if isinstance(state, ConversationState):
            return state
        with self._lock:
            return self._states.get(self._conversation_id)

    def _current_conversation_id(self) -> str:
        state = self._current_state()
        return state.conversation_id if state is not None else self._conversation_id

    def _current_journey(self) -> JourneyStore | None:
        state = self._current_state()
        return state.journey if state is not None else None

    def _state_for_read(self, raw_conversation_id: Any = None) -> ConversationState | None:
        conversation_id = str(raw_conversation_id or self._conversation_id or "")
        with self._lock:
            return self._states.get(conversation_id) or self._states.get(self._conversation_id)

    # ---------------------------------------------------------------- 查询

    @property
    def policy_name(self) -> str:
        return self._policy.name

    def tool_names(self, agent_name: str | None = None) -> list[str]:
        """`hello` 用：列注册表里的全部工具；装配后的有效工具见 prompt.inspect。"""
        return [spec.name for spec in self._registry.all()]

    def _refresh_search_index(self) -> None:
        """pre-turn：按需增量刷新内容搜索索引（失败不影响对话）。"""
        try:
            self._search_index.refresh()
        except Exception:  # noqa: BLE001 - 索引只是辅助，不能打挂 chat.start
            log.warning("search_files 索引刷新失败", exc_info=True)

    def _sync_mcp(self) -> None:
        """按 `.agents/mcp/*.json` 重读配置，同步 MCP 连接并把 `mcp__*` 工具换进注册表。"""
        try:
            config = load_mcp_config(self._workspace.root)
        except ConventionError as exc:
            self._mcp_warnings = [f"MCP 配置无效：{exc}"]
            self._replace_mcp_tools([])
            return
        if not config.servers and not self._mcp.has_connections():
            self._mcp_warnings = list(config.warnings)
            return
        try:
            warnings = self._mcp.sync(config.servers)
            specs = mcp_tool_specs(self._mcp)
        except Exception as exc:  # MCP 故障不能打挂整个会话
            log.warning("MCP 同步失败", exc_info=True)
            self._mcp_warnings = [f"MCP 同步失败：{type(exc).__name__}: {exc}"]
            self._replace_mcp_tools([])
            return
        self._mcp_warnings = [*config.warnings, *warnings]
        self._replace_mcp_tools(specs)

    def _replace_mcp_tools(self, specs: list[ToolSpec]) -> None:
        with self._lock:
            self._registry.replace_prefix("mcp__", specs)

    def validate(self, params: dict[str, Any]) -> dict[str, Any]:
        agent_name = str(params.get("agent") or self._config.agent)
        self._sync_mcp()
        try:
            compiled = assembly.compile_turn(
                self._workspace,
                self._registry,
                self._config,
                params,
                ledger=ContextLedger(),
            )
        except ConventionError as exc:
            return {
                "ok": False,
                "agent": agent_name,
                "workspace": self._workspace.root,
                "errors": [item.to_dict() for item in storage.flatten_error(exc)],
            }
        bundle, agent, plan = compiled.bundle, compiled.agent, compiled.plan
        return {
            "ok": True,
            "agent": agent.name,
            "workspace": self._workspace.root,
            "agents": sorted(bundle.agents),
            "layers": [layer.to_dict() for layer in plan.layers],
            "tools": plan.tool_names,
            "skills": plan.skill_names,
            "instructions": plan.instruction_sources,
            "injections": [item.to_dict() for item in plan.injections],
            "workingSet": compiled.working_set,
            "variables": {
                "names": list(plan.variable_names),
                "source": plan.variable_source,
            },
            "tokenEstimate": plan.token_estimate,
            "mcpServers": sorted(bundle.mcp),
            "warnings": [*bundle.warnings, *plan.warnings, *self._mcp_warnings],
            "variableSnapshot": compiled.snapshot.values,
        }

    def inspect(self, params: dict[str, Any]) -> dict[str, Any]:
        """`prompt.inspect`：与真实请求走同一条装配路径。"""
        self._sync_mcp()
        user_text = str(params.get("prompt") or "")
        state = self._state_for_read(params.get("conversationId"))
        ledger = state.ledger.copy() if state is not None else ContextLedger()
        sticky = state.sticky if state is not None else {}
        journey_text = self._journey_text(state)
        route_decision = self._route(params)
        only_skills = set(route_decision.selected) if route_decision is not None else None
        try:
            compiled = assembly.compile_turn(
                self._workspace,
                self._registry,
                self._config,
                params,
                ledger=ledger,
                only_skills=only_skills,
            )
        except ConventionError as exc:
            return {
                "ok": False,
                "errors": [item.to_dict() for item in storage.flatten_error(exc)],
                "hint": "先按 `.agents/` 约定修复，再运行 `agent.validate`。",
            }
        bundle, agent, plan = compiled.bundle, compiled.agent, compiled.plan

        context_text, images = context.build_context_sections(self._workspace, params)
        messages: list[dict[str, Any]] = [{"role": "system", "content": plan.system}]
        if context_text:
            messages.append({"role": "user", "content": context_text})
        if journey_text:
            messages.append({"role": "user", "content": journey_text})
        if images:
            blocks: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
            for image in images:
                blocks.append(
                    {"type": "image_url", "image_url": {"url": image["dataUrl"]}}
                )
            messages.append({"role": "user", "content": blocks})
        else:
            messages.append({"role": "user", "content": user_text})
        for item in plan.initial_instructions:
            messages.append({"role": "user", "content": item.render()})

        return {
            "ok": True,
            "toolScope": self._policy.name,
            "model": agent.model or self._config.model,
            "baseUrl": self._config.base_url,
            "systemPrompt": plan.system,
            "messages": messages,
            "tools": plan.tools,
            "tokenEstimate": plan.token_estimate,
            "layers": [layer.to_dict() for layer in plan.layers],
            "layerKeys": [layer.key for layer in plan.layers],
            "injections": [item.to_dict() for item in plan.injections],
            "toolNames": plan.tool_names,
            "skills": plan.skill_names,
            "instructions": plan.instruction_sources,
            "workingSet": compiled.working_set,
            "variables": {
                "names": list(plan.variable_names),
                "source": plan.variable_source,
            },
            "variableSnapshot": compiled.snapshot.values,
            "sticky": [item.render() for item in sticky.values()],
            "router": route_decision.to_event() if route_decision is not None else {"mode": "off"},
            "workspaceContextIncluded": bool(context_text),
            "imageAttachments": len(images),
            "warnings": [*bundle.warnings, *plan.warnings, *self._mcp_warnings],
            "mcpServers": sorted(bundle.mcp),
            "note": "`messages` 是本次 run 的首个请求；粘性 instruction 以 [instruction:*] 标记。",
        }

    def session_paths(self, params: dict[str, Any]) -> dict[str, Any]:
        """当前（或指定）会话的日志文件路径。"""
        return self._files.paths(params.get("conversationId") or self._conversation_id)

    def transcript(self, params: dict[str, Any]) -> dict[str, Any]:
        """把 `requests.jsonl` 渲染成可读的 markdown：每次模型调用的完整 system / messages / tools。"""
        return self._files.render_transcript(params, self._conversation_id)

    # ---------------------------------------------------------------- 会话管理

    def list_sessions(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            running = set(self._conversation_by_run.values())
        return self._files.list(running=running, active_id=self._conversation_id)

    def rename_session(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._files.rename(params.get("conversationId"), params.get("title"))

    def delete_session(self, params: dict[str, Any]) -> dict[str, Any]:
        conversation_id = storage.safe_conversation_id(params.get("conversationId"))
        if not conversation_id:
            return {"ok": False, "reason": "缺少或非法的 conversationId"}
        run_ids = [
            run_id
            for run_id, conv in self._conversation_by_run.items()
            if conv == conversation_id
        ]
        for run_id in run_ids:
            with self._lock:
                cancel = self._runs.get(run_id)
            if cancel is not None:
                cancel.set()
        if run_ids:
            # 等循环收尾（取消是协作式的）；超过 2 秒才拒绝，避免 UI 刚点取消又点删除时失败。
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with self._lock:
                    still = [
                        run_id
                        for run_id, conv in self._conversation_by_run.items()
                        if conv == conversation_id
                    ]
                if not still:
                    break
                time.sleep(0.05)
            with self._lock:
                still = [
                    run_id
                    for run_id, conv in self._conversation_by_run.items()
                    if conv == conversation_id
                ]
            if still:
                return {"ok": False, "reason": "该会话仍在运行，请先终止本轮"}
        result = self._files.remove(conversation_id)
        if not result.get("ok"):
            return result
        with self._lock:
            self._states.pop(conversation_id, None)
        if self._conversation_id == conversation_id:
            self._conversation_id = ""
        return {"ok": True, "conversationId": conversation_id}

    def load_session(self, params: dict[str, Any]) -> dict[str, Any]:
        """把会话日志还原成 Webview 可重放的 turns + history。"""
        return self._files.load(params.get("conversationId") or self._conversation_id)

    def load_session_reasoning(self, params: dict[str, Any]) -> dict[str, Any]:
        """按 load_session 返回的 locator 取回 reasoning 正文（展开思考卡片时懒加载）。"""
        return self._files.load_reasoning(
            params.get("conversationId") or self._conversation_id, params.get("locator")
        )

    # ---------------------------------------------------------------- 运行

    def start(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self._config.has_key:
            raise RpcError(
                -32001,
                "未配置 API Key。请运行命令「Promptbook Copilot: 设置 API Key」，"
                "或设置环境变量 PROMPTBOOK_COPILOT_API_KEY。",
            )

        self._sync_mcp()

        run_id = str(params.get("runId") or "")
        prompt = str(params.get("prompt") or "").strip()
        if not run_id:
            raise RpcError(-32602, "缺少 runId")
        if not prompt:
            raise RpcError(-32602, "prompt 为空")

        conversation_id = str(params.get("conversationId") or self._conversation_id or uuid.uuid4())
        if not storage.safe_conversation_id(conversation_id):
            raise RpcError(-32602, f"非法的 conversationId：{conversation_id}")
        history = storage.coerce_history(params.get("history"))
        session_dir = (
            os.path.join(self._config.sessions_dir, conversation_id)
            if self._config.sessions_dir and storage.safe_conversation_id(conversation_id)
            else ""
        )
        with self._lock:
            state = self._states.get(conversation_id)
            if state is None:
                fresh = not history and not (session_dir and os.path.isdir(session_dir))
                state = ConversationState(
                    conversation_id=conversation_id,
                    journey=self._make_journey(conversation_id, fresh=fresh),
                    event_log=self._make_event_log(conversation_id),
                )
                self._states[conversation_id] = state
            elif params.get("historyLength") == 0 and not state.resume_note:
                # 同一 conversationId 明确从空历史重开：重置粘性状态。
                state.ledger.clear()
                state.sticky.clear()
                state.history = []
                state.journey = self._make_journey(conversation_id, fresh=True)
                state.event_log = self._make_event_log(conversation_id)
            if (
                state.event_log is None
                and self._config.sessions_dir
                and storage.safe_conversation_id(conversation_id)
            ):
                state.event_log = self._make_event_log(conversation_id)
            if state.journey is None:
                state.journey = self._make_journey(conversation_id, fresh=False)
        self._conversation_id = conversation_id
        self._agent_name = str(params.get("agent") or self._config.agent)
        self._host.set_conversation(conversation_id)

        # pre-turn：按需增量补 index（在装配 / 发给模型之前）。
        self._refresh_search_index()

        # Router 只在 Turn 开始调用一次；失败 / off 时 only_skills=None（全量索引）。
        try:
            route_bundle, route_agent = assembly.load_agent(self._workspace, self._agent_name)
        except ConventionError:
            route_bundle = route_agent = None  # type: ignore[assignment]
        route_decision = self._route(params, bundle=route_bundle, agent=route_agent)
        only_skills = set(route_decision.selected) if route_decision is not None else None

        journey_text = self._journey_text(state)
        turn_id = uuid.uuid4().hex[:8]
        try:
            compiled = assembly.compile_turn(
                self._workspace,
                self._registry,
                self._config,
                params,
                ledger=state.ledger,
                only_skills=only_skills,
            )
        except ConventionError as exc:
            raise RpcError(
                -32002, "\n".join(str(item) for item in storage.flatten_error(exc))
            ) from exc
        bundle, agent, plan = compiled.bundle, compiled.agent, compiled.plan
        snapshot = compiled.snapshot
        variable_names = compiled.variable_names
        working_set = compiled.working_set

        # 内核自己维护的历史是干净的（纯模型输出）；扩展传来的只是回退源。
        # 内核重启 / 首次加载磁盘会话时用扩展传回的历史补水，后续轮次继续累积。
        if not state.history and history:
            state.history = list(history)
        # 行程树开启时，历史 Turn 由 user 消息里的 [journey:turns] 摘要代表，不再重复喂原文。
        prior = state.history
        if journey_text:
            prior = []
        messages = list(prior)
        messages.extend({"role": "user", "content": item.render()} for item in state.sticky.values())
        if state.resume_note:
            messages.append({"role": "user", "content": state.resume_note})
            state.resume_note = ""
        context_text, images = context.build_context_sections(self._workspace, params)
        if context_text:
            messages.append({"role": "user", "content": context_text})
        if journey_text:
            messages.append({"role": "user", "content": journey_text})
        if images:
            blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for image in images:
                blocks.append({"type": "image_url", "image_url": {"url": image["dataUrl"]}})
            messages.append({"role": "user", "content": blocks})
        else:
            messages.append({"role": "user", "content": prompt})

        # 新的 instruction 进入粘性历史；同一 key 用新版本覆盖旧版本。
        # 注意：本轮的 initial instructions 通过 AgentLoop 追加，不能再放进 messages，否则会重复。
        for item in plan.initial_instructions:
            state.sticky[item.key] = item

        critic_spec = bundle.hooks.get(CRITIC)
        critic_enabled = any(CRITIC in names for names in agent.hooks.values())
        if critic_enabled and critic_spec is None:
            critic_spec = HookSpec(
                name=CRITIC,
                events=("post-run",),
                matcher={},
                builtin="critic",
                options={},
                path="builtin:critic",
            )
            bundle.hooks[CRITIC] = critic_spec
        event_log = state.event_log
        prepared = PreparedRun(
            run_id=run_id,
            turn_id=turn_id,
            prompt=prompt,
            cancel=threading.Event(),
            conversation_id=conversation_id,
            bundle=bundle,
            agent=agent,
            plan=plan,
            working_set=working_set,
            messages=messages,
            variable_snapshot=snapshot,
            variable_names=variable_names,
            model_name=agent.model or self._config.model,
            event_log=event_log,
            critic_spec=critic_spec,
            critic_enabled=critic_enabled,
            state=state,
            extra_warnings=list(self._mcp_warnings),
        )

        if event_log is not None:
            existing_meta = storage.read_json(os.path.join(event_log.directory, "meta.json"))
            title = " ".join(str(params.get("title") or "").split())[:120]
            if not title:
                title = str(existing_meta.get("title") or "").strip() or storage.derive_title(prompt)
            try:
                turn_count = int(existing_meta.get("turnCount") or 0) + 1
            except (TypeError, ValueError):
                turn_count = 1
            event_log.update_meta(
                {
                    "conversationId": conversation_id,
                    "title": title,
                    "agent": agent.name,
                    "model": prepared.model_name,
                    "variableHash": snapshot.hash(),
                    "historyHash": hashlib.sha256(
                        str([item.get("content") for item in prior]).encode("utf-8")
                    ).hexdigest()[:16],
                    "createdAt": existing_meta.get("createdAt") or storage.now(),
                    "lastActivityAt": storage.now(),
                    "turnCount": turn_count,
                    "preview": " ".join(prompt.split())[:120],
                }
            )
            event_log.event(
                "turn.start",
                runId=run_id,
                turnId=turn_id,
                agent=agent.name,
                userMessageHash=hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
                variableHash=snapshot.hash(),
                variableNames=list(variable_names),
            )
            self._route_event(run_id, event_log, route_decision)
            event_log.request(
                {
                    "runId": run_id,
                    "phase": "plan",
                    "step": 0,
                    "model": prepared.model_name,
                    "system": plan.system,
                    "messages": messages,
                    "tools": plan.tools,
                    "layers": [layer.to_dict() for layer in plan.layers],
                    "injections": [item.to_dict() for item in plan.injections],
                    "tokenEstimate": plan.token_estimate,
                }
            )
            event_log.event(
                "prompt.assembled",
                runId=run_id,
                layers=[layer.to_dict() for layer in plan.layers],
                injections=[item.to_dict() for item in plan.injections],
                tools=plan.tool_names,
                tokenEstimate=plan.token_estimate,
            )

        with self._lock:
            self._runs[run_id] = prepared.cancel
            self._conversation_by_run[run_id] = conversation_id
            # 事件需要定向到「该会话当前 Run」：后台任务完成时可能已经没有正在跑的 Run。
            self._run_by_conversation[conversation_id] = run_id

        thread = threading.Thread(
            target=self._run_blocking,
            args=(prepared,),
            name=f"agent-{run_id[:8]}",
            daemon=True,
        )
        thread.start()

        return {
            "accepted": True,
            "runId": run_id,
            "conversationId": conversation_id,
            "agent": agent.name,
            "model": prepared.model_name,
            "toolScope": self._policy.name,
            "tools": plan.tool_names,
            "layers": [layer.key for layer in plan.layers],
            "router": route_decision.to_event() if route_decision is not None else {"mode": "off"},
            "warnings": [*bundle.warnings, *plan.warnings, *self._mcp_warnings],
        }

    def cancel(self, params: dict[str, Any]) -> dict[str, Any]:
        run_id = str(params.get("runId") or "")
        with self._lock:
            cancel = self._runs.get(run_id)
            conversation_id = self._conversation_by_run.get(run_id, "") or self._conversation_id
        if cancel is None:
            return {"cancelled": False, "reason": "该 runId 未在运行"}
        cancel.set()
        # 默认终止（用户拍板，D26）：取消 = 连同该会话的后台任务一起停，
        # 避免跑到一半的构建在用户以为「已经停了」之后继续改磁盘。
        cancelled = self._notifier.cancel_all(conversation_id)
        task_ids = [item.id for item in cancelled]
        if conversation_id:
            threading.Thread(
                target=self._interrupt_terminal,
                args=(conversation_id, task_ids),
                daemon=True,
            ).start()
        return {"cancelled": True, "tasksCancelled": task_ids}

    def task_event(self, params: dict[str, Any]) -> dict[str, Any]:
        """宿主后台任务完成回调（`task.event`）。

        读线程直接进来，只做记账；真正唤醒等待中的 AgentLoop 靠通知器的轮询。
        日志里也记一条 `task_done`，恢复会话时能看到哪些任务在何处结束。
        """
        task_id = str(params.get("taskId") or "")
        if not task_id:
            return {"ok": False, "reason": "缺少 taskId"}
        raw_code = params.get("exitCode")
        exit_code = int(raw_code) if isinstance(raw_code, (int, float)) else None
        record = self._notifier.finish(
            task_id,
            exit_code=exit_code,
            tail=str(params.get("tail") or ""),
            note=str(params.get("note") or ""),
        )
        if record is None:
            log.warning("收到未知后台任务回调：%s", task_id)
            return {"ok": False, "reason": f"未知任务 {task_id}"}
        with self._lock:
            run_id = self._run_by_conversation.get(record.conversation_id, "")
            state = self._states.get(record.conversation_id)
        event_log = state.event_log if state is not None else None
        self._emit(run_id, event_log, kind="task_done", **record.to_event())
        return {"ok": True, "state": record.state, "runId": run_id}

    def _cancel_tasks_async(self, conversation_id: str, task_ids: list[str]) -> None:
        """park 超时时请求宿主终止任务（fire-and-forget，不阻塞主循环）。"""
        if not task_ids:
            return
        threading.Thread(
            target=self._interrupt_terminal,
            args=(conversation_id, list(task_ids)),
            daemon=True,
        ).start()

    def _interrupt_terminal(self, conversation_id: str, task_ids: list[str] | None = None) -> None:
        # 先按 taskId 精确中断后台任务，再兜底给终端发一次 Ctrl-C（前台命令）。
        for task_id in list(task_ids or []):
            try:
                self._peer.request(
                    "host.terminal.interrupt",
                    {"conversationId": conversation_id, "taskId": task_id},
                    timeout=10.0,
                )
            except Exception:  # noqa: BLE001 - 单个任务中断失败不影响其他任务
                log.debug("中断后台任务失败：%s", task_id, exc_info=True)
        try:
            self._peer.request(
                "host.terminal.interrupt",
                {"conversationId": conversation_id},
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001 - 中断失败不影响取消语义
            log.debug("中断终端失败", exc_info=True)

    def resume(self, params: dict[str, Any]) -> dict[str, Any]:
        """从会话日志恢复上下文：读取 plan 消息，下一次 `chat.start` 前注入。"""
        root = self._config.sessions_dir
        if not root:
            return {"ok": False, "reason": "未配置 PROMPTBOOK_COPILOT_SESSIONS_DIR（会话日志未开启）"}
        conversation_id = str(params.get("conversationId") or "")
        directory = os.path.join(root, conversation_id) if conversation_id else storage.latest_session(root)
        if not directory or not os.path.isdir(directory):
            return {"ok": False, "reason": "找不到可续跑的会话", "root": root}
        conversation_id = os.path.basename(directory)

        resumed = storage.build_resume_context(directory)
        meta = resumed["meta"]
        last_status = resumed["lastStatus"]
        history = resumed["history"]
        note = resumed["note"]

        self._conversation_id = conversation_id
        with self._lock:
            state = self._states.get(conversation_id)
            if state is None:
                state = ConversationState(conversation_id=conversation_id)
                self._states[conversation_id] = state
        state.event_log = self._make_event_log(conversation_id)
        state.journey = self._make_journey(conversation_id, fresh=False)
        state.ledger.clear()
        state.sticky.clear()
        state.history = history[-40:]
        state.resume_note = note
        return {
            "ok": True,
            "conversationId": conversation_id,
            "directory": directory,
            "agent": (meta or {}).get("agent", ""),
            "status": (last_status or {}).get("status", ""),
            "steps": (last_status or {}).get("steps", 0),
            "toolCalls": (last_status or {}).get("toolCalls", 0),
            "historyLength": len(state.history),
            "journeyTurns": len(state.journey.turns()),
            "resumeNote": note,
            "hint": "上下文已恢复；直接在聊天里输入「继续」即可从断点接着干。",
        }

    # ---------------------------------------------------------------- 内部：装配

    def _make_event_log(self, conversation_id: str) -> EventLog | None:
        if not self._config.sessions_dir:
            return None
        return EventLog(self._config.sessions_dir, conversation_id)

    def _make_journey(self, conversation_id: str, *, fresh: bool = False) -> JourneyStore:
        directory = (
            os.path.join(self._config.sessions_dir, conversation_id)
            if self._config.sessions_dir and conversation_id
            else ""
        )
        store = JourneyStore(directory, turns_limit=self._config.journey_turns)
        if directory and not fresh:
            store.load()
        return store

    def _journey_text(self, state: ConversationState | None = None) -> str:
        """历史 Turn 根节点列表（作为 user 消息注入，只列不加聚合）。"""
        target = state or self._current_state()
        if not self._config.journey or target is None or target.journey is None:
            return ""
        return target.journey.render_turns(limit=self._config.journey_turns)

    def _load(self, agent_name: str) -> tuple[Any, Any]:
        return assembly.load_agent(self._workspace, agent_name)

    def _render_auxiliary_agent(self, bundle: Any, name: str) -> str:
        return assembly.render_auxiliary_agent(self._workspace, bundle, name)

    def _context_sections(self, params: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
        return context.build_context_sections(self._workspace, params)

    def _working_set(self, params: dict[str, Any]) -> list[str]:
        return context.working_set(params)

    # ---------------------------------------------------------------- 内部：路由与事件

    def _route(
        self,
        params: dict[str, Any],
        *,
        bundle: Any = None,
        agent: Any = None,
    ) -> Any:
        return self._router.route(
            self._workspace, params, bundle=bundle, agent=agent
        )

    def _route_event(self, run_id: str, event_log: EventLog | None, decision: Any) -> None:
        if decision is None:
            return
        self._emit(run_id, event_log, kind="router_decision", **decision.to_event())

    def _emit(self, run_id: str, event_log: EventLog | None = None, **payload: Any) -> None:
        self._peer.notify("chat.event", {"runId": run_id, **payload})
        # 流式 delta / reasoning 不进 events.jsonl（整段 reasoning 会随 llm.response 落盘）。
        if event_log is not None and payload.get("kind") not in {"delta", "reasoning"}:
            kind = str(payload.pop("kind", ""))
            event_log.event(kind, runId=run_id, **payload)

    # ---------------------------------------------------------------- 内部：运行

    def _run_blocking(self, prepared: PreparedRun) -> None:
        self._local.state = prepared.state
        self._host.set_conversation(prepared.conversation_id)
        runner.run_blocking(self._deps, prepared, on_finish=self._on_run_finished)

    def _on_run_finished(self, prepared: PreparedRun) -> None:
        with self._lock:
            self._runs.pop(prepared.run_id, None)
            self._conversation_by_run.pop(prepared.run_id, None)
        # 只清理指向本 Run 的映射：steering 之后新 Run 可能已经接管该会话。
        if self._run_by_conversation.get(prepared.conversation_id) == prepared.run_id:
            self._run_by_conversation.pop(prepared.conversation_id, None)

    def _critic_ask(
        self, spec: HookSpec | None, *, main_model: str, agent_model: str = ""
    ) -> tuple[Any, Any]:
        return runner.critic_ask(
            self._config, spec, main_model=main_model, agent_model=agent_model
        )


__all__ = ["SessionManager"]
