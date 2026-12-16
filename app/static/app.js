if (document.body.classList.contains("demo")) {
  const stubText = "В демоверсии — недоступно";
  document.querySelectorAll("form button[type='submit'], form button:not([type]), a.button").forEach((node) => {
    const stub = document.createElement("span");
    stub.className = "demo-stub";
    stub.textContent = stubText;
    node.replaceWith(stub);
  });
  document.querySelectorAll("input:not([type=hidden]), textarea, select").forEach((el) => {
    if (el.type === "file" || el.type === "checkbox" || el.tagName === "SELECT") {
      el.disabled = true;
    } else {
      el.readOnly = true;
    }
  });
  document.querySelectorAll("form").forEach((form) => {
    form.addEventListener("submit", (event) => event.preventDefault());
  });
}

document.querySelectorAll("[data-tabs]").forEach((root) => {
  const buttons = root.querySelectorAll("[data-tab]");
  const panes = root.querySelectorAll("[data-pane]");
  const counter = document.querySelector("#counter");
  const show = (name) => {
    buttons.forEach((button) => button.classList.toggle("on", button.dataset.tab === name));
    panes.forEach((pane) => {
      pane.hidden = pane.dataset.pane !== name;
    });
    const area = root.querySelector(`[data-pane="${name}"] textarea`);
    if (counter && area) counter.textContent = `${area.value.length} знаков в текущей площадке`;
  };
  buttons.forEach((button) => button.addEventListener("click", () => show(button.dataset.tab)));
  root.querySelectorAll("textarea").forEach((area) => {
    area.addEventListener("input", () => {
      const pane = area.closest("[data-pane]");
      if (pane && !pane.hidden && counter) counter.textContent = `${area.value.length} знаков в текущей площадке`;
    });
  });
  show("telegram");
});
