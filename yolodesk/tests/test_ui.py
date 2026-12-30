"""The web UI in a real browser, against a server in this process. No Docker or VM."""

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from browser import BROWSERS, find_browser, mobile_browser, wait_for
from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.rules import Rule, RuleStore
from yolodesk_server.web import make_handler

BROWSER = find_browser()

SCOPE_BUTTONS = "#queue-content .scope-bar button"
RULE_MODE_BUTTONS = "#queue-content .prefix-label .sort-pills button"

QUEUE_VIEW_JS = """
(() => {
  const queue = document.getElementById('queue-content');
  const text = queue.querySelector('textarea.rule-text');
  const save = queue.querySelector('.rule-save');
  return {
    visible: Boolean(queue.querySelector('.queue-request')?.checkVisibility()),
    scopes: [...queue.querySelectorAll('.scope-bar button')].filter(b => !b.disabled).map(b => b.textContent),
    scope: queue.querySelector('.scope-bar button.active')?.textContent,
    tokens: [...queue.querySelectorAll('.token-btn')].map(b => b.textContent),
    rule_text: text && text.value,
    match: queue.querySelector('.rule-match')?.textContent,
    can_save: Boolean(save && !save.disabled),
  };
})()
"""


# In CI a missing browser is an error, so that these tests cannot silently disappear.
@unittest.skipUnless(BROWSER or os.environ.get("CI"), f"needs one of these browsers: {', '.join(BROWSERS)}")
class UiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not BROWSER:
            raise RuntimeError(f"None of these browsers is installed: {', '.join(BROWSERS)}")
        cls.browser = cls.enterClassContext(mobile_browser(BROWSER))

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.hub = ApprovalHub(RuleStore(Path(tmp) / "rules.json"))
        # A new port each time, so no test sees what another left in the browser's storage.
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub))
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        # Leave the page before its server goes away.
        self.addCleanup(self.browser.open, "about:blank")

    @contextmanager
    def _rules_page(self):
        try:
            self.browser.open(f"{self.url}/rules")
            yield
        except BaseException as exc:
            folder = Path(tempfile.mkdtemp(prefix="yolodesk-ui-failure-"))
            try:
                (folder / "screenshot.png").write_bytes(self.browser.screenshot())
                (folder / "page.html").write_text(self.browser.evaluate("document.documentElement.outerHTML"))
                exc.add_note(f"A screenshot and the page are in {folder}")
            except Exception as artifact_exc:  # report the original failure
                exc.add_note(f"Could not save the page: {artifact_exc!r}")
            raise

    def _request(self, command: str, session: str = "", project: str = "") -> dict:
        """A request from `session`, which reports `project`."""
        context = {"session_id": session} if session else {}
        with mock.patch.object(self.hub, "_request_session", return_value=(project, "")):
            return self.hub.create_request(
                {"tool": "Bash", "arguments": {"command": command}, "context": context},
                f"ui-{command}-{session}-{project}")[0]

    def _wait_for_queue(self, what: str, **expected) -> dict:
        """The shown request, once it looks as expected."""
        def probe():
            # Right after opening, the page may not be there yet.
            if not self.browser.evaluate("Boolean(document.getElementById('queue-content'))"):
                return None
            view = self.browser.evaluate(QUEUE_VIEW_JS)
            return view if view["visible"] and all(view[k] == v for k, v in expected.items()) else None
        return wait_for(probe, timeout=15, what=what, interval=0.05)

    def _wait_until_approved(self, request: dict) -> None:
        wait_for(lambda: self.hub.get_request(request["id"])["status"] == "approved",
                 timeout=15, what="the approval", interval=0.05)

    def _type_rule(self, text: str) -> None:
        self.browser.evaluate("""(() => {
            const input = document.querySelector('#queue-content textarea.rule-text');
            input.focus();
            input.select();
        })()""")
        self.browser.call("Input.insertText", text=text)

    def _saved_rules(self) -> list[tuple[str, str, str]]:
        return [(r["prefix"], r["project"], r["session"]) for r in self.hub.rules.list_rules()]

    def test_rule_applies_to_project_by_default(self) -> None:
        request = self._request("zed a", "s1", "Alpha")
        with self._rules_page():
            view = self._wait_for_queue("the request", tokens=["zed", "a"])
            self.assertEqual(view["scopes"], ["Everywhere", "This project", "This session"])
            self.assertEqual(view["scope"], "This project")
            self.browser.click("#queue-content .token-btn", "zed")
            self._wait_until_approved(request)
        self.assertEqual(self._saved_rules(), [("zed *", "Alpha", "")])
        self.assertEqual(self._request("zed b", "s2", "Alpha")["status"], "approved")
        self.assertEqual(self._request("zed b", "s3", "Beta")["status"], "pending")

    def test_rule_for_this_session(self) -> None:
        request = self._request("zed a", "s1", "Alpha")
        with self._rules_page():
            self._wait_for_queue("the request")
            self.browser.click(SCOPE_BUTTONS, "This session")
            self._wait_for_queue("the session scope", scope="This session")
            self.browser.click("#queue-content .token-btn", "zed")
            self._wait_until_approved(request)
        self.assertEqual(self._saved_rules(), [("zed *", "", "s1")])
        self.assertEqual(self._request("zed b", "s1", "Alpha")["status"], "approved")
        self.assertEqual(self._request("zed b", "s2", "Alpha")["status"], "pending")

    def test_free_form_starts_with_the_command(self) -> None:
        request = self._request("zed a --flag", "s1", "Alpha")
        with self._rules_page():
            self._wait_for_queue("the request", rule_text=None)
            self.browser.click(RULE_MODE_BUTTONS, "Free-form")
            self._wait_for_queue("the suggested rule", rule_text="zed a --flag", can_save=True)
            self._type_rule("zed * --flag")
            self._wait_for_queue("the typed rule", rule_text="zed * --flag", match="Matches this request")
            self.browser.click("#queue-content button", "Save rule & accept")
            self._wait_until_approved(request)
        self.assertEqual(self._saved_rules(), [("zed * --flag", "Alpha", "")])

    def test_free_form_rule_must_match_the_request(self) -> None:
        request = self._request("zed a", "s1", "Alpha")
        with self._rules_page():
            self._wait_for_queue("the request")
            self.browser.click(RULE_MODE_BUTTONS, "Free-form")
            self._wait_for_queue("the suggested rule", rule_text="zed a", can_save=True)
            self._type_rule("yak *")
            self._wait_for_queue("the warning", match="Does not match this request", can_save=False)
            # The draft and the warning survive a new render of the card.
            self.browser.click(SCOPE_BUTTONS, "Everywhere")
            self._wait_for_queue("the same draft", scope="Everywhere", rule_text="yak *",
                                 match="Does not match this request", can_save=False)
            self._type_rule("zed *")
            self._wait_for_queue("the fixed rule", match="Matches this request", can_save=True)
        self.assertEqual(self._saved_rules(), [])
        self.assertEqual(self.hub.get_request(request["id"])["status"], "pending")

    def test_edit_rule_scope(self) -> None:
        self.hub.rules.add_rule(
            Rule(id="r1", kind="command_prefix", tool="Bash", prefix="zed *", action="allow", project="Alpha"))
        with self._rules_page():
            for label, project in (("Everywhere", ""), ("Project Alpha", "Alpha")):
                with self.subTest(label=label):
                    if project:
                        # A project is offered once it exists, not only while a rule names it.
                        self.browser.evaluate("""fetch('/api/ui/projects', {
                            method: 'POST', headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({name: 'Alpha', directories: [], color: 1}),
                        }).then(fetchState), undefined""")
                        wait_for(lambda: self.browser.evaluate("state.projects.length"),
                                 timeout=15, what="the project", interval=0.05)
                    wait_for(lambda: self.browser.evaluate(
                        "Boolean(document.querySelector('#rule-r1 button[aria-label=Edit]')?.checkVisibility())"),
                        timeout=15, what="the rule", interval=0.05)
                    self.browser.evaluate("document.querySelector('#rule-r1 button[aria-label=Edit]').click()")
                    self.browser.evaluate(f"""(() => {{
                        const select = document.getElementById('edit-scope-r1');
                        const option = [...select.options].find(o => o.textContent === {json.dumps(label)});
                        if (!option) throw new Error('Only offered: ' + [...select.options].map(o => o.textContent));
                        select.value = option.value;
                    }})()""")
                    self.browser.click("button.approve", "Save")
                    wait_for(lambda: self._saved_rules() == [("zed *", project, "")],
                             timeout=15, what=f"the scope {label!r}", interval=0.05)
