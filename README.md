# Referral intake starter kit

Built for the **Orange County Claude Code Hackathon**, a 24-hour hackathon, for the
recuperative-care referral-intake challenge.

**This repository is source code only.** No referral packets, patient data,
database, logs, credentials or deployment configuration are included. The sample
packets are synthetic and are generated locally:

    venv/bin/python -m tools.make_packets   # writes samples/ and fixtures/

A demo that turns a hospital referral PDF into a checkable summary: extracted
facts with page sources, missing items, a program placement with reasons,
matched resources, and a board showing where referrals are stuck.

**Synthetic data only.** Every packet in `samples/` is invented. Real referral
packets are protected health information: do not upload or email one until the
organisation has agreed and the right contracts are in place.

## Run it

    ./run.sh    # http://127.0.0.1:8787 unless KIT_HOST says otherwise
    venv/bin/python -m tools.seed --reset  # load the 8 sample packets with history
    venv/bin/python -m pytest -q           # tests; never run with an env file loaded

There is no login. That is acceptable only because the app is not public and
holds no real data. Do not expose it to the internet as it is.

## Day-of checklist

1. **Name:** set `KIT_TITLE` in `app.env`.
2. **Live reading:** copy `app.env.example` to `app.env`, `chmod 600`, set
   `EXTRACT_MODE=live` and this kit's own `ANTHROPIC_API_KEY`. Each PDF then
   costs API usage. Until then only the sample packets can be read.
3. **Email intake:** create the domain and one mailbox at the mail host, copy
   `intake.env.example` to `intake.env`, `chmod 600`, fill in host, user and
   password, then run `./intake-poll.sh --loop 30`. Confirm the processed,
   rejected and held folder names match the server. Senders are approved by
   domain in the app (Admin > Mail approvals): mail is accepted only when the
   sender's own domain signed it (DKIM) and that domain is approved; anything
   else waits there for an editor.
4. **Rules:** `rules/admission-criteria.json`, `rules/criteria_gaps.yaml`,
   `rules/stages.yaml` and `rules/resources.yaml`. The app refuses to start on a
   bad rule file and says which one. Quote `yes` and `no`.

## Where the rules come from

