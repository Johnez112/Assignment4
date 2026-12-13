"""Optional web front end for assignment_4.py (the text menu still works on its own).

All database work is done by the functions in assignment_4.py; this file only shows
their results in a browser. Messages that assignment_4.py prints (for example the
replication messages) are shown at the top of the page.

Run:   python web_ui.py      then open  http://127.0.0.1:5000
Requires Flask:  pip install flask
"""

import contextlib
import io
import os

import psycopg
import pymongo.errors
from flask import Flask, flash, get_flashed_messages, redirect, render_template_string, request, url_for

import assignment_4 as db

app = Flask(__name__)
app.secret_key = os.urandom(16)
PAGE_SIZE = 50


def run(func, *args, answers=()):
    """Call a function from assignment_4.py, answer its questions with `answers`
    and show everything it printed as a message on the next page."""
    answers = list(answers)
    original_ask = db.ask
    db.ask = lambda prompt="": answers.pop(0) if answers else ""
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            result = func(*args)
    finally:
        db.ask = original_ask
    if output.getvalue().strip():
        flash(output.getvalue().strip(), "output")
    return result


def form_value(value):
    return "" if value is None else db.fmt(value)


def summary():
    if not db.pg_ready():
        return None
    pg = db.postgres_db.execute("SELECT count(*) AS total, count(*) FILTER (WHERE replicated) AS both "
                                "FROM transactions").fetchone()
    result = {"pg_total": pg["total"], "pg_both": pg["both"], "mongo_total": None, "mongo_both": None}
    try:
        result["mongo_total"] = db.mongo_collection.count_documents({})
        result["mongo_both"] = db.mongo_collection.count_documents({"replicated": True})
    except pymongo.errors.PyMongoError:
        pass
    return result


# ---------------------------------------------------------------------------
# Page layout
# ---------------------------------------------------------------------------

