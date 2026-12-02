/**
 * Chronexa Frontend Entrypoint: shared state, tab navigation, storyline explorer,
 * TextOS Action tab, corpus inspector, and module bootstrap.
 */
import { apiProposeAction, isLiveBackend, startHealthPolling, updateLiveBanner } from './api.js';
import { initChatModule } from './chat.js';
import { evaluateDemoAction } from './demoFallback.js';
import { initSearchModule } from './search.js';
import { STORYLINES, escapeHtml, formatHumanDate, showToast } from './utils.js';

const DATA = window.CHRONEXA_DATA || { benchmarks: [], actions: [], corpus_sample: [] };

const state = {
  currentBenchmark: DATA.benchmarks[0] || {},
  currentStoryline: 'rp',
  currentAction: DATA.actions[0] || {},
};

function initTabNavigation() {
  document.querySelectorAll('.nav-tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.nav-tab-btn').forEach((b) => b.classList.remove('active'));
      document.querySelectorAll('.tab-pane').forEach((p) => p.classList.remove('active'));
      btn.classList.add('active');
      const tabId = btn.getAttribute('data-tab');
      const pane = tabId ? document.getElementById(tabId) : null;
      if (pane) pane.classList.add('active');
    });
  });
}

function initStorylineModule() {
  const container = document.getElementById('timelineItems');
  if (!container) return;

  function renderStoryline(storyKey) {
    state.currentStoryline = storyKey;
    const items = STORYLINES[storyKey] || [];
    container.innerHTML = '';
    items.forEach((it) => {
      const div = document.createElement('div');
      div.className = 'timeline-item';
      div.innerHTML = `
        <div class="timeline-card">
          <div class="timeline-date-tag">${escapeHtml(it.date)}</div>
          <div class="timeline-title">${escapeHtml(it.title)}</div>
          <div class="timeline-desc">${escapeHtml(it.desc)}</div>
          <div class="timeline-record">Source Record: <code>${escapeHtml(it.record)}</code></div>
        </div>
      `;
      container.appendChild(div);
    });

    document.querySelectorAll('.storyline-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.getAttribute('data-story') === storyKey);
    });
  }

  document.querySelectorAll('.storyline-btn').forEach((btn) => {
    btn.addEventListener('click', () => renderStoryline(btn.getAttribute('data-story')));
  });

  renderStoryline('rp');
}

function initActionsModule() {
  const actionPresetsGrid = document.getElementById('actionPresetsGrid');
  const actionCommandInput = document.getElementById('actionCommandInput');
  const actionAsOfInput = document.getElementById('actionAsOfInput');
  const actionJsonOutput = document.getElementById('actionJsonOutput');
  const guardrailBanner = document.getElementById('guardrailBanner');
  const guardrailText = document.getElementById('guardrailText');
  const btnParseAction = document.getElementById('btnParseAction');
  const btnCopyJson = document.getElementById('btnCopyJson');

  if (!actionPresetsGrid || !actionCommandInput || !actionJsonOutput) return;

  function loadAction(act, isDemoReplay = false) {
    if (!act) return;
    state.currentAction = act;
    actionCommandInput.value = act.command || '';
    const predicted = act.predicted || [];
    const isConfirm = predicted.some((p) => p.type === 'confirm');
    const isClarify = predicted.some((p) => p.type === 'clarify');
    const modeSuffix = isDemoReplay ? ' (Demo Replay)' : '';

    if (isConfirm) {
      guardrailBanner.className = 'guardrail-alert confirm';
      guardrailText.textContent = `⚠️ Destructive Action Guardrail${modeSuffix}: Requires explicit user confirmation before executing.`;
    } else if (isClarify) {
      guardrailBanner.className = 'guardrail-alert confirm';
      guardrailText.textContent = `❓ Ambiguity Resolution${modeSuffix}: Multiple entity candidates detected; requesting clarification.`;
    } else {
      guardrailBanner.className = 'guardrail-alert safe';
      guardrailText.textContent = `✓ Validated Dry-Run Action${modeSuffix}: Conforms strictly to allowlisted schemas.`;
    }

    actionJsonOutput.textContent = JSON.stringify(predicted, null, 2);
  }

  function renderActionPresets() {
    actionPresetsGrid.innerHTML = '';
    (DATA.actions || []).forEach((act, idx) => {
      const card = document.createElement('div');
      card.className = `action-btn-card ${idx === 0 ? 'active' : ''}`;
      const pType = act.predicted && act.predicted[0] ? act.predicted[0].type : 'tool.call';
      card.innerHTML = `
        <div class="action-btn-title">${escapeHtml(act.command)}</div>
        <div class="action-btn-type">→ ${escapeHtml(pType)}</div>
      `;
      card.addEventListener('click', () => {
        document.querySelectorAll('.action-btn-card').forEach((c) => c.classList.remove('active'));
        card.classList.add('active');
        loadAction(act, !isLiveBackend());
      });
      actionPresetsGrid.appendChild(card);
    });
  }

  if (btnParseAction) {
    btnParseAction.addEventListener('click', async () => {
      const rawInput = actionCommandInput.value.trim();
      const asOfVal = actionAsOfInput ? actionAsOfInput.value.trim() : '2026-09-18T18:00:00-07:00';

      if (isLiveBackend() && rawInput) {
        guardrailBanner.className = 'guardrail-alert safe';
        guardrailText.textContent = '⏳ Parsing command via live ActionParser API...';
        try {
          const res = await apiProposeAction({ command: rawInput, asOf: asOfVal });
          if (res.predicted) {
            loadAction({ command: rawInput, predicted: res.predicted }, false);
            showToast('Live dry-run action parsed!');
          } else {
            actionJsonOutput.textContent = JSON.stringify(res, null, 2);
          }
          return;
        } catch (err) {
          console.warn('Live action API failed, falling back to demo replay:', err);
          updateLiveBanner(false);
          showToast('Live backend unavailable. Switched to Demo Replay mode.');
        }
      }

      const fallback = evaluateDemoAction(DATA, rawInput);
      loadAction(fallback, true);
      showToast('Demo Replay payload updated!');
    });
  }

  if (btnCopyJson) {
    btnCopyJson.addEventListener('click', () => {
      navigator.clipboard.writeText(actionJsonOutput.textContent).then(() => {
        showToast('JSON payload copied to clipboard!');
      });
    });
  }

  renderActionPresets();
  if (DATA.actions && DATA.actions.length > 0) {
    loadAction(DATA.actions[0], true);
  }
}

