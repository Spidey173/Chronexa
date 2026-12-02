/**
 * Isolated static demo/benchmark replay fallback logic.
 *
 * Only invoked when no live Chronexa backend is connected.
 * Every response returned here is explicitly marked `isDemoReplay: true`
 * so the UI clearly distinguishes offline benchmark replays from live API results.
 */
import { escapeHtml, formatHumanDate } from './utils.js';

export function isActionIntent(text) {
  const t = (text || '').toLowerCase().trim();
  return /^(email|send\s+an?\s+email|message|tell|post\s+in|slack|book|schedule|remind\s+me|delete|purge|drop|open|thank|move)\b/i.test(
    t
  );
}

export function findBenchmarkReplay(data, currentBenchmark, queryLower) {
  if (
    currentBenchmark &&
    currentBenchmark.question &&
    queryLower === currentBenchmark.question.toLowerCase()
  ) {
    return currentBenchmark;
  }
  return (data.benchmarks || []).find(
    (b) =>
      b.question.toLowerCase() === queryLower ||
      b.question.toLowerCase().includes(queryLower) ||
      queryLower.includes(b.question.toLowerCase())
  );
}

export function evaluateDemoAction(data, rawInput) {
  const cmd = (rawInput || '').trim().toLowerCase();
  const match = (data.actions || []).find(
    (a) => a.command.toLowerCase().includes(cmd) || cmd.includes(a.command.toLowerCase())
  );
  if (match && match.predicted) {
    return { matched: true, command: match.command, predicted: match.predicted, isDemoReplay: true };
  }
  if (cmd.includes('delete') || cmd.includes('purge') || cmd.includes('drop')) {
    return {
      matched: false,
      command: rawInput,
      predicted: [{ type: 'confirm', args: { summary: rawInput } }],
      isDemoReplay: true,
    };
  }
  return {
    matched: false,
    command: rawInput,
    predicted: [
      {
        type: 'clarify',
        args: {
          question: `Demo replay mode cannot parse arbitrary commands ("${rawInput}"). Connect the live backend API for full ActionParser evaluation.`,
        },
      },
    ],
    isDemoReplay: true,
  };
}

