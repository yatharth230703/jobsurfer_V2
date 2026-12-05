"""LinkedIn Easy Apply bot.

    jobsurfer linkedin-apply --limit 20             # real applications
    jobsurfer linkedin-apply --limit 5 --dry-run    # fills forms, never submits

Searches every query in profile.json once per search area (home area, relocation cities, remote).
Only Easy Apply jobs posted in the past week whose title passes the profile's title filter are opened; matching jobs
without Easy Apply are saved for applying by hand (dashboard -> Apply on company site).
Form answers come from answers.py: the user's own answers, profile rules, then Groq. A question nobody can answer
discards the application and goes to the dashboard; once answered there, every bot uses it.
"""
import argparse
import random
import re
import time
import urllib.parse as up

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

from jobsurfer import HOME, PROFILE, db, fit, profile
from jobsurfer.answers import bank_unknown, smart_answer
from . import send_request as sr  # human mouse/scroll helpers, profile copy, session checks

HERE = HOME / "linkedin"
DAILY_LIMIT = re.compile(r"reached (the |today.s )?(daily )?(Easy Apply|application) limit", re.I)
RETRY_STATUSES = ("error", "timeout", "unknown_question", "form_error", "stuck", "no_button",
                  "skipped_fit", "fit_unchecked")
resume_for = profile.resume_for


def job_url(job):
    return f"https://www.linkedin.com/jobs/view/{job['id']}/"


def log_job(job, status, query, desc=None):
    extra = {"description": desc, "resume": resume_for(job["title"]), "skills": skills_from(desc)} if desc else {}
    db.log_job("LinkedIn", job["id"], status, query, title=job["title"], company=job["company"],
               location=job["location"], url=job_url(job), **extra)


# Skills live inside the description under headings like "Skills Required" / "Qualifications" / "Requirements".
SKILL_HEAD = re.compile(r"skill|qualification|requirement|what we.?re looking for|what you.?(ll )?(need|bring)|who you are|"
                        r"must.?have|good to have|nice to have|preferred|eligibility|competenc|you (have|bring|should)|"
                        r"ideal candidate|desired profile|candidate profile|key attributes|tools", re.I)
OTHER_HEAD = re.compile(r"responsibilit|what you.?ll do|role overview|about (us|the|our)|benefit|perks|what we offer|"
                        r"why (join|work)|compensation|salary|location|how to apply|job type|schedule|work mode|"
                        r"duties|day.to.day|the role|key result|kras?\b|interview|equal opportunity", re.I)


def skills_from(desc):
    """Pull the skills/qualifications sections out of a description (headings are short lines)."""
    out, take = [], False
    for line in (desc or "").splitlines():
        t = line.strip().strip("*•-–#").strip()
        if not t:
            continue
        strong = len(t) <= 60 and (t.endswith(":") or t.isupper())  # "SKILLS:" style heading
        weak = len(t.split()) <= 6                                    # short line; inside a section it may be a bullet
        if (strong or weak) and OTHER_HEAD.match(t):  # "Location: ... preferred" is not a skills heading
            take = False
        elif (strong or (weak and not take)) and SKILL_HEAD.search(t):
            take = True
            out.append(f"[{t.rstrip(':')}]")
        elif (strong or weak) and OTHER_HEAD.search(t):
            take = False
        elif take:
            out.append("• " + t)
    return "\n".join(out)[:8000]


def load_external():
    return {r["job_id"] for r in db.rows("SELECT job_id FROM external_jobs")}


def load_found():
    return {r["job_id"] for r in db.rows("SELECT job_id FROM found_jobs")}


def save_found(job, query):
    db.insert("found_jobs", {"job_id": job["id"], "found_on": db.now(), "title": job["title"], "company": job["company"],
                             "location": job["location"], "easy_apply": int(job["easy"]), "url": job_url(job),
                             "query": query, "resume": resume_for(job["title"])}, "ON CONFLICT DO NOTHING")


