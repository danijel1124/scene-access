import json
import subprocess
from dataclasses import replace
from pathlib import Path

import imageio_ffmpeg

from sceneaccess.llm.client import Completion, Turn
from sceneaccess.llm.models import llama_cpp_props
from sceneaccess.pipeline import answering, section_length
from sceneaccess.pipeline.section_length import (
    MEASURING,
    REQUEST_LIMIT,
    UNMEASURED_SECONDS,
    measure,
    with_section_length,
)
from sceneaccess.providers import LLAMA_CPP, OPENROUTER
from sceneaccess.settings.config import AppConfig
from sceneaccess.storage.session_store import TRANSCRIBE_OFF, VideoSessionStore

MIB = 1024 * 1024


def length(duration, *, cap=0, bytes_per_second=0.1 * MIB, context=65536, tokens_per_second=100.0,
           model="qwen.gguf", hears=False, whole_bytes=0, sharp_seconds=0.0):
    return section_length.section_length(duration, cap=cap, bytes_per_second=bytes_per_second, context=context,
                                         tokens_per_second=tokens_per_second, model=model, hears=hears,
                                         whole_bytes=whole_bytes, sharp_seconds=sharp_seconds)


def test_a_video_that_fits_one_request_goes_whole():
    # Half of 65,536 tokens at 100 tokens per second: 327 seconds.
    assert length(300) == 0
    assert length(400) == 327


def test_a_section_fits_the_servers_request_limit_once_sent_as_base64():
    # 70 % of 100 MiB, as base64, at 0.5 MiB per second: 105 seconds, below what the context allows.
    seconds = length(713, bytes_per_second=0.5 * MIB)
    assert seconds == 105
    assert seconds * 0.5 * MIB * 4 / 3 < REQUEST_LIMIT


def test_the_chats_section_length_is_an_upper_bound():
    assert length(713, cap=180) == 180
    # A video no longer than the bound and fitting the request goes whole, as before.
    assert length(170, cap=180) == 0


def test_a_video_short_enough_but_stored_too_large_for_one_request_is_split():
    # Sent whole, the stored video goes as it is, not encoded anew like the small sample.
    assert length(300, whole_bytes=int(REQUEST_LIMIT * 0.8)) == 299
    assert length(300, whole_bytes=10 * MIB) == 0


def test_prepare_has_a_llama_cpp_chats_first_question_measured_but_no_openrouter_chats(tmp_path, monkeypatch):
    class Catalog:
        def model_ids(self): return ["served.gguf"]
        def hears_audio(self, model): return False

    asked = []

    def chosen(client, session, duration, url, **kw):
        asked.append({"duration": duration, "url": url, **kw})
        return replace(session, section_seconds=30)

    monkeypatch.setattr(answering, "llama_cpp_catalog", lambda url: Catalog())
    monkeypatch.setattr(answering, "video_duration", lambda session: 60.0)
    monkeypatch.setattr(answering, "with_section_length", chosen)
    url = "http://h:8080/v1/chat/completions"
    config = AppConfig(llama_cpp_url=url, provider=LLAMA_CPP)
    session = replace(_session(tmp_path), provider=LLAMA_CPP, transcribe=TRANSCRIBE_OFF)
    steps = []
    request = answering.prepare(config, Catalog(), session, "Describe it.", initial=True, openrouter_key=None,
                                on_event=lambda *step: steps.append(step))
    assert request.sectioned and request.session.section_seconds == 30 and request.served_model == "served.gguf"
    [call] = asked
    assert call["duration"] == 60.0 and call["url"] == url and call["model_name"] == "served.gguf"
    assert call["hears"] is False and call["on_event"] is not None
    asked.clear()
    openrouter = replace(session, provider=OPENROUTER, model="some/model")
    request = answering.prepare(replace(config, api_key="key"), Catalog(), openrouter, "Describe it.", initial=True,
                                openrouter_key="key")
    assert not request.sectioned and asked == []


def test_gemma_4_gets_what_its_model_card_allows_and_less_with_sound():
    assert length(85, model=r"D:\llm\models\gemma-4-E4B-it-Q8_0.gguf") == 60
    assert length(85, model=r"D:\llm\models\gemma-4-E4B-it-Q8_0.gguf", hears=True) == 30
    assert length(50, model="gemma-4-12b.gguf") == 0


def test_without_a_measurement_a_section_is_at_most_a_minute():
    assert length(300, tokens_per_second=0.0) == UNMEASURED_SECONDS
    assert length(300, context=0) == UNMEASURED_SECONDS
    # Very many tokens per second never make a section shorter than ten seconds.
    assert length(300, tokens_per_second=100000.0) == section_length.SHORTEST


def _video(path: Path, seconds: int) -> Path:
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi", "-i",
                    f"testsrc=duration={seconds}:size=160x120:rate=10", "-pix_fmt", "yuv420p", "-y", str(path)],
                   check=True)
    return path


def _session(tmp_path: Path, seconds: int = 0, **fields):
    store = VideoSessionStore(tmp_path / "data")
    video = _video(tmp_path / "v.mp4", 30)
    return store.create_session(owner_id="o", source_path=video, title="T", model="m", initial_question="Describe it.",
                                section_seconds=seconds, **fields)


