"""Assignment 4 - one program, two databases: PostgreSQL (SQL) + MongoDB (NoSQL).

Create a program that uses a NoSQL and an SQL database.
Add the attached CSV file as data to your databases so that
1/3 exists in the NoSQL database,
1/3 exists in the SQL database and
1/3 exists in both.
Implement a front where
a user can search for all data that exists in the databases and individually each database.
Allow the user to modify the data and implement a replication protocol in your system.


DATA PLACEMENT
  Every CSV row gets a record_id (its row number, 1..18045). record_id is the key in
  both databases (PostgreSQL primary key, MongoDB _id). Transaction_ID can't be the key
  because the CSV has 45 exact duplicate rows.
      record_id % 3 == 1  ->  PostgreSQL only        (6015 rows)
      record_id % 3 == 2  ->  MongoDB only           (6015 rows)
      record_id % 3 == 0  ->  both, replicated       (6015 rows)
  Every copy also stores: version (starts at 1, +1 on each change), last_modified, and
  replicated (true for the rows that live in both databases).

REPLICATION PROTOCOL  (primary copy, log based)
  1. PostgreSQL is the PRIMARY for replicated records, MongoDB is the REPLICA.
     Every change to a replicated record goes to the primary first, whichever database
     the user is looking at.
  2. The primary row and an entry in the replication_log table (operation, changed
     fields, new version) are written in ONE PostgreSQL transaction. Either both are
     saved or neither is, so no change can get lost.
  3. The log is applied to MongoDB in log order (log_id). An entry is marked APPLIED
     only after MongoDB has accepted it. If MongoDB is down (or replication is paused)
     the entries stay PENDING and are sent later: from the menu, or when the program
     starts.
  4. Applying is idempotent: the replica only accepts an UPDATE whose version is newer
     than its own copy, so sending an entry twice or late never rolls data back.
  5. Anti-entropy: the consistency check compares every replicated record in both
     databases and can repair the replica from the primary.

Requirements:  pip install pymongo "psycopg[binary]"
The CSV file must be in the same folder as this script.
"""

import csv
import datetime
import glob
import os
import re

# If the psycopg-binary DLL is blocked (Windows Smart App Control) psycopg falls back to
# the libpq.dll that comes with PostgreSQL. Add PostgreSQL's bin folder to PATH so it is found.
if os.name == "nt":
    for pg_bin in sorted(glob.glob(r"C:\Program Files\PostgreSQL\*\bin"), reverse=True):
        os.environ["PATH"] = pg_bin + os.pathsep + os.environ.get("PATH", "")
        break

import psycopg
import pymongo
import pymongo.errors
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


CSV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Sales_transactions_2022_2025.csv")

# Database connections (environment variables can override the defaults)
postgres_db = psycopg.connect(
    host=os.getenv("PG_HOST", "localhost"),
    port=os.getenv("PG_PORT", "5432"),
    dbname=os.getenv("PG_DBNAME", "assignment_4"),
    user=os.getenv("PG_USER", "postgres"),
    password=os.getenv("PG_PASSWORD", "admin"),
    autocommit=True,           # writes that belong together use postgres_db.transaction()
    row_factory=dict_row,
)

mongo_connection = pymongo.MongoClient(os.getenv("MONGO_URI", "mongodb://localhost:27017"),
                                       serverSelectionTimeoutMS=10000, tz_aware=True)
mongo_db = mongo_connection[os.getenv("MONGO_DBNAME", "assignment_4")]
mongo_collection = mongo_db["transactions"]


# ---------------------------------------------------------------------------
# Columns and value conversion
# ---------------------------------------------------------------------------

FIELDS = [
    ("Transaction_ID", "text"), ("Order_ID", "text"), ("Customer_ID", "text"),
    ("Customer_Name", "text"), ("Customer_Age", "int"), ("Customer_Gender", "text"),
    ("Customer_Segment", "text"), ("Order_Date", "date"), ("Order_Time", "time"),
    ("Sales_Channel", "text"), ("Store_ID", "text"), ("Store_Name", "text"),
    ("Country", "text"), ("Region", "text"), ("City", "text"), ("Product_ID", "text"),
    ("Product_Name", "text"), ("Product_Category", "text"), ("Product_Subcategory", "text"),
    ("Quantity", "int"), ("Unit_Price", "num"), ("Discount_Percentage", "num"),
    ("Sales_Amount", "num"), ("Cost_Amount", "num"), ("Profit", "num"),
    ("Payment_Method", "text"), ("Order_Status", "text"), ("Shipping_Method", "text"),
    ("Delivery_Days", "int"), ("Return_Flag", "text"), ("Return_Reason", "text"),
    ("Sales_Representative", "text"), ("Promotion_Code", "text"),
    ("Customer_Rating", "num"), ("Inventory_Level", "int"), ("Order_Year", "int"),
]
FIELD_NAMES = [name for name, _ in FIELDS]
FIELD_TYPES = dict(FIELDS)
FIELD_TYPES["record_id"] = "int"
SEARCH_FIELDS = [("record_id", "int")] + FIELDS
SQL_TYPES = {"text": "TEXT", "int": "INTEGER", "num": "NUMERIC(12,2)", "date": "DATE", "time": "TIME"}

