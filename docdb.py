"""
docdb - MongoDB-style collections where every collection is a Document memory tag.

Paste into a Project Library script named "docdb" and call:
    recipes = docdb.collection("Recipes")
    recipes.insert_one({"name": "Cola", "steps": [{"op": "mix", "temp": 40}]})
    recipes.find({"steps.temp": {"$gt": 30}}, sort=[("name", 1)], limit=10)

A "database" is a tag folder (see DATABASES); each Document tag in it is a
collection, stored as {"docs": {"<_id>": {...}, ...}}.

Filters:  equality, dotted paths, $eq $ne $gt $gte $lt $lte $in $nin $exists
          $regex/$options $not $all $size $elemMatch, $and $or $nor
Updates:  $set $unset $inc $push $addToSet (both with $each) $pull $setOnInsert
"""
import re
import json
import time
import uuid
import calendar
import threading
import datetime as _dt
from collections import OrderedDict
from functools import cmp_to_key

# ------------------------------------------------------------------ settings
# database name -> tag folder. A database argument starting with "[" is used
# as a folder path directly.
DATABASES = {"default": "[default]DocDB"}
DEFAULT_DATABASE = "default"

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
    from java.lang import Number as _JNumber, String as _JString
except ImportError:
    _JDate = _JNumber = _JString = None

_Regex = type(re.compile(""))


class DocDbError(Exception):
    """kind: query | update | value | constraint | database"""
    def __init__(self, message, kind="query"):
        Exception.__init__(self, message)
        self.kind = kind


# ------------------------------------------------------------------ values

def _is_date(v):
    if _JDate is not None and isinstance(v, _JDate):
        return True
    return isinstance(v, (_dt.datetime, _dt.date))


def _date_ms(v):
    if _JDate is not None and isinstance(v, _JDate):
        return int(v.getTime())
    if isinstance(v, _dt.datetime):
        if v.tzinfo is not None:
            secs = calendar.timegm(v.utctimetuple())
        else:
            secs = time.mktime(v.timetuple())
        return int(secs) * 1000 + v.microsecond // 1000
    return int(time.mktime(v.timetuple())) * 1000


def _make_date(ms):
    if _JDate is not None:
        return _JDate(int(ms))
    return _dt.datetime.fromtimestamp(ms / 1000.0)


def _is_num(v):
    return isinstance(v, _int_types + (float,)) and not isinstance(v, bool)


def _to_text(v):
    if isinstance(v, _text):
        return v
    try:
        return v.decode("utf-8")
    except UnicodeDecodeError:
        return v.decode("latin-1")


def _plain(v, mapping=OrderedDict):
    """Deep copy into plain types, accepting Java and Perspective containers."""
    if v is None or isinstance(v, (bool, _Regex)):
        return v
    if isinstance(v, _str_types):
        return _to_text(v)
    if _is_num(v):
        if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
            raise DocDbError("NaN and infinity cannot be stored", "value")
        return v
    if _is_date(v):
        return _make_date(_date_ms(v))
    if hasattr(v, "keys"):
        out = mapping()
        for k in v.keys():
            if not isinstance(k, _str_types):
                raise DocDbError("field names must be strings, not %r" % (k,), "value")
            out[_to_text(k)] = _plain(v[k], mapping)
        return out
    if _JNumber is not None and isinstance(v, _JNumber):
        return _plain(v.doubleValue())
    if hasattr(v, "__iter__") and not hasattr(v, "getColumnCount"):
        return [_plain(x, mapping) for x in v]
    raise DocDbError("cannot use a value of type %s" % type(v).__name__, "value")


def _check_storable(v):
    """Reject field names and values that could not be queried back."""
    if isinstance(v, _Regex):
        raise DocDbError("a regular expression cannot be stored", "value")
    if isinstance(v, dict):
        for k in v:
            if not k or k.startswith("$") or "." in k:
                raise DocDbError("invalid field name '%s': it must not be empty, start with "
                                 "'$' or contain '.'" % k, "value")
            _check_storable(v[k])
    elif isinstance(v, list):
        for x in v:
            _check_storable(x)
    return v


def _key(v):
    """Hashable key giving MongoDB's ordering: null, number, text, object, array,
    boolean, date. Two values are equal when their keys are equal."""
    if v is None:
        return (0,)
    if isinstance(v, bool):
        return (5, v)
    if _is_num(v):
        return (1, v)
    if isinstance(v, _str_types):
        return (2, v)
    if isinstance(v, dict):
        return (3, tuple(sorted((k, _key(v[k])) for k in v)))
    if isinstance(v, list):
        return (4, tuple(_key(x) for x in v))
    return (6, _date_ms(v))


