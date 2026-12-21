# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts runtime injection into openjiuwen hosts (in-package;
installed via the ``agentarts-instrumentation-inject`` command).

This module ships with the package, and the ``.pth`` written
by the installer references the in-package path — **upgrades are
zero-maintenance** (reinstalling the package repoints injection to the
new version, no file copying needed).

Deploy (inject right after pip install)::

    pip install "agentarts-instrumentation-openjiuwen[grpc]"  # 1. install (gRPC required)
    agentarts-instrumentation-inject            # 2. write .pth (idempotent)

From then on, **every** interpreter process of this venv executes
main() at startup: with credentials present, a deferred injection hook
is registered (armed); otherwise it skips — no process startup is ever
blocked. Credentials match the examples version (official access
variables ``agentarts_agentops_apm_token`` / ``agent_resource_id`` etc.
in the process environment, an env file referenced by
``agentarts_env_file``, or — by default — the host's own
``~/.jiuwenswarm/config/.env``; aligned with the console access guide
2026-11-20; 0.1.x legacy names fall back).

Deferred injection (fix from 2026-11): the ``.pth`` runs during site
initialization, where importing openjiuwen immediately is **forbidden**
— measured, openjiuwen's import chain at that moment leaves
``fastmcp`` as a half-initialized module (``__getattr__`` not yet
defined), so the host's later ``from fastmcp import FastMCP`` raises
ImportError and jiuwenswarm workers fail to load (AgentServer runtime
failed). Instead we register a ``sys.meta_path`` finder: once the host
itself finishes importing
``openjiuwen(_teams).observability.setup``, patch that module's
``init_observability`` and sweep stale references bound earlier. The
host's import order is identical to before the probe was installed —
zero side effects.

