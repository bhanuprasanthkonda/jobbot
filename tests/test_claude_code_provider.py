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
