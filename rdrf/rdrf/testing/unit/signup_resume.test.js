const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
  path.join(__dirname, "../../static/js/signup_resume.js"),
  "utf8",
);

function setup(hash) {
  const listeners = {};
  const tokenInput = { value: "" };
  const location = { hash, pathname: "/signup/resume/link/id/" };
  const form = { addEventListener: (event, handler) => { listeners[event] = handler; } };
  const context = {
    document: {
      getElementById: (id) => id === "resume-form" ? form : tokenInput,
    },
    window: {
      location,
      addEventListener: (event, handler) => { listeners[event] = handler; },
    },
    history: {
      replaceState: (_state, _title, url) => {
        assert.equal(url, location.pathname);
        location.hash = "";
      },
    },
  };
  vm.runInNewContext(script, context);
  return { listeners, location, tokenInput };
}

test("captures the initial link token and removes it from the URL", () => {
  const { location, tokenInput } = setup("#first-token");
  assert.equal(tokenInput.value, "first-token");
  assert.equal(location.hash, "");
});

test("captures a link opened in an existing tab", () => {
  const { listeners, location, tokenInput } = setup("");
  location.hash = "#new-token";
  listeners.hashchange();
  assert.equal(tokenInput.value, "new-token");
  assert.equal(location.hash, "");
});

test("captures a new fragment even if the form is submitted immediately", () => {
  const { listeners, location, tokenInput } = setup("#old-token");
  location.hash = "#new-token";
  listeners.submit();
  listeners.hashchange();
  assert.equal(tokenInput.value, "new-token");
  assert.equal(location.hash, "");
});
