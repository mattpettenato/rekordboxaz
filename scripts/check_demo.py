"""Run the static demo in local Chrome with Playwright installed."""

from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright

DEMO = Path(__file__).resolve().parents[1] / "site" / "index.html"


def check_deck(page: Page) -> None:
    audio_requests = []
    page.on("request", lambda req: audio_requests.append(req.url) if req.resource_type == "media" else None)
    page.goto(DEMO.as_uri())
    player = page.locator("#player")
    player.evaluate("audio => audio.muted = true")
    assert not audio_requests, "Opening the demo should not load any audio"
    for start in (44, 29, 45):
        page.get_by_role("button", name="Play match").click()
        page.wait_for_function(
            "start => !player.paused && player.currentTime > start && player.readyState >= 2", arg=start
        )
        assert start <= player.evaluate("audio => audio.currentTime") < start + 3
        end = start + 92
        player.evaluate("(audio, end) => audio.currentTime = end - 0.5", end)
        page.wait_for_function("() => player.paused")
        assert abs(player.evaluate("audio => audio.currentTime") - end) < 0.15
        page.get_by_role("button", name="Next track").click()

    page.locator("#playMatch").click()
    page.locator("#seek").click()
    expect(page.locator("#playMatch")).to_have_attribute("aria-pressed", "false")
    page.locator('[data-v="keep"]').click()
    page.keyboard.press("x")
    page.keyboard.press("u")
    page.locator('[data-v="vibe"]').click()
    page.locator('[data-e="8"]').click()
    page.locator('[data-v="save"]').click()
    expect(page.locator("#triagePanel")).to_contain_text("Tagging complete")


def check_walkthrough(page: Page) -> None:
    page.locator('[data-step="1"]').click()
    page.locator('[data-cand="b"]').click()
    expect(page.locator(".verdict")).to_contain_text("rejected")
    page.locator('[data-cand="a"]').click()
    page.locator('[data-step="2"]').click()
    page.locator("#doSwap").click()
    page.locator('[data-step="3"]').click()
    page.locator("#doRestore").click()
    expect(page.locator("#stepPanel")).to_contain_text("Restored")
    page.locator('[data-step="4"]').click()
    expect(page.locator("#stepPanel")).to_contain_text("DJ_PLAYLISTS")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", args=["--mute-audio"])
        for width in (375, 1280):
            errors = []
            page = browser.new_page(viewport={"width": width, "height": 840}, reduced_motion="reduce")
            page.on("pageerror", errors.append)
            check_deck(page)
            check_walkthrough(page)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            assert not errors, errors
            print(f"Passed at {width}px")
            page.close()
        browser.close()