function initCorpusModule() {
  const corpusDisplayList = document.getElementById('corpusDisplayList');
  const corpusSearchInput = document.getElementById('corpusSearchInput');
  const corpusSourceSelect = document.getElementById('corpusSourceSelect');
  const corpusFilteredCount = document.getElementById('corpusFilteredCount');

  if (!corpusDisplayList || !corpusSearchInput || !corpusSourceSelect) return;

  function renderCorpus() {
    const q = (corpusSearchInput.value || '').trim().toLowerCase();
    const srcFilter = corpusSourceSelect.value;
    const sample = DATA.corpus_sample || [];

    const filtered = sample.filter((item) => {
      if (srcFilter !== 'all') {
        const st = (item.source_type || '').toLowerCase();
        if (srcFilter === 'slack' && !st.includes('slack')) return false;
        if (srcFilter === 'email' && !st.includes('email') && !st.includes('gmail')) return false;
        if (srcFilter === 'meeting' && !st.includes('meeting')) return false;
        if (srcFilter === 'calendar' && !st.includes('calendar')) return false;
        if (srcFilter === 'dictation' && !st.includes('dictation')) return false;
      }
      if (q) {
        const textMatch = item.text.toLowerCase().includes(q);
        const idMatch = item.id.toLowerCase().includes(q);
        const recMatch = item.record.toLowerCase().includes(q);
        if (!textMatch && !idMatch && !recMatch) return false;
      }
      return true;
    });

    if (corpusFilteredCount) {
      corpusFilteredCount.textContent = `Showing ${filtered.length} of ${sample.length} sample units`;
    }
    corpusDisplayList.innerHTML = '';

    if (filtered.length === 0) {
      corpusDisplayList.innerHTML = `
        <div class="citation-card">
          <div class="citation-snippet" style="color: var(--text-muted);">No records found matching filters.</div>
        </div>
      `;
      return;
    }

    filtered.slice(0, 30).forEach((u) => {
      const card = document.createElement('div');
      card.className = 'citation-card';
      card.innerHTML = `
        <div class="citation-meta">
          <span><strong>[${escapeHtml(u.id)}]</strong> · Record: <code>${escapeHtml(u.record)}</code> (${escapeHtml(u.source_type)})</span>
          <span>${escapeHtml(formatHumanDate(u.time))}</span>
        </div>
        <div class="citation-snippet">${escapeHtml(u.text)}</div>
      `;
      corpusDisplayList.appendChild(card);
    });
  }

  corpusSearchInput.addEventListener('input', renderCorpus);
  corpusSourceSelect.addEventListener('change', renderCorpus);
  renderCorpus();
}

export function bootstrapApp() {
  initTabNavigation();
  startHealthPolling(8000);
  const searchApi = initSearchModule({ data: DATA, state });
  initStorylineModule();
  initActionsModule();
  initCorpusModule();
  initChatModule({
    data: DATA,
    onAsOfChange: (newAsOf) => searchApi.syncAsOf(newAsOf),
  });
}

bootstrapApp();
