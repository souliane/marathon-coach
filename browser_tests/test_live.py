"""An open page shows what changed elsewhere, without a reload, and never over what the athlete is doing."""
import re
import time

import pytest
from playwright.sync_api import expect

NEWS = "There is something new here"


@pytest.fixture
def opened(page):
    """Opens a tab, waits until it listens, and at the end makes sure that the page was never loaded again."""

    def open_tab(tab):
        with page.expect_response("**/api/events"):
            page.goto(f"/#{tab}")
        page.evaluate("window.same = true")
        return page

    yield open_tab
    assert page.evaluate("window.same")


@pytest.fixture
def plan(server, opened):
    """The Plan tab with a plan waiting for an answer."""
    if not server.waiting_plan():
        server.finished("/coach/weekly")
    page = opened("plan")
    expect(page.get_by_role("button", name="Approve & send to watch")).to_be_visible()
    return page


def tell(server, note):
    server.elsewhere.post("/feedback", json={"note": note}).raise_for_status()


def mark(page, selector="#proposals-out"):
    page.evaluate("selector => { document.querySelector(selector).firstElementChild.dataset.kept = '1' }", selector)
    return page.locator(f"{selector} > [data-kept]")


def test_today_shows_feedback_given_elsewhere_while_a_question_is_typed(server, opened):
    page = opened("today")
    question = page.locator("#f-question")
    question.fill("Should I run tom")
    place = question.bounding_box()["y"]
    tell(server, "heavy legs")
    expect(page.locator("#feedback-out")).to_contain_text("heavy legs")
    expect(question).to_be_focused()
    expect(question).to_have_value("Should I run tom")
    assert abs(question.bounding_box()["y"] - place) < 3


def test_a_half_filled_feedback_form_stays(server, opened):
    page = opened("today")
    page.locator("#f-note").fill("half filled")
    page.locator("#f-about").select_option(index=page.locator("#f-about option").count() - 1)
    about = page.locator("#f-about").input_value()
    tell(server, "from the phone")
    expect(page.locator("#feedback-out")).to_contain_text("from the phone")
    expect(page.locator("#f-note")).to_have_value("half filled")
    expect(page.locator("#f-about")).to_have_value(about)


def test_a_question_asked_here_clears_the_box_and_one_from_elsewhere_does_not(server, opened):
    page = opened("today")
    page.locator("#f-question").fill("Is it fine?")
    page.get_by_role("button", name="Ask", exact=True).click()
    expect(page.locator("#asked-out")).to_contain_text("Is it fine?")
    expect(page.locator("#f-question")).to_have_value("")
    page.locator("#f-question").fill("My own words")
    server.finished("/coach/ask", question="From the phone")
    expect(page.locator("#asked-out")).to_contain_text("From the phone")
    expect(page.locator("#f-question")).to_have_value("My own words")


def test_a_plan_made_elsewhere_is_announced_and_shown(server, plan):
    before = mark(plan)
    server.elsewhere.post("/coach/weekly").raise_for_status()
    expect(plan.locator("#wait-weekly")).to_be_visible()
    expect(before).to_have_count(0)
    expect(plan.locator("#wait-weekly")).to_be_hidden()
    expect(plan.locator(".ac-toasts")).to_contain_text("The new plan is ready.")
    expect(plan.locator("#btn-weekly")).to_be_enabled()


def test_a_tab_that_did_not_change_is_not_drawn_again(server, plan):
    before = mark(plan)
    with plan.expect_response("**/api/proposals?kind=weekly"):  # it looks
        tell(server, "nothing about the plan")
    plan.wait_for_timeout(500)
    expect(before).to_have_count(1)


