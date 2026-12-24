"""
tagdb - system.db-style functions where every table is a Dataset memory tag.

Paste into a Project Library script named "tagdb" and call:
    tagdb.runPrepQuery("SELECT * FROM Alarms WHERE Station = ?", ["ST10"])

A "database" is a tag folder (see DATABASES); each Dataset tag in it is a table
and each dataset column is a table column. SQL runs in this script.

Supported SQL (one statement per call):
  SELECT [DISTINCT] ... FROM t [alias] [[LEFT] JOIN t2 ON ...] [WHERE] [GROUP BY]
         [HAVING] [ORDER BY ... ASC|DESC] [LIMIT n [OFFSET m]]
         aggregates COUNT SUM AVG MIN MAX TOTAL GROUP_CONCAT, CASE, CAST,
         IN (list | SELECT), EXISTS, LIKE, BETWEEN, IS NULL, scalar subqueries
  INSERT INTO t [(cols)] VALUES (...)[, (...)] | SELECT ...
  UPDATE t SET c = expr, ... [WHERE ...]
  DELETE FROM t [WHERE ...]
  CREATE TABLE [IF NOT EXISTS] t (col TYPE [PRIMARY KEY] [NOT NULL] [DEFAULT x], ...)
  DROP TABLE [IF EXISTS] t
  ALTER TABLE t ADD [COLUMN] col TYPE [...]
Parameters: ? (positional list) or :name (dict, named queries).
"""
import re
import json
import math
import time
import uuid
import threading
import datetime as _dt
from contextlib import contextmanager
from functools import cmp_to_key

# ------------------------------------------------------------------ settings
# database name -> tag folder. A database argument starting with "[" is used
# as a folder path directly.
DATABASES = {"default": "[default]TagDB"}
DEFAULT_DATABASE = "default"
TX_DEFAULT_TIMEOUT_MS = 30000

# Named queries for runNamedQuery: path -> SQL string, or
# {"sql": ..., "type": "query"|"update"|"scalar", "database": ""}.
NAMED_QUERIES = {}

READ_UNCOMMITTED = 1
READ_COMMITTED = 2
REPEATABLE_READ = 4
SERIALIZABLE = 8

# ------------------------------------------------------------------ compat
try:
    _text = unicode
    _str_types = (str, unicode)
    _int_types = (int, long)
except NameError:
    _text = str
    _str_types = (str,)
    _int_types = (int,)

try:
    from java.util import Date as _JDate
except ImportError:
    _JDate = None


class TagDbError(Exception):
    """kind: sql | constraint | busy | tx | database | named | request"""
    def __init__(self, message, kind="sql"):
        Exception.__init__(self, message)
        self.kind = kind


# ------------------------------------------------------------------ values

def _is_date(v):
    if _JDate is not None and isinstance(v, _JDate):
        return True
    return isinstance(v, (_dt.datetime, _dt.date))


def _date_ms(v):
    if _JDate is not None and isinstance(v, _JDate):
        return float(v.getTime())
    if isinstance(v, _dt.datetime):
        return time.mktime(v.timetuple()) * 1000.0 + v.microsecond // 1000
    return time.mktime(v.timetuple()) * 1000.0


def _make_date(ms):
    if _JDate is not None:
        return _JDate(int(ms))
    return _dt.datetime.fromtimestamp(ms / 1000.0)


def _now():
    return _make_date(time.time() * 1000.0)


_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                 "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d")


def _parse_date(s):
    s = s.strip().replace("Z", "")
    for fmt in _DATE_FORMATS:
        try:
            return _make_date(_date_ms(_dt.datetime.strptime(s, fmt)))
        except ValueError:
            continue
    raise ValueError("not a date: %r" % s)


def _date_iso(v):
    ms = _date_ms(v)
    d = _dt.datetime.fromtimestamp(ms / 1000.0)
    return d.strftime("%Y-%m-%d %H:%M:%S") + (".%03d" % (int(ms) % 1000) if int(ms) % 1000 else "")


def _is_num(v):
    return isinstance(v, _int_types + (float,)) and not isinstance(v, bool)