# record_id % 3 -> where the row is stored
PLACEMENT = {1: "sql", 2: "nosql", 0: "both"}
LOCATION_LABEL = {"sql": "SQL", "nosql": "NoSQL", "both": "Both"}

replication_paused = False


def parse_value(field, text):
    """Turn text (from the CSV or typed by the user) into the value stored in the databases.
    Dates and times are kept as ISO strings; empty text means NULL. Raises ValueError."""
    text = (text or "").strip()
    if text == "" or text.upper() == "NULL":
        return None
    kind = FIELD_TYPES[field]
    if kind == "int":
        return int(float(text))
    if kind == "num":
        return round(float(text), 2)
    if kind == "date":
        return datetime.date.fromisoformat(text).isoformat()
    if kind == "time":
        return datetime.time.fromisoformat(text).isoformat()
    return text


def col(field):
    """PostgreSQL column name for a field."""
    return sql.Identifier(field.lower())


def to_pg(field, value):
    if value is None:
        return None
    kind = FIELD_TYPES[field]
    if kind == "date":
        return datetime.date.fromisoformat(value)
    if kind == "time":
        return datetime.time.fromisoformat(value)
    return value


def from_pg(value):
    if value is None:
        return None
    if isinstance(value, (datetime.date, datetime.time)) and not isinstance(value, datetime.datetime):
        return value.isoformat()
    if hasattr(value, "is_finite"):        # Decimal
        return float(value)
    return value


def pg_row_to_record(row):
    record = {"record_id": row["record_id"]}
    for field in FIELD_NAMES:
        record[field] = from_pg(row[field.lower()])
    record["version"] = row["version"]
    record["replicated"] = row["replicated"]
    record["last_modified"] = row["last_modified"]
    return record


def mongo_to_record(doc):
    record = {"record_id": doc["_id"]}
    for field in FIELD_NAMES:
        record[field] = doc.get(field)
    record["version"] = doc.get("version")
    record["replicated"] = doc.get("replicated", False)
    record["last_modified"] = doc.get("last_modified")
    return record


def record_to_mongo(record):
    doc = {"_id": record["record_id"], "record_id": record["record_id"]}
    for field in FIELD_NAMES:
        doc[field] = record.get(field)
    doc["version"] = record["version"]
    doc["replicated"] = record["replicated"]
    doc["last_modified"] = record["last_modified"]
    return doc


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


# ---------------------------------------------------------------------------
# Creating the databases and loading the CSV
# ---------------------------------------------------------------------------

def create_pg_schema():
    columns = sql.SQL(", ").join(
        sql.SQL("{} {}").format(col(name), sql.SQL(SQL_TYPES[kind])) for name, kind in FIELDS)
    postgres_db.execute("DROP TABLE IF EXISTS replication_log")
    postgres_db.execute("DROP TABLE IF EXISTS transactions")
    postgres_db.execute(sql.SQL(
        "CREATE TABLE transactions ("
        " record_id INTEGER PRIMARY KEY, {},"
        " version INTEGER NOT NULL DEFAULT 1,"
        " replicated BOOLEAN NOT NULL DEFAULT FALSE,"
        " last_modified TIMESTAMPTZ NOT NULL DEFAULT now())").format(columns))
    postgres_db.execute("CREATE INDEX ON transactions (transaction_id)")
    postgres_db.execute(
        "CREATE TABLE replication_log ("
        " log_id BIGSERIAL PRIMARY KEY,"
        " record_id INTEGER NOT NULL,"
        " operation TEXT NOT NULL CHECK (operation IN ('INSERT', 'UPDATE', 'DELETE')),"
        " payload JSONB,"
        " version INTEGER NOT NULL,"
        " status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'APPLIED')),"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " applied_at TIMESTAMPTZ,"
        " error TEXT)")


