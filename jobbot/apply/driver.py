"""The browser side of apply-with-bot: one persistent, headed Chromium context per profile
(profiles/<name>/data/browser/), one tab per posting, one worker at a time (data/apply.lock).

fill_form() opens the ATS form, extracts its questions from the DOM, fills what the profile
answers (forms.plan, then the Tier-1 field mapper for the rest), reads every field back
(review_fields: what's in it now and who put it there) and takes pre_submit.png. It never
clicks Submit - process() does that, and only past apply.assert_may_submit()."""

from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from jobbot import apply, db, records, reviews
from jobbot.apply import Stop, forms, handoff, inbox
from jobbot.config import REPO, Profile, Settings

CONFIRM_TIMEOUT = 30 * 60  # then a "waiting for you" note; it keeps waiting while the tab is open
POLL = 2.0
WAITING = ("needs_human", "awaiting_final_confirm", "failed")  # a tab left open for the human
HUMAN_SUBMIT = "submitted by you in the bot window"
WAITING_NOTE = "waiting for you - finish in the bot window, then Confirm submit (or submit there yourself)"
log_prefix = "[apply]"

# Collects the form's questions and stamps each control with data-jobbot="<n>" so the
# Python side can address it without guessing selectors. Groups radios/checkboxes per
# question; Ashby yes/no button pairs become kind "yesno".
EXTRACT_JS = r"""
(submitSel) => {
  const txt = el => el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
  window.__jobbotN = window.__jobbotN || 0;
  const stamp = el => { if (!el.dataset.jobbot) el.dataset.jobbot = String(++window.__jobbotN);
                        return `[data-jobbot="${el.dataset.jobbot}"]`; };
  const submit = submitSel && document.querySelector(submitSel);
  if (submitSel && !submit) return [];  // not the ATS form's frame (cookie banner, embedding site)
  const root = (submit && submit.closest('form')) || document;
  const groupOf = el => el.closest('[data-field-path], .application-question, fieldset');
  const groupLabel = g => !g ? '' : txt(g.querySelector('.application-label .text') ||
      g.querySelector('.application-label') || g.querySelector('legend') || g.querySelector('label'));
  const ownLabel = el => {
    const ids = el.getAttribute('aria-labelledby');
    if (ids) { const t = ids.split(/\s+/).map(i => txt(document.getElementById(i))).join(' ').trim(); if (t) return t; }
    if (el.labels && el.labels.length) { const t = txt(el.labels[0]); if (t) return t; }
    return el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
  };
  const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const reqGroup = g => !!(g && g.querySelector('label[class*="_required"]'));
  const out = [], groups = new Map();
  for (const el of root.querySelectorAll('input, select, textarea')) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image', 'search'].includes(type)) continue;
    if (el.getAttribute('aria-hidden') === 'true' || el.disabled) continue;
    const g = groupOf(el);
    const path = (g && g.dataset && g.dataset.fieldPath) || '';
    if (g && g.querySelector('button[data-option]')) {
      if (!groups.has(g)) {
        const f = {key: '', kind: 'yesno', label: groupLabel(g), required: reqGroup(g), sel: stamp(g), id: '',
          name: el.name || '', path, options: [...g.querySelectorAll('button[data-option]')].map(b => ({label: txt(b), sel: stamp(b)}))};
        groups.set(g, f); out.push(f);
      }
      continue;
    }
    if (type === 'radio' || type === 'checkbox') {
      // radios inside another field's container are their own group (Ashby: SMS-consent radios
      // under Phone), not that field, and not required unless they say so
      const side = type === 'radio' && g && el.name &&
        !!g.querySelector('input:not([type=radio]):not([type=checkbox]):not([type=hidden]), select, textarea');
      const gk = side ? 'name:' + el.name : (g || el.name);
      let f = groups.get(gk);
      if (!f) {
        f = {key: '', kind: type, label: g && !side ? groupLabel(g) : (side ? el.name : ownLabel(el)),
             required: !side && reqGroup(g), sel: stamp(side ? el : (g || el)),
             id: '', name: el.name || '', path: side ? '' : path, options: []};
        groups.set(gk, f); out.push(f);
      }
      f.options.push({label: txt(el.labels && el.labels[0]) || el.value, sel: stamp(el)});
      if (el.required) f.required = true;
      continue;
    }
    if (type !== 'file' && !visible(el)) continue;
    const kind = el.getAttribute('role') === 'combobox' ? 'combobox' : el.tagName === 'SELECT' ? 'select'
               : el.tagName === 'TEXTAREA' ? 'textarea' : type === 'file' ? 'file' : 'text';
    // Greenhouse uploads: the input's own label is "Attach"; the group names it and says if it's required
    const fg = type === 'file' ? el.closest('[role=group][aria-labelledby]') : null;
    const label = (g && g.matches('[data-field-path], .application-question') ? groupLabel(g) : '')
      || (fg ? txt(document.getElementById(fg.getAttribute('aria-labelledby'))) : '') || ownLabel(el);
    out.push({key: '', kind, label, required: el.required || el.getAttribute('aria-required') === 'true' || reqGroup(g)
        || !!(fg && fg.getAttribute('aria-required') === 'true'),
      sel: stamp(el), id: el.id || '', name: el.name || '', path,
      options: kind === 'select' ? [...el.options].filter(o => o.value !== '').map(o => ({label: txt(o), sel: ''})) : []});
  }
  for (const f of out) {
    if (/[*✱]/.test(f.label)) f.required = true;
    f.label = f.label.replace(/[*✱]/g, '').trim();
    f.key = f.id || f.path || f.name || f.sel;
  }
  return out;
}
"""


