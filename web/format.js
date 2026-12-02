const NB = " ";

export function fmt(minor, { sign = false, cur = true } = {}) {
  if (minor == null) return "—";
  const neg = minor < 0;
  const m = Math.abs(Math.round(minor));
  const rub = String(Math.floor(m / 100)).replace(/\B(?=(\d{3})+(?!\d))/g, NB);
  let s = `${rub},${String(m % 100).padStart(2, "0")}`;
  if (cur) s += `${NB}BYN`;
  if (neg) return "−" + s;
  if (sign && minor > 0) return "+" + s;
  return s;
}

export function short(minor) {
  const r = Math.round(minor / 100);
  const neg = r < 0;
  const s = String(Math.abs(r)).replace(/\B(?=(\d{3})+(?!\d))/g, NB);
  return (neg ? "−" : "") + s;
}

const MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];

export function dm(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
}
export function dayLong(iso) {
  return `${Number(iso.slice(8, 10))} ${MONTHS[Number(iso.slice(5, 7)) - 1]}`;
}
export function hm(iso) {
  return iso.slice(11, 16);
}

export function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

export function richText(s) {
  return esc(s)
    .split(/\n{2,}/)
    .map((p) => `<p>${p.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/\n/g, "<br>")}</p>`)
    .join("");
}

export function plural(n, one, few, many) {
  const n10 = n % 10, n100 = n % 100;
  const w = n10 === 1 && n100 !== 11 ? one : n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14) ? few : many;
  return `${n} ${w}`;
}

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "html") el.innerHTML = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return el;
}
