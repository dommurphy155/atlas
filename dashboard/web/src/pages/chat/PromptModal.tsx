import { useEffect, useRef, useState } from "react";
import { Modal } from "../../components/ui";

// One in-app prompt, replacing window.prompt/alert for the chat workspace so
// re-auth and naming stay inside the product's own visual language.
export default function PromptModal({
  title,
  label,
  placeholder,
  secret,
  confirmLabel = "Confirm",
  onSubmit,
  onCancel,
}: {
  title: string;
  label?: string;
  placeholder?: string;
  secret?: boolean;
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
            disabled={!value.trim()}
            onClick={() => settle(onSubmit, value)}
          >
            {confirmLabel}
          </button>
        </>
      }
    >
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
    </Modal>
  );
}
