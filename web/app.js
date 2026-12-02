import { fmt, richText, plural, h, dayLong } from "./format.js?v=17";

const $ = (s) => document.querySelector(s);
// Иконка из общего набора (спрайт в index.html): одна линия, мягкая заливка, цвет — от родителя.
const icon = (id, size = 22) => `<svg class="ic" width="${size}" height="${size}" aria-hidden="true"><use href="#i-${id}"/></svg>`;

// ---------- светлая и тёмная тема ----------
// Выбор человека хранится в браузере. Пока он ничего не выбирал, тема следует за системой.
const THEME_KEY = "daver-theme";
const themeMeta = document.querySelector('meta[name="theme-color"]');
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  const next = t === "dark" ? "Светлая тема" : "Тёмная тема";
  document.querySelectorAll("[data-theme-toggle]").forEach((b) => {
    b.setAttribute("aria-label", next);
    b.title = next;
    const label = b.querySelector(".theme-btn-t");
    if (label) label.textContent = next;
  });
  if (themeMeta) themeMeta.content = t === "dark" ? "#081617" : "#0C2627";
}
function savedTheme() { try { return localStorage.getItem(THEME_KEY); } catch { return null; } }
applyTheme(document.documentElement.dataset.theme === "dark" ? "dark" : "light");
document.querySelectorAll("[data-theme-toggle]").forEach((b) => (b.onclick = () => {
  const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.classList.add("theme-switching");
  applyTheme(t);
  try { localStorage.setItem(THEME_KEY, t); } catch { /* приватный режим: тема продержится до перезагрузки */ }
  setTimeout(() => document.documentElement.classList.remove("theme-switching"), 450);
}));
matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", (e) => {
  if (!savedTheme()) applyTheme(e.matches ? "dark" : "light");
});
const phone = $("#phone");
const state = {
  client: null, clients: [], busy: false, focus: null, screen: "home",
  docFilter: "all", auditKind: "", docs: [], health: null, otp: null,
  pend: new Map(), lastAsk: "", sent: new Set(), newDocs: 0,
};

// Примеры запросов: первые три — на главной и в приветствии, остальные — под «Ещё примеры».
const SUGGEST = [
  "Когда будет следующий платёж?",
  "Повтори последний платёж Альфе",
  "Найди мой последний платёж поставщику",
  "Хватит ли мне денег до конца месяца?",
  "Какой подоходный налог платит ИП?",
  "Сколько ИП платит в ФСЗН за себя?",
  "Сколько я заплатил Гамме в ноябре?",
  "Переведи денег",
  "Заплати Альфе -500 за товары",
];

// ---------- единый язык статусов ----------
// Один набор слов и цветов для карточки в чате, документов и главной.
const ST = {
  draft: { k: "draft", label: "Черновик" },
  wait: { k: "wait", label: "Ждёт вашего решения" },
  code: { k: "wait", label: "Ждёт кода из SMS" },
  second: { k: "wait", label: "Ждёт второй подписи" },
  sent: { k: "sent", label: "Отправлен" },
  done: { k: "done", label: "Исполнен" },
  fail: { k: "fail", label: "Не отправлен" },
};
const DOC_GROUP = { 17001: "draft", 17010: "draft", 17015: "draft", 17020: "sent", 17041: "done", 17050: "fail" };
const DOC_ST = { 17001: ST.draft, 17010: ST.draft, 17015: ST.second, 17020: ST.sent, 17041: ST.done, 17050: ST.fail };

function pendingFor(docId) {
  for (const p of state.pend.values()) if (p.doc_id === docId && (p.state === "awaiting" || p.state === "otp")) return p;
  return null;
}
// Платёж, подписанный в этом сеансе, — «Отправлен», даже если банк ещё не успел обновить статус.
const docGroup = (d) => (state.sent.has(d.doc_id) && DOC_GROUP[d.status_id] === "draft" ? "sent" : DOC_GROUP[d.status_id]);
function docStatus(d) {
  const p = pendingFor(d.doc_id);
  if (p) return p.state === "otp" ? ST.code : ST.wait;
  if (state.sent.has(d.doc_id) && DOC_GROUP[d.status_id] === "draft") return ST.sent;
  return DOC_ST[d.status_id] || { k: "draft", label: d.status_name || "—" };
}
const chip = (st) => h("span", { class: "chip", "data-k": st.k }, st.label);

// ---------- человеческие слова вместо технических ----------

// Ошибка банка одним шаблоном: что не вышло, почему и что это значит для денег.
function bankError(what, e) {
  const code = typeof e === "number" ? e : Number(e?.message);
  const why = code >= 500 ? `банк вернул ошибку ${code}, это сбой на его стороне` : code ? `ошибка ${code}` : "нет связи с банком";
  return `Не удалось ${what}: ${why}. Ваши деньги и платежи это не затрагивает.`;
}

const acct = (a) => `…${String(a).slice(-4)}`;
const SRC_RULES = [
  [/(?:GET|POST|PATCH)\s+\/api\/v1\/clients\/\d+\/documents\/\d+\/sign/g, "подпись в банке"],
  [/POST\s+\/api\/v1\/clients\/\d+\/documents(?:\/\d+)?/g, "черновик в банке"],
  [/PATCH\s+\S*\/documents\/\d+/g, "черновик в банке"],
  [/GET\s+\/api\/v1\/clients\/\d+\/documents(?:\?[^\s,]*)?/g, "документы в банке"],
  [/GET\s+\/api\/v1\/accounts\/([A-Z0-9]+)\/balance/g, (m, a) => `остаток по счёту ${acct(a)}`],
  [/GET\s+\/api\/v1\/clients\/\d+\/counterparties(?:\?[^\s,]*)?/g, "справочник контрагентов"],
  [/GET\s+\/api\/v1\/clients\/\d+/g, "данные клиента"],
];
// Убирает из текста пути API, внутренние id и сообщения банка. Сообщения банка возвращает отдельно:
// их показываем только под «подробнее».
function humanize(s) {
  const raw = [];
  let t = String(s ?? "");
  t = t.replace(/\s*Банк сообщил:\s*«([^»]*)»\.?/g, (m, x) => { raw.push(x); return ""; });
  t = t.replace(/запрос (?:GET|POST|PATCH|DELETE) \S+ вернул (\d+)/g, "банк ответил ошибкой $1");
  t = t.replace(/([Бб]анк) ответил (\d{3}) \(([^,()]+), «([^»]*)»\)/g, (m, b, c, x, msg) => { raw.push(msg); return `${b} ответил ошибкой ${c} (${x})`; });
  t = t.replace(/([Бб]анк) ответил (\d{3}): ([^)\n]+)/g, (m, b, c, msg) => { raw.push(msg.trim()); return `${b} ответил ошибкой ${c}`; });
  t = t.replace(/([Бб]анк) ответил (\d{3})(?![\d:])/g, "$1 ответил ошибкой $2");
  for (const [re, to] of SRC_RULES) t = t.replace(re, to);
  t = t.replace(/(черновик в банке|подпись в банке|документы в банке|справочник контрагентов|данные клиента)( и \1)+/g, "$1");
  t = t.replace(/([Дд]окумент|[Чч]ерновик) id \d+ \(№ ([^)]+)\)/g, "$1 № $2");
  t = t.replace(/([Дд]окумент|[Чч]ерновик) id \d+, № /g, "$1 № ");
  t = t.replace(/([Дд]окумент|[Чч]ерновик)(а)? id \d+/g, "$1$2");
  t = t.replace(/\s*\(id \d+\)/g, "");
  t = t.replace(/\bBY\d{2} ?[A-Z]{4}(?: ?\d{4}){5}\b/g, (a) => acct(a));
  return { text: t, raw };
}
// Текст + свёрнутое «подробнее» с сообщением банка, если оно было.
function humanNodes(s) {
  const { text, raw } = humanize(s);
  return raw.length ? [text, rawDetails(raw)] : [text];
}
const rawDetails = (raw, label = "Сообщение банка") => h("details", { class: "raw" }, h("summary", {}, "подробнее"),
  h("span", {}, `${label}: ${raw.map((x) => `«${x}»`).join(", ")}`));

// ---------- сеть ----------

async function json(url, opts = {}) {
  const r = await fetch(url, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) throw new Error(String(r.status));
  return r.json();
}

async function stream(url, body, onEvent) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  if (!r.ok || !r.body) {
    onEvent({ type: "answer", text: `Давер не смог ответить (ошибка ${r.status}). Ничего не отправлено, деньги не списаны. Повторите запрос через минуту.`, error: true });
    onEvent({ type: "done" });
    return;
  }
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i);
      buf = buf.slice(i + 2);
      for (const line of chunk.split("\n")) if (line.startsWith("data: ")) onEvent(JSON.parse(line.slice(6)));
    }
  }
}

// ---------- навигация ----------

const SCREENS = ["home", "chat", "pay", "docs", "audit", "more"];
function go(screen, { focus = true } = {}) {
  const next = document.getElementById(`screen-${screen}`);
  if (next && next.hidden) { next.classList.remove("enter"); void next.offsetWidth; next.classList.add("enter"); }
  if (screen !== "home") tourStop(true);
  // Пульт для жюри открывается по адресу с #demo; уходя с него, убираем #demo из адреса.
  if (screen !== "more" && location.hash === "#demo") history.replaceState(null, "", location.pathname + location.search);
  if (screen === state.screen && !["docs", "audit"].includes(screen)) return;
  closeToast();
  state.screen = screen;
  phone.dataset.screen = screen;
  for (const s of SCREENS) $(`#screen-${s}`).hidden = s !== screen;
  document.querySelectorAll(".tabbar button").forEach((b) => (b.dataset.go === screen ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current")));
  if (screen === "docs") { state.newDocs = 0; paintCounts(); renderDocs(); }
  if (screen === "home") { $("#screen-home").scrollTop = 0; renderHome(); }
  if (screen === "audit") renderAudit();
  if (screen === "pay") openPay(null, { navigate: false });
  if (screen === "chat") setTimeout(() => { scrollDown(); if (focus && !state.otp && !matchMedia("(max-width: 820px)").matches) $("#input").focus(); }, 30);
  else window.scrollTo(0, 0);
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-go]");
  if (b) go(b.dataset.go);
});
window.addEventListener("hashchange", () => {
  if (location.hash === "#demo") go("more");
  else if (state.screen === "more") go("home");
});

function closeToast() {
  clearTimeout(toast.t);
  $("#toast").hidden = true;
}
function toast(text) {
  const t = $("#toast");
  t.textContent = text;
  t.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (t.hidden = true), 3200);
}

