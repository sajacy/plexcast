/* Tiny zero-build DOM helpers shared by player.js and remote.js */

const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => root.querySelectorAll(sel);
const icon = (name, cls = '') => `<svg${cls ? ` class="${cls}"` : ''} viewBox="0 0 24 24"><use href="#ic-${name}"/></svg>`;
const FALLBACK_ART = '/car/favicon-512x512.png';
const artImg = (src, props = {}) => el('img', {
  ...props,
  src: src || FALLBACK_ART,
  onerror: (e) => { e.target.onerror = null; e.target.src = FALLBACK_ART; },
});

function el(tag, props, ...children) {
  const node = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === 'cls') node.className = v;
      else if (k === 'text') node.textContent = v;
      else if (k === 'html') node.innerHTML = v;
      else if (k === 'data') Object.assign(node.dataset, v);
      else if (k === 'style' && typeof v === 'object') Object.assign(node.style, v);
      else if (k.startsWith('on') && typeof v === 'function') node[k] = v;
      else if (k in node) node[k] = v;
      else node.setAttribute(k, v === true ? '' : String(v));
    }
  }
  const add = (c) => {
    if (c === undefined || c === null || c === false) return;
    if (Array.isArray(c)) c.forEach(add);
    else node.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
  };
  children.forEach(add);
  return node;
}

function mount(parent, ...children) {
  if (!parent) return parent;
  parent.textContent = '';
  const add = (c) => {
    if (c === undefined || c === null || c === false) return;
    if (Array.isArray(c)) c.forEach(add);
    else parent.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
  };
  children.forEach(add);
  return parent;
}

function createTheme({key = 'plexcast_theme', onApply, listenMessage = false} = {}) {
  const mql = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;
  const apply = (announce = false) => {
    const pref = localStorage.getItem(key) || 'auto';
    const effective = pref === 'auto' ? (mql && mql.matches ? 'light' : 'dark') : pref;
    document.documentElement.dataset.theme = effective;
    onApply?.({pref, effective, announce});
  };
  const cycle = () => {
    const cur = localStorage.getItem(key) || 'auto';
    localStorage.setItem(key, cur === 'auto' ? 'light' : (cur === 'light' ? 'dark' : 'auto'));
    apply(true);
  };
  if (mql && mql.addEventListener) mql.addEventListener('change', () => apply(false));
  window.addEventListener('storage', (e) => { if (e.key === key) apply(false); });
  if (listenMessage) {
    window.addEventListener('message', (e) => {
      if (e.origin === location.origin && e.data?.type === 'plexcast_theme') apply(false);
    });
  }
  apply(false);
  return {apply, cycle};
}