Log correlation: once the host initializes observability, every record
created through the global log record factory carries ``otel_trace_id``
(the OTel trace id of the session's root span) and openjiuwen's own log
sinks get a trailing column for it — see ``_enable_log_trace_lookup``.

Uninstall: run ``agentarts-instrumentation-uninject`` (removes the .pth) — or delete
``agentarts_instrumentation_openjiuwen_inject.pth`` under site-packages
manually — BEFORE ``pip uninstall`` of the package. The .pth content is
failure-guarded: once the package is gone it stays silent instead of
printing a traceback at every interpreter start. Existing host
processes keep their in-memory exporter until they restart.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

from agentarts_instrumentation.internal.credentials import (
    DEFAULT_ENDPOINT,
    ENV_AGENT_NAME,
    ENV_AGENT_VERSION,
    ENV_AOM_ENABLE,
    ENV_APM_ENABLE,
    ENV_CHANNEL_ID,
    ENV_DIM_USER_ID,
    ENV_DOMAIN_ID,
    ENV_ENDPOINT,
    ENV_FILE,
    ENV_LABEL_PROJECT_ID,
    ENV_LOG_TRACE_ID_ENABLE,
    ENV_METRIC_ENDPOINT,
    ENV_METRIC_PROM_ID,
    ENV_METRIC_TOKEN,
    ENV_PROJECT_ID,
    ENV_RESOURCE_ID,
    ENV_RESOURCE_TYPE,
    ENV_TOKEN,
    ENV_USER_ID,
    ENV_WORKSPACE_ID,
    _load_settings,
    _read_env_file,  # noqa: F401 - re-exported (tests / tooling import it from here)
)
from agentarts_instrumentation.internal.inject import (
    DeferredPatchFinder,
    build_pth_line,
)
from agentarts_instrumentation.internal.inject import (
    install_pth as _install_pth_generic,
)
from agentarts_instrumentation.internal.inject import (
    remove_pth as _remove_pth_generic,
)
from agentarts_instrumentation.semconv import (
    K_AGENTARTS_AGENT_VERSION,
    K_AGENTARTS_CHANNEL_ID,
    K_AGENTARTS_PROJECT_ID,
    K_AGENTARTS_USER_ID,
    K_AGENTARTS_WORKSPACE_ID,
    L_PROBE_VERSION,
    L_PROJECT_ID,
    L_RESOURCE_ID,
    L_RESOURCE_TYPE,
)

from ._version import __version__

_PTH_NAME = "agentarts_instrumentation_openjiuwen_inject.pth"
#: The .pth imports this module so its module-level main() arms the
#: injection in every interpreter process (the generic guarded one-liner
#: lives in the core toolkit).
_INJECT_MODULE = "agentarts_instrumentation.openjiuwen.inject"
_PTH_LINE = build_pth_line(_INJECT_MODULE)
_TAG = "[agentarts-instrumentation-inject]"

_EXT_SETUP_MODULE = "openjiuwen.extensions.observability.setup"
_TEAMS_SETUP_MODULE = "openjiuwen.agent_teams.observability.setup"
_TARGET_MODULES = (_EXT_SETUP_MODULE, _TEAMS_SETUP_MODULE)

#: Host module holding the session → root span registry the log trace id
#: is read from (resolved at host init time, never at .pth time).
_SPAN_CONTEXT_MODULE = "openjiuwen.extensions.observability.span_context"
#: Whether the log trace id injection already ran in this process.
_LOG_TRACE_ENABLED = False

#: Default AgentArts access gateway (cn-southwest-2; gRPC channel).
_DEFAULT_ENDPOINT = DEFAULT_ENDPOINT


def _default_env_file() -> str:
    """Default env file when ``agentarts_env_file`` is unset: the host's
    own official workspace env (jiuwenswarm ``~/.jiuwenswarm/config/.env``)
    — the official access variables can simply be appended to the file
    the host already loads. Parsed identically to a user-specified file
    (matched surrounding quotes are stripped), and replaced entirely by
    ``agentarts_env_file`` when that is set.
    """
    return str(Path.home() / ".jiuwenswarm" / "config" / ".env")


_DISABLED = ("false", "0", "no", "off")
_METRIC_REQUIRED = (ENV_METRIC_ENDPOINT, ENV_METRIC_TOKEN, ENV_PROJECT_ID, ENV_METRIC_PROM_ID)

#: AgentArts dimensions: (variable, span attribute).
_DIMENSION_ATTRS = (
    (ENV_AGENT_VERSION, K_AGENTARTS_AGENT_VERSION),
    (ENV_LABEL_PROJECT_ID, K_AGENTARTS_PROJECT_ID),
    (ENV_WORKSPACE_ID, K_AGENTARTS_WORKSPACE_ID),
    (ENV_DIM_USER_ID, K_AGENTARTS_USER_ID),
    (ENV_CHANNEL_ID, K_AGENTARTS_CHANNEL_ID),
)


def _dimension_attributes(settings: dict[str, str]) -> dict[str, str]:
    """Span attributes for the AgentArts dimensions that are set."""
    return {key: settings[name] for name, key in _DIMENSION_ATTRS if settings.get(name)}


def _metrics_missing(settings: dict[str, str]) -> list[str]:
    return [name for name in _METRIC_REQUIRED if not settings.get(name)]


def _metrics_configurable(settings: dict[str, str]) -> bool:
    """Whether the metric (AOM) channel is switched on and fully configured."""
    if settings.get(ENV_AOM_ENABLE, "").lower() in _DISABLED:
        return False
    return not _metrics_missing(settings)


def _metrics_disabled_reason(settings: dict[str, str]) -> str:
    if settings.get(ENV_AOM_ENABLE, "").lower() in _DISABLED:
        return f"disabled by {ENV_AOM_ENABLE}"
    return f"missing {', '.join(_metrics_missing(settings))}"


def _log_metrics_enabled(config) -> None:
    print(
        f"{_TAG} metrics channel enabled: endpoint={config.endpoint} "
        f"protocol={config.protocol} interval_ms={config.export_interval_ms} "
        f"timeout_ms={config.export_timeout_ms} "
        f"shutdown_timeout_ms={config.shutdown_timeout_ms}",
        file=sys.stderr,
    )


def _log_trace_enabled(config) -> None:
    projection = config.projection
    print(
        f"{_TAG} trace channel enabled: endpoint={config.endpoint} "
        f"protocol={config.protocol} preset={projection.preset if projection else 'none'} "
        f"service_name={projection.service_name if projection else ''} "
        f"queue_size={config.queue_size} batch_size={config.batch_size} "
        f"export_attempts={config.export_attempts} flush_interval_ms={config.flush_interval_ms} "
        f"export_timeout_ms={config.export_timeout_ms}",
        file=sys.stderr,
    )


def _metrics_config(settings: dict[str, str], agent_id: str):
    """``MetricsConfig`` for the AOM channel, or None when it stays off.

    Import-light on purpose: the config model is imported on first use
    (host init time), not at .pth time.
    """
    if not _metrics_configurable(settings):
        return None
    from agentarts_instrumentation import MetricsConfig

    # Constant public labels; user_id / conversation_id are read from each
    # span by the derivation.
    attributes = {
        L_RESOURCE_ID: agent_id,
        L_RESOURCE_TYPE: settings.get(ENV_RESOURCE_TYPE) or "agent",
        L_PROBE_VERSION: __version__,
    }
    if settings.get(ENV_LABEL_PROJECT_ID):
        attributes[L_PROJECT_ID] = settings[ENV_LABEL_PROJECT_ID]
    return MetricsConfig(
        endpoint=settings[ENV_METRIC_ENDPOINT],
        protocol="grpc",
        # gRPC metadata keys must be lowercase (the DSH probe's header form).
        headers={
            "authorization": f"Bearer {settings[ENV_METRIC_TOKEN]}",
            "projectid": settings[ENV_PROJECT_ID],
            "promid": settings[ENV_METRIC_PROM_ID],
        },
        attributes=attributes,
    )


def _host_otlp_conflict(config: object) -> str | None:
    """Detect whether the host's native OTLP export already points at
    the AgentArts gateway (duplicating this probe).

    When the host ``ObservabilityConfig.exporter`` is
    ``otlp_grpc``/``otlp_http`` and ``endpoint`` targets a Huawei Cloud
    APM/AgentArts access gateway, the host already ships spans to the
    platform; injecting the probe on top would stack a second exporter
    on the same provider — the host runtime treats "override on an
    initialized provider" as **append** (runtime.py initialize()
    L139-140), so every span is delivered twice and the same span_id
    appears duplicated on the platform trace (reproduced on a
    colleague's environment 2026-11-20).

    Returns a conflict description (used in the standdown warning), or
    None when no conflict:

    - localhost / no endpoint configured: the native path targets local
      4317 (nothing listening) or has no exporter — the probe remains
      the sole platform data source, no conflict;
    - langfuse: a different platform, no conflict;
    - self-built collectors outside the AgentArts gateway: the probe
      cannot see their forwarding target, so no interception here
      (documented in README).
    """
    exporter = str(getattr(config, "exporter", "") or "")
    if exporter not in ("otlp_grpc", "otlp_http"):
        return None
    endpoint = str(getattr(config, "endpoint", "") or "").strip()
    if not endpoint:
        return None
    try:
        from urllib.parse import urlparse

        # gRPC endpoints may be bare host:port — add a scheme so the
        # hostname parses.
        host = urlparse(endpoint if "//" in endpoint else f"//{endpoint}").hostname or ""
    except ValueError:
        host = ""
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return None
    if "apm-access" in endpoint or "myhuaweicloud.com" in host:
        return f"exporter={exporter}, endpoint={endpoint}"
    return None


def _install_log_record_factory(span_context) -> None:
    """Chain one layer onto the global log record factory: every record
    created afterwards carries ``otel_trace_id`` — the OTel trace id of the
    session's root span at record creation time, or "" when there is none.

    ``span_context.get_root_span`` is read on every call because the host
    re-binds it right after init (harness fallback). A failing lookup must
    never break logging: it yields "" and one stderr line per process.
    """
    import logging

    previous = logging.getLogRecordFactory()
    warned: list[bool] = []

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            span = span_context.get_root_span()
            ctx = span.get_span_context() if span is not None else None
            record.otel_trace_id = (
                format(ctx.trace_id, "032x") if ctx is not None and ctx.is_valid else ""
            )
        except Exception as exc:  # noqa: BLE001 - a failed lookup must not break logging
            record.otel_trace_id = ""
            if not warned:
                warned.append(True)
                print(f"{_TAG} log trace id lookup failed: {exc!r}", file=sys.stderr)
        return record

    logging.setLogRecordFactory(factory)


def _formatter_with_trace(formatter):
    """Return a copy of a plain ``%``-style ``logging.Formatter`` with the
    trace id column appended; anything else (None, a subclass, ``{}``/``$``
    style) is returned unchanged.

    ``defaults`` renders records without the attribute — created before the
    record factory was installed — as an empty column instead of failing.
    """
    import logging

    if type(formatter) is not logging.Formatter:
        return formatter
    if type(formatter._style) is not logging.PercentStyle or not isinstance(formatter._fmt, str):
        return formatter
    defaults = {**(getattr(formatter._style, "_defaults", None) or {}), "otel_trace_id": ""}
    if "%(otel_trace_id)" in formatter._fmt:
        return logging.Formatter(formatter._fmt, formatter.datefmt, defaults=defaults)
    return logging.Formatter(
        f"{formatter._fmt} | %(otel_trace_id)s", formatter.datefmt, defaults=defaults
    )


def _append_trace_to_log_formatters() -> bool:
    """Add the trace id column to DefaultLogger's own sinks: the formatters
    of loggers already built and (by wrapping ``_get_formatter``) of every
    logger built later. Handlers the user added are left alone.

    Returns False, having changed nothing, when the host's logging modules
    cannot be imported or inspected.
    """
    import logging

    try:
        base = "openjiuwen.core.common.logging"
        default_impl = importlib.import_module(f"{base}.default.default_impl")
        log_manager = importlib.import_module(f"{base}.manager").LogManager
        original = default_impl.DefaultLogger._get_formatter
        # Compute first, mutate after: a failure here must leave logging untouched.
        pending = []
        is_initialized = getattr(log_manager, "is_initialized", None)
        if callable(is_initialized):
            initialized = is_initialized()
        else:
            initialized = getattr(log_manager, "_initialized", False)
        queued_output = getattr(default_impl, "QueuedOutput", None)
        for log in (log_manager.get_all_loggers().values() if initialized else ()):
            if not isinstance(log, default_impl.DefaultLogger):
                continue
            handlers = list(log.logger().handlers)
            if queued_output is not None and any(isinstance(h, queued_output) for h in handlers):
                # dev-stable: sinks live behind the queued output; other handlers are the user's.
                sinks = [
                    s for h in handlers if isinstance(h, queued_output) for s in h.listener.handlers
                ]
            else:
                # develop: sinks sit on the logger; own them only if they use the configured format.
                fmt = original(log)._fmt
                sinks = [
                    h
                    for h in handlers
                    if type(h.formatter) is logging.Formatter and h.formatter._fmt == fmt
                ]
            pending.extend((sink, _formatter_with_trace(sink.formatter)) for sink in sinks)
    except Exception as exc:  # noqa: BLE001 - injection failure must not block startup
        print(f"{_TAG} log trace id column not added: {exc}", file=sys.stderr)
        return False

    def _get_formatter_with_trace(self):
        return _formatter_with_trace(original(self))

    default_impl.DefaultLogger._get_formatter = _get_formatter_with_trace
    for sink, formatter in pending:
        sink.setFormatter(formatter)
    return True


def _enable_log_trace_lookup(settings: dict[str, str]) -> None:
    """Stamp the OTel trace id of the session's root span onto log records
    and show it as a trailing column on openjiuwen's own log sinks.

    ``agentarts_log_trace_id_enable`` in *settings* turns the column off.
    Idempotent and best-effort: any failure prints one line, leaves logging
    as it was (no factory, no column) and is retried on the next call.
    """
    global _LOG_TRACE_ENABLED
    if _LOG_TRACE_ENABLED:
        return
    if settings.get(ENV_LOG_TRACE_ID_ENABLE, "").lower() in _DISABLED:
        _LOG_TRACE_ENABLED = True
        print(f"{_TAG} log trace id disabled by {ENV_LOG_TRACE_ID_ENABLE}", file=sys.stderr)
        return
    try:
        span_context = importlib.import_module(_SPAN_CONTEXT_MODULE)
        if not hasattr(span_context, "get_root_span"):
            raise AttributeError(f"{_SPAN_CONTEXT_MODULE}.get_root_span")
        if not _append_trace_to_log_formatters():
            return
        _install_log_record_factory(span_context)
    except Exception as exc:  # noqa: BLE001 - injection failure must not block startup
        print(f"{_TAG} log trace id not enabled: {exc}", file=sys.stderr)
        return
    _LOG_TRACE_ENABLED = True


def main() -> bool:  # noqa: C901 - kept structurally identical to the examples version on purpose
    """Register the deferred injection hook; returns whether armed."""
    settings = _load_settings(default_env_file=_default_env_file())

    def pick(name: str) -> str:
        return settings.get(name, "")

    # APM trace export switch (official access variable): explicit
    # false/0/off disables; unset defaults to enabled — existing
    # deployments are unaffected.
    if pick(ENV_APM_ENABLE).lower() in _DISABLED:
        print(f"{_TAG} skip: {ENV_APM_ENABLE} is disabled", file=sys.stderr)
        return False

    token = pick(ENV_TOKEN)
    agent_id = pick(ENV_RESOURCE_ID)
    endpoint = pick(ENV_ENDPOINT) or _DEFAULT_ENDPOINT
    if not token or not agent_id:
        print(
            f"{_TAG} skip: missing {ENV_TOKEN} / {ENV_RESOURCE_ID}",
            file=sys.stderr,
        )
        return False

    # Metric channel: only a hint here (no heavy import at .pth time); the
    # config itself is built when the host initializes observability.
    metric_vars_set = any(pick(name) for name in _METRIC_REQUIRED) or pick(ENV_AOM_ENABLE)
    if metric_vars_set and not _metrics_configurable(settings):
        print(
            f"{_TAG} metrics channel disabled: {_metrics_disabled_reason(settings)}",
            file=sys.stderr,
        )

    # Platform common attributes (official field mapping table 10):
    # resource.id/type required; domain.id for tenant isolation and
    # gen_ai.project.id for project ownership — written only when set.
    resource_type = pick(ENV_RESOURCE_TYPE) or "agent"
    domain_id = pick(ENV_DOMAIN_ID)
    project_id = pick(ENV_PROJECT_ID)
    agent_name = settings.get(ENV_AGENT_NAME, "") or agent_id
    user_id = settings.get(ENV_USER_ID, "") or "service-host-user"
    common_attributes = {
        "gen_ai.resource.id": agent_id,
        "gen_ai.resource.type": resource_type,
        "gen_ai.agent.name": agent_name,
        "gen_ai.user.id": user_id,
    }
    if domain_id:
        common_attributes["domain.id"] = domain_id
    if project_id:
        common_attributes["gen_ai.project.id"] = project_id
    common_attributes.update(_dimension_attributes(settings))
    exporter = None
    attached_providers: set[int] = set()
    remap: list[tuple[object, object]] = []
    patched_modules: set[str] = set()
    finder_ref: list[object] = []

    def _build_exporter():
        nonlocal exporter
        if exporter is None:
            from agentarts_instrumentation import (
                ExporterConfig,
                Projection,
                build_exporter,
            )

            metrics_config = _metrics_config(settings, agent_id)
            if metrics_config is not None:
                _log_metrics_enabled(metrics_config)
            export_config = ExporterConfig(
                endpoint=endpoint,
                # Measured (2026-11): the apm-access gateway only
                # exposes a gRPC channel.
                protocol="grpc",
                # HTTP/2 metadata requires lowercase header names.
                headers={"authentication": token},
                projection=Projection(
                    preset="agentarts",
                    service_name=f"AgentArts.{agent_id}.default",
                    attributes=common_attributes,
                ),
                metrics=metrics_config,
            )
            _log_trace_enabled(export_config)
            exporter = build_exporter(export_config)
        return exporter

    def _provider_has_exporter(provider, sdk_exporter) -> bool:
        """Check whether the provider already carries this SDK exporter
        (guards against double export)."""
        try:
            multi = getattr(provider, "_active_span_processor", None)
            for proc in getattr(multi, "_span_processors", ()) or ():
                if getattr(proc, "span_exporter", None) is sdk_exporter:
                    return True
        except Exception:  # noqa: BLE001 - detection failure must not block
            pass
        return False

    def _make_wrapper(orig_init):
        """Dual-mode wrapper: picks the injection style automatically
        based on how the host calls in."""
        standdown_logged: list[bool] = []

        def _init_with_agentarts(config, **kwargs):
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor

            def _init_then_enable(config, **kwargs):
                # Log correlation is independent of span export: enable it
                # on every path that got through the host's init, unless the
                # host turned observability off (init_observability is a no-op then).
                result = orig_init(config, **kwargs)
                if getattr(config, "enabled", True):
                    _enable_log_trace_lookup(settings)
                return result

            # Host native OTLP already targets the AgentArts gateway:
            # stand down to avoid shipping the same span twice (see
            # _host_otlp_conflict docstring; warn once per process).
            conflict = _host_otlp_conflict(config)
            if conflict is not None:
                if not standdown_logged:
                    standdown_logged.append(True)
                    print(
                        f"{_TAG} host native OTLP already reports to AgentArts ({conflict}); "
                        f"probe stands down to avoid duplicate reporting. Pick one: keep "
                        f"the host's native export and uninstall the probe (delete "
                        f"{_PTH_NAME} under site-packages), "
                        f"or keep the probe (with platform semantic projection) and "
                        f"switch the host exporter to file/console.",
                        file=sys.stderr,
                    )
                return _init_then_enable(config, **kwargs)

            provider = kwargs.get("tracer_provider_override")
            if (
                isinstance(provider, TracerProvider)
                and kwargs.get("span_exporter_override") is None
            ):
                # Host-built provider: after orig succeeds, append the
                # SDK processor (idempotent: dedupe by provider id, and
                # skip when the main exporter is already this SDK).
                result = _init_then_enable(config, **kwargs)
                if id(provider) not in attached_providers:
                    attached_providers.add(id(provider))
                    sdk_exporter = _build_exporter()
                    if not _provider_has_exporter(provider, sdk_exporter):
                        provider.add_span_processor(SimpleSpanProcessor(sdk_exporter))
                return result
            if kwargs.get("span_exporter_override") is None:
                kwargs["span_exporter_override"] = _build_exporter()
            return _init_then_enable(config, **kwargs)

        return _init_with_agentarts

    def _sweep() -> int:
        """Repoint symbols already bound to the original function
        (bound earlier in the import chain than the patch)."""
        swept = 0
        for mod in list(sys.modules.values()):
            if not getattr(mod, "__name__", "").startswith("openjiuwen"):
                continue
            for attr in tuple(vars(mod)):
                value = getattr(mod, attr, None)
                for orig, wrapped in remap:
                    if value is orig:
                        try:
                            setattr(mod, attr, wrapped)
                            swept += 1
                        except Exception:  # noqa: BLE001 - single rebind failure is not fatal
                            pass
        return swept

    def _on_module_ready(module) -> None:
        """Target module finished executing: patch init_observability
        and sweep stale bindings."""
        name = getattr(module, "__name__", "")
        if name in patched_modules:
            return
        orig_init = getattr(module, "init_observability", None)
        if orig_init is None:
            return
        try:
            wrapper = _make_wrapper(orig_init)
            module.init_observability = wrapper
            remap.append((orig_init, wrapper))
            patched_modules.add(name)
            swept = _sweep()
            print(
                f"{_TAG} AgentArts span exporter injection applied to {name} "
                f"(swept {swept} stale bindings)",
                file=sys.stderr,
            )
        except Exception as exc:  # noqa: BLE001 - injection failure must not block startup
            print(f"{_TAG} patch failed on {name}: {exc}", file=sys.stderr)
            return
        if len(patched_modules) >= len(_TARGET_MODULES) and finder_ref:
            try:
                sys.meta_path.remove(finder_ref[0])
            except ValueError:
                pass

    # If a target module is already imported (theoretically not at the
    # .pth stage), patch immediately.
    for name in _TARGET_MODULES:
        module = sys.modules.get(name)
        if module is not None:
            _on_module_ready(module)
    if len(patched_modules) < len(_TARGET_MODULES):
        finder = DeferredPatchFinder(_TARGET_MODULES, _on_module_ready)
        sys.meta_path.insert(0, finder)
        finder_ref.append(finder)
    print(
        f"{_TAG} AgentArts span exporter injection armed "
        f"(deferred until openjiuwen import)",
        file=sys.stderr,
    )
    return True


def install_pth() -> int:
    """Entry point of the ``agentarts-instrumentation-inject`` command: write the .pth
    into this interpreter's site-packages (generic mechanics in the
    core toolkit).

    The .pth references the in-package module (guarded one-liner)
    instead of copying a file, so reinstalling/upgrading the package
    automatically repoints injection at the new version. Idempotent: an
    existing .pth with identical content is left alone; older content
    is upgraded in place.
    """
    code = _install_pth_generic(
        module=_INJECT_MODULE,
        pth_name=_PTH_NAME,
        package_marker="agentarts_instrumentation/openjiuwen",
    )
    if code == 0:
        print(
            f"{_TAG} Set the official access variables ({ENV_TOKEN} / "
            f"{ENV_RESOURCE_ID}) in the process environment, in the host's own "
            f"env file (default: {Path.home() / '.jiuwenswarm' / 'config' / '.env'}), "
            f"or point {ENV_FILE} at an env file carrying them; then restart the host "
            f"service to activate. Uninstall: "
            f"run agentarts-instrumentation-uninject. Processes without openjiuwen simply "
            f"skip (harmless)."
        )
    return code


def remove_pth() -> int:
    """Entry point of the ``agentarts-instrumentation-uninject`` command: delete the
    .pth from this interpreter's site-packages.

    Idempotent: a missing file is a success. Run this BEFORE
    ``pip uninstall agentarts-instrumentation-openjiuwen`` — the .pth line
    is failure-guarded (silent once the package is gone), but older
    unguarded builds would print a traceback at every interpreter start.
    Existing host processes keep their in-memory exporter until they
    restart.
    """
    code = _remove_pth_generic(pth_name=_PTH_NAME)
    if code == 0:
        print(
            f"{_TAG} injection disabled for new processes; existing host "
            f"processes keep exporting until they restart. Remove the SDK "
            f"packages with: pip uninstall agentarts-instrumentation-openjiuwen "
            f"agentarts-instrumentation-core"
        )
    return code


main()