const iban = (s) => (s ? s.replace(/(.{4})/g, "$1 ").trim() : "—");
const tail = (s) => (s ? acct(s) : "");
const plainSum = (minor) => `${Math.floor(minor / 100)},${String(minor % 100).padStart(2, "0")}`;
const byDate = (a, b) => (b.date || "").localeCompare(a.date || "") || b.doc_id - a.doc_id;
const shortName = (n) => n.replace("Индивидуальный предприниматель", "ИП");
// Сумма «набегает» за полсекунды: глаз цепляется за главную цифру. Без анимации — если человек её отключил.
const calm = matchMedia("(prefers-reduced-motion: reduce)");
function countUp(el, minor, opts = { cur: false }, ms = 650) {
  if (!el || calm.matches || !minor) { el?.replaceChildren(fmt(minor, opts)); return; }
  const t0 = performance.now();
  const tick = (t) => {
    const k = Math.min(1, (t - t0) / ms), e = 1 - (1 - k) ** 3;
    el.textContent = fmt(Math.round(minor * e), opts);
    if (k < 1) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}
const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

// Пустое состояние или ошибка: что случилось, что это значит и что можно сделать.
function emptyView(title, text, action, kind = "") {
  return h("div", { class: `empty${kind ? ` ${kind}` : ""}` },
    h("strong", {}, title),
    text ? h("p", {}, text) : null,
    action ? h("button", { type: "button", class: "btn-outline", onclick: action[1] }, action[0]) : null);
}

// ---------- главная ----------

async function renderHome() {
  const cid = state.client;
  renderAttention();
  const [acc, docs, up] = await Promise.allSettled([json(`/api/accounts?client_id=${cid}`), json(`/api/documents?client_id=${cid}`),
    json(`/api/upcoming?client_id=${cid}`)]);
  if (cid !== state.client) return;

  const box = $("#accounts");
  if (acc.status === "rejected") {
    $("#total").textContent = "—";
    box.replaceChildren(h("div", { class: "acc-error", role: "alert" }, bankError("загрузить остатки", acc.reason),
      h("button", { type: "button", class: "btn-outline", onclick: renderHome }, "Обновить")));
  } else {
    const rows = acc.value.accounts;
    state.accRows = rows;
    const broken = rows.some((a) => a.balance == null);
    const num = h("span", { class: "total-num" });
    $("#total").replaceChildren(...(rows.length && !broken ? [num, " ", h("small", {}, "BYN")]
      : [h("span", { class: "total-na" }, rows.length ? "Часть остатков не пришла" : "Счетов нет")]));
    if (rows.length && !broken) {
      if (state.totalShown === acc.value.total) num.textContent = fmt(acc.value.total, { cur: false });
      else countUp(num, acc.value.total, { cur: false }, 900);
      state.totalShown = acc.value.total;
    }
    box.replaceChildren(...rows.map((a) => h("div", { class: "acc" },
      h("span", { class: "acc-name" }, `Расчётный счёт ${tail(a.account)}`),
      a.balance == null
        ? h("span", { class: "acc-bal na" }, "Банк не прислал остаток", h("button", { type: "button", class: "mini-btn", onclick: renderHome }, "Обновить"))
        : h("span", { class: "acc-bal" }, fmt(a.balance, { cur: false }), " ", h("small", {}, a.currency || "BYN")),
      h("button", { type: "button", class: "acc-copy", "aria-label": `Скопировать номер счёта ${iban(a.account)}`, onclick: () => copyIban(a.account) },
        h("span", { class: "acc-num" }, iban(a.account)), h("span", { class: "acc-copy-l" }, "Скопировать")))));
  }

  if (acc.status === "fulfilled" && acc.value.client) {
    const c = acc.value.client;
    $("#org-meta").textContent = `УНП ${c.unp}`;
  }
  if (docs.status === "fulfilled") {
    state.docs = docs.value.documents;
    renderOps();
    if (!calUser) calWeek = null;   // пока человек сам не листал, показываю неделю с последним платежом
    renderCalendar();
    renderMonth();
  } else {
    $("#ops").replaceChildren(emptyView("Платежи не загрузились", bankError("загрузить платежи", docs.reason), ["Попробовать ещё раз", renderHome], "err"));
    $("#cal").replaceChildren(h("p", { class: "muted small-p" }, "Календарь появится, когда банк пришлёт документы."));
    $("#month").replaceChildren();
  }
  renderUpcoming(up.status === "fulfilled" ? up.value : null);
  renderAttention();
}

// «Впереди»: личный календарь — платежи из банка, их ритм и налоговые сроки. Пусто не бывает:
// если платежей впереди нет, честно пишем это и показываем ближайший срок.
function renderUpcoming(u) {
  const box = $("#upcoming");
  if (!u) { box.replaceChildren(h("p", { class: "muted small-p" }, "Не удалось получить данные. Спросите Давера в чате.")); return; }
  state.upcoming = u;
  const rows = [...u.items, ...u.taxes].slice(0, 4);
  const lead = u.items.length
    ? `${plural(u.items.length, "платёж", "платежа", "платежей")} в банке ждут исполнения или подписи`
    : "Запланированных платежей в банке нет. Ближайшее — налоговые сроки";
  box.replaceChildren(h("p", { class: "up-lead" }, lead), agendaView(rows),
    h("button", { type: "button", class: "link-btn", onclick: () => send("Когда будет следующий платёж?") }, "Спросить Давера подробнее"));
  greet();
}

// Приветствие на карточке Давера: по имени и по времени суток, а под ним — одна фраза о том, что важно сегодня.
function greet() {
  const hNow = Number((state.health?.demo_now || new Date().toISOString()).slice(11, 13));
  const part = hNow < 5 ? "Доброй ночи" : hNow < 12 ? "Доброе утро" : hNow < 18 ? "Добрый день" : "Добрый вечер";
  $("#daver-h").textContent = state.firstName ? `${part}, ${state.firstName}` : `${part}!`;
  const u = state.upcoming;
  const first = u && [...u.items, ...u.taxes][0];
  let line = "Спросите что угодно про счёт, платежи или налоги — голосом или текстом.";
  if (first) {
    const d = new Date(first.date + "T12:00:00");
    const when = `${d.getDate()} ${MONTH_GEN[d.getMonth()]}`;
    const nUns = u.items.filter((x) => x.kind === "unsigned").length;
    line = first.kind === "unsigned" ? (nUns > 1 ? `${plural(nUns, "черновик", "черновика", "черновиков")} ждут вашей подписи. Подсказать, что с ними делать?`
      : `Черновик для ${first.title} ждёт вашей подписи. Подсказать, что с ним делать?`)
      : first.kind === "accepted" ? `Ближайшее списание — ${fmt(first.amount)}, ${first.title}. Остальное спросите у меня.`
      : `Ближайший срок — ${when}: ${first.title[0].toLowerCase() + first.title.slice(1)}. Остальное спросите у меня.`;
  }
  $(".daver-lead").textContent = line;
  // В боковом меню на компьютере — то же самое коротко: одно ближайшее событие и вход в разговор о нём.
  const note = $("#side-note");
  if (first) {
    const d = new Date(first.date + "T12:00:00");
    note.replaceChildren(h("span", { class: "sn-k" }, { tax: "Ближайший срок", unsigned: "Ждёт вашей подписи", estimate: "Ожидается платёж" }[first.kind] || "Ближайшее списание"),
      h("span", { class: "sn-d" }, `${d.getDate()} ${MONTH_GEN[d.getMonth()]}`, first.in ? h("small", {}, ` · ${first.in}`) : null),
      h("span", { class: "sn-t" }, first.amount ? `${first.title}, ${fmt(first.amount)}` : first.title),
      h("span", { class: "sn-a" }, "Спросить Давера"));
    note.onclick = () => send("Когда будет следующий платёж?");
    note.hidden = false;
  } else note.hidden = true;
}
const MONTH_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];

// ---------- виджеты главной ----------

const today = () => (state.health?.demo_now || new Date().toISOString()).slice(0, 10);
const isoDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const MONTH_IN = ["январе", "феврале", "марте", "апреле", "мае", "июне", "июле", "августе", "сентябре", "октябре", "ноябре", "декабре"];
const MONTH_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const paid = () => state.docs.filter((d) => ["sent", "done"].includes(docGroup(d)));

