// Sorts a table's rows by the column whose heading button was clicked:
// numbers before text, rows without a value last. Values are JSON in data-v.
(function () {
  if (window.tfworkerSort) return;
  window.tfworkerSort = true;
  function value(cell) {
    var raw = cell && cell.getAttribute("data-v");
    return raw === null || raw === undefined ? null : JSON.parse(raw);
  }
  function compare(a, b) {
    var na = typeof a === "number", nb = typeof b === "number";
    if (na && nb) return a - b;
    if (na) return -1;
    if (nb) return 1;
    a = String(a); b = String(b);
    return a < b ? -1 : a > b ? 1 : 0;
  }
  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("button[data-sort]");
    if (!button) return;
    var th = button.closest("th"), table = th.closest("table");
    var column = Array.prototype.indexOf.call(th.parentNode.children, th);
    var ascending = th.getAttribute("aria-sort") !== "ascending";
    table.querySelectorAll("th[aria-sort]").forEach(function (h) { h.removeAttribute("aria-sort"); });
    th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
    var body = table.tBodies[0];
    var rows = Array.prototype.slice.call(body.rows);
    rows.sort(function (r1, r2) {
      var a = value(r1.cells[column]), b = value(r2.cells[column]);
      if (a === null || b === null) return a === null ? (b === null ? 0 : 1) : -1;
      return ascending ? compare(a, b) : compare(b, a);
    });
    rows.forEach(function (row) { body.appendChild(row); });
  });
})();

// A bulk preview's column picker: every message field can be a column, those
// that differ are shown by default, and the fields ticked or unticked against
// that default are kept in this browser.
(function () {
  if (window.tfworkerColumns) return;
  window.tfworkerColumns = true;
  var KEY = "tfworker.bulk.columns";
  function set(list) {
    var found = Object.create(null);
    (list || []).forEach(function (p) { if (typeof p === "string") found[p] = true; });
    return found;
  }
  function saved() {
    try {
      var choice = JSON.parse(localStorage.getItem(KEY));
      return choice && typeof choice === "object" && !Array.isArray(choice)
        ? { added: set(choice.added), removed: set(choice.removed) }
        : { added: set(), removed: set() };
    } catch (e) {
      return { added: set(), removed: set() };
    }
  }
  function save(choice) {
    try {
      localStorage.setItem(KEY, JSON.stringify({
        added: Object.keys(choice.added), removed: Object.keys(choice.removed)
      }));
    } catch (e) { /* storage can be off; the choice then lasts this page */ }
  }
  function setup(picker) {
    if (picker.hasAttribute("data-ready")) return;
    picker.setAttribute("data-ready", "");
    var table = picker.closest(".bulk-tools").nextElementSibling.querySelector("table");
    var boxes = Array.prototype.slice.call(picker.querySelectorAll("input[type=checkbox]"));
    var count = picker.querySelector("[data-colcount]");
    var heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
    function show() {
      var choice = saved(), shown = 0;
      boxes.forEach(function (b) {
        var path = b.value, on = b.hasAttribute("data-default");
        if (choice.added[path]) on = true;
        if (choice.removed[path]) on = false;
        b.checked = on;
        if (on) shown += 1;
        heads.forEach(function (th, index) {
          if (th.getAttribute("data-col") !== path) return;
          th.hidden = !on;
          if (!on) th.removeAttribute("aria-sort");
          Array.prototype.forEach.call(table.tBodies[0].rows, function (row) {
            if (row.cells[index]) row.cells[index].hidden = !on;
          });
        });
      });
      count.textContent = String(shown);
    }
    show();
    picker.addEventListener("change", function (event) {
      var box = event.target;
      if (box.type !== "checkbox") return;
      var choice = saved(), path = box.value, byDefault = box.hasAttribute("data-default");
      delete choice.added[path];
      delete choice.removed[path];
      if (box.checked && !byDefault) choice.added[path] = true;
      if (!box.checked && byDefault) choice.removed[path] = true;
      save(choice);
      show();
    });
    picker.querySelector("[data-colreset]").addEventListener("click", function () {
      var choice = saved();
      boxes.forEach(function (b) {
        delete choice.added[b.value];
        delete choice.removed[b.value];
      });
      save(choice);
      show();
    });
    picker.querySelector("[data-colfilter]").addEventListener("input", function (event) {
      var needle = event.target.value.trim().toLowerCase();
      boxes.forEach(function (b) {
        b.parentNode.hidden = needle !== "" && b.value.toLowerCase().indexOf(needle) < 0;
      });
    });
    picker.addEventListener("keydown", function (event) {
      if (event.key !== "Escape" || !picker.open) return;
      picker.open = false;
      picker.querySelector("summary").focus();
    });
    var note = picker.closest(".bulk-tools").parentNode.querySelector("[data-colnote]");
    if (note) note.hidden = true;
    picker.hidden = false;
  }
  function start(root) {
    (root || document).querySelectorAll("[data-colpick]").forEach(setup);
  }
  document.addEventListener("htmx:load", function (event) { start(event.target); });
  document.addEventListener("click", function (event) {
    document.querySelectorAll("[data-colpick][open]").forEach(function (picker) {
      if (!picker.contains(event.target)) picker.open = false;
    });
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", function () { start(); });
  else start();
})();
