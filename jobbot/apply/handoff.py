"""Hand-off to the human in the bot's own browser tab: a purely visual overlay that points at
exactly what needs doing, plus a macOS notification and the window brought forward.

The overlay never changes a field value and never clicks anything on the form. It is two
scripts run with Playwright's evaluate (which works in cross-origin iframes, where the ATS form
often lives, and ignores the page's CSP):
- BANNER_JS, top-level page only: a fixed banner "jobbot needs your help - N items", one
  button per item; a click asks the frame holding that field to scroll it to the centre and
  focus it. It moves to the bottom of the window whenever it would cover a Submit button.
- FRAME_JS, every frame: an amber outline (inline style, !important) and a "jobbot: answer
  this" badge on each flagged field's container; green + ticked once the field holds a value.
Frames talk to the banner with postMessage (tagged with a per-injection token), so a
cross-origin form iframe works the same as a same-origin one. Both live in closed shadow roots
appended to <html> (site CSS can't restyle them; the form's own selectors can't find them) and
re-attach themselves when the page re-renders; the worker re-injects after a navigation."""

from __future__ import annotations

import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path

from jobbot.apply import forms
from jobbot.notify import notify

AMBER, GREEN = "#b45309", "#15803d"  # white text on both >= 4.5:1

FRAME_JS = r"""
(arg) => {
  const W = window, doc = document;
  if (W.__jobbotFrame) { W.__jobbotFrame.destroy(); delete W.__jobbotFrame; }
  const read = __READ_JS__;  // driver.READ_JS
  const submits = () => { try { return arg.submitSel ? [...doc.querySelectorAll(arg.submitSel)] : []; } catch (e) { return []; } };
  if (!arg.items.length && !submits().length) return false;
  const imp = s => s.split(';').filter(d => d.trim()).map(d => d + ' !important').join(';');
  const BOX = '.field-wrapper, .application-question, [data-field-path], fieldset, [role=group], [role=radiogroup]';
  const host = doc.createElement('div');
  host.style.cssText = imp('all:initial;position:fixed;top:0;left:0;width:0;height:0;z-index:2147483647;pointer-events:none');
  const root = host.attachShadow({mode: 'closed'});
  const items = arg.items.map(it => Object.assign({badge: null, box: null, done: false}, it));
  const find = it => {
    let el = null;
    try { el = it.sel ? doc.querySelector(it.sel) : null; } catch (e) { el = null; }
    if (!el) return null;
    let box = el.closest(BOX);
    if (!box) { box = el; while (box.parentElement && box.getBoundingClientRect().width < 40) box = box.parentElement; }
    return {el, box};
  };
  const over = (a, b) => a.right > b.left && a.left < b.right && a.bottom > b.top && a.top < b.bottom;
  const paint = (it, subRects) => {
    const f = find(it);
    if (it.box && (!f || f.box !== it.box)) { it.box.style.removeProperty('outline'); it.box.style.removeProperty('outline-offset'); }
    it.box = f ? f.box : null;
    if (!f) { if (it.badge) it.badge.style.setProperty('display', 'none', 'important'); return; }
    let v = '';
    try { v = String(read(f.el, it.opts || []) || '').trim(); } catch (e) { v = ''; }
    it.done = !!v;
    const c = it.done ? '__GREEN__' : '__AMBER__';
    f.box.style.setProperty('outline', '3px solid ' + c, 'important');
    f.box.style.setProperty('outline-offset', '2px', 'important');
    if (!it.badge) {
      it.badge = doc.createElement('div');
      it.badge.addEventListener('click', () => focusItem(it));
      root.appendChild(it.badge);
    }
    it.badge.textContent = it.done ? 'jobbot: ✓' : (it.draft ? 'jobbot: check this' : 'jobbot: answer this');
    const r = f.box.getBoundingClientRect();
    it.badge.style.cssText = imp('position:fixed;top:' + Math.max(0, r.top - 24) + 'px;right:' + Math.max(0, innerWidth - r.right) +
      'px;background:' + c + ';color:#fff;font:600 12px/16px -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;' +
      'padding:2px 7px;border-radius:4px;cursor:pointer;pointer-events:auto;white-space:nowrap;box-shadow:0 1px 3px rgba(0,0,0,.3)');
    const b = it.badge.getBoundingClientRect();
    if ((!r.width && !r.height) || subRects.some(s => over(b, s))) it.badge.style.setProperty('display', 'none', 'important');
  };
  const report = subRects => {
    const msg = {jobbot: 'state', token: arg.token, states: items.map(it => ({i: it.i, done: it.done})),
                 submit: subRects.map(r => ({top: r.top, bottom: r.bottom, left: r.left, right: r.right}))};
    try { W.top.postMessage(msg, '*'); } catch (e) {}
  };
  const refresh = () => {
    if (items.length && !host.isConnected) doc.documentElement.appendChild(host);
    const subRects = submits().map(s => s.getBoundingClientRect()).filter(r => r.width || r.height);
    items.forEach(it => paint(it, subRects));
    report(subRects);
  };
  const focusItem = it => {
    const f = find(it);
    if (!f) return;
    f.box.scrollIntoView({block: 'center'});
    let ctl = f.el;
    try { ctl = (it.opts && it.opts.length && doc.querySelector(it.opts[0])) || f.el; } catch (e) {}
    try { ctl.focus({preventScroll: true}); } catch (e) {}
    if (W !== W.top) {  // the top page scrolls this frame's field to its centre
      const r = f.box.getBoundingClientRect();
      try { W.top.postMessage({jobbot: 'rect', token: arg.token, top: r.top, height: r.height}, '*'); } catch (e) {}
    }
    refresh();
  };
  let queued = false;
  const soon = () => { if (queued) return; queued = true; setTimeout(() => { queued = false; refresh(); }, 60); };
  const onMsg = e => {
    const m = e.data;
    if (!m || m.jobbot !== 'focus' || m.token !== arg.token) return;
    const it = items.find(x => x.i === m.i);
    if (it) focusItem(it);
  };
  const obs = new MutationObserver(soon);  // a re-render replaced the form or dropped our host
  obs.observe(doc.documentElement, {childList: true, subtree: true});
  W.addEventListener('message', onMsg);
  doc.addEventListener('input', soon, true);
  doc.addEventListener('change', soon, true);
  doc.addEventListener('scroll', soon, {capture: true, passive: true});
  W.addEventListener('resize', soon);
  const timer = setInterval(refresh, 1000);
  W.__jobbotFrame = {
    destroy() {
      clearInterval(timer); obs.disconnect();
      W.removeEventListener('message', onMsg); W.removeEventListener('resize', soon);
      doc.removeEventListener('input', soon, true); doc.removeEventListener('change', soon, true);
      doc.removeEventListener('scroll', soon, {capture: true});
      items.forEach(it => { if (it.box) { it.box.style.removeProperty('outline'); it.box.style.removeProperty('outline-offset'); } });
      host.remove();
    },
  };
  refresh();
  return true;
}
"""

