"""How long a llama.cpp chat's sections are. The chat's section length from Settings is an upper bound (0: none);
within it, the sections are as long as one request takes: the server's request size, the video's share of its
context, and what the model card allows. A video that fits whole goes whole. The length depends only on the video,
the server and the model, so a description stopped and sent again continues with the same sections."""

from __future__ import annotations

import base64
import math
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..llm.client import EventHandler
from ..llm.models import llama_cpp_props
from ..request_control import RequestCancelled, RequestControl
from ..storage.session_store import VideoSession
from .section_cuts import cut_part

# llama-server takes at most 100 MiB per request: cpp-httplib's CPPHTTPLIB_PAYLOAD_MAX_LENGTH, which it keeps. A
# larger request fails with HTTP 413.
REQUEST_LIMIT = 100 * 1024 * 1024
# The video goes as base64, which takes 4 bytes for 3. Of the rest, a share is kept for the text and a sound track,
# and for parts that take more bytes per second than the sample.
SIZE_SHARE = 0.7
# The video's share of the context. The rest holds the system prompt, the section's transcript, the descriptions of
# all sections before, which grow with each section, the reasoning, zoomed frames from tool rounds and the answer:
# Qwen 3.5 thinks 15,000 characters and more, and a zoomed frame takes hundreds of tokens.
CONTEXT_SHARE = 0.5
# The sample is taken from the middle of the video, where an intro or a black start does not make it too small.
SAMPLE_SECONDS = 10.0
# Without a measurement, a length is not known to fit the context; a minute fitted every model tried.
UNMEASURED_SECONDS = 60
SHORTEST = 10
# What model cards allow, by a part of the model file's name, as (part, video seconds, sound seconds): Gemma 4 takes
# video up to 60 seconds and sound up to 30.
MODEL_CARD_LIMITS = (("gemma-4", 60, 30), ("gemma4", 60, 30))
MEASURING = "Measuring how much of the video fits in one request"


def section_length(duration: float, *, cap: int, bytes_per_second: float, context: int, tokens_per_second: float,
                   model: str, hears: bool, whole_bytes: int = 0) -> int:
    """The section length in seconds for a video of duration seconds, or 0 for the whole video. cap is the
    chat's upper bound, 0 for none; bytes_per_second and tokens_per_second are the measured sample's, 0 if
    unknown; context is the server's, model the name of its model file. whole_bytes is the size of the video as
    the chat stores it, already as base64: sent whole, it goes as it is, not encoded anew like the sample and the
    sections, so a video too large for one request is split even where its length would fit."""
    limits = [float(cap)] if cap > 0 else []
    if bytes_per_second > 0:
        limits.append(REQUEST_LIMIT * SIZE_SHARE * 3 / 4 / bytes_per_second)
    limits.append(context * CONTEXT_SHARE / tokens_per_second if context > 0 and tokens_per_second > 0
                  else UNMEASURED_SECONDS)
    name = model.casefold()
    limits += [sound if hears else video for part, video, sound in MODEL_CARD_LIMITS if part in name]
    longest = min(limits)
    if duration <= longest:
        if whole_bytes <= REQUEST_LIMIT * SIZE_SHARE:
            return 0
        # Shorter than the video, so it is split, into two sections at least.
        longest = min(longest, math.ceil(duration) - 1)
    return max(SHORTEST, int(longest))


def measure(client: Any, session: VideoSession, duration: float, control: RequestControl | None = None,
            on_event: EventHandler | None = None) -> tuple[float, float]:
    """Bytes and tokens per second of a sample from the video's middle, cut as sections are cut. The sample goes
    with a one-token answer and no thinking; its tokens are those beyond the same request with the text alone."""
    if on_event:
        on_event("measure", MEASURING)
    length = min(SAMPLE_SECONDS, duration)
    start = max(0.0, (duration - length) / 2)
    with tempfile.TemporaryDirectory() as folder:
        sample = Path(folder) / "sample.mp4"
        cut_part(session, start, start + length, sample, control, "the sample")
        data = sample.read_bytes()
    text = {"type": "text", "text": "."}
    video = {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + base64.b64encode(data).decode()}}
    bare = replace(session, tools=[])
    # Without the server's prompt cache: sent again, the sample would come from it, and if its tokens counted only
    # the new ones, a second of video would seem to take fewer.
    options = {"max_tokens": 1, "chat_template_kwargs": {"enable_thinking": False}, "cache_prompt": False}

    def tokens(content: list[dict[str, Any]]) -> int:
        turn = client.run_turn(bare, [{"role": "user", "content": content}], lambda *_: None, None, options,
                               max_tool_rounds=0)
        return turn.completion.prompt_tokens

    return len(data) / length, max(tokens([video, text]) - tokens([text]), 0) / length


def with_section_length(client: Any, session: VideoSession, duration: float, url: str, *, hears: bool,
                        model_name: str = "", control: RequestControl | None = None,
                        on_event: EventHandler | None = None) -> VideoSession:
    """session with the section length for this request, see section_length. Sections already described for
    the same model keep their length, without a measurement, so they are continued. A failed measurement leaves
    the length to the cap and UNMEASURED_SECONDS rather than failing the request. model_name is the model the
    server says it runs, as in sections.progress_key."""
    key = (session.sections or {}).get("key") or {}
    stored = int(key.get("seconds") or 0)
    if ((session.sections or {}).get("sections") and stored > 0 and key.get("model") == (model_name or session.model)
            and (session.section_seconds <= 0 or stored <= session.section_seconds)):
        return replace(session, section_seconds=stored)
    props = llama_cpp_props(url)
    try:
        bytes_per_second, tokens_per_second = measure(client, session, duration, control, on_event)
    except RequestCancelled:
        raise
    except Exception:
        bytes_per_second, tokens_per_second = 0.0, 0.0
    if not bytes_per_second:
        bytes_per_second = Path(session.source_path).stat().st_size / duration \
            if Path(session.source_path).is_file() and duration else 0.0
    context = int((props.get("default_generation_settings") or {}).get("n_ctx") or 0)
    stored = session.data_url_path
    seconds = section_length(duration, cap=session.section_seconds, bytes_per_second=bytes_per_second,
                             context=context, tokens_per_second=tokens_per_second,
                             model=str(props.get("model_path") or session.model), hears=hears,
                             whole_bytes=stored.stat().st_size if stored.is_file() else 0)
    if on_event:
        # Shown, so a run tells whether the server's count of tokens is plausible.
        measured = (f"{tokens_per_second:.0f} tokens and {bytes_per_second / 1024 / 1024:.2f} MiB per second, "
                    f"context {context or 'unknown'}" if tokens_per_second else "measurement failed")
        on_event("measure", f"{measured}: " + (f"sections of at most {seconds} s" if seconds
                                               else "the whole video in one request"))
    return replace(session, section_seconds=seconds)
