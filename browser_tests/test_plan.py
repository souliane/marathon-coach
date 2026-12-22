"""What the Plan tab shows of a plan."""
from playwright.sync_api import expect

from browser_tests.test_live import opened, plan  # noqa: F401  (fixtures)


def test_each_workout_shows_when_it_starts_before_and_after_the_ok(server, plan):
    names = ("Easy run", "Tempo run", "Long run", "Strength")
    for name in names:
        expect(plan.locator("#proposals-out .day-row", has_text=f" · 07:30 · {name}")).to_have_count(1)
    expect(plan.locator("#proposals-out .day-row.is-rest").first).not_to_contain_text("07:30")
    server.elsewhere.post(f"/proposals/{server.waiting_plan()}/approve").raise_for_status()
    for name in names:
        expect(plan.locator("#this-week-plan")).to_contain_text(f" · 07:30 · {name}")
