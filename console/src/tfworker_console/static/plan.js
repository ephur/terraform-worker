// The plan page's address filters and its expand and collapse all buttons.
(function () {
  if (window.tfworkerPlan) return;
  window.tfworkerPlan = true;
  document.addEventListener("input", function (event) {
    var selector = event.target.getAttribute && event.target.getAttribute("data-filter");
    if (!selector) return;
    var q = event.target.value.toLowerCase();
    document.querySelectorAll(selector).forEach(function (item) {
      var text = (item.getAttribute("data-filter-text") || item.textContent).toLowerCase();
      item.hidden = Boolean(q) && text.indexOf(q) < 0;
    });
    document.querySelectorAll(".res-group").forEach(function (group) {
      var items = group.querySelectorAll(selector.split(" ").pop());
      if (!items.length) return;
      group.hidden = Array.prototype.every.call(items, function (item) { return item.hidden; });
    });
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("[data-open-all],[data-close-all]");
    if (!button) return;
    var open = button.hasAttribute("data-open-all");
    var selector = button.getAttribute(open ? "data-open-all" : "data-close-all");
    document.querySelectorAll(selector).forEach(function (item) {
      if (!item.hidden) item.open = open;
    });
  });
})();
