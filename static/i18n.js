/* Show the dashboard in the language chosen in Settings.

   The page and its scripts are written in English. In another language this
   translates what the page shows (text, and the title, aria-label, placeholder
   and alt attributes) from a catalog keyed by the English text, as the page is
   parsed and whenever the scripts redraw part of it. Text built from pieces is
   matched by patterns whose {0}, {1}… stand for the parts that change. Text the
   catalog does not know (asset names, merchants, numbers) is left as it is.

   Loaded in <head>, after the catalogs, so nothing shows in English first.
   The choice is kept on this device; without one the browser's language decides. */
(function () {
  "use strict";
  const LANGUAGES = [["en", "English"], ["it", "Italiano"]];
  const LOCALES = { en: "en-IE", it: "it-IT" };
  const STORAGE_KEY = "language";

  /* i18n-core:start */
  function compileCatalog(catalog) {
    const strings = new Map(Object.entries((catalog && catalog.strings) || {}));
    const patterns = ((catalog && catalog.patterns) || []).map(([english, translation]) => {
      const pieces = english.split(/\{(\d+)\}/);
      const order = [];
      let source = "^";
      pieces.forEach((piece, index) => {
        if (index % 2) {
          order.push(Number(piece));
          // The last placeholder takes the rest; the others as little as they can.
          source += index === pieces.length - 2 && pieces[pieces.length - 1] === "" ? "([\\s\\S]*)" : "([\\s\\S]*?)";
        } else {
          source += piece.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        }
      });
      const needles = pieces.filter((piece, index) => !(index % 2) && piece.trim());
      const letters = needles.join("").replace(/[^A-Za-z]/g, "").length;
      // A pattern with little fixed text that does not open with a label ("{0} to {1}",
      // "from {0}") would also match names and descriptions: it applies only when its
      // parts are figures, symbols or catalog text.
      const opensWithLabel = /^[^A-Za-z]*[A-Z]/.test(pieces[0]) || /^\W+$/.test(pieces[0]);
      return { re: new RegExp(`${source}$`), order, translation, needles, weight: needles.join("").length, weak: letters < 12 && !opensWithLabel };
    }).sort((a, b) => b.weight - a.weight);
    return { strings, patterns };
  }
  function createTranslator(catalog) {
    const { strings, patterns } = compileCatalog(catalog);
    const cache = new Map();
    function lookup(key) {
      if (strings.has(key)) return strings.get(key);
      // "Label:" or "Label." when only "Label" is in the catalog.
      const punctuated = key.match(/^([\s\S]*?\w)([:.…]+)$/);
      if (punctuated && strings.has(punctuated[1])) return strings.get(punctuated[1]) + punctuated[2];
      for (const pattern of patterns) {
        if (!pattern.needles.every(needle => key.includes(needle))) continue;
        const match = pattern.re.exec(key);
        if (!match) continue;
        if (pattern.weak && !match.slice(1).every(part => /\d/.test(part) || !/[A-Za-z]{2}/.test(part) || translate(part) !== null)) continue;
        const values = {};
        pattern.order.forEach((placeholder, index) => { values[placeholder] = match[index + 1]; });
        return pattern.translation.replace(/\{(\d+)\}/g, (_whole, placeholder) => translatePart(values[placeholder] ?? ""));
      }
      return null;
    }
    // A part a pattern leaves open may itself be catalog text (" · 3 hidden").
    function translatePart(value) {
      // Adjacent placeholders hand over several " · " segments at once: one at a time.
      const segments = value.split(/(?= · )/).filter(Boolean);
      if (segments.length > 1) return segments.map(translatePart).join("");
      const trimmed = value.trim();
      if (!trimmed) return value;
      const translated = translate(trimmed);
      return translated === null ? value : value.replace(trimmed, translated);
    }
    function translate(text) {
      const key = String(text).replace(/\s+/g, " ").trim();
      if (!/[A-Za-z]{2}/.test(key)) return null;
      if (cache.has(key)) return cache.get(key);
      const translated = lookup(key);
      if (cache.size > 20000) cache.clear();
      cache.set(key, translated);
      return translated;
    }
    return translate;
  }
  /* i18n-core:end */

  function chosenLanguage() {
    try {
      const stored = window.localStorage.getItem(STORAGE_KEY);
      if (stored && LOCALES[stored]) return stored;
    } catch (error) { /* private mode */ }
    const preferred = (navigator.languages && navigator.languages[0]) || navigator.language || "en";
    return /^it\b/i.test(preferred) ? "it" : "en";
  }
  const language = chosenLanguage();
  const catalog = language === "en" ? null : (window.I18N_CATALOGS || {})[language];
  const translate = catalog ? createTranslator(catalog) : () => null;
  document.documentElement.lang = language;

  window.I18N = {
    language,
    locale: LOCALES[language],
    languages: LANGUAGES,
    t(text) {
      const translated = translate(text);
      return translated === null ? text : translated;
    },
    // A whole sentence with {0}, {1}… translated before its values go in; values
    // may hold HTML and are inserted as they are.
    format(template, values = []) {
      const translated = catalog && Object.prototype.hasOwnProperty.call(catalog.strings || {}, template)
        ? catalog.strings[template] : template;
      return translated.replace(/\{(\d+)\}/g, (_whole, index) => values[index] ?? "");
    },
    setLanguage(next) {
      if (!LOCALES[next]) return;
      try { window.localStorage.setItem(STORAGE_KEY, next); } catch (error) { /* private mode */ }
      window.location.reload();
    },
  };

  function bindLanguageSetting() {
    const select = document.getElementById("setting-language");
    if (!select) return;
    select.value = language;
    select.addEventListener("change", () => window.I18N.setLanguage(select.value));
  }
  if (!catalog) {
    document.addEventListener("DOMContentLoaded", bindLanguageSetting);
    return;
  }

  const ATTRIBUTES = ["title", "aria-label", "placeholder", "alt"];
  const SKIP = new Set(["SCRIPT", "STYLE", "TEXTAREA", "NOSCRIPT"]);
  const writtenText = new WeakMap();
  const writtenAttributes = new WeakMap();

  function skipped(element) {
    return !element || SKIP.has(element.tagName) || Boolean(element.closest("[data-i18n-skip]"));
  }
  function translateText(node) {
    const value = node.nodeValue;
    if (!value || writtenText.get(node) === value || skipped(node.parentElement)) return;
    const translated = translate(value);
    if (translated === null) return;
    const next = value.match(/^\s*/)[0] + translated + value.match(/\s*$/)[0];
    writtenText.set(node, next);
    if (next !== value) node.nodeValue = next;
  }
  function translateAttributes(element) {
    if (skipped(element)) return;
    let written = writtenAttributes.get(element);
    for (const name of ATTRIBUTES) {
      const value = element.getAttribute(name);
      if (!value || (written && written[name] === value)) continue;
      const translated = translate(value);
      if (translated === null) continue;
      if (!written) writtenAttributes.set(element, (written = {}));
      written[name] = translated;
      if (translated !== value) element.setAttribute(name, translated);
    }
  }
  function translateTree(root) {
    if (root.nodeType === Node.TEXT_NODE) {
      translateText(root);
      return;
    }
    if (root.nodeType !== Node.ELEMENT_NODE || skipped(root)) return;
    translateAttributes(root);
    for (const element of root.querySelectorAll("[title], [aria-label], [placeholder], [alt]")) translateAttributes(element);
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) translateText(node);
  }

  const observer = new MutationObserver(records => {
    for (const record of records) {
      if (record.type === "characterData") translateText(record.target);
      else if (record.type === "attributes") translateAttributes(record.target);
      else record.addedNodes.forEach(translateTree);
    }
  });
  observer.observe(document.documentElement, {
    subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRIBUTES,
  });

  // Dialogs show their message outside the page.
  for (const name of ["alert", "confirm", "prompt"]) {
    const native = window[name];
    if (typeof native === "function") {
      window[name] = function (message, ...rest) { return native.call(window, window.I18N.t(message), ...rest); };
    }
  }

  // Hide the page until the first pass, so English never flashes first.
  const pending = document.createElement("style");
  pending.textContent = "html.i18n-pending body { visibility: hidden; }";
  document.head.appendChild(pending);
  document.documentElement.classList.add("i18n-pending");
  function reveal() {
    document.documentElement.classList.remove("i18n-pending");
  }
  window.setTimeout(reveal, 3000);
  document.addEventListener("DOMContentLoaded", () => {
    const title = translate(document.title);
    if (title !== null) document.title = title;
    translateTree(document.body);
    bindLanguageSetting();
    reveal();
  });
})();