// Аватар контрагента: первая буква названия; спокойные оттенки, цвет закреплён за именем.
const AV = [["#E6EEEC", "#174B4C"], ["#F3EDE2", "#6E5428"], ["#E9EDF0", "#33485A"], ["#EDEBE6", "#4F4A3F"], ["#E3ECE8", "#2B5A49"]];
function avatar(name) {
  const n = (name || "?").replace(/^(ООО|ОАО|ЗАО|ИП|ЧУП|УП)\s+/, "").replace(/[«»"']/g, "").trim() || "?";
  let x = 0;
  for (const ch of n) x = (x * 31 + ch.charCodeAt(0)) % 9973;
  const [bg, fg] = AV[x % AV.length];
  return h("span", { class: "av", "aria-hidden": "true", style: `background:${bg};color:${fg}` }, n[0].toUpperCase());
}

let opsFilter = "all";
document.querySelectorAll("#ops-seg button").forEach((b) => (b.onclick = () => {
  opsFilter = b.dataset.f;
  document.querySelectorAll("#ops-seg button").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
  renderOps();
}));
function renderOps() {
  const m = today().slice(0, 7);
  $("#ops-period").textContent = `${MONTH_NOM[Number(m.slice(5, 7)) - 1]} ${m.slice(0, 4)}`;
  if (opsFilter === "in") {
    $("#ops").replaceChildren(emptyView("Поступлений нет в данных банка",
      "Банк передаёт Даверу только ваши платёжные поручения. Входящие деньги здесь появятся, когда банк откроет их в API.", null));
    return;
  }
  const ops = paid().sort(byDate).slice(0, 6);
  $("#ops").replaceChildren(...(ops.length ? ops.map(opRow)
    : [emptyView("Платежей пока нет", "Когда вы отправите платёж, он появится здесь.", ["Создать платёж с Давером", () => send("Перевести деньги")])]));
}

// Платёжный календарь: неделя, в каждый день — сколько ушло. Сегодня выделено, черновики отмечены.
let calWeek = null, calUser = false;   // 0 — эта неделя, -1 — прошлая; при первом показе — ближайшая неделя с платежами
function renderCalendar() {
  if (calWeek === null) {
    calWeek = 0;
    const last = paid().sort(byDate)[0];
    if (last?.date) {
      const t0 = new Date(today() + "T12:00:00"), l0 = new Date(last.date + "T12:00:00");
      const mon = (d) => { const m = new Date(d); m.setDate(d.getDate() - ((d.getDay() + 6) % 7)); return m; };
      calWeek = -Math.max(0, Math.round((mon(t0) - mon(l0)) / (7 * 864e5)));
    }
  }
  const t = new Date(today() + "T12:00:00");
  const monday = new Date(t);
  monday.setDate(t.getDate() - ((t.getDay() + 6) % 7) + calWeek * 7);
  const DOW = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
  const days = [...Array(7)].map((_, i) => { const d = new Date(monday); d.setDate(monday.getDate() + i); return d; });
  const strip = days.map((d, i) => {
    const iso = isoDay(d);
    const out = paid().filter((x) => x.date === iso);
    const drafts = state.docs.filter((x) => x.date === iso && docGroup(x) === "draft");
    const sum = out.reduce((a, x) => a + x.amount, 0);
    const label = `${DOW[i]}, ${dayLong(iso)}: ${out.length ? `ушло ${fmt(sum)}` : "платежей нет"}${drafts.length ? `, черновиков: ${drafts.length}` : ""}`;
    return h("button", { type: "button", class: `day${iso === today() ? " today" : ""}${out.length ? " has" : ""}`, "aria-label": label,
      onclick: () => out.length || drafts.length ? send(`Найди платежи за ${dayLong(iso)}`) : toast(`${dayLong(iso)}: платежей нет`) },
      h("span", { class: "dow" }, DOW[i]), h("span", { class: "dnum" }, String(d.getDate())),
      h("span", { class: "dsum" }, out.length ? shortSum(sum) : drafts.length ? "черновик" : "—"));
  });
  const week = paid().filter((x) => x.date >= isoDay(days[0]) && x.date <= isoDay(days[6]));
  const wsum = week.reduce((a, x) => a + x.amount, 0);
  const which = calWeek === 0 ? "На этой неделе" : calWeek === -1 ? "На прошлой неделе" : "За эту неделю";
  const arrow = (dir, label, path) => h("button", { type: "button", "aria-label": label, disabled: dir > 0 && calWeek >= 0,
    onclick: () => { calWeek += dir; calUser = true; renderCalendar(); }, html: icon(path, 18) });
  $("#cal-nav").replaceChildren(arrow(-1, "Предыдущая неделя", "back"), arrow(1, "Следующая неделя", "next"));
  $("#cal-range").textContent = `${dayLong(isoDay(days[0]))} — ${dayLong(isoDay(days[6]))}`;
  $("#cal").replaceChildren(h("div", { class: "week" }, ...strip),
    h("p", { class: "cal-foot" }, week.length ? `${which} ушло ${fmt(wsum)} · ${plural(week.length, "платёж", "платежа", "платежей")}` : `${which} платежей не было`));
}
function shortSum(minor) {
  const r = minor / 100;
  return r >= 1000 ? `${(r / 1000).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} тыс` : Math.round(r).toLocaleString("ru-RU");
}

// Месяц в цифрах: сколько ушло и кому больше всего. Полоски — доля в расходах месяца.
function renderMonth() {
  const m = today().slice(0, 7);
  const mon = paid().filter((x) => (x.date || "").startsWith(m));
  const total = mon.reduce((a, x) => a + x.amount, 0);
  $("#month-h").textContent = `${MONTH_NOM[Number(m.slice(5, 7)) - 1]} в цифрах`;
  if (!mon.length) { $("#month").replaceChildren(h("p", { class: "muted small-p" }, "В этом месяце платежей ещё не было.")); return; }
  const by = new Map();
  for (const x of mon) by.set(x.contragent, (by.get(x.contragent) || 0) + x.amount);
  const top = [...by.entries()].sort((a, b) => b[1] - a[1]).slice(0, 4);
  $("#month").replaceChildren(
    h("div", { class: "m-total" }, h("span", { class: "muted" }, "Ушло"), h("b", {}, fmt(total, { cur: false }), " ", h("small", {}, "BYN")),
      h("span", { class: "muted" }, plural(mon.length, "платёж", "платежа", "платежей"))),
    h("ul", { class: "bars" }, top.map(([name, v]) => h("li", {},
      h("span", { class: "bar-row" }, avatar(name), h("span", { class: "bar-name" }, name), h("b", {}, fmt(v, { cur: false }))),
      h("span", { class: "mbar", "aria-hidden": "true" }, h("i", { style: `width:${Math.max(4, Math.round(v / top[0][1] * 100))}%` }))))),
    h("button", { type: "button", class: "link-btn", onclick: () => send("Хватит ли мне денег до конца месяца?") }, "Хватит ли денег до конца месяца?"));
}

// Карточки «Давер умеет»: значок, название и одно действие.
const PROMO = [
  { t: "Повторить платёж", s: "Найдёт прошлый, сверит реквизиты и подготовит копию", q: "Повтори последний платёж Альфе", k: "coins" },
  { t: "Найти платёж", s: "Скажет, когда и сколько платили, и покажет документ", q: "Найди мой последний платёж поставщику", k: "search" },
  { t: "Хватит ли денег", s: "Посчитает остаток до конца месяца и честно скажет, где оценка", q: "Хватит ли мне денег до конца месяца?", k: "chart" },
];
const PROMO_IC = { coins: "repeat", search: "search", chart: "calendar" };
function renderPromo() {
  $("#promo").replaceChildren(...PROMO.map((p) => h("button", { type: "button", class: `promo-card k-${p.k}`, onclick: () => send(p.q) },
    h("span", { class: "promo-ic", "aria-hidden": "true", html: icon(PROMO_IC[p.k], 22) }),
    h("span", { class: "promo-t" }, p.t), h("span", { class: "promo-s" }, p.s))));
}

// Что написать Даверу, чтобы повторить платёж: последний — коротко, старый — со всеми данными.
function repeatText(d) {
  const latest = state.docs.filter((x) => x.contragent === d.contragent && ["sent", "done"].includes(docGroup(x))).sort(byDate)[0];
  if (!latest || latest.doc_id === d.doc_id) return `Повтори последний платёж ${d.contragent}`;
  return `Заплати ${d.contragent} ${plainSum(d.amount)} BYN, назначение: ${d.purpose}`;
}
// Строка платежа: вся строка открывает документ, «Повторить» — отдельная кнопка рядом, не внутри.
function opRow(d) {
  return h("div", { class: "op" },
    h("button", { type: "button", class: "op-open", onclick: () => openDoc(d.doc_id) },
      avatar(d.contragent),
      h("span", { class: "op-main" }, h("strong", {}, d.contragent || "—"), h("small", {}, `${dayLong(d.date)} · ${d.purpose || ""}`)),
      h("span", { class: "op-side" }, h("b", {}, "−" + fmt(d.amount, { cur: false })), chip(docStatus(d)))),
    h("button", { type: "button", class: "op-rep", "aria-label": `Повторить платёж: ${d.contragent}, ${fmt(d.amount)}`, onclick: () => send(repeatText(d)) },
      h("span", { "aria-hidden": "true", html: icon("repeat", 22) }),
      h("span", { class: "rep-t" }, "Повторить")));
}
async function copyIban(acc) {
  try { await navigator.clipboard.writeText(acc); toast(`Номер счёта ${tail(acc)} скопирован`); } catch { toast(iban(acc)); }
}

// Что ждёт решения пользователя — видно сразу на главной.
function renderAttention() {
  const open = [...state.pend.values()].filter((p) => p.state === "awaiting" || p.state === "otp");
  const items = open.map((p) => h("div", { class: "attn" },
    h("span", { class: "attn-text" }, chip(p.state === "otp" ? ST.code : ST.wait),
      h("strong", {}, h("span", { class: "nw" }, fmt(p.amount)), " ", h("span", { class: "nw" }, `→ ${p.contragent}`))),
    h("button", { type: "button", class: "btn-main", onclick: () => openPending(p.pid) }, p.state === "otp" ? "Ввести код" : "Проверить")));
  // Неподписанные документы в банке: спокойно, без тревоги — без подписи они просто не уйдут.
  const unsigned = state.docs.filter((d) => docGroup(d) === "draft" && !pendingFor(d.doc_id));
  if (unsigned.length) {
    const one = unsigned.length === 1;
    items.push(h("div", { class: "attn calm" },
      h("span", { class: "attn-text" },
        h("strong", {}, `${plural(unsigned.length, "документ", "документа", "документов")} без подписи`),
        h("span", { class: "attn-sub" }, `Банк не исполнит ${one ? "его" : "их"} без вашей подписи. Если платёж не нужен, ничего делать не надо.`)),
      h("button", { type: "button", class: "btn-outline", onclick: () => { setDocFilter("draft"); go("docs"); } }, "Показать")));
  }
  $("#attention").replaceChildren(...items);
}
function openPending(pid) {
  go("chat", { focus: false });
  setTimeout(() => {
    const card = orderCard(pid);
    if (!card) return;
    showDraft(card);
    card.querySelector(".order-btns .btn-main")?.focus({ preventScroll: true });
  }, 60);
}

// ---------- документы ----------

function setDocFilter(f) {
  state.docFilter = f;
  document.querySelectorAll("#doc-filters button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.f === f)));
}
document.querySelectorAll("#doc-filters button").forEach((b) => (b.onclick = () => { setDocFilter(b.dataset.f); renderDocs(); }));

function openDoc(id) {
  state.focus = id;
  setDocFilter("all");
  go("docs");
}

async function renderDocs() {
  const box = $("#docs");
  try {
    const d = await json(`/api/documents?client_id=${state.client}`);
    state.docs = d.documents;
  } catch (e) {
    document.querySelectorAll("#doc-filters .count").forEach((c) => c.remove());
    box.replaceChildren(emptyView("Документы не загрузились", bankError("загрузить документы", e), ["Попробовать ещё раз", renderDocs], "err"));
    return;
  }
  const counts = { all: state.docs.length };
  for (const x of state.docs) counts[docGroup(x)] = (counts[docGroup(x)] || 0) + 1;
  document.querySelectorAll("#doc-filters button").forEach((b) => {
    if (!b.dataset.label) b.dataset.label = b.textContent;
    b.replaceChildren(h("span", {}, b.dataset.label), h("span", { class: "count" }, String(counts[b.dataset.f] || 0)));
  });
  const list = state.docs.filter((x) => state.docFilter === "all" || docGroup(x) === state.docFilter).sort(byDate);
  if (!list.length) {
    const t = {
      draft: ["Черновиков нет", "Пока вы не подпишете платёж, он лежит здесь."],
      sent: ["Нет платежей в пути", "Здесь появятся платежи, которые банк принял, но ещё не исполнил."],
      done: ["Исполненных платежей нет", "Здесь появятся платежи, по которым деньги уже ушли."],
      fail: ["Неотправленных платежей нет", "Если банк отклонит платёж, он появится здесь с причиной."],
    }[state.docFilter] || ["Документов нет", ""];
    box.replaceChildren(emptyView(t[0], t[1], ["Создать платёж с Давером", () => send("Перевести деньги")]));
    return;
  }
  const out = [];
  let day = null;
  for (const x of list) {
    if (x.date !== day) { day = x.date; out.push(h("h2", { class: "date-chip" }, x.date ? dayLong(x.date) : "Без даты")); }
    const p = pendingFor(x.doc_id);
    const mark = x.by_agent ? h("p", { class: "agent-mark" },
      x.signed_at ? `Подготовил Давер, вы подписали кодом из SMS в ${x.signed_at.slice(11, 16)}`
        : p ? "Подготовил Давер. Ждёт вашего решения в чате" : "Подготовил Давер. Не подписан, деньги не спишутся") : null;
    out.push(h("article", { class: `doc${x.doc_id === state.focus ? " hl" : ""}`, id: `doc-${x.doc_id}` },
      h("div", { class: "doc-top" }, chip(docStatus(x)), h("span", { class: "doc-amt" }, fmt(x.amount, { cur: false }), " ", h("small", {}, "BYN"))),
      h("strong", { class: "doc-who" }, x.contragent || "—"),
      h("span", { class: "doc-purpose" }, x.purpose || ""),
      h("span", { class: "doc-meta" }, `Платёжное поручение № ${x.number || "—"} · в банке: «${x.status_name}»${x.status_note ? ` · ${x.status_note}` : ""}`),
      mark,
      p ? h("button", { type: "button", class: "btn-outline", onclick: () => openPending(p.pid) }, "Открыть в чате") : null));
  }
  box.replaceChildren(...out);
  const f = state.focus && document.getElementById(`doc-${state.focus}`);
  if (f) box.scrollTop += f.getBoundingClientRect().top - box.getBoundingClientRect().top - 40;
}

// ---------- журнал ----------

$("#audit-kind").onchange = (e) => { state.auditKind = e.target.value; renderAudit(); };
async function renderAudit() {
  const box = $("#audit");
  let d;
  try {
    d = await json(`/api/audit?client_id=${state.client}&limit=300${state.auditKind ? `&kind=${state.auditKind}` : ""}`);
  } catch {
    box.replaceChildren(emptyView("Журнал не загрузился", "Сервис Давера не ответил. Записи не потерялись, попробуйте ещё раз.", ["Попробовать ещё раз", renderAudit], "err"));
    return;
  }
  const sel = $("#audit-kind");
  if (sel.options.length <= 1) for (const [k, t] of Object.entries(d.kinds)) sel.append(h("option", { value: k }, t));
  const rows = d.events.map((e) => {
    const data = e.data || {};
    const body = [];
    if (e.kind === "api_call") body.push(`${e.method} ${e.path} → ${e.status_code}, ${e.duration_ms} мс`);
    const bits = [];
    if (data.text) bits.push(`«${data.text}»`);
    if (data.amount) bits.push(`${data.amount} BYN`);
    if (data.contragent) bits.push(data.contragent);
    if (data.doc_id) bits.push(`документ ${data.doc_id}`);
    if (data.channel) bits.push(`через: ${data.channel}`);
    if (data.said) bits.push(`ответ клиента: «${data.said}»`);
    if (data.hash) bits.push(`отпечаток ${data.hash}`);
    if (data.hash_match === true) bits.push("отпечаток совпал с документом банка");
    if (e.kind === "error" && e.status_code) bits.push(`банк ответил ошибкой ${e.status_code}`);
    if (e.kind === "error" && data.step) bits.push(`шаг «${data.step}»`);
    if (data.problem) bits.push(data.problem);
    if (data.question) bits.push(`вопрос: «${data.question}»`);
    if (bits.length) body.push(bits.join(" · "));
    if (e.request_id) body.push(h("code", {}, `X-Request-ID ${e.request_id}`));
    // Текст банка вроде «таймаут при обращении к АБС» — только под «подробнее».
    if (data.message) body.push(rawDetails([data.message], e.status_code ? "Сообщение банка" : "Подробности"));
    return h("div", { class: "ev", "data-k": e.kind },
      h("div", { class: "ev-top" }, h("span", { class: "ev-time" }, (e.ts || "").slice(11, 19)), h("span", { class: "ev-title" }, e.title)),
      body.length ? h("div", { class: "ev-body" }, ...body.flatMap((b, i) => (i ? [h("br"), b] : [b]))) : null);
  });
  box.replaceChildren(...(rows.length ? rows
    : [state.auditKind ? emptyView("Таких событий нет", "Выберите другой тип или покажите все.", ["Показать все события", () => { sel.value = ""; state.auditKind = ""; renderAudit(); }])
      : emptyView("Журнал пока пуст", "Здесь появится каждое действие Давера: запросы к банку, ваши решения и подписи.", ["Спросить Давера", () => go("chat")])]));
}

// ---------- чат ----------

const messages = $("#messages");
function scrollDown() { messages.scrollTop = messages.scrollHeight; }
// Прокрутка внутри ленты чата, а не всей страницы: шапка чата остаётся на месте и ничего не перекрывает.
function scrollToEl(el, pad = 12) {
  if (!el) return;
  messages.scrollTop += el.getBoundingClientRect().top - messages.getBoundingClientRect().top - pad;
}
// Черновик показываем вместе с вопросом, на который он отвечает: сообщение пользователя сверху, под ним карточка.
function showDraft(card) {
  const a = card.closest("#messages > .a");
  const u = a?.previousElementSibling;
  scrollToEl(u?.classList.contains("u") && card.getBoundingClientRect().top - u.getBoundingClientRect().top < messages.clientHeight / 2 ? u : card);
}
// Ответ со сбоем: раскрытый блок длинный, поэтому показываем начало ответа, а не конец ленты.
const showAnswer = showDraft;
function userMsg(text, viaVoice) {
  messages.append(h("div", { class: `u${viaVoice ? " voice" : ""}` }, viaVoice ? h("span", { class: "u-voice" }, "голосом") : null, text));
  scrollDown();
}
function agentMsg() { const el = h("div", { class: "a" }); messages.append(el); return el; }
function say(el, text, err) { el.append(h("div", { class: `bubble${err ? " err" : ""}`, html: richText(text) })); scrollDown(); }

// Строка состояния под именем Давера: всегда говорит, что сейчас происходит.
function setStatus(text, s = "idle") {
  const el = $("#chat-status");
  el.textContent = text;
  el.dataset.s = s;
}
function setCount(el, n, label) {
  el.hidden = !n;
  el.textContent = n ? String(n) : "";
  if (n) el.setAttribute("aria-label", label); else el.removeAttribute("aria-label");
}
function paintCounts() {
  const open = [...state.pend.values()].filter((p) => p.state === "awaiting" || p.state === "otp").length;
  setCount($("#chat-count"), open, open === 1 ? "1 платёж ждёт вашего решения" : `${plural(open, "платёж", "платежа", "платежей")} ждут вашего решения`);
  setCount($("#docs-count"), state.newDocs, plural(state.newDocs, "новый документ", "новых документа", "новых документов"));
}
function settleStatus() {
  const open = [...state.pend.values()].find((p) => p.state === "awaiting" || p.state === "otp");
  if (open) setStatus(open.state === "otp" ? "Ждёт код из SMS, чтобы отправить платёж" : "Ждёт вашего решения по платежу", "wait");
  else setStatus("Готов помочь");
  paintCounts();
  if (state.screen === "home") renderAttention();
}

// «Как я это получил»: один свёрнутый блок под ответом. Пока Давер работает, в строке виден текущий шаг;
// внутри — шаги, факты из банка, допущения и чего нет в данных. При сбое блок раскрыт и помечен.
function traceView() {
  const t = {
    ol: h("ol", { class: "steps" }),
    text: h("span", { class: "trace-text" }, "Начинаю"),
    flag: h("span", { class: "trace-flag" }),
    count: h("span", { class: "trace-c" }),
    total: 0, steps: 0,
  };
  t.stepsH = h("h4", { hidden: true }, "Что я сделал");
  t.body = h("div", { class: "trace-body" }, t.stepsH, t.ol);
  t.el = h("details", { class: "trace", "data-s": "running" },
    h("summary", {}, h("span", { class: "trace-dot", "aria-hidden": "true" }), t.text, t.flag, t.count, h("span", { class: "more" }, "подробнее")), t.body);
  return t;
}
function traceStep(t, ev) {
  let li = t.ol.querySelector(`li[data-i="${ev.idx}"]`);
  if (!li) { li = h("li", { "data-i": ev.idx }); t.ol.append(li); }
  li.dataset.s = ev.status;
  li.replaceChildren(...humanNodes(ev.summary && ev.status !== "running" ? ev.summary : ev.title));
  if (ev.status === "running") {
    const n = t.total ? ` · шаг ${ev.idx} из ${t.total}` : "";
    t.text.textContent = `${ev.title}${n}`;
    setStatus(`${ev.title}…`, "busy");
  }
}
function traceFinish(t) {
  if (!t || t.el.dataset.s !== "running") return;
  t.ol.querySelectorAll('li[data-s="pending"]').forEach((li) => li.remove());
  const lis = [...t.ol.children];
  const err = lis.find((li) => li.dataset.s === "error");
  const stop = lis.find((li) => li.dataset.s === "stopped");
  t.steps = lis.filter((li) => li.dataset.s !== "skipped").length;
  t.el.dataset.s = err ? "error" : stop ? "stopped" : "done";
  t.text.textContent = "Как я это получил";
  t.hasError = !!err;
  if (err) { t.flag.textContent = "был сбой банка"; t.el.open = true; }
  traceCount(t, {});
}
function traceCount(t, { f = [], a = [], g = [] }) {
  const c = [];
  if (t.steps) c.push(plural(t.steps, "шаг", "шага", "шагов"));
  if (f.length) c.push(t.kb ? plural(f.length, "запись", "записи", "записей") + " справочника" : plural(f.length, "факт", "факта", "фактов") + " из банка");
  if (a.length) c.push(plural(a.length, "допущение", "допущения", "допущений"));
  if (g.length) c.push(`чего нет в данных: ${g.length}`);
  t.count.textContent = c.join(" · ");
}
// Добавляет в блок основание ответа. Если шагов не было, создаёт блок только с основанием.
function traceBasis(t, ev, sources = []) {
  const f = ev.facts || [], a = ev.assumptions || [], g = ev.gaps || [];
  if (!t) {
    if (!f.length && !a.length && !g.length && !sources.length) return null;
    t = traceView();
    traceFinish(t);
  }
  t.stepsH.hidden = !t.steps;
  if (!t.steps) t.ol.hidden = true;
  const li = (x, sub) => h("li", {}, ...humanNodes(x), sub ? h("span", { class: "src" }, ...humanNodes(sub)) : null);
  t.kb = ev.kind === "general";
  if (f.length) t.body.append(h("h4", {}, t.kb ? "Записи справочника" : "Факты из банка"), h("ul", {}, f.map((x) => li(x.text, `Источник: ${x.source}`))));
  if (a.length) t.body.append(h("h4", { class: "est" }, "Допущения: это оценка, не факт"), h("ul", {}, a.map((x) => li(x.text, `Чем рискованно: ${x.risk}`))));
  if (g.length) t.body.append(h("h4", { class: "gap" }, t.kb ? "Чего не хватает" : "Чего нет в данных банка"), h("ul", {}, g.map((x) => li(x.text, x.impact))));
  if (sources.length) t.body.append(h("h4", {}, "Источник"), ...sources.map((s) => h("p", { class: "src" }, ...humanNodes(s))));
  if (!t.steps && !t.body.querySelector("ul, p")) { t.el.remove(); return null; }
  traceCount(t, { f, a, g });
  t.used = true;
  return t.el;
}

function countEl(minor) { const el = h("span", { class: "num" }); countUp(el, minor); return el; }

function paymentView(p) {
  return h("div", { class: "found" },
    h("div", { class: "doc-top" }, chip(docStatus(p)), h("span", { class: "found-amt" }, countEl(p.amount), " ", h("small", {}, "BYN"))),
    h("strong", {}, p.contragent),
    h("span", { class: "found-sub" }, `${dayLong(p.date)} · ${p.purpose}`),
    h("span", { class: "found-meta" }, `Платёжное поручение № ${p.number}`),
    h("button", { type: "button", class: "btn-outline", onclick: () => openDoc(p.doc_id) }, "Показать в документах"));
}

function blockView(b, ev) {
  if (b.kind === "payment" && b.payment) return paymentView(b.payment);
  if (b.kind === "agenda") return b.rows.length ? agendaView(b.rows) : null;
  if (b.kind === "counterparties") {
    return h("div", { class: "cps" }, b.items.map((c) => h("div", { class: "cp" },
      avatar(c.name),
      h("div", { class: "cp-main" },
        h("strong", {}, c.name),
        h("span", { class: "cp-sub" }, [c.unp ? `УНП ${c.unp}` : "УНП не указан",
          c.paid ? `${plural(c.paid, "платёж", "платежа", "платежей")}, последний ${c.last}` : "платежей не было"].join(" · ")),
        h("span", { class: `cp-dir${c.in_directory ? "" : " no"}` }, c.in_directory ? "В справочнике банка" : "Нет в справочнике банка")),
      h("div", { class: "cp-acts" },
        c.paid ? h("button", { type: "button", class: "act", onclick: () => send(`Найди мой последний платёж ${c.name}`) }, "Последний платёж") : null,
        c.paid ? h("button", { type: "button", class: "act", onclick: () => send(`Повтори последний платёж ${c.short}`) }, "Повторить") : null))));
  }
  if (b.kind === "table") {
    const hasPay = (ev.blocks || []).some((x) => x.kind === "payment");
    if (hasPay && b.rows.length < 2) return null;
    const title = hasPay ? h("h4", {}, `Все платежи за период: ${b.rows.length}`) : null;
    const iSum = b.head.findIndex((c) => /Сумма/.test(c));
    if (iSum < 0) return h("div", { class: "table" }, title, b.rows.map((r) => h("div", { class: "row" }, h("span", {}, r.cells[0], h("small", {}, r.cells.slice(1).join(" · "))))));
    return h("div", { class: "table" }, title, b.rows.map((r) => h("div", { class: "row" },
      h("span", {}, r.cells[1], h("small", {}, `${r.cells[0]} · ${r.cells[3] || ""}`)), h("b", {}, r.cells[iSum]))));
  }
  if (b.kind === "calc") {
    return h("div", { class: "calc" }, b.rows.map((r) => h("div", { class: "calc-row", "data-k": r.kind },
      h("span", {}, r.label, r.kind === "fact" ? h("span", { class: "kind fact" }, "факт") : r.kind === "assumption" ? h("span", { class: "kind est" }, "оценка") : null),
      h("b", {}, r.value))));
  }
  return null;
}

function actionsView(list, { why, retry } = {}) {
  const box = h("div", { class: "actions" });
  if (retry) box.append(h("button", { type: "button", class: "act main", onclick: () => send(retry) }, "Повторить запрос"));
  for (const a of (list || []).filter((x) => !/^почему/i.test(x.label) && !(retry && /^повторить запрос/i.test(x.label)))) {
    box.append(h("button", { type: "button", class: "act", onclick: () => (a.go ? openScreen(a) : send(a.send || a.label)) }, a.label));
  }
  if (why) box.append(h("button", { type: "button", class: "act why", onclick: () => send("Почему ты так решил?") }, "Почему так?"));
  return box.children.length ? box : null;
}

function openScreen(a) {
  go(a.go);
  if (a.go === "docs" && a.filter) setTimeout(() => setDocFilter(a.filter), 50);
}

// Ближайшие платежи и сроки: дата крупно, что это и чей это факт. Тот же вид в чате и на главной.
const AGENDA_TAG = { accepted: ["Спишется", "fact"], unsigned: ["Без подписи", "wait"], estimate: ["Оценка", "est"], tax: ["Срок", "tax"] };
const MON_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
function agendaRow(x, i = 0) {
  const d = new Date(x.date + "T12:00:00");
  const [tag, k] = AGENDA_TAG[x.kind] || ["", ""];
  return h("li", { class: "ag", "data-k": k, style: `--i:${i}` },
    h("span", { class: "ag-date", "aria-hidden": "true" }, h("b", {}, String(d.getDate())), h("span", {}, MON_SHORT[d.getMonth()])),
    h("span", { class: "ag-main" },
      h("span", { class: "ag-top" }, h("strong", {}, x.title), x.amount ? h("b", { class: "ag-amt" }, fmt(x.amount)) : null),
      h("span", { class: "ag-sub" }, x.sub),
      h("span", { class: "ag-meta" }, h("span", { class: "ag-tag" }, tag), x.in ? ` · ${x.in}` : "")));
}
function agendaView(rows) {
  return h("ol", { class: "agenda" }, rows.map((x, i) => agendaRow(x, i)));
}

// Варианты ответа на «кому был платёж?»: карточки с буквой контрагента, как в списках на главной.
function choiceView(list) {
  const items = (list || []).filter((x) => !/^почему/i.test(x.label));
  if (!items.length) return null;
  return h("div", { class: "choices", role: "group", "aria-label": "Варианты ответа" },
    items.map((a, i) => h("button", { type: "button", class: "choice", style: `--i:${i}`, onclick: (e) => {
      e.currentTarget.closest(".choices").querySelectorAll(".choice").forEach((b) => b.classList.toggle("picked", b === e.currentTarget));
      send(a.send || a.label);
    } }, avatar(a.label), h("span", {}, a.label))),
    h("span", { class: "choices-hint" }, "или напишите название сами"));
}

// Текст ошибки банка в ответе — тем же шаблоном, что и на остальных экранах.
function answerText(text) {
  const m = text.match(/^Не получилось ([^:]+): банк ответил ошибкой (\d{3}) \([^)]*\)\.\s*/);
  if (!m) return text;
  const code = Number(m[2]);
  if (/^Это сбой на стороне банка/.test(text.slice(m[0].length))) return bankError(m[1], code);
  return `Не удалось ${m[1]}: банк вернул ошибку ${code}, это сбой на его стороне. ${text.slice(m[0].length)}`;
}

function answerView(ev, ctx) {
  const wrap = h("div", { class: "a" });
  // Строку «Источник: …» уводим в «Как я это получил».
  const paras = String(ev.text || "").split(/\n{2,}/);
  const sources = paras.filter((p) => /^Источник:/.test(p)).map((p) => p.replace(/^Источник:\s*/, ""));
  const text = humanize(answerText(paras.filter((p) => !/^Источник:/.test(p)).join("\n\n"))).text;
  const failed = ev.error || ctx.trace?.hasError;
  wrap.append(h("div", { class: `bubble${failed ? " err" : ""}`, html: richText(text) }));
  if (ev.clarify?.why) wrap.append(h("p", { class: "why-ask" }, `Зачем спрашиваю: ${ev.clarify.why.charAt(0).toLowerCase()}${ev.clarify.why.slice(1)}`));
  for (const b of ev.blocks || []) { const v = blockView(b, ev); if (v) wrap.append(v); }
  if (ev.kind === "general") wrap.append(generalMeta(ev));
  // У уточняющего вопроса нечего объяснять «как я это получил»: на виду вопрос и варианты ответа.
  if (ev.clarify && !failed) { ctx.trace?.el.remove(); if (ctx.trace) ctx.trace.used = true; }
  else {
    const how = traceBasis(ctx.trace && !ctx.trace.used ? ctx.trace : null, ev, sources);
    if (how) wrap.append(how);
  }
  const acts = ev.clarify?.awaiting === "counterparty" && !failed
    ? choiceView(ev.actions)
    : actionsView(ev.actions, { why: !!ctx.runId, retry: failed && ctx.ask && !ev.pending_id ? ctx.ask : null });
  if (acts) wrap.append(acts);
  const ph = { counterparty: "Например: ООО Альфа", amount: "Например: 500" }[ev.clarify?.awaiting];
  $("#input").placeholder = ph || "Напишите, что сделать со счётом";
  return wrap;
}

// Под ответом на общий вопрос: кто ответил и откуда цифры. Ссылки ведут на первоисточники.
function generalMeta(ev) {
  const src = ev.sources || [];
  const who = ev.model ? `Ответ локальной модели ${ev.model}` : "Ответ из справочника Давера";
  const base = src.length ? `по справочнику, проверено ${src[0].checked}` : "в справочнике записи нет — сверьте с nalog.gov.by";
  const box = h("div", { class: `gen-meta${src.length ? "" : " warn"}` },
    h("span", { class: "gen-line" }, h("span", { "aria-hidden": "true", class: "gen-ico", html: icon("book", 16) }), `${who} · ${base}`));
  if (src.length) {
    const links = [];
    for (const e of src) for (const m of e.source.matchAll(/https?:\/\/[^\s;,]+/g)) {
      const url = m[0].replace(/[).]+$/, "");
      if (!links.some((l) => l.url === url)) links.push({ url, title: e.title });
    }
    box.append(h("details", { class: "gen-src" }, h("summary", {}, `Источники: ${src.length}`),
      h("ul", {}, src.map((e) => h("li", {}, h("b", {}, e.title),
        h("span", {}, ...links.filter((l) => l.title === e.title).map((l) => h("a", { href: l.url, target: "_blank", rel: "noopener noreferrer" }, new URL(l.url).hostname.replace(/^www\./, "")))))))));
  }
  return box;
}

// «Почему так?»: сначала по-человечески, а запросы к банку, X-Request-ID и отпечатки реквизитов —
// в одном свёрнутом блоке внизу, для проверки.
function explainView(ev) {
  const kind = (t) => /Допущ/.test(t) ? "assume" : /не хватило/.test(t) ? "gap" : /пошло не так/.test(t) ? "error" : "";
  const TITLE = { "На чём основан вывод (факты из API)": "На чём основан вывод", "Допущения (не факты)": "Допущения: это оценка, не факт",
    "Подтверждение платежа (журнал аудита)": "Как вы подтверждали платёж" };
  const sec = (title, items, { numbered, open = true, k = "" } = {}) => h("details", { class: "ex", "data-k": k, open },
    h("summary", {}, h("span", {}, title), h("span", { class: "cnt" }, String(items.length)), h("span", { class: "more" }, "показать")),
    h(numbered ? "ol" : "ul", {}, items.map((i) => h("li", {}, ...humanNodes(i)))));
  const main = [], check = [];
  for (const s of ev.sections) {
    if (/данные я получил/i.test(s.title)) { check.push(h("h4", {}, "Запросы к банку"), h("ul", {}, s.items.map((i) => h("li", {}, i)))); continue; }
    if (/журнал аудита/i.test(s.title)) {
      check.push(h("h4", {}, "Записи журнала"), h("ul", {}, s.items.map((i) => h("li", {}, i))));
      main.push(sec(TITLE[s.title], s.items.map((i) => i.replace(/, отпечаток реквизитов \S+/, "").replace(/\s*\(запись № \d+\)/, "")), { k: "" }));
      continue;
    }
    main.push(sec(TITLE[s.title] || s.title, s.items, { numbered: s.numbered, open: !/факты из API/i.test(s.title), k: kind(s.title) }));
  }
  if (check.length) main.push(h("details", { class: "ex check" },
    h("summary", {}, h("span", {}, "Для проверки: запросы к банку и журнал"), h("span", { class: "more" }, "показать")),
    h("div", { class: "check-body" }, ...check)));
  return h("div", { class: "explain" }, h("p", {}, humanize(ev.head).text), ...main);
}

// ---------- карточка платежа: путь из трёх шагов ----------

// Сделанный шаг — в прошедшем времени, текущий и следующие — в повелительном.
const ORDER_STEPS = ["Проверьте реквизиты", "Подтвердите", "Введите код из SMS"];
const ORDER_DONE = ["Реквизиты проверены", "Подтверждено", "Код введён"];
const ORDER_TTL_NOTE = (ttl) => `Если не ответите за ${Math.round(ttl / 60)} мин, платёж не уйдёт: молчание я не считаю согласием.`;

function orderView(ev) {
  const d = ev.draft;
  const p = { pid: ev.pending_id, doc_id: d.doc_id, amount: d.amount, contragent: d.contragent, number: d.number, state: "awaiting", otp: null, left: ev.ttl || 180 };
  state.pend.set(p.pid, p);
  const card = h("section", { class: "order", "data-state": "awaiting", "data-pid": p.pid, "aria-label": `Платёж ${fmt(d.amount)}, получатель ${d.contragent}` });
  const row = (k, v) => [h("dt", {}, k), h("dd", {}, v)];
  p.card = card;
  p.chip = h("span", { class: "chip" });
  p.timer = h("span", { class: "order-timer", "aria-hidden": "true" });
  p.ttl = ev.ttl || 180;
  p.bar = h("span", { class: "order-ring", "aria-hidden": "true", html:
    '<svg viewBox="0 0 20 20" width="18" height="18"><circle cx="10" cy="10" r="8" fill="none" stroke-width="2.4" class="ring-bg"/><circle cx="10" cy="10" r="8" fill="none" stroke-width="2.4" class="ring-fg" pathLength="100"/></svg>' });
  p.stepper = h("ol", { class: "stepper", "aria-label": "Как отправить платёж" },
    ORDER_STEPS.map((t, i) => h("li", {}, h("b", {}, String(i + 1)), h("span", {}, t))));
  p.btns = h("div", { class: "order-btns" });
  p.note = h("div", { class: "order-note", role: "status" });
  p.body = h("div", { class: "order-body" },
    h("dl", { class: "req" },
      row("Получатель", `${d.contragent}, УНП ${d.unp || "—"}`),
      row("Счёт получателя", iban(d.contragent_account)),
      row("Банк получателя", `${d.bank_name || "—"}, БИК ${d.bic || "—"}`),
      row("Назначение", d.purpose),
      row("Спишем со счёта", iban(d.customer_account)),
      row("Останется", d.balance_after != null ? fmt(d.balance_after) : "—"),
      row("Реквизиты взяты", { "справочник": "из справочника банка", "форма": "введены вами в форме", "карточка": "перевод на карточку",
        "ЕРИП": `ЕРИП · ${d.erip?.field || ""} ${d.erip?.value || ""}`, "свой счёт": "ваш счёт в этом банке" }[d.account_from] || "из прошлого платежа")),
    ...(ev.warnings || []).map((w) => h("p", { class: "warn" }, h("strong", {}, "Проверьте: "), humanize(w).text)));
  card.append(
    h("div", { class: "order-head" }, p.chip, h("span", { class: "order-clock" }, p.bar, p.timer)),
    p.stepper,
    h("div", { class: "order-sum" },
      h("span", { class: "order-amt" }, countEl(d.amount), " ", h("small", {}, "BYN")),
      h("span", { class: "order-to" }, d.contragent)),
    p.body, p.btns, p.note);
  p.ttlNote = ORDER_TTL_NOTE(p.left);
  setOrder(p, "awaiting");
  p.iv = setInterval(() => {
    if (p.state !== "awaiting") return;
    p.left -= 1;
    p.timer.textContent = `осталось ${mmss(Math.max(0, p.left))}`;
    p.bar.querySelector(".ring-fg").style.strokeDashoffset = String(100 - (Math.max(0, p.left) / p.ttl) * 100);
    p.card.classList.toggle("hurry", p.left <= 30);
    if (p.left <= 0) {
      json(`/api/pending/${p.pid}`).catch(() => null);
      setOrder(p, "expired");
    }
  }, 1000);
  return card;
}

function stepperAt(p, cur, off) {
  [...p.stepper.children].forEach((li, i) => {
    const s = off ? (i < cur ? "done" : "off") : i < cur ? "done" : i === cur ? "current" : "todo";
    li.dataset.s = s;
    li.lastChild.textContent = s === "done" ? ORDER_DONE[i] : ORDER_STEPS[i];
    if (i === cur && !off) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
  });
}

const CLOSE_NOTE = {
  declined: "Вы отклонили платёж. Черновик № {n} остался в банке без подписи, деньги не спишутся.",
  expired: "Вы не ответили вовремя, поэтому платёж не ушёл: молчание я не считаю согласием. Черновик остался без подписи, деньги не спишутся.",
  failed: "Код трижды введён неверно. Деньги не списаны. Если платёж нужен, попросите Давера подготовить его заново.",
  signfail: "Банк не принял подпись, деньги не списаны. Ниже новая карточка: подтвердите ещё раз, если платёж нужен.",
};

// Платёж ушёл или не ушёл: реквизиты сворачиваются, на виду остаётся итог с причиной.
function closeOrder(p, st, text) {
  if (!p.more) {
    p.body.hidden = true;
    p.more = h("button", { type: "button", class: "order-more", "aria-expanded": "false" }, "Показать реквизиты");
    p.more.onclick = () => {
      p.body.hidden = !p.body.hidden;
      p.more.setAttribute("aria-expanded", String(!p.body.hidden));
      p.more.textContent = p.body.hidden ? "Показать реквизиты" : "Скрыть реквизиты";
    };
    p.body.before(p.more);
  }
  p.btns.replaceChildren();
  p.note.className = `order-result ${st === "sent" ? "ok" : "no"}`;
  p.note.replaceChildren(st === "sent" ? h("span", { class: "done-mark", "aria-hidden": "true", html:
    '<svg viewBox="0 0 52 52" width="44" height="44"><circle cx="26" cy="26" r="23" fill="none" stroke="currentColor" stroke-width="3"/><path d="M15 27l7 7 15-16" fill="none" stroke="currentColor" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"/></svg>' }) : "",
  h("p", {}, text));
  if (st === "sent") p.note.append(h("button", { type: "button", class: "btn-outline", onclick: () => openDoc(p.doc_id) }, "Открыть в документах"));
}

function setOrder(p, st, extra) {
  p.state = st;
  p.card.dataset.state = st;
  const btn = (cls, label, fn) => h("button", { type: "button", class: cls, onclick: fn }, label);
  if (st === "awaiting") {
    p.chip.dataset.k = "wait"; p.chip.textContent = ST.wait.label;
    p.timer.textContent = `осталось ${mmss(p.left)}`;
    stepperAt(p, 0);
    const yes = btn("btn-main", "Подтвердить", async () => {
      if (state.busy) return toast("Подождите, Давер ещё отвечает");
      yes.disabled = no.disabled = true;
      yes.textContent = "Запрашиваю код…";
      stepperAt(p, 1);
      await run(`/api/pending/${p.pid}/confirm`, {}, agentMsg());
      if (p.state === "awaiting") { yes.disabled = no.disabled = false; yes.textContent = "Подтвердить"; stepperAt(p, 0); }
    });
    const no = btn("btn-soft", "Отклонить", () => reject(p));
    p.btns.replaceChildren(yes, no);
    p.note.textContent = `Сверьте получателя, счёт и сумму. Если всё верно, нажмите «Подтвердить». ${p.ttlNote}`;
  } else if (st === "otp") {
    p.chip.dataset.k = "wait"; p.chip.textContent = ST.code.label;
    p.timer.textContent = "";
    stepperAt(p, 2);
    p.btns.replaceChildren(btn("btn-main", "Ввести код из SMS", () => openSheet(p)), btn("btn-soft", "Отменить платёж", () => reject(p)));
    p.note.replaceChildren("Банк прислал код на ", h("span", { class: "nw" }, p.otp?.phone || "ваш телефон"), ". Платёж уйдёт только после того, как вы его введёте.");
  } else if (st === "sent") {
    p.chip.dataset.k = "sent"; p.chip.textContent = ST.sent.label;
    p.timer.textContent = "";
    stepperAt(p, 3);
    state.sent.add(p.doc_id);
    closeOrder(p, st, `Подписано вашим кодом из SMS. Банк принял платёж № ${p.number} и исполнит его в обычном порядке.`);
  } else {
    p.chip.dataset.k = "fail"; p.chip.textContent = ST.fail.label;
    p.timer.textContent = "";
    const at = [...p.stepper.children].findIndex((li) => li.dataset.s === "current");
    stepperAt(p, Math.max(0, at), true);
    // У отказа своя понятная причина, у остальных исходов — текст Давера, если он есть.
    const note = (CLOSE_NOTE[st] || "Платёж не отправлен, деньги не списаны.").replace("{n}", p.number);
    closeOrder(p, st, st === "declined" ? note : extra ? humanize(extra).text : note);
  }
  if (st !== "awaiting") clearInterval(p.iv);
  if (st !== "otp" && state.otp?.pid === p.pid) closeSheet();
  settleStatus();
}

async function reject(p) {
  if (state.busy) return toast("Подождите, Давер ещё отвечает");
  const r = await json(`/api/pending/${p.pid}/reject`, { method: "POST" }).catch(() => null);
  if (!r) return toast("Не удалось связаться с Давером. Платёж не отправлен, попробуйте ещё раз.");
  if (r.status === "declined") setOrder(p, "declined", r.text);
  else say(agentMsg(), r.text);
}
const orderCard = (pid) => document.querySelector(`.order[data-pid="${pid}"]`);

// ---------- окно кода из SMS ----------

const boxes = [...document.querySelectorAll(".otp-boxes input")];
boxes.forEach((inp, i) => {
  inp.addEventListener("input", () => {
    inp.value = inp.value.replace(/\D/g, "").slice(-1);
    $("#otp-error").hidden = true;
    if (inp.value && i < 3) boxes[i + 1].focus();
    if (boxes.every((b) => b.value)) $("#otp-form").requestSubmit();
  });
  inp.addEventListener("keydown", (e) => { if (e.key === "Backspace" && !inp.value && i > 0) boxes[i - 1].focus(); });
  inp.addEventListener("paste", (e) => {
    const v = (e.clipboardData.getData("text") || "").replace(/\D/g, "").slice(0, 4);
    if (v.length === 4) { e.preventDefault(); v.split("").forEach((c, k) => (boxes[k].value = c)); $("#otp-form").requestSubmit(); }
  });
});

// Так SMS выглядело бы на телефоне: баннер сверху на несколько секунд. Код дублируется в окне ввода.
function smsPush(text) {
  document.querySelector(".sms-push")?.remove();
  const el = h("div", { class: "sms-push", role: "status" },
    h("span", { class: "sms-push-ico", "aria-hidden": "true", html: icon("message", 18) }),
    h("span", { class: "sms-push-body" }, h("b", {}, "Сообщения · Банк"), h("span", {}, text)),
    h("span", { class: "sms-push-when" }, "сейчас"));
  document.body.append(el);
  setTimeout(() => el.classList.add("out"), 5200);
  setTimeout(() => el.remove(), 5700);
}

let sheetReturn = null;
function openSheet(p) {
  const o = p.otp;
  if (!o) return;
  state.otp = p;
  sheetReturn = document.activeElement;
  $("#sheet-lead").replaceChildren(h("strong", {}, `${fmt(p.amount)} → ${p.contragent}. `), "Банк отправил код на ", h("span", { class: "nw" }, o.phone), ".");
  $("#sms-text").textContent = o.sms;
  $("#otp-error").hidden = true;
  boxes.forEach((b) => (b.value = ""));
  $("#otp-submit").disabled = false;
  $("#otp-submit").textContent = "Подписать и отправить";
  $("#sheet").hidden = $("#sheet-backdrop").hidden = false;
  paintOtp();
  setTimeout(() => boxes[0].focus(), 60);
}
function paintOtp() {
  const o = state.otp?.otp;
  if (!o) return;
  const l = Math.max(0, o.left);
  $("#otp-timer").textContent = l > 0 ? `Код действует ещё ${mmss(l)} · попыток: ${o.tries}` : "Срок кода истёк. Платёж не отправлен.";
  $("#otp-timer").dataset.s = l > 0 ? "" : "fail";
  if (l <= 0) $("#otp-submit").disabled = true;
}
setInterval(() => {
  for (const p of state.pend.values()) {
    if (p.state !== "otp" || !p.otp) continue;
    p.otp.left -= 1;
    if (p.otp.left <= 0) { json(`/api/pending/${p.pid}`).catch(() => null); setOrder(p, "expired", "Срок кода из SMS истёк, поэтому платёж не ушёл. Деньги не списаны."); }
  }
  paintOtp();
}, 1000);
function closeSheet() {
  if ($("#sheet").hidden) return;
  $("#sheet").hidden = $("#sheet-backdrop").hidden = true;
  const p = state.otp;
  state.otp = null;
  const back = p?.card?.querySelector(".order-btns .btn-main") || sheetReturn;
  back?.focus?.();
}
$("#otp-form").onsubmit = async (e) => {
  e.preventDefault();
  const code = boxes.map((b) => b.value).join("");
  if (!/^\d{4}$/.test(code)) { $("#otp-error").textContent = "Введите все 4 цифры кода."; $("#otp-error").hidden = false; return; }
  if (!state.otp || state.busy) return;
  const p = state.otp;
  $("#otp-submit").disabled = true;
  $("#otp-submit").textContent = "Подписываю…";
  let wrong = null;
  const el = agentMsg();
  await run(`/api/pending/${p.pid}/otp`, { code }, el, (ev) => {
    if (ev.type === "answer" && /не подходит/.test(ev.text)) { wrong = ev.text; return false; }
  });
  if (wrong && state.otp) {
    el.remove();
    const m = wrong.match(/попыток:\s*(\d+)/);
    if (m) p.otp.tries = Number(m[1]);
    const row = document.querySelector(".otp-boxes");
    row.classList.remove("shake"); void row.offsetWidth; row.classList.add("shake");
    $("#otp-error").textContent = `${wrong} Проверьте цифры в SMS и введите заново.`;
    $("#otp-error").hidden = false;
    boxes.forEach((b) => (b.value = ""));
    boxes[0].focus();
    $("#otp-submit").disabled = false;
    $("#otp-submit").textContent = "Подписать и отправить";
    paintOtp();
  } else closeSheet();
};
$("#otp-cancel").onclick = () => { const p = state.otp; closeSheet(); if (p) reject(p); };
$("#otp-later").onclick = () => closeSheet();
$("#sheet-backdrop").onclick = () => closeSheet();
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { if (!$("#sheet").hidden) closeSheet(); else if (!$("#tour").hidden) tourStop(true); }
  if (e.key === "Tab" && !$("#sheet").hidden) {
    const f = [...$("#sheet").querySelectorAll("input, button:not([disabled])")];
    const i = f.indexOf(document.activeElement);
    if (e.shiftKey && i <= 0) { e.preventDefault(); f[f.length - 1].focus(); }
    else if (!e.shiftKey && i === f.length - 1) { e.preventDefault(); f[0].focus(); }
  }
});