def save_external(job, query):
    db.insert("external_jobs", {"job_id": job["id"], "found_on": db.now(), "title": job["title"], "company": job["company"],
                                "location": job["location"], "query": query, "url": job_url(job),
                                "resume": resume_for(job["title"])}, "ON CONFLICT DO NOTHING")


# ---------------- page reading ----------------
CARDS_JS = r"""() => [...document.querySelectorAll('[role=button][componentkey^="job-card-component-ref-"]')].map(c => {
    const lines = c.innerText.split('\n').map(s => s.trim()).filter(Boolean);
    if (lines[0] && /\(Verified job\)$/.test(lines[0])) lines.shift();
    if (lines[1] === lines[0]) lines.splice(1, 1);  // unverified cards repeat the title
    const loc = lines.find(l => /\((Remote|On-site|Hybrid)\)$/.test(l)) || lines[2] || '';
    return {id: c.getAttribute('componentkey').replace('job-card-component-ref-', ''), title: lines[0] || '',
            company: lines[1] || '', location: loc, applied: lines.includes('Applied'), easy: /Easy Apply/.test(c.innerText)};
})"""

# Every unanswered-or-answered control in the open Easy Apply <dialog>, with its question text.
FIELDS_JS = r"""() => {
  const d = document.querySelector('dialog[open]'); if (!d) return null;
  const txt = e => (e && e.innerText || '').trim().replace(/\s+/g, ' ');
  // strip character counters like "0/20" and "0 of 20 characters"
  const clean = t => t.replace(/\b\d+\s*of\s*\d+\s*characters?\b/gi, ' ').replace(/\b\d+\s*\/\s*\d+\b/g, ' ').replace(/\s+/g, ' ').trim();
  const lab = el => el.id ? clean(txt(d.querySelector(`label[for="${CSS.escape(el.id)}"]`))) : '';
  // visible text of one radio option: its label, a wrapping label, or the nearest ancestor holding only this radio
  const optText = r => {
    // visible text first: on LinkedIn the radio's own aria-label is often the *question*, not the option
    let t = lab(r) || clean(txt(r.closest('label')));
    for (let a = r.parentElement, i = 0; !t && a && i < 4; a = a.parentElement, i++) {
      if (a.querySelectorAll('input[type=radio]').length > 1) break;
      t = clean(txt(a));
    }
    return t || (r.getAttribute('aria-label') || '').trim() || r.value;
  };
  const question = (el, exclude) => {
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = clean(lb.split(' ').map(i => txt(document.getElementById(i))).join(' ')); if (t.length > 3) return t; }
    const l = lab(el); if (l.length > 3) return l;
    const lg = el.closest('fieldset') && el.closest('fieldset').querySelector('legend');
    if (lg && clean(txt(lg)).length > 3) return clean(txt(lg));
    let a = el.closest('fieldset') || el;
    for (let i = 0; i < 6 && a.parentElement; i++) {
      a = a.parentElement; let t = txt(a);
      for (const x of exclude) if (x) t = t.split(x).join(' ');
      t = clean(t);
      if (t.length > 3) return t.slice(0, 300);
    }
    return '';
  };
  const out = [], seen = new Set(); let n = 0;
  for (const el of d.querySelectorAll('input, select, textarea')) {
    if (['hidden', 'file', 'submit'].includes(el.type)) continue;
    const req = el.required || el.getAttribute('aria-required') === 'true';
    if (el.type === 'radio') {
      if (seen.has(el.name)) continue; seen.add(el.name);
      const rs = [...d.querySelectorAll(`input[type=radio][name="${CSS.escape(el.name)}"]`)];
      const opts = rs.map(r => { r.dataset.bot = 'b' + (n++); return {id: r.dataset.bot, label: optText(r)}; });
      let q = question(rs[0], opts.map(o => o.label));
      const aria = clean(rs[0].getAttribute('aria-label') || '');
      if (aria.length > 3 && !opts.some(o => o.label === aria) && q.replace(/[*\s]|yes|no/gi, '').length < 4) q = aria;
      out.push({kind: 'radio', q: q, opts: opts.map(o => o.label), ids: opts.map(o => o.id),
                filled: rs.some(r => r.checked), required: true});
      continue;
    }
    if (!el.offsetParent && el.type !== 'checkbox') continue;
    el.dataset.bot = 'b' + (n++);
    if (el.tagName === 'SELECT') {
      const cur = el.options[el.selectedIndex];
      out.push({kind: 'select', id: el.dataset.bot, q: question(el, []), opts: [...el.options].map(o => o.text.trim()),
                filled: !!cur && el.selectedIndex > 0 && !/select an option/i.test(cur.text), required: req});
    } else if (el.type === 'checkbox') {
      out.push({kind: 'checkbox', id: el.dataset.bot, q: question(el, []), label: lab(el), filled: el.checked, required: req});
    } else {
      out.push({kind: el.getAttribute('role') === 'combobox' ? 'typeahead' : (el.tagName === 'TEXTAREA' ? 'textarea' : 'text'),
                id: el.dataset.bot, q: question(el, []), filled: !!el.value.trim(), required: req});
    }
  }
  return out;
}"""

