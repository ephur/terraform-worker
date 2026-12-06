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
// that differ are shown by default, and the choice is kept in this browser.
(function () {
  if (window.tfworkerColumns) return;
  window.tfworkerColumns = true;
  var KEY = "tfworker.bulk.columns";
  function saved() {
    try {
      var list = JSON.parse(localStorage.getItem(KEY));
      return Array.isArray(list) ? list : null;
    } catch (e) {
      return null;
    }
  }
  function save(list) {
    try {
      if (list === null) localStorage.removeItem(KEY);
      else localStorage.setItem(KEY, JSON.stringify(list));
    } catch (e) { /* storage can be off; the choice then lasts this page */ }
  }
  function setup(picker) {
    var table = picker.parentNode.nextElementSibling.querySelector("table");
    var boxes = Array.prototype.slice.call(picker.querySelectorAll("input[type=checkbox]"));
    var count = picker.querySelector("[data-colcount]");
    function show(paths) {
      var on = {};
      paths.forEach(function (p) { on[p] = true; });
      boxes.forEach(function (b) { b.checked = !!on[b.value]; });
      table.querySelectorAll("[data-col]").forEach(function (cell) {
        cell.hidden = !on[cell.getAttribute("data-col")];
      });
      count.textContent = String(paths.filter(function (p) {
        return boxes.some(function (b) { return b.value === p; });
      }).length);
    }
    function defaults() {
      return boxes.filter(function (b) { return b.hasAttribute("data-default"); })
        .map(function (b) { return b.value; });
    }
    var stored = saved();
    var known = stored && stored.filter(function (p) {
      return boxes.some(function (b) { return b.value === p; });
    });
    show(known && known.length ? known : defaults());
    picker.addEventListener("change", function (event) {
      if (event.target.type !== "checkbox") return;
      var paths = boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.value; });
      save(paths);
      show(paths);
    });
    picker.querySelector("[data-colreset]").addEventListener("click", function () {
      save(null);
      show(defaults());
    });
    picker.querySelector("[data-colfilter]").addEventListener("input", function (event) {
      var needle = event.target.value.trim().toLowerCase();
      boxes.forEach(function (b) {
        b.parentNode.hidden = needle !== "" && b.value.toLowerCase().indexOf(needle) < 0;
      });
    });
    picker.hidden = false;
  }
  function start() {
    document.querySelectorAll("[data-colpick]").forEach(setup);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
