"""What the radar reads every hour.

kind:
- "feed": RSS/Atom; every new entry is a news item. `match` (a regex) keeps only matching
  entries of a general blog.
- "openrouter_models": OpenRouter's public model list (no key): a new model is a news item,
  the number of free models goes to the OpenRouter card.
- "limits_page": a provider's rate-limit page as markdown/text. A change of its text is a news
  item and marks the service card; `parse: "md_table"` also reads the RPM/RPD/TPM/TPD table.

All addresses were checked on 2026-12-04. A source that keeps failing is retried less often
(1 h, 2 h, 4 h … up to a day) and shown as failing in the app; nothing else depends on it.
"""

from __future__ import annotations

AI_WORDS = (r"\b(AI|LLM|GPT|Gemini|Gemma|Claude|Llama|Qwen|DeepSeek|Mistral|model|models|inference|"
            r"API|agent|agents|token|tokens|Workers AI|AI Gateway|Copilot|GitHub Models)\b")

SOURCES: list[dict] = [
    # --- news ---
    {"id": "openai", "name": "OpenAI", "kind": "feed", "url": "https://openai.com/news/rss.xml", "service": "openai"},
    {"id": "google-ai", "name": "Google AI", "kind": "feed", "url": "https://blog.google/technology/ai/rss/", "service": "gemini"},
    {"id": "google-dev", "name": "Google for Developers", "kind": "feed",
     "url": "https://developers.googleblog.com/feeds/posts/default", "match": AI_WORDS, "service": "gemini"},
    {"id": "deepmind", "name": "Google DeepMind", "kind": "feed", "url": "https://deepmind.google/blog/rss.xml", "service": "gemini"},
    {"id": "mistral", "name": "Mistral", "kind": "feed", "url": "https://mistral.ai/rss.xml", "service": "mistral"},
    {"id": "together", "name": "Together AI", "kind": "feed", "url": "https://www.together.ai/blog/rss.xml", "service": "together"},
    {"id": "huggingface", "name": "Hugging Face", "kind": "feed", "url": "https://huggingface.co/blog/feed.xml", "service": "huggingface"},
    {"id": "cloudflare", "name": "Cloudflare changelog", "kind": "feed",
     "url": "https://developers.cloudflare.com/changelog/rss/index.xml", "match": r"\b(Workers AI|AI Gateway|AI Search|Agents|LLM|model)", "service": "cloudflare"},
    {"id": "github", "name": "GitHub changelog", "kind": "feed", "url": "https://github.blog/changelog/feed/",
     "match": r"\b(GitHub Models|Copilot|model|models|AI)\b", "service": "github-models"},
    {"id": "simonw", "name": "Simon Willison", "kind": "feed", "url": "https://simonwillison.net/atom/everything/", "match": AI_WORDS},
    # --- models ---
    {"id": "openrouter-models", "name": "OpenRouter: модели", "kind": "openrouter_models",
     "url": "https://openrouter.ai/api/v1/models", "service": "openrouter"},
    # --- limit pages (text versions: stable to compare) ---
    {"id": "groq-limits", "name": "Groq: лимиты", "kind": "limits_page", "parse": "md_table",
     "url": "https://console.groq.com/docs/rate-limits.md", "service": "groq"},
    {"id": "gemini-limits", "name": "Gemini API: лимиты", "kind": "limits_page",
     "url": "https://ai.google.dev/gemini-api/docs/rate-limits.md.txt", "service": "gemini"},
    {"id": "openrouter-limits", "name": "OpenRouter: лимиты", "kind": "limits_page",
     "url": "https://openrouter.ai/docs/api_reference/limits.md", "service": "openrouter"},
]

# words in a title or summary -> a tag the news filters use
TAGS: list[tuple[str, str]] = [
    ("models", r"\b(introduc\w*|launch\w*|releas\w*|new model|now available|open[- ]weights?|GPT-\d|Gemini \d|Claude|Llama \d|Qwen\d?|DeepSeek|Mistral \w+|Gemma \d)\b"),
    ("pricing", r"(\bpric\w*|\bcost\w*|\bcheaper\b|\bcredits?\b|\$\d)"),
    ("limits", r"\b(rate[- ]limits?|quotas?|limits?|RPM|RPD|TPM|tokens per)\b"),
    ("free", r"\b(free|free tier|no cost|бесплатн\w*)\b"),
    ("api", r"\b(API|SDK|endpoints?|Responses API|batch)\b"),
]
