// Connect to a fixed local host. The site cannot send commands to this port.
const origins = new Set(["https://freelancehunt.com", "https://www.freelancehunt.com"]);
const onSite = url => url && origins.has(new URL(url).origin);
let target = null;

async function current() {
  const [tab] = await browser.tabs.query({currentWindow: true, active: true});
  if (!tab || !onSite(tab.url)) return null;
  return tab;
}

async function inspect(tab, request) {
  // Load packaged code only. Never accept JavaScript, selectors or arbitrary clicks from the socket.
  await browser.tabs.executeScript(tab.id, {file: "page.js", runAt: "document_idle"});
  return browser.tabs.sendMessage(tab.id, request, {frameId: 0});
}

async function dispatch(request) {
  const tab = await current();
  if (!tab) return {state: "outside"};
  if (tab.status !== "complete") return {state: "loading"};
  if (request.op === "status") return inspect(tab, {op: "status"});
  if (request.op === "open") {
    target = null;
    const url = new URL(request.url);
    if (!origins.has(url.origin) || url.username || url.password ||
        !/^\/(?:[a-z]{2}\/)?project\/[^/]+\/\d+\.html$/.test(url.pathname)) {
      return {state: "outside"};
    }
    const before = await inspect(tab, {op: "status"});
    if (before.state !== "signed") return before;
    const active = await current();
    if (active?.id !== tab.id || active.status !== "complete" || active.url !== tab.url) {
      return {state: "changed"};
    }
    target = {tab: tab.id, id: url.pathname.split("/").pop()};
    if (before.project !== target.id) {
      await browser.tabs.update(tab.id, {url: url.origin + url.pathname});
    }
    return {state: "opened"};
  }
  if (!target || target.tab !== tab.id || request.project !== target.id ||
      !["fill", "submit"].includes(request.op)) return {state: "changed"};
  if (request.op === "submit") target = null;
  return inspect(tab, request);
}

function connect() {
  const port = browser.runtime.connectNative("fh_owner");
  port.onMessage.addListener(async request => {
    let result;
    try {
      result = await dispatch(request);
    } catch {
      result = {state: "unavailable"};
    }
    if (!["signed", "opened", "loading", "filled"].includes(result.state)) target = null;
    port.postMessage({serial: request.serial, result});
  });
  port.onDisconnect.addListener(() => {
    target = null;
    setTimeout(connect, 5000);
  });
  port.postMessage({ready: true});
}
connect();
