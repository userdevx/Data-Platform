import { api } from "../api.js";

export function LoginView() {
  const form = document.createElement("form");
  form.innerHTML = `
    <h1>Sign in</h1>
    <input name="username" placeholder="Username" required />
    <input name="password" type="password" placeholder="Password (8+ characters)" required />
    <button name="login">Sign in</button>
    <button name="register" type="button">Create account</button>
    <p class="error" role="alert"></p>`;
  const error = form.querySelector(".error");
  const values = () => [form.username.value, form.password.value];
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try { await api.login(...values()); location.hash = "#/records"; }
    catch (failure) { error.textContent = failure.message; }
  });
  form.register.addEventListener("click", async () => {
    try { await api.register(...values()); await api.login(...values()); location.hash = "#/records"; }
    catch (failure) { error.textContent = failure.message; }
  });
  return form;
}
