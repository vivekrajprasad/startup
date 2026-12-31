"""Offline tests: every external service is faked; ffmpeg is real."""

import json
import shutil
import subprocess
from pathlib import Path

import anthropic
import httpx2
import pytest
from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence

from ytauto import cli, pipeline, script_writer, visuals, voice, youtube
from ytauto.common import PipelineError, Script, load_config

ROOT = Path(__file__).parent.parent
SCRIPT = json.loads((ROOT / "examples/script.json").read_text())


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PEXELS_API_KEY", raising=False)
    cfg = load_config(ROOT / "config.toml")
    cfg.voice.provider = "flite"
    return cfg


# ----------------------------------------------------------------- Claude step
def sse(blocks, stop="end_turn", container=None):
    events = [("message_start", {"message": {
        "id": "m", "type": "message", "role": "assistant", "model": "x", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}})]
    for i, text in enumerate(blocks):
        events += [
            ("content_block_start", {"index": i, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"index": i, "delta": {"type": "text_delta", "text": text}}),
            ("content_block_stop", {"index": i}),
        ]
    delta = {"stop_reason": stop, "stop_sequence": None}
    if container:
        delta["container"] = {"id": container, "expires_at": "2030-01-01T00:00:00Z"}
    events += [("message_delta", {"delta": delta, "usage": {"output_tokens": 5}}), ("message_stop", {})]
    body = "".join(f"event: {n}\ndata: {json.dumps({'type': n, **d})}\n\n" for n, d in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body)


@pytest.fixture
def claude(monkeypatch):
    replies, seen = [], []

    def handle(request):
        seen.append(request)
        return replies.pop(0)

    real = anthropic.Anthropic
    monkeypatch.setattr(script_writer.anthropic, "Anthropic", lambda: real(
        api_key="test", max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handle))))
    return replies, seen


