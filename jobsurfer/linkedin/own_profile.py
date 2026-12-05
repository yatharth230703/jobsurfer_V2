"""Read the user's own LinkedIn profile into HOME/knowledge/linkedin.txt, which the candidate record is built from.

Runs as part of `jobsurfer profile --knowledge`. Read-only: it opens the profile and its "show all" pages and scrolls.
"""


import re

from jobsurfer import HOME, PROFILE, env

OUT = HOME / "knowledge" / "linkedin.txt"
ALWAYS = ["experience", "education", "skills"]
# "show all" page -> the heading its section has on the main profile page
DETAILS = {"experience": "Experience", "education": "Education", "skills": "Skills",
           "certifications": "Licenses & certifications", "projects": "Projects", "publications": "Publications",
           "honors": "Honors & awards", "organizations": "Organizations", "volunteering-experiences": "Volunteering",
           "courses": "Courses", "languages": "Languages"}
STOP = {"People you may know", "You might like", "Who your viewers also viewed", "People also viewed",
        "More profiles for you", "Explore Premium profiles", "Pages for you", "Accessibility", "Select language"}
HEADINGS = STOP | set(DETAILS.values()) | {"About", "Activity", "Featured", "Services", "Recommendations", "Interests",
                                           "Causes", "Test scores", "Patents"}


def section(text, heading):
    """The lines under the first line equal to heading, up to the next section."""
    lines = [l.strip() for l in text.splitlines()]
    if heading not in lines:
        return ""
    body = []
    for line in lines[lines.index(heading) + 1:]:
        if line in HEADINGS:
            break
        body.append(line)
    return "\n".join(body).strip()


def trim(text):
    """A "show all" page without the suggestions and footer after the content."""
    out = []
    for line in (l.strip() for l in text.splitlines()):
        if line in STOP:
            break
        out.append(line)
    while out and out[-1] in ("", "About"):  # the footer starts "About / Accessibility"
        out.pop()
    return "\n".join(l for l in out if l)


def detail_pages(links):
    found = [m[1] for m in (re.search(r"/details/([a-z-]+)", h) for h in links) if m and m[1] in DETAILS]
    return list(dict.fromkeys(ALWAYS + found))


def compose(main, pages):
    """Name, headline, About and any section without its own page from the main page, then each "show all" page.
    Activity (posts) and suggestions are left out."""
    parts = ["\n".join([l.strip() for l in main.splitlines() if l.strip()][:2])]
    visited = {DETAILS[k] for k in pages}
    for heading in ["About", "Test scores", "Patents", *DETAILS.values()]:
        body = "" if heading in visited else section(main, heading)
        if body:
            parts.append(f"{heading}\n{body}")
    return "\n\n".join(parts + [trim(t) for t in pages.values()])


def is_profile(url):
    """A real profile address, not /in/me/ before LinkedIn has redirected it."""
    return bool(re.search(r"/in/(?!me(/|$|\?))[^/?#]+", url))


def read(page):
    """The profile as text; page is a logged-in LinkedIn tab."""
    from jobsurfer.linkedin import send_request as sr

    def open_(url):
        page.goto(url, wait_until="domcontentloaded")
        sr.pause(3, 6)
        sr.check_session(page)

    def scroll():
        """Scroll until the page stops growing (the lists load as you go)."""
        size, same = 0, 0
        for _ in range(30):
            sr.move_to(page, *[v * 0.5 for v in page.evaluate("[innerWidth, innerHeight]")])
            page.mouse.wheel(0, 900)
            sr.pause(0.6, 1.8)
            now = len(page.locator("main").first.inner_text())
            same = same + 1 if now == size else 0
            size = now
            if same >= 3:
                break
        return page.locator("main").first.inner_text()

    open_("https://www.linkedin.com/in/me/")
    page.wait_for_url(is_profile, timeout=30000)  # the redirect to your own address can take a while
    sr.pause(3, 5)
    base = page.url.split("?")[0].rstrip("/")
    main = scroll()
    links = page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => a.getAttribute('href'))")
    pages = {}
    for kind in detail_pages(links):
        open_(f"{base}/details/{kind}/")
        pages[kind] = scroll()
    return compose(main, pages)


def refresh():
    """Save the profile text to OUT. Any problem is reported and the record is built without it (or from the last copy)."""
    if not env("CHROME_PROFILE"):
        return print("Chrome isn't set up (`jobsurfer init`), so your LinkedIn profile wasn't read.")
    from jobsurfer.cli import running_on
    if busy := running_on("linkedin"):
        return print(f"{busy[0]} is using the LinkedIn browser, so your profile wasn't read this time.")
    try:
        from playwright.sync_api import sync_playwright
        from jobsurfer.linkedin import send_request as sr
        print("Reading your LinkedIn profile (a Chrome window opens; it only looks)...")
        sr.prepare_profile(PROFILE)
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                str(sr.LOCAL_DATA), channel="chrome", headless=False,
                args=[f"--profile-directory={PROFILE}"], no_viewport=True, ignore_default_args=["--use-mock-keychain"])
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded")
            if any(k in page.url for k in ("/login", "/authwall", "/uas/", "/checkpoint/")):
                sr.wait_for_login("LinkedIn")
            text = read(page)
            ctx.close()
    except (Exception, SystemExit) as e:
        return print(f"Couldn't read your LinkedIn profile ({str(e)[:150]}); building the record without a new copy.")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"Saved {OUT} ({len(text)} characters).")


def selftest():
    main = ("Asha Rao\nData Engineer @ Acme\nIndia\n500+ connections\nAbout\n\nI build pipelines.\nActivity\nA post about Rust\n"
            "Experience\nDev\nPublications\nA paper\nPeople you may know\nSomeone Else\nAbout\nAccessibility\n")
    assert section(main, "About") == "I build pipelines."
    assert section(main, "Publications") == "A paper" and section(main, "Honors & awards") == ""
    assert trim("Experience\nDev\n\nPeople also viewed\nStranger") == "Experience\nDev"
    assert trim("Skills\nGo\nSelect language\nDeutsch") == "Skills\nGo"
    text = compose(main, {"experience": "Experience\nDev at Acme\nAbout\nAccessibility\nTalent Solutions"})
    assert text.startswith("Asha Rao\nData Engineer @ Acme\n") and "I build pipelines." in text and "Dev at Acme" in text
    assert "A paper" in text and "Rust" not in text and "Someone Else" not in text and "Talent Solutions" not in text
    assert detail_pages(["/in/x/details/projects/", "/in/x/details/add-connected-account/", "/in/x/details/honors/?a=1"]) == [
        "experience", "education", "skills", "projects", "honors"]
    assert is_profile("https://www.linkedin.com/in/asha-rao-1/?x=1")
    assert not is_profile("https://www.linkedin.com/in/me/") and not is_profile("https://www.linkedin.com/feed/")
    print("own_profile selftest ok")


if __name__ == "__main__":
    selftest()