# ------------------------------------------------------------------ paths

class _Missing(object):
    pass


_MISSING = _Missing()


def _parts(path):
    parts = path.split(".")
    for p in parts:
        if not p:
            raise DocDbError("invalid field path '%s'" % path)
        if p.startswith("$"):
            raise DocDbError("%s: positional operators are not supported" % path)
    return parts


def _lookup(v, parts):
    """All values at a path. Arrays are searched by index and through their elements."""
    if not parts:
        return [v]
    p = parts[0]
    if isinstance(v, dict):
        return _lookup(v[p], parts[1:]) if p in v else [_MISSING]
    if isinstance(v, list):
        out = []
        if p.isdigit() and int(p) < len(v):
            out.extend(_lookup(v[int(p)], parts[1:]))
        for x in v:
            if isinstance(x, dict):
                out.extend(_lookup(x, parts))
        return out
    return [_MISSING]


def _expand(found):
    """The values themselves plus the elements of any that are arrays."""
    out = []
    for v in found:
        out.append(v)
        if isinstance(v, list):
            out.extend(v)
    return out


# ------------------------------------------------------------------ filters

def _is_ops(spec):
    if not isinstance(spec, dict) or not spec:
        return False
    ops = [k for k in spec if k.startswith("$")]
    if ops and len(ops) != len(spec):
        raise DocDbError("cannot mix operators and field names: %s" % ", ".join(sorted(spec)))
    return bool(ops)


def _need_list(op, arg):
    if not isinstance(arg, list):
        raise DocDbError("%s needs a list" % op)
    return arg


def _eq_test(arg):
    want = _key(arg)
    if arg is None:
        return lambda found: any(v is _MISSING or v is None for v in _expand(found))
    return lambda found: any(v is not _MISSING and _key(v) == want for v in _expand(found))


def _regex_test(rx):
    return lambda found: any(isinstance(v, _str_types) and rx.search(v) is not None
                             for v in _expand(found))


def _order_test(op, arg):
    want = _key(arg)
    test = {"$gt": lambda k: k > want, "$gte": lambda k: k >= want,
            "$lt": lambda k: k < want, "$lte": lambda k: k <= want}[op]

    def run(found):
        for v in _expand(found):
            if v is not _MISSING:
                k = _key(v)
                if k[0] == want[0] and test(k):
                    return True
        return False
    return run


def _make_regex(pattern, options):
    if isinstance(pattern, _Regex):
        if options:
            raise DocDbError("$options needs $regex to be a string")
        return pattern
    if not isinstance(pattern, _str_types) or not isinstance(options, _str_types):
        raise DocDbError("$regex and $options must be strings")
    flags = 0
    for ch in options:
        if ch not in "imsx":
            raise DocDbError("unknown $options flag '%s'" % ch)
        flags |= {"i": re.I, "m": re.M, "s": re.S, "x": re.X}[ch]
    try:
        return re.compile(pattern, flags)
    except re.error as e:
        raise DocDbError("invalid $regex: %s" % e)


def _element_test(arg):
    """Test one array element against operators, or against a filter if it is an object."""
    if any(k in ("$and", "$or", "$nor") for k in arg) or not _is_ops(arg):
        match = _compile_filter(arg)
        return lambda x: isinstance(x, dict) and match(x)
    cond = _condition(arg)
    return lambda x: cond([x])


def _elem_match(arg):
    if not isinstance(arg, dict):
        raise DocDbError("$elemMatch needs a dict")
    test = _element_test(arg)
    return lambda found: any(isinstance(v, list) and any(test(x) for x in v) for v in found)


