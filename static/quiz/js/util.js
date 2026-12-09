export const root = document.getElementById('root');

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key.startsWith('on')) el.addEventListener(key.slice(2).toLowerCase(), value);
    else if (key === 'value') el.value = value;
    else if (key === 'style') el.style.cssText = value;
    else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, value);
  }
  el.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return el;
}

export function storageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Без сховища сайт працює, просто не памʼятатиме вхід після перезавантаження.
  }
}

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export async function api(path, { method = 'GET', body, form } = {}) {
  const headers = { 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content };
  if (body !== undefined) headers['Content-Type'] = 'application/json';

  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: form ?? (body !== undefined ? JSON.stringify(body) : undefined),
    });
  } catch {
    throw new ApiError('Немає звʼязку із сервером', 0);
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(data.error || 'Помилка', response.status);
  return data;
}

export function formatScore(value) {
  return value < 0 ? `−${Math.abs(value)}` : String(value);
}

export function formatDelta(value) {
  return value < 0 ? `−${Math.abs(value)}` : `+${value}`;
}

export function messagePage(title, text) {
  root.replaceChildren(
    h('div', { class: 'center-page' },
      h('h1', {}, title),
      text ? h('p', { class: 'muted' }, text) : null,
      h('a', { class: 'btn', href: '/' }, 'На головну'),
    ),
  );
}
