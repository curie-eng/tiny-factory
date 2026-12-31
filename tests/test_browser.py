"""Drive the shipped UI against two web apps sharing real PostgreSQL."""
import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect, sync_playwright

from support import fits, login, save_ticket, seed_tickets, serve
from test_engine import system


def wait_admin_loaded(page):
    expect(page.locator(".providers")).not_to_contain_text("Loading connections")
    expect(page.locator("[data-lesson-list]")).not_to_contain_text("Loading lessons")
    expect(page.locator("[data-repo-list]")).not_to_contain_text("Loading repositories")
    expect(page.locator("[data-token-list]")).not_to_contain_text("Loading tokens")
    expect(page.locator(".label-picker-value")).not_to_have_text("Loading labels…")


@pytest.fixture(scope="session")
def _chromium():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def browser(_chromium):
    existing = list(_chromium.contexts)
    yield _chromium
    errors = []
    for context in list(_chromium.contexts):
        if context not in existing:
            try:
                context.close()
            except Exception as exc:
                errors.append(exc)
    if errors:
        raise errors[0]


def test_shared_ticket_keyboard_theme_and_phone(system, tmp_path, browser):
    (first, second), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    (tmp_path / "team-logins").write_text("reader:viewer:sample")
    first.import_existing = True
    first.sync()
    posted, errors = [], []
    repo.comment = lambda *args: posted.append(args) or {"id": 44}
    with serve(first, pool, tmp_path) as a, serve(second, pool, tmp_path) as b:
        login_context = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="light")
        login_page = login_context.new_page()
        login_page.on("pageerror", lambda error: errors.append(str(error)))
        login_page.goto(a + "/login")
        expect(login_page.locator("img.horizon")).to_have_count(1)
        expect(login_page.locator("img.horizon")).to_have_attribute("src", "/static/horizon.svg")
        expect(login_page.locator('script[src="/static/mode.js"]')).to_have_count(0)
        expect(login_page.locator("html")).to_have_attribute("data-look", "dusk")
        assert login_page.evaluate("() => getComputedStyle(document.documentElement).colorScheme") == "dark"
        login_page.close()
        desktop = login(browser, a, "alex", 1280, errors)
        expect(desktop.locator("[data-theme-mode-toggle]")).to_have_count(0)
        expect(desktop.locator("[data-side-resizer]")).to_have_count(0)
        expect(desktop.locator("[data-sidebar-toggle]")).to_have_count(0)
        expect(desktop.locator("#theme-toast")).to_have_count(0)
        sidebar = desktop.locator(".sidebar")
        expect(sidebar).to_be_visible()
        assert abs(sidebar.bounding_box()["width"] - 280) < 1
        desktop.keyboard.press("Control+b")
        assert not desktop.locator("#app").evaluate("el => el.classList.contains('sidebar-hidden')")
        assert abs(sidebar.bounding_box()["width"] - 280) < 1
        desktop.evaluate("() => localStorage.setItem('ttf.mode.v1', 'light')")
        desktop.emulate_media(color_scheme="light")
        desktop.reload()
        expect(desktop.locator("html")).to_have_attribute("data-look", "dusk")
        assert desktop.evaluate("() => document.documentElement.dataset.mode || ''") == ""
        assert desktop.evaluate("() => getComputedStyle(document.documentElement).colorScheme") == "dark"
        desktop.keyboard.press("Control+k")
        expect(desktop.get_by_role("combobox")).to_be_focused()
        desktop.keyboard.press("Escape")
        expect(desktop.locator("dialog")).to_be_hidden()
        desktop.keyboard.press("Control+k")
        desktop.get_by_role("combobox").fill("Chnge")
        expect(desktop.locator(".quick-empty")).to_have_text("No matches")
        expect(desktop.locator(".quick-item")).to_have_count(0)
        desktop.get_by_role("combobox").fill("cHaNg")
        expect(desktop.locator(".quick-item-title")).to_have_text("Change")
        desktop.get_by_role("combobox").fill("iNbOx")
        expect(desktop.locator(".quick-item-title")).to_have_text("Inbox")
        desktop.keyboard.press("Escape")
        desktop.keyboard.press("Control+k")
        desktop.get_by_role("combobox").fill("#7")
        desktop.keyboard.press("Enter")
        expect(desktop).to_have_url(a + "/t/7")
        desktop.goto(a + "/")
        desktop.keyboard.press("Control+k")
        desktop.get_by_role("combobox").fill("github.com/org/project/issues/7")
        desktop.keyboard.press("Enter")
        expect(desktop).to_have_url(a + "/t/7")
        phone = login(browser, b, "reader", 360, errors)
        fits(phone)
        phone.goto(b + "/t/7")
        expect(phone.locator("#view")).to_contain_text("A small change.")
        fits(phone)
        expect(phone.locator("textarea.composer-input")).to_have_count(0)
        message = "Please keep the regression test."
        desktop.locator("textarea.composer-input").fill(message)
        desktop.get_by_role("button", name="Send", exact=True).click()
        expect(phone.locator("#view")).to_contain_text(message, timeout=10000)
        assert len(posted) == 1 and posted[0][:2] == (7, "local:alex\n" + message)
        desktop.locator("[data-logout]").click()
        expect(desktop).to_have_url(a + "/login")
        assert desktop.request.get(a + "/api/state").status == 401
        assert not errors


def test_failed_run_hides_live_steps_and_recovers_history(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 80, "title": "Failed publish", "status": "failed", "updated_at": now},
    ])
    save_ticket(node, 80, run=1, started_at=now - 120, ended_at=now - 5,
                summary="Published change.", failure="Publication is unconfirmed: the push was not confirmed.",
                pr_number=9, head_sha="a" * 40, published_sha="b" * 40, ci="none",
                steps=[dict(key="s0", name="Plan", state="done", cost_usd=0.01),
                       dict(key="s1", name="Implement", state="live")])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/80")
        expect(page.locator('#side-main .row[data-ticket="80"]')).to_have_count(1)
        detail = page.locator(".detail-pane")
        expect(detail).to_contain_text("Failed")
        expect(detail).not_to_contain_text("Working")
        expect(page.locator('.tracker-step[data-state="live"]')).to_have_count(0)
        expect(page.locator("[data-tracker] .tracker-compact-line")).to_have_count(0)
        expect(page.locator("[data-tracker] canvas")).to_have_count(0)
        expect(page.locator("[data-tracker] .tracker-steps")).to_be_visible()
        expect(page.locator("[data-tracker] .tracker-label-line").first).to_have_css(
            "text-overflow", "ellipsis")
        expect(page.locator('.tracker-step[data-step="wf_s0"] .tracker-label')).to_have_text("Plan")
        expect(page.locator('.tracker-step[data-step="wf_s0"]')).to_have_attribute("data-state", "done")
        expect(page.locator('.tracker-step[data-step="wf_s0"] .tracker-time')).to_have_text("$0.010")
        expect(page.locator('.tracker-step[data-step="wf_s1"] .tracker-label')).to_have_text("Implement")
        expect(page.locator('.tracker-step[data-step="wf_s1"]')).to_have_attribute("data-state", "done")
        expect(page.locator(".work-line.is-running")).to_have_count(0)
        expect(page.locator(".composer-status-text")).to_have_text("Failed")
        page.reload()
        expect(page.locator(".detail-pane")).to_contain_text("Failed")
        expect(page.locator(".detail-pane")).not_to_contain_text("Working")
        expect(page.locator('.tracker-step[data-state="live"]')).to_have_count(0)
        expect(page.locator(".work-line.is-running")).to_have_count(0)
        expect(page.locator(".composer-status-text")).to_have_text("Failed")

        save_ticket(node, 80, status="waiting_ci", ci="running", failure="", mergeable=True, conflict=False,
                    head_sha="c" * 40, summary="Confirmed on GitHub.",
                    steps=[dict(key="s0", name="Plan", state="done", cost_usd=0.01),
                           dict(key="s1", name="Implement", state="done", cost_usd=0.02)])
        expect(page.locator(".composer-status-text")).to_contain_text("Waiting for CI", timeout=10000)
        expect(page.locator(".outcome.failure")).to_have_count(0)
        expect(page.locator(".detail-pane")).to_contain_text("Confirmed on GitHub.")
        expect(page.locator('.tracker-step[data-step="wf_s1"]')).to_have_attribute("data-state", "done")
        expect(page.locator('.tracker-step[data-step="wf_s1"] .tracker-time')).to_have_text("$0.020")
        page.reload()
        expect(page.locator(".composer-status-text")).to_contain_text("Waiting for CI")
        expect(page.locator(".outcome.failure")).to_have_count(0)
        expect(page.locator(".detail-pane")).not_to_contain_text("Publication is unconfirmed")
        expect(page.locator(".detail-pane")).to_contain_text("Confirmed on GitHub.")
        expect(page.locator('.tracker-step[data-step="wf_s1"]')).to_have_attribute("data-state", "done")
        assert not errors


def test_ticket_tabs_keyboard_and_removed_active_tab(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 60, "title": "Tabbed ticket", "status": "stopped", "updated_at": now},
    ])
    save_ticket(node, 60, tested=["Verified change."])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/60")
        chat = page.get_by_role("tab", name="Chat")
        tests = page.get_by_role("tab", name="Tests")
        expect(page.get_by_role("tab", name="Plan")).to_have_count(0)
        expect(page.get_by_role("tab", name="Evidence")).to_have_count(0)
        expect(chat).to_have_attribute("aria-selected", "true")
        expect(page.locator("#panel-chat")).to_be_visible()
        expect(page.locator("#panel-tests")).to_be_hidden()
        expect(page.locator(".check-list.tested")).to_contain_text("Verified change.")

        chat.focus()
        page.keyboard.press("ArrowLeft")
        expect(tests).to_be_focused()
        expect(tests).to_have_attribute("aria-selected", "true")
        expect(tests).to_have_attribute("tabindex", "0")
        expect(chat).to_have_attribute("tabindex", "-1")
        expect(page.locator("#panel-tests")).to_be_visible()
        expect(page.locator("#panel-chat")).to_be_hidden()

        page.keyboard.press("Home")
        expect(chat).to_be_focused()
        expect(chat).to_have_attribute("aria-selected", "true")
        expect(page.locator("#panel-chat")).to_be_visible()

        page.keyboard.press("End")
        expect(tests).to_be_focused()
        expect(tests).to_have_attribute("aria-selected", "true")
        expect(page.locator("#panel-tests")).to_be_visible()

        page.keyboard.press("ArrowRight")
        expect(chat).to_be_focused()
        expect(page.locator("#panel-chat")).to_be_visible()
        page.keyboard.press("ArrowRight")
        expect(tests).to_be_focused()
        expect(tests).to_have_attribute("aria-selected", "true")
        expect(page.locator("#panel-tests")).to_be_visible()
        page.keyboard.press("ArrowDown")
        expect(chat).to_be_focused()
        expect(page.locator("#panel-chat")).to_be_visible()
        page.keyboard.press("ArrowUp")
        expect(tests).to_be_focused()
        expect(page.locator("#panel-tests")).to_be_visible()

        save_ticket(node, 60, tested=[])
        expect(tests).to_have_count(0, timeout=10000)
        expect(chat).to_have_attribute("aria-selected", "true")
        expect(page.locator("#panel-chat")).to_be_visible()
        expect(page.locator("#panel-tests")).to_have_count(0)
        assert not errors


def test_dismiss_and_clear_act_immediately(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 70, "title": "Close failed", "status": "failed", "updated_at": now + 1},
        {"number": 72, "title": "Clear one", "status": "failed", "updated_at": now + 3},
        {"number": 73, "title": "Clear two", "status": "failed", "updated_at": now + 4},
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        expect(page.locator("#undo-bar")).to_have_count(0)

        page.goto(origin + "/t/70")
        close = page.locator('[data-focus="close-70"]')
        expect(close).to_have_attribute("data-action", "close-ticket")
        with page.expect_response("**/api/dismiss") as response:
            close.click()
        assert response.value.json()["ok"]
        assert parse_qs(response.value.request.post_data)["t"] == ["70"]
        expect(page.locator(".detail-pane")).to_contain_text("Cleared by you.")
        expect(page.locator('[data-focus="close-70"]')).to_have_count(0)

        page.goto(origin + "/")
        page.keyboard.press("Control+k")
        page.get_by_role("combobox").fill("Clear finished")
        with page.expect_response("**/api/dismiss") as response:
            page.keyboard.press("Enter")
        assert response.value.json()["ok"]
        ids = set(parse_qs(response.value.request.post_data)["t"][0].split(","))
        assert ids == {"72", "73"}
        expect(page.locator("#undo-bar")).to_have_count(0)

        state = page.request.get(origin + "/api/state").json()
        for n in (70, 72, 73):
            ticket = next(t for t in state["tickets"] if t["number"] == n)
            assert ticket["dismissed"] is True
        assert not errors


def test_dismiss_failure_keeps_row_actionable(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 74, "title": "Retry dismiss", "status": "failed", "updated_at": now},
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/74")
        page.route("**/api/dismiss", lambda route: route.fulfill(
            status=409, content_type="application/json",
            body=json.dumps({"ok": False, "error": "Someone is already acting on this."})))
        close = page.locator('[data-focus="close-74"]')
        with page.expect_response("**/api/dismiss"):
            close.click()
        expect(page.locator(".thread-head-sub .merge-error")).to_contain_text(
            "Not cleared: Someone is already acting on this.")
        close = page.locator('[data-focus="close-74"]')
        expect(close).to_be_enabled()
        page.unroute("**/api/dismiss")
        with page.expect_response("**/api/dismiss") as response:
            close.click()
        assert response.value.json()["ok"]
        state = page.request.get(origin + "/api/state").json()
        ticket = next(t for t in state["tickets"] if t["number"] == 74)
        assert ticket["dismissed"] is True
        assert not errors


