"""The pages. Phone first. Anyone may read; changing anything needs an editor."""

import json
import uuid
from pathlib import Path

from flask import (
    Flask,
    abort,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from kit import admin, appctx, ask, auth, config, documents, limits, pdftext
from kit import pipeline
from kit import needs, prompts, security, shiftnote, timefmt, tracker, version

UPLOADS_PER_HOUR = 10  # per visitor address
UPLOADS_PER_DAY = 200  # everyone together
QUESTIONS_PER_HOUR = 30  # per editor


# Words that read wrong when only the first letter is capitalised ("Id documents").
_ACRONYMS = {
    "id": "ID",
    "tb": "TB",
    "iv": "IV",
    "adl": "ADL",
    "adls": "ADLs",
    "dob": "DOB",
    "lvn": "LVN",
    "rn": "RN",
    "pdf": "PDF",
    "dv": "DV",
    "oc": "OC",
    "snf": "SNF",
    "dkim": "DKIM",
}


def label(value) -> str:
    words = str(value).replace("_", " ").capitalize().split(" ")
    return " ".join(_ACRONYMS.get(w.lower(), w) for w in words)


def create_app(settings, rules) -> Flask:
    app = Flask(__name__)
    limit_mb = settings.max_pdf_bytes // (1024 * 1024)
    app.config["MAX_CONTENT_LENGTH"] = settings.max_pdf_bytes + 1024 * 1024
    app.jinja_env.filters["label"] = label
    app.jinja_env.filters["pacific"] = timefmt.pacific
    from kit import outcomes  # G9: counts for the Outcomes section on /admin/status

    app.jinja_env.globals["outcome_summary"] = outcomes.summary_for_page
    from kit import readqueue  # G11: "Queued for reading" on the referral page

    app.jinja_env.globals["read_queued"] = lambda rid: readqueue.is_queued(
        appctx.conn(), rid
    )
    # G17: choices for the withdrawal fields in the stage form
    app.jinja_env.globals["withdraw_reasons"] = lambda: outcomes.WITHDRAW_REASONS
    app.jinja_env.globals["withdrawn_by_choices"] = lambda: outcomes.WITHDRAWN_BY
    app.extensions["kit"] = {
        "settings": settings,
        "rules": rules,
        "version": version.tree_id(config.ROOT),
    }
    security.init_app(app, settings)
    app.teardown_appcontext(appctx.close)
    app.register_blueprint(auth.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(admin.held_bp)  # G6: /mail/held for coordinators
    app.register_blueprint(shiftnote.bp)
    app.register_blueprint(needs.bp)
    app.register_blueprint(documents.bp)
    from kit import followup

    app.register_blueprint(followup.bp)
    from kit import notify_admin

    app.register_blueprint(notify_admin.bp)
    from kit import status as system_status  # "status" is a local name below

    app.register_blueprint(system_status.bp)
    from kit import workflow_map

    app.register_blueprint(workflow_map.bp)
    from kit import movein  # G23: move-in checklist between accepted and placed

    app.register_blueprint(movein.bp)
    from kit import deck

    app.register_blueprint(deck.bp)
    from kit import agreement  # G21, root-ce

    app.register_blueprint(agreement.bp)
    conn = appctx.conn

    @app.context_processor
    def common():
        return {
            "title": settings.title,
            "extract_mode": settings.extract_mode,
            "email_enabled": settings.email_enabled,
        }

    def log_upload(filename: str, outcome: str, reason: str, ids: list[int]) -> None:
        with conn():
            conn().execute(
                "INSERT INTO intake_message (message_id, source, sender, subject,"
                " received_at, outcome, reason, referral_ids)"
                " VALUES (?, 'upload', ?, ?, ?, ?, ?, ?)",
                (
                    f"upload-{uuid.uuid4().hex}",
                    auth.current_user() or "",
                    (filename or "")[:200],
                    tracker.iso(tracker.utcnow()),
                    outcome,
                    reason,
                    ",".join(str(i) for i in ids),
                ),
            )

    def document_or_404(rid: int):
        doc = (
            conn()
            .execute("SELECT * FROM document WHERE referral_id = ?", (rid,))
            .fetchone()
        )
        if doc is None:
            abort(404)
        return doc

    def upload_page(error, status):
        page = render_template("upload.html", error=error, limit_mb=limit_mb)
        return page, status

    @app.get("/")
    def home():
        if auth.current_user() is None:
            return redirect(url_for("auth.signin"))
        return redirect(url_for("referrals"))

    @app.get("/healthz")
    def healthz():
        conn().execute("SELECT 1").fetchone()
        return "ok", 200, {"Content-Type": "text/plain"}

    @app.get("/version")
    def version_info():
        return {"version": app.extensions["kit"]["version"]}

    @app.get("/referrals")
    @auth.signin_required
    def referrals():
        return render_template(
            "referrals.html", rows=pipeline.list_views(conn(), rules)
        )

    @app.get("/referrals/<int:rid>")
    @auth.signin_required
    def referral(rid: int):
        view = pipeline.load_view(conn(), rules, rid)
        if view is None:
            abort(404)
        asked = []
        if auth.current_user():
            rows = conn().execute(
                "SELECT * FROM question WHERE referral_id = ? ORDER BY id DESC LIMIT 5",
                (rid,),
            )
            asked = [dict(row, answer=json.loads(row["answer_json"])) for row in rows]
        from kit import review

        return render_template(
            "referral.html",
            v=view,
            rid=rid,
            asked=asked,
            prompt_list=rules.prompts,
            reviews=review.for_referral(conn(), rid),
        )

    def notice(heading: str, text: str, status: int, back: str):
        page = render_template("message.html", heading=heading, message=text, back=back)
        return page, status

    @app.post("/referrals/<int:rid>/ask")
    @auth.editor_required
    def ask_question(rid: int):
        view = pipeline.load_view(conn(), rules, rid)
        if view is None:
            abort(404)
        back = url_for("referral", rid=rid)
        question = " ".join(request.form.get("question", "").split())
        if not 5 <= len(question) <= 300 or not question.isprintable():
            return notice(
                "That question cannot be asked",
                "Write one question of 5 to 300 characters.",
                400,
                back,
            )
        if not view["processed"]:
            return notice(
                "Not read yet", "This packet has not been read yet.", 400, back
            )
        who = auth.current_user()
        if not limits.allow(conn(), f"ask:{who}", QUESTIONS_PER_HOUR, 3600):
            return notice(
                "Too many questions", "Wait a while and ask again.", 429, back
            )
        if settings.extract_mode == "live":

            def allow() -> bool:
                return limits.allow(
                    conn(), "live_request", settings.daily_live_limit, 86400
                )

            try:
                texts = pdftext.page_texts(documents.view_path(conn(), settings, rid))
                answer = ask.answer_live(question, texts, settings, None, allow)
            except ask.AskError as exc:
                return notice("No answer this time", str(exc), 503, back)
        else:
            answer = ask.answer_saved(question, view["fields"])
        with conn():
            conn().execute(
                "INSERT INTO question (referral_id, asked_by, asked_at, question,"
                " mode, answer_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    rid,
                    who,
                    tracker.iso(tracker.utcnow()),
                    question,
                    answer["mode"],
                    json.dumps(answer),
                ),
            )
        return redirect(back + "#ask")

    @app.get("/guide")
    @auth.signin_required
    def guide():
        return render_template("guide.html")

    @app.get("/prompts")
    @auth.signin_required
    def prompt_library():
        return render_template("prompts.html", prompt_list=rules.prompts)

    @app.get("/referrals/<int:rid>/prompts/<pid>")
    @auth.editor_required
    def prompt_for(rid: int, pid: str):
        view = pipeline.load_view(conn(), rules, rid)
        entry = next((p for p in rules.prompts if p["id"] == pid), None)
        if view is None or entry is None:
            abort(404)
        return render_template(
            "prompt_filled.html", entry=entry, rid=rid, text=prompts.fill(entry, view)
        )

    @app.post("/referrals/<int:rid>/stage")
    @auth.editor_required
    def set_stage(rid: int):
        from kit import outcomes  # G9: reasons for declines, details of placements
        from kit import review  # G4: clinical sign-off on accepting

        stage = request.form.get("stage", "")
        blocker = request.form.get("blocker", "").strip()[:300]
        reviewer = ""
        try:
            if review.required(stage):
                reviewer = review.from_form(request.form)
            with conn():
                # G9 first, so a refused reason leaves nothing written: record()
                # may run executescript, which commits whatever is pending.
                outcomes.record(
                    conn(), rules, rid, stage, request.form, auth.current_user()
                )
                # G17: a withdrawal's history line leads with its reason and who.
                blocker = outcomes.history_note(stage, request.form, blocker)
                tracker.set_stage(conn(), rid, stage, auth.current_user(), blocker)
                if reviewer:
                    event = conn().execute("SELECT last_insert_rowid()").fetchone()[0]
                    review.record(conn(), event, reviewer, auth.current_user())
        except LookupError:
            abort(404)
        except ValueError as exc:
            page = render_template(
                "message.html",
                heading="That move is not allowed",
                message=str(exc),
                back=url_for("referral", rid=rid),
            )
            return page, 400
        return redirect(url_for("referral", rid=rid))

    @app.post("/referrals/<int:rid>/retry")
    @auth.editor_required
    def retry(rid: int):
        document_or_404(rid)
        from kit import (
            readqueue,
        )  # G11: in live mode the poller reads it, not this request

        readqueue.read_or_queue(conn(), settings, rules, rid)
        return redirect(url_for("referral", rid=rid))

    @app.get("/referrals/<int:rid>/pdf")
    @auth.signin_required
    def pdf(rid: int):
        doc = document_or_404(rid)
        # With follow-up documents this is the combined PDF, matching page numbers.
        path = documents.view_path(conn(), settings, rid)
        name = doc["filename"] if path == Path(doc["path"]) else f"referral-{rid}.pdf"
        return send_file(path, mimetype="application/pdf", download_name=name)

    @app.get("/referrals/<int:rid>/page/<int:number>")
    @auth.signin_required
    def page(rid: int, number: int):
        document_or_404(rid)
        try:
            texts = pdftext.page_texts(documents.view_path(conn(), settings, rid))
        except Exception:
            # Some PDFs open but have pages pypdf cannot decode. Say so, plainly.
            total = (
                conn()
                .execute("SELECT page_count FROM referral WHERE id = ?", (rid,))
                .fetchone()[0]
            )
            if not 1 <= number <= total:
                abort(404)
            return render_template(
                "page.html",
                rid=rid,
                number=number,
                total=total,
                text="",
                unreadable=True,
            )
        if not 1 <= number <= len(texts):
            abort(404)
        return render_template(
            "page.html",
            rid=rid,
            number=number,
            total=len(texts),
            text=texts[number - 1],
        )

    @app.get("/board")
    @auth.signin_required
    def board():
        from kit import discharge  # G18: soonest expected discharge first
        from kit import stage_limits  # G7: admin-set limits override stages.yaml

        limits = stage_limits.apply(conn(), rules).stages
        known = discharge.dates(conn())
        rows = tracker.board(conn(), limits, tracker.utcnow())
        for row in rows:
            row["stalled"].sort(key=lambda rid: discharge.sort_key(known, rid))
        stalled = [r for r in pipeline.list_views(conn(), rules) if r["stalled"]]
        for r in stalled:
            r["discharge"] = known.get(r["id"])
        # Soonest discharge first, unknown last; longest wait first among equals.
        stalled.sort(
            key=lambda r: (discharge.sort_key(known, r["id"])[:2], -r["hours"])
        )
        return render_template(
            "board.html",
            rows=rows,
            stalled=stalled,
            limits_set_by_rcp=stage_limits.all_set(conn(), rules.stages),
        )

    @app.get("/intake")
    @auth.editor_required
    def intake():
        rows = (
            conn()
            .execute("SELECT * FROM intake_message ORDER BY received_at DESC LIMIT 100")
            .fetchall()
        )
        return render_template("intake.html", rows=rows)

    @app.route("/upload", methods=["GET", "POST"])
    @auth.editor_required
    def upload():
        if request.method == "GET":
            return upload_page(None, 200)
        file = request.files.get("packet")
        if file is None or not file.filename:
            return upload_page("Choose a PDF file first.", 400)
        mine = f"upload:{security.client_ip()}"
        if not (
            limits.allow(conn(), mine, UPLOADS_PER_HOUR, 3600)
            and limits.allow(conn(), "upload:all", UPLOADS_PER_DAY, 86400)
        ):
            return upload_page("Too many uploads for now. Try again later.", 429)
        data = file.read()
        try:
            rid, created = pipeline.ingest_pdf(
                conn(), settings, data, file.filename, "upload"
            )
        except pdftext.PdfRejected as exc:
            log_upload(file.filename, "rejected", str(exc), [])
            return upload_page(f"That file was not accepted: {exc}.", 400)
        if created:
            from kit import readqueue  # G11: in live mode the poller reads it

            readqueue.read_or_queue(conn(), settings, rules, rid)
        log_upload(
            file.filename,
            "accepted",
            "" if created else f"same PDF as referral {rid}",
            [rid],
        )
        return redirect(url_for("referral", rid=rid))

    @app.errorhandler(413)
    def too_large(_exc):
        return upload_page(f"That file is larger than {limit_mb} MB.", 413)

    return app
