/* jobbot dashboard: theme, density, keyboard nav, popovers, undo toast. Plain JS + HTMX. */
(function () {
  var root = document.documentElement;
  var store = {
    get: function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
  };

  // ---- theme: applied in <head> (see base.html) so there is no flash; this is the toggle ----
  var mql = window.matchMedia('(prefers-color-scheme: dark)');
  function applyTheme() {
    var saved = store.get('jobbot.theme');
    root.dataset.theme = saved || (mql.matches ? 'dark' : 'light');
    var b = document.getElementById('theme-toggle');
    if (b) b.setAttribute('aria-label', root.dataset.theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
  }
  window.jobbotApplyTheme = applyTheme;
  mql.addEventListener('change', applyTheme);

  // ---- density ----
  function applyDensity() { root.dataset.density = store.get('jobbot.density') || 'comfortable'; }
  applyDensity();

  // ---- keyboard navigation over #cards ----
  var idx = -1;
  function cards() { return Array.from(document.querySelectorAll('#cards .card')); }
  function select(i) {
    var c = cards();
    if (!c.length) return;
    c.forEach(function (el) { el.classList.remove('sel'); });
    idx = Math.max(0, Math.min(i, c.length - 1));
    c[idx].classList.add('sel');
    c[idx].scrollIntoView({ block: 'nearest' });
    loadDetail(c[idx]);
  }
  // split view: the selected card's posting is read in the right-hand pane
  function loadDetail(card) {
    var pane = document.getElementById('detail');
    if (!pane || !card) return;
    htmx.ajax('GET', '/p/' + document.body.dataset.profile + '/job/' + card.dataset.id, { target: '#detail', swap: 'innerHTML' });
  }
  function current() { var c = cards(); return idx >= 0 ? c[idx] : null; }

  function placePopover(pop, anchor) {
    var r = anchor.getBoundingClientRect();
    pop.style.position = 'fixed';
    pop.style.top = Math.min(r.bottom + 4, window.innerHeight - pop.offsetHeight - 8) + 'px';
    pop.style.left = Math.max(8, Math.min(r.left, window.innerWidth - pop.offsetWidth - 8)) + 'px';
  }

  document.addEventListener('DOMContentLoaded', function () {
    applyTheme();
    var tt = document.getElementById('theme-toggle');
    if (tt) tt.addEventListener('click', function () {
      store.set('jobbot.theme', root.dataset.theme === 'dark' ? 'light' : 'dark');
      applyTheme();
    });
    document.querySelectorAll('[data-density-set]').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b.dataset.densitySet === root.dataset.density));
      b.addEventListener('click', function () {
        store.set('jobbot.density', b.dataset.densitySet);
        applyDensity();
        document.querySelectorAll('[data-density-set]').forEach(function (x) {
          x.setAttribute('aria-pressed', String(x.dataset.densitySet === root.dataset.density));
        });
      });
    });
    var help = document.getElementById('help');
    var helpBtn = document.getElementById('help-btn');
    if (helpBtn && help) helpBtn.addEventListener('click', function () { help.showModal(); });
  });

  document.addEventListener('keydown', function (e) {
    var t = e.target.tagName;
    if (t === 'INPUT' || t === 'SELECT' || t === 'TEXTAREA' || e.metaKey || e.ctrlKey) return;
    var help = document.getElementById('help');
    if (e.key === '?' && help) { help.open ? help.close() : help.showModal(); return; }
    if (e.key === 'j') { select(idx + 1); return; }
    if (e.key === 'k') { select(idx - 1); return; }
    var c = current();
    if (!c) return;
    if (e.key === 's') { var s = c.querySelector('.star-btn'); if (s) s.click(); }
    else if (e.key === 'x' || e.key === 'a' || e.key === 'b') {
      var p = c.querySelector({ x: '.pop-reasons', a: '.pop-applied:not(.pop-apply)', b: '.pop-apply' }[e.key]);
      if (p) { p.showPopover(); }
    }
    else if (e.key === 'o') { var l = c.querySelector('.open-posting'); if (l) window.open(l.href, '_blank', 'noopener'); }
    else if (e.key === 'e') { var w = c.querySelector('.row3'); if (w) w.classList.toggle('open'); }
  });

  // ---- delegated clicks: why/gaps chevron, card selection ----
  document.addEventListener('click', function (e) {
    var chev = e.target.closest('.chev');
    if (chev) { chev.closest('.row3').classList.toggle('open'); return; }
    var card = e.target.closest('#cards .card');
    if (!card) return;
    // in the split view the title selects (the detail pane shows the posting); elsewhere it links
    if (e.target.closest('.title') && document.getElementById('detail')) { e.preventDefault(); select(cards().indexOf(card)); return; }
    if (!e.target.closest('a, button, form, details, [popover]')) select(cards().indexOf(card));
  });

  // popovers: position next to their trigger button, focus the first control
  document.addEventListener('toggle', function (e) {
    var pop = e.target;
    if (!pop.matches || !pop.matches('[popover]') || e.newState !== 'open') return;
    var card = pop.closest('.card');
    var anchor = card ? card.querySelector('[popovertarget="' + pop.id + '"]') : null;
    if (anchor) placePopover(pop, anchor);
    var first = pop.querySelector('button, input');
    if (first) first.focus();
  }, true);

  // ---- undo toast: after any card action, show "Starred X — Undo" for 10s ----
  var toastTimer = null;
  function toast(msg) {
    var old = document.getElementById('toast');
    if (old) old.remove();
    var el = document.createElement('div');
    el.id = 'toast'; el.className = 'toast'; el.setAttribute('role', 'status');
    el.innerHTML = '<span></span><button type="button">Undo</button>';
    el.querySelector('span').textContent = msg + ' —';
    el.querySelector('button').addEventListener('click', undo);
    document.body.appendChild(el);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.remove(); }, 10000);
    var u = document.getElementById('undo-btn');
    if (u) u.hidden = false;
  }
  function undo() {
    var u = document.getElementById('undo-btn');
    if (u) htmx.trigger(u, 'jobbot:undo');
  }
  document.addEventListener('DOMContentLoaded', function () {
    var u = document.getElementById('undo-btn');
    if (u) u.addEventListener('htmx:afterRequest', function () { location.reload(); });
  });

  // ---- the apply bot needs you: site-wide pop-up. Polls a read-only endpoint every 10s; a
  // dismissed one stays dismissed until its state (status / note / items) changes - its key. ----
  var ATTN_KEY = 'jobbot.attn.dismissed';
  var attnBack = null;  // where focus was before the pop-up took it
  function attnDismissed() { try { return JSON.parse(store.get(ATTN_KEY) || '[]'); } catch (e) { return []; } }
  function attnClose(dismiss) {
    var d = document.getElementById('attn');
    if (!d || !d.open) return;
    if (dismiss) store.set(ATTN_KEY, JSON.stringify(attnDismissed().concat([d.dataset.key]).slice(-50)));
    var hadFocus = d.contains(document.activeElement);
    d.close();
    if (hadFocus && attnBack && attnBack.focus) attnBack.focus();
    attnBack = null;
  }
  function attnShow(a) {
    var d = document.getElementById('attn');
    if (!a) { attnClose(false); return; }
    if (d && d.open && d.dataset.key === a.key) return;
    if (!d) {
      d = document.createElement('dialog');
      d.id = 'attn'; d.className = 'attn';
      d.setAttribute('role', 'alertdialog');
      d.setAttribute('aria-labelledby', 'attn-t');
      d.setAttribute('aria-describedby', 'attn-d');
      d.innerHTML = '<b id="attn-t"></b><div id="attn-d"><p class="small"></p><ul class="small"></ul></div>' +
        '<span class="row-btns"><button type="button" class="btn-ghost">Dismiss</button>' +
        '<a class="btn btn-primary" href="#">Open the job</a></span>';
      d.querySelector('button').addEventListener('click', function () { attnClose(true); });
      d.addEventListener('keydown', function (e) { if (e.key === 'Escape') { e.preventDefault(); attnClose(true); } });
      document.body.appendChild(d);
    }
    d.dataset.key = a.key;
    d.querySelector('#attn-t').textContent = (a.ready ? 'Ready to submit: ' : 'The bot needs your help finishing ') +
      a.company + ' — ' + a.title;
    d.querySelector('p').textContent = a.ready ? 'Review it and click Confirm submit on its card.'
      : a.status === 'needs_human' ? 'In the bot’s browser window (marked in amber):'
      : 'In the bot’s browser window (marked in amber), then Confirm submit on its card:';
    var ul = d.querySelector('ul');
    ul.textContent = '';
    a.items.forEach(function (t) { var li = document.createElement('li'); li.textContent = t; ul.appendChild(li); });
    ul.hidden = !a.items.length;
    d.querySelector('a').href = a.url;
    var ae = document.activeElement;
    var typing = ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT' || ae.isContentEditable);
    if (!d.open) d.show();  // show() moves focus into the dialog...
    if (typing) ae.focus();  // ...but never away from something you're typing in
    else if (!d.contains(ae)) { attnBack = ae; d.querySelector('a').focus(); }
  }
  function attnPoll() {
    var prof = document.body.dataset.profile;
    if (!prof || !window.fetch) return;
    fetch('/p/' + encodeURIComponent(prof) + '/apply/attention', { headers: { Accept: 'application/json' } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) return;
        var gone = attnDismissed();
        attnShow(data.items.filter(function (a) { return gone.indexOf(a.key) < 0; })[0] || null);
      })
      .catch(function () { /* dashboard restarting: next tick */ });
  }
  document.addEventListener('DOMContentLoaded', function () { attnPoll(); setInterval(attnPoll, 10000); });
  // Esc anywhere closes it too, unless a popover / the help dialog is the thing being closed
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    var other = null;
    try { other = document.querySelector(':popover-open, dialog[open]:not(#attn)'); } catch (err) { other = null; }
    if (!other) attnClose(true);
  });

  // live filter swapped the card list: forget the old keyboard selection
  document.body.addEventListener('htmx:afterSwap', function (e) { if (e.detail.target.id === 'results') idx = -1; });

  // htmx doesn't swap error responses by default; the Search criteria form answers a rejected
  // save with 422 + the form re-rendered with the message, so let that one through.
  document.body.addEventListener('htmx:beforeSwap', function (e) {
    if (e.detail.xhr.status === 422) e.detail.shouldSwap = true;
  });

  // The action buttons live inside the card they replace (outerHTML swap), so afterRequest /
  // afterSwap fire on detached nodes and never reach <body>. Stash the toast text on
  // beforeRequest and act on htmx:load, which fires on the freshly inserted card.
  var pendingToast = null;
  document.body.addEventListener('htmx:beforeRequest', function (e) {
    var el = e.detail.elt;
    pendingToast = el && el.dataset ? el.dataset.toast || null : null;
  });
  document.body.addEventListener('htmx:load', function (e) {
    var card = e.detail.elt;
    if (!card || !card.classList || !card.classList.contains('card')) return;
    if (pendingToast) { toast(pendingToast); pendingToast = null; }
    var page = document.body.dataset.page;
    var leaves = (page === 'queue' && (card.dataset.dismissed || card.dataset.applied || card.dataset.starred))
      || (page === 'shortlist' && (card.dataset.dismissed || card.dataset.applied || !card.dataset.starred));
    if (leaves) {
      card.classList.add('gone');
      setTimeout(function () {
        card.remove();
        var n = document.getElementById('count');
        if (n) n.textContent = cards().length;
        if (idx >= 0) select(idx);
        if (!cards().length) { var em = document.getElementById('empty'); if (em) em.hidden = false; }
      }, 250);
    } else if (idx >= 0 && cards()[idx] === card) {
      card.classList.add('sel');
      loadDetail(card);  // notes / status changed: refresh the pane too
    }
  });
})();
