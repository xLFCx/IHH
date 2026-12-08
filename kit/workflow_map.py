"""The workflow map: every path a referral takes, on one admin page.

The steps and gaps live in rules/workflow_map.json, written by hand and kept free of
packet details, real-packet figures, host names and file paths. The stages, the
allowed moves and the stall times are read from the running kit instead, so that
part of the page cannot drift from the code."""

import json
from pathlib import Path

from flask import Blueprint, abort, render_template, send_file

from kit import appctx, auth, config
from kit.schema import STAGES, TERMINAL, TRANSITIONS

bp = Blueprint("workflow_map", __name__)

MAP_FILE = config.ROOT / "rules" / "workflow_map.json"
# PDF copies for the admin area, cleaned like the map file. They live in kit/assets/,
# which nothing else serves, so the sign-in-checked route below is the only way to them.
PDF_DIR = config.ROOT / "kit" / "assets" / "workflow"
PDFS = {
    "map": ("map.pdf", "Workflow map", "referral-intake-workflow-map.pdf"),
    "workflow": ("workflow.pdf", "Workflow", "referral-intake-workflow.pdf"),
    "backlog": ("backlog.pdf", "Backlog", "referral-intake-backlog.pdf"),
}
STATES = ("live", "building", "gap")
SEVERITIES = ("high", "medium", "low")
CLOSED = ("fixed", "finishing")  # not counted as open, as in the backlog doc


class MapError(ValueError):
    pass


def load(path: Path = MAP_FILE) -> dict:
    """Read the map and check that every step points at a real lane, column and gap."""
    data = json.loads(path.read_text(encoding="utf-8"))
    actors = {a["id"] for a in data["actors"]}
    phases = {p["id"] for p in data["phases"]}
    gaps = {g["id"] for g in data["gaps"]}
    for g in data["gaps"]:
        if g["severity"] not in SEVERITIES:
            raise MapError(f"{g['id']}: severity must be one of {SEVERITIES}")
    for n in data["nodes"]:
        where = f"step {n['title']!r}"
        if n["actor"] not in actors or n["phase"] not in phases:
            raise MapError(f"{where}: unknown actor or phase")
        if n["state"] not in STATES:
            raise MapError(f"{where}: state must be one of {STATES}")
        if n.get("gap") and n["gap"] not in gaps:
            raise MapError(f"{where}: unknown gap {n['gap']}")
    for side in data["side"]:
        for _, state in side["steps"]:
            if state not in STATES:
                raise MapError(f"{side['title']}: state must be one of {STATES}")
    return data


def grid(data: dict) -> list[dict]:
    """One row per actor, one cell per phase, in the file's order."""
    rows = []
    for actor in data["actors"]:
        cells = [
            [
                n
                for n in data["nodes"]
                if n["actor"] == actor["id"] and n["phase"] == phase["id"]
            ]
            for phase in data["phases"]
        ]
        rows.append({"actor": actor, "cells": cells})
    return rows


def stages(thresholds: dict) -> list[dict]:
    return [
        {
            "stage": stage,
            "final": stage in TERMINAL,
            "hours": thresholds.get(stage),
            "next": TRANSITIONS[stage],
        }
        for stage in STAGES
    ]


@bp.get("/admin/workflow")
@auth.admin_required
def page():
    from kit import stage_limits  # admin-set limits win over the file's (G7)

    data = load()
    open_gaps = [g for g in data["gaps"] if g["state"] not in CLOSED]
    return render_template(
        "admin/workflow.html",
        map=data,
        rows=grid(data),
        stages=stages(stage_limits.apply(appctx.conn(), appctx.rules()).stages),
        open_gaps=open_gaps,
        high=[g for g in open_gaps if g["severity"] == "high"],
        pdfs=PDFS,
    )


@bp.get("/admin/workflow/<name>.pdf")
@auth.admin_required
def pdf(name: str):
    if name not in PDFS:
        abort(404)
    filename, _, download = PDFS[name]
    reply = send_file(
        PDF_DIR / filename,
        mimetype="application/pdf",
        as_attachment=False,
        download_name=download,
        max_age=0,
    )
    reply.headers["Cache-Control"] = "private, no-store"
    return reply
