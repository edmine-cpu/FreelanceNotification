"""The owner's helper in the remote browser: a small Chromium extension that writes
the prepared bids into Freelancehunt's form and links the queued projects one after
another. It never presses anything: the owner reads the bid and sends it."""

import json
from pathlib import Path

_MANIFEST = {
    "manifest_version": 3,
    "name": "Отклики из очереди",
    "version": "1.0",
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
    link("Открыть первый →", BIDS[0]);
  } else {
    if (at > 0) link("← Назад", BIDS[at - 1]);
    if (at + 1 < BIDS.length) link("Следующий →", BIDS[at + 1]);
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
  const tick = () => {
    const form = document.querySelector(FORM);
    if (!form) {
      status.textContent = "Формы на странице нет: отклик уже отправлен, проект закрыт или достигнут лимит.";
      return;
    }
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
      : `Вписано: текст, ${amount.value} ${currency}, ${days.value} дн. Нажми «Сделать ставку», проверь и отправь.`;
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
