"use strict";
(() => {
  const by = (id) => document.getElementById(id);
  const managing = Boolean(by("monitor-account"));
  const message = (text) => {
    by("message").textContent = text;
  };
  const submit = (id, work) =>
    by(id)?.addEventListener("submit", (event) => {
      event.preventDefault();
      run(() => work(new FormData(event.currentTarget)));
    });
  const click = (id, work) =>
    by(id)?.addEventListener("click", () => run(work));
  async function run(work) {
    try {
      await work();
    } catch (error) {
      message(error.message || "Please try again.");
    }
  }
  async function api(action, data) {
    const options = { cache: "no-store", credentials: "same-origin" };
    if (data !== undefined)
      Object.assign(options, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Monitor-Client": "web",
        },
        body: JSON.stringify(data),
      });
    const response = await fetch("auth/" + action, options);
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Request failed.");
    return result;
  }
  function password(data) {
    if (data.get("password") !== data.get("confirm"))
      throw new Error("The passwords do not match.");
    return data.get("password");
  }
  const dashboard = () => location.replace("./");
  submit("claim", async (data) => {
    await api("setup", { code: data.get("code"), password: password(data) });
    dashboard();
  });
  submit("login", async (data) => {
    await api("login", { password: data.get("password") });
    dashboard();
  });
  submit("change", async (data) => {
    await api("password", { password: password(data) });
    by("change").reset();
    await refresh();
    message("Password saved.");
  });
  click("logout", async () => {
    await api("logout", {});
    dashboard();
  });
  click("password-off", async () => {
    if (!confirm("Use passkeys only for this account?")) return;
    await api("password-off", {});
    await refresh();
    message("Password sign-in is off.");
  });
  submit("new-token", async (data) => {
    const { token } = await api("token-create", { name: data.get("name") });
    by("new-token").reset();
    await refresh();
    by("token-result").hidden = false;
    by("token-value").value = token;
  });
  click("dismiss", () => {
    by("token-value").value = "";
    by("token-result").hidden = true;
  });

  function list(id, items, field, action) {
    const ul = by(id);
    ul.replaceChildren();
    for (const item of items) {
      const li = document.createElement("li"),
        button = document.createElement("button");
      li.append(document.createTextNode(item[field]));
      button.textContent = id === "keys" ? "Remove" : "Revoke";
      button.addEventListener("click", () =>
        run(async () => {
          if (!confirm(button.textContent + " " + item[field] + "?")) return;
          await api(action, { id: item.id });
          await refresh();
          message("Removed.");
        }),
      );
      li.append(button);
      ul.append(li);
    }
  }
  function decode(value) {
    const raw = atob(value.replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }
  function encode(buf) {
    let raw = "";
    for (const byte of new Uint8Array(buf)) raw += String.fromCharCode(byte);
    return btoa(raw).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
  }
  let prepared,
    timer,
    generation = 0;
  async function prepare(register) {
    const sequence = ++generation;
    clearTimeout(timer);
    const button = by(register ? "add-key" : "use-key");
    button.disabled = true;
    if (!window.PublicKeyCredential || !navigator.credentials) {
      message("Passkeys require a compatible browser on the HTTPS dashboard.");
      return;
    }
    const { publicKey } = await api(
      register ? "register-begin" : "login-begin",
      {},
    );
    if (generation !== sequence) return;
    publicKey.challenge = decode(publicKey.challenge);
    if (publicKey.user) publicKey.user.id = decode(publicKey.user.id);
    for (const entry of [
      ...(publicKey.allowCredentials || []),
      ...(publicKey.excludeCredentials || []),
    ])
      entry.id = decode(entry.id);
    prepared = publicKey;
    button.disabled = false;
    timer = setTimeout(() => run(() => prepare(register)), 105000);
  }
  async function useKey(register) {
    // Prepare options before the click so the native prompt keeps Safari's user activation.
    clearTimeout(timer);
    const button = by(register ? "add-key" : "use-key");
    button.disabled = true;
    try {
      const cred = await navigator.credentials[register ? "create" : "get"]({
        publicKey: prepared,
      });
      const response = { clientDataJSON: encode(cred.response.clientDataJSON) };
      if (register)
        response.attestationObject = encode(cred.response.attestationObject);
      else {
        response.authenticatorData = encode(cred.response.authenticatorData);
        response.signature = encode(cred.response.signature);
        if (cred.response.userHandle)
          response.userHandle = encode(cred.response.userHandle);
      }
      const credential = {
        type: cred.type,
        id: cred.id,
        rawId: encode(cred.rawId),
        response,
      };
      await api(register ? "register-finish" : "login-finish", {
        credential,
        name: by("key-name")?.value || "Passkey",
      });
      if (!register) {
        dashboard();
        return;
      }
      by("key-name").value = "";
      await refresh();
      message("Passkey added.");
    } catch (error) {
      await prepare(register).catch(() => {});
      throw error;
    }
  }
  click("use-key", () => useKey(false));
  click("add-key", () => useKey(true));
  async function refresh() {
    const state = await api("state");
    if (managing) {
      if (!state.signedIn) {
        dashboard();
        return;
      }
      list("keys", state.keys, "name", "remove-key");
      list("tokens", state.tokens, "label", "token-revoke");
      by("password-off").hidden = !state.password || !state.hasPasskey;
      await prepare(true);
    } else {
      if (state.signedIn) {
        dashboard();
        return;
      }
      by("page-title").textContent = state.setup
        ? "Set up your monitor"
        : "Sign in";
      by("claim").hidden = !state.setup;
      by("login").hidden = state.setup || !state.password;
      by("use-key").hidden = !state.hasPasskey;
      message("");
      if (state.hasPasskey) await prepare(false);
    }
  }
  run(refresh);
})();