# What's in one field now, as text ("" = empty): typed text, the chosen option(s), a react-select
# value, an uploaded file's name. Mirrors EXTRACT_JS's labels so values match option labels.
READ_JS = r"""
(el, optSels) => {
  const txt = e => e ? e.textContent.replace(/\s+/g, ' ').trim() : '';
  const doc = el.ownerDocument;
  if (optSels.some(Boolean)) return optSels.map(s => s && doc.querySelector(s))
    .filter(o => o && (o.checked || o.getAttribute('aria-pressed') === 'true'))
    .map(o => txt(o.labels && o.labels[0]) || o.value || txt(o)).join(', ');
  if (el.tagName === 'SELECT') return el.value ? txt(el.selectedOptions[0]) : '';
  if (el.type === 'file') return el.files && el.files.length ? el.files[0].name : '';
  if (el.getAttribute('role') === 'combobox' && !el.value) {
    const c = el.closest('[class*="control"]') || el.parentElement;
    const v = c ? c.querySelectorAll('[class*="single-value"], [class*="singleValue"], [class*="multi-value__label"]') : [];
    return [...v].map(txt).join(', ');
  }
  return el.value || '';
}
"""


def extract_fields(page, submit_sel: str, static_options: dict[str, list[str]]) -> list[forms.Field]:
    """Every frame's form controls (a careers page may embed the ATS form in an iframe).
    Field.frame indexes page.frames; keys from child frames are prefixed to stay unique."""
    fields: list[forms.Field] = []
    seen: set[str] = set()
    for i, fr in enumerate(page.frames):
        try:
            raw = fr.evaluate(EXTRACT_JS, submit_sel)
        except Exception:  # noqa: BLE001 - cross-origin frame mid-navigation, about:blank, ...
            continue
        for d in raw:
            f = forms.Field.from_dom(d)
            if not f.options and f.key in static_options:
                f.options = static_options[f.key]
            f.frame = i
            f.key = f"{i}:{f.key}" if i else f.key
            base, n = f.key, 2
            while f.key in seen:  # Ashby: the SMS-consent radios reuse the Phone input's name
                f.key, n = f"{base}#{n}", n + 1
            seen.add(f.key)
            fields.append(f)
    return fields


def _first_visible(page, sel: str):
    """First visible match of `sel` in any frame, or None."""
    for fr in page.frames:
        try:
            loc = fr.locator(sel).filter(visible=True).first
            if loc.count():
                return loc
        except Exception:  # noqa: BLE001
            continue
    return None


def _first_empty_input(page):
    """First visible, empty text box in any frame (the code prompt, not the filled form)."""
    sel = "input:not([type=hidden]):not([type=file]):not([type=checkbox]):not([type=radio])"
    for fr in page.frames:
        try:
            loc = fr.locator(sel).filter(visible=True)
            for i in range(loc.count()):
                if not loc.nth(i).input_value():
                    return loc.nth(i)
        except Exception:  # noqa: BLE001
            continue
    return None


def _page_text(page) -> str:
    out = []
    for fr in page.frames:
        try:
            out.append(fr.inner_text("body"))
        except Exception:  # noqa: BLE001
            continue
    return "\n".join(out)


APPLY_BUTTON = re.compile(r"^\s*apply( now| here| for this (job|position|role))?\s*$", re.I)


def _open_form(page) -> None:
    """Generic sites: the description page often hides the form behind an "Apply" button."""
    for fr in page.frames:
        for role in ("button", "link"):
            loc = fr.get_by_role(role, name=APPLY_BUTTON).filter(visible=True).first
            try:
                if loc.count():
                    loc.click()
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                    page.wait_for_timeout(2500)
                    return
            except Exception:  # noqa: BLE001
                continue


# --- executing actions -------------------------------------------------------------------


def _click_option(scope, sel: str) -> None:
    # JS click works on visually-hidden radio/checkbox inputs and fires React's handlers;
    # don't untick an already-ticked box
    scope.locator(sel).first.evaluate(
        "e => { if (!(e.checked || e.getAttribute('aria-pressed') === 'true')) e.click(); }"
    )


def _choose_combobox(page, scope, f: forms.Field, value: str) -> bool:
    """react-select / autocomplete: focus (the input itself is ~3px wide, not clickable), type,
    pick from the *visible* options (pages keep hidden role=option lists around, e.g. the
    phone-country picker). DECLINE: open the list untyped and pick its "don't wish to answer"."""
    box = scope.locator(f.sel).first
    box.focus()
    city_box = not f.options and "," in value and value != forms.DECLINE  # free-text location search
    if value == forms.DECLINE:
        page.keyboard.press("ArrowDown")
    else:
        page.keyboard.type(forms.city_query(value) if city_box else value, delay=40)
    opts = scope.locator("[role=option]:visible")
    try:
        opts.first.wait_for(timeout=8000)
    except Exception:  # noqa: BLE001 - no suggestions
        page.keyboard.press("Escape")
        return False
    page.wait_for_timeout(500)  # async suggestion lists settle
    texts = [t.strip() for t in opts.all_inner_texts()]
    pick = forms.pick_city(texts, value) if city_box else forms.pick_option(texts, value)
    if pick is None:
        page.keyboard.press("Escape")
        return False
    opts.nth(texts.index(pick)).click()
    return True


def execute(page, act: forms.Action, resume: Path) -> bool:
    f = act.field
    scope = page.frames[f.frame] if f.frame < len(page.frames) else page.main_frame
    loc = scope.locator(f.sel).first
    if act.op == "upload":
        loc.set_input_files(str(resume) if act.value == "resume" else act.value)
    elif act.op == "fill":
        loc.fill(act.value)
    elif f.kind == "select":
        loc.select_option(label=act.value)
    elif f.kind in ("radio", "checkbox", "yesno"):
        _click_option(scope, f.option_sels[f.options.index(act.value)])
    elif f.kind == "combobox":
        return _choose_combobox(page, scope, f, act.value)
    return True


def _scope(page, f: forms.Field):
    return page.frames[f.frame] if f.frame < len(page.frames) else page.main_frame


def field_value(page, f: forms.Field) -> str | None:
    """What the field holds now ("" = empty), or None if it's no longer on the page."""
    loc = _scope(page, f).locator(f.sel).first
    try:
        return loc.evaluate(READ_JS, f.option_sels, timeout=3000).strip() if loc.count() else None
    except Exception:  # noqa: BLE001 - frame navigated / detached
        return None