def initialize_dbs():
    with open(CSV_FILE, mode="r", newline="", encoding="utf-8") as csvfile:
        rows = list(csv.DictReader(csvfile))

    loaded_at = now_utc()
    pg_rows = []
    mongo_docs = []
    for record_id, row in enumerate(rows, start=1):
        record = {"record_id": record_id}
        for field in FIELD_NAMES:
            record[field] = parse_value(field, row[field])
        placement = PLACEMENT[record_id % 3]
        record["version"] = 1
        record["replicated"] = placement == "both"
        record["last_modified"] = loaded_at
        if placement in ("sql", "both"):
            pg_rows.append(record)
        if placement in ("nosql", "both"):
            mongo_docs.append(record_to_mongo(record))

    print("Creating PostgreSQL tables...")
    create_pg_schema()
    columns = ["record_id"] + FIELD_NAMES + ["version", "replicated", "last_modified"]
    copy_sql = sql.SQL("COPY transactions ({}) FROM STDIN").format(
        sql.SQL(", ").join(col(c) for c in columns))
    with postgres_db.cursor() as cur:
        with cur.copy(copy_sql) as copy:
            for record in pg_rows:
                copy.write_row([to_pg(c, record[c]) if c in FIELD_NAMES else record[c] for c in columns])

    print("Loading MongoDB collection...")
    mongo_collection.drop()
    mongo_collection.insert_many(mongo_docs)
    mongo_collection.create_index("Transaction_ID")
    mongo_collection.create_index("replicated")

    print(f"Loaded {len(rows)} CSV rows: {len(pg_rows)} rows in PostgreSQL, "
          f"{len(mongo_docs)} documents in MongoDB "
          f"({sum(r['replicated'] for r in pg_rows)} of them stored in both).")


def pg_ready():
    # Both tables must exist (an older 'transactions' table without the log is reloaded too).
    tables = postgres_db.execute("SELECT to_regclass('transactions') AS t, "
                                 "to_regclass('replication_log') AS l").fetchone()
    if tables["t"] is None or tables["l"] is None:
        return False
    return postgres_db.execute("SELECT count(*) AS n FROM transactions").fetchone()["n"] > 0


# ---------------------------------------------------------------------------
# Reading data
# ---------------------------------------------------------------------------

def pg_get(record_id):
    row = postgres_db.execute("SELECT * FROM transactions WHERE record_id = %s", (record_id,)).fetchone()
    return pg_row_to_record(row) if row else None


def mongo_get(record_id):
    doc = mongo_collection.find_one({"_id": record_id})
    return mongo_to_record(doc) if doc else None


def pg_search(condition):
    where, params = sql.SQL("TRUE"), []
    if condition:
        field, op, value = condition
        if op == "contains":
            where = sql.SQL("{} ILIKE %s").format(col(field))
            params = ["%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"]
        elif value is None:
            where = sql.SQL("{} IS NULL").format(col(field))
        elif FIELD_TYPES[field] == "text" and op == "=":
            where = sql.SQL("lower({}) = lower(%s)").format(col(field))
            params = [value]
        else:
            where = sql.SQL("{} " + op + " %s").format(col(field))
            params = [to_pg(field, value)]
    query = sql.SQL("SELECT * FROM transactions WHERE {} ORDER BY record_id").format(where)
    return [pg_row_to_record(row) for row in postgres_db.execute(query, params)]


MONGO_OPS = {"=": "$eq", ">": "$gt", "<": "$lt", ">=": "$gte", "<=": "$lte"}


def mongo_search(condition):
    query = {}
    if condition:
        field, op, value = condition
        if op == "contains":
            query = {field: {"$regex": re.escape(value), "$options": "i"}}
        elif value is None:
            query = {field: None}
        elif FIELD_TYPES[field] == "text" and op == "=":
            query = {field: {"$regex": "^" + re.escape(value) + "$", "$options": "i"}}
        else:
            query = {field: {MONGO_OPS[op]: value}}
    return [mongo_to_record(doc) for doc in mongo_collection.find(query).sort("_id", 1)]


# ---------------------------------------------------------------------------
# Front end helpers
# ---------------------------------------------------------------------------

def ask(prompt):
    return input(prompt).strip()


