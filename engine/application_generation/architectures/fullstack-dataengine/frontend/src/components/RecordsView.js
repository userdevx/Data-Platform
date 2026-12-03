import { api } from "../api.js";

export async function RecordsView() {
  const section = document.createElement("section");
  if (!api.signedIn()) { location.hash = "#/"; return section; }
  section.innerHTML = `
    <h1>Records</h1>
    <form>
      <input name="category" placeholder="Category (e.g. fitness)" required />
      <input name="data_type" placeholder="Type (e.g. distance)" required />
      <input name="value" placeholder="Value" required />
      <input name="unit" placeholder="Unit (e.g. mi)" required />
      <button>Add</button>
      <p class="error" role="alert"></p>
    </form>
    <ul></ul>`;
  const list = section.querySelector("ul");
  const form = section.querySelector("form");
  const refresh = async () => {
    list.replaceChildren(...(await api.listRecords()).map((record) => {
      const item = document.createElement("li");
      item.textContent = `${record.category} · ${record.data_type}: ${record.content} ${record.unit} `;
      const remove = document.createElement("button");
      remove.textContent = "Delete";
      remove.addEventListener("click", async () => { await api.deleteRecord(record.entity_id); await refresh(); });
      item.append(remove);
      return item;
    }));
  };
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api.createRecord({ category: form.category.value, data_type: form.data_type.value, value: form.value.value, unit: form.unit.value });
      form.reset(); await refresh();
    } catch (failure) { form.querySelector(".error").textContent = failure.message; }
  });
  await refresh();
  return section;
}