def clear_field(page, f: forms.Field) -> bool:
    """Empty a field the bot didn't fill. True if it reads back empty. A radio group or yes/no
    pair can't be un-answered, so those are only flagged."""
    scope = _scope(page, f)
    loc = scope.locator(f.sel).first
    try:
        if f.kind in ("text", "textarea"):
            loc.fill("")
        elif f.kind == "select":
            loc.select_option(value="", timeout=3000)
        elif f.kind == "checkbox":
            for sel in f.option_sels:
                scope.locator(sel).first.evaluate("e => { if (e.checked) e.click(); }")
        elif f.kind == "combobox":
            if loc.input_value():
                loc.fill("")
            else:  # react-select: Backspace in the empty input removes the chosen value
                loc.focus()
                page.keyboard.press("Backspace")
                page.keyboard.press("Escape")
        else:
            return False
    except Exception:  # noqa: BLE001
        return False
    return field_value(page, f) == ""


def review_fields(
    page,
    fields: list[forms.Field],
    typed: dict[str, forms.Action],
    human: list[forms.Field],
    missing: list[forms.Field],
    source_text: str,
) -> list[dict]:
    """Every field with what it holds now and where that came from, for the card. A value the
    bot didn't type (browser autofill, a page default, an ATS's saved candidate profile) that
    isn't in the profile is cleared from an optional field; on a required field it's flagged."""
    haystack = forms.squash(source_text)
    asks = {f.key for f in human}
    unanswered = {f.key for f in missing}
    out = []
    for f in fields:
        v = field_value(page, f)
        if v is None and f.key in typed:  # Greenhouse swaps the file input for a "resume.pdf" chip
            v = "resume.pdf" if typed[f.key].op == "upload" else typed[f.key].value
        if v is None:
            continue
        label = " ".join((f.label or f.name or f.key).split())
        if f.kind == "file":  # Greenhouse labels both file inputs "Attach"
            label = f"{label} ({f.id or f.name})"
        row = {"label": label, "value": v, "required": f.required, "flag": True}
        if f.key in asks:
            row["source"] = "you must answer this yourself"
        elif f.key in typed:
            row |= {"source": typed[f.key].source, "flag": typed[f.key].source == "drafted answer"}
        elif v and not f.required and forms.squash(v) not in haystack:
            if clear_field(page, f):
                row |= {"value": "", "source": f"cleared by the bot - held “{v}”, not typed by the bot"}
            else:
                row["source"] = "already in the field - not typed by the bot (couldn't clear it)"
        elif v:
            row["source"] = "already in the field - not typed by the bot"
        else:
            row |= {
                "source": "no answer" if f.key in unanswered else "left empty",
                "flag": f.key in unanswered,
            }
        out.append(row)
    return out


def visible_captcha(page):
    """The captcha frame the human has to solve, or None."""
    for fr in page.frames[1:]:
        try:
            el = fr.frame_element()
            box = el.bounding_box()
            visible = bool(box and box["width"] > 30 and box["height"] > 30 and el.is_visible())
        except Exception:  # noqa: BLE001 - frame went away
            continue
        if forms.is_captcha_frame(fr.url, visible):
            return fr
    return None


def _captcha_stop(page, fr) -> Stop:
    """needs_human, pointing the overlay at the captcha's <iframe> (stamped in its parent)."""
    items = []
    try:
        fr.frame_element().evaluate("e => e.setAttribute('data-jobbot', 'captcha')")
        parent = page.frames.index(fr.parent_frame) if fr.parent_frame in page.frames else 0
        f = forms.Field(key="captcha", kind="captcha", label="Captcha", required=True,
                        sel='[data-jobbot="captcha"]', frame=parent)  # fmt: skip
        items = [(f, "captcha - solve it in this window")]
    except Exception:  # noqa: BLE001 - frame went away
        pass
    return Stop("needs_human", "captcha - finish in the open tab", items)


# --- fill ----------------------------------------------------------------------------------


class Ctx:
    """What one application needs: the profile's text, answers, the router, the inbox env."""

    def __init__(self, prof: Profile, settings: Settings, conn, router, posting, email: str):
        self.prof, self.settings, self.conn, self.router, self.posting = prof, settings, conn, router, posting
        self.email = email
        self.url, self.handler = apply.target(conn, posting) or (None, None)
        self.profile_md = (prof.dir / "profile.md").read_text() if (prof.dir / "profile.md").exists() else ""
        sa = prof.dir / "screening_answers.md"
        self.answers = forms.profile_answers(self.profile_md, email)
        self.screening = forms.parse_screening(
            sa.read_text() if sa.exists() else "", posting["company"] or ""
        )
        # a tailored resume for this posting (data/tailored/<id>-<label>.pdf, newest name wins,
        # written by the /apply skill) beats the profile's resume.pdf
        tailored = sorted((prof.data_dir / "tailored").glob(f"{posting['id']}-*.pdf"))
        self.resume = tailored[-1] if tailored else prof.dir / "resume.pdf"
        self.receipts = apply.receipts_dir(prof.data_dir, posting["id"])
        self.screening_md = sa.read_text() if sa.exists() else ""
        self.drafts: list[dict] = []  # free-text answers the model generated: always human-reviewed
        self.human: list[forms.Field] = []  # required consent questions: the human answers them
        self.fields: list[dict] = []  # review_fields(): every field, value now, source
        self.help: list[handoff.Item] = []  # what the overlay points the human at
        self.form_fields: list[forms.Field] = []  # every field extracted (gone = page moved on)
        self.asked: set[int] = set()  # page texts already put to is_confirmation_page
        self.cover_why = "required cover letter - write it yourself"


