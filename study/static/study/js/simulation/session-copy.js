(() => {
  "use strict";
  const source = document.getElementById("lv-session-copy");
  if (!source) return;
  const button = document.querySelector('[data-prompt-copy-source="lv-session-copy"]');

  function prepare(subject, response) {
    button.hidden = !subject.trim() || !response.trim();
    source.textContent = button.hidden ? "" : JSON.stringify(`Sujet :\n${subject}\n\nMa réponse :\n${response}`);
  }

  if (document.getElementById("live-studio")) {
    window.HeureuxSessionCopy = prepare;
    return;
  }

  const prompt = JSON.parse(document.getElementById("writing-copy-prompt").textContent);
  const documents = JSON.parse(document.getElementById("writing-copy-documents").textContent);
  const subject = [prompt, ...documents.map((text, i) => `Document ${i + 1} :\n${text}`)].join("\n\n");
  const original = document.getElementById("writing-original-copy");
  if (original) {
    prepare(subject, JSON.parse(original.textContent));
    return;
  }

  const fields = [...document.querySelectorAll("#writing-form [data-writing-word-input]")];
  const update = () => prepare(subject, fields.map(field => field.value).filter(text => text.trim()).join("\n\n"));
  fields.forEach(field => field.addEventListener("input", update));
  window.addEventListener("pageshow", update);
  update();
})();