LAYOUT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Sales data - PostgreSQL + MongoDB</title>
<style>
 body { font-family: Segoe UI, system-ui, sans-serif; margin: 0; background: #f5f6f8; color: #1d2330; }
 header { background: #1d2330; color: #fff; padding: 12px 24px; display: flex; gap: 24px; align-items: center; }
 header b { font-size: 17px; margin-right: 16px; }
 header a { color: #c9d3e6; text-decoration: none; }  header a:hover { color: #fff; }
 main { padding: 20px 24px; max-width: 1300px; }
 .card { background: #fff; border: 1px solid #dde1e8; border-radius: 8px; padding: 16px 18px; margin-bottom: 16px; }
 table { border-collapse: collapse; width: 100%; font-size: 14px; }
 th, td { text-align: left; padding: 5px 8px; border-bottom: 1px solid #eceef2; }
 th { background: #f0f2f5; }
 tr.diff td { background: #fff4e0; }
 input, select, button { font: inherit; padding: 5px 8px; border: 1px solid #c3c9d4; border-radius: 5px; }
 button { background: #2f5bd3; color: #fff; border-color: #2f5bd3; cursor: pointer; }
 button.grey { background: #fff; color: #1d2330; border-color: #c3c9d4; }
 button.red { background: #c62f2f; border-color: #c62f2f; }
 form.inline { display: inline; }
 .badge { padding: 2px 8px; border-radius: 10px; font-size: 12px; font-weight: 600; white-space: nowrap; }
 .SQL { background: #dce7ff; color: #1d3f99; } .NoSQL { background: #dcf5e3; color: #17663a; }
 .Both { background: #ece0ff; color: #5a2a9c; } .Bothx { background: #ffe3c4; color: #8a4a00; }
 .stats { display: flex; gap: 16px; } .stat { flex: 1; } .stat b { font-size: 22px; display: block; }
 pre.msg { background: #eef6ee; border: 1px solid #b9dcb9; padding: 10px; border-radius: 6px; white-space: pre-wrap; margin: 0 0 12px; }
 pre.err { background: #fdecec; border-color: #eab3b3; }
 .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px 16px; }
 .grid label { font-size: 12px; color: #5b6475; display: block; }
 .grid input { width: 100%; box-sizing: border-box; }
 .muted { color: #6b7385; font-size: 13px; }
 a { color: #2f5bd3; }
</style></head><body>
<header><b>Sales data: PostgreSQL (SQL) + MongoDB (NoSQL)</b>
 <a href="{{ url_for('search') }}">Search</a>
 <a href="{{ url_for('new_record') }}">Insert record</a>
 <a href="{{ url_for('replication') }}">Replication</a></header>
<main>
{% for category, text in get_flashed_messages(with_categories=true) %}
 <pre class="msg {{ 'err' if category == 'error' else '' }}">{{ text }}</pre>
{% endfor %}
@@BODY@@
</main></body></html>"""


def page(body, **context):
    return render_template_string(LAYOUT.replace("@@BODY@@", body), fmt=db.fmt, form_value=form_value,
                                  get_flashed_messages=get_flashed_messages, **context)


@app.errorhandler(pymongo.errors.PyMongoError)
def mongo_error(error):
    flash(f"MongoDB error: {error.__class__.__name__}. Is MongoDB running?", "error")
    return page(""), 503


@app.errorhandler(psycopg.Error)
def postgres_error(error):
    flash(f"PostgreSQL error: {error}", "error")
    return page(""), 503


def location_badge():
    return """{% macro badge(loc) %}<span class="badge {{ loc.replace('*', 'x') }}">{{ loc }}</span>{% endmacro %}"""


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

SEARCH_PAGE = location_badge() + """
{% if not stats %}
 <div class="card"><b>The databases are empty.</b>
  <form method="post" action="{{ url_for('load') }}" class="inline"><button>Load the CSV</button></form></div>
{% else %}
<div class="card stats">
 <div class="stat">PostgreSQL<b>{{ stats.pg_total }}</b><span class="muted">{{ stats.pg_total - stats.pg_both }} only here, {{ stats.pg_both }} replicated</span></div>
 <div class="stat">MongoDB<b>{{ stats.mongo_total if stats.mongo_total is not none else 'not reachable' }}</b>
  {% if stats.mongo_total is not none %}<span class="muted">{{ stats.mongo_total - stats.mongo_both }} only here, {{ stats.mongo_both }} replicated</span>{% endif %}</div>
 <div class="stat">Replication<b>{{ 'paused' if paused else 'running' }}</b><span class="muted">{{ pending }} change(s) waiting</span></div>
</div>
<div class="card">
 <form method="post" action="{{ url_for('load') }}" class="inline"
  onsubmit="if (!confirm('Delete all data in both databases and import the CSV again?')) return false; this.querySelector('button').disabled = true; this.querySelector('button').textContent = 'Importing the CSV, please wait...'; return true;">
  <button class="grey">Reset databases and import the CSV</button></form>
 <span class="muted">&nbsp; Reads Sales_transactions_2022_2025.csv: 1/3 of the rows to PostgreSQL, 1/3 to MongoDB, 1/3 to both.</span>
</div>
{% endif %}
<div class="card">
 <form method="get" action="{{ url_for('search') }}">
  <select name="scope">
   {% for value, text in [('all', 'All databases'), ('sql', 'PostgreSQL only'), ('nosql', 'MongoDB only')] %}
    <option value="{{ value }}" {{ 'selected' if scope == value }}>{{ text }}</option>{% endfor %}
  </select>
  <select name="field"><option value="">(every record)</option>
   {% for name, kind in fields %}<option value="{{ name }}" {{ 'selected' if field == name }}>{{ name }}</option>{% endfor %}
  </select>
  <input name="q" value="{{ q }}" size="28" placeholder="smith   =exact   >=2025-12-01   <100">
  <button>Search</button>
 </form>
 <p class="muted">Text fields: part of the value, or <code>=exact</code> (just <code>=</code> finds empty values).
  Numbers and dates: <code>5</code>, <code>&gt;5</code>, <code>&lt;=2024-01-31</code> ...</p>
 <form method="get" action="{{ url_for('open_record') }}">
  <input name="id" placeholder="record_id or Transaction_ID" size="28"> <button class="grey">Open record</button>
 </form>
</div>
{% if records is not none %}
<div class="card">
 <b>{{ title }}: {{ records|length }} record(s)</b>
 {% if counts %}<span class="muted"> &nbsp; PostgreSQL matches {{ counts[0] }}, MongoDB matches {{ counts[1] }}, replicated records counted once</span>{% endif %}
 <table><tr><th>ID</th><th>Stored in</th><th>Transaction_ID</th><th>Date</th><th>Customer</th><th>Product</th>
  <th>Qty</th><th>Sales</th><th>Status</th><th>Version</th></tr>
 {% for r in shown %}
  <tr><td><a href="{{ url_for('record', record_id=r.record_id) }}">{{ r.record_id }}</a></td><td>{{ badge(r._location) }}</td>
   <td>{{ fmt(r.Transaction_ID) }}</td><td>{{ fmt(r.Order_Date) }}</td><td>{{ fmt(r.Customer_Name) }}</td>
   <td>{{ fmt(r.Product_Name) }}</td><td>{{ fmt(r.Quantity) }}</td><td>{{ fmt(r.Sales_Amount) }}</td>
   <td>{{ fmt(r.Order_Status) }}</td><td>{{ r.version }}</td></tr>
 {% endfor %}</table>
 {% if pages > 1 %}<p>Page:
  {% for p in range(1, pages + 1) %}{% if p == page_no %}<b>{{ p }}</b>{% elif p <= 10 or p > pages - 2 or (p - page_no)|abs < 3 %}
   <a href="{{ url_for('search', scope=scope, field=field, q=q, page=p) }}">{{ p }}</a>{% elif p == 11 %} ... {% endif %}{% endfor %}</p>{% endif %}
 {% if star %}<p class="muted"><span class="badge Bothx">Both*</span> the two copies differ right now (replication pending or out of sync)</p>{% endif %}
</div>
{% endif %}"""


@app.route("/")
def search():
    stats = summary()
    scope = request.args.get("scope", "all")
    field = request.args.get("field", "")
    q = request.args.get("q", "")
    page_no = max(1, request.args.get("page", 1, type=int))
    records, counts, title = None, None, ""
    if stats and "scope" in request.args:
        condition = None
        if field in db.FIELD_TYPES:
            try:
                condition = db.make_condition(field, q)
            except ValueError:
                flash(f"'{q}' is not a valid {db.FIELD_TYPES[field]} value for {field}.", "error")
                scope = "invalid"
        if scope == "invalid":
            scope = request.args["scope"]
        elif scope == "sql":
            records, title = db.pg_search(condition), "PostgreSQL"
            for r in records:
                r["_location"] = db.label(r, "sql")
        elif scope == "nosql":
            records, title = db.mongo_search(condition), "MongoDB"
            for r in records:
                r["_location"] = db.label(r, "nosql")
        else:
            records, pg_count, mongo_count, error = db.combined_search(condition)
            title, counts = "All databases", (pg_count, mongo_count)
            if error:
                flash(f"MongoDB is not reachable, showing PostgreSQL results only ({error}).", "error")
    pages = (len(records) + PAGE_SIZE - 1) // PAGE_SIZE if records else 0
    shown = records[(page_no - 1) * PAGE_SIZE: page_no * PAGE_SIZE] if records else []
    pending = db.pending_count() if stats else 0
    return page(SEARCH_PAGE, stats=stats, scope=scope, field=field, q=q, fields=db.SEARCH_FIELDS,
                records=records, shown=shown, counts=counts, title=title, pages=pages, page_no=page_no,
                star=any(r["_location"] == "Both*" for r in shown), paused=db.replication_paused,
                pending=pending)


@app.route("/load", methods=["POST"])
def load():
    run(db.initialize_dbs)
    return redirect(url_for("search"))


@app.route("/open")
def open_record():
    answer = request.args.get("id", "").strip()
    ids = db.find_record_ids(answer) if answer else []
    if len(ids) == 1:
        return redirect(url_for("record", record_id=ids[0]))
    if ids:
        flash(f"Transaction_ID {answer} is used by several records: {ids}", "output")
    else:
        flash(f"Nothing found for '{answer}'.", "error")
    return redirect(url_for("search"))


# ---------------------------------------------------------------------------
# One record: view, update, delete
# ---------------------------------------------------------------------------

RECORD_PAGE = location_badge() + """
<div class="card">
 <h2 style="margin-top:0">Record {{ record_id }} {{ badge(location) }}</h2>
 <table><tr><th>Field</th><th>PostgreSQL</th><th>MongoDB</th></tr>
 {% for f in compare_fields %}
  {% set a = fmt(pg[f]) if pg else '(not stored)' %}{% set b = fmt(mongo[f]) if mongo else mongo_note %}
  <tr class="{{ 'diff' if pg and mongo and f != 'last_modified' and pg[f] != mongo[f] }}">
   <td>{{ f }}</td><td>{{ a }}</td><td>{{ b }}</td></tr>
 {% endfor %}</table>
 {% if location == 'Both' %}<p class="muted">Highlighted rows differ between the two copies.</p>{% endif %}
</div>
<div class="card">
 <h3 style="margin-top:0">Edit</h3>
 <p class="muted">{% if location == 'Both' %}Replicated record: the change is saved in PostgreSQL (primary) and sent to MongoDB through the replication log.
  {% elif location == 'SQL' %}Stored only in PostgreSQL.{% else %}Stored only in MongoDB.{% endif %} Empty field = NULL.</p>
 <form method="post" action="{{ url_for('update', record_id=record_id) }}">
  <div class="grid">{% for name, kind in fields %}
   <div><label>{{ name }} ({{ kind }})</label><input name="{{ name }}" value="{{ form_value(current[name]) }}"></div>{% endfor %}</div>
  <p><button>Save changes</button></p>
 </form>
 <form method="post" action="{{ url_for('delete', record_id=record_id) }}" onsubmit="return confirm('Delete record {{ record_id }}?')">
  <button class="red">Delete record</button>
  <a href="{{ url_for('new_record', copy=record_id) }}">Insert a new record based on this one</a>
 </form>
</div>"""


@app.route("/record/<int:record_id>")
def record(record_id):
    pg = db.pg_get(record_id)
    try:
        mongo, mongo_note = db.mongo_get(record_id), "(not stored)"
    except pymongo.errors.PyMongoError:
        mongo, mongo_note = None, "(MongoDB not reachable)"
    if pg is None and mongo is None:
        flash(f"Record {record_id} does not exist.", "error")
        return redirect(url_for("search"))
    current = pg or mongo
    location = "Both" if current["replicated"] else ("SQL" if pg else "NoSQL")
    return page(RECORD_PAGE, record_id=record_id, pg=pg, mongo=mongo, mongo_note=mongo_note, current=current,
                location=location, fields=db.FIELDS,
                compare_fields=db.FIELD_NAMES + ["version", "replicated", "last_modified"])


def read_form_fields(errors):
    values = {}
    for name in db.FIELD_NAMES:
        text = request.form.get(name, "")
        try:
            values[name] = db.parse_value(name, text)
        except ValueError:
            errors.append(f"{name}: '{text}' is not a valid {db.FIELD_TYPES[name]} value")
    return values


@app.route("/record/<int:record_id>/update", methods=["POST"])
def update(record_id):
    current = db.pg_get(record_id) or db.mongo_get(record_id)
    if current is None:
        flash(f"Record {record_id} does not exist.", "error")
        return redirect(url_for("search"))
    errors = []
    values = read_form_fields(errors)
    if errors:
        flash("Not saved:\n" + "\n".join(errors), "error")
        return redirect(url_for("record", record_id=record_id))
    changes = {f: v for f, v in values.items() if v != current[f]}
    if not changes:
        flash("Nothing changed.", "output")
    else:
        flash("\n".join(f"{f}: {db.fmt(current[f])} -> {db.fmt(v)}" for f, v in changes.items()), "output")
        run(db.update_record, record_id, changes)
    return redirect(url_for("record", record_id=record_id))


@app.route("/record/<int:record_id>/delete", methods=["POST"])
def delete(record_id):
    run(db.delete_record, record_id)
    return redirect(url_for("search"))


# ---------------------------------------------------------------------------
# Insert
# ---------------------------------------------------------------------------

NEW_PAGE = """
<div class="card">
 <h2 style="margin-top:0">Insert a record</h2>
 <form method="post">
  <p>Store in:
   <label><input type="radio" name="placement" value="sql" checked> PostgreSQL only</label>
   <label><input type="radio" name="placement" value="nosql"> MongoDB only</label>
   <label><input type="radio" name="placement" value="both"> Both (replicated)</label></p>
  <div class="grid">{% for name, kind in fields %}
   <div><label>{{ name }} ({{ kind }})</label><input name="{{ name }}" value="{{ form_value(template[name]) }}"></div>{% endfor %}</div>
  <p><button>Insert</button></p>
 </form>
</div>"""


@app.route("/new", methods=["GET", "POST"])
def new_record():
    if request.method == "POST":
        placement = request.form.get("placement")
        errors = []
        values = read_form_fields(errors)
        if errors or placement not in ("sql", "nosql", "both"):
            flash("Not saved:\n" + "\n".join(errors or ["choose where to store the record"]), "error")
            return page(NEW_PAGE, fields=db.FIELDS, template=values)
        values["record_id"] = db.next_record_id()
        run(db.insert_record, values, placement)
        return redirect(url_for("record", record_id=values["record_id"]))
    template = {name: None for name in db.FIELD_NAMES}
    copy_id = request.args.get("copy", type=int)
    if copy_id:
        source = db.pg_get(copy_id) or db.mongo_get(copy_id)
        if source:
            template.update({name: source[name] for name in db.FIELD_NAMES})
    return page(NEW_PAGE, fields=db.FIELDS, template=template)


# ---------------------------------------------------------------------------
# Replication
# ---------------------------------------------------------------------------

REPLICATION_PAGE = """
<div class="card">
 <h2 style="margin-top:0">Replication</h2>
 <p>Primary: <b>PostgreSQL</b> &nbsp; Replica: <b>MongoDB</b> &nbsp; Status: <b>{{ 'PAUSED' if paused else 'running' }}</b>
  &nbsp; Log: {{ counts.get('APPLIED', 0) }} applied, <b>{{ counts.get('PENDING', 0) }} pending</b></p>
 <form method="post" action="{{ url_for('replication_toggle') }}" class="inline">
  <button class="grey">{{ 'Resume replication' if paused else 'Pause replication' }}</button></form>
 <form method="post" action="{{ url_for('replication_run') }}" class="inline"><button class="grey">Run replication now</button></form>
 <form method="post" action="{{ url_for('replication_check') }}" class="inline"><button class="grey">Consistency check</button></form>
 <form method="post" action="{{ url_for('replication_repair') }}" class="inline"
  onsubmit="return confirm('Copy every differing replicated record from PostgreSQL to MongoDB?')">
  <button class="grey">Check and repair MongoDB</button></form>
 <p class="muted">Every change to a replicated record is saved in PostgreSQL together with a replication_log entry
  (one transaction). The log is applied to MongoDB in order; an entry becomes APPLIED only after MongoDB accepted it.
  While paused or while MongoDB is down, entries stay PENDING. MongoDB only accepts a newer version than it has.</p>
</div>
<div class="card">
 <b>Replication log (latest 25)</b>
 <table><tr><th>Log</th><th>Record</th><th>Operation</th><th>Version</th><th>Status</th><th>Created</th><th>Applied</th><th>Changes</th></tr>
 {% for row in log %}
  <tr><td>{{ row.log_id }}</td><td><a href="{{ url_for('record', record_id=row.record_id) }}">{{ row.record_id }}</a></td>
   <td>{{ row.operation }}</td><td>{{ row.version }}</td><td><b>{{ row.status }}</b></td><td>{{ fmt(row.created_at) }}</td>
   <td>{{ fmt(row.applied_at) }}</td>
   <td>{% if row.operation == 'UPDATE' %}{% for k, v in row.payload.changes.items() %}{{ k }} = {{ fmt(v) }}<br>{% endfor %}
       {% elif row.operation == 'INSERT' %}new record{% endif %}</td></tr>
 {% else %}<tr><td colspan="8" class="muted">No changes to replicated records yet.</td></tr>{% endfor %}
 </table>
</div>"""


@app.route("/replication")
def replication():
    counts = {row["status"]: row["n"] for row in db.postgres_db.execute(
        "SELECT status, count(*) AS n FROM replication_log GROUP BY status")}
    log = db.postgres_db.execute("SELECT * FROM replication_log ORDER BY log_id DESC LIMIT 25").fetchall()
    return page(REPLICATION_PAGE, paused=db.replication_paused, counts=counts, log=log)


@app.route("/replication/toggle", methods=["POST"])
def replication_toggle():
    run(db.toggle_replication)
    return redirect(url_for("replication"))


@app.route("/replication/run", methods=["POST"])
def replication_run():
    run(db.replicate)
    return redirect(url_for("replication"))


@app.route("/replication/check", methods=["POST"])
def replication_check():
    run(db.consistency_check, answers=["n"])
    return redirect(url_for("replication"))


@app.route("/replication/repair", methods=["POST"])
def replication_repair():
    run(db.consistency_check, answers=["y"])
    return redirect(url_for("replication"))


if __name__ == "__main__":
    if db.pg_ready():
        try:
            db.replicate(quiet=True)    # send anything left over from the last run
        except (psycopg.Error, pymongo.errors.PyMongoError):
            pass
    print("Open http://127.0.0.1:5000 in your browser (Ctrl+C stops the server).")
    app.run(host="127.0.0.1", port=5000, threaded=False)
