// Small progressive enhancements for the pricing / recovery page.
(function () {
  const form = document.getElementById("pricing-form");
  if (!form) return;

  const boxes = Array.from(form.querySelectorAll('input[name="product_ids"]'));

  form.querySelector("[data-select-all]")?.addEventListener("click", () => {
    boxes.forEach((box) => { box.checked = true; });
  });
  form.querySelector("[data-clear-all]")?.addEventListener("click", () => {
    boxes.forEach((box) => { box.checked = false; });
  });

  form.addEventListener("submit", (event) => {
    if (!boxes.some((box) => box.checked)) {
      event.preventDefault();
      alert("请至少选择一个商品。");
    }
  });

  document.querySelectorAll("form.undo-form").forEach((undoForm) => {
    undoForm.addEventListener("submit", (event) => {
      const question = undoForm.dataset.confirm || "确定撤销此批次？";
      if (!window.confirm(question)) {
        event.preventDefault();
      }
    });
  });
})();
