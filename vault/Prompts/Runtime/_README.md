# Runtime prompts

These are loaded by `jobbot/models/prompts.py` at startup (path from `settings.vault_path`). Each file has frontmatter:
- `version` — bump when you change the prompt; results are cached per `(model, prompt_version)` so bumping forces a re-run.
- `tier` — default tier ladder (can be overridden in `config/models.yaml`).
- `schema` — the pydantic model name the output must validate against.

Body = system prompt. **The loader strips the leading `> ` blockquote header lines** (they're notes for humans, not for the model) — the prompt starts at the first non-blockquote, non-empty line after the frontmatter. `{{variables}}` are filled by the router. Keep them short; every token here is paid on every call (Claude calls cache the system block, local calls don't).

Each file's header says which module sends it and which model receives it in local vs cloud mode.

`classify_function` has no prompt of its own — the `function` field from `Requirements extractor.md` is used; the router maps the task to that prompt. `validate_answer` → `Answer validator.md`.
