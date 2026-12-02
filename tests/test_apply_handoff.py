"""The hand-off overlay in a real headless Chromium (handoff.show on a local page with a
same-origin iframe): banner lists the items, a click scrolls the field into view and focuses
it, the outline turns green and the line is ticked once the field holds a value, and no form
value is ever changed."""

from __future__ import annotations

import os

import pytest

from jobbot.apply import forms, handoff

INNER = (
    "<label for=c>Do you agree to the Arbitration Agreement?</label>"
    "<input type=checkbox id=c data-jobbot=c>"
    "<div style='height:1600px'></div>"
    "<div class=field-wrapper><label for=t>My pronouns are</label><input id=t data-jobbot=t value=''></div>"
)
PAGE = f"""<!doctype html><body style="margin:0">
<form><div class=field-wrapper><label for=a>Current Company</label><input id=a data-jobbot=a value="Acme"></div>
<div class=field-wrapper><label for=b>Why us?</label><textarea id=b data-jobbot=b>Drafted.</textarea></div></form>
<div style="height:1800px"></div>
<iframe id=f srcdoc="{INNER}" style="width:600px;height:2200px;border:0"></iframe>
<button type=submit id=go>Submit application</button>
</body>"""


@pytest.fixture(scope="module")
def browser():
    try:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"playwright unavailable: {e}")
    try:
        b = pw.chromium.launch(headless=True, executable_path=os.environ.get("JOBBOT_TEST_CHROMIUM") or None)
    except Exception as e:  # noqa: BLE001
        pw.stop()
        pytest.skip(f"no Chromium for Playwright ({str(e).splitlines()[0][:80]})")
    yield b
    b.close()
    pw.stop()


def _field(key: str, kind: str, label: str, frame: int) -> forms.Field:
    sel = f'[data-jobbot="{key}"]'
    opts = [sel] if kind == "checkbox" else []  # a lone checkbox is its own option (EXTRACT_JS)
    return forms.Field(key=key, kind=kind, label=label, required=True, sel=sel, frame=frame,
                       options=["I agree"] * len(opts), option_sels=opts)  # fmt: skip


VALUES = """() => [document, document.getElementById('f').contentDocument].flatMap(d =>
  [...d.querySelectorAll('input, textarea')].map(e => [e.id, e.value, e.checked]))"""
LINES = "() => [...window.__jobbotBanner.root.querySelectorAll('button[data-i]')].map(b => [b.textContent, b.dataset.done])"
OUTLINE = "s => getComputedStyle(document.querySelector(s).closest('.field-wrapper') || document.querySelector(s)).outlineColor"


def test_overlay_points_at_fields_and_changes_nothing(browser):
    page = browser.new_page(viewport={"width": 1000, "height": 700})
    page.set_content(PAGE)
    page.wait_for_function("document.getElementById('f').contentDocument.getElementById('t')")
    frame = page.frames[1]
    before = page.evaluate(VALUES)
    items = [
        handoff.item(_field("b", "textarea", "Why us?", 0), "drafted by the bot - check it", draft=True),
        handoff.item(_field("c", "checkbox", "Do you agree to the Arbitration Agreement?", 1), "consent"),
        handoff.item(_field("t", "text", "[Optional, if other] My pronouns are", 1), "no profile answer"),
        handoff.Item("captcha - solve it in this window", ""),  # no field: a line, nothing to click
    ]
    handoff.show(page, items, "All set - click Confirm submit", "button[type=submit]")
    assert handoff.present(page)
    page.wait_for_function("window.__jobbotBanner.root.textContent.includes('3 items')")
    lines = page.evaluate(LINES)
    assert [t for t, _ in lines] == [
        "✓ Why us? — drafted by the bot - check it",  # already holds the draft
        "○ Do you agree to the Arbitration Agreement? — consent",
        "○ My pronouns are — no profile answer",  # [asides] dropped
        "○ captcha - solve it in this window",
    ]
    assert page.evaluate(OUTLINE, '[data-jobbot="b"]') == "rgb(21, 128, 61)", "drafted: green"
    assert frame.evaluate(OUTLINE, '[data-jobbot="t"]') == "rgb(180, 83, 9)", "amber until answered"
    assert page.evaluate("scrollY") == 0

    # a real click on the third line: the iframe's field is scrolled to the middle and focused
    box = page.evaluate(
        "() => { const r = window.__jobbotBanner.root.querySelectorAll('button[data-i]')[2]"
        ".getBoundingClientRect(); return [r.x + 20, r.y + r.height / 2]; }"
    )
    page.mouse.click(*box)
    page.wait_for_function("scrollY > 2000")
    assert frame.evaluate("document.activeElement.id") == "t"
    y = frame.locator("#t").bounding_box()["y"]
    assert 100 < y < 600, f"field in view, near the centre (y={y})"

    page.keyboard.type("he/him")  # the human answers it (the bot never types here)
    page.wait_for_function(
        "window.__jobbotBanner.root.querySelectorAll('button[data-i]')[2].dataset.done === '1'"
    )
    assert frame.evaluate(OUTLINE, '[data-jobbot="t"]') == "rgb(21, 128, 61)"
    assert "2 items" in page.evaluate("window.__jobbotBanner.root.textContent")
    after = page.evaluate(VALUES)
    assert after == [[i, "he/him" if i == "t" else v, ch] for i, v, ch in before], "only the human's typing"

    frame.check("#c")
    page.wait_for_function(
        "window.__jobbotBanner.root.querySelectorAll('button[data-i]')[1].dataset.done === '1'"
    )
    handoff.clear(page)
    assert not handoff.present(page)
    assert frame.evaluate(OUTLINE, '[data-jobbot="t"]') in ("rgb(0, 0, 0)", "rgba(0, 0, 0, 0)")
    page.close()


def test_banner_says_all_set_and_steps_off_the_submit_button(browser):
    page = browser.new_page(viewport={"width": 1000, "height": 700})
    page.set_content(
        "<body style='margin:0'><button type=submit style='display:block;margin:0 auto;width:600px;height:60px'>"
        "Submit</button><div style='height:3000px'></div></body>"
    )
    handoff.show(page, [], "All set - click Confirm submit on the dashboard", "button[type=submit]")
    page.wait_for_function("window.__jobbotBanner.root.textContent.includes('All set')")
    bar = page.evaluate(
        "() => { const r = window.__jobbotBanner.root.firstElementChild.getBoundingClientRect(); return [r.top, r.bottom]; }"
    )
    assert bar[0] > 500, f"Submit is at the top: the banner moved to the bottom ({bar})"
    page.mouse.wheel(0, 400)
    page.wait_for_function("window.__jobbotBanner.root.firstElementChild.getBoundingClientRect().top < 50")
    page.close()


def test_browser_pid_picks_the_browser_process_for_this_profile(tmp_path):
    d = tmp_path / "browser"
    ps = (
        f"  101 /x/Chromium --type=renderer --user-data-dir={d}\n"
        f"  100 /x/Chromium --no-first-run --user-data-dir={d} about:blank\n"
        "  99 /x/Chromium --user-data-dir=/elsewhere\n"
    )
    assert handoff.browser_pid(ps, d) == 100
    assert handoff.browser_pid("  99 /x/Chromium --user-data-dir=/elsewhere\n", d) is None