def preflight(c: Ctx) -> str:
    """Checks that need no browser. Returns the form URL or raises Stop(needs_human)."""
    if c.handler is None:
        raise Stop("needs_human", "bot can't apply here (Workday / LinkedIn / Indeed / no apply link)")
    if not c.resume.exists():
        raise Stop("needs_human", f"no resume: add profiles/{c.prof.name}/resume.pdf")
    if not c.answers.get("full_name"):
        raise Stop("needs_human", f"profiles/{c.prof.name}/profile.md isn't filled in (Full name is empty)")
    if not forms.EMAIL_RE.match(c.email or ""):
        raise Stop("needs_human", "no application email set")
    return c.url


def source_text(c: Ctx) -> str:
    """What a model-given value must appear in verbatim: the profile minus its "(template
    hint)" text, the screening answers, the derived answers."""
    profile = re.sub(r"\([^)]*\)", " ", c.profile_md)
    return profile + " " + " ".join(c.screening.values()) + " " + " ".join(c.answers.values())


def _map_unknown(c: Ctx, unknown: list[forms.Field]) -> tuple[list[forms.Action], list[forms.Field]]:
    """The "Form field mapper", MAPPER_BATCH fields per call."""
    actions: list[forms.Action] = []
    left: list[forms.Field] = []
    for i in range(0, len(unknown), forms.MAPPER_BATCH):
        a, rest = _map_batch(c, unknown[i : i + forms.MAPPER_BATCH], split=True)
        actions += a
        left += rest
    return actions, left


def _map_batch(c: Ctx, batch: list[forms.Field], split: bool) -> tuple[list[forms.Action], list[forms.Field]]:
    """One mapper call. A reply that doesn't parse (cut off, malformed) is retried once as two
    half-size calls; whatever still fails is logged by label and left unanswered."""
    from jobbot.models.router import NeedsHuman

    mapping = None
    if c.router is not None:
        try:
            payload = forms.mapper_payload(batch, c.profile_md, c.answers, c.screening)
            mapping = c.router.run("map_form_field", payload, forms.FieldMapping).data
        except NeedsHuman as e:
            if split and len(batch) > 1 and "invalid JSON" in e.reason:
                h = len(batch) // 2
                a1, l1 = _map_batch(c, batch[:h], split=False)
                a2, l2 = _map_batch(c, batch[h:], split=False)
                return a1 + a2, l1 + l2
            labels = "; ".join(forms.core_label(f.label)[:50] for f in batch)
            print(f"{log_prefix} field mapper failed for [{labels}]: {e.reason[:300]}", flush=True)
    return forms.accept_mapping(batch, mapping, source_text(c))


def _draft_free_text(
    c: Ctx, free: list[forms.Field]
) -> tuple[list[forms.Action], list[dict], list[forms.Field]]:
    """Paragraph questions -> the vault's "Screening answers" prompt (Tier 1 in local_only).
    Canonical answers are filled as is; generated ones are filled as drafts and recorded so
    the human reviews/edits them before Submit (always, whatever confirm_before_submit says)."""
    from jobbot.models.router import NeedsHuman
    from jobbot.resume import get_resume_summary

    result = None
    if c.router is not None:
        try:
            summary = get_resume_summary(c.prof, c.router, c.settings.vault_path)
            payload = {
                "screening_answers_md": c.screening_md,
                "profile_md": c.profile_md,
                "resume_summary": json.dumps(summary.model_dump(), ensure_ascii=False),
                "title": c.posting["title"] or "",
                "company": c.posting["company"] or "",
                "posting_text": (c.posting["description"] or "")[:1500],
                "questions_json": json.dumps([f.label for f in free], ensure_ascii=False),
            }
            result = c.router.run("screening_answers", payload, forms.ScreeningAnswers).data
        except (NeedsHuman, OSError) as e:
            print(f"{log_prefix} screening answers unavailable: {str(e)[:200]}", flush=True)
    return forms.accept_drafts(free, result, source_text(c))


# A file input's "Enter manually" (Greenhouse) / "paste" twin in the same question: click it once.
MANUAL_JS = r"""el => {
  const box = el.closest('[role=group], .field-wrapper, .application-question, [data-field-path], fieldset');
  const btn = box && [...box.querySelectorAll('button')].find(b => /enter manually|paste|type (it )?(in|here)/i.test(b.textContent));
  if (!btn) return false;
  if (!box.querySelector('textarea')) btn.click();
  return true;
}"""


def _manual_entry(page, f: forms.Field, root: str, static: dict, seen: dict) -> forms.Field | None:
    """The textarea behind a cover-letter file input's "Enter manually" button, or None."""
    try:
        if not _scope(page, f).locator(f.sel).first.evaluate(MANUAL_JS):
            return None
        page.wait_for_timeout(700)
    except Exception:  # noqa: BLE001
        return None
    # ponytail: matched by id/label ("cover_letter_text"); a site naming it otherwise gets the .txt upload
    for g in extract_fields(page, root, static):
        if g.key not in seen and g.frame == f.frame and g.kind == "textarea" and forms.is_cover_letter(g):
            seen[g.key] = g
            return g
    return None


def _draft_cover_letter(c: Ctx) -> str | None:
    """One short letter from the base resume + profile + posting (vault "Cover letter" prompt,
    Tier 1 in local_only). None - with the reason in c.cover_why - if there's no model, no
    resume, or the draft fails forms.accept_cover_letter (too long / a number not in the resume)."""
    from jobbot.models.router import NeedsHuman

    own = c.prof.dir / "base_resume.md"
    path = own if own.exists() else c.settings.vault_path / "Templates" / "Base resume.md"
    resume = path.read_text() if path.exists() else ""
    if c.router is None or not resume.strip():
        c.cover_why = "required cover letter - no model / base resume: write it yourself"
        return None
    posting = (c.posting["description"] or "")[:1500]
    payload = {
        "profile_md": c.profile_md,
        "base_resume": resume,
        "title": c.posting["title"] or "",
        "company": c.posting["company"] or "",
        "posting_text": posting,
    }
    try:
        res = c.router.run("cover_letter", payload, forms.CoverLetter)
    except (NeedsHuman, KeyError, OSError) as e:  # KeyError: no prompt / no ladder
        print(f"{log_prefix} cover letter unavailable: {str(e)[:200]}", flush=True)
        c.cover_why = "required cover letter - the model couldn't draft one: write it yourself"
        return None
    text, why = forms.accept_cover_letter(res.data, " ".join([resume, source_text(c), posting]))
    if text is None:
        print(f"{log_prefix} cover letter draft not used: {why}", flush=True)
        c.cover_why = f"required cover letter - {why}: write it yourself"
    return text


