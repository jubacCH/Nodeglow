// @vitest-environment jsdom
import { act, useRef, useState, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { Modal } from './Modal';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
const originalRects = HTMLElement.prototype.getClientRects;

beforeEach(() => {
  // jsdom has no layout, so every element would count as hidden.
  HTMLElement.prototype.getClientRects = function () {
    return [{}] as unknown as DOMRectList;
  };
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  document.body.innerHTML = '';
  HTMLElement.prototype.getClientRects = originalRects;
});

function Harness({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>Open</button>
      <Modal open={open} onClose={() => setOpen(false)} title="Add host">{children}</Modal>
    </>
  );
}

async function openDialog(children: ReactNode) {
  act(() => root.render(<Harness>{children}</Harness>));
  const trigger = container.querySelector('button')!;
  trigger.focus();
  act(() => trigger.click());
  // Focus moves one animation frame after opening.
  await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
}

const active = () => document.activeElement as HTMLElement | null;

describe('Modal initial focus', () => {
  it('focuses the first form field, not the close button', async () => {
    await openDialog(
      <form>
        <label>Name <input name="name" /></label>
        <label>Hostname <input name="hostname" /></label>
      </form>,
    );
    expect(active()?.getAttribute('name')).toBe('name');
    expect(active()?.getAttribute('aria-label')).not.toBe('Close dialog');
  });

  it('skips checkboxes and read-only fields', async () => {
    await openDialog(
      <form>
        <label>Enabled <input type="checkbox" name="enabled" /></label>
        <input name="token" readOnly defaultValue="abc" />
        <select name="type"><option>http</option></select>
      </form>,
    );
    expect(active()?.getAttribute('name')).toBe('type');
  });

  it('falls back to the first focusable element without form fields', async () => {
    await openDialog(<p>Delete this host?</p>);
    expect(active()?.getAttribute('aria-label')).toBe('Close dialog');
  });

  it('keeps an explicit initialFocus', async () => {
    function WithRef() {
      const ref = useRef<HTMLButtonElement>(null);
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>Open</button>
          <Modal open={open} onClose={() => setOpen(false)} title="Confirm" initialFocus={ref}>
            <input name="note" />
            <button ref={ref} type="button" name="ok">OK</button>
          </Modal>
        </>
      );
    }
    act(() => root.render(<WithRef />));
    act(() => container.querySelector('button')!.click());
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });
    expect(active()?.getAttribute('name')).toBe('ok');
  });
});