def test_pr_close_acts_on_first_click(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    repo.branch = "teeny-tiny/7-1"
    repo.git("checkout", "-b", repo.branch)
    repo.created = True
    node.sync()
    errors = []
    closed = []
    repo.close = lambda pr, sha: closed.append((pr, sha))
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/7")
        save_ticket(node, 7, ci="failed")
        close = page.locator('[data-focus="close-7"]')
        expect(close).to_have_attribute("data-action", "close", timeout=10000)
        with page.expect_response("**/api/close?t=7") as response:
            close.click()
        assert response.value.json()["ok"] and len(closed) == 1 and closed[0][0] == 9
        expect(page.locator('[data-focus="close-7"]')).to_have_count(0, timeout=10000)
        assert not errors


def test_closed_ticket_shows_reopen_and_new_pr_controls(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    repo.branch = "teeny-tiny/7-1"
    repo.git("checkout", "-b", repo.branch)
    repo.created = True
    node.sync()
    ticket = node.state()["tickets"][0]
    sha = ticket["head_sha"]
    repo.close = lambda pr, sha: None
    repo.comment = lambda *args, **kwargs: {"id": 600}
    node.action("close", 7, {"sha": sha}, "alex")
    assert node.state()["tickets"][0]["status"] == "closed"
    reopened = []
    repo.reopen = lambda pr: reopened.append(pr)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/7")
        expect(page.locator('[data-focus="reopen-7"]')).to_be_visible()
        retry = page.locator('[data-focus="retry-7"]')
        expect(retry).to_be_visible()
        expect(retry).to_contain_text("New PR")
        composer = page.locator("textarea.composer-input")
        expect(composer).to_be_visible()
        expect(composer).to_be_enabled()
        expect(composer).to_have_attribute("placeholder", "Ask for a new PR on #7")
        composer.fill("Please start fresh.")
        with page.expect_response("**/api/message") as response:
            page.locator(".composer-send").click()
        assert response.value.json()["ok"]
        state = page.request.get(origin + "/api/state").json()
        queued = next(t for t in state["tickets"] if t["number"] == 7)
        assert queued["status"] == "queued" and queued["kind"] == "work"
        assert "pr_number" not in queued and "pr_url" not in queued

        save_ticket(node, 7, status="closed", pr_number=9, pr_url=ticket["pr_url"],
                    branch="teeny-tiny/7-1", head_sha=sha, published_sha=ticket.get("published_sha", sha),
                    conflict=False, ci="passed", ci_url="", behind=False, mergeable=True)
        page.reload()
        with page.expect_response("**/api/retry?t=7") as response:
            page.locator('[data-focus="retry-7"]').click()
        assert response.value.json()["ok"]
        state = page.request.get(origin + "/api/state").json()
        queued = next(t for t in state["tickets"] if t["number"] == 7)
        assert queued["status"] == "queued" and queued["kind"] == "work"
        assert "pr_number" not in queued and "pr_url" not in queued

        save_ticket(node, 7, status="closed", pr_number=9, pr_url=ticket["pr_url"],
                    branch="teeny-tiny/7-1", head_sha=sha, published_sha=ticket.get("published_sha", sha),
                    conflict=False, ci="passed", ci_url="", behind=False, mergeable=True)
        page.reload()
        with page.expect_response("**/api/reopen?t=7") as response:
            page.locator('[data-focus="reopen-7"]').click()
        assert response.value.json()["ok"] and reopened == [9]
        assert not errors


def test_mobile_merge_rejects_new_head(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    repo.branch = "teeny-tiny/7-1"
    repo.git("checkout", "-b", repo.branch)
    repo.created = True
    node.sync()
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 390, errors)
        page.goto(origin + "/t/7")
        merge = page.locator('[data-focus="merge-7"]')
        expect(merge).to_have_attribute("data-action", "merge")
        repo.git("commit", "--allow-empty", "-m", "Unreviewed change")
        with page.expect_response("**/api/merge?t=7") as response:
            merge.click()
        assert response.value.json()["ok"] is False
        assert "The branch changed" in response.value.json()["error"]
        expect(page.locator(".merge-error")).to_contain_text("The branch changed")
        fits(page)
        assert repo.merged == 0
        node.sync()
        page.reload()
        merge = page.locator('[data-focus="merge-7"]')
        with page.expect_response("**/api/merge?t=7") as response:
            merge.click()
        assert response.value.json()["ok"] is True and repo.merged == 1
        expect(page.locator(".merge-btn")).to_have_count(0)
        assert not errors


def test_sse_head_change_requires_ack(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    repo.branch = "teeny-tiny/7-1"
    repo.git("checkout", "-b", repo.branch)
    repo.created = True
    node.sync()
    old_sha = repo.pull()["head"]["sha"]
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/7")
        expect(page.locator(".reviewed-sha")).to_contain_text(old_sha[:7])
        merge = page.locator('[data-focus="merge-7"]')
        expect(merge).to_have_attribute("data-action", "merge")

        save_ticket(node, 7, title="Unchanged revision")
        expect(page.locator(".thread-title")).to_have_text("Unchanged revision", timeout=10000)
        expect(page.locator('[data-focus="merge-7"]')).to_have_attribute("data-action", "merge")
        expect(page.locator(".reviewed-sha")).to_contain_text(old_sha[:7])

        repo.git("commit", "--allow-empty", "-m", "Unreviewed change")
        new_sha = repo.git("rev-parse", repo.branch)
        save_ticket(node, 7, title="New revision", head_sha=new_sha)
        expect(page.locator(".thread-title")).to_have_text("New revision", timeout=10000)
        merge = page.locator('[data-focus="merge-7"]')
        expect(merge).to_be_disabled()
        expect(page.locator(".thread-head-sub")).to_contain_text(
            "New revision pushed while viewing. Review it, then acknowledge to merge.")
        expect(page.locator(".reviewed-sha")).to_contain_text(old_sha[:7])
        posts = []
        page.on("request", lambda request: posts.append(request.url) if "/api/merge" in request.url else None)
        merge.click(force=True)
        page.wait_for_timeout(200)
        assert not posts and repo.merged == 0

        page.get_by_role("button", name="Acknowledge new revision").click()
        expect(page.locator(".reviewed-sha")).to_contain_text(new_sha[:7])
        merge = page.locator('[data-focus="merge-7"]')
        expect(merge).to_have_attribute("data-action", "merge")
        with page.expect_response("**/api/merge?t=7") as response:
            merge.click()
        assert response.value.json()["ok"] is True
        assert parse_qs(response.value.request.post_data)["sha"] == [new_sha]
        assert repo.merged == 1
        assert not errors


def test_run_ci_button_for_member_and_hidden_for_viewer_or_ineligible(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    (tmp_path / "team-logins").write_text("reader:viewer:sample\nwriter:member:sample")
    repo.branch = "teeny-tiny/7-1"
    repo.git("checkout", "-b", repo.branch)
    repo.created = True
    reruns = []
    repo.rerun = lambda number, sha: reruns.append((number, sha))
    node.sync()
    save_ticket(node, 7, status="pr_open", ci="passed", mergeable=True, conflict=False)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        member = login(browser, origin, "writer", 1280, errors)
        member.goto(origin + "/t/7")
        member.get_by_role("tab", name="Tests").click()
        expect(member.get_by_role("button", name="Run CI")).to_have_count(0)

        save_ticket(node, 7, ci="failed")
        viewer = login(browser, origin, "reader", 1280, errors)
        viewer.goto(origin + "/t/7")
        viewer.get_by_role("tab", name="Tests").click()
        expect(viewer.get_by_role("button", name="Run CI")).to_have_count(0)

        member.reload()
        member.get_by_role("tab", name="Tests").click()
        run_ci = member.get_by_role("button", name="Run CI")
        expect(run_ci).to_be_visible()
        state = member.request.get(origin + "/api/state").json()
        ticket = next(t for t in state["tickets"] if t["number"] == 7)
        assert ticket["can_run_ci"] is True
        with member.expect_response("**/tickets/7/run-ci") as response:
            run_ci.click()
        assert response.value.json()["ok"]
        expect(member.locator(".composer-status-text")).to_contain_text("Waiting for CI", timeout=10000)
        expect(member.get_by_role("button", name="Run CI")).to_have_count(0)
        expect(member.locator('.check-ci[data-ci="running"]')).to_be_visible()
        assert reruns == [(9, ticket["head_sha"])]
        state = member.request.get(origin + "/api/state").json()
        ticket = next(t for t in state["tickets"] if t["number"] == 7)
        assert ticket["status"] == "waiting_ci" and ticket["ci"] == "running"
        assert ticket["can_run_ci"] is False
        assert not errors


def test_deferred_merge_can_be_cancelled(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    repo.branch = "teeny-tiny/7-1"
    repo.git("checkout", "-b", repo.branch)
    repo.created = True
    repo.pr = lambda number: dict(repo.pull(), ci="running", mergeable=True)
    node.sync()
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/7")
        merge = page.locator('[data-focus="merge-7"]')
        expect(merge).to_have_attribute("data-action", "merge")
        with page.expect_response("**/api/merge?t=7") as response:
            merge.click()
        assert response.value.json()["ok"]
        assert response.value.json()["ticket"]["status"] == "merging"
        merge = page.locator('[data-focus="merge-7"]')
        expect(merge).to_have_attribute("data-action", "merge-cancel", timeout=10000)
        expect(merge).to_contain_text("Cancel merge")
        expect(page.locator(".composer-status-text")).to_have_text("Merging")
        expect(page.locator('.shelf[data-shelf="merging"]')).to_have_count(0)
        ci_row = page.locator('.shelf[data-shelf="ci"] .row[data-ticket="7"]')
        expect(ci_row).to_have_count(1)
        expect(ci_row.locator(".row-live-state")).to_have_text("Merging")

        with page.expect_response("**/api/merge/cancel?t=7") as response:
            merge.click()
        assert response.value.json()["ok"]
        assert response.value.json()["ticket"]["status"] == "waiting_ci"
        expect(page.locator('[data-focus="merge-7"]')).to_have_attribute("data-action", "merge", timeout=10000)
        expect(page.locator(".composer-status-text")).to_contain_text("Waiting for CI")
        expect(page.locator('.shelf[data-shelf="ci"] .row[data-ticket="7"]')).to_have_count(1)
        assert repo.merged == 0
        assert not errors



def test_running_conflict_row_shows_live_indicator(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 81, "title": "Running conflict", "status": "running", "updated_at": now + 5},
        {"number": 82, "title": "Queued conflict", "status": "queued", "updated_at": now + 4},
        {"number": 83, "title": "Open conflict", "status": "pr_open", "updated_at": now + 3},
        {"number": 84, "title": "Queued CI", "status": "queued", "updated_at": now + 2},
        {"number": 85, "title": "Running CI", "status": "running", "updated_at": now + 1},
    ])
    save_ticket(node, 81, conflict=True, ci="passed", additions=3, deletions=1)
    save_ticket(node, 82, conflict=True, ci="passed", additions=3, deletions=1)
    save_ticket(node, 83, conflict=True, ci="passed", mergeable=False)
    save_ticket(node, 84, conflict=False, ci="failed")
    save_ticket(node, 85, conflict=False, ci="failed")

    def assert_row_fits(row):
        layout = row.evaluate("""el => {
          const link = el.querySelector('.row-link');
          const sub = el.querySelector('.row-subline');
          const live = el.querySelector('.row-live-state.is-live');
          const lr = link.getBoundingClientRect();
          const rr = live.getBoundingClientRect();
          return {
            link: link.scrollWidth <= link.clientWidth + 1,
            subline: sub.scrollWidth <= sub.clientWidth + 1,
            inside: rr.left >= lr.left - 1 && rr.right <= lr.right + 1,
          };
        }""")
        assert all(layout.values()), layout

    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/81")
        working = page.locator('.shelf[data-shelf="working"]')
        conflict_row = working.locator('.row[data-ticket="81"]')
        expect(conflict_row).to_have_count(1)
        indicator = conflict_row.locator(".row-live-state.is-live")
        expect(indicator).to_be_visible()
        expect(indicator).to_have_text("Fixing conflict")
        assert conflict_row.locator(".row-ico .is-spinning").count() == 0
        icon_svg = conflict_row.locator(".row-ico svg")
        expect(icon_svg).to_have_css("animation-name", "none")
        expect(icon_svg).to_have_css("transform", "none")
        page.wait_for_function("""() => {
          const el = document.querySelector('.shelf[data-shelf="working"] .row[data-ticket="81"] .row-live-state.is-live');
          if (!el) return false;
          const s = getComputedStyle(el, '::before');
          return s.content !== 'none' && s.content !== 'normal' && s.width === '6px' && s.animationName === 'pulse';
        }""")
        assert_row_fits(conflict_row)

        for number in (82, 83, 84):
            row = page.locator(f'.sidebar .row[data-ticket="{number}"]')
            expect(row).to_have_count(1)
            expect(row.locator(".row-live-state.is-live")).to_have_count(0)

        ci_row = working.locator('.row[data-ticket="85"]')
        expect(ci_row).to_have_count(1)
        expect(ci_row.locator(".row-live-state.is-live")).to_be_visible()
        expect(ci_row.locator(".row-live-state")).to_have_text("Fixing CI")
        assert_row_fits(ci_row)

        page.emulate_media(reduced_motion="reduce")
        expect(indicator).to_be_visible()
        page.wait_for_function("""() => {
          const el = document.querySelector('.shelf[data-shelf="working"] .row[data-ticket="81"] .row-live-state.is-live');
          return Boolean(el) && getComputedStyle(el, '::before').animationName === 'none';
        }""")
        assert_row_fits(conflict_row)

        phone = login(browser, origin, "alex", 360, errors)
        phone.goto(origin + "/")
        fits(phone)
        phone_row = phone.locator('.sidebar .row[data-ticket="81"]')
        expect(phone_row.locator(".row-live-state.is-live")).to_be_visible()
        assert_row_fits(phone_row)
        fits(phone)
        assert not errors


def test_sidebar_running_rows_show_live_clock(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 86, "title": "Running started", "status": "running", "updated_at": now - 10},
        {"number": 87, "title": "Running fallback", "status": "running", "updated_at": now - 70},
        {"number": 88, "title": "Running conflict", "status": "running", "updated_at": now - 20},
        {"number": 89, "title": "Running fixing ci", "status": "running", "updated_at": now - 30},
        {"number": 90, "title": "Stopped row", "status": "stopped", "updated_at": now - 180},
        {"number": 91, "title": "Queued row", "status": "queued", "updated_at": now - 360},
    ])
    save_ticket(node, 86, started_at=now - 125)
    save_ticket(node, 88, conflict=True, ci="passed", started_at=now - 95)
    save_ticket(node, 89, ci="failed", started_at=now - 45)
    updated = {86: now - 10, 87: now - 70, 88: now - 20, 89: now - 30, 90: now - 180, 91: now - 360}
    with node.store.lock(0) as conn:
        for number, updated_at in updated.items():
            ticket = node.store.ticket(conn, number)
            ticket["updated_at"] = updated_at
            node.store.save(conn, ticket)
    expected_since = {86: now - 125, 87: now - 70, 88: now - 95, 89: now - 45}
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/86")
        working = page.locator('.shelf[data-shelf="working"]')
        for number, since in expected_since.items():
            row = working.locator(f'.row[data-ticket="{number}"]')
            expect(row).to_have_count(1)
            age = row.locator(".row-age")
            expect(age).to_have_attribute("data-live-clock", "1")
            expect(age).to_have_attribute("data-live-since", str(since))
            expect(age).to_have_text(re.compile(r"^\d+[smh]$"))
            if number == 89:
                expect(age).to_have_text(re.compile(r"^\d+s$"))

        page.locator('[data-shelf-toggle="done"]').click()
        for number, age_text in ((90, "3m"), (91, "6m")):
            row = page.locator(f'.sidebar .row[data-ticket="{number}"]')
            expect(row).to_have_count(1)
            age = row.locator(".row-age")
            assert age.get_attribute("data-live-clock") is None
            expect(age).to_have_attribute("data-age-at", str(updated[number]))
            expect(age).to_have_text(age_text)
        assert not errors


def test_ticket_markdown_on_phone(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    issue = repo.issues("teeny-tiny")[0]
    issue["body"] = ("## Problem\n\nSummarize `daily_sales` and [details](https://example.com).\n\n"
                     "1. Count\n2. Total\n\n<script>bad()</script>")
    repo.issues = lambda label: [issue]
    node.sync()
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 360, errors)
        page.goto(origin + "/t/7")
        body = page.locator(".is-ticket .msg-text")
        expect(body.locator("code")).to_have_text("daily_sales")
        assert body.locator("h2").all_text_contents() == ["Problem"]
        assert body.locator("ol li").all_text_contents() == ["Count", "Total"]
        link = body.locator("a")
        expect(link).to_have_attribute("href", "https://example.com")
        expect(link).to_have_attribute("target", "_blank")
        expect(link).to_have_attribute("rel", "noopener noreferrer")
        assert not body.locator("script").count() and "bad()" not in body.inner_text() and not errors

        save_ticket(node, 7, status="stopped", summary="Summary with `plain` **fields**.",
                    failure="", tested=["Verified `change`."])
        summary = page.locator(".thread-msg.is-agent .md")
        expect(summary.locator("strong")).to_have_text("fields", timeout=10000)
        expect(summary.locator("code")).to_have_text("plain")
        expect(page.locator(".check-list.tested code")).to_have_text("change")

        save_ticket(node, 7, status="question", summary="",
                    question="Pick **one** <img src=x onerror=alert(1)>.", tested=[])
        question = page.locator(".outcome.question .q-text")
        expect(question.locator("strong")).to_have_text("one", timeout=10000)
        assert not question.locator("img").count() and "onerror" not in question.inner_text()

        save_ticket(node, 7, status="failed", question="",
                    failure="Failed **step**:\n\n- check `x`\n\n```py\nprint('ok')\n```\n\n<script>bad()</script>")
        failure = page.locator(".outcome.failure .md")
        expect(failure.locator("strong")).to_have_text("step", timeout=10000)
        expect(failure.locator("li code")).to_have_text("x")
        expect(failure.locator("pre code")).to_contain_text("print('ok')")
        assert not failure.locator("script").count() and "bad()" not in failure.inner_text()

        now = int(time.time())
        save_ticket(node, 7, status="stopped", summary="", failure="", messages=[
            {"at": now, "who": "ticket", "name": "Ticket", "text": "Ticket body."},
            {"at": now + 1, "who": "person", "name": "alex",
             "text": "Message with `code` and <script>bad()</script>."},
        ])
        message = page.locator(".thread-msg.is-person .msg-text")
        expect(message.locator("code")).to_have_text("code", timeout=10000)
        assert not message.locator("script").count() and "bad()" not in message.inner_text()

        page.evaluate("""() => {
          const original = window.fetch;
          window.fetch = (url, options) => String(url).startsWith('/api/message')
            ? new Promise(() => {})
            : original(url, options);
        }""")
        page.locator("textarea.composer-input").fill("Pending <img src=x onerror=alert(1)> and `code`")
        page.locator("button.composer-send").click()
        expect(page.locator("button.composer-send")).to_be_disabled()
        expect(page.locator("textarea.composer-input")).to_have_value("Pending <img src=x onerror=alert(1)> and `code`")
        assert not page.locator(".thread-msg img").count()
        assert not errors
        page.reload()
        fits(page)


def test_collapsed_shelf_pins_current_ticket(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 7, "title": "Done current", "status": "stopped", "updated_at": now + 30},
        {"number": 8, "title": "Done sibling", "status": "stopped", "updated_at": now + 20},
        {"number": 9, "title": "Working current", "status": "running", "updated_at": now + 10},
        {"number": 10, "title": "Working sibling", "status": "running", "updated_at": now + 5},
        {"number": 11, "title": "Other done", "status": "stopped", "started_by": "sam", "updated_at": now + 40},
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/7")
        done = page.locator('.shelf[data-shelf="done"]')
        working = page.locator('.shelf[data-shelf="working"]')
        expect(done.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(done.locator(".shelf-label")).to_have_text("Done")
        expect(done.locator(".row")).to_have_count(1)
        expect(done.locator(".row")).to_have_attribute("data-ticket", "7")
        expect(page.locator('.sidebar .row[data-ticket="7"]')).to_have_count(1)
        expect(page.locator('.sidebar .row[data-ticket="8"]')).to_have_count(0)
        expect(page.locator('.sidebar .row[data-ticket="11"]')).to_have_count(0)
        expect(done.locator(".row-link")).to_have_attribute("aria-current", "true")

        working.locator(".shelf-head").click()
        expect(working.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(page.locator('.sidebar .row[data-ticket="9"]')).to_have_count(0)

        page.goto(origin + "/t/9")
        expect(done.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(done.locator(".row")).to_have_count(0)
        expect(working.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(working.locator(".row")).to_have_count(1)
        expect(working.locator(".row")).to_have_attribute("data-ticket", "9")
        expect(page.locator('.sidebar .row[data-ticket="10"]')).to_have_count(0)

        working.locator(".shelf-head").click()
        expect(working.locator(".shelf-head")).to_have_attribute("aria-expanded", "true")
        expect(working.locator(".row")).to_have_count(2)
        working.locator(".shelf-head").click()
        expect(working.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(working.locator(".row")).to_have_count(1)
        expect(working.locator(".row")).to_have_attribute("data-ticket", "9")

        page.goto(origin + "/t/10")
        expect(working.locator(".row")).to_have_count(1)
        expect(working.locator(".row")).to_have_attribute("data-ticket", "10")
        expect(done.locator(".row")).to_have_count(0)
        page.goto(origin + "/t/11")
        expect(done.locator(".row")).to_have_count(1)
        expect(done.locator(".row")).to_have_attribute("data-ticket", "11")
        expect(working.locator(".row")).to_have_count(0)
        assert not errors


def test_pinned_current_follows_live_status_changes(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 20, "title": "Live ticket", "status": "running", "updated_at": now + 20},
        {"number": 21, "title": "Done sibling", "status": "stopped", "updated_at": now + 10},
        {"number": 22, "title": "Other done", "status": "stopped", "started_by": "sam", "updated_at": now + 30},
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/20")
        working = page.locator('.shelf[data-shelf="working"]')
        done = page.locator('.shelf[data-shelf="done"]')
        working.locator(".shelf-head").click()
        expect(working.locator(".row")).to_have_count(1)
        expect(working.locator(".row")).to_have_attribute("data-ticket", "20")

        save_ticket(node, 20, status="merged")
        expect(working.locator(".row")).to_have_count(0, timeout=10000)
        expect(working.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(done.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(done.locator(".row")).to_have_count(1, timeout=10000)
        expect(done.locator(".row")).to_have_attribute("data-ticket", "20")
        expect(done.locator(".shelf-count")).to_have_text("3")
        expect(page.locator('.sidebar .row[data-ticket="20"]')).to_have_count(1)
        expect(page.locator('.sidebar .row[data-ticket="21"]')).to_have_count(0)

        save_ticket(node, 20, status="pr_open", ci="passed", mergeable=False, conflict=False)
        review = page.locator('.shelf[data-shelf="review"]')
        expect(review.locator(".row")).to_have_count(1, timeout=10000)
        review.locator(".shelf-head").click()
        expect(review.locator(".row")).to_have_attribute("data-ticket", "20")
        save_ticket(node, 20, ci="failed")
        expect(done.locator(".row")).to_have_count(0, timeout=10000)
        expect(page.locator('#side-main .row[data-ticket="20"]')).to_have_count(1, timeout=10000)
        expect(page.locator('.sidebar .row[data-ticket="20"]')).to_have_count(1)
        assert not errors


def test_pinned_current_respects_filter_and_mobile(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 30, "title": "Mine done", "status": "stopped", "started_by": "alex", "updated_at": now + 10},
        {"number": 31, "title": "Other current", "status": "stopped", "started_by": "sam", "updated_at": now + 20},
        {"number": 32, "title": "Mine working", "status": "running", "started_by": "alex", "updated_at": now + 30},
        {"number": 33, "title": "Other working", "status": "running", "started_by": "sam", "updated_at": now + 40},
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/31")
        done = page.locator('.shelf[data-shelf="done"]')
        working = page.locator('.shelf[data-shelf="working"]')
        expect(done.locator(".row")).to_have_count(1)
        expect(done.locator(".row")).to_have_attribute("data-ticket", "31")
        expect(page.locator('.sidebar .row[data-ticket="33"]')).to_have_count(1)
        page.locator('[data-mine="mine"]').click()
        expect(page.locator('[data-mine="mine"]')).to_have_attribute("aria-pressed", "true")
        expect(done.locator(".row")).to_have_count(1)
        expect(done.locator(".row")).to_have_attribute("data-ticket", "31")
        expect(page.locator('.sidebar .row[data-ticket="30"]')).to_have_count(0)
        expect(page.locator('.sidebar .row[data-ticket="32"]')).to_have_count(1)
        expect(page.locator('.sidebar .row[data-ticket="33"]')).to_have_count(0)
        page.locator('[data-mine="all"]').click()
        expect(page.locator('.sidebar .row[data-ticket="33"]')).to_have_count(1)
        expect(page.locator('.sidebar .row[data-ticket="30"]')).to_have_count(0)
        done.locator(".shelf-head").click()
        expect(done.locator(".row")).to_have_count(2)
        expect(page.locator('.sidebar .row[data-ticket="31"]')).to_have_count(1)
        done.locator(".shelf-head").click()
        expect(done.locator(".row")).to_have_count(1)

        phone = login(browser, origin, "alex", 360, errors)
        phone.goto(origin + "/t/31")
        fits(phone)
        p_done = phone.locator('.shelf[data-shelf="done"]')
        expect(p_done.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(p_done.locator(".row")).to_have_count(1)
        expect(p_done.locator(".row")).to_have_attribute("data-ticket", "31")
        expect(phone.locator('.sidebar .row[data-ticket="30"]')).to_have_count(0)
        phone.locator(".back").click()
        expect(phone).to_have_url(origin + "/")
        expect(p_done.locator(".row")).to_have_count(0)
        expect(phone.locator("img.horizon")).to_have_count(1)
        fits(phone)
        assert not errors


def test_sidebar_shelves_fill_and_pin_current_at_960(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        *[{"number": i, "title": f"Review ticket {i}", "status": "pr_open", "updated_at": now + i}
          for i in range(1, 13)],
        {"number": 13, "title": "Working sibling", "status": "running", "updated_at": now + 13},
        {"number": 14, "title": "Working current", "status": "running", "updated_at": now + 14},
        *[{"number": i, "title": f"Needs ticket {i}", "status": "question", "updated_at": now + i}
          for i in range(15, 19)],
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 960, errors)
        page.set_viewport_size({"width": 960, "height": 1115})
        page.goto(origin + "/t/14")
        expect(page.locator("#side-main .row")).to_have_count(4)
        expect(page.locator('.shelf[data-shelf="review"] .row')).to_have_count(12)
        expect(page.locator('.shelf[data-shelf="working"] .row')).to_have_count(2)

        def layout():
            return page.evaluate("""() => {
              const box = (el) => {
                if (!el) return null;
                const r = el.getBoundingClientRect();
                return { top: r.top, bottom: r.bottom, height: r.height, width: r.width };
              };
              const row = (el) => ({ ticket: el.dataset.ticket, ...box(el) });
              const shelf = (key) => {
                const el = document.querySelector('.shelf[data-shelf="' + key + '"]');
                const head = el.querySelector('.shelf-head');
                const list = el.querySelector('.shelf-list');
                return {
                  ...box(el), list: box(list), head: box(head),
                  expanded: head.getAttribute('aria-expanded'),
                  pinned: el.classList.contains('is-pinned'),
                  rows: [...el.querySelectorAll('.row')].map(row),
                };
              };
              return {
                height: innerHeight,
                main: box(document.querySelector('#side-main')),
                shelves: box(document.querySelector('#side-shelves')),
                footer: box(document.querySelector('#side-footer')),
                needs: [...document.querySelectorAll('#side-main .row')].map(row),
                review: shelf('review'),
                working: shelf('working'),
                done: shelf('done'),
              };
            }""")

        def visible(rows, clip, height=1115):
            return [r for r in rows
                    if r["height"] >= 40 and r["top"] >= clip["top"] - 1
                    and r["bottom"] <= clip["bottom"] + 1
                    and r["top"] >= 0 and r["bottom"] <= height]

        def check_rows(state, rows, clip):
            assert len(rows) and all(r["height"] >= 40 for r in rows), state
            assert visible(rows, clip, state["height"]), state

        state = layout()
        assert state["height"] == 1115
        check_rows(state, state["needs"], state["main"])
        assert len(visible(state["needs"], state["main"])) == 4
        check_rows(state, state["review"]["rows"], state["review"]["list"])
        assert len(visible(state["review"]["rows"], state["review"]["list"])) >= 4
        check_rows(state, state["working"]["rows"], state["working"]["list"])
        assert len(visible(state["working"]["rows"], state["working"]["list"])) == 2
        assert [r["ticket"] for r in state["working"]["rows"]] == ["14", "13"]

        review = page.locator('.shelf[data-shelf="review"]')
        review.locator(".shelf-head").click()
        expect(review.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        state = layout()
        assert state["review"]["expanded"] == "false"
        assert not state["review"]["rows"]
        assert 30 <= state["review"]["height"] <= 40
        assert abs(state["done"]["bottom"] - state["footer"]["top"]) <= 2
        assert state["footer"]["bottom"] <= state["height"] + 1
        check_rows(state, state["needs"], state["main"])
        assert len(visible(state["needs"], state["main"])) == 4
        check_rows(state, state["working"]["rows"], state["working"]["list"])
        assert len(visible(state["working"]["rows"], state["working"]["list"])) == 2

        review.locator(".shelf-head").click()
        expect(review.locator(".shelf-head")).to_have_attribute("aria-expanded", "true")
        expect(review.locator(".row")).to_have_count(12)
        state = layout()
        assert state["review"]["expanded"] == "true"
        assert state["review"]["top"] <= state["shelves"]["top"] + 2
        assert state["review"]["height"] >= state["shelves"]["height"] * 0.55
        check_rows(state, state["review"]["rows"], state["review"]["list"])
        assert len(visible(state["review"]["rows"], state["review"]["list"])) >= 4
        assert state["working"]["expanded"] == "true"
        check_rows(state, state["working"]["rows"], state["working"]["list"])
        assert len(visible(state["working"]["rows"], state["working"]["list"])) == 2
        assert abs(state["done"]["bottom"] - state["footer"]["top"]) <= 2

        working = page.locator('.shelf[data-shelf="working"]')
        working.locator(".shelf-head").click()
        expect(working.locator(".shelf-head")).to_have_attribute("aria-expanded", "false")
        expect(working.locator(".row")).to_have_count(1)
        expect(working.locator(".row")).to_have_attribute("data-ticket", "14")
        expect(working.locator(".row-link")).to_have_attribute("aria-current", "true")
        state = layout()
        assert state["working"]["expanded"] == "false"
        assert state["working"]["pinned"]
        assert [r["ticket"] for r in state["working"]["rows"]] == ["14"]
        assert visible(state["working"]["rows"], state["working"]["list"], state["height"])
        assert abs(state["done"]["bottom"] - state["footer"]["top"]) <= 2
        assert state["footer"]["bottom"] <= state["height"] + 1
        assert not errors


def test_waiting_for_contact_shows_queued_shelf_detail_and_stop(system, tmp_path, browser):
    from factory.gate import create_gate

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 7, "title": "Waiting worker", "status": "running", "updated_at": now},
    ])
    save_ticket(node, 7, status="running", run=1, started_at=now, steps=[
        dict(key="s0", name="Plan", state="live"),
        dict(key="s1", name="Implement", state="pending"),
    ])
    grant = "browser-worker-grant"
    with pool.connection() as c:
        c.execute("INSERT INTO jobs(ticket,grant_hash,deadline,attempt,touched,task) "
                  "VALUES(7,%s,%s,1,%s,%s::jsonb)",
                  (hashlib.sha256(grant.encode()).hexdigest(), now + 300, now,
                   json.dumps({"default_model": "x", "steps": [], "spend_limit_usd": 1, "timeout": 1800})))
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        queued = page.locator('.shelf[data-shelf="queued"]')
        expect(queued.locator(".row")).to_have_count(1)
        expect(queued.locator(".row")).to_have_attribute("data-ticket", "7")
        expect(queued.locator(".shelf-count")).to_have_text("1")
        expect(page.locator('.shelf[data-shelf="working"] .row')).to_have_count(0)
        with page.expect_response(lambda response: "/api/output?ticket=7" in response.url) as out:
            page.goto(origin + "/t/7")
        assert out.value.ok
        expect(page.locator(".composer-status-text")).to_have_text("Queued")
        tracker = page.locator("[data-tracker]")
        expect(tracker.locator('.tracker-step[data-step="wf_s0"]')).to_have_attribute("data-state", "pending")
        expect(page.locator(".work-line.is-running")).to_have_count(0)
        expect(page.locator('.composer-send[aria-label="Stop"]')).to_be_visible()
        gate = create_gate(pool, {}).test_client()
        assert gate.get("/task", headers={"Authorization": "Bearer " + grant}).status_code == 200
        save_ticket(node, 7, summary="Worker connected.")
        expect(page.locator('.shelf[data-shelf="queued"] .row')).to_have_count(0, timeout=10000)
        expect(page.locator('.shelf[data-shelf="working"] .row')).to_have_count(1, timeout=10000)
        expect(page.locator('.shelf[data-shelf="working"] .row')).to_have_attribute("data-ticket", "7")
        expect(page.locator(".composer-status-text")).to_have_text("Working", timeout=10000)
        expect(tracker.locator('.tracker-step[data-step="wf_s0"]')).to_have_attribute("data-state", "live", timeout=10000)
        assert not errors


def test_mobile_provider_setup(system, tmp_path, monkeypatch, browser):
    from factory.main import provider_store
    from factory.linear import Linear

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s"*32), lambda _: "")
    monkeypatch.setattr(Linear, "query", lambda *a, **k: dict(viewer=dict(id="one"),
        teams=dict(nodes=[dict(key="ENG", members=dict(nodes=[dict(id="one")]))])))
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 360, errors)
        page.goto(origin + "/admin")
        page.get_by_label("Ticket source").select_option("linear")
        card = page.locator("[data-provider-row=tickets]")
        card.get_by_text("Set up", exact=True).click()
        fits(page)
        card.get_by_label("Team key").fill("ENG")
        members = card.locator(".provider-form:visible").get_by_label("Team members")
        members.fill("one=")
        card.get_by_role("button", name="Test connection", exact=True).click()
        expect(card).to_contain_text("Pair each unique member ID with a GitHub login")
        members.fill("one=alex\none=alex")
        card.get_by_role("button", name="Test connection", exact=True).click()
        expect(card).to_contain_text("Pair each unique member ID with a GitHub login")
        members.fill("one=alex")
        card.get_by_label("API key", exact=True).fill("synthetic-key")
        card.get_by_role("button", name="Test connection", exact=True).click()
        expect(card).to_contain_text("Nothing saved")
        assert not providers.status()["linear"]["configured"]
        card.get_by_role("button", name="Connect", exact=True).click()
        expect(card).to_contain_text("Configured")
        assert json.loads(providers.status()["linear"]["fields"]["users"]) == {"one": "alex"}
        page.get_by_label("Ticket source").select_option("linear")
        page.locator(".providers").get_by_text("Use Linear for tickets", exact=True).click()
        expect(page.locator(".providers > .hint")).to_contain_text("settings saved")
        page.reload()
        expect(page.get_by_label("Ticket source")).to_have_value("linear")
        card.get_by_text("Configure", exact=True).click()
        expect(card.get_by_label("API key", exact=True)).to_have_value("")
        expect(card.locator(".provider-form:visible").get_by_label("Team members")).to_have_value("one=alex")
        page.on("dialog", lambda dialog: dialog.accept())
        card.get_by_role("button", name="Disconnect", exact=True).click()
        expect(card).to_contain_text("Not set up")
        assert not errors


def test_admin_analytics_readout(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 40, "title": "Merged run", "status": "merged", "run": 2, "updated_at": now + 1},
        {"number": 41, "title": "Failed run", "status": "failed", "run": 1, "updated_at": now + 2},
        {"number": 42, "title": "Imported", "status": "stopped", "run": 0, "updated_at": now + 3},
        {"number": 43, "title": "Open PR", "status": "pr_open", "run": 1, "updated_at": now + 4},
    ])
    save_ticket(node, 40, run=2, pr_number=90, pr_url="https://example.test/pr/90", cost_usd=1.25, impact="low")
    save_ticket(node, 41, run=1, cost_usd=0.5, steps=[dict(name="Plan", state="done", cost_usd=0.005)])
    save_ticket(node, 43, run=1, pr_number=91, pr_url="https://example.test/pr/91", cost_usd=2, impact="medium")
    with node.store.lock(0) as conn:
        node.store.record_decision(conn, "shadow", "shadow:90:abc", 40, "engine", "factory",
                                   {"would_auto_merge": True, "pr_number": 90}, at=now)
        node.store.record_decision(conn, "merge", "decision:merge:web:40:90:abc", 40, "web", "alex",
                                   {"pr_number": 90}, at=now)
        node.store.record_decision(conn, "answer", "decision:answer:web:40:x", 40, "web", "alex", {}, at=now)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        expect(page.get_by_role("tab", name="Settings")).to_have_attribute("aria-selected", "true")
        panel = page.locator("[data-analytics-panel]")
        expect(panel).to_be_hidden()
        page.get_by_role("tab", name="Analytics").click()
        expect(page.get_by_role("tab", name="Analytics")).to_have_attribute("aria-selected", "true")
        expect(panel).to_be_visible()
        expect(panel.locator(".analytics-grid")).to_be_visible()
        expect(panel.locator("details")).to_have_count(0)
        expect(panel.locator(".chart")).to_have_count(0)
        expect(panel.locator('[data-north-star]')).to_be_visible()
        expect(panel.locator('[data-metric="decisions_per_merged_pr"]')).to_have_text("2.0")
        expect(panel.locator('[data-metric="stopped_declined"]')).to_have_text("1")
        expect(panel.locator('[data-metric="shadow_agreement_streak"]')).to_have_text("1")
        expect(panel.locator('[data-metric="circuit_breaker"]')).to_have_text("clear")
        expect(panel).to_contain_text("North-star")
        page.set_viewport_size({"width": 360, "height": 700})
        fits(page)
        page.goto(origin + "/t/40")
        badge = page.locator(".det-meta .impact-badge")
        expect(badge).to_have_attribute("data-impact", "low")
        expect(badge).to_have_attribute("title", "Impact: low")
        expect(badge).to_have_attribute("aria-label", "Impact: low")
        expect(badge).to_have_text("")
        expect(badge.locator(".impact-bar.is-on")).to_have_count(1)
        fits(page)
        page.goto(origin + "/admin")
        page.locator("#f-auto_merge_level").select_option("low")
        page.locator(".admin-save").click()
        expect(page.locator(".toast")).to_contain_text("Settings saved")
        assert node.settings()["auto_merge_level"] == "low"
        assert not errors


def test_impact_badges_render_accessible_three_bar_svg(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    cases = [("low", 1, "--ok"), ("medium", 2, "--warn"), ("high", 3, "--bad")]
    seed_tickets(node, [
        {"number": 61 + i, "title": f"{level.title()} impact", "status": "pr_open", "updated_at": now + i}
        for i, (level, _, _) in enumerate(cases)
    ])
    for i, (level, _, _) in enumerate(cases):
        save_ticket(node, 61 + i, impact=level)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)

        def css_color(name):
            return page.evaluate(
                "(name) => { const el = document.createElement('span'); el.style.color = `var(${name})`;"
                " document.body.append(el); const color = getComputedStyle(el).color; el.remove(); return color; }",
                name)

        def check_badge(badge, level, active, color_var):
            expect(badge).to_be_visible()
            expect(badge).to_have_attribute("data-impact", level)
            expect(badge).to_have_attribute("role", "img")
            expect(badge).to_have_attribute("title", f"Impact: {level}")
            expect(badge).to_have_attribute("aria-label", f"Impact: {level}")
            expect(badge).to_have_text("")
            expect(badge.locator("svg")).to_have_count(1)
            bars = badge.locator(".impact-bar")
            expect(bars).to_have_count(3)
            heights = bars.evaluate_all("els => els.map(el => Number(el.getAttribute('height')))")
            assert heights == sorted(heights) and len(set(heights)) == 3
            on = badge.locator(".impact-bar.is-on")
            expect(on).to_have_count(active)
            active_color = css_color(color_var)
            for i in range(active):
                expect(on.nth(i)).to_have_css("fill", active_color)
                expect(on.nth(i)).to_have_css("opacity", "1")
            off = badge.locator(".impact-bar:not(.is-on)")
            expect(off).to_have_count(3 - active)
            if active < 3:
                muted = css_color("--muted")
                expect(off.first).to_have_css("fill", muted)
                expect(off.first).to_have_css("opacity", "0.25")

        for i, (level, active, color_var) in enumerate(cases):
            number = 61 + i
            check_badge(page.locator(f'.sidebar .row[data-ticket="{number}"] .impact-badge'),
                        level, active, color_var)
        for i, (level, active, color_var) in enumerate(cases):
            page.goto(origin + f"/t/{61 + i}")
            check_badge(page.locator(".det-meta .impact-badge"), level, active, color_var)
        assert not errors


def test_admin_tabs_keyboard_and_draft_across_tabs(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    node.sync()
    node.create_lesson({"text": "Keep tests focused"}, "alex")
    node.create_lesson({"text": "Dismiss this rule"}, "alex")
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        wait_admin_loaded(page)
        settings = page.get_by_role("tab", name="Settings")
        lessons_tab = page.get_by_role("tab", name="Lessons")
        analytics = page.get_by_role("tab", name="Analytics")
        badge = page.locator("[data-lessons-badge]")
        expect(settings).to_have_attribute("aria-selected", "true")
        expect(page.locator("#admin-panel-settings")).to_be_visible()
        expect(page.locator("#admin-panel-lessons")).to_be_hidden()
        expect(page.locator("#admin-panel-analytics")).to_be_hidden()
        expect(page.locator("#admin-panel-settings [data-lessons]")).to_have_count(0)
        expect(page.locator("#admin-panel-lessons [data-lessons]")).to_have_count(1)
        expect(badge).to_be_visible()
        expect(badge).to_have_text("2")
        expect(page.get_by_role("tab", name="Evals")).to_have_count(0)
        expect(page.locator("[data-evals-panel]")).to_have_count(0)
        assert page.request.get(origin + "/static/evals.json").status == 404

        page.locator("#f-spend_limit_usd").fill("7.5")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        expect(page.locator(".admin-save")).to_be_visible()
        settings.focus()
        page.keyboard.press("ArrowLeft")
        expect(analytics).to_be_focused()
        expect(analytics).to_have_attribute("aria-selected", "true")
        expect(page.locator("#admin-panel-analytics")).to_be_visible()
        expect(page.locator("#admin-panel-settings")).to_be_hidden()
        expect(page.locator("#settings-form")).to_be_hidden()

        page.keyboard.press("Home")
        expect(settings).to_be_focused()
        expect(page.locator("#admin-panel-settings")).to_be_visible()
        expect(page.locator("#f-spend_limit_usd")).to_have_value("7.5")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        expect(page.locator(".admin-save")).to_be_visible()

        page.keyboard.press("End")
        expect(analytics).to_be_focused()
        expect(page.locator("#admin-panel-analytics")).to_be_visible()
        page.keyboard.press("ArrowRight")
        expect(settings).to_be_focused()
        expect(page.locator("#admin-panel-settings")).to_be_visible()
        page.keyboard.press("ArrowDown")
        expect(lessons_tab).to_be_focused()
        expect(lessons_tab).to_have_attribute("aria-selected", "true")
        expect(page.locator("#admin-panel-lessons")).to_be_visible()
        expect(page.locator("[data-lessons]")).to_be_visible()
        page.keyboard.press("ArrowUp")
        expect(settings).to_be_focused()
        expect(page.locator("#f-spend_limit_usd")).to_have_value("7.5")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")

        page.set_viewport_size({"width": 360, "height": 700})
        fits(page)
        page.get_by_role("tab", name="Lessons").click()
        fits(page)
        expect(page.locator("[data-lessons]")).to_be_visible()
        page.get_by_role("tab", name="Analytics").click()
        fits(page)
        expect(page.locator("[data-analytics-panel]")).to_be_visible()
        page.get_by_role("tab", name="Settings").click()
        expect(page.locator("#f-spend_limit_usd")).to_have_value("7.5")
        fits(page)
        assert not errors


def test_admin_scroll_and_workflow_controls(system, tmp_path, browser):
    from factory.main import provider_store

    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    repo.workflow = lambda: """check: true-command
workflow:
  - name: Plan
    do: Read the ticket.
    read_only: true
  - name: Implement
    do: Make the change.
    labels: [bug, "ci-failure"]
"""
    with node.store.lock(0) as c:
        node.store.put(c, "base", "feature/a#b")
    node.sync()
    save_ticket(node, 7, status="stopped")
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32), lambda _: "")
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 960, errors)
        page.goto(origin + "/admin")
        pane = page.locator(".admin-wrap")
        expect(pane).not_to_contain_text("Dependabot alerts")
        pane.hover()
        page.mouse.wheel(0, 3000)
        expect(page.locator(".form-foot")).to_be_in_viewport(timeout=2000)
        workflow = pane.locator("section").filter(has=page.get_by_role("heading", name="Workflow"))
        expect(workflow.locator("#f-default_model")).to_have_count(0)
        expect(workflow.locator(".wf-steps .wf-step")).to_have_count(2)
        expect(workflow.locator(".wf-steps .wf-step-name")).to_have_text(["Plan", "Implement"])
        expect(workflow.locator(".wf-steps .wf-step").nth(1).locator(".wf-tag")).to_have_text(["bug", "ci-failure"])
        expect(workflow.locator(".wf-check-row")).to_contain_text("Check")
        expect(workflow.locator("[data-wf-editor], [data-wf-add], [data-wf-row]")).to_have_count(0)
        edit = workflow.locator(".wf-edit-btn")
        expect(edit).to_contain_text("Edit on GitHub")
        expect(edit).to_have_attribute(
            "href", "https://github.com/org/project/edit/feature%2Fa%23b/tiny-factory.yaml")
        raw = workflow.locator("details.wf-raw")
        expect(raw.locator("summary")).to_have_text("tiny-factory.yaml")
        raw.locator("summary").click()
        expect(raw.locator("pre")).to_contain_text("check: true-command")
        expect(raw.locator("pre")).to_contain_text("name: Plan")
        page.locator(".label-picker-toggle").click()
        page.get_by_label("bug", exact=True).check()
        model = page.locator("[data-provider-row=model]")
        expect(model.locator(".provider-form").get_by_label("Default model", exact=True)).to_have_count(1)
        expect(model.get_by_label("Default model", exact=True)).to_be_hidden()
        model.get_by_text("Set up", exact=True).click()
        expect(model.get_by_label("Default model", exact=True)).to_be_visible()
        expect(model.locator("#f-default_model")).to_have_attribute("form", "settings-form")
        model.locator("#f-default_model").fill("cpa/base")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        page.locator(".admin-save").click()
        expect(page.locator(".save-state")).to_contain_text("Saved")
        assert node.settings()["labels"] == ["teeny-tiny", "bug"]
        assert node.settings()["default_model"] == "cpa/base"
        assert "workflow_custom" not in node.settings()
        assert [s["name"] for s in node.settings()["workflow_steps"]] == ["Plan", "Implement"]
        page.reload()
        model = page.locator("[data-provider-row=model]")
        expect(model.get_by_label("Default model", exact=True)).to_be_hidden()
        model.get_by_text("Set up", exact=True).click()
        expect(model.get_by_label("Default model", exact=True)).to_have_value("cpa/base")
        expect(workflow.locator(".wf-steps .wf-step")).to_have_count(2)
        expect(workflow.locator(".wf-edit-btn")).to_have_attribute(
            "href", "https://github.com/org/project/edit/feature%2Fa%23b/tiny-factory.yaml")
        expect(workflow.locator("details.wf-raw pre")).to_contain_text("check: true-command")
        assert pane.locator(".choice-radio").count() == 0
        assert pane.locator(".switch-row").first.evaluate("el => getComputedStyle(el).display") == "flex"
        for width in [960, 360]:
            page.set_viewport_size(dict(width=width, height=620))
            pane.hover()
            page.mouse.wheel(0, -3000)
            expect(page.locator(".providers")).to_be_in_viewport()
            page.mouse.wheel(0, 5000)
            expect(page.locator(".form-foot")).to_be_in_viewport()
            fits(page)
        assert not errors


def test_admin_label_multiselect_and_drafts(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    labels = [f"label-{i:03d}" for i in range(98)] + [
        "long-label-that-must-truncate-on-a-phone-width-0123456789",
        "another-long-label-that-must-truncate-on-a-phone-width-9876543210",
    ]
    repo.labels = lambda: labels
    first, second = labels[-2], labels[-1]
    node.action("settings", None, dict(label_source="github", labels=[first, second]), "alex")
    warning = "Any selected label can start work, including on existing tickets."
    errors = []
    with serve(node, pool, tmp_path) as origin:
        phone = login(browser, origin, "alex", 360, errors)
        phone.goto(origin + "/admin")
        ppicker = phone.locator(".label-picker")
        ptoggle = ppicker.locator(".label-picker-toggle")
        ppanel = ppicker.locator(".label-picker-panel")
        expect(phone.get_by_text(warning)).to_be_visible()
        expect(ptoggle).to_be_visible()
        expect(ppanel).to_be_hidden()
        expect(ppicker.locator(".label-picker-value")).to_contain_text(first)
        expect(ppicker.locator(".label-picker-more")).to_be_hidden()
        assert ptoggle.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        fits(phone)
        ptoggle.click()
        expect(ppicker.locator(".label-option:visible")).to_have_count(100)
        assert ppicker.locator(".label-options").evaluate(
            "el => el.scrollHeight > el.clientHeight && getComputedStyle(el).overflowY === 'auto'")
        expect(phone.locator(".save-state")).to_have_text("No unsaved changes")
        fits(phone)
        ptoggle.click()
        expect(ppanel).to_be_hidden()

        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        expect(page.get_by_text(warning)).to_be_visible()
        picker = page.locator(".label-picker")
        toggle = picker.locator(".label-picker-toggle")
        panel = picker.locator(".label-picker-panel")
        expect(toggle).to_be_visible()
        expect(panel).to_be_hidden()
        expect(picker.locator(".label-picker-value")).to_contain_text(first)
        expect(picker.locator(".label-picker-value")).to_contain_text(second)
        expect(picker.locator(".label-picker-more")).to_be_hidden()
        assert toggle.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        fits(page)

        posts = []
        page.on("request", lambda req: posts.append((req.url, req.post_data)) if req.method == "POST" else None)
        reject_once = {"fail": True}

        def settings_route(route):
            if route.request.method == "POST" and reject_once["fail"]:
                reject_once["fail"] = False
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({"ok": False, "error": "Choose labels from the current ticket source."}))
            else:
                route.continue_()

        page.route("**/api/settings", settings_route)
        draft = page.locator("#f-max_concurrent")
        draft.fill("2")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        toggle.click()
        expect(panel).to_be_visible()
        expect(picker.locator(".label-option:visible")).to_have_count(100)
        fits(page)
        option = picker.locator('input[name="labels"][value="label-002"]')
        option.check()
        expect(option).to_be_checked()
        expect(picker.locator(".label-picker-more")).to_be_visible()
        expect(picker.locator(".label-picker-more")).to_have_text("+1")
        assert posts == []
        assert node.settings()["labels"] == [first, second]
        assert node.state()["tickets"] == []

        page.locator(".admin-save").click()
        expect(page.locator("#form-summary")).to_be_visible()
        expect(page.locator("#form-summary")).to_contain_text("Choose labels from the current ticket source.")
        expect(draft).to_have_value("2")
        expect(option).to_be_checked()
        expect(picker.locator('input[name="labels"][value="' + first + '"]')).to_be_checked()
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        expect(page.locator(".admin-save")).to_be_enabled()
        page.locator(".admin-save").click()
        expect(page.locator(".save-state")).to_contain_text("Saved")
        expect(page.locator("#form-summary")).to_be_hidden()
        assert set(node.settings()["labels"]) == {first, second, "label-002"}
        settings_posts = [body for url, body in posts if url.endswith("/api/settings")]
        assert len(settings_posts) == 2
        assert "label_source=github" in settings_posts[-1]
        assert "label-002" in settings_posts[-1]
        assert node.state()["tickets"] == []
        assert not errors


def test_admin_label_source_refresh_and_messages(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    state = {"tickets": "github"}
    payload = {
        "version": 0, "tickets": "github", "writable": True,
        "github": {"configured": True, "mounted": False, "fields": {"app_id": "", "pem": ""}},
        "linear": {"configured": True, "mounted": False, "fields": {"team": "", "users": "", "key": ""}},
        "slack": {"configured": False, "mounted": False,
                  "fields": {"channel": "", "users": "", "bot_token": "", "app_token": ""}},
        "model": {"configured": False, "mounted": False, "key_present": False,
                  "fields": {"base_url": "", "model": ""}},
    }

    def providers_route(route):
        if route.request.method == "POST":
            state["tickets"] = "linear"
            payload["tickets"] = "linear"
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    def labels_route(route):
        data = ({"source": "linear", "labels": ["linear-bug", "linear-ship"], "selected": ["linear-bug"]}
                if state["tickets"] == "linear"
                else {"source": "github", "labels": ["gh-bug", "gh-feature"], "selected": ["gh-bug"]})
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        posts = []
        page.on("request", lambda req: posts.append((req.url, req.post_data)) if req.method == "POST" else None)
        page.route("**/api/providers", providers_route)
        page.route("**/api/labels", labels_route)
        page.goto(origin + "/admin")
        picker = page.locator(".label-picker")
        expect(picker.locator(".label-picker-value")).to_have_text("gh-bug")
        draft = page.locator("#f-max_concurrent")
        draft.fill("2")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        card = page.locator("[data-provider-row=tickets]")
        card.get_by_label("Ticket source").select_option("linear")
        card.get_by_role("button", name="Use Linear for tickets").click()
        expect(picker.locator(".label-picker-value")).to_have_text("linear-bug")
        expect(draft).to_have_value("2")
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        picker.locator(".label-picker-toggle").click()
        expect(picker.locator(".label-option")).to_have_count(2)
        expect(picker.locator('input[value="linear-bug"]')).to_be_checked()
        expect(picker.locator('input[value="gh-bug"]')).to_have_count(0)
        assert not [body for url, body in posts if url.endswith("/api/settings")]
        assert node.state()["tickets"] == []
        fits(page)

        failed = login(browser, origin, "alex", 1280, errors)
        failed.route("**/api/labels", lambda route: route.fulfill(
            status=503, content_type="application/json", body=json.dumps({"error": "down"})))
        failed.goto(origin + "/admin")
        fpick = failed.locator(".label-picker")
        expect(fpick.locator(".label-picker-value")).to_have_text("Labels unavailable")
        fpick.locator(".label-picker-toggle").click()
        expect(fpick.locator(".label-picker-empty")).to_be_visible()
        expect(fpick.locator(".label-picker-empty")).to_have_text("Labels unavailable. Reload to retry.")

        empty = login(browser, origin, "alex", 1280, errors)
        empty.route("**/api/labels", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"source": "github", "labels": [], "selected": []})))
        empty.goto(origin + "/admin")
        epick = empty.locator(".label-picker")
        expect(epick.locator(".label-picker-value")).to_have_text("No labels available")
        epick.locator(".label-picker-toggle").click()
        expect(epick.locator(".label-picker-empty")).to_be_visible()
        expect(epick.locator(".label-picker-empty")).to_have_text("No labels available.")
        assert not errors


