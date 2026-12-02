/*
 * dashboard.js — the patient dashboard page (#976). Plain script, no build.
 *
 * ONE FAILING SERVICE MUST NOT BLANK THE PAGE. Each panel loads through its
 * own call and shows its own loading and error state; the card itself also
 * reports, per source, what could not be read (`unavailable`).
 *
 * DETAIL IS A DISCLOSURE, NOT A HOVER POPOVER. The EPS summary and a
 * diagnosis's detail open on an explicit action (click, tap, Enter/Space) and
 * STAY until closed, or until another chip is chosen. Esc closes. Where the
 * device has real hover (DashboardCapability: hover AND fine pointer), hover
 * additionally opens the EPS summary as an accelerator — never the only way in.
 *
 * All patient text is written with textContent. Nothing from the server is
 * parsed as HTML.
 */
(function () {
  'use strict';

  var root = document.getElementById('dashboard');
  if (!root) { return; }
  var guid = root.getAttribute('data-patient-guid');
  var cap = window.DashboardCapability || { hasHover: false };

  var DASH = '—';

  /* Limit verdicts come from the SERVER (app/dashboard/limits.py, MDR class
   * IIa). The page renders them and never compares a value to a limit. */
  var LIMIT_TEXT = {
    inside: 'inom gräns', below: 'under gräns', above: 'över gräns',
    no_limit: 'ingen gräns', unit_mismatch: 'ej bedömd — enheten skiljer',
    conflict: 'ej bedömd — vårdplanerna har olika gränser',
    invalid_limit: 'ej bedömd — gränsen är ogiltig', not_numeric: 'ej bedömd — textvärde',
    unknown: 'ej bedömd — vårdplanerna kunde inte läsas'
  };
  var LIMIT_SYMBOL = { above: '▲', below: '▼' };

  // #1014: patient-generated data (PGD) has a different legal status from data
  // produced or endorsed by healthcare. Opt-in on the platform: only
  // "patient_generated" is ever set; an unmarked value is healthcare data.
  var ORIGIN_PATIENT_TEXT = 'Patientgenererad data – registrerad av patienten, inte av vården';
  var ORIGIN_HEALTHCARE_TEXT = 'Vård (producerad eller godkänd av vården)';
  function isPatientGenerated(r) { return !!r && r.dataOrigin === 'patient_generated'; }
  function limitRange(l) {
    if (!l) { return null; }
    var has = function (v) { return v !== null && v !== undefined; };
    var f = function (v) { return String(v).replace('.', ','); };
    var u = l.unit ? ' ' + l.unit : '';
    var loInc = l.lowInclusive !== false, hiInc = l.highInclusive !== false;
    if (has(l.low) && has(l.high) && loInc && hiInc) { return f(l.low) + '–' + f(l.high) + u; }
    var parts = [];
    if (has(l.low)) { parts.push((loInc ? '≥ ' : '> ') + f(l.low)); }
    if (has(l.high)) { parts.push((hiInc ? '≤ ' : '< ') + f(l.high)); }
    return parts.join(' och ') + u;
  }
  /* Where a limit comes from, in words (operator 2026-11-12: the CarePlan's
   * goal first, else the range in the CarePlan's PlanDefinition). */
  function limitSource(l) {
    if (!l || !l.sourceKind) { return null; }
    var pd = l.planDefinitionName ? l.planDefinitionName + (l.planDefinitionVersion ? ' v' + l.planDefinitionVersion : '') : 'PlanDefinition';
    // #987: plan.pdhc holds RECOMMENDED NORMAL limits; ACTION limits are set
    // per patient in request.pdhc. Say which this is, and whose value it is.
    var who = SET_BY_TEXT[l.setBy] || SET_BY_TEXT.unknown;
    return l.sourceKind === 'care_plan_goal'
      ? 'Åtgärdsgräns i patientens vårdplan ' + l.carePlanGuid + ' (' + who + ')' + (l.description ? ' — ' + l.description : '')
      : 'Rekommenderat normalintervall i ' + pd + ' — ingen åtgärdsgräns satt för patienten (vårdplan ' + l.carePlanGuid + ')';
  }
  var SET_BY_TEXT = {
    requester: 'satt av beställaren',
    plan_recommended: 'oförändrad från planens rekommendation',
    mixed: 'delvis satt av beställaren',
    unknown: 'ursprung okänt'
  };

  // What one panel learned that another draws: the card's diagnoses (ICD-11
  // onset/abatement markers) and the plan data (T0, done markers).
  var shared = { diagnoses: [], planData: null };
  var planResolve;
  var planReady = new Promise(function (r) { planResolve = r; });

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    return n;
  }

  function panel(id) {
    var p = document.getElementById(id);
    return {
      node: p,
      status: p.querySelector('[data-role="status"]'),
      body: p.querySelector('[data-role="body"]')
    };
  }

  /* fetch JSON, and turn every failure into a sentence for THIS panel. A
   * refusal names itself ({error, message}); 503 `undetermined` means nobody
   * could check, which is not the same as "you may not". */
  function getJson(url) {
    return fetch(url, {
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    }).then(function (res) {
      var type = res.headers.get('content-type') || '';
      if (type.indexOf('application/json') === -1) {
        if (res.redirected || res.status === 401) {
          throw new Error('Sessionen har gått ut. Ladda om sidan för att logga in igen.');
        }
        throw new Error('Oväntat svar från servern (' + res.status + ').');
      }
      return res.json().then(function (body) {
        if (!res.ok) {
          var msg = (body && (body.message || body.error)) || ('fel ' + res.status);
          var e = new Error(msg);
          e.status = res.status;
          e.code = body && body.error;
          throw e;
        }
        return body;
      });
    });
  }

  function showError(p, err) {
    p.node.setAttribute('aria-busy', 'false');
    p.status.hidden = false;
    p.status.classList.add('is-error');
    var prefix = err && err.code === 'undetermined'
      ? 'Åtkomsten kunde inte kontrolleras just nu: '
      : 'Kunde inte hämtas: ';
    p.status.textContent = prefix + ((err && err.message) || 'okänt fel');
  }

  /* ---- card -------------------------------------------------------------- */

  function banner(container, text, isBlock) {
    container.appendChild(el('div', 'dash-banner' + (isBlock ? ' is-block' : ''), text));
  }

  /* The shared patient card (operator 2026-11-25): eps's `_patientkort.html`,
   * rendered SERVER-SIDE by /dashboard/patients/<guid>/patientkort from eps's
   * view-model after dashboard's own access gate. Jinja autoescapes every
   * value, so this is the one place the page takes HTML from its server --
   * parsed with DOMParser and adopted, never assigned to innerHTML. A refusal
   * by dashboard's gate is JSON ({error, message}) and reads as one; every
   * eps failure is a NAMED fragment in the card's place, never an empty card.
   * The card's inline pop-out script is inert when parsed, so it is re-run. */
  function insertFragment(host, html) {
    var doc = new DOMParser().parseFromString(html, 'text/html');
    host.textContent = '';
    Array.prototype.slice.call(doc.body.childNodes).forEach(function (n) {
      host.appendChild(document.adoptNode(n));
    });
    Array.prototype.forEach.call(host.querySelectorAll('script'), function (old) {
      var s = document.createElement('script');
      s.textContent = old.textContent;
      old.parentNode.replaceChild(s, old);
    });
  }

  function loadCard() {
    var p = panel('panel-card');
    fetch('/dashboard/patients/' + encodeURIComponent(guid) + '/patientkort', {
      credentials: 'same-origin',
      headers: { 'Accept': 'text/html' }
    }).then(function (res) {
      var type = res.headers.get('content-type') || '';
      if (type.indexOf('text/html') !== -1 && !res.redirected) {
        return res.text().then(function (html) {
          insertFragment(p.body, html);
          p.status.hidden = true;
          p.body.hidden = false;
          p.node.setAttribute('aria-busy', 'false');
        });
      }
      if (type.indexOf('application/json') !== -1) {
        return res.json().then(function (body) {
          var e = new Error((body && (body.message || body.error)) || ('fel ' + res.status));
          e.code = body && body.error;
          throw e;
        });
      }
      throw new Error(res.redirected || res.status === 401
        ? 'Sessionen har gått ut. Ladda om sidan för att logga in igen.'
        : 'Oväntat svar från servern (' + res.status + ').');
    }).catch(function (err) { showError(p, err); });

    // The time-series markers still need each diagnosis's onset/abatement,
    // which the card's view-model does not carry; the card JSON keeps them.
    // Silent on failure: the chart simply has no diagnosis markers.
    getJson('/dashboard/patients/' + encodeURIComponent(guid)).then(function (data) {
      shared.diagnoses = (data.patientCard || {}).diagnoses || [];
    }).catch(function () { shared.diagnoses = []; });
  }

  /* ---- plan panel (#971) -------------------------------------------------
   * Plans come from request.pdhc ORDERS (production has no CarePlans). An
   * item's state is the ORDER's status, never the presence of observations.
   * Disagreement is SHOWN: a done item with no observation is flagged, and
   * observations whose transaction no order covers get their own group.
   * Items are not clickable yet: the link to the event list arrives with the
   * list itself (#977), and an affordance that does nothing is worse than none.
   */

  var STOCKHOLM = (function () {
    try {
      return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Stockholm', dateStyle: 'short' });
    } catch (e) { return null; }
  })();

  function day(iso) {
    if (!iso) { return null; }
    var d = new Date(iso);
    if (isNaN(d.getTime())) { return null; }
    return STOCKHOLM ? STOCKHOLM.format(d) : iso.slice(0, 10);
  }

  // Done, then NOW, then what is still ahead. Cancelled last.
  var GROUPS = [
    { state: 'done', label: 'Klara' },
    { now: true },
    { state: 'overdue', label: 'Försenade' },
    { state: 'planned', label: 'Planerade' },
    { state: 'cancelled', label: 'Avbrutna' }
  ];

  var SOURCE_LABEL = { service_request: 'Beställning', care_plan: 'Vårdplan' };

  // request.pdhc's ServiceRequest statuses (draft -> active -> archived, or
  // revoked). `archived` IS completion there. Unknown values pass through.
  var STATUS_LABEL = { draft: 'utkast', active: 'aktiv', archived: 'klar',
                       completed: 'klar', revoked: 'avbruten' };
  function statusText(s) { return STATUS_LABEL[s] || s; }

  function countText(data, tx) {
    if (!data.observationsKnown) { return 'mätningar okända'; }
    var agg = (data.observationsByTransaction || {})[tx];
    var n = agg ? agg.count : 0;
    if (!data.observationCountsComplete) {
      // A bounded scan: a count is a lower bound, and zero is NOT "none".
      return n ? '≥' + n + (n === 1 ? ' mätning' : ' mätningar') : 'inga bland genomsökta';
    }
    return n + (n === 1 ? ' mätning' : ' mätningar');
  }

  function renderPlan(host, plan, data) {
    host.textContent = '';
    var head = el('div', 'plan-head');
    var name = plan.planDefinitionName || plan.carePlanTitle || 'Namnlös plan';
    head.appendChild(el('strong', null, name + (plan.planDefinitionVersion ? ' v' + plan.planDefinitionVersion : '')));
    var meta = [SOURCE_LABEL[plan.source] || plan.source];
    if (plan.status) { meta.push(statusText(plan.status)); }
    if (plan.orderedAt) { meta.push('beställd ' + day(plan.orderedAt)); }
    meta.push(plan.periodStart ? 'start ' + day(plan.periodStart)
                               : 'inget startdatum — ingen T+');
    head.appendChild(el('div', 'plan-meta', meta.join(' · ')));
    host.appendChild(head);

    var items = plan.items || [];
    if (!items.length) {
      host.appendChild(el('p', 'dash-status', 'Planen har inga transaktioner.'));
      return;
    }
    GROUPS.forEach(function (g) {
      if (g.now) {
        host.appendChild(el('div', 'plan-now', 'nu ' + (day(data.now) || '')));
        return;
      }
      var mine = items.filter(function (i) { return i.state === g.state; });
      if (!mine.length) { return; }
      var group = el('section', 'plan-group is-' + g.state);
      group.appendChild(el('h3', null, g.label + ' (' + mine.length + ')'));
      var ul = el('ul');
      mine.forEach(function (i) {
        var li = el('li', 'plan-item');
        var title = el('span', 'plan-item-title', i.title || DASH);
        var agg = (data.observationsByTransaction || {})[i.transactionGuid];
        if (i.state === 'done' && data.observationsKnown && !agg) {
          title.appendChild(el('span', 'plan-flag', data.observationCountsComplete
            ? 'Klar enligt beställningen, men inga mätvärden finns.'
            : 'Klar enligt beställningen, men inga mätvärden bland de genomsökta.'));
        }
        if (i.performedAt) {
          title.appendChild(el('span', 'plan-meta', ' utförd ' + day(i.performedAt)));
        }
        li.appendChild(title);
        li.appendChild(el('span', 'plan-count', countText(data, i.transactionGuid)));
        makePlanLink(li, i.transactionGuid, i.title, agg ? agg.count : (data.observationsKnown ? 0 : null),
                     data.observationCountsComplete);
        ul.appendChild(li);
      });
      group.appendChild(ul);
      host.appendChild(group);
    });
  }

  function renderUnordered(host, data) {
    host.textContent = '';
    var rows = data.unordered || [];
    if (!rows.length) { return; }
    var box = el('section', 'plan-unordered');
    box.appendChild(el('h3', null, 'Mätningar utan beställning (' + rows.length + ')'));
    box.appendChild(el('p', null,
      'Mätvärdena följer en planerad transaktion, men ingen beställning för patienten täcker den. ' +
      'Visas här i stället för att döljas.'));
    var ul = el('ul');
    rows.forEach(function (u) {
      var li = el('li', 'plan-item');
      var title = el('span', 'plan-item-title', u.display || u.transactionGuid);
      var span = [day(u.first), day(u.last)].filter(Boolean);
      if (span.length) { title.appendChild(el('span', 'plan-meta', ' ' + span.join(' – '))); }
      li.appendChild(title);
      li.appendChild(el('span', 'plan-count',
        (data.observationCountsComplete ? '' : '≥') + u.count + (u.count === 1 ? ' mätning' : ' mätningar')));
      makePlanLink(li, u.transactionGuid, u.display, u.count, data.observationCountsComplete);
      ul.appendChild(li);
    });
    box.appendChild(ul);
    host.appendChild(box);
  }

  /* ---- metro map (operator 2026-12-02) ---------------------------------
   * Every plan in ONE timed diagram. A plan is a coloured line; each of its
   * ACTIONS is a track in that colour, with a station at every time it is to
   * happen (server: app/dashboard/metro.py). A dense action (CGM every 15
   * min) is a band with its count. Hover or focus a station: the
   * transactions that action asks for. Plans with no time are listed below.
   */
  var SVGNS = 'http://www.w3.org/2000/svg';
  var LINE_COLOURS = 6;
  function svg(tag, attrs) {
    var n = document.createElementNS(SVGNS, tag);
    Object.keys(attrs || {}).forEach(function (k) { n.setAttribute(k, attrs[k]); });
    return n;
  }
  function stamp(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) { return iso || ''; }
    try {
      return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Stockholm',
        dateStyle: 'short', timeStyle: 'short' }).format(d);
    } catch (e) { return iso.slice(0, 16).replace('T', ' '); }
  }
  function txLine(t) {
    var bits = [t.name];
    var r = [];
    if (t.rangeMin !== null && t.rangeMin !== undefined) { r.push(t.rangeMin); }
    if (t.rangeMax !== null && t.rangeMax !== undefined) { r.push(t.rangeMax); }
    if (r.length === 2) { bits.push(r[0] + '–' + r[1] + (t.unit ? ' ' + t.unit : '')); }
    else if (t.unit) { bits.push(t.unit); }
    if (t.requirementType === 'optional') { bits.push('valfri'); }
    return bits.join(' · ');
  }

  function renderMetro(host, data) {
    host.textContent = '';
    var plans = (data.plans || []).filter(function (p) { return (p.actions || []).length; });
    var timed = plans.filter(function (p) { return p.t0; });
    var untimed = plans.filter(function (p) { return !p.t0; });
    if (!plans.length) { return; }

    var lo = Infinity, hi = -Infinity;
    timed.forEach(function (p) {
      p.actions.forEach(function (a) {
        var f = Date.parse(a.firstAt), l = Date.parse(a.lastAt);
        if (!isNaN(f)) { lo = Math.min(lo, f); }
        if (!isNaN(l)) { hi = Math.max(hi, l); }
      });
    });
    var now = Date.parse(data.now) || Date.now();
    var tip = el('div', 'metro-tip');
    tip.setAttribute('role', 'tooltip');
    tip.id = 'metro-tip';
    tip.hidden = true;

    if (timed.length && isFinite(lo)) {
      lo = Math.min(lo, now); hi = Math.max(hi, now);
      if (hi - lo < 86400000) { hi = lo + 86400000; }
      var pad = (hi - lo) * 0.03; lo -= pad; hi += pad;
      var W = 1000, LABEL = 230, RIGHT = 20, TOP = 26, ROW = 26, GAP = 16;
      var rows = 0;
      timed.forEach(function (p) { rows += 1 + p.actions.length; });
      var H = TOP + rows * ROW + (timed.length - 1) * GAP + 10;
      var x = function (t) { return LABEL + (t - lo) / (hi - lo) * (W - LABEL - RIGHT); };
      var root = svg('svg', { viewBox: '0 0 ' + W + ' ' + H, 'class': 'metro-svg',
                              role: 'img', 'aria-label': 'Planernas åtgärder över tid' });
      // time axis: ~6 ticks, at whole days
      var DAY = 86400000, span = hi - lo, step = DAY;
      [1, 2, 7, 14, 30, 60, 90, 180, 365].some(function (d) { step = d * DAY; return span / step <= 7; });
      var t = Math.ceil(lo / DAY) * DAY;
      for (; t <= hi; t += step) {
        root.appendChild(svg('line', { x1: x(t), x2: x(t), y1: TOP - 6, y2: H, 'class': 'metro-grid' }));
        var tl = svg('text', { x: x(t), y: TOP - 10, 'class': 'metro-tick', 'text-anchor': 'middle' });
        tl.textContent = day(new Date(t).toISOString());
        root.appendChild(tl);
      }
      root.appendChild(svg('line', { x1: x(now), x2: x(now), y1: TOP - 6, y2: H, 'class': 'metro-now' }));
      var nl = svg('text', { x: x(now) + 4, y: H - 4, 'class': 'metro-now-label' });
      nl.textContent = 'nu';
      root.appendChild(nl);

      var y = TOP;
      timed.forEach(function (p, pi) {
        var c = 'metro-c' + (pi % LINE_COLOURS);
        var g = svg('g', { 'class': c });
        var name = (p.planDefinitionName || p.carePlanTitle || 'Plan') +
          (p.planDefinitionVersion ? ' v' + p.planDefinitionVersion : '');
        var head = svg('text', { x: 4, y: y + 14, 'class': 'metro-plan' });
        head.textContent = name;
        g.appendChild(head);
        var sub = svg('text', { x: LABEL - 8, y: y + 14, 'class': 'metro-sub', 'text-anchor': 'end' });
        sub.textContent = p.t0Source === 'ordered_at' ? 'från beställningsdagen' : 'start ' + day(p.t0);
        g.appendChild(sub);
        var trunkTop = y + ROW;
        y += ROW;
        p.actions.forEach(function (a) {
          var cy = y + ROW / 2;
          var lab = svg('text', { x: 16, y: cy + 4, 'class': 'metro-action' });
          lab.textContent = a.title;
          var tt = svg('title'); tt.textContent = a.title + ' — ' + a.timingText; lab.appendChild(tt);
          g.appendChild(lab);
          var x0 = x(Date.parse(a.firstAt)), x1 = x(Date.parse(a.lastAt));
          g.appendChild(svg('line', { x1: x(Date.parse(p.t0)), x2: x0, y1: cy, y2: cy, 'class': 'metro-link' }));
          var detail = { plan: name, action: a };
          if (a.dense) {
            var band = svg('rect', { x: x0, y: cy - 5, width: Math.max(4, x1 - x0), height: 10,
                                     rx: 5, 'class': 'metro-band', tabindex: 0,
                                     'aria-describedby': 'metro-tip' });
            band.setAttribute('aria-label', a.title + ', ' + a.timingText);
            hookTip(band, tip, host, detail, null);
            g.appendChild(band);
            var cnt = svg('text', { x: Math.min(x1 + 6, W - RIGHT), y: cy + 4, 'class': 'metro-count' });
            cnt.textContent = a.count === null ? 'tills vidare' : a.count + ' ggr';
            g.appendChild(cnt);
          } else {
            if (x1 > x0) {
              g.appendChild(svg('line', { x1: x0, x2: x1, y1: cy, y2: cy, 'class': 'metro-track' }));
            }
            var occ = a.occurrences || [];
            var gapPx = occ.length > 1 ? (x1 - x0) / (occ.length - 1) : 99;
            var rad = gapPx < 16 ? Math.max(3, gapPx / 2.6) : 6;
            occ.forEach(function (o, i) {
              var st = svg('circle', { cx: x(Date.parse(o)), cy: cy, r: rad, 'class': 'metro-station',
                                       tabindex: 0, 'aria-describedby': 'metro-tip' });
              st.setAttribute('aria-label', a.title + ' ' + stamp(o));
              hookTip(st, tip, host, detail, { at: o, n: i + 1, of: a.occurrences.length });
              g.appendChild(st);
            });
          }
          y += ROW;
        });
        // the plan's trunk: from T0 down along its actions
        var tx0 = x(Date.parse(p.t0));
        g.insertBefore(svg('line', { x1: tx0, x2: tx0, y1: trunkTop + ROW / 2,
                                     y2: y - ROW / 2, 'class': 'metro-trunk' }), g.firstChild);
        g.appendChild(svg('circle', { cx: tx0, cy: trunkTop - 6, r: 4, 'class': 'metro-origin' }));
        root.appendChild(g);
        y += GAP;
      });
      var wrap = el('div', 'metro-scroll');
      wrap.appendChild(root);
      host.appendChild(wrap);
      if (timed.some(function (p) { return p.t0Source === 'ordered_at'; })) {
        host.appendChild(el('p', 'dash-note',
          'Startdatum saknas i beställningen — tiderna räknas från beställningsdagen.'));
      }
    }
    if (untimed.length) {
      var ul = el('ul', 'metro-untimed');
      untimed.forEach(function (p) {
        ul.appendChild(el('li', null, (p.planDefinitionName || 'Plan') + ' — ingen tidpunkt att räkna från (' +
          p.actions.map(function (a) { return a.title; }).join(', ') + ')'));
      });
      host.appendChild(ul);
    }
    host.appendChild(tip);
  }

  function hookTip(node, tip, host, d, occ) {
    function show() {
      tip.textContent = '';
      tip.appendChild(el('strong', null, d.action.title));
      tip.appendChild(el('div', 'metro-tip-meta', d.plan + ' · ' + d.action.timingText));
      if (occ) {
        tip.appendChild(el('div', 'metro-tip-meta', stamp(occ.at) + ' · ' + occ.n + ' av ' + occ.of));
      } else if (d.action.firstAt) {
        tip.appendChild(el('div', 'metro-tip-meta', stamp(d.action.firstAt) + ' – ' + stamp(d.action.lastAt) +
          (d.action.count === null ? ' (inget slut i planen)' : ' · ' + d.action.count + ' gånger')));
      }
      var txs = d.action.transactions || [];
      tip.appendChild(el('div', 'metro-tip-h', txs.length ? 'Transaktioner' : 'Inga transaktioner i planen'));
      var ul = el('ul');
      txs.forEach(function (t) { ul.appendChild(el('li', null, txLine(t))); });
      tip.appendChild(ul);
      tip.hidden = false;
      var hb = host.getBoundingClientRect(), nb = node.getBoundingClientRect();
      var left = nb.left - hb.left + nb.width / 2 + 10;
      left = Math.max(0, Math.min(left, hb.width - tip.offsetWidth));
      tip.style.left = left + 'px';
      tip.style.top = (nb.bottom - hb.top + 6) + 'px';
    }
    function hide() { tip.hidden = true; }
    node.addEventListener('mouseenter', show);
    node.addEventListener('focus', show);
    node.addEventListener('mouseleave', hide);
    node.addEventListener('blur', hide);
    node.addEventListener('keydown', function (e) { if (e.key === 'Escape') { hide(); } });
  }

  function loadPlan() {
    var p = panel('panel-plan');
    var picker = p.body.querySelector('[data-role="plan-picker"]');
    var current = p.body.querySelector('[data-role="plan-current"]');
    getJson('/dashboard/patients/' + encodeURIComponent(guid) + '/plan').then(function (data) {
      shared.planData = data;
      planResolve(data);
      var banners = p.body.querySelector('[data-role="plan-banners"]');
      banners.textContent = '';
      if (!data.plansKnown) {
        banner(banners, 'Beställningarna kunde inte läsas — planerna är okända, inte tomma.');
      }
      if (!data.observationsKnown) {
        banner(banners, 'Mätvärdena kunde inte läsas — antal mätningar är okänt.');
      } else if (!data.observationCountsComplete) {
        banner(banners, 'Lång historik: antalen är minst-värden.');
      }
      if (data.sparrChecked === false) {
        banner(banners, 'Spärr kunde inte kontrolleras.', true);
      } else if (data.hasBlockedSources) {
        banner(banners, 'Spärrade mätvärden räknas inte här.', true);
      }

      var plans = data.plans || [];
      renderMetro(p.body.querySelector('[data-role="plan-metro"]'), data);
      picker.textContent = '';
      p.body.querySelector('[data-role="plan-select"]').hidden = plans.length < 2;
      plans.forEach(function (pl, i) {
        var label = (pl.planDefinitionName || 'Plan') +
          (pl.orderedAt ? ' — ' + day(pl.orderedAt) : '') +
          (pl.status ? ' (' + statusText(pl.status) + ')' : '');
        var opt = el('option', null, label);
        opt.value = String(i);
        picker.appendChild(opt);
      });
      picker.onchange = function () { renderPlan(current, plans[Number(picker.value)], data); };

      if (plans.length) {
        renderPlan(current, plans[0], data);
      } else if (data.plansKnown) {
        current.textContent = '';
        current.appendChild(el('p', 'dash-status', 'Inga beställningar för patienten i request.pdhc.'));
      }
      renderUnordered(p.body.querySelector('[data-role="plan-unordered"]'), data);
      p.status.hidden = true;
      p.body.hidden = false;
      p.node.setAttribute('aria-busy', 'false');
    }).catch(function (err) { planResolve(null); showError(p, err); });
  }

  /* ---- plan item -> event list link ---------------------------------------
   * Click (or Enter/Space) marks the item's observations in the event list
   * and scrolls to the first; again clears. With real hover, hovering marks
   * without scrolling. An item with no observations is not made a control:
   * a button that can do nothing is worse than none.
   */
  var activePlanItem = null;

  function makePlanLink(item, tx, title, count, complete) {
    if (!tx || count === 0) { return; }
    // #974 step 23 (axe `list`, serious): a <li role="button"> stops being a
    // list item, so the <ul> held non-items. The control is now a real
    // <button> INSIDE the <li>; Enter/Space come with it.
    var li = el('button', item.className + ' is-link');
    li.type = 'button';
    while (item.firstChild) { li.appendChild(item.firstChild); }
    item.className = 'plan-li';
    item.appendChild(li);
    li.setAttribute('aria-pressed', 'false');
    function activate() {
      var on = activePlanItem !== li;
      if (activePlanItem) {
        activePlanItem.classList.remove('is-active');
        activePlanItem.setAttribute('aria-pressed', 'false');
      }
      activePlanItem = on ? li : null;
      if (on) { li.classList.add('is-active'); li.setAttribute('aria-pressed', 'true'); }
      events.link(on ? { tx: tx, title: title, count: count, complete: complete } : null, true);
    }
    li.addEventListener('click', activate);
    li.addEventListener('mouseenter', function () {
      if (cap.hasHover && !activePlanItem) { events.link({ tx: tx, title: title, count: count, complete: complete }, false); }
    });
    li.addEventListener('mouseleave', function () {
      if (cap.hasHover && !activePlanItem) { events.link(null, false); }
    });
  }

  /* ---- event list (#977) ---------------------------------------------------
   * SELECTION IS THE MECHANISM. Click, tap or Enter selects; arrow keys move
   * the selection along the same path. The detail stays until another row is
   * chosen or Esc. With real hover, resting 300 ms on a row PREVIEWS it in
   * the same region (dashed border) and leaving the list restores the
   * selection. There is no pin: a persistent selection already is one.
   *
   * WINDOWING is hand-rolled: fixed row height, only visible rows (+ overscan)
   * are in the DOM. The height comes from DashboardCapability and changes at
   * runtime when a trackpad is attached to an iPad.
   */
  var events = (function () {
    var p, list, spacer, detail, countEl, linkEl;
    var rows = [], nextCursor = null, loading = false, done = false, failed = null;
    var filterQS = '', gen = 0, filtered = false, outsideInfo = null;
    var selected = -1, linked = null, hoverTimer = null, previewing = false;
    var controller = null, cache = Object.create(null), selectListeners = [];
    var OVERSCAN = 8, PAGE = 200, PREFETCH_ROWS = 40;

    function rowH() { return cap.rowHeight ? cap.rowHeight() : 44; }

    var STOCKHOLM_TIME = (function () {
      try {
        return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Stockholm',
          dateStyle: 'short', timeStyle: 'short' });
      } catch (e) { return null; }
    })();

    function when(iso) {
      if (!iso) { return null; }
      var d = new Date(iso);
      if (isNaN(d.getTime())) { return iso; }
      return STOCKHOLM_TIME ? STOCKHOLM_TIME.format(d) : iso;
    }

    function tPlus(seconds) {
      if (seconds === null || seconds === undefined) { return null; }
      var neg = seconds < 0, s = Math.abs(Math.round(seconds));
      var d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
      var out = d ? d + 'd ' + h + 'h' : (h ? h + 'h ' + m + 'm' : m + 'm');
      return (neg ? 'T−' : 'T+') + out;
    }

    function valueText(r) {
      if (r.value === null || r.value === undefined || r.value === '') { return null; }
      return String(r.value) + (r.unit ? ' ' + r.unit : '');
    }

    function render() {
      var h = rowH();
      list.style.setProperty('--ev-row-h', h + 'px');
      spacer.style.height = (rows.length * h) + 'px';
      var top = list.scrollTop, view = list.clientHeight || 352;
      var first = Math.max(0, Math.floor(top / h) - OVERSCAN);
      var last = Math.min(rows.length - 1, Math.ceil((top + view) / h) + OVERSCAN);
      spacer.textContent = '';
      for (var i = first; i <= last; i++) {
        spacer.appendChild(rowNode(i, h));
      }
      if (!done && !loading && !failed && last >= rows.length - PREFETCH_ROWS) { loadMore(); }
    }

    function rowNode(i, h) {
      var r = rows[i];
      var n = el('div', 'ev-row');
      n.id = 'ev-row-' + i;
      n.setAttribute('role', 'option');
      n.setAttribute('aria-selected', i === selected ? 'true' : 'false');
      n.setAttribute('aria-setsize', String(done ? rows.length : -1));
      n.setAttribute('aria-posinset', String(i + 1));
      n.style.top = (i * h) + 'px';
      if (linked && r.transactionGuid === linked.tx) { n.classList.add('is-linked'); }
      var nameCell = el('span', null, r.displayName || r.codeCanonical || DASH);
      if (isPatientGenerated(r)) {
        // #1014: patient-generated data has a different legal status.
        var pg = el('span', 'origin-badge', 'Patient');
        pg.title = ORIGIN_PATIENT_TEXT;
        nameCell.appendChild(document.createTextNode(' '));
        nameCell.appendChild(pg);
        n.classList.add('is-patient-generated');
      }
      n.appendChild(nameCell);
      var valCell = el('span');
      var lim = r.limit || {};
      if (lim.outside) {
        var flag = el('span', 'lim-flag', LIMIT_SYMBOL[lim.status] + ' ' + (lim.status === 'above' ? 'över' : 'under'));
        valCell.appendChild(flag);
        n.classList.add('is-outside');
        n.title = LIMIT_TEXT[lim.status] + ' ' + limitRange(lim);
      }
      valCell.appendChild(document.createTextNode(valueText(r) || DASH));
      n.appendChild(valCell);
      n.appendChild(el('span', 'ev-muted', when(r.effectiveAt) || 'odaterad'));
      n.appendChild(el('span', 'ev-muted', tPlus(r.tFromStartSeconds) || DASH));
      var badge = el('span');
      if (r.hasSeries) {
        badge = el('span', 'ev-badge', '×' + r.seriesCount);
        badge.title = r.seriesCount + ' mätningar av samma begrepp';
      }
      n.appendChild(badge);
      n.addEventListener('click', function () { select(i, true); list.focus({ preventScroll: true }); });
      n.addEventListener('mouseenter', function () {
        if (!cap.hasHover) { return; }
        clearTimeout(hoverTimer);
        hoverTimer = setTimeout(function () { preview(i); }, 300);
      });
      return n;
    }

    function updateCount() {
      if (outsideInfo) {
        countEl.textContent = outsideInfo.noLimits
          ? 'Patientens vårdplaner sätter inga gränser — inget kan vara utanför.'
          : rows.length + ' värden utanför gräns' +
            (outsideInfo.outsideScanComplete === false ? ' (genomsökningen nådde sin gräns — äldre kan saknas)' : '');
        return;
      }
      var t = rows.length + (done ? ' händelser' : '+ händelser laddade');
      countEl.textContent = t + (filtered ? ' (filtrerat)' : '');
    }

    function loadMore() {
      if (loading || done) { return Promise.resolve(); }
      loading = true;
      var mine = gen;
      var url = '/dashboard/patients/' + encodeURIComponent(guid) + '/events?limit=' + PAGE +
        filterQS + (nextCursor ? '&cursor=' + encodeURIComponent(nextCursor) : '');
      return getJson(url).then(function (data) {
        if (mine !== gen) { return; }   // a filter change superseded this page
        rows = rows.concat(data.rows || []);
        nextCursor = data.nextCursor || null;
        done = !nextCursor;
        renderEventBanners(data);
        outsideInfo = data.outsideOnly ? data : null;
        loading = false;
        updateCount();
        if (linked) { describeLink(); }
        render();
      }).catch(function (err) {
        if (mine !== gen) { return; }
        loading = false;
        failed = err;
        if (!rows.length) { showError(p, err); return; }
        countEl.textContent = rows.length + ' händelser laddade — resten kunde inte hämtas: ' + err.message;
      });
    }

    function renderEventBanners(data) {
      var host = p.body.querySelector('[data-role="ev-banners"]');
      host.textContent = '';
      if (data.sparrChecked === false) {
        banner(host, 'Spärr kunde inte kontrolleras.', true);
      } else if (data.hasBlockedSources) {
        banner(host, 'Spärrade mätvärden visas inte.', true);
      }
      if (data.undatedCount) {
        banner(host, data.undatedCount + ' mätvärden saknar tidpunkt.');
      }
      (data.unavailable || []).forEach(function (u) {
        banner(host, u.indexOf('plan:') === 0 ? 'Namn kunde inte hämtas — koder visas i stället.'
               : u.indexOf('limits:') === 0 ? 'Vårdplanerna kunde inte läsas — inga värden är bedömda mot gräns.'
               : u === 'cdr1:summary' ? 'Antal per serie är okänt.' : 'Källa saknas: ' + u, u.indexOf('limits:') === 0);
      });
    }

    function scrollToRow(i) {
      var h = rowH(), top = i * h, bottom = top + h;
      if (top < list.scrollTop) { list.scrollTop = top; }
      else if (bottom > list.scrollTop + list.clientHeight) { list.scrollTop = bottom - list.clientHeight; }
    }

    function select(i, fetchNow) {
      if (i < 0 || i >= rows.length) { return; }
      selected = i;
      previewing = false;
      list.setAttribute('aria-activedescendant', 'ev-row-' + i);
      scrollToRow(i);
      render();
      if (fetchNow) { showDetail(rows[i], false); }
      selectListeners.forEach(function (fn) { fn(rows[i]); });
    }

    /* The chart selects a row by its observation guid. False when that row
     * is not loaded yet (the list is paged). */
    function selectGuid(g) {
      for (var i = 0; i < rows.length; i++) {
        if (rows[i].observationGuid === g) { select(i, true); return true; }
      }
      return false;
    }

    function preview(i) {
      if (i === selected && !previewing) { return; }
      previewing = true;
      showDetail(rows[i], true);
    }

    function clear() {
      selected = -1;
      previewing = false;
      list.removeAttribute('aria-activedescendant');
      if (controller) { controller.abort(); }
      detail.classList.remove('is-preview');
      detail.textContent = '';
      detail.appendChild(el('p', 'dash-status', 'Välj en rad för att se dess proveniens.'));
      render();
    }

    /* Fetch with cancellation: a newer selection or preview aborts the
     * request in flight, so fast movement never queues stale work. */
    function showDetail(r, isPreview) {
      if (controller) { controller.abort(); }
      detail.classList.toggle('is-preview', !!isPreview);
      var cached = cache[r.observationGuid];
      if (cached) { renderDetail(r, cached); return; }
      detail.textContent = '';
      detail.appendChild(el('p', 'dash-status', 'Hämtar proveniens…'));
      controller = typeof AbortController === 'function' ? new AbortController() : null;
      fetch('/dashboard/events/' + encodeURIComponent(r.observationGuid), {
        credentials: 'same-origin', headers: { 'Accept': 'application/json' },
        signal: controller ? controller.signal : undefined
      }).then(function (res) {
        return res.json().then(function (body) { return { res: res, body: body }; },
          function () { throw new Error('Oväntat svar från servern (' + res.status + ').'); });
      }).then(function (x) {
        if (x.res.status === 404) { throw new Error('Mätvärdet hittades inte.'); }
        if (!x.res.ok) { throw new Error((x.body && (x.body.message || x.body.error)) || 'fel ' + x.res.status); }
        cache[r.observationGuid] = x.body;
        renderDetail(r, x.body);
      }).catch(function (err) {
        if (err && err.name === 'AbortError') { return; }
        detail.textContent = '';
        detail.appendChild(el('p', 'dash-status is-error', 'Proveniens kunde inte hämtas: ' + err.message));
      });
    }

    var MISSING = 'ej registrerat';

    /* The limit, FIRST in the detail: status in words, the range, and the
     * order and PlanDefinition it came from. A value that was not judged
     * says why. */
    function renderLimit(l) {
      if (!l) { return; }
      var judged = ['inside', 'below', 'above'].indexOf(l.status) !== -1;
      var box = el('div', 'lim-block' + (l.outside ? ' is-outside' : (judged || l.status === 'no_limit' ? '' : ' is-unjudged')));
      box.appendChild(el('div', 'lim-status',
        (LIMIT_SYMBOL[l.status] ? LIMIT_SYMBOL[l.status] + ' ' : '') + 'Gräns: ' + (LIMIT_TEXT[l.status] || l.status)));
      if (l.low !== null || l.high !== null) {
        box.appendChild(el('div', null, 'Gräns ' + limitRange(l) +
          (l.comparedValue !== null && l.comparedValue !== undefined ? ' · jämfört värde ' + String(l.comparedValue).replace('.', ',') : '')));
      }
      if (l.sourceKind) {
        box.appendChild(el('div', 'plan-meta', 'Gränsen kommer från: ' + limitSource(l)));
      }
      (l.candidates || []).forEach(function (c) {
        box.appendChild(el('div', 'plan-meta', limitSource(c) + ': ' + limitRange(c)));
      });
      if (l.reason && !judged) { box.appendChild(el('div', 'plan-meta', l.reason)); }
      detail.appendChild(box);
    }

    /* STEP 18: every field is listed, and an absent one says so BY NAME.
     * This panel is the platform's instrument for how much provenance is
     * actually captured; dropping an empty field would hide the gap. */
    function renderDetail(r, body) {
      var d = body.detail || {}, row = d.row || r, ctx = body.context || {};
      detail.textContent = '';
      detail.appendChild(el('h3', null, (row.displayName || row.codeCanonical || 'Mätning') +
        (detail.classList.contains('is-preview') ? ' (förhandsvisning)' : '')));

      function block(title, pairs) {
        detail.appendChild(el('h4', null, title));
        var dl = el('dl');
        pairs.forEach(function (pr) {
          dl.appendChild(el('dt', null, pr[0]));
          var v = pr[1];
          var empty = v === null || v === undefined || v === '';
          var dd = el('dd', empty ? 'is-missing' : null, empty ? MISSING : v);
          if (pr[2] && !empty) { dd.title = pr[2]; }
          dl.appendChild(dd);
        });
        detail.appendChild(dl);
      }
      var ref = (d.referenceLow !== null && d.referenceLow !== undefined) ||
                (d.referenceHigh !== null && d.referenceHigh !== undefined)
        ? (d.referenceLow !== null && d.referenceLow !== undefined ? d.referenceLow : '…') + ' – ' +
          (d.referenceHigh !== null && d.referenceHigh !== undefined ? d.referenceHigh : '…')
        : null;
      renderLimit(body.limit || row.limit);
      block('Värde', [
        ['Värde', valueText(row)],
        ['Tid', when(row.effectiveAt)],
        ['T+', tPlus(row.tFromStartSeconds)],
        ['Referensintervall (labb)', ref],
        ['Tolkning', d.interpretation],
        ['Metod', d.method],
        ['Utrustning', d.device]
      ]);
      block('Plan och beställning', [
        ['PlanDefinition', d.planDefinitionName ? d.planDefinitionName +
          (d.planDefinitionVersion ? ' v' + d.planDefinitionVersion : '') : null],
        ['Vårdplan', row.carePlanGuid],
        // The order REGISTERED ON THIS VALUE (provenance). Limits come from the
        // patient's CarePlan, shown in the limit block — not from this order.
        ['Beställning registrerad på mätvärdet', row.serviceRequestGuid || ctx.service_request_guid],
        ['Besök (plan activity)', row.planActivityGuid || ctx.plan_activity_guid],
        ['Transaktion', row.transactionGuid],
        ['Kontrakt', d.contractGuid]
      ]);
      if (isPatientGenerated(row)) {
        detail.appendChild(el('p', 'origin-note', ORIGIN_PATIENT_TEXT + '.'));
      }
      block('Organisation och källa', [
        // #1014: never "ej registrerat" — unmarked data is healthcare by policy.
        ['Ursprung', isPatientGenerated(row) ? 'Patientgenererad' : ORIGIN_HEALTHCARE_TEXT],
        ['Patientens organisation', d.patientOrgGuid],
        ['Utförande organisation', d.providerOrgGuid],
        ['Källa', row.sourceCdr],
        ['Mottagen', when(d.ingestedAt)],
        ['Ingest-id', row.ingestRawGuid],
        ['Observation', row.observationGuid],
        ['Begrepp', row.conceptGuid],
        ['Kod', row.codeCanonical]
      ]);
      var notes = [];
      if (body.contextFound === false) { notes.push('Ingen kontextrad hittades för mätvärdet i CDR1.'); }
      if ((body.contextFilledFromRaw || []).length) {
        notes.push('Fyllt från rå FHIR: ' + body.contextFilledFromRaw.join(', ') + '.');
      }
      if (!d.patientOrgGuid) {
        notes.push('Patientens organisation registreras inte per mätvärde (#774); utförande organisation är en annan sak och används inte i stället.');
      }
      notes.forEach(function (t) { detail.appendChild(el('p', 'dash-note', t)); });
      if (d.rawFhirObservation) {
        var det = el('details');
        det.appendChild(el('summary', null, 'Rå FHIR Observation'));
        det.appendChild(el('pre', null, JSON.stringify(d.rawFhirObservation, null, 2)));
        detail.appendChild(det);
      }
    }

    /* -- the plan link -- */
    function describeLink() {
      if (!linked) { linkEl.textContent = ''; return; }
      var n = 0, firstIdx = -1;
      rows.forEach(function (r, i) {
        if (r.transactionGuid === linked.tx) { n++; if (firstIdx < 0) { firstIdx = i; } }
      });
      linkEl.textContent = '';
      var total = linked.count;
      var known = total !== null && total !== undefined;
      // The plan's count is a LOWER BOUND when its scan stopped at its limit;
      // "n of m" would then read as a total, and can even print n > m.
      var of = !known ? '' : linked.complete ? ' av ' + total : ' (planen räknade minst ' + total + ')';
      linkEl.appendChild(document.createTextNode('Markerar ' + n + of +
        ' för ”' + (linked.title || linked.tx) + '”' + (done ? '' : ' bland laddade') + '.'));
      if (!done && (!known || !linked.complete || n < total)) {
        var more = el('button', 'ev-load', 'Ladda fler');
        more.type = 'button';
        more.addEventListener('click', function () { loadMore(); });
        linkEl.appendChild(more);
      }
      return firstIdx;
    }

    function link(target, scroll) {
      linked = target;
      var first = describeLink();
      if (scroll && first !== undefined && first >= 0) { list.scrollTop = first * rowH(); }
      render();
    }

    function onKey(ev) {
      if (!rows.length) { return; }
      var k = ev.key, i = selected;
      if (k === 'ArrowDown') { i = selected < 0 ? 0 : Math.min(rows.length - 1, selected + 1); }
      else if (k === 'ArrowUp') { i = selected < 0 ? 0 : Math.max(0, selected - 1); }
      else if (k === 'Home') { i = 0; }
      else if (k === 'End') { i = rows.length - 1; }
      else if (k === 'PageDown') { i = Math.min(rows.length - 1, Math.max(0, selected) + Math.floor(list.clientHeight / rowH())); }
      else if (k === 'PageUp') { i = Math.max(0, selected - Math.floor(list.clientHeight / rowH())); }
      else if (k === 'Enter' || k === ' ') { if (selected >= 0) { ev.preventDefault(); showDetail(rows[selected], false); } return; }
      else if (k === 'Escape') { if (selected >= 0) { ev.preventDefault(); ev.stopPropagation(); clear(); } return; }
      else { return; }
      ev.preventDefault();
      select(i, true);
    }

    function start() {
      p = panel('panel-events');
      list = p.body.querySelector('[data-role="ev-list"]');
      spacer = p.body.querySelector('[data-role="ev-spacer"]');
      detail = p.body.querySelector('[data-role="ev-detail"]');
      countEl = p.body.querySelector('[data-role="ev-count"]');
      linkEl = p.body.querySelector('[data-role="ev-link"]');
      var ticking = false;
      list.addEventListener('scroll', function () {
        if (ticking) { return; }
        ticking = true;
        (window.requestAnimationFrame || setTimeout)(function () { ticking = false; render(); });
      });
      list.addEventListener('keydown', onKey);
      list.addEventListener('mouseleave', function () {
        clearTimeout(hoverTimer);
        if (!previewing) { return; }
        previewing = false;
        if (selected >= 0) { showDetail(rows[selected], false); } else { clear(); }
      });
      if (cap.subscribe) {
        cap.subscribe(function () {
          var keep = selected;
          render();
          if (keep >= 0) { scrollToRow(keep); }
        });
      }
    }

    /* (Re)load the list under a filter. Everything list-local resets; a
     * page still in flight for the old filter is discarded by `gen`. An
     * empty-result filter says so, never "no events registered". */
    function reload(qs, isFiltered, noMatch) {
      gen += 1;
      filterQS = qs || '';
      filtered = !!isFiltered;
      rows = []; nextCursor = null; loading = false; done = false; failed = null;
      selected = -1; previewing = false; outsideInfo = null;
      list.removeAttribute('aria-activedescendant');
      list.scrollTop = 0;
      p.status.hidden = true;
      p.body.hidden = false;
      p.node.setAttribute('aria-busy', 'false');
      if (noMatch) {
        done = true;
        countEl.textContent = 'Inga händelser visas — se filtret ovan.';
        render();
        return;
      }
      countEl.textContent = 'Hämtar…';
      render();
      var mine = gen;
      loadMore().then(function () {
        if (mine !== gen) { return; }
        if (!rows.length && done && !failed && !outsideInfo) {
          countEl.textContent = filtered ? 'Inga händelser matchar filtret.'
                                         : 'Inga händelser registrerade i CDR1.';
        }
      });
    }

    return { start: start, link: link, selectGuid: selectGuid, reload: reload,
             onSelect: function (fn) { selectListeners.push(fn); } };
  })();

  /* ---- filters (#977 part B) ----------------------------------------------
   * Held in the page URL (replaceState), so a filtered view can be reloaded
   * or shared. Every filter is applied BY CDR1 over the whole history, not
   * over the loaded pages:
   *   - free text matches the patient's concept NAMES and becomes a concept
   *     filter; text that matches nothing shows nothing, never everything;
   *   - a plan becomes its transactions (cdr1 must confirm that filter, or
   *     the server refuses rather than return the unfiltered history);
   *   - dates are Stockholm calendar days, validated by the server.
   */
  var filters = (function () {
    var form, concepts = [], conceptsKnown = false, timer = null, rejected = [];
    // #974 step 23 (found by the e2e run): `code` and `plan` are <select>s
    // whose options arrive LATER (concepts, plans). Setting them at read time
    // matched no option, so ?code=... was refused on every reload and ?plan=
    // was never read back. They wait here until their options exist.
    var pending = {};

    function readUrl() {
      var q = new URLSearchParams(window.location.search);
      ['code', 'plan'].forEach(function (k) { if (q.get(k)) { pending[k] = q.get(k); } });
      ['q', 'from', 'to'].forEach(function (k) {
        if (!q.get(k) || !form.elements[k]) { return; }
        form.elements[k].value = q.get(k);
        // A date input REFUSES an invalid value silently (it becomes ''),
        // which would drop the filter and show the whole history as if
        // filtered — the very defect the server guards against. Record it.
        if (form.elements[k].value !== q.get(k)) { rejected.push(k + '=' + q.get(k)); }
      });
      if (q.get('outside') === '1') { form.elements.outside.checked = true; }
      return q;
    }

    function writeUrl() {
      var q = new URLSearchParams();
      ['q', 'code', 'from', 'to', 'plan'].forEach(function (k) {
        var v = form.elements[k].value;
        if (v) { q.set(k, v); }
      });
      if (form.elements.outside.checked) { q.set('outside', '1'); }
      var qs = q.toString();
      try {
        history.replaceState(null, '', window.location.pathname + (qs ? '?' + qs : ''));
      } catch (e) { /* a sandboxed frame may refuse; the filter still applies */ }
    }

    function planTransactions(planKey) {
      var data = shared.planData || {};
      if (planKey === 'unordered') {
        return (data.unordered || []).map(function (u) { return u.transactionGuid; });
      }
      var plan = (data.plans || []).filter(function (pl) {
        return (pl.serviceRequestGuid || pl.carePlanGuid) === planKey;
      })[0];
      return plan ? (plan.items || []).map(function (i) { return i.transactionGuid; }).filter(Boolean) : [];
    }

    function apply() {
      if (rejected.length) {
        // Leave the URL as typed so the reader can see what was refused.
        form.parentNode.querySelector('[data-role="ev-filter-note"]').textContent =
          'Ogiltigt filter i adressen (' + rejected.join(', ') + '). Rätta det eller tryck Rensa.';
        events.reload('', true, true);
        return;
      }
      writeUrl();
      var el_ = form.elements, parts = [], note = '', noMatch = false;
      var code = el_.code.value, text = el_.q.value.trim().toLowerCase();
      if (code) {
        parts.push('code=' + encodeURIComponent(code));
      } else if (text) {
        if (!conceptsKnown) {
          note = 'Begreppslistan kunde inte läsas — fritextsökning är inte möjlig just nu.';
          noMatch = true;
        } else {
          var hits = concepts.filter(function (c) {
            return (c.displayName || '').toLowerCase().indexOf(text) !== -1 ||
                   (c.code || '').toLowerCase().indexOf(text) !== -1;
          });
          if (!hits.length) { noMatch = true; note = 'Inga av patientens begrepp matchar ”' + el_.q.value.trim() + '”.'; }
          hits.forEach(function (c) { parts.push('code=' + encodeURIComponent(c.code)); });
          if (hits.length) { note = 'Söker i ' + hits.length + ' begrepp.'; }
        }
      }
      if (el_.outside.checked) { parts.push('outside=1'); }
      if (el_.from.value) { parts.push('from=' + encodeURIComponent(el_.from.value)); }
      if (el_.to.value) { parts.push('to=' + encodeURIComponent(el_.to.value)); }
      if (el_.plan.value) {
        var txs = planTransactions(el_.plan.value);
        if (!txs.length) { noMatch = true; note = 'Planen har inga transaktioner att filtrera på.'; }
        txs.forEach(function (t) { parts.push('transaction=' + encodeURIComponent(t)); });
      }
      form.parentNode.querySelector('[data-role="ev-filter-note"]').textContent = note;
      events.reload(parts.length ? '&' + parts.join('&') : '', parts.length > 0 || noMatch, noMatch);
    }

    function fillConcepts() {
      var dl = form.parentNode.querySelector('[data-role="ev-concepts"]');
      var sel = form.querySelector('[data-role="ev-code"]');
      var keep = sel.value;
      concepts.forEach(function (c) {
        dl.appendChild(el('option', null, c.displayName));
        var o = el('option', null, c.displayName + ' (' + c.count + ')');
        o.value = c.code;
        sel.appendChild(o);
      });
      sel.value = keep;
      settle(sel, 'code');
    }

    /* Apply a URL value to a select once its options exist; a value that
     * matches no option is REFUSED by name, never silently dropped. */
    function settle(sel, k) {
      if (!pending[k]) { return; }
      sel.value = pending[k];
      if (sel.value !== pending[k]) { rejected.push(k + '=' + pending[k]); }
      delete pending[k];
    }

    function fillPlans(data) {
      var sel = form.querySelector('[data-role="ev-plan"]');
      var keep = sel.value;
      ((data || {}).plans || []).forEach(function (pl) {
        var key = pl.serviceRequestGuid || pl.carePlanGuid;
        if (!key) { return; }
        var o = el('option', null, (pl.planDefinitionName || 'Plan') +
          (pl.orderedAt ? ' — ' + String(pl.orderedAt).slice(0, 10) : ''));
        o.value = key;
        sel.appendChild(o);
      });
      if (((data || {}).unordered || []).length) {
        var u = el('option', null, 'Mätningar utan beställning');
        u.value = 'unordered';
        sel.appendChild(u);
      }
      sel.value = keep;
      settle(sel, 'plan');
    }

    function start() {
      form = document.querySelector('[data-role="ev-filters"]');
      var url = readUrl();
      var conceptsLoaded = getJson('/dashboard/patients/' + encodeURIComponent(guid) + '/concepts')
        .then(function (d) { concepts = d.concepts || []; conceptsKnown = true; fillConcepts(); })
        .catch(function () {
          conceptsKnown = false;
          settle(form.querySelector('[data-role="ev-code"]'), 'code');
        });
      var plansLoaded = planReady.then(fillPlans);
      // Apply the URL's filter only once what it refers to is known; a
      // plain visit loads at once.
      var waits = [];
      if (url.get('q') || url.get('code')) { waits.push(conceptsLoaded); }
      if (url.get('plan')) { waits.push(plansLoaded); }
      Promise.all(waits).then(apply);

      form.addEventListener('submit', function (ev) { ev.preventDefault(); apply(); });
      form.addEventListener('change', function (ev) {
        rejected = [];
        if (ev.target.name !== 'q') { apply(); }
      });
      form.elements.q.addEventListener('input', function () {
        clearTimeout(timer);
        timer = setTimeout(apply, 350);
      });
      form.addEventListener('reset', function () { rejected = []; setTimeout(apply, 0); });
    }

    return { start: start };
  })();

  /* ---- series panel (#978) -------------------------------------------------
   * Driven by the SELECTED row, never by hover: the chart has a stable subject
   * and does not change under the pointer while it is being read.
   *
   *  - continuous time axis; a gap longer than 3x the median interval BREAKS
   *    the line rather than being bridged;
   *  - out-of-range values get a TRIANGLE, the selected point a DIAMOND —
   *    shape and label, never colour alone;
   *  - vertical markers: T0 (plan start), done plan items, ICD-11 onset and
   *    abatement — each a different dash AND a text label;
   *  - zoom/pan via chartjs-plugin-zoom (vendored, with hammer.js): pinch and
   *    horizontal pan on touch, ctrl+wheel and drag with a mouse. The canvas
   *    gets `touch-action: pan-y`, so a vertical drag still scrolls the page.
   */
  var series = (function () {
    var p, canvas, chart = null, current = null, selectedGuid = null;
    var unitIdx = 0, rangeDays = 'all', controller = null;
    var refineTimer = null, refineCtl = null, refined = false;
    var DAY = 86400000;

    function token(name, fallback) {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
      return v || fallback;
    }

    function codePath(code) {
      // Keep '/' literal: the route takes <path:...>, and an encoded %2F is
      // something a reverse proxy may normalise or refuse.
      return String(code).split('/').map(encodeURIComponent).join('/');
    }

    function fmtDay(ms) {
      try {
        return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Stockholm', dateStyle: 'short' })
          .format(new Date(ms));
      } catch (e) { return new Date(ms).toISOString().slice(0, 10); }
    }

    /* An axis tick: the day, plus the time when the tick is not at local
     * midnight — otherwise two ticks on one day print the same label. */
    var TICK_TIME = (function () {
      try { return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Europe/Stockholm', hour: '2-digit', minute: '2-digit' }); }
      catch (e) { return null; }
    })();
    function fmtTick(ms) {
      var day = fmtDay(ms);
      var t = TICK_TIME ? TICK_TIME.format(new Date(ms)) : '00:00';
      return t === '00:00' ? day : day + ' ' + t;
    }

    function num(v) {
      return Math.abs(v) >= 100 ? String(Math.round(v * 10) / 10) : String(Math.round(v * 100) / 100);
    }

    /* Insert a null between two points further apart than 3x the median
     * interval, so the line breaks there instead of implying continuity. */
    function withGaps(pts) {
      if (pts.length < 3) { return pts.slice(); }
      var gaps = [];
      for (var i = 1; i < pts.length; i++) { gaps.push(pts[i].x - pts[i - 1].x); }
      var sorted = gaps.slice().sort(function (a, b) { return a - b; });
      var median = sorted[Math.floor(sorted.length / 2)];
      var out = [pts[0]];
      for (var j = 1; j < pts.length; j++) {
        if (median > 0 && pts[j].x - pts[j - 1].x > 3 * median) {
          out.push({ x: (pts[j].x + pts[j - 1].x) / 2, y: null, gap: true });
        }
        out.push(pts[j]);
      }
      return out;
    }

    // The SERVER's verdict (limits.py); the page never compares.
    function outOfRange(pt) { return pt.ls === 'above' || pt.ls === 'below'; }

    function markers() {
      var out = [];
      ((shared.planData || {}).plans || []).forEach(function (pl) {
        if (pl.periodStart) { out.push({ x: Date.parse(pl.periodStart), label: 'T0 ' + (pl.planDefinitionName || ''), dash: [], kind: 't0' }); }
        (pl.items || []).forEach(function (it) {
          if (it.state === 'done' && it.performedAt) {
            out.push({ x: Date.parse(it.performedAt), label: 'Klar: ' + it.title, dash: [2, 3], kind: 'done' });
          }
        });
      });
      (shared.diagnoses || []).forEach(function (d) {
        if (d.onset) { out.push({ x: Date.parse(d.onset), label: d.code + ' debut', dash: [6, 4], kind: 'dx' }); }
        if (d.abatement) { out.push({ x: Date.parse(d.abatement), label: d.code + ' avslutad', dash: [10, 3, 2, 3], kind: 'dx' }); }
      });
      return out.filter(function (m) { return !isNaN(m.x); });
    }

    function t0() {
      var starts = ((shared.planData || {}).plans || []).map(function (pl) { return pl.periodStart; }).filter(Boolean);
      return starts.length === 1 ? Date.parse(starts[0]) : null;
    }

    var markerPlugin = {
      id: 'pdhcMarkers',
      afterDatasetsDraw: function (c) {
        var x = c.scales.x, area = c.chartArea, ctx = c.ctx;
        if (!x || !area) { return; }
        var band = c.options.plugins.pdhcMarkers || {};
        ctx.save();
        var hasLo = band.lo !== null && band.lo !== undefined, hasHi = band.hi !== null && band.hi !== undefined;
        if (hasLo || hasHi) {
          // A ONE-SIDED limit (e.g. a goal "<= 8") shades to the chart's edge;
          // the legend promises a band, so one must be drawn.
          var y = c.scales.y;
          var top = hasHi ? y.getPixelForValue(band.hi) : area.top;
          var bottom = hasLo ? y.getPixelForValue(band.lo) : area.bottom;
          ctx.fillStyle = band.fill;
          ctx.fillRect(area.left, Math.max(area.top, top), area.right - area.left,
            Math.min(area.bottom, bottom) - Math.max(area.top, top));
        }
        ctx.font = '11px system-ui, sans-serif';
        ctx.fillStyle = band.text;
        ctx.strokeStyle = band.line;
        (band.markers || []).forEach(function (m, i) {
          var px = x.getPixelForValue(m.x);
          if (px < area.left || px > area.right) { return; }
          ctx.setLineDash(m.dash);
          ctx.beginPath(); ctx.moveTo(px, area.top); ctx.lineTo(px, area.bottom); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillText(m.label, Math.min(px + 3, area.right - ctx.measureText(m.label).width),
            area.top + 12 + (i % 3) * 12);
        });
        ctx.restore();
      }
    };

    function stats(s) {
      var pts = s.points || [];
      var host = p.body.querySelector('[data-role="ser-stats"]');
      host.textContent = '';
      if (!pts.length) { return; }
      var vals = pts.map(function (q) { return q.value; });
      var pairs = [
        ['Punkter', s.downsampledFrom ? pts.length + ' av ' + s.downsampledFrom : String(pts.length)],
        ['Första', fmtDay(Date.parse(pts[0].effectiveAt))],
        ['Senaste', fmtDay(Date.parse(pts[pts.length - 1].effectiveAt))],
        ['Min', num(Math.min.apply(null, vals))],
        ['Max', num(Math.max.apply(null, vals))],
        ['Senaste värde', num(vals[vals.length - 1]) + (s.unit ? ' ' + s.unit : '')]
      ];
      if (s.downsampledFrom) { pairs[3][0] = 'Min (visade)'; pairs[4][0] = 'Max (visade)'; }
      pairs.forEach(function (pr) {
        var d = el('div');
        d.appendChild(el('dt', null, pr[0]));
        d.appendChild(el('dd', null, pr[1]));
        host.appendChild(d);
      });
    }

    function notes(data, s) {
      var host = p.body.querySelector('[data-role="ser-notes"]');
      host.textContent = '';
      if (s && s.downsampledFrom) {
        banner(host, 'Visar ' + s.points.length + ' av ' + s.downsampledFrom +
          ' punkter (LTTB: toppar och dalar bevaras, och ALLA värden utanför gräns visas alltid).');
      }
      if (!data.complete) { banner(host, 'Ofullständig serie: äldre punkter saknas (genomsökningen nådde sin gräns).'); }
      if (data.nonNumericCount) { banner(host, data.nonNumericCount + ' mätvärden är inte numeriska och ritas inte.'); }
      if (data.sparrChecked === false) { banner(host, 'Spärr kunde inte kontrolleras.', true); }
      else if (data.hasBlockedSources) { banner(host, 'Spärrade mätvärden visas inte.', true); }
      if (data.series.length > 1) {
        banner(host, 'Begreppet finns i ' + data.series.length + ' enheter som inte går att räkna om — en serie per enhet.');
      }
      var bi = (data.limitBands || [])[unitIdx];
      if (bi && !bi.band && bi.reason === 'more than one limit applies') {
        banner(host, 'Olika vårdplaner sätter olika gränser — inget gränsfält ritas.', true);
      }
      if ((data.unavailable || []).some(function (u) { return u.indexOf('limits:') === 0; })) {
        banner(host, 'Vårdplanerna kunde inte läsas — inga punkter är bedömda mot gräns.', true);
      }
      if (t0() === null) { banner(host, 'Ingen planstart (T0) registrerad — ingen T+-axel.'); }
    }

    function units(data) {
      var host = p.body.querySelector('[data-role="ser-units"]');
      host.textContent = '';
      if (data.series.length < 2) { return; }
      data.series.forEach(function (s, i) {
        var b = el('button', 'dash-toggle ser-btn', (s.unit || 'utan enhet') + ' (' + (s.downsampledFrom || s.points.length) + ')');
        b.type = 'button';
        b.setAttribute('aria-pressed', i === unitIdx ? 'true' : 'false');
        b.addEventListener('click', function () { unitIdx = i; draw(); });
        host.appendChild(b);
      });
    }

    function applyRange() {
      if (!chart) { return; }
      var xs = chart.data.datasets[0].data.map(function (q) { return q.x; });
      if (!xs.length) { return; }
      var max = xs[xs.length - 1];
      var min = rangeDays === 'all' ? xs[0] : max - Number(rangeDays) * DAY;
      if (chart.resetZoom) { chart.resetZoom('none'); }
      chart.options.scales.x.min = rangeDays === 'all' ? undefined : min;
      chart.options.scales.x.max = rangeDays === 'all' ? undefined : max;
      chart.update('none');
      if (rangeDays === 'all' && refined) { refined = false; draw(); return; }
      if (rangeDays !== 'all') { refine(); }
      Array.prototype.forEach.call(p.body.querySelectorAll('.ser-range .ser-btn'), function (b) {
        b.setAttribute('aria-pressed', b.getAttribute('data-days') === String(rangeDays) ? 'true' : 'false');
      });
    }

    function draw() {
      var data = current.data, s = data.series[unitIdx];
      p.body.querySelector('[data-role="ser-name"]').textContent = data.displayName || current.code;
      p.body.querySelector('[data-role="ser-code"]').textContent = current.code + (s && s.unit ? ' · ' + s.unit : '');
      p.body.querySelector('[data-role="ser-csv"]').href =
        '/dashboard/patients/' + encodeURIComponent(guid) + '/series/' + codePath(current.code) + '?format=csv';
      units(data);
      notes(data, s);
      if (chart) { chart.destroy(); chart = null; }
      if (!s || !s.points.length) {
        p.body.querySelector('[data-role="ser-stats"]').textContent = '';
        p.body.querySelector('[data-role="ser-legend"]').textContent = 'Inga numeriska punkter för begreppet.';
        return;
      }
      stats(s);
      var pts = s.points.map(function (q) {
        return { x: Date.parse(q.effectiveAt), y: q.value, guid: q.observationGuid,
                 ls: q.limitStatus, pg: isPatientGenerated(q) };
      });
      var bandInfo = (data.limitBands || [])[unitIdx] || {};
      var band = bandInfo.band;
      var primary = token('--primary', '#2563eb'), danger = token('--danger', '#dc2626');
      var text = token('--text', '#1e293b'), muted = token('--text-muted', '#64748b');
      var surface = token('--card-bg', '#ffffff');
      var dense = pts.length > 300;
      var zero = t0();

      chart = new Chart(canvas, {
        type: 'line',
        data: { datasets: [{
          data: withGaps(pts), parsing: false, spanGaps: false,
          borderColor: primary, borderWidth: 1.5, tension: 0,
          pointStyle: function (c) {
            var q = c.raw || {};
            if (q.guid && q.guid === selectedGuid) { return 'rectRot'; }
            return outOfRange(q) ? 'triangle' : 'circle';
          },
          pointRadius: function (c) {
            var q = c.raw || {};
            if (q.guid && q.guid === selectedGuid) { return 8; }
            if (outOfRange(q)) { return 5; }
            if (q.pg) { return 4; }           // #1014: visible even when dense
            return dense ? 0 : 3;
          },
          pointHitRadius: 8,
          pointBackgroundColor: function (c) {
            var q = c.raw || {};
            if (q.guid && q.guid === selectedGuid) { return text; }
            // #1014: a patient-generated value is drawn HOLLOW.
            if (q.pg) { return surface; }
            return outOfRange(q) ? danger : primary;
          },
          pointBorderColor: function (c) {
            var q = c.raw || {};
            if (q.guid && q.guid === selectedGuid) { return text; }
            return outOfRange(q) ? danger : primary;
          },
          pointBorderWidth: function (c) { return (c.raw || {}).pg ? 2 : 1; }
        }] },
        options: {
          animation: false, maintainAspectRatio: false, normalized: true,
          interaction: { mode: 'nearest', intersect: true },
          scales: {
            x: { type: 'time', time: { tooltipFormat: 'yyyy-MM-dd HH:mm' },
                 ticks: { color: muted, maxRotation: 0, autoSkip: true,
                   callback: function (v) {
                     var day = fmtTick(v);
                     if (zero === null) { return day; }
                     var d = Math.round((v - zero) / DAY);
                     return [day, (d < 0 ? 'T−' : 'T+') + Math.abs(d) + ' d'];
                   } },
                 grid: { color: token('--border', '#e2e8f0') } },
            y: { ticks: { color: muted }, grid: { color: token('--border', '#e2e8f0') },
                 title: { display: !!s.unit, text: s.unit || '', color: muted } }
          },
          plugins: {
            legend: { display: false },
            tooltip: { callbacks: { label: function (c) {
              var q = c.raw || {};
              return num(q.y) + (s.unit ? ' ' + s.unit : '') + (q.ls ? ' — ' + (LIMIT_TEXT[q.ls] || q.ls) : '') +
                (q.pg ? ' — patientgenererad' : '') +
                (q.guid === selectedGuid ? ' (vald)' : '');
            } } },
            pdhcMarkers: { lo: band ? band.low : null, hi: band ? band.high : null,
              fill: 'rgba(22, 163, 74, 0.10)', line: muted, text: text, markers: markers() },
            zoom: {
              zoom: { wheel: { enabled: true, modifierKey: 'ctrl' }, pinch: { enabled: true }, mode: 'x' },
              pan: { enabled: true, mode: 'x', onPanComplete: function () { refine(); } },
              limits: { x: { min: 'original', max: 'original' } },
              onZoomComplete: function () { refine(); }
            }
          },
          onClick: function (evt, els) {
            if (!els.length) { return; }
            var q = chart.data.datasets[0].data[els[0].index];
            if (q && q.guid && !events.selectGuid(q.guid)) {
              p.body.querySelector('[data-role="ser-legend"]').textContent =
                'Punkten ligger längre bak i händelselistan än vad som är laddat.';
            }
          }
        },
        plugins: [markerPlugin]
      });
      // AFTER Chart.js and hammer attach: let a vertical drag scroll the page.
      canvas.style.touchAction = 'pan-y';
      var nPg = pts.filter(function (q) { return q.pg; }).length;   // #1014
      canvas.setAttribute('aria-label', (data.displayName || current.code) + ': ' + pts.length +
        ' punkter' + (nPg ? ' (varav ' + nPg + ' patientgenererade)' : '') + ' från ' + fmtDay(pts[0].x) + ' till ' + fmtDay(pts[pts.length - 1].x) +
        ', senaste ' + num(pts[pts.length - 1].y) + (s.unit ? ' ' + s.unit : '') + '.');
      p.body.querySelector('[data-role="ser-legend"]').textContent =
        'Romb = vald mätning. Triangel = utanför vårdplanens gräns. Grönt fält = gränsen' +
        (band ? ' ' + limitRange(band) + ' — ' + limitSource(band) : ' (ingen entydig gräns)') + '. ' +
        'Streckade linjer = plan- och diagnoshändelser. ' +
        // #1014: explained only when the series actually holds such a point.
        (nPg ? 'Ofylld punkt = patientgenererad (registrerad av patienten, inte av vården). ' : '') +
        'Zooma: nyp (touch) eller ctrl+hjul. Panorera: dra i sidled.';
      applyRange();
    }

    /* FULL RESOLUTION WHEN ZOOMED IN (plan step 20). The overview is LTTB-
     * downsampled server-side; once the visible window is narrower, ask for
     * just that window. If it still exceeds the target it comes back
     * downsampled too, and the note says so — never a claim of "all". */
    function refine() {
      var s = current && current.data.series[unitIdx];
      if (!chart || !s || !s.downsampledFrom) { return; }
      clearTimeout(refineTimer);
      refineTimer = setTimeout(function () {
        var x = chart.scales.x;
        var frm = new Date(x.min).toISOString(), to = new Date(x.max).toISOString();
        if (refineCtl) { refineCtl.abort(); }
        refineCtl = typeof AbortController === 'function' ? new AbortController() : null;
        fetch('/dashboard/patients/' + encodeURIComponent(guid) + '/series/' + codePath(current.code) +
              '?from=' + encodeURIComponent(frm) + '&to=' + encodeURIComponent(to), {
          credentials: 'same-origin', headers: { 'Accept': 'application/json' },
          signal: refineCtl ? refineCtl.signal : undefined
        }).then(function (res) { return res.ok ? res.json() : null; }).then(function (data) {
          if (!data || !chart) { return; }
          var w = (data.series || []).filter(function (q) { return q.unit === s.unit; })[0];
          if (!w) { return; }
          chart.data.datasets[0].data = withGaps(w.points.map(function (q) {
            return { x: Date.parse(q.effectiveAt), y: q.value, guid: q.observationGuid,
                     ls: q.limitStatus, pg: isPatientGenerated(q) };
          }));
          chart.update('none');
          refined = true;
          var host = p.body.querySelector('[data-role="ser-notes"]');
          var first = host.firstChild;
          var text = w.downsampledFrom
            ? 'Intervallet: visar ' + w.points.length + ' av ' + w.downsampledFrom + ' punkter (LTTB).'
            : 'Intervallet: alla ' + w.points.length + ' punkter (full upplösning).';
          if (first && /^Visar |^Intervallet: /.test(first.textContent)) { first.textContent = text; }
        }).catch(function () { /* the overview stays; nothing is claimed */ });
      }, 300);
    }

    function load(row) {
      if (controller) { controller.abort(); }
      controller = typeof AbortController === 'function' ? new AbortController() : null;
      p.status.hidden = false;
      p.status.classList.remove('is-error');
      p.status.textContent = 'Hämtar tidsserie…';
      fetch('/dashboard/patients/' + encodeURIComponent(guid) + '/series/' + codePath(row.codeCanonical), {
        credentials: 'same-origin', headers: { 'Accept': 'application/json' },
        signal: controller ? controller.signal : undefined
      }).then(function (res) {
        return res.json().then(function (body) {
          if (!res.ok) { throw new Error((body && (body.message || body.error)) || 'fel ' + res.status); }
          return body;
        }, function () { throw new Error('Oväntat svar från servern (' + res.status + ').'); });
      }).then(function (data) {
        current = { code: row.codeCanonical, data: data };
        unitIdx = 0;
        data.series.forEach(function (s, i) {
          if (s.points.some(function (q) { return q.observationGuid === selectedGuid; })) { unitIdx = i; }
        });
        p.status.hidden = true;
        p.body.hidden = false;
        p.node.setAttribute('aria-busy', 'false');
        draw();
      }).catch(function (err) {
        if (err && err.name === 'AbortError') { return; }
        showError(p, err);
      });
    }

    function show(row) {
      if (!row || !row.codeCanonical) { return; }
      selectedGuid = row.observationGuid;
      if (current && current.code === row.codeCanonical && chart) {
        chart.update('none');   // same series: only the highlight moves
        return;
      }
      load(row);
    }

    function start() {
      p = panel('panel-series');
      canvas = p.body.querySelector('[data-role="ser-canvas"]');
      Array.prototype.forEach.call(p.body.querySelectorAll('.ser-range .ser-btn'), function (b) {
        b.addEventListener('click', function () { rangeDays = b.getAttribute('data-days'); applyRange(); });
      });
      events.onSelect(show);
    }

    return { start: start };
  })();

  loadCard();
  loadPlan();
  events.start();
  series.start();
  filters.start();
})();