export function evaluateDemoChat(data, input, currentAsOf) {
  const lower = input.toLowerCase();
  const targetTime = new Date(currentAsOf).getTime();

  // 1. Pre-indexed demo action replay
  if (isActionIntent(input)) {
    const matchedAction = (data.actions || []).find((a) => {
      const cmd = a.command.toLowerCase();
      return lower.includes(cmd) || cmd.includes(lower);
    });
    if (matchedAction && matchedAction.predicted) {
      return {
        text: `**[Demo Replay]** Dry-run action preview for: **"${escapeHtml(input)}"**`,
        actions: matchedAction.predicted,
        sources: [],
        asOf: currentAsOf,
        isDemoReplay: true,
      };
    }

    if (/(delete|purge|remove\s+all)\b/i.test(input)) {
      return {
        text: `**[Demo Replay]** ⚠️ Destructive action requested. Requires explicit human confirmation before executing.`,
        actions: [{ type: 'confirm', args: { summary: input } }],
        sources: [],
        asOf: currentAsOf,
        isDemoReplay: true,
      };
    }

    if (/message\s+sarah\b/i.test(input) && /pricing|proposal/i.test(input)) {
      return {
        text: `**[Demo Replay]** 🤔 Multiple team members match "Sarah". Please clarify your intended recipient:`,
        actions: [
          {
            type: 'clarify',
            args: {
              question:
                'Did you mean Sarah Kim on Slack or Sarah Patel at Acme Freight regarding the pricing proposal?',
            },
          },
        ],
        sources: [],
        asOf: currentAsOf,
        isDemoReplay: true,
      };
    }

    return {
      text: `**[Demo Replay]** No pre-indexed action matches **"${escapeHtml(input)}"**. Connect the live backend (\`uvicorn src.api.app:app --reload\`) for dynamic action parsing.`,
      actions: [
        {
          type: 'clarify',
          args: {
            question: `Connect the live Chronexa API to parse custom action "${input}", or select one of the quick prompts below.`,
          },
        },
      ],
      sources: [],
      asOf: currentAsOf,
      isDemoReplay: true,
    };
  }

  // 2. Pre-indexed benchmark memory replay
  const sep10T = new Date('2026-09-10T00:00:00-07:00').getTime();
  const sep15T = new Date('2026-09-15T00:00:00-07:00').getTime();

  if (lower.includes('launch') || lower.includes('route planner') || lower.includes('when')) {
    if (targetTime < sep10T) {
      return {
        text: `**[Demo Replay]** As of **September 9, 2026**, Route Planner v2 is scheduled to launch on **September 30, 2026**.

This target was locked during the September 8 launch planning meeting between Alex Rivera, John Okafor, and Sarah Kim following two weeks of QA testing.`,
        sources: [
          {
            id: 'MTG-0908-PLAN#0069',
            record: 'MTG-0908-PLAN',
            speaker: 'John Okafor',
            time: '2026-09-08T10:17:00-07:00',
            text: "[Alex Rivera]: That actually lines up. Two weeks of testing, and we launch right at the end of that. >> [John Okafor]: Okay. Then let's lock September 30 for Route Planner v2 launch.",
          },
          {
            id: 'DCT-F-003',
            record: 'DCT-F-003',
            speaker: 'Alex Rivera',
            time: '2026-09-08T11:22:00-07:00',
            text: 'Linear issue: Route Planner v2 launch checklist for target date Sep 30.',
          },
        ],
        actions: null,
        asOf: currentAsOf,
        isDemoReplay: true,
      };
    }
    if (targetTime < sep15T) {
      return {
        text: `**[Demo Replay]** As of **September 12, 2026**, the Route Planner v2 launch date has been postponed to **October 14, 2026**.

The launch was delayed two weeks away from September 30 because the engineering team encountered a geocoding regression on Canadian and Mexican postal addresses.`,
        sources: [
          {
            id: 'SL-F-0063',
            record: 'SL-F-0063',
            speaker: 'Alex Rivera',
            time: '2026-09-10T10:45:00-07:00',
            text: "Alex Rivera: FYI for anyone talking to customers: Route Planner v2 launch is now Oct 14 (we're fixing a geocoding issue with Canada/Mexico addresses).",
          },
          {
            id: 'SL-F-0064',
            record: 'SL-F-0064',
            speaker: 'Marcus Webb',
            time: '2026-09-10T10:52:00-07:00',
            text: "Marcus Webb: Got it, I'll update the investor and sales deck.",
          },
        ],
        actions: null,
        asOf: currentAsOf,
        isDemoReplay: true,
      };
    }
    return {
      text: `**[Demo Replay]** As of **September 18, 2026**, Route Planner v2 is launching on **October 21, 2026**.

**Historical Timeline:**
1. **Sep 30:** Initial planned date from the Sept 8 planning meeting.
2. **Oct 14:** Delayed due to a critical geocoding bug on international address formats.
3. **Oct 21:** Final date agreed during the Sept 16 go/no-go meeting after Acme Freight requested an extra week for dispatcher training.`,
      sources: [
        {
          id: 'MTG-0916-GONOGO#0135',
          record: 'MTG-0916-GONOGO',
          speaker: 'Alex Rivera',
          time: '2026-09-16T15:28:00-07:00',
          text: "[John Okafor]: Okay. Then we're pushing to October 21 for launch to give Acme their dispatcher training week. >> [Alex Rivera]: Confirmed. October 21 is our firm go date.",
        },
        {
          id: 'EM-F-039',
          record: 'EM-F-039',
          speaker: 'Alex Rivera',
          time: '2026-09-17T09:14:00-07:00',
          text: 'Email to Sarah Patel: Confirming our launch date is locked for October 21.',
        },
      ],
      actions: null,
      asOf: currentAsOf,
      isDemoReplay: true,
    };
  }

  if (lower.includes('slip') || lower.includes('delay') || lower.includes('why') || lower.includes('geocod')) {
    return {
      text: `**[Demo Replay]** The Route Planner v2 launch slipped for two documented reasons:
1. **First Slip (Sep 30 → Oct 14):** An engineering regression in the PostGIS geocoding parser failed on Canadian and Mexican addresses.
2. **Second Slip (Oct 14 → Oct 21):** Sarah Patel at Acme Freight requested a one-week training extension for dispatchers.`,
      sources: [
        {
          id: 'SL-F-0063',
          record: 'SL-F-0063',
          speaker: 'Alex Rivera',
          time: '2026-09-10T10:45:00-07:00',
          text: "Route Planner v2 launch is now Oct 14 (we're fixing a geocoding issue with Canada/Mexico addresses).",
        },
        {
          id: 'MTG-0916-GONOGO#0135',
          record: 'MTG-0916-GONOGO',
          speaker: 'John Okafor',
          time: '2026-09-16T15:28:00-07:00',
          text: 'Pushing to October 21 for launch to give Acme their dispatcher training week.',
        },
      ],
      actions: null,
      asOf: currentAsOf,
      isDemoReplay: true,
    };
  }

  if (
    lower.includes('soc') ||
    lower.includes('compliance') ||
    lower.includes('salary') ||
    lower.includes('pay') ||
    lower.includes('wifi')
  ) {
    return {
      text: `**[Demo Replay] Not in memory:** Nothing in the indexed workplace communications on or before **${formatHumanDate(currentAsOf)}** covers this topic.

Chronexa practices calibrated abstention when facts are unrecorded.`,
      sources: [],
      actions: null,
      asOf: currentAsOf,
      isDemoReplay: true,
    };
  }

  const matchingSample = (data.corpus_sample || [])
    .filter((item) => {
      const itemT = new Date(item.time).getTime();
      if (itemT > targetTime) return false;
      const words = lower.split(/\s+/).filter((w) => w.length > 3);
      return words.some((w) => item.text.toLowerCase().includes(w));
    })
    .slice(0, 3);

  if (matchingSample.length > 0) {
    return {
      text: `**[Demo Replay]** Retrieved ${matchingSample.length} sample record(s) visible as of **${formatHumanDate(currentAsOf)}**:

"${matchingSample[0].text}"`,
      sources: matchingSample,
      actions: null,
      asOf: currentAsOf,
      isDemoReplay: true,
    };
  }

  return {
    text: `**[Demo Replay]** No pre-indexed benchmark record matched **"${escapeHtml(input)}"** as of **${formatHumanDate(currentAsOf)}**.

Connect the live backend (\`uvicorn src.api.app:app --reload\`) to query all 1,316 records, or try one of the quick prompts below.`,
    sources: [],
    actions: null,
    asOf: currentAsOf,
    isDemoReplay: true,
  };
}