def fmt(value):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:                 # MongoDB stores UTC
            value = value.replace(tzinfo=datetime.timezone.utc)
        return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def print_field_list(fields):
    width = 26
    for i in range(0, len(fields), 3):
        print("".join(f"{n:>3}) {name:<{width}}" for n, (name, _) in
                      enumerate(fields[i:i + 3], start=i + 1)))


def choose_field(prompt, fields):
    """Ask for a field by number or name. Returns None if the user just presses Enter."""
    while True:
        answer = ask(prompt)
        if answer == "":
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(fields):
            return fields[int(answer) - 1][0]
        for name, _ in fields:
            if name.lower() == answer.lower():
                return name
        print("Unknown field, try again.")


def read_condition():
    """Ask what to search for. Returns (field, operator, value) or None (= every record)."""
    print("")
    print_field_list(SEARCH_FIELDS)
    field = choose_field("Search by field (number or name, Enter = show every record): ", SEARCH_FIELDS)
    if field is None:
        return None
    if FIELD_TYPES[field] == "text":
        hint = "text contained in the value, or =exact text; '=' alone finds empty values"
    else:
        hint = "a value, or >value, <value, >=value, <=value"
    while True:
        answer = ask(f"{field} ({hint}): ")
        try:
            return make_condition(field, answer)
        except ValueError:
            print(f"'{answer}' is not a valid {FIELD_TYPES[field]} value.")


def make_condition(field, answer):
    """Field + typed search text -> (field, operator, value). Raises ValueError."""
    match = re.match(r"^(>=|<=|>|<|=)?\s*(.*)$", answer.strip())
    op, raw = match.group(1), match.group(2)
    if FIELD_TYPES[field] == "text":
        if op is None:
            return (field, "contains", raw)
        return (field, op, raw if raw != "" else None)
    return (field, op or "=", parse_value(field, raw))


TABLE_COLUMNS = [("record_id", "ID", 6), ("_location", "Stored in", 9), ("Transaction_ID", "Trans_ID", 9),
                 ("Order_Date", "Date", 10), ("Customer_Name", "Customer", 18),
                 ("Product_Name", "Product", 19), ("Quantity", "Qty", 4),
                 ("Sales_Amount", "Sales", 9), ("Order_Status", "Status", 10), ("version", "Ver", 3)]


def show_results(records, title):
    print(f"\n{title}: {len(records)} record(s)")
    if not records:
        return
    header = " ".join(f"{label:<{width}}" for _, label, width in TABLE_COLUMNS)
    page_size = 20
    for start in range(0, len(records), page_size):
        print(header)
        print("-" * len(header))
        for record in records[start:start + page_size]:
            print(" ".join(f"{fmt(record.get(key))[:width]:<{width}}" for key, _, width in TABLE_COLUMNS))
        shown = min(start + page_size, len(records))
        if shown < len(records):
            if ask(f"-- {shown}/{len(records)} shown. Enter = next page, q = stop: ").lower() == "q":
                break
    if any(r.get("_location", "").endswith("*") for r in records):
        print("* the two copies differ right now (replication pending or out of sync)")


def label(record, database):
    return "Both" if record["replicated"] else LOCATION_LABEL[database]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def search_pg():
    condition = read_condition()
    records = pg_search(condition)
    for r in records:
        r["_location"] = label(r, "sql")
    show_results(records, "PostgreSQL")


def search_mongo():
    condition = read_condition()
    records = mongo_search(condition)
    for r in records:
        r["_location"] = label(r, "nosql")
    show_results(records, "MongoDB")


def search_all():
    condition = read_condition()
    records, pg_count, mongo_count, mongo_error = combined_search(condition)
    if mongo_error:
        print(f"MongoDB is not reachable, showing PostgreSQL results only ({mongo_error}).")
    print(f"\nPostgreSQL matches: {pg_count}, MongoDB matches: {mongo_count}, "
          f"replicated records counted once.")
    show_results(records, "All databases")


