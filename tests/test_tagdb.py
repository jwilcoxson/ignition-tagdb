# -*- coding: utf-8 -*-
"""Tests for tagdb without a Gateway. Run with Jython 2.7 or Python 3:
    jython tests/test_tagdb.py

SQL behavior runs against an in-memory store. The code that builds datasets and
calls system.tag needs Java, so those tests only run under Jython.
"""
import copy
import datetime
import os
import sys
import types
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import tagdb

try:
    import jarray
except ImportError:
    jarray = None


class Rows(object):
    """Stand-in for a PyDataSet."""
    def __init__(self, names, types, rows):
        self.names, self.types, self.rows = names, types, [list(r) for r in rows]


class MemoryStore(object):
    def __init__(self):
        self.tables = {}        # path -> (cols, types, rows, meta, stamp)
        self.clock = 0

    def _put(self, path, cols, types, rows, meta):
        self.clock += 1
        self.tables[path.lower()] = copy.deepcopy((cols, types, rows, meta, self.clock))

    def read_table(self, path):
        if not self.exists(path):
            return None
        cols, types, rows, meta, stamp = copy.deepcopy(self.tables[path.lower()])
        return tagdb._Table(path.split("/")[-1], cols, types, rows, meta, stamp)

    def stamp(self, path):
        return self.tables[path.lower()][4] if self.exists(path) else None

    def write_table(self, t):
        self._put(t.path, t.cols, t.types, t.rows, t.meta)

    def exists(self, path):
        return path.lower() in self.tables

    def create_table(self, path, cols, types, meta):
        self._put(path, cols, types, [], meta)

    def drop_table(self, path):
        del self.tables[path.lower()]

    def list_tables(self, folder):
        prefix = folder.lower() + "/"
        return sorted(p[len(prefix):] for p in self.tables if p.startswith(prefix))

    def result(self, names, types, rows):
        return Rows(names, types, rows)


def q(sql, *args, **kw):
    return tagdb.runPrepQuery(sql, list(args), **kw).rows


def one(sql, *args, **kw):
    return tagdb.runScalarPrepQuery(sql, list(args), **kw)


def run(sql, *args, **kw):
    return tagdb.runPrepUpdate(sql, list(args), **kw)


