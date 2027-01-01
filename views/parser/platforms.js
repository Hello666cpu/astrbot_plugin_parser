import {
  checkLogin,
  listPlatforms,
  setPlatformCookies,
  setPlatformEnabled,
  setPlatformLoginType,
  submitLoginVerification,
  subscribeLogin,
  unsubscribeLogin,
} from "./api.js";
import { action, byId, makeElement, t, translate } from "./ui.js";

const activeLoginStatuses = ["starting", "qr_ready", "scanned"];

export function setupPlatformManagement(onPlatformsChanged) {
  const dialog = byId("platform-management-dialog");
  const list = byId("platform-management-list");
  const note = byId("platform-management-note");
  const cookieDialog = byId("cookie-dialog");
  const cookieForm = byId("cookie-form");
  const cookieInput = byId("platform-cookie");
  const cookieError = byId("cookie-error");
  const saveCookie = byId("save-cookie");
  const closeCookie = byId("close-cookie");
  const loginDialog = byId("login-dialog");
  const loginModes = byId("login-modes");
  const stage = byId("login-stage");
  const placeholder = byId("login-placeholder");
  const qr = byId("qr");
  const loginMessage = byId("login-status");
  const verificationBox = byId("login-verification");
  const verificationWidget = byId("login-verification-widget");
  const verificationStart = byId("start-login-verification");
  const verificationError = byId("login-verification-error");
  const retry = byId("retry-login");
  let loadAttempt = 0;
  let cookiePlatform;
  let loginPlatform;
  let loginStatus = "starting";
  let loginMode = "";
  let modeSwitching = false;
  let loginMessageText = "";
  let activeVerification;
  let verificationHandle;
  let verificationToken = 0;
  let verificationSubmitted = false;
  let verificationNeedsRefresh = false;
  let verificationObserver;
  let subscription;
  let loginAttempt = 0;

  function showNote(key, error = false) {
    note.hidden = !key;
    note.dataset.error = String(error);
    note.dataset.i18n = key || "";
    note.textContent = key ? t(key) : "";
  }

  function showCookieError(key) {
    cookieError.hidden = !key;
    cookieError.dataset.i18n = key || "";
    cookieError.textContent = key ? t(key) : "";
  }

  function modeLabel(mode) {
    return t(`loginTypes.${mode}`, mode);
  }

  function renderLoginModes() {
    const modes = Array.isArray(loginPlatform?.login_types) ? loginPlatform.login_types : [];
    loginModes.replaceChildren();
    loginModes.hidden = modes.length < 2;
    if (modes.length < 2) return;
    loginModes.setAttribute("aria-label", t("loginModeLabel"));
    for (const mode of modes) {
      const button = makeElement("button", "login-mode", modeLabel(mode));
      button.type = "button";
      button.dataset.loginType = mode;
      button.setAttribute("aria-pressed", String(mode === loginMode));
      button.disabled = modeSwitching;
      button.addEventListener("click", () => {
        if (loginMode === mode || modeSwitching) return;
        void switchLoginMode(mode);
      });
      loginModes.append(button);
    }
  }

  function cleanupVerification() {
    verificationToken++;
    verificationSubmitted = false;
    verificationNeedsRefresh = false;
    verificationObserver?.disconnect();
    verificationObserver = undefined;
    if (verificationHandle) {
      try { verificationHandle.close?.(); } catch {}
      verificationHandle = undefined;
    }
    document.querySelectorAll(".yidun_popup").forEach((node) => node.remove());
    activeVerification = undefined;
    verificationWidget.replaceChildren();
    verificationStart.hidden = true;
    verificationStart.disabled = false;
    verificationError.hidden = true;
    verificationError.textContent = "";
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = src;
      script.async = true;
      script.referrerPolicy = "no-referrer";
      const timer = setTimeout(() => {
        script.remove();
        reject(new Error("timeout"));
      }, 15000);
      script.addEventListener("load", () => {
        clearTimeout(timer);
        script.remove();
        resolve();
      }, { once: true });
      script.addEventListener("error", () => {
        clearTimeout(timer);
        script.remove();
        reject(new Error("script"));
      }, { once: true });
      document.head.append(script);
    });
  }

  function installSandboxCompatibility() {
    let sandboxed = false;
    try {
      void document.cookie;
    } catch {
      sandboxed = true;
      // AstrBot mounts plugin pages in a sandboxed iframe without
      // allow-same-origin, so document.cookie throws SecurityError there.
      const jar = new Map();
      Object.defineProperty(document, "cookie", {
        configurable: true,
        get() {
          return [...jar.entries()].map(([name, value]) => `${name}=${value}`).join("; ");
        },
        set(raw) {
          String(raw).split(";").forEach((part, index) => {
            const item = part.trim();
            if (!item) return;
            if (index > 0 && /^(max-age\s*=\s*0|expires\s*=\s*thu,\s*01\s*jan\s*1970)/i.test(item)) {
              return;
            }
            const eq = item.indexOf("=");
            if (eq <= 0) return;
            const name = item.slice(0, eq).trim();
            const value = item.slice(eq + 1).trim();
            jar.set(name, value);
          });
        },
      });
    }
    if (!sandboxed) return;
    try {
      const iframeWindow = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, "contentWindow");
      const iframeDocument = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, "contentDocument");
      if (!iframeWindow?.get || !iframeDocument?.get) return;
      // The captcha widget keeps native helpers in an about:blank child frame.
      // In an opaque-origin sandbox that child frame is cross-origin, so route
      // its window/document access to the current plugin page instead.
      Object.defineProperty(HTMLIFrameElement.prototype, "contentWindow", {
        configurable: true,
        get() {
          if (this.id === "NECaptchaSafeWindow") return window;
          return iframeWindow.get.call(this);
        },
      });
      Object.defineProperty(HTMLIFrameElement.prototype, "contentDocument", {
        configurable: true,
        get() {
          if (this.id === "NECaptchaSafeWindow") return document;
          return iframeDocument.get.call(this);
        },
      });
    } catch {}
  }

  function adoptVerificationPopup() {
    const popups = [...document.querySelectorAll(".yidun_popup")];
    const popup = popups.find((node) => {
      if (node.parentElement === loginDialog) return false;
      const style = node.getAttribute("style") || "";
      return !/display\s*:\s*none/i.test(style);
    });
    if (popup) {
      loginDialog.append(popup);
    }
  }

  function hideVerificationWidget() {
    try { verificationHandle?.close?.(); } catch {}
    document.querySelectorAll(".yidun_popup").forEach((node) => {
      const display = node.style.display || "";
      if (!/display\s*:\s*none/i.test(display)) {
        node.dataset.parserVerificationHidden = "true";
        node.style.display = "none";
      }
    });
  }

  function showVerificationWidget() {
    document.querySelectorAll(".yidun_popup[data-parser-verification-hidden]").forEach((node) => {
      node.style.removeProperty("display");
      delete node.dataset.parserVerificationHidden;
    });
    if (verificationNeedsRefresh) {
      verificationNeedsRefresh = false;
      try { verificationHandle?.refresh?.(); } catch {}
    }
    try { verificationHandle?.show?.(); } catch {}
  }

  function showVerificationError(message) {
    verificationError.textContent = message || t("verificationFailed");
    verificationError.hidden = false;
  }

  function extractVerificationTicket(result) {
    // Zhihu's anti-crawl flow submits JSON.stringify(result.result) where
    // result.result is the NECaptcha payload object ({ validate: "..." });
    // ZS_CAP wraps onVerify(null, { validate }) as { type: "ne", result: {...} }.
    const value = result && typeof result === "object" && "result" in result
      ? result.result : result;
    if (typeof value === "string") return value.trim();
    if (value && typeof value === "object") {
      const serialized = JSON.stringify(value);
      return serialized && serialized !== "{}" ? serialized : "";
    }
    return "";
  }

  function setupSmsVerification(payload) {
    const token = ++verificationToken;
    const length = Number.isInteger(payload.length) && payload.length > 0
      ? Math.min(payload.length, 8) : 6;
    const mobile = typeof payload.mobile === "string" ? payload.mobile : "";
    const form = makeElement("form", "sms-verification");
    const hint = makeElement("p", "sms-verification-hint");
    hint.textContent = typeof payload.message === "string" && payload.message
      ? payload.message
      : (mobile
        ? t("smsCodeSentTo", `验证码已发送至 ${mobile}，请输入 ${length} 位验证码。`)
        : t("smsCodeHint", `请输入 ${length} 位短信验证码。`));
    const row = makeElement("div", "sms-verification-row");
    const input = makeElement("input", "sms-verification-input");
    input.type = "text";
    input.inputMode = "numeric";
    input.autocomplete = "one-time-code";
    input.maxLength = length;
    input.placeholder = t("smsCodePlaceholder", "请输入验证码");
    input.setAttribute("aria-label", t("smsCodeLabel", "短信验证码"));
    const submit = makeElement(
      "button",
      "button platform-primary sms-verification-submit",
      t("smsCodeVerify", "验证"),
    );
    submit.type = "submit";
    const resend = makeElement(
      "button",
      "button sms-verification-resend",
      t("smsCodeResend", "重新发送"),
    );
    resend.type = "button";
    row.append(input, submit);
    form.append(hint, row, resend);
    verificationWidget.replaceChildren(form);
    verificationStart.hidden = true;
    verificationStart.disabled = false;
    input.addEventListener("input", () => {
      const digits = input.value.replace(/\D/g, "").slice(0, length);
      if (input.value !== digits) input.value = digits;
    });
    let resending = false;
    const finishFailure = (message) => {
      if (token !== verificationToken) return;
      verificationSubmitted = false;
      input.disabled = false;
      submit.disabled = false;
      resend.disabled = resending;
      showVerificationError(message);
      input.focus();
      input.select();
    };
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (token !== verificationToken || verificationSubmitted) return;
      const code = input.value.trim();
      if (code.length !== length) {
        showVerificationError(
          t("smsCodeInvalid", `请输入 ${length} 位数字验证码。`),
        );
        input.focus();
        return;
      }
      verificationSubmitted = true;
      input.disabled = true;
      submit.disabled = true;
      resend.disabled = true;
      verificationError.hidden = true;
      submitLoginVerification(payload.id, code).then((outcome) => {
        if (token !== verificationToken) return;
        if (outcome?.success) {
          verificationSubmitted = false;
          verificationBox.hidden = true;
          verificationWidget.replaceChildren();
          return;
        }
        finishFailure(
          outcome?.message || t("verificationFailed"),
        );
      }).catch(() => {
        finishFailure();
      });
    });
    resend.addEventListener("click", () => {
      if (token !== verificationToken || verificationSubmitted || resending) return;
      resending = true;
      resend.disabled = true;
      const label = resend.textContent;
      resend.textContent = t("smsCodeResending", "发送中…");
      verificationError.hidden = true;
      submitLoginVerification(payload.id, "resend").then((outcome) => {
        if (token !== verificationToken) return;
        resending = false;
        resend.textContent = label;
        resend.disabled = verificationSubmitted;
        if (outcome?.sent) {
          hint.textContent = outcome.message || t("smsCodeSent", "验证码已重新发送。");
          input.focus();
          return;
        }
        showVerificationError(outcome?.message || t("verificationFailed"));
      }).catch(() => {
        if (token !== verificationToken) return;
        resending = false;
        resend.textContent = label;
        resend.disabled = verificationSubmitted;
        showVerificationError();
      });
    });
    input.focus();
  }

  function setupVerification(payload) {
    cleanupVerification();
    activeVerification = payload;
    if (!payload || !payload.available) {
      if (payload?.error) showVerificationError(payload.error);
      return;
    }
    if (payload.kind === "sms_code") {
      setupSmsVerification(payload);
      return;
    }
    installSandboxCompatibility();
    const scripts = Array.isArray(payload.scripts) ? payload.scripts : [];
    if (!payload.id || scripts.length !== 2) {
      activeVerification = { ...payload, available: false };
      showVerificationError();
      return;
    }
    const token = ++verificationToken;
    verificationStart.hidden = false;
    verificationStart.disabled = true;
    (async () => {
      try {
        for (const src of scripts) await loadScript(src);
        if (token !== verificationToken) return;
        if (!window.ZS_CAP || typeof window.ZS_CAP.init !== "function") {
          throw new Error("captcha unavailable");
        }
        const handle = await window.ZS_CAP.init({
          element: verificationWidget,
          enableClose: true,
          callback: (result) => {
            if (token !== verificationToken || verificationSubmitted) return;
            const ticket = extractVerificationTicket(result);
            if (!ticket) {
              showVerificationError();
              return;
            }
            verificationSubmitted = true;
            verificationError.hidden = true;
            submitLoginVerification(payload.id, ticket).then((outcome) => {
              if (token !== verificationToken) return;
              if (outcome?.success) {
                verificationStart.hidden = true;
                hideVerificationWidget();
              } else {
                verificationSubmitted = false;
                if (outcome?.captcha_accepted) {
                  // Zhihu closes its captcha popup once the captcha service
                  // accepts the ticket, even if the follow-up appeal fails.
                  verificationNeedsRefresh = true;
                  hideVerificationWidget();
                }
                showVerificationError(outcome?.message);
              }
            }).catch(() => {
              if (token !== verificationToken) return;
              verificationSubmitted = false;
              showVerificationError();
            });
          },
        });
        if (token !== verificationToken) {
          try { handle?.close?.(); } catch {}
          return;
        }
        verificationHandle = handle;
        verificationStart.disabled = false;
        verificationObserver = new MutationObserver(adoptVerificationPopup);
        verificationObserver.observe(document.body, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ["style", "class"],
        });
        try { handle?.show?.(); } catch {}
        adoptVerificationPopup();
      } catch {
        if (token !== verificationToken) return;
        verificationStart.disabled = false;
        showVerificationError();
      }
    })();
  }

  function updateLogin() {
    byId("login-title").textContent = `${loginPlatform.display_name} · ${t("login")}`;
    const statusKey = (loginStatus === "qr_ready" || loginStatus === "scanned") && loginMode
      ? `loginStates.${loginStatus}_${loginMode}`
      : "";
    loginMessage.textContent = loginMessageText || (statusKey
      ? t(statusKey, t(`loginStates.${loginStatus}`))
      : t(`loginStates.${loginStatus}`));
    loginMessage.dataset.state = loginStatus;
    const active = activeLoginStatuses.includes(loginStatus);
    const verifying = loginStatus === "verification_required"
      && Boolean(activeVerification?.available);
    const showVerification = loginStatus === "verification_required"
      && Boolean(activeVerification);
    stage.hidden = !active;
    verificationBox.hidden = !showVerification;
    if (!active) {
      qr.hidden = true;
      qr.removeAttribute("src");
    }
    placeholder.hidden = !qr.hidden;
    retry.hidden = active || loginStatus === "success" || verifying;
  }

  function stopLogin() {
    loginAttempt++;
    cleanupVerification();
    loginMessageText = "";
    if (subscription) {
      const id = subscription;
      subscription = undefined;
      return unsubscribeLogin(id).catch(() => {});
    }
    return Promise.resolve();
  }

  async function startLogin() {
    stopLogin();
    const current = loginAttempt;
    cleanupVerification();
    loginMessageText = "";
    qr.hidden = true;
    qr.removeAttribute("src");
    loginStatus = "starting";
    updateLogin();
    try {
      const id = await subscribeLogin(loginPlatform.name, {
        onMessage(event) {
          if (loginAttempt !== current) return;
          const data = event.parsed || {};
          loginStatus = data.status || "failed";
          loginMessageText = typeof data.message === "string" ? data.message : "";
          if (loginStatus === "verification_required" && data.verification) {
            setupVerification(data.verification);
          } else {
            cleanupVerification();
          }
          if (data.qr && loginStatus === "qr_ready") {
            qr.src = `data:image/png;base64,${data.qr}`;
            qr.hidden = false;
          }
          updateLogin();
          if (loginStatus === "success" && loginDialog.open) {
            loginDialog.close();
          }
        },
        onClose() {
          if (loginAttempt === current && activeLoginStatuses.includes(loginStatus)) {
            loginStatus = "failed";
            updateLogin();
          }
        },
        onError() {
          if (loginAttempt !== current) return;
          loginStatus = "failed";
          updateLogin();
        },
      });
      if (loginAttempt === current) subscription = id;
      else await unsubscribeLogin(id);
    } catch {
      if (loginAttempt !== current) return;
      loginStatus = "failed";
      updateLogin();
    }
  }

  async function switchLoginMode(nextMode) {
    if (!loginPlatform || modeSwitching) return;
    const modes = Array.isArray(loginPlatform.login_types) ? loginPlatform.login_types : [];
    if (!modes.includes(nextMode) || nextMode === loginMode) return;
    const platform = loginPlatform;
    modeSwitching = true;
    loginStatus = "starting";
    qr.hidden = true;
    qr.removeAttribute("src");
    await stopLogin();
    if (!loginDialog.open || loginPlatform !== platform) return;
    renderLoginModes();
    updateLogin();
    let updated;
    try {
      updated = await setPlatformLoginType(platform.name, nextMode);
    } catch {
      if (!loginDialog.open || loginPlatform !== platform) return;
      modeSwitching = false;
      loginStatus = "failed";
      renderLoginModes();
      updateLogin();
      return;
    }
    if (!loginDialog.open || loginPlatform !== platform) return;
    loginPlatform = { ...platform, ...updated };
    loginMode = loginPlatform.login_type || nextMode;
    replaceCard(loginPlatform);
    modeSwitching = false;
    renderLoginModes();
    loginStatus = "starting";
    qr.hidden = true;
    qr.removeAttribute("src");
    updateLogin();
    void startLogin();
  }

  function openLogin(item) {
    loginPlatform = item;
    loginMode = item.login_type || (Array.isArray(item.login_types) ? item.login_types[0] || "" : "");
    modeSwitching = false;
    renderLoginModes();
    const brand = byId(`platform-card-${item.name}`).querySelector(".platform-brand");
    byId("login-brand").replaceChildren(brand.cloneNode(true));
    loginDialog.showModal();
    void startLogin();
  }

  function openCookie(item) {
    cookiePlatform = item;
    cookieForm.reset();
    showCookieError();
    byId("cookie-title").textContent = `${item.display_name} · ${t("configureCookie")}`;
    cookieDialog.showModal();
  }

  function replaceCard(item, focusId) {
    const card = renderCard(item);
    byId(card.id)?.replaceWith(card);
    translate(card);
    if (dialog.open && focusId) byId(focusId)?.focus();
  }

  function renderCard(item) {
    const card = makeElement("li", "platform-card");
    card.id = `platform-card-${item.name}`;
    card.dataset.enabled = String(item.enabled);
    const heading = makeElement("div", "platform-card-heading");
    const brand = makeElement("span", "platform-brand");
    const initials = makeElement("span", "platform-brand-initials", item.display_name.slice(0, 2));
    brand.setAttribute("aria-hidden", "true");
    brand.dataset.platform = item.name;
    const logo = makeElement("img");
    logo.alt = "";
    logo.decoding = "async";
    logo.hidden = true;
    logo.addEventListener("load", () => {
      initials.hidden = true;
      logo.hidden = false;
    }, { once: true });
    logo.src = `./logos/${encodeURIComponent(item.name)}.png`;
    brand.append(initials, logo);
    const label = makeElement("h3", "platform-card-name", item.display_name);
    label.id = `platform-name-${item.name}`;
    label.title = item.display_name;
    const toggle = makeElement("button", "platform-switch");
    toggle.id = `toggle-platform-${item.name}`;
    toggle.type = "button";
    toggle.disabled = !item.can_configure;
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", String(item.enabled));
    toggle.setAttribute("aria-labelledby", label.id);
    toggle.dataset.label = item.can_configure
      ? (item.enabled ? "disablePlatform" : "enablePlatform")
      : "addParserFirst";
    heading.append(brand, label, toggle);
    card.append(heading);

    const footer = makeElement("div", "platform-card-footer");
    if (!item.enabled) {
      const stateLabel = makeElement("p", "platform-card-status");
      stateLabel.dataset.i18n = "platformDisabled";
      footer.append(stateLabel);
    } else if (item.credential_status) {
      const credential = makeElement("p", "platform-credential");
      const stateLabel = makeElement("span", "platform-credential-label");
      stateLabel.dataset.i18n = `credentialStates.${item.credential_status}`;
      credential.dataset.label = item.credential_status === "unavailable"
        ? "credentialUnavailable" : stateLabel.dataset.i18n;
      credential.dataset.state = item.credential_status;
      credential.setAttribute("role", "status");
      credential.append(stateLabel);
      footer.append(credential);
    }
    const actions = makeElement("div", "platform-card-actions");
    if (item.can_configure_cookies) {
      const configure = action("configureCookie", "key", () => openCookie(item));
      configure.id = `configure-cookie-${item.name}`;
      configure.setAttribute("aria-describedby", label.id);
      configure.setAttribute("aria-haspopup", "dialog");
      actions.append(configure);
    }
    if (item.can_login) {
      const login = action("login", "qr-code", () => openLogin(item));
      login.id = `start-login-${item.name}`;
      login.setAttribute("aria-describedby", label.id);
      login.setAttribute("aria-haspopup", "dialog");
      actions.append(login);
    }
    if (item.can_check_login && item.credential_status && item.credential_status !== "missing") {
      const check = action("checkLogin", "shield-check", async () => {
        check.disabled = true;
        let credentialStatus;
        try {
          const result = await checkLogin(item.name);
          credentialStatus = result.status;
        } catch {
          credentialStatus = "unavailable";
        }
        if (card.isConnected && !toggle.disabled && !cookieDialog.open && !loginDialog.open) {
          replaceCard({ ...item, credential_status: credentialStatus }, check.id);
        } else {
          check.disabled = false;
        }
      });
      check.id = `check-login-${item.name}`;
      check.setAttribute("aria-describedby", label.id);
      actions.append(check);
    }
    footer.append(actions);
    card.append(footer);

    toggle.addEventListener("click", async () => {
      const controls = card.querySelectorAll("button:not(:disabled)");
      for (const control of controls) control.disabled = true;
      showNote();
      try {
        const updated = await setPlatformEnabled(item.name, !item.enabled);
        if (card.isConnected) replaceCard(updated, toggle.id);
      } catch {
        for (const control of controls) control.disabled = false;
        if (dialog.open && card.isConnected) {
          showNote("platformSaveFailed", true);
          toggle.focus();
        }
        return;
      }
      try {
        await onPlatformsChanged();
      } catch {
        if (dialog.open) showNote("platformRefreshFailed", true);
      }
    });
    return card;
  }

  byId("platform-management-button").addEventListener("click", async () => {
    const current = ++loadAttempt;
    list.replaceChildren();
    list.hidden = true;
    showNote("loading");
    dialog.showModal();
    try {
      const items = await listPlatforms({ includeDisabled: true });
      if (current !== loadAttempt || !dialog.open) return;
      list.replaceChildren(...items.map(renderCard));
      list.hidden = !items.length;
      translate(list);
      showNote(items.length ? null : "noPlatforms");
    } catch {
      if (current === loadAttempt && dialog.open) showNote("requestFailed", true);
    }
  });

  cookieForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const item = cookiePlatform;
    if (!item || saveCookie.disabled) return;
    const cookies = cookieInput.value.trim();
    if (!cookies) {
      showCookieError("invalidCookie");
      return;
    }
    showCookieError();
    saveCookie.disabled = closeCookie.disabled = cookieInput.readOnly = true;
    try {
      const updated = await setPlatformCookies(item.name, cookies);
      cookieDialog.close();
      replaceCard(updated, `configure-cookie-${item.name}`);
    } catch (error) {
      showCookieError(error?.message === "invalidCookie" ? "invalidCookie" : "platformSaveFailed");
    } finally {
      saveCookie.disabled = closeCookie.disabled = cookieInput.readOnly = false;
    }
  });
  cookieDialog.addEventListener("cancel", (event) => {
    if (saveCookie.disabled) event.preventDefault();
  });
  cookieDialog.addEventListener("close", () => {
    cookieForm.reset();
    cookiePlatform = undefined;
    showCookieError();
  });
  verificationStart.addEventListener("click", showVerificationWidget);
  retry.addEventListener("click", startLogin);
  loginDialog.addEventListener("close", () => {
    stopLogin();
    loginModes.replaceChildren();
    loginModes.hidden = true;
    modeSwitching = false;
    if (loginStatus === "success") {
      replaceCard(
        { ...loginPlatform, credential_status: "valid" },
        `start-login-${loginPlatform.name}`,
      );
    }
  });
  window.addEventListener("pagehide", () => {
    stopLogin();
    cookieForm.reset();
  });

  return () => {
    if (cookieDialog.open) {
      byId("cookie-title").textContent = `${cookiePlatform.display_name} · ${t("configureCookie")}`;
    }
    if (loginDialog.open) updateLogin();
  };
}
