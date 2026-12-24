import { element, submitOnEnter, toggle } from "../../shared/controls.js";

const PANEL_META = {
  basic: {
    title: "基础与防抖动协同",
    desc: "开关即时生效；输入框按 Enter 或失焦保存。",
  },
  video: {
    title: "Gemini 视频理解",
    desc: "配置用于解析视频画面的 Gemini 接口地址、API Key 与模型；提示词可用 Shift + Enter 换行。",
  },
  voice: {
    title: "QQ 语音直传 LLM",
    desc: "不经 STT 语音转文字，将 QQ 语音转为 MP3/WAV 后直接提交给支持音频的多模态大模型；开关即时生效。",
  },
  network: {
    title: "网络与平台代理",
    desc: "配置各平台独立超时、画质与代理规则；开关即时生效，输入框按 Enter 应用。",
  },
};

export function createSettingsPanels(state, submit) {
  const drafts = new Map();
  const locked = () => state.busy || state.reloadRequired;

  function draftKey(field) {
    return `${field.section}.${field.key}`;
  }

  function save(field, value, controlId) {
    if (value === field.value) {
      drafts.delete(draftKey(field));
      return;
    }
    submit(
      { section_settings: { [field.section]: { [field.key]: value } } },
      () => drafts.delete(draftKey(field)),
      controlId,
    );
  }

  function selectField(field, attrs, disabled) {
    const wrapper = element("div", { class: "settings-select" });
    const control = element("select", { ...attrs, class: "input" });
    const options = (field.options || []).map((val, idx) => [val, field.labels?.[idx] ?? val]);
    for (const [val, label] of options) {
      control.append(element("option", { value: val }, label));
    }
    control.value = String(field.value ?? "");
    control.disabled = disabled;
    control.addEventListener("change", () => save(field, control.value, control.id));
    wrapper.append(control);
    return wrapper;
  }

  function inputField(field, attrs, disabled) {
    const isTextArea = field.type === "text";
    const isNumber = field.type === "int" || field.type === "float";
    const form = element("form", { autocomplete: "off" });
    const input = element(isTextArea ? "textarea" : "input", {
      ...attrs,
      class: isTextArea ? "input prompt-input" : "input",
      ...(isTextArea ? { rows: "5" } : { type: isNumber ? "number" : "text" }),
      ...(isNumber ? { step: field.type === "int" ? "1" : "any", required: "" } : {}),
      ...(field.min != null ? { min: field.min } : {}),
      ...(field.max != null ? { max: field.max } : {}),
      ...(field.key === "proxy_url" || field.key === "api_url" || field.key === "api_key"
        ? { spellcheck: "false" }
        : {}),
    });

    const key = draftKey(field);
    input.value = drafts.get(key) ?? String(field.value ?? "");
    input.disabled = disabled;
    input.addEventListener("input", () => drafts.set(key, input.value));

    const handleEnter = submitOnEnter(form);
    input.addEventListener("keydown", (event) => {
      if (isTextArea && event.shiftKey) return;
      handleEnter(event);
    });

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (locked()) return;
      let val;
      if (isNumber) {
        val = field.type === "int" ? Math.trunc(input.valueAsNumber) : input.valueAsNumber;
        if (!Number.isFinite(val)) return;
      } else {
        val = isTextArea ? input.value : input.value.trim();
      }
      save(field, val, attrs.id);
    });

    form.append(input);
    return form;
  }

  function row(field) {
    const id = `cfg-${field.section}-${field.key}`;
    const attrs = { id, "aria-describedby": `${id}-hint` };
    const label = element("div", { class: "field-label" });
    label.append(
      element("label", { for: id }, field.label),
      element("p", { id: `${id}-hint`, class: "description" }, field.hint),
    );

    const stacked =
      field.type === "text" ||
      field.key === "proxy_url" ||
      field.key === "api_url" ||
      field.key === "api_key" ||
      field.key === "prompt_hint" ||
      field.key === "history_placeholder";
    const container = element("div", {
      class: `field-row settings-row${stacked ? " settings-row-stacked" : ""}`,
    });

    let control;
    if (field.type === "bool") {
      control = toggle(id, field.label, field.value, (val) => save(field, val, id), locked());
    } else if ((field.options || []).length) {
      control = selectField(field, attrs, locked());
    } else {
      control = inputField(field, attrs, locked());
    }
    container.append(label, control);
    return container;
  }

  function proxyCard(platforms, proxyUrl) {
    const card = element("section", { class: "card" });
    card.append(
      element("h3", {}, "各平台代理开关"),
      element(
        "p",
        { class: "description" },
        proxyUrl ? "选择走代理的内容平台（包括 LOFTER）。" : "请先在上方填写代理地址并按 Enter 应用。",
      ),
    );
    const rows = element("div", { class: "proxy-fields" });
    for (const platform of platforms) {
      const id = `proxy-${platform.key}`;
      const container = element("div", { class: "field-row proxy-row" });
      container.append(
        element("label", { for: id }, platform.name),
        toggle(
          id,
          `${platform.name}代理`,
          platform.proxy_enabled,
          (enabled) => submit({ proxy_switches: { [platform.key]: enabled } }),
          locked() || (!proxyUrl && !platform.proxy_enabled),
        ),
      );
      rows.append(container);
    }
    card.append(rows);
    return card;
  }

  return () => {
    const groups = state.snapshot?.groups;
    if (!groups) return;

    let proxyUrl = "";
    for (const group of groups.network || []) {
      for (const f of group.fields || []) {
        if (f.key === "proxy_url") proxyUrl = String(f.value || "");
      }
    }

    for (const [panelKey, meta] of Object.entries(PANEL_META)) {
      const target = document.getElementById(`${panelKey}-content`);
      if (!target) continue;
      const frag = document.createDocumentFragment();
      const header = element("div", { class: "detail-header" });
      header.append(element("h2", {}, meta.title), element("p", { class: "description" }, meta.desc));
      frag.append(header);

      for (const group of groups[panelKey] || []) {
        const card = element("section", { class: "card" });
        card.append(element("h3", {}, group.title));
        const fields = element("div", { class: "field-list" });
        fields.append(...(group.fields || []).map((f) => row(f)));
        card.append(fields);
        frag.append(card);
      }

      if (panelKey === "network") {
        frag.append(proxyCard(state.snapshot.platforms || [], proxyUrl));
      }
      target.replaceChildren(frag);
    }
  };
}