def _cover_letter(
    page, c: Ctx, fields: list[forms.Field], root: str, static: dict, seen: dict
) -> tuple[list[forms.Action], list[dict], list[forms.Field]]:
    """A *required* cover letter (an optional one is left empty by forms.plan): one short draft,
    typed into the form's manual-entry box, or - when there's only a file input - written to
    receipts/<id>/cover_letter.txt and uploaded. Always a draft the human reviews on the card."""
    text = _draft_cover_letter(c)
    if text is None:
        return [], [], fields
    actions, drafts = [], []
    for f in fields:
        target, file = f, ""
        if f.kind == "file":
            target = _manual_entry(page, f, root, static, seen) or f
            if target is f:
                file = str(c.receipts / "cover_letter.txt")
                Path(file).write_text(text + "\n")
        actions.append(forms.Action(target, "upload" if file else "fill", file or text, "drafted answer"))
        drafts.append({"key": target.key, "sel": target.sel, "frame": target.frame, "question": "Cover letter",
                       "draft": text, "final": text, "written": text} | ({"file": file} if file else {}))  # fmt: skip
    return actions, drafts, []


def fill_form(page, c: Ctx, shot: str = "pre_submit.png") -> Path:
    """Fill everything the profile answers; read every field back into c.fields; screenshot;
    return the screenshot path. Required consent questions are left untouched in c.human for
    the human. Raises Stop(needs_human) for a captcha, a hard-no field, or a required field
    with no answer - after filling what it could, so the human finishes less by hand."""
    url = preflight(c)
    page.goto(url, wait_until="domcontentloaded")
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:  # noqa: BLE001 - long-polling pages never go idle; the DOM is there
        pass
    if (cap := visible_captcha(page)) is not None:
        raise _captcha_stop(page, cap)
    # generic sites: whole page (its first submit button may be a site-search form)
    root = "" if c.handler is apply.generic else c.handler.SUBMIT
    if c.handler is apply.generic and len(extract_fields(page, root, {})) < 2:
        _open_form(page)
        if len(extract_fields(page, root, {})) < 2:
            raise Stop("needs_human", "no application form found on the page - open it yourself")
    static = c.handler.options(page.content())
    seen: dict[str, forms.Field] = {}
    typed: dict[str, forms.Action] = {}
    missing: list[forms.Field] = []
    for _ in range(3):  # re-extract: answering a question can reveal a follow-up
        new = [f for f in extract_fields(page, root, static) if f.key not in seen]
        if not new:
            break
        seen |= {f.key: f for f in new}
        c.form_fields = list(seen.values())
        actions, unknown, human = forms.plan(new, c.answers, c.screening, c.handler.STANDARD)
        c.human += human
        left: list[forms.Field] = []
        cover = [f for f in unknown if forms.is_cover_letter(f)]
        free = [f for f in unknown if f not in cover and forms.is_free_text(f)]
        unknown = [f for f in unknown if f not in cover and f not in free]
        if cover:
            more, drafts, still = _cover_letter(page, c, cover, root, static, seen)
            actions += more
            c.drafts += drafts
            left += still
        if free:
            more, drafts, still = _draft_free_text(c, free)
            actions += more
            c.drafts += drafts
            left += still
        if unknown:
            more, still = _map_unknown(c, unknown)
            actions += more
            left += still
        for a in actions:
            if a.fallback and any(forms.is_pronoun_choice(t.field) for t in typed.values()):
                continue  # a pronoun option was picked: the "if other, my pronouns are" box stays empty
            try:
                ok = execute(page, a, c.resume)
            except Exception as e:  # noqa: BLE001
                print(f"{log_prefix} {a.field.label[:50]!r}: {type(e).__name__}", flush=True)
                ok = False
            if ok:
                typed[a.field.key] = a
            else:
                left.append(a.field)
        missing = [f for f in left if f.required]
        if missing:
            break
    c.fields = review_fields(page, list(seen.values()), typed, c.human, missing, source_text(c))
    c.help = [handoff.item(f, "consent - answer it yourself") for f in c.human]
    c.help += [
        handoff.Item(
            handoff.short(d["question"]),
            "drafted by the bot - check it on the dashboard",
            seen[d["key"]],
            True,
        )
        for d in c.drafts
        if d["key"] in seen
    ]
    if missing:
        page.screenshot(path=str(c.receipts / "needs_human.png"), full_page=True)
        labels = "; ".join(" ".join(f.label.split()) or f.key for f in missing)
        raise Stop(
            "needs_human",
            f"no profile answer for {len(missing)} required: {labels}",
            [(f, c.cover_why if forms.is_cover_letter(f) else "no profile answer") for f in missing],
        )
    if (cap := visible_captcha(page)) is not None:
        raise _captcha_stop(page, cap)
    out = c.receipts / shot
    page.screenshot(path=str(out), full_page=True)
    return out


# --- submit --------------------------------------------------------------------------------


def _enter_code(page, c: Ctx, code: str) -> None:
    box = _first_visible(
        page,
        "input[autocomplete=one-time-code], input[id*=code i], input[name*=code i], input[aria-label*=code i]",
    ) or _first_empty_input(page)
    if box is None:
        raise Stop(
            "needs_human", f"got the emailed code but found no box for it - enter {code} in the open tab"
        )
    box.click()
    page.keyboard.type(code, delay=60)  # one box or N single-char boxes: typing advances focus
    page.keyboard.press("Enter")
    page.wait_for_timeout(2000)
    if box.is_visible():
        # ponytail: "last visible submit-ish button" = the code prompt's own button on the forms
        # seen so far; a site that puts it elsewhere ends at needs_human after the retries
        for fr in reversed(page.frames):
            btns = fr.get_by_role("button", name=re.compile(r"submit|verify|confirm|continue", re.I))
            btns = btns.filter(visible=True)
            if btns.count():
                btns.last.click()
                return


