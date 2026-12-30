# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""恢复回合（选项卡回答）的 input 只留问答（spec-interrupt-answers-input.md）。"""

from __future__ import annotations

import json

import pytest
from agentarts_instrumentation.config import Projection
from agentarts_instrumentation.openjiuwen.preset import (
    _error_aggregator,
    _input_aggregator,
    _parent_refs,
    _round_counter,
    _token_aggregator,
    _unwrap_interrupt_answers,
)
from agentarts_instrumentation.projection import project_span

P = Projection(preset="agentarts")

_SAMPLE = (
    "user_inputs={} raw_inputs=None interrupt_answers="
    "{'intr_3445d1b607be4a80bbe862d1c6137a68': {'answers': {"
    "'这个心跳任务是提醒什么的？': '喝水提醒', '多久提醒一次？': '每 1 分钟', "
    "'提醒满几次后自动停止？': '3 次后自动停'}}}"
)
_EXPECTED = (
    "'这个心跳任务是提醒什么的？': '喝水提醒', '多久提醒一次？': '每 1 分钟', "
    "'提醒满几次后自动停止？': '3 次后自动停'"
)


@pytest.fixture(autouse=True)
def _reset_aggregators():
    """Cross-span aggregators are module-level singletons and make_span uses a
    fixed trace_id -- clear per test to prevent leakage."""
    aggregators = (
        _input_aggregator,
        _token_aggregator,
        _error_aggregator,
        _parent_refs,
        _round_counter,
    )
    for agg in aggregators:
        agg.clear()
    yield
    for agg in aggregators:
        agg.clear()


def _user(text: str) -> str:
    return json.dumps(
        [{"role": "user", "parts": [{"type": "text", "content": text}]}],
        ensure_ascii=False,
    )


def test_sample_unwrapped_to_questions_and_answers():
    assert _unwrap_interrupt_answers(_SAMPLE) == _EXPECTED


def test_single_question():
    value = (
        "user_inputs={} raw_inputs=None "
        "interrupt_answers={'intr_1': {'answers': {'问题？': '答案'}}}"
    )
    assert _unwrap_interrupt_answers(value) == "'问题？': '答案'"


def test_two_interrupts_merged():
    value = (
        "user_inputs={} raw_inputs=None interrupt_answers="
        "{'intr_1': {'answers': {'Q1': 'A1'}}, 'intr_2': {'answers': {'Q2': 'A2'}}}"
    )
    assert _unwrap_interrupt_answers(value) == "'Q1': 'A1', 'Q2': 'A2'"


@pytest.mark.parametrize(
    "value",
    [
        "user_inputs={'req_1': {'action': 'allow'}} raw_inputs=None interrupt_answers={}",
        "user_inputs={} raw_inputs='text' "
        "interrupt_answers={'intr_1': {'answers': {'Q': 'A'}}}",
        "user_inputs={} raw_inputs=None interrupt_answers={'intr_1': {'result': 'ok'}}",
        "user_inputs={} raw_inputs=None interrupt_answers={}",
        "user_inputs={} raw_inputs=None interrupt_answers={'intr_1': {'answers': {}}}",
        "user_inputs={} raw_inputs=None interrupt_answers={'intr_1': ",
        "raw_inputs=None user_inputs={} interrupt_answers={'intr_1': {'answers': {'Q': 'A'}}}",
        "你收到一条消息：\n{\"content\": \"写一首诗\"}",
        "just text",
        None,
        123,
    ],
    ids=[
        "user_inputs-not-empty",
        "raw_inputs-not-none",
        "value-is-not-answers",
        "no-interrupts",
        "empty-answers",
        "literal-parse-fails",
        "field-order-changed",
        "ordinary-envelope",
        "plain-text",
        "none",
        "non-string",
    ],
)
def test_other_shapes_stay_verbatim(value):
    assert _unwrap_interrupt_answers(value) is None


def test_root_turn_input_shows_questions_and_answers(make_span):
    llm = make_span(
        "chat model",
        attributes={"gen_ai.operation.name": "chat", "gen_ai.input.messages": _user(_SAMPLE)},
    )
    assert project_span(llm, P) is not None
    root = make_span("agent.code.sess-1", attributes={"openjiuwen.trace.root": True})
    out = project_span(root, P)
    assert out.attributes["gen_ai.input.messages"] == _user(_EXPECTED)


def test_root_span_input_shows_questions_and_answers(make_span):
    root = make_span(
        "agent.code.sess-1",
        attributes={"openjiuwen.trace.root": True, "openjiuwen.span.input": _SAMPLE},
    )
    out = project_span(root, P)
    assert out.attributes["gen_ai.input.messages"] == _user(_EXPECTED)


def test_cluster_agent_fallback_input_shows_questions_and_answers(make_span):
    span = make_span(
        "agent.travel-researcher.task_iteration.1",
        attributes={
            "openjiuwen.trajectory.record.kind": "agent",
            "gen_ai.operation.name": "invoke_agent",
            "agentteam.member.name": "travel-researcher",
            "openjiuwen.span.input": _SAMPLE,
        },
    )
    out = project_span(span, P)
    assert out.attributes["gen_ai.input.messages"] == _user(_EXPECTED)


def test_root_span_input_other_shape_kept(make_span):
    root = make_span(
        "agent.code.sess-1",
        attributes={"openjiuwen.trace.root": True, "openjiuwen.span.input": "just text"},
    )
    out = project_span(root, P)
    assert out.attributes["gen_ai.input.messages"] == _user("just text")