class Server:
    """Answers with prompt tokens: 20 for the text, and for the videos in turn those given, by default 50 per
    second of the 10-second and the 30-second sample, so no budget."""
    def __init__(self, video_tokens=(500, 1500)):
        self.requests = []
        self.video_tokens = list(video_tokens)

    def run_turn(self, session, messages, run_tool, on_event=None, routing=None, **kwargs):
        self.requests.append({"messages": messages, "routing": routing, "tools": session.tools, **kwargs})
        video = any(part.get("type") == "video_url" for part in messages[0]["content"])
        return Turn(entries=[], completion=Completion("", "m", 20 + (self.video_tokens.pop(0) if video else 0),
                                                      None, None))


def test_the_samples_are_cut_like_a_section_with_a_one_token_answer_and_no_thinking(tmp_path):
    session = _session(tmp_path)
    server, steps = Server(), []
    bytes_per_second, tokens_per_second, sharp = measure(server, session, 30.0,
                                                         on_event=lambda *step: steps.append(step))
    assert steps == [("measure", MEASURING)]
    assert tokens_per_second == 50.0 and bytes_per_second > 0 and sharp == 0.0
    text_alone, short, long = server.requests
    assert [part["type"] for part in text_alone["messages"][0]["content"]] == ["text"]
    assert short["messages"][0]["content"][0]["type"] == long["messages"][0]["content"][0]["type"] == "video_url"
    assert len(long["messages"][0]["content"][0]["video_url"]["url"]) > len(
        short["messages"][0]["content"][0]["video_url"]["url"])
    for request in server.requests:
        assert request["routing"] == {"max_tokens": 1, "chat_template_kwargs": {"enable_thinking": False},
                                      "cache_prompt": False}
        assert request["tools"] == [] and request["max_tool_rounds"] == 0
    # Nothing of the sample stays beside the chat.
    assert not [path for path in session.directory.iterdir() if "sample" in path.name]


def test_a_long_sample_that_takes_hardly_more_tokens_shows_how_long_pictures_stay_full_size(tmp_path):
    # As Qwen 3.5 on llama.cpp: 50 tokens per second at full size, but 600 for the 30 seconds, smaller pictures.
    session = _session(tmp_path)
    assert measure(Server((500, 600)), session, 30.0)[2] == 12.0


def test_no_long_sample_where_the_other_limits_allow_less_than_twice_the_short_one(tmp_path):
    # As Gemma 4 with sound, at most 30 seconds by its model card: only the text and the short sample are sent.
    server = Server()
    assert measure(server, _session(tmp_path), 30.0, bound=lambda _bytes, _tokens: 19.0)[2] == 0.0
    assert len(server.requests) == 2


def test_sections_stay_short_enough_for_full_size_pictures():
    assert length(713, sharp_seconds=29.8) == 29
    assert length(20, sharp_seconds=29.8) == 0


def test_the_length_comes_from_the_measurement_and_the_servers_context(tmp_path, monkeypatch):
    monkeypatch.setattr(section_length, "llama_cpp_props", lambda url: {
        "default_generation_settings": {"n_ctx": 1000}, "model_path": "qwen.gguf"})
    session = _session(tmp_path)
    # Half of 1,000 tokens at 50 per second: 10 seconds.
    assert with_section_length(Server(), session, 30.0, "http://h:8080/v1/chat/completions",
                               hears=False).section_seconds == 10


def test_a_failed_measurement_leaves_a_minute_and_the_cap(tmp_path, monkeypatch):
    class Down:
        def run_turn(self, *a, **kw):
            raise OSError("server gone")

    monkeypatch.setattr(section_length, "llama_cpp_props", lambda url: {})
    session = _session(tmp_path)
    assert with_section_length(Down(), session, 300.0, "http://h:8080/v1/chat/completions",
                               hears=False).section_seconds == UNMEASURED_SECONDS
    capped = _session(tmp_path / "capped", seconds=40)
    assert with_section_length(Down(), capped, 300.0, "http://h:8080/v1/chat/completions",
                               hears=False).section_seconds == 40


def test_sections_already_described_for_the_same_model_keep_their_length_without_a_measurement(tmp_path,
                                                                                               monkeypatch):
    monkeypatch.setattr(section_length, "llama_cpp_props", lambda url: {})
    session = replace(_session(tmp_path), sections={
        "key": {"seconds": 120, "model": "served.gguf"}, "sections": [{"text": "Part one."}]})
    server = Server()
    kept = with_section_length(server, session, 713.0, "http://h:8080/v1/chat/completions", hears=False,
                               model_name="served.gguf")
    assert kept.section_seconds == 120 and server.requests == []
    # Another model on the server measures anew.
    measured = Server()
    with_section_length(measured, session, 713.0, "http://h:8080/v1/chat/completions", hears=False,
                        model_name="other.gguf")
    assert measured.requests


def test_the_servers_props_are_read_at_its_root_and_are_empty_when_it_does_not_answer():
    asked = []

    class Response:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"model_path": "m.gguf"}).encode()

    def opener(request, timeout):
        asked.append(request.full_url)
        return Response()

    assert llama_cpp_props("http://h:8080/v1/chat/completions", opener)["model_path"] == "m.gguf"
    assert asked == ["http://h:8080/props"]

    def down(request, timeout):
        raise OSError("no server")

    assert llama_cpp_props("http://h:8080/v1/chat/completions", down) == {}
