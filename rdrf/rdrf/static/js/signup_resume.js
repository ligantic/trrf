(() => {
  const form = document.getElementById("resume-form");
  const tokenInput = document.getElementById("resume-token");

  function captureToken() {
    const token = window.location.hash.slice(1);
    if (token) {
      tokenInput.value = token;
      history.replaceState(null, "", window.location.pathname);
    }
  }

  captureToken();
  window.addEventListener("hashchange", captureToken);
  form.addEventListener("submit", captureToken);
})();
