# -*- coding: utf-8 -*-
"""Tests for docdb against a fake system.tag. Run with Jython 2.7 or Python 3:
    jython tests/test_docdb.py
"""
import datetime
import json
import os
import re
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import docdb


class Quality(object):
    def __init__(self, name):
        self.name = name

    def isGood(self):
        return self.name == "Good"

    def __str__(self):
        return self.name


class QV(object):
    def __init__(self, value, quality="Good"):
        self.value, self.quality = value, Quality(quality)


class Results(list):
    def getResults(self):
        return self


class FakeTags(object):
    """Just enough of system.tag. Document values are held as JSON text."""
    def __init__(self):
        self.tags = {}          # path -> [tagType, dataType, value]
        self.writes = 0
        self.fail_writes = False

    def readBlocking(self, paths):
        out = []
        for path in paths:
            p, _, prop = path.partition(".")
            out.append(QV(self.tags[p][1 if prop == "dataType" else 2])
                       if p in self.tags else QV(None, "Bad_NotFound"))
        return out

    def writeBlocking(self, paths, values):
        if self.fail_writes:
            return [Quality("Bad_AccessDenied")]
        for p, v in zip(paths, values):
            json.loads(v)
            self.tags[p][2] = v
            self.writes += 1
        return [Quality("Good") for _ in paths]

    def exists(self, path):
        return path in self.tags

    def configure(self, parent, configs, policy):
        assert parent.endswith("]") or parent in self.tags, "parent folder is missing"
        for c in configs:
            path = parent + ("" if parent.endswith("]") else "/") + c["name"]
            assert path not in self.tags
            self.tags[path] = [c["tagType"], c.get("dataType"), None]
        return [Quality("Good") for _ in configs]

    def deleteTags(self, paths):
        for p in paths:
            del self.tags[p]
        return [Quality("Good") for _ in paths]

    def browse(self, folder, flt):
        return Results({"name": p[len(folder) + 1:], "dataType": t[1]} for p, t in self.tags.items()
                       if t[0] == flt["tagType"] and p.startswith(folder + "/"))


