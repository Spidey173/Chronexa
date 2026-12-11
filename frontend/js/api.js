/**
 * API client, origin allowlist security, authentication headers, and health polling.
 */
import { escapeHtml, showToast } from './utils.js';

export const ALLOWED_API_HOSTS = new Set([
  'localhost',
  '127.0.0.1',
  'chronexa-api.vercel.app',
]);

export function isAllowedApiOrigin(urlStr) {
  if (!urlStr) return false;
  try {
    const parsed = new URL(urlStr, window.location.href);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    if (ALLOWED_API_HOSTS.has(parsed.hostname)) return true;
    if (window.location.hostname && parsed.hostname === window.location.hostname) return true;
    return false;
  } catch {
    return false;
  }
}

export function sanitizeApiUrl(rawUrl) {
  if (!rawUrl) return null;
  try {
    const parsed = new URL(rawUrl, window.location.href);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      console.warn('Rejected non-http/https API URL:', rawUrl);
      return null;
    }
    if (isAllowedApiOrigin(parsed.origin)) {
      return parsed.origin;
    }
    const confirmed = window.confirm(
      `Security Notice:\n\nYou are connecting to an external API origin:\n${parsed.origin}\n\nDo not send confidential tokens or credentials to unverified servers. Allow connection?`
    );
    return confirmed ? parsed.origin : null;
  } catch {
    console.warn('Invalid API URL provided:', rawUrl);
    return null;
  }
}

export function getAuthHeaders(urlStr) {
  const headers = { 'Content-Type': 'application/json' };
  if (isAllowedApiOrigin(urlStr)) {
    const token = localStorage.getItem('CHRONEXA_AUTH_TOKEN');
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
  }
  return headers;
}

// Expose security helpers globally for diagnostic verification
window.isAllowedApiOrigin = isAllowedApiOrigin;
window.sanitizeApiUrl = sanitizeApiUrl;
window.getAuthHeaders = getAuthHeaders;

function resolveInitialApiUrl() {
  const urlParams = new URLSearchParams(window.location.search);
  let initialApi = null;
  const queryApi = urlParams.get('api');
  if (queryApi) initialApi = sanitizeApiUrl(queryApi);
  if (!initialApi && window.CHRONEXA_API_URL) initialApi = sanitizeApiUrl(window.CHRONEXA_API_URL);
  if (!initialApi) {
    const stored = localStorage.getItem('CHRONEXA_API_URL');
    if (stored) initialApi = sanitizeApiUrl(stored);
  }
  if (!initialApi) {
    if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
      initialApi = window.location.origin;
    } else {
      initialApi = 'https://chronexa-api.vercel.app';
    }
  }
  return initialApi || 'https://chronexa-api.vercel.app';
}

window.CHRONEXA_LIVE = false;
window.CHRONEXA_API_URL = resolveInitialApiUrl();

let isInitialCheck = true;
let isChecking = false;

export function getApiBaseUrl() {
  return window.CHRONEXA_API_URL || 'https://chronexa-api.vercel.app';
}

export function isLiveBackend() {
  return Boolean(window.CHRONEXA_LIVE);
}

export function promptConfigureApi() {
  const current = getApiBaseUrl();
  const entered = window.prompt(
    'Enter Chronexa Backend API Base URL (e.g. https://chronexa-api.vercel.app or http://localhost:8000):',
    current
  );
  if (entered !== null) {
    const clean = entered.trim().replace(/\/+$/, '');
    if (clean) {
      const validated = sanitizeApiUrl(clean);
      if (validated) {
        localStorage.setItem('CHRONEXA_API_URL', validated);
        window.CHRONEXA_API_URL = validated;
        showToast(`Target API set to: ${validated}. Checking connection...`);
        isInitialCheck = true;
        checkLiveBackend();
      } else {
        showToast('API URL was not accepted or confirmed.');
      }
    }
  }
}

export function updateWakingBanner() {
  const topBanner = document.querySelector('.top-banner');
  if (!topBanner) return;
  const targetUrl = getApiBaseUrl();
  topBanner.style.background =
    'linear-gradient(90deg, rgba(234, 179, 8, 0.15), rgba(202, 138, 4, 0.08))';
  topBanner.style.borderColor = 'rgba(234, 179, 8, 0.35)';
  topBanner.innerHTML = `
    <div class="live-badge">
      <span class="pulse-dot" style="background: #eab308; box-shadow: 0 0 8px #eab308;"></span>
      <span style="color: #eab308;">⚡ WAKING UP CONTAINER BACKEND... (~10-15s)</span>
    </div>
    <div style="font-family: var(--font-mono); font-size: 0.75rem; color: #fef08a; display: flex; align-items: center; gap: 8px;">
      <span>Target: <code>${escapeHtml(targetUrl)}</code> · Initializing serverless instance...</span>
    </div>
  `;
}

