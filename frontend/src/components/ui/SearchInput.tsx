'use client';

import { forwardRef, useEffect, useImperativeHandle, useRef, type InputHTMLAttributes } from 'react';
import { Search, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import { IconButton } from './Button';

export interface SearchInputProps extends Omit<InputHTMLAttributes<HTMLInputElement>, 'type' | 'value' | 'onChange'> {
  value: string;
  onValueChange: (value: string) => void;
  /** Show the magnifier icon at the left edge. */
  icon?: boolean;
  /** Classes for the input itself; `className` goes to the wrapper (layout). */
  inputClassName?: string;
}

/**
 * Search field with one clear button that looks the same in every browser.
 * The native WebKit/Blink cancel button is hidden in globals.css, so this is
 * the only one (#242). Escape clears a non-empty field before anything else
 * reacts to it: dialogs listen natively on their own element, which runs
 * before React's delegated handlers, so this listener is native as well and
 * sits on the input itself.
 *
 * Props like `id` and `aria-describedby` go to the <input>, so it works as
 * the child of <Field>.
 */
export const SearchInput = forwardRef<HTMLInputElement, SearchInputProps>(
  ({ value, onValueChange, icon = false, className, inputClassName, ...props }, ref) => {
    const inputRef = useRef<HTMLInputElement>(null);
    useImperativeHandle(ref, () => inputRef.current as HTMLInputElement);
    const onValueChangeRef = useRef(onValueChange);
    onValueChangeRef.current = onValueChange;

    useEffect(() => {
      const input = inputRef.current;
      if (!input) return;
      const onKey = (e: KeyboardEvent) => {
        if (e.key !== 'Escape' || !input.value) return;
        e.preventDefault();
        e.stopPropagation();
        onValueChangeRef.current('');
      };
      input.addEventListener('keydown', onKey);
      return () => input.removeEventListener('keydown', onKey);
    }, []);

    const clear = () => {
      onValueChange('');
      inputRef.current?.focus();
    };

    return (
      <div className={cn('relative min-w-0', className)}>
        {icon && (
          <Search size={14} aria-hidden="true" className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-fg-3" />
        )}
        <input
          ref={inputRef}
          type="search"
          value={value}
          onChange={(e) => onValueChange(e.target.value)}
          className={cn('ng-input', icon && 'pl-8', value && 'pr-9', inputClassName)}
          {...props}
        />
        {value && !props.disabled && (
          <IconButton aria-label="Clear search" size="sm" className="absolute right-1 top-1/2 -translate-y-1/2" onClick={clear}>
            <X size={14} aria-hidden="true" />
          </IconButton>
        )}
      </div>
    );
  },
);
SearchInput.displayName = 'SearchInput';
