export function element(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) {
      node.setAttribute(key, String(value));
    }
  }
  if (text) node.textContent = text;
  return node;
}

export function toggle(id, label, enabled, onChange, disabled = false) {
  const control = element("input", {
    id,
    class: "switch",
    type: "checkbox",
    role: "switch",
    "aria-label": label,
  });
  control.checked = Boolean(enabled);
  control.disabled = Boolean(disabled);
  control.addEventListener("change", () => onChange(control.checked));
  return control;
}

export function submitOnEnter(form) {
  return (event) => {
    if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    submitForm(form);
  };
}

export function submitForm(form) {
  if (form.reportValidity()) {
    form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  }
}

export function platformListRow({ id, name, selected, onSelect, control }) {
  const row = element("div", { class: "platform-row" });
  const button = element(
    "button",
    {
      id,
      class: "select-platform",
      type: "button",
      "aria-current": String(selected),
    },
    name,
  );
  button.addEventListener("click", onSelect);
  row.append(button);
  if (control) row.append(control);
  return row;
}