def _operator(op, arg, spec):
    if op == "$eq":
        return _eq_test(arg)
    if op == "$ne":
        eq = _eq_test(arg)
        return lambda found: not eq(found)
    if op in ("$gt", "$gte", "$lt", "$lte"):
        return _order_test(op, arg)
    if op in ("$in", "$nin"):
        tests = [_regex_test(x) if isinstance(x, _Regex) else _eq_test(x)
                 for x in _need_list(op, arg)]
        want = op == "$in"
        return lambda found: any(t(found) for t in tests) == want
    if op == "$all":
        tests = [_eq_test(x) for x in _need_list(op, arg)]
        return lambda found: bool(tests) and all(t(found) for t in tests)
    if op == "$exists":
        want = bool(arg)
        return lambda found: any(v is not _MISSING for v in found) == want
    if op == "$size":
        if not isinstance(arg, _int_types) or isinstance(arg, bool):
            raise DocDbError("$size needs an integer")
        return lambda found: any(isinstance(v, list) and len(v) == arg for v in found)
    if op == "$regex":
        return _regex_test(_make_regex(arg, spec.get("$options", "")))
    if op == "$options":
        if "$regex" not in spec:
            raise DocDbError("$options needs $regex")
        return lambda found: True
    if op == "$not":
        if not isinstance(arg, _Regex) and not _is_ops(arg):
            raise DocDbError("$not needs an operator, for example {\"$not\": {\"$gt\": 5}}")
        cond = _condition(arg)
        return lambda found: not cond(found)
    if op == "$elemMatch":
        return _elem_match(arg)
    raise DocDbError("unknown filter operator %s" % op)


def _condition(spec):
    """Compile what follows a field name into a test over the values found there."""
    if isinstance(spec, _Regex):
        return _regex_test(spec)
    if _is_ops(spec):
        tests = [_operator(op, spec[op], spec) for op in spec]
        return lambda found: all(t(found) for t in tests)
    return _eq_test(spec)


def _compile_filter(spec):
    """Compile a plain filter dict into a function(document) -> bool."""
    if not isinstance(spec, dict):
        raise DocDbError("a filter must be a dict")
    tests = []

    def field(path, cond):
        parts = _parts(path)
        tests.append(lambda doc: cond(_lookup(doc, parts)))

    def logical(op, subs):
        if op == "$and":
            tests.append(lambda doc: all(s(doc) for s in subs))
        else:
            want = op == "$or"
            tests.append(lambda doc: any(s(doc) for s in subs) == want)

    for k in spec:
        if k in ("$and", "$or", "$nor"):
            if not _need_list(k, spec[k]):
                raise DocDbError("%s needs a list that is not empty" % k)
            logical(k, [_compile_filter(s) for s in spec[k]])
        elif k.startswith("$"):
            raise DocDbError("unknown top-level operator %s" % k)
        else:
            field(k, _condition(spec[k]))
    return lambda doc: all(t(doc) for t in tests)


def _write_filter(spec):
    """Writes must state their filter, so a stray None cannot match everything."""
    if spec is None:
        raise DocDbError("a filter is required; use {} to match every document")
    return _plain(spec)


# ------------------------------------------------------------------ updates

_MAX_PAD = 10000


def _index(parts, p):
    if not p.isdigit():
        raise DocDbError("cannot use field '%s' in the array at '%s'"
                         % (p, ".".join(parts[:parts.index(p)])), "update")
    return int(p)


def _get(box, parts, p):
    if isinstance(box, dict):
        return box.get(p, _MISSING)
    return box[int(p)] if p.isdigit() and int(p) < len(box) else _MISSING


def _put(box, parts, p, v):
    if isinstance(box, dict):
        box[p] = v
        return
    i = _index(parts, p)
    if i > len(box) + _MAX_PAD:
        raise DocDbError("array index %d is too far past the end" % i, "update")
    while len(box) <= i:
        box.append(None)
    box[i] = v


def _parent(doc, parts, create):
    """Container holding the last path part; None if absent and not create."""
    box = doc
    for p in parts[:-1]:
        nxt = _get(box, parts, p)
        if nxt is _MISSING and create:
            nxt = OrderedDict()
            _put(box, parts, p, nxt)
        if not isinstance(nxt, (dict, list)):
            if create:
                raise DocDbError("cannot create '%s': '%s' is not an object"
                                 % (".".join(parts), p), "update")
            return None
        box = nxt
    return box


def _set_path(doc, parts, v):
    _put(_parent(doc, parts, True), parts, parts[-1], v)


def _each(arg):
    if _is_ops(arg):
        if list(arg) != ["$each"]:
            raise DocDbError("only $each is supported inside $push and $addToSet", "update")
        return _check_storable(_need_list("$each", arg["$each"]))
    return [_check_storable(arg)]


def _op_set(arg):
    _check_storable(arg)
    return lambda doc, parts: _set_path(doc, parts, _plain(arg))


