import { MagnifyingGlass } from "@phosphor-icons/react";

export function SearchField({ value, onChange, label }: {
  value: string;
  onChange: (value: string) => void;
  label: string;
}) {
  return (
    <div className="search-field">
      <MagnifyingGlass size={18} />
      <input aria-label={label} type="search" placeholder={label} value={value} onChange={(event) => onChange(event.target.value)} />
    </div>
  );
}