def submit_and_confirm(page, c: Ctx) -> None:
    """Click Submit (gate already passed), handle an emailed code/link, decide the outcome.
    Raises Stop(failed|needs_human) unless it clearly went through."""
    from jobbot.models.router import NeedsHuman

    since = datetime.now(UTC) - timedelta(seconds=60)  # slack for mail-server clock skew
    btn = _first_visible(page, c.handler.SUBMIT)
    if btn is None:
        raise Stop("needs_human", "couldn't find the Submit button - submit in the open tab")
    btn.click()
    env = c.prof.env()
    for _ in range(4):
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(2000)
        if (cap := visible_captcha(page)) is not None:
            raise _captcha_stop(page, cap)
        text = _page_text(page)
        kind = forms.classify_page(text)
        if kind == "submitted":
            return
        if kind == "error":
            line = next((ln for ln in text.splitlines() if forms.FORM_ERROR.search(ln)), "")
            raise Stop("failed", f"form rejected on submit: {line.strip()[:120]}")
        if kind == "code":
            imap_user = (env.get("IMAP_USER") or "").lower()
            if c.email.lower() != imap_user:
                raise Stop(
                    "needs_human",
                    f"code sent to {c.email}; the bot only reads {imap_user or 'no inbox'} - enter it in the open tab",
                )
            found = inbox.wait_for(env, since)
            if found.code:
                _enter_code(page, c, found.code)
            elif found.link:
                tab = page.context.new_page()
                tab.goto(found.link, wait_until="domcontentloaded")
                tab.wait_for_timeout(3000)
                tab.close()
            continue
        # unclear: ask the model once
        try:
            res = c.router.run("is_confirmation_page", {"page_text": text[:3000]}, forms.ConfirmationResult)
        except NeedsHuman:
            raise Stop("needs_human", "couldn't tell whether it went through - check the open tab") from None
        if res.data.submitted is True:
            return
        if res.data.submitted is False:
            raise Stop("failed", f"not submitted: {res.data.evidence[:120]}")
        raise Stop("needs_human", "couldn't tell whether it went through - check the open tab")
    raise Stop("needs_human", "still on the form after the code - check the open tab")


def write_edits(page, c: Ctx) -> None:
    """Put the human's saved edits (final != written) into the still-open form, then mark
    them written. Re-read under BEGIN IMMEDIATE so a concurrent "Save edits" isn't lost."""
    conn, pid = c.conn, c.posting["id"]
    wrote: dict[int, str] = {}
    for i, d in enumerate(apply.drafts(apply.get(conn, pid))):
        if d["final"] != d["written"]:
            fr = d.get("frame") or 0
            loc = (page.frames[fr] if 0 < fr < len(page.frames) else page).locator(d["sel"]).first
            if d.get("file"):  # cover letter uploaded as a .txt: rewrite it, upload it again
                Path(d["file"]).write_text(d["final"] + "\n")
                loc.set_input_files(d["file"])
            else:
                loc.fill(d["final"])
            wrote[i] = d["final"]
    if not wrote:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        items = apply.drafts(apply.get(conn, pid))
        for i, text in wrote.items():
            if items[i]["final"] == text:
                items[i]["written"] = text
        apply.save_drafts(conn, pid, items)
    finally:
        conn.execute("COMMIT")
    _shot(page, c, "pre_submit.png")


def wait_for_confirm(
    conn,
    posting_id: int,
    sleep: Callable[[float], None] = time.sleep,
    on_tick: Callable[[], str | None] | None = None,
) -> str:
    """Block until the human confirms or cancels, calling on_tick every poll (write saved edits
    into the form, watch the tab). on_tick may end the wait itself: "closed" (the tab / window
    was closed -> failed) or "submitted" (the human submitted in the tab). No timeout while the
    tab is open: past CONFIRM_TIMEOUT the card just says it's waiting for you. Returns the
    status seen."""
    waited = 0.0
    while True:
        got = on_tick() if on_tick else None
        if got == "closed":
            apply.transition(
                conn, posting_id, ("awaiting_final_confirm",), "failed", "browser tab closed before submit"
            )
            return "failed"
        if got:
            return got
        row = apply.get(conn, posting_id)
        status = row["status"] if row else None
        if status != "awaiting_final_confirm":
            return status or "cancelled"
        if waited >= CONFIRM_TIMEOUT and not (row["error"] or "").startswith(WAITING_NOTE):
            conn.execute(
                "UPDATE applications SET error = ? || COALESCE(' · ' || error, ''), updated_at = datetime('now')"
                " WHERE posting_id = ? AND status = 'awaiting_final_confirm'",
                (WAITING_NOTE, posting_id),
            )
        sleep(POLL)
        waited += POLL


# --- hand-off to the human ------------------------------------------------------------------


def _show(page, c: Ctx, status: str, items: list[handoff.Item]) -> None:
    done = (
        "All set - click Confirm submit on the dashboard, or submit here yourself"
        if status == "awaiting_final_confirm"
        else "All answered - submit here yourself (jobbot will notice), or Retry with bot on the dashboard"
    )
    try:
        handoff.show(page, items, done, c.handler.SUBMIT if c.handler else "")
    except Exception as e:  # noqa: BLE001 - the overlay is a help, never a reason to fail
        print(f"{log_prefix} overlay: {type(e).__name__}: {str(e)[:120]}", flush=True)