def _op_unset(arg):
    def run(doc, parts):
        box = _parent(doc, parts, False)
        if box is None or _get(box, parts, parts[-1]) is _MISSING:
            return
        if isinstance(box, dict):
            del box[parts[-1]]
        else:
            _put(box, parts, parts[-1], None)
    return run


def _op_inc(arg):
    if not _is_num(arg):
        raise DocDbError("$inc needs a number", "update")

    def run(doc, parts):
        box = _parent(doc, parts, True)
        cur = _get(box, parts, parts[-1])
        if cur is _MISSING:
            cur = 0
        if not _is_num(cur):
            raise DocDbError("cannot $inc '%s': it is not a number" % ".".join(parts), "update")
        _put(box, parts, parts[-1], _plain(cur + arg))
    return run


def _array_at(doc, parts, op):
    box = _parent(doc, parts, True)
    cur = _get(box, parts, parts[-1])
    if cur is _MISSING:
        cur = []
        _put(box, parts, parts[-1], cur)
    if not isinstance(cur, list):
        raise DocDbError("cannot %s to '%s': it is not an array" % (op, ".".join(parts)), "update")
    return cur


def _op_push(arg):
    items = _each(arg)
    return lambda doc, parts: _array_at(doc, parts, "$push").extend(_plain(items))


def _op_add_to_set(arg):
    items = _each(arg)

    def run(doc, parts):
        arr = _array_at(doc, parts, "$addToSet")
        seen = set(_key(x) for x in arr)
        for x in items:
            if _key(x) not in seen:
                seen.add(_key(x))
                arr.append(_plain(x))
    return run


def _op_pull(arg):
    if isinstance(arg, dict):
        test = _element_test(arg)
    elif isinstance(arg, _Regex):
        cond = _condition(arg)
        test = lambda x: cond([x])
    else:
        want = _key(arg)
        test = lambda x: _key(x) == want

    def run(doc, parts):
        box = _parent(doc, parts, False)
        cur = _MISSING if box is None else _get(box, parts, parts[-1])
        if cur is _MISSING:
            return
        if not isinstance(cur, list):
            raise DocDbError("cannot $pull from '%s': it is not an array" % ".".join(parts), "update")
        cur[:] = [x for x in cur if not test(x)]
    return run


_UPDATE_OPS = {"$set": _op_set, "$setOnInsert": _op_set, "$unset": _op_unset, "$inc": _op_inc,
               "$push": _op_push, "$addToSet": _op_add_to_set, "$pull": _op_pull}


def _compile_update(update):
    """Compile an update dict into a function(document, inserting) that edits in place."""
    spec = _plain(update)
    if not isinstance(spec, dict) or not spec or not _is_ops(spec):
        raise DocDbError("an update needs operators such as $set; use replace_one to "
                         "replace a whole document", "update")
    steps, paths = [], []
    for op in spec:
        if op not in _UPDATE_OPS:
            raise DocDbError("unknown update operator %s" % op, "update")
        if not isinstance(spec[op], dict):
            raise DocDbError("%s needs a dict of fields" % op, "update")
        for path in spec[op]:
            parts = _parts(path)
            if parts[0] == "_id":
                raise DocDbError("_id cannot be changed", "update")
            for other in paths:
                n = min(len(parts), len(other))
                if parts[:n] == other[:n]:
                    raise DocDbError("conflicting updates to '%s' and '%s'"
                                     % (".".join(other), path), "update")
            paths.append(parts)
            steps.append((op == "$setOnInsert", _UPDATE_OPS[op](spec[op][path]), parts))

    def run(doc, inserting):
        for only_insert, fn, parts in steps:
            if inserting or not only_insert:
                fn(doc, parts)
    return run


def _seed(spec, doc):
    """Copy a filter's equality conditions into a document being upserted."""
    for k in spec:
        v = spec[k]
        if k == "$and":
            for sub in v:
                _seed(sub, doc)
        elif k.startswith("$") or isinstance(v, _Regex):
            continue
        elif _is_ops(v):
            if "$eq" in v:
                _set_path(doc, _parts(k), _check_storable(v["$eq"]))
        else:
            _set_path(doc, _parts(k), _check_storable(v))
    return doc


# ------------------------------------------------------------------ sort and projection

