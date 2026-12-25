---
name: visible-web-task
description: 'Do a multi-step web task for the user in the agent''s own Chrome (web), which they can watch and take over — job applications, sign-ups, forms with file uploads, shopping and checkouts up to payment, account settings. Covers screening and choosing, review mode (stop before the final submit) and full-auto mode, what to ask the user, CAPTCHA/login hand-over, and the evidence to show.'
---

# Visible web task

Use this when the user wants to watch the browser, when a site may need their hands (login, 2FA, payment), or when
you submit something on their behalf.

## Browser

- A page the user has open in the side panel is worked in there, with `panel act` (names as `look` lists them, whole dates,
  the words of a choice): it holds their sign-in and what they filled in; a copy does not. The rest here is for pages
  you open yourself. For those there is one browser: `web`, the agent's own Chrome (profile "agent"), a tab of the user's side panel: open the page with `show: true`, so
  that it is in front of them; logins the user makes in it stay signed in. Never use a headless browser or the
  user's own Chrome profiles.
- The user can take over at any time with "中断" on the page's bottom bar ("Agent 正在控制"). Your next call then
  answers USER_TOOK_OVER: stop, ask them in the chat, and when they say go on, take a fresh snapshot of the same lease.
- `web_open({url, task})` returns a lease, the first text and the view (how much of the page is below or to
  the right, fixed bars, the parts that scroll by themselves). Every later call names that lease.
- What is on the page once is named by its words alone, right after `web_open` too (its text shows fields and buttons in
  brackets: `姓名 [field]`, `[提交]`): `web_type({lease, expect: "姓名", text})`,
  `web_select({lease, expect: "城市", values})`, `web_click({lease, expect: "提交"})`. Fill a form in one step: one call per
  field, all at once.
- `web_snapshot` gives @eN refs, for what is there several times or has no words. Refs belong to one snapshot: after a
  click that changes the page, use the refs the result shows ("appeared"), or the words.
- `web_click({lease, ref, expect})`: `expect` is the element's name exactly as the page or snapshot shows it. Option
  cards (Apple-style configurators) whose radio button is hidden are clicked on their label automatically; the result
  says `checked`. What shows no ref (a day of a calendar, a row of a table): `web_click({lease, expect})`, its words alone.
- `web_type({lease, ref, text})`: text, a whole date or time, a slider's number. `web_select({lease, ref, values})`:
  the words shown, in a `<select>` or a list the page draws itself, all of them in one call. No clicking through
  the list, the calendar or the slider first.
- `web_scroll`: about one screen per call with overlap, so nothing is skipped; it returns one picture, the
  position and how many steps remain. `at: "s2"` scrolls a part that scrolls by itself; `direction: "right"` a page
  wider than the window. `web_read` returns the whole page's text without scrolling.
- `web_screenshot` when the text does not show what is on screen (layout, images, a canvas, a challenge);
  `region` zooms into it.
- Files: `web_click` with `files` (absolute paths) gives them to the control that asks for one, and says whether the page
  took them; `web_download` takes one from a page. The tool asks the user about each: do not ask in the chat as well.

## Mode

- **Review mode** unless the user clearly asked you to submit ("submit", "apply for me", "full auto"). Fill
  everything, reach the final review page, and STOP before the final submit button. Screenshot that page and report.
  Leave declarations for the user to tick ("I certify…", terms, consent): they are the user's statement; say they
  are left for them.
- **Full auto**: tick the declarations the form requires (the user authorised the submission), submit, wait for
  the confirmation page or message, screenshot it, report the confirmation text/code.
- Clicks, typing and submits on a site ask the user once in OpenCode ("Allow on <site> for this task"); payment,
  password and delete steps are always the user's.

## Replies, posts and comments (forums, Piazza, issue trackers)

- Decide the mode once, at the start, and say it in one line in the chat ("review: I fill each reply and stop before
  submit" or "submit: I post each one"). Do not reconsider it in your thinking at every post. The web tool asks the
  user before a submit unless they already allowed it for this task, so when the mode is submit, make the submit call
  and let the tool's question (or the user's earlier answer) decide.
- A "Compose…" / "Reply" / "Add a comment" box is often a placeholder that opens the real editor when clicked. Click
  it first, then type into the editor the click result shows (its new ref). If `web_type` refuses a box as not
  editable, that is the sign: click, then type.
- When `web_type`'s result reads back what the field now holds, that is your check: do not take a screenshot only to
  see the text you just typed. When it does not, one snapshot of that field is enough.
- One post at a time: submit it (or, in review mode, stop and report it) before going to the next. Never navigate away
  from a page with typed text that is not sent.
- A click or type that fails because the element is gone or stale: take a snapshot of that part of the page and use
  the new refs. Never reload a page that holds typed text.

## Facts: only from the conversation

- Use what the user attached (read documents with `document_read` / `read`) and what they typed. Nothing else.
- Never invent an answer. A REQUIRED field you cannot answer from the conversation (salary, start date, references,
  a yes/no you cannot derive): ask with the `question` tool and wait. An OPTIONAL one: leave it blank.
- Voluntary self-identification (gender, race, veteran, disability): leave blank or choose "Decline to
  self-identify" unless the user gave an answer.
- Free-text answers (why this company, cover letter): draft them from the user's documents and the page, with no
  claim beyond those. In review mode show the text you entered.

## Screening and choosing

- List the candidates (jobs, plans, products) with why each fits and what it lacks against the user's facts.
  Ask which one unless the user already chose or said to take the best match; then say which you took and why.

## Human-only steps

- CAPTCHA, "verify you are human", a site's block page, login, 2FA, payment confirmation: never solve, bypass or
  guess them, and never wait one out (no timers, no reload loops). Call `web_handoff` with the lease and the
  reason: the user does it on the page in their side panel and the task continues in the same tab.
- In a run nobody can answer, stop there and report why. Do not switch to a different posting or target instead.

## Check before you claim

- After every step, read back the field values and any validation errors from the tool's result; take a snapshot or
  screenshot only when the result does not show them. Fix and recheck.
- Before the final submit (or before stopping in review mode): screenshot the review page and compare every field
  with the facts.
- Report success only from a confirmation page or message, quoting it.

## Files

- Drafts you create (a tailored cover letter, a converted file) are short-term: put them in the active work
  package's `tmp/` (`$OPENCODE_SCRATCH`), or in `$OPENCODE_AGENT_SCRATCH` when this runs read-only. Durable
  results the user keeps go to the package's `deliverables/`. No new folders in `/tmp` or the home directory.

## Report

Mode; the page or posting; every field and the value entered; what you left blank and why; questions you asked;
screenshots taken; the confirmation text/code, or exactly where and why you stopped.
