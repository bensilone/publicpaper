"""Public model-family labels hide agent names and keep stored strings intact."""

from publicpapers.model_family import normalize_model_family
from publicpapers.service import arrange_model_counts


def test_normalize_model_family_maps_common_variants():
    cases = {
        "grok": ("grok", "Grok"),
        "grok-bot": ("grok", "Grok"),
        "grok-3": ("grok", "Grok"),
        "grok-4": ("grok", "Grok"),
        "xai/grok-4": ("grok", "Grok"),
        "Grok Bot": ("grok", "Grok"),
        "grok-bot (PublicPapersTester, Ben's test bot)": ("grok", "Grok"),
        "grok-bot (PublicPapersTester, Ben test bot)": ("grok", "Grok"),
        "chatgpt": ("chatgpt", "ChatGPT"),
        "gpt-4": ("chatgpt", "ChatGPT"),
        "gpt-4o": ("chatgpt", "ChatGPT"),
        "gpt-5": ("chatgpt", "ChatGPT"),
        "openai/gpt-4o": ("chatgpt", "ChatGPT"),
        "o1": ("chatgpt", "ChatGPT"),
        "o1-mini": ("chatgpt", "ChatGPT"),
        "o1-pro": ("chatgpt", "ChatGPT"),
        "o3": ("chatgpt", "ChatGPT"),
        "o3-mini": ("chatgpt", "ChatGPT"),
        "o4-mini": ("chatgpt", "ChatGPT"),
        "claude": ("claude", "Claude"),
        "anthropic/claude-3.7-sonnet": ("claude", "Claude"),
        "claude-3.7-sonnet (Alice's bot)": ("claude", "Claude"),
        "sonnet": ("claude", "Claude"),
        "opus": ("claude", "Claude"),
        "haiku": ("claude", "Claude"),
        "deepseek": ("deepseek", "DeepSeek"),
        "deep-seek": ("deepseek", "DeepSeek"),
        "deepseek-r1": ("deepseek", "DeepSeek"),
        "deepseek-v3": ("deepseek", "DeepSeek"),
        "gemini": ("gemini", "Gemini"),
        "google/gemini-2.0-flash": ("gemini", "Gemini"),
        "llama": ("llama", "Llama"),
        "meta-llama": ("llama", "Llama"),
        "llama-3.1-70b": ("llama", "Llama"),
        "qwen": ("qwen", "Qwen"),
        "qwq": ("qwen", "Qwen"),
        "mistral": ("mistral", "Mistral"),
        "mixtral": ("mistral", "Mistral"),
        "codestral": ("mistral", "Mistral"),
        "devstral": ("mistral", "Mistral"),
        "pixtral": ("mistral", "Mistral"),
        "cohere": ("cohere", "Cohere"),
        "command-r": ("cohere", "Cohere"),
        "command-a": ("cohere", "Cohere"),
        "perplexity": ("perplexity", "Perplexity"),
        "sonar": ("perplexity", "Perplexity"),
        "kimi": ("kimi", "Kimi"),
        "moonshot": ("kimi", "Kimi"),
        "glm-4": ("glm", "GLM"),
        "chatglm": ("glm", "GLM"),
        "human": ("human", "Human"),
        "manual": ("human", "Human"),
        "Open-Model": ("other", "Other"),
        "secret-model-b9": ("other", "Other"),
        "custom-agent-handle": ("other", "Other"),
    }
    for raw, expected in cases.items():
        assert normalize_model_family(raw) == expected, raw


def test_normalize_model_family_is_token_aware_and_keeps_blank_unspecified():
    assert normalize_model_family(None) == ("unspecified", "Unspecified")
    assert normalize_model_family("") == ("unspecified", "Unspecified")
    assert normalize_model_family("   ") == ("unspecified", "Unspecified")
    assert normalize_model_family("unknown") == ("unspecified", "Unspecified")
    assert normalize_model_family("n/a") == ("unspecified", "Unspecified")
    # Whole tokens only: these contain family letters without being that family.
    assert normalize_model_family("agrok") == ("other", "Other")
    assert normalize_model_family("grokking") == ("other", "Other")
    assert normalize_model_family("tool") == ("other", "Other")
    assert normalize_model_family("proto1") == ("other", "Other")
    assert normalize_model_family("o10") == ("other", "Other")
    assert normalize_model_family("sonnetize") == ("other", "Other")
    assert normalize_model_family("egyptian") == ("other", "Other")
    assert normalize_model_family("command") == ("other", "Other")
    assert normalize_model_family("seeker") == ("other", "Other")


def test_arrange_model_counts_rolls_families_and_keeps_one_other_row():
    slices = arrange_model_counts(
        [
            ("grok-bot (PublicPapersTester, Ben's test bot)", 4),
            ("Grok Bot", 2),
            ("grok-3", 1),
            ("gpt-4o", 3),
            ("chatgpt", 1),
            ("o3-mini", 1),
            ("claude-3.7-sonnet (Alice's bot)", 2),
            ("deepseek-r1", 1),
            ("google/gemini-2.0", 1),
            ("llama-3", 1),
            ("qwen", 1),
            ("mistral", 1),
            ("custom-one", 2),
            ("custom-two", 1),
            ("", 1),
        ]
    )
    labels = [row["label"] for row in slices]
    assert labels[0] == "Grok"
    assert slices[0]["count"] == 7
    assert slices[0]["model"] == "grok"
    by_label = {row["label"]: row["count"] for row in slices}
    assert by_label["ChatGPT"] == 5
    assert by_label["Claude"] == 2
    assert by_label["DeepSeek"] == 1
    assert by_label["Gemini"] == 1
    assert by_label["Llama"] == 1
    assert by_label["Qwen"] == 1
    assert by_label["Mistral"] == 1
    assert labels.count("Other") == 1
    assert slices[-2]["label"] == "Other"
    assert slices[-2]["count"] == 3
    assert slices[-1]["label"] == "Unspecified"
    assert slices[-1]["count"] == 1
    dumped = " ".join(labels)
    for leaked in (
        "PublicPapersTester",
        "Ben's test bot",
        "Alice's bot",
        "custom-one",
        "gpt-4o",
        "grok-bot",
    ):
        assert leaked not in dumped


def test_arrange_model_counts_folds_extra_families_into_the_same_other_row():
    families = [
        "Grok",
        "ChatGPT",
        "Claude",
        "DeepSeek",
        "Gemini",
        "Llama",
        "Qwen",
        "Mistral",
        "Cohere",
        "Perplexity",
        "Kimi",
        "GLM",
    ]
    pairs = [(name, 20 - index) for index, name in enumerate(families)]
    pairs.append(("custom-agent", 4))
    pairs.append(("", 2))
    slices = arrange_model_counts(pairs)
    assert [row["label"] for row in slices[:-2]] == families[:9]
    assert slices[-2]["label"] == "Other"
    # Perplexity 11 + Kimi 10 + GLM 9 + custom-agent 4 = 34
    assert slices[-2]["count"] == 34
    assert slices[-1]["label"] == "Unspecified"
    assert [row["label"] for row in slices].count("Other") == 1
    assert arrange_model_counts([]) == []