ERRORS_JS = r"""() => { const d = document.querySelector('dialog[open]'); if (!d) return [];
  return [...d.querySelectorAll('[role=alert], [aria-invalid=true], .artdeco-inline-feedback--error')]
    .map(e => (e.innerText || e.getAttribute('aria-label') || 'invalid field').trim()).filter(Boolean).slice(0, 5); }"""


# ---------------- interaction ----------------
def modal_click(page, loc):
    """Curved mouse move onto the element, then Playwright's checked click at that same point."""
    loc.scroll_into_view_if_needed(timeout=5000)
    sr.pause(0.2, 0.6)
    box = loc.bounding_box()
    if not box:
        return loc.click(timeout=5000)
    ox, oy = box["width"] * random.uniform(0.3, 0.7), box["height"] * random.uniform(0.35, 0.65)
    sr.move_to(page, box["x"] + ox, box["y"] + oy)
    sr.pause(0.08, 0.35)
    loc.click(position={"x": ox, "y": oy}, timeout=5000)


def human_type(page, loc, text):
    modal_click(page, loc)
    loc.fill("")
    for ch in text:
        page.keyboard.type(ch)
        time.sleep(random.uniform(0.06, 0.18))
    sr.pause(0.3, 0.9)


def pick_resume(page, job):
    """On the resume step, select the right saved resume. False if the step is there but our file isn't."""
    radios = page.locator('dialog[open] input[type=radio][aria-label$=".pdf"], dialog[open] input[type=radio][aria-label$=".docx"]')
    if not radios.count():
        return True  # not the resume step
    want = resume_for(job["title"])
    radio = page.locator(f'dialog[open] input[type=radio][aria-label="{want}"]')
    if not radio.count():
        return False
    if not radio.first.is_checked():
        card = page.locator(f'dialog[open] [role=button]:has(span:text-is("{want}"))')
        if card.count() and card.first.is_visible():
            modal_click(page, card.first)
            sr.pause(0.5, 1)
        if not radio.first.is_checked():
            radio.first.check(force=True)
    return radio.first.is_checked()