def combined_search(condition):
    """Search both databases; a replicated record is listed once.
    Returns (records, PostgreSQL matches, MongoDB matches, MongoDB error or None)."""
    merged = {}
    mongo_error = None
    pg_records = pg_search(condition)
    for r in pg_records:
        r["_location"] = label(r, "sql")
        merged[r["record_id"]] = r
    try:
        mongo_records = mongo_search(condition)
    except pymongo.errors.PyMongoError as error:
        mongo_records, mongo_error = [], error.__class__.__name__
    for r in mongo_records:
        r["_location"] = label(r, "nosql")
        if r["record_id"] in merged:
            if merged[r["record_id"]]["version"] != r["version"]:
                merged[r["record_id"]]["_location"] = "Both*"
        else:
            merged[r["record_id"]] = r
    # A replicated record that matched in only one database: its copies differ.
    found_in_both = {r["record_id"] for r in pg_records} & {r["record_id"] for r in mongo_records}
    for record_id, r in merged.items():
        if r["replicated"] and record_id not in found_in_both and mongo_error is None:
            r["_location"] = "Both*"
    return [merged[k] for k in sorted(merged)], len(pg_records), len(mongo_records), mongo_error


def find_record_ids(answer):
    """record_id or Transaction_ID typed by the user -> list of record_ids."""
    if answer.isdigit():
        return [int(answer)]
    ids = {r["record_id"] for r in pg_search(("Transaction_ID", "=", answer))}
    try:
        ids |= {r["record_id"] for r in mongo_search(("Transaction_ID", "=", answer))}
    except pymongo.errors.PyMongoError:
        print("(MongoDB not reachable, searched PostgreSQL only)")
    return sorted(ids)


def print_record(record_id):
    pg_record = pg_get(record_id)
    try:
        mongo_record = mongo_get(record_id)
        mongo_note = "not stored"
    except pymongo.errors.PyMongoError:
        mongo_record, mongo_note = None, "unreachable"
    if pg_record is None and mongo_record is None:
        print(f"Record {record_id} does not exist.")
        return
    print(f"\nRecord {record_id}")
    print(f"{'Field':<22} {'PostgreSQL':<26} {'MongoDB':<26}")
    print("-" * 76)
    for field in FIELD_NAMES + ["version", "replicated", "last_modified"]:
        left = fmt(pg_record[field]) if pg_record else "(not stored)"
        right = fmt(mongo_record[field]) if mongo_record else f"({mongo_note})"
        differs = pg_record and mongo_record and field != "last_modified" and pg_record[field] != mongo_record[field]
        print(f"{field:<22} {left[:26]:<26} {right[:26]:<26}{'  <- differs' if differs else ''}")


def view_record():
    answer = ask("record_id or Transaction_ID: ")
    ids = find_record_ids(answer)
    if not ids:
        print("Nothing found.")
    for record_id in ids:
        print_record(record_id)


# ---------------------------------------------------------------------------
# Modifying data
# ---------------------------------------------------------------------------

def locate(record_id):
    """Where a record is stored: 'sql', 'nosql', 'both' or None."""
    row = postgres_db.execute("SELECT replicated FROM transactions WHERE record_id = %s",
                              (record_id,)).fetchone()
    if row:
        return "both" if row["replicated"] else "sql"
    doc = mongo_collection.find_one({"_id": record_id}, {"replicated": 1})
    if doc and not doc.get("replicated"):
        return "nosql"
    return None


def write_log(record_id, operation, payload, version):
    """Must be called inside the same PostgreSQL transaction as the change itself."""
    return postgres_db.execute(
        "INSERT INTO replication_log (record_id, operation, payload, version) "
        "VALUES (%s, %s, %s, %s) RETURNING log_id",
        (record_id, operation, Jsonb(payload), version)).fetchone()["log_id"]


def pg_insert(record):
    columns = ["record_id"] + FIELD_NAMES + ["version", "replicated"]
    query = sql.SQL("INSERT INTO transactions ({}) VALUES ({}) RETURNING last_modified").format(
        sql.SQL(", ").join(col(c) for c in columns), sql.SQL(", ").join(sql.Placeholder() * len(columns)))
    values = [to_pg(c, record[c]) if c in FIELD_NAMES else record[c] for c in columns]
    return postgres_db.execute(query, values).fetchone()["last_modified"]


def update_record(record_id, changes):
    location = locate(record_id)
    if location is None:
        print(f"Record {record_id} does not exist.")
        return
    if location == "nosql":
        result = mongo_collection.update_one(
            {"_id": record_id},
            {"$set": {**changes, "last_modified": now_utc()}, "$inc": {"version": 1}})
        print(f"Updated record {record_id} in MongoDB ({result.modified_count} document).")
        return

    sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(col(f)) for f in changes)
    query = sql.SQL("UPDATE transactions SET {}, version = version + 1, last_modified = now() "
                    "WHERE record_id = %s RETURNING version, last_modified").format(sets)
    with postgres_db.transaction():
        row = postgres_db.execute(query, [to_pg(f, v) for f, v in changes.items()] + [record_id]).fetchone()
        if location == "both":
            log_id = write_log(record_id, "UPDATE",
                               {"changes": changes, "last_modified": row["last_modified"].isoformat()},
                               row["version"])
    print(f"Updated record {record_id} in PostgreSQL (version {row['version']}).")
    if location == "both":
        print(f"Record is replicated: change written to replication log #{log_id}.")
        replicate()


