# ignition-tagdb

Use Ignition memory tags as a small database. The repo has two independent scripts, and you can install either one alone:

- [`tagdb.py`](tagdb.py): SQL tables in Dataset tags, covered first below
- [`docdb.py`](docdb.py): MongoDB-style collections in Document tags, covered in [Document collections](#document-collections-docdb)

`tagdb` is a single project library script for [Ignition](https://inductiveautomation.com/) by Inductive Automation. A tag folder is a database, each Dataset tag in it is a table, and you query it with functions modeled on `system.db`. The SQL is parsed and executed in the script, so there is no database connection to set up.

```python
tagdb.runPrepQuery("SELECT * FROM Alarms WHERE Station = ?", ["ST10"])
```

It suits small tables such as settings, lookups, recipes and short lists. Every query reads the whole tag and every change rewrites it, so use a real database for history, large tables or frequent writes.

## Install

1. In the Designer, create a Project Library script named `tagdb`.
2. Paste in the contents of [`tagdb.py`](tagdb.py).
3. Optionally edit `DATABASES` at the top of the script. By default, tables live in `[default]TagDB`. The folder is created with your first table.

The script uses the `system.tag` functions introduced in Ignition 8.0, so it does not work on 7.9 or earlier.

## Quick start

```python
tagdb.runUpdateQuery("""
    CREATE TABLE IF NOT EXISTS Alarms (
        id       INTEGER PRIMARY KEY,
        Station  VARCHAR(20) NOT NULL,
        Priority INT DEFAULT 1,
        Created  DATETIME DEFAULT CURRENT_TIMESTAMP
    )
""")

# An integer primary key is filled in for you; getKey=True returns it
newId = tagdb.runPrepUpdate(
    "INSERT INTO Alarms (Station, Priority) VALUES (?, ?)", ["ST10", 3], getKey=True)

rows = tagdb.runPrepQuery("SELECT * FROM Alarms WHERE Station = ?", ["ST10"])
for row in rows:
    print row["id"], row["Station"], row["Created"]

count = tagdb.runScalarQuery("SELECT COUNT(*) FROM Alarms")

tagdb.runPrepUpdate("UPDATE Alarms SET Priority = ? WHERE id = ?", [5, newId])
```

An existing Dataset tag in the folder can be queried as it is. It has no primary key, defaults or `NOT NULL` rules, because those are only recorded by `CREATE TABLE` and `ALTER TABLE`.

## Functions

| Function | Returns |
| --- | --- |
| `runQuery(query, database="", tx=None)` | PyDataSet |
| `runPrepQuery(query, args=None, database="", tx=None)` | PyDataSet |
| `runScalarQuery(query, database="", tx=None)` | First column of the first row, or `None` |
| `runScalarPrepQuery(query, args=None, database="", tx=None)` | First column of the first row, or `None` |
| `runUpdateQuery(query, database="", tx=None, getKey=False)` | Rows affected, or the last inserted key |
| `runPrepUpdate(query, args=None, database="", tx=None, getKey=False)` | Rows affected, or the last inserted key |
| `runNamedQuery([project], path, parameters=None, tx=None, getKey=False)` | Depends on the query type |
| `beginTransaction(database="", isolationLevel=None, timeout=None)` | Transaction id |
| `commitTransaction(tx)`, `rollbackTransaction(tx)`, `closeTransaction(tx)` | `None` |
| `getConnections()` | PyDataSet of `Name`, `Folder`, `IsDefault` |
| `getTables(database="")` | List of table names |

`skipAudit` and `isolationLevel` are accepted so `system.db`-style calls work, but they have no effect.

### Choosing a database

```python
DATABASES = {
    "default": "[default]TagDB",
    "recipes": "[default]Line1/Recipes",
}
```

Pass a name from `DATABASES`, or a folder path starting with `[`:

```python
tagdb.runQuery("SELECT * FROM Steps", "recipes")
tagdb.runQuery("SELECT * FROM Steps", "[default]Line1/Recipes")
```

Quoted table names can also point to a subfolder (`"Archive/Steps"`) or a full tag path (`"[default]Line1/Recipes/Steps"`).

### Named queries

These are defined in the script and are separate from Ignition's own Named Queries. They use `:name` parameters.

```python
NAMED_QUERIES = {
    "Alarms/ByStation": "SELECT * FROM Alarms WHERE Station = :station",
    "Alarms/Count": {"sql": "SELECT COUNT(*) FROM Alarms", "type": "scalar"},
}
```

```python
tagdb.runNamedQuery("Alarms/ByStation", {"station": "ST10"})
```

`type` can be `query`, `update` or `scalar`. If you leave it out, `SELECT` runs as a query and anything else as an update. An entry can also set `database`.

### Transactions

```python
tx = tagdb.beginTransaction(timeout=5000)
try:
    tagdb.runPrepUpdate("UPDATE Alarms SET Priority = ? WHERE id = ?", [9, 1], tx=tx)
    tagdb.runPrepUpdate("DELETE FROM Alarms WHERE id = ?", [2], tx=tx)
    tagdb.commitTransaction(tx)
except:
    tagdb.rollbackTransaction(tx)
    raise
finally:
    tagdb.closeTransaction(tx)
```

- Each table is copied the first time the transaction uses it. Changes are only written to tags on commit.
- If something else changed one of the modified tables in the meantime, commit raises a `busy` error and discards the transaction's changes. Retry from the start.
- Transactions expire after `timeout` milliseconds without use (default 30000).
- `CREATE`, `DROP` and `ALTER` take effect immediately and are not rolled back. Commit or roll back pending edits to that table first. A no-op `CREATE TABLE IF NOT EXISTS` preserves pending edits.
- Commit writes one tag at a time. If a write fails, earlier writes may persist. Likewise, if `ALTER` writes the dataset but fails to update documentation, inspect the schema and defaults before retrying.
- Tables are written one at a time, so a tag write failure partway through a commit can leave earlier tables changed.

## Supported SQL

One statement per call.

- **`SELECT`**: `DISTINCT`, `INNER`/`LEFT`/`CROSS JOIN`, `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`/`OFFSET`
- **Changes**: `INSERT ... VALUES` (one or more rows), `INSERT ... SELECT`, `UPDATE`, `DELETE`
- **Tables**: `CREATE TABLE [IF NOT EXISTS]`, `DROP TABLE [IF EXISTS]`, `ALTER TABLE ... ADD COLUMN`
- **Expressions**: `CASE`, `CAST`, `IN`, `EXISTS`, `LIKE`, `BETWEEN`, `IS NULL`, `||`, arithmetic, subqueries
- **Aggregates**: `COUNT`, `SUM`, `AVG`, `MIN`, `MAX`, `TOTAL`, `GROUP_CONCAT`
- **Text functions**: `UPPER`, `LOWER`, `LENGTH`/`LEN`, `SUBSTR`/`SUBSTRING`, `TRIM`, `LTRIM`, `RTRIM`, `REPLACE`, `INSTR`
- **Number functions**: `ABS`, `ROUND`, `FLOOR`, `CEIL`, and `MIN`/`MAX` with two or more arguments
- **Null and logic functions**: `COALESCE`, `IFNULL`/`ISNULL`, `NULLIF`, `IIF`
- **Date functions**: `NOW`/`GETDATE`/`CURRENT_TIMESTAMP`, `TOMILLIS`, `FROMMILLIS`

Column types map to integer, long, float, double, string, boolean, date or object. Common SQL type names such as `VARCHAR(50)`, `BIGINT` and `DATETIME` work; lengths are ignored.

### Not supported

- Correlated subqueries (a subquery that refers to the outer query's columns)
- `UNION`, `INTERSECT`, `EXCEPT`, `RIGHT JOIN`, `FULL JOIN`, `WITH` and window functions
- Foreign keys, `CHECK` constraints, multi-column primary keys and indexes
- `UNIQUE` on a column is accepted but **not enforced**; only the primary key is checked for duplicates

### Behavior to know about

- Text comparison with `=` is case-sensitive; `LIKE` is not.
- Dividing two integers gives an integer, and dividing by zero gives `NULL`.
- Numbers and dates can be compared with text that looks like a number or date, for example `Created > '2026-01-01'`.
- Generated keys are the highest existing key plus one, so deleting the last row frees its key for reuse.

## Errors

Failures raised by the library are `tagdb.TagDbError`, with a `kind` you can check:

```python
try:
    tagdb.runUpdateQuery("INSERT INTO Alarms (Priority) VALUES (1)")
except tagdb.TagDbError as e:
    if e.kind == "constraint":
        print "Rejected:", e
```

| `kind` | Meaning |
| --- | --- |
| `sql` | Syntax error, or an unknown table, column or function |
| `constraint` | Primary key, `NOT NULL` or column type violation |
| `busy` | Another writer changed a table during the transaction |
| `tx` | Transaction is closed or timed out |
| `database` | Unknown database, or a tag read or write failed |
| `named` | Named query not found |
| `request` | Wrong or missing parameters |

## Concurrency

Writes are serialized by a lock inside the running copy of the script. The Gateway, each client, each Designer and each project have their own copy, and **they do not share that lock**. Two of them writing to the same table at once can lose a change.

To avoid this, send all writes through one place, such as a Gateway message handler in a single project. Transactions also check the tag's timestamp at commit, which catches most outside changes but is not a guarantee.

Open transactions are lost if the script restarts, for example when the project is saved.

Table rules are stored as JSON in the tag's **Documentation** property. Editing or clearing that text removes the table's primary key, defaults and `NOT NULL` rules.

## Document collections (docdb)

`docdb` stores nested, JSON-like documents. A tag folder is a database and each Document tag in it is a collection. Method names, filters and updates follow [pymongo](https://pymongo.readthedocs.io/).

To install it, paste [`docdb.py`](docdb.py) into a Project Library script named `docdb`. Collections live in `[default]DocDB` unless you edit `DATABASES`. It needs Ignition 8.0 or later.

```python
recipes = docdb.collection("Recipes")

recipes.insert_one({
    "name": "Cola",
    "tags": ["cold"],
    "steps": [{"op": "mix", "temp": 40}, {"op": "fill", "temp": 5}],
})

hot = recipes.find({"steps.temp": {"$gt": 30}}, sort=[("name", 1)], limit=10)
cola = recipes.find_one({"name": "Cola"})

recipes.update_one({"name": "Cola"}, {"$set": {"steps.0.temp": 45}, "$inc": {"rev": 1}})
recipes.delete_many({"tags": "obsolete"})
```

The tag is created by the first insert. Reading a collection that does not exist returns nothing rather than an error, so check the spelling if results are unexpectedly empty.

### Collection methods

| Method | Returns |
| --- | --- |
| `find(filter=None, projection=None, sort=None, skip=0, limit=0)` | List of dicts |
| `find_one(filter=None, projection=None, sort=None)` | Dict, or `None` |
| `count_documents(filter=None)` | Number of matches |
| `distinct(field, filter=None)` | Sorted list of values |
| `insert_one(document)` | Result with `inserted_id` |
| `insert_many(documents)` | Result with `inserted_ids` |
| `update_one(filter, update, upsert=False)`, `update_many(...)` | Result with `matched_count`, `modified_count`, `upserted_id` |
| `replace_one(filter, replacement, upsert=False)` | Same as `update_one` |
| `delete_one(filter)`, `delete_many(filter)` | Result with `deleted_count` |
| `drop()` | `None`; deletes the tag |

`docdb.collection(name, database="")` opens a collection and `docdb.list_collection_names(database="")` lists them. As in tagdb, `database` is a name from `DATABASES` or a folder path starting with `[`.

### Filters and updates

- **Comparison**: `$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`, `$nin`, `$exists`, `$not`
- **Text**: `$regex` with `$options`, or a compiled `re` pattern
- **Arrays**: `$all`, `$size`, `$elemMatch`. A plain value matches an array that contains it.
- **Logic**: `$and`, `$or`, `$nor`
- **Updates**: `$set`, `$unset`, `$inc`, `$push`, `$addToSet`, `$pull`, `$setOnInsert`. `$push` and `$addToSet` accept `$each`.

Dotted paths such as `steps.0.temp` and `steps.temp` reach into objects and arrays.

### Differences from MongoDB

- `find` returns a list, not a cursor. Pass `sort`, `skip` and `limit` as arguments instead of chaining them.
- `_id` must be a string. One is generated if you leave it out.
- `insert_many` and `update_many` are all-or-nothing: if one document is rejected, nothing is saved.
- Objects are equal when they have the same fields and values, in any order.
- Field names cannot be empty, contain `.` or start with `$`.
- There is no `aggregate`, index, transaction or positional `$` operator.

### Storage

Each tag holds `{"docs": {"<_id>": {...}}}`. Dates are stored as `{"$date": milliseconds}` and returned as dates. A tag with other content is refused rather than overwritten.

The same limits as tagdb apply. Every query reads the whole collection, every change rewrites it, and the write lock is not shared between the Gateway, clients, Designers or projects (see [Concurrency](#concurrency)).

Failures raise `docdb.DocDbError`, whose `kind` is `query`, `update`, `value`, `constraint` (duplicate `_id`) or `database`.

## Tests

The tests use stand-ins for Ignition's tag functions, so they run without a Gateway:

```bash
jython tests/test_tagdb.py
```

```bash
jython tests/test_docdb.py
```

They also run on Python 3, except for the tagdb tests that build datasets, which need Jython 2.7.

## License

[MIT](LICENSE). You are free to use, modify and share this, including commercially, as long as you keep the license notice. It comes with no warranty.

This is an independent project, not affiliated with or endorsed by Inductive Automation.
