from copy import deepcopy
import unittest

from ops import maintenance as policy


def project(name):
    gen = "a"*64
    revision = "1"*40
    return dict(engine=dict(project=name, repository="example/"+name, approval="b"*64,
                            generation=gen, max_repairs=1), checkpoint="c"*64,
                predecessor="d"*64, history="e"*64, holds=["blocked"],
                watermark="a"*64, comparison={}, interlock={"path": "/operator"},
                worker=dict(generation=gen, profiles=[dict(worker="reader", principal="one",
                                                          sha256="a"*64, executable="/worker")]),
                github=dict(generation=gen, branch="stage", reader_sha256="e"*64),
                jira=dict(generation=gen, routes={"task": dict(revision=revision, id="1")}),
                stage=dict(routes={"task": dict(base=revision)}),
                publication=dict(scanner=dict(sha256="f"*64), routes={
                    "task": dict(base=revision, paths=["source.py"])}))


class Maintenance(unittest.TestCase):
    def setUp(self):
        self.registry = dict(projects={n: project(n) for n in ("first", "second")}, capacity=2)
        self.b = self.registry["projects"]["first"]
        self.enrollment = dict(enabled=True, project="first", scope=policy.scope(self.registry, "first"))
        self.args = [self.registry, "first", self.enrollment, dict(revision="e"*40, package="a"*64),
                     "b"*64, "c"*64, "d"*64, "f"*64]
        self.receipt = self.review(None, policy.subject(*self.args[:2], *self.args[3:]))

    def review(self, enrollment, candidate):
        return dict(author="author", reviewer="reviewer", subject=policy.digest(candidate),
                    checks=dict.fromkeys(policy.CHECKS, True))

    def issue(self):
        return policy.issue(*self.args, lambda *_: self.receipt)

    def test_other_binding_does_not_change_grant(self):
        grant = self.issue()
        self.registry["projects"]["second"]["watermark"] = "b"*64
        self.registry["projects"]["second"]["worker"]["profiles"][0]["sha256"] = "d"*64
        self.assertEqual(self.issue(), grant)
        self.assertEqual(self.issue(), grant)

    def test_reviewed_update_needs_no_new_owner_reply(self):
        grant = self.issue()
        self.b["comparison"] = {"at": 2}
        self.b["worker"]["profiles"][0]["sha256"] = "d"*64
        self.args[3]["package"] = "f"*64
        with self.assertRaises(ValueError):
            self.issue()
        updated = policy.issue(*self.args, self.review)
        self.assertNotEqual(updated["decision"], grant["decision"])
        self.assertEqual(updated["binding"], policy.digest(self.b))

    def test_stale_technical_review_rejected(self):
        for index in range(4, 8):
            with self.subTest(index=index):
                args = list(self.args)
                args[index] = "0"*64
                with self.assertRaises(ValueError):
                    policy.issue(*args, lambda *_: self.receipt)

    def test_even_review_cannot_expand_scope(self):
        for path, change in [
            (["holds"], []), (["github", "branch"], "main"), (["engine", "max_repairs"], 2),
            (["engine", "repository"], "other"), (["jira", "routes", "task", "id"], "2"),
            (["worker", "profiles", 0, "principal"], "other"),
            (["worker", "profiles", 0, "executable"], "/untrusted"),
            (["publication", "routes", "task", "paths"], ["*"]),
            (["interlock", "path"], "/other"), (["new_permission"], True),
            (["worker", "generation"], "c"*64), (["stage", "routes", "task", "base"], "2"*40)
        ]:
            obj = changed = deepcopy(self.b)
            for key in path[:-1]:
                obj = obj[key]
            obj[path[-1]] = change
            self.registry["projects"]["first"] = changed
            with self.subTest(path=path), self.assertRaises(ValueError):
                policy.issue(*self.args, self.review)

    def test_disabled_or_substituted_enrollment(self):
        for change in ({"enabled": False}, {"project": "second"}, {"scope": "e"*64}):
            args = list(self.args)
            args[2] = dict(self.enrollment, **change)
            with self.assertRaises(ValueError):
                policy.issue(*args, self.review)

    def test_capacity_and_roster_are_owner_bound(self):
        for change in ({"capacity": 3}, {"projects": {"first": self.b}}):
            with self.assertRaises(ValueError):
                policy.issue(dict(self.registry, **change), *self.args[1:], self.review)

    def test_self_review_missing_checks_and_incomplete_checks(self):
        for change in ({"reviewer": "author"}, {"checks": {}},
                       {"checks": dict(self.receipt["checks"], ci=1)},
                       {"checks": dict(self.receipt["checks"], rollback=False)}):
            with self.assertRaises(ValueError):
                policy.issue(*self.args, lambda *_: dict(self.receipt, **change))