BANNER_JS = r"""
(arg) => {
  const W = window, doc = document;
  if (W.__jobbotBanner) { W.__jobbotBanner.destroy(); delete W.__jobbotBanner; }
  const imp = s => s.split(';').filter(d => d.trim()).map(d => d + ' !important').join(';');
  const el = (tag, css, text) => { const e = doc.createElement(tag); e.style.cssText = imp(css); if (text) e.textContent = text; return e; };
  const host = el('div', 'all:initial;position:fixed;top:0;left:0;width:0;height:0;z-index:2147483647;pointer-events:none');
  const root = host.attachShadow({mode: 'closed'});
  const FONT = 'font:13px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;';
  const bar = el('div', 'position:fixed;top:8px;left:50%;transform:translateX(-50%);width:min(640px, calc(100vw - 16px));' +
    'box-sizing:border-box;background:#fffbeb;color:#1c1917;border:2px solid __AMBER__;border-radius:8px;' +
    'box-shadow:0 4px 14px rgba(0,0,0,.25);' + FONT + 'pointer-events:auto;padding:8px 10px;max-height:45vh;overflow:auto;text-align:left');
  bar.setAttribute('role', 'region');
  bar.setAttribute('aria-label', 'jobbot');
  const head = el('div', 'display:flex;align-items:center;gap:8px;font-weight:600');
  const title = el('span', 'flex:1');
  title.setAttribute('role', 'status');
  const BTN = 'background:transparent;border:1px solid #78716c;border-radius:4px;cursor:pointer;color:inherit;' + FONT;
  const tog = el('button', BTN + 'padding:0 7px;font-weight:600', '–');
  tog.type = 'button';
  tog.setAttribute('aria-expanded', 'true');
  tog.setAttribute('aria-label', 'Collapse the jobbot list');
  const list = el('div', 'margin-top:4px');
  head.append(title, tog);
  bar.append(head, list);
  root.appendChild(bar);
  const post = (w, msg) => {
    try { w.postMessage(msg, '*'); } catch (e) {}
    let n = 0;
    try { n = w.length; } catch (e) { n = 0; }
    for (let k = 0; k < n; k++) { try { post(w[k], msg); } catch (e) {} }
  };
  const lines = arg.items.map(it => {
    const b = el('button', 'display:block;width:100%;text-align:left;background:transparent;border:0;padding:3px 4px;' +
      'border-radius:4px;color:inherit;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;' + FONT +
      (it.target ? 'cursor:pointer' : 'cursor:default'));
    b.title = it.label + (it.why ? ' — ' + it.why : '');  // one line each; the full text on hover
    b.type = 'button';
    b.dataset.i = String(it.i);
    if (it.target) b.addEventListener('click', () => post(W, {jobbot: 'focus', token: arg.token, i: it.i}));
    list.appendChild(b);
    return {it, b, done: false};
  });
  const render = () => {
    const left = lines.filter(l => !l.done).length;
    title.textContent = left ? 'jobbot needs your help — ' + left + ' item' + (left === 1 ? '' : 's') : arg.done;
    bar.style.setProperty('border-color', left ? '__AMBER__' : '__GREEN__', 'important');
    for (const l of lines) {
      l.b.textContent = (l.done ? '✓ ' : '○ ') + l.it.label + (l.it.why ? ' — ' + l.it.why : '');
      l.b.dataset.done = l.done ? '1' : '';
      l.b.style.setProperty('color', l.done ? '__GREEN__' : 'inherit', 'important');
    }
  };
  const frameEl = w => {  // the top-level <iframe> that (eventually) holds window w
    try { while (w && w !== W && w.parent !== W) w = w.parent; } catch (e) { return null; }
    if (!w || w === W) return null;
    return [...doc.querySelectorAll('iframe, frame')].find(f => f.contentWindow === w) || null;
  };
  const subs = new Map();  // source window -> its Submit buttons' rects, in that frame's viewport
  const place = () => {
    const h = bar.offsetHeight, H = innerHeight, b = bar.getBoundingClientRect();
    const rects = [];
    subs.forEach((rs, src) => {
      const fr = frameEl(src);
      if (src !== W && !fr) return;
      const o = fr ? fr.getBoundingClientRect() : {top: 0, left: 0};
      for (const r of rs) rects.push({top: r.top + o.top, bottom: r.bottom + o.top, left: r.left + o.left, right: r.right + o.left});
    });
    const hit = t => rects.some(r => r.bottom > t && r.top < t + h && r.right > b.left && r.left < b.right);
    const top = !hit(8) || hit(H - h - 8);
    bar.style.setProperty('top', top ? '8px' : 'auto', 'important');
    bar.style.setProperty('bottom', top ? 'auto' : '8px', 'important');
  };
  const onMsg = e => {
    const m = e.data;
    if (!m || m.token !== arg.token) return;
    if (m.jobbot === 'state') {
      for (const s of m.states || []) { const l = lines.find(x => x.it.i === s.i); if (l) l.done = !!s.done; }
      subs.set(e.source, m.submit || []);
      render(); place();
    } else if (m.jobbot === 'rect') {
      const fr = frameEl(e.source);
      if (fr) { const r = fr.getBoundingClientRect(); W.scrollBy(0, r.top + fr.clientTop + m.top + m.height / 2 - innerHeight / 2); }
    }
  };
  tog.addEventListener('click', () => {
    const open = list.style.display === 'none';
    list.style.setProperty('display', open ? 'block' : 'none', 'important');
    tog.textContent = open ? '–' : '+';
    tog.setAttribute('aria-expanded', String(open));
    tog.setAttribute('aria-label', open ? 'Collapse the jobbot list' : 'Expand the jobbot list');
    place();
  });
  const keep = () => { if (!host.isConnected) doc.documentElement.appendChild(host); place(); };
  const obs = new MutationObserver(() => { if (!host.isConnected) doc.documentElement.appendChild(host); });
  obs.observe(doc.documentElement, {childList: true});
  W.addEventListener('message', onMsg);
  W.addEventListener('scroll', place, {passive: true});
  W.addEventListener('resize', place);
  const timer = setInterval(keep, 1000);
  W.__jobbotBanner = {
    host, root,
    destroy() {
      clearInterval(timer); obs.disconnect();
      W.removeEventListener('message', onMsg); W.removeEventListener('scroll', place); W.removeEventListener('resize', place);
      host.remove();
    },
  };
  doc.documentElement.appendChild(host);
  render(); place();
  return true;
}
"""

