"""The web UI in a real browser, against a server in this process. No Docker or VM."""

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request

from browser import BROWSERS, find_browser, mobile_browser, wait_for
from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.rules import BUNDLED_RULES_PATH, Rule, RuleStore
from yolodesk_server.usage import UsageCache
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

    def test_review_confidence_in_queue_and_log(self) -> None:
        verdict = {"decision": "approved", "explanation": "Prints.", "deny_reason": "", "confidence": "high"}
        with mock.patch("yolodesk_server.approvals.run_python_review", return_value=verdict):
            record, _ = self.hub.create_request({
                "tool": "Bash", "arguments": {"command": "python3 -c 'a = 1\nb = 2\nc = 3\nprint(a)'"},
            }, "confidence")
            wait_for(lambda: self.hub.get_request(record["id"])["review"]["status"] == "done",
                     timeout=10, what="the review")
        self.browser.open(self.url + "/history")
        wait_for(lambda: "high confidence" in (self.browser.evaluate(
            "document.querySelector('#queue-content .verdict-head')?.textContent") or ""),
            timeout=10, what="the confidence in the queue")
        self.assertEqual(self.browser.evaluate("autoCurrent.verb"), "Auto-accept")
        self.assertIsNone(self.browser.evaluate(
            "autoAction({id: 'x', status: 'pending'}, {python_script: 'x', review: {status: 'running'}}, null)"))
        self.hub.decide_request(record["id"], "denied")
        wait_for(lambda: self.browser.evaluate(
            "document.querySelector('.log-card .dl-ai-review')?.textContent") == "AI review: accept (high)",
            timeout=10, what="the confidence in the Log")

        # One call decided by a bundled rule alone, one that also needed the user's own rule.
        self.hub.rules = RuleStore(self.hub.rules.path, BUNDLED_RULES_PATH)
        bundled, _ = self.hub.create_request({"tool": "Bash", "arguments": {"command": "node --version"}}, "bundled")
        self.assertEqual(bundled["status"], "approved")
        self.hub.rules.add_rule(Rule(id="own", kind="command_prefix", tool="run", prefix="mytool *"))
        mixed, _ = self.hub.create_request(
            {"tool": "Bash", "arguments": {"command": "node --version && mytool x"}}, "mixed")
        self.assertEqual(mixed["status"], "approved")
        self.browser.evaluate("fetchState()")

        def cards(count: int, what: str) -> None:
            wait_for(lambda: self.browser.evaluate("document.querySelectorAll('.log-card').length") == count,
                     timeout=10, what=what)

        def click(label: str) -> None:
            self.browser.evaluate(f"""[...document.querySelectorAll('.filter-bar .sort-btn')]
                .find(b => b.textContent === {json.dumps(label)}).click()""")

        cards(3, "all Log entries")
        click("Bundled")
        cards(1, "only the call decided by a bundled rule")
        click("Non-bundled")
        cards(2, "the Log without bundled rules")
        click("AI high")
        cards(1, "high confidence only")
        click("Manual")
        cards(1, "high confidence decided by hand")
        click("AI low")
        cards(0, "low confidence only")
        self.browser.open(self.url + "/history")
        wait_for(lambda: self.browser.evaluate(
            "[...document.querySelectorAll('.filter-bar .sort-btn.active')].map(b => b.textContent)")
            == ["Any", "Manual", "AI low", "Non-bundled"], timeout=10, what="the saved filters")
        self.browser.evaluate("document.querySelector('.filter-clear').click()")
        cards(3, "the cleared filters")
        # Filters saved when this was a checkbox.
        self.assertEqual(self.browser.evaluate(
            "prefSet(HISTORY_FILTERS_STORAGE_KEY, '{\"bundled\": false}'), loadHistoryFilters().bundled"), "exclude")
        self.assertEqual(self.browser.evaluate(
            "prefSet(HISTORY_FILTERS_STORAGE_KEY, '{\"bundled\": true}'), loadHistoryFilters().bundled"), "all")

    def test_appeal_is_accepted_by_the_countdown(self) -> None:
        verdict = {"decision": "denied", "explanation": "Prints.", "deny_reason": "Too <b>broad</b>."}
        with mock.patch("yolodesk_server.approvals.run_python_review", return_value=verdict):
            review_id = self.hub.submit_script("print(1)", "/root", "/tmp/x.py")["id"]
            request = self.hub._pending_script(review_id)["id"]
            wait_for(lambda: self.hub.get_request(request)["review"]["status"] == "done", timeout=10, what="the review")
        self.hub.decide_request(request, "denied", verdict["deny_reason"], auto=True)
        self.hub.appeal_script(review_id, "Needed for the report.")
        self.browser.open(self.url + "/history")
        text = wait_for(lambda: self.browser.evaluate(
            "document.querySelector('#queue-content .queue-request')?.textContent"), timeout=10, what="the card")
        self.assertIn("Rejected before the appeal: Too <b>broad</b>.", text)
        self.assertIn("Needed for the report.", text)
        # Skip the wait for an idle operator and the countdown.
        self.browser.evaluate("autoCurrent.deadline = Date.now(), undefined")
        wait_for(lambda: self.hub.script_status(review_id)["status"] == "accepted", timeout=10, what="the acceptance")

    def test_vm_settings_form(self) -> None:
        saved = {"cpus": 4, "ram_gb": 40, "system_disk_gb": 100, "data_disk_gb": 120,
                 "install_agents": ["codex", "openrouter"]}
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.status.side_effect = lambda: {
            "state": "ready", "onboarding_state": "complete", "logs": [], "settings": saved,
            "system_disk_exists": True, "data_disk_exists": True, "host_cpus": 8,
            "setup_openrouter": "openrouter" in saved["install_agents"],
        }
        vm.auth_status.return_value = {
            "vm_ready": True, "git": {}, "openrouter": {"authenticated": True, "detail": "Key …cdef"},
        }
        vm.save_settings.side_effect = saved.update
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/vm")

        def form() -> dict | None:
            return self.browser.evaluate("""(() => {
                const root = document.getElementById("vm-settings");
                const value = id => Number(document.getElementById(id).value);
                return root?.querySelector("#setup-ram") && {
                    sizes: ["setup-cpus", "setup-ram", "setup-system_disk_gb", "setup-data_disk_gb"].map(value),
                    labels: ["setup-cpus", "setup-system_disk_gb", "setup-data_disk_gb"]
                        .map(id => document.getElementById(id + "-value").textContent),
                    max_cpus: Number(document.getElementById("setup-cpus").max),
                    min_disk: Number(document.getElementById("setup-system_disk_gb").min),
                    sparse: root.textContent.includes("Disks are sparse"),
                    agents: [...root.querySelectorAll("input:checked")].map(box => box.id),
                    message: document.getElementById("vm-msg").textContent,
                    can_save: !document.getElementById("vm-settings-save").disabled,
                };
            })()""")

        view = wait_for(form, timeout=10, what="the VM settings")
        self.assertEqual(view, {
            "sizes": [4, 40, 100, 120], "labels": ["4", "100 GB", "120 GB"], "max_cpus": 8, "min_disk": 100,
            "sparse": True, "agents": ["setup-agent-codex", "setup-pi", "setup-agent-openrouter"],
            "message": "", "can_save": False,
        })
        # Changing a setting and then changing it back leaves nothing to save.
        for box in ("setup-agent-nope", "setup-agent-codex"):
            for can_save in (True, False):
                self.browser.evaluate(f"document.getElementById({json.dumps(box)}).click()")
                self.assertEqual(form()["can_save"], can_save)

        def openrouter() -> list:
            return self.browser.evaluate("""[
                document.getElementById("setup-agent-openrouter").closest("label")
                    .querySelector(".setup-agent-note").textContent,
                document.getElementById("vm-or-details").offsetHeight > 0,
            ]""")

        wait_for(lambda: openrouter() == ["Key …cdef", True], timeout=10, what="the OpenRouter key")
        self.browser.evaluate("""(() => {
            const set = (id, value) => {
                const input = document.getElementById(id);
                input.value = value;
                input.dispatchEvent(new Event("input", { bubbles: true }));
            };
            set("setup-ram", 12);
            set("setup-cpus", 6);
            set("setup-data_disk_gb", 200);
            document.getElementById("setup-agent-nope").click();
            document.getElementById("setup-agent-openrouter").click();
            updateVmView();  // a status poll keeps the changes
        })()""")
        view = form()
        self.assertEqual(view["sizes"], [6, 12, 100, 200])
        self.assertEqual(view["labels"], ["6", "100 GB", "200 GB"])
        self.assertTrue(view["can_save"])
        self.browser.click("#vm-settings button", "Save settings")
        view = wait_for(lambda: (now := form()) and now["message"] and now, timeout=10, what="the settings to be saved")
        self.assertEqual(view["message"], "Settings saved. Restart the VM to apply them.")
        self.assertFalse(view["can_save"])
        self.assertEqual(view["sizes"], [6, 12, 100, 200])
        self.assertEqual(saved, {"cpus": 6, "ram_gb": 12, "system_disk_gb": 100, "data_disk_gb": 200,
                                 "install_agents": ["codex", "nope"]})
        wait_for(lambda: openrouter() == ["Key …cdef", False], timeout=10, what="the OpenRouter card to go away")

    def test_vm_log_closes_on_entering_the_tab_after_an_operation(self) -> None:
        self.browser.open(f"{self.url}/vm")
        wait_for(lambda: self.browser.evaluate("Boolean(document.getElementById('vm-logs-wrap'))"),
                 timeout=10, what="the VM tab")
        self.browser.evaluate("""(async () => {
            let current = "ready";
            // Other polls never finish, so they cannot replace the state below.
            window.fetch = url => url === "/api/ui/vm"
                ? Promise.resolve(new Response(JSON.stringify({
                    state: current, onboarding_state: "complete", logs: ["line"], settings: {},
                })))
                : new Promise(() => {});
            const open = () => {
                const shown = !document.getElementById("vm-logs-wrap").hidden;
                const pressed = document.querySelector(".vm-pane-toggle button").getAttribute("aria-pressed");
                return pressed === String(shown) ? shown : "button differs";
            };
            const poll = async state => { current = state; await fetchVmStatus(); return open(); };
            const enter = async state => {
                current = state;
                setTab("usage");
                setTab("vm");
                return poll(state);
            };
            const result = {};
            vmPane = null;
            vmPrevActiveOp = vmLogsAuto = false;
            await enter("ready");
            result.watched = [await poll("booting"), await poll("ready"), await poll("ready")];
            result.enteredLater = await enter("ready");
            // The last status before leaving the tab was booting.
            await poll("booting");
            result.endedElsewhere = await enter("ready");
            await poll("booting");
            result.enteredDuring = [await enter("provisioning"), await poll("ready")];
            await enter("ready");
            toggleVmPane("log");
            result.openedByUser = [await poll("booting"), await enter("ready")];
            toggleVmPane("log");
            await poll("booting");
            toggleVmPane("log");
            result.closedByUser = [await poll("provisioning"), await poll("ready")];
            result.error = await enter("error");
            window.logStates = JSON.stringify(result);
        })().catch(e => { window.logStates = JSON.stringify(String(e.stack)); }); null""")
        view = wait_for(lambda: self.browser.evaluate("window.logStates"), timeout=10, what="the log states")
        self.assertEqual(json.loads(view), {
            "watched": [True, True, True],
            "enteredLater": False,
            "endedElsewhere": False,
            "enteredDuring": [True, True],
            "openedByUser": [True, True],
            "closedByUser": [False, False],
            "error": True,
        })

    def test_project_form_adds_only_repositories(self) -> None:
        # you/new is not cloned yet.
        repos = [{"repo": "me/old", "cloned": True, "state": "cloned", "error": ""}]
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.hostname = "vm:default"
        vm.status.return_value = {
            "state": "ready", "onboarding_state": "complete", "logs": [], "settings": {},
            "system_disk_exists": True, "data_disk_exists": True,
        }
        vm.auth_status.return_value = {}
        vm.login_status.return_value = {}
        vm.repos_status.side_effect = lambda: {"vm_ready": True, "repos": list(repos)}
        vm.list_github_repos.return_value = [{"repo": "me/old"}, {"repo": "you/new"}]
        vm.add_repos.side_effect = lambda names: repos.extend(
            {"repo": name, "cloned": False, "state": "cloning", "error": ""} for name in names)
        self.hub.projects.add_project("Other", [], 1, "vm:default")
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/projects")
        wait_for(lambda: self.browser.evaluate(
            "typeof vmKnownHost !== 'undefined' && vmKnownHost && vmStatus?.state === 'ready'"
            " && state.projects.length === 1 && Boolean(document.getElementById('projects-list'))"),
            timeout=15, what="the Projects tab")
        self.browser.evaluate("openProjectForm(), selectProjectHost(vmKnownHost), undefined")
        wait_for(lambda: self.browser.evaluate("vmGithubReposLoaded && vmRepos?.repos.length === 1"),
                 timeout=15, what="the repositories")

        def input_shown() -> bool:
            shown = self.browser.evaluate("document.getElementById('project-repo-input').checkVisibility()")
            more = self.browser.evaluate("document.getElementById('project-repo-more').checkVisibility()")
            self.assertNotEqual(shown, more)
            return shown

        def add(text: str) -> tuple[list[str], str]:
            if not input_shown():
                self.browser.click("#project-form button", "+ Add")
            self.assertTrue(input_shown())
            self.browser.evaluate(f"document.getElementById('project-repo-input').value = {json.dumps(text)}")
            self.browser.click("#project-form button", "Add")
            return tuple(self.browser.evaluate("""[
                [...document.querySelectorAll('#project-repo-list .project-dir-chip')]
                  .map(chip => [...chip.querySelectorAll('span')].map(s => s.textContent).join(' ')),
                document.getElementById('project-form-error').textContent,
            ]"""))

        error = "Enter a repository as owner/name."
        for path in ("~/git/old", "/tmp", "~/", "../x"):
            with self.subTest(path=path):
                self.assertEqual(add(path), ([], error))
        self.assertEqual(add("old"), (["me/old cloned"], ""))
        self.assertFalse(input_shown())
        self.assertEqual(add("you/new"), (["me/old cloned", "you/new"], ""))
        self.assertFalse(input_shown())
        # Without any repository the field is back.
        self.browser.evaluate("removeProjectRepo(1), removeProjectRepo(0), undefined")
        self.assertTrue(input_shown())
        add("old")
        add("you/new")
        self.browser.click("#project-form button", "Save")
        wait_for(lambda: len(self.hub.projects.list_projects()) == 2, timeout=15, what="the project")
        project = self.hub.projects.list_projects()[1]
        self.assertEqual((project["name"], project["repos"]), ("old", ["me/old", "you/new"]))
        vm.add_repos.assert_called_once_with(["you/new"])

        # Another case of a name the VM has is the same repository.
        self.browser.evaluate("openProjectForm(state.projects.find(p => p.name === 'Other').id), undefined")
        self.assertEqual(add("Me/Old"), (["me/old cloned"], ""))
        self.browser.click("#project-form button", "Save")
        wait_for(lambda: self.hub.projects.list_projects()[0]["repos"] == ["me/old"],
                 timeout=15, what="the other project")

    def test_setup_ends_after_the_first_full_report(self) -> None:
        status = {
            "state": "ready", "onboarding_state": "active", "logs": [], "settings": {},
            "github_auth_saved": True, "system_disk_exists": True, "data_disk_exists": True,
        }
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.hostname = "vm:default"
        vm.status.side_effect = lambda: dict(status)
        vm.set_onboarding_state.side_effect = lambda state: status.update(onboarding_state=state)
        # Codex was signed in to during the setup.
        signed_in_at = time.time()
        vm.auth_status.side_effect = lambda: {"codex": {
            "authenticated": True, "usage_wait": {"signed_in_at": signed_in_at, "usage_since": signed_in_at}}}
        vm.login_status.return_value = {}
        vm.repos_status.return_value = {"vm_ready": True, "repos": []}
        vm.list_github_repos.return_value = []
        usage = UsageCache()

        def report(**measured) -> None:
            usage.ingest({"hostname": "vm:default", "measured_at": time.time(), "runtimes": ["codex", "pi"],
                          "local_models": ["nope"], **measured}, sessions=[])

        report()  # an agent's first reports come without usage
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, usage=usage, vm_manager=vm_manager))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/setup")

        def title() -> str:
            return self.browser.evaluate("document.querySelector('#setup-onboarding h2')?.textContent || ''")

        wait_for(lambda: title() == "Configure accounts", timeout=10, what="the accounts step")
        self.browser.evaluate("finishVmSetupAccounts(), undefined")
        # The project can be created without waiting for the agent.
        wait_for(lambda: self.browser.evaluate(
            "Boolean(document.getElementById('project-host-select')?.value)"), timeout=10, what="the project form")
        self.browser.evaluate("document.getElementById('project-name-input').value = 'Demo'")
        self.browser.click("#project-form button", "Create project")
        wait_for(lambda: title() == "Checking the coding agents", timeout=10, what="the wait for the agent")
        self.assertEqual(status["onboarding_state"], "active")

        # This measurement started before the login, so it does not show Codex as signed in.
        report(usage_measured_at=signed_in_at - 1, providers={
            "codex": {"name": "Codex", "groups": [], "error": "Not signed in"}})
        wait_for(lambda: self.browser.evaluate("vmAgentReported"), timeout=10, what="the first full report")
        self.browser.evaluate("fetchVmStatus()")
        self.assertEqual(title(), "Checking the coding agents")
        self.assertEqual(status["onboarding_state"], "active")

        report(usage_measured_at=time.time(), providers={
            "codex": {"name": "Codex", "groups": [{"name": "Codex", "windows": []}], "error": None},
            "openrouter": {"name": "OpenRouter", "groups": [], "error": "Not signed in"}})
        wait_for(lambda: self.browser.evaluate("location.pathname") == "/sessions", timeout=15, what="the Sessions tab")
        self.assertEqual(status["onboarding_state"], "complete")
        self.assertEqual(self.browser.evaluate("""[...document.querySelectorAll(
            '#new-session-form input[name=runtime]')]
            .filter(input => !input.closest('label').hidden).map(input => input.value)"""), ["codex", "nope"])

    def test_setup_hides_vm_logs_when_ready_for_github(self) -> None:
        self.browser.open(f"{self.url}/setup")
        wait_for(
            lambda: self.browser.evaluate("Boolean(document.getElementById('setup-onboarding'))"),
            timeout=10, what="the first-use setup card",
        )
        view = self.browser.evaluate("""(() => {
            vmOnboardingState = "active";
            vmStatus = { state: "ready", logs: ["VM default ready."], github_auth_saved: false };
            vmAuth = { gh: { authenticated: false } };
            updateVmOnboarding();
            return {
                title: document.querySelector("#setup-onboarding h2")?.textContent,
                logs: Boolean(document.querySelector("#setup-onboarding .setup-log-panel")),
            };
        })()""")
        self.assertEqual(view["title"], "Connect GitHub")
        self.assertFalse(view["logs"])

    def test_setup_offers_optional_account_configuration(self) -> None:
        self.browser.open(f"{self.url}/setup")
        wait_for(
            lambda: self.browser.evaluate("Boolean(document.getElementById('setup-onboarding'))"),
            timeout=10, what="the first-use setup card",
        )
        view = self.browser.evaluate("""(() => {
            vmOnboardingState = "active";
            vmSetupAccountsDone = false;
            vmStatus = {
                state: "ready", hostname: "vm:default", github_auth_saved: true, setup_openrouter: false,
            };
            vmAuth = {
                vm_ready: true,
                gh: { authenticated: true, login: "flynn" },
                claude: { installed: true, authenticated: false },
                codex: { installed: true, authenticated: false },
                agy: { installed: false },
                git: {},
            };
            vmAgentReported = false;
            state.initial = false;
            state.projects = [];
            updateVmOnboarding();
            updateVmAuthCard();
            const accounts = document.getElementById("vm-auth-card");
            const [refresh, done] = [...accounts.querySelectorAll(".setup-actions button")]
                .map(button => button.getBoundingClientRect());
            const result = {
                title: document.querySelector("#setup-onboarding h2")?.textContent,
                visible: !accounts.hidden,
                doneRightOfRefresh: done.left > refresh.right && done.top === refresh.top
                    && done.height === refresh.height,
                providers: [...accounts.querySelectorAll("#vm-auth-list strong")].map(el => el.textContent),
                openrouter: [false, true].map(chosen => {
                    vmStatus.setup_openrouter = chosen;
                    updateVmAuthCard();
                    return accounts.querySelector("#vm-or-details").offsetHeight > 0;
                }),
                git: Boolean(accounts.querySelector("#vm-git-details")),
                loginLogCollapsed: !document.querySelector("#vm-login-box .vm-login-log").open,
                sendEnterInLoginLog: Boolean(document.querySelector(
                    "#vm-login-box .vm-login-log #vm-login-send-enter"
                )),
            };
            accounts.querySelector(".setup-actions .approve").click();
            result.nextTitle = document.querySelector("#setup-onboarding h2")?.textContent;
            result.hiddenAfterDone = accounts.hidden;
            result.projectForm = Boolean(document.getElementById("project-form"));
            result.projectHost = document.getElementById("project-host-select")?.value;
            return result;
        })()""")
        self.assertEqual(view, {
            "title": "Configure accounts",
            "visible": True,
            "doneRightOfRefresh": True,
            "providers": ["GitHub", "Claude Code", "Codex"],
            "openrouter": [False, True],
            "git": True,
            "loginLogCollapsed": True,
            "sendEnterInLoginLog": True,
            "nextTitle": "Create your first project",
            "hiddenAfterDone": True,
            "projectForm": True,
            "projectHost": "vm:default",
        })

    def test_login_box_opens_under_its_account(self) -> None:
        self.browser.open(f"{self.url}/vm")
        wait_for(
            lambda: self.browser.evaluate("Boolean(document.getElementById('vm-login-box'))"),
            timeout=10, what="the login box",
        )
        view = self.browser.evaluate("""(() => {
            window.fetch = () => new Promise(() => {});
            vmStatus = { state: "ready", hostname: "vm:default" };
            vmAuth = {
                vm_ready: true, git: {},
                gh: { authenticated: true, login: "me" },
                claude: { authenticated: false },
                codex: { authenticated: false },
            };
            updateVmAuthCard();
            const box = document.getElementById("vm-login-box");
            const input = document.getElementById("vm-login-input");
            const place = () => box.closest(".vm-auth-item")?.dataset.id ?? box.parentElement.id;
            const login = provider => {
                vmLogin = { active: true, state: "waiting_user", provider };
                updateVmLoginBox();
                return place();
            };
            const result = { gh: login("gh"), claude: login("claude") };
            input.value = "abc";
            input.focus();
            vmAuth.codex.authenticated = true;
            updateVmAuthCard();  // a refresh keeps what is being typed
            result.kept = [place(), input.value, document.activeElement === input];
            const row = box.previousElementSibling.getBoundingClientRect();
            result.gap = box.getBoundingClientRect().top - row.bottom;
            const summary = box.querySelector(".vm-login-log summary");
            const chevron = () => getComputedStyle(summary, "::after").transform;
            const closed = chevron();
            summary.click();
            result.chevronTurns = closed !== "none" && chevron() !== closed;
            vmStatus.state = "stopped";
            updateVmAuthCard();
            result.unlisted = [place(), box.isConnected];
            return result;
        })()""")
        self.assertEqual(view, {
            "gh": "gh", "claude": "claude", "kept": ["claude", "abc", True], "gap": 0,
            "chevronTurns": True, "unlisted": ["vm-auth-card", True],
        })

    def test_new_login_shows_as_signed_in_after_its_usage(self) -> None:
        self.browser.open(f"{self.url}/vm")
        wait_for(
            lambda: self.browser.evaluate("Boolean(document.getElementById('vm-login-box'))"),
            timeout=10, what="the login box",
        )
        self.browser.evaluate("""(() => {
            window.rows = [];
            window.usageFetches = 0;
            const answers = [true, false];
            window.fetch = url => {
                if (url === "/api/ui/usage") window.usageFetches++;
                if (url !== "/api/ui/vm/auth") return new Promise(() => {});
                return Promise.resolve(new Response(JSON.stringify({
                    vm_ready: true, git: {},
                    codex: { authenticated: true, detail: "Logged in using ChatGPT", usage_pending: answers.shift() },
                })));
            };
            vmStatus = { state: "ready", hostname: "vm:default" };
            const update = updateVmAuthCard;
            updateVmAuthCard = () => {
                update();
                const row = document.querySelector('.vm-auth-item[data-id="codex"] .vm-auth-row');
                window.rows.push([row.querySelector(".vm-auth-state, .vm-auth-account").textContent,
                                  Boolean(row.querySelector(".vm-auth-dot.ok"))]);
            };
            fetchVmAuth();
        })()""")
        wait_for(lambda: self.browser.evaluate("window.rows.length >= 2"), timeout=10, what="the second check")
        self.assertEqual(self.browser.evaluate("window.rows"),
                         [["Checking AI usage…", False], ["ChatGPT", True]])
        self.assertGreaterEqual(self.browser.evaluate("window.usageFetches"), 1)

    def test_account_buttons_confirm_on_their_labels(self) -> None:
        self.browser.open(f"{self.url}/setup")
        wait_for(
            lambda: self.browser.evaluate("Boolean(document.getElementById('vm-login-box'))"),
            timeout=10, what="the login box",
        )
        self.browser.evaluate("""(async () => {
            const copied = [];
            writeClipboard = async text => { copied.push(text); };
            // Background polls never finish, so they cannot replace the state below.
            window.fetch = url => url === "/api/ui/vm/git"
                ? Promise.resolve(new Response(JSON.stringify({ git: { name: "Me", email: "me@example.com" } })))
                : new Promise(() => {});
            vmStatus = { state: "ready", hostname: "vm:default" };
            vmAuth = { vm_ready: true, git: {} };
            vmLogin = { active: true, state: "running", provider: "gh", code: "AB-12", url: "https://example.com/" };
            updateVmLoginBox();
            const buttons = [...document.querySelectorAll("#vm-login-actions button")];
            for (const button of buttons) button.click();
            const save = document.querySelector("#vm-git-details button");
            await saveVmGitConfig(save);
            updateVmLoginBox();
            const labels = () => [...document.querySelectorAll("#vm-login-actions button"), save].map(el => el.textContent);
            const done = labels();
            await new Promise(resolve => setTimeout(resolve, 1400));
            window.buttonLabels = JSON.stringify({
                copied, done, after: labels(), message: document.getElementById("vm-auth-msg").textContent,
            });
        })(); null""")
        view = wait_for(lambda: self.browser.evaluate("window.buttonLabels"), timeout=10, what="the button labels")
        self.assertEqual(json.loads(view), {
            "copied": ["AB-12", "https://example.com/"],
            "done": ["Copied", "Copied", "Saved"],
            "after": ["Copy code", "Copy URL", "Save"],
            "message": "",
        })

    def test_push_from_the_repositories_section(self) -> None:
        head = "a" * 40
        checkout = {"supported": True, "target": "main", "head": head, "ahead": 2, "behind": 0, "changed": 1}
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.hostname = "vm:default"
        vm.status.return_value = {
            "state": "ready", "onboarding_state": "complete", "logs": [], "settings": {},
            "system_disk_exists": True, "data_disk_exists": True,
        }
        vm.auth_status.return_value = {}
        vm.login_status.return_value = {}
        vm.list_github_repos.return_value = []
        vm.repos_status.side_effect = lambda: {"vm_ready": True, "repos": [
            {"repo": "me/demo", "cloned": True, "state": "cloned", "error": "", "checkout": dict(checkout)},
            {"repo": "me/other", "cloned": True, "state": "cloned", "error": "",
             "checkout": {"target": "main", "supported": False}},
            {"repo": "me/late", "cloned": False, "state": "failed", "error": "No access", "checkout": None},
        ]}
        commits = [{"sha": sha, "author": "Me", "date": "2026-01-02T03:04:05Z", "subject": subject}
                   for sha, subject in (("aaaaaaa", "Add <b>push</b>"), ("bbbbbbb", "Move the section"))]
        vm.review_repo.side_effect = lambda repo: {**checkout, "commits": commits}
        vm.fetch_repos.return_value = {}
        vm.push_repo.side_effect = ValueError("remote: Protected branch")
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, vm_manager=vm_manager))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/projects")

        def rows() -> list[str]:
            return self.browser.evaluate(
                "[...document.querySelectorAll(\"#vm-repos-card:not([hidden]) .repo-row\")]"
                ".map(row => row.textContent.replace(/\\s+/g, \" \").trim())")

        def dialog(text: str) -> str:
            return wait_for(lambda: (now := self.browser.evaluate(
                "(d => d?.open ? d.innerText : \"\")(document.getElementById(\"repo-dialog\"))"
            )) and text in now and now, timeout=10, what=f"the dialog with {text!r}")

        shown = ["me/demo 2 commits ahead · 1 uncommitted Push… ×", "me/late clone failed↻ ×",
                 "me/other not on main ×"]
        wait_for(lambda: rows() == shown, timeout=15, what="the repositories")
        self.browser.click(".repo-row button", "Push…")
        text = dialog("Push to main")
        for part in ("Add <b>push</b>", "Move the section", "1 uncommitted file will not"):
            self.assertIn(part, text)
        self.browser.click("#repo-dialog button", "Push to main")
        dialog("remote: Protected branch")
        vm.push_repo.assert_called_once_with("me/demo", head, "main")

        # A diverged checkout cannot be pushed.
        checkout["behind"] = 3
        self.browser.click("#repo-dialog button", "Refresh")
        dialog("origin/main has 3 commits that this checkout lacks")
        self.assertTrue(self.browser.evaluate("document.querySelector(\"#repo-dialog .approve\").disabled"))

        checkout["behind"] = 0
        vm.push_repo.side_effect = lambda *args: checkout.update(ahead=0)
        self.browser.click("#repo-dialog button", "Refresh")
        wait_for(lambda: self.browser.evaluate(
            "document.querySelector(\"#repo-dialog .approve\")?.disabled === false"),
            timeout=10, what="the second review")
        self.browser.click("#repo-dialog button", "Push to main")
        wait_for(lambda: self.browser.evaluate("document.getElementById(\"vm-repos-msg\").textContent")
                 == "Pushed 2 commits of me/demo to main.", timeout=10, what="the message")
        self.assertFalse(self.browser.evaluate("document.getElementById(\"repo-dialog\").open"))
        self.assertEqual(rows()[0], "me/demo up to date · 1 uncommitted ×")

        def message(text: str) -> None:
            wait_for(lambda: self.browser.evaluate("document.getElementById(\"vm-repos-msg\").textContent")
                     == text, timeout=10, what=f"the message {text!r}")

        # Opening the tab has refreshed the clones once. Only a clone that is behind can be pulled.
        wait_for(lambda: self.browser.evaluate("reposRefreshedAt > 0"), timeout=10, what="the first refresh")
        vm.fetch_repos.assert_called_once_with()

        def fetch() -> dict:
            checkout["behind"] = 3
            return {"me/other": "No access"}

        def background_refresh() -> None:
            self.browser.evaluate("reposRefreshedAt = Date.now() - REPOS_REFRESH_MS; fetchVmRepos(); null")

        vm.fetch_repos.side_effect = fetch
        background_refresh()
        message("Could not refresh me/other: No access")
        self.assertEqual(rows()[0], "me/demo 3 behind · 1 uncommitted Pull ×")

        # The next refresh clears the error.
        vm.fetch_repos.side_effect = None
        background_refresh()
        message("")
        self.assertEqual(vm.fetch_repos.call_count, 3)

        vm.pull_repo.side_effect = ValueError("No network")
        self.browser.click(".repo-row button", "Pull")
        message("Could not pull me/demo: No network")
        vm.pull_repo.side_effect = lambda repo: checkout.update(behind=0)
        self.browser.click(".repo-row button", "Pull")
        message("Pulled me/demo.")
        self.assertEqual(rows()[0], "me/demo up to date · 1 uncommitted ×")

        # A project in the VM keeps its repository on the list.
        self.hub.projects.add_project("Demo", ["Me/Demo"], 1, "vm:default")
        self.browser.evaluate("fetchState(), undefined")
        wait_for(lambda: rows()[0] == "me/demo up to date · 1 uncommitted", timeout=10, what="the row without ×")

        # A click anywhere on a row opens the repository, also with nothing to push.
        self.browser.evaluate("""(row => {
            row.scrollIntoView({ block: "center" });
            const box = row.getBoundingClientRect();
            document.elementFromPoint(box.right - 3, box.top + box.height / 2).click();
        })(document.querySelector(".repo-row"))""")
        wait_for(lambda: "Refreshing" not in dialog("Used by Demo"), timeout=10, what="the review")
        text = dialog("up to date · 1 uncommitted")
        self.assertIn("~/git/me/demo", text)
        self.assertNotIn("Push", text)
        self.assertEqual(self.browser.evaluate("document.querySelector(\"#repo-dialog a\").href"),
                         "https://github.com/me/demo")
        self.browser.click("#repo-dialog button", "Close")

        # Nothing is fetched for a repository that is not cloned or not on its default branch.
        reviews = vm.review_repo.call_count
        self.browser.click(".repo-row button", "me/late")
        self.assertIn("No access", dialog("clone failed"))
        self.browser.click("#repo-dialog button", "Close")
        self.browser.click(".repo-row button", "me/other")
        dialog("not on main")
        self.assertEqual(vm.review_repo.call_count, reviews)

    def test_reset_all_data_asks_first_and_opens_the_setup(self) -> None:
        status = {"state": "ready", "onboarding_state": "complete", "logs": [], "settings": {},
                  "system_disk_exists": True, "data_disk_exists": True}
        vm_manager = mock.Mock()
        vm = vm_manager.get.return_value
        vm.status.side_effect = lambda: dict(status)
        vm.auth_status.return_value = {}
        vm.login_status.return_value = {}
        vm.list_github_repos.return_value = []
        vm.repos_status.return_value = {"vm_ready": True, "repos": []}
        reset = threading.Event()
        handler = make_handler(self.hub, vm_manager=vm_manager, request_reset=reset.set)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/vm")
        wait_for(lambda: self.browser.evaluate(
            "[...document.querySelectorAll(\"button.deny\")].some(b => b.textContent === \"Reset all data\")"),
            timeout=15, what="the reset button")
        self.browser.evaluate("sessionStorage.setItem(\"vmSetupAccountsDone\", \"true\")")

        self.browser.click("button.deny", "Reset all data")
        self.assertEqual(self.browser.evaluate("document.activeElement.textContent"), "Cancel")
        self.browser.click("#reset-all-dialog button", "Cancel")
        self.assertFalse(self.browser.evaluate("document.getElementById(\"reset-all-dialog\").open"))
        self.browser.click("button.deny", "Reset all data")
        status["state"] = "building"
        self.browser.click("#reset-all-dialog button", "Delete everything")
        wait_for(lambda: "being built" in self.browser.evaluate(
            "document.getElementById(\"reset-all-msg\").textContent"), timeout=10, what="the refusal")
        self.assertFalse(reset.is_set())

        status["state"] = "ready"
        self.browser.click("#reset-all-dialog button", "Delete everything")
        self.assertTrue(reset.wait(10))
        wait_for(lambda: "Resetting" in self.browser.evaluate(
            "document.getElementById(\"reset-all-dialog\").textContent"), timeout=10, what="the progress")
        # The server is back, without a VM.
        status.update(state="stopped", onboarding_state="", system_disk_exists=False, data_disk_exists=False)
        handler.resetting = False
        wait_for(lambda: self.browser.evaluate(
            "location.pathname === \"/setup\" && !document.querySelector(\"dialog[open]\")"
            " && sessionStorage.length === 0 && Boolean(document.querySelector(\"#setup-onboarding h2\"))"),
            timeout=15, what="the setup")

    def test_new_sessions_come_first_in_the_preview(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        orders = self.browser.evaluate("""(() => {
            window.fetch = () => new Promise(() => {});  // no poll replaces the state below
            stopSessionsGrid();
            const grid = document.createElement("div");
            grid.innerHTML = "<div class='session-grid-body'></div>";
            document.body.append(grid);
            const now = Date.now();
            const live = (name, age) => ({ runtime: "claude", session_id: name, name, cwd: "~/x", metadata: {},
                status: "", hostname: "vm", tmux_pane: "%" + name, activity: "working", updated_at: now / 1000 - age });
            const starting = name => ({ id: name, action: "start", runtime: "claude", name, cwd: "~/x", metadata: {},
                session_id: null, tmux_pane: null, created_at: now, pending: true });
            const orders = [];
            const show = (pending, sessions) => {
                pendingSessions = pending;
                sessionReport = { reported_at: now / 1000, sessions };
                renderSessionsGrid(grid);
                const byElement = new Map([...sessionGridState.tiles.values()].map(t => [t.el, t.session.name]));
                orders.push([...grid.querySelectorAll(".session-grid-tile")].map(el => byElement.get(el)).join(" "));
            };
            show([], [live("1", 10), live("2", 20)]);
            show([starting("c")], [live("1", 10), live("2", 20)]);
            // Reported now, and less recently active than the others: it keeps its place.
            show([], [live("1", 10), live("2", 5), { ...live("3", 30), launch_id: "c" }]);
            show([starting("e"), starting("d")], [live("1", 10), live("2", 5), live("3", 30)]);
            // The last one started comes up first.
            show([starting("d")], [live("1", 10), live("3", 30), { ...live("4", 40), launch_id: "e" }]);
            stopSessionsGrid();
            grid.remove();
            return orders;
        })()""")
        self.assertEqual(orders, ["2 1", "c 2 1", "3 2 1", "e d 3 2 1", "d 4 3 1"])

    def test_active_sessions_are_listed_newest_first_whatever_their_activity(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        order = self.browser.evaluate("""(() => {
            window.fetch = () => new Promise(() => {});  // no poll replaces the state below
            const now = Date.now() / 1000;
            const live = (pane, activity, age) => ({ runtime: "claude", session_id: pane, name: pane, cwd: "~/x",
                metadata: {}, status: "", hostname: "vm", tmux_pane: "123:%" + pane, activity, updated_at: now - age });
            sessionReport = { reported_at: now, sessions: [
                live("2", "ready", 1), live("10", "ready", 50), live("3", "working", 2), live("9", "working", 40),
                live("4", "waiting_for_input", 30), live("5", "waiting_for_approval", 60)] };
            pendingSessions = [{ id: "new", action: "start", runtime: "claude", name: "new", cwd: "~/x", metadata: {},
                session_id: null, tmux_pane: null, created_at: now * 1000, pending: true }];
            const list = document.createElement("div");
            list.innerHTML = renderSessions();
            return [...list.querySelectorAll(".session-section:first-child .session-name")]
                .map(el => el.textContent).join(" ");
        })()""")
        self.assertEqual(order, "new 10 9 5 4 3 2")

    def test_enter_alone_shows_the_session_as_working_until_reports_catch_up(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        self.browser.evaluate("""(() => {
            const frame = { target: "t", screen: "", cols: 80, rows: 24 };
            window.sent = [];
            window.fetch = (url, options) => {
                if (url !== "/api/ui/sessions/input") return new Promise(() => {});
                window.sent.push(JSON.parse(options.body));
                return Promise.resolve({ ok: true, json: async () => frame });
            };
            const now = Date.now() / 1000;
            window.live = { runtime: "claude", session_id: "a", name: "a", cwd: "~/x", metadata: {}, status: "",
                hostname: "vm", tmux_pane: "123:%1", activity: "waiting_for_input", updated_at: now };
            sessionReport = { reported_at: now, sessions: [live] };
            latestSessionReportAt = now;
            openSessionPane(live, false);
            selectedSession.frame = frame;
        })()""")
        shown = "document.querySelector('#session-terminal-title .session-status-bullet')?.title"
        self.assertEqual(self.browser.evaluate(shown), "Waiting for input")
        self.browser.evaluate("void sendSessionInput({ key: 'Down' })")
        wait_for(lambda: self.browser.evaluate("sent.length === 1 && !selectedSession.sending"),
                 timeout=10, what="the key")
        self.assertEqual(self.browser.evaluate("sessionActivityState(live)"), "waiting_for_input")
        self.browser.evaluate("void sendSessionInput({ text: '' })")
        wait_for(lambda: self.browser.evaluate(shown) == "Working", timeout=10, what="the working status")
        # The first newer report may be from a scan before Enter.
        states = self.browser.evaluate("""[1, 2].map(age => {
            expirePromptActivity({ reported_at: latestSessionReportAt + age, sessions: [live] });
            return sessionActivityState(live);
        })""")
        self.assertEqual(states, ["working", "waiting_for_input"])

    def test_enter_on_a_touch_keyboard_adds_a_line_and_the_button_sends(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        self.browser.evaluate("""(() => {
            const frame = { target: "t", screen: "", cols: 80, rows: 24 };
            window.sent = [];
            window.fetch = (url, options) => {
                if (url !== "/api/ui/sessions/input") return new Promise(() => {});
                window.sent.push(JSON.parse(options.body));
                return Promise.resolve({ ok: true, json: async () => frame });
            };
            const now = Date.now() / 1000;
            const live = { runtime: "claude", session_id: "a", name: "a", cwd: "~/x", metadata: {}, status: "",
                hostname: "vm", tmux_pane: "123:%1", activity: "waiting_for_input", updated_at: now };
            sessionReport = { reported_at: now, sessions: [live] };
            openSessionPane(live, false);
            renderSessionFrame(selectedSession, frame);
            document.getElementById("session-input").focus();
        })()""")
        button = "document.querySelector('.session-input .session-send-btn')"
        self.assertFalse(self.browser.evaluate(f"{button}.checkVisibility()"))
        self.browser.call("Input.insertText", text="one")
        enter = {"key": "Enter", "windowsVirtualKeyCode": 13}
        self.browser.call("Input.dispatchKeyEvent", type="keyDown", text="\r", **enter)
        self.browser.call("Input.dispatchKeyEvent", type="keyUp", **enter)
        self.browser.call("Input.insertText", text="two")
        self.assertEqual(self.browser.evaluate("document.getElementById('session-input').value"), "one\ntwo")
        self.assertEqual(self.browser.evaluate("sent.length"), 0)
        # A single line has the buttons beside it. Longer text, wrapped or with a line break, takes the
        # full width and has them below its frame, also when it is long enough to scroll.
        layouts = self.browser.evaluate("""(() => {
            const field = document.getElementById("session-input");
            const editor = field.closest(".prompt-editor");
            const layout = text => {
                field.value = text;
                resizeSessionInput(field);
                const [file, send] = [".session-file-btn", ".session-send-btn"]
                    .map(name => editor.querySelector(name).getBoundingClientRect());
                const box = field.getBoundingClientRect();
                const outer = editor.getBoundingClientRect();
                const sideBySide = file.right <= send.left && file.top === send.top
                    && send.right <= outer.right && send.bottom <= outer.bottom;
                const place = file.left >= box.right && send.top >= box.top && send.bottom <= box.bottom ? "beside"
                    : file.top >= box.bottom && box.width === outer.width ? "below" : "overlapping";
                return [sideBySide, place, field.scrollHeight > field.clientHeight, field.offsetHeight];
            };
            return ["one", "one\\ntwo", "x ".repeat(40), "one\\n".repeat(50) + "one", "one"].map(layout);
        })()""")
        self.assertEqual([layout[:3] for layout in layouts], [
            [True, "beside", False], [True, "below", False], [True, "below", False],
            [True, "below", True], [True, "beside", False]])
        # Two lines with padding and border; a long text stops at the height limit.
        self.assertEqual([layouts[i][3] for i in (0, 1, 4)], [36, 58, 36])
        self.assertLessEqual(layouts[3][3], 218)
        # Writing at the end of a long text keeps the end in view; editing at its start keeps the scroll position.
        self.assertEqual(self.browser.evaluate("""(() => {
            const field = document.getElementById("session-input");
            field.value = "one\\n".repeat(50) + "one";
            resizeSessionInput(field);
            const atEnd = field.scrollTop + field.clientHeight >= field.scrollHeight - 1;
            field.scrollTop = 40;
            field.setRangeText("x", 0, 0, "end");
            resizeSessionInput(field);
            const kept = field.scrollTop;
            field.value = "one\\ntwo";
            resizeSessionInput(field);
            return [atEnd, kept];
        })()"""), [True, 40])
        box = self.browser.evaluate(
            f"(r => ({{ x: r.x + r.width / 2, y: r.y + r.height / 2 }}))({button}.getBoundingClientRect())")
        for event in ("mousePressed", "mouseReleased"):
            self.browser.call("Input.dispatchMouseEvent", type=event, button="left", clickCount=1, **box)
        wait_for(lambda: self.browser.evaluate("sent.length === 1 && !selectedSession.sending"),
                 timeout=10, what="the message")
        self.assertEqual(self.browser.evaluate("sent[0].text"), "one\ntwo")
        self.assertEqual(self.browser.evaluate("document.activeElement.id"), "session-input")

    def test_closed_session_is_deleted_from_its_menu(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        icons = self.browser.evaluate("""(() => {
            window.sent = [];
            window.fetch = (url, options) => {
                if (options?.body) window.sent.push(JSON.parse(options.body));
                return new Promise(() => {});
            };
            const now = Date.now() / 1000;
            sessionReport = { reported_at: now, sessions: [{ runtime: "claude", session_id: "a", name: "Old work",
                cwd: "~/x", metadata: {}, status: "", hostname: "vm", updated_at: now }] };
            render();
            const icon = () => document.querySelector(".session-delete-toggle svg rect") ? "checkbox" : "trash";
            const icons = [icon()];
            setSessionDeleteMode(true);
            icons.push(icon());
            setSessionDeleteMode(false);
            return icons;
        })()""")
        self.assertEqual(icons, ["checkbox", "trash"])
        self.browser.click("#sessions-closed .session-overflow-toggle", "")
        self.browser.click("#sessions-closed .session-overflow-menu button", "Delete")
        request = self.browser.evaluate("sent.find(r => r.action)")
        request.pop("id")
        self.assertEqual(request, {"action": "delete_recent", "runtime": "claude", "session_id": "a"})
        self.assertIn("Deleting…", self.browser.evaluate("document.getElementById('sessions-closed').textContent"))

    def test_closed_session_of_a_removed_agent_can_only_be_continued(self) -> None:
        usage = UsageCache()
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, usage=usage))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        session = {"runtime": "codex", "session_id": "11111111-1111-1111-1111-111111111111", "name": "Old work",
                   "cwd": "~", "status": "", "updated_at": time.time(), "metadata": {}}
        for runtimes, reopen in ((["codex", "pi"], True), (["pi"], False)):
            with self.subTest(runtimes=runtimes):
                now = time.time()
                usage.ingest({"hostname": "vm", "measured_at": now, "usage_measured_at": None, "providers": {},
                              "runtimes": runtimes, "local_models": []}, sessions=[session])
                self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/sessions")
                labels = "[...document.querySelectorAll(\".session-card button\")].map(b => b.textContent.trim())"
                shown = f"typeof usage !== \"undefined\" && usage?.runtimes?.length === {len(runtimes)} && {labels}"
                buttons = wait_for(
                    lambda: (found := self.browser.evaluate(shown)) and "Continue" in found
                    and ("Reopen" in found) == reopen and found,
                    timeout=20, what="the closed session",
                )
                self.assertIn("Continue", buttons)

    def test_files_of_a_session_message_are_listed_kept_as_a_draft_and_sent(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        self.browser.evaluate("""(() => {
            const frame = { target: "t", screen: "", cols: 80, rows: 24 };
            window.sent = [];
            window.failing = true;
            window.fetch = (url, options) => {
                if (url !== "/api/ui/sessions/input") return new Promise(() => {});
                window.sent.push(JSON.parse(options.body).text);
                return Promise.resolve({ ok: !failing, json: async () => failing ? { error: "No luck" } : frame });
            };
            const now = Date.now() / 1000;
            const live = id => ({ runtime: "claude", session_id: id, name: id, cwd: "~/x", metadata: {}, status: "",
                hostname: "vm", tmux_pane: "123:%" + id, activity: "waiting_for_input", updated_at: now });
            sessionReport = { reported_at: now, sessions: [live("1"), live("2")] };
            window.show = id => {
                if (selectedSession) closeSessionTerminal();
                openSessionPane(live(id), false);
                renderSessionFrame(selectedSession, frame);
            };
            window.field = () => document.getElementById("session-input");
            window.listed = () => [...document.querySelectorAll("#session-input-files li > span")].map(s => s.textContent);
            show("1");
            field().value = "See this ";
            changeMessageFiles(field(), [{ id: "0123456789", kind: "image", name: "<b>.png" },
                                         { id: "abcdef0123", kind: "file", name: "b.txt" }]);
        })()""")
        self.assertEqual(self.browser.evaluate("listed()"), ["<b>.png", "b.txt"])
        # The list is below the prompt, even one of a single line, and left of the buttons.
        self.assertTrue(self.browser.evaluate("""(() => {
            const [list, button] = ["#session-input-files", ".session-input .session-file-btn"]
                .map(name => document.querySelector(name).getBoundingClientRect());
            const bottom = field().getBoundingClientRect().bottom;
            return list.top >= bottom && button.top >= bottom && list.width > 0 && list.right <= button.left
                && button.top < list.bottom;
        })()"""))
        # A long name is shortened in the middle, so that its pill fits the list.
        shown = self.browser.evaluate("""(() => {
            const files = field().messageFiles;
            setMessageFiles(field(), [{ id: "0", kind: "file", name: "long name ".repeat(20) + "the end.txt" }]);
            const list = document.getElementById("session-input-files");
            const [start, end] = list.querySelectorAll(".message-file-name span");
            const pill = list.querySelector("li").getBoundingClientRect();
            const result = [start.scrollWidth > start.clientWidth, end.scrollWidth <= end.clientWidth, end.textContent,
                pill.right <= list.getBoundingClientRect().right,
                list.querySelector("button").getBoundingClientRect().right <= pill.right];
            setMessageFiles(field(), files);
            return result;
        })()""")
        self.assertEqual(shown, [True, True, "he end.txt", True, True])
        self.browser.evaluate("show('2')")
        self.assertEqual(self.browser.evaluate("listed()"), [])
        self.browser.evaluate("show('1')")
        self.assertEqual(self.browser.evaluate("[field().value, ...listed()]"), ["See this ", "<b>.png", "b.txt"])

        def send(count):
            self.browser.evaluate("field().form.requestSubmit()")
            wait_for(lambda: self.browser.evaluate(f"sent.length === {count} && !selectedSession.sending"),
                     timeout=10, what="the message")
            return self.browser.evaluate("sent.at(-1)")

        # A message that fails stays, with its files.
        text = "See this\n\nAttachments:\n- [image](0123456789)\n- [file](abcdef0123)"
        self.assertEqual(send(1), text)
        self.assertEqual(self.browser.evaluate("[field().value, ...listed()]"), ["See this ", "<b>.png", "b.txt"])
        self.browser.evaluate("field().value = 'x'.repeat(1000); field().form.requestSubmit()")
        self.assertIn("longer than 1024", self.browser.evaluate(
            "document.getElementById('session-preview-status').textContent"))
        self.assertEqual(self.browser.evaluate("sent.length"), 1)
        # Files can go without text: the send button replaces the terminal keys.
        self.browser.evaluate("failing = false; field().value = '';"
                              " document.querySelector('#session-input-files button').click()")
        self.assertEqual(self.browser.evaluate("listed()"), ["b.txt"])
        self.assertEqual(self.browser.evaluate(
            "['.session-send-btn', '.session-keys'].map(s => document.querySelector('.session-input ' + s)"
            ".checkVisibility())"), [True, False])
        self.assertEqual(send(2), "Attachments:\n- [file](abcdef0123)")
        self.assertEqual(self.browser.evaluate("listed()"), [])
        self.assertTrue(self.browser.evaluate("document.querySelector('.session-keys').checkVisibility()"))

    def test_files_are_uploaded_and_listed_under_the_prompt(self) -> None:
        self.hub.projects.add_project("Demo", [], 1, None)
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate(
            "typeof state !== 'undefined' && Boolean(state.projects?.length)"), timeout=15, what="the project")
        self.browser.evaluate("sessionProjectFilter = 'demo'; render()")
        wait_for(lambda: self.browser.evaluate(
            "Boolean(document.querySelector('.session-new-prompt-wrap .session-file-btn')?.checkVisibility())"),
            timeout=15, what="the file button")
        self.browser.evaluate("""(() => {
          const field = document.getElementById('new-session-prompt');
          field.value = 'Fix this now';
          const canvas = document.createElement('canvas');
          canvas.width = 3000; canvas.height = 30;
          canvas.getContext('2d').fillRect(0, 0, 9, 9);
          canvas.toBlob(blob => addFiles(field, [new File([blob], 'x.png', { type: 'image/png' })]));
        })()""")

        def files(count):
            listed = "document.querySelectorAll('#new-session-prompt-files li').length"
            wait_for(lambda: self.browser.evaluate(listed) == count, timeout=15, what=f"{count} listed files")
            return self.browser.evaluate("document.getElementById('new-session-prompt').messageFiles")

        (image,) = files(1)
        self.assertEqual((image["kind"], image["name"]), ("image", "x.png"))
        (path,) = self.hub.rules.path.with_name("message-files").glob(f"*/{image['id']}-x.png")
        stored = path.read_bytes()
        # The PNG header holds the width: larger images are scaled down.
        self.assertEqual((stored[:4], int.from_bytes(stored[16:20], "big")), (b"\x89PNG", 2000))
        self.assertEqual(self.browser.evaluate("newSessionDraft"), {"text": "Fix this now", "files": [image]})
        self.assertTrue(self.browser.evaluate("""(() => {
            const [file, send] = [".session-file-btn", ".session-send-btn"]
                .map(name => document.querySelector(".session-new-prompt-wrap " + name).getBoundingClientRect());
            return send.width > 0 && file.right <= send.left && file.top === send.top;
        })()"""))

        def add(*contents):
            # Through the file picker of the button, which opens no dialog here.
            self.browser.evaluate("""(contents => {
                const click = HTMLInputElement.prototype.click;
                HTMLInputElement.prototype.click = function () {
                    if (!this.multiple) throw new Error('takes one file');
                    const transfer = new DataTransfer();
                    for (const [content, name] of contents) transfer.items.add(new File([content], name, { type: 'text/csv' }));
                    this.files = transfer.files;
                    this.onchange();
                };
                try {
                    document.querySelector('.session-new-prompt-wrap .session-file-btn').click();
                } finally {
                    HTMLInputElement.prototype.click = click;
                }
            })(%s)""" % json.dumps(contents))

        # Any other file goes unchanged, after the image.
        add(("a,b", "Data 1.csv"))
        _, data = files(2)
        self.assertEqual((data["kind"], data["name"]), ("file", "Data 1.csv"))
        (path,) = self.hub.rules.path.with_name("message-files").glob(f"*/{data['id']}-Data-1.csv")
        self.assertEqual(path.read_bytes(), b"a,b")

        add(("", "empty.csv"))
        wait_for(lambda: "The file is empty" in self.browser.evaluate(
            "document.getElementById('session-list-status').textContent"), timeout=15, what="the error")
        self.assertEqual(files(2), [image, data])
        self.assertFalse(self.browser.evaluate("document.getElementById('new-session-prompt').readOnly"))

        # Several files at once: one that fails is named and the rest are added in order.
        add(("c", "c.csv"), ("", "none.csv"), ("d", "d.csv"))
        self.assertEqual([file["name"] for file in files(4)], ["x.png", "Data 1.csv", "c.csv", "d.csv"])
        wait_for(lambda: "none.csv: The file is empty" in self.browser.evaluate(
            "document.getElementById('session-list-status').textContent"), timeout=15, what="the named error")
        for _ in range(2):
            self.browser.evaluate("document.querySelector('#new-session-prompt-files li:last-child button').click()")
        self.assertEqual(files(2), [image, data])

        # The draft survives a reload with its files, which can be removed.
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("Boolean(document.getElementById('new-session-prompt'))"),
                 timeout=15, what="the form")
        self.assertEqual(files(2), [image, data])
        self.browser.evaluate("document.querySelector('#new-session-prompt-files button').click()")
        self.assertEqual(files(1), [data])

        # Only the message lists the files, not the title; a failed launch gives both back.
        wait_for(lambda: self.browser.evaluate("Boolean(state.projects?.length)"), timeout=15, what="the project")
        for fork in (False, True):
            with self.subTest(fork=fork):
                result = self.browser.call("Runtime.evaluate", awaitPromise=True, returnByValue=True, expression="""(async fork => {
                    sessionProjectFilter = 'demo';
                    render();
                    const now = Date.now() / 1000;
                    sessionReport = { reported_at: now, sessions: [] };
                    const field = document.getElementById('new-session-prompt');
                    const files = field.messageFiles;
                    if (fork) {
                        startContinueOrForkSession({ runtime: 'claude', session_id: 'a', name: 'Old',
                            metadata: { project: 'Demo' } }, 'fork');
                        const empty = !field.value && !field.messageFiles.length;
                        if (!empty) return 'the draft is shown';
                        // The create button stands in for the file button until something is typed.
                        const visible = () => ['.session-file-btn', '.session-create-btn'].map(
                            name => field.form.querySelector(name).checkVisibility()).join();
                        if (visible() !== 'false,true') return 'empty: ' + visible();
                        field.value = 'x';
                        if (visible() !== 'true,false') return 'typed: ' + visible();
                        field.value = 'Fix this now';
                        changeMessageFiles(field, files);
                        setNewSessionDraft(null);
                    }
                    const original = window.fetch;
                    let request, title;
                    window.fetch = (url, options) => {
                        if (!options?.body) return new Promise(() => {});
                        request = JSON.parse(options.body);
                        title = pendingSessions[0].name;
                        return Promise.resolve({ ok: false, json: async () => ({ error: 'No luck' }) });
                    };
                    field.form.requestSubmit();
                    await new Promise(resolve => setTimeout(resolve, 200));
                    window.fetch = original;
                    return { prompt: request?.prompt, title, text: field.value, files: field.messageFiles };
                })(%s)""" % json.dumps(fork))["result"]["value"]
                self.assertTrue(result["prompt"].endswith(
                    f"Fix this now\n\nAttachments:\n- [file]({data['id']})"), result)
                self.assertEqual(result["title"], "Fix this now")
                self.assertTrue(result["text"].endswith("Fix this now"), result)
                self.assertEqual(result["files"], [data])

    def test_terminal_of_a_vm_session_takes_keys_and_returns_to_the_preview(self) -> None:
        commands = []

        def ssh_pty_command(mode, pane=None):
            commands.append((mode, pane))
            return ["sh", "-c", "stty size; read line; echo \"got $line\"; read line"]

        vm_manager = mock.Mock()
        vm_manager.get.return_value.ssh_pty_command = ssh_pty_command
        handler = make_handler(self.hub)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.browser.open(f"http://127.0.0.1:{server.server_address[1]}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionReport === 'object'"),
                 timeout=10, what="the Sessions tab")
        self.browser.evaluate("""(() => {
            window.fetch = () => new Promise(() => {});
            const now = Date.now() / 1000;
            window.live = hostname => ({ runtime: "claude", session_id: "a", name: "a", cwd: "~/x", metadata: {},
                status: "", hostname, tmux_pane: "123:%1", activity: "ready", updated_at: now });
            window.show = hostname => {
                if (selectedSession) closeSessionTerminal();
                sessionReport = { reported_at: now, sessions: [live(hostname)] };
                openSessionPane(live(hostname), false);
            };
            window.screenText = () => {
                const buffer = selectedSession.live?.terminal.buffer.active;
                return buffer ? Array.from({ length: buffer.length },
                    (_, i) => buffer.getLine(i).translateToString(true)).join("\\n") : "";
            };
            show("elsewhere");
        })()""")
        # Only now: the page would otherwise start with the setup of this VM.
        handler.vm_manager = vm_manager
        item = "document.getElementById('session-live-item')"
        self.assertTrue(self.browser.evaluate(f"{item}.hidden"))
        self.browser.evaluate("show('vm:default')")
        self.assertFalse(self.browser.evaluate(f"{item}.hidden"))
        self.browser.evaluate(f"{item}.click()")
        size = "(t => `${t.rows} ${t.cols}`)(selectedSession.live.terminal)"
        wait_for(lambda: self.browser.evaluate(size) in self.browser.evaluate("screenText()"),
                 timeout=10, what="the terminal with the size of its host")
        self.assertEqual(commands, [("session", "123:%1")])
        vm_manager.get.assert_called_with("default")
        visible = """['session-live', 'session-live-done', 'session-preview', 'session-input', 'session-terminate']
            .filter(id => document.getElementById(id).checkVisibility())"""
        self.assertEqual(self.browser.evaluate(visible), ["session-live", "session-live-done"])
        self.assertTrue(self.browser.evaluate("""(() => {
            const host = document.getElementById('session-live').getBoundingClientRect();
            const screen = document.querySelector('#session-live .xterm-screen').getBoundingClientRect();
            return screen.right <= host.right && screen.bottom <= host.bottom && host.bottom <= innerHeight;
        })()"""))
        self.browser.call("Input.insertText", text="hi")
        enter = {"key": "Enter", "windowsVirtualKeyCode": 13}
        self.browser.call("Input.dispatchKeyEvent", type="keyDown", text="\r", **enter)
        self.browser.call("Input.dispatchKeyEvent", type="keyUp", **enter)
        wait_for(lambda: "got hi" in self.browser.evaluate("screenText()"), timeout=10, what="the typed line")
        # Escape belongs to the terminal and does not leave the session.
        self.browser.call("Input.dispatchKeyEvent", type="keyDown", key="Escape", windowsVirtualKeyCode=27)
        wait_for(lambda: "^[" in self.browser.evaluate("screenText()"), timeout=10, what="Escape in the terminal")

        self.browser.evaluate("document.getElementById('session-live-done').click()")
        self.assertEqual(self.browser.evaluate(visible),
                         ["session-preview", "session-input", "session-terminate"])
        self.assertEqual(self.browser.evaluate("document.getElementById('session-live').childElementCount"), 0)
        # A terminal that ends by itself also returns to the preview.
        vm_manager.get.return_value.ssh_pty_command = lambda mode, pane=None: ["true"]
        self.browser.evaluate(f"{item}.click()")
        wait_for(lambda: self.browser.evaluate("document.getElementById('session-action-status').textContent")
                 == "The terminal was disconnected.", timeout=10, what="the end of the terminal")
        self.assertFalse(self.browser.evaluate("Boolean(selectedSession.live)"))

    def test_attachments_open_from_the_list_and_from_the_terminal(self) -> None:
        session_id = "11111111-1111-4111-8111-111111111111"
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"><rect width="40" height="30"/></svg>'
        files = {"wykres-ż.svg": svg, "note.txt": b"<b>not bold</b>\n", "page.html": b"<script>1</script>"}
        usage, now = UsageCache(), time.time()
        usage.ingest({"hostname": "vm", "measured_at": now, "usage_measured_at": None, "providers": {},
                      "local_models": [], "runtimes": ["claude"]},
                     sessions=[{"runtime": "claude", "session_id": session_id, "name": "Work", "cwd": "~",
                                "status": "", "updated_at": now, "metadata": {}, "tmux_pane": "1:%1"}])
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub, usage=usage))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        done = threading.Event()
        self.addCleanup(done.set)

        def post(path, body, content_type="application/json"):
            data = body if isinstance(body, bytes) else json.dumps({"hostname": "vm", **body}).encode()
            request = urllib.request.Request(url + path, data=data, headers={"Content-Type": content_type})
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)

        def agent(work):
            while not done.is_set():
                try:
                    work()
                except (OSError, ValueError):
                    time.sleep(0.1)

        def preview():
            if job := post("/api/agent/v1/tmux/preview", {})["job"]:
                post("/api/agent/v1/tmux/preview", {
                    "id": job["id"], "cols": 60, "rows": 4, "target": "1:%1",
                    "screen": "日本 ~/yolo/x/attachments/wykres-ż.svg.\nattachments/note.txt\nattachments/other.txt\n\n",
                    "attachments": {"session_id": session_id, "files": [
                        {"name": name, "size": len(data), "modified": int(now)} for name, data in files.items()]}})

        def attachments():
            if job := post("/api/agent/v1/attachments", {})["job"]:
                self.assertEqual(job["session_id"], session_id)
                post(f"/api/agent/v1/attachments/{job['id']}", files[job["name"]], "application/octet-stream")

        for work in (preview, attachments):
            threading.Thread(target=agent, args=(work,), daemon=True).start()
        self.browser.open(f"{url}/sessions/claude/{session_id}")
        button = "document.getElementById('session-attachments')"
        wait_for(lambda: self.browser.evaluate(f"{button}?.checkVisibility() && {button}.textContent === '3'"),
                 timeout=20, what="the attachments button")
        body = "document.querySelector('#attachments-dialog[open] .attachment-body')"

        def shown(result):
            return wait_for(lambda: self.browser.evaluate(f"{body}?.{result}"), timeout=10, what=result)

        def close():
            self.browser.evaluate("document.getElementById('attachments-dialog').close()")

        self.browser.evaluate(f"{button}.click()")
        self.assertEqual(self.browser.evaluate(f"{body}.querySelectorAll('.attachment-item').length"), 3)
        self.browser.evaluate(f"{body}.querySelector('[data-name=\"page.html\"]').click()")
        self.assertIn("no preview", shown("querySelector('p:not([role])')?.textContent"))
        self.assertEqual(self.browser.evaluate("document.querySelector('#attachments-dialog a').download"), "page.html")
        # Escape closes the dialog and leaves the session open.
        for kind in ("keyDown", "keyUp"):
            self.browser.call("Input.dispatchKeyEvent", type=kind, key="Escape", code="Escape", windowsVirtualKeyCode=27)
        wait_for(lambda: self.browser.evaluate(f"!{body}"), timeout=5, what="the dialog to close")
        self.assertTrue(self.browser.evaluate("Boolean(selectedSession)"))

        # The gallery loads only the images, and a loaded one opens without another request.
        self.browser.evaluate(f"{button}.click()")
        self.assertEqual(self.browser.evaluate(f"{body}.querySelectorAll('.attachment-item svg').length"), 3)
        self.browser.evaluate("""(() => {
          const original = window.fetch;
          window.opened = [];
          window.fetch = (url, options) => {
            if (url.startsWith('/api/ui/sessions/attachment?')) opened.push(new URLSearchParams(url.split('?')[1]).get('name'));
            return original(url, options);
          };
          document.querySelector('#attachments-dialog .session-grid-open').click();
        })()""")
        self.assertEqual(shown("querySelector('.attachment-tile img')?.naturalWidth"), 40)
        self.assertEqual(self.browser.evaluate(f"{body}.querySelectorAll('.attachment-tile svg').length"), 2)
        self.browser.evaluate(f"{body}.querySelector('.attachment-tile:has(img)').click()")
        self.assertEqual(shown("querySelector(':scope > img')?.naturalWidth"), 40)
        self.assertFalse(self.browser.evaluate("Boolean(document.querySelector('#attachments-dialog a'))"))
        # From file to file with the buttons and the arrow keys, which stop at the ends.
        names = self.browser.evaluate("sessionAttachments().map(file => file.name)")
        self.assertEqual(names, ["note.txt", "page.html", "wykres-ż.svg"])
        position = "document.querySelector('#attachments-dialog .attachment-steps span').textContent"
        title = "document.getElementById('attachments-title').textContent"
        start = names.index("wykres-ż.svg")
        self.assertEqual(self.browser.evaluate(position), f"{start + 1} / 3")
        for _ in names:
            self.browser.evaluate("document.querySelector('.attachment-steps [data-step=\"-1\"]').click()")
        self.assertEqual(self.browser.evaluate(title), names[0])
        self.assertTrue(self.browser.evaluate("document.querySelector('[data-step=\"-1\"]').disabled"))
        place = ("(r => [r.x, r.y])(document.querySelector('.attachment-steps [data-step=\"1\"]')"
                 ".getBoundingClientRect())")
        before = self.browser.evaluate(place)
        for name in [*names[1:], names[-1]]:
            for kind in ("keyDown", "keyUp"):
                self.browser.call("Input.dispatchKeyEvent", type=kind, key="ArrowRight", code="ArrowRight",
                                  windowsVirtualKeyCode=39)
            self.assertEqual(self.browser.evaluate(title), name)
            self.assertEqual(self.browser.evaluate(place), before)
        self.assertEqual(self.browser.evaluate("document.activeElement.dataset.step"), "-1")
        self.browser.click("#attachments-dialog .attachments-back", "‹")
        self.assertEqual(shown("querySelector('.attachment-tile img')?.naturalWidth"), 40)
        self.assertEqual(self.browser.evaluate("opened.filter(name => name.endsWith('.svg'))"), ["wykres-ż.svg"])
        self.browser.evaluate("document.querySelector('#attachments-dialog .session-grid-open').click()")
        self.assertEqual(self.browser.evaluate(f"{body}.querySelectorAll('.attachment-item').length"), 3)
        self.browser.evaluate("document.querySelector('#attachments-dialog .attachments-close').click()")
        wait_for(lambda: self.browser.evaluate("attachmentImages.size === 0"), timeout=5, what="the images to be freed")

        def click(row, column):
            x, y = self.browser.evaluate(f"""(() => {{
              const box = document.querySelector('#session-preview .xterm-screen').getBoundingClientRect();
              const {{ cols, rows }} = selectedSession.terminal;
              return [box.left + box.width * ({column} + 0.5) / cols, box.top + box.height * ({row} + 0.5) / rows];
            }})()""")
            for kind, pressed in (("mouseMoved", "none"), ("mousePressed", "left"), ("mouseReleased", "left")):
                self.browser.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, button=pressed, clickCount=1)
                time.sleep(0.1)

        # The last letter: the wide characters before the path must not shift the link.
        click(0, 5 + len("~/yolo/x/attachments/wykres-ż.svg") - 1)
        self.assertEqual(shown("querySelector('img')?.naturalWidth"), 40)
        close()
        click(1, 3)
        self.assertEqual(shown("querySelector('pre')?.textContent"), "<b>not bold</b>\n")
        self.assertEqual(shown("querySelector('a')?.download"), "note.txt")
        close()
        click(2, 3)  # not an attachment of this session
        time.sleep(0.5)
        self.assertTrue(self.browser.evaluate(f"!{body}"))

    def test_image_preview_fits_the_image(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof openAttachment === 'function' && "
                                               "Boolean(document.getElementById('attachments-dialog'))"),
                 timeout=10, what="the page")
        self.browser.evaluate("""(() => {
          const sizes = { 'small.svg': [40, 30], 'square.svg': [800, 800], 'tall.svg': [300, 3000] };
          selectedSession = { attachments: { session_id: 's', hostname: 'vm', files:
            Object.keys(sizes).map(name => ({ name, size: 1, modified: 1 })) } };
          window.fetchAttachment = async (_, name) => new Blob([`<svg xmlns="http://www.w3.org/2000/svg"
            width="${sizes[name][0]}" height="${sizes[name][1]}"><rect width="100%" height="100%"/></svg>`],
            { type: 'image/svg+xml' });
        })()""")
        layouts = {}
        for name in ("small.svg", "square.svg", "tall.svg", "small.svg"):
            self.browser.evaluate(f"void openAttachment('{name}')")
            layouts[name] = wait_for(lambda: self.browser.evaluate("""(() => {
              const dialog = document.getElementById('attachments-dialog');
              const body = dialog.querySelector('.attachment-body');
              const image = body.querySelector('img');
              if (!image?.naturalWidth || body.style.minHeight) return null;
              const [d, b, i] = [dialog, body, image].map(element => element.getBoundingClientRect());
              const next = dialog.querySelector('[data-step="1"]').getBoundingClientRect();
              return { next: [next.x, next.y], dialog: d.height, body: b.height, image: i.height, width: i.width, bodyWidth: b.width,
                       above: i.top - b.top, below: b.bottom - i.bottom, left: i.left - b.left, right: b.right - i.right,
                       scrolls: body.scrollHeight > body.clientHeight, window: innerHeight };
            })()"""), timeout=10, what=name)
        small, square, tall = (layouts[name] for name in ("small.svg", "square.svg", "tall.svg"))
        self.assertEqual(small["next"], square["next"])
        self.assertEqual(small["next"], tall["next"])
        self.assertEqual(small["dialog"], 360)
        self.assertEqual((small["width"], small["image"]), (40, 30))
        self.assertAlmostEqual(small["above"], small["below"], delta=1)
        self.assertGreater(small["above"], 50)
        self.assertAlmostEqual(small["left"], small["right"], delta=1)
        self.assertAlmostEqual(square["width"], square["bodyWidth"], delta=1)
        self.assertAlmostEqual(square["image"], square["body"], delta=1)
        self.assertTrue(360 < square["dialog"] < square["window"] - 32, square)
        self.assertEqual(tall["dialog"], tall["window"] - 32)
        self.assertEqual((tall["above"], tall["image"], tall["scrolls"]), (0, 3000, True))

    def test_attachments_are_sorted_by_name(self) -> None:
        self.browser.open(f"{self.url}/sessions")
        wait_for(lambda: self.browser.evaluate("typeof sessionAttachments === 'function'"), timeout=10, what="the page")
        self.assertEqual(self.browser.evaluate("""(() => {
          selectedSession = { attachments: { files: ['shot-10.png', 'Zdjęcie.png', 'shot-2.png', 'ala.txt']
            .map(name => ({ name })) } };
          return sessionAttachments().map(file => file.name);
        })()"""), ["ala.txt", "shot-2.png", "shot-10.png", "Zdjęcie.png"])

    def test_files_can_be_added_to_a_new_session_of_any_agent(self) -> None:
        self.hub.projects.add_project("Demo", [], 1, None)
        self.browser.open(f"{self.url}/sessions")
        button = "document.querySelector('.session-new-prompt-wrap .session-file-btn')"
        wait_for(lambda: self.browser.evaluate(f"Boolean({button})"), timeout=15, what="the file button")
        disabled = self.browser.evaluate(f"""['claude', 'antigravity'].map(runtime => {{
          const input = [...document.querySelectorAll('#new-session-form input[name="runtime"]')]
            .find(item => AGENT_PRESETS[item.value].runtime === runtime);
          input.checked = true;
          input.dispatchEvent(new Event('change', {{ bubbles: true }}));
          return {button}.disabled;
        }})""")
        self.assertEqual(disabled, [False, False])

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

    def test_known_directories_are_offered_as_tokens(self) -> None:
        session = "a" * 8 + "-0000-0000-0000-000000000000"
        workspace = f"/home/u/yolo/{session}"
        with mock.patch.object(self.hub, "_session_metadata", return_value={"workspace": workspace}):
            request = self._request(f"zed {workspace}/app --out={workspace} {workspace}-other", session)
        with self._rules_page():
            self._wait_for_queue("the tokens", tokens=[
                "zed", "<workdir>/*", "--out=<workdir>", "/home", "/u", "/yolo", f"/{session}-other"])
            self.browser.click("#queue-content .token-btn", "<workdir>/*")
            self._wait_until_approved(request)
        self.assertEqual([r["prefix"] for r in self.hub.rules.list_rules()], ["zed <workdir>/* *"])

    def test_parent_directories_are_marked(self) -> None:
        self._request("zed /a/../b --out=../c '..' main..topic v1.2..HEAD a...b")
        with self._rules_page():
            self._wait_for_queue("the request")
            marked = "[...document.querySelectorAll('#queue-content %s .parent-dir')].map(e => e.textContent)"
            self.assertEqual(self.browser.evaluate(marked % "pre.call-cmd"), [".."] * 3)
            self.assertTrue(self.browser.evaluate(marked % ".token-btn"))
            self.assertEqual(self.browser.evaluate(
                "getComputedStyle(document.querySelector('#queue-content .parent-dir')).color"), "rgb(248, 81, 73)")

    def test_late_answer_does_not_replace_a_newer_state(self) -> None:
        with self._rules_page():
            wait_for(lambda: self.browser.evaluate("typeof state !== 'undefined' && !state.initial"),
                     timeout=15, what="the state", interval=0.05)
            # Hold back an answer from before the request.
            self.browser.evaluate("""(() => {
                const realFetch = window.fetch;
                window.fetch = async (...args) => {
                    window.fetch = realFetch;
                    const response = await realFetch(...args);
                    const text = await response.text();
                    window.heldBack = true;
                    await new Promise(resolve => { window.release = resolve; });
                    return new Response(text);
                };
                window.lateFetch = fetchState().then(() => { window.lateDone = true; });
            })()""")
            wait_for(lambda: self.browser.evaluate("window.heldBack"), timeout=15, what="the old answer", interval=0.05)
            self._request("zed a")
            self._wait_for_queue("the request")
            self.browser.evaluate("autoCurrent.deadline = Date.now() + 60000, release(), undefined")
            wait_for(lambda: self.browser.evaluate("window.lateDone"), timeout=15, what="the late answer", interval=0.05)
            self.assertEqual(self.browser.evaluate("state.pending.length"), 1)
            self.assertTrue(self.browser.evaluate("Boolean(autoCurrent?.deadline)"))

    def test_countdown_follows_the_ask_rule(self) -> None:
        for action, verb, status in (("ask-deny", "Auto-deny", "denied"), ("ask-allow", "Auto-accept", "approved")):
            with self.subTest(action=action):
                rule = self.hub.rules.add_rule(
                    Rule(id="r1", kind="command_prefix", tool="Bash", prefix="zed *", action="allow"))
                with self._rules_page():
                    wait_for(lambda: self.browser.evaluate(
                        "Boolean(document.querySelector('#rule-r1 button[aria-label=Edit]')?.checkVisibility())"),
                        timeout=15, what="the rule", interval=0.05)
                    self.browser.evaluate("document.querySelector('#rule-r1 button[aria-label=Edit]').click()")
                    self.browser.evaluate(f"document.getElementById('edit-action-r1').value = {json.dumps(action)}")
                    self.browser.click("button.approve", "Save")
                    wait_for(lambda: self.hub.rules.list_rules()[0]["action"] == action,
                             timeout=15, what="the action", interval=0.05)
                    request = self._request(f"zed {action}")
                    self.assertEqual((request["status"], request["ask_rule_id"]), ("pending", rule.id))
                    self._wait_for_queue("the request")
                    self.assertEqual(self.browser.evaluate("autoCurrent.verb"), verb)
                    # Skip the wait for an idle operator and the countdown.
                    self.browser.evaluate("autoCurrent.deadline = Date.now(), undefined")
                    wait_for(lambda: self.hub.get_request(request["id"])["status"] == status,
                             timeout=15, what=f"the request to be {status}", interval=0.05)
                self.assertEqual(self.hub.get_request(request["id"])["decision"]["labels"][0], "lazy")
                self.hub.rules.delete_rule(rule.id)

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
                            body: JSON.stringify({name: 'Alpha', repos: [], color: 1}),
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

    def test_hide_bundled_rules(self) -> None:
        bundled = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundled.json"
        bundled.write_text(json.dumps([
            {"id": "b1", "kind": "command_prefix", "tool": "run", "action": "allow", "prefix": "ls *"}]))
        self.hub.rules = RuleStore(self.hub.rules.path, bundled)
        self.hub.rules.add_rule(
            Rule(id="r1", kind="command_prefix", tool="Bash", prefix="zed *", action="allow", project="Alpha"))
        shown = "[...document.querySelectorAll(\".rule-card\")].map(c => c.id).sort()"
        active = "document.querySelector('.rules-nav .sort-btn.active').textContent"
        with self._rules_page():
            wait_for(lambda: self.browser.evaluate(shown) == ["rule-b1", "rule-r1"], timeout=15, what="all rules")
            self.assertEqual(self.browser.evaluate(active), "With bundled")
            self.browser.click(".rules-nav .sort-btn", "Bundled only")
            self.assertEqual(self.browser.evaluate(shown), ["rule-b1"])
            # A link to a hidden own rule shows it.
            self.browser.evaluate("jumpToRule('r1')")
            self.assertEqual(self.browser.evaluate(shown), ["rule-b1", "rule-r1"])
            self.browser.click(".rules-nav .sort-btn", "No bundled")
            self.assertEqual(self.browser.evaluate(shown), ["rule-r1"])
            # Bundled rules apply everywhere, so nothing is left there.
            self.browser.evaluate("setRuleScopeFilter(\"all\")")
            self.assertEqual(self.browser.evaluate(shown), [])
            self.assertIn("No rules match", self.browser.evaluate("document.querySelector(\".empty\").textContent"))
        with self._rules_page():  # the choice is kept
            wait_for(lambda: self.browser.evaluate(shown) == ["rule-r1"], timeout=15, what="only the own rule")
            # A link to a hidden bundled rule shows it.
            self.browser.evaluate("jumpToRule(\"b1\")")
            self.assertEqual(self.browser.evaluate(shown), ["rule-b1", "rule-r1"])
            self.assertEqual(self.browser.evaluate(active), "With bundled")
            # Saved when this was a checkbox.
            for saved, mode in (("0", "exclude"), ("1", "all")):
                self.assertEqual(self.browser.evaluate(
                    f"prefSet(BUNDLED_RULES_MODE_KEY, '{saved}'), loadBundledRulesMode()"), mode)

    def test_log_marks_bundled_rules(self) -> None:
        bundled = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundled.json"
        bundled.write_text(json.dumps([
            {"id": "b1", "kind": "command_prefix", "tool": "run", "action": "allow", "prefix": "ls *"}]))
        self.hub.rules = RuleStore(self.hub.rules.path, bundled)
        self.hub.rules.add_rule(
            Rule(id="r1", kind="command_prefix", tool="Bash", prefix="zed *", action="allow"))
        for command in ("ls a", "zed a", "ls b && zed b"):
            self.assertEqual(self._request(command)["status"], "approved")
        # Per card, newest first: each rule and whether it is marked.
        marks = """[...document.querySelectorAll(".log-card")].map(card =>
            [...card.querySelectorAll(".rule-jump-link")].map(a =>
                [a.getAttribute("href"), a.parentElement.querySelector(":scope > .rule-bundled")?.textContent ?? ""]))"""
        own, shipped = ["#rule-r1", ""], ["#rule-b1", "bundled"]
        with self._rules_page():
            wait_for(lambda: self.browser.evaluate("typeof state === 'object' && state.history.length") == 3,
                     timeout=15, what="the log")
            self.browser.evaluate("setTab('history')")
            self.assertEqual(self.browser.evaluate(marks), [[shipped, own], [own], [shipped]])

    def test_export_rules_dialog(self) -> None:
        bundled = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundled.json"
        bundled.write_text(json.dumps([
            {"id": "b1", "kind": "command_prefix", "tool": "run", "action": "allow", "prefix": "ls *"},
            {"id": "b2", "kind": "tool", "tool": "grep", "action": "allow"},
        ]))
        self.hub.rules = RuleStore(self.hub.rules.path, bundled)
        has_button = "[...document.querySelectorAll('.rules-nav button')].some(b => b.textContent === 'Export rules')"
        with self._rules_page():
            wait_for(lambda: self.browser.evaluate("Boolean(document.querySelector('#rule-b1')?.checkVisibility())"),
                     timeout=15, what="the bundled rules")
            self.assertTrue(self.browser.evaluate(has_button))
            self.browser.click(".rules-nav .sort-btn", "No bundled")
            self.assertFalse(self.browser.evaluate(has_button))  # nothing but bundled rules
        for rule in (
            Rule(id="r1", kind="command_prefix", tool="Bash", prefix="zed *", action="allow", project="Alpha"),
            Rule(id="r2", kind="command_prefix", tool="Bash", prefix="yak *", action="allow"),
            Rule(id="r3", kind="domain", tool="WebFetch", prefix="example.com", action="allow", project="Alpha"),
        ):
            self.hub.rules.add_rule(rule)
        with self._rules_page():
            wait_for(lambda: self.browser.evaluate("Boolean(document.querySelector('#rule-r1')?.checkVisibility())"),
                     timeout=15, what="the rules")
            # The scope filter and the export button share a row above the section links.
            self.assertTrue(self.browser.evaluate("""(() => {
                const row = document.querySelector(".rules-nav > .rules-nav-row");
                const link = document.querySelector(".rules-nav > .rules-nav-link");
                return row.querySelector("select.rule-scope-filter") && row.querySelector(".rules-nav-link").textContent === "Export rules"
                    && row.getBoundingClientRect().bottom <= link.getBoundingClientRect().top;
            })()"""))
            # The bundled filter applies to the export too.
            for label, ids, note in (
                ("With bundled", ["b1", "b2", "r1", "r2", "r3"], ""),
                ("Bundled only", ["b1", "b2"], "Filtered by: Bundled only"),
                ("No bundled", ["r1", "r2", "r3"], "Filtered by: No bundled"),
            ):
                self.browser.click(".rules-nav .sort-btn", label)
                self.browser.click(".rules-nav button", "Export rules")
                self.assertCountEqual(self.browser.evaluate("selectedExportRules().map(r => r.id)"), ids)
                self.assertEqual(self.browser.evaluate(
                    "document.querySelector('#rules-export-dialog p.meta')?.textContent ?? ''"), note)
                self.browser.click("#rules-export-dialog button", "Close")
            self.browser.evaluate("setRuleScopeFilter('project:alpha')")
            # Without the clipboard API, copying selects a text field, which must be inside the dialog.
            self.browser.evaluate("""(() => {
                Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
                document.execCommand = () => {
                    const field = document.activeElement;
                    window.copiedText = field.value?.slice(field.selectionStart, field.selectionEnd);
                    return true;
                };
            })()""")
            self.browser.click(".rules-nav button", "Export rules")
            groups = self.browser.evaluate(
                "[...document.querySelectorAll('#rules-export-dialog label')].map(l => l.innerText.split(/\\s+/).join(' ').trim())")
            self.assertEqual(groups, ["Domains 1", "Commands 1"])
            self.browser.click("#rules-export-dialog button", "Copy 2 rules")
            lines = self.browser.evaluate("window.copiedText").splitlines()
            self.assertEqual([json.loads(line)["id"] for line in lines], ["r3", "r1"])
            self.browser.evaluate("document.querySelector('#rules-export-dialog input').click()")
            self.browser.click("#rules-export-dialog button", "Copy 1 rule")
            copied = json.loads(self.browser.evaluate("window.copiedText"))
            self.assertEqual(copied["id"], "r1")
            self.assertNotIn("recent_hits", copied)
            wait_for(lambda: self.browser.evaluate(
                "document.querySelector('#rules-export-dialog .approve').textContent") == "Copy 1 rule",
                timeout=5, what="the button label to return")
            # Nothing chosen, nothing to copy.
            self.browser.evaluate("document.querySelectorAll('#rules-export-dialog input')[1].click()")
            self.assertTrue(self.browser.evaluate("document.querySelector('#rules-export-dialog .approve').disabled"))
            self.browser.click("#rules-export-dialog button", "Close")
            self.assertFalse(self.browser.evaluate("document.getElementById('rules-export-dialog').open"))
