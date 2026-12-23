# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts dimension variables → ``agentarts.*`` span attributes."""

from __future__ import annotations

import os
import sys
import types

import agentarts_instrumentation as core
import agentarts_instrumentation.openjiuwen.inject as inj
import pytest
from agentarts_instrumentation import Projection, project_span
from agentarts_instrumentation.internal.credentials import _EXACT_KEYS, _lookup

_ALL = {
    inj.ENV_AGENT_VERSION: "1.2.3",
    inj.ENV_LABEL_PROJECT_ID: "p1",
    inj.ENV_WORKSPACE_ID: "w1",
    inj.ENV_DIM_USER_ID: "u1",
    inj.ENV_CHANNEL_ID: "c1",
}
_EXPECTED = {
    "agentarts.agent.version": "1.2.3",
    "agentarts.project.id": "p1",
    "agentarts.workspace.id": "w1",
    "agentarts.user.id": "u1",
    "agentarts.channel.id": "c1",
}


def _clear(monkeypatch) -> None:
    monkeypatch.delenv("agentarts_env_file", raising=False)
    for name in _ALL:
        monkeypatch.delenv(name, raising=False)


def test_all_dimensions_set():
    assert inj._dimension_attributes(_ALL) == _EXPECTED


def test_none_set():
    assert inj._dimension_attributes({}) == {}


def test_only_some_set():
    assert inj._dimension_attributes({inj.ENV_CHANNEL_ID: "c1"}) == {"agentarts.channel.id": "c1"}


def test_loaded_from_process_environment(monkeypatch):
    _clear(monkeypatch)
    for name, value in _ALL.items():
        monkeypatch.setenv(name, value)
    settings = inj._load_settings()
    assert all(settings[name] == value for name, value in _ALL.items())


def test_blank_values_are_dropped(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv(inj.ENV_WORKSPACE_ID, "   ")
    monkeypatch.setenv(inj.ENV_CHANNEL_ID, "c1")
    assert inj._dimension_attributes(inj._load_settings()) == {"agentarts.channel.id": "c1"}


@pytest.mark.skipif(os.name == "nt", reason="Windows env names are case-insensitive")
def test_legacy_lowercase_variables_do_not_feed_dimensions(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv(inj.ENV_USER_ID, "old-user")
    monkeypatch.setenv(inj.ENV_PROJECT_ID, "old-project")
    settings = inj._load_settings()
    assert settings[inj.ENV_USER_ID] == "old-user"
    assert inj._dimension_attributes(settings) == {}


@pytest.mark.skipif(os.name == "nt", reason="Windows env names are case-insensitive")
def test_dimension_names_match_exactly(monkeypatch):
    _clear(monkeypatch)
    for name in (inj.ENV_AGENT_VERSION, inj.ENV_WORKSPACE_ID, inj.ENV_CHANNEL_ID):
        monkeypatch.setenv(name.lower(), "x")
    assert inj._dimension_attributes(inj._load_settings()) == {}


def test_dimensions_land_on_an_exported_span(make_span):
    projected = project_span(
        make_span(attributes={"openjiuwen.trajectory.record.kind": "inference"}),
        Projection(preset="agentarts", attributes=inj._dimension_attributes(_ALL)),
    )
    assert projected.attributes.items() >= _EXPECTED.items()


def test_folded_scan_skips_exact_key_names():
    source = {"AGENTARTS_USER_ID": "u1", "AGENTARTS_AGENT_PROJECT_ID": "p1"}
    assert _lookup(source, inj.ENV_USER_ID, _EXACT_KEYS) == ""
    assert _lookup(source, inj.ENV_PROJECT_ID, _EXACT_KEYS) == ""
    # other spellings of the legacy name still match
    assert _lookup({"AgentArts_User_Id": "old"}, inj.ENV_USER_ID, _EXACT_KEYS) == "old"


def test_env_file_dimensions_do_not_feed_legacy_keys(monkeypatch, tmp_path):
    _clear(monkeypatch)
    env_file = tmp_path / "agentarts.env"
    env_file.write_text(
        "".join(f"{name}={value}\n" for name, value in _ALL.items()), encoding="utf-8"
    )
    monkeypatch.setenv("agentarts_env_file", str(env_file))
    settings = inj._load_settings()
    assert inj._dimension_attributes(settings) == _EXPECTED
    assert inj.ENV_USER_ID not in settings
    assert inj.ENV_PROJECT_ID not in settings


@pytest.mark.skipif(os.name == "nt", reason="Windows env names are case-insensitive")
def test_uppercase_process_env_does_not_feed_legacy_keys(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv(inj.ENV_DIM_USER_ID, "u1")
    monkeypatch.setenv(inj.ENV_LABEL_PROJECT_ID, "p1")
    settings = inj._load_settings()
    assert inj.ENV_USER_ID not in settings
    assert inj.ENV_PROJECT_ID not in settings
    assert inj._dimension_attributes(settings) == {
        "agentarts.user.id": "u1",
        "agentarts.project.id": "p1",
    }


def test_main_wires_dimensions_into_the_projection(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv(inj.ENV_TOKEN, "tok")
    monkeypatch.setenv(inj.ENV_RESOURCE_ID, "rid")
    for name, value in _ALL.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(inj, "_enable_log_trace_lookup", lambda settings: None)
    captured = {}
    monkeypatch.setattr(
        core, "build_exporter", lambda config: captured.setdefault("config", config)
    )
    for module_name in (inj._EXT_SETUP_MODULE, inj._TEAMS_SETUP_MODULE):
        module = types.ModuleType(module_name)
        module.init_observability = lambda config, **kwargs: None
        monkeypatch.setitem(sys.modules, module_name, module)

    assert inj.main() is True
    sys.modules[inj._EXT_SETUP_MODULE].init_observability(object())
    assert captured["config"].projection.attributes.items() >= _EXPECTED.items()
