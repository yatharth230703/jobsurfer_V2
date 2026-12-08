# jobsurfer

Job-search bots for **LinkedIn**, **Naukri** and **Wellfound**. They drive your own logged-in Google Chrome like a person would (curved mouse moves, uneven scrolling, random pauses), apply to jobs, find hiring posts and send connection requests. Results are shown on a local dashboard.

> LinkedIn's User Agreement forbids automated activity. Keep volumes low (the defaults are deliberately small), and always try a bot with `--dry-run` first.

---

## Contents

1. [Install](#1-install)
2. [One-time setup](#2-one-time-setup)
3. [How running a bot works](#3-how-running-a-bot-works)
4. [The bots](#4-the-bots)
5. [Running bots one after another](#5-running-bots-one-after-another)
6. [The dashboard](#6-the-dashboard)
7. [Your files](#7-your-files)
8. [Troubleshooting](#8-troubleshooting)
9. [Command cheat sheet](#9-command-cheat-sheet)

---

## 1. Install

You need Google Chrome, logged in to the sites you want to use (LinkedIn, Naukri, Wellfound).

**Mac** (paste into Terminal):

```bash
curl -fsSL https://raw.githubusercontent.com/yatharth230703/jobsurfer_V2/main/install.sh | sh
```

**Windows** (paste into PowerShell):

```powershell
irm https://raw.githubusercontent.com/yatharth230703/jobsurfer_V2/main/install.ps1 | iex
```

The installer brings its own Python (via `uv`), installs the `jobsurfer` command, then starts setup. Run the same line again later to **update** to the latest version. An update keeps your Chrome copies, logins and profile, and only asks for setup details that are still missing.

Working on the code itself? Reinstall from your checkout after every change, because `jobsurfer` runs an installed copy and not your folder:

```bash
uv tool install --force --reinstall .
```

---

## 2. One-time setup

```bash
jobsurfer init
```

1. **Chrome profile.** Pick the Chrome profile that's logged in to your job sites. On a Mac, jobsurfer copies it (one copy per site) and imports your logins. macOS will ask to let `security` use **"Chrome Safe Storage"**: enter your Mac password and click **Always Allow**. Quit Chrome first so the copy gets every login.
   On Windows, logins can't be copied, so a Chrome window opens for each site: log in, then close it.
2. **Phone number** (for application forms) and **Groq API key** (free at [console.groq.com/keys](https://console.groq.com/keys)). Groq builds your search keywords, answers form questions, and ranks posts and people. Your resume's text and answers are sent to Groq.
3. **Your job-search profile.** Put your resume PDF(s) in your jobsurfer folder (see [Your files](#7-your-files)) first. Then answer the questions (salary, notice period, locations, roles you want or want to avoid...). Groq turns your resume and the answers into `profile.json`, which opens in a text editor for you to check.

Running `jobsurfer init` again later doesn't redo the Chrome step; it only asks for what's missing (e.g. a key you skipped). Use `jobsurfer init --again` to redo the Chrome copy and logins, or `jobsurfer login <site>` to fix a single site's login.

Rebuild the profile any time (new resume, new direction):

```bash
jobsurfer profile
```

Your answers to the questions are saved in `intake.json`. If building the profile fails (e.g. Groq is busy), the next `jobsurfer profile` offers to reuse them, so you don't type them again.

**Candidate record.** Setup also builds `candidate.json`: your education, work, projects and skills, read from your resume(s) and your own LinkedIn profile. For LinkedIn a Chrome window opens on your profile and its "show all" pages and only reads them; the text is saved to `knowledge/linkedin.txt` and sent to Groq with your resume. It is automated access to LinkedIn, so it carries the same account risk as the bots. If it fails, the record is built from your resume (and the last saved copy). You can also put other PDFs in `knowledge/`. Check the record afterwards: every skill listed counts for your years of experience. To rebuild:

```bash
jobsurfer profile --knowledge   # rebuilds only the record; also needed once after updating from an older version
```

Check it on the dashboard's **Profile & key** tab. A skill it lists counts as your total years of experience on application forms; any other skill counts as 0.

To change the profile afterwards, use the dashboard's **Profile & key** tab ([section 6](#6-the-dashboard)), or edit `profile.json` by hand. Bots re-read it whenever it changes. Set `"on": false` on a track to stop searching it.

> If you use several resumes, give LinkedIn's saved resumes **the same file names** as the PDFs in your folder, so the bot can pick the right one per job.

---

## 3. How running a bot works

```bash
jobsurfer <bot> [options]
```

- The bot starts **in the background** and opens its own Chrome window. Leave that window open; you can keep using your computer. The computer is kept awake while it runs.
- A few bots ask you questions in the terminal first, then go to the background.
- Every bot has:
  - `--dry-run`: does everything except the final click (apply, send, follow) and records nothing. **Use it first.**
  - `--help`: lists the bot's options.
  - `--selftest`: checks the bot's logic offline.
- Two bots that use the same site's browser can't run at once. The second one refuses to start; queue it instead (see [section 5](#5-running-bots-one-after-another)).

Managing bots:

| Command | What it does |
|---|---|
| `jobsurfer status` | which bots are running, and how each one's last run ended |
| `jobsurfer logs <bot>` | watch a bot's progress live (Ctrl+C stops watching, not the bot) |
| `jobsurfer stop <bot>` | stop one bot (`jobsurfer stop all` stops every bot) |
| `jobsurfer wait [bot]` | wait until that bot, or every bot, has finished |
| `jobsurfer login <site>` | log in again if a bot says you're logged out (`linkedin`, `naukri`, `wellfound`) |
| `jobsurfer dashboard` | open the results page |

---

## 4. The bots

### Applying to jobs

#### The fit check

`linkedin-apply`, `naukri` and `wellfound` read each job's description and ask Groq whether you should apply. Edit the rules it follows in **Profile & key → Job matching prompt** (Reset restores the default). Skipped jobs show the AI's reason under **Applied → Every attempt**, and are judged again if you change the prompt, record or preferences. If the AI can't answer, the job is not applied to. A run stops when the Groq quota is used up, or after judging 5 jobs for every application asked for (`--limit`).

#### `linkedin-apply`: Easy Apply on LinkedIn

```bash
jobsurfer linkedin-apply --limit 5 --dry-run   # fill the forms, never submit
jobsurfer linkedin-apply --limit 20            # real applications
```

- Searches every query in your profile in each of your search areas (home area, relocation cities, remote), for jobs posted in the past week.
- Opens Easy Apply jobs whose title has none of your excluded words, and applies only if the AI says the job fits (see [The fit check](#the-fit-check)).
- Picks the right resume and answers the form using your answers, then profile rules, then Groq.
- A question nobody can answer discards that application and goes to the dashboard's **Questions** tab. Once you answer it there, every bot reuses the answer.
- Matching jobs **without** Easy Apply (their titles must also contain one of your title words) are saved to the dashboard's **Apply on company site** tab.

| Option | Default | Meaning |
|---|---|---|
| `--limit N` | 20 | max applications this run |
| `--pages N` | 3 | result pages per search (25 jobs each) |
| `--min-delay` / `--max-delay` | 30 / 120 | seconds between applications |
| `--search-only` | | apply to nothing; just save matching jobs |
| `--backfill` | | fetch descriptions for past applications that have none, then exit |

LinkedIn has a daily Easy Apply limit (around 30–40); the bot stops by itself when it appears.

#### `linkedin-search`: find jobs without applying

```bash
jobsurfer linkedin-search
```

Same search as `linkedin-apply` (up to 100 jobs), but it applies to nothing. Matching jobs are saved for you to review.

#### `naukri`: apply on Naukri (India only)

```bash
jobsurfer naukri --limit 3 --dry-run
jobsurfer naukri --limit 20
```

| Option | Default | Meaning |
|---|---|---|
| `--limit N` | 20 | max applications (Naukri caps ~50/day) |
| `--pages N` | 2 | result pages per search (20 jobs each) |
| `--days N` | 7 | only jobs posted in the last N days |

It answers Naukri's recruiter chatbot questions the same way the LinkedIn forms are answered.

#### `wellfound`: apply on Wellfound

```bash
jobsurfer wellfound --limit 3 --dry-run
jobsurfer wellfound --limit 15
```

| Option | Default | Meaning |
|---|---|---|
| `--limit N` | 15 | max applications |
| `--scrolls N` | 4 | scroll rounds per search (more = more jobs) |

Location and remote filters are whatever your saved search on Wellfound already has, so set them on the site once.

### Finding posts

#### `linkedin-hiring-posts`: posts from people hiring for your roles

```bash
jobsurfer linkedin-hiring-posts --searches 2 --dry-run
jobsurfer linkedin-hiring-posts --searches 10
```

- Searches LinkedIn posts like `hiring "content writer"` (latest posts from the past week), one search term from your profile at a time.
- Terms searched longest ago go first, so repeated runs cover your whole list.
- Keeps only posts under 7 days old whose text reads as *hiring*, not as someone *looking for* a job.
- Results go to the dashboard's **Posts** tab, with links, emails found in the post, and the author.

| Option | Default | Meaning |
|---|---|---|
| `--searches N` | 10 | searches this run |
| `--scrolls N` | 6 | scroll rounds per search (~10 posts each) |

#### `linkedin-posts`: posts about anything you describe

```bash
jobsurfer linkedin-posts --prompt "Zomato referral" --searches 10
jobsurfer linkedin-posts --prompt "hackathons in Delhi" --within month --searches 5 --dry-run
```

1. On the first run of a prompt, Groq writes about 30 search queries for it. They're saved in `linkedin/prompts/<prompt>/keywords.csv`; edit them freely.
2. Each search collects posts, and Groq judges each one against your prompt.
3. Only relevant posts get their link saved. Rejected ones are kept too, marked "no", so you can check the judging.

| Option | Default | Meaning |
|---|---|---|
| `--prompt "..."` | (required) | what to look for |
| `--searches N` | 10 | searches this run |
| `--within day\|week\|month` | week | how recent the posts must be |
| `--regen` | | ask Groq for a fresh keyword list |
| `--refilter` | | re-judge posts a failed Groq call left blank (no browser) |

### Connecting with people

#### `linkedin-connect`: connection requests to a list of people

```bash
jobsurfer linkedin-connect                                   # asks for the file
jobsurfer linkedin-connect --file ~/people.csv --limit 10
jobsurfer linkedin-connect --file ~/people.json --dry-run
```

It asks: **"CSV or JSON of LinkedIn profile URLs"**. Press Enter to use every CSV in `profile_data/` instead.

The file can be in any shape: the bot pulls out every `linkedin.com/in/...` link, whatever the column name or JSON structure. For example:

```csv
name,linkedin
Jane Doe,https://www.linkedin.com/in/jane-doe/
```

```json
["https://www.linkedin.com/in/jane-doe/", {"url": "https://www.linkedin.com/in/john-roe"}]
```

For each person it opens the profile, finds *their* Connect button (top card or the **More** menu), and sends without a note. It then checks that the request shows as Pending. People already contacted by any bot are skipped.

| Option | Default | Meaning |
|---|---|---|
| `--file PATH` | `profile_data/*.csv` | the list of profile URLs |
| `--limit N` | 20 | max requests this run (LinkedIn allows ~100/week) |
| `--daily-cap N` | 20 | max sent per day, shared with `linkedin-company-people` |
| `--min-delay` / `--max-delay` | 20 / 120 | seconds between requests |

#### `linkedin-company-people`: the right people at a list of companies

```bash
jobsurfer linkedin-company-people        # asks for the file, who, and how many
jobsurfer linkedin-company-people --file ~/companies.csv --who "CTO / CEO / founder" --per-company 3
jobsurfer linkedin-company-people --file ~/companies.json --who "recruiter / HR" --per-company 2 --dry-run
```

It asks three questions (Enter keeps the last answer):

1. **Path to the CSV or JSON of LinkedIn company URLs.** Any shape again: every `linkedin.com/company/...` link is used. The companies are loaded into the database **once**; after that, Enter carries on with the stored list, and a file only adds new companies to it.
2. **What kind of employees do you want to connect with?** Any roles, in your own words: `CTO / CEO / founder`, `recruiter / HR / talent acquisition`, `engineering manager for data teams`, `product designers`...
3. **How many people per company** (1–10).

For each company:

1. Groq turns your answer into a few title keywords (e.g. *recruiter / HR* → Recruiter, Talent Acquisition, Human Resources, HR Business Partner...).
2. Each keyword is searched on the company's **People** tab, and every person card is collected.
3. Groq reads the full card texts and ranks them against what you asked for. This catches people a keyword would miss, like a "Global Head of Talent" when you asked for HR. If Groq is unavailable, cards are ranked by word overlap instead.
4. Working down the ranked list, the bot opens each profile and sends a connection request. If the person only offers **Follow**, it follows them. It stops once it has the number you asked for at that company.

What's stored in `jobsurfer.db` is the company list and the outcome for each person and company. That is how every rerun carries on where the last one stopped (the daily cap of 20 means a long list takes many days), with no file needed after the first run:
- companies that already have their K people are skipped;
- companies that ran out of matching people are marked done and skipped too (add `--rescan` to look at them again, e.g. a few months later). A different "who" answer counts separately, so you can run *founders* and then *recruiters* over the same list. People any bot has already contacted are never contacted twice.

| Option | Default | Meaning |
|---|---|---|
| `--file PATH` | (asked the first time) | companies CSV/JSON to add to the stored list |
| `--who "..."` | (asked) | who to connect with |
| `--per-company N` | 3 | people per company, 1–10 |
| `--daily-cap N` | 20 | max sent per day, shared with `linkedin-connect` |
| `--rescan` | | look again at companies that ran out of matching people |
| `--min-delay` / `--max-delay` | 20 / 120 | seconds between people |

**Daily cap:** `linkedin-connect` and `linkedin-company-people` share one cap of **20 per day** (requests sent plus people followed, counted from the database). It holds however many runs you start. When it's reached mid-run, the bot stops and the rest waits for tomorrow; starting either bot once it's reached is refused straight away (no questions, no Chrome) with today's count. The count resets at midnight; `--daily-cap 30` raises it for that run. Both bots also stop if LinkedIn shows its weekly-limit message (~100 invitations a week).

---

## 5. Running bots one after another

Put `jobsurfer wait` between them:

```bash
jobsurfer linkedin-apply --limit 10; jobsurfer wait; jobsurfer linkedin-company-people --file ~/companies.csv --who "CTO / founder" --per-company 3; jobsurfer wait; jobsurfer linkedin-hiring-posts
```

- Give every option on the command line, as above. Otherwise a bot that asks questions waits for your answer in the middle of the chain.
- Keep the terminal open until the last bot has started.
- `jobsurfer wait linkedin-apply` waits for that bot only; plain `jobsurfer wait` waits for every running bot.

Example routines:

```bash
# morning: apply, then collect hiring posts
jobsurfer linkedin-apply --limit 20; jobsurfer wait; jobsurfer linkedin-hiring-posts --searches 10

# outreach: founders at target companies, then recruiters at the same companies
jobsurfer linkedin-company-people --file ~/targets.csv --who "founder / CEO" --per-company 2; jobsurfer wait; \
jobsurfer linkedin-company-people --file ~/targets.csv --who "recruiter / HR" --per-company 2
```

Bots that use **different** sites (e.g. `naukri` and `linkedin-apply`) can run at the same time; just start both.

---

## 6. The dashboard

```bash
jobsurfer dashboard
```

Opens a page on your own computer (nothing is put online). Ctrl+C in the terminal stops it.

| Tab | What's there |
|---|---|
| **Questions** | form questions the bots couldn't answer. Type the answer and Save; every bot uses it from then on. Groq's reason for not answering is shown. Tick **also show answered** to check or change the AI's answers: ones marked *AI (per job)* are rewritten for each job until you save your own. |
| **Posts** | hiring posts and `linkedin-posts` results, filterable by prompt, age, verdict and text |
| **Applied** | every application on every site, with status and the search that found it |
| **Apply on company site** | matching LinkedIn jobs without Easy Apply. Open one, apply on the company site, tick it off. |
| **Connections** | everyone `linkedin-connect` and `linkedin-company-people` reached: company, headline, which "who" search picked them (and their rank), and status. Filter by search or show failed attempts too. |
| **Profile & key** | your `profile.json` as a form: details forms ask for, job tracks (turn one off, edit its searches, add or delete one), the title filter and search areas. Also the **job matching prompt** and your **background record**. Save keeps the old version as `profile.old.json` and warns about searches the title filter would skip. Also shows the saved Groq key (last 4 characters) and takes a new one, checked with Groq before it is saved. |

Press **Refresh** to load new results while bots are running.

---

## 7. Your files

Everything lives in your jobsurfer folder: `~/jobsurfer` by default, or the folder set in the `JOBSURFER_HOME` environment variable.

| Path | What |
|---|---|
| `*.pdf` | your resume(s); `resume.pdf` is the default one |
| `profile.json` | your search keywords, title filters, locations and form facts (edit freely) |
| `profile.old.json` | the previous profile, kept each time you save from the dashboard |
| `candidate.json` | your background record (previous: `candidate.old.json`) |
| `knowledge/` | extra documents for the record: `linkedin.txt` (read from your profile) and any PDFs you add |
| `match_prompt.txt` | your own job matching rules, if you changed them |
| `intake.json` | your answers to the profile questions, reused by `jobsurfer profile` |
| `.env` | phone, Groq key and Chrome profile name (private, never shared) |
| `jobsurfer.db` | every result (SQLite); the dashboard reads it |
| `linkedin/`, `naukri/`, `wellfound/` | each bot's own Chrome copy (`chrome_data`, holds your logins) and data |
| `profile_data/*.csv` | default people list for `linkedin-connect` |
| `logs/` | one log file per bot run |

Keep your company and people lists anywhere; pass their path with `--file`.

---

## 8. Troubleshooting

| Problem | Fix |
|---|---|
| "Not logged in to LinkedIn" | `jobsurfer login linkedin`: log in in the window that opens, close it, start the bot again |
| "... is already using the linkedin browser" | another LinkedIn bot is running. `jobsurfer wait`, or `jobsurfer stop <bot>` |
| "Run `jobsurfer init` first" | setup hasn't been done on this computer |
| A bot stopped early | `jobsurfer status` shows the last line; `jobsurfer logs <bot>` shows everything |
| "weekly_limit" / "daily limit" in the log | LinkedIn's own cap. Wait a few days (invitations) or until tomorrow (Easy Apply). |
| Lots of "groq ... 429" lines | A free model hit its limit. The free tier allows about 1000 requests a day and 8000 tokens a minute per model. The bots wait out short limits and switch models by themselves. If every model is out for the day, AI steps fall back to simple rules (ranking, keywords), the question goes to the dashboard (forms), or posts are left unjudged (run `linkedin-posts --refilter` later). |
| "The AI didn't return a usable profile" | check the Groq key (dashboard → **Profile & key**), then run `jobsurfer profile` again; it offers to reuse your answers |
| Groq key wrong or expired | paste a new one in the dashboard's **Profile & key** tab; it's checked with Groq before it's saved |
| A new command or option is missing | update: run the install line from [section 1](#1-install) again |
| Logins vanished after a Chrome update | run `jobsurfer init --again`; it re-imports your logins without touching anything else |

---

## 9. Command cheat sheet

```bash
# setup
jobsurfer init                      # first time: profile copy, keys, job-search profile (later: only what's missing)
jobsurfer init --again              # redo the Chrome copy and logins
jobsurfer profile                   # rebuild the job-search profile from your resume

# apply
jobsurfer linkedin-apply  [--limit 20] [--pages 3] [--search-only] [--dry-run]
jobsurfer linkedin-search
jobsurfer naukri          [--limit 20] [--pages 2] [--days 7] [--dry-run]
jobsurfer wellfound       [--limit 15] [--scrolls 4] [--dry-run]

# posts
jobsurfer linkedin-hiring-posts [--searches 10] [--scrolls 6] [--dry-run]
jobsurfer linkedin-posts --prompt "..." [--searches 10] [--within week] [--regen] [--refilter] [--dry-run]

# people
jobsurfer linkedin-connect        [--file people.csv|.json] [--limit 20] [--daily-cap 20] [--dry-run]
jobsurfer linkedin-company-people [--file companies.csv|.json] [--who "CTO / founder"] [--per-company 3] [--daily-cap 20] [--rescan] [--dry-run]

# manage
jobsurfer status | logs <bot> | stop <bot|all> | wait [bot] | login <site> | dashboard
```
