"""Any model on OpenRouter, run by OpenCode."""
from __future__ import annotations

from .opencode import OpenCode


class OpenRouter(OpenCode):
    id = "openrouter"
    label = "OpenRouter"
    provider = "openrouter"
    tier = "paid"
    sort = 40
    needs_model = True
    model_hint = "e.g. deepseek/deepseek-v4.1-flash"
    note = "Runs in OpenCode with the key in SIDUS_OPENROUTER_KEY."

    def check(self, agent: dict) -> None:
        self.secrets(agent)

    def model(self, agent: dict) -> str:
        m = agent["model"]
        return m if m.startswith("openrouter/") else f"openrouter/{m}"

    def secrets(self, agent: dict) -> dict:
        from ...config import env
        key = env("OPENROUTER_KEY", "")
        if not key:
            raise ValueError("No OpenRouter key. Set SIDUS_OPENROUTER_KEY in sidus.env.")
        return {"OPENROUTER_API_KEY": key}


ADAPTER = OpenRouter()
