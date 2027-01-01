import { interpretPost } from "./api.js";
import { makeElement, renderArticle, t } from "./ui.js";

const states = new WeakMap();
const knownErrors = new Set([
  "expiredResult",
  "interpretationDisabled",
  "interpretationTimeout",
  "interpretationNoProvider",
]);

export function createInterpretationControls(post, job) {
  if (!states.has(post)) {
    states.set(post, { open: false, pending: false, summary: "", summaryHtml: "", answer: "", answerHtml: "", question: "", error: "" });
  }
  const state = states.get(post);
  const button = makeElement("button", "translation-toggle", t("interpretationTitle"));
  button.type = "button";
  button.setAttribute("aria-controls", "post-interpretation");
  const panel = makeElement("section", "post-interpretation");
  panel.id = "post-interpretation";
  panel.setAttribute("aria-label", t("interpretationTitle"));
  const summary = makeElement("div", "interpretation-answer");
  const answer = makeElement("div", "interpretation-answer");
  answer.setAttribute("role", "status");
  const form = makeElement("form", "interpretation-form");
  const input = makeElement("input");
  input.type = "text";
  input.placeholder = t("interpretationPlaceholder");
  input.setAttribute("aria-label", t("interpretationPlaceholder"));
  input.value = state.question;
  input.addEventListener("input", () => { state.question = input.value; });
  const submit = makeElement("button", "translation-toggle", t("interpretationAsk"));
  submit.type = "submit";
  form.append(input, submit);
  panel.append(summary, answer, form);

  state.render = () => {
    panel.hidden = !state.open;
    button.setAttribute("aria-expanded", String(state.open));
    submit.disabled = state.pending;
    summary.replaceChildren(state.summaryHtml ? renderArticle(state.summaryHtml) : state.summary);
    summary.hidden = !state.summary;
    if (!state.pending && !state.error && state.answerHtml) {
      answer.replaceChildren(renderArticle(state.answerHtml));
    } else {
      answer.textContent = state.pending ? t("interpretationLoading")
        : state.error ? t(state.error) : state.answer;
    }
    answer.hidden = !(state.pending || state.error || state.answer);
  };

  async function ask(question) {
    if (state.pending) return;
    state.pending = true;
    state.error = "";
    state.render();
    try {
      const result = await interpretPost(job, question);
      if (result.ai_summary != null) {
        state.summary = result.ai_summary;
        state.summaryHtml = result.ai_summary_html;
      }
      state.answer = question ? result.answer : "";
      state.answerHtml = question ? result.answer_html : "";
    } catch (error) {
      state.error = knownErrors.has(error?.message) ? error.message : "interpretationFailed";
    } finally {
      state.pending = false;
      state.render();
    }
  }

  button.addEventListener("click", () => {
    state.open = !state.open;
    state.render();
    if (state.open && !state.summary && !state.error) void ask("");
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void ask(state.question.trim());
  });
  state.render();
  return { button, panel };
}