def test_admin_connections_order_required_layout_and_github_label_refresh(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    state = {"github": False}
    payload = {
        "version": 0, "tickets": "github", "writable": True,
        "github": {"configured": False, "mounted": False, "fields": {"app_id": "", "pem": ""}},
        "bitbucket": {"configured": False, "mounted": False, "fields": {"username": "", "token": ""}},
        "linear": {"configured": False, "mounted": False, "fields": {"team": "", "users": "", "key": ""}},
        "jira": {"configured": False, "mounted": False,
                 "fields": {"base_url": "", "project": "", "email": "", "users": "", "token": ""}},
        "slack": {"configured": False, "mounted": False,
                  "fields": {"channel": "", "users": "", "bot_token": "", "app_token": ""}},
        "model": {"configured": False, "mounted": False, "key_present": False,
                  "fields": {"base_url": "", "model": ""}},
        "signin": {"version": 0, "configured": False, "mounted": False, "disabled": False,
                   "state": "Not set up", "callback": "", "fields": {"client_id": ""}},
    }

    def providers_route(route):
        if route.request.method == "POST":
            form = parse_qs(route.request.post_data or "")
            if form.get("provider") == ["github"] and form.get("action") == ["connect"]:
                state["github"] = True
                payload["github"]["configured"] = True
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    def labels_route(route):
        data = ({"source": "github", "labels": ["fresh-label"], "selected": ["fresh-label"]}
                if state["github"] else {"source": "github", "labels": ["old-label"], "selected": ["old-label"]})
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.route("**/api/providers", providers_route)
        page.route("**/api/labels", labels_route)
        page.goto(origin + "/admin")
        wait_admin_loaded(page)
        expect(page.locator(".providers [data-provider-row]")).to_have_count(5)
        order = page.locator(".providers [data-provider-row]").evaluate_all(
            "els => els.map(el => el.dataset.providerRow)")
        assert order == ["tickets", "code", "model", "chat", "signin"]
        for kind in ("tickets", "code", "model"):
            expect(page.locator(f"[data-provider-row={kind}]")).to_contain_text("Required")
        for kind in ("chat", "signin"):
            expect(page.locator(f"[data-provider-row={kind}]")).to_contain_text("Optional")
        model = page.locator("[data-provider-row=model]")
        expect(model.locator(".provider-form").get_by_label("Default model", exact=True)).to_have_count(1)
        expect(model.get_by_label("Default model", exact=True)).to_be_hidden()
        workflow = page.locator("section").filter(has=page.get_by_role("heading", name="Workflow"))
        expect(workflow.get_by_label("Default model", exact=True)).to_have_count(0)
        code = page.locator("[data-provider-row=code]")
        expect(code.locator("[data-repo-list] [data-repo-row]").first).to_contain_text("Primary")
        expect(code.locator(".label-picker")).to_be_visible()
        hint_box = code.locator("[data-repo-secondary] p.hint").bounding_box()
        add_box = code.get_by_role("button", name="+ Add repository", exact=True).bounding_box()
        model_box = page.locator("[data-provider-row=model]").bounding_box()
        assert hint_box and add_box and model_box
        assert hint_box["y"] + hint_box["height"] < add_box["y"]
        assert add_box["y"] + add_box["height"] < model_box["y"]
        admin = page.locator(".admin-wrap").bounding_box()
        assert 900 < admin["width"] <= 920
        expect(page.locator(".label-picker-value")).to_have_text("old-label")
        code.get_by_text("Set up", exact=True).click()
        code.get_by_role("button", name="Connect", exact=True).click()
        expect(page.locator(".providers > .hint")).to_contain_text("settings saved")
        expect(page.locator(".label-picker-value")).to_have_text("fresh-label")
        fits(page)

        phone = login(browser, origin, "alex", 360, errors)
        phone.route("**/api/providers", providers_route)
        phone.route("**/api/labels", labels_route)
        phone.goto(origin + "/admin")
        wait_admin_loaded(phone)
        fits(phone)
        phone_code = phone.locator("[data-provider-row=code]")
        expect(phone_code.locator(".label-picker")).to_be_visible()
        phone_add = phone_code.get_by_role("button", name="+ Add repository", exact=True).bounding_box()
        phone_model = phone.locator("[data-provider-row=model]").bounding_box()
        assert phone_add and phone_model and phone_add["y"] + phone_add["height"] < phone_model["y"]
        assert phone.locator(".label-picker-toggle").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert not errors

def test_admin_model_provider_desktop_and_phone(system, tmp_path, monkeypatch, browser):
    import socket

    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 7, "title": "Queued", "status": "queued", "updated_at": now},
        {"number": 8, "title": "Running", "status": "running", "updated_at": now},
    ])
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32), lambda _: "")
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        workflow = page.locator("section").filter(has=page.get_by_role("heading", name="Workflow"))
        expect(workflow.locator("#f-default_model")).to_have_count(0)
        card = page.locator("[data-provider-row=model]")
        expect(card.locator(".provider-form").get_by_label("Default model", exact=True)).to_have_count(1)
        expect(card.get_by_label("Default model", exact=True)).to_be_hidden()
        expect(card.locator("[data-provider-status]")).to_have_text("Not set up")
        card.get_by_text("Set up", exact=True).click()
        expect(card.get_by_label("Default model", exact=True)).to_be_visible()
        expect(card.locator("#f-default_model")).to_have_attribute("form", "settings-form")
        card.get_by_label("Base URL", exact=True).fill("https://provider.test/v1")
        card.get_by_label("API key", exact=True).fill("browser-model-key")
        fireworks = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"
        card.get_by_label("Default model", exact=True).fill(fireworks)
        fits(page)
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.locator("[data-provider-status]")).to_have_text("Saved")
        expect(card.get_by_label("Default model", exact=True)).to_have_value(fireworks)
        status = providers.status()["model"]
        assert status["configured"] and status["key_present"]
        assert status["fields"]["base_url"] == "https://provider.test/v1"
        assert "browser-model-key" not in page.content()
        assert providers.model()["key"] == "browser-model-key"
        assert node.settings()["default_model"] == fireworks
        assert providers.model()["model"] == fireworks
        expect(page.locator(".save-state")).to_contain_text("Saved")
        assert {t["number"]: t["status"] for t in node.state()["tickets"]} == {7: "queued", 8: "running"}
        page.reload()
        workflow = page.locator("section").filter(has=page.get_by_role("heading", name="Workflow"))
        expect(workflow.locator("#f-default_model")).to_have_count(0)
        card = page.locator("[data-provider-row=model]")
        expect(card.locator(".provider-form").get_by_label("Default model", exact=True)).to_have_count(1)
        expect(card.get_by_label("Default model", exact=True)).to_be_hidden()
        expect(card).to_contain_text("Configured")
        card.get_by_text("Configure", exact=True).click()
        expect(card.get_by_label("Default model", exact=True)).to_be_visible()
        expect(card.get_by_label("Default model", exact=True)).to_have_value(fireworks)
        assert not card.get_by_label("Default model", exact=True).evaluate("el => el.readOnly || el.disabled")
        expect(card.get_by_label("API key", exact=True)).to_have_value("")

        phone = login(browser, origin, "alex", 360, errors)
        phone.goto(origin + "/admin")
        model = phone.locator("[data-provider-row=model]")
        expect(model.locator(".provider-form").get_by_label("Default model", exact=True)).to_have_count(1)
        expect(model.get_by_label("Default model", exact=True)).to_be_hidden()
        fits(phone)
        model.get_by_text("Configure", exact=True).click()
        expect(model.get_by_label("Default model", exact=True)).to_be_visible()
        fits(phone)
        model.get_by_label("Base URL", exact=True).fill("https://provider.test/v1")
        model.get_by_label("API key", exact=True).fill("browser-model-key-2")
        model.get_by_label("Default model", exact=True).fill("anthropic/claude-3.5-sonnet")
        model.get_by_role("button", name="Save", exact=True).click()
        expect(model.locator("[data-provider-status]")).to_have_text("Saved")
        expect(model.get_by_label("Default model", exact=True)).to_have_value("anthropic/claude-3.5-sonnet")
        assert providers.model()["key"] == "browser-model-key-2"
        assert providers.model()["model"] == "anthropic/claude-3.5-sonnet"
        assert node.settings()["default_model"] == "anthropic/claude-3.5-sonnet"
        expect(phone.locator(".save-state")).to_contain_text("Saved")
        assert {t["number"]: t["status"] for t in node.state()["tickets"]} == {7: "queued", 8: "running"}
        fits(phone)
        assert not errors