- `rules/admission-criteria.json`: RCP's real adult recuperative-care admission
  criteria with rule IDs, copied unchanged from the Claude Impact Lab repo
  (challenges/1-referral-intake/criteria). The kit grades every rule ID per
  packet (pass / fail / can't tell / not applicable, with page and quote) and
  plain code turns the grades into approve, deny or ask-for-more-information.
  The two human-review rules (OTH-2, NEU-X6) never deny; they flag clinical
  review.
- `rules/criteria_gaps.yaml`: RCP's "where the written rules are unclear" notes,
  attached to rule IDs and shown next to those rules. Which rule IDs each note
  belongs to is the kit's choice.

## What is a placeholder

- The sample packets and their saved gradings are synthetic, and fixtures mode
  cannot grade a new PDF. Live grading needs `ANTHROPIC_API_KEY` and
  `EXTRACT_MODE=live`. Children's criteria are not loaded (no child packets).
- `rules/stages.yaml`: illustrative.
- `rules/resources.yaml`: 40 Orange County entries imported from the hackathon
  seed, plus two crisis hotlines (`rules/sources/local-additions.json`), built by
  `tools/import_resources.py`. Each one carries its source URL and the date it
  was checked; nothing is invented. Referrals outside Orange County get
  no matches, and a need with no entry tells staff to ask RCP.
- Fixtures mode shows the workflow, not reading accuracy: the saved results
  were generated from the same source as the sample PDFs.

## How decisions are made

Claude reads the packet and words the summary. Plain rules decide what is
missing and which program fits, so every result can be traced to a rule and a
page. Text inside a packet is treated as data: instructions addressed to an AI
are reported on the referral page and not followed.

## Things the kit checks for you

- `app.env` and `intake.env` must be mode 600, or the app refuses to start.
- Rule files: a repeated key, a misspelled key, an unknown field or a link that
  is not http(s) stops startup, with the file and usually the line.
- On each start, referrals the system placed are re-checked against the current
  rule files. Referrals a person has moved are left alone.

## Public hosting

Set `KIT_PUBLIC=1` and the app changes character: anyone may read, and upload,
stage changes, retry, the intake log and `/admin/` need an editor. The editor
sign-in is a stand-in (one shared passcode, `KIT_EDITOR_PASSCODE`) living only
in `kit/auth.py`. Run it with `venv/bin/gunicorn -w 2 -b 127.0.0.1:8787
"kit.wsgi:build()"` behind an HTTPS proxy. `/healthz` and `/version` are open
and return no data. Mail intake on a public address needs `INTAKE_AUTH_SERVER`.

## Known limits

- The email allow list checks the From header, which can be forged.
- Facts on scanned pages cannot be quote-checked and are marked "check by eye".
- One PDF is one referral. The same PDF sent twice attaches to the first.
- "Open this page in the PDF" jumps to the page in desktop browsers. The iPhone
  PDF viewer opens the file at page 1.
- In live mode a PDF over about 22 MB is too large to send for reading.

## Updates and security

The kit checks its own software. Nothing outside the app is needed.

- **What it checks.** Every pinned package in `requirements.txt` against its newest
  release on PyPI, and every installed package (including the ones the pinned
  packages pull in) against the OSV.dev advisory database.
- **What it sends.** Package names and version numbers only, to `pypi.org` and
  `api.osv.dev`, with a 10-second timeout per request. No referral data.
- **What it changes.** Nothing. It writes its result to `data/updates.json`.
  Applying an update stays a person's job: change the pin in `requirements.txt`,
  run the tests, deploy.
- **Where to see it.** Admins see an "Updates and security" section on
  `/admin/status` with a **Check now** button. "Needs attention" shows a problem
  when an installed package has a published advisory, and a reminder when the
  check failed or has not run for over a week.

Run it weekly on the app host, as the user the app runs as:

    # cron (Mondays 06:00)
    0 6 * * 1  cd /path/to/kit && venv/bin/python -m tools.check_updates

    # or a systemd timer: a oneshot service with
    #   WorkingDirectory=/path/to/kit
    #   ExecStart=/path/to/kit/venv/bin/python -m tools.check_updates
    # and a timer with OnCalendar=Mon 06:00, Persistent=true

Exit status: `0` no advisories, `1` at least one advisory, `2` the check could not
run. A monitor can alert on `1` and `2`. `/healthz/deep` reports `ok` or `degraded`
for the database, mail checker, notifier, disk and backup, for any HTTP monitor.

## IT alerts

The kit watches itself and alerts IT through the same channels as staff
notifications (ntfy, email, SMS, webhook). Nothing outside the app is needed except,
optionally, a dead-man's-switch service.

1. **Run the watchdog every 5 minutes**, as the user the app runs as, loading the
   app's settings file:

       */5 * * * *  cd /path/to/kit && venv/bin/python -m tools.watchdog --env-file /path/to/app.env

   (or a systemd timer with `OnCalendar=*:0/5` and `EnvironmentFile=` pointing at the
   same file). It checks the database, the mail checker, the notifier, disk space,
   the nightly backup and, if `KIT_HEALTH_URL` is set (for example
   `http://127.0.0.1:8787/healthz`), whether the website answers.
2. **Pick who gets the alerts** on `/admin/notify`: turn on **System alerts for IT**
   for a channel. A problem must persist for two runs before it alerts, repeats
   every 6 hours while it lasts, and a "recovered" follows when it clears. The
   master switch stops these too. Alerts name the check only; details are on
   `/admin/status`.
3. **Cover the case the app cannot report: its own machine going down.** Set
   `KIT_HEARTBEAT_URL` to a dead-man's-switch service (any service that expects a
   regular ping). Each run pings it, with `/fail` appended while something is
   failing; the service alerts when the pings stop.

Exit status of one run: `0` the pass ran (failures are sent as alerts and as a
failing heartbeat), `2` the watchdog could not run. Add `--exit-nonzero-on-failure`
to get `1` when a check is failing, for cron or a monitor that reads exit codes; leave
it off under a systemd timer, or each failing run leaves the unit marked failed. Any HTTP monitor can also watch `/healthz/deep`, which
reports `ok` or `degraded` and the check names, no details.

## Restarting the mail poller

A packet can take several minutes to read, and its AI requests are spent as it
goes. So the mail poller stops gracefully: on the first stop request (SIGTERM, which
`systemctl stop` and `restart` send) it finishes the message, retry or queued read
it is on, starts no new one, and exits. A second SIGTERM stops it at once.

⇒ `systemctl restart` of the poller can take minutes while a packet finishes.
That is by design; nothing is wrong. Its unit needs:

    [Service]
    KillMode=mixed          # the stop signal goes to the poller only, not to OCR it is waiting on
    TimeoutStopSec=25min    # longer than the slowest packet (OCR up to 15 min + AI requests)

One-shot runs (`python -m kit.mailbox` without `--loop`) keep the default behaviour.