// ---------- поток событий агента ----------

function handler(el, extra, ask) {
  let trace = null, runId = null, total = 0, pinned = false, resumedPid = null, live = null;
  const typing = h("div", { class: "typing" }, h("i"), h("i"), h("i"), h("span", { class: "visually-hidden" }, "Давер думает"));
  el.append(typing);
  const newTrace = () => { trace = traceView(); trace.total = total; el.append(trace.el); };
  return (ev) => {
    typing.remove();
    if (extra?.(ev) === false) return;
    switch (ev.type) {
      case "run": runId = ev.run_id; break;
      case "plan":
        total = ev.steps.length - 1;
        newTrace();
        ev.steps.slice(1).forEach((t, i) => trace.ol.append(h("li", { "data-i": i + 1, "data-s": "pending" }, t)));
        break;
      case "resumed": runId = ev.run_id; resumedPid = ev.pending_id; total = 0; newTrace(); break;
      case "step":
        if (ev.tool === "understand") break;
        if (!trace) newTrace();
        traceStep(trace, ev);
        if (ev.status === "done" && ev.tool === "sign_and_send") {
          const mine = resumedPid && state.pend.get(resumedPid);
          if (mine) setOrder(mine, "sent");
          else for (const p of state.pend.values()) if (p.state === "otp") setOrder(p, "sent");
          if (state.screen !== "docs") { state.newDocs += 1; paintCounts(); }
        }
        break;
      case "delta": {
        // ответ модели приходит по кусочкам — показываю, как он пишется
        if (!live) {
          live = h("div", { class: "bubble streaming" });
          el.append(live);
          setStatus("Пишу ответ…", "busy");
        }
        live.dataset.raw = (live.dataset.raw || "") + ev.text;
        live.innerHTML = richText(live.dataset.raw);
        if (!pinned) scrollDown();
        return;
      }
      case "answer": {
        traceFinish(trace);
        live?.remove();
        live = null;
        const view = answerView(ev, { runId, trace, ask });
        el.append(view);
        // Подпись после «да» и кода: итог уже виден на карточке, второй блок «Как я это получил» только мешает.
        if (resumedPid && !trace?.hasError) { view.querySelectorAll("details.trace").forEach((x) => x.remove()); trace?.el.remove(); }
        if (trace?.hasError) { requestAnimationFrame(() => showAnswer(view.firstChild)); pinned = true; }
        const p = ev.pending_id && state.pend.get(ev.pending_id);
        if (ev.status === "declined" && p) setOrder(p, "declined", ev.text);
        if (/истекло/.test(ev.text)) for (const q of state.pend.values()) if (q.state === "awaiting") setOrder(q, "expired");
        if (/трижды/.test(ev.text)) for (const q of state.pend.values()) if (q.state === "otp") setOrder(q, "failed");
        break;
      }
      case "confirm": {
        traceFinish(trace);
        const old = state.pend.get(ev.pending_id);
        if (old) { setOrder(old, "signfail"); old.card.removeAttribute("data-pid"); }
        const card = orderView(ev);
        el.append(card);
        // «Как я это получил» — под карточкой, если ещё не ушло под ответ.
        const how = old ? null : traceBasis(trace && !trace.used ? trace : null, ev);
        if (how) el.append(how);
        // После сбоя подписи — сразу к новой карточке; новый черновик — вместе с вопросом пользователя.
        requestAnimationFrame(() => (old ? scrollToEl(card) : showDraft(card)));
        pinned = true;
        return;
      }
      case "otp": {
        const p = state.pend.get(ev.pending_id);
        if (p) {
          p.otp = { phone: ev.phone, sms: ev.sms, left: 120, tries: 3 };
          setOrder(p, "otp");
          smsPush(ev.sms);
          openSheet(p);
        }
        break;
      }
      case "explain": traceFinish(trace); el.append(explainView(ev)); break;
      case "focus": if (ev.doc_id) state.focus = ev.doc_id; break;
      case "done":
        traceFinish(trace);
        if (trace && !trace.used && !trace.steps) trace.el.remove();
        if (state.screen === "home") renderHome();
        break;
    }
    if (!pinned) scrollDown();
  };
}