def test_admin_model_env_provider_status_and_override(system, tmp_path, monkeypatch, browser):
    import socket

    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    secret = "mounted-browser-model-secret"
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32,
                                          TF_MODEL_UPSTREAM="https://openrouter.ai/api/v1"),
                               lambda name: secret if name == "model-key" else "")
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        card = page.locator("[data-provider-row=model]")
        expect(card.locator("[data-provider-status]")).to_have_text(
            "Configured (env · OpenRouter/openrouter.ai)")
        card.get_by_text("Configure", exact=True).click()
        assert secret not in page.content()
        card.get_by_label("Base URL", exact=True).fill("https://provider.test/v1")
        card.get_by_label("API key", exact=True).fill("browser-override-key")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.locator("[data-provider-status]")).to_have_text("Saved")
        assert secret not in page.content() and "browser-override-key" not in page.content()
        page.reload()
        card = page.locator("[data-provider-row=model]")
        expect(card.locator("[data-provider-status]")).to_have_text("Configured")
        assert "env" not in providers.status()["model"]
        assert providers.model()["key"] == "browser-override-key"
        assert secret not in page.content()
        assert not errors

def test_provider_form_switch_preserves_draft(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    payload = {
        "version": 0, "tickets": "github", "writable": True,
        "github": {"configured": False, "mounted": False, "fields": {"app_id": "", "pem": ""}},
        "linear": {"configured": False, "mounted": False, "fields": {"team": "", "users": "", "key": ""}},
        "slack": {"configured": False, "mounted": False,
                  "fields": {"channel": "", "users": "", "bot_token": "", "app_token": ""}},
        "model": {"configured": False, "mounted": False, "key_present": False,
                  "fields": {"base_url": "", "model": ""}},
    }
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.route("**/api/providers", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(payload)))
        page.goto(origin + "/admin")
        card = page.locator("[data-provider-row=tickets]")
        picker = card.get_by_label("Ticket source")
        card.get_by_text("Set up", exact=True).click()
        card.get_by_label("App ID", exact=True).fill("12345")
        picker.select_option("linear")
        card.get_by_text("Set up", exact=True).click()
        card.get_by_label("Team key", exact=True).fill("ENG")
        card.locator(".provider-form:visible").get_by_label("Team members").fill("one=alex")
        picker.select_option("github")
        card.get_by_text("Set up", exact=True).click()
        expect(card.get_by_label("App ID", exact=True)).to_have_value("12345")
        expect(card.locator(".provider-form:visible")).to_have_count(1)
        picker.select_option("linear")
        card.get_by_text("Set up", exact=True).click()
        expect(card.get_by_label("Team key", exact=True)).to_have_value("ENG")
        expect(card.locator(".provider-form:visible").get_by_label("Team members")).to_have_value("one=alex")
        expect(card.get_by_label("App ID", exact=True)).to_be_hidden()
        fits(page)
        assert not errors


