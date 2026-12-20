"""Gemini CLI. Not built yet: it needs command(), live(), session() and usage(), as in codex.py."""
from __future__ import annotations

from .base import Adapter


class Gemini(Adapter):
    id = cli = "gemini"
    label = "Gemini CLI"
    provider = "google"
    sort = 60
    stub = True
    note = "Not available yet."

    def check(self, agent: dict) -> None:
        raise ValueError("The Gemini CLI adapter isn't built yet.")


ADAPTER = Gemini()
