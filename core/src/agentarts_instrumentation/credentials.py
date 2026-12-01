# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Public access-configuration loader for AgentArts (SDK form).

The probe reads credentials automatically; explicit integrations need the
same resolution. This loader mirrors it: process environment first, then an
env file (``agentarts_env_file`` or a framework-supplied default), with
case-insensitive variable names and python-dotenv-compatible quote stripping.
"""

from __future__ import annotations

from dataclasses import dataclass

from .internal.credentials import (
    DEFAULT_ENDPOINT,
    ENV_AGENT_NAME,
    ENV_APM_ENABLE,
    ENV_DOMAIN_ID,
    ENV_ENDPOINT,
    ENV_PROJECT_ID,
    ENV_RESOURCE_ID,
    ENV_RESOURCE_TYPE,
    ENV_TOKEN,
    ENV_USER_ID,
    _load_settings,
)

#: Values that explicitly disable APM trace export.
_DISABLED = ("false", "0", "no", "off")


@dataclass(frozen=True)
class AccessSettings:
    """Resolved AgentArts access configuration."""

    token: str = ""
    resource_id: str = ""
    endpoint: str = DEFAULT_ENDPOINT
    resource_type: str = "agent"
    domain_id: str = ""
    project_id: str = ""
    agent_name: str = ""
    user_id: str = "service-host-user"
    enabled: bool = True

    @property
    def configured(self) -> bool:
        """Whether the mandatory token and resource id are present."""
        return bool(self.token and self.resource_id)

    @property
    def service_name(self) -> str:
        """Platform ``service.name`` derived from the resource id."""
        return f"AgentArts.{self.resource_id}.default"

    @property
    def display_name(self) -> str:
        """Trace display name; falls back to the resource id."""
        return self.agent_name or self.resource_id

    def projection_attributes(self) -> dict[str, str]:
        """Common attributes required on every span (mapping table 10)."""
        attributes = {
            "gen_ai.resource.id": self.resource_id,
            "gen_ai.resource.type": self.resource_type,
            "gen_ai.agent.name": self.display_name,
            "gen_ai.user.id": self.user_id,
        }
        if self.domain_id:
            attributes["domain.id"] = self.domain_id
        if self.project_id:
            attributes["gen_ai.project.id"] = self.project_id
        return attributes


def load_access_settings(default_env_file: str = "") -> AccessSettings:
    """Load access settings: process environment first, then an env file.

    ``agentarts_env_file`` selects an explicit env file; otherwise
    ``default_env_file`` (e.g. the host's own ``.env``) is used. Variable
    names are case-insensitive.
    """
    settings = _load_settings(default_env_file=default_env_file)

    def pick(name: str) -> str:
        return settings.get(name, "")

    return AccessSettings(
        token=pick(ENV_TOKEN),
        resource_id=pick(ENV_RESOURCE_ID),
        endpoint=pick(ENV_ENDPOINT) or DEFAULT_ENDPOINT,
        resource_type=pick(ENV_RESOURCE_TYPE) or "agent",
        domain_id=pick(ENV_DOMAIN_ID),
        project_id=pick(ENV_PROJECT_ID),
        agent_name=settings.get(ENV_AGENT_NAME, ""),
        user_id=settings.get(ENV_USER_ID, "") or "service-host-user",
        enabled=pick(ENV_APM_ENABLE).lower() not in _DISABLED,
    )
