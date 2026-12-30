'use client';

import { Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { useIsEditor } from '@/stores/auth';

/** Delete action of the host page; only editors and admins may delete (the API refuses others). */
export function HostDeleteButton({ onClick, loading }: { onClick: () => void; loading?: boolean }) {
  const canEdit = useIsEditor();
  if (!canEdit) return null;
  return (
    <Button variant="danger" onClick={onClick} loading={loading}>
      <Trash2 size={14} aria-hidden="true" /> Delete
    </Button>
  );
}
