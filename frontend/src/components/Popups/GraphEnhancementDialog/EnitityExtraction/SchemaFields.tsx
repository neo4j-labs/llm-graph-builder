import { Select } from '@neo4j-ndl/react';
import { OptionType } from '../../../../types';

/** NDL dropdown over plain value strings, used across the Graph Schema tab. */
export function FieldSelect({
  label,
  ariaLabel,
  value,
  options,
  onChange,
  placeholder,
  isDisabled = false,
  className = 'w-44',
}: {
  label?: string;
  ariaLabel?: string;
  value: string;
  options: OptionType[];
  onChange: (value: string) => void;
  placeholder?: string;
  isDisabled?: boolean;
  className?: string;
}) {
  return (
    <Select<OptionType>
      type='select'
      size='small'
      label={label}
      aria-label={ariaLabel ?? label}
      isDisabled={isDisabled}
      className={className}
      selectProps={{
        options,
        value: options.find((o) => o.value === value) ?? null,
        placeholder,
        isDisabled,
        isSearchable: options.length > 8,
        // the dialog body scrolls; a fixed menu is not clipped by it
        menuPosition: 'fixed',
        onChange: (o) => onChange(o?.value ?? ''),
      }}
    />
  );
}