def _sorter(sort):
    if isinstance(sort, _str_types):
        sort = [(sort, 1)]
    keys = []
    for item in sort:
        if isinstance(item, _str_types) or len(item) != 2 or item[1] not in (1, -1):
            raise DocDbError("sort must be a field name or a list of (field, 1 or -1)")
        keys.append((_parts(item[0]), item[1]))

    def value(doc, parts, direction):
        # an array sorts by its smallest element ascending, its largest descending
        vals = []
        for v in _lookup(doc, parts) or [None]:
            if isinstance(v, list) and v:
                vals.extend(_key(x) for x in v)
            else:
                vals.append(_key(None if v is _MISSING else v))
        return min(vals) if direction == 1 else max(vals)

    def run(docs):
        rows = [([value(d, p, s) for p, s in keys], d) for d in docs]

        def compare(a, b):
            for x, y, (_, s) in zip(a[0], b[0], keys):
                if x != y:
                    return s if x > y else -s
            return 0
        rows.sort(key=cmp_to_key(compare))
        return [d for _, d in rows]
    return run


def _include(v, tree):
    if isinstance(v, list):
        return [_include(x, tree) for x in v if isinstance(x, (dict, list))]
    out = OrderedDict()
    for k in v:
        sub = tree.get(k)
        if sub is True:
            out[k] = v[k]
        elif sub is not None and isinstance(v[k], (dict, list)):
            out[k] = _include(v[k], sub)
    return out


def _exclude(v, tree):
    if isinstance(v, list):
        return [_exclude(x, tree) for x in v]
    if not isinstance(v, dict):
        return v
    out = OrderedDict()
    for k in v:
        sub = tree.get(k)
        if sub is None:
            out[k] = v[k]
        elif sub is not True:
            out[k] = _exclude(v[k], sub)
    return out


def _projector(projection):
    if not projection:
        return lambda doc: doc
    if isinstance(projection, _str_types):
        raise DocDbError("projection must be a list of fields or a dict")
    spec = _plain(projection)
    if isinstance(spec, list):
        spec = OrderedDict((k, 1) for k in spec)
    for k in spec:
        if not isinstance(spec[k], bool) and spec[k] not in (0, 1):
            raise DocDbError("projection values must be 1 or 0")
    show_id = bool(spec.pop("_id", True)) if len(spec) > 1 else None
    modes = set(bool(spec[k]) for k in spec)
    if len(modes) > 1:
        raise DocDbError("a projection cannot mix included and excluded fields, except _id")
    including = modes.pop()
    tree = {}
    for path in spec:
        node, parts = tree, _parts(path)
        for p in parts[:-1]:
            node = node.setdefault(p, {})
            if node is True:
                break
        else:
            node[parts[-1]] = True
    if including and show_id is not False:
        tree["_id"] = True
    elif not including and show_id is False:
        tree["_id"] = True
    return lambda doc: (_include if including else _exclude)(doc, tree)


# ------------------------------------------------------------------ Ignition tags

_lock = threading.RLock()


def _split_path(path):
    i = path.rfind("/")
    if i < 0:
        j = path.index("]") + 1
        return path[:j], path[j:]
    return path[:i], path[i + 1:]


def _decode_pairs(pairs):
    if len(pairs) == 1 and pairs[0][0] == "$date" and _is_num(pairs[0][1]):
        return _make_date(pairs[0][1])
    return OrderedDict(pairs)


def _encode_other(v):
    if _is_date(v):
        return {"$date": _date_ms(v)}
    raise TypeError("cannot store %r" % (v,))


def _tag_root(value, path):
    """Tag value -> plain root object, whatever wrapper this Ignition version returns."""
    if value is None:
        return OrderedDict()
    root = None
    if not isinstance(value, dict):
        text = value if isinstance(value, _str_types) or _JString is None else _JString.valueOf(value)
        try:
            root = json.loads(text, object_pairs_hook=_decode_pairs)
        except (ValueError, TypeError):
            pass
    if root is None and hasattr(value, "keys"):
        root = json.loads(json.dumps(_plain(value), default=_encode_other),
                          object_pairs_hook=_decode_pairs)
    if not isinstance(root, dict):
        raise DocDbError("%s does not contain a JSON object" % path, "database")
    return root


