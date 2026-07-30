"""Parallel UI: engineer-centric rather than spend-centric.

Runs alongside the spend dashboard on its own port so the two can be compared
directly. It shares queries.py and the stylesheet on purpose -- the comparison
should be about FRAMING, not about which one someone styled more recently.

The thesis it is testing: the useful unit of analysis is a person or an agent,
not a token. DORA works because four ratios describe a team's delivery
behaviour without anyone reading a log; this asks whether four ratios can
describe how a team works with AI.

What it cannot do yet, stated on the page as well as here: we have no outcome
data. Every metric below counts work STARTED, not work delivered.
"""
import functools
import os
import secrets

import psycopg
from flask import (Flask, g, redirect, render_template, request, session,
                   url_for)

import queries

app = Flask(__name__)
app.secret_key = os.environ.get("UI_SECRET_KEY", secrets.token_hex(32))

UI_PASSWORD = os.environ["UI_PASSWORD"]
ADMIN_DSN = os.environ["UI_ADMIN_DSN"]
DEMO_DSN = os.environ.get("UI_DEMO_DSN", "")


def use_demo():
    if not DEMO_DSN:
        return False
    return session.get("corpus", "demo") != "live"


def conn():
    if "db" not in g:
        g.db = psycopg.connect(DEMO_DSN if use_demo() else ADMIN_DSN)
        with g.db.cursor() as cur:
            queries.load_account_names(cur)
    return g.db


@app.teardown_appcontext
def _close(_exc):
    c = g.pop("db", None)
    if c is not None:
        c.close()


def login_required(fn):
    @functools.wraps(fn)
    def wrap(*a, **kw):
        if not session.get("ok"):
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return wrap


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if secrets.compare_digest(request.form.get("password", ""), UI_PASSWORD):
            session["ok"] = True
            session["tagger"] = (request.form.get("tagger") or "anon").strip()[:60]
            return redirect(request.args.get("next") or url_for("people"))
        error = "Wrong password"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/corpus/<name>")
@login_required
def set_corpus(name):
    session["corpus"] = "demo" if name == "demo" else "live"
    return redirect(request.referrer or url_for("people"))


@app.route("/")
@login_required
def people():
    scope = request.args.get("scope") or "all"
    with conn().cursor() as cur:
        data = queries.people_metrics(cur, scope)
        months = queries.available_months(cur)
        label = queries.scope_summary(cur, scope)
    return render_template("people.html", scope=scope, months=months,
                           scope_label=label, **data)


@app.route("/person/<account>")
@login_required
def person(account):
    scope = request.args.get("scope") or "all"
    with conn().cursor() as cur:
        data = queries.people_metrics(cur, scope)
        activity = queries.person_activity(cur, scope, account)
        months = queries.available_months(cur)
    who = next((p for p in data["people"] if p["account"] == account), None)
    if who is None:
        return "No such account", 404
    return render_template("person.html", scope=scope, months=months, p=who,
                           org=data["org"], activity=activity)


@app.template_filter("money")
def _money(v):
    if v is None:
        return "—"
    v = float(v)
    if v and abs(v) < 0.01:
        return "${:,.4f}".format(v)
    if abs(v) >= 10000:
        return "${:,.0f}".format(v)
    return "${:,.2f}".format(v)


@app.template_filter("pct")
def _pct(v, places=None):
    if v is None:
        return "—"
    if places is not None:
        return "{:.{p}f}%".format(float(v), p=places)
    return ("{:.2f}%" if float(v) < 1 else "{:.1f}%").format(float(v))


@app.template_filter("num")
def _num(v):
    return "—" if v is None else "{:,}".format(int(v))


app.jinja_env.globals["use_demo"] = use_demo
app.jinja_env.globals["demo_available"] = lambda: bool(DEMO_DSN)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8092)
