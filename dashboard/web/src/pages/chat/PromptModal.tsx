import { useEffect, useRef, useState } from "react";
import { Modal } from "../../components/ui";

// One in-app prompt, replacing window.prompt/alert for the chat workspace so
// naming and confirmation stay inside the product's own visual language.
// `confirmOnly` is a yes/no gate: no field, just the question and two buttons.
export default function PromptModal({
  title,
  label,
  placeholder,
  secret,
  confirmOnly,
  confirmLabel = "Confirm",
  onSubmit,
  onCancel,
}: {
  title: string;
  label?: string;
  placeholder?: string;
  secret?: boolean;
  confirmOnly?: boolean;
  confirmLabel?: string;
  onSubmit: (value: string) => void;
  onCancel: () => void;
}) {
  const [value, setValue] = useState("");
  const ref = useRef<HTMLInputElement>(null);
  const settled = useRef(false);
  useEffect(() => {
    ref.current?.focus();
  }, []);
  // A double-click must not fire onSubmit twice; guard the settle.
  const settle = (fn: (v: string) => void, v: string) => {
    if (settled.current) return;
    settled.current = true;
    fn(v);
  };
  return (
    <Modal
      title={title}
      onClose={onCancel}
      actions={
        <>
          <button className="btn" onClick={() => settle(onCancel, "")}>
            Cancel
          </button>
          <button
            className="btn btn-primary"
            disabled={!confirmOnly && !value.trim()}
            onClick={() => settle(onSubmit, confirmOnly ? "yes" : value)}
          >
            {confirmLabel}
          </button>
        </>
      }
    >
      {confirmOnly ? (
        <div style={{ fontSize: 13, color: "var(--text-2)", lineHeight: 1.5 }}>
          {label}
        </div>
      ) : (
        <div className="field">
          {label && <label htmlFor="chat-prompt-input">{label}</label>}
          <input
            id="chat-prompt-input"
            ref={ref}
            className="input"
            type={secret ? "password" : "text"}
            value={value}
            placeholder={placeholder}
            autoComplete={secret ? "current-password" : "off"}
            onChange={(e) => setValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && value.trim()) settle(onSubmit, value);
            }}
          />
        </div>
      )}
    </Modal>
  );
}
