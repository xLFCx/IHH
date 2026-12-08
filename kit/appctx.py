"""What any module needs during a request: settings, rules, one DB connection."""

from flask import current_app, g

from kit import db as kitdb


def kit() -> dict:
    return current_app.extensions["kit"]


def settings():
    return kit()["settings"]


def rules():
    return kit()["rules"]


def conn():
    if "conn" not in g:
        g.conn = kitdb.connect(settings().db_path)
    return g.conn


def close(_exc=None) -> None:
    connection = g.pop("conn", None)
    if connection is not None:
        connection.close()
