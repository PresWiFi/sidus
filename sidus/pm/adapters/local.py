"""A model on your own Ollama or llama.cpp server, run by OpenCode."""
from __future__ import annotations

from .opencode import OpenCode


class Local(OpenCode):
    id = "local"
    label = "Local model"
    provider = tier = "local"
    sort = 30
    needs_server = needs_model = True
    model_hint = "e.g. qwen3.5:9b-32k"
    note = "Runs in OpenCode on a model server from Settings."

    @staticmethod
    def server(agent: dict) -> dict:
        from ...providers import ollama
        s = ollama.get(agent["server"])
        if not s:
            raise ValueError(f"{agent['nick']} has no model server. Pick one on the Team page.")
        return s

    def check(self, agent: dict) -> None:
        """OpenCode waits forever on a server that's off, so ask the server first."""
        from ...providers import ollama
        s = self.server(agent)
        kind = s.get("kind") or "ollama"
        r = ollama.probe(s["url"], kind, s.get("api_key") or "")
        if not r["ok"]:
            raise ValueError(r["error"])
        names = {m["name"] for m in r["models"]}
        if kind == "ollama" and agent["model"] not in names and f"{agent['model']}:latest" not in names:
            raise ValueError(f"{s['name']} doesn't have the model {agent['model']}.")

    def servers(self, agent: dict) -> list[str]:
        return [self.server(agent)["url"]]

    def model(self, agent: dict) -> str:
        return f"local/{agent['model']}"

    def providers(self, agent: dict) -> dict:
        s = self.server(agent)
        options = {"baseURL": s["url"].rstrip("/") + "/v1"}
        if s.get("api_key"):
            options["apiKey"] = "{env:SIDUS_LOCAL_KEY}"
        return {"local": {"npm": "@ai-sdk/openai-compatible", "name": s.get("name") or "Local", "options": options,
                          "models": {agent["model"]: {}}}}

    def secrets(self, agent: dict) -> dict:
        key = self.server(agent).get("api_key")
        return {"SIDUS_LOCAL_KEY": key} if key else {}


ADAPTER = Local()