def test_settings_error_correction_by_keyboard(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        field = page.locator("#f-max_concurrent")
        field.fill("0")
        page.locator(".admin-save").click()
        expect(page.locator('[data-err="max_concurrent"]')).to_be_visible()
        expect(page.locator('[data-err="max_concurrent"]')).to_contain_text("at least one")
        expect(field).to_have_attribute("aria-invalid", "true")
        expect(field).to_be_focused()
        expect(page.locator("#form-summary")).to_be_visible()
        page.keyboard.press("Control+A")
        page.keyboard.type("2")
        expect(page.locator('[data-err="max_concurrent"]')).to_be_hidden()
        expect(field).not_to_have_attribute("aria-invalid", "true")
        expect(page.locator("#form-summary")).to_be_hidden()
        expect(page.locator(".save-state")).to_have_text("Unsaved changes")
        page.locator(".admin-save").press("Enter")
        expect(page.locator(".save-state")).to_contain_text("Saved")
        assert node.settings()["max_concurrent"] == 2
        assert not errors


def test_composer_live_refresh_preserves_chat_scroll_and_focus(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 70, "title": "Scroll ticket", "status": "stopped", "updated_at": now},
    ])
    save_ticket(node, 70, run=1, started_at=now - 120, ended_at=now - 5,
                steps=[dict(key="s0", name="Plan", state="done"),
                       dict(key="s1", name="Implement", state="done")])
    with pool.connection() as conn:
        for offset, body in ((0, "Ran pytest"), (1, "Ran npm test")):
            conn.execute("INSERT INTO logs(ticket,run,at,kind,body) VALUES (%s,%s,%s,%s,%s)",
                         (70, 1, now - 20 + offset, "run", body))
    messages = [{"at": now - 100, "who": "ticket", "name": "Ticket",
                 "text": "Please review the long conversation below."}]
    for i in range(24):
        messages.append({"at": now - 90 + i, "who": "person" if i % 2 else "agent",
                         "name": "alex" if i % 2 else "Agent",
                         "text": f"Message {i}: " + "This line keeps the chat tall enough to scroll. " * 3})
    save_ticket(node, 70, messages=messages)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/70")
        pane = page.locator(".detail-pane")
        line = page.locator('.work-line[data-ticket="70"]')
        expect(line.locator(".live-step-group")).to_have_count(1)
        line.locator(".work-toggle").click()
        group = line.locator(".live-step-group").first
        group.locator("summary").click()
        expect(group).to_have_js_property("open", True)
        pane.evaluate("el => { el.scrollTop = 120; el.dispatchEvent(new Event('scroll')); }")
        expect(page.locator(".chat-latest")).to_be_visible()
        box = page.locator("textarea.composer-input")
        box.fill("One line")
        one_line = box.evaluate("el => el.getBoundingClientRect().height")
        box.fill("Two lines\nstill growing")
        assert box.evaluate("el => el.getBoundingClientRect().height") > one_line
        box.fill("\n".join(f"Line {i}" for i in range(20)))
        capped = box.evaluate("""el => {
            el.scrollTop = 0;
            const height = el.getBoundingClientRect().height;
            const scrollHeight = el.scrollHeight;
            const clientHeight = el.clientHeight;
            el.scrollTop = scrollHeight;
            return {height, scrollHeight, clientHeight, scrollTop: el.scrollTop};
        }""")
        assert capped["scrollHeight"] > capped["clientHeight"]
        assert capped["scrollTop"] > 0
        assert capped["height"] < capped["scrollHeight"]
        box.fill("Keep this reply")
        box.evaluate("el => el.setSelectionRange(2, 5)")
        expect(box).to_be_focused()
        with page.expect_response(lambda response: response.url.endswith("/api/state")) as state_response:
            save_ticket(node, 70, title="Live refreshed title")
        expect(page.locator(".thread-title")).to_have_text("Live refreshed title", timeout=10000)
        assert state_response.value.status == 200
        assert state_response.value.request.headers.get("if-none-match")
        expect(box).to_be_focused()
        expect(box).to_have_value("Keep this reply")
        assert box.evaluate("el => [el.selectionStart, el.selectionEnd]") == [2, 5]
        assert abs(pane.evaluate("el => el.scrollTop") - 120) <= 2
        expect(page.locator(".chat-latest")).to_be_visible()
        expect(page.locator('.work-line[data-ticket="70"] .work-toggle')).to_have_attribute("aria-expanded", "true")
        expect(group).to_have_js_property("open", True)
        expect(group.locator(".live-step-group-body")).to_be_visible()
        assert not errors


def test_pending_reservation_stays_out_of_rendered_spend(system, tmp_path, monkeypatch, browser):
    from contextlib import nullcontext

    import httpx

    from factory.gate import create_gate

    (node, _), _, jobs, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    node.sync()
    for _ in range(4):
        node.tick()
    job_id, attempt = next(iter(jobs.started))
    grant = jobs.token(job_id, attempt)
    with pool.connection() as c:
        c.execute("UPDATE jobs SET spent=0.184, reserved=0.006")
    node.tick()

    def fake_stream(self, method, url, **kwargs):
        if method == "GET":
            return nullcontext(httpx.Response(200, json={"data": [{
                "id": "deepseek/deepseek-v4.1-flash",
                "pricing": {"prompt": "0", "completion": "0.000006"}}]}))
        return nullcontext(httpx.Response(200, json={"choices": [], "usage": {"cost": 0.0001}}))

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)
    gate = create_gate(pool, {"TF_MODEL_KEY": "gate-key",
                              "TF_MODEL_UPSTREAM": "https://openrouter.ai/api/v1"}).test_client()
    gate.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + grant
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/7")
        expect(page.locator(".det-meta-cost")).to_contain_text("$0.18")
        assert gate.post("/v1/chat/completions", json={
            "model": "deepseek/deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "settle"}],
            "max_tokens": 1000,
        }).status_code == 200
        node.tick()
        state = page.request.get(origin + "/api/state").json()
        ticket = next(t for t in state["tickets"] if t["number"] == 7)
        assert abs(ticket["cost_usd"] - 0.1841) < 1e-9
        page.reload()
        expect(page.locator(".det-meta-cost")).to_contain_text("$0.18")
        assert not errors


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def avatar_route(seen, failed=(), blocked=()):
    def install(page):
        def handle(route):
            url = route.request.url
            headers = route.request.headers
            assert not any(k.lower() in ("authorization", "referer") for k in headers)
            seen.append(url)
            if any(f"/u/{ident}?" in url for ident in failed):
                route.fulfill(status=404, body="missing")
                return
            if any(f"/u/{ident}?" in url for ident in blocked):
                route.abort("blockedbyclient")
                return
            route.fulfill(status=200, headers={"Content-Type": "image/png"}, body=PNG)
        page.route("https://avatars.githubusercontent.com/**", handle)
    return install


def badge_geometry(badge, img):
    deadline = time.time() + 3
    ib = bb = None
    while time.time() < deadline:
        ib = img.bounding_box()
        bb = badge.bounding_box()
        if ib and bb:
            break
        time.sleep(0.05)
    assert ib and bb
    assert abs(ib["width"] - 16) <= 0.5 and abs(ib["height"] - 16) <= 0.5
    assert abs(ib["x"] - bb["x"]) <= 0.5 and abs(ib["y"] - bb["y"]) <= 0.5


def test_github_avatar_badge_desktop_phone_collapsed_and_starter_change(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 40, "title": "Selected done", "status": "stopped", "started_by": "alex",
         "updated_at": now + 20},
        {"number": 41, "title": "Other done", "status": "stopped", "started_by": "bob",
         "updated_at": now + 10},
    ])
    save_ticket(node, 40, started_by_id=101)
    errors, seen = [], []
    install = avatar_route(seen)
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors, setup=install)
        page.goto(origin + "/t/40")
        done = page.locator('.shelf[data-shelf="done"]')
        expect(done.locator(".row")).to_have_count(1)
        expect(done.locator(".row")).to_have_attribute("data-ticket", "40")
        expect(page.locator('.sidebar .row[data-ticket="41"]')).to_have_count(0)
        row = done.locator('.row[data-ticket="40"]')
        badge, img = row.locator(".row-badge"), row.locator("img.row-avatar")
        expect(badge).to_have_attribute("aria-label", "Started by alex")
        expect(badge).to_contain_text("AL")
        expect(img).to_be_visible()
        expect(img).to_have_attribute("src", "https://avatars.githubusercontent.com/u/101?s=32&v=4")
        assert img.get_attribute("crossorigin") is None
        expect(img).to_have_attribute("referrerpolicy", "no-referrer")
        assert img.evaluate("el => el.complete && el.naturalWidth > 0")
        badge_geometry(badge, img)

        save_ticket(node, 40, started_by="carol", started_by_id=303)
        expect(badge).to_have_attribute("aria-label", "Started by carol", timeout=10000)
        expect(badge).to_contain_text("CA")
        expect(row.locator('img[data-key="avatar-303"]')).to_be_visible(timeout=10000)
        expect(row.locator('img[data-key="avatar-101"]')).to_have_count(0)
        badge_geometry(badge, row.locator('img[data-key="avatar-303"]'))

        phone = login(browser, origin, "alex", 360, errors, setup=install)
        phone.goto(origin + "/t/40")
        p_done = phone.locator('.shelf[data-shelf="done"]')
        expect(p_done.locator(".row")).to_have_count(1)
        expect(p_done.locator(".row")).to_have_attribute("data-ticket", "40")
        expect(phone.locator('.sidebar .row[data-ticket="41"]')).to_have_count(0)
        p_row = p_done.locator('.row[data-ticket="40"]')
        p_badge = p_row.locator(".row-badge")
        p_img = p_row.locator('img[data-key="avatar-303"]')
        expect(p_img).to_be_visible()
        badge_geometry(p_badge, p_img)
        fits(phone)

        save_ticket(node, 40, started_by="carol", started_by_id=None)
        for target, b in ((row, badge), (p_row, p_badge)):
            expect(b).to_have_attribute("aria-label", "Started by carol", timeout=10000)
            expect(b).to_contain_text("CA")
            expect(target.locator("img.row-avatar")).to_have_count(0, timeout=10000)
        assert seen and all(url.startswith("https://avatars.githubusercontent.com/u/") for url in seen)
        assert not errors


