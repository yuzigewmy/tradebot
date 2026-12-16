const byId = (id) => document.getElementById(id);
const connectionNames = {
  unbound: "微信未绑定", connecting: "正在连接微信", online: "微信已连接",
  reconnecting: "微信正在重连", expired: "微信授权已到期", offline: "微信离线",
};
const clock = new Intl.DateTimeFormat("zh-CN", {timeStyle: "medium", timeZone: "Asia/Shanghai"});
let polling = false;
let actionBusy = false;
let actionVersion = 0;

async function request(path, options) {
  const response = await fetch(`/api/wechat${path}`, {cache: "no-store", ...options});
  if (response.status === 204) return;
  const value = await response.json();
  if (!response.ok) throw new Error(value.error?.message ?? "微信连接操作失败");
  return value;
}

function render(state) {
  const bound = !["unbound", "expired"].includes(state.connection);
  const qrStage = byId("qr-stage");
  let qr = byId("qr");
  byId("connection").textContent = connectionNames[state.connection];
  byId("connection").dataset.online = String(state.connection === "online");
  if (state.qr_available) {
    if (!qr) {
      qr = document.createElement("img");
      qr.id = "qr";
      qr.alt = "用微信扫一扫绑定研究台";
      qr.width = 228;
      qr.height = 228;
      qr.src = `/api/wechat/binding/qr?v=${Date.now()}`;
      qrStage.replaceChildren(qr);
    }
    qrStage.hidden = false;
  } else {
    qrStage.replaceChildren();
    qrStage.hidden = true;
  }
  byId("bind").hidden = bound || state.qr_available;
  byId("bind").disabled = false;
  byId("unlink").hidden = state.connection === "unbound" && !state.qr_available;
  byId("unlink").textContent = state.qr_available ? "取消扫码" : "解除本机绑定";
  byId("verify-form").hidden = state.pairing !== "verification";

  let note = state.pair_note || "生成二维码后，用手机微信扫一扫授权。";
  if (bound) note = state.has_context ? "已收到私聊。微信可能限制长时间未互动的会话推送。" : "已绑定。请在微信里给机器人发一条消息。";
  if (bound && state.push_rejected) note = "微信拒收了通知（-2），系统会自动重试。给机器人发私聊后会立即重试。";
  if (state.connection === "expired" && !state.qr_available) note = "请生成新二维码重新绑定。";
  byId("binding-note").textContent = note;
  const delivery = state.last_delivery;
  byId("delivery-note").textContent = delivery
    ? `${clock.format(delivery.at)}（北京时间） · ${delivery.instrument} · ${delivery.status === "sent" ? "微信接口已接收" : "投递失败"}`
    : "暂无推送记录";
}

async function poll() {
  if (polling || actionBusy) return;
  polling = true;
  const version = actionVersion;
  try {
    const state = await request("");
    if (!actionBusy && version === actionVersion) {
      render(state);
      byId("wechat-error").hidden = true;
    }
  } catch (error) {
    if (!actionBusy && version === actionVersion) {
      byId("wechat-error").textContent = error.message;
      byId("wechat-error").hidden = false;
    }
  } finally {
    polling = false;
  }
}

async function runAction(action) {
  if (actionBusy) return;
  actionBusy = true;
  actionVersion += 1;
  try {
    await action();
    render(await request(""));
    byId("wechat-error").hidden = true;
  } catch (error) {
    byId("wechat-error").textContent = error.message;
    byId("wechat-error").hidden = false;
  } finally {
    actionBusy = false;
  }
}

byId("bind").addEventListener("click", () => runAction(() => request("/binding", {method: "POST"})));
byId("unlink").addEventListener("click", () => runAction(() => request("/binding", {method: "DELETE"})));
byId("verify-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = byId("verification");
  runAction(async () => {
    await request("/binding/verification", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({code: input.value})});
    input.value = "";
  });
});

document.querySelectorAll(".wechat-examples code[data-copy]").forEach((chip) => {
  const original = chip.textContent;
  const copyText = async () => {
    try {
      await navigator.clipboard.writeText(chip.dataset.copy);
      chip.dataset.copied = "true";
      chip.textContent = `已复制：${original}`;
      setTimeout(() => {
        delete chip.dataset.copied;
        chip.textContent = original;
      }, 1400);
    } catch {}
  };
  chip.addEventListener("click", copyText);
  chip.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      copyText();
    }
  });
});

poll();
setInterval(poll, 1800);