export function updateLiveBanner(isLive, healthData) {
  window.CHRONEXA_LIVE = isLive;
  const topBanner = document.querySelector('.top-banner');
  if (!topBanner) return;
  const targetUrl = getApiBaseUrl();
  if (isLive) {
    const vecCount =
      healthData && healthData.vector_store_count !== undefined
        ? healthData.vector_store_count
        : 2679;
    const dbStatus = healthData && healthData.database ? healthData.database : 'connected';
    topBanner.style.background =
      'linear-gradient(90deg, rgba(16, 185, 129, 0.15), rgba(5, 150, 105, 0.08))';
    topBanner.style.borderColor = 'rgba(16, 185, 129, 0.35)';
    topBanner.innerHTML = `
      <div class="live-badge">
        <span class="pulse-dot" style="background: #10b981; box-shadow: 0 0 8px #10b981;"></span>
        <span style="color: #10b981;">🟢 LIVE BACKEND CONNECTED · FULL CORPUS SEARCH ACTIVE</span>
      </div>
      <div style="font-family: var(--font-mono); font-size: 0.75rem; color: #a7f3d0; display: flex; align-items: center; gap: 8px;">
        <span>Connected: <code>${escapeHtml(targetUrl)}</code> (${vecCount.toLocaleString()} vectors · DB: ${escapeHtml(dbStatus)})</span>
        <button id="btnConfigApi" style="background: rgba(16,185,129,0.15); border: 1px solid rgba(16,185,129,0.4); color: #a7f3d0; border-radius: 4px; padding: 2px 8px; font-size: 0.7rem; cursor: pointer;">Change API</button>
      </div>
    `;
  } else {
    topBanner.style.background = 'rgba(15, 23, 42, 0.95)';
    topBanner.style.borderColor = 'rgba(255, 255, 255, 0.1)';
    topBanner.innerHTML = `
      <div class="live-badge">
        <span class="pulse-dot" style="background: #94a3b8; box-shadow: none;"></span>
        <span style="color: #cbd5e1;">BENCHMARK REPLAY MODE: PRE-INDEXED RESULTS, NO LIVE BACKEND</span>
      </div>
      <div style="font-family: var(--font-mono); font-size: 0.75rem; color: #94a3b8; display: flex; align-items: center; gap: 8px;">
        <span>Evaluation Replay · Target: <code>${escapeHtml(targetUrl)}</code></span>
        <button id="btnConfigApi" style="background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.2); color: #cbd5e1; border-radius: 4px; padding: 2px 8px; font-size: 0.7rem; cursor: pointer;">Connect Live API</button>
      </div>
    `;
  }
  const btn = document.getElementById('btnConfigApi');
  if (btn) btn.addEventListener('click', promptConfigureApi);
}

export async function checkLiveBackend(isRetry = false) {
  if (isChecking && !isRetry) return;
  isChecking = true;

  const baseUrl = getApiBaseUrl();
  const isRemote =
    baseUrl && (baseUrl.includes('vercel.app') || baseUrl.startsWith('https://'));

  if (isInitialCheck && isRemote && !window.CHRONEXA_LIVE) {
    updateWakingBanner();
  }

  const timeoutMs = isRemote && (isInitialCheck || !window.CHRONEXA_LIVE) ? 20000 : 3500;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const resp = await fetch(`${baseUrl}/api/health`, {
      method: 'GET',
      headers: getAuthHeaders(baseUrl),
      signal: controller.signal,
    });
    clearTimeout(timer);
    if (resp.ok) {
      const data = await resp.json();
      if (data && data.status === 'ok') {
        isInitialCheck = false;
        isChecking = false;
        updateLiveBanner(true, data);
        return;
      }
    }
    throw new Error(`Health check returned HTTP ${resp.status}`);
  } catch (err) {
    clearTimeout(timer);
    if (isInitialCheck && isRemote && !isRetry) {
      setTimeout(() => checkLiveBackend(true), 1500);
      return;
    }
    isInitialCheck = false;
    isChecking = false;
    updateLiveBanner(false);
  }
}

export function startHealthPolling(intervalMs = 8000) {
  checkLiveBackend();
  return setInterval(() => checkLiveBackend(false), intervalMs);
}

export async function apiSearch({ query, asOf, mode = 'hybrid', rerank = false }) {
  const baseUrl = getApiBaseUrl();
  const resp = await fetch(`${baseUrl}/api/search`, {
    method: 'POST',
    headers: getAuthHeaders(baseUrl),
    body: JSON.stringify({ query, as_of: asOf, mode, rerank }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    const err = new Error(data.error || data.detail || `HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

export async function apiProposeAction({ command, asOf }) {
  const baseUrl = getApiBaseUrl();
  const resp = await fetch(`${baseUrl}/api/action`, {
    method: 'POST',
    headers: getAuthHeaders(baseUrl),
    body: JSON.stringify({ command, as_of: asOf }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    const err = new Error(data.error || data.detail || `HTTP ${resp.status}`);
    err.status = resp.status;
    throw err;
  }
  return data;
}