class TagDbTestCase(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        tagdb._use_store(self.store)

    def fails(self, kind, fn, *args, **kw):
        try:
            fn(*args, **kw)
        except tagdb.TagDbError as e:
            self.assertEqual(kind, e.kind, "%s: %s" % (e.kind, e))
        else:
            self.fail("expected TagDbError for %r" % (args,))

    def seed(self):
        run("CREATE TABLE Alarms (id INTEGER PRIMARY KEY, Station VARCHAR(20) NOT NULL, "
            "Priority INT DEFAULT 1, Note TEXT)")
        run("INSERT INTO Alarms (Station, Priority, Note) VALUES "
            "('ST10', 3, 'jam'), ('ST20', 1, NULL), ('ST10', 2, 'Door'), ('ST30', NULL, 'x')")
        run("CREATE TABLE Stations (Code TEXT PRIMARY KEY, Line TEXT)")
        run("INSERT INTO Stations VALUES ('ST10', 'A'), ('ST20', 'B'), ('ST40', 'B')")


class SelectTest(TagDbTestCase):
    def ids(self, where, *args):
        return [r[0] for r in q("SELECT id FROM Alarms WHERE " + where, *args)]

    def test_where(self):
        self.seed()
        for where, want in [
            ("Station = 'ST10'", [1, 3]), ("station = 'st10'", []), ("Priority <> 1", [1, 3]),
            ("Priority >= 2 AND Station = 'ST10'", [1, 3]), ("Priority = 1 OR id = 4", [2, 4]),
            ("NOT Priority = 1", [1, 3]), ("Priority IS NULL", [4]), ("Priority IS NOT NULL", [1, 2, 3]),
            ("Priority = NULL", []), ("Priority IN (1, 3)", [1, 2]), ("Priority NOT IN (1, 3)", [3]),
            ("Priority NOT IN (1, NULL)", []), ("Priority BETWEEN 2 AND 3", [1, 3]),
            ("Priority NOT BETWEEN 2 AND 3", [2]), ("Note LIKE 'd%'", [3]), ("Note LIKE '_am'", [1]),
            ("Note NOT LIKE '%a%'", [3, 4]), ("Priority = '3'", [1]),
            ("Station IN (SELECT Code FROM Stations WHERE Line = 'B')", [2]),
            ("Priority = (SELECT MAX(Priority) FROM Alarms)", [1]),
            ("EXISTS (SELECT 1 FROM Stations WHERE Line = 'Z')", []),
        ]:
            self.assertEqual(want, self.ids(where), where)

    def test_parameters(self):
        self.seed()
        self.assertEqual([1], self.ids("Station = ? AND Priority > ?", "ST10", 2))
        self.assertEqual([], self.ids("Station = ?", "' OR 1=1 --"))
        self.fails("request", q, "SELECT ?")
        self.fails("request", q, "SELECT 1", 5)
        self.fails("request", q, "SELECT :name")
        self.fails("request", tagdb.runPrepQuery, "SELECT ?", "x")

    def test_like_escape(self):
        self.assertEqual([[True, False]],
                         q("SELECT '50%' LIKE '50!%' ESCAPE '!', '500' LIKE '50!%' ESCAPE '!'"))

    def test_joins(self):
        self.seed()
        self.assertEqual([[1, "A"], [2, "B"], [3, "A"]], q(
            "SELECT a.id, s.Line FROM Alarms a JOIN Stations s ON a.Station = s.Code ORDER BY a.id"))
        self.assertEqual([[4, None]], q(
            "SELECT a.id, s.Line FROM Alarms a LEFT JOIN Stations s ON a.Station = s.Code WHERE s.Code IS NULL"))
        self.assertEqual(12, one("SELECT COUNT(*) FROM Alarms CROSS JOIN Stations"))
        self.assertEqual(12, one("SELECT COUNT(*) FROM Alarms, Stations"))
        self.assertEqual(4, len(q("SELECT s.* FROM Alarms a LEFT JOIN Stations s ON a.Station = s.Code")))
        self.fails("sql", q, "SELECT id FROM Alarms a JOIN Alarms b ON a.id = b.id")

    def test_aggregates(self):
        self.seed()
        self.assertEqual([[4, 3, 6, 2.0, 1, 3, 3]], q(
            "SELECT COUNT(*), COUNT(Priority), SUM(Priority), AVG(Priority), MIN(Priority), "
            "MAX(Priority), COUNT(DISTINCT Station) FROM Alarms"))
        self.assertEqual([[0, None, 0.0]],
                         q("SELECT COUNT(*), SUM(Priority), TOTAL(Priority) FROM Alarms WHERE id > 99"))
        self.assertEqual("jam|Door|x", one("SELECT GROUP_CONCAT(Note, '|') FROM Alarms"))
        self.assertEqual([["ST10", 2]], q(
            "SELECT Station, COUNT(*) n FROM Alarms GROUP BY Station HAVING COUNT(*) > 1"))
        self.assertEqual([["ST10", 5], ["ST20", 1], ["ST30", None]], q(
            "SELECT Station, SUM(Priority) s FROM Alarms GROUP BY Station ORDER BY s DESC"))
        self.assertEqual([], q("SELECT Station, COUNT(*) FROM Alarms WHERE id > 99 GROUP BY Station"))
        self.fails("sql", q, "SELECT id FROM Alarms WHERE COUNT(*) > 1")

    def test_order_limit_distinct(self):
        self.seed()
        ids = lambda tail: [r[0] for r in q("SELECT id FROM Alarms " + tail)]
        self.assertEqual([4, 2, 3, 1], ids("ORDER BY Priority"))
        self.assertEqual([3, 1, 2, 4], ids("ORDER BY Station, Priority"))
        self.assertEqual([4, 3], ids("ORDER BY 1 DESC LIMIT 2"))
        self.assertEqual([2, 3], ids("ORDER BY id LIMIT 2 OFFSET 1"))
        self.assertEqual([2, 3], ids("ORDER BY id LIMIT 1, 2"))
        self.assertEqual([["ST10"], ["ST20"], ["ST30"]], q("SELECT DISTINCT Station FROM Alarms ORDER BY Station"))
        self.fails("sql", ids, "ORDER BY 2")

    def test_result_columns(self):
        self.seed()
        r = tagdb.runQuery("SELECT *, Priority AS p, COUNT(*) FROM Alarms")
        self.assertEqual(["id", "Station", "Priority", "Note", "p", "COUNT(*)"], r.names)
        self.assertEqual(["int", "str", "int", "str", "int", "long"], r.types)
        empty = tagdb.runQuery("SELECT id, Station FROM Alarms WHERE id > 99")
        self.assertEqual((["id", "Station"], ["int", "str"], []), (empty.names, empty.types, empty.rows))

    def test_expressions(self):
        for expr, want in [
            ("1 + 2 * 3", 7), ("(1 + 2) * 3", 9), ("7 / 2", 3), ("-7 / 2", -3), ("7 / 2.0", 3.5), ("7 % 4", 3),
            ("1 / 0", None), ("1 + NULL", None), ("'a' || 1", "a1"), ("'it''s'", "it's"), ("-(-3)", 3),
            ("CASE WHEN 1 = 2 THEN 'a' ELSE 'b' END", "b"), ("CASE 2 WHEN 1 THEN 'a' WHEN 2 THEN 'b' END", "b"),
            ("CASE WHEN 1 = 2 THEN 'a' END", None), ("CAST('5' AS INT)", 5), ("CAST(5 AS VARCHAR(10))", "5"),
            ("UPPER('ab') || LOWER('CD')", "ABcd"), ("LENGTH('abc')", 3), ("ABS(-4)", 4), ("ROUND(2.345, 2)", 2.35),
            ("ROUND(-2.5)", -3.0), ("FLOOR(-1.5)", -2), ("CEIL(1.2)", 2), ("COALESCE(NULL, NULL, 3)", 3),
            ("IFNULL(NULL, 'x')", "x"), ("NULLIF(1, 1)", None), ("IIF(1 > 2, 'a', 'b')", "b"),
            ("SUBSTR('abcdef', 2, 3)", "bcd"), ("SUBSTR('abcdef', -2)", "ef"), ("TRIM('  a ')", "a"),
            ("REPLACE('aXbX', 'X', '-')", "a-b-"), ("INSTR('abc', 'c')", 3), ("MAX(1, 3, 2)", 3), ("MIN(1, NULL)", None),
            ("UPPER(NULL)", None), ("NULL OR 1 = 1", True), ("NULL AND 1 = 1", None), ("NULL AND 1 = 2", False),
            ("(SELECT 5)", 5), ("TOMILLIS(FROMMILLIS(86400000))", 86400000), ("1 /* c */ + 1 -- end", 2),
        ]:
            self.assertEqual(want, one("SELECT " + expr), expr)
        self.fails("sql", one, "SELECT NOPE(1)")
        self.fails("sql", one, "SELECT UPPER('a', 'b')")
        self.fails("sql", one, "SELECT 'abc' + 1")

    def test_errors(self):
        self.seed()
        for sql in ["", "SELECT", "SELECT * FROM", "SELECT 1; SELECT 2", "SELECT 1 UNION SELECT 2", "SELECT * FROM Nope",
                    "SELECT nope FROM Alarms", "SELECT x.id FROM Alarms a", "SELECT * FROM Alarms RIGHT JOIN Stations",
                    "SELECT id FROM Alarms a WHERE EXISTS (SELECT 1 FROM Stations s WHERE s.Code = a.Station)",
                    "SELECT #", "FROB x"]:
            self.fails("sql", tagdb.runQuery, sql)

    def test_scalar(self):
        self.seed()
        self.assertEqual(4, tagdb.runScalarQuery("SELECT COUNT(*) FROM Alarms"))
        self.assertEqual(None, tagdb.runScalarQuery("SELECT id FROM Alarms WHERE id = 99"))


class WriteTest(TagDbTestCase):
    def test_insert(self):
        self.seed()
        self.assertEqual(5, run("INSERT INTO Alarms (Station) VALUES (?)", "ST50", getKey=True))
        self.assertEqual([[5, "ST50", 1, None]], q("SELECT * FROM Alarms WHERE id = 5"))
        self.assertEqual(1, run("INSERT INTO Alarms (id, Station) VALUES (10, 'a')"))
        self.assertEqual(11, run("INSERT INTO Alarms (Station) VALUES ('b')", getKey=True))
        self.assertEqual(3, run("INSERT INTO Alarms (Station) SELECT Code FROM Stations"))
        self.fails("sql", run, "INSERT INTO Alarms (Station) VALUES ('a', 'b')")
        self.fails("sql", run, "INSERT INTO Alarms (Nope) VALUES (1)")

    def test_rejected_writes_change_nothing(self):
        self.seed()
        before = q("SELECT * FROM Alarms")
        for sql in ["INSERT INTO Alarms (Station) VALUES ('ok'), (NULL)", "INSERT INTO Alarms (id, Station) VALUES (1, 'a')",
                    "INSERT INTO Alarms (id, Station) VALUES (8, 'a'), (8, 'b')", "UPDATE Alarms SET Station = NULL WHERE id = 1",
                    "UPDATE Alarms SET id = 1", "UPDATE Alarms SET Priority = 'abc'", "UPDATE Alarms SET Priority = 1.5",
                    "UPDATE Alarms SET Priority = 3000000000"]:
            self.fails("constraint", run, sql)
        self.assertEqual(before, q("SELECT * FROM Alarms"))

    def test_update(self):
        self.seed()
        self.assertEqual(2, run("UPDATE Alarms SET Priority = Priority + 10, Note = Station WHERE Station = ?", "ST10"))
        self.assertEqual([[13, "ST10"], [12, "ST10"]], q("SELECT Priority, Note FROM Alarms WHERE Station = 'ST10'"))
        run("CREATE TABLE Swap (a INT, b INT)")
        run("INSERT INTO Swap VALUES (1, 2)")
        run("UPDATE Swap SET a = b, b = a")
        self.assertEqual([[2, 1]], q("SELECT * FROM Swap"))
        self.assertEqual(0, run("UPDATE Alarms SET Priority = 1 WHERE id = 99"))
        self.assertEqual(4, run("UPDATE Alarms SET Priority = 1"))

    def test_delete(self):
        self.seed()
        self.assertEqual(2, run("DELETE FROM Alarms WHERE Station = 'ST10'"))
        self.assertEqual(2, run("DELETE FROM Alarms"))
        self.assertEqual(0, one("SELECT COUNT(*) FROM Alarms"))

    def test_last_key_is_reused_after_delete(self):
        self.seed()
        run("DELETE FROM Alarms WHERE id = 4")
        self.assertEqual(4, run("INSERT INTO Alarms (Station) VALUES ('a')", getKey=True))

    def test_types(self):
        run("CREATE TABLE T (i INTEGER, l BIGINT, f FLOAT, d DOUBLE, s VARCHAR(5), b BOOLEAN, t DATETIME, o)")
        self.assertEqual(["int", "long", "float", "double", "str", "bool", "date", "object"],
                         tagdb.runQuery("SELECT * FROM T").types)
        run("INSERT INTO T VALUES ('7', 3000000000, 1, '2.5', 12, 'yes', '2026-01-02 03:04:05', 'x')")
        row = q("SELECT i, l, f, d, s, b FROM T")[0]
        self.assertEqual([7, 3000000000, 1.0, 2.5, "12", True], row)
        self.assertEqual("2026-01-02 03:04:05", one("SELECT CAST(t AS TEXT) FROM T"))

    def test_dates(self):
        run("CREATE TABLE T (id INTEGER PRIMARY KEY, t DATETIME DEFAULT CURRENT_TIMESTAMP)")
        run("INSERT INTO T (t) VALUES ('2026-01-01'), (?)", datetime.datetime(2026, 6, 1, 12))
        run("INSERT INTO T (id) VALUES (3)")
        self.assertEqual([[2]], q("SELECT id FROM T WHERE t BETWEEN '2026-02-01' AND '2026-07-01'"))
        self.assertEqual([[1]], q("SELECT id FROM T WHERE t = ?", datetime.datetime(2026, 1, 1)))
        self.assertTrue(one("SELECT t IS NOT NULL FROM T WHERE id = 3"))
        self.fails("constraint", run, "INSERT INTO T (t) VALUES ('soon')")

    def test_unicode(self):
        run("CREATE TABLE T (s TEXT)")
        run("INSERT INTO T VALUES (?)", u"caf\xe9")
        self.assertEqual([[u"caf\xe9"]], q("SELECT s FROM T WHERE s LIKE ?", u"%\xe9"))


class SchemaTest(TagDbTestCase):
    def test_create_and_drop(self):
        run("CREATE TABLE T (a INT)")
        run("CREATE TABLE IF NOT EXISTS T (b INT)")
        self.assertEqual(["a"], tagdb.runQuery("SELECT * FROM T").names)
        self.fails("sql", run, "CREATE TABLE T (a INT)")
        run("DROP TABLE T")
        run("DROP TABLE IF EXISTS T")
        self.fails("sql", run, "DROP TABLE T")
        for sql in ["CREATE TABLE X (a INT, A INT)", "CREATE TABLE X (a INT PRIMARY KEY, b INT PRIMARY KEY)",
                    "CREATE TABLE X (a INT, PRIMARY KEY (b))", "CREATE TABLE X (a INT CHECK (a > 1))",
                    "CREATE TABLE X (a INT, UNIQUE (a))"]:
            self.fails("sql", run, sql)
        self.assertEqual([], tagdb.getTables())

    def test_table_level_primary_key(self):
        run("CREATE TABLE T (a TEXT, b INT, PRIMARY KEY (a))")
        run("INSERT INTO T VALUES ('x', 1)")
        self.fails("constraint", run, "INSERT INTO T VALUES ('x', 2)")
        self.fails("constraint", run, "INSERT INTO T VALUES (NULL, 2)")

    def test_unique_is_accepted_but_not_enforced(self):
        run("CREATE TABLE T (a INT UNIQUE)")
        self.assertEqual(2, run("INSERT INTO T VALUES (1), (1)"))

    def test_alter(self):
        self.seed()
        run("ALTER TABLE Alarms ADD COLUMN Area TEXT NOT NULL DEFAULT 'main'")
        self.assertEqual([["main"]], q("SELECT DISTINCT Area FROM Alarms"))
        self.fails("constraint", run, "UPDATE Alarms SET Area = NULL")
        self.fails("sql", run, "ALTER TABLE Alarms ADD area TEXT")
        self.fails("constraint", run, "ALTER TABLE Alarms ADD Other TEXT NOT NULL")
        self.fails("sql", run, "ALTER TABLE Alarms ADD k INT PRIMARY KEY")

    def test_quoted_names(self):
        run('CREATE TABLE "My Table" ("order" INT, [a b] INT, `c` INT)')
        run('INSERT INTO "My Table" ("order", [a b]) VALUES (1, 2)')
        self.assertEqual([[1, 2]], q('SELECT "order", t."a b" FROM "My Table" t'))


class DatabaseTest(TagDbTestCase):
    def setUp(self):
        TagDbTestCase.setUp(self)
        self.saved = dict(tagdb.DATABASES), dict(tagdb.NAMED_QUERIES)
        tagdb.DATABASES["recipes"] = "[default]Line1/Recipes/"

    def tearDown(self):
        for current, saved in zip((tagdb.DATABASES, tagdb.NAMED_QUERIES), self.saved):
            current.clear()
            current.update(saved)

    def test_databases(self):
        run("CREATE TABLE Steps (a INT)", database="recipes")
        run("INSERT INTO Steps VALUES (1)", database="[default]Line1/Recipes")
        self.assertEqual(1, one('SELECT COUNT(*) FROM "[default]Line1/Recipes/Steps"'))
        self.assertEqual(["steps"], tagdb.getTables("recipes"))
        self.assertEqual([], tagdb.getTables())
        self.fails("sql", q, "SELECT * FROM Steps")
        self.fails("database", q, "SELECT 1 FROM Steps", database="nope")
        self.assertEqual([["default", "[default]TagDB", True], ["recipes", "[default]Line1/Recipes/", False]],
                         tagdb.getConnections().rows)

    def test_named_queries(self):
        self.seed()
        tagdb.NAMED_QUERIES.update({
            "Alarms/By": "SELECT id FROM Alarms WHERE Station = :station AND id > :Min",
            "Count": {"sql": "SELECT COUNT(*) FROM Alarms", "type": "scalar"},
            "Add": "INSERT INTO Alarms (Station) VALUES (:s)",
        })
        self.assertEqual([[3]], tagdb.runNamedQuery("Alarms/By", {"station": "ST10", "min": 1}).rows)
        self.assertEqual([[1], [3]], tagdb.runNamedQuery("Proj", "Alarms/By", {"station": "ST10", "min": 0}).rows)
        self.assertEqual(4, tagdb.runNamedQuery("Count"))
        self.assertEqual(5, tagdb.runNamedQuery("Add", {"s": "a"}, getKey=True))
        self.fails("named", tagdb.runNamedQuery, "Nope")
        self.fails("request", tagdb.runNamedQuery, "Alarms/By", {"station": "ST10"})


class TransactionTest(TagDbTestCase):
    def setUp(self):
        TagDbTestCase.setUp(self)
        self.seed()
        self.tx = tagdb.beginTransaction()

    def priority(self, **kw):
        return one("SELECT Priority FROM Alarms WHERE id = 1", **kw)

    def set(self, value, **kw):
        run("UPDATE Alarms SET Priority = ? WHERE id = 1", value, **kw)

    def test_commit_and_isolation(self):
        self.set(9, tx=self.tx)
        run("DELETE FROM Stations", tx=self.tx)
        self.assertEqual((9, 3), (self.priority(tx=self.tx), self.priority()))
        tagdb.commitTransaction(self.tx)
        self.assertEqual((9, 0), (self.priority(), one("SELECT COUNT(*) FROM Stations")))

    def test_pending_changes_survive_ddl(self):
        self.set(9, tx=self.tx)
        run("CREATE TABLE IF NOT EXISTS Alarms (a INT)", tx=self.tx)
        for sql in ["ALTER TABLE Alarms ADD x INT", "DROP TABLE Alarms"]:
            self.fails("tx", run, sql, tx=self.tx)
        self.assertEqual(9, one('SELECT Priority FROM "[default]TagDB/Alarms" WHERE id=1', tx=self.tx))
        tagdb.commitTransaction(self.tx)
        self.assertEqual(9, self.priority())

    def test_expired_commit(self):
        tx = tagdb.beginTransaction(timeout=500)
        self.set(9, tx=tx)
        tagdb._eng().txs[tx].last -= 0.75
        self.fails("tx", tagdb.commitTransaction, tx)
        self.assertEqual(3, self.priority())

    def test_order_alias_after_star(self):
        rows = q("SELECT *, -id AS reversed FROM Alarms ORDER BY reversed")
        self.assertEqual([4, 3, 2, 1], [r[0] for r in rows])

    def test_rollback(self):
        self.set(9, tx=self.tx)
        tagdb.rollbackTransaction(self.tx)
        self.assertEqual(3, self.priority(tx=self.tx))
        tagdb.commitTransaction(self.tx)
        self.assertEqual(3, self.priority())

    def test_conflict_discards_the_transaction(self):
        self.set(9, tx=self.tx)
        run("DELETE FROM Stations", tx=self.tx)
        self.set(7)
        self.fails("busy", tagdb.commitTransaction, self.tx)
        self.assertEqual((7, 3), (self.priority(), one("SELECT COUNT(*) FROM Stations")))
        self.set(8, tx=self.tx)
        tagdb.commitTransaction(self.tx)
        self.assertEqual(8, self.priority())

    def test_outside_tag_write_is_a_conflict(self):
        self.set(9, tx=self.tx)
        self.store.write_table(self.table())
        self.fails("busy", tagdb.commitTransaction, self.tx)

    def table(self):
        t = self.store.read_table("[default]TagDB/Alarms")
        t.path = "[default]TagDB/Alarms"
        return t

    def test_closed_and_expired(self):
        tagdb.closeTransaction(self.tx)
        self.fails("tx", self.priority, tx=self.tx)
        tx = tagdb.beginTransaction(timeout=5000)
        self.set(9, tx=tx)
        tagdb._eng().txs[tx].last -= 6
        self.fails("tx", self.priority, tx=tx)
        self.assertEqual(3, self.priority())

    def test_ddl_is_not_rolled_back(self):
        run("CREATE TABLE T (a INT)", tx=self.tx)
        tagdb.rollbackTransaction(self.tx)
        self.assertEqual(0, one("SELECT COUNT(*) FROM T"))


# ------------------------------------------------------------------ Ignition store

class FakeDataset(object):
    def __init__(self, names, types, columns):
        self.names, self.types, self.columns = list(names), list(types), columns

    def getColumnCount(self):
        return len(self.names)

    def getColumnNames(self):
        return self.names

    def getColumnType(self, i):
        return self.types[i]

    def getRowCount(self):
        return len(self.columns[0]) if self.names else 0

    def getValueAt(self, row, col):
        return self.columns[col][row]


class Quality(str):
    def isGood(self):
        return self == "Good"


class QV(object):
    def __init__(self, value, quality="Good", stamp=None):
        self.value, self.quality, self.timestamp = value, Quality(quality), stamp


class FakeTags(object):
    """Just enough of system.tag for Dataset tags."""
    def __init__(self):
        from java.util import Date
        self.Date = Date
        self.tags, self.clock, self.write_quality = {}, 0, "Good"

    def _touch(self, tag):
        self.clock += 1
        tag["stamp"] = self.Date(self.clock)

    def readBlocking(self, paths):
        out = []
        for p in paths:
            base, _, prop = p.partition(".")
            tag = self.tags.get(base)
            if tag is None:
                out.append(QV(None, "Bad_NotFound"))
            else:
                out.append(QV(tag.get(prop or "value"), "Good", tag.get("stamp")))
        return out

    def writeBlocking(self, paths, values):
        if self.write_quality == "Good":
            for p, v in zip(paths, values):
                self.tags[p]["value"] = v
                self._touch(self.tags[p])
        return [Quality(self.write_quality) for _ in paths]

    def exists(self, path):
        return path in self.tags

    def configure(self, parent, configs, policy):
        assert parent.endswith("]") or parent in self.tags, "parent folder is missing"
        for c in configs:
            path = parent + ("" if parent.endswith("]") else "/") + c["name"]
            assert (policy == "m") == (path in self.tags)
            self.tags.setdefault(path, {}).update(c)
            self._touch(self.tags[path])
        return [Quality("Good") for _ in configs]

    def deleteTags(self, paths):
        for p in paths:
            del self.tags[p]
        return [Quality("Good") for _ in paths]

    def browse(self, folder, flt):
        found = [t for p, t in self.tags.items()
                 if p.startswith(folder + "/") and t["tagType"] == flt["tagType"]]
        return type("Results", (), {"getResults": lambda _: found})()


class IgnitionStoreTest(TagDbTestCase):
    PATH = "[default]TagDB/Alarms"

    def setUp(self):
        self.modules = []
        name = ""
        for part in "com.inductiveautomation.ignition.common".split("."):
            name = name + "." + part if name else part
            self.modules.append((name, sys.modules.get(name)))
            sys.modules[name] = types.ModuleType(name)
        sys.modules[name].BasicDataset = FakeDataset
        self.tags = FakeTags()
        tagdb.system = type("system", (), {
            "tag": self.tags, "dataset": type("dataset", (), {"toPyDataSet": staticmethod(lambda ds: ds)})})
        tagdb._use_store(tagdb._IgnitionStore())
        self.seed()

    def tearDown(self):
        for name, old in self.modules:
            if old is None:
                del sys.modules[name]
            else:
                sys.modules[name] = old
        del tagdb.system

    def rows(self, sql):
        ds = tagdb.runQuery(sql)
        return [[ds.getValueAt(r, c) for c in range(ds.getColumnCount())] for r in range(ds.getRowCount())]

    def test_round_trip(self):
        self.assertEqual([[1, "ST10", 3, "jam"], [4, "ST30", None, "x"]],
                         self.rows("SELECT * FROM Alarms WHERE id IN (1, 4)"))
        names = [t.getName() for t in self.tags.tags[self.PATH]["value"].types]
        self.assertEqual(["java.lang.Integer", "java.lang.String", "java.lang.Integer", "java.lang.String"], names)
        run("CREATE TABLE T (l BIGINT, f FLOAT, d DOUBLE, b BOOLEAN, t DATETIME, o)")
        run("INSERT INTO T VALUES (5, 1.5, 2.5, TRUE, '2026-01-02', 'x'), (NULL, NULL, NULL, NULL, NULL, NULL)")
        self.assertEqual([[5, 1.5, 2.5, True, "2026-01-02 00:00:00", "x"], [None] * 6],
                         self.rows("SELECT l, f, d, b, CAST(t AS TEXT), o FROM T"))

    def test_rules_live_in_documentation(self):
        self.assertTrue('"pk": "id"' in self.tags.tags[self.PATH]["documentation"])
        run("ALTER TABLE Alarms ADD Area TEXT DEFAULT 'main'")
        self.assertTrue('"Area": "main"' in self.tags.tags[self.PATH]["documentation"])
        self.tags.tags[self.PATH]["documentation"] = "my notes"
        self.assertEqual(1, run("INSERT INTO Alarms (id) VALUES (1)"))

    def test_existing_and_foreign_tags(self):
        self.tags.tags["[default]TagDB/Empty"] = {"tagType": "AtomicTag", "dataType": "DataSet", "value": None}
        self.assertEqual([], self.rows("SELECT * FROM Empty"))
        self.tags.tags["[default]TagDB/Number"] = {"tagType": "AtomicTag", "dataType": "Int4", "value": 5, "name": "Number"}
        self.fails("database", tagdb.runQuery, "SELECT * FROM Number")
        del self.tags.tags["[default]TagDB/Empty"]
        self.assertEqual(["Alarms", "Stations"], tagdb.getTables())

    def test_drop_checks_type_and_quality(self):
        self.tags.tags["[default]TagDB/Other"] = {"dataType": "String", "value": None}
        self.fails("database", run, "DROP TABLE Other")
        self.tags.deleteTags = lambda paths: [Quality("Bad_AccessDenied")]
        self.fails("database", run, "DROP TABLE Alarms")

    def test_failed_metadata_write(self):
        self.tags.configure = lambda *args: [Quality("Bad_AccessDenied")]
        self.fails("database", run, "ALTER TABLE Alarms ADD Area TEXT DEFAULT 'main'")

    def test_failed_write(self):
        self.tags.write_quality = "Bad_AccessDenied"
        self.fails("database", run, "DELETE FROM Alarms")

    def test_transaction_sees_outside_change(self):
        tx = tagdb.beginTransaction()
        run("DELETE FROM Alarms", tx=tx)
        self.tags.writeBlocking([self.PATH], [self.tags.tags[self.PATH]["value"]])
        self.fails("busy", tagdb.commitTransaction, tx)
        run("DELETE FROM Alarms", tx=tx)
        tagdb.commitTransaction(tx)
        self.assertEqual([], self.rows("SELECT * FROM Alarms"))

    def test_nested_folder_and_drop(self):
        run("CREATE TABLE T (a INT)", database="[default]A/B/C")
        self.assertEqual("Folder", self.tags.tags["[default]A/B"]["tagType"])
        run("DROP TABLE T", database="[default]A/B/C")
        self.assertFalse("[default]A/B/C/T" in self.tags.tags)


if jarray is None:
    del IgnitionStoreTest


if __name__ == "__main__":
    unittest.main()
