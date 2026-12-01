// Minimal DOM boundary for dependency-free tests, not a browser/layout substitute.
class Element {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase(); this.children = []; this.listeners = {};
    this.dataset = {}; this.style = {}; this.attributes = {}; this.value = "";
    this._text = ""; this.className = ""; this.open = false; this.checked = true;
    this.clientHeight = 100; this.scrollHeight = 100; this.scrollTop = 0;
    this.classList = {
      contains: name => this.className.split(/\s+/).includes(name),
      add: name => { if (!this.classList.contains(name)) this.className += " " + name; },
      remove: name => { this.className = this.className.split(/\s+/).filter(x => x !== name).join(" "); },
      toggle: (name, force) => {
        const add = force === undefined ? !this.classList.contains(name) : force;
        this.classList[add ? "add" : "remove"](name); return add;
      },
    };
  }
  set textContent(value) { this._text = String(value); this.children.forEach(c => { c.parentElement = null; }); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(""); }
  appendChild(child) { return this.insertBefore(child, null); }
  insertBefore(child, reference) {
    if (child.parentElement) child.parentElement.removeChild(child);
    const at = reference ? this.children.indexOf(reference) : this.children.length;
    this.children.splice(at, 0, child); child.parentElement = this; return child;
  }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); child.parentElement = null; return child; }
  get firstChild() { return this.children[0] || null; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key] ?? null; }
  addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
  dispatchEvent(event) { for (const fn of this.listeners[event.type] || []) fn(event); }
  click() { this.dispatchEvent({ type: "click", preventDefault() {}, stopPropagation() {} }); }
  querySelectorAll(selector) {
    const name = selector.slice(1);
    return this.children.flatMap(c => [...(c.classList.contains(name) ? [c] : []), ...c.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  focus() {}
}
class Document {
  constructor() { this.ids = new Map(); }
  createElement(tag) { const node = new Element(tag); node.ownerDocument = this; return node; }
  getElementById(id) { return this.ids.get(id) || null; }
}
module.exports = { Element, Document };