def test_avatar_fallbacks_missing_invalid_failed_blocked_and_local_identity(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 50, "title": "Verified", "status": "question", "started_by": "alex",
         "updated_at": now + 60},
        {"number": 51, "title": "Inherited same name", "status": "question", "started_by": "alex",
         "updated_at": now + 59},
        {"number": 52, "title": "Missing starter", "status": "question", "started_by": "",
         "updated_at": now + 58},
        {"number": 53, "title": "Failed image", "status": "question", "started_by": "fail",
         "updated_at": now + 57},
        {"number": 54, "title": "Blocked image", "status": "question", "started_by": "blocked",
         "updated_at": now + 56},
        {"number": 55, "title": "Invalid text", "status": "question", "started_by": "invalid",
         "updated_at": now + 55},
        {"number": 56, "title": "Invalid zero", "status": "question", "started_by": "bob",
         "updated_at": now + 54},
        {"number": 57, "title": "Invalid no inherit", "status": "question", "started_by": "invalid",
         "updated_at": now + 53},
        {"number": 58, "title": "Zero no inherit", "status": "question", "started_by": "bob",
         "updated_at": now + 52},
    ])
    save_ticket(node, 50, started_by_id=501)
    save_ticket(node, 53, started_by_id=503)
    save_ticket(node, 54, started_by_id=504)
    save_ticket(node, 55, started_by_id="501/evil")
    save_ticket(node, 56, started_by_id=0)
    errors, seen = [], []
    install = avatar_route(seen, failed=(503,), blocked=(504,))
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors, setup=install)
        deadline = time.time() + 5
        while not {"501", "503", "504"} <= {url.split("/u/")[1].split("?")[0]
                                               for url in seen if "/u/" in url} and time.time() < deadline:
            page.wait_for_timeout(50)
        assert {"501", "503", "504"} <= {url.split("/u/")[1].split("?")[0] for url in seen if "/u/" in url}
        rows = page.locator("#side-main .row")
        expect(page.locator("#side-main .row img.row-avatar:visible")).to_have_count(2)
        vrow = page.locator('#side-main .row[data-ticket="50"]')
        expect(vrow.locator("img.row-avatar")).to_be_visible()
        expect(vrow.locator(".row-badge")).to_have_attribute("aria-label", "Started by alex")
        expect(vrow.locator(".row-badge")).to_contain_text("AL")

        local = page.locator('#side-main .row[data-ticket="51"]')
        expect(local.locator(".row-badge")).to_contain_text("AL")
        expect(local.locator('img[data-key="avatar-501"]')).to_be_visible()
        expect(local.locator("img.row-avatar")).to_have_attribute(
            "src", "https://avatars.githubusercontent.com/u/501?s=32&v=4")

        missing = page.locator('#side-main .row[data-ticket="52"]')
        expect(missing.locator(".row-badge")).to_be_hidden()
        expect(missing.locator("img.row-avatar")).to_have_count(0)

        failed = page.locator('#side-main .row[data-ticket="53"]')
        expect(failed.locator(".row-badge")).to_contain_text("FA")
        expect(failed.locator("img.row-avatar")).to_have_count(0)

        blocked = page.locator('#side-main .row[data-ticket="54"]')
        expect(blocked.locator(".row-badge")).to_contain_text("BL")
        expect(blocked.locator("img.row-avatar")).to_have_count(0)

        for number, initials in ((55, "IN"), (56, "BO"), (57, "IN"), (58, "BO")):
            row = page.locator(f'#side-main .row[data-ticket="{number}"]')
            expect(row.locator(".row-badge")).to_contain_text(initials)
            expect(row.locator("img.row-avatar")).to_have_count(0)

        heights = {round(row.bounding_box()["height"], 1) for row in rows.all()}
        assert len(heights) == 1
        for badge in page.locator("#side-main .row-badge:visible").all():
            box = badge.bounding_box()
            assert box and abs(box["width"] - 16) <= 0.5 and abs(box["height"] - 16) <= 0.5
        fits(page)
        assert not errors


def test_github_signin_admin_desktop_and_phone(system, tmp_path, browser):
    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    with pool.connection() as conn:
        conn.execute("DROP TABLE IF EXISTS provider_settings")
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32,
                                          TF_PUBLIC_URL="https://factory.test"), lambda _: "")
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        card = page.locator("[data-provider-row=signin]")
        expect(card).to_be_visible()
        expect(card.locator("[data-provider-status]")).to_have_text("Not set up")
        card.get_by_text("Set up", exact=True).click()
        expect(card.get_by_label("Callback URL")).to_have_value(
            "https://factory.test/auth/github/callback")
        expect(card.get_by_role("link", name="GitHub OAuth settings")).to_have_attribute(
            "href", "https://github.com/settings/developers")
        expect(card.get_by_role("button", name="Copy callback", exact=True)).to_be_visible()
        expect(card).to_contain_text("not the repository App ID")
        card.get_by_label("Client ID").fill("browser-client")
        card.get_by_label("Client secret").fill("browser-secret")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.locator("[data-provider-status]")).to_have_text("Saved")
        expect(page.locator(".providers > .hint")).to_contain_text("GitHub sign-in saved")
        assert providers.status()["signin"]["fields"]["client_id"] == "browser-client"
        assert "browser-secret" not in page.content()
        page.reload()
        card = page.locator("[data-provider-row=signin]")
        expect(card.locator("[data-provider-status]")).to_have_text("Saved")
        card.get_by_text("Configure", exact=True).click()
        expect(card.get_by_label("Client ID")).to_have_value("browser-client")
        expect(card.get_by_label("Client secret")).to_have_value("")
        fits(page)

        phone = login(browser, origin, "alex", 360, errors)
        phone.goto(origin + "/admin")
        fits(phone)
        mobile = phone.locator("[data-provider-row=signin]")
        expect(mobile.locator("[data-provider-status]")).to_have_text("Saved")
        mobile.get_by_text("Configure", exact=True).click()
        fits(phone)
        expect(mobile.get_by_label("Client secret")).to_have_value("")
        mobile.get_by_label("Client ID").fill("browser-client-2")
        mobile.get_by_label("Client secret").fill("browser-secret-2")
        with phone.expect_response(
            lambda r: r.url.endswith("/api/providers") and r.request.method == "POST" and r.status == 200
        ):
            mobile.get_by_role("button", name="Save", exact=True).click()
        expect(mobile.locator("[data-provider-status]")).to_have_text("Saved")
        expect(phone.locator(".providers > .hint")).to_contain_text("GitHub sign-in saved")
        assert providers.status()["signin"]["fields"]["client_id"] == "browser-client-2"
        expect(mobile.get_by_label("Client secret")).to_have_value("")
        fits(phone)
        phone.on("dialog", lambda dialog: dialog.accept())
        mobile.get_by_text("Configure", exact=True).click()
        mobile.get_by_role("button", name="Disable", exact=True).click()
        expect(mobile.locator("[data-provider-status]")).to_have_text("Disabled")
        expect(phone.locator(".providers > .hint")).to_contain_text("GitHub sign-in disabled")
        assert providers.status()["signin"]["state"] == "Disabled"
        fits(phone)
        assert not errors


def test_version_displayed_beside_brand_desktop_and_phone(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 70, "title": "Version check", "status": "failed", "updated_at": now},
    ])
    errors = []
    with serve(node, pool, tmp_path, TF_VERSION=" v0.3.1 ") as origin:
        for width in (1280, 360):
            page = login(browser, origin, "alex", width, errors)
            expect(page).to_have_title("Tiny Factory")
            fits(page)
            version = page.locator(".side-brand .side-version")
            brand = page.locator(".side-top .brand")
            expect(version).to_have_text("v0.3.1")
            expect(version).to_have_attribute("href", "https://github.com/org/project")
            expect(version).to_have_attribute("title", "org/project")
            expect(version).to_have_attribute("target", "_blank")
            expect(version).to_have_attribute("rel", "noopener noreferrer")
            expect(brand).to_have_text("Tiny Factory")
            assert brand.evaluate("el => el.scrollWidth <= el.clientWidth")
            brand_box = brand.bounding_box()
            version_box = version.bounding_box()
            assert version_box["x"] >= brand_box["x"] + brand_box["width"]
            assert abs(
                (version_box["y"] + version_box["height"] / 2)
                - (brand_box["y"] + brand_box["height"] / 2)
            ) < 6
            page.locator('#side-main .row[data-ticket="70"]').click()
            expect(page).to_have_url(origin + "/t/70")
            expect(page.locator("#view")).to_contain_text("Version check")
            expect(page).to_have_title("#70 Version check · Tiny Factory")
            fits(page)
            if width > 859:
                brand.click()
            else:
                page.locator("a.back").click()
            expect(page).to_have_url(origin + "/")
            expect(page).to_have_title("Tiny Factory")
            fits(page)
        assert not errors


def test_running_ticket_steps_start_collapsed_and_stay_open_across_live_updates(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 71, "title": "Running work", "status": "running", "updated_at": now},
        {"number": 72, "title": "Finished work", "status": "stopped", "updated_at": now - 1},
        {"number": 73, "title": "Fresh work", "status": "running", "updated_at": now - 2},
    ])
    save_ticket(node, 71, run=1, started_at=now - 30)
    save_ticket(node, 72, run=1, started_at=now - 120, ended_at=now - 60)
    save_ticket(node, 73, run=1, started_at=now - 5)
    with pool.connection() as conn:
        for ticket in (71, 72, 73):
            for offset, kind, body in (
                (0, "run", "Ran pytest"),
                (1, "run", "Ran npm test"),
                (2, "read", "Read app.js"),
                (3, "read", "Read mode.js"),
            ):
                conn.execute(
                    "INSERT INTO logs(ticket,run,at,kind,body) VALUES (%s,%s,%s,%s,%s)",
                    (ticket, 1, now - 20 + offset, kind, body),
                )
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/71")
        line = page.locator('.work-line[data-ticket="71"]')
        expect(line).to_have_count(1)
        expect(line).to_contain_text("Working")
        toggle = line.locator(".work-toggle")
        body = line.locator(".work-body")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(body).to_be_hidden()
        expect(line.locator(".live-step-group")).to_have_count(2)

        expect(line.locator("[data-action='toggle-raw']")).to_have_count(0)
        expect(line.locator(".live-raw")).to_have_count(0)
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(body).to_be_visible()
        expect(line.locator(".live-steps")).to_be_visible()
        group = line.locator(".live-step-group").first
        expect(group).to_have_js_property("open", False)
        expect(group.locator(".live-step-group-body")).to_be_hidden()
        group.locator("summary").click()
        expect(group).to_have_js_property("open", True)
        expect(group.locator(".live-step-group-body")).to_be_visible()

        with pool.connection() as conn:
            conn.execute(
                "INSERT INTO logs(ticket,run,at,kind,body) VALUES (%s,%s,%s,%s,%s)",
                (71, 1, int(time.time()), "say", "Still working"),
            )
        save_ticket(node, 71, summary="Live update while open")
        expect(line).to_contain_text("Still working")
        expect(page.locator(".detail-pane")).to_contain_text("Live update while open")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(body).to_be_visible()
        expect(group).to_have_js_property("open", True)
        expect(group.locator(".live-step-group-body")).to_be_visible()

        group.locator("summary").click()
        expect(group).to_have_js_property("open", False)
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(body).to_be_hidden()

        page.goto(origin + "/t/72")
        finished = page.locator('.work-line[data-ticket="72"]')
        expect(finished).to_have_count(1)
        expect(finished).to_contain_text("Worked")
        expect(finished.locator(".work-toggle")).to_have_attribute("aria-expanded", "false")
        expect(finished.locator(".work-body")).to_be_hidden()
        expect(finished.locator(".live-step-group")).to_have_count(2)

        page.goto(origin + "/t/73")
        fresh = page.locator('.work-line[data-ticket="73"]')
        expect(fresh).to_have_count(1)
        expect(fresh).to_contain_text("Working")
        expect(fresh.locator(".work-toggle")).to_have_attribute("aria-expanded", "false")
        expect(fresh.locator(".work-body")).to_be_hidden()
        assert not errors


def test_running_ticket_steps_strip_paths_and_format_decision_json(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 74, "title": "Clean live steps", "status": "running", "updated_at": now},
    ])
    save_ticket(node, 74, run=1, started_at=now - 30)
    with pool.connection() as conn:
        for offset, kind, body in (
            (0, "say", json.dumps({"decision": "question", "summary": "Need choice", "question": "Which port?"})),
            (1, "say", json.dumps({"verdict": "revise", "summary": "Fix tests", "findings": []})),
            (2, "edit", "Edited /tmp/tf-worker-pt8xkuds/repo/factory/engine.py"),
            (3, "read", "Read /tmp/tf-worker-pt8xkuds/repo/web/static/detail.js"),
            (4, "run", "Ran cd /tmp/tf-worker-pt8xkuds/repo && pytest -q"),
        ):
            conn.execute(
                "INSERT INTO logs(ticket,run,at,kind,body) VALUES (%s,%s,%s,%s,%s)",
                (74, 1, now - 20 + offset, kind, body),
            )
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/t/74")
        expect(page.locator(".thread-msg.is-agent")).to_have_count(0)
        line = page.locator('.work-line[data-ticket="74"]')
        line.locator(".work-toggle").click()
        steps = line.locator(".live-steps")
        expect(steps).to_contain_text("Which port?")
        expect(steps).to_contain_text("Fix tests")
        expect(steps).not_to_contain_text('"decision"')
        expect(steps).not_to_contain_text("tf-worker")
        expect(steps).to_contain_text("factory/engine.py")
        expect(steps).to_contain_text("web/static/detail.js")
        expect(steps).to_contain_text("Ran pytest -q")
        assert not errors


def test_live_output_appends_and_preserves_detail_scroll_without_new_lines_button(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 75, "title": "Live output scroll", "status": "running", "updated_at": now},
    ])
    save_ticket(node, 75, run=1, started_at=now - 30)
    with pool.connection() as conn:
        for offset in range(32):
            conn.execute(
                "INSERT INTO logs(ticket,run,at,kind,body) VALUES (%s,%s,%s,%s,%s)",
                (75, 1, now - 20 + offset, "say", f"Initial live output line {offset}"),
            )
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.set_viewport_size({"width": 1280, "height": 600})
        page.goto(origin + "/t/75")
        line = page.locator('.work-line[data-ticket="75"]')
        line.locator(".work-toggle").click()
        steps = line.locator(".live-steps")
        expect(steps).to_contain_text("Initial live output line 31")
        expect(page.locator(".live-new, [data-action='live-newest']")).to_have_count(0)
        expect(page.get_by_role("button", name=re.compile("new lines", re.I))).to_have_count(0)
        pane = page.locator(".detail-pane")
        assert pane.evaluate("el => el.scrollHeight > el.clientHeight")
        pane.evaluate("el => { el.scrollTop = 120; el.dispatchEvent(new Event('scroll')); }")
        expect(page.locator(".chat-latest")).to_be_visible()
        with pool.connection() as conn:
            conn.execute(
                "INSERT INTO logs(ticket,run,at,kind,body) VALUES (%s,%s,%s,%s,%s)",
                (75, 1, int(time.time()), "say", "Appended live output line"),
            )
        save_ticket(node, 75, summary="Live output appended")
        expect(steps).to_contain_text("Appended live output line")
        expect(steps).to_contain_text("Initial live output line 0")
        assert abs(pane.evaluate("el => el.scrollTop") - 120) <= 2
        expect(page.locator(".live-new, [data-action='live-newest']")).to_have_count(0)
        expect(page.get_by_role("button", name=re.compile("new lines", re.I))).to_have_count(0)
        appended = steps.locator(".live-step", has_text="Appended live output line")
        appended.scroll_into_view_if_needed()
        expect(appended).to_be_visible()
        assert not errors


def test_needs_rows_render_directly(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": i, "title": f"Needs ticket {i}", "status": "failed", "updated_at": now - i}
        for i in range(1, 31)
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 960, errors)
        expect(page.locator("#side-main .row")).to_have_count(30)
        count = page.locator("#side-main .grp-needs .grp-count")
        expect(count).to_have_text("30")
        expect(count.locator("svg")).to_have_count(0)
        last = page.locator('#side-main .row[data-ticket="1"]')
        last.locator(".row-link").click()
        expect(page).to_have_url(origin + "/t/1")
        expect(page.locator(".detail-pane")).to_contain_text("Needs ticket 1")
        assert not errors