def _handoff(page, c: Ctx, status: str, reason: str = "") -> None:
    """The run needs the human (needs_human / awaiting_final_confirm): the overlay in the tab,
    the list for the dashboard pop-up (applications.answers.help), a macOS notification and
    the bot's window to the front. Best effort: never fails the application."""
    items = c.help or ([handoff.Item(reason, "")] if reason else [])
    # no tab (preflight: no resume, ...): nothing to point at in a window; the card shows the reason
    apply.save_answers(c.conn, c.posting["id"], help=[it.public() for it in items] if page else [])
    if page is not None:
        _show(page, c, status, items)
    company = c.posting["company"] or "?"
    msg = (
        f"jobbot needs your help — {company}: {len(items)} item{'' if len(items) == 1 else 's'}"
        if items
        else f"Ready to submit — {company}"
    )
    if c.settings.notify:
        handoff.desktop_alert("jobbot", msg, page, c.prof.data_dir / "browser")


def human_submitted(page, c: Ctx) -> bool:
    """Did the human submit in this tab? The form is gone (its fields - or, if none were read,
    its Submit button - no longer on the page) AND the page reads as a confirmation: Tier-0
    text first, the router's is_confirmation_page only when that's unclear, once per page text."""
    if c.form_fields:
        if any(field_value(page, f) is not None for f in c.form_fields[:5]):
            return False
    elif c.handler is None or _first_visible(page, c.handler.SUBMIT) is not None:
        return False
    text = _page_text(page)
    kind = forms.classify_page(text)
    if kind != "unclear" or c.router is None or not text.strip():
        return kind == "submitted"
    key = hash(text[:3000])
    if key in c.asked:
        return False
    c.asked.add(key)
    try:
        res = c.router.run("is_confirmation_page", {"page_text": text[:3000]}, forms.ConfirmationResult)
    except Exception:  # noqa: BLE001 - NeedsHuman, offline: not proven, keep watching
        return False
    return res.data.submitted is True


def _record_human_submit(page, c: Ctx) -> bool:
    """The human clicked Submit in the bot's tab (hard rule 1 is about the bot clicking it; this
    only records what they did): post_submit.png, `submitted` with a note, one `applied` review."""
    conn, pid = c.conn, c.posting["id"]
    handoff.clear(page)
    _shot(page, c, "post_submit.png")
    cur = conn.execute(
        "UPDATE applications SET status = 'submitted', submitted_at = datetime('now'), receipt_dir = ?,"
        " error = ?, updated_at = datetime('now')"
        f" WHERE posting_id = ? AND status IN ({', '.join('?' * len(WAITING))})",
        (str(c.receipts), HUMAN_SUBMIT, pid, *WAITING),
    )
    if cur.rowcount != 1:
        return False
    if not reviews.state_for(conn, pid).applied:
        reviews.mark_applied(conn, pid, c.prof.name, date.today().isoformat(), HUMAN_SUBMIT)
    _record(c, HUMAN_SUBMIT)
    print(f"{log_prefix} {pid} -> submitted ({HUMAN_SUBMIT})", flush=True)
    return True


def watch(page, c: Ctx) -> None:
    """A tab left open for the human (needs_human / failed): record a submit they did there
    themselves; put the overlay back after a navigation. Never raises."""
    try:
        if page.is_closed():
            return
        row = apply.get(c.conn, c.posting["id"])
        if row is None or row["status"] not in WAITING:
            return
        if human_submitted(page, c):
            _record_human_submit(page, c)
        elif row["status"] == "needs_human" and c.help and not handoff.present(page):
            _show(page, c, "needs_human", c.help)
    except Exception as e:  # noqa: BLE001 - a dead tab must not stop the worker
        print(f"{log_prefix} watch {c.posting['id']}: {type(e).__name__}", flush=True)


def _tick(page, c: Ctx, others) -> str | None:
    """Every poll while waiting for Confirm."""
    for p, oc in others:
        watch(p, oc)
    if page.is_closed():
        return "closed"
    if human_submitted(page, c) and _record_human_submit(page, c):
        return "submitted"
    write_edits(page, c)
    if not handoff.present(page):  # a navigation / re-render dropped it
        _show(page, c, "awaiting_final_confirm", c.help)
    return None


def process(page, c: Ctx, others=()) -> bool:
    """One approved posting, end to end. Returns True if the tab should stay open. While this
    one waits for Confirm, the worker does nothing else but watch `others` (tabs left open
    earlier, as (page, Ctx)): one application at a time."""
    conn, pid = c.conn, c.posting["id"]
    try:
        try:
            fill_form(page, c)
        finally:  # needs_human too: the card shows what's in the form either way
            apply.save_answers(
                conn,
                pid,
                drafts=c.drafts,
                fields=c.fields,
                human=[" ".join(f.label.split()) for f in c.human],
            )
        # drafted answers / consent questions: review is not optional
        if c.settings.confirm_before_submit or c.drafts or c.human:
            if not apply.transition(conn, pid, ("filling",), "awaiting_final_confirm"):
                return False  # cancelled while filling
            while True:
                _handoff(page, c, "awaiting_final_confirm")
                status = wait_for_confirm(conn, pid, on_tick=lambda: _tick(page, c, others))
                if status == "cancelled":
                    return False
                if status != "confirmed":  # submitted by the human in the tab, or the tab was closed
                    return status == "submitted"
                write_edits(page, c)  # edits saved right before the Confirm click
                left = [f for f in c.human if not field_value(page, f)]
                if not left:
                    break
                # the human hasn't answered a consent question in the tab: never submit, ask again
                still = [" ".join(f.label.split()) for f in left]
                drafted = [it for it in c.help if it.draft]
                c.help = [handoff.item(f, "consent - still unanswered") for f in left] + drafted
                apply.transition(
                    conn,
                    pid,
                    ("confirmed",),
                    "awaiting_final_confirm",
                    "Still unanswered: " + "; ".join(still),
                )
        handoff.clear(page)
        apply.assert_may_submit(conn, pid, c.settings.confirm_before_submit)
        submit_and_confirm(page, c)
    except Stop as s:
        apply.transition(conn, pid, apply.ACTIVE, s.status, s.reason)
        _shot(page, c, f"{s.status}.png")
        if s.status == "needs_human":
            c.help = [handoff.item(f, why) for f, why in s.items] + c.help
            _handoff(page, c, "needs_human", s.reason)
        return True
    except apply.NotApproved as e:
        apply.transition(conn, pid, apply.ACTIVE, "failed", str(e))
        return True
    except Exception as e:  # noqa: BLE001 - one broken form must not kill the worker
        apply.transition(conn, pid, apply.ACTIVE, "failed", f"{type(e).__name__}: {str(e)[:250]}")
        _shot(page, c, "failed.png")
        return True
    _shot(page, c, "post_submit.png")
    conn.execute(
        "UPDATE applications SET status = 'submitted', submitted_at = datetime('now'), receipt_dir = ?,"
        " error = NULL, updated_at = datetime('now') WHERE posting_id = ? AND status = 'submitting'",
        (str(c.receipts), pid),
    )
    reviews.mark_applied(conn, pid, c.prof.name, date.today().isoformat(), "submitted by jobbot")
    _record(c, "jobbot")
    return False


