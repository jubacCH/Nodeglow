import { describe, expect, it } from 'vitest';
import {
  UNAVAILABLE_NOTES, hasAnyAiFeature, hasFeature, lacksFeature,
  type Features,
} from './features';

const none: Features = {
  features: { ha_scheduler: false, ai_assistant: false, ai_postmortem: false, ai_daily_summary: false },
};
const all: Features = {
  features: { ha_scheduler: true, ai_assistant: true, ai_postmortem: true, ai_daily_summary: true },
};

describe('feature flags', () => {
  it('reports an installed feature only when the flag is on', () => {
    expect(hasFeature(all, 'ai_assistant')).toBe(true);
    expect(hasFeature(none, 'ai_assistant')).toBe(false);
  });

  it('treats unknown flags (loading, error) as neither present nor absent', () => {
    expect(hasFeature(undefined, 'ai_postmortem')).toBe(false);
    expect(lacksFeature(undefined, 'ai_postmortem')).toBe(false);
  });

  it('lacksFeature is true for a known-off or missing flag', () => {
    expect(lacksFeature(none, 'ai_postmortem')).toBe(true);
    expect(lacksFeature({ features: {} }, 'ai_postmortem')).toBe(true);
    expect(lacksFeature(all, 'ai_postmortem')).toBe(false);
  });

  it('the unavailable notes mention no edition, license or paid version', () => {
    for (const note of Object.values(UNAVAILABLE_NOTES)) {
      expect(note).not.toMatch(/licen|enterprise|edition|upgrade to/i);
    }
  });

  it('hasAnyAiFeature looks at the AI flags only', () => {
    expect(hasAnyAiFeature(none)).toBe(false);
    expect(hasAnyAiFeature({ features: { ha_scheduler: true } })).toBe(false);
    expect(hasAnyAiFeature({ features: { ai_daily_summary: true } })).toBe(true);
  });
});