async function run(url, body, el, extra, ask) {
  state.busy = true;
  $("#send").disabled = true;
  setStatus("Думаю…", "busy");
  try {
    await stream(url, body, handler(el, extra, ask));
  } catch {
    el.querySelector(".typing")?.remove();
    say(el, "Связь с Давером прервалась. Ничего не отправлено, деньги не списаны. Повторите запрос.", true);
  } finally {
    state.busy = false;
    $("#send").disabled = false;
    if (!el.children.length) el.remove();
    settleStatus();
  }
}

async function send(text, opts = {}) {
  text = (text || "").trim();
  if (!text) return;
  if (state.busy) return toast("Подождите, Давер ещё отвечает");
  if (state.screen !== "chat") go("chat");
  userMsg(text, opts.voice);
  $("#input").value = "";
  $("#input").placeholder = "Напишите, что сделать со счётом";
  state.lastAsk = text;
  await run("/api/chat", { text, client_id: state.client }, agentMsg(), null, text);
}
$("#form").onsubmit = (e) => { e.preventDefault(); send($("#input").value); };

function intro() {
  messages.replaceChildren();
  const c = state.clients.find((x) => x.id === state.client);
  const el = agentMsg();
  el.append(h("div", { class: "bubble intro" },
    h("h2", {}, "Здравствуйте, я Давер"),
    h("p", {}, `Работаю со счетами ${c ? shortName(c.name) : "вашей организации"}: нахожу платежи, готовлю платёжки, считаю, хватит ли денег до конца месяца.`),
    h("p", {}, "Сам деньги не отправляю. Сначала покажу черновик, потом нужны ваше «Подтвердить» и код из SMS.")),
  h("p", { class: "hint" }, "Напишите задачу своими словами или выберите пример:"),
  h("div", { class: "actions" }, SUGGEST.slice(0, 5).map((s) => h("button", { type: "button", class: "act", onclick: () => send(s) }, s))),
  h("details", { class: "more-ex" }, h("summary", {}, "Ещё примеры"),
    h("div", { class: "actions" }, SUGGEST.slice(5).map((s) => h("button", { type: "button", class: "act", onclick: () => send(s) }, s)))));
  el.querySelector(".bubble.intro").append(h("p", {}, state.health?.model
    ? "Отвечаю и на общие вопросы по законам Беларуси: налоги, взносы, регистрация и закрытие ИП, работники, касса. Для этого работает языковая модель на этом же компьютере: ваши счета и платежи ей не передаются."
    : "На вопросы про налоги и взносы отвечаю по своему справочнику. Можно писать или говорить голосом."));
}

