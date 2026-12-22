"""What the Plan tab shows of a plan."""
from playwright.sync_api import expect

from browser_tests.test_live import opened, plan  # noqa: F401  (fixtures)


BY_HAND = "open Training & Planning → Workouts in the Garmin Connect app, choose it and tap Send to Device (it may be just a symbol)."


def test_each_workout_shows_when_it_starts_before_and_after_the_ok(server, plan):
    names = ("Easy run", "Tempo run", "Long run", "Strength")
    for name in names:
        expect(plan.locator("#proposals-out .day-row", has_text=f" · 07:30 · {name}")).to_have_count(1)
    expect(plan.locator("#proposals-out .day-row.is-rest").first).not_to_contain_text("07:30")
    server.elsewhere.post(f"/proposals/{server.waiting_plan()}/approve").raise_for_status()
    for name in names:
        expect(plan.locator("#this-week-plan")).to_contain_text(f" · 07:30 · {name}")


def test_sending_a_plan_says_how_it_gets_onto_the_watch(server, page):
    server.elsewhere.get(f"{server.url}/test/empty-watch").raise_for_status()
    if not server.waiting_plan():
        server.finished("/coach/weekly")
    page.goto("/#plan")
    page.get_by_role("button", name="Approve & send to watch").click()
    preview = page.locator("dialog[open]")
    expect(preview).to_contain_text("passes them on to Garmin Connect for your watch")
    preview.get_by_role("button", name="Send to watch").click()
    expect(page.locator(".ac-toasts")).to_contain_text("Sent 4 workouts to intervals.icu for Garmin Connect. Not on the watch after a sync? Send from the Garmin Connect app.")
    expect(page.locator("#this-week-plan")).to_contain_text(BY_HAND)
    page.goto("/#watch")
    expect(page.locator("#watch-out")).to_contain_text("Long run")
    expect(page.locator("#watch-sync-note")).to_contain_text(BY_HAND)
