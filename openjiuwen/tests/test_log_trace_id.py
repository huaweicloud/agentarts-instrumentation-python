# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Log trace id injection: record factory, trace id lookup and the
formatter column. No agent-core dependency — the host's span_context
module is faked in sys.modules and formatter patching is stubbed out
(the real sinks are covered by tests/integration/test_log_trace_id_integration.py)."""

from __future__ import annotations

import logging
import sys
import types

import agentarts_instrumentation
import agentarts_instrumentation.openjiuwen.inject as inj
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanContext, TraceFlags

_TRACE_ID = 0x4BF92F3577B34DA6A3CE929D0E0E4736
_HEX = "4bf92f3577b34da6a3ce929d0e0e4736"


class _FakeSpan:
    def __init__(self, trace_id: int = _TRACE_ID) -> None:
        self._context = SpanContext(
            trace_id=trace_id, span_id=1, is_remote=False, trace_flags=TraceFlags(1)
        )

    def get_span_context(self) -> SpanContext:
        return self._context


def _record() -> logging.LogRecord:
    """A record created the way a logger creates it (through the factory)."""
    return logging.getLogger("agentarts.test").makeRecord(
        "agentarts.test", logging.INFO, "f.py", 1, "msg", (), None
    )


def _plain_record() -> logging.LogRecord:
    """A record built directly, bypassing the factory."""
    return logging.LogRecord("agentarts.test", logging.INFO, "f.py", 1, "msg", (), None)


@pytest.fixture(autouse=True)
def _isolated_logging(monkeypatch):
    monkeypatch.setattr(inj, "_LOG_TRACE_ENABLED", False)
    original = logging.getLogRecordFactory()
    yield
    logging.setLogRecordFactory(original)


@pytest.fixture
def span_context(monkeypatch):
    """A fake host span_context module with a live root span."""
    module = types.ModuleType(inj._SPAN_CONTEXT_MODULE)
    module.get_root_span = lambda: _FakeSpan()
    monkeypatch.setitem(sys.modules, inj._SPAN_CONTEXT_MODULE, module)
    monkeypatch.setattr(inj, "_append_trace_to_log_formatters", lambda: True)
    return module


def test_factory_chains_the_previous_factory_once(span_context):
    def previous(*args, **kwargs):
        record = logging.LogRecord(*args, **kwargs)
        record.from_previous = True
        return record

    logging.setLogRecordFactory(previous)
    inj._enable_log_trace_lookup({})
    factory = logging.getLogRecordFactory()
    assert factory is not previous

    record = _record()
    assert record.from_previous is True
    assert record.otel_trace_id == _HEX

    # Enabling again must not stack a second layer.
    inj._enable_log_trace_lookup({})
    assert logging.getLogRecordFactory() is factory


def test_records_before_enable_lack_the_field_and_failures_render_empty(span_context, capsys):
    assert not hasattr(_record(), "otel_trace_id")

    inj._enable_log_trace_lookup({})
    assert _record().otel_trace_id == _HEX

    span_context.get_root_span = lambda: None
    assert _record().otel_trace_id == ""

    def broken():
        raise RuntimeError("lookup down")

    span_context.get_root_span = broken
    record = _record()
    assert record.otel_trace_id == ""
    assert record.getMessage() == "msg"
    assert "lookup down" in capsys.readouterr().err


def test_lookup_reads_the_current_get_root_span(span_context):
    """The host re-binds get_root_span right after init (harness fallback)."""
    inj._enable_log_trace_lookup({})
    span_context.get_root_span = lambda: _FakeSpan(1)
    assert _record().otel_trace_id == format(1, "032x")


def test_quiet_exit_when_span_context_is_unusable(monkeypatch, capsys):
    original = logging.getLogRecordFactory()

    # Import fails (a None entry in sys.modules makes importlib raise).
    monkeypatch.setitem(sys.modules, inj._SPAN_CONTEXT_MODULE, None)
    inj._enable_log_trace_lookup({})
    assert logging.getLogRecordFactory() is original
    assert "log trace id not enabled" in capsys.readouterr().err

    # Module without get_root_span.
    monkeypatch.setitem(
        sys.modules, inj._SPAN_CONTEXT_MODULE, types.ModuleType(inj._SPAN_CONTEXT_MODULE)
    )
    monkeypatch.setattr(inj, "_LOG_TRACE_ENABLED", False)
    inj._enable_log_trace_lookup({})
    assert logging.getLogRecordFactory() is original


def test_formatter_import_failure_leaves_no_factory(monkeypatch, capsys):
    module = types.ModuleType(inj._SPAN_CONTEXT_MODULE)
    module.get_root_span = lambda: _FakeSpan()
    monkeypatch.setitem(sys.modules, inj._SPAN_CONTEXT_MODULE, module)
    monkeypatch.setitem(sys.modules, "openjiuwen.core.common.logging.default.default_impl", None)
    original = logging.getLogRecordFactory()

    inj._enable_log_trace_lookup({})

    assert logging.getLogRecordFactory() is original
    assert not hasattr(_record(), "otel_trace_id")
    assert "log trace id column not added" in capsys.readouterr().err


def test_failure_while_inspecting_loggers_changes_nothing(monkeypatch, capsys):
    module = types.ModuleType(inj._SPAN_CONTEXT_MODULE)
    module.get_root_span = lambda: _FakeSpan()
    monkeypatch.setitem(sys.modules, inj._SPAN_CONTEXT_MODULE, module)

    class _DefaultLogger:
        def _get_formatter(self):
            return logging.Formatter("%(message)s")

    class _LogManager:
        @classmethod
        def is_initialized(cls):
            return True

        @classmethod
        def get_all_loggers(cls):
            raise RuntimeError("boom")

    default_impl = types.ModuleType("openjiuwen.core.common.logging.default.default_impl")
    default_impl.DefaultLogger = _DefaultLogger
    manager = types.ModuleType("openjiuwen.core.common.logging.manager")
    manager.LogManager = _LogManager
    monkeypatch.setitem(sys.modules, default_impl.__name__, default_impl)
    monkeypatch.setitem(sys.modules, manager.__name__, manager)
    original_get_formatter = _DefaultLogger._get_formatter
    original = logging.getLogRecordFactory()

    inj._enable_log_trace_lookup({})

    assert _DefaultLogger._get_formatter is original_get_formatter
    assert logging.getLogRecordFactory() is original
    assert "log trace id column not added" in capsys.readouterr().err


def test_switch_off_leaves_logging_untouched(span_context, monkeypatch, capsys):
    columns = []
    monkeypatch.setattr(inj, "_append_trace_to_log_formatters", lambda: columns.append(True) or True)
    original = logging.getLogRecordFactory()

    inj._enable_log_trace_lookup({inj.ENV_LOG_TRACE_ID_ENABLE: "FALSE"})

    assert logging.getLogRecordFactory() is original
    assert columns == []
    assert not hasattr(_record(), "otel_trace_id")
    assert "log trace id disabled by agentarts_log_trace_id_enable" in capsys.readouterr().err

    # Any other value keeps the column.
    monkeypatch.setattr(inj, "_LOG_TRACE_ENABLED", False)
    inj._enable_log_trace_lookup({inj.ENV_LOG_TRACE_ID_ENABLE: "true"})
    assert logging.getLogRecordFactory() is not original
    assert _record().otel_trace_id == _HEX


def test_formatter_gets_the_column_once_with_defaults():
    traced = inj._formatter_with_trace(logging.Formatter("%(message)s", datefmt="%H:%M"))
    assert traced._fmt == "%(message)s | %(otel_trace_id)s"
    assert traced.datefmt == "%H:%M"

    # A record that never went through the factory renders an empty column.
    assert traced.format(_plain_record()) == "msg | "
    record = _plain_record()
    record.otel_trace_id = "abc"
    assert traced.format(record) == "msg | abc"

    assert inj._formatter_with_trace(traced)._fmt == traced._fmt


def test_formatter_already_mentioning_the_field_still_gets_defaults():
    formatter = logging.Formatter("%(otel_trace_id)s %(message)s")
    traced = inj._formatter_with_trace(formatter)
    assert traced._fmt == formatter._fmt
    assert traced.format(_plain_record()) == " msg"


def test_literal_field_name_in_the_format_still_gets_the_column():
    traced = inj._formatter_with_trace(logging.Formatter("otel_trace_id %(message)s"))
    assert traced._fmt == "otel_trace_id %(message)s | %(otel_trace_id)s"


class _SubclassFormatter(logging.Formatter):
    pass


@pytest.mark.parametrize(
    "formatter",
    [None, logging.Formatter("{message}", style="{"), _SubclassFormatter("%(message)s")],
)
def test_non_standard_formatters_are_left_alone(formatter):
    assert inj._formatter_with_trace(formatter) is formatter


class _StubExporter:
    """Stands in for the SDK exporter (the wrapper only attaches it)."""

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def _patched_host(monkeypatch, init):
    """Run main() against a fake host observability module; returns the
    module (with init_observability wrapped) and the list recording calls
    to the log trace id enable function."""
    host = types.ModuleType("agentarts_fake_observability_setup")
    host.init_observability = init
    enabled: list[bool] = []
    monkeypatch.setattr(
        inj, "_load_settings", lambda **_kwargs: {inj.ENV_TOKEN: "t", inj.ENV_RESOURCE_ID: "a"}
    )
    monkeypatch.setattr(inj, "_TARGET_MODULES", (host.__name__,))
    monkeypatch.setattr(inj, "_enable_log_trace_lookup", lambda settings: enabled.append(True))
    monkeypatch.setattr(agentarts_instrumentation, "build_exporter", lambda _config: _StubExporter())
    monkeypatch.setitem(sys.modules, host.__name__, host)
    inj.main()
    return host, enabled


def test_every_successful_init_path_enables_log_trace_id(monkeypatch):
    host, enabled = _patched_host(monkeypatch, lambda config, **kwargs: "inited")
    config = types.SimpleNamespace(exporter="file", endpoint="")

    # Plain path, host-built provider path, and the stand-down path.
    assert host.init_observability(config) == "inited"
    assert host.init_observability(config, tracer_provider_override=TracerProvider()) == "inited"
    native = types.SimpleNamespace(
        exporter="otlp_grpc", endpoint="apm-access.cn-southwest-2.myhuaweicloud.com:443"
    )
    assert host.init_observability(native) == "inited"
    assert len(enabled) == 3


def test_failed_init_does_not_enable_log_trace_id(monkeypatch):
    def broken(config, **kwargs):
        raise RuntimeError("init failed")

    host, enabled = _patched_host(monkeypatch, broken)
    with pytest.raises(RuntimeError):
        host.init_observability(types.SimpleNamespace())
    assert enabled == []


def test_disabled_observability_does_not_enable_log_trace_id(monkeypatch):
    host, enabled = _patched_host(monkeypatch, lambda config, **kwargs: "inited")
    off = types.SimpleNamespace(exporter="file", endpoint="", enabled=False)
    native_off = types.SimpleNamespace(
        exporter="otlp_grpc",
        endpoint="apm-access.cn-southwest-2.myhuaweicloud.com:443",
        enabled=False,
    )

    assert host.init_observability(off) == "inited"
    assert host.init_observability(off, tracer_provider_override=TracerProvider()) == "inited"
    assert host.init_observability(native_off) == "inited"
    assert enabled == []

    host.init_observability(types.SimpleNamespace(exporter="file", endpoint="", enabled=True))
    assert enabled == [True]


def test_switch_is_read_from_process_env_and_env_file(monkeypatch, tmp_path):
    monkeypatch.setenv(inj.ENV_LOG_TRACE_ID_ENABLE, "false")
    assert inj._load_settings().get(inj.ENV_LOG_TRACE_ID_ENABLE) == "false"

    # Key names are case-insensitive.
    monkeypatch.delenv(inj.ENV_LOG_TRACE_ID_ENABLE)
    monkeypatch.setenv(inj.ENV_LOG_TRACE_ID_ENABLE.upper(), "0")
    assert inj._load_settings().get(inj.ENV_LOG_TRACE_ID_ENABLE) == "0"

    # An env file works the same way.
    monkeypatch.delenv(inj.ENV_LOG_TRACE_ID_ENABLE.upper())
    env_file = tmp_path / "agentarts.env"
    env_file.write_text(f"{inj.ENV_LOG_TRACE_ID_ENABLE}=off\n", encoding="utf-8")
    monkeypatch.setenv(inj.ENV_FILE, str(env_file))
    assert inj._load_settings(default_env_file="").get(inj.ENV_LOG_TRACE_ID_ENABLE) == "off"
