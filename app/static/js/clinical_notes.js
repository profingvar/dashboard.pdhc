/*
 * clinical_notes.js — the Clinical Note panel (T-0014). Plain script, no build.
 * Header, text and names are free text: written with textContent, never HTML.
 */
(function () {
  'use strict';
  var root = document.getElementById('dashboard');
  var node = document.getElementById('panel-notes');
  if (!root || !node) { return; }
  var url = '/dashboard/patients/' + encodeURIComponent(root.getAttribute('data-patient-guid')) + '/clinical-notes';
  var MAX_TEXT = 1024, MAX_HEADER = 120;
  function role(name) { return node.querySelector('[data-role="' + name + '"]'); }
  var status = role('status'), body = role('body'), list = role('cn-list'), more = role('cn-more');
  var banners = role('cn-banners'), add = role('cn-add'), form = role('cn-form'), plan = role('cn-plan');
  var count = role('cn-count'), save = role('cn-save'), message = role('cn-message');
  var cursor = null, saving = false;
  var sent = null;   // what was first sent under the current note_id
  var ORIGIN = { scheduled: 'Scheduled', spontaneous: 'Spontaneous' };

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined && text !== null) { n.textContent = String(text); }
    return n;
  }

  function time(iso) {
    var d = new Date(iso || '');
    return isNaN(d.getTime()) ? 'tid ej angiven'
      : d.toLocaleString('sv-SE', { timeZone: 'Europe/Stockholm', dateStyle: 'short', timeStyle: 'short' });
  }

  function answer(res) {
    if ((res.headers.get('content-type') || '').indexOf('application/json') === -1) {
      throw new Error(res.redirected || res.status === 401
        ? 'Sessionen har gått ut. Ladda om sidan för att logga in igen.'
        : 'Oväntat svar från servern (' + res.status + ').');
    }
    return res.json().then(function (data) {
      if (!res.ok) {
        var e = new Error(data.message || data.error || ('fel ' + res.status));
        e.code = data.error;
        throw e;
      }
      return data;
    });
  }

  function item(n) {
    var li = el('li', 'cn-item');
    var head = el('div', 'cn-head');
    head.appendChild(el('strong', null, n.header));
    head.appendChild(el('span', 'cn-badge', ORIGIN[n.origin] || 'Ursprung ej angivet'));
    head.appendChild(el('span', 'plan-meta', time(n.at)));
    li.appendChild(head);
    li.appendChild(el('div', 'cn-text', n.text));
    var who = n.author || (n.authorType === 'Patient' || n.dataOrigin === 'patient_generated'
      ? 'Patienten' : 'Författare ej angiven');
    li.appendChild(el('div', 'plan-meta', [who,
      n.orgName || (n.orgGuid ? 'Organisation ' + n.orgGuid : 'Organisation ej angiven'),
      n.carePlanGuid ? 'Vårdplan: ' + (n.carePlanTitle || n.carePlanGuid) : 'Ingen vårdplan angiven'].join(' · ')));
    return li;
  }

  function plans(data) {
    var chosen = plan.value;
    plan.textContent = '';
    if (data.carePlans.length > 1) {
      var o = el('option', null, 'Välj vårdplan…');
      o.value = '';
      plan.appendChild(o);
    }
    data.carePlans.forEach(function (p) {
      var opt = el('option', null, p.title + (p.periodStart ? ' (från ' + p.periodStart.slice(0, 10) + ')' : ''));
      opt.value = p.guid;
      opt.selected = p.guid === chosen;
      plan.appendChild(opt);
    });
    add.hidden = !data.canCreate || !data.carePlans.length;
    if (data.canCreate && !data.carePlans.length) {
      banners.appendChild(el('div', 'dash-banner', data.carePlansKnown
        ? 'Patienten har ingen pågående vårdplan. En Clinical Note måste höra till en vårdplan och kan därför inte skrivas.'
        : 'Vårdplanerna kunde inte läsas, så en ny Clinical Note kan inte skrivas just nu.'));
    }
    check();
  }

  function load(older) {
    return fetch(url + (older ? '?cursor=' + encodeURIComponent(cursor) : ''), {
      credentials: 'same-origin', headers: { 'Accept': 'application/json' }
    }).then(answer).then(function (data) {
      if (!older) { list.textContent = ''; }
      banners.textContent = '';
      if (data.hasBlockedSources) {
        banners.appendChild(el('div', 'dash-banner is-block', 'Patienten har spärrade uppgifter. Listan kan vara ofullständig.'));
      } else if (!data.sparrChecked) {
        banners.appendChild(el('div', 'dash-banner', 'Spärrar kunde inte kontrolleras.'));
      }
      data.notes.forEach(function (n) { list.appendChild(item(n)); });
      if (!data.notesKnown) {
        banners.appendChild(el('div', 'dash-banner', 'Clinical Notes kunde inte hämtas från cdr1. Det betyder inte att de saknas.'));
      } else if (!list.children.length) {
        list.appendChild(el('li', 'dash-status', 'Inga Clinical Notes.'));
      }
      cursor = data.nextCursor;
      more.hidden = !cursor;
      plans(data);
      status.hidden = true;
      body.hidden = false;
    }).catch(function (err) {
      status.hidden = false;
      status.classList.add('is-error');
      status.textContent = 'Kunde inte hämtas: ' + err.message;
    });
  }

  // Counted as the server counts: code points, after trimming.
  function length(value) { return Array.from(value.trim()).length; }

  function check() {
    var n = length(form.elements.text.value), h = length(form.elements.note_header.value);
    count.textContent = n + ' / ' + MAX_TEXT;
    count.classList.toggle('is-over', n > MAX_TEXT);
    save.disabled = saving || n < 1 || n > MAX_TEXT || h < 1 || h > MAX_HEADER || !plan.value;
  }

  function newId() {
    sent = null;
    form.elements.note_id.value = window.crypto && crypto.randomUUID ? crypto.randomUUID() : '';
  }

  form.addEventListener('input', check);
  form.addEventListener('change', check);
  more.addEventListener('click', function () { load(true); });
  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (saving) { return; }
    var content = JSON.stringify([form.elements.text.value, form.elements.note_header.value, plan.value]);
    if (sent === null) { sent = content; }
    saving = true;
    check();
    message.textContent = 'Sparar…';
    fetch(form.action, {
      method: 'POST', credentials: 'same-origin', headers: { 'Accept': 'application/json' },
      body: new URLSearchParams(new FormData(form))
    }).then(answer).catch(function (err) {
      // An earlier try reached cdr1 although its answer was lost.
      if (err.code !== 'already_saved') { throw err; }
      if (sent !== content) {
        newId();
        load(false);
        throw new Error('Den första versionen sparades redan (se listan). Dina ändringar är inte sparade; ' +
          'tryck Spara igen för att spara dem som en ny anteckning.');
      }
    }).then(function () {
      form.reset();
      newId();
      add.open = false;
      message.textContent = 'Anteckningen är sparad och väntar på vidimering.';
      return load(false);
    }).catch(function (err) {
      // The text stays in the form, and so does its id: a retry cannot double it.
      message.textContent = 'Inte bekräftat: ' + err.message;
    }).then(function () { saving = false; check(); });
  });

  newId();
  load(false);
})();
