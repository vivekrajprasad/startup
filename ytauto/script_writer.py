"""Step 1: pick a topic, research it and write a structured script with Claude."""

from __future__ import annotations

import logging

import anthropic
import pydantic

from .common import Config, PipelineError, Script

log = logging.getLogger(__name__)

WORDS_PER_MINUTE = 150
MAX_RESUMES = 5
# If the model declines a request, let the API retry it on a fallback model.
FALLBACK = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}


def _check(response) -> None:
    if response.stop_reason == "refusal":
        raise PipelineError("Claude declined to write about this topic; try another one")
    if response.stop_reason != "end_turn":
        raise PipelineError(f"Claude returned no usable output ({response.stop_reason}); try again")


def _research(client: anthropic.Anthropic, cfg: Config, brief: str) -> str:
    messages = [
        {
            "role": "user",
            "content": f"{brief}\n\nResearch this video using web search. If no topic is given, "
            "choose one specific topic first. Return concise notes: the chosen topic, the angle, "
            "and 8-15 verified facts, each followed by the full URL of its source. Leave out "
            "anything you could not verify.",
        }
    ]
    extra = {}
    for _ in range(MAX_RESUMES + 1):
        with client.beta.messages.stream(
            model=cfg.script.model,
            max_tokens=64000,
            output_config={"effort": cfg.script.effort},
            tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": 8}],
            messages=messages,
            **FALLBACK,
            **extra,
        ) as stream:
            response = stream.get_final_message()
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})
        if response.container:
            extra["container"] = response.container.id
    _check(response)
    return "".join(b.text for b in response.content if b.type == "text")


def write_script(cfg: Config, topic: str | None, past_titles: list[str]) -> Script:
    ch = cfg.channel
    short = cfg.video.format == "short"
    minutes = cfg.script.short_seconds / 60 if short else cfg.script.minutes
    words = round(minutes * WORDS_PER_MINUTE)

    brief = (
        f"Channel niche: {ch.niche}\nAudience: {ch.audience}\nTone: {ch.tone}\n"
        f"Language: {ch.language}\nTopic: {topic or 'none given - pick one that fits the niche'}"
    )
    if past_titles:
        brief += "\nAlready published, do not repeat:\n" + "\n".join(
            f"- {t}" for t in past_titles[-100:]
        )

    client = anthropic.Anthropic()
    try:
        notes = _research(client, cfg, brief) if cfg.script.research else ""
        prompt = (
            f"{brief}\n\n<research_notes>\n{notes or 'none'}\n</research_notes>\n\n"
            f"Write the script for a {'vertical YouTube Short' if short else 'YouTube video'} "
            f"of about {words} spoken words in total, split into "
            f"{'3-5' if short else 'scenes of 60-120 words each, at least 4'} scenes. "
            "Open with a hook in the first sentence, give each scene one clear idea, and end "
            "with a short call to action. Take specific facts (names, dates, numbers, quotes) "
            "only from the research notes; without notes, stay with well-established facts and "
            "do not state exact figures. Write everything except visual_queries in "
            f"{ch.language}. Make it original commentary, not a summary of one source."
        )
        with client.beta.messages.stream(
            model=cfg.script.model,
            max_tokens=64000,
            output_config={"effort": cfg.script.effort},
            output_format=Script,
            messages=[{"role": "user", "content": prompt}],
            **FALLBACK,
        ) as stream:
            response = stream.get_final_message()
        _check(response)
        script = response.parsed_output
    except anthropic.AuthenticationError:
        raise PipelineError("Claude rejected the credentials; check ANTHROPIC_API_KEY") from None
    except anthropic.RateLimitError:
        raise PipelineError("Claude API is rate limited; try again later") from None
    except anthropic.APIStatusError as e:
        raise PipelineError(f"Claude API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise PipelineError(f"Could not reach the Claude API: {e}") from e
    except pydantic.ValidationError as e:
        raise PipelineError(f"Claude returned a malformed script; try again ({e})") from e
    except TypeError as e:  # the SDK raises this when it finds no credentials at all
        if "authentication" not in str(e):
            raise
        raise PipelineError("No Claude credentials found; set ANTHROPIC_API_KEY") from None

    if script is None:
        raise PipelineError("Claude returned an empty script; try again")
    # Keep only links that really came out of the research, never invented ones.
    script.sources = [url for url in script.sources if url.startswith("http") and url in notes]
    return validate_script(script)


def validate_script(script: Script) -> Script:
    script.scenes = [s for s in script.scenes if s.narration.strip()]
    if not script.scenes:
        raise PipelineError("The script has no narration")
    if not script.title.strip():
        raise PipelineError("The script has no title")
    return script