class DocDbTest(unittest.TestCase):
    def setUp(self):
        self.tags = FakeTags()
        docdb.system = type("system", (), {"tag": self.tags})
        self.c = docdb.collection("Recipes")
        self.path = "[default]DocDB/Recipes"

    def seed(self):
        self.c.insert_many([
            {"_id": "a", "name": "Cola", "rev": 1, "tags": ["cold", "sweet"],
             "steps": [{"op": "mix", "temp": 40}, {"op": "fill", "temp": 5}]},
            {"_id": "b", "name": "Tea", "rev": 3, "tags": ["hot"], "steps": [{"op": "mix", "temp": 90}]},
            {"_id": "c", "name": "Water", "rev": 2, "tags": [], "note": None},
        ])

    def ids(self, flt, **kw):
        return [d["_id"] for d in self.c.find(flt, **kw)]

    def fails(self, kind, fn, *args, **kw):
        try:
            fn(*args, **kw)
        except docdb.DocDbError as e:
            self.assertEqual(kind, e.kind)
        else:
            self.fail("expected DocDbError")

    # -- reading
    def test_missing_collection_is_empty_and_not_created(self):
        self.assertEqual([], self.c.find())
        self.assertEqual(None, self.c.find_one({"x": 1}))
        self.assertEqual(0, self.c.delete_many({}).deleted_count)
        self.assertEqual({}, self.tags.tags)

    def test_filters(self):
        self.seed()
        for flt, want in [
            ({}, "abc"), ({"name": "Tea"}, "b"), ({"rev": {"$gte": 2, "$lt": 3}}, "c"),
            ({"rev": {"$ne": 1}}, "bc"), ({"rev": {"$in": [1, 3]}}, "ab"), ({"rev": {"$nin": [1, 3]}}, "c"),
            ({"rev": "1"}, ""), ({"rev": True}, ""), ({"tags": "cold"}, "a"), ({"tags": []}, "c"),
            ({"tags": ["cold", "sweet"]}, "a"), ({"tags": {"$all": ["sweet", "cold"]}}, "a"),
            ({"tags": {"$size": 1}}, "b"), ({"steps.temp": {"$gt": 80}}, "b"), ({"steps.1.op": "fill"}, "a"),
            ({"steps": {"$elemMatch": {"op": "mix", "temp": {"$lt": 50}}}}, "a"),
            ({"steps": {"$elemMatch": {"op": "fill", "temp": {"$gt": 30}}}}, ""),
            ({"note": None}, "abc"), ({"note": {"$exists": True}}, "c"), ({"steps": {"$exists": False}}, "c"),
            ({"name": {"$regex": "^t", "$options": "i"}}, "b"), ({"name": re.compile("a$")}, "ab"),
            ({"name": {"$not": re.compile("a$")}}, "c"), ({"rev": {"$not": {"$gt": 1}}}, "a"),
            ({"$or": [{"rev": 1}, {"name": "Tea"}]}, "ab"), ({"$nor": [{"rev": 1}, {"name": "Tea"}]}, "c"),
            ({"$and": [{"rev": {"$gt": 1}}, {"tags": "hot"}]}, "b"), ({"_id": "b"}, "b"),
            ({"steps.nope": None}, "abc"), ({"tags.nope": None}, ""), ({"tags.nope": {"$exists": False}}, "abc"),
        ]:
            self.assertEqual(list(want), self.ids(flt), flt)

    def test_bad_filters_fail_even_when_empty(self):
        for flt in [{"a": {"$foo": 1}}, {"$foo": []}, {"a": {"$gt": 1, "b": 2}}, {"$or": []}, {"a..b": 1},
                    {"a": {"$in": 5}}, {"a": {"$regex": "("}}, {"a": {"$not": 5}}, "a"]:
            self.fails("query", self.c.find, flt)

    def test_sort_skip_limit(self):
        self.seed()
        self.assertEqual(["b", "c", "a"], self.ids({}, sort=[("rev", -1)]))
        self.assertEqual(["c"], self.ids({}, sort="rev", skip=1, limit=1))
        self.assertEqual(["c", "a", "b"], self.ids({}, sort="steps.temp"))
        self.assertEqual(["a", "b", "c"], self.ids({}, sort="tags.x"))
        self.assertEqual("b", self.c.find_one(sort=[("rev", -1)])["_id"])

    def test_projection(self):
        self.seed()
        one = lambda p: self.c.find_one({"_id": "a"}, p)
        self.assertEqual({"_id": "a", "name": "Cola"}, one(["name"]))
        self.assertEqual({"name": "Cola"}, one({"name": 1, "_id": 0}))
        self.assertEqual({"steps": [{"op": "mix"}, {"op": "fill"}]}, one({"steps.op": 1, "_id": 0}))
        self.assertEqual({"_id": "a", "name": "Cola", "rev": 1}, one({"steps": 0, "tags": 0}))
        self.fails("query", one, {"name": 1, "rev": 0})

    def test_distinct_and_count(self):
        self.seed()
        self.assertEqual(["cold", "hot", "sweet"], self.c.distinct("tags"))
        self.assertEqual([5, 40], self.c.distinct("steps.temp", {"_id": "a"}))
        self.assertEqual(2, self.c.count_documents({"rev": {"$gt": 1}}))

    # -- writing
    def test_insert(self):
        doc = {"n": 1}
        new = self.c.insert_one(doc).inserted_id
        self.assertEqual({"n": 1}, doc)
        self.assertEqual({"_id": new, "n": 1}, self.c.find_one())
        self.assertEqual({"docs": {new: {"n": 1}}}, json.loads(self.tags.tags[self.path][2]))
        self.assertEqual(["Recipes"], docdb.list_collection_names())

    def test_insert_many_is_all_or_nothing(self):
        self.seed()
        self.fails("constraint", self.c.insert_many, [{"_id": "z"}, {"_id": "a"}])
        self.assertEqual(3, self.c.count_documents())

    def test_rejected_documents(self):
        for bad in [{"$a": 1}, {"a": {"b.c": 1}}, {"a": float("nan")}, {1: 2}, {"_id": 5}, {"a": object()}, [1]]:
            self.fails("value", self.c.insert_one, bad)
        self.assertEqual({}, self.tags.tags)

    def test_updates(self):
        for update, want in [
            ({"$set": {"n": 2, "x.y": 1}}, {"n": 2, "a": [1, 2], "x": {"y": 1}}),
            ({"$set": {"a.0": 9, "a.3": 4}}, {"n": 1, "a": [9, 2, None, 4]}),
            ({"$unset": {"n": "", "nope.x": ""}}, {"a": [1, 2]}),
            ({"$inc": {"n": 1.5, "m": 2, "a.1": -1}}, {"n": 2.5, "m": 2, "a": [1, 1]}),
            ({"$push": {"a": 3, "b": {"c": 1}}}, {"n": 1, "a": [1, 2, 3], "b": [{"c": 1}]}),
            ({"$push": {"a": {"$each": [3, 4]}}}, {"n": 1, "a": [1, 2, 3, 4]}),
            ({"$addToSet": {"a": {"$each": [2, 3, 3]}}}, {"n": 1, "a": [1, 2, 3]}),
            ({"$pull": {"a": 1}}, {"n": 1, "a": [2]}),
            ({"$unset": {"a.x": "", "a.7": ""}, "$pull": {"a.y": 1}, "$inc": {"n": 1}}, {"n": 2, "a": [1, 2]}),
            ({"$pull": {"a": {"$gte": 1}}, "$setOnInsert": {"z": 1}}, {"n": 1, "a": []}),
        ]:
            self.c.delete_many({})
            self.c.insert_one({"_id": "k", "n": 1, "a": [1, 2]})
            r = self.c.update_one({"_id": "k"}, update)
            self.assertEqual((1, 1, None), (r.matched_count, r.modified_count, r.upserted_id))
            want["_id"] = "k"
            self.assertEqual(want, self.c.find_one())

    def test_rejected_updates_change_nothing(self):
        self.seed()
        before = self.tags.tags[self.path][2]
        for u in [{"name": "x"}, {}, {"$foo": {"a": 1}}, {"$set": {"_id": "z"}}, {"$set": {"a": 1, "a.b": 2}},
                  {"$inc": {"name": 1}}, {"$push": {"name": 1}}, {"$set": {"name.x": 1}}, {"$set": {"tags.x": 1}},
                  {"$set": {"tags.999999999": 1}}]:
            self.fails("update", self.c.update_many, {}, u)
        self.fails("query", self.c.update_one, {}, {"$set": {"steps.$.temp": 1}})
        for fn in (lambda: self.c.delete_many(None), lambda: self.c.update_many(None, {"$set": {"a": 1}})):
            self.fails("query", fn)
        self.assertEqual(before, self.tags.tags[self.path][2])

    def test_update_many_and_unchanged(self):
        self.seed()
        r = self.c.update_many({"rev": {"$lte": 2}}, {"$set": {"rev": 2}})
        self.assertEqual((2, 1), (r.matched_count, r.modified_count))
        writes = self.tags.writes
        self.c.update_many({}, {"$set": {"_x": 1}, "$unset": {"nope": 1}})
        self.c.update_many({}, {"$set": {"_x": 1}})
        self.assertEqual(writes + 1, self.tags.writes)

    def test_upsert(self):
        r = self.c.update_one({"_id": "k", "a.b": 1, "n": {"$gt": 5}},
                              {"$inc": {"c": 1}, "$setOnInsert": {"d": 2}}, upsert=True)
        self.assertEqual((0, 0, "k"), (r.matched_count, r.modified_count, r.upserted_id))
        self.assertEqual({"_id": "k", "a": {"b": 1}, "c": 1, "d": 2}, self.c.find_one())
        self.assertEqual("q", self.c.replace_one({"_id": "q"}, {"v": 1}, upsert=True).upserted_id)

    def test_replace(self):
        self.seed()
        self.assertEqual(1, self.c.replace_one({"name": "Tea"}, {"v": 1}).modified_count)
        self.assertEqual({"_id": "b", "v": 1}, self.c.find_one({"_id": "b"}))
        self.fails("update", self.c.replace_one, {"_id": "b"}, {"_id": "z"})
        self.fails("value", self.c.replace_one, {"_id": "b"}, {"$set": {"a": 1}})

    def test_drop_checks_type_and_quality(self):
        self.seed()
        self.tags.tags[self.path][1] = "String"
        self.fails("database", self.c.drop)
        self.fails("database", self.c.insert_one, {})
        self.tags.tags[self.path][1] = "Document"
        self.tags.deleteTags = lambda paths: [Quality("Bad_AccessDenied")]
        self.fails("database", self.c.drop)

    def test_delete_and_drop(self):
        self.seed()
        self.assertEqual(1, self.c.delete_one({}).deleted_count)
        self.assertEqual(2, self.c.delete_many({}).deleted_count)
        self.c.drop()
        self.c.drop()
        self.assertFalse(self.path in self.tags.tags)

    # -- storage
    def test_dates(self):
        t = datetime.datetime(2026, 1, 2, 3, 4, 5, 678000)
        self.c.insert_one({"_id": "d", "at": t, "log": [{"at": t}]})
        self.assertTrue('"$date"' in self.tags.tags[self.path][2])
        early, late = t - datetime.timedelta(1), t + datetime.timedelta(1)
        self.assertEqual(["d"], self.ids({"at": {"$gt": early, "$lt": late}, "log.at": t}))
        self.assertEqual([], self.ids({"at": {"$gt": late}}))
        got = self.c.find_one()["at"]
        self.assertEqual(docdb._date_ms(t), docdb._date_ms(got))

    def test_unicode(self):
        self.c.insert_one({"_id": u"caf\xe9", "n\xe9": u"\u65e5\u672c"})
        self.assertEqual(u"\u65e5\u672c", self.c.find_one({"_id": u"caf\xe9"})[u"n\xe9"])
        self.fails("constraint", self.c.insert_one, {"_id": u"caf\xe9"})

    def test_results_are_copies(self):
        self.seed()
        self.c.find_one({"_id": "a"})["tags"].append("x")
        self.assertEqual(2, len(self.c.find_one({"_id": "a"})["tags"]))

    def test_foreign_tags_are_left_alone(self):
        self.seed()
        for value in ['{"other": 1}', '[1, 2]', 'text', '{"docs": [1]}', '{"docs": {"a": 5}}']:
            self.tags.tags[self.path][2] = value
            self.fails("database", self.c.insert_one, {"a": 1})
            self.fails("database", self.c.drop)
            self.assertEqual(value, self.tags.tags[self.path][2])

    def test_empty_tags_and_mapping_values(self):
        self.seed()
        for value in [None, "{}"]:
            self.tags.tags[self.path][2] = value
            self.assertEqual([], self.c.find())
        # some versions may hand back a dict-like value rather than JSON text
        self.tags.tags[self.path][2] = {"docs": {"m": {"at": {"$date": 5}, "l": [1, {"x": None}]}}}
        d = self.c.find_one()
        self.assertEqual([1, {"x": None}], d["l"])
        self.assertEqual(5, docdb._date_ms(d["at"]))

    def test_write_failure(self):
        self.seed()
        self.tags.fail_writes = True
        self.fails("database", self.c.insert_one, {"a": 1})

    def test_databases(self):
        docdb.collection("Sub/T", "[default]A/B").insert_one({"_id": "1"})
        self.assertEqual(1, docdb.collection("[default]A/B/Sub/T").count_documents())
        self.assertEqual([], docdb.list_collection_names("[default]Nope"))
        self.fails("database", docdb.collection, "x", "nope")

    def test_java_values(self):
        try:
            from java.util import ArrayList, Date, HashMap
            from java.math import BigDecimal
        except ImportError:
            return
        m, items = HashMap(), ArrayList()
        items.add(1)
        items.add(BigDecimal("2.5"))
        m.put("l", items)
        m.put("at", Date(5))
        self.c.insert_one({"_id": "j", "m": m})
        d = self.c.find_one({"m.l": 2.5, "m.at": Date(5)})
        self.assertEqual([1, 2.5], d["m"]["l"])
        self.assertEqual(Date(5), d["m"]["at"])


if __name__ == "__main__":
    unittest.main()