// ---------- знакомство при первом входе ----------

const TOUR = [
  { target: "#ask", title: "Начните здесь", text: "Напишите Даверу, что нужно сделать, или нажмите готовый запрос ниже. В ответе он покажет, откуда взял цифры." },
  { target: "#how", title: "Без вас деньги не уйдут", text: "Давер готовит только черновик. Отправляете вы: кнопкой «Подтвердить» и кодом из SMS." },
  { target: "#tab-audit", title: "Всё записано", text: "В журнале видно каждое действие Давера: запросы к банку, ваши решения, подписи. Журнал можно скачать." },
];
let tourI = -1;
// Подсказки сами не появляются: их запускают кнопкой «Показать подсказки» на пульте для жюри.
function tourStart() {
  tourI = 0;
  tourShow();
}
function tourShow() {
  document.querySelectorAll(".tour-on").forEach((x) => x.classList.remove("tour-on"));
  const s = TOUR[tourI];
  const t = document.querySelector(s.target);
  if (!t) return tourStop(true);
  t.classList.add("tour-on");
  // Прокручиваем только главную, не всю страницу: подсвеченный блок — в верхней трети экрана.
  const home = $("#screen-home");
  if (!t.closest(".tabbar")) home.scrollTop += t.getBoundingClientRect().top - home.getBoundingClientRect().top - 96;
  $("#tour-step").textContent = `Подсказка ${tourI + 1} из ${TOUR.length}`;
  $("#tour-title").textContent = s.title;
  $("#tour-text").textContent = s.text;
  $("#tour-next").textContent = tourI === TOUR.length - 1 ? "Понятно" : "Дальше";
  $("#tour").hidden = false;
  tourPlace();
  $("#tour-next").focus({ preventScroll: true });
}
function tourPlace() {
  if (tourI < 0 || $("#tour").hidden) return;
  const t = document.querySelector(TOUR[tourI].target);
  const box = $("#tour");
  const r = t.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const w = Math.min(340, vw - 24);
  box.style.width = `${w}px`;
  const bh = box.offsetHeight;
  let top = r.bottom + 12;
  let pos = "below";
  if (top + bh > vh - 8) { top = r.top - bh - 12; pos = "above"; }
  if (top < 8) { top = Math.min(vh - bh - 8, Math.max(8, r.top + 16)); pos = "over"; }
  const left = Math.min(vw - w - 12, Math.max(12, r.left + r.width / 2 - w / 2));
  box.style.top = `${top}px`;
  box.style.left = `${left}px`;
  box.dataset.pos = pos;
  box.style.setProperty("--arrow", `${Math.min(w - 24, Math.max(24, r.left + r.width / 2 - left))}px`);
}
function tourStop(save) {
  if (tourI < 0) return;
  tourI = -1;
  $("#tour").hidden = true;
  document.querySelectorAll(".tour-on").forEach((x) => x.classList.remove("tour-on"));
}
$("#tour-next").onclick = () => { if (tourI >= TOUR.length - 1) tourStop(true); else { tourI += 1; tourShow(); } };
$("#tour-skip").onclick = () => tourStop(true);
window.addEventListener("resize", tourPlace);
$("#screen-home").addEventListener("scroll", tourPlace, { passive: true });
window.addEventListener("scroll", tourPlace, { passive: true });