def insert_record(record, placement):
    record["version"] = 1
    record["replicated"] = placement == "both"
    if placement == "nosql":
        record["last_modified"] = now_utc()
        mongo_collection.insert_one(record_to_mongo(record))
        print(f"Inserted record {record['record_id']} into MongoDB.")
        return
    with postgres_db.transaction():
        record["last_modified"] = pg_insert(record)
        if placement == "both":
            payload = {k: v for k, v in record.items() if k != "last_modified"}
            payload["last_modified"] = record["last_modified"].isoformat()
            log_id = write_log(record["record_id"], "INSERT", payload, 1)
    print(f"Inserted record {record['record_id']} into PostgreSQL.")
    if placement == "both":
        print(f"Record is replicated: insert written to replication log #{log_id}.")
        replicate()


def delete_record(record_id):
    location = locate(record_id)
    if location is None:
        print(f"Record {record_id} does not exist.")
        return
    if location == "nosql":
        mongo_collection.delete_one({"_id": record_id})
        print(f"Deleted record {record_id} from MongoDB.")
        return
    with postgres_db.transaction():
        row = postgres_db.execute("DELETE FROM transactions WHERE record_id = %s RETURNING version",
                                  (record_id,)).fetchone()
        if location == "both":
            log_id = write_log(record_id, "DELETE", None, row["version"] + 1)
    print(f"Deleted record {record_id} from PostgreSQL.")
    if location == "both":
        print(f"Record is replicated: delete written to replication log #{log_id}.")
        replicate()


def edit_fields(record):
    """Let the user change fields one by one. Returns {field: new value}."""
    changes = {}
    print_field_list(FIELDS)
    print("Type NULL to clear a value.")
    while True:
        field = choose_field("Field to change (number or name, Enter = done): ", FIELDS)
        if field is None:
            return changes
        current = changes.get(field, record.get(field))
        answer = ask(f"{field} [{fmt(current)}] new value: ")
        try:
            changes[field] = parse_value(field, answer)
        except ValueError:
            print(f"'{answer}' is not a valid {FIELD_TYPES[field]} value, not changed.")


def ask_record_id():
    answer = ask("record_id (or Transaction_ID): ")
    ids = find_record_ids(answer)
    if len(ids) > 1:
        print(f"Transaction_ID {answer} is used by several records: {ids}. Use the record_id.")
        return None
    if not ids:
        print("Nothing found.")
        return None
    return ids[0]


def update_menu():
    record_id = ask_record_id()
    if record_id is None:
        return
    record = pg_get(record_id) or mongo_get(record_id)
    if record is None:
        print(f"Record {record_id} does not exist.")
        return
    print_record(record_id)
    changes = edit_fields(record)
    if not changes:
        print("Nothing changed.")
        return
    for field, value in changes.items():
        print(f"  {field}: {fmt(record[field])} -> {fmt(value)}")
    if ask("Save these changes? (y/n): ").lower() == "y":
        update_record(record_id, changes)


def next_record_id():
    pg_max = postgres_db.execute(
        "SELECT greatest((SELECT max(record_id) FROM transactions),"
        " (SELECT max(record_id) FROM replication_log)) AS m").fetchone()["m"] or 0
    last = list(mongo_collection.find({}, {"_id": 1}).sort("_id", -1).limit(1))
    return max(pg_max, last[0]["_id"] if last else 0) + 1


def insert_menu():
    print("Where should the new record be stored?")
    print("1) PostgreSQL only   2) MongoDB only   3) Both (replicated)")
    placement = {"1": "sql", "2": "nosql", "3": "both"}.get(ask("Choice: "))
    if placement is None:
        print("Not a valid option.")
        return
    record = {field: None for field in FIELD_NAMES}
    template = ask("Copy values from an existing record_id (Enter = start empty): ")
    if template.isdigit():
        source = pg_get(int(template)) or mongo_get(int(template))
        if source:
            record.update({field: source[field] for field in FIELD_NAMES})
        else:
            print("No such record, starting empty.")
    record.update(edit_fields(record))
    record["record_id"] = next_record_id()
    if ask(f"Insert as record {record['record_id']}? (y/n): ").lower() == "y":
        insert_record(record, placement)


