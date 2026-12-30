import { describe, expect, it } from 'vitest';
import { DEFAULT_RULE_FORM, channelWarning, conditionLabel, fieldOptionLabel, ruleFormData, ruleToForm, sourceText, validateRule, wildcardHint } from './rules';
import type { AlertRule } from '@/types';

const valid = { ...DEFAULT_RULE_FORM, name: 'High CPU', source_type: 'proxmox', field_path: 'cpu_pct', threshold: '90' };

describe('validateRule', () => {
  it('accepts a complete rule', () => {
    expect(validateRule(valid)).toEqual({});
  });

  it('requires name, source and field', () => {
    const e = validateRule(DEFAULT_RULE_FORM);
    expect(Object.keys(e).sort()).toEqual(['field_path', 'name', 'source_type', 'threshold']);
  });

  it('checks the threshold against the operator', () => {
    expect(validateRule({ ...valid, threshold: 'abc' }).threshold).toMatch(/numbers/);
    expect(validateRule({ ...valid, operator: 'contains', threshold: 'abc' }).threshold).toBeUndefined();
    expect(validateRule({ ...valid, operator: 'regex', threshold: '([' }).threshold).toMatch(/regular/);
    expect(validateRule({ ...valid, operator: 'is_true', threshold: '' }).threshold).toBeUndefined();
  });

  it('bounds cooldown and consecutive matches', () => {
    expect(validateRule({ ...valid, cooldown_minutes: '0' }).cooldown_minutes).toBeDefined();
    expect(validateRule({ ...valid, required_consecutive: '11' }).required_consecutive).toBeDefined();
    expect(validateRule({ ...valid, required_consecutive: '1.5' }).required_consecutive).toBeDefined();
  });
});

describe('rule form round trip', () => {
  const rule: AlertRule = {
    id: 1, name: 'Disk', enabled: true, source_type: 'agent', source_id: 4, field_path: 'disk_pct',
    operator: 'gte', threshold: '85', severity: 'critical', notify_channels: 'email, ntfy',
    message_template: null, cooldown_minutes: 10, required_consecutive: 3, last_triggered_at: null, created_at: '',
  };

  it('splits channels and serialises the form', () => {
    const f = ruleToForm(rule);
    expect(f.notify_channels).toEqual(['email', 'ntfy']);
    const body = ruleFormData(f);
    expect(body.get('notify_channels')).toBe('email,ntfy');
    expect(body.get('source_id')).toBe('4');
    expect(body.get('message_template')).toBeNull();
  });

  it('drops the threshold for boolean operators', () => {
    expect(ruleFormData({ ...ruleToForm(rule), operator: 'is_true' }).get('threshold')).toBe('');
    expect(conditionLabel({ field_path: 'up', operator: 'is_false', threshold: '1' })).toBe('up is false');
    expect(conditionLabel(rule)).toBe('disk_pct ≥ 85');
  });
});

describe('wildcard fields', () => {
  it('labels * paths as any item', () => {
    expect(fieldOptionLabel('preview.*.value', 'number')).toBe('preview.*.value (number, each list item)');
    expect(fieldOptionLabel('cpu_pct', 'number')).toBe('cpu_pct (number)');
  });

  it('explains * per operator', () => {
    expect(wildcardHint('cpu_pct', 'gt')).toBeNull();
    expect(wildcardHint('raids.0.healthy', 'is_false')).toBeNull();
    expect(wildcardHint('disks.*.temp', 'gt')).toBe('* checks every list item: triggers when any item meets the condition.');
    expect(wildcardHint('vms.*.status', 'ne')).toBe('* checks every list item: triggers only when no item equals the threshold.');
    expect(wildcardHint('vms.*.name', 'not_contains')).toMatch(/no item contains/);
    expect(wildcardHint('vms.*.name', 'not_regex')).toMatch(/no item matches the pattern/);
  });
});

describe('sourceText', () => {
  const base = { source_type: 'ping', source_label: 'Ping' };
  it('names the instance, all, or a removed one', () => {
    expect(sourceText({ ...base, source_id: 4, source_name: 'printer-2og' })).toBe('Ping · printer-2og');
    expect(sourceText({ source_type: 'syslog', source_label: 'Syslog', source_id: null, source_name: null })).toBe('Syslog · all');
    expect(sourceText({ ...base, source_id: 99, source_name: null })).toBe('Ping · removed (#99)');
    expect(sourceText({ source_type: 'prometheus', source_id: null })).toBe('prometheus · all');
  });
});

describe('channelWarning', () => {
  const info = (on: boolean, ...ready: string[]) => ({
    notifications_enabled: on,
    channels: ['webhook', 'pagerduty', 'email'].map((key) => ({ key, set_up: ready.includes(key) })),
  });
  it('warns when the selected channels alert nobody', () => {
    expect(channelWarning(['pagerduty'], info(true, 'webhook'))).toMatch(/None of the selected/);
    expect(channelWarning(['pagerduty', 'webhook'], info(true, 'webhook'))).toBeNull();
    expect(channelWarning([], info(true, 'webhook'))).toBeNull();
    expect(channelWarning([], info(true))).toMatch(/No channel is set up/);
  });
  it('warns when notifications are switched off', () => {
    expect(channelWarning([], info(false, 'webhook'))).toMatch(/switched off/);
  });
  it('says nothing before the channels are known', () => {
    expect(channelWarning(['pagerduty'], undefined)).toBeNull();
  });
});