// ---------- для показа жюри ----------

function pultView() {
  const g = (title, note, ...kids) => h("section", { class: "pult-group" }, h("h2", {}, title), note ? h("p", {}, note) : null, ...kids);
  const fault = (label, sub, target, status) => h("button", { type: "button", class: "pult-btn", onclick: async () => {
    const ok = await json("/api/demo/fault", { method: "POST", body: JSON.stringify({ target, status }) }).then(() => true).catch(() => false);
    toast(ok ? `Сбой включён: ${label.toLowerCase()} ${sub}. Сработает один раз.` : "Не удалось включить сбой");
  } }, h("span", {}, label), h("small", {}, sub));
  const faults = g("Сбои банка", "Следующий запрос к выбранному методу вернёт ошибку. Потом спросите Давера и посмотрите, как он это объяснит.",
    fault("Список документов", "ответит ошибкой 500", "documents", 500),
    fault("Остаток на счёте", "ответит ошибкой 500", "balance", 500),
    fault("Справочник получателей", "ответит ошибкой 503", "counterparties", 503),
    fault("Создание черновика", "ответит ошибкой 500", "create", 500),
    fault("Подпись платежа", "ответит ошибкой 503", "sign", 503),
    h("button", { type: "button", class: "btn-outline", onclick: async () => { await fetch("/api/demo/fault", { method: "DELETE" }).catch(() => null); toast("Все сбои сняты"); } }, "Снять все сбои"));
  const v = state.health?.voice;
  const mode = state.health ? (state.health.nlu === "локальная модель"
    ? `Общие вопросы отвечает локальная модель ${state.health.model || ""}, банковские запросы разбирают правила`
    : "Модель не подключена: банковские запросы разбирают правила, общие вопросы — справочник")
    + (v?.available ? `. Голос распознаёт ${v.engine} на этом компьютере` : `. Голос недоступен: ${v?.reason || "нет распознавателя"}`)
    : "Сервис Давера сейчас недоступен";
  const resetBtn = h("button", { type: "button", class: "btn-outline danger" }, "Сбросить демо");
  resetBtn.onclick = () => {
    if (resetBtn.dataset.sure) return reset();
    resetBtn.dataset.sure = "1";
    resetBtn.textContent = "Нажмите ещё раз: чат и документы вернутся к началу";
    setTimeout(() => { delete resetBtn.dataset.sure; resetBtn.textContent = "Сбросить демо"; }, 4000);
  };
  const misc = g("Демо", `${mode}. Данные банка не уходят в публичные модели. У каждого браузера своё демо: чужие черновики здесь не видны, а сброс возвращает к началу только ваше.`,
    resetBtn,
    h("button", { type: "button", class: "btn-outline", onclick: () => { go("home"); setTimeout(tourStart, 100); } }, "Показать подсказки"));
  return [faults, misc];
}
function renderPult() {
  $("#more-pult").replaceChildren(...pultView());
}

async function reset() {
  if (state.busy) return toast("Подождите, Давер ещё отвечает");
  const r = await fetch("/api/admin/reset", { method: "POST" }).catch(() => null);
  if (!r || !r.ok) return toast("Сброс закрыт токеном администратора");
  for (const p of state.pend.values()) clearInterval(p.iv);
  state.pend.clear();
  state.focus = null;
  closeSheet();
  intro();
  settleStatus();
  renderPult();
  go("home");
  renderHome();
  toast("Демо сброшено");
}

async function loadClients() {
  const d = await json("/api/clients");
  state.clients = d.clients;
  state.client = d.default;
  const c = d.clients.find((x) => x.id === d.default) || d.clients[0];
  if (c) {
    $("#org").textContent = shortName(c.name);
    const parts = shortName(c.name).split(" ");
    $("#tab-org").textContent = parts.length >= 4 ? `${parts[0]} ${parts[1]} ${parts[2][0]}. ${parts[3][0]}.` : shortName(c.name);
    state.firstName = parts[0] === "ИП" && parts.length >= 3 ? parts[2] : "";
  }
}

(async function main() {
  $("#starters").replaceChildren(...SUGGEST.slice(0, 4).map((s) => h("button", { type: "button", class: "act", onclick: () => send(s) }, s)));
  renderPromo();
  $("#q-req").onclick = () => { const a = (state.accRows || [])[0]; if (a) copyIban(a.account); else toast("Счетов нет"); };
  $("#q-pay").onclick = () => openPay();
  $("#q-repeat").onclick = () => send("Повтори последний платёж");
  await loadClients().catch(() => { state.client = 2000000020; });
  state.health = await json("/api/health").catch(() => null);
  greet();
  if (!state.health) toast("Сервис Давера не отвечает. Попробуйте обновить страницу.");
  else if (state.health.bank !== "ok") toast("Банк сейчас не отвечает. Давер покажет данные, когда связь вернётся.");
  intro();
  renderPult();
  phone.dataset.screen = "home";
  if (location.hash === "#demo") go("more");
  else await renderHome();
})();


// ---------- голос: запись → распознавание на нашем сервере → обычный запрос ----------
// Звук не уходит в облако: браузер переводит запись в WAV 16 кГц, сервер распознаёт её локальной моделью.

const rec = { media: null, stream: null, ac: null, chunks: [], t0: 0, iv: 0, raf: 0, heard: 0, quiet: 0, cancelled: false };

function voiceReady() {
  const v = state.health?.voice;
  if (!v?.available) { toast(v?.reason ? `Голос недоступен: ${v.reason}` : "Голосовой ввод сейчас недоступен"); return false; }
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) { toast("Этот браузер не умеет записывать звук"); return false; }
  return true;
}

async function startVoice() {
  if (rec.media || state.busy) return;
  if (!voiceReady()) return;
  if (state.screen !== "chat") go("chat");
  try {
    rec.stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  } catch {
    toast("Нет доступа к микрофону. Разрешите его в настройках браузера для этого сайта.");
    return;
  }
  rec.chunks = []; rec.cancelled = false; rec.heard = 0; rec.quiet = 0;
  rec.media = new MediaRecorder(rec.stream);
  rec.media.ondataavailable = (e) => e.data.size && rec.chunks.push(e.data);
  rec.media.onstop = finishVoice;
  rec.media.start(250);
  rec.t0 = performance.now();
  $("#form").hidden = true;
  $("#rec-bar").hidden = false;
  $("#rec-text").textContent = "Говорите";
  setStatus("Слушаю…", "busy");
  // уровень звука: полоски шевелятся, а после 1,6 с тишины запись заканчивается сама
  rec.ac = new AudioContext();
  const an = rec.ac.createAnalyser();
  an.fftSize = 512;
  rec.ac.createMediaStreamSource(rec.stream).connect(an);
  const buf = new Uint8Array(an.fftSize);
  const bars = [...document.querySelectorAll("#rec-wave i")];
  let last = performance.now();
  const tick = (now) => {
    an.getByteTimeDomainData(buf);
    let sum = 0;
    for (const x of buf) sum += (x - 128) ** 2;
    const lvl = Math.min(1, Math.sqrt(sum / buf.length) / 40);
    bars.forEach((b, i) => (b.style.transform = `scaleY(${0.25 + lvl * (0.5 + 0.5 * Math.abs(Math.sin(now / 140 + i)))})`));
    const dt = now - last; last = now;
    if (lvl > 0.18) { rec.heard += dt; rec.quiet = 0; } else rec.quiet += dt;
    if (rec.heard > 400 && rec.quiet > 1600) return stopVoice(true);
    rec.raf = requestAnimationFrame(tick);
  };
  rec.raf = requestAnimationFrame(tick);
  rec.iv = setInterval(() => {
    const sec = Math.floor((performance.now() - rec.t0) / 1000);
    $("#rec-time").textContent = `0:${String(sec).padStart(2, "0")}`;
    if (sec >= 30) stopVoice(true);
  }, 250);
}

function stopVoice(useIt) {
  if (!rec.media) return;
  rec.cancelled = !useIt;
  cancelAnimationFrame(rec.raf);
  clearInterval(rec.iv);
  if (rec.media.state !== "inactive") rec.media.stop();
  rec.stream?.getTracks().forEach((t) => t.stop());
}

async function finishVoice() {
  const chunks = rec.chunks, cancelled = rec.cancelled, type = rec.media?.mimeType;
  rec.media = null;
  rec.ac?.close().catch(() => null);
  rec.ac = null;
  if (cancelled || !chunks.length) { closeRecBar(); settleStatus(); return; }
  $("#rec-text").textContent = "Распознаю…";
  $("#rec-bar").classList.add("busy");
  setStatus("Распознаю речь…", "busy");
  try {
    const wav = await toWav16k(new Blob(chunks, { type }));
    const r = await fetch(`/api/voice?client_id=${state.client}`, { method: "POST", headers: { "Content-Type": "audio/wav" }, body: wav });
    const d = await r.json().catch(() => ({}));
    closeRecBar();
    if (!r.ok) { toast(d.detail || "Не получилось распознать речь"); settleStatus(); return; }
    if (!d.text) { toast("Не расслышал. Скажите ещё раз, чуть ближе к микрофону."); settleStatus(); return; }
    send(d.text, { voice: true });
  } catch {
    closeRecBar();
    toast("Не получилось обработать запись. Попробуйте ещё раз.");
    settleStatus();
  }
}

function closeRecBar() {
  $("#rec-bar").hidden = true;
  $("#rec-bar").classList.remove("busy");
  $("#form").hidden = false;
  $("#rec-time").textContent = "0:00";
}

// Любой формат записи браузера → WAV 16 кГц, 16 бит, моно
async function toWav16k(blob) {
  const raw = await blob.arrayBuffer();
  const ac = new AudioContext();
  const audio = await ac.decodeAudioData(raw);
  ac.close().catch(() => null);
  const len = Math.ceil(audio.duration * 16000);
  const off = new OfflineAudioContext(1, len, 16000);
  const src = off.createBufferSource();
  src.buffer = audio;
  src.connect(off.destination);
  src.start();
  const pcm = (await off.startRendering()).getChannelData(0);
  const out = new DataView(new ArrayBuffer(44 + pcm.length * 2));
  const str = (o, s) => [...s].forEach((c, i) => out.setUint8(o + i, c.charCodeAt(0)));
  str(0, "RIFF"); out.setUint32(4, 36 + pcm.length * 2, true); str(8, "WAVE"); str(12, "fmt ");
  out.setUint32(16, 16, true); out.setUint16(20, 1, true); out.setUint16(22, 1, true); out.setUint32(24, 16000, true);
  out.setUint32(28, 32000, true); out.setUint16(32, 2, true); out.setUint16(34, 16, true); str(36, "data");
  out.setUint32(40, pcm.length * 2, true);
  for (let i = 0; i < pcm.length; i++) out.setInt16(44 + i * 2, Math.max(-1, Math.min(1, pcm[i])) * 0x7fff, true);
  return new Blob([out], { type: "audio/wav" });
}

$("#mic").onclick = startVoice;
$("#ask-mic").onclick = startVoice;
$("#rec-done").onclick = () => stopVoice(true);
$("#rec-cancel").onclick = () => stopVoice(false);
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && rec.media) stopVoice(false); });


// ---------- платёж без чата: формы, как в любом интернет-банке ----------
// Пять способов. Каждый превращается в платёжное поручение, а дальше путь общий с чатом:
// черновик в банке → карточка с реквизитами → «Подтвердить» → код из SMS. Чат для оплаты не нужен.

const PAY_KINDS = [
  { k: "requisites", t: "По реквизитам", s: "IBAN, УНП, БИК", i: "requisites" },
  { k: "counterparty", t: "Контрагенту", s: "из справочника банка", i: "people" },
  { k: "card", t: "На карточку", s: "Visa, Mastercard, БЕЛКАРТ", i: "card" },
  { k: "erip", t: "ЕРИП", s: "налоги, связь, аренда", i: "erip" },
  { k: "own", t: "Между счетами", s: "свои счета", i: "swap" },
];
const payS = { kind: "requisites", opts: null, cp: null, svc: null, eripQ: "" };

async function openPay(kind, { navigate = true } = {}) {
  if (kind) payS.kind = kind;
  if (navigate && state.screen !== "pay") { go("pay"); return; }
  if (!payS.opts || payS.client !== state.client) {
    $("#pay-form").replaceChildren(h("p", { class: "muted" }, "Загружаю счета и справочник…"));
    try { payS.opts = await json(`/api/pay/options?client_id=${state.client}`); payS.client = state.client; }
    catch { $("#pay-form").replaceChildren(h("p", { class: "pay-fail" }, "Не удалось получить счета из банка. Ничего не отправлено. Обновите страницу.")); return; }
  }
  renderPayKinds();
  renderPayForm();
}

function renderPayKinds() {
  $("#pay-kinds").replaceChildren(...PAY_KINDS.map((x) => h("button", {
    type: "button", role: "tab", class: "pk", "aria-selected": String(x.k === payS.kind), "data-k": x.k,
    onclick: () => { if (payS.kind !== x.k) { payS.kind = x.k; renderPayKinds(); renderPayForm(); } },
  }, h("span", { class: "pk-i", html: icon(x.i, 24) }), h("b", {}, x.t), h("small", {}, x.s))));
}

