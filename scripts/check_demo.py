"""Run the static demo in local Chrome with Playwright installed."""

import re
from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright

DEMO = Path(__file__).resolve().parents[1] / "site" / "index.html"


def check_cleanup(page: Page) -> None:
    audio_requests = []
    page.on("request", lambda req: audio_requests.append(req.url) if req.resource_type == "media" else None)
    page.goto(DEMO.as_uri())
    player = page.locator("#player")
    player.evaluate("audio => audio.muted = true")
    assert not audio_requests, "Opening the demo should not load any audio"
    files = page.locator("#files li")
    titles = files.locator(".sampleName")
    playlist = [
        "Move With Me",
        "Stay for the Rhythm",
        "Recording 07",
        "Move With Me (1)",
        "Stay in Motion",
        "Party favorite",
    ]
    expect(titles).to_have_text(playlist)
    page.get_by_role("button", name="Find repeats").click()
    expect(page.locator("#copyTitle")).to_have_text("One song, four times")
    expect(titles).to_have_text(playlist)
    expect(files.locator("strong")).to_have_text(["Just a part", "Same part twice", "Just a part", "Full song"])
    expect(files.filter(has_text="Party favorite")).to_contain_text("Full song")
    page.get_by_role("button", name="How it works").click()
    expect(page.locator("#matchCounts")).to_contain_text("plays the same 92 seconds twice")
    page.keyboard.press("Escape")
    remove = page.get_by_role("button", name="Remove 3 repeats")
    remove.click()
    expect(titles).to_have_text(["Move With Me", "Stay for the Rhythm", "Stay in Motion"])
    expect(files.locator(".fileTime")).to_have_text(["3:03", "3:01", "3:14"])
    page.get_by_role("button", name="Undo").click()
    expect(titles).to_have_text(playlist)
    remove.click()
    assert not audio_requests, "Cleaning up a playlist should not load any audio"
    expect(page.locator("#crate")).to_be_hidden()
    cover = page.locator(".pressing")
    for track, slug in enumerate(["move-with-me", "stay-for-the-rhythm", "stay-in-motion"]):
        files.nth(track).locator(".cover").click()
        page.wait_for_function(
            "slug => player.src.endsWith(slug + '.mp3') && !player.paused && player.currentTime > 0", arg=slug
        )
        expect(files.nth(track).get_by_role("button")).to_have_accessible_name(re.compile("^Pause "))
        expect(cover.locator(".cover")).to_have_class(re.compile(slug))
        expect(page.locator("#copyTitle")).to_have_text("No more repeats")
        cover.click()
        page.wait_for_function("player.paused")
    files.first.get_by_role("button").press("Enter")
    page.wait_for_function("!player.paused && player.currentTime > 0")
    page.get_by_role("button", name="Open player").click()
    expect(page.locator("#recording")).to_contain_text("Move With Me")
    expect(page.locator("#crate")).to_be_visible()
    assert not player.evaluate("audio => audio.paused")
    page.get_by_role("link", name="Clean up").click()
    expect(files).to_have_count(3)
    page.wait_for_function("player.paused")
    page.get_by_role("button", name="Undo").focus()
    page.keyboard.press("x")
    expect(page.locator("#reviewed")).to_have_text("0 of 3 reviewed")
    page.get_by_role("link", name="Player", exact=True).click()
    expect(page.locator("#playMatch")).to_be_visible()


def check_versions(page: Page) -> None:
    page.goto(DEMO.as_uri())
    player = page.locator("#player")
    player.evaluate("audio => audio.muted = true")
    cover = page.locator(".pressing")
    cover.click()
    page.wait_for_function("!player.paused && player.currentTime > 0 && player.currentTime < 3")
    cover.click()
    rows = page.locator("#files button")
    for index in (0, 3, 2):
        rows.nth(index).click()
        page.wait_for_function("!player.paused && player.currentTime > 44 && player.currentTime < 47")
        rows.nth(index).click()
        page.wait_for_function("player.paused")
        cover.click()
        page.wait_for_function("!player.paused")
        if index == 2:
            player.evaluate("audio => audio.currentTime = 135.7")
            page.wait_for_function("!player.paused && player.currentTime > 44 && player.currentTime < 47")
        player.evaluate("audio => audio.currentTime = 135.7")
        page.wait_for_function("player.paused && Math.abs(player.currentTime - 136) < 0.15")
    rows.nth(2).click()
    page.wait_for_function("!player.paused && player.currentTime > 44 && player.currentTime < 47")
    page.get_by_role("button", name="Find repeats").click()
    page.get_by_role("button", name="Remove 3 repeats").click()
    page.wait_for_function("player.paused")
    expect(page.locator("#playerError")).to_be_hidden()


def check_deck(page: Page) -> None:
    player = page.locator("#player")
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
    page.get_by_role("link", name="Clean up").click()
    page.locator("#files button").last.click()
    page.wait_for_function("!player.paused && player.src.endsWith('stay-in-motion.mp3')")
    page.get_by_role("button", name="Resume tagging").click()
    expect(page.locator("#recording")).to_contain_text("Move With Me")
    expect(page.locator('[data-e="8"]')).to_have_attribute("aria-pressed", "true")
    page.locator('[data-v="save"]').click()
    expect(page.locator("#triagePanel")).to_contain_text("Tagging complete")


def check_walkthrough(page: Page) -> None:
    page.locator('[data-step="1"]').click()
    page.locator('[data-cand="b"]').click()
    expect(page.locator(".verdict")).to_contain_text("rejected")
    expect(page.locator("#stepPanel")).to_contain_text("plays the same song twice")
    page.get_by_text("See the technical checks").click()
    expect(page.locator("#stepPanel .facts")).to_be_visible()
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
            page.set_default_timeout(6000)
            check_cleanup(page)
            check_deck(page)
            check_walkthrough(page)
            check_versions(page)
            page.goto(DEMO.as_uri() + "?mismatch")
            page.evaluate("RBFingerprints.loop = RBFingerprints.full")
            page.get_by_role("button", name="Find repeats").click()
            expect(page.locator("#copyStory")).to_contain_text("Your playlist is unchanged")
            expect(page.locator("#keepFull")).to_be_hidden()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            assert not errors, errors
            print(f"Passed at {width}px")
            page.close()
        browser.close()