CLEAR_JS = """() => { for (const k of ['__jobbotBanner', '__jobbotFrame'])
  if (window[k]) { window[k].destroy(); delete window[k]; } }"""


def _colour(js: str) -> str:
    return js.replace("__AMBER__", AMBER).replace("__GREEN__", GREEN)


@dataclass
class Item:
    """One thing the human has to do: the field (None = no field to point at: a reason only),
    its short label and why ("consent - answer it yourself", "no profile answer", ...)."""

    label: str
    why: str
    field: forms.Field | None = None
    draft: bool = False  # filled with a bot draft: check it (on the dashboard), nothing to answer

    def public(self) -> dict:
        return {"label": self.label, "why": self.why, "draft": self.draft}


def short(label: str, n: int = 60) -> str:
    s = " ".join(forms.core_label(label).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def item(f: forms.Field, why: str, draft: bool = False) -> Item:
    return Item(short(f.label or f.name or "this field"), why, f, draft)


def show(page, items: list[Item], done: str, submit_sel: str) -> None:
    """Inject (or replace) the overlay: banner in the top page, outlines/badges in every frame
    that holds a flagged field. `done` is the banner text once nothing is left."""
    from jobbot.apply.driver import READ_JS  # what's in a field now: one definition

    token = secrets.token_hex(8)
    banner = [
        {"i": n, "label": it.label, "why": it.why, "target": it.field is not None}
        for n, it in enumerate(items)
    ]
    page.main_frame.evaluate(_colour(BANNER_JS), {"items": banner, "done": done, "token": token})
    frames = page.frames
    frame_js = _colour(FRAME_JS).replace("__READ_JS__", READ_JS.strip())
    for k, fr in enumerate(frames):
        mine = [
            {"i": n, "sel": it.field.sel, "opts": it.field.option_sels, "draft": it.draft}
            for n, it in enumerate(items)
            if it.field is not None and (it.field.frame if it.field.frame < len(frames) else 0) == k
        ]
        try:  # every frame: those without items still report where their Submit button is
            fr.evaluate(frame_js, {"items": mine, "submitSel": submit_sel, "token": token})
        except Exception:  # noqa: BLE001 - detached / navigating frame
            continue


def present(page) -> bool:
    try:
        return bool(
            page.main_frame.evaluate(
                "() => !!(window.__jobbotBanner && window.__jobbotBanner.host.isConnected)"
            )
        )
    except Exception:  # noqa: BLE001
        return False


def clear(page) -> None:
    """Remove the overlay (before the bot clicks Submit, and from a confirmation page)."""
    for fr in getattr(page, "frames", []):
        try:
            fr.evaluate(CLEAR_JS)
        except Exception:  # noqa: BLE001
            continue


# --- desktop: notification + window to the front -------------------------------------------


def browser_pid(ps_output: str, user_data_dir: Path) -> int | None:
    """The browser process (not a --type= helper) running on this profile's browser dir."""
    flags = {f"--user-data-dir={user_data_dir}", f"--user-data-dir={user_data_dir.resolve()}"}
    for line in ps_output.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit() and "--type=" not in cmd and any(f in cmd for f in flags):
            return int(pid)
    return None


def bring_forward(page, user_data_dir: Path | None) -> None:
    """The bot's tab to the front of its window, and that Chromium window in front of other
    apps (NSRunningApplication by pid; macOS may refuse to steal focus - the notification
    still goes out). Best effort."""
    try:
        page.bring_to_front()
    except Exception:  # noqa: BLE001
        pass
    if user_data_dir is None:
        return
    try:
        ps = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=5)
        pid = browser_pid(ps.stdout, user_data_dir)
        if pid:
            js = f"ObjC.import('AppKit'); $.NSRunningApplication.runningApplicationWithProcessIdentifier({pid}).activateWithOptions(2)"
            subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", js], capture_output=True, timeout=5, check=False
            )
    except (OSError, subprocess.SubprocessError):
        pass


def desktop_alert(title: str, message: str, page=None, user_data_dir: Path | None = None) -> None:
    """macOS notification, then the bot's window forward. Tests replace this (conftest)."""
    notify(title, message)
    if page is not None:
        bring_forward(page, user_data_dir)
