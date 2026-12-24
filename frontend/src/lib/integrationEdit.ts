/** Helpers for the edit form of an integration instance. */

export type FormValues = Record<string, string | boolean>;

export function normaliseEndpoint(v: unknown): string {
  return String(v ?? '').trim().replace(/\/+$/, '').toLowerCase();
}

/**
 * Whether any endpoint field differs from its stored value. Without stored
 * values (loading failed) the fields start empty and any value counts.
 */
export function endpointChanged(endpointKeys: string[], initial: FormValues | null, current: FormValues): boolean {
  return endpointKeys.some((k) => normaliseEndpoint(current[k]) !== normaliseEndpoint(initial?.[k]));
}

/**
 * Only the values the operator changed, so untouched settings keep their
 * stored value. Without stored values everything entered is sent.
 */
export function editChanges(initial: FormValues | null, current: FormValues): FormValues {
  if (!initial) return current;
  const changes: FormValues = {};
  for (const [k, v] of Object.entries(current)) {
    if (initial[k] !== v) changes[k] = v;
  }
  return changes;
}