@pytest.mark.parametrize("kind", ["typed answer", "unticked day"])
def test_a_new_plan_waits_for_what_the_athlete_is_doing(server, plan, kind):
    before, answer, keep = mark(plan), plan.locator("#proposals-out textarea").first, plan.get_by_role("checkbox", name=re.compile("^Keep")).first
    answer.fill("They felt fine") if kind == "typed answer" else keep.uncheck()
    server.finished("/coach/weekly")
    expect(plan.locator(".ac-toasts")).to_contain_text(NEWS)
    expect(before).to_have_count(1)
    if kind == "typed answer":
        expect(answer).to_have_value("They felt fine")
        answer.fill("")
        answer.blur()
    else:
        expect(keep).not_to_be_checked()
        keep.check()
    expect(before).to_have_count(0)


def test_an_open_dialog_stays_and_the_change_shows_after_it(server, plan):
    plan.locator("#btn-weekly").click()
    expect(plan.locator("dialog[open]")).to_be_visible()
    with plan.expect_response("**/api/proposals?kind=weekly"):
        server.elsewhere.post(f"/proposals/{server.waiting_plan()}/reject", json={"answers": []}).raise_for_status()
    plan.wait_for_timeout(500)
    expect(plan.locator("dialog[open]")).to_be_visible()
    expect(plan.get_by_role("button", name="Approve & send to watch")).to_have_count(1)
    plan.keyboard.press("Escape")
    expect(plan.get_by_role("button", name="Approve & send to watch")).to_have_count(0)


def test_the_plan_of_the_schedule_shows_and_open_groups_stay_open(server, plan):
    server.elsewhere.post(f"/proposals/{server.waiting_plan()}/reject", json={"answers": []}).raise_for_status()
    expect(plan.get_by_role("button", name="Approve & send to watch")).to_have_count(0)
    plan.locator("#earlier-plans > summary").click()
    server.elsewhere.get(f"{server.url}/test/monday-morning").raise_for_status()
    expect(plan.get_by_role("button", name="Approve & send to watch")).to_be_visible()
    expect(plan.locator("#earlier-plans")).to_have_attribute("open", "")


def test_settings_follow_other_devices_but_keep_unsaved_edits(server, opened):
    page = opened("settings")
    goal = page.locator("[name=half_goal]")
    server.elsewhere.put("/settings", json={"half_goal": "1:40"}).raise_for_status()
    expect(goal).to_have_value("1:40")
    goal.fill("1:39")
    server.elsewhere.put("/settings", json={"half_goal": "1:38"}).raise_for_status()
    expect(page.locator(".ac-toasts")).to_contain_text(NEWS)
    expect(goal).to_have_value("1:39")
    page.locator("#btn-save-settings").click()
    expect(page.locator(".ac-toasts")).to_contain_text("Saved")
    assert server.elsewhere.get("/settings").json()["half_goal"] == "1:39"


def test_the_watch_shows_a_plan_approved_elsewhere(server, opened):
    if not server.waiting_plan():
        server.finished("/coach/weekly")
    page = opened("watch")
    server.elsewhere.post(f"/proposals/{server.waiting_plan()}/approve").raise_for_status()
    expect(page.locator("#watch-out")).to_contain_text("Long run")


def streams(server):
    return server.elsewhere.get(f"{server.url}/test/streams").json()


def test_a_page_in_the_background_holds_no_stream_and_catches_up(server, opened):
    page = opened("today")
    until(lambda: streams(server) == 1)  # the page of the test before may still be closing
    page.evaluate("hide(true)")
    until(lambda: streams(server) == 0)
    tell(server, "while you were away")
    page.wait_for_timeout(1000)
    expect(page.locator("#feedback-out")).not_to_contain_text("while you were away")
    page.evaluate("hide(false)")
    expect(page.locator("#feedback-out")).to_contain_text("while you were away")


def test_the_server_stops_with_a_page_open_and_the_page_finds_back(server, opened):
    page = opened("today")
    began = time.monotonic()
    server.stop()
    assert time.monotonic() - began < 10
    server.start()
    tell(server, "after the restart")
    expect(page.locator("#feedback-out")).to_contain_text("after the restart", timeout=40_000)
    page.goto("about:blank")
    until(lambda: streams(server) == 0)
    page.goto("/")
    page.evaluate("window.same = true")


def until(true, seconds=15):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end
        time.sleep(0.1)
