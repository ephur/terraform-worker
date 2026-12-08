// Sorts a table's rows by the column whose heading button was clicked:
// numbers before text, rows without a value last. Values are JSON in data-v.

function cellValue(cell) {
  const raw = cell && cell.getAttribute("data-v");
  return raw === null || raw === undefined ? null : JSON.parse(raw);
}

function compareValues(a, b) {
  const na = typeof a === "number", nb = typeof b === "number";
  if (na && nb) return a - b;
  if (na) return -1;
  if (nb) return 1;
  a = String(a); b = String(b);
  return a < b ? -1 : a > b ? 1 : 0;
}

function sortByColumn(event) {
  const button = event.target.closest && event.target.closest("button[data-sort]");
  if (!button) return;
  const th = button.closest("th"), table = th.closest("table");
  const column = Array.prototype.indexOf.call(th.parentNode.children, th);
  const ascending = th.getAttribute("aria-sort") !== "ascending";
  table.querySelectorAll("th[aria-sort]").forEach((h) => h.removeAttribute("aria-sort"));
  th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
  const body = table.tBodies[0];
  const rows = Array.from(body.rows);
  rows.sort((r1, r2) => {
    const a = cellValue(r1.cells[column]), b = cellValue(r2.cells[column]);
    if (a === null || b === null) return a === null ? (b === null ? 0 : 1) : -1;
    return ascending ? compareValues(a, b) : compareValues(b, a);
  });
  rows.forEach((row) => body.appendChild(row));
}

document.addEventListener("click", sortByColumn);
