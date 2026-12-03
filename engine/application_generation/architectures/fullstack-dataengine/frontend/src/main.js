import { api } from "./api.js";
import { route, start } from "./router.js";
import { LoginView } from "./components/LoginView.js";
import { RecordsView } from "./components/RecordsView.js";
import { FilesView } from "./components/FilesView.js";

route("/", LoginView);
route("/records", RecordsView);
route("/files", FilesView);

document.getElementById("nav").innerHTML =
  `<a href="#/records">Records</a><a href="#/files">Files</a><a href="#/" id="logout">Sign out</a>`;
document.getElementById("logout").addEventListener("click", () => { void api.logout(); });

start(document.getElementById("app"));
