# Contributing with your own Claude Code session

You work on your own computer. You send changed files to the lead through one
small tool. Nothing you send runs anywhere except an isolated test box, and
nothing reaches the live site until the lead has read it and approved it.

## Once

1. The lead gives you three values. Put them in your shell, not in a file:

       export CONTRIB_URL=https://contrib.<the domain>
       export CF_ACCESS_CLIENT_ID=<yours>
       export CF_ACCESS_CLIENT_SECRET=<yours>

2. Download and unpack the kit into a new folder:

       curl -fsS -H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID" \
            -H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET" \
            "$CONTRIB_URL/v1/bundle" -o kit.tar.gz
       mkdir referral-kit && tar -xzf kit.tar.gz -C referral-kit && cd referral-kit

3. Set it up and prove it works before changing anything:

       python3 -m venv venv && venv/bin/pip install -r requirements.txt
       venv/bin/python -m pytest -q                 # everything should pass
       venv/bin/python -m tools.seed --reset && ./venv/bin/python -m kit.run
       python3 -m tools.teamkit init                # records where you started

   The app opens at http://127.0.0.1:8787 with eight invented referrals.

4. Start Claude Code in that folder. It reads `CLAUDE.md` by itself. Read
   `ROLES.md` to see which files are yours.

## Each change

    python3 -m tools.teamkit changes                     # what you changed
    venv/bin/python -m pytest -q                         # must pass
    python3 -m tools.teamkit submit --title "..." --description "why"
    python3 -m tools.teamkit status <id>                 # checks and the lead's note

States you will see: `received` (queued), `checking`, `checks_failed` (read the
output, fix, submit again), `awaiting_review` (the lead has it), `needs_op` (it
touched something outside your lane, the lead decides), `accepted`, `rejected`
(read the note), `stale` (the base moved: download a fresh bundle into a new
folder, redo the change there, submit again).

## Limits

Text files only. At most 40 files and 512 KB per submission, 20 submissions an
hour. Paths must stay inside the kit. Env files are never accepted.
