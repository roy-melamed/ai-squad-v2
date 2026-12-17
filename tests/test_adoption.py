from copy import deepcopy
from unittest import TestCase

from ai_squad.v2.adoption import verify
from ai_squad.v2.integration import GitHubIntegration
import test_integration as data


class AdoptionTests(TestCase):
    def setUp(self):
        fixture = data.Integration()
        fixture.setUp()
        self.responses = fixture.responses
        self.policy = fixture.policy
        self.pr = self.responses[data.PULL]
        self.url = f'https://github.com/{self.policy["repository"]}/pull/{self.pr["number"]}'
        self.route = dict(base=data.BASE, head=data.HEAD, ref="work/existing-candidate",
                          number=self.pr["number"], author=self.pr["user"]["id"],
                          principal="verifier", criterion="one")
        self.pr.update(state="open", merged=False, draft=False, html_url=self.url)
        self.pr["head"]["ref"] = self.route["ref"]
        self.responses[data.BRANCH]["commit"]["sha"] = data.BASE
        self.source = self.responses[data.ROOT + "/git/commits/" + data.HEAD]
        self.source["parents"] = [dict(sha=data.BASE)]

    def git(self, get=None):
        return GitHubIntegration(self.policy, get=get or self.responses.__getitem__)

    def test_adopts_exact_open_direct_child(self):
        self.assertEqual(verify(self.git(), self.route), self.url)

    def test_explicit_merged_readback_checks_exact_protected_merge(self):
        self.pr.update(state="closed", merged=True)
        self.responses[data.BRANCH]["commit"]["sha"] = data.FROZEN
        with self.assertRaises(ValueError):
            verify(self.git(), self.route)
        self.assertEqual(verify(self.git(), self.route, merged=True), self.url)
        for changed in ({"parents": [dict(sha=data.HEAD)]}, {"tree": {"sha": data.BASE}}):
            with self.subTest(changed=changed):
                original = self.responses[data.MERGE]
                self.responses[data.MERGE] = {**original, **changed}
                with self.assertRaises(ValueError):
                    verify(self.git(), self.route, merged=True)
                self.responses[data.MERGE] = original

    def test_bad_route_or_nonindependent_author_stops_before_reads(self):
        def unexpected(_):
            self.fail("invalid route reached the transport")

        for changes in ({"extra": True}, {"number": True}, {"number": 0}, {"author": 0},
                        {"author": True}, {"author": 4}, {"principal": "unknown"},
                        {"criterion": " "}, {"head": data.BASE}, {"base": "short"},
                        {"ref": "stage"}, {"ref": "work/../bad"}, {"ref": "work/a.lock"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                verify(self.git(unexpected), {**self.route, **changes})
        self.policy["reviewers"]["other-reviewer"] = self.route["author"]
        with self.assertRaises(ValueError):
            verify(self.git(unexpected), self.route)

    def test_pr_drift_fork_and_unexpected_native_values_fail(self):
        for side, key, value in (
            (None, "draft", True), (None, "state", "closed"), (None, "merged", True),
            (None, "number", 9), (None, "user", {"id": 9}), (None, "html_url", "https://example.invalid/"),
            ("head", "sha", data.BASE), ("head", "ref", "work/other"),
            ("base", "sha", data.FROZEN), ("base", "ref", "main"),
            ("head", "repo", {"id": 8, "full_name": self.policy["repository"]}),
            ("base", "repo", {"id": self.policy["repository_id"], "full_name": "foreign/repo"}),
        ):
            row = deepcopy(self.pr)
            if side:
                row[side][key] = value
            else:
                row[key] = value
            with self.subTest(side=side, key=key), self.assertRaises(ValueError):
                verify(self.git(lambda path: row if path == data.PULL else self.responses[path]), self.route)

    def test_direct_parent_and_current_protection_are_required(self):
        self.source["parents"] = [dict(sha=data.BASE), dict(sha=data.FROZEN)]
        with self.assertRaises(ValueError):
            verify(self.git(), self.route)
        self.source["parents"] = [dict(sha=data.BASE)]
        self.responses[data.BRANCH]["commit"]["sha"] = data.FROZEN
        with self.assertRaises(ValueError):
            verify(self.git(), self.route)
        self.responses[data.BRANCH]["commit"]["sha"] = data.BASE
        self.responses[data.BRANCH]["protected"] = False
        with self.assertRaises(ValueError):
            verify(self.git(), self.route)

    def test_pr_changed_between_reads_fails_closed(self):
        reads = 0

        def get(path):
            nonlocal reads
            if path == data.PULL:
                reads += 1
                if reads == 2:
                    return dict(self.pr, draft=True)
            return self.responses[path]

        with self.assertRaises(ValueError):
            verify(self.git(get), self.route)
        self.assertEqual(reads, 2)

    def test_operator_route_changed_during_read_fails_closed(self):
        def get(path):
            self.route["criterion"] = "different"
            return self.responses[path]

        with self.assertRaises(ValueError):
            verify(self.git(get), self.route)
