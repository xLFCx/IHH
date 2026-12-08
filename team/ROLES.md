# Who owns what

Five people. The lead reviews and ships everything. Each of the other four owns
one lane. A submission that touches a file outside its lane is not lost: it
waits for the lead instead of being checked automatically.

| Lane | Owns | The job |
|---|---|---|
| design | `kit/static/`, `kit/templates/base.html` | How it looks: colours, type, spacing, the header and footer, phone layout. No inline styles or scripts. |
| ux (user experience) | every other page template, `kit/web.py` | What a coordinator sees and does: wording, order of sections, flows, empty and error states. |
| admin | `kit/admin.py`, `kit/templates/admin/` | Back-office pages for editors: status, the intake log, rule summaries, housekeeping. |
| login | `kit/auth.py`, `kit/templates/auth/` | How editors sign in. Today it is one shared passcode; replace the inside, keep the three names the file documents. |
| lead | everything else | The pipeline, rules, mail intake, dependencies, review, deployment. |

Everyone may add or change `tests/test_*.py`. Nobody but the lead changes
`tests/conftest.py`, `tests/helpers.py`, `requirements.txt` or the scripts.

## Starting points

- design: the Board table touches the screen edge on a phone; there is no dark
  mode; the header wraps awkwardly once signed in.
- ux: a field opens the page text, not the PDF page; the Referrals list has no
  search or filter; a long referral page has no way back to the top.
- admin: `/admin/` is a single status page. Useful next: who changed what,
  recent sign-ins, a view of the rule files.
- login: per-person accounts instead of a shared passcode; sign-in history;
  sign-out everywhere. Keep `current_user`, `editor_required` and `bp`.
