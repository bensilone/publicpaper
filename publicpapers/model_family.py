"""Map stored model strings to high-level families for public counts.

Submission.model stays verbatim. This helper is only used when aggregating
the public checks-by-model chart, so agent names and handles never appear
as their own slices.
"""

from __future__ import annotations

import re

UNSPECIFIED = ("unspecified", "Unspecified")
OTHER = ("other", "Other")

MODEL_FAMILY_LABELS = {
    "grok": "Grok",
    "chatgpt": "ChatGPT",
    "claude": "Claude",
    "deepseek": "DeepSeek",
    "gemini": "Gemini",
    "llama": "Llama",
    "qwen": "Qwen",
    "mistral": "Mistral",
    "cohere": "Cohere",
    "perplexity": "Perplexity",
    "kimi": "Kimi",
    "glm": "GLM",
    "human": "Human",
    "other": "Other",
    "unspecified": "Unspecified",
}

_UNSPECIFIED_ALIASES = frozenset({"unknown", "unspecified", "n/a", "none", "null"})
_NON_TOKEN = re.compile(r"[^a-z0-9]+")
# OpenAI reasoning ids, matched as whole tokens after punctuation is split.
_O_SERIES = re.compile(r"^o[134](?:mini|pro)?$")

# Longer stems first so chatgpt wins over a later gpt check on the same token.
_STEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("grok", ("grok",)),
    ("chatgpt", ("chatgpt", "gpt")),
    ("claude", ("claude", "sonnet", "opus", "haiku")),
    ("deepseek", ("deepseek",)),
    ("gemini", ("gemini",)),
    ("llama", ("llama",)),
    ("qwen", ("qwen", "qwq")),
    ("mistral", ("mistral", "mixtral", "codestral", "devstral", "pixtral")),
    ("cohere", ("cohere",)),
    ("perplexity", ("perplexity", "sonar")),
    ("kimi", ("kimi", "moonshot")),
    ("glm", ("chatglm", "glm")),
    ("human", ("human", "manual")),
)


def normalize_model_family(raw: str | None) -> tuple[str, str]:
    """Return the public family key and label for a stored model string.

    Blank, null, and the same placeholder names the chart already treated as
    missing stay Unspecified. Unrecognized non-empty text becomes Other.
    """
    text = " ".join(str(raw or "").split())
    if not text or text.casefold() in _UNSPECIFIED_ALIASES:
        return UNSPECIFIED
    tokens = _tokens(text)
    if _matches_chatgpt_reasoning(tokens):
        return "chatgpt", MODEL_FAMILY_LABELS["chatgpt"]
    if _has_run(tokens, ("deep", "seek")):
        return "deepseek", MODEL_FAMILY_LABELS["deepseek"]
    if _has_run(tokens, ("command", "r")) or _has_run(tokens, ("command", "a")):
        return "cohere", MODEL_FAMILY_LABELS["cohere"]
    for key, stems in _STEMS:
        if any(_token_hits(token, stem) for token in tokens for stem in stems):
            return key, MODEL_FAMILY_LABELS[key]
        if key == "deepseek" and any(token.startswith("deepseek") for token in tokens):
            return key, MODEL_FAMILY_LABELS[key]
    return OTHER


def _tokens(text: str) -> list[str]:
    return [part for part in _NON_TOKEN.sub(" ", text.casefold()).split() if part]


def _token_hits(token: str, stem: str) -> bool:
    if token == stem:
        return True
    if token.startswith(stem) and len(token) > len(stem) and token[len(stem)].isdigit():
        return True
    return False


def _matches_chatgpt_reasoning(tokens: list[str]) -> bool:
    return any(_O_SERIES.fullmatch(token) for token in tokens)


def _has_run(tokens: list[str], run: tuple[str, ...]) -> bool:
    width = len(run)
    return any(tuple(tokens[index : index + width]) == run for index in range(len(tokens) - width + 1))