def test_admin_api_tokens_desktop_and_phone(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    errors = []
    with serve(node, pool, tmp_path) as origin:
        for width in (1280, 360):
            page = login(browser, origin, "alex", width, errors)
            page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
            page.on("dialog", lambda dialog: dialog.accept())
            page.goto(origin + "/admin")
            section = page.locator(".tokens-sec")
            expect(section).to_be_visible()
            wait_admin_loaded(page)
            toggle = section.get_by_role("button", name="+ Create token", exact=True)
            expect(toggle).to_be_visible()
            expect(section.get_by_label("Token name")).to_be_hidden()
            assert section.locator("[data-token-list]").bounding_box()["y"] < toggle.bounding_box()["y"]
            fits(page)
            assert "[redacted]" not in section.locator(".form-sec-head p").inner_text()
            toggle.click()
            expect(section.locator("[data-token-role] option")).to_have_text(["viewer", "member", "admin", "intake"])
            expect(section.get_by_label("Role")).to_have_value("member")
            name_box, create_box = page.evaluate("""() => {
                const sec = document.querySelector('.tokens-sec');
                const n = sec.querySelector('#token-name').getBoundingClientRect();
                const c = sec.querySelector('[data-token-create]').getBoundingClientRect();
                return [{x: n.x, y: n.y, width: n.width, height: n.height},
                        {x: c.x, y: c.y, width: c.width, height: c.height}];
            }""")
            assert create_box["y"] >= name_box["y"] + name_box["height"] + 8
            section.get_by_label("Token name").fill(f"agent-{width}")
            section.get_by_label("Role").select_option("member")
            section.get_by_role("button", name="Create token", exact=True).click()
            expect(section.locator("[data-token-secret]")).to_be_visible()
            create_box = section.get_by_role("button", name="Create token", exact=True).bounding_box()
            secret_box = section.locator("[data-token-secret]").bounding_box()
            assert create_box and secret_box and secret_box["y"] >= create_box["y"] + create_box["height"] + 8
            token = section.get_by_label("New API token").input_value()
            assert token.startswith("tf_")
            expect(section).to_contain_text(f"agent-{width}")
            input_box = section.get_by_label("New API token").bounding_box()
            copy_box = section.get_by_role("button", name="Copy", exact=True).bounding_box()
            assert input_box and copy_box
            assert copy_box["x"] >= input_box["x"] + input_box["width"]
            assert abs((copy_box["y"] + copy_box["height"] / 2) - (input_box["y"] + input_box["height"] / 2)) <= 4
            section.get_by_role("button", name="Copy", exact=True).click()
            expect(page.locator(".toast")).to_contain_text("Copied")
            assert page.request.get(origin + "/api/state", headers={"Authorization": "Bearer " + token}).status == 200
            page.reload()
            wait_admin_loaded(page)
            expect(section.locator("[data-token-secret]")).to_be_hidden()
            assert token not in page.content()
            row = section.locator("[data-token-row]").filter(has_text=f"agent-{width}")
            boxes = page.evaluate("""(name) => {
                const row = [...document.querySelectorAll('.tokens-sec [data-token-row]')].find((el) => el.textContent.includes(name));
                if (!row) return null;
                const box = (el) => { if (!el) return null; const r = el.getBoundingClientRect();
                    return {x: r.x, y: r.y, width: r.width, height: r.height}; };
                return { row: box(row), name: box(row.querySelector('.provider-name')),
                    role: box(row.querySelector('.token-role')), revoke: box(row.querySelector('[data-token-revoke]')) };
            }""", f"agent-{width}")
            assert boxes and all(boxes[k] for k in ("row", "name", "role", "revoke"))
            row_box, name_cell, role_cell, revoke_box = (boxes[k] for k in ("row", "name", "role", "revoke"))
            centers = [box["y"] + box["height"] / 2 for box in (name_cell, role_cell, revoke_box)]
            assert max(centers) - min(centers) <= 8
            assert revoke_box["x"] > role_cell["x"]
            assert revoke_box["x"] + revoke_box["width"] <= row_box["x"] + row_box["width"] + 1
            assert revoke_box["width"] < row_box["width"] * 0.5
            assert row_box["height"] <= 72
            row.get_by_role("button", name="Revoke").click()
            expect(section.locator("[data-token-row]").filter(has_text=f"agent-{width}")).to_have_count(0)
            expect(page.locator(".toast")).to_contain_text("revoked")
            assert page.request.get(origin + "/api/state", headers={"Authorization": "Bearer " + token}).status == 401
            fits(page)
            page.close()
        assert not errors


def test_admin_repos_desktop_and_phone(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    errors = []
    with serve(node, pool, tmp_path) as origin:
        for width in (1280, 360):
            page = login(browser, origin, "alex", width, errors)
            page.goto(origin + "/admin")
            wait_admin_loaded(page)
            section = page.locator("[data-provider-row=code]")
            expect(section).to_be_visible()
            expect(page.get_by_role("heading", name="Repository", exact=True)).to_have_count(0)
            expect(page.get_by_role("heading", name="Repositories", exact=True)).to_have_count(0)
            repo_list = section.locator("[data-repo-list]")
            primary = node.repo
            primary_row = repo_list.locator("[data-repo-row]").filter(has_text=primary)
            expect(primary_row).to_contain_text("Primary")
            expect(primary_row.locator(".label-picker")).to_be_visible()
            expect(primary_row.locator("[data-repo-remove]")).to_have_count(0)
            expect(section.get_by_label("Repository", exact=True)).to_be_hidden()
            primary_name = primary_row.locator(".provider-name")
            before_box = primary_name.bounding_box()
            primary_row.locator(".label-picker-toggle").click()
            expect(primary_row.locator(".label-picker-panel")).to_be_visible()
            after_box = primary_name.bounding_box()
            assert before_box and after_box
            assert after_box["y"] <= before_box["y"] + 1
            primary_row.locator(".label-picker-toggle").click()
            expect(primary_row.locator(".label-picker-panel")).to_be_hidden()
            hint_box = section.locator("[data-repo-secondary] p.hint").bounding_box()
            add_box = section.get_by_role("button", name="+ Add repository", exact=True).bounding_box()
            assert hint_box and add_box
            assert hint_box["y"] + hint_box["height"] < add_box["y"]
            fits(page)
            slug = f"acme/secondary-{width}"
            section.get_by_role("button", name="+ Add repository", exact=True).click()
            section.get_by_label("Repository", exact=True).fill(slug)
            section.get_by_label("Worker image (optional)").fill("registry.example/worker:v2")
            section.get_by_label("Labels (optional)").fill("bug, ops")
            section.get_by_role("button", name="Add repository", exact=True).click()
            expect(page.locator(".toast")).to_contain_text("Repository saved")
            row = repo_list.locator("[data-repo-row]").filter(has_text=slug)
            expect(row).to_contain_text("registry.example/worker:v2")
            expect(row).to_contain_text("bug")
            expect(row).to_contain_text("ops")
            repo_box = page.evaluate("""(slug) => {
                const row = [...document.querySelectorAll('[data-provider-row=code] [data-repo-row]')]
                    .find((el) => el.dataset.repoRow === slug);
                if (!row) return null;
                const rb = row.getBoundingClientRect();
                const nb = row.querySelector('.provider-name')?.getBoundingClientRect();
                return { row: {width: rb.width, height: rb.height}, name: nb && {width: nb.width} };
            }""", slug)
            assert repo_box and repo_box["name"] and repo_box["name"]["width"] >= 100
            assert repo_box["row"]["height"] <= 96
            fits(page)
            page.reload()
            wait_admin_loaded(page)
            row = page.locator("[data-provider-row=code] [data-repo-row]").filter(has_text=slug)
            expect(row).to_be_visible()
            expect(row).to_contain_text("registry.example/worker:v2")
            repo_box = page.evaluate("""(slug) => {
                const row = [...document.querySelectorAll('[data-provider-row=code] [data-repo-row]')]
                    .find((el) => el.dataset.repoRow === slug);
                if (!row) return null;
                const rb = row.getBoundingClientRect();
                const nb = row.querySelector('.provider-name')?.getBoundingClientRect();
                return { row: {width: rb.width, height: rb.height}, name: nb && {width: nb.width} };
            }""", slug)
            assert repo_box and repo_box["name"] and repo_box["name"]["width"] >= 100
            assert repo_box["row"]["height"] <= 96
            fits(page)
            row.get_by_role("button", name="Remove").click()
            expect(page.locator(".toast")).to_contain_text("Repository removed")
            expect(page.locator("[data-provider-row=code] [data-repo-row]").filter(has_text=slug)).to_have_count(0)
            fits(page)
            page.close()
        assert not errors


def test_missing_setup_checklist_on_empty_inbox(system, tmp_path, browser):
    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    (tmp_path / "team-logins").write_text("reader:viewer:sample")
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32), lambda _: "")
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        assert node.state()["missing_setup"] == ["tickets", "code", "model"]
        for scope in (page.locator("#side-main .empty"), page.locator(".detail-empty.home")):
            expect(scope).to_contain_text("Ticket source")
            expect(scope).to_contain_text("Code host")
            expect(scope).to_contain_text("Model")
            expect(scope.locator('a[href="/admin"]')).to_be_visible()
            expect(scope).not_to_contain_text("All clear")
            expect(scope).not_to_contain_text("Nothing needs you right now")
        fits(page)
        viewer = login(browser, origin, "reader", 1280, errors)
        for scope in (viewer.locator("#side-main .empty"), viewer.locator(".detail-empty.home")):
            expect(scope).to_contain_text("Ask an admin to finish setup in Admin connections.")
            expect(scope.locator('a[href="/admin"]')).to_have_count(0)
        assert not errors


def test_model_setup_from_inbox_clears_missing_setup_without_reload(system, tmp_path, monkeypatch, browser):
    import socket

    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    secrets = {"app.json": '{"id": 123}', "app.pem": "pem"}
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32),
                               lambda name: secrets.get(name, ""))
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        assert node.state()["missing_setup"] == ["model"]
        expect(page.locator("#side-main [data-missing-setup]")).to_contain_text("Model")
        page.locator("#side-main [data-missing-setup] a[href='/admin']").click()
        expect(page).to_have_url(origin + "/admin")
        card = page.locator("[data-provider-row=model]")
        expect(card.locator(".provider-form").get_by_label("Default model", exact=True)).to_have_count(1)
        expect(card.get_by_label("Default model", exact=True)).to_be_hidden()
        card.get_by_text("Set up", exact=True).click()
        card.get_by_label("Base URL", exact=True).fill("https://provider.test/v1")
        card.get_by_label("API key", exact=True).fill("browser-model-key")
        card.get_by_label("Default model", exact=True).fill("provider/model")
        card.get_by_role("button", name="Save", exact=True).click()
        expect(card.locator("[data-provider-status]")).to_have_text("Saved")
        expect(page.locator(".save-state")).to_contain_text("Saved")
        assert node.state()["missing_setup"] == []
        page.locator(".admin-back").click()
        expect(page).to_have_url(origin + "/")
        expect(page.locator("[data-missing-setup]")).to_have_count(0)
        expect(page.locator("#side-main .empty")).to_contain_text("All clear")
        assert not errors


def test_inbox_empty_all_clear_when_setup_complete(system, tmp_path, browser):
    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    secrets = {"app.json": '{"id": 123}', "app.pem": "pem", "model-key": "key"}
    providers = provider_store(pool, dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32,
                                          TF_MODEL_UPSTREAM="https://openrouter.ai/api/v1"),
                               lambda name: secrets.get(name, ""))
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        assert node.state()["missing_setup"] == []
        expect(page.locator("#side-main .empty")).to_contain_text("All clear. Nothing needs you right now.")
        expect(page.locator(".detail-empty.home")).to_contain_text(
            "Nothing needs you right now. New work will show up here when it needs a decision.")
        expect(page.locator("[data-missing-setup]")).to_have_count(0)
        assert not errors


def test_home_horizon_logo_and_manual_ticket_selection(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    seed_tickets(node, [
        {"number": 70, "title": "Home logo ticket", "status": "failed", "updated_at": now + 2},
        {"number": 71, "title": "Direct link ticket", "status": "stopped", "updated_at": now + 1},
    ])
    errors = []
    with serve(node, pool, tmp_path) as origin:
        anonymous_context = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="dark")
        anonymous = anonymous_context.new_page()
        anonymous.goto(origin + "/login")
        logo = anonymous.locator("img.horizon")
        expect(logo).to_have_count(1)
        expect(logo).to_have_attribute("src", "/static/horizon.svg")
        assert logo.evaluate("el => el.complete && el.naturalWidth > 0")
        anonymous.close()

        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/")
        expect(page).to_have_url(origin + "/")
        expect(page.locator(".sidebar")).to_be_visible()
        expect(page.locator(".shelf")).to_have_count(5)
        expect(page.locator("#side-main .row")).to_have_count(1)
        expect(page.locator(".row.is-selected")).to_have_count(0)
        home_logo = page.locator(".detail-pane img.horizon")
        expect(home_logo).to_be_visible()
        expect(home_logo).to_have_attribute("src", "/static/horizon.svg")
        assert home_logo.evaluate("el => el.complete && el.naturalWidth > 0")
        expect(page.locator(".detail-pane")).to_contain_text("Tiny Factory")
        expect(page.locator(".detail-pane")).not_to_contain_text("Home logo ticket")

        page.locator('#side-main .row[data-ticket="70"]').click()
        expect(page).to_have_url(origin + "/t/70")
        expect(page.locator(".detail-pane")).to_contain_text("Home logo ticket")
        page.go_back()
        expect(page).to_have_url(origin + "/")
        expect(page.locator(".detail-pane img.horizon")).to_be_visible()
        expect(page.locator(".detail-pane")).not_to_contain_text("Home logo ticket")
        expect(page.locator(".row.is-selected")).to_have_count(0)

        page.goto(origin + "/t/71")
        expect(page).to_have_url(origin + "/t/71")
        expect(page.locator(".detail-pane")).to_contain_text("Direct link ticket")

        page.goto(origin + "/t/999")
        expect(page.locator(".detail-pane")).to_contain_text("Ticket #999 is not in this inbox.")

        page.goto(origin + "/")
        page.keyboard.press("Control+k")
        page.get_by_role("combobox").fill("Home logo ticket")
        page.keyboard.press("Enter")
        expect(page).to_have_url(origin + "/t/70")
        expect(page.locator(".detail-pane")).to_contain_text("Home logo ticket")

        phone = login(browser, origin, "alex", 360, errors)
        expect(phone).to_have_url(origin + "/")
        expect(phone.locator(".sidebar")).to_be_visible()
        expect(phone.locator(".shelf")).to_have_count(5)
        expect(phone.locator(".app-shell.detail-open")).to_have_count(0)
        expect(phone.locator(".row.is-selected")).to_have_count(0)
        expect(phone.locator("img.horizon")).to_have_count(1)
        phone.goto(origin + "/")
        expect(phone).to_have_url(origin + "/")
        phone.locator('#side-main .row[data-ticket="70"]').click()
        expect(phone).to_have_url(origin + "/t/70")
        expect(phone.locator(".detail-pane")).to_be_visible()
        expect(phone.locator(".detail-pane")).to_contain_text("Home logo ticket")
        fits(phone)
        assert not errors


