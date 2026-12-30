/** The Delete action of the host page is shown to editors and admins only (#257). */
import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';

// A server render reads a store's initial state, so the role is mocked.
const auth = vi.hoisted(() => ({ role: 'admin' }));
vi.mock('@/stores/auth', () => ({ useIsEditor: () => auth.role === 'admin' || auth.role === 'editor' }));
import { HostDeleteButton } from './HostDeleteButton';

function render(role: string): string {
  auth.role = role;
  return renderToStaticMarkup(<HostDeleteButton onClick={() => {}} />);
}

describe('host page delete button', () => {
  it('is shown to admins and editors', () => {
    expect(render('admin')).toContain('Delete');
    expect(render('editor')).toContain('Delete');
  });

  it('is hidden from read-only users', () => {
    expect(render('readonly')).toBe('');
  });
});