def fill_page(page, job):
    """Fill the current Easy Apply step. Returns the fields we can't answer (all of them, so they reach the bank together)."""
    unknown = []
    for f in page.evaluate(FIELDS_JS) or []:
        el = page.locator(f'[data-bot="{f.get("id", "")}"]')
        if f["kind"] == "checkbox":
            if "follow" in f["label"].lower() and f["filled"]:
                modal_click(page, page.locator(f'label[for="{el.get_attribute("id")}"]'))  # don't follow the company
            elif f["required"] and not f["filled"]:
                modal_click(page, page.locator(f'label[for="{el.get_attribute("id")}"]'))  # consent / terms
            continue
        if f["filled"]:
            continue
        a = smart_answer(f["q"], f["kind"], f.get("opts") or [], job)
        if a is None:
            if f["required"] or f["kind"] == "radio":
                unknown.append(f)
            continue  # optional and unknown -> leave blank
        if f["kind"] == "radio":
            rid = f["ids"][f["opts"].index(a)]
            radio = page.locator(f'[data-bot="{rid}"]')
            label = page.locator(f'label[for="{radio.get_attribute("id")}"]')
            if label.count() and label.first.is_visible() and (label.first.bounding_box() or {}).get("width", 0) > 4:
                modal_click(page, label.first)
            else:
                box = radio.bounding_box()
                if box:
                    sr.move_to(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                radio.check(force=True)  # styled radios hide the real <input>
        elif f["kind"] == "select":
            modal_click(page, el)
            sr.pause(0.3, 0.8)
            el.select_option(label=a)
        elif f["kind"] == "typeahead":
            human_type(page, el, a)
            sr.pause(1, 2)
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
        else:
            human_type(page, el, a)
        sr.pause(0.4, 1.2)
    return unknown


def discard(page):
    try:
        page.locator('dialog[open] button[aria-label="Dismiss"]').first.click(timeout=4000)
        sr.pause(0.6, 1.2)
        d = page.locator("dialog[open] button", has_text="Discard")
        if d.count():
            d.first.click(timeout=4000)
    except Exception:
        page.keyboard.press("Escape")
    sr.pause(0.8, 1.5)


def debug_shot(page, tag, job_id=""):
    """ponytail: temporary debug screenshots at failure points. Remove this function and every debug_shot( call once runs are clean."""
    name = f"{time.strftime('%m%d_%H%M%S')}_{tag}_{job_id}.png"
    try:
        (HERE / "debug").mkdir(exist_ok=True)
        page.screenshot(path=str(HERE / "debug" / name))
        print(f"      screenshot: debug/{name}")
    except Exception:
        pass


SENT_TEXT = re.compile(r"application was sent|application sent", re.I)


def close_sent_box(page):
    """Close the "Application sent" box; verify it's gone, since a click on Done has silently failed before."""
    for _ in range(3):
        if not page.get_by_text(SENT_TEXT).locator("visible=true").count():
            return True
        done = page.locator(':is(button, a, [role=button]):text-is("Done"):visible, [aria-label="Dismiss"]:visible')
        try:
            if done.count():
                sr.human_click(page, done.first)
            else:
                page.keyboard.press("Escape")
        except Exception:
            page.keyboard.press("Escape")
        sr.pause(0.8, 1.5)
    # ponytail: debug dump; remove with debug_shot once the box always closes
    print("      'Application sent' box won't close; Done candidates:",
          page.evaluate("""() => [...document.querySelectorAll('*')].filter(e => e.children.length < 3 && (e.innerText||'').trim() === 'Done')
                            .map(e => e.outerHTML.slice(0, 200))"""))
    return False


def close_leftovers(page):
    """Close a lingering "Application sent" box (or any open dialog) so it can't swallow the next click."""
    for _ in range(3):
        if not page.locator("dialog[open]:visible, [role=dialog]:visible").count():
            return
        btn = page.locator("dialog[open], [role=dialog]").get_by_role("button", name=re.compile(r"^(Done|Dismiss|Close)$", re.I))
        try:
            btn.locator("visible=true").first.click(timeout=2000)
        except Exception:
            page.keyboard.press("Escape")
        sr.pause(0.6, 1.2)


DESC_JS = r"""() => {
  const h = [...document.querySelectorAll('h1,h2,h3,span,div')]
    .find(e => /^\s*About the job\s*$/.test(e.innerText || '') && e.children.length < 3);
  if (!h) return '';
  let n = h; while (n.parentElement && n.innerText.length < 300) n = n.parentElement;
  return n.innerText.replace(/^\s*About the job\s*/, '').replace(/\s*… more\s*$/, '')
                    .replace(/\n{3,}/g, '\n\n').trim();
}"""


def job_description(page):
    try:
        return page.evaluate(DESC_JS)
    except Exception:
        return ""


def read_job(page):
    """Skim the description in the right-hand pane."""
    vw, vh = page.evaluate("[innerWidth, innerHeight]")
    sr.move_to(page, vw * random.uniform(0.5, 0.7), vh * random.uniform(0.4, 0.7))
    for _ in range(random.randint(2, 4)):
        for _ in range(random.randint(3, 7)):
            page.mouse.wheel(0, random.uniform(40, 110))
            time.sleep(random.uniform(0.02, 0.08))
        sr.pause(1, 3.5)


def apply_open_job(page, job, dry_run):
    """Job is selected in the search page. Returns a status string."""
    job.update(desc=job_description(page), site="LinkedIn", url=f"https://www.linkedin.com/jobs/view/{job['id']}/")  # Groq context
    # the card said Easy Apply, so wait for the pane to load the button instead of checking once
    # LinkedIn serves this as a <button> or an <a>, depending on the build
    btn = page.locator(':is(button, a)[aria-label="Easy Apply to this job"]:visible, :is(button, a)[aria-label^="Continue applying"]:visible').first
    try:
        btn.wait_for(timeout=8000)
    except PWTimeout:
        debug_shot(page, "no_button", job["id"])
        return "no_button"  # retried next run
    verdict, reason = fit.check(job)
    print(f"      fit: {verdict}: {reason}")
    if verdict != "apply":
        return verdict
    sr.human_click(page, btn)  # wheels back up to the button after reading
    try:
        page.locator("dialog[open]").wait_for(timeout=10000)
    except PWTimeout:
        debug_shot(page, "no_dialog", job["id"])
        return "no_dialog"
    sr.pause(1, 2)
    if page.locator("dialog[open] h2", has_text=re.compile("safety reminder", re.I)).count():
        discard(page)
        return "safety_warning"

    last_sig = None
    for _ in range(15):
        if page.get_by_text(DAILY_LIMIT).count():
            discard(page)
            return "daily_limit"
        if not pick_resume(page, job):
            print(f"      {resume_for(job['title'])} isn't among the saved resumes; skipping")
            discard(page)
            return "resume_missing"
        unknown = fill_page(page, job)
        for u in unknown:
            bank_unknown(u["q"], u["kind"], u.get("opts") or [], job)
            print(f"      unknown question: {u['q'][:100]!r} ({u['kind']})")
        if unknown:
            discard(page)
            return "unknown_question"
        dlg = page.locator("dialog[open]")
        submit = dlg.locator("button", has_text=re.compile(r"^\s*Submit application\s*$"))
        if submit.count():
            if dry_run:
                print("      dry run: reached 'Submit application', not clicking")
                discard(page)
                return "dry_run_ok"
            sr.pause(1, 3)  # glance over the review page
            modal_click(page, submit.first)
            try:
                page.get_by_text(re.compile(r"application was sent|application sent|application submitted", re.I)).first.wait_for(timeout=10000)
            except PWTimeout:
                debug_shot(page, "submitted_unverified", job["id"])
                return "submitted_unverified"
            sr.pause(1, 2)
            close_sent_box(page)
            sr.pause(1, 1.5)
            debug_shot(page, "after_applied", job["id"])  # is the "Application sent" box really gone?
            return "applied"
        nxt = dlg.locator("button", has_text=re.compile(r"^\s*(Next|Continue|Review)\s*$"))
        if not nxt.count():
            debug_shot(page, "stuck_no_next", job["id"])
            discard(page)
            return "stuck"
        sig = page.evaluate("() => document.querySelector('dialog[open]').innerText.slice(0, 400)")
        if sig == last_sig:  # pressing Next didn't move us
            errs = page.evaluate(ERRORS_JS)
            print(f"      form error: {errs}")
            debug_shot(page, "form_error", job["id"])
            discard(page)
            return "form_error"
        last_sig = sig
        modal_click(page, nxt.first)
        sr.pause(1.2, 2.5)
    debug_shot(page, "stuck_15_steps", job["id"])
    discard(page)
    return "stuck"


def sort_jobs(jobs, area):
    """(Easy Apply jobs to open and let the AI judge, jobs to save without a check: those keep the title-word gate)."""
    base = [j for j in jobs if not j["applied"] and profile.title_matches(j["title"], words=False)
            and profile.location_ok(j["location"], area)]
    picks = [j for j in base if j["easy"] and (fit.cached("LinkedIn", j["id"]) or ("",))[0] != "skipped_fit"]
    return picks, [j for j in base if profile.title_matches(j["title"])]


CARD_SEL = '[role=button][componentkey^="job-card-component-ref-"]'


def next_page(page):
    """Click "Next" under the results list and wait for the new cards. False on the last page."""
    btn = page.locator('[data-testid="pagination-controls-next-button-visible"]')
    if not btn.count():
        return False
    sr.dismiss_popups(page)  # a leftover "Application sent" box swallows the click on Next
    first = page.locator(CARD_SEL).first
    key, box = first.get_attribute("componentkey"), first.bounding_box()
    if box:  # mouse over the list so the wheel scrolls the list down to the buttons
        sr.move_to(page, box["x"] + box["width"] * random.uniform(0.3, 0.7), page.evaluate("innerHeight") * random.uniform(0.4, 0.6))
    for attempt in (1, 2):
        sr.human_click(page, btn.first)
        try:
            page.wait_for_function("([sel, k]) => document.querySelector(sel)?.getAttribute('componentkey') !== k",
                                   arg=[CARD_SEL, key], timeout=15000)
            break
        except PWTimeout:
            if attempt == 2:
                print("   next page didn't load; moving to the next search")
                debug_shot(page, "next_page_failed")
                return False
            sr.dismiss_popups(page)
    sr.pause(2, 4)
    return True


def search_url(query, area):
    q = {"keywords": f"{query} remote" if area.get("remote") else query, "f_TPR": "r604800",  # no f_AL: external jobs get saved too
         "geoId": area["linkedin_geo"]}
    return "https://www.linkedin.com/jobs/search-results/?" + up.urlencode(q)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default=PROFILE)
    ap.add_argument("--limit", type=int, default=20, help="max applications this run")
    ap.add_argument("--min-delay", type=float, default=30)
    ap.add_argument("--max-delay", type=float, default=120)
    ap.add_argument("--pages", type=int, default=3, help="result pages to read per search (25 jobs each)")
    ap.add_argument("--dry-run", action="store_true", help="fill forms up to 'Submit application', then discard")
    ap.add_argument("--search-only", action="store_true", help="apply to nothing; save matching jobs for the dashboard (--limit = jobs to save)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--backfill", action="store_true", help="fetch descriptions for past applications that have none, then exit")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    if not (args.search_only or args.backfill):
        fit.start(args.limit)
    done, seen, external, found = db.done_ids("LinkedIn", RETRY_STATUSES), set(), load_external(), load_found()
    searches = [(q, a) for q in profile.search_queries() for a in profile.areas() if a.get("linkedin_geo")]
    random.shuffle(searches)
    sr.prepare_profile(args.profile)
    applied = 0
    next_break = random.randint(4, 7)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(sr.LOCAL_DATA), channel="chrome", headless=False,
            args=[f"--profile-directory={args.profile}"], no_viewport=True,
            ignore_default_args=["--use-mock-keychain"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.linkedin.com/feed/")
        if any(k in page.url for k in ("/login", "/authwall", "/uas/", "/checkpoint/")):
            sr.wait_for_login("LinkedIn")
        if args.backfill:
            return backfill(page, ctx)
        sr.read_profile(page)

        try:
            for query, area in searches:
                where = f"{query} / {area['name']}"
                if applied >= args.limit:
                    break
                page.goto(search_url(query, area), wait_until="domcontentloaded")
                sr.check_session(page)
                try:
                    page.locator('[componentkey^="job-card-component-ref-"]').first.wait_for(timeout=15000)
                except PWTimeout:
                    print(f"[{where}] no results")
                    continue
                for page_no in range(1, args.pages + 1):
                    sr.pause(2, 4)
                    jobs = [j for j in page.evaluate(CARDS_JS) if j["id"] not in seen]
                    seen.update(j["id"] for j in jobs)
                    easy, saveable = sort_jobs(jobs, area)
                    if args.search_only:
                        new = [j for j in saveable if j["id"] not in found][: args.limit - applied]
                        for j in new:
                            save_found(j, where)
                            found.add(j["id"])
                        applied += len(new)
                        print(f"[{where} p{page_no}] {len(jobs)} new cards, {len(new)} matching jobs saved")
                        if applied >= args.limit or page_no == args.pages or not next_page(page):
                            break
                        continue
                    for j in saveable:
                        if not j["easy"] and j["id"] not in external:
                            save_external(j, where)
                            external.add(j["id"])
                            print(f"  saved external: {j['title']} | {j['company']} | {j['location']}")
                    picks = [j for j in easy if j["id"] not in done]
                    print(f"[{where} p{page_no}] {len(jobs)} new cards, {len(picks)} easy apply to try")
                    for job in picks:
                        if applied >= args.limit:
                            break
                        print(f"  -> {job['title']} | {job['company']} | {job['location']}")
                        try:
                            close_leftovers(page)
                            card = page.locator(f'[role=button][componentkey="job-card-component-ref-{job["id"]}"]').first
                            box = card.bounding_box()
                            if box:  # put the mouse over the list so the wheel scrolls the list, not the detail pane
                                vh = page.evaluate("innerHeight")
                                sr.move_to(page, box["x"] + box["width"] * random.uniform(0.3, 0.7), vh * random.uniform(0.4, 0.6))
                            for attempt in (1, 2):  # first click after an application often just closes the "sent" box
                                sr.human_click(page, card)
                                try:
                                    page.wait_for_url(re.compile(f"currentJobId={job['id']}"), timeout=10000)
                                    break
                                except PWTimeout:
                                    if attempt == 2:
                                        raise
                            sr.pause(1.5, 3)
                            read_job(page)
                            desc = job_description(page)
                            status = apply_open_job(page, job, args.dry_run)
                        except (sr.SessionLost, fit.Stop):
                            raise
                        except PWTimeout as e:
                            status, desc = "timeout", ""
                            import traceback  # ponytail: debug aid for timeouts; drop with debug_shot
                            here = [f for f in traceback.extract_tb(e.__traceback__) if f.filename.endswith(("apply_jobs.py", "send_request.py"))]
                            print(f"      timed out at {here[-1].name}:{here[-1].lineno} -> {here[-1].line}")
                            debug_shot(page, "timeout", job["id"])
                            discard(page)
                        except Exception as e:
                            if any(k in str(e).lower() for k in sr.SESSION_ERRORS):
                                raise sr.SessionLost(str(e)[:120])
                            status = f"error: {e.__class__.__name__}"
                            discard(page)
                        print(f"     {status}")
                        if status == "daily_limit":
                            print("LinkedIn says the Easy Apply limit is reached; stopping.")
                            return
                        if not args.dry_run:
                            log_job(job, status, where, desc if status in ("applied", "submitted_unverified", "skipped_fit") else None)
                        done.add(job["id"])
                        if status in ("applied", "submitted_unverified", "dry_run_ok"):
                            applied += 1
                            if applied >= args.limit:
                                break
                            if applied == next_break:
                                secs = random.uniform(180, 480)
                                print(f"   taking a {secs / 60:.1f} min break")
                                sr.idle_wait(page, secs, secs)
                                next_break += random.randint(4, 7)
                            else:
                                sr.idle_wait(page, args.min_delay, args.max_delay)
                        else:
                            sr.pause(3, 10)
                    if applied >= args.limit or page_no == args.pages or not next_page(page):
                        break
                sr.pause(4, 12)  # between searches
        except fit.Stop as e:
            print(e)
        except sr.SessionLost as e:
            print(f"Session lost ({e}); stopping.")
        finally:
            what = "matching jobs saved (see `jobsurfer dashboard`)" if args.search_only else "dry-run forms completed" if args.dry_run else "applications"
            print(f"\nDone: {applied} {what} this run.")
            ctx.close()


def backfill(page, ctx):
    """Fetch descriptions for past applications that have none."""
    todo = db.rows("SELECT job_id, title, company FROM jobs WHERE site = 'LinkedIn' AND description IS NULL "
                   "AND status IN ('applied', 'submitted_unverified')")
    print(f"backfilling {len(todo)} jobs")
    try:
        for r in todo:
            page.goto(f"https://www.linkedin.com/jobs/view/{r['job_id']}/", wait_until="domcontentloaded")
            sr.check_session(page)
            sr.pause(4, 7)
            read_job(page)
            desc = job_description(page)
            print(f"  {r['title']} | {r['company']}: {len(desc)} chars")
            db.run("UPDATE jobs SET description = ?, resume = ?, skills = ? WHERE site = 'LinkedIn' AND job_id = ?",
                   desc, resume_for(r["title"]), skills_from(desc), r["job_id"])
            sr.pause(5, 15)
    finally:
        ctx.close()


def selftest():
    d = ("About Us\nWe are a startup.\nResponsibilities:\nCold calling\nSkills Required:\nMS Excel\nCommunication skills\n"
         "Benefits\nHealth insurance\nPreferred Qualifications\nB.Pharm")
    assert skills_from(d) == "[Skills Required]\n• MS Excel\n• Communication skills\n[Preferred Qualifications]\n• B.Pharm", skills_from(d)
    assert skills_from("Location: Gurugram (Local candidate is preferred)\nWork days: 5") == ""
    assert skills_from("Just a paragraph with no headings at all.") == ""
    area = {"name": "Berlin", "linkedin_geo": "106967730"}
    assert search_url("Data Analyst", area).endswith("keywords=Data+Analyst&f_TPR=r604800&geoId=106967730")
    assert "keywords=Data+Analyst+remote" in search_url("Data Analyst", {"remote": True, "linkedin_geo": "92000000"})
    assert DAILY_LIMIT.search("You reached today’s Easy Apply limit") and DAILY_LIMIT.search("reached the daily Easy Apply limit")
    assert {"skipped_fit", "fit_unchecked"} <= set(RETRY_STATUSES)
    jobs = [{"id": str(i), "title": t, "location": "India (Remote)", "applied": False, "easy": e}
            for i, (t, e) in enumerate([("Data Analyst", True), ("Wizard", True), ("Senior Data Analyst", True),
                                        ("Data Analyst", True), ("Wizard", False), ("Data Analyst", False)])]
    real = profile.title_matches, profile.location_ok, fit.cached
    try:
        profile.title_matches = lambda t, words=True: "Senior" not in t and (not words or "Data" in t)
        profile.location_ok = lambda loc, area: True
        fit.cached = lambda site, job_id: ("skipped_fit", "no") if job_id == "3" else None
        picks, saveable = sort_jobs(jobs, {})
        assert [j["id"] for j in picks] == ["0", "1"]  # the AI judges unfamiliar titles; a cached skip isn't reopened
        assert [j["id"] for j in saveable] == ["0", "3", "5"]  # saved without a check: keeps the title-word gate
    finally:
        profile.title_matches, profile.location_ok, fit.cached = real
    print("selftest ok")


if __name__ == "__main__":
    main()