def _to_num(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if _is_num(v):
        return v
    if isinstance(v, _str_types):
        s = v.strip()
        try:
            return int(s)
        except ValueError:
            try:
                return float(s)
            except ValueError:
                raise TagDbError("cannot use %r as a number" % v)
    if _is_date(v):
        return _date_ms(v)
    try:
        return float(v)
    except Exception:
        raise TagDbError("cannot use %r as a number" % (v,))


def _text_of(v):
    if v is None:
        return None
    if isinstance(v, _str_types):
        return v
    if isinstance(v, bool):
        return u"1" if v else u"0"
    if _is_date(v):
        return _text(_date_iso(v))
    return _text(v)


def _truth(v):
    if v is None:
        return False
    if isinstance(v, _str_types):
        try:
            return float(v) != 0
        except ValueError:
            return False
    if _is_num(v) or isinstance(v, bool):
        return v != 0
    return True


def _rank(v):
    if v is None:
        return 0
    if isinstance(v, bool) or _is_num(v) or _is_date(v):
        return 1
    if isinstance(v, _str_types):
        return 2
    return 3


def _norm(v):
    if isinstance(v, bool):
        return int(v)
    if _is_date(v):
        return _date_ms(v)
    if _rank(v) == 3:
        return _text(v)
    return v


def _compare(a, b):
    """Non-null compare. Numbers < text; numeric/date-looking text compares as such."""
    ra, rb = _rank(a), _rank(b)
    if ra != rb:
        if (ra, rb) in ((1, 2), (2, 1)):
            num, s = (a, b) if ra == 1 else (b, a)
            try:
                conv = _date_ms(_parse_date(s)) if _is_date(num) else float(s)
            except ValueError:
                return -1 if ra < rb else 1
            if ra == 1:
                b = conv
            else:
                a = conv
        else:
            return -1 if ra < rb else 1
    x, y = _norm(a), _norm(b)
    return (x > y) - (x < y)


def _sort_cmp(a, b):
    if a is None or b is None:
        return (a is not None) - (b is not None)
    return _compare(a, b)


def _gkey(v):
    return (_rank(v), _norm(v)) if v is not None else (0, None)


def _arith(op, a, b):
    if a is None or b is None:
        return None
    if op == "||":
        return _text_of(a) + _text_of(b)
    x, y = _to_num(a), _to_num(b)
    if op == "+":
        return x + y
    if op == "-":
        return x - y
    if op == "*":
        return x * y
    both_int = isinstance(x, _int_types) and isinstance(y, _int_types)
    if y == 0:
        return None
    if op == "/":
        if both_int:
            q = abs(x) // abs(y)
            return q if (x >= 0) == (y >= 0) else -q
        return float(x) / y
    if op == "%":
        r = math.fmod(x, y)
        return int(r) if both_int else r
    raise TagDbError("bad operator %s" % op)


_like_cache = {}


def _like(s, pat, esc):
    key = (pat, esc)
    rx = _like_cache.get(key)
    if rx is None:
        out, i = [], 0
        while i < len(pat):
            ch = pat[i]
            if esc and ch == esc and i + 1 < len(pat):
                out.append(re.escape(pat[i + 1]))
                i += 2
                continue
            out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
            i += 1
        rx = re.compile("^" + "".join(out) + "$", re.I | re.S)
        if len(_like_cache) < 500:
            _like_cache[key] = rx
    return rx.match(s) is not None


# ------------------------------------------------------------------ types

def _sql_type(words):
    t = " ".join(words).upper()
    if not t:
        return "object"
    if "BOOL" in t or t == "BIT":
        return "bool"
    if "DATE" in t or "TIME" in t:
        return "date"
    if "BIGINT" in t or t.startswith("LONG"):
        return "long"
    if "INT" in t:
        return "int"
    if "CHAR" in t or "CLOB" in t or "TEXT" in t or "STRING" in t:
        return "str"
    if t.startswith("FLOAT") and "8" not in t:
        return "float"
    if "REAL" in t or "DOUB" in t or "FLOA" in t or "NUMERIC" in t or "DECIMAL" in t:
        return "double"
    if "BLOB" in t or "OBJECT" in t or "ANY" in t:
        return "object"
    return "str"


def _coerce(v, typ, col=None):
    if v is None or typ == "object":
        return v
    try:
        if typ in ("int", "long"):
            if isinstance(v, bool):
                return int(v)
            if isinstance(v, _int_types):
                n = v
            elif isinstance(v, float):
                if v != v or v != int(v):
                    raise ValueError
                n = int(v)
            elif isinstance(v, _str_types):
                s = v.strip()
                try:
                    n = int(s)
                except ValueError:
                    f = float(s)
                    if f != int(f):
                        raise ValueError
                    n = int(f)
            elif _is_date(v):
                n = int(_date_ms(v))
            else:
                n = int(v)
            if typ == "int" and not (-2147483648 <= n <= 2147483647):
                raise ValueError
            return int(n)
        if typ in ("float", "double"):
            if isinstance(v, bool):
                return float(int(v))
            if _is_date(v):
                return _date_ms(v)
            return float(v)
        if typ == "str":
            return v if isinstance(v, _str_types) else _text_of(v)
        if typ == "bool":
            if isinstance(v, bool):
                return v
            if _is_num(v):
                return v != 0
            s = _text(v).strip().lower()
            if s in ("1", "true", "t", "yes", "y", "on"):
                return True
            if s in ("0", "false", "f", "no", "n", "off", ""):
                return False
            raise ValueError
        if typ == "date":
            if _is_date(v):
                if _JDate is not None and not isinstance(v, _JDate):
                    return _make_date(_date_ms(v))
                return v
            if _is_num(v):
                return _make_date(v)
            if isinstance(v, _str_types):
                return _parse_date(v)
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise TagDbError("cannot store %r in %s column %s" % (v, typ, col or ""), "constraint")
    return v


def _infer_type(values):
    kinds = set()
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            kinds.add("bool")
        elif isinstance(v, _int_types):
            kinds.add("long")
        elif isinstance(v, float):
            kinds.add("double")
        elif isinstance(v, _str_types):
            kinds.add("str")
        elif _is_date(v):
            kinds.add("date")
        else:
            kinds.add("object")
    if len(kinds) == 1:
        return kinds.pop()
    if kinds and kinds <= set(["long", "double"]):
        return "double"
    return "object"


# ------------------------------------------------------------------ tokenizer

_TOKEN_RE = re.compile(r"""
    (?P<ws>\s+|--[^\n]*|/\*.*?\*/)
  | (?P<num>(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)
  | (?P<str>'(?:[^']|'')*')
  | (?P<qid>"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\])
  | (?P<nparam>[:@][A-Za-z_][A-Za-z0-9_]*)
  | (?P<param>\?)
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op><=|>=|<>|!=|==|\|\||[(),.*+\-/%=<>;])
""", re.S | re.X)


class _Tok(object):
    __slots__ = ("kind", "value", "start", "end")

    def __init__(self, kind, value, start, end):
        self.kind, self.value, self.start, self.end = kind, value, start, end


def _tokenize(sql):
    toks, pos, n = [], 0, len(sql)
    while pos < n:
        m = _TOKEN_RE.match(sql, pos)
        if not m:
            raise TagDbError("unrecognized token near %r" % sql[pos:pos + 15])
        kind = m.lastgroup
        text = m.group(kind)
        if kind != "ws":
            if kind == "num":
                val = float(text) if ("." in text or "e" in text or "E" in text) else int(text)
            elif kind == "str":
                val = text[1:-1].replace("''", "'")
            elif kind == "qid":
                val = text[1:-1].replace('""', '"') if text[0] == '"' else text[1:-1]
            elif kind == "nparam":
                val = text[1:]
            else:
                val = text
            toks.append(_Tok(kind, val, m.start(), m.end()))
        pos = m.end()
    toks.append(_Tok("eof", None, n, n))
    return toks


# ------------------------------------------------------------------ parser

_RESERVED = set("""FROM WHERE GROUP ORDER LIMIT OFFSET HAVING JOIN INNER LEFT RIGHT FULL
CROSS OUTER ON UNION AS AND OR NOT SET VALUES SELECT INTO BY ASC DESC IS IN LIKE BETWEEN
CASE WHEN THEN ELSE END NULL EXCEPT INTERSECT""".split())
_AGGS = set(["COUNT", "SUM", "AVG", "MIN", "MAX", "TOTAL", "GROUP_CONCAT"])
_COL_CONSTRAINTS = set(["PRIMARY", "NOT", "NULL", "DEFAULT", "UNIQUE", "CHECK", "REFERENCES",
                        "CONSTRAINT", "AUTOINCREMENT", "COLLATE"])


class _Parser(object):
    def __init__(self, sql):
        self.sql = sql
        self.toks = _tokenize(sql)
        self.i = 0
        self.npos = 0
        self.named = set()

    # -- helpers
    def peek(self, k=0):
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else self.toks[-1]

    def next(self):
        t = self.toks[self.i]
        if t.kind != "eof":
            self.i += 1
        return t

    def error(self, t=None):
        t = t or self.peek()
        if t.kind == "eof":
            return TagDbError("incomplete input")
        return TagDbError("near \"%s\": syntax error" % self.sql[t.start:t.end])

    def is_kw(self, *words):
        t = self.peek()
        return t.kind == "id" and t.value.upper() in words

    def accept_kw(self, *words):
        if self.is_kw(*words):
            return self.next().value.upper()
        return None

    def expect_kw(self, word):
        if not self.accept_kw(word):
            raise self.error()

    def is_op(self, op, k=0):
        t = self.peek(k)
        return t.kind == "op" and t.value == op

    def accept_op(self, op):
        if self.is_op(op):
            self.next()
            return True
        return False

    def expect_op(self, op):
        if not self.accept_op(op):
            raise self.error()

    def ident(self):
        t = self.peek()
        if t.kind in ("id", "qid"):
            self.next()
            return t.value
        raise self.error()

    def alias(self):
        if self.accept_kw("AS"):
            return self.ident()
        t = self.peek()
        if t.kind == "qid" or (t.kind == "id" and t.value.upper() not in _RESERVED):
            return self.ident()
        return None

    # -- statements
    def parse(self):
        st = self.statement()
        self.accept_op(";")
        if self.peek().kind != "eof":
            raise TagDbError("only one SQL statement per call (near \"%s\")"
                             % self.sql[self.peek().start:self.peek().end])
        return st

    def statement(self):
        if self.is_kw("SELECT"):
            return self.select()
        kw = self.accept_kw("INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER")
        if kw is None:
            raise self.error()
        return getattr(self, "st_" + kw.lower())()

    def select(self):
        self.expect_kw("SELECT")
        s = {"type": "select", "distinct": False, "items": [], "from": [], "where": None,
             "group": [], "having": None, "order": [], "limit": None, "offset": None}
        if self.accept_kw("DISTINCT"):
            s["distinct"] = True
        else:
            self.accept_kw("ALL")
        while True:
            s["items"].append(self.select_item())
            if not self.accept_op(","):
                break
        if self.accept_kw("FROM"):
            s["from"] = self.from_clause()
        if self.accept_kw("WHERE"):
            s["where"] = self.expr()
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            s["group"] = self.expr_list()
        if self.accept_kw("HAVING"):
            s["having"] = self.expr()
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            while True:
                e = self.expr()
                desc = self.accept_kw("ASC", "DESC") == "DESC"
                s["order"].append((e, desc))
                if not self.accept_op(","):
                    break
        if self.accept_kw("LIMIT"):
            a = self.expr()
            if self.accept_kw("OFFSET"):
                s["limit"], s["offset"] = a, self.expr()
            elif self.accept_op(","):
                s["offset"], s["limit"] = a, self.expr()
            else:
                s["limit"] = a
        return s

    def select_item(self):
        t = self.peek()
        if self.accept_op("*"):
            return ("star", None)
        if t.kind in ("id", "qid") and self.is_op(".", 1) and self.is_op("*", 2):
            self.i += 3
            return ("star", t.value.lower())
        start = self.peek().start
        e = self.expr()
        text = self.sql[start:self.toks[self.i - 1].end]
        return ("expr", e, self.alias(), text)

    def table_ref(self):
        name = self.ident()
        return name, self.alias()

    def from_clause(self):
        name, alias = self.table_ref()
        items = [(name, alias, "INNER", None)]
        while True:
            if self.accept_op(","):
                name, alias = self.table_ref()
                items.append((name, alias, "INNER", None))
                continue
            jt = None
            if self.accept_kw("CROSS"):
                jt = "INNER"
            elif self.accept_kw("INNER"):
                jt = "INNER"
            elif self.accept_kw("LEFT"):
                self.accept_kw("OUTER")
                jt = "LEFT"
            elif self.is_kw("JOIN"):
                jt = "INNER"
            elif self.is_kw("RIGHT", "FULL"):
                raise TagDbError("RIGHT and FULL joins are not supported")
            else:
                break
            self.expect_kw("JOIN")
            name, alias = self.table_ref()
            on = self.expr() if self.accept_kw("ON") else None
            items.append((name, alias, jt, on))
        return items

    def st_insert(self):
        self.expect_kw("INTO")
        st = {"type": "insert", "table": self.ident(), "cols": None, "values": None, "select": None}
        if self.accept_op("("):
            st["cols"] = [self.ident()]
            while self.accept_op(","):
                st["cols"].append(self.ident())
            self.expect_op(")")
        if self.accept_kw("VALUES"):
            st["values"] = []
            while True:
                self.expect_op("(")
                st["values"].append(self.expr_list())
                self.expect_op(")")
                if not self.accept_op(","):
                    break
        elif self.is_kw("SELECT"):
            st["select"] = self.select()
        else:
            raise self.error()
        return st

    def st_update(self):
        st = {"type": "update", "table": self.ident(), "sets": [], "where": None}
        self.expect_kw("SET")
        while True:
            col = self.ident()
            self.expect_op("=")
            st["sets"].append((col, self.expr()))
            if not self.accept_op(","):
                break
        if self.accept_kw("WHERE"):
            st["where"] = self.expr()
        return st

    def st_delete(self):
        self.expect_kw("FROM")
        st = {"type": "delete", "table": self.ident(), "where": None}
        if self.accept_kw("WHERE"):
            st["where"] = self.expr()
        return st

    def if_exists(self, negate):
        if self.accept_kw("IF"):
            if negate:
                self.expect_kw("NOT")
            self.expect_kw("EXISTS")
            return True
        return False

    def st_create(self):
        self.expect_kw("TABLE")
        st = {"type": "create", "ifnot": self.if_exists(True), "table": self.ident(),
              "cols": [], "pk": None}
        self.expect_op("(")
        while True:
            if self.accept_kw("PRIMARY"):
                self.expect_kw("KEY")
                self.expect_op("(")
                st["pk"] = self.ident()
                self.expect_op(")")
            elif self.is_kw("UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT"):
                raise TagDbError("table constraints other than PRIMARY KEY are not supported")
            else:
                st["cols"].append(self.column_def())
            if not self.accept_op(","):
                break
        self.expect_op(")")
        return st

    def column_def(self):
        c = {"name": self.ident(), "words": [], "pk": False, "notnull": False, "default": None}
        while self.peek().kind == "id" and self.peek().value.upper() not in _COL_CONSTRAINTS:
            c["words"].append(self.next().value)
        if self.accept_op("("):
            while not self.accept_op(")"):
                if self.next().kind == "eof":
                    raise self.error()
        while True:
            if self.accept_kw("PRIMARY"):
                self.expect_kw("KEY")
                self.accept_kw("ASC", "DESC")
                c["pk"] = True
            elif self.accept_kw("AUTOINCREMENT", "UNIQUE"):
                pass
            elif self.accept_kw("NOT"):
                self.expect_kw("NULL")
                c["notnull"] = True
            elif self.accept_kw("NULL"):
                pass
            elif self.accept_kw("DEFAULT"):
                c["default"] = self.unary()
            elif self.accept_kw("COLLATE"):
                self.ident()
            elif self.is_kw("CHECK", "REFERENCES", "CONSTRAINT"):
                raise TagDbError("%s is not supported" % self.peek().value.upper())
            else:
                break
        return c

    def st_drop(self):
        self.expect_kw("TABLE")
        return {"type": "drop", "ifexists": self.if_exists(False), "table": self.ident()}

    def st_alter(self):
        self.expect_kw("TABLE")
        table = self.ident()
        self.expect_kw("ADD")
        self.accept_kw("COLUMN")
        return {"type": "alter", "table": table, "col": self.column_def()}

    # -- expressions
    def expr_list(self):
        out = [self.expr()]
        while self.accept_op(","):
            out.append(self.expr())
        return out

    def expr(self):
        a = self.and_expr()
        while self.accept_kw("OR"):
            a = ("or", a, self.and_expr())
        return a

    def and_expr(self):
        a = self.not_expr()
        while self.accept_kw("AND"):
            a = ("and", a, self.not_expr())
        return a

    def not_expr(self):
        if self.accept_kw("NOT"):
            return ("not", self.not_expr())
        return self.cmp_expr()

    def cmp_expr(self):
        a = self.add_expr()
        while True:
            t = self.peek()
            if t.kind == "op" and t.value in ("=", "==", "!=", "<>", "<", "<=", ">", ">="):
                self.next()
                op = {"==": "=", "<>": "!="}.get(t.value, t.value)
                a = ("cmp", op, a, self.add_expr())
                continue
            if self.accept_kw("IS"):
                neg = bool(self.accept_kw("NOT"))
                if self.accept_kw("NULL"):
                    a = ("isnull", a, neg)
                else:
                    a = ("isd", a, self.add_expr(), neg)
                continue
            neg = False
            if self.is_kw("NOT") and self.peek(1).kind == "id" and \
                    self.peek(1).value.upper() in ("IN", "LIKE", "BETWEEN"):
                self.next()
                neg = True
            if self.accept_kw("IN"):
                self.expect_op("(")
                if self.is_kw("SELECT"):
                    items = ("select", self.select())
                elif self.is_op(")"):
                    items = []
                else:
                    items = self.expr_list()
                self.expect_op(")")
                a = ("in", a, items, neg)
            elif self.accept_kw("LIKE"):
                pat = self.add_expr()
                esc = self.add_expr() if self.accept_kw("ESCAPE") else None
                a = ("like", a, pat, esc, neg)
            elif self.accept_kw("BETWEEN"):
                lo = self.add_expr()
                self.expect_kw("AND")
                a = ("between", a, lo, self.add_expr(), neg)
            elif neg:
                raise self.error()
            else:
                return a

    def add_expr(self):
        a = self.mul_expr()
        while self.is_op("+") or self.is_op("-"):
            a = ("bin", self.next().value, a, self.mul_expr())
        return a

    def mul_expr(self):
        a = self.concat_expr()
        while self.is_op("*") or self.is_op("/") or self.is_op("%"):
            a = ("bin", self.next().value, a, self.concat_expr())
        return a

    def concat_expr(self):
        a = self.unary()
        while self.accept_op("||"):
            a = ("bin", "||", a, self.unary())
        return a

    def unary(self):
        if self.accept_op("-"):
            return ("neg", self.unary())
        if self.accept_op("+"):
            return self.unary()
        return self.primary()

    def primary(self):
        t = self.peek()
        if t.kind in ("num", "str"):
            self.next()
            return ("lit", t.value)
        if t.kind == "param":
            self.next()
            self.npos += 1
            return ("param", self.npos - 1)
        if t.kind == "nparam":
            self.next()
            self.named.add(t.value)
            return ("nparam", t.value)
        if self.accept_op("("):
            if self.is_kw("SELECT"):
                e = ("subq", self.select())
            else:
                e = self.expr()
            self.expect_op(")")
            return e
        if t.kind == "id":
            u = t.value.upper()
            if u == "NULL":
                self.next()
                return ("lit", None)
            if u in ("TRUE", "FALSE"):
                self.next()
                return ("lit", u == "TRUE")
            if u in ("CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME"):
                self.next()
                return ("func", "NOW", [], False, False)
            if u == "CASE":
                return self.case()
            if u == "CAST":
                self.next()
                self.expect_op("(")
                e = self.expr()
                self.expect_kw("AS")
                words = []
                while self.peek().kind == "id":
                    words.append(self.next().value)
                if self.accept_op("("):
                    while not self.accept_op(")"):
                        self.next()
                self.expect_op(")")
                return ("cast", e, _sql_type(words))
            if u == "EXISTS" and self.is_op("(", 1):
                self.next()
                self.expect_op("(")
                s = self.select()
                self.expect_op(")")
                return ("exists", s)
        if t.kind in ("id", "qid"):
            self.next()
            if t.kind == "id" and self.is_op("("):
                return self.func(t.value.upper())
            if self.accept_op("."):
                return ("col", t.value, self.ident())
            if t.kind == "id" and t.value.upper() in _RESERVED:
                raise self.error(t)
            return ("col", None, t.value)
        raise self.error()

    def func(self, name):
        self.expect_op("(")
        if self.accept_op("*"):
            self.expect_op(")")
            return ("func", name, [], False, True)
        distinct = bool(self.accept_kw("DISTINCT"))
        args = [] if self.is_op(")") else self.expr_list()
        self.expect_op(")")
        return ("func", name, args, distinct, False)

    def case(self):
        self.next()
        base = None if self.is_kw("WHEN") else self.expr()
        whens = []
        while self.accept_kw("WHEN"):
            w = self.expr()
            self.expect_kw("THEN")
            whens.append((w, self.expr()))
        if not whens:
            raise self.error()
        other = self.expr() if self.accept_kw("ELSE") else ("lit", None)
        self.expect_kw("END")
        return ("case", base, whens, other)


# ------------------------------------------------------------------ compiler

def _is_agg(n):
    return n[0] == "func" and n[1] in _AGGS and not (n[1] in ("MIN", "MAX") and len(n[2]) > 1)


def _contains_agg(n):
    if isinstance(n, tuple) and n:
        if n[0] in ("subq", "exists"):
            return False
        if n[0] == "func" and _is_agg(n):
            return True
        return any(_contains_agg(x) for x in n[1:])
    if isinstance(n, list):
        return any(_contains_agg(x) for x in n)
    return False


def _round(x, n=0):
    x, n = float(_to_num(x)), int(_to_num(n))
    m = 10 ** n
    return math.copysign(math.floor(abs(x) * m + 0.5) / m, x)


def _substr(s, start, length=None):
    s, start = _text_of(s), int(_to_num(start))
    i = start - 1 if start > 0 else (len(s) + start if start < 0 else 0)
    i = max(i, 0)
    if length is None:
        return s[i:]
    return s[i:i + max(int(_to_num(length)), 0)]


def _nn(f):
    """Wrap a scalar fn so a NULL first argument returns NULL."""
    return lambda *a: None if a[0] is None else f(*a)


_SCALARS = {
    "UPPER": (1, 1, _nn(lambda s: _text_of(s).upper())),
    "LOWER": (1, 1, _nn(lambda s: _text_of(s).lower())),
    "LENGTH": (1, 1, _nn(lambda s: len(_text_of(s)))),
    "LEN": (1, 1, _nn(lambda s: len(_text_of(s)))),
    "ABS": (1, 1, _nn(lambda x: abs(_to_num(x)))),
    "ROUND": (1, 2, _nn(_round)),
    "FLOOR": (1, 1, _nn(lambda x: int(math.floor(_to_num(x))))),
    "CEIL": (1, 1, _nn(lambda x: int(math.ceil(_to_num(x))))),
    "COALESCE": (1, 99, lambda *a: next((v for v in a if v is not None), None)),
    "IFNULL": (2, 2, lambda a, b: b if a is None else a),
    "ISNULL": (2, 2, lambda a, b: b if a is None else a),
    "NULLIF": (2, 2, lambda a, b: None if a is not None and b is not None and _compare(a, b) == 0 else a),
    "IIF": (3, 3, lambda c, a, b: a if _truth(c) else b),
    "SUBSTR": (2, 3, _nn(_substr)),
    "SUBSTRING": (2, 3, _nn(_substr)),
    "TRIM": (1, 1, _nn(lambda s: _text_of(s).strip())),
    "LTRIM": (1, 1, _nn(lambda s: _text_of(s).lstrip())),
    "RTRIM": (1, 1, _nn(lambda s: _text_of(s).rstrip())),
    "REPLACE": (3, 3, _nn(lambda s, a, b: _text_of(s).replace(_text_of(a), _text_of(b) or u""))),
    "INSTR": (2, 2, _nn(lambda s, a: _text_of(s).find(_text_of(a)) + 1)),
    "MIN": (2, 99, lambda *a: None if None in a else min(a, key=cmp_to_key(_compare))),
    "MAX": (2, 99, lambda *a: None if None in a else max(a, key=cmp_to_key(_compare))),
    "NOW": (0, 0, _now),
    "GETDATE": (0, 0, _now),
    "TOMILLIS": (1, 1, _nn(lambda d: int(_date_ms(_coerce(d, "date"))))),
    "FROMMILLIS": (1, 1, _nn(lambda ms: _make_date(_to_num(ms)))),
}

_CMP = {"=": lambda c: c == 0, "!=": lambda c: c != 0, "<": lambda c: c < 0,
        "<=": lambda c: c <= 0, ">": lambda c: c > 0, ">=": lambda c: c >= 0}


class _Compiler(object):
    """Turns AST nodes into closures f(row, group)."""

    def __init__(self, columns, params, runner):
        self.columns = columns          # [(alias_lower, name_lower)]
        self.params = params
        self.runner = runner            # select-stmt -> (names, types, rows)

    def resolve(self, qual, name):
        nl, ql = name.lower(), qual.lower() if qual else None
        hits = [i for i, (a, c) in enumerate(self.columns) if c == nl and (ql is None or a == ql)]
        if not hits:
            raise TagDbError("no such column: %s" % ("%s.%s" % (qual, name) if qual else name))
        if len(hits) > 1:
            raise TagDbError("ambiguous column name: %s" % name)
        return hits[0]

    def param(self, key):
        p = self.params
        if isinstance(key, int):
            if isinstance(p, dict):
                raise TagDbError("? placeholders need a list of args", "request")
            return p[key]
        if not isinstance(p, dict):
            raise TagDbError(":%s needs a dict of parameters" % key, "request")
        if key in p:
            return p[key]
        for k in p:
            if k.lower() == key.lower():
                return p[k]
        raise TagDbError("missing parameter :%s" % key, "request")

    def lazy(self, stmt, fn):
        box = []

        def get():
            if not box:
                box.append(fn(self.runner(stmt)))
            return box[0]
        return get

    def c(self, n, agg=False):
        k = n[0]
        c = lambda x: self.c(x, agg)
        if k == "lit":
            v = n[1]
            return lambda r, g: v
        if k in ("param", "nparam"):
            v = self.param(n[1])
            return lambda r, g: v
        if k == "col":
            i = self.resolve(n[1], n[2])
            return lambda r, g: None if r is None else r[i]
        if k == "neg":
            f = c(n[1])
            return lambda r, g: (lambda v: None if v is None else -_to_num(v))(f(r, g))
        if k == "bin":
            op, fa, fb = n[1], c(n[2]), c(n[3])
            return lambda r, g: _arith(op, fa(r, g), fb(r, g))
        if k == "cmp":
            test, fa, fb = _CMP[n[1]], c(n[2]), c(n[3])

            def cmpf(r, g):
                a, b = fa(r, g), fb(r, g)
                return None if a is None or b is None else test(_compare(a, b))
            return cmpf
        if k == "isd":
            fa, fb, neg = c(n[1]), c(n[2]), n[3]

            def isd(r, g):
                a, b = fa(r, g), fb(r, g)
                same = (a is None and b is None) or (a is not None and b is not None and _compare(a, b) == 0)
                return same != neg
            return isd
        if k == "and":
            fa, fb = c(n[1]), c(n[2])

            def andf(r, g):
                a = fa(r, g)
                if a is not None and not _truth(a):
                    return False
                b = fb(r, g)
                if b is not None and not _truth(b):
                    return False
                return None if a is None or b is None else True
            return andf
        if k == "or":
            fa, fb = c(n[1]), c(n[2])

            def orf(r, g):
                a = fa(r, g)
                if a is not None and _truth(a):
                    return True
                b = fb(r, g)
                if b is not None and _truth(b):
                    return True
                return None if a is None or b is None else False
            return orf
        if k == "not":
            f = c(n[1])
            return lambda r, g: (lambda v: None if v is None else not _truth(v))(f(r, g))
        if k == "isnull":
            f, neg = c(n[1]), n[2]
            return lambda r, g: (f(r, g) is None) != neg
        if k == "in":
            fa, neg = c(n[1]), n[3]
            if isinstance(n[2], tuple):
                get = self.lazy(n[2][1], lambda res: [row[0] for row in res[2]])
                items = lambda r, g: get()
            else:
                fs = [c(x) for x in n[2]]
                items = lambda r, g: [f(r, g) for f in fs]

            def inf(r, g):
                v = fa(r, g)
                if v is None:
                    return None
                has_null = False
                for w in items(r, g):
                    if w is None:
                        has_null = True
                    elif _compare(v, w) == 0:
                        return not neg
                return None if has_null else neg
            return inf
        if k == "like":
            fa, fp, neg = c(n[1]), c(n[2]), n[4]
            fe = c(n[3]) if n[3] is not None else (lambda r, g: None)

            def likef(r, g):
                s, p = fa(r, g), fp(r, g)
                if s is None or p is None:
                    return None
                return _like(_text_of(s), _text_of(p), _text_of(fe(r, g))) != neg
            return likef
        if k == "between":
            fa, fl, fh, neg = c(n[1]), c(n[2]), c(n[3]), n[4]

            def btw(r, g):
                v, lo, hi = fa(r, g), fl(r, g), fh(r, g)
                if v is None or lo is None or hi is None:
                    return None
                return (_compare(v, lo) >= 0 and _compare(v, hi) <= 0) != neg
            return btw
        if k == "case":
            fb = c(n[1]) if n[1] is not None else None
            whens = [(c(w), c(t)) for w, t in n[2]]
            fe = c(n[3])

            def casef(r, g):
                base = fb(r, g) if fb else None
                for w, t in whens:
                    wv = w(r, g)
                    if fb is None:
                        if _truth(wv):
                            return t(r, g)
                    elif base is not None and wv is not None and _compare(base, wv) == 0:
                        return t(r, g)
                return fe(r, g)
            return casef
        if k == "cast":
            f, typ = c(n[1]), n[2]
            return lambda r, g: _coerce(f(r, g), typ)
        if k == "subq":
            get = self.lazy(n[1], lambda res: res[2][0][0] if res[2] else None)
            return lambda r, g: get()
        if k == "exists":
            get = self.lazy(n[1], lambda res: len(res[2]) > 0)
            return lambda r, g: get()
        if k == "func":
            if _is_agg(n):
                if not agg:
                    raise TagDbError("misuse of aggregate function %s()" % n[1])
                return self.aggregate(n)
            spec = _SCALARS.get(n[1])
            if spec is None:
                raise TagDbError("no such function: %s" % n[1])
            lo, hi, fn = spec
            if not lo <= len(n[2]) <= hi:
                raise TagDbError("wrong number of arguments to function %s()" % n[1])
            fs = [c(x) for x in n[2]]
            return lambda r, g: fn(*[f(r, g) for f in fs])
        raise TagDbError("unsupported expression %s" % k)

    def aggregate(self, n):
        name, args, distinct, star = n[1], n[2], n[3], n[4]
        if star:
            if name != "COUNT":
                raise TagDbError("%s(*) is not valid" % name)
            return lambda r, g: len(g)
        if not args:
            raise TagDbError("wrong number of arguments to function %s()" % name)
        fa = self.c(args[0], False)
        fsep = self.c(args[1], False) if name == "GROUP_CONCAT" and len(args) > 1 else None

        def aggf(r, g):
            vals = [v for v in (fa(x, None) for x in g) if v is not None]
            if distinct:
                seen, uniq = set(), []
                for v in vals:
                    key = _gkey(v)
                    if key not in seen:
                        seen.add(key)
                        uniq.append(v)
                vals = uniq
            if name == "COUNT":
                return len(vals)
            if not vals:
                return 0.0 if name == "TOTAL" else None
            if name in ("SUM", "TOTAL", "AVG"):
                nums = [_to_num(v) for v in vals]
                s = sum(nums)
                if name == "AVG":
                    return float(s) / len(nums)
                return float(s) if name == "TOTAL" else s
            if name == "MIN":
                return min(vals, key=cmp_to_key(_compare))
            if name == "MAX":
                return max(vals, key=cmp_to_key(_compare))
            sep = _text_of(fsep(r, g)) if fsep else u","
            return sep.join(_text_of(v) for v in vals)
        return aggf


# ------------------------------------------------------------------ execution

class _Table(object):
    def __init__(self, name, cols, types, rows, meta=None, stamp=None):
        self.name = name
        self.cols = list(cols)
        self.types = list(types)
        self.rows = rows
        self.meta = meta or {}
        self.stamp = stamp
        self.path = None
        self.key = None
        self.version = 0
        self.meta_changed = False

    def col_index(self, name, required=True):
        nl = name.lower()
        for i, c in enumerate(self.cols):
            if c.lower() == nl:
                return i
        if required:
            raise TagDbError("table %s has no column named %s" % (self.name, name))
        return None

    def pk_index(self):
        pk = self.meta.get("pk")
        return self.col_index(pk, False) if pk else None


def _default_value(meta, col):
    d = (meta.get("defaults") or {}).get(col)
    if d == "$now":
        return _now()
    if isinstance(d, dict) and d.get("$t") == "date":
        return _make_date(d["v"])
    return d


def _check_row(t, row):
    for name in t.meta.get("notnull") or []:
        i = t.col_index(name, False)
        if i is not None and row[i] is None:
            raise TagDbError("NOT NULL constraint failed: %s.%s" % (t.name, name), "constraint")


def _check_pk_unique(t, rows):
    pki = t.pk_index()
    if pki is None:
        return
    seen = set()
    for r in rows:
        if r[pki] is None:
            raise TagDbError("NOT NULL constraint failed: %s.%s" % (t.name, t.cols[pki]), "constraint")
        key = _gkey(r[pki])
        if key in seen:
            raise TagDbError("UNIQUE constraint failed: %s.%s" % (t.name, t.cols[pki]), "constraint")
        seen.add(key)


class _Session(object):
    def __init__(self, eng, folder, tx=None):
        self.eng = eng
        self.folder = folder
        self.tx = tx
        self.cache = tx.cache if tx else {}
        self.dirty = tx.dirty if tx else set()

    def table(self, name):
        path = self.eng.path(self.folder, name)
        key = path.lower()
        t = self.cache.get(key)
        if t is None:
            t = self.eng.store.read_table(path)
            if t is None:
                raise TagDbError("no such table: %s" % name)
            t.path, t.key = path, key
            t.version = self.eng.versions.get(path.lower(), 0)
            self.cache[key] = t
        return t

    def touch(self, t):
        self.dirty.add(t.key)

    def flush(self):
        for key in list(self.dirty):
            self.eng.write(self.cache[key])
        self.dirty.clear()


def _exec_select(st, sess, params):
    runner = lambda sub: _exec_select(sub, sess, params)
    cols, sources = [], []
    for name, alias, jt, on in st["from"]:
        t = sess.table(name)
        a = (alias or name.split("/")[-1]).lower()
        sources.append((t, len(cols), jt, on))
        cols.extend((a, c, ty) for c, ty in zip(t.cols, t.types))
    comp = _Compiler([(a, c.lower()) for a, c, _ in cols], params, runner)
    width = len(cols)

    if not sources:
        rows = [[]]
    else:
        t0 = sources[0][0]
        pad = [None] * (width - len(t0.cols))
        rows = [list(r) + pad for r in t0.rows]
        if sources[0][3] is not None:
            raise TagDbError("ON clause on the first table")
        for t, start, jt, on in sources[1:]:
            onf = comp.c(on) if on is not None else None
            end = start + len(t.cols)
            joined = []
            for r in rows:
                matched = False
                for tr in t.rows:
                    cand = r[:start] + list(tr) + r[end:]
                    if onf is None or _truth(onf(cand, None)):
                        joined.append(cand)
                        matched = True
                if not matched and jt == "LEFT":
                    joined.append(r)
            rows = joined

    if st["where"] is not None:
        wf = comp.c(st["where"])
        rows = [r for r in rows if _truth(wf(r, None))]

    # output columns: (name, fn, source type or None)
    out, aliases = [], {}
    for item in st["items"]:
        if item[0] == "star":
            q = item[1]
            idx = [i for i, (a, _, _) in enumerate(cols) if q is None or a == q]
            if q is not None and not idx:
                raise TagDbError("no such table: %s" % q)
            if not sources:
                raise TagDbError("no tables specified")
            for i in idx:
                out.append((cols[i][1], (lambda i: lambda r, g: None if r is None else r[i])(i), cols[i][2]))
        else:
            _, node, alias, text = item
            styp = None
            if node[0] == "col":
                styp = cols[comp.resolve(node[1], node[2])][2]
                name = alias or node[2]
            else:
                name = alias or text
            if alias:
                aliases[alias.lower()] = len(out)
            out.append((name, comp.c(node, True), styp))

    order = []
    for node, desc in st["order"]:
        if node[0] == "lit" and isinstance(node[1], _int_types) and not isinstance(node[1], bool):
            if not 1 <= node[1] <= len(out):
                raise TagDbError("ORDER BY term out of range: %d" % node[1])
            order.append(("out", node[1] - 1, desc))
        elif node[0] == "col" and node[1] is None and node[2].lower() in aliases:
            order.append(("out", aliases[node[2].lower()], desc))
        else:
            order.append(("expr", comp.c(node, True), desc))

    is_agg = bool(st["group"]) or st["having"] is not None or \
        any(_contains_agg(it[1]) for it in st["items"] if it[0] == "expr") or \
        any(_contains_agg(n) for n, _ in st["order"])

    def emit(r, g):
        vals = [f(r, g) for _, f, _ in out]
        keys = [vals[x] if kind == "out" else x(r, g) for kind, x, _ in order]
        return keys, vals

    results = []
    if is_agg:
        if st["group"]:
            gfs = [comp.c(n) for n in st["group"]]
            groups, keys = {}, []
            for r in rows:
                key = tuple(_gkey(f(r, None)) for f in gfs)
                if key not in groups:
                    groups[key] = []
                    keys.append(key)
                groups[key].append(r)
            group_list = [groups[k] for k in keys]
        else:
            group_list = [rows]
        hf = comp.c(st["having"], True) if st["having"] is not None else None
        for grp in group_list:
            rep = grp[0] if grp else None
            if hf is not None and not _truth(hf(rep, grp)):
                continue
            results.append(emit(rep, grp))
    else:
        results = [emit(r, None) for r in rows]

    if st["distinct"]:
        seen, uniq = set(), []
        for keys, vals in results:
            k = tuple(_gkey(v) for v in vals)
            if k not in seen:
                seen.add(k)
                uniq.append((keys, vals))
        results = uniq

    if order:
        dirs = [d for _, _, d in order]

        def cmp_rows(a, b):
            for x, y, desc in zip(a[0], b[0], dirs):
                c = _sort_cmp(x, y)
                if c:
                    return -c if desc else c
            return 0
        results.sort(key=cmp_to_key(cmp_rows))

    if st["limit"] is not None or st["offset"] is not None:
        lc = _Compiler([], params, runner)
        off = int(_to_num(lc.c(st["offset"])(None, None))) if st["offset"] is not None else 0
        lim = int(_to_num(lc.c(st["limit"])(None, None))) if st["limit"] is not None else -1
        results = results[max(off, 0):] if lim < 0 else results[max(off, 0):max(off, 0) + lim]

    rows_out = [vals for _, vals in results]
    names = [o[0] for o in out]
    types = [o[2] or _infer_type([r[i] for r in rows_out]) for i, o in enumerate(out)]
    return names, types, rows_out


def _exec_insert(st, sess, params):
    t = sess.table(st["table"])
    idx = [t.col_index(c) for c in st["cols"]] if st["cols"] else list(range(len(t.cols)))
    if st["values"] is not None:
        comp = _Compiler([], params, lambda sub: _exec_select(sub, sess, params))
        src = [[comp.c(e)(None, None) for e in row] for row in st["values"]]
    else:
        src = _exec_select(st["select"], sess, params)[2]
    pki = t.pk_index()
    auto = pki is not None and t.types[pki] in ("int", "long")
    nxt = 1
    if auto:
        nxt = max([r[pki] for r in t.rows if isinstance(r[pki], _int_types)] + [0]) + 1
    new, last = [], None
    for vals in src:
        if len(vals) != len(idx):
            raise TagDbError("%d values for %d columns" % (len(vals), len(idx)))
        row = [_default_value(t.meta, c) for c in t.cols]
        for i, v in zip(idx, vals):
            row[i] = v
        if auto and row[pki] is None:
            row[pki] = nxt
        row = [_coerce(v, ty, c) for v, ty, c in zip(row, t.types, t.cols)]
        _check_row(t, row)
        if auto:
            nxt = max(nxt, row[pki] + 1)
        if pki is not None:
            last = row[pki]
        new.append(row)
    if pki is not None:
        _check_pk_unique(t, t.rows + new)
    t.rows = t.rows + new
    if new:
        sess.touch(t)
    return ("update", len(new), last)


def _exec_update(st, sess, params):
    t = sess.table(st["table"])
    a = t.name.lower()
    comp = _Compiler([(a, c.lower()) for c in t.cols], params, lambda sub: _exec_select(sub, sess, params))
    sets = [(t.col_index(c), comp.c(e)) for c, e in st["sets"]]
    wf = comp.c(st["where"]) if st["where"] is not None else None
    new, count = [], 0
    for r in t.rows:
        if wf is None or _truth(wf(r, None)):
            nr = list(r)
            for i, f in sets:
                nr[i] = _coerce(f(r, None), t.types[i], t.cols[i])
            _check_row(t, nr)
            new.append(nr)
            count += 1
        else:
            new.append(r)
    if count:
        if t.pk_index() in [i for i, _ in sets]:
            _check_pk_unique(t, new)
        t.rows = new
        sess.touch(t)
    return ("update", count, None)


def _exec_delete(st, sess, params):
    t = sess.table(st["table"])
    comp = _Compiler([(t.name.lower(), c.lower()) for c in t.cols], params,
                     lambda sub: _exec_select(sub, sess, params))
    if st["where"] is None:
        keep = []
    else:
        wf = comp.c(st["where"])
        keep = [r for r in t.rows if not _truth(wf(r, None))]
    count = len(t.rows) - len(keep)
    if count:
        t.rows = keep
        sess.touch(t)
    return ("update", count, None)


def _encode_default(node, params):
    if node is None:
        return None
    if node[0] == "func" and node[1] in ("NOW", "GETDATE"):
        return "$now"
    v = _Compiler([], params, None).c(node)(None, None)
    if _is_date(v):
        return {"$t": "date", "v": _date_ms(v)}
    return v


def _column_meta(c, params, meta):
    typ = _sql_type(c["words"])
    if c["notnull"]:
        meta.setdefault("notnull", []).append(c["name"])
    d = _encode_default(c["default"], params)
    if d is not None:
        meta.setdefault("defaults", {})[c["name"]] = d
    return typ


# ------------------------------------------------------------------ engine

class _Tx(object):
    def __init__(self, txid, folder, timeout_ms):
        self.id = txid
        self.folder = folder
        self.timeout = max(int(timeout_ms), 1) / 1000.0
        self.cache = {}
        self.dirty = set()
        self.lock = threading.RLock()
        self.last = time.time()

    def touch(self):
        self.last = time.time()

    def reset(self):
        self.cache.clear()
        self.dirty.clear()


class _Engine(object):
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.txs = {}
        self.versions = {}
        self.parsed = {}

    def folder(self, database):
        name = database or DEFAULT_DATABASE
        if name.startswith("["):
            return name.rstrip("/")
        if name not in DATABASES:
            raise TagDbError("Unknown database '%s'. Configured: %s"
                             % (name, ", ".join(sorted(DATABASES))), "database")
        return DATABASES[name].rstrip("/")

    def path(self, folder, table):
        return table if table.startswith("[") else folder + "/" + table

    def parse(self, sql):
        hit = self.parsed.get(sql)
        if hit is None:
            p = _Parser(sql)
            hit = (p.parse(), p.npos, p.named)
            if len(self.parsed) > 500:
                self.parsed.clear()
            self.parsed[sql] = hit
        return hit

    def write(self, t):
        self.store.write_table(t)
        key = t.path.lower()
        self.versions[key] = self.versions.get(key, 0) + 1
        t.meta_changed = False

    def bump(self, path):
        key = path.lower()
        self.versions[key] = self.versions.get(key, 0) + 1

    # -- run one statement
    def run(self, sql, params, database, txid):
        st, npos, named = self.parse(sql)
        if isinstance(params, dict):
            if npos:
                raise TagDbError("? placeholders need a list of args", "request")
        else:
            params = list(params or [])
            if named:
                raise TagDbError("named parameters need a dict", "request")
            if len(params) != npos:
                raise TagDbError("Incorrect number of bindings supplied. The statement uses %d, "
                                 "and there are %d supplied." % (npos, len(params)), "request")
        self.reap()
        kind = st["type"]
        ddl = kind in ("create", "drop", "alter")
        if txid:
            with self.active_tx(txid) as tx:
                if ddl:
                    return self.ddl(st, params, tx.folder, tx)
                return self.dispatch(st, _Session(self, tx.folder, tx), params)
        if ddl:
            return self.ddl(st, params, self.folder(database), None)
        sess = _Session(self, self.folder(database))
        if kind == "select":
            return self.dispatch(st, sess, params)
        with self.lock:
            res = self.dispatch(st, sess, params)
            sess.flush()
            return res

    def dispatch(self, st, sess, params):
        kind = st["type"]
        if kind == "select":
            names, types, rows = _exec_select(st, sess, params)
            return ("rows", names, types, rows)
        if kind == "insert":
            return _exec_insert(st, sess, params)
        if kind == "update":
            return _exec_update(st, sess, params)
        return _exec_delete(st, sess, params)

    def ddl(self, st, params, folder, tx):
        path = self.path(folder, st["table"])
        key = path.lower()
        with self.lock:
            if tx and key in tx.dirty:
                if st["type"] == "create" and st["ifnot"] and self.store.exists(path):
                    return ("update", 0, None)
                raise TagDbError("commit or roll back pending changes to %s first" % path, "tx")
            result = self.apply_ddl(st, params, folder, path)
            if tx:
                tx.cache.pop(key, None)
            return result

    def apply_ddl(self, st, params, folder, path):
        if st["type"] == "create":
            if self.store.exists(path):
                if st["ifnot"]:
                    return ("update", 0, None)
                raise TagDbError("table %s already exists" % st["table"])
            meta = {"tagdb": 1, "pk": None}
            names, types = [], []
            for c in st["cols"]:
                if c["name"].lower() in [n.lower() for n in names]:
                    raise TagDbError("duplicate column name: %s" % c["name"])
                names.append(c["name"])
                types.append(_column_meta(c, params, meta))
                if c["pk"]:
                    if meta["pk"]:
                        raise TagDbError("table has more than one primary key")
                    meta["pk"] = c["name"]
            if st["pk"]:
                if meta["pk"]:
                    raise TagDbError("table has more than one primary key")
                meta["pk"] = st["pk"]
                if st["pk"].lower() not in [n.lower() for n in names]:
                    raise TagDbError("no such column: %s" % st["pk"])
            self.store.create_table(path, names, types, meta)
            self.bump(path)
            return ("update", 0, None)
        if st["type"] == "drop":
            if not self.store.exists(path):
                if st["ifexists"]:
                    return ("update", 0, None)
                raise TagDbError("no such table: %s" % st["table"])
            self.store.drop_table(path)
            self.bump(path)
            return ("update", 0, None)
        # alter add column
        sess = _Session(self, folder)
        t = sess.table(st["table"])
        c = st["col"]
        if t.col_index(c["name"], False) is not None:
            raise TagDbError("duplicate column name: %s" % c["name"])
        if c["pk"]:
            raise TagDbError("cannot add a PRIMARY KEY column")
        typ = _column_meta(c, params, t.meta)
        fill = _coerce(_default_value(t.meta, c["name"]), typ, c["name"])
        if c["notnull"] and fill is None and t.rows:
            raise TagDbError("cannot add a NOT NULL column with default value NULL", "constraint")
        t.cols.append(c["name"])
        t.types.append(typ)
        t.rows = [list(r) + [fill] for r in t.rows]
        t.meta["tagdb"] = 1
        t.meta_changed = True
        self.write(t)
        return ("update", 0, None)
    # -- transactions
    def begin(self, database, timeout_ms):
        tx = _Tx(uuid.uuid4().hex, self.folder(database), timeout_ms or TX_DEFAULT_TIMEOUT_MS)
        with self.lock:
            self.txs[tx.id] = tx
        return tx.id

    def get_tx(self, txid):
        tx = self.txs.get(txid)
        if tx is None:
            raise TagDbError("Transaction '%s' not found (closed or timed out)" % txid, "tx")
        return tx

    def reap(self):
        now = time.time()
        for tx in list(self.txs.values()):
            if now - tx.last > tx.timeout and tx.lock.acquire(False):
                try:
                    if time.time() - tx.last <= tx.timeout:
                        continue
                    self.txs.pop(tx.id, None)
                    tx.reset()
                finally:
                    tx.lock.release()

    @contextmanager
    def active_tx(self, txid):
        tx = self.get_tx(txid)
        with tx.lock:
            self.get_tx(txid)  # close or reap may have won the lock
            if time.time() - tx.last > tx.timeout:
                self.txs.pop(txid, None)
                tx.reset()
                raise TagDbError("Transaction timed out", "tx")
            try:
                yield tx
            finally:
                tx.touch()

    def commit(self, txid):
        with self.active_tx(txid) as tx:
            with self.lock:
                try:
                    for key in tx.dirty:
                        t = tx.cache[key]
                        if self.versions.get(t.path.lower(), 0) != t.version or \
                                self.store.stamp(t.path) != t.stamp:
                            raise TagDbError("%s was changed by another writer during this "
                                             "transaction; changes rolled back" % t.name, "busy")
                    for key in tx.dirty:
                        self.write(tx.cache[key])
                finally:
                    tx.reset()

    def rollback(self, txid):
        with self.active_tx(txid) as tx:
            tx.reset()

    def close(self, txid):
        tx = self.get_tx(txid)
        with tx.lock:
            self.txs.pop(txid, None)
            tx.reset()


# ------------------------------------------------------------------ Ignition tag store

_JAVA_TYPES = {
    "java.lang.Integer": "int", "int": "int", "java.lang.Short": "int", "short": "int",
    "java.lang.Byte": "int", "byte": "int", "java.lang.Long": "long", "long": "long",
    "java.lang.Float": "float", "float": "float", "java.lang.Double": "double", "double": "double",
    "java.lang.String": "str", "java.lang.Boolean": "bool", "boolean": "bool",
    "java.util.Date": "date", "java.sql.Timestamp": "date", "java.sql.Date": "date",
}


def _split_path(path):
    i = path.rfind("/")
    if i < 0:
        j = path.index("]") + 1
        return path[:j], path[j:]
    return path[:i], path[i + 1:]


class _IgnitionStore(object):
    def __init__(self):
        import jarray
        from java.lang import Integer, Long, Float, Double, String, Boolean, Object, Class
        from java.util import ArrayList, Date
        from com.inductiveautomation.ignition.common import BasicDataset
        self.jarray = jarray
        self.ArrayList = ArrayList
        self.BasicDataset = BasicDataset
        self.Object = Object
        self.jtypes = {"int": Integer, "long": Long, "float": Float, "double": Double,
                       "str": String, "bool": Boolean, "date": Date, "object": Object}
        self.obj_array = Class.forName("[Ljava.lang.Object;")

    def dataset(self, cols, types, rows):
        names, jt, data = self.ArrayList(), self.ArrayList(), []
        for c, (name, typ) in enumerate(zip(cols, types)):
            cls = self.jtypes.get(typ, self.Object)
            names.add(name)
            jt.add(cls)
            data.append(self.jarray.array([r[c] for r in rows], cls))
        return self.BasicDataset(names, jt, self.jarray.array(data, self.obj_array))

    def read_table(self, path):
        qv, doc, dtype = system.tag.readBlocking([path, path + ".documentation", path + ".dataType"])
        if not qv.quality.isGood():
            q = str(qv.quality)
            if "NotFound" in q:
                return None
            raise TagDbError("cannot read %s: %s" % (path, q), "database")
        if not dtype.quality.isGood() or str(dtype.value).lower() != "dataset":
            raise TagDbError("%s is not a Dataset tag" % path, "database")
        if not doc.quality.isGood():
            raise TagDbError("cannot read documentation for %s" % path, "database")
        ds = qv.value
        if ds is None:
            ds = self.dataset([], [], [])
        if not hasattr(ds, "getColumnCount"):
            raise TagDbError("%s is not a Dataset tag" % path, "database")
        n = ds.getColumnCount()
        cols = [_text(c) for c in ds.getColumnNames()]
        types = [_JAVA_TYPES.get(ds.getColumnType(i).getName() if ds.getColumnType(i) else "", "object")
                 for i in range(n)]
        rows = [[ds.getValueAt(r, c) for c in range(n)] for r in range(ds.getRowCount())]
        meta = {}
        if doc.value:
            try:
                meta = json.loads(_text(doc.value))
                if not isinstance(meta, dict) or "tagdb" not in meta:
                    meta = {}
            except ValueError:
                meta = {}
        stamp = qv.timestamp.getTime() if qv.timestamp else None
        return _Table(_split_path(path)[1], cols, types, rows, meta, stamp)

    def stamp(self, path):
        qv = system.tag.readBlocking([path])[0]
        return qv.timestamp.getTime() if qv.timestamp else None

    def write_table(self, t):
        q = system.tag.writeBlocking([t.path], [self.dataset(t.cols, t.types, t.rows)])[0]
        if not q.isGood():
            raise TagDbError("write to %s failed: %s" % (t.path, q), "database")
        if t.meta_changed:
            parent, name = _split_path(t.path)
            q = system.tag.configure(parent, [{"name": name, "documentation": json.dumps(t.meta)}], "m")[0]
            if not q.isGood():
                raise TagDbError("dataset written but metadata update failed for %s: %s" % (t.path, q), "database")

    def exists(self, path):
        return bool(system.tag.exists(path))

    def ensure_folder(self, folder):
        if folder.endswith("]") or system.tag.exists(folder):
            return
        parent, name = _split_path(folder)
        self.ensure_folder(parent)
        system.tag.configure(parent, [{"name": name, "tagType": "Folder"}], "a")

    def create_table(self, path, cols, types, meta):
        parent, name = _split_path(path)
        self.ensure_folder(parent)
        cfg = {"name": name, "tagType": "AtomicTag", "valueSource": "memory", "dataType": "DataSet",
               "value": self.dataset(cols, types, []), "documentation": json.dumps(meta)}
        q = system.tag.configure(parent, [cfg], "a")[0]
        if not q.isGood():
            raise TagDbError("cannot create %s: %s" % (path, q), "database")

    def drop_table(self, path):
        if self.read_table(path) is None:
            raise TagDbError("missing table %s" % path, "database")
        q = system.tag.deleteTags([path])[0]
        if not q.isGood():
            raise TagDbError("cannot delete %s: %s" % (path, q), "database")

    def list_tables(self, folder):
        out = []
        for r in system.tag.browse(folder, {"tagType": "AtomicTag"}).getResults():
            try:
                dt = r["dataType"]
            except Exception:
                dt = None
            if dt is None or str(dt) == "DataSet":
                out.append(_text(r["name"]))
        return sorted(out)

    def result(self, names, types, rows):
        return system.dataset.toPyDataSet(self.dataset(names, types, rows))


_engine = None
_engine_lock = threading.Lock()


def _eng():
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = _Engine(_IgnitionStore())
    return _engine


def _use_store(store):
    """Testing hook: run the library against another store."""
    global _engine
    _engine = _Engine(store)


# ------------------------------------------------------------------ public API

def _args(args):
    if args is None:
        return []
    if isinstance(args, _str_types):
        raise TagDbError("args must be a list of values, not a string", "request")
    return list(args)


def _rows(sql, args, database, tx):
    res = _eng().run(sql, args, database, tx)
    if res[0] == "rows":
        return _eng().store.result(res[1], res[2], res[3])
    return _eng().store.result([], [], [])


def _scalar(sql, args, database, tx):
    res = _eng().run(sql, args, database, tx)
    if res[0] == "rows":
        return res[3][0][0] if res[3] and res[3][0] else None
    return res[1]


def _update(sql, args, database, tx, getKey):
    res = _eng().run(sql, args, database, tx)
    if res[0] == "rows":
        return -1 if getKey else 0
    if getKey:
        return -1 if res[2] is None else res[2]
    return res[1]


def runQuery(query, database="", tx=None):
    return _rows(query, [], database, tx)


def runPrepQuery(query, args=None, database="", tx=None):
    return _rows(query, _args(args), database, tx)


def runScalarQuery(query, database="", tx=None):
    return _scalar(query, [], database, tx)


def runScalarPrepQuery(query, args=None, database="", tx=None):
    return _scalar(query, _args(args), database, tx)


def runUpdateQuery(query, database="", tx=None, getKey=False, skipAudit=False):
    return _update(query, [], database, tx, getKey)


def runPrepUpdate(query, args=None, database="", tx=None, getKey=False, skipAudit=False):
    return _update(query, _args(args), database, tx, getKey)


def runNamedQuery(*args, **kwargs):
    """runNamedQuery([project], path, parameters={}, tx=None, getKey=False).
    Queries come from NAMED_QUERIES; a leading project name is ignored."""
    args = list(args)
    if len(args) >= 2 and isinstance(args[0], _str_types) and isinstance(args[1], _str_types):
        args.pop(0)
    kwargs.pop("project", None)
    return _named(*args, **kwargs)


def _named(path, parameters=None, tx=None, getKey=False):
    nq = NAMED_QUERIES.get(path) or NAMED_QUERIES.get(path.strip("/"))
    if nq is None:
        raise TagDbError("Named query '%s' not found in tagdb.NAMED_QUERIES" % path, "named")
    if isinstance(nq, _str_types):
        nq = {"sql": nq}
    sql = nq["sql"]
    kind = nq.get("type") or ("query" if sql.lstrip().upper().startswith("SELECT") else "update")
    params = dict((_text(k), parameters[k]) for k in parameters) if parameters else {}
    db = nq.get("database", "")
    if kind == "update":
        return _update(sql, params, db, tx, getKey)
    if kind == "scalar":
        return _scalar(sql, params, db, tx)
    return _rows(sql, params, db, tx)


def beginTransaction(database="", isolationLevel=None, timeout=None):
    """Tables are snapshotted on first use in the transaction; commit writes them
    back and fails with kind 'busy' if another writer changed them meanwhile."""
    return _eng().begin(database, timeout)


def commitTransaction(tx):
    _eng().commit(tx)


def rollbackTransaction(tx):
    _eng().rollback(tx)


def closeTransaction(tx):
    _eng().close(tx)


def getConnections():
    """Dataset of configured databases: Name, Folder, IsDefault."""
    names = sorted(DATABASES)
    rows = [[n, DATABASES[n], n == DEFAULT_DATABASE] for n in names]
    return _eng().store.result(["Name", "Folder", "IsDefault"], ["str", "str", "bool"], rows)


def getTables(database=""):
    """List of table (Dataset tag) names in a database folder."""
    eng = _eng()
    return eng.store.list_tables(eng.folder(database))