const fieldErr = (name) => h("span", { class: "f-err", "data-for": name, role: "alert" });
function field(label, control, { name, hint, wide } = {}) {
  return h("label", { class: `f${wide ? " wide" : ""}`, "data-f": name }, h("span", { class: "f-l" }, label), control,
    hint ? h("span", { class: "f-h" }, hint) : null, fieldErr(name));
}
const inp = (name, attrs = {}) => h("input", { name, id: `pf-${name}`, ...attrs });

function accountOptions(selected, except) {
  const o = payS.opts;
  return o.accounts.filter((a) => a !== except).map((a) => {
    const b = o.balances[a];
    return h("option", { value: a, selected: a === selected }, `Счёт ${acct(a)} · ${b == null ? "остаток неизвестен" : fmt(b)}`);
  });
}
function debitField(label = "Со счёта") {
  const sel = h("select", { name: "debit", id: "pf-debit" }, accountOptions(payS.debit || payS.opts.accounts[0]));
  sel.onchange = () => { payS.debit = sel.value; if (payS.kind === "own") renderPayForm(); };
  return field(label, sel, { name: "debit" });
}
function amountField() {
  const i = inp("amount", { inputmode: "decimal", placeholder: "0,00", class: "amt-in" });
  i.oninput = () => (i.value = i.value.replace(/[^\d,.\s]/g, "").replace(".", ","));
  return field("Сумма", h("span", { class: "amt" }, i, h("span", { class: "amt-cur" }, "BYN")), { name: "amount" });
}
function purposeField({ required = true, placeholder = "Например: оплата по счёту № 15 от 20.11.2026 за материалы", chips = [] } = {}) {
  const t = h("textarea", { name: "purpose", id: "pf-purpose", rows: 2, maxlength: 160, placeholder });
  const c = h("span", { class: "f-c" }, "0 / 160");
  t.oninput = () => (c.textContent = `${t.value.length} / 160`);
  const box = field(required ? "Назначение платежа" : "Назначение платежа (необязательно)", t, { name: "purpose", wide: true });
  box.append(c);
  if (chips.length) box.append(h("span", { class: "chips" }, chips.map((x) => h("button", { type: "button", class: "chip-btn",
    onclick: () => { t.value = x; t.oninput(); } }, x.length > 60 ? x.slice(0, 58) + "…" : x))));
  return box;
}

// IBAN по ходу ввода: группы по 4, банк по коду, проверка контрольной суммы, когда введены все 28 знаков.
const ibanSum = (v) => BigInt([...(v.slice(4) + v.slice(0, 4))].map((c) => parseInt(c, 36)).join("")) % 97n === 1n;
function ibanField() {
  const i = inp("account", { placeholder: "BY00 XXXX 0000 0000 0000 0000 0000", autocapitalize: "characters", spellcheck: "false", class: "mono" });
  const bank = h("span", { class: "bank-pill", hidden: true });
  i.oninput = () => {
    const raw = i.value.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 28);
    i.value = raw.replace(/(.{4})/g, "$1 ").trim();
    const b = payS.opts.banks[raw.slice(4, 8)];
    bank.hidden = !b;
    if (b) { bank.textContent = `${b.name.replace(/^(ОАО|ЗАО)\s*/, "").replace(/ Г\.МИНСК$/, "")} · ${b.bic}`; $("#pf-bic").value = b.bic; }
    const known = payS.opts.counterparties.some((c) => c.account === raw);
    setErr("account", raw.length === 28 && /^BY\d{2}[A-Z0-9]{4}\d{20}$/.test(raw) && !ibanSum(raw) && !known
      ? "Номер счёта с ошибкой: не сходится контрольная сумма. Проверьте цифры" : "");
  };
  const f = field("Счёт получателя (IBAN)", i, { name: "account", wide: true });
  f.querySelector(".f-l").after(bank);
  return f;
}

// Номер карточки: 4×4, платёжная система по первым цифрам, алгоритм Луна.
function cardSystem(n) {
  if (n.startsWith("9112")) return "БЕЛКАРТ";
  if (n.startsWith("4")) return "Visa";
  if (/^(5[1-5]|2(2[2-9]|[3-6]\d|7[01]|720))/.test(n)) return "Mastercard";
  if (/^220[0-4]/.test(n)) return "Мир";
  return "";
}
const luhn = (n) => n.length >= 13 && [...n].reverse().reduce((a, ch, i) => { let d = +ch; if (i % 2) { d *= 2; if (d > 9) d -= 9; } return a + d; }, 0) % 10 === 0;
function cardField() {
  const i = inp("card", { inputmode: "numeric", placeholder: "0000 0000 0000 0000", class: "mono" });
  const sys = h("span", { class: "card-sys" });
  i.oninput = () => {
    const n = i.value.replace(/\D/g, "").slice(0, 19);
    i.value = n.replace(/(.{4})/g, "$1 ").trim();
    sys.textContent = cardSystem(n);
    sys.dataset.s = sys.textContent;
    setErr("card", n.length >= 16 && !luhn(n) ? "Номер карточки с ошибкой: проверьте цифры" : "");
  };
  return field("Номер карточки получателя", h("span", { class: "card-in" }, i, sys), { name: "card", wide: true });
}

function lastPurposes(name) {
  const seen = new Set();
  return (state.docs || []).filter((d) => d.contragent === name && d.purpose).sort(byDate)
    .map((d) => d.purpose).filter((p) => !seen.has(p) && seen.add(p)).slice(0, 2);
}

function renderPayForm() {
  const o = payS.opts, k = payS.kind;
  const form = $("#pay-form");
  form.classList.remove("collapsed");
  const rows = [];
  if (k === "requisites") {
    rows.push(field("Получатель", inp("name", { placeholder: "ООО «Ромашка» или ФИО" }), { name: "name", wide: true }),
      field("УНП получателя", inp("unp", { inputmode: "numeric", maxlength: 9, placeholder: "9 цифр" }), { name: "unp" }),
      field("БИК банка", inp("bic", { placeholder: "определится по счёту", autocapitalize: "characters", class: "mono" }), { name: "bic" }),
      ibanField(), debitField(), amountField(), purposeField());
  } else if (k === "counterparty") {
    const list = h("div", { class: "cp-pick", role: "radiogroup", "aria-label": "Контрагент" }, o.counterparties.map((c) =>
      h("label", { class: "cp-opt" }, h("input", { type: "radio", name: "counterparty", value: c.id, checked: payS.cp === c.id,
        onchange: () => { payS.cp = c.id; renderPayForm(); } }),
        avatar(c.name), h("span", { class: "cp-opt-t" }, h("b", {}, c.name), h("small", {}, `УНП ${c.unp} · ${iban(c.account)}`)))));
    const cp = o.counterparties.find((c) => c.id === payS.cp);
    rows.push(h("div", { class: "f wide", "data-f": "counterparty" }, h("span", { class: "f-l" }, "Кому"), list, fieldErr("counterparty")),
      debitField(), amountField(), purposeField({ chips: cp ? lastPurposes(cp.name) : [] }));
  } else if (k === "card") {
    rows.push(cardField(), field("Получатель", inp("holder", { placeholder: "Фамилия Имя" }), { name: "holder", wide: true }),
      debitField(), amountField(), purposeField({ required: false, placeholder: "Перевод собственных средств ИП на карточку" }),
      h("p", { class: "pay-note wide" }, "ИП может переводить на карточку собственные средства. Зарплату работникам перечисляют с назначением «Заработная плата за …» — по ней банк проверит удержанный подоходный налог и взносы."));
  } else if (k === "erip") {
    const svc = o.erip.find((x) => x.id === payS.svc);
    if (!svc) {
      const q = h("input", { type: "search", class: "erip-q", placeholder: "Найти услугу: налог, МТС, аренда…", value: payS.eripQ, "aria-label": "Поиск услуги в ЕРИП" });
      const listBox = h("div", { class: "erip-list" });
      const paint = () => {
        const t = q.value.trim().toLowerCase();
        payS.eripQ = q.value;
        const found = o.erip.filter((x) => !t || `${x.group} ${x.name}`.toLowerCase().includes(t));
        const groups = [...new Set(found.map((x) => x.group))];
        listBox.replaceChildren(...(groups.length ? groups.map((g) => h("div", { class: "erip-g" }, h("span", { class: "erip-gt" }, g),
          found.filter((x) => x.group === g).map((x) => h("button", { type: "button", class: "erip-s", onclick: () => { payS.svc = x.id; renderPayForm(); } },
            h("span", { html: icon("erip", 20) }), h("span", {}, x.name), h("span", { class: "erip-go", html: icon("next", 16) })))))
          : [h("p", { class: "muted" }, "Такой услуги в демо-каталоге нет")]));
      };
      q.oninput = paint;
      paint();
      rows.push(h("div", { class: "f wide", "data-f": "service" }, h("span", { class: "f-l erip-l" }, h("span", { html: icon("search", 18) }), "Каталог ЕРИП"), q, listBox, fieldErr("service")));
      setTimeout(() => q.focus(), 30);
    } else {
      rows.push(h("div", { class: "erip-chosen wide" }, h("span", { html: icon("erip", 22) }),
        h("span", {}, h("small", {}, `ЕРИП · ${svc.group}`), h("b", {}, svc.name)),
        h("button", { type: "button", class: "link-btn", onclick: () => { payS.svc = null; renderPayForm(); } }, "Изменить")),
        field(svc.field, inp("erip_value", { value: svc.own_unp ? o.own_unp : "", placeholder: svc.hint, inputmode: /\d/.test(svc.hint) ? "tel" : "text" }),
          { name: "erip_value", hint: svc.own_unp ? "Подставлен ваш УНП" : svc.hint, wide: true }),
        debitField(), amountField(), purposeField({ required: false, placeholder: "Комментарий к платежу" }));
    }
  } else if (k === "own") {
    const from = payS.debit || o.accounts[0];
    const to = h("select", { name: "to", id: "pf-to" }, accountOptions(null, from));
    rows.push(debitField("С какого счёта"), field("На какой счёт", to, { name: "to" }), amountField(),
      purposeField({ required: false, placeholder: "Перевод собственных средств между своими счетами" }));
  }
  const goBtn = h("button", { type: "submit", class: "btn-main pay-go" }, "Продолжить");
  form.replaceChildren(h("div", { class: "pay-grid" }, ...rows),
    h("div", { class: "pay-foot" }, goBtn, h("span", { class: "pay-safe", html: icon("journal", 18) + "<span>Деньги не уйдут, пока вы не подтвердите черновик и не введёте код из SMS</span>" })));
  form.onsubmit = submitPay;
}

function setErr(name, text) {
  const e = document.querySelector(`#pay-form .f-err[data-for="${name}"]`);
  if (!e) return;
  e.textContent = text || "";
  e.closest(".f")?.classList.toggle("bad", !!text);
}

async function submitPay(e) {
  e.preventDefault();
  if (state.busy) return toast("Подождите, предыдущий запрос ещё выполняется");
  const form = $("#pay-form");
  const body = { kind: payS.kind, ...Object.fromEntries(new FormData(form).entries()) };
  form.querySelectorAll(".f-err").forEach((x) => setErr(x.dataset.for, ""));
  const btn = form.querySelector(".pay-go");
  btn.disabled = true; btn.textContent = "Проверяю…";
  let v;
  try {
    v = await fetch(`/api/pay/validate?client_id=${state.client}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) => r.json());
  } catch { v = null; }
  btn.disabled = false; btn.textContent = "Продолжить";
  if (!v) return toast("Нет связи с банком. Ничего не отправлено.");
  if (!v.ok) {
    for (const [k2, t] of Object.entries(v.errors)) setErr(k2, t);
    const first = form.querySelector(".f.bad input, .f.bad select, .f.bad textarea");
    first?.focus();
    if (!first) toast(Object.values(v.errors)[0]);
    return;
  }
  // Форма сворачивается в строку «что и кому», ниже — шаги и карточка черновика, как в чате.
  form.classList.add("collapsed");
  const res = $("#pay-result");
  res.replaceChildren(h("div", { class: "pay-sum" },
    h("span", { class: "pay-sum-i", html: icon(PAY_KINDS.find((x) => x.k === payS.kind).i, 22) }),
    h("span", { class: "pay-sum-t" }, h("b", {}, `${fmt(v.amount)} · ${v.summary}`), h("small", {}, v.purpose)),
    h("button", { type: "button", class: "link-btn", onclick: () => { res.replaceChildren(); renderPayForm(); } }, "Изменить")));
  const el = h("div", { class: "a pay-flow" });
  res.append(el);
  await run(`/api/pay?client_id=${state.client}`, body, el, (ev) => {
    if (ev.type === "answer" && ev.form_errors) {
      form.classList.remove("collapsed");
      for (const [k2, t] of Object.entries(ev.form_errors)) setErr(k2, t);
    }
  });
  res.append(h("div", { class: "pay-after" },
    h("button", { type: "button", class: "btn-outline", onclick: () => { res.replaceChildren(); payS.cp = null; payS.svc = null; renderPayForm(); window.scrollTo(0, 0); } }, "Новый платёж"),
    h("button", { type: "button", class: "link-btn", onclick: () => go("docs") }, "Все документы")));
  requestAnimationFrame(() => res.querySelector(".order, .bubble")?.scrollIntoView({ behavior: calm.matches ? "auto" : "smooth", block: "start" }));
}
