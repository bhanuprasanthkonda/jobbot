"""Dashboard Profile tab: `/p/<name>/profile`. Edit profile.md as a generated form, edit
screening_answers.md / base_resume.md as raw text, upload the resume PDF and get autofill
*suggestions* (never saved until the user clicks Save).

Mounted from app.py with one call (`register`); GETs never change state, every POST is behind the
app's CSRF dependency. Files are written with write_text/write_bytes (not tmp+rename) so a
profile whose file is a symlink into the vault keeps writing through to the vault."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from fastapi import Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from jobbot import profile_md, resume_import
from jobbot.config import Profile, load_models_config
from jobbot.models.prompts import MissingPrompt
from jobbot.models.providers import build_providers
from jobbot.models.router import Router

# A profile's own models.yaml replaces config/models.yaml wholesale, so one written before these
# tasks existed has no ladder for them: borrow the ladder of a task with the same shape.
LADDER_LIKE = {"extract_profile": "extract_requirements", "resume_to_markdown": "summarise_resume"}
MAX_TEXT_BYTES = 200_000
RAW_FILES = {
    "screening_answers": ("screening_answers.md", "Screening answers"),
    "base_resume": ("base_resume.md", "Base resume"),
}
OFFLINE = "model offline — only contact fields were filled"


def _norm_newlines(s: str) -> str:
    return s.replace("\r\n", "\n").replace("\r", "\n")


def register(
    app: FastAPI,
    *,
    templates: Jinja2Templates,
    get_profile,
    get_conn,
    require_csrf,
    ctx,
    live,
) -> None:
    def router_for(prof: Profile, conn: sqlite3.Connection):
        factory = getattr(app.state, "profile_router_factory", None)  # tests inject a fake
        if factory:
            return factory(prof, conn)
        cfg = load_models_config(prof.models_path)
        for task, like in LADDER_LIKE.items():
            cfg.tasks.setdefault(task, list(cfg.tasks.get(like, [])))
        app.state.prompts.reload()  # pick up prompt files added to the vault since startup
        return Router(
            cfg, app.state.prompts, conn, build_providers(cfg, prof.env()),
            allow_opus=live.current().allow_opus,
        )  # fmt: skip

    def html(name: str, c: dict) -> str:
        return templates.get_template(name).render(c=c)

    # --- fragments -----------------------------------------------------------------------
    def form_ctx(prof: Profile, **extra) -> dict:
        path = prof.dir / "profile.md"
        text = path.read_text() if path.exists() else None
        doc = profile_md.parse(text) if text is not None else None
        return {
            "profile_name": prof.name, "doc": doc, "sig": profile_md.signature(text or ""),
            "suggestions": {}, "notice": "", "error": "", "saved": False, **extra,
        }  # fmt: skip

    def upload_ctx(prof: Profile, **extra) -> dict:
        pdf = prof.dir / "resume.pdf"
        info = None
        if pdf.exists():
            st = pdf.stat()
            info = {
                "kb": max(1, st.st_size // 1024),
                "when": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            }
        return {"profile_name": prof.name, "pdf": info, "notice": "", "error": "", **extra}

    def file_ctx(prof: Profile, key: str, **extra) -> dict:
        fname, title = RAW_FILES[key]
        path = prof.dir / fname
        return {
            "profile_name": prof.name, "key": key, "fname": fname, "title": title,
            "text": path.read_text() if path.exists() else "",
            "has_pdf": (prof.dir / "resume.pdf").exists(),
            "notice": "", "error": "", "proposed": False, "warnings": [], **extra,
        }  # fmt: skip

    def page_ctx(prof: Profile) -> dict:
        return {
            "form": form_ctx(prof), "upload": upload_ctx(prof),
            "screening": file_ctx(prof, "screening_answers"), "resume": file_ctx(prof, "base_resume"),
        }  # fmt: skip

    # --- routes --------------------------------------------------------------------------
    @app.get("/p/{name}/profile", response_class=HTMLResponse)
    def profile_page(request: Request, name: str, prof: Profile = Depends(get_profile)) -> HTMLResponse:
        return templates.TemplateResponse(request, "profile.html", ctx("profile", prof, **page_ctx(prof)))

    @app.post("/p/{name}/profile/values", dependencies=[Depends(require_csrf)])
    async def save_values(request: Request, name: str, prof: Profile = Depends(get_profile)) -> HTMLResponse:
        form = await request.form()
        path = prof.dir / "profile.md"
        if not path.exists():
            return HTMLResponse(html("_profile_form.html", form_ctx(prof)), status_code=422)
        text = path.read_text()
        if form.get("sig") != profile_md.signature(text):
            err = "profile.md changed on disk since this page loaded — reloaded, nothing saved."
            return HTMLResponse(html("_profile_form.html", form_ctx(prof, error=err)), status_code=422)
        new = profile_md.render(profile_md.parse(text), {k: str(v) for k, v in form.items()})
        if new != text:
            path.write_text(new)
        return HTMLResponse(html("_profile_form.html", form_ctx(prof, saved=True)))

    @app.post("/p/{name}/profile/file/{key}", dependencies=[Depends(require_csrf)])
    def save_file(
        name: str, key: str, text: str = Form(""), prof: Profile = Depends(get_profile)
    ) -> HTMLResponse:
        if key not in RAW_FILES:
            return HTMLResponse("unknown file", status_code=404)
        if len(text.encode()) > MAX_TEXT_BYTES:
            err = "file too large (200 KB max) — nothing was saved."
            return HTMLResponse(html("_profile_file.html", file_ctx(prof, key, error=err)), status_code=422)
        text = _norm_newlines(text)
        path = prof.dir / RAW_FILES[key][0]
        notice = "Saved."
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
            if key == "base_resume":
                # resume_summary.json is keyed by the file's hash so it would regenerate anyway;
                # deleting it makes "next run re-summarises" explicit and drops the stale copy.
                (prof.data_dir / "resume_summary.json").unlink(missing_ok=True)
                notice = "Saved. The resume summary is stale and will be regenerated on the next run."
        return HTMLResponse(html("_profile_file.html", file_ctx(prof, key, notice=notice, saved=True)))

    @app.post("/p/{name}/profile/resume", dependencies=[Depends(require_csrf)])
    def upload_resume(
        name: str,
        file: UploadFile = File(...),
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        def fail(msg: str) -> HTMLResponse:
            return HTMLResponse(html("_profile_upload.html", upload_ctx(prof, error=msg)), status_code=422)

        data = file.file.read(resume_import.MAX_PDF_BYTES + 1)
        if len(data) > resume_import.MAX_PDF_BYTES:
            return fail("That file is over 5 MB — nothing was saved.")
        if not data.startswith(b"%PDF-"):
            return fail("That is not a PDF (no %PDF header) — nothing was saved.")
        try:
            text = resume_import.pdf_text(data)
        except Exception:
            return fail("Could not read that PDF — nothing was saved.")
        (prof.dir / "resume.pdf").write_bytes(data)

        notes = []
        suggestions: dict = {}
        doc_form = form_ctx(prof)
        if not text:
            notes.append("Saved, but no text could be extracted (scanned image?), so nothing was filled.")
        elif doc_form["doc"] is not None:
            found = resume_import.tier0(text)
            try:
                ext = resume_import.run_extract(router_for(prof, conn), text)
            except MissingPrompt:
                ext = None
                notes.append("The 'Profile extractor' prompt is missing from the vault's Prompts/Runtime.")
            if ext is None:
                notes.append(OFFLINE)
            suggestions = resume_import.build_suggestions(doc_form["doc"], found, ext)
            notes.append(f"{len(suggestions)} suggestion(s) from the resume — review them below, then Save.")
        out = html("_profile_upload.html", upload_ctx(prof, notice=" ".join(notes) or "Saved."))
        form = html("_profile_form.html", {**doc_form, "suggestions": suggestions, "oob": True})
        return HTMLResponse(out + form)

    @app.post("/p/{name}/profile/resume/markdown", dependencies=[Depends(require_csrf)])
    def resume_markdown(
        name: str,
        prof: Profile = Depends(get_profile),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> HTMLResponse:
        pdf = prof.dir / "resume.pdf"
        if not pdf.exists():
            err = "Upload a resume PDF first."
            return HTMLResponse(
                html("_profile_file.html", file_ctx(prof, "base_resume", error=err)), status_code=422
            )
        text = resume_import.pdf_text(pdf.read_bytes())
        try:
            res = resume_import.run_markdown(router_for(prof, conn), text) if text else None
        except MissingPrompt:
            res = None
        if res is None:
            err = "model offline (or the PDF has no text) — base_resume.md was not changed."
            return HTMLResponse(
                html("_profile_file.html", file_ctx(prof, "base_resume", error=err)), status_code=422
            )
        md, warnings = res
        return HTMLResponse(
            html(
                "_profile_file.html", file_ctx(prof, "base_resume", text=md, proposed=True, warnings=warnings)
            )
        )