def delete_menu():
    record_id = ask_record_id()
    if record_id is None:
        return
    print_record(record_id)
    if ask(f"Delete record {record_id}? (y/n): ").lower() == "y":
        delete_record(record_id)


# ---------------------------------------------------------------------------
# Replication
# ---------------------------------------------------------------------------

def apply_to_replica(record_id, operation, payload, version):
    if operation == "DELETE":
        mongo_collection.delete_one({"_id": record_id})
    elif operation == "INSERT":
        record = dict(payload)
        record["last_modified"] = datetime.datetime.fromisoformat(payload["last_modified"])
        mongo_collection.replace_one({"_id": record_id}, record_to_mongo(record), upsert=True)
    elif operation == "UPDATE":
        new_values = dict(payload["changes"])
        new_values["version"] = version
        new_values["last_modified"] = datetime.datetime.fromisoformat(payload["last_modified"])
        # Only a newer version is accepted, so applying an entry twice changes nothing.
        result = mongo_collection.update_one({"_id": record_id, "version": {"$lt": version}},
                                             {"$set": new_values})
        if result.matched_count == 0 and mongo_collection.find_one({"_id": record_id}) is None:
            # The replica has lost the document: copy the whole row from the primary.
            primary = pg_get(record_id)
            if primary:
                mongo_collection.replace_one({"_id": record_id}, record_to_mongo(primary), upsert=True)


def pending_count():
    return postgres_db.execute(
        "SELECT count(*) AS n FROM replication_log WHERE status = 'PENDING'").fetchone()["n"]


def replicate(quiet=False):
    """Send all PENDING log entries to MongoDB, oldest first."""
    if replication_paused:
        print(f"Replication is paused: {pending_count()} change(s) waiting in the log.")
        return
    entries = postgres_db.execute(
        "SELECT log_id, record_id, operation, payload, version FROM replication_log "
        "WHERE status = 'PENDING' ORDER BY log_id").fetchall()
    applied = 0
    for entry in entries:
        try:
            apply_to_replica(entry["record_id"], entry["operation"], entry["payload"], entry["version"])
        except pymongo.errors.PyMongoError as error:
            postgres_db.execute("UPDATE replication_log SET error = %s WHERE log_id = %s",
                                (str(error)[:300], entry["log_id"]))
            print(f"MongoDB not reachable: {len(entries) - applied} change(s) stay queued "
                  f"and will be sent later.")
            return
        postgres_db.execute("UPDATE replication_log SET status = 'APPLIED', applied_at = now(), error = NULL "
                            "WHERE log_id = %s", (entry["log_id"],))
        applied += 1
    if entries or not quiet:
        print(f"Replication: {applied} change(s) applied to MongoDB, 0 waiting.")


def replication_status():
    counts = {row["status"]: row["n"] for row in postgres_db.execute(
        "SELECT status, count(*) AS n FROM replication_log GROUP BY status")}
    print(f"\nReplication is {'PAUSED' if replication_paused else 'running'}. "
          f"Primary: PostgreSQL, replica: MongoDB.")
    print(f"Log entries: {counts.get('APPLIED', 0)} applied, {counts.get('PENDING', 0)} pending.")
    rows = postgres_db.execute("SELECT * FROM replication_log ORDER BY log_id DESC LIMIT 10").fetchall()
    if rows:
        print(f"\n{'log':>5} {'record':>7} {'operation':<9} {'ver':>4} {'status':<8} {'created':<19} changes")
        for row in rows:
            payload = row["payload"] or {}
            changes = payload.get("changes", "new record" if row["operation"] == "INSERT" else "")
            print(f"{row['log_id']:>5} {row['record_id']:>7} {row['operation']:<9} {row['version']:>4} "
                  f"{row['status']:<8} {fmt(row['created_at']):<19} {changes}")


def toggle_replication():
    global replication_paused
    replication_paused = not replication_paused
    if replication_paused:
        print("Replication paused. Changes to replicated records are saved in PostgreSQL and "
              "queued in the log; MongoDB is not updated until replication resumes.")
    else:
        print("Replication resumed.")
        replicate()


