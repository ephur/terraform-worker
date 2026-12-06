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