def test_repo_links_github_desktop_and_phone(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    errors = []
    with serve(node, pool, tmp_path) as origin:
        for width in (1280, 360):
            page = login(browser, origin, "alex", width, errors)
            side = page.locator(".side-version")
            expect(side).to_have_text("dev")
            expect(side).to_have_attribute("href", "https://github.com/org/project")
            expect(side).to_have_attribute("title", "org/project")
            expect(side).to_have_attribute("target", "_blank")
            expect(side).to_have_attribute("rel", "noopener noreferrer")
            brand = page.locator(".side-top .brand")
            expect(brand).to_have_text("Tiny Factory")
            assert brand.evaluate("el => el.scrollWidth <= el.clientWidth")
            fits(page)
            page.goto(origin + "/admin")
            admin = page.locator(".admin-head [data-repo]")
            expect(admin).to_have_text("org/project")
            expect(admin).to_have_attribute("href", "https://github.com/org/project")
            expect(admin).to_have_attribute("target", "_blank")
            expect(admin).to_have_attribute("rel", "noopener noreferrer")
            wait_admin_loaded(page)
            fits(page)
        assert not errors


def test_repo_links_bitbucket_and_invalid_slugs(system, tmp_path, browser):
    from factory.main import provider_store

    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    providers = provider_store(
        pool,
        dict(TF_REPO=node.repo, TF_WORKER_SECRET="s" * 32, TF_BITBUCKET_USER="bot@org.com"),
        lambda name: "btok" if name == "bitbucket-token" else "",
    )
    with node.store.lock(0) as c:
        node.store.put(c, "base", "feature/a#b")
    errors = []
    with serve(node, pool, tmp_path, providers) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        side = page.locator(".side-version")
        expect(side).to_have_text("dev")
        expect(side).to_have_attribute("href", "https://bitbucket.org/org/project")
        expect(side).to_have_attribute("title", "org/project")
        expect(side).to_have_attribute("target", "_blank")
        expect(side).to_have_attribute("rel", "noopener noreferrer")
        page.goto(origin + "/admin")
        admin = page.locator(".admin-head [data-repo]")
        expect(admin).to_have_attribute("href", "https://bitbucket.org/org/project")
        expect(admin).to_have_attribute("target", "_blank")
        expect(admin).to_have_attribute("rel", "noopener noreferrer")
        workflow = page.locator("section").filter(has=page.get_by_role("heading", name="Workflow"))
        edit = workflow.locator(".wf-edit-btn")
        expect(edit).to_contain_text("Edit on Bitbucket")
        expect(edit).to_have_attribute(
            "href", "https://bitbucket.org/org/project/src/feature%2Fa%23b/tiny-factory.yaml?mode=edit")
    for slug in ("org/..", "not-a-slug", ""):
        node.repo = slug
        with serve(node, pool, tmp_path) as origin:
            page = login(browser, origin, "alex", 360, errors)
            side = page.locator(".side-version")
            expect(side).to_have_text("dev")
            assert side.evaluate("el => el.tagName === 'SPAN' && !el.hasAttribute('href')")
            brand = page.locator(".side-top .brand")
            expect(brand).to_have_text("Tiny Factory")
            assert brand.evaluate("el => el.scrollWidth <= el.clientWidth")
            fits(page)
            page.goto(origin + "/admin")
            admin = page.locator(".admin-head [data-repo]")
            expect(admin).to_have_text(slug)
            assert admin.evaluate("el => el.tagName === 'SPAN' && !el.hasAttribute('href')")
            wait_admin_loaded(page)
            fits(page)
            assert not errors


def test_workflow_lessons_admin_and_detail_capture(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    node.sync()
    first = node.create_lesson({"text": "Keep tests focused", "target_step": "PR Review"}, "alex")
    second = node.create_lesson({"text": "Dismiss this rule"}, "alex")
    long_lesson = ("Keep long lessons readable in the admin card by wrapping every line cleanly without horizontal scrolling or clipping. "
        "Additional detail keeps the card readable even on wide screens: token " + "x" * 30).strip()
    node.create_lesson({"text": long_lesson}, "alex")
    calls = []
    repo.create_issue = lambda title, body, labels, marker: calls.append((title, body, labels, marker)) or dict(
        number=55, html_url="https://test/55", title=title, body=body, labels=labels)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        wait_admin_loaded(page)
        badge = page.locator("[data-lessons-badge]")
        expect(badge).to_be_visible()
        expect(badge).to_have_text("3")
        expect(page.locator("#admin-panel-settings [data-lessons]")).to_have_count(0)
        page.get_by_role("tab", name="Lessons").click()
        lessons = page.locator("[data-lessons]")
        expect(lessons).to_be_visible()
        long_row = lessons.locator("[data-lesson-row]").filter(has_text="wide screens")
        long_text = long_row.locator(".lesson-text")
        expect(long_text).to_have_text(long_lesson)
        assert "x" * 30 in long_text.inner_text()
        row = lessons.locator("[data-lesson-row]").filter(has_text="Keep tests focused")
        expect(row.locator(".lesson-text")).to_have_text("Keep tests focused")
        expect(row.locator(".lesson-meta")).to_contain_text("manual")
        expect(row.get_by_label("Lesson text")).to_be_hidden()
        row.get_by_role("button", name="Edit", exact=True).click()
        expect(row.locator(".lesson-edit")).to_be_visible()
        expect(row.get_by_label("Lesson text")).to_have_value("Keep tests focused")
        expect(row.get_by_label("Target step")).to_have_value("PR Review")
        expect(row.get_by_role("button", name="Promote", exact=True)).to_be_disabled()
        expect(row.get_by_role("button", name="Dismiss", exact=True)).to_be_disabled()
        expect(long_row.get_by_role("button", name="Edit", exact=True)).to_be_disabled()
        expect(long_row.get_by_role("button", name="Promote", exact=True)).to_be_disabled()
        expect(long_row.get_by_role("checkbox")).to_be_disabled()
        for width in (1280, 360):
            page.set_viewport_size(dict(width=width, height=800))
            expect(lessons.locator("[data-lesson-row]")).to_have_count(3)
            expect(row.locator(".lesson-edit")).to_be_visible()
            expect(long_text).to_be_visible()
            expect(long_text).to_have_text(long_lesson)
            expect(long_text).to_contain_text("x" * 30)
            fits(page)
        page.set_viewport_size(dict(width=1280, height=800))
        row.get_by_label("Lesson text").fill("Discard this")
        row.get_by_label("Target step").fill("Other step")
        row.get_by_role("button", name="Cancel", exact=True).click()
        expect(row.locator(".lesson-edit")).to_be_hidden()
        expect(long_row.get_by_role("button", name="Edit", exact=True)).to_be_enabled()
        expect(long_row.get_by_role("button", name="Promote", exact=True)).to_be_enabled()
        row.get_by_role("button", name="Edit", exact=True).click()
        expect(row.get_by_label("Lesson text")).to_have_value("Keep tests focused")
        expect(row.get_by_label("Target step")).to_have_value("PR Review")
        row.get_by_label("Lesson text").fill("Keep tests tight")
        row.get_by_label("Target step").fill("Implement")
        row.get_by_role("button", name="Save", exact=True).click()
        row = lessons.locator("[data-lesson-row]").filter(has_text="Keep tests tight")
        expect(row.locator(".lesson-text")).to_have_text("Keep tests tight")
        assert node.lessons()[0]["text"] == "Keep tests tight"
        assert node.lessons()[0]["target_step"] == "Implement"
        row.get_by_role("button", name="Promote", exact=True).click()
        link = lessons.locator('[data-lesson-issue="%s"]' % first["id"])
        expect(link).to_have_attribute("href", "https://test/55")
        assert node.lessons()[0]["status"] == "promoted" and len(calls) == 1
        expect(badge).to_have_text("2")
        dismiss_row = lessons.locator("[data-lesson-row]").filter(has_text="Dismiss this rule")
        dismiss_row.get_by_role("button", name="Dismiss", exact=True).click()
        expect(lessons.locator("[data-lesson-row]")).to_have_count(2)
        expect(badge).to_have_text("1")
        assert node.lessons()[1]["status"] == "dismissed"
        long_row.get_by_role("button", name="Dismiss", exact=True).click()
        expect(lessons.locator("[data-lesson-row]")).to_have_count(1)
        expect(badge).to_be_hidden()
        page.goto(origin + "/t/7")
        page.get_by_label("Lesson text").fill("Use explicit errors")
        page.get_by_role("button", name="Save lesson").click()
        expect(page.locator(".toast")).to_contain_text("Lesson saved")
        manual = [x for x in node.lessons() if x["text"] == "Use explicit errors"]
        assert manual and manual[0]["source"] == "manual" and manual[0]["ticket"] == 7
        for width in (1280, 360):
            page.set_viewport_size(dict(width=width, height=800))
            fits(page)
        assert not errors


def test_workflow_lessons_grouped_batch_and_repo_labels(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    node.sync()
    with node.store.lock(-6) as c:
        node.store.put(c, "settings", {"start_labels": {"both": ["bug", "teeny-tiny"]}})
    node._append_lessons(["Always parse YAML with the real parser in review tests"], 7, "review")
    node._append_lessons(["Parse YAML with the real parser in review tests"], 8, "review")
    node.create_lesson({"text": "Write concise commit messages"}, "alex")
    calls = []
    repo.create_issue = lambda title, body, labels, marker: calls.append((title, body, labels, marker)) or dict(
        number=88, html_url="https://test/88", title=title, body=body, labels=labels)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        page.goto(origin + "/admin")
        wait_admin_loaded(page)
        badge = page.locator("[data-lessons-badge]")
        expect(badge).to_be_visible()
        expect(badge).to_have_text("2")
        page.get_by_role("tab", name="Lessons").click()
        lessons = page.locator("[data-lessons]")
        grouped = lessons.locator("[data-lesson-row]").filter(has_text="YAML")
        expect(grouped.locator(".lesson-count")).to_have_text(" · ×2")
        label = lessons.get_by_label("Label", exact=True)
        expect(label).to_have_value("teeny-tiny")
        promote = lessons.get_by_role("button", name="Promote selected", exact=True)
        expect(promote).to_be_disabled()
        grouped.get_by_role("checkbox").check()
        lessons.locator("[data-lesson-row]").filter(has_text="concise").get_by_role("checkbox").check()
        expect(promote).to_be_enabled()
        for width in (1280, 360):
            page.set_viewport_size(dict(width=width, height=800))
            expect(grouped.locator(".lesson-text")).to_be_visible()
            label_box, promote_box = label.bounding_box(), promote.bounding_box()
            assert label_box and promote_box
            assert abs((label_box["y"] + label_box["height"] / 2) - (promote_box["y"] + promote_box["height"] / 2)) <= 6
            assert label_box["width"] < 220
            assert label_box["x"] + label_box["width"] <= promote_box["x"]
            caret = label.evaluate("""el => { const s = getComputedStyle(el);
                return { appearance: s.appearance, image: s.backgroundImage, paddingRight: parseFloat(s.paddingRight) }; }""")
            assert caret["appearance"] == "none" and caret["image"] != "none" and caret["paddingRight"] >= 30
            fits(page)
        promote.click()
        expect(page.locator(".toast")).to_contain_text("Lessons promoted")
        assert len(calls) == 1 and calls[0][2] == ["teeny-tiny"]
        assert "Always parse YAML" in calls[0][1] and "Write concise commit messages" in calls[0][1]
        assert len([x for x in node.lessons() if x["status"] == "promoted"]) == 2
        expect(badge).to_be_hidden()
    node.upsert_repo("org/secondary", labels=["sec-label"])
    node._append_lessons(["Keep secondary lessons tidy"], 9, "manual", repo="org/secondary")
    sec_calls = []
    class Sec:
        def create_issue(self, title, body, labels, marker):
            sec_calls.append(labels)
            return dict(number=99, html_url="https://sec/99", title=title, body=body, labels=labels)
    sec = Sec()
    node.host_for = lambda repo: (sec, sec, node.publisher)
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 360, errors)
        page.route("**/api/repos", lambda route: route.fulfill(status=500, body="{}"))
        page.goto(origin + "/admin")
        wait_admin_loaded(page)
        page.get_by_role("tab", name="Lessons").click()
        lessons = page.locator("[data-lessons]")
        secondary = lessons.locator("[data-lesson-row]").filter(has_text="secondary lessons")
        secondary.get_by_role("checkbox").check()
        expect(lessons.get_by_label("Label", exact=True)).to_be_hidden()
        expect(lessons.locator("[data-lesson-label-status]")).to_contain_text("Could not load repository labels")
        lessons.get_by_role("button", name="Promote selected", exact=True).click()
        expect(page.locator(".toast")).to_contain_text("Lessons promoted")
        assert sec_calls == [["sec-label"]]
        fits(page)
        assert not errors


def test_non_admin_readonly_config_and_decision_options(system, tmp_path, browser):
    (node, _), repo, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    (tmp_path / "team-logins").write_text("reader:viewer:sample\nwriter:member:sample")
    node.sync()
    save_ticket(node, 7, status="question", group="needs",
                question="Pick a strategy:\n1. **Use PostgreSQL (Recommended)**\n2. Use SQLite")
    errors = []
    with serve(node, pool, tmp_path) as origin:
        viewer = login(browser, origin, "reader", 1280, errors)
        cfg_btn = viewer.locator("[data-config-open]")
        expect(cfg_btn).to_be_visible()
        cfg_btn.click()
        expect(viewer).to_have_url(origin + "/config")
        expect(viewer.locator("[data-config-view]")).to_be_visible()
        expect(viewer.locator(".config-ro-banner")).to_contain_text("Read-only configuration")
        expect(viewer.locator("[data-config-repo]")).to_have_text("org/project")
        config = viewer.locator("[data-config-view]")
        expect(config.get_by_role("heading", name="Repository", exact=True)).to_be_visible()
        expect(config.get_by_role("heading", name=re.compile(r"^(Limits|Pull requests|Workflow)$"))).to_have_count(0)
        fits(viewer)
        viewer.goto(origin + "/t/7")
        expect(viewer.locator("[data-decision-options]")).to_have_count(0)
        member = login(browser, origin, "writer", 1280, errors)
        member.goto(origin + "/t/7")
        opts = member.locator("[data-decision-options]")
        expect(opts).to_be_visible()
        expect(opts.locator(".decision-opt")).to_have_count(2)
        expect(opts.locator(".decision-opt.is-recommended")).to_contain_text("Recommended")
        member.route("**/api/answer*", lambda r: r.fulfill(
            status=200, content_type="application/json", body='{"ok": true}'))
        with member.expect_request("**/api/answer*") as req:
            opts.locator('[data-decision-option="1"]').click()
        body = req.value.post_data or ""
        assert "1.+Use+PostgreSQL" in body or "1.%20Use%20PostgreSQL" in body
        assert not errors


def test_second_repo_ticket_ref(system, tmp_path, browser):
    (node, _), _, _, pool = system
    (tmp_path / "admin-login").write_text("alex:sample")
    now = int(time.time())
    big = 100000000000
    seed_tickets(node, [
        {"number": 314, "title": "Default ticket", "status": "queued", "updated_at": now},
        {"number": big, "title": "Curie ticket", "status": "queued", "updated_at": now + 1},
    ])
    save_ticket(node, 314, repo="org/project", issue_number=314)
    save_ticket(node, big, repo="curie-eng/curie", issue_number=6456,
                created_at=now - 100000, started_at=now - 10, updated_at=now + 1)
    errors = []
    with serve(node, pool, tmp_path) as origin:
        page = login(browser, origin, "alex", 1280, errors)
        expect(page.locator('.row[data-ticket="314"] .row-num')).to_have_text("#314")
        page.locator('.row[data-ticket="314"] a.row-link').click()
        expect(page.locator(".det-meta")).to_contain_text("#314")
        expect(page).to_have_title(re.compile(r"^#314 Default ticket"))
        row = page.locator(f'.row[data-ticket="{big}"]')
        expect(row.locator(".row-num")).to_have_text("curie#6456")
        expect(row.locator("a.row-link")).to_have_attribute("href", f"/t/{big}")
        row.locator("a.row-link").click()
        expect(page).to_have_url(origin + f"/t/{big}")
        expect(page.locator(".thread-title")).to_have_text("Curie ticket")
        expect(page.locator(".det-meta")).to_contain_text("curie#6456")
        expect(page).to_have_title(re.compile(r"^curie#6456 Curie ticket"))
        expect(page.locator("#sr-status")).to_contain_text("Ticket curie#6456 opened.")
        expect(page.locator("textarea.composer-input")).to_have_attribute(
            "placeholder", "Add something for curie#6456 when this finishes")
        queued = page.locator('.tracker-step[data-step="queued"]')
        expect(queued.locator(".tracker-label-line")).to_have_attribute("aria-label", "Queued")
        expect(queued.locator(".tracker-time")).to_have_text("")
        assert queued.locator(".tracker-time").get_attribute("data-live-since") is None

        page.keyboard.press("Control+k")
        combo = page.get_by_role("combobox")
        combo.fill("6456")
        expect(page.locator(".quick-item-num")).to_have_text("curie#6456")
        page.keyboard.press("Enter")
        expect(page).to_have_url(origin + f"/t/{big}")

        save_ticket(node, big, status="stopped", created_at=now - 100000, started_at=now - 10)
        page.reload()
        expect(page.locator(".thread-title")).to_have_text("Curie ticket")
        queued = page.locator('.tracker-step[data-step="queued"]')
        expect(queued.locator(".tracker-time")).to_have_text("")
        expect(queued.locator(".tracker-label-line")).to_have_attribute("aria-label", "Queued")
        expect(page.locator("textarea.composer-input")).to_have_attribute(
            "placeholder", "Add a note on curie#6456 and try again")

        seen = []

        def ok(route):
            seen.append((route.request.url, route.request.post_data))
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

        def fail(route):
            seen.append((route.request.url, route.request.post_data))
            route.fulfill(status=409, content_type="application/json",
                          body=json.dumps({"ok": False, "error": "Not now."}))

        def action_click(status, focus, pattern, expected_sr, **fields):
            save_ticket(node, big, status=status, **fields)
            page.reload()
            expect(page.locator(".thread-title")).to_have_text("Curie ticket")
            page.route(pattern, ok)
            with page.expect_response(pattern):
                page.locator(focus).click()
            page.unroute(pattern)
            expect(page.locator("#sr-status")).to_contain_text(expected_sr)

        action_click("queued", '.composer-send[aria-label="Stop"]', "**/api/stop?t=*", "Stopped curie#6456.")
        assert seen[-1][0].endswith(f"/api/stop?t={big}")
        action_click("stopped", f'[data-focus="retry-{big}"]', "**/api/retry?t=*", "Retry queued for curie#6456.")
        assert seen[-1][0].endswith(f"/api/retry?t={big}")

        save_ticket(node, big, status="pr_open", ci="failed", pr_number=9, pr_url="https://example.test/9",
                    head_sha="a" * 40, branch="curie-6456", mergeable=True, conflict=False)
        page.reload()
        page.get_by_role("tab", name="Tests").click()
        page.route(f"**/tickets/{big}/run-ci", ok)
        with page.expect_response(f"**/tickets/{big}/run-ci"):
            page.locator('[data-action="run-ci"]').click()
        page.unroute(f"**/tickets/{big}/run-ci")
        expect(page.locator("#sr-status")).to_contain_text("CI requested for curie#6456.")
        assert seen[-1][0].endswith(f"/tickets/{big}/run-ci")

        action_click("closed", f'[data-focus="reopen-{big}"]', "**/api/reopen?t=*", "Reopened curie#6456.")
        assert seen[-1][0].endswith(f"/api/reopen?t={big}")
        action_click("merging", f'[data-focus="merge-{big}"]', "**/api/merge/cancel?t=*",
                     "Merge cancelled for curie#6456.", head_sha="b" * 40)
        assert seen[-1][0].endswith(f"/api/merge/cancel?t={big}")
        assert parse_qs(seen[-1][1])["sha"] == ["b" * 40]

        action_click("pr_open", f'[data-focus="merge-{big}"]', "**/api/merge?t=*", "Merged curie#6456.",
                     ci="passed", pr_number=9, pr_url="https://example.test/9", head_sha="a" * 40,
                     branch="curie-6456", mergeable=True, conflict=False)
        assert seen[-1][0].endswith(f"/api/merge?t={big}")
        assert parse_qs(seen[-1][1])["sha"] == ["a" * 40]

        save_ticket(node, big, status="question")
        page.reload()
        ta = page.locator("textarea.composer-input")
        expect(ta).to_have_attribute("placeholder", "Answer curie#6456")
        ta.fill("Yes, proceed.")
        page.route("**/api/answer?t=*", ok)
        with page.expect_response("**/api/answer?t=*"):
            page.locator(".composer-send").click()
        page.unroute("**/api/answer?t=*")
        expect(page.locator("#sr-status")).to_contain_text("Answer sent for curie#6456.")
        assert seen[-1][0].endswith(f"/api/answer?t={big}")

        save_ticket(node, big, status="stopped")
        page.reload()
        ta = page.locator("textarea.composer-input")
        ta.fill("Try this.")
        page.route("**/api/message", ok)
        with page.expect_response("**/api/message"):
            page.locator(".composer-send").click()
        page.unroute("**/api/message")
        expect(page.locator("#sr-status")).to_contain_text("Message sent for curie#6456.")
        assert parse_qs(seen[-1][1])["number"] == [str(big)]

        save_ticket(node, big, status="queued")
        page.reload()
        page.route("**/api/stop?t=*", fail)
        with page.expect_response("**/api/stop?t=*"):
            page.locator('.composer-send[aria-label="Stop"]').click()
        page.unroute("**/api/stop?t=*")
        expect(page.locator("#toast")).to_contain_text("Could not stop curie#6456. Not now.")

        save_ticket(node, big, status="merging", head_sha="b" * 40)
        page.reload()
        page.route("**/api/merge/cancel?t=*", fail)
        with page.expect_response("**/api/merge/cancel?t=*"):
            page.locator(f'[data-focus="merge-{big}"]').click()
        page.unroute("**/api/merge/cancel?t=*")
        expect(page.locator("#toast")).to_contain_text("Could not cancel merge for curie#6456. Not now.")

        save_ticket(node, big, status="stopped")
        page.reload()
        page.locator("textarea.composer-input").fill("Will fail.")
        page.route("**/api/message", fail)
        with page.expect_response("**/api/message"):
            page.locator(".composer-send").click()
        page.unroute("**/api/message")
        expect(page.locator("#toast")).to_contain_text("Could not send message for curie#6456. Not now.")
        assert not errors
