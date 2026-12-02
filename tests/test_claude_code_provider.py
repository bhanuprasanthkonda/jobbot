import json
import subprocess

from jobbot.models.providers.claude_code import ClaudeCodeProvider


def test_prompt_goes_on_stdin_not_argv(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["input"] = cmd, kw.get("input")
        out = {"result": "ok", "usage": {"input_tokens": 3, "output_tokens": 1}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    prompt = "---\nversion: 3\n---\n# Base resume"  # would parse as an option in argv
    c = ClaudeCodeProvider().complete(
        model="haiku",
        system="s",
        user=prompt,
        max_tokens=10,
        json_schema=None,
        thinking=False,
        prompt_cache=False,
    )
    assert c.text == "ok"
    assert seen["input"] == prompt and prompt not in seen["cmd"]


def test_schema_calls_get_extra_turns_and_errors_show_the_subtype(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        out = {"subtype": "error_max_turns", "errors": ["Reached maximum number of turns"]}
        return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        ClaudeCodeProvider().complete(
            model="sonnet",
            system="s",
            user="u",
            max_tokens=10,
            json_schema={"type": "object"},
            thinking=False,
            prompt_cache=False,
        )
    except Exception as e:  # noqa: BLE001
        assert "error_max_turns" in str(e)
    else:
        raise AssertionError("exit 1 must raise")
    assert seen["cmd"][seen["cmd"].index("--max-turns") + 1] == "3"
