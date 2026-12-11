/**
 * Chat UI, message rendering, and delegated interaction handling.
 * Zero inline onclick handlers: all dynamic button clicks use event delegation on #chatMessages.
 */
import { apiProposeAction, apiSearch, isLiveBackend } from './api.js';
import { evaluateDemoChat, isActionIntent } from './demoFallback.js';
import { escapeHtml, formatHumanDate, formatMarkdown, formatTimeShort, showToast } from './utils.js';

let chatInitialized = false;

export function initChatModule({ data, onAsOfChange }) {
  const chatMessages = document.getElementById('chatMessages');
  const chatForm = document.getElementById('chatForm');
  const chatInputField = document.getElementById('chatInputField');
  const chatAsOfSelect = document.getElementById('chatAsOfSelect');
  const chatClearBtn = document.getElementById('chatClearBtn');

  if (!chatMessages || !chatForm || !chatInputField || !chatAsOfSelect) {
    return { handleChatSubmission: () => {} };
  }

  function appendUserMessage(text) {
    const row = document.createElement('div');
    row.className = 'chat-row user';
    row.innerHTML = `
      <div class="chat-user-avatar">AR</div>
      <div class="chat-bubble">
        <div class="chat-meta">
          <span>Alex Rivera (VP Product)</span>
          <span>${formatTimeShort()}</span>
        </div>
        <div class="chat-content">${escapeHtml(text)}</div>
      </div>
    `;
    chatMessages.appendChild(row);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function showTypingIndicator() {
    const row = document.createElement('div');
    row.className = 'chat-row assistant';
    row.id = 'chatTypingIndicator';
    row.innerHTML = `
      <div class="chat-bot-avatar" style="width:30px; height:30px; font-size:0.9rem;">⏱️</div>
      <div class="chat-bubble" style="padding:10px 14px;">
        <div class="chat-typing">
          <span></span><span></span><span></span>
          <span style="font-size:0.75rem; color:var(--text-muted); margin-left:6px; font-family:var(--font-mono);">Searching point-in-time corpus...</span>
        </div>
      </div>
    `;
    chatMessages.appendChild(row);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function removeTypingIndicator() {
    const ind = document.getElementById('chatTypingIndicator');
    if (ind) ind.remove();
  }

  function appendAssistantMessage(payload) {
    removeTypingIndicator();
    const row = document.createElement('div');
    row.className = 'chat-row assistant';

    const asOfLabel = formatHumanDate(payload.asOf || chatAsOfSelect.value);
    const isAction = Boolean(payload.actions && payload.actions.length > 0);
    const isDemo = Boolean(payload.isDemoReplay);
    const tagType = isAction ? 'action' : 'memory';
    const tagText = isDemo
      ? isAction
        ? '🧪 Demo Replay Action Preview'
        : '🧪 Demo Replay Memory'
      : isAction
        ? '⚡ Live TextOS Action Preview'
        : '🔍 Live Grounded Memory';

    let sourcesHtml = '';
    if (payload.sources && payload.sources.length > 0) {
      const sourceItems = payload.sources
        .map(
          (s) => `
          <div class="chat-source-item">
            <div class="chat-source-tag">
              <span>[${escapeHtml(s.id || s)}]</span>
              <span>·</span>
              <span>${escapeHtml(s.speaker || s.source_type || 'Verified Record')}</span>
              <span>·</span>
              <span>${s.time ? escapeHtml(formatHumanDate(s.time)) : 'Point-in-Time Verified'}</span>
            </div>
            <div>${escapeHtml(s.text || s.snippet || 'Evidence passage verified under point-in-time boundary (timestamp <= as_of).')}</div>
          </div>
        `
        )
        .join('');

      const drawerId = `sources_${Math.random().toString(36).substring(2, 9)}`;
      sourcesHtml = `
        <div>
          <button type="button" class="chat-sources-toggle" data-action="toggle-drawer" data-drawer-id="${drawerId}">
            <span>📖 ${payload.sources.length} Grounded Workplace Citation${payload.sources.length > 1 ? 's' : ''}</span>
            <span id="arr_${drawerId}">▼</span>
          </button>
          <div class="chat-sources-drawer" id="${drawerId}">
            ${sourceItems}
          </div>
        </div>
      `;
    }

    let actionHtml = '';
    if (isAction) {
      const actItems = payload.actions
        .map((act) => {
          const actType = act.type || 'unknown';
          const isDestructive = actType === 'confirm';
          const isClarify = actType === 'clarify';
          const cardClass = isDestructive ? 'chat-action-card destructive' : 'chat-action-card';
          const cardId = `act_${Math.random().toString(36).substring(2, 9)}`;

          let buttonsHtml = '';
          if (isDestructive) {
            buttonsHtml = `
              <div class="chat-action-buttons" id="btns_${cardId}">
                <button type="button" class="chat-btn-action" style="background:#f43f5e;" data-action="approve-action" data-card-id="${cardId}">
                  <span>⚠️ Confirm Simulation (Client Dry-Run)</span>
                </button>
                <button type="button" class="chat-btn-action secondary" data-action="abort-action" data-card-id="${cardId}">
                  <span>Cancel</span>
                </button>
              </div>
            `;
          } else if (isClarify) {
            buttonsHtml = `
              <div class="chat-action-buttons">
                <button type="button" class="chat-btn-action secondary" data-action="quick-clarify" data-prompt="Message Sarah Kim on Slack about the pricing proposal">
                  <span>💬 Sarah Kim (Internal Slack)</span>
                </button>
                <button type="button" class="chat-btn-action secondary" data-action="quick-clarify" data-prompt="Email Sarah Patel about the pricing proposal">
                  <span>✉️ Sarah Patel (Acme Freight Email)</span>
                </button>
              </div>
            `;
          } else {
            buttonsHtml = `
              <div class="chat-action-buttons">
                <span class="badge-pill" style="background:rgba(16,185,129,0.15); color:#10b981; font-size:0.72rem; padding:4px 8px;">
                  ✓ Schema Validated · Dry-Run Preview (Live execution requires Operator JWT)
                </span>
              </div>
            `;
          }

          return `
            <div class="${cardClass}" id="${cardId}">
              <div class="chat-action-header">
                <div class="chat-action-type">
                  <span>${isDestructive ? '⚠️' : isClarify ? '🤔' : '⚡'}</span>
                  <span>${escapeHtml(actType)}</span>
                </div>
                <span style="font-family:var(--font-mono); font-size:0.7rem; color:var(--text-muted);">
                  ${isDestructive ? 'Requires Confirmation' : isClarify ? 'Ambiguity Detected' : 'Allowlisted Schema'}
                </span>
              </div>
              <div class="chat-action-args">${escapeHtml(JSON.stringify(act.args, null, 2))}</div>
              ${buttonsHtml}
            </div>
          `;
        })
        .join('');
      actionHtml = `<div>${actItems}</div>`;
    }

    row.innerHTML = `
      <div class="chat-bot-avatar" style="width:32px; height:32px; font-size:1rem;">⏱️</div>
      <div class="chat-bubble">
        <div class="chat-meta">
          <span>Chronexa Assistant</span>
          <span>${formatTimeShort()}</span>
          <span>·</span>
          <span class="chat-tag-pill ${tagType}">${tagText}</span>
        </div>
        <div class="chat-content">${formatMarkdown(payload.text)}</div>
        ${sourcesHtml}
        ${actionHtml}
        <div style="margin-top:10px; font-size:0.7rem; color:var(--text-muted); font-family:var(--font-mono); display:flex; align-items:center; gap:6px;">
          <span>🛡️ Temporal Boundary: ${escapeHtml(asOfLabel)}</span>
          <span>·</span>
          <span>${isDemo ? 'Static Benchmark Replay' : 'Live Backend Engine'}</span>
        </div>
      </div>
    `;

    chatMessages.appendChild(row);
    chatMessages.scrollTop = chatMessages.scrollHeight;
  }

  function resetThread() {
    chatMessages.innerHTML = '';
    const currentAsOf = chatAsOfSelect.value;
    const initialDateLabel = formatHumanDate(currentAsOf);
    appendAssistantMessage({
      text: `Hello Alex! I am **Chronexa**, your workplace memory and safe action assistant.

I index your workplace communications across **Slack, Gmail, Calendar, Meeting Transcripts, and Linear** strictly up to your selected **point-in-time temporal boundary** (currently set to **${initialDateLabel}**).

**Try asking me a question or issuing an action command:**
• *"When is Route Planner v2 launching?"* (Watch answers change if you switch the As-Of date!)
• *"Why did the launch slip from September 30?"*
• *"Message Sarah on Slack that the geocoding fix looks good"*
• *"Email Sarah Patel and ask if she's had a chance to look at the proposal"*
• *"Delete all my emails from Marcus"* (Tests safety confirmation guardrails)
• *"Message Sarah about the pricing proposal"* (Tests entity ambiguity resolution)`,
      sources: [],
      actions: null,
      asOf: currentAsOf,
      isDemoReplay: !isLiveBackend(),
    });
  }

  async function handleChatSubmission(inputRaw) {
    const input = (inputRaw || '').trim();
    if (!input) return;

    appendUserMessage(input);
    showTypingIndicator();

    const currentAsOf = chatAsOfSelect.value;

    if (isLiveBackend()) {
      try {
        if (isActionIntent(input)) {
          const res = await apiProposeAction({ command: input, asOf: currentAsOf });
          if (res && res.predicted) {
            appendAssistantMessage({
              text: 'I have parsed your command via the live backend into a validated dry-run action preview:',
              actions: res.predicted,
              sources: [],
              asOf: currentAsOf,
              isDemoReplay: false,
            });
            return;
          }
        } else {
          const res = await apiSearch({ query: input, asOf: currentAsOf, mode: 'hybrid' });
          if (res && !res.error) {
            const citedUnits = (res.results || [])
              .filter((r) => (res.sources || []).includes(r.id))
              .slice(0, 4);
            appendAssistantMessage({
              text: res.answer || 'No grounded answer synthesized.',
              sources: citedUnits.length > 0 ? citedUnits : (res.results || []).slice(0, 3),
              actions: null,
              asOf: currentAsOf,
              isDemoReplay: false,
            });
            return;
          }
        }
      } catch (err) {
        console.warn('Live API call failed, switching to explicit demo replay:', err);
        showToast('Live API unavailable; showing Demo Replay fallback.');
      }
    }

    setTimeout(() => {
      const demoResponse = evaluateDemoChat(data, input, currentAsOf);
      appendAssistantMessage(demoResponse);
    }, 250);
  }

  // Register event listeners once (event delegation on chatMessages prevents duplicate bindings)
  if (!chatInitialized) {
    chatInitialized = true;

    chatMessages.addEventListener('click', (event) => {
      const target = event.target.closest('[data-action]');
      if (!target || !chatMessages.contains(target)) return;

      const action = target.getAttribute('data-action');
      if (action === 'toggle-drawer') {
        const drawerId = target.getAttribute('data-drawer-id');
        const drawer = drawerId ? document.getElementById(drawerId) : null;
        const arr = drawerId ? document.getElementById(`arr_${drawerId}`) : null;
        if (drawer) {
          drawer.classList.toggle('open');
          if (arr) arr.textContent = drawer.classList.contains('open') ? '▲' : '▼';
        }
      } else if (action === 'approve-action') {
        const cardId = target.getAttribute('data-card-id');
        const btns = cardId ? document.getElementById(`btns_${cardId}`) : null;
        if (btns) {
          btns.innerHTML = `
            <div style="background:rgba(16,185,129,0.15); border:1px solid rgba(16,185,129,0.3); border-radius:6px; padding:6px 10px; font-size:0.78rem; color:#10b981; font-weight:600;">
              ✓ Action simulation confirmed in public demo (0 live side effects). In production, an Operator with JWT Bearer auth approves via POST /actions/{id}/approve to dispatch the background worker.
            </div>
          `;
        }
      } else if (action === 'abort-action') {
        const cardId = target.getAttribute('data-card-id');
        const btns = cardId ? document.getElementById(`btns_${cardId}`) : null;
        if (btns) {
          btns.innerHTML = `
            <div style="background:rgba(255,255,255,0.06); border-radius:6px; padding:6px 10px; font-size:0.78rem; color:var(--text-muted);">
              ✕ Action cancelled by user.
            </div>
          `;
        }
      } else if (action === 'quick-clarify') {
        const prompt = target.getAttribute('data-prompt');
        if (prompt) handleChatSubmission(prompt);
      }
    });

    chatForm.addEventListener('submit', (e) => {
      e.preventDefault();
      const val = chatInputField.value;
      chatInputField.value = '';
      handleChatSubmission(val);
    });

    if (chatClearBtn) {
      chatClearBtn.addEventListener('click', () => {
        resetThread();
        showToast('Chat thread reset!');
      });
    }

    chatAsOfSelect.addEventListener('change', () => {
      const newAsOf = chatAsOfSelect.value;
      const label = formatHumanDate(newAsOf);
      appendAssistantMessage({
        text: `⏱️ **Point-in-Time Temporal Boundary Updated:**

Current moment shifted to **${label}**.
All subsequent questions will be answered strictly from communications recorded on or before this timestamp.`,
        sources: [],
        asOf: newAsOf,
        isDemoReplay: !isLiveBackend(),
      });
      if (onAsOfChange) onAsOfChange(newAsOf);
    });

    const btnTrySep9 = document.getElementById('btnTrySep9');
    if (btnTrySep9) {
      btnTrySep9.addEventListener('click', () => {
        const asOfVal = '2026-09-09T09:00:00-07:00';
        chatAsOfSelect.value = asOfVal;
        if (onAsOfChange) onAsOfChange(asOfVal);
        handleChatSubmission('When is Route Planner v2 launching?');
      });
    }

    const btnTrySep18 = document.getElementById('btnTrySep18');
    if (btnTrySep18) {
      btnTrySep18.addEventListener('click', () => {
        const asOfVal = '2026-09-18T18:00:00-07:00';
        chatAsOfSelect.value = asOfVal;
        if (onAsOfChange) onAsOfChange(asOfVal);
        handleChatSubmission('When is Route Planner v2 launching?');
      });
    }

    document.querySelectorAll('.chat-suggest-chip').forEach((btn) => {
      btn.addEventListener('click', () => {
        const p = btn.getAttribute('data-prompt');
        if (p) handleChatSubmission(p);
      });
    });
  }

  resetThread();
  return { handleChatSubmission, resetThread };
}
