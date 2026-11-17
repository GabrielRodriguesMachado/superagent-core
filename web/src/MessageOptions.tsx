export function MessageOptions({
  options,
  disabled,
  onSelect,
}: {
  options: string[];
  disabled: boolean;
  onSelect: (text: string) => void;
}) {
  return (
    <div className="message-options">
      {options.map((option, index) => (
        <button
          key={index}
          className="button"
          disabled={disabled}
          onClick={() => onSelect(option)}
        >
          {option}
        </button>
      ))}
    </div>
  );
}
