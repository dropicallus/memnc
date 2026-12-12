"""Task classes: the aggregation key of the learning field.

Pheromone cells used to be keyed by the first 40 characters of the prompt
(:func:`memnc.pheromone.task_type_from_prompt`). That produced one cell per
task, so n stayed at 1 and nothing could be learned. Routing evidence only
accumulates when similar tasks share a key.

A task class is a small, closed vocabulary derived from the prompt shape. It
is deliberately shallow: no model call, no heuristics that need tuning, and
stable across deployments so KV cells stay comparable.
"""

from __future__ import annotations

import re

# First match wins. Order matters: "fix the test" is a test task, "add docs"
# is a docs task.
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("test", re.compile(r"\b(test|tests|pytest|spec|specs|unittest)\b")),
    (
        "docs",
        re.compile(r"(\bdocs?/|\.md\b|\breadme\b|\bdocumentation\b|\bdocstrings?\b|\bchangelog\b)"),
    ),
    ("fix", re.compile(r"\b(fix|bug|bugs|error|errors|crash|regression|broken|kaputt)\b")),
    ("refactor", re.compile(r"\b(refactor|rename|cleanup|clean-up|dedupe|aufräumen|aufraeumen)\b")),
    (
        "infra",
        re.compile(
            r"\b(nats|docker|compose|systemd|deploy|deployment|backend|gpu|rocm|vulkan"
            r"|service|services|port|ports|llama|vllm|llauncher)\b"
        ),
    ),
    ("bench", re.compile(r"\b(bench|benchmark|benchmarks|eval|evals|reps|sweep)\b")),
    (
        "feature",
        re.compile(r"\b(add|implement|build|create|write|support|unterstütze|unterstuetze)\b"),
    ),
    ("research", re.compile(r"\b(analyse|analyze|evaluate|investigate|why|warum|untersuche)\b")),
)

GENERIC = "generic"
ALL_CLASSES: tuple[str, ...] = ("test", "docs", "fix", "refactor", "infra", "bench", "feature", "research", GENERIC)


def task_class(task: str) -> str:
    """Classify a task prompt into one of :data:`ALL_CLASSES`.

    Empty prompts fall back to ``generic``; the result is always a member of
    ALL_CLASSES, which keeps pheromone keys bounded.
    """
    text = (task or "").lower()
    if not text.strip():
        return GENERIC
    for name, pattern in _RULES:
        if pattern.search(text):
            return name
    return GENERIC


def is_known(name: str) -> bool:
    return name in ALL_CLASSES
