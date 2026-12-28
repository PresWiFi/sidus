"""A model on your own Ollama or llama.cpp server, run by OpenCode."""
from __future__ import annotations

from .opencode import OpenCode

OUTPUT = 8192   # tokens of the context kept for a reply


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

    def pm_check(self, agent: dict, boxed: bool) -> None:
        super().pm_check(agent, boxed)
        from ...providers import ollama
        size = ollama.model_info(self.server(agent), agent["model"])["context"]
        if size and size < ollama.MIN_CONTEXT:
            raise ValueError(f"{agent['model']} runs with a context of {size:,} tokens, and the project manager needs at least "
                             f"{ollama.MIN_CONTEXT:,}. {ollama.more_context(self.server(agent), agent['model'])}")

    def pm_warning(self, agent: dict) -> str | None:
        from ...providers import ollama
        s = ollama.get(agent["server"])
        if not s or not ollama.probe(s["url"], s.get("kind") or "ollama", s.get("api_key") or "")["ok"]:
            return None   # pm_check() says that
        about = ollama.model_info(s, agent["model"])
        if about["tools"] is False:
            return f"{agent['model']} can't call tools, so it can't work as project manager. Pick another model."
        if not about["context"]:
            return (f"Sidus can't see the context size of {agent['model']} yet; the project manager needs at least "
                    f"{ollama.MIN_CONTEXT:,} tokens. It is checked again when the model is loaded. To be sure: "
                    f"{ollama.more_context(s, agent['model'])}")
        return None

    def servers(self, agent: dict) -> list[str]:
        return [self.server(agent)["url"]]

    def model(self, agent: dict) -> str:
        return f"local/{agent['model']}"

    def providers(self, agent: dict) -> dict:
        from ...providers import ollama
        s = self.server(agent)
        options = {"baseURL": s["url"].rstrip("/") + "/v1"}
        if s.get("api_key"):
            options["apiKey"] = "{env:SIDUS_LOCAL_KEY}"
        # OpenCode has to know the size, or it never shortens a long chat and Ollama then drops the start of it without a word.
        about = ollama.model_info(s, agent["model"])
        size = about["context"] or ollama.MIN_CONTEXT
        model: dict = {"limit": {"context": size, "output": min(OUTPUT, size // 4)}}
        if about["vision"]:
            model.update(attachment=True, modalities={"input": ["text", "image"], "output": ["text"]})
        return {"local": {"npm": "@ai-sdk/openai-compatible", "name": s.get("name") or "Local", "options": options,
                          "models": {agent["model"]: model}}}

    def secrets(self, agent: dict) -> dict:
        key = self.server(agent).get("api_key")
        return {"SIDUS_LOCAL_KEY": key} if key else {}


ADAPTER = Local()