def _record(c: Ctx, by: str) -> None:
    """Strict application record: JD, URL, the exact resume uploaded, the cover letter sent."""
    letter = c.receipts / "cover_letter.txt"
    records.record(
        c.conn, c.prof.data_dir, c.posting["id"], resume=c.resume,
        cover_letter=letter.read_text() if letter.exists() else None, by=by,
    )  # fmt: skip


def _shot(page, c: Ctx, name: str) -> None:
    try:
        page.screenshot(path=str(c.receipts / name), full_page=True)
    except Exception:  # noqa: BLE001 - the tab may be gone
        pass


# --- worker ----------------------------------------------------------------------------------


def build_router(prof: Profile, settings: Settings, conn):
    from jobbot.config import load_models_config
    from jobbot.models.prompts import PromptStore
    from jobbot.models.providers import build_providers
    from jobbot.models.router import Router

    cfg = load_models_config(prof.models_path)  # borrows the cover_letter ladder if the profile lacks one
    return Router(
        cfg,
        PromptStore(settings.vault_path),
        conn,
        build_providers(cfg, prof.env()),
        allow_opus=settings.allow_opus,
    )


def launch(pw, prof: Profile):
    d = prof.data_dir / "browser"
    d.mkdir(parents=True, exist_ok=True)
    return pw.chromium.launch_persistent_context(str(d), headless=False, no_viewport=True)


def lock(prof: Profile):
    """The per-profile apply lock (file object, held while open) or None if a worker has it."""
    prof.data_dir.mkdir(parents=True, exist_ok=True)
    f = (prof.data_dir / "apply.lock").open("w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


def posting_row(conn, posting_id: int):
    return conn.execute("SELECT * FROM postings WHERE id = ?", (posting_id,)).fetchone()


def run_worker(prof: Profile, settings: Settings, sleep: Callable[[float], None] = time.sleep) -> int:
    """Process approved postings serially in one headed persistent context; stay alive while
    any tab was left open for the human (needs_human / failed / submitted by them) so it isn't
    closed under them, watching those tabs for a submit the human does there. Returns how many
    postings were processed; 0 straight away if a worker is running."""
    from playwright.sync_api import sync_playwright

    held = lock(prof)
    if held is None:
        print(f"{log_prefix} worker already running for {prof.name}", flush=True)
        return 0
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    done, last = 0, 0.0
    kept: list = []  # (page, Ctx) left open for the human
    try:
        with sync_playwright() as pw:
            ctx = None
            while True:
                gap_ok = done == 0 or time.monotonic() - last >= settings.min_seconds_between
                pid = apply.claim_next(conn) if done < settings.max_applications_per_run and gap_ok else None
                if pid is not None:
                    row = posting_row(conn, pid)
                    app_row = apply.get(conn, pid)
                    c = Ctx(
                        prof, settings, conn, build_router(prof, settings, conn), row, app_row["email"] or ""
                    )
                    try:
                        preflight(c)
                    except Stop as s:  # no browser needed to know this
                        apply.transition(conn, pid, apply.ACTIVE, s.status, s.reason)
                        if s.status == "needs_human":
                            _handoff(None, c, "needs_human", s.reason)
                        continue
                    if ctx is None:
                        ctx = launch(pw, prof)
                    try:
                        page = ctx.new_page()
                    except Exception:  # noqa: BLE001 - the human closed the window: reopen it
                        ctx = launch(pw, prof)
                        page = ctx.new_page()
                    last = time.monotonic()
                    print(f"{log_prefix} {pid} {row['company']} - {row['title']}", flush=True)
                    keep = process(page, c, kept)
                    done += 1
                    print(f"{log_prefix} {pid} -> {apply.get(conn, pid)['status']}", flush=True)
                    if keep:
                        kept.append((page, c))
                    elif not page.is_closed():
                        page.close()
                    continue
                for p, kc in kept:
                    watch(p, kc)
                waiting = conn.execute("SELECT 1 FROM applications WHERE status = 'approved'").fetchone()
                tabs_open = any(not p.is_closed() for p, _ in kept)
                if not tabs_open and not (waiting and done < settings.max_applications_per_run):
                    break
                sleep(3)
            if ctx is not None:
                ctx.close()
    finally:
        conn.close()
        held.close()
    return done


def worker_running(prof: Profile) -> bool:
    held = lock(prof)
    if held is None:
        return True
    held.close()
    return False


def start_worker(prof: Profile) -> None:
    """Spawn `jobbot apply --worker` detached (own session), so a dashboard reload/restart
    doesn't kill an application mid-fill. No-op if one is already running."""
    if worker_running(prof):
        return
    logs = prof.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    out = (logs / "apply.log").open("a")
    subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "jobbot.cli", "--profile", prof.name, "apply", "--worker"],
        cwd=REPO,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
