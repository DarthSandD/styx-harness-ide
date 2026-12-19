"""Next-prompt ghost suggestions, shared by desktop and TUI.

After a finished turn the empty composer shows a dim predicted
next prompt. It is display-only: Tab/Right accepts it into the
composer, nothing ever auto-submits it. Live providers predict
through the configured model route; the mock provider (and any
live-route failure) uses a small deterministic local heuristic
based on the last exchange. Suggestion generation is read-only:
it never mutates the session or the conversation.
"""

# Providers whose complete() is a real model call. Anything else
# (notably the mock, whose complete() consumes a scripted entry)
# must never be asked to predict.
LIVE_PROVIDERS = ("styx_router", "openai_compatible", "anthropic")

PREDICT_SYSTEM_PROMPT = (
    "Predict the user's likely next prompt in this "
    "coding session. Output ONLY that prompt: one line, "
    "at most 140 characters, no quotes, no explanation.")


def local_suggestion(user_text: str, assistant_text: str) -> str:
    """Deterministic next-prompt heuristic for the mock provider
    and as the fallback when a live route cannot answer."""
    assistant = assistant_text.lower()
    user = user_text.lower()
    if "error" in assistant or ("test" in assistant
                                 and "fail" in assistant):
        return "Fix the failing tests and rerun them"
    if any(word in user for word in ("create", "write", "add")):
        return "Run the tests and show me the result"
    if "fix" in user:
        return "Verify the fix and check for similar bugs nearby"
    if any(word in user for word in ("explain", "what", "how")):
        return "Show me the relevant code"
    return "Continue with the next step and verify it works"


def sanitize_suggestion(text) -> str:
    """One line, no surrounding quotes, at most 140 characters."""
    if not isinstance(text, str):
        return ""
    lines = text.splitlines()
    line = lines[0].strip() if lines else ""
    while len(line) >= 2 and line[0] == line[-1] \
            and line[0] in "\"'\u201c\u201d":
        line = line[1:-1].strip()
    return line[:140].rstrip()


def predict_messages(user_text: str, assistant_text: str) -> list:
    """Messages asking a model to predict the next prompt."""
    return [
        {"role": "system", "content": PREDICT_SYSTEM_PROMPT},
        {"role": "user", "content":
         "Last user prompt:\n%s\n\nLast assistant reply:\n%s"
         % (user_text, assistant_text)},
    ]


def suggest_next_prompt(provider, user_text: str,
                        assistant_text: str, on_error=None):
    """(suggestion, source) for the last completed exchange.

    ``provider`` is a live provider object, or None to use the
    local heuristic directly (mock route, or no route). A model
    failure or an empty/unusable model reply falls back to the
    local heuristic; ``on_error``, when given, receives the
    exception so the caller can report it (redacted) without the
    fallback hiding that the model route failed.
    """
    local = local_suggestion(user_text, assistant_text)
    if provider is None:
        return local, "local"
    try:
        turn = provider.complete(
            predict_messages(user_text, assistant_text), [])
        raw = turn if isinstance(turn, str) else (
            turn.get("text", "") if isinstance(turn, dict)
            else getattr(turn, "text", ""))
        suggestion = sanitize_suggestion(raw)
        if not suggestion:
            raise ValueError("model returned an empty suggestion")
        return suggestion, "model"
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
        return local, "local"
