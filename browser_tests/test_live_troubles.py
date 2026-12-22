"""An open page finds back after trouble, and keeps what the athlete chose or typed meanwhile."""
import re

import pytest
from playwright.sync_api import expect

from browser_tests.test_live import NEWS, mark, opened, plan, tell  # noqa: F401  (fixtures)

APPROVE = {"role": "button", "name": "Approve & send to watch"}


def refuse(route):
    route.fulfill(status=502, json={"detail": "No answer just now."})


def hold_first(page, address):
    """The first request to this address waits (`held[0].continue_()` lets it go), the later ones pass."""
    held = []

    def each(route):
        held.append(route)
        if len(held) > 1:
            route.continue_()

    page.route(address, each)
    return held


def reject(server):
    server.elsewhere.post(f"/proposals/{server.waiting_plan()}/reject", json={"answers": []}).raise_for_status()


def test_sending_answers_to_the_coach_is_not_news(plan):
    plan.locator("#proposals-out textarea").first.fill("They felt fine")
    before = mark(plan)
    plan.get_by_role("button", name="Send my answers to the coach").click()
    said = []
    plan.expose_function("said", said.append)
    plan.evaluate("new MutationObserver(() => said(document.querySelector('.ac-toasts')?.innerText ?? '')).observe(document.body, {childList: true, subtree: true})")
    expect(before).to_have_count(0)
    expect(plan.locator(".ac-toasts")).to_contain_text("The new plan is ready.")
    plan.wait_for_timeout(1500)
    assert not [text for text in said if NEWS in text]


def test_a_page_opened_without_an_answer_fills_itself_later(page):
    page.route("**/api/**", refuse)
    page.goto("/")
    expect(page.locator(".ac-toasts")).to_contain_text("No answer just now.")
    page.unroute("**/api/**")
    expect(page.locator("#body-out")).to_contain_text("Running per week", timeout=30_000)


def test_one_failed_read_is_tried_again(server, opened):
    page = opened("today")
    page.route("**/api/dashboard", refuse, times=1)
    tell(server, "told once only")
    expect(page.locator("#feedback-out")).to_contain_text("told once only")


def test_a_tab_opened_during_a_failed_read_is_drawn_later(server, plan):
    plan.goto("/#today")
    expect(plan.locator("#today")).to_be_visible()
    reject(server)
    plan.wait_for_timeout(1500)
    plan.route("**/api/proposals?kind=weekly", refuse, times=1)
    plan.goto("/#plan")
    expect(plan.locator(".ac-toasts")).to_contain_text("No answer just now.")
    expect(plan.get_by_role(**APPROVE)).to_have_count(0)


def test_zones_changed_elsewhere_reach_the_plan(server, plan):
    expect(plan.locator("#proposals-out .day-row").first).not_to_contain_text("bpm")
    server.elsewhere.put("/settings", json={"zones": "easy 120-140, hard 155-170"}).raise_for_status()
    expect(plan.locator("#proposals-out")).to_contain_text("120–140 bpm")


def test_the_watch_tab_recovers_from_an_error(server, opened):
    page = opened("watch")
    expect(page.locator("#watch-out")).not_to_be_empty()
    page.goto("/#today")
    page.route("**/api/watch", refuse)
    page.goto("/#watch")
    expect(page.locator("#watch-out")).to_contain_text("No answer just now.")
    page.unroute("**/api/watch")
    tell(server, "something else")
    expect(page.locator("#watch-out")).not_to_contain_text("No answer just now.")


def test_the_run_chosen_for_feedback_stays_until_it_is_saved(server, opened):
    page = opened("today")
    about = page.locator("#f-about")
    latest = about.input_value()
    about.select_option(index=2)
    chosen = about.input_value()
    tell(server, "about another run")
    expect(page.locator("#feedback-out")).to_contain_text("about another run")
    expect(about).to_have_value(chosen)
    page.locator("#f-note").fill("mine")
    page.locator("#btn-feedback").click()
    expect(page.locator("#feedback-out")).to_contain_text("mine")
    expect(about).to_have_value(latest)
    assert {f["note"]: f["date"] for f in server.elsewhere.get("/dashboard").json()["feedback"]}["mine"] == chosen


def test_the_next_question_typed_while_the_coach_answers_stays(server, opened):
    page = opened("today")
    page.locator("#f-question").fill("The first question")
    page.get_by_role("button", name="Ask", exact=True).click()
    expect(page.locator("#wait-ask")).to_be_visible()
    page.locator("#f-question").fill("The next question")
    expect(page.locator("#asked-out")).to_contain_text("The first question")
    expect(page.locator("#f-question")).to_have_value("The next question")


def test_a_page_opened_during_a_run_from_elsewhere_keeps_what_is_typed(server, opened):
    server.elsewhere.post("/coach/ask", json={"question": "Asked before you came"}).raise_for_status()
    page = opened("today")
    page.locator("#f-question").fill("My own words")
    expect(page.locator("#asked-out")).to_contain_text("Asked before you came")
    expect(page.locator("#wait-ask")).to_be_hidden()
    expect(page.locator("#f-question")).to_have_value("My own words")