def _load(path):
    """(root, docs) for a collection tag, or None if the tag does not exist."""
    qv, dtype = system.tag.readBlocking([path, path + ".dataType"])
    if not qv.quality.isGood():
        q = str(qv.quality)
        if "NotFound" in q:
            return None
        raise DocDbError("cannot read %s: %s" % (path, q), "database")
    if not dtype.quality.isGood() or str(dtype.value).lower() != "document":
        raise DocDbError("%s is not a Document tag" % path, "database")
    root = _tag_root(qv.value, path)
    if root and "docs" not in root:
        raise DocDbError("%s is not a docdb collection: it has content but no \"docs\" object"
                         % path, "database")
    stored = root.get("docs", {})
    if not isinstance(stored, dict):
        raise DocDbError("%s: \"docs\" is not an object" % path, "database")
    docs = OrderedDict()
    for _id in stored:
        if not isinstance(stored[_id], dict):
            raise DocDbError("%s: document '%s' is not an object" % (path, _id), "database")
        docs[_id] = _with_id(_id, stored[_id])
    return root, docs


def _with_id(_id, doc):
    out = OrderedDict([("_id", _id)])
    out.update((k, doc[k]) for k in doc if k != "_id")
    return out


def _save(path, root, docs):
    root["docs"] = OrderedDict(
        (_id, OrderedDict((k, docs[_id][k]) for k in docs[_id] if k != "_id")) for _id in docs)
    # JSON text is accepted by every version; dicts only from 8.1.32
    text = json.dumps(root, default=_encode_other)
    q = system.tag.writeBlocking([path], [text])[0]
    if not q.isGood():
        raise DocDbError("write to %s failed: %s" % (path, q), "database")


def _ensure_folder(folder):
    if folder.endswith("]") or system.tag.exists(folder):
        return
    parent, name = _split_path(folder)
    _ensure_folder(parent)
    system.tag.configure(parent, [{"name": name, "tagType": "Folder"}], "a")


def _create(path):
    parent, name = _split_path(path)
    _ensure_folder(parent)
    cfg = {"name": name, "tagType": "AtomicTag", "valueSource": "memory", "dataType": "Document"}
    q = system.tag.configure(parent, [cfg], "a")[0]
    if not q.isGood():
        raise DocDbError("cannot create %s: %s" % (path, q), "database")


def _folder(database):
    name = database or DEFAULT_DATABASE
    if name.startswith("["):
        return name.rstrip("/")
    if name not in DATABASES:
        raise DocDbError("unknown database '%s'. Configured: %s"
                         % (name, ", ".join(sorted(DATABASES))), "database")
    return DATABASES[name].rstrip("/")


# ------------------------------------------------------------------ public API

class Result(object):
    """Outcome of a write; attributes match pymongo's result objects."""
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __repr__(self):
        return "Result(%s)" % ", ".join("%s=%r" % kv for kv in sorted(self.__dict__.items()))


def _new_doc(doc):
    d = _plain(doc)
    if not isinstance(d, dict):
        raise DocDbError("a document must be a dict", "value")
    _id = d.pop("_id", None)
    _check_storable(d)
    if _id is None:
        _id = _text(uuid.uuid4().hex)
    if not isinstance(_id, _str_types) or not _id:
        raise DocDbError("_id must be a string that is not empty", "value")
    return _with_id(_id, d)


def _out(doc):
    return _plain(doc, dict)


