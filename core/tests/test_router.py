"""Router 单测：LLM 直选 + fail-open + 缓存。"""

from __future__ import annotations

from promptbook_copilot.conventions.skills import SkillSpec
from promptbook_copilot.prompts.router import SkillRouter


def _skill(name: str) -> SkillSpec:
    return SkillSpec(
        name=name,
        description=f"{name} 的说明。Use when: 测试",
        path=f"/ws/.agents/skills/{name}/SKILL.md",
        directory=f"/ws/.agents/skills/{name}",
        body="正文",
        allowed_tools=(),
        metadata={},
        rel_path=f".agents/skills/{name}/SKILL.md",
    )


async def test_router_selects_from_candidates() -> None:
    async def ask(_system: str, _user: str) -> str:
        return '{"skills": ["plan"], "reason": "与写计划相关"}'

    router = SkillRouter(ask, model="cheap")
    decision = await router.route(
        user_message="帮我写计划",
        working_set=[],
        skills=[_skill("plan"), _skill("other")],
    )

    assert decision.selected == ("plan",)
    assert decision.failed is False
    assert "plan" in decision.candidates


async def test_router_fail_open_on_bad_json() -> None:
    async def ask(_system: str, _user: str) -> str:
        return "抱歉，我觉得应该选 plan"

    router = SkillRouter(ask, model="cheap")
    decision = await router.route(
        user_message="hi",
        working_set=[],
        skills=[_skill("plan"), _skill("other")],
    )

    assert decision.failed is True
    assert set(decision.selected) == {"plan", "other"}


async def test_router_fail_open_on_unknown_ids() -> None:
    async def ask(_system: str, _user: str) -> str:
        return '{"skills": ["nope"], "reason": "乱编"}'

    router = SkillRouter(ask, model="cheap")
    decision = await router.route(
        user_message="hi",
        working_set=[],
        skills=[_skill("plan"), _skill("other")],
    )

    assert decision.failed is True
    assert set(decision.selected) == {"plan", "other"}


async def test_router_skips_call_for_single_candidate() -> None:
    called = 0

    async def ask(_system: str, _user: str) -> str:
        nonlocal called
        called += 1
        return "{}"

    router = SkillRouter(ask, model="cheap")
    decision = await router.route(user_message="hi", working_set=[], skills=[_skill("plan")])

    assert decision.skipped is True
    assert decision.selected == ("plan",)
    assert called == 0


async def test_router_without_model_fails_open() -> None:
    router = SkillRouter(None, model="")
    decision = await router.route(
        user_message="hi", working_set=[], skills=[_skill("plan"), _skill("other")]
    )

    assert decision.failed is True
    assert set(decision.selected) == {"plan", "other"}


async def test_router_caches_identical_requests() -> None:
    calls = 0

    async def ask(_system: str, _user: str) -> str:
        nonlocal calls
        calls += 1
        return '{"skills": ["plan"], "reason": "相关"}'

    router = SkillRouter(ask, model="cheap")
    skills = [_skill("plan"), _skill("other")]
    first = await router.route(user_message="写计划", working_set=[], skills=skills)
    second = await router.route(user_message="写计划", working_set=[], skills=skills)

    assert calls == 1
    assert first == second
