"""The owner's helper in the remote browser: a small Chromium extension that opens
Freelancehunt's bid form, writes the prepared bid into it and, once the owner has
sent it, goes to the next queued project. It never sends a bid: the only button it
presses is "Сделать ставку", which slides the form in; the owner reads and sends."""

import json
from pathlib import Path

_MANIFEST = {
    "manifest_version": 3,
    "name": "Отклики из очереди",
    "version": "1.1",
    "content_scripts": [{
        "matches": ["https://freelancehunt.com/*"],
        "js": ["bids.js", "fill.js"],
        "run_at": "document_idle",
    }],
}

_FILL = r"""(() => {
  // Only on the site's own pages: the Cloudflare check is left as it is.
  if (!BIDS.length || !document.querySelector('script[src*="/static/dist/"], link[href*="/static/dist/"]')) return;
  const FORM = "form#world_safe_bid_form, form#addbid";
  const at = BIDS.findIndex(bid => location.pathname.endsWith("/" + bid.id + ".html"));
  const bid = BIDS[at];

  // This tab's memory: which bid the owner has just sent (sending), and the ones
  // there is nothing left to do on (done): sent, or a page that takes no bid.
  const KEY = "bids-helper";
  const memory = () => {
    try { return {done: [], ...JSON.parse(sessionStorage.getItem(KEY))}; } catch { return {done: []}; }
  };
  const remember = values => {
    try { sessionStorage.setItem(KEY, JSON.stringify({...memory(), ...values})); } catch { /* the links still work */ }
  };
  const nextAfter = index => {
    const {done, sending} = memory();
    const rest = [...BIDS.slice(index + 1), ...BIDS.slice(0, Math.max(index, 0))];
    return rest.find(other => !done.includes(other.id) && other.id !== sending);
  };

  const panel = document.createElement("div");
  panel.style.cssText = "position:fixed;left:12px;bottom:12px;z-index:2147483647;width:520px;padding:14px 16px;" +
    "background:#10243f;color:#fff;font:18px/1.35 sans-serif;border-radius:12px;box-shadow:0 4px 18px rgba(0,0,0,.45)";
  const line = (text, css = "") => {
    const element = document.createElement("div");
    element.textContent = text;
    element.style.cssText = css;
    panel.append(element);
    return element;
  };
  const link = (text, target) => {
    const element = document.createElement("a");
    element.textContent = text;
    element.href = target.url;
    element.style.cssText = "display:inline-block;margin:10px 10px 0 0;padding:10px 16px;border-radius:8px;" +
      "background:#1aa866;color:#fff;text-decoration:none;font-weight:bold";
    panel.append(element);
  };
  line(bid ? `Отклик ${at + 1} из ${BIDS.length}: ${bid.title}` : `Откликов в очереди: ${BIDS.length}`, "font-weight:bold");
  const status = line("", "margin-top:6px");
  if (!bid) {
    const {done, sending} = memory();
    const next = nextAfter(BIDS.findIndex(other => other.id === sending));
    if (next) link(done.length || sending ? "Открыть следующий →" : "Открыть первый →", next);
    else status.textContent = "Все отклики пройдены. Вернись в Telegram и нажми «Готово».";
  } else {
    if (at > 0) link("← Назад", BIDS[at - 1]);
    const next = nextAfter(at);
    if (next) link("Следующий →", next);
    else line("Это последний. Вернись в Telegram и нажми «Готово».", "margin-top:8px");
  }
  document.body.append(panel);
  if (!bid) return;

  const writes = new Map();
  const put = (field, value) => {
    // A field the owner has changed or is typing in is not touched; a few tries, as the site may reset the form.
    if (!field || !value || field.value.trim() || field === document.activeElement || (writes.get(field) || 0) >= 3) return;
    writes.set(field, (writes.get(field) || 0) + 1);
    const type = field instanceof HTMLTextAreaElement ? HTMLTextAreaElement : HTMLInputElement;
    Object.getOwnPropertyDescriptor(type.prototype, "value").set.call(field, value);
    field.dispatchEvent(new Event("input", {bubbles: true}));
    field.dispatchEvent(new Event("change", {bubbles: true}));
  };

  // The owner pressed the form's own button: once the form is gone, the bid is placed.
  const noteSending = event => {
    const form = event.target instanceof Element && event.target.closest(FORM);
    if (form && event.isTrusted && (event.type === "submit" || event.target.closest("[type=submit]"))) {
      remember({sending: bid.id});
    }
  };
  document.addEventListener("submit", noteSending, true);
  document.addEventListener("click", noteSending, true);

  // The form is a side panel: slide it in, the way the page's own button does.
  let opened = false, tries = 0, wait = 0;
  const inView = form => {
    const box = form.getBoundingClientRect();
    return box.width > 0 && box.left >= 0 && box.right <= innerWidth + 1;
  };
  const openPanel = form => {
    // Seen open once: when the owner closes the panel, it stays closed.
    opened = opened || inView(form);
    if (opened || tries >= 3 || wait-- > 0) return;
    const button = [...document.querySelectorAll("button, [role=button]")].find(element =>
      element.textContent.trim().toLowerCase().includes("сделать ставку") && element.getClientRects().length &&
      !element.form && !element.closest("form"));  // never a button that sends a form
    if (!button) return;
    tries += 1;
    wait = 3;
    button.click();
  };

  let missing = 0, leaving = false, fresh = true;
  const tick = () => {
    if (leaving) return;
    if (bid.expires && Date.now() > bid.expires * 1000) {
      status.textContent = "Проекту больше 72 часов. Перейди к следующему.";
      return;
    }
    const form = document.querySelector(FORM);
    if (!form) {
      missing += 1;
      const {done, sending} = memory();
      const sent = sending === bid.id;
      if (!sent) {
        status.textContent = "Формы на странице нет: отклик уже отправлен, проект закрыт или достигнут лимит.";
      } else if (missing < 5) {
        status.textContent = "Проверяю, что отклик отправлен…";
      }
      // The form may be late on a slow page: wait for a few seconds before believing it is gone.
      if (missing !== 5) return;
      remember({done: [...done, bid.id], ...(sent ? {sending: null} : {})});
      if (!sent) return;
      leaving = true;
      const next = nextAfter(at);
      status.textContent = next ? "✅ Отправлено. Открываю следующий…"
        : "✅ Отправлено, это был последний. Вернись в Telegram и нажми «Готово».";
      if (next) setTimeout(() => { location.href = next.url; }, 1500);
      return;
    }
    missing = 0;
    // The page came back with the form still in it: the site did not take the bid.
    if (fresh && memory().sending === bid.id) remember({sending: null});
    fresh = false;
    openPanel(form);
    const comment = form.querySelector("textarea[name=comment]");
    const amount = form.querySelector("input[name=amount]");
    const days = form.querySelector("input[name=days_to_deliver]");
    const label = form.querySelector("label:has(input[name=amount]) .input-append");
    const currency = label ? label.textContent.trim().toUpperCase() : "";
    put(comment, bid.comment);
    put(amount, bid.amounts[currency]);
    put(days, String(bid.days));
    const empty = [[comment, "текст"], [amount, "сумму"], [days, "срок"]]
      .filter(([field]) => !field || !field.value.trim()).map(([, name]) => name);
    status.textContent = empty.length
      ? `Впиши сам: ${empty.join(", ")}.`
      : `Вписано: текст, ${amount.value} ${currency}, ${days.value} дн. `
        + (opened ? "Проверь и отправь." : "Нажми «Сделать ставку», проверь и отправь.");
  };
  tick();
  setInterval(tick, 700);
})();
"""


def write_extension(directory: Path, bids: list[dict]) -> None:
    """bids: id, url, title, comment, days and amounts by currency."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps(_MANIFEST, ensure_ascii=False), encoding="utf-8")
    (directory / "bids.js").write_text(f"const BIDS = {json.dumps(bids)};\n", encoding="utf-8")
    (directory / "fill.js").write_text(_FILL, encoding="utf-8")