class Collection(object):
    def __init__(self, name, database=""):
        if not isinstance(name, _str_types) or not name:
            raise DocDbError("a collection needs a name", "database")
        self.name = name
        self.path = name if name.startswith("[") else _folder(database) + "/" + name

    def __repr__(self):
        return "Collection(%r)" % self.path

    # -- reading
    def _select(self, filter):
        match = _compile_filter(_plain({} if filter is None else filter))
        loaded = _load(self.path)
        return [d for d in loaded[1].values() if match(d)] if loaded else []

    def find(self, filter=None, projection=None, sort=None, skip=0, limit=0):
        """List of matching documents. limit=0 means no limit."""
        if skip < 0 or limit < 0:
            raise DocDbError("skip and limit cannot be negative")
        project = _projector(projection)
        order = _sorter(sort) if sort else None
        docs = self._select(filter)
        if order:
            docs = order(docs)
        docs = docs[skip:skip + limit] if limit else docs[skip:]
        return [_out(project(d)) for d in docs]

    def find_one(self, filter=None, projection=None, sort=None):
        """First matching document, or None."""
        docs = self.find(filter, projection, sort, limit=1)
        return docs[0] if docs else None

    def count_documents(self, filter=None):
        return len(self._select(filter))

    def distinct(self, field, filter=None):
        """Sorted list of the different values of a field; arrays count per element."""
        parts, seen = _parts(field), {}
        for d in self._select(filter):
            for v in _lookup(d, parts):
                for x in (v if isinstance(v, list) else [v]):
                    if x is not _MISSING:
                        seen.setdefault(_key(x), x)
        return [_out(seen[k]) for k in sorted(seen)]

    # -- writing
    def _mutate(self, fn):
        """Run fn(docs) -> (result, changed) under the lock and save if changed."""
        with _lock:
            loaded = _load(self.path)
            root, docs = loaded or (OrderedDict(), OrderedDict())
            result, changed = fn(docs)
            if changed:
                if loaded is None:
                    _create(self.path)
                _save(self.path, root, docs)
            return result

    def insert_one(self, document):
        return Result(inserted_id=self.insert_many([document]).inserted_ids[0])

    def insert_many(self, documents):
        """Insert all of the documents, or none of them if any is rejected."""
        if hasattr(documents, "keys"):
            raise DocDbError("insert_many needs a list of documents", "value")
        new = [_new_doc(d) for d in documents]

        def run(docs):
            for d in new:
                self._add(docs, d)
            return Result(inserted_ids=[d["_id"] for d in new]), bool(new)
        return self._mutate(run)

    def _add(self, docs, doc):
        if doc["_id"] in docs:
            raise DocDbError("duplicate _id '%s' in %s" % (doc["_id"], self.name), "constraint")
        docs[doc["_id"]] = doc

    def _update(self, filter, change, upsert, many):
        spec = _write_filter(filter)
        match = _compile_filter(spec)

        def run(docs):
            matched = modified = 0
            for _id in list(docs):
                if not match(docs[_id]):
                    continue
                matched += 1
                new = change(_plain(docs[_id]), False)
                if _key(new) != _key(docs[_id]):
                    docs[_id] = new
                    modified += 1
                if not many:
                    break
            upserted = None
            if not matched and upsert:
                doc = _new_doc(change(_seed(spec, OrderedDict()), True))
                self._add(docs, doc)
                upserted = doc["_id"]
            return (Result(matched_count=matched, modified_count=modified, upserted_id=upserted),
                    bool(modified or upserted))
        return self._mutate(run)

    def _apply(self, filter, update, upsert, many):
        edit = _compile_update(update)

        def change(doc, inserting):
            edit(doc, inserting)
            return doc
        return self._update(filter, change, upsert, many)

    def update_one(self, filter, update, upsert=False):
        return self._apply(filter, update, upsert, False)

    def update_many(self, filter, update, upsert=False):
        return self._apply(filter, update, upsert, True)

    def replace_one(self, filter, replacement, upsert=False):
        """Replace a whole document, keeping its _id."""
        new = _plain(replacement)
        if not isinstance(new, dict):
            raise DocDbError("a document must be a dict", "value")
        given = new.pop("_id", None)
        _check_storable(new)

        def change(doc, inserting):
            _id = doc.get("_id")
            if given is not None and _id is not None and given != _id:
                raise DocDbError("_id cannot be changed", "update")
            _id = given if _id is None else _id
            return _plain(new) if _id is None else _with_id(_id, _plain(new))
        return self._update(filter, change, upsert, False)

    def _delete(self, filter, many):
        match = _compile_filter(_write_filter(filter))

        def run(docs):
            ids = [_id for _id in docs if match(docs[_id])]
            ids = ids if many else ids[:1]
            for _id in ids:
                del docs[_id]
            return Result(deleted_count=len(ids)), bool(ids)
        return self._mutate(run)

    def delete_one(self, filter):
        return self._delete(filter, False)

    def delete_many(self, filter):
        """Delete every match. Pass {} to empty the collection."""
        return self._delete(filter, True)

    def drop(self):
        """Delete the collection's tag."""
        with _lock:
            if _load(self.path) is not None:
                q = system.tag.deleteTags([self.path])[0]
                if not q.isGood():
                    raise DocDbError("cannot delete %s: %s" % (self.path, q), "database")


def collection(name, database=""):
    """A collection by name. Its tag is created by the first insert."""
    return Collection(name, database)


def list_collection_names(database=""):
    """Names of the Document tags in a database folder."""
    folder = _folder(database)
    if not folder.endswith("]") and not system.tag.exists(folder):
        return []
    out = []
    for r in system.tag.browse(folder, {"tagType": "AtomicTag"}).getResults():
        if str(r["dataType"]) == "Document":
            out.append(_text(r["name"]))
    return sorted(out)
