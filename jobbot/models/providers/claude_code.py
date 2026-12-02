"""Claude via the Claude Code CLI (`claude -p`) on your own Claude subscription.

Personal use only: your own machine, your own login, never another person's usage, never
touch the OAuth token. est_cost is 0 (no per-token bill) but tokens are logged so the Max
quota it eats is visible in `model_usage`.
"""

from __future__ import annotations

import json
import subprocess
import tempfile

from . import Completion, ProviderError


class ClaudeCodeProvider:
    def __init__(self, binary: str = "claude", timeout: float = 600):
        self.binary = binary
        self.timeout = timeout

    def complete(
        self,
        *,
        model: str,
        system: str,
        user: str,
        max_tokens: int,
        json_schema: dict | None,
        thinking: bool,
        prompt_cache: bool,
    ) -> Completion:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=True) as sysf:
            sysf.write(system)
            sysf.flush()
            cmd = [
                self.binary,
                "-p",  # prompt on stdin: a prompt starting with "---" would parse as an option
                "--output-format",
                "json",
                "--model",
                model,
                "--system-prompt-file",
                sysf.name,
                "--tools",
                "",  # no file/bash tools: this is a pure completion
                "--strict-mcp-config",  # ignore my MCP servers
                "--max-turns",
                "1",
            ]
            if json_schema:
                cmd += ["--json-schema", json.dumps(json_schema)]
            try:
                proc = subprocess.run(
                    cmd, input=user, capture_output=True, text=True, timeout=self.timeout, check=False
                )
            except subprocess.TimeoutExpired as e:
                raise ProviderError(f"claude -p timed out after {self.timeout}s") from e
        if proc.returncode != 0:
            raise ProviderError(f"claude -p exit {proc.returncode}: {proc.stderr[:300]}")
        try:
            out = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise ProviderError(f"claude -p returned non-JSON: {proc.stdout[:300]}") from e
        if out.get("is_error"):
            raise ProviderError(f"claude -p error: {out.get('result', '')[:300]}")
        if out.get("structured_output") is not None:
            text = json.dumps(out["structured_output"])
        else:
            text = out.get("result", "")
        u = out.get("usage") or {}
        cached = int(u.get("cache_read_input_tokens", 0) or 0)
        tokens_in = (
            int(u.get("input_tokens", 0) or 0) + cached + int(u.get("cache_creation_input_tokens", 0) or 0)
        )
        used_models = list((out.get("modelUsage") or {}).keys())
        return Completion(
            text=text.strip(),
            tokens_in=tokens_in,
            tokens_out=int(u.get("output_tokens", 0) or 0),
            cached_tokens=cached,
            model=used_models[0] if used_models else model,
        )
