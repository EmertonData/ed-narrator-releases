"""Offline tests: a fake ED Narrator behind httpx.MockTransport, temp folders, no network."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from ed_narrator_mcp import core
from ed_narrator_mcp.core import Config, GuardError, check_url, load_config, safe_input
from ed_narrator_mcp.server import build_server

JOB = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
SRT = "1\n00:00:00,000 --> 00:00:02,000\nHello there.\n\n2\n00:00:03,000 --> 00:00:05,000\nSecond cue.\n"
VOICES = [{"id": "en_GB-alba-medium", "name": "Alba", "gender": "female", "lang": "en-GB", "licence": "MIT", "commercial": True},
          {"id": "fr_FR-siwis-medium", "name": "Siwis", "gender": "female", "lang": "fr-FR"}]


class FakeApp:
    def __init__(self):
        self.calls, self.status, self.providers, self.down = [], "queued", [{"id": "piper", "voices": VOICES}], False
        self.polls, self.installs = 0, []
        self.piper = [{"id": "en_GB-alba-medium", "name": "Alba", "gender": "female", "lang": "en-GB", "size_mb": 65, "installed": False, "state": "", "error": "", "progress": None},
                      {"id": "fr_FR-siwis-medium", "name": "Siwis", "gender": "female", "lang": "fr-FR", "size_mb": 65, "installed": True, "state": "installed", "error": "", "progress": None}]
        eng = {"installed": False, "state": "", "error": "", "fits": True, "reason": "", "progress": None, "blurb": "b"}
        self.engines = [{**eng, "id": "kokoro", "label": "Kokoro", "size_mb": 2400, "ram_mb": 1500, "needs_accept": False},
                        {**eng, "id": "pocket", "label": "Pocket TTS", "size_mb": 3500, "ram_mb": 1100, "needs_accept": False, "fits": False, "reason": "Not enough free disk."},
                        {**eng, "id": "chatterbox", "label": "Chatterbox", "size_mb": 5500, "ram_mb": 4500, "needs_accept": False}]
        self.system = {"machine": {"cpu": "Test", "cores": 8, "ram_mb": 16000, "free_disk_mb": 100000, "accelerator": "mps"},
                       "engines": [{"id": "kokoro", "verdict": "smooth", "reason": ""}, {"id": "pocket", "verdict": "no", "reason": "disk"},
                                   {"id": "chatterbox", "verdict": "slow", "reason": "no_gpu"}]}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        assert "origin" not in req.headers, "the MCP server must not send an Origin header"
        if self.down:
            raise httpx.ConnectError("refused")
        p, m = req.url.path, req.method
        if p == "/api/health":
            return httpx.Response(200, json={"ok": True, "ffmpeg": True, "version": "1.4.0"})
        if p == "/api/providers":
            return httpx.Response(200, json=self.providers)
        if p == "/api/models" and m == "GET":
            return httpx.Response(200, json=self.piper)
        if p == "/api/engines" and m == "GET":
            return httpx.Response(200, json=self.engines)
        if p == "/api/system" and m == "GET":
            return httpx.Response(200, json=self.system) if self.system else httpx.Response(404, json={"detail": "Not Found"})
        if (mm := re.fullmatch(r"/api/models/piper/([\w.-]+)", p)) and m == "POST":
            self.installs.append(("piper", mm[1], None))
            return httpx.Response(202, json={"ok": True})
        if (mm := re.fullmatch(r"/api/engines/(\w+)", p)) and m == "POST":
            self.installs.append((mm[1], "", json.loads(req.content)))
            return httpx.Response(202, json={"ok": True})
        if p == "/api/script/preview":
            return httpx.Response(200, json={"kind": "srt", "words": 4, "cues": [
                {"i": 1, "start": 0, "end": 2, "text": "Hello there.", "tight": False}, {"i": 2, "start": 3, "end": 5, "text": "Second cue.", "tight": True}]})
        if p == "/api/jobs" and m == "POST":
            return httpx.Response(201, json=self.job())
        if p == "/api/jobs":
            return httpx.Response(200, json=[self.job()])
        if p == f"/api/jobs/{JOB}" and m == "GET":
            self.polls += 1
            if self.polls >= 2 and self.status == "running":
                self.status = "done"
            return httpx.Response(200, json=self.job())
        if p == f"/api/jobs/{JOB}" and m == "DELETE":
            return httpx.Response(202 if self.status == "running" else 200, json=self.job())
        if p == f"/api/jobs/{JOB}/video":
            if self.status != "done":
                return httpx.Response(409, json={"detail": "This file is not ready yet."})
            return httpx.Response(200, content=b"MP4DATA")
        return httpx.Response(404, json={"detail": "Unknown job."})

    def job(self):
        done = 2 if self.status == "done" else 1
        return {"id": JOB, "status": self.status, "stage": "voicing", "done": done, "total": 2, "error": "", "log": [], "provider": "piper",
                "voices": ["en_GB-alba-medium"], "duration": 6.0, "overflow": 1, "elapsed": 3.0, "music": False, "azure_key": "SECRET-KEY"}


@pytest.fixture
def env(tmp_path):
    inp, out = tmp_path / "in", tmp_path / "out"
    inp.mkdir()
    (inp / "film.mp4").write_bytes(b"film")
    (inp / "script.srt").write_text(SRT)
    (inp / "music.mp3").write_bytes(b"mp3")
    app = FakeApp()
    cfg = Config("http://127.0.0.1:8090", out.resolve(), (inp.resolve(),))
    return build_server(cfg, transport=httpx.MockTransport(app)), app, inp, out, cfg


async def call(mcp, tool, /, **args):
    """The result of a tool as a dict, or the ToolError."""
    res = await mcp.call_tool(tool, args)
    content = res[0] if isinstance(res, tuple) else res      # the SDK returns the content list, plus structured output in some versions
    return json.loads(content[0].text)


# ---------- guards ----------
def test_url_guard():
    assert check_url("http://localhost:18090") and check_url("http://127.0.0.1:8090") and check_url("http://[::1]:8090")
    for bad in ("http://example.com", "http://192.168.1.5:8090", "http://127.0.0.1.evil.com", "ftp://127.0.0.1", "http://user:pw@127.0.0.1"):
        with pytest.raises(GuardError):
            check_url(bad)
    assert check_url("http://192.168.1.5:8090", allow_remote=True)


def test_config_defaults_and_root_cwd(tmp_path):
    cfg = load_config({}, cwd=tmp_path)
    assert cfg.url == core.DEFAULT_URL and cfg.input_dirs == (tmp_path.resolve(),) and cfg.output_dir == (tmp_path / "ed-narrator-output").resolve()
    assert load_config({}, cwd=Path("/")).input_dirs == ()      # a GUI client's "/" must not allow everything
    with pytest.raises(GuardError):
        load_config({"ED_NARRATOR_URL": "http://evil.example"}, cwd=tmp_path)


def test_input_allow_list_and_traversal(env, tmp_path):
    _, _, inp, _, cfg = env
    assert safe_input(str(inp / "film.mp4"), cfg, core.FILM_EXTS, "film")
    (tmp_path / "secret.mp4").write_bytes(b"x")
    with pytest.raises(GuardError, match="outside"):
        safe_input(str(inp / ".." / "secret.mp4"), cfg, core.FILM_EXTS, "film")
    (inp / "link.mp4").symlink_to(tmp_path / "secret.mp4")
    with pytest.raises(GuardError, match="outside"):
        safe_input(str(inp / "link.mp4"), cfg, core.FILM_EXTS, "film")
    with pytest.raises(GuardError, match="outside"):
        safe_input("/etc/hosts", cfg, (".txt", ""), "script")
    with pytest.raises(GuardError, match="must be one of"):
        safe_input(str(inp / "script.srt"), cfg, core.FILM_EXTS, "film")
    with pytest.raises(GuardError, match="does not exist"):
        safe_input(str(inp / "nope.mp4"), cfg, core.FILM_EXTS, "film")


def test_output_names_cannot_traverse(env):
    *_, cfg = env
    assert core.output_path(cfg, JOB, "voiced.mp4").parent == cfg.output_dir
    assert core.output_path(cfg, JOB, "../../x.mp4").parent == cfg.output_dir
    with pytest.raises(GuardError):
        core.output_path(cfg, "../../etc", "voiced.mp4")


# ---------- tools ----------
async def test_check_status_ok_down_and_no_voice(env):
    mcp, app, *_ = env
    s = await call(mcp, "check_status")
    assert s["reachable"] and s["version"] == "1.4.0" and s["ffmpeg_ok"] and s["voices_available"] == 2
    app.providers = []
    assert "Models" in (await call(mcp, "check_status"))["problem"]
    app.down = True
    s = await call(mcp, "check_status")
    assert s["reachable"] is False and "not reachable" in s["problem"]
    with pytest.raises(ToolError, match="not reachable"):
        await mcp.call_tool("list_voices", {})


async def test_list_voices_filters_and_empty_hint(env):
    mcp, app, *_ = env
    assert [v["id"] for v in (await call(mcp, "list_voices", language="fr"))["voices"]] == ["fr_FR-siwis-medium"]
    assert (await call(mcp, "list_voices", language="en_gb"))["total"] == 1
    assert "hint" in await call(mcp, "list_voices", provider="azure")
    app.providers = []
    assert "Models" in (await call(mcp, "list_voices"))["hint"]


async def test_preview_script(env):
    mcp, _, inp, *_ = env
    r = await call(mcp, "preview_script", script_path=str(inp / "script.srt"))
    assert r["cues"] == 2 and r["too_long_count"] == 1 and r["too_long_cues"][0]["i"] == 2 and r["duration_s"] == 7.0
    (inp / "s.md").write_text("Hello. World.")
    with pytest.raises(ToolError, match="duration_s"):
        await mcp.call_tool("preview_script", {"script_path": str(inp / "s.md")})


async def test_unknown_voice_is_rejected_before_any_upload(env):
    mcp, app, inp, *_ = env
    for bad in ("nope", "en_GB-alba-medium'; DROP", ""):
        with pytest.raises(ToolError, match="Unknown voice"):
            await mcp.call_tool("create_voiceover", {"film_path": str(inp / "film.mp4"), "script_path": str(inp / "script.srt"), "voice": bad})
    with pytest.raises(ToolError, match="Unknown voice"):      # a real id with the wrong engine
        await mcp.call_tool("create_voiceover", {"film_path": str(inp / "film.mp4"), "script_path": str(inp / "script.srt"),
                                                 "voice": "en_GB-alba-medium", "provider": "azure"})
    assert not [c for c in app.calls if c.method == "POST"]


async def test_second_voice_can_come_from_another_engine(env):
    mcp, app, inp, *_ = env
    app.providers = [{"id": "piper", "voices": VOICES}, {"id": "elevenlabs", "voices": [{"id": "rachel", "name": "Rachel", "gender": "female", "lang": "en-US"}]}]
    args = {"film_path": str(inp / "film.mp4"), "script_path": str(inp / "script.srt"), "voice": "en_GB-alba-medium", "second_voice": "rachel"}
    with pytest.raises(ToolError, match="provider_b"):                      # without provider_b both voices must share an engine
        await mcp.call_tool("create_voiceover", args)
    with pytest.raises(ToolError, match="Unknown voice"):                   # the second voice must belong to provider_b
        await mcp.call_tool("create_voiceover", {**args, "provider_b": "piper"})
    with pytest.raises(ToolError, match="needs a second_voice"):
        await mcp.call_tool("create_voiceover", {**args, "second_voice": "", "provider_b": "elevenlabs"})
    assert not [c for c in app.calls if c.method == "POST"]
    await call(mcp, "create_voiceover", **args, provider_b="elevenlabs")
    body = next(c for c in app.calls if c.method == "POST" and c.url.path == "/api/jobs").read().decode("latin-1")
    assert 'name="provider_b"' in body and "elevenlabs" in body and 'name="provider"' in body and "piper" in body


async def test_create_refuses_files_outside_the_allow_list(env, tmp_path):
    mcp, app, inp, *_ = env
    (tmp_path / "other.mp4").write_bytes(b"x")
    with pytest.raises(ToolError, match="outside"):
        await mcp.call_tool("create_voiceover", {"film_path": str(tmp_path / "other.mp4"), "script_path": str(inp / "script.srt"), "voice": "en_GB-alba-medium"})
    assert not app.calls


async def test_no_voice_installed(env):
    mcp, app, inp, *_ = env
    app.providers = []
    with pytest.raises(ToolError, match="Models"):
        await mcp.call_tool("create_voiceover", {"film_path": str(inp / "film.mp4"), "script_path": str(inp / "script.srt"), "voice": "x"})


async def test_job_lifecycle_create_wait_download_delete(env):
    mcp, app, inp, out, _ = env
    j = await call(mcp, "create_voiceover", film_path=str(inp / "film.mp4"), script_path=str(inp / "script.srt"), voice="en_GB-alba-medium",
                   music_path=str(inp / "music.mp3"), pronunciations={"SQL": "sequel", "bad=key": "x"})
    assert j["job_id"] == JOB and j["status"] == "queued"
    post = next(c for c in app.calls if c.method == "POST" and c.url.path == "/api/jobs")
    body = post.read().decode("latin-1")
    for part in ('name="provider"', "piper", 'name="voice_a"', "en_GB-alba-medium", 'name="music"', "SQL=sequel"):
        assert part in body
    assert "bad=key" not in body and post.headers["host"] == "127.0.0.1:8090"
    with pytest.raises(ToolError, match="not ready"):
        await mcp.call_tool("download_result", {"job_id": JOB})
    assert not out.exists() or not list(out.iterdir())
    app.status = "running"
    assert (await call(mcp, "get_job", job_id=JOB))["progress"] == "1/2 cues"
    w = await call(mcp, "wait_for_job", job_id=JOB, timeout_s=30)
    assert w["status"] == "done" and w["next"].startswith("Call download_result")
    d = await call(mcp, "download_result", job_id=JOB)
    assert Path(d["path"]).read_bytes() == b"MP4DATA" and Path(d["path"]).parent == out.resolve() and not list(out.glob("*.part"))
    assert (await call(mcp, "list_jobs"))["jobs"][0]["job_id"] == JOB
    assert (await call(mcp, "delete_job", job_id=JOB))["result"] == "deleted"


async def test_wait_returns_current_status_on_timeout(env):
    mcp, app, *_ = env
    app.status, app.polls = "running", -1000
    w = await call(mcp, "wait_for_job", job_id=JOB, timeout_s=1)
    assert w["status"] == "running" and "again" in w["next"]


async def test_failed_job_is_reported_in_plain_words(env):
    mcp, app, *_ = env
    app.status = "error"
    app.job = lambda: {"id": JOB, "status": "error", "stage": "voicing", "done": 0, "total": 2, "error": "The engine failed.", "log": ["a", "b"]}
    j = await call(mcp, "get_job", job_id=JOB)
    assert j["status"] == "error" and j["error"] == "The engine failed."


async def test_http_errors_map_to_messages(env):
    mcp, *_ = env
    with pytest.raises(ToolError, match="404.*Unknown job"):
        await mcp.call_tool("get_job", {"job_id": "ffffffffffff"})
    with pytest.raises(ToolError, match="not a job id"):
        await mcp.call_tool("get_job", {"job_id": "../settings"})
    with pytest.raises(ToolError, match="not a job id"):
        await mcp.call_tool("download_result", {"job_id": "../../x"})


# ---------- no credentials ----------
async def test_no_tool_touches_credentials(env):
    mcp, app, inp, *_ = env
    names = {t.name for t in await mcp.list_tools()}
    assert names == {"check_status", "list_voices", "preview_script", "create_voiceover", "get_job", "wait_for_job", "download_result", "list_jobs", "delete_job",
                     "list_installable", "install_voice_model", "wait_for_install", "film_slots", "save_script"}
    for t in await mcp.list_tools():
        assert not re.search(r"setting|key|credential|secret", t.name + json.dumps(t.inputSchema), re.I), t.name
    out = json.dumps([await call(mcp, "get_job", job_id=JOB), await call(mcp, "list_jobs"), await call(mcp, "check_status")])
    assert "SECRET-KEY" not in out and "azure_key" not in out
    src = "".join(p.read_text() for p in Path(core.__file__).parent.glob("*.py"))
    assert not re.search(r'"/api/settings', src)
    assert not [c for c in app.calls if c.url.path.startswith("/api/settings")]


# ---------- installing voices and engines ----------
async def test_list_installable_filters_by_language(env):
    mcp, *_ = env
    d = await call(mcp, "list_installable", language="en")
    assert [v["id"] for v in d["piper_voices"]] == ["en_GB-alba-medium"] and {e["id"] for e in d["engines"]} == {"kokoro", "pocket", "chatterbox"}
    assert "azure" not in json.dumps(d).lower()
    by = {e["id"]: e for e in d["engines"]}
    assert (by["kokoro"]["on_this_computer"], by["chatterbox"]["on_this_computer"], by["chatterbox"]["why"]) == ("smooth", "slow", "no_gpu")


async def test_an_engine_that_will_be_slow_here_says_so_before_the_install(env):
    mcp, app, *_ = env
    d = await call(mcp, "install_voice_model", name="chatterbox")
    assert d["needs_confirmation"] and d["on_this_computer"] == "slow" and "slow on this computer" in d["message"] and not app.installs
    assert "slow" not in (await call(mcp, "install_voice_model", name="kokoro"))["message"]


async def test_an_older_app_without_system_info_still_installs(env):
    mcp, app, *_ = env
    app.system = None                                                              # /api/system answers 404 in an older app
    d = await call(mcp, "list_installable")
    assert {e["on_this_computer"] for e in d["engines"]} == {"unknown"}
    assert (await call(mcp, "install_voice_model", name="kokoro", confirm=True))["result"] == "install started" and len(app.installs) == 1


async def test_piper_install_only_for_listed_ids(env):
    mcp, app, *_ = env
    assert (await call(mcp, "install_voice_model", name="piper", voice_id="en_GB-alba-medium"))["result"] == "install started"
    assert app.installs == [("piper", "en_GB-alba-medium", None)]
    assert (await call(mcp, "install_voice_model", name="piper", voice_id="fr_FR-siwis-medium"))["result"] == "already installed"
    for bad in ("../settings", "nope", ""):
        with pytest.raises(ToolError, match="list_installable"):
            await mcp.call_tool("install_voice_model", {"name": "piper", "voice_id": bad})
    assert len(app.installs) == 1


async def test_heavy_engines_need_confirm_and_a_licence_is_never_accepted_by_a_tool(env):
    mcp, app, *_ = env
    d = await call(mcp, "install_voice_model", name="kokoro")
    assert d["needs_confirmation"] and d["size_mb"] == 2400 and not app.installs
    assert (await call(mcp, "install_voice_model", name="kokoro", confirm=True))["result"] == "install started"
    assert app.installs[-1] == ("kokoro", "", {"accept": False})
    await call(mcp, "install_voice_model", name="kokoro", confirm=True, accept_licence=True)     # no such argument: it is ignored, the app is told accept=false
    assert app.installs[-1] == ("kokoro", "", {"accept": False}) and len(app.installs) == 2
    with pytest.raises(ToolError):                                       # a removed engine is refused
        await mcp.call_tool("install_voice_model", {"name": "linnet", "confirm": True})
    app.engines[0].update(installed=False, needs_accept=True)            # an engine with a licence: only the person accepts it, in the app
    with pytest.raises(ToolError, match="only you can accept"):
        await mcp.call_tool("install_voice_model", {"name": "kokoro", "confirm": True})
    assert len(app.installs) == 2
    with pytest.raises(ToolError, match="free disk"):
        await mcp.call_tool("install_voice_model", {"name": "pocket", "confirm": True})


async def test_wait_for_install_reports_done_and_failure(env):
    mcp, app, *_ = env
    app.piper[0].update(installed=True, state="installed")
    assert (await call(mcp, "wait_for_install", name="piper", voice_id="en_GB-alba-medium"))["installed"] is True
    app.engines[0].update(state="error", error="Not enough disk.")
    d = await call(mcp, "wait_for_install", name="kokoro")
    assert not d["installed"] and "Not enough disk" in d["error"] and "failed" in d["next"]
    app.engines[1].update(state="running")
    d = await call(mcp, "wait_for_install", name="pocket", timeout_s=1)
    assert d["state"] == "running" and "again" in d["next"]


async def test_prompt_is_listed(env):
    mcp, *_ = env
    assert [p.name for p in await mcp.list_prompts()] == ["voice_over_a_film"]


# ---------- the app's access token ----------
def test_the_access_token_comes_from_its_own_variable(tmp_path):
    assert load_config({"ED_NARRATOR_ACCESS_TOKEN": "  secret-token-0123456789  "}, cwd=tmp_path, home=tmp_path / "h").token == "secret-token-0123456789"
    assert load_config({}, cwd=tmp_path, home=tmp_path / "h").token == ""


@pytest.mark.asyncio
async def test_the_token_is_sent_as_a_bearer_header_and_only_when_set(tmp_path):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"ok": True, "ffmpeg": True, "version": None, "job_ttl_hours": 24}) if req.url.path == "/api/health" else httpx.Response(200, json=[])
    for token, want in (("secret-token-0123456789", "Bearer secret-token-0123456789"), ("", None)):
        seen.clear()
        mcp = build_server(Config("http://127.0.0.1:8090", tmp_path, (), token), transport=httpx.MockTransport(handler))
        await call(mcp, "check_status")
        assert seen and set(seen) == {want}


@pytest.mark.asyncio
async def test_a_401_says_which_variable_to_set_and_never_shows_the_token(tmp_path):
    tok = "secret-token-0123456789"
    mcp = build_server(Config("http://127.0.0.1:8090", tmp_path, (), ""), transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": "An access token is required."})))
    with pytest.raises(Exception) as e:
        await mcp.call_tool("list_voices", {})
    assert "ED_NARRATOR_ACCESS_TOKEN" in str(e.value) and tok not in str(e.value)


# ---------- writing a script: film_slots and save_script ----------
async def test_save_script_writes_a_valid_srt(env):
    mcp, app, inp, *_ = env
    r = await call(mcp, "save_script", name="pitch", cues=[{"start": 0.3, "end": 3, "text": "Meet it."}, {"start": 3.5, "end": 4, "text": "One two three four five six seven eight."}])
    assert r["saved"] == str(inp.resolve() / "pitch.srt") and r["cues"] == 2 and r["words"] == 10
    assert [c["i"] for c in r["too_fast_cues"]] == [2]
    assert (inp / "pitch.srt").read_text().startswith("1\n00:00:00,300 --> 00:00:03,000\nMeet it.\n\n2\n00:00:03,500 --> 00:00:04,000\n")
    assert not [c for c in app.calls if c.url.path.startswith("/api")], "writing a script needs no app"


@pytest.mark.parametrize("name", ["../evil", "a/b", ".hidden", "", "x" * 80])
async def test_save_script_refuses_bad_names(env, name):
    mcp, _, inp, *_ = env
    with pytest.raises(ToolError):
        await mcp.call_tool("save_script", {"name": name, "cues": [{"start": 0, "end": 1, "text": "Hi."}]})
    assert sorted(p.name for p in inp.iterdir()) == ["film.mp4", "music.mp3", "script.srt"]


@pytest.mark.parametrize("cues", [[], [{"start": 2, "end": 1, "text": "Backwards."}], [{"start": 0, "end": 2, "text": "A."}, {"start": 1, "end": 3, "text": "Overlap."}],
                                   [{"start": 0, "end": 1, "text": "   "}], [{"start": 0, "end": 1, "text": "x" * 401}], [{"start": "a", "end": 1, "text": "Hi."}], [{"start": 0, "end": 1}]])
async def test_save_script_refuses_bad_cues(env, cues):
    mcp, _, inp, *_ = env
    with pytest.raises(ToolError):
        await mcp.call_tool("save_script", {"name": "bad", "cues": cues})
    assert not (inp / "bad.srt").exists()


async def test_save_script_never_replaces_without_overwrite(env):
    mcp, _, inp, *_ = env
    with pytest.raises(ToolError, match="already exists"):
        await mcp.call_tool("save_script", {"name": "script", "cues": [{"start": 0, "end": 1, "text": "New."}]})
    assert "Hello there." in (inp / "script.srt").read_text()
    await call(mcp, "save_script", name="script.srt", cues=[{"start": 0, "end": 1, "text": "New."}], overwrite=True)
    assert "New." in (inp / "script.srt").read_text()


async def test_film_slots_finds_the_scene_cuts(env, tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg is not installed")
    mcp, _, inp, *_ = env
    # 3 s of black then 3 s of white: one cut at 3 s
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=64x64:d=3:r=10", "-f", "lavfi", "-i", "color=white:s=64x64:d=3:r=10",
                    "-filter_complex", "[0][1]concat=n=2:v=1:a=0", "-pix_fmt", "yuv420p", str(inp / "two.mp4")], check=True)
    r = await call(mcp, "film_slots", film_path=str(inp / "two.mp4"))
    assert abs(r["duration_s"] - 6) < 0.3 and len(r["scene_cuts_s"]) == 1 and abs(r["scene_cuts_s"][0] - 3) < 0.3
    assert [s["max_words"] for s in r["slots"]] == [int((s["end"] - s["start"] - 0.5) * 2.5) for s in r["slots"]]


async def test_film_slots_guards(env, tmp_path):
    mcp, _, inp, *_ = env
    (tmp_path / "other.mp4").write_bytes(b"x")
    with pytest.raises(ToolError):
        await mcp.call_tool("film_slots", {"film_path": str(tmp_path / "other.mp4")})
    with pytest.raises(ToolError):
        await mcp.call_tool("film_slots", {"film_path": str(inp / "film.mp4"), "scene_threshold": 5})


async def test_save_script_does_not_follow_a_symlink(env, tmp_path):
    mcp, _, inp, *_ = env
    target = tmp_path / "secret.txt"
    target.write_text("keep me")
    (inp / "link.srt").symlink_to(target)
    for overwrite in (False, True):
        with pytest.raises(ToolError):
            await mcp.call_tool("save_script", {"name": "link", "cues": [{"start": 0, "end": 1, "text": "Hi."}], "overwrite": overwrite})
    assert target.read_text() == "keep me"


@pytest.mark.parametrize("name", ["nul", "CON", "com1.txt", "Aux.v2", "lpt9"])
async def test_save_script_refuses_windows_device_names(env, name):
    mcp, _, inp, *_ = env
    with pytest.raises(ToolError, match="reserved"):
        await mcp.call_tool("save_script", {"name": name, "cues": [{"start": 0, "end": 1, "text": "Hi."}]})


@pytest.mark.parametrize("name,saved", [("a.SRT", "a.srt"), ("b.srt.srt", "b.srt.srt")])
async def test_save_script_name_variants(env, name, saved):
    mcp, _, inp, *_ = env
    r = await call(mcp, "save_script", name=name, cues=[{"start": 0, "end": 1, "text": "Hi."}])
    assert r["saved"] == str(inp.resolve() / saved)          # the .srt suffix is stripped once, in any case


async def test_save_script_without_an_input_folder(tmp_path):
    mcp = build_server(Config("http://127.0.0.1:8090", tmp_path, (), ""), transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ToolError, match="No input folder"):
        await mcp.call_tool("save_script", {"name": "x", "cues": [{"start": 0, "end": 1, "text": "Hi."}]})


async def test_save_script_never_writes_through_a_hard_link_or_a_pipe(env, tmp_path):
    mcp, _, inp, *_ = env
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    os.link(outside, inp / "hl.srt")
    with pytest.raises(ToolError, match="plain file"):
        await mcp.call_tool("save_script", {"name": "hl", "cues": [{"start": 0, "end": 1, "text": "Hi."}], "overwrite": True})
    assert outside.read_text() == "keep me"                  # nothing was emptied or written
    os.mkfifo(inp / "pipe.srt")
    with pytest.raises(ToolError):                           # must fail fast, not wait for a reader
        await mcp.call_tool("save_script", {"name": "pipe", "cues": [{"start": 0, "end": 1, "text": "Hi."}], "overwrite": True})


def _fake_run(duration="10.0", cuts=(), timeout=False):
    def run(cmd, **kw):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0, stdout=duration + "\n", stderr="")
        if timeout:
            raise subprocess.TimeoutExpired(cmd, 180)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="".join(f"[Parsed_showinfo_1] n: 1 pts_time:{t} x\n" for t in cuts))
    return run


async def test_film_slots_fixed_values(env, monkeypatch):
    mcp, _, inp, *_ = env
    monkeypatch.setattr("ed_narrator_mcp.server.shutil.which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr("ed_narrator_mcp.server.subprocess.run", _fake_run(cuts=(4.0, 8.5, 9.8)))
    r = await call(mcp, "film_slots", film_path=str(inp / "film.mp4"))
    assert r["scene_cuts_s"] == [4.0, 8.5] and r["truncated"] is False                     # 9.8 leaves under a second of room: dropped
    assert [(s["start"], s["end"], s["max_words"]) for s in r["slots"]] == [(0.0, 4.0, 8), (4.0, 8.5, 10), (8.5, 10.0, 2)]


async def test_film_slots_says_when_it_cut_the_list(env, monkeypatch):
    mcp, _, inp, *_ = env
    monkeypatch.setattr("ed_narrator_mcp.server.shutil.which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr("ed_narrator_mcp.server.subprocess.run", _fake_run(duration="120.0", cuts=[2.0 * i for i in range(1, 59)]))
    r = await call(mcp, "film_slots", film_path=str(inp / "film.mp4"))
    assert len(r["slots"]) == 40 and r["truncated"] is True and "truncated" in r["advice"]


async def test_film_slots_refuses_a_film_without_a_finite_length(env, monkeypatch):
    mcp, _, inp, *_ = env
    monkeypatch.setattr("ed_narrator_mcp.server.shutil.which", lambda n: "/usr/bin/" + n)
    for bad in ("inf", "nan", "0", "-3", "1e9", "abc"):
        monkeypatch.setattr("ed_narrator_mcp.server.subprocess.run", _fake_run(duration=bad))
        with pytest.raises(ToolError, match="film length"):
            await mcp.call_tool("film_slots", {"film_path": str(inp / "film.mp4")})


async def test_film_slots_scan_timeout_is_a_tool_error(env, monkeypatch):
    mcp, _, inp, *_ = env
    monkeypatch.setattr("ed_narrator_mcp.server.shutil.which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr("ed_narrator_mcp.server.subprocess.run", _fake_run(timeout=True))
    with pytest.raises(ToolError, match="too long"):
        await mcp.call_tool("film_slots", {"film_path": str(inp / "film.mp4")})


@pytest.mark.parametrize("wps", [0.1, 9])
async def test_film_slots_words_per_second_range(env, wps):
    mcp, _, inp, *_ = env
    with pytest.raises(ToolError):
        await mcp.call_tool("film_slots", {"film_path": str(inp / "film.mp4"), "words_per_second": wps})
