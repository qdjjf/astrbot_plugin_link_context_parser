import { element, platformListRow, submitOnEnter, toggle } from "../../shared/controls.js";

export function createPlatformPanel(state, submit, bridge, refreshSettings) {
  const drafts = new Map();
  const loginStates = new Map();
  const loginPolls = new Map();
  const keepalivePending = new Set();
  const revealedTokens = new Set();
  const copiedTokens = new Map();
  let editingTokenAccount = "";
  const list = document.querySelector("#platform-list");
  const detail = document.querySelector("#detail");
  const scroll = document.querySelector("#detail-scroll");
  const locked = () => state.busy || state.reloadRequired;

  function render() {
    const platforms = state.snapshot?.platforms || [];
    const listScroll = list.scrollTop;
    list.replaceChildren();

    for (const platform of platforms) {
      list.append(
        platformListRow({
          id: `select-${platform.key}`,
          name: platform.name,
          selected: platform.key === state.selected,
          onSelect: () => {
            state.selected = platform.key;
            if (scroll) scroll.scrollTop = 0;
            render();
            document.getElementById(`select-${platform.key}`)?.focus();
          },
          control: toggle(
            `platform-${platform.key}`,
            `启用${platform.name}`,
            platform.enabled,
            (enabled) => submit({ platform_switches: { [platform.key]: enabled } }),
            locked(),
          ),
        }),
      );
    }
    list.scrollTop = listScroll;

    const platform = platforms.find((item) => item.key === state.selected);
    if (platform) renderDetail(platform);
  }

  function createCredentialField({ key, label, value, maxlength, placeholder, multiline = false }) {
    const input = element(multiline ? "textarea" : "input", {
      class: multiline ? "input credential-textarea" : "input",
      ...(multiline ? { rows: "4" } : { type: "text" }),
      id: key,
      autocomplete: "off",
      spellcheck: "false",
      maxlength,
      "aria-label": label,
      placeholder,
    });
    const draft = drafts.get(key);
    input.value = draft ?? value;
    input.addEventListener("input", () => drafts.set(key, input.value));
    return input;
  }

  function renderDetail(platform) {
    const heading = element("div", { class: "detail-header" });
    heading.append(element("h2", {}, platform.name));
    if (!platform.enabled) {
      heading.append(
        element("p", { class: "description" }, "平台已停用，重新启用后会恢复各项解析。"),
      );
    }

    const features = element("section", { class: "card" });
    features.append(element("h3", {}, "解析类型"));
    const rows = element("div", { class: "field-list" });
    for (const feature of platform.parse_types || []) {
      const row = element("div", { class: "field-row" });
      const id = `feature-${platform.key}-${feature.key}`;
      row.append(
        element("label", { for: id }, feature.name),
        toggle(
          id,
          `启用${platform.name}${feature.name}`,
          feature.enabled,
          (enabled) => submit({ parse_types: { [platform.key]: { [feature.key]: enabled } } }),
          !platform.enabled || locked(),
        ),
      );
      rows.append(row);
    }
    features.append(rows);
    detail.replaceChildren(heading, features);

    if (platform.supports_qr_login) detail.append(loginCard(platform));
    if (platform.cookie?.supported) detail.append(cookieForm(platform));
    if (platform.token) detail.append(tokenForm(platform));
  }

  function loginCard(platform) {
    const section = element("section", { class: "card" });
    section.append(element("h3", {}, "扫码登录（独立保存到本插件）"));
    if (!loginStates.has(platform.key)) {
      loginStates.set(platform.key, {
        status: "loading",
        message: "正在读取登录状态…",
      });
      bridge
        .apiPost("platform-login", {
          action: "status",
          platform: platform.name,
          include_qr: true,
        })
        .then((response) => {
          loginStates.set(platform.key, response);
          if (["waiting", "scanned"].includes(response.status)) {
            beginLoginPolling(platform);
          }
          render();
        })
        .catch(() => {
          loginStates.set(platform.key, {
            status: "idle",
            message: "使用平台客户端扫码登录，成功后自动保存至本插件独立 Cookies。",
          });
          render();
        });
    }

    const current = loginStates.get(platform.key) || {
      status: "idle",
      message: "使用平台客户端扫码登录，成功后自动保存至本插件独立 Cookies。",
    };
    section.append(
      element("p", { class: "description", "aria-live": "polite" }, current.message),
    );

    const actions = element("div", { class: "login-actions" });
    const active = ["waiting", "scanned"].includes(current.status);
    const start = element(
      "button",
      { class: "button primary", type: "button" },
      current.status === "success" ? "重新扫码登录" : "扫码登录",
    );
    start.disabled = locked() || active || current.status === "loading";
    start.addEventListener("click", async () => {
      start.disabled = true;
      try {
        const response = await bridge.apiPost("platform-login", {
          action: "start",
          platform: platform.name,
        });
        loginStates.set(platform.key, response);
        beginLoginPolling(platform);
        render();
      } catch (error) {
        loginStates.set(platform.key, {
          status: "error",
          message: error.message || "无法启动扫码登录，请稍后重试。",
        });
        render();
      }
    });
    actions.append(start);

    if (active) {
      const cancel = element("button", { class: "button danger", type: "button" }, "取消登录");
      cancel.addEventListener("click", async () => {
        cancel.disabled = true;
        try {
          const response = await bridge.apiPost("platform-login", {
            action: "cancel",
            platform: platform.name,
          });
          loginStates.set(platform.key, response);
          stopLoginPolling(platform.key);
          render();
        } catch (error) {
          loginStates.set(platform.key, { ...current, message: error.message });
          render();
        }
      });
      actions.append(cancel);
    }
    section.append(actions);

    if (current.qr) {
      section.append(
        element("img", {
          class: "login-qr",
          src: current.qr,
          alt: `${platform.name}登录二维码`,
        }),
      );
    }
    return section;
  }

  function beginLoginPolling(platform) {
    stopLoginPolling(platform.key);
    const timer = window.setInterval(async () => {
      try {
        const response = await bridge.apiPost("platform-login", {
          action: "status",
          platform: platform.name,
        });
        if (loginPolls.get(platform.key) !== poll) return;
        const current = loginStates.get(platform.key);
        const next =
          ["waiting", "scanned"].includes(response.status) && current?.qr
            ? { ...response, qr: current.qr }
            : response;
        loginStates.set(platform.key, next);
        if (!["waiting", "scanned"].includes(response.status)) {
          stopLoginPolling(platform.key);
          if (response.status === "success") {
            drafts.delete(`cookie:${platform.key}`);
            try {
              await refreshSettings();
            } catch {
              // 登录已成功写入，等待下次刷新同步
            }
          }
        }
        render();
      } catch {
        if (loginPolls.get(platform.key) !== poll) return;
        const current = loginStates.get(platform.key);
        loginStates.set(platform.key, {
          ...current,
          message: "读取扫码状态失败，正在重试；仍可取消登录。",
        });
        render();
      }
    }, 1500);
    const poll = { timer };
    loginPolls.set(platform.key, poll);
  }

  function stopLoginPolling(platformKey) {
    const poll = loginPolls.get(platformKey);
    if (poll !== undefined) window.clearInterval(poll.timer);
    loginPolls.delete(platformKey);
  }

  function cookieForm(platform) {
    const section = element("section", { class: "card" });
    const title = platform.key === "wechat" ? "腾讯元宝 Cookies" : "Cookies";
    section.append(element("h3", {}, title));
    section.append(
      element(
        "p",
        { class: "description" },
        platform.cookie.value
          ? "已配置本插件独立 Cookies。支持标准 Cookie 字符串或浏览器插件导出的 JSON（保存时自动标准化），定时巡检会自动访问并更新续期字段。"
          : platform.key === "ao3"
            ? "选填，支持标准 Cookie 字符串或 JSON（用于访问蓝锁作品与防校验）；留空时会自动尝试复用本机 AO3 镜像插件已登录的 Cookie 池。"
            : "选填，支持直接粘贴标准 Cookie 字符串或 Cookie-Editor 导出的 JSON 数组/对象；保存后立即生效。",
      ),
    );

    const ka = platform.cookie.keepalive;
    if (ka && ka.message) {
      const timeStr = ka.checked_at
        ? new Date(ka.checked_at * 1000).toLocaleTimeString([], {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          })
        : "";
      const prefix = ka.ok ? "最近保活" : "保活提醒";
      section.append(
        element(
          "p",
          { class: "description", "aria-live": "polite" },
          `${prefix}${timeStr ? `（${timeStr}）` : ""}：${ka.message}`,
        ),
      );
    }

    const form = element("form", { autocomplete: "off" });
    const input = createCredentialField({
      key: `cookie:${platform.key}`,
      label: `${platform.name} ${title}`,
      value: platform.cookie.value,
      maxlength: "262144",
      placeholder: "粘贴标准 Cookie 字符串（a=1; b=2）或浏览器导出的 JSON 数组/对象",
      multiline: true,
    });
    input.disabled = locked();
    input.addEventListener("keydown", (event) => {
      if (event.shiftKey) return;
      submitOnEnter(form)(event);
    });

    const actions = element("div", { class: "form-actions" });
    const saveBtn = element("button", { class: "button primary", type: "submit" }, "保存 Cookies");
    saveBtn.disabled = locked();
    actions.append(saveBtn);

    if (platform.cookie.value) {
      const kaBtn = element(
        "button",
        { class: "button", type: "button" },
        keepalivePending.has(platform.key) ? "保活中…" : "立即访问保活",
      );
      kaBtn.disabled = locked() || keepalivePending.has(platform.key);
      kaBtn.addEventListener("click", async () => {
        keepalivePending.add(platform.key);
        render();
        try {
          const response = await bridge.apiPost("cookie-keepalive", {
            platform: platform.key,
          });
          if (response?.settings) {
            state.snapshot = response.settings;
            drafts.delete(`cookie:${platform.key}`);
          } else {
            await refreshSettings();
          }
        } catch (err) {
          if (platform.cookie) {
            platform.cookie.keepalive = {
              ok: false,
              message: err?.message || "保活请求失败",
              checked_at: Math.floor(Date.now() / 1000),
            };
          }
        } finally {
          keepalivePending.delete(platform.key);
          render();
        }
      });
      actions.append(kaBtn);

      const clearBtn = element("button", { class: "button danger", type: "button" }, "清空");
      clearBtn.disabled = locked();
      clearBtn.addEventListener("click", () => {
        submit({ clear_cookies: [platform.key] }, () => drafts.delete(`cookie:${platform.key}`));
      });
      actions.append(clearBtn);
    }

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const value = input.value.trim();
      if (value) {
        submit({ cookies: { [platform.key]: value } }, () => drafts.delete(`cookie:${platform.key}`));
      } else if (platform.cookie.value) {
        submit({ clear_cookies: [platform.key] }, () => drafts.delete(`cookie:${platform.key}`));
      }
    });

    form.append(input, actions);
    section.append(form);
    return section;
  }

  function maskToken(token) {
    const raw = String(token || "");
    if (!raw) return "";
    if (raw.length <= 12) return `${raw.slice(0, 4)}••••`;
    return `${raw.slice(0, 8)}••••••••••••${raw.slice(-4)}`;
  }

  async function copyTokenText(account, token) {
    let ok = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(token);
        ok = true;
      }
    } catch {
      ok = false;
    }
    if (!ok) {
      const helper = element("textarea", { class: "sr-only" });
      helper.value = token;
      document.body.append(helper);
      helper.select();
      try {
        ok = document.execCommand("copy");
      } catch {
        ok = false;
      }
      helper.remove();
    }
    if (ok) {
      const prevTimer = copiedTokens.get(account);
      if (prevTimer) window.clearTimeout(prevTimer);
      const timer = window.setTimeout(() => {
        copiedTokens.delete(account);
        render();
      }, 1800);
      copiedTokens.set(account, timer);
      render();
    }
  }

  function tokenForm(platform) {
    const section = element("section", { class: "card" });
    section.append(element("h3", {}, "GitHub Token 账号列表"));

    const tokenData = platform.token || {};
    const items = Array.isArray(tokenData.items) ? tokenData.items : [];
    const activeAccount = String(tokenData.active_account || "");
    const currentValue = String(tokenData.value || "");

    section.append(
      element(
        "p",
        { class: "description" },
        activeAccount
          ? `当前启用账号：${activeAccount}。可在下方列表中随时切换、显示/隐藏明文、复制、编辑或新增其他账号 Token。`
          : currentValue
            ? "已配置 Token，可在下方添加账号名称以便切换管理。"
            : "选填，用于提高 GitHub 仓库请求速率限制；支持保存多个账号并随时切换查看。",
      ),
    );

    if (items.length > 0) {
      const listBox = element("div", { class: "token-list" });
      for (const item of items) {
        const isActive = item.account === activeAccount;
        const isRevealed = revealedTokens.has(item.account);
        const row = element("div", {
          class: `token-item${isActive ? " is-active" : ""}`,
        });

        const info = element("div", { class: "token-item-info" });
        const head = element("div", { class: "token-item-head" });
        head.append(element("span", { class: "token-account" }, item.account));
        if (isActive) {
          head.append(element("span", { class: "token-badge" }, "当前使用"));
        }
        info.append(
          head,
          element(
            "code",
            { class: "token-value" },
            isRevealed ? item.token : maskToken(item.token),
          ),
        );

        const rowActions = element("div", { class: "token-item-actions" });

        const switchBtn = element(
          "button",
          {
            class: isActive ? "button" : "button primary",
            type: "button",
          },
          isActive ? "停用" : "切换使用",
        );
        switchBtn.disabled = locked();
        switchBtn.addEventListener("click", () => {
          submit({
            github_tokens: {
              action: "select",
              account: isActive ? "" : item.account,
            },
          });
        });

        const viewBtn = element(
          "button",
          { class: "button", type: "button" },
          isRevealed ? "隐藏" : "查看",
        );
        viewBtn.addEventListener("click", () => {
          if (revealedTokens.has(item.account)) {
            revealedTokens.delete(item.account);
          } else {
            revealedTokens.add(item.account);
          }
          render();
        });

        const copyBtn = element(
          "button",
          { class: "button", type: "button" },
          copiedTokens.has(item.account) ? "已复制" : "复制",
        );
        copyBtn.addEventListener("click", () => {
          copyTokenText(item.account, item.token);
        });

        const editBtn = element(
          "button",
          { class: "button", type: "button" },
          editingTokenAccount === item.account ? "编辑中" : "编辑",
        );
        editBtn.disabled = locked();
        editBtn.addEventListener("click", () => {
          editingTokenAccount = item.account;
          drafts.set("github_token_account", item.account);
          drafts.set("github_token_value", item.token);
          render();
          document.getElementById("github_token_account")?.focus();
        });

        const delBtn = element("button", { class: "button danger", type: "button" }, "删除");
        delBtn.disabled = locked();
        delBtn.addEventListener("click", () => {
          if (editingTokenAccount === item.account) {
            editingTokenAccount = "";
            drafts.delete("github_token_account");
            drafts.delete("github_token_value");
          }
          revealedTokens.delete(item.account);
          submit({
            github_tokens: {
              action: "delete",
              account: item.account,
            },
          });
        });

        rowActions.append(switchBtn, viewBtn, copyBtn, editBtn, delBtn);
        row.append(info, rowActions);
        listBox.append(row);
      }
      section.append(listBox);
    }

    const formTitle = element(
      "p",
      { class: "description token-form-title" },
      editingTokenAccount
        ? `正在编辑账号「${editingTokenAccount}」：`
        : "新增或覆盖账号 Token：",
    );
    section.append(formTitle);

    const form = element("form", { class: "token-form", autocomplete: "off" });
    const fields = element("div", { class: "token-form-grid" });

    const accountInput = createCredentialField({
      key: "github_token_account",
      label: "GitHub 账号名",
      value: "",
      maxlength: "128",
      placeholder: "账号名（例如 main / work）",
    });
    accountInput.disabled = locked();

    const tokenInput = createCredentialField({
      key: "github_token_value",
      label: "GitHub Token",
      value: "",
      maxlength: "512",
      placeholder: "输入 GitHub Token（ghp_... / github_pat_...）",
    });
    tokenInput.disabled = locked();
    tokenInput.addEventListener("keydown", submitOnEnter(form));

    fields.append(accountInput, tokenInput);

    const actions = element("div", { class: "form-actions" });
    const saveBtn = element(
      "button",
      { class: "button primary", type: "submit" },
      editingTokenAccount ? "保存修改" : "添加并保存",
    );
    saveBtn.disabled = locked();
    actions.append(saveBtn);

    if (!editingTokenAccount) {
      const saveAndUseBtn = element(
        "button",
        { class: "button", type: "button" },
        "添加并立即切换",
      );
      saveAndUseBtn.disabled = locked();
      saveAndUseBtn.addEventListener("click", () => {
        const account = accountInput.value.trim();
        const tokenVal = tokenInput.value.trim();
        if (!account) {
          accountInput.focus();
          return;
        }
        if (!tokenVal) {
          tokenInput.focus();
          return;
        }
        submit(
          {
            github_tokens: {
              action: "upsert",
              account,
              token: tokenVal,
              activate: true,
            },
          },
          () => {
            editingTokenAccount = "";
            drafts.delete("github_token_account");
            drafts.delete("github_token_value");
          },
        );
      });
      actions.append(saveAndUseBtn);
    } else {
      const cancelBtn = element("button", { class: "button", type: "button" }, "取消编辑");
      cancelBtn.disabled = locked();
      cancelBtn.addEventListener("click", () => {
        editingTokenAccount = "";
        drafts.delete("github_token_account");
        drafts.delete("github_token_value");
        render();
      });
      actions.append(cancelBtn);
    }

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const account = accountInput.value.trim();
      const tokenVal = tokenInput.value.trim();
      if (!account) {
        accountInput.focus();
        return;
      }
      if (!tokenVal) {
        tokenInput.focus();
        return;
      }
      submit(
        {
          github_tokens: {
            action: "upsert",
            account,
            token: tokenVal,
            original_account: editingTokenAccount || "",
            activate: !activeAccount,
          },
        },
        () => {
          editingTokenAccount = "";
          drafts.delete("github_token_account");
          drafts.delete("github_token_value");
        },
      );
    });

    form.append(fields, actions);
    section.append(form);
    return section;
  }

  return render;
}
