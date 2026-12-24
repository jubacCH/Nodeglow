/**
 * Feature flags from GET /api/v2/features (pure helpers, no React).
 *
 * The UI only shows what the backend reports. A flag in `features` says a feature is part
 * of this build; no feature needs a key. Whether a feature is switched on
 * (e.g. the AI opt-in) is a separate question answered by that feature's own
 * status.
 */

export type FeatureName =
  | 'ha_scheduler' | 'ai_assistant' | 'ai_postmortem' | 'ai_daily_summary' | 'multi_tenancy' | 'sso';

type Flags = Partial<Record<FeatureName, boolean>> & Record<string, boolean>;

export interface Features {
  features: Flags;
}

/** True only when the flag is known and on. Unknown (still loading, error) is false. */
export function hasFeature(data: Features | undefined, name: FeatureName): boolean {
  return data?.features?.[name] === true;
}

/** True only when the flags are known and this one is off — the case for the unavailable note. */
export function lacksFeature(data: Features | undefined, name: FeatureName): boolean {
  return !!data && data.features?.[name] !== true;
}

export const AI_FEATURES: readonly FeatureName[] = ['ai_assistant', 'ai_postmortem', 'ai_daily_summary'];

/** Whether any user-facing AI feature is installed. */
export function hasAnyAiFeature(data: Features | undefined): boolean {
  return AI_FEATURES.some((f) => hasFeature(data, f));
}

/** The one sentence shown where a feature would be that this server does not report. */
export const UNAVAILABLE_NOTES = {
  ai: 'This server does not offer Glow, AI postmortems or the AI daily summary. Update the backend to the version of this interface.',
  ai_postmortem: 'This server does not offer AI postmortem drafts. Update the backend to the version of this interface.',
} as const;
