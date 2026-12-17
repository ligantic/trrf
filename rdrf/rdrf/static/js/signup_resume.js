(() => {
  const token = window.location.hash.slice(1);
  document.getElementById("resume-token").value = token;
  history.replaceState(null, "", window.location.pathname);
})();
