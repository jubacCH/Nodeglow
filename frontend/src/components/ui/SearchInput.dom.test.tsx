// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { act, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Field } from './Field';
import { SearchInput } from './SearchInput';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  document.body.innerHTML = '';
});

function Harness({ initial = '', onOuterKey }: { initial?: string; onOuterKey?: () => void }) {
  const [value, setValue] = useState(initial);
  return (
    <div onKeyDown={onOuterKey}>
      <Field label="Search">
        <SearchInput value={value} onValueChange={setValue} placeholder="Find…" />
      </Field>
    </div>
  );
}

const input = () => container.querySelector('input') as HTMLInputElement;
const clearButtons = () => container.querySelectorAll('button[aria-label="Clear search"]');

function typeInto(el: HTMLInputElement, text: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  act(() => {
    setter.call(el, text);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

describe('SearchInput', () => {
  it('shows exactly one clear button once there is text, and clearing refocuses the field', () => {
    act(() => root.render(<Harness />));
    expect(input().type).toBe('search');
    expect(clearButtons()).toHaveLength(0);

    typeInto(input(), 'web');
    expect(input().value).toBe('web');
    expect(clearButtons()).toHaveLength(1);

    act(() => (clearButtons()[0] as HTMLButtonElement).click());
    expect(input().value).toBe('');
    expect(clearButtons()).toHaveLength(0);
    expect(document.activeElement).toBe(input());
  });

  it('is labelled by the surrounding Field', () => {
    act(() => root.render(<Harness />));
    const label = container.querySelector('label') as HTMLLabelElement;
    expect(label.htmlFor).toBe(input().id);
  });

  it('clears on Escape without letting the key reach a dialog, and passes Escape on when empty', () => {
    const outer = vi.fn();
    act(() => root.render(<Harness initial="db" onOuterKey={outer} />));
    act(() => { input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(input().value).toBe('');
    expect(outer).not.toHaveBeenCalled();

    act(() => { input().dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(outer).toHaveBeenCalledTimes(1);
  });

  it('hides the native cancel button so it never doubles the own one', () => {
    const css = readFileSync(`${import.meta.dirname}/../../app/globals.css`, 'utf8');
    expect(css).toMatch(/input\.ng-input\[type="search"\]::-webkit-search-cancel-button[^{]*\{[^}]*appearance:\s*none/);
  });
});

describe('search fields', () => {
  it('all go through SearchInput', async () => {
    const { execFileSync } = await import('node:child_process');
    const src = `${import.meta.dirname}/../..`;
    let hits = '';
    try {
      hits = execFileSync('grep', ['-rln', '--include=*.tsx', '--exclude=*.test.tsx', 'type="search"', src], { encoding: 'utf8' });
    } catch { /* grep exits 1 without matches */ }
    const offenders = hits.split('\n').filter((f) => f && !f.endsWith('/ui/SearchInput.tsx'));
    expect(offenders).toEqual([]);
  });
});
