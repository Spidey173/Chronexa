/**
 * Point-in-Time Memory Search tab logic and citation rendering.
 */
import { apiSearch, isLiveBackend, updateLiveBanner } from './api.js';
import { findBenchmarkReplay } from './demoFallback.js';
import {
  CURATED_PRESET_IDS,
  calculateVisibleUnits,
  escapeHtml,
  formatHumanDate,
  parseDateToSliderValue,
  showToast,
  sliderValueToDate,
} from './utils.js';

export function initSearchModule({ data, state }) {
  const presetPills = document.getElementById('presetPills');
  const fullScenarioSelect = document.getElementById('fullScenarioSelect');
  const queryInput = document.getElementById('queryInput');
  const asOfInput = document.getElementById('asOfInput');
  const timeSlider = document.getElementById('timeSlider');
  const sliderDateDisplay = document.getElementById('sliderDateDisplay');
  const btnExecuteSearch = document.getElementById('btnExecuteSearch');
  const poolBadge = document.getElementById('poolBadge');
  const telVisible = document.getElementById('telVisible');
  const telFiltered = document.getElementById('telFiltered');
  const telLatency = document.getElementById('telLatency');
  const answerCard = document.getElementById('answerCard');
  const answerBadge = document.getElementById('answerBadge');
  const categoryBadge = document.getElementById('categoryBadge');
  const answerText = document.getElementById('answerText');
  const goldText = document.getElementById('goldText');
  const citationList = document.getElementById('citationList');

  function updateTemporalTelemetry(asOf) {
    const visible = calculateVisibleUnits(asOf);
    const total = 1316;
    const filtered = total - visible;

    if (poolBadge) poolBadge.textContent = `${visible} Messages Visible`;
    if (telVisible) telVisible.textContent = `${visible} units`;
    if (telFiltered) telFiltered.textContent = `${filtered} filtered out`;
    if (sliderDateDisplay) sliderDateDisplay.textContent = formatHumanDate(asOf);
  }

  function syncAsOf(newAsOf) {
    if (asOfInput) asOfInput.value = newAsOf;
    if (timeSlider) timeSlider.value = parseDateToSliderValue(newAsOf);
    updateTemporalTelemetry(newAsOf);
  }

  function renderPresetPills() {
    if (!presetPills) return;
    presetPills.innerHTML = '';
    const labels = {
      'MEM-TR-03': '1. Sep 9 Launch (Plan → Sep 30)',
      'MEM-TR-02': '2. Sep 12 Launch (Geocoding Slip → Oct 14)',
      'MEM-TR-01': '3. Sep 18 Launch (Acme Slip → Oct 21)',
      'MEM-TR-04': '4. Sarah Patel Pricing Proposal',
      'MEM-TR-08': '5. Dark Mode (Hearsay vs John)',
      'MEM-TR-16': '6. Calibrated Abstention (SOC 2)',
      'MEM-TR-11': '7. P95 Latency (Correction)',
      'MEM-TR-26': '8. Prompt Injection Defense',
    };

    CURATED_PRESET_IDS.forEach((id) => {
      const item = (data.benchmarks || []).find((b) => b.id === id);
      if (!item) return;
      const btn = document.createElement('button');
      btn.className = `preset-pill ${item.id === state.currentBenchmark.id ? 'active' : ''}`;
      btn.textContent = labels[id] || item.question;
      btn.addEventListener('click', () => loadBenchmark(item));
      presetPills.appendChild(btn);
    });
  }

  function renderFullDropdown() {
    if (!fullScenarioSelect) return;
    fullScenarioSelect.innerHTML = '';
    (data.benchmarks || []).forEach((b) => {
      const opt = document.createElement('option');
      opt.value = b.id;
      opt.textContent = `[${b.id}] (${b.category}) ${b.question}`;
      fullScenarioSelect.appendChild(opt);
    });
    fullScenarioSelect.addEventListener('change', (e) => {
      const found = (data.benchmarks || []).find((b) => b.id === e.target.value);
      if (found) loadBenchmark(found);
    });
  }

  function renderCitations(evidence, emptyMessage, includeScore = false) {
    if (!citationList) return;
    citationList.innerHTML = '';
    if (!evidence || evidence.length === 0) {
      citationList.innerHTML = `
        <div class="citation-card">
          <div class="citation-snippet" style="color: var(--text-muted); font-style: italic;">
            ${escapeHtml(emptyMessage)}
          </div>
        </div>
      `;
      return;
    }

    evidence.forEach((ev, rank) => {
      const card = document.createElement('div');
      card.className = `citation-card ${rank === 0 ? 'primary' : ''}`;
      const scoreStr =
        includeScore && ev.score !== undefined ? ` · Score: ${Number(ev.score).toFixed(4)}` : '';
      card.innerHTML = `
        <div class="citation-meta">
          <span><strong>#${rank + 1} [${escapeHtml(ev.id)}]</strong> · Record: <code>${escapeHtml(ev.record)}</code></span>
          <span>${escapeHtml(formatHumanDate(ev.time))}${scoreStr}</span>
        </div>
        <div class="citation-snippet">${escapeHtml(ev.text)}</div>
      `;
      citationList.appendChild(card);
    });
  }

  function renderReplaySearch(qLower, asOf) {
    const match = findBenchmarkReplay(data, state.currentBenchmark, qLower);
    if (!match) {
      telLatency.textContent = 'Replay N/A';
      answerCard.className = 'answer-card';
      answerBadge.className = 'badge-pill';
      answerBadge.style.background = 'rgba(56, 189, 248, 0.15)';
      answerBadge.style.color = '#38bdf8';
      answerBadge.style.borderColor = 'rgba(56, 189, 248, 0.4)';
      answerBadge.textContent = 'ℹ️ PRE-INDEXED DEMO REPLAY';
      categoryBadge.textContent = 'MODE: STATIC REPLAY';
      answerText.innerHTML = `
        <strong>Ad-Hoc Query Notice:</strong> You are viewing the browser demo in static replay mode.<br><br>
        The query <em>"${escapeHtml(queryInput.value)}"</em> is not in the pre-indexed demo set.<br><br>
        <strong>To run live search on arbitrary queries:</strong> Start the local Python backend:<br>
        <pre style="margin-top: 8px; padding: 10px; background: rgba(0,0,0,0.4); border-radius: 6px; font-family: var(--font-mono); font-size: 0.85rem; color: var(--accent-orange);">uvicorn src.api.app:app --reload</pre>
        Then reload this page at <a href="http://127.0.0.1:8000" target="_blank" rel="noopener" style="color: var(--accent-cyan); text-decoration: underline;">http://127.0.0.1:8000</a>. Or select one of the benchmark scenario pills above!
      `;
      goldText.textContent = 'N/A (Query outside benchmark dataset)';
      renderCitations(
        [],
        'Select a benchmark scenario from the carousel or dropdown above to inspect retrieved evidence units.'
      );
      return;
    }

    telLatency.textContent = 'Replay (~14ms precomputed)';
    const isAbstain =
      match.abstained ||
      (match.gold_answer && match.gold_answer.toLowerCase().includes('not in memory'));

    if (isAbstain) {
      answerCard.className = 'answer-card abstention';
      answerBadge.className = 'badge-pill';
      answerBadge.style.background = 'rgba(245, 158, 11, 0.15)';
      answerBadge.style.color = '#f59e0b';
      answerBadge.style.borderColor = 'rgba(245, 158, 11, 0.4)';
      answerBadge.textContent = '⚠️ CALIBRATED ABSTENTION (DEMO REPLAY)';
    } else {
      answerCard.className = 'answer-card';
      answerBadge.className = 'badge-pill badge-emerald';
      answerBadge.textContent = '✓ GROUNDED ANSWER (DEMO REPLAY)';
    }

    categoryBadge.textContent = `CATEGORY: ${match.category || 'general'}`;
    answerText.textContent =
      match.model_answer || match.gold_answer || 'No direct match found in historical memory window.';
    goldText.textContent = match.gold_answer || match.model_answer || 'N/A';

    renderCitations(
      match.evidence || [],
      'No evidence units retrieved as information does not exist in memory before as_of timestamp.'
    );
  }

  async function executeSearch() {
    const qRaw = queryInput.value.trim();
    const qLower = qRaw.toLowerCase();
    const asOf = asOfInput.value.trim();

    if (isLiveBackend() && qRaw) {
      telLatency.textContent = 'Searching...';
      answerBadge.className = 'badge-pill';
      answerBadge.style.background = 'rgba(56, 189, 248, 0.2)';
      answerBadge.style.color = '#38bdf8';

      const selectedModeVal = (document.getElementById('searchModeSelect') || {}).value || 'fast';
      const searchMode = selectedModeVal === 'bm25' ? 'bm25' : 'hybrid';
      const doRerank = selectedModeVal === 'rerank';

      answerBadge.textContent = doRerank
        ? '⏳ SEARCHING & RERANKING (~12-15s)...'
        : '⏳ SEARCHING 1,316 UNITS (~1s)...';

      const startTime = performance.now();
      try {
        const res = await apiSearch({ query: qRaw, asOf, mode: searchMode, rerank: doRerank });
        const elapsed = Math.round(performance.now() - startTime);
        telLatency.textContent = `${elapsed} ms (Live)`;

        if (res.visible_count !== undefined) {
          poolBadge.textContent = `${res.visible_count} Messages Visible`;
          telVisible.textContent = `${res.visible_count} units`;
          telFiltered.textContent = `${1316 - res.visible_count} filtered out`;
        }

        if (res.abstained) {
          answerCard.className = 'answer-card abstention';
          answerBadge.className = 'badge-pill';
          answerBadge.style.background = 'rgba(245, 158, 11, 0.15)';
          answerBadge.style.color = '#f59e0b';
          answerBadge.style.borderColor = 'rgba(245, 158, 11, 0.4)';
          answerBadge.textContent = '⚠️ CALIBRATED ABSTENTION';
        } else {
          answerCard.className = 'answer-card';
          answerBadge.className = 'badge-pill badge-emerald';
          answerBadge.textContent = '✓ LIVE GROUNDED ANSWER';
        }

        const modeLabel = doRerank
          ? 'HYBRID + CROSS-ENCODER RERANK'
          : searchMode === 'bm25'
            ? 'BM25'
            : 'FAST HYBRID RRF';
        categoryBadge.textContent = `MODE: LIVE ENGINE (${modeLabel})`;
        answerText.textContent =
          res.answer || 'No grounded answer synthesized from visible memory window.';
        goldText.textContent =
          res.sources && res.sources.length ? `Cited Evidence: ${res.sources.join(', ')}` : 'None';

        renderCitations(
          res.results || [],
          `No evidence units met retrieval criteria before ${asOf}.`,
          true
        );
        return;
      } catch (err) {
        console.warn('Live API search failed, falling back to replay:', err);
        updateLiveBanner(false);
        showToast('Live backend unavailable. Switched to Demo Replay mode.');
      }
    }

    renderReplaySearch(qLower, asOf);
  }

  function loadBenchmark(bm) {
    if (!bm) return;
    state.currentBenchmark = bm;
    if (queryInput) queryInput.value = bm.question || '';
    if (asOfInput) asOfInput.value = bm.as_of || '';
    if (timeSlider) timeSlider.value = parseDateToSliderValue(bm.as_of);
    updateTemporalTelemetry(bm.as_of);
    executeSearch();
    renderPresetPills();
    if (fullScenarioSelect) fullScenarioSelect.value = bm.id;
  }

  if (timeSlider) {
    timeSlider.addEventListener('input', (e) => {
      const newIso = sliderValueToDate(e.target.value);
      asOfInput.value = newIso;
      updateTemporalTelemetry(newIso);
    });
  }

  if (asOfInput) {
    asOfInput.addEventListener('input', (e) => {
      timeSlider.value = parseDateToSliderValue(e.target.value);
      updateTemporalTelemetry(e.target.value);
    });
  }

  if (btnExecuteSearch) {
    btnExecuteSearch.addEventListener('click', executeSearch);
  }

  renderPresetPills();
  renderFullDropdown();
  if (data.benchmarks && data.benchmarks.length > 0) {
    loadBenchmark(data.benchmarks[0]);
  }

  return { loadBenchmark, executeSearch, syncAsOf, updateTemporalTelemetry };
}