def test_script_uses_research_and_drops_invented_sources(cfg, claude):
    replies, seen = claude
    reply = SCRIPT | {"sources": ["https://real.example/a", "https://invented.example/b"]}
    replies += [sse(["partial"], "pause_turn", "box1"),
                sse(["Fact. https://real.example/a"]), sse([json.dumps(reply)])]
    script = script_writer.write_script(cfg, "demos", ["Old video"])
    assert script.title == SCRIPT["title"]
    assert script.sources == ["https://real.example/a"]
    bodies = [json.loads(r.content) for r in seen]
    assert bodies[1]["container"] == "box1" and bodies[1]["messages"][-1]["role"] == "assistant"
    assert "Fact." in bodies[2]["messages"][0]["content"]
    assert "Old video" in bodies[2]["messages"][0]["content"]
    assert bodies[2]["output_config"]["format"]["type"] == "json_schema"
    assert bodies[2]["output_config"]["effort"] == "medium"
    assert bodies[2]["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen[2].headers["anthropic-beta"]


@pytest.mark.parametrize("reply, message", [
    (lambda: sse([], "refusal"), "declined"),
    (lambda: sse(['{"title": "cut'], "max_tokens"), "malformed|no usable"),
    (lambda: httpx2.Response(401, json={"error": {"type": "authentication_error", "message": "x"}}), "credentials"),
])
def test_script_failures_are_readable(cfg, claude, reply, message):
    cfg.script.research = False
    claude[0].append(reply())
    with pytest.raises(PipelineError, match=message):
        script_writer.write_script(cfg, "demos", [])


def test_missing_claude_credentials(cfg, monkeypatch, tmp_path):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg.script.research = False
    with pytest.raises(PipelineError, match="No Claude credentials"):
        script_writer.write_script(cfg, "demos", [])


# --------------------------------------------------------------- pure functions
def test_align_recovers_punctuation():
    marks = [("Hello", 0, 1), ("world", 1, 2), ("It's", 2, 3), ("fine", 3, 4)]
    assert [w[0] for w in voice.align("Hello, world! It's fine.", marks)] == \
        ["Hello,", "world!", "It's", "fine."]


def test_align_survives_unlocatable_mark():
    marks = [("I", 0, 1), ("won", 1, 2), ("five", 2, 3), ("games", 3, 4)]
    assert [w[0] for w in voice.align("I won 5 games.", marks)] == ["I", "won", "five", "games."]


def test_edge_voice_retries_then_gives_up(cfg, tmp_path, monkeypatch):
    cfg.voice.provider = "edge"
    monkeypatch.setattr(voice.time, "sleep", lambda s: None)
    calls = []

    def flaky(cfg, text, out):
        calls.append(1)
        if len(calls) < 3:
            raise PipelineError("dropped")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1", out], check=True)
        return [("Hi", 0.0, 0.5)]

    monkeypatch.setattr(voice, "_edge", flaky)
    assert voice.synthesize(cfg, "Hi.", tmp_path / "a.wav")[1] == [("Hi.", 0.0, 0.5)]
    monkeypatch.setattr(voice, "_edge", lambda *a: (_ for _ in ()).throw(PipelineError("dropped")))
    with pytest.raises(PipelineError):
        voice.synthesize(cfg, "Hi.", tmp_path / "b.wav")


def test_metadata_respects_youtube_limits(cfg):
    script = Script(**SCRIPT | {"title": "<b> " + "word " * 40, "description": "é" * 4000,
                                "tags": ["long tag here"] + [f"tag number {i}" for i in range(80)]})
    meta = youtube.build_metadata(cfg, script, [], None)
    snippet = meta["snippet"]
    assert len(snippet["title"]) <= 100 and "<" not in snippet["title"]
    assert len(snippet["description"].encode()) <= 5000
    assert sum(len(t) + 3 for t in snippet["tags"]) <= 501
    assert meta["status"]["privacyStatus"] == "private"


def test_schedule_forces_private_and_validates(cfg):
    cfg.upload.privacy = "public"
    at = youtube.parse_publish_at("2099-01-15T18:00+05:30")
    assert at == "2099-01-15T12:30:00Z"
    assert youtube.build_metadata(cfg, Script(**SCRIPT), [], at)["status"]["privacyStatus"] == "private"
    for bad in ("tomorrow", "2099-01-15T18:00", "2001-01-01T00:00Z"):
        with pytest.raises(PipelineError):
            youtube.parse_publish_at(bad)


def test_chapters():
    assert youtube.chapters(["A", "B", "C"], [0, 65, 80], 3700) == "0:00 A\n1:05 B\n1:20 C"
    assert youtube.chapters(["A", "B", "C"], [0, 5, 80], 100) == ""


def test_config_rejects_typos(tmp_path):
    bad = tmp_path / "c.toml"
    bad.write_text('[upload]\nprivcy = "public"\n')
    with pytest.raises(PipelineError, match="privcy"):
        load_config(bad)


def test_pick_file():
    files = [{"width": w, "height": h, "link": f"{w}"} for w, h in [(3840, 2160), (640, 360), (1920, 1080)]]
    assert visuals.pick_file(files, 1920, 1080) == "1920"
    assert visuals.pick_file(files[1:2], 1920, 1080) == "640"


def test_simultaneous_runs_get_their_own_folder(cfg):
    assert pipeline.new_folder("same") != pipeline.new_folder("same")


# ---------------------------------------------------------- render with footage
def test_footage_music_and_resume(cfg, tmp_path, monkeypatch):
    clip, music = tmp_path / "src.mp4", tmp_path / "music.wav"
    make = ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i"]
    subprocess.run([*make, "testsrc2=s=640x480:r=25:d=2", clip], check=True)
    subprocess.run([*make, "sine=f=220:d=3", music], check=True)
    monkeypatch.setenv("PEXELS_API_KEY", "secret")
    ids = iter(range(100))
    calls = []

    class Reply:
        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    def fake_get(self, url, params):
        calls.append(params["query"])
        item = {"id": next(ids), "user": {"name": "Ann"},
                "video_files": [{"width": 640, "height": 480, "link": "http://x/v"}]}
        return Reply({"videos": [item]})

    monkeypatch.setattr(visuals.VisualFinder, "_get", fake_get)
    monkeypatch.setattr(visuals.VisualFinder, "_download", lambda self, url, out: shutil.copy(clip, out))
    cfg.video.music, cfg.video.format, cfg.video.fps = str(music), "long", 24
    data = SCRIPT | {"scenes": SCRIPT["scenes"][:1]}
    data["scenes"][0] = data["scenes"][0] | {"narration": "One {two}, three. Four & five!"}
    (tmp_path / "s.json").write_text(json.dumps(data))
    folder = pipeline.produce(cfg, None, tmp_path / "s.json", None)

    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", folder / "final.mp4"],
        capture_output=True, check=True).stdout)["streams"]
    video, audio = probe
    assert (video["width"], video["height"]) == (1920, 1080)
    assert abs(float(video["duration"]) - float(audio["duration"])) < 0.05
    assert (folder / "thumbnail.jpg").stat().st_size < 2_000_000
    assert pipeline.read_json(folder / "state.json")["credits"] == ["Ann"]
    assert len(calls) == 2

    (folder / "final.mp4").unlink()  # as if rendering had been interrupted
    monkeypatch.setattr(voice, "ffmpeg", lambda *a, **k: pytest.fail("voice was generated again"))
    pipeline.produce(cfg, None, None, folder)
    assert (folder / "final.mp4").exists()