def consistency_check():
    """Anti-entropy: compare every replicated record in both databases."""
    waiting = pending_count()
    if waiting:
        print(f"Note: {waiting} change(s) are still waiting in the replication log, "
              f"so those records are expected to differ.")
    primary = {r["record_id"]: r for r in (pg_row_to_record(row) for row in
               postgres_db.execute("SELECT * FROM transactions WHERE replicated"))}
    replica = {r["record_id"]: r for r in (mongo_to_record(doc) for doc in
               mongo_collection.find({"replicated": True}))}
    missing = sorted(primary.keys() - replica.keys())
    extra = sorted(replica.keys() - primary.keys())
    differ = {}
    for record_id in primary.keys() & replica.keys():
        fields = [f for f in FIELD_NAMES + ["version"] if primary[record_id][f] != replica[record_id][f]]
        if fields:
            differ[record_id] = fields
    print(f"\nReplicated records checked: {len(primary)} in PostgreSQL, {len(replica)} in MongoDB.")
    print(f"Missing from MongoDB: {len(missing)}   Only in MongoDB: {len(extra)}   "
          f"Different values: {len(differ)}")
    for record_id in sorted(differ)[:10]:
        print(f"  record {record_id}: " + ", ".join(
            f"{f} {fmt(primary[record_id][f])} vs {fmt(replica[record_id][f])}" for f in differ[record_id]))
    if not (missing or extra or differ):
        print("Both databases are consistent.")
        return
    if ask("Repair MongoDB from the primary (PostgreSQL)? (y/n): ").lower() == "y":
        for record_id in missing + sorted(differ):
            mongo_collection.replace_one({"_id": record_id}, record_to_mongo(primary[record_id]), upsert=True)
        for record_id in extra:
            mongo_collection.delete_one({"_id": record_id})
        print(f"Repaired {len(missing) + len(differ) + len(extra)} record(s).")


# ---------------------------------------------------------------------------
# Menu
# ---------------------------------------------------------------------------

def database_summary():
    pg = postgres_db.execute("SELECT count(*) AS total, count(*) FILTER (WHERE replicated) AS both "
                             "FROM transactions").fetchone()
    print(f"\nPostgreSQL: {pg['total']} rows ({pg['total'] - pg['both']} only here, {pg['both']} replicated)")
    try:
        total = mongo_collection.count_documents({})
        both = mongo_collection.count_documents({"replicated": True})
        print(f"MongoDB:    {total} documents ({total - both} only here, {both} replicated)")
    except pymongo.errors.PyMongoError:
        print("MongoDB:    not reachable")


def reset_dbs():
    if ask("This deletes everything in both databases and loads the CSV again. Type YES: ") == "YES":
        initialize_dbs()


def main_menu():
    print("")
    print("=== Sales data: PostgreSQL (SQL) + MongoDB (NoSQL) ===")
    print(" 1) Search all databases")
    print(" 2) Search PostgreSQL only")
    print(" 3) Search MongoDB only")
    print(" 4) View a record (both copies)")
    print(" 5) Update a record")
    print(" 6) Insert a record")
    print(" 7) Delete a record")
    print(" 8) Replication status and log")
    print(" 9) Run replication now")
    print("10) Pause / resume replication")
    print("11) Consistency check (compare replicated records)")
    print("12) Database summary")
    print("99) Reset databases and load the CSV")
    print(" 0) Quit")


ACTIONS = {
    "1": search_all, "2": search_pg, "3": search_mongo, "4": view_record,
    "5": update_menu, "6": insert_menu, "7": delete_menu, "8": replication_status,
    "9": replicate, "10": toggle_replication, "11": consistency_check,
    "12": database_summary, "99": reset_dbs,
}


def main():
    if not pg_ready():
        print("The databases are empty.")
        if ask("Load the CSV now? (y/n): ").lower() == "y":
            initialize_dbs()
    else:
        try:
            replicate(quiet=True)   # send anything left over from the last run
        except psycopg.Error:
            pass                    # replication_log table missing: use option 99
    while True:
        main_menu()
        menu_select = ask("What would you like to do? ")
        if menu_select == "0":
            return
        action = ACTIONS.get(menu_select)
        if action is None:
            print("Not a valid option.")
            continue
        try:
            action()
        except pymongo.errors.PyMongoError as error:
            print(f"MongoDB error: {error.__class__.__name__}. Is MongoDB running?")
        except psycopg.Error as error:
            print(f"PostgreSQL error: {error}")


if __name__ == "__main__":
    main()
