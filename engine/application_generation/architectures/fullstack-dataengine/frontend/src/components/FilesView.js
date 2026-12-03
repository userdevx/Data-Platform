import { api } from "../api.js";

export async function FilesView() {
  const section = document.createElement("section");
  if (!api.signedIn()) { location.hash = "#/"; return section; }
  section.innerHTML = `
    <h1>Files</h1>
    <input type="file" name="upload" />
    <p class="error" role="alert"></p>
    <ul></ul>`;
  const list = section.querySelector("ul");
  const refresh = async () => {
    list.replaceChildren(...(await api.listFiles()).map((file) => {
      const item = document.createElement("li");
      item.textContent = `${file.name} (${file.size} bytes)`;
      return item;
    }));
  };
  section.querySelector("input").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    try { await api.uploadFile(file); await refresh(); }
    catch (failure) { section.querySelector(".error").textContent = failure.message; }
  });
  await refresh();
  return section;
}