# --------------------------------------------------------------------- YouTube
@pytest.fixture
def finished(tmp_path, cfg, monkeypatch):
    folder = tmp_path / "runs/r1"
    folder.mkdir(parents=True)
    (folder / "script.json").write_text(json.dumps(SCRIPT))
    (folder / "state.json").write_text(json.dumps({"format": "long", "starts": [0, 11, 22]}))
    for name in ("final.mp4", "thumbnail.jpg", "captions.srt"):
        (folder / name).write_bytes(b"data")
    monkeypatch.setattr(pipeline, "duration", lambda p: 40)
    monkeypatch.setattr(youtube.time, "sleep", lambda s: None)

    def respond(*replies):
        http = HttpMockSequence(list(replies))
        # The API description bundled with the library, so requests are checked against it.
        monkeypatch.setattr(youtube, "client", lambda: build("youtube", "v3", http=http, static_discovery=True))
        return http

    return folder, respond


OK = {"status": "200"}


def test_upload_recovers_and_never_repeats(cfg, finished):
    folder, respond = finished
    http = respond(
        ({"status": "200", "location": "https://up/1"}, ""),
        ({"status": "503"}, ""),
        ({"status": "308"}, ""),  # resume query: nothing received yet
        (OK, '{"id": "vid1"}'),
        (OK, "{}"),
        (OK, "{}"),
    )
    assert pipeline.publish(cfg, folder, None) == "https://youtu.be/vid1"
    body = json.loads(http.request_sequence[0][2])
    assert body["status"]["privacyStatus"] == "private"
    assert "0:00 The oldest trick in gaming" in body["snippet"]["description"]
    with pytest.raises(PipelineError, match="Already uploaded"):
        pipeline.publish(cfg, folder, None)


def test_rejected_upload_can_be_retried_but_unknown_outcome_cannot(cfg, finished, monkeypatch):
    folder, respond = finished
    respond(({"status": "403"}, '{"error": {"message": "quotaExceeded"}}'))
    with pytest.raises(PipelineError, match="refused"):
        pipeline.publish(cfg, folder, None)
    assert "upload_started" not in pipeline.read_json(folder / "state.json")

    respond()
    monkeypatch.setattr(youtube, "upload_video", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        pipeline.publish(cfg, folder, None)
    with pytest.raises(PipelineError, match="cut off"):
        pipeline.publish(cfg, folder, None)


def test_thumbnail_failure_does_not_fail_the_upload(cfg, finished):
    folder, respond = finished
    respond(({"status": "200", "location": "https://up/1"}, ""), (OK, '{"id": "vid2"}'),
            ({"status": "403"}, "{}"), (OK, "{}"))
    assert pipeline.publish(cfg, folder, None).endswith("vid2")


def test_run_checks_sign_in_before_generating(cfg, monkeypatch, capsys):
    monkeypatch.setattr(pipeline, "produce", lambda *a: pytest.fail("generated before checking sign-in"))
    assert cli.main(["--config", str(ROOT / "config.toml"), "run", "--topic", "x"]) == 1
    assert "ytauto auth" in capsys.readouterr().err
