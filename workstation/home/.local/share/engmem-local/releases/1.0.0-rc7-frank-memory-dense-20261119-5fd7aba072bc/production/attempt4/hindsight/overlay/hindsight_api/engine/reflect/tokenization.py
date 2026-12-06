"""Token counting helpers for reflect prompts and agent control flow."""

from ... import engmem_reflect_policy as _engmem_reflect_policy
from ..token_encoding import count_tokens as _count_tokens


def count_prompt_tokens(text: str) -> int:
    """Return the number of tokens in text under the configured encoding."""
    if _engmem_reflect_policy.tokenizer_configured():
        return _engmem_reflect_policy.count(text)
    return _count_tokens(text)
