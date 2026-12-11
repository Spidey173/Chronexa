/**
 * Shared pure utility helpers and static dataset metadata for Chronexa UI.
 */

export function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

export function formatHumanDate(isoString) {
  try {
    const d = new Date(isoString);
    return d.toLocaleDateString('en-US', {
      month: 'short',
      day: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  } catch {
    return isoString;
  }
}

export function formatTimeShort(date) {
  const d = date || new Date();
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function parseDateToSliderValue(isoString) {
  try {
    const d = new Date(isoString);
    const minT = new Date('2026-09-01T00:00:00-07:00').getTime();
    const maxT = new Date('2026-09-25T00:00:00-07:00').getTime();
    const curT = d.getTime();
    return Math.max(0, Math.min(100, Math.round(((curT - minT) / (maxT - minT)) * 100)));
  } catch {
    return 50;
  }
}

export function sliderValueToDate(val) {
  const minT = new Date('2026-09-01T00:00:00-07:00').getTime();
  const maxT = new Date('2026-09-25T00:00:00-07:00').getTime();
  const curT = minT + (val / 100) * (maxT - minT);
  const d = new Date(curT);
  return d.toISOString().replace('.000Z', '-07:00');
}

export const MILESTONE_ANCHORS = [
  { t: new Date('2026-08-18T09:00:00-07:00').getTime(), count: 1 },
  { t: new Date('2026-08-25T00:00:00-07:00').getTime(), count: 3 },
  { t: new Date('2026-09-01T00:00:00-07:00').getTime(), count: 4 },
  { t: new Date('2026-09-05T00:00:00-07:00').getTime(), count: 12 },
  { t: new Date('2026-09-08T00:00:00-07:00').getTime(), count: 12 },
  { t: new Date('2026-09-09T09:00:00-07:00').getTime(), count: 225 },
  { t: new Date('2026-09-10T12:00:00-07:00').getTime(), count: 487 },
  { t: new Date('2026-09-12T12:00:00-07:00').getTime(), count: 740 },
  { t: new Date('2026-09-14T12:00:00-07:00').getTime(), count: 834 },
  { t: new Date('2026-09-15T12:00:00-07:00').getTime(), count: 975 },
  { t: new Date('2026-09-16T14:00:00-07:00').getTime(), count: 1028 },
  { t: new Date('2026-09-17T12:00:00-07:00').getTime(), count: 1196 },
  { t: new Date('2026-09-18T18:00:00-07:00').getTime(), count: 1314 },
  { t: new Date('2026-09-19T00:00:00-07:00').getTime(), count: 1316 },
];

export function calculateVisibleUnits(isoString) {
  try {
    const targetT = new Date(isoString).getTime();
    if (Number.isNaN(targetT)) return 1316;
    if (targetT <= MILESTONE_ANCHORS[0].t) return 1;
    if (targetT >= MILESTONE_ANCHORS[MILESTONE_ANCHORS.length - 1].t) return 1316;

    for (let i = 0; i < MILESTONE_ANCHORS.length - 1; i++) {
      const a = MILESTONE_ANCHORS[i];
      const b = MILESTONE_ANCHORS[i + 1];
      if (targetT >= a.t && targetT <= b.t) {
        const fraction = (targetT - a.t) / (b.t - a.t);
        return Math.round(a.count + fraction * (b.count - a.count));
      }
    }
    return 1316;
  } catch {
    return 1316;
  }
}

export function formatMarkdown(text) {
  if (!text) return '';
  let escaped = escapeHtml(text);
  escaped = escaped.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
  escaped = escaped.replace(
    /`([^`]+)`/g,
    '<code style="background:rgba(255,255,255,0.08); padding:2px 5px; border-radius:4px; font-family:var(--font-mono); font-size:0.85em;">$1</code>'
  );
  escaped = escaped.replace(
    /^[•\-*]\s+(.*)$/gm,
    '<li style="margin-left: 18px; margin-bottom: 4px;">$1</li>'
  );
  escaped = escaped.replace(/\n\n/g, '<br><br>').replace(/\n/g, '<br>');
  return escaped;
}

export function showToast(msg) {
  const toastBox = document.getElementById('toastBox');
  const toastMessage = document.getElementById('toastMessage');
  if (!toastBox || !toastMessage) return;
  toastMessage.textContent = msg;
  toastBox.classList.add('show');
  setTimeout(() => toastBox.classList.remove('show'), 2500);
}

export const CURATED_PRESET_IDS = [
  'MEM-TR-03',
  'MEM-TR-02',
  'MEM-TR-01',
  'MEM-TR-04',
  'MEM-TR-08',
  'MEM-TR-16',
  'MEM-TR-11',
  'MEM-TR-26',
];

export const STORYLINES = {
  rp: [
    {
      date: 'Sep 8, 2026 · Planning Sync',
      title: 'Initial Target: September 30, 2026',
      desc: 'In MTG-0908-PLAN, Alex and the core engineering team unanimously agreed to target September 30 for the Route Planner v2 rollout.',
      record: 'MTG-0908-PLAN#0069',
    },
    {
      date: 'Sep 10, 2026 · Slack Alert',
      title: 'Geocoding Slip: October 14, 2026',
      desc: 'In #route-planner, Sarah Kim reported a severe geocoding regression where cross-border addresses resolved incorrectly. Target moved by 2 weeks.',
      record: 'SL-RP-0910-1',
    },
    {
      date: 'Sep 16, 2026 · Go/No-Go Review',
      title: 'Dispatcher Training Slip: October 21, 2026',
      desc: 'In MTG-0916-GONOGO, key client Acme Freight requested a dedicated dispatcher training week prior to production cutover. Final launch set to Oct 21.',
      record: 'MTG-0916-GONOGO#0077',
    },
  ],
  acme: [
    {
      date: 'Sep 9, 2026 · Client Discovery Call',
      title: 'Pricing Commitment Made to Sarah Patel',
      desc: 'Alex promised on the call to deliver volume pricing terms to Sarah Patel by Friday, Sep 11.',
      record: 'MTG-0909-ACME',
    },
    {
      date: 'Sep 10, 2026 · Extension Request',
      title: 'Agreed Extension to Tuesday, Sep 15',
      desc: 'Alex emailed Sarah asking to extend the deadline so volume discount tiers (>500 vehicles) could be included. Sarah acknowledged and accepted.',
      record: 'EM-0910-ACME-EXT-R',
    },
    {
      date: 'Sep 15, 2026 · Proposal Delivered',
      title: 'Proposal Sent: $18/vehicle/mo',
      desc: 'Alex dispatched the official proposal: 3-year term, $18/vehicle/mo ($15/mo above 500 vehicles), with onboarding fee waived. Under CFO review until Sep 25.',
      record: 'EM-0915-ACME-PROP',
    },
  ],
  dark: [
    {
      date: 'Sep 11, 2026 · Design Sync',
      title: 'Second-Hand Hearsay Claim',
      desc: 'Dana claimed in MTG-0911-DESIGN that John told her he was fine dropping dark mode from v2.0.',
      record: 'MTG-0911-DESIGN#0084',
    },
    {
      date: 'Sep 14, 2026 · Slack Clarification',
      title: 'Direct Rebuttal from John',
      desc: 'John posted directly in #route-planner stating that two pilot enterprise customers specifically asked for dark mode, so he does NOT want to cut it.',
      record: 'SL-RP-0914-1',
    },
    {
      date: 'Sep 16, 2026 · Final Decision',
      title: 'Resolution: v2.1 Fast-Follow',
      desc: 'In the Go/No-Go sync, the team compromised: ship v2.0 without dark mode, but fast-follow with dark mode in v2.1 within 2 weeks.',
      record: 'MTG-0916-GONOGO#0103',
    },
  ],
  harbor: [
    {
      date: 'Sep 11, 2026 · Sales Update',
      title: 'Marcus: Q4 Close Optimism ($120k ARR)',
      desc: 'Marcus posted in #sales that Harbor Logistics is expected to sign in Q4 for $120k ARR, calling discussions standard.',
      record: 'SL-SALES-0911-1',
    },
    {
      date: 'Sep 14, 2026 · Leadership DM',
      title: 'John: Exclude from Board Forecast',
      desc: 'John sent a private DM to Alex warning that Harbor demanded an uncapped liability clause; instructed Alex to keep Harbor completely out of the board deck.',
      record: 'SL-DM-JA-0914-1',
    },
  ],
};
