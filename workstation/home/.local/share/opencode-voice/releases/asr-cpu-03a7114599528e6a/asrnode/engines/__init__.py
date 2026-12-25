"""Engines by name. Imports are lazy: each engine pulls in its own libraries."""
from __future__ import annotations

from typing import Any

from .base import Engine, EngineOOM, Result  # noqa: F401

REGISTRY = {
    "fake": ("asrnode.engines.fake", "FakeEngine"),
    "qwen3-asr": ("asrnode.engines.qwen3", "Qwen3AsrEngine"),
    "firered2-aed": ("asrnode.engines.firered2", "FireRed2AedEngine"),
    "sherpa-transducer": ("asrnode.engines.sherpa", "SherpaTransducerEngine"),
}


def create(name: str, **kwargs: Any) -> Engine:
    import importlib

    module, cls = REGISTRY[name]
    return getattr(importlib.import_module(module), cls)(**kwargs)


def is_streaming(name: str) -> bool:
    """Whether an engine gives live partials, known without loading a model."""
    import importlib

    module, cls = REGISTRY[name]
    return bool(getattr(importlib.import_module(module), cls).streaming)
