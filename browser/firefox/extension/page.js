// The only information returned is sign-in state, project number, form currency and site limit.
(() => {
  if (globalThis.fhOwnerInstalled) return;
  const forms = "form#world_safe_bid_form, form#addbid";
  const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
  const form = () => document.querySelector(forms);
  const fields = ["comment", "amount", "days_to_deliver"];
  let prepared = null;

  function status() {
    if (!["https://freelancehunt.com", "https://www.freelancehunt.com"].includes(location.origin)) {
      return {state: "outside"};
    }
    if (/just a moment|attention required|один момент|одну мить|зачекайте/i.test(document.title) ||
        document.querySelector("#challenge-form, #challenge-running, #challenge-stage, #challenge-error-text") ||
        [...document.querySelectorAll('iframe[src^="https://challenges.cloudflare.com/"]')].some(visible)) {
      return {state: "challenge"};
    }
    if (/\/login(?:\/|$)/.test(location.pathname) ||
        [...document.querySelectorAll('input[type="password"]')].some(visible)) return {state: "login"};
    const signed = document.querySelector('a[href*="/logout"],form[action*="/logout"],' +
      'a[href^="/my/"],a[href^="https://freelancehunt.com/my/"],a[href*="/my/profile"],a[href*="/my/portfolio"]');
    if (!signed && !form()) return {state: "unknown"};
    const project = location.pathname.match(/\/project\/[^/]+\/(\d+\.html)$/)?.[1];
    const currency = form()?.querySelector("label:has(input[name=amount]) .input-append")?.innerText;
    const limit = project && document.body.innerText.match(/достигнут лимит[^\n]{0,180}/i)?.[0];
    return {state: "signed", project, currency: currency?.trim().toUpperCase(), limit};
  }

  async function handle(request) {
    const info = status();
    if (request.op === "status" || info.state !== "signed") return info;
    if (!info.project || info.project !== request.project || info.currency !== request.currency ||
        info.limit || !form() || document.visibilityState !== "visible") return {state: "changed"};
    if (request.op === "fill") {
      prepared = null;
      const button = [...document.querySelectorAll('button,[role="button"]')].find(el =>
        !el.closest("form") && visible(el) && /сделать ставку|зробити ставку|place a bid/i.test(el.innerText));
      if (button) button.click();
      await new Promise(resolve => setTimeout(resolve, 600));
      const after = status();
      if (after.state !== "signed") return after;
      if (document.visibilityState !== "visible" || after.project !== info.project || after.currency !== info.currency ||
          after.limit || !form()) return {state: "changed"};
      const inputs = fields.map(name => form().elements.namedItem(name));
      if (inputs.some((input, i) => !visible(input) || input.disabled || input.readOnly || !request.values[i] ||
          (input.value.trim() && input.value.trim() !== request.values[i]))) return {state: "changed"};
      inputs.forEach((input, i) => {
        input.value = request.values[i];
        input.dispatchEvent(new Event("input", {bubbles: true}));
        input.dispatchEvent(new Event("change", {bubbles: true}));
      });
      if (inputs.some((input, i) => input.value.trim() !== request.values[i])) return {state: "changed"};
      prepared = {form: form(), values: request.values, key: request.key};
      return {state: "filled"};
    }
    if (request.op !== "submit" || !prepared || prepared.key !== request.key ||
        prepared.form !== form() || fields.some((name, i) => {
          const field = form().elements.namedItem(name);
          return !visible(field) || field.disabled || field.readOnly || field.value.trim() !== prepared.values[i];
        })) return {state: "changed"};
    const button = form().querySelector('button[type="submit"]');
    prepared = null;
    if (!visible(button) || button.disabled || !form().checkValidity()) return {state: "changed"};
    button.click();
    return {state: "clicked"};
  }
  browser.runtime.onMessage.addListener((message, sender) => {
    if (sender.id === browser.runtime.id) return handle(message);
  });
  globalThis.fhOwnerInstalled = true;
})();
