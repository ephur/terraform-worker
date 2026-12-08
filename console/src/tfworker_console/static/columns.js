// A bulk preview's column picker: every message field can be a column, those
// that differ are shown by default, and the fields ticked or unticked against
// that default are kept in this browser.

const KEY = "tfworker.bulk.columns";

function toLookup(list) {
  const found = Object.create(null);
  (list || []).forEach((p) => { if (typeof p === "string") found[p] = true; });
  return found;
}

function loadColumnChoice() {
  try {
    const choice = JSON.parse(localStorage.getItem(KEY));
    if (choice && typeof choice === "object" && !Array.isArray(choice)) {
      return { added: toLookup(choice.added), removed: toLookup(choice.removed) };
    }
  } catch (e) {
    // unreadable storage starts from the default columns
  }
  return { added: toLookup(), removed: toLookup() };
}

function saveColumnChoice(choice) {
  try {
    localStorage.setItem(KEY, JSON.stringify({
      added: Object.keys(choice.added), removed: Object.keys(choice.removed)
    }));
  } catch (e) {
    // storage can be off; the choice then lasts this page
  }
}

function pickerBoxes(picker) {
  return Array.from(picker.querySelectorAll("input[type=checkbox]"));
}

function pickerTable(picker) {
  return picker.closest(".bulk-tools").nextElementSibling.querySelector("table");
}

function applyColumns(picker) {
  const table = pickerTable(picker);
  const heads = Array.from(table.tHead.rows[0].cells);
  const choice = loadColumnChoice();
  let shown = 0;
  pickerBoxes(picker).forEach((box) => {
    const path = box.value;
    let on = box.hasAttribute("data-default");
    if (choice.added[path]) on = true;
    if (choice.removed[path]) on = false;
    box.checked = on;
    if (on) shown += 1;
    heads.forEach((th, index) => {
      if (th.getAttribute("data-col") !== path) return;
      th.hidden = !on;
      if (!on) th.removeAttribute("aria-sort");
      Array.from(table.tBodies[0].rows).forEach((row) => {
        if (row.cells[index]) row.cells[index].hidden = !on;
      });
    });
  });
  picker.querySelector("[data-colcount]").textContent = String(shown);
}

function onColumnToggle(event) {
  const box = event.target;
  if (box.type !== "checkbox") return;
  const choice = loadColumnChoice(), path = box.value;
  const byDefault = box.hasAttribute("data-default");
  delete choice.added[path];
  delete choice.removed[path];
  if (box.checked && !byDefault) choice.added[path] = true;
  if (!box.checked && byDefault) choice.removed[path] = true;
  saveColumnChoice(choice);
  applyColumns(event.currentTarget);
}

function resetColumns(event) {
  const picker = event.currentTarget.closest("[data-colpick]");
  const choice = loadColumnChoice();
  pickerBoxes(picker).forEach((box) => {
    delete choice.added[box.value];
    delete choice.removed[box.value];
  });
  saveColumnChoice(choice);
  applyColumns(picker);
}

function filterColumns(event) {
  const picker = event.currentTarget.closest("[data-colpick]");
  const needle = event.currentTarget.value.trim().toLowerCase();
  pickerBoxes(picker).forEach((box) => {
    box.parentNode.hidden = needle !== "" && !box.value.toLowerCase().includes(needle);
  });
}

function closeOnEscape(event) {
  const picker = event.currentTarget;
  if (event.key !== "Escape" || !picker.open) return;
  picker.open = false;
  picker.querySelector("summary").focus();
}

function closePickersOnOutsideClick(event) {
  document.querySelectorAll("[data-colpick][open]").forEach((picker) => {
    if (!picker.contains(event.target)) picker.open = false;
  });
}

function setupColumnPicker(picker) {
  if (picker.hasAttribute("data-ready")) return;
  picker.setAttribute("data-ready", "");
  applyColumns(picker);
  picker.addEventListener("change", onColumnToggle);
  picker.querySelector("[data-colreset]").addEventListener("click", resetColumns);
  picker.querySelector("[data-colfilter]").addEventListener("input", filterColumns);
  picker.addEventListener("keydown", closeOnEscape);
  const note = picker.closest(".bulk-tools").parentNode.querySelector("[data-colnote]");
  if (note) note.hidden = true;
  picker.hidden = false;
}

function setupColumnPickers(root) {
  (root || document).querySelectorAll("[data-colpick]").forEach(setupColumnPicker);
}

document.addEventListener("htmx:load", (event) => setupColumnPickers(event.target));
document.addEventListener("click", closePickersOnOutsideClick);
setupColumnPickers();
