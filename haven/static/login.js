"use strict";
const form = document.getElementById("login");
const error = document.getElementById("error");
const codeLabel = document.getElementById("code");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  error.hidden = true;
  try {
    const reply = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Haven": "1" },
      body: JSON.stringify({
        password: form.password.value,
        code: form.code.value,
        next: new URLSearchParams(location.search).get("next") || "",
      }),
    });
    const data = await reply.json();
    if (reply.ok) {
      location.assign(data.next);
      return;
    }
    const firstAsk = data.need_code && codeLabel.hidden;
    if (data.need_code) codeLabel.hidden = false;
    form.code.value = "";
    // Asking for the code is the next step, not a mistake.
    error.textContent = data.error;
    error.hidden = firstAsk && reply.status === 401 && data.error.startsWith("Enter");
    (codeLabel.hidden ? form.password : form.code).focus();
  } catch {
    error.textContent = "The server did not answer. Check your connection and try again.";
    error.hidden = false;
  }
  button.disabled = false;
});
