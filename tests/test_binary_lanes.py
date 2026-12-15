import unittest

from dark_factory.binary_lanes import select_binaries


PROJECT = "game-studio"
COMMAND = 'cd "/unavailable project" && ./game'


def build(ident, **fields):
    job = dict(id=ident, common="/unavailable/.git", revision="a" * 40,
               checkout_branch="integration", resource_group=PROJECT, ended=10)
    return dict(job, **fields), COMMAND


def verify(candidate, command=None, **fields):
    job, _ = candidate
    return dict(dict(job, id="verify", kind="verify", state="passed", ended=20), **fields), command


class BinaryLaneTests(unittest.TestCase):
    def test_selects_newest_verified_or_newest_build_on_each_branch(self):
        older = build("older", ended=8, revision="b" * 40)
        shared = build("shared")
        newer = build("newer", ended=30)
        agent2_old = build("agent2-old", checkout_branch="integration-agent2", ended=5)
        agent2 = build("agent2", checkout_branch="integration-agent2", ended=6)
        agent10 = build("agent10", checkout_branch="integration-agent10",
                        resource_group=PROJECT + "-agent10")

        results = select_binaries(
            iter([newer, agent10, agent2, shared, agent2_old, older]),
            iter([verify(shared), verify(shared, ended=9), verify(older, ended=40), verify(agent10)]),
            PROJECT,
        )

        self.assertEqual(results, [
            dict(id="shared", ended=10, revision="a" * 40, verified=True, command=COMMAND, digest_available=False,
                 branch="integration", project=PROJECT),
            dict(id="agent2", ended=6, revision="a" * 40, verified=False, command=COMMAND, digest_available=False,
                 branch="integration-agent2", project=PROJECT),
            dict(id="agent10", ended=10, revision="a" * 40, verified=True, command=COMMAND, digest_available=False,
                 branch="integration-agent10", project=PROJECT),
        ])

    def test_verification_requires_exact_pin_and_strictly_later_end(self):
        candidate = build("agent1", checkout_branch="integration-agent1")
        for mismatch in (
            {"common": "/other/.git"},
            {"revision": "b" * 40},
            {"checkout_branch": "integration-agent2"},
            {"resource_group": PROJECT + "-agent1"},
            {"ended": 9},
            {"ended": 10},
        ):
            with self.subTest(mismatch=mismatch):
                result, = select_binaries([candidate], [verify(candidate, **mismatch)], PROJECT)
                self.assertIs(result["verified"], False)

    def test_agent_scope_accepts_parent_and_matching_group_only(self):
        agent = PROJECT + "-agent2"
        parent_build = build("parent", checkout_branch="integration-agent2")
        agent_build = build("agent2", checkout_branch="integration-agent2", resource_group=agent, ended=11)
        for candidate in (parent_build, agent_build):
            with self.subTest(group=candidate[0]["resource_group"]):
                result, = select_binaries([candidate], [verify(candidate)], agent)
                self.assertEqual((result["id"], result["project"], result["verified"]),
                                 (candidate[0]["id"], agent, True))

        rejected = [
            build("shared"),
            build("agent1", checkout_branch="integration-agent1"),
            build("wrong-group", checkout_branch="integration-agent2", resource_group=PROJECT + "-agent1"),
            build("foreign-group", checkout_branch="integration-agent2", resource_group="other"),
            build("ungrouped", checkout_branch="integration-agent2", resource_group=None),
        ]
        self.assertEqual(select_binaries(rejected, [], agent), [])
        self.assertEqual([row["id"] for row in select_binaries(rejected, [], PROJECT)], ["shared", "agent1"])

    def test_historical_checkout_can_identify_shared_integration_only(self):
        historical = build("historical", checkout="/unavailable/integration", resource_group=None)
        del historical[0]["checkout_branch"]
        historical_verify = verify(historical, checkout="/different/integration/")
        missing_agent = build("agent", checkout="/unavailable/integration-agent2",
                              resource_group=PROJECT + "-agent2", ended=40)
        missing_task = build("task", checkout="/unavailable/integration-task", ended=40)
        for candidate in (missing_agent, missing_task):
            del candidate[0]["checkout_branch"]
        candidates = [historical, missing_agent, missing_task]

        result, = select_binaries(candidates, [historical_verify], PROJECT)
        self.assertEqual((result["id"], result["branch"], result["verified"]),
                         ("historical", "integration", True))
        explicit = build("explicit", resource_group=None)
        result, = select_binaries([explicit], [historical_verify], PROJECT)
        self.assertIs(result["verified"], True)
        result, = select_binaries(candidates, [verify(historical, checkout="/integration/task")], PROJECT)
        self.assertIs(result["verified"], False)

    def test_recorded_branch_takes_precedence_over_checkout_name(self):
        for branch in ("main", "integration-agent0", "integration-agent01", "task/integration", None):
            with self.subTest(branch=branch):
                candidate = build("invalid", checkout_branch=branch, checkout="/unavailable/integration")
                self.assertEqual(select_binaries([candidate], [verify(candidate)], PROJECT), [])
        foreign_shared = build("foreign", resource_group="other")
        self.assertEqual(select_binaries([foreign_shared], [verify(foreign_shared)], PROJECT), [])

    def test_verify_binary_requires_a_numbered_branch_and_prefers_an_exact_build_pin(self):
        grouped = build("build", checkout_branch="integration-agent2", resource_group=PROJECT + "-agent2")
        for fields, project, expected in (
            ({}, PROJECT, "build"),
            ({"ended": 10}, PROJECT, "verify"),
            ({"revision": "b" * 40}, PROJECT, "verify"),
            ({"resource_group": None}, PROJECT, "verify"),
            ({"resource_group": "foreign"}, PROJECT, "build"),
            ({"checkout_branch": "integration"}, PROJECT, "build"),
            ({"checkout_branch": "integration-agent1"}, PROJECT + "-agent2", "build"),
        ):
            with self.subTest(fields=fields, project=project):
                result, = select_binaries([grouped], [verify(grouped, COMMAND, **fields)], project)
                self.assertEqual(result["id"], expected)


if __name__ == "__main__":
    unittest.main()
