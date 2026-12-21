# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Log trace id column on real DefaultLogger sinks (agent-core checkout
required — this module is skipped without one)."""

from __future__ import annotations

import io
import logging

import agentarts_instrumentation.openjiuwen.inject as inj
import pytest
from opentelemetry.sdk.trace import TracerProvider


@pytest.fixture
def host(monkeypatch):
    """Real host logging classes with LogManager state isolated."""
    from openjiuwen.core.common.logging.default import default_impl
    from openjiuwen.core.common.logging.manager import LogManager

    monkeypatch.setattr(inj, "_LOG_TRACE_ENABLED", False)
    original_factory = logging.getLogRecordFactory()
    original_get_formatter = default_impl.DefaultLogger.__dict__["_get_formatter"]
    loggers, initialized = dict(LogManager._loggers), LogManager._initialized
    LogManager._loggers.clear()
    LogManager._initialized = True
    yield default_impl, LogManager
    logging.setLogRecordFactory(original_factory)
    default_impl.DefaultLogger._get_formatter = original_get_formatter
    LogManager._loggers.clear()
    LogManager._loggers.update(loggers)
    LogManager._initialized = initialized


def _sink(default_impl, logger):
    """The first sink DefaultLogger created for *logger*."""
    queued_output = getattr(default_impl, "QueuedOutput", None)
    for handler in logger.logger().handlers:
        if queued_output is not None and isinstance(handler, queued_output):
            return handler.listener.handlers[0]
    return logger.logger().handlers[0]


def _close(logger):
    close = getattr(logger, "close", None)
    if callable(close):
        close()
    logger.logger().handlers.clear()


def test_existing_sinks_get_the_column_and_custom_handlers_do_not(host, capsys):
    from openjiuwen.extensions.observability.span_context import clear_root_span, set_root_span

    default_impl, log_manager = host
    logger = default_impl.DefaultLogger(
        "agentarts_probe_test", {"output": ["console"], "level": "INFO"}
    )
    log_manager.register_logger("agentarts_probe_test", logger)
    custom = logging.StreamHandler(io.StringIO())
    custom.setFormatter(logging.Formatter("%(message)s"))
    logger.add_handler(custom)
    try:
        inj._enable_log_trace_lookup({})

        sink = _sink(default_impl, logger)
        assert sink.formatter._fmt.endswith("| %(otel_trace_id)s")
        assert sink.formatter._style._defaults == {"otel_trace_id": ""}
        assert custom.formatter._fmt == "%(message)s"

        # End to end through the real pipeline: a record written while a
        # root span is bound carries its trace id, one without a root does not.
        span = TracerProvider().get_tracer("test").start_span("root")
        set_root_span(span, session_id="s1")
        try:
            logger.info("inside")
            trace_id = f"{span.get_span_context().trace_id:032x}"
        finally:
            clear_root_span(session_id="s1")
            span.end()
        logger.info("outside")
        flush = getattr(logger, "flush", None)
        if callable(flush):
            flush()

        # Other host loggers may write to stdout too, so match by suffix.
        lines = capsys.readouterr().out.splitlines()
        assert any(line.endswith(f"inside | {trace_id}") for line in lines)
        assert any(line.endswith("outside | ") for line in lines)
    finally:
        _close(logger)


def test_uninitialized_log_manager_is_not_initialized_and_new_loggers_get_the_column(
    host, monkeypatch
):
    default_impl, log_manager = host
    log_manager._initialized = False
    monkeypatch.setattr(
        log_manager, "initialize", classmethod(lambda cls: pytest.fail("initialize() must not run"))
    )

    inj._enable_log_trace_lookup({})

    logger = default_impl.DefaultLogger("agentarts_probe_new", {"output": ["console"]})
    try:
        assert _sink(default_impl, logger).formatter._fmt.endswith("| %(otel_trace_id)s")
    finally:
        _close(logger)


def test_develop_layout_custom_handler_with_the_configured_format_is_also_appended(host):
    """Known limit: develop leaves no ownership marker, so a user handler
    that happens to use the logger's configured format is treated as a sink."""
    default_impl, log_manager = host
    if getattr(default_impl, "QueuedOutput", None) is not None:
        pytest.skip("develop layout only")
    logger = default_impl.DefaultLogger(
        "agentarts_probe_fmt", {"output": ["console"], "format": "P %(message)s"}
    )
    log_manager.register_logger("agentarts_probe_fmt", logger)
    same = logging.StreamHandler(io.StringIO())
    same.setFormatter(logging.Formatter("P %(message)s"))
    other = logging.StreamHandler(io.StringIO())
    other.setFormatter(logging.Formatter("%(message)s"))
    logger.add_handler(same)
    logger.add_handler(other)
    try:
        inj._enable_log_trace_lookup({})

        assert _sink(default_impl, logger).formatter._fmt == "P %(message)s | %(otel_trace_id)s"
        assert same.formatter._fmt == "P %(message)s | %(otel_trace_id)s"
        assert other.formatter._fmt == "%(message)s"
    finally:
        _close(logger)