def test_saving_settings_keeps_what_another_device_changed(server, opened):
    page = opened("settings")
    page.locator("[name=weekly_km]").fill("55")
    server.elsewhere.put("/settings", json={"half_goal": "1:33"}).raise_for_status()
    expect(page.locator(".ac-toasts")).to_contain_text(NEWS)
    page.locator("#btn-save-settings").click()
    expect(page.locator("[name=half_goal]")).to_have_value("1:33")
    settings = server.elsewhere.get("/settings").json()
    assert (settings["weekly_km"], settings["half_goal"]) == ("55", "1:33")
    page.locator("[name=weekly_km]").fill("40")
    page.locator("#btn-save-settings").click()
    expect(page.locator(".ac-toasts")).to_contain_text("Saved")
    assert server.elsewhere.get("/settings").json()["weekly_km"] == "40"


def test_a_connection_gone_silent_is_replaced(server, page):
    page.clock.install()
    with page.expect_response("**/api/events"):
        page.goto("/")
    expect(page.locator("#feedback-out")).to_be_attached()
    page.wait_for_timeout(1000)
    page.evaluate("silence()")
    tell(server, "said into the silence")
    page.wait_for_timeout(2000)
    expect(page.locator("#feedback-out")).not_to_contain_text("said into the silence")
    page.clock.fast_forward(41_000)
    expect(page.locator("#feedback-out")).to_contain_text("said into the silence")


def test_a_reason_for_a_day_that_is_kept_again_holds_nothing_back(server, plan):
    keep = plan.get_by_role("checkbox", name=re.compile("^Keep")).first
    keep.uncheck()
    plan.locator("#proposals-out .day-row [type=text]:visible").fill("Too much")
    keep.check()
    before = mark(plan)
    server.finished("/coach/weekly")
    expect(before).to_have_count(0)


def test_open_facts_and_the_focus_stay(server, opened):
    def add(name):
        server.elsewhere.post("/docs", data={"kind": "book", "name": name, "text": "Easy runs stay below 140 beats."}).raise_for_status()

    add("First book")
    page = opened("library")
    page.get_by_role("button", name="Show facts").click()
    expect(page.locator("#documents-out")).to_contain_text("below 140 beats")
    add("Second book")
    expect(page.locator("#documents-out")).to_contain_text("Second book")
    expect(page.locator("#documents-out")).to_contain_text("below 140 beats")
    expect(page.get_by_role("button", name="Hide facts")).to_be_focused()


def test_the_facts_of_a_deleted_document_are_gone(server, opened):
    page = opened("library")
    cards = page.locator("#documents-out")
    while page.get_by_role("button", name="Delete").count():  # what the tests before this one left
        server.elsewhere.delete(f"/docs/{server.elsewhere.get('/docs').json()[0]['id']}").raise_for_status()
        page.wait_for_timeout(700)
    for name in ("Old book", "New book"):
        server.elsewhere.post("/docs", data={"kind": "book", "name": name, "text": "Easy runs stay below 140 beats."}).raise_for_status()
        expect(cards).to_contain_text(name)
        expect(page.get_by_role("button", name="Show facts")).to_be_visible()
        page.get_by_role("button", name="Show facts").click()
        expect(cards).to_contain_text("below 140 beats")
        server.elsewhere.delete(f"/docs/{server.elsewhere.get('/docs').json()[0]['id']}").raise_for_status()
        expect(cards).not_to_contain_text(name)


def test_a_read_that_never_answers_is_given_up(server, page):
    page.add_init_script("const real = AbortSignal.timeout.bind(AbortSignal); AbortSignal.timeout = ms => real(ms / 20)")
    with page.expect_response("**/api/events"):
        page.goto("/")
    expect(page.locator("#feedback-out")).to_be_attached()
    page.wait_for_timeout(1000)
    held = hold_first(page, "**/api/dashboard")
    tell(server, "asked into the void")
    page.wait_for_timeout(1500)
    assert len(held) == 1
    expect(page.locator("#feedback-out")).not_to_contain_text("asked into the void")
    expect(page.locator("#feedback-out")).to_contain_text("asked into the void")
    assert len(held) > 1


def test_opening_a_page_reads_each_thing_once(page):
    reads = []
    page.on("request", lambda request: reads.append(request.url.partition("/api")[2]))
    for tab in ("today", "plan", "watch", "library", "settings"):
        page.goto("about:blank")
        reads.clear()
        with page.expect_response("**/api/events"):
            page.goto(f"/#{tab}")
        page.wait_for_timeout(1500)
        shown = [path for path in reads if path and path != "/setup"]  # a small one, which opening and the tab both ask
        assert len(shown) > 2 and sorted(set(shown)) == sorted(shown)


def test_a_tab_opened_while_another_is_being_refreshed_is_filled(server, opened):
    page = opened("watch")
    expect(page.locator("#watch-out")).not_to_be_empty()
    page.wait_for_timeout(1000)
    held = hold_first(page, "**/api/watch")
    with page.expect_request("**/api/watch"):
        tell(server, "a change while on the watch tab")
    page.route("**/api/docs", refuse, times=1)
    page.goto("/#library")
    expect(page.locator(".ac-toasts")).to_contain_text("No answer just now.")
    expect(page.locator("#documents-out")).to_be_empty()
    held[0].continue_()
    expect(page.locator("#documents-out")).not_to_be_empty()


def test_news_after_another_change_that_only_waits_is_announced(server, plan):
    plan.locator("#proposals-out textarea").first.fill("They felt fine")
    with plan.expect_response("**/api/proposals?kind=weekly"):
        server.elsewhere.put("/settings", json={"zones": "easy 121-141"}).raise_for_status()
    plan.wait_for_timeout(1500)
    assert not plan.locator(".ac-toasts").count() or NEWS not in plan.locator(".ac-toasts").inner_text()
    reject(server)
    expect(plan.locator(".ac-toasts")).to_contain_text(NEWS)
