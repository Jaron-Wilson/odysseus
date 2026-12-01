// static/js/appVoices.js
//
// Settings > AI Defaults > Voices per app. Each app (voice calls, the phone
// line, chat read aloud, Ask Odysseus, other add-ons) can speak with its own
// voice: any voice of the ElevenLabs account (through the add-on) or a local
// Kokoro voice. "Main voice" keeps the app on the voice set in Voice call.
// Stored as the tts_app_voices setting (services/tts/app_voices.py).
//
// Previews never spend ElevenLabs credits: an ElevenLabs voice plays its
// recorded sample (preview_url); a Kokoro voice is made on this server.

const SAMPLE = "Hi, I'm your assistant. This is how I sound.";
const CATEGORY = { cloned: 'Your cloned voices', professional: 'Your professional voices',
  generated: 'Your designed voices', premade: 'Ready-made voices' };

const _esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// A select value: "<provider>|<voice>", "" for the main voice.
const valueOf = (provider, voice) => provider + '|' + (voice || '');
const parseValue = (v) => {
  const i = String(v || '').indexOf('|');
  return i < 0 ? null : { provider: v.slice(0, i), voice: v.slice(i + 1) };
};

function wire(card) {
  const appsBox = card.querySelector('#set-avApps');
  const listBox = card.querySelector('#set-avList');
  const msg = card.querySelector('#set-avMsg');
  if (!appsBox || !listBox) return null;
  let data = null, audio = null, loading = false;

  const say = (text, bad) => {
    if (!msg) return;
    msg.textContent = text || '';
    msg.style.color = bad ? 'var(--red)' : '';
  };

  const stop = () => { if (audio) { try { audio.pause(); } catch (_) { /* gone */ } audio = null; } };

  // ElevenLabs voice ids as the add-on gives them; Kokoro ones are "kokoro:<name>".
  const voiceRow = (provider, voice) => {
    if (!data) return null;
    if (provider === 'local') return data.voices.find(v => v.provider === 'kokoro' && v.id === 'kokoro:' + (voice || 'af_heart'));
    if (provider.startsWith('mod:')) return data.voices.find(v => v.provider === 'elevenlabs' && v.id === voice);
    return null;
  };

  async function play(provider, voice) {
    stop();
    say('');
    try {
      if (provider === 'local') {
        const r = await fetch('/api/tts/preview', {
          method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider: 'local', voice: voice || 'af_heart', text: SAMPLE }),
        });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          throw new Error((err.detail && err.detail.message) || 'Preview failed (' + r.status + ')');
        }
        const url = URL.createObjectURL(await r.blob());
        audio = new Audio(url);
        audio.onended = () => URL.revokeObjectURL(url);
      } else {
        const row = voiceRow(provider, voice);
        if (!row || !row.preview_url) throw new Error('This voice has no recorded sample to play.');
        audio = new Audio(row.preview_url);
      }
      await audio.play();
    } catch (e) {
      say(e.message, true);
    }
  }

  function options(mainLabel) {
    const groups = {};
    for (const v of data.voices) {
      const g = v.provider === 'kokoro' ? 'Kokoro (local, free)'
        : 'ElevenLabs: ' + (CATEGORY[v.category] || 'Other voices');
      const tags = v.labels ? [v.labels.gender, v.labels.accent].filter(Boolean).join(', ') : '';
      const value = v.provider === 'kokoro' ? valueOf('local', v.id.slice('kokoro:'.length)) : valueOf('mod:elevenlabs', v.id);
      (groups[g] = groups[g] || []).push(`<option value="${_esc(value)}">${_esc(v.name + (tags ? ' (' + tags + ')' : ''))}</option>`);
    }
    let html = `<option value="">${_esc(mainLabel)}</option>`;
    const order = [...Object.values(CATEGORY).map(c => 'ElevenLabs: ' + c), 'ElevenLabs: Other voices', 'Kokoro (local, free)'];
    for (const g of order) if (groups[g]) html += `<optgroup label="${_esc(g)}">${groups[g].join('')}</optgroup>`;
    return html;
  }

  function mainLabel() {
    const m = data.main || {};
    const p = String(m.provider || '');
    const row = voiceRow(p === 'elevenlabs' ? 'mod:elevenlabs' : p, m.voice);
    if (row) return 'Main voice (' + row.name + ')';
    if (p === 'disabled' || p === 'browser') return 'Main voice (browser)';
    return 'Main voice';
  }

  function render() {
    const main = mainLabel();
    const opts = options(main);
    appsBox.innerHTML = data.apps.map(a => `
      <div class="settings-row" data-app="${_esc(a.id)}">
        <label class="settings-label" for="set-av-${_esc(a.id)}" title="${_esc(a.help)}">${_esc(a.label)}</label>
        <select id="set-av-${_esc(a.id)}" class="settings-select" >${opts}</select>
        <button type="button" class="admin-btn-sm" data-play="${_esc(a.id)}" style="flex-shrink:0" title="Play a sample of this voice">Play</button>
      </div>`).join('');
    for (const a of data.apps) {
      const sel = appsBox.querySelector('#set-av-' + a.id);
      const c = data.choices[a.id];
      const v = c ? valueOf(c.provider === 'elevenlabs' ? 'mod:elevenlabs' : c.provider, c.voice) : '';
      if (v && ![...sel.options].some(o => o.value === v)) {
        // A voice the list does not have (deleted from the account, another add-on).
        const o = document.createElement('option'); o.value = v; o.textContent = c.voice || c.provider; sel.appendChild(o);
      }
      sel.value = v;
      sel.addEventListener('change', () => save(a.id, sel.value));
    }
    appsBox.querySelectorAll('[data-play]').forEach(btn => btn.addEventListener('click', () => {
      const sel = appsBox.querySelector('#set-av-' + btn.dataset.play);
      let pick = parseValue(sel.value);
      if (!pick) {
        const m = data.main || {};
        const p = String(m.provider || '');
        pick = { provider: p === 'elevenlabs' ? 'mod:elevenlabs' : p, voice: m.voice || '' };
      }
      if (pick.provider !== 'local' && !pick.provider.startsWith('mod:')) { say('The main voice has no sample here; use Preview in Voice call.', true); return; }
      play(pick.provider, pick.voice);
    }));

    listBox.innerHTML = data.voices.map((v, i) => `
      <div class="settings-row">
        <span style="flex:1;font-size:12px;overflow-wrap:anywhere">${_esc(v.name)}
          <span style="opacity:0.6">${_esc(v.provider === 'kokoro' ? 'Kokoro' : 'ElevenLabs' + (v.category ? ', ' + v.category : ''))}</span></span>
        <button type="button" class="admin-btn-sm" data-voice="${i}" style="flex-shrink:0"${v.provider === 'elevenlabs' && !v.preview_url ? ' disabled title="No recorded sample"' : ''}>Play</button>
      </div>`).join('') || '<div style="font-size:12px;opacity:0.7">No voices.</div>';
    listBox.querySelectorAll('[data-voice]').forEach(btn => btn.addEventListener('click', () => {
      const v = data.voices[Number(btn.dataset.voice)];
      if (v.provider === 'kokoro') play('local', v.id.slice('kokoro:'.length));
      else play('mod:elevenlabs', v.id);
    }));
    if (data.elevenlabs_problem) say('ElevenLabs voices: ' + data.elevenlabs_problem, false);
  }

  async function save(app, value) {
    const pick = parseValue(value);
    try {
      const r = await fetch('/api/tts/app-voices', {
        method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ [app]: pick }),
      });
      if (r.status === 403) throw new Error('Only an admin can change these settings.');
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error((body.detail && body.detail.message) || 'Could not save.');
      data.choices = body.choices || {};
      say('Saved');
      setTimeout(() => { if (msg && msg.textContent === 'Saved') say(''); }, 2000);
    } catch (e) {
      say(e.message, true);
    }
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    try {
      const r = await fetch('/api/tts/app-voices', { credentials: 'same-origin' });
      if (!r.ok) throw new Error('Could not load the voices (' + r.status + ').');
      data = await r.json();
      data.voices = data.voices || [];
      data.choices = data.choices || {};
      render();
    } catch (e) {
      say(e.message, true);
    } finally {
      loading = false;
    }
  }

  refresh();
  return refresh;
}

export function initAppVoices(root = document) {
  const card = root.querySelector('#app-voices-settings');
  if (!card || card.dataset.wired) return;
  card.dataset.wired = '1';
  let refresh = null;
  // Load when the card is first seen (the voice list is a call to the add-on).
  if ('IntersectionObserver' in window) {
    const io = new IntersectionObserver((ents) => {
      if (!ents.some(x => x.isIntersecting)) return;
      if (!refresh) refresh = wire(card);
    });
    io.observe(card);
  } else {
    wire(card);
  }
}

if (typeof document !== 'undefined') {
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => initAppVoices());
  else initAppVoices();
}
