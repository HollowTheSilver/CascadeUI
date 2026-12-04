--8<-- "CONTRIBUTING.md:head"

![Diagram: a change's way into a release. A fix branch starts from dev and carries the change. A pull request merges it into dev, and CI checks it first: the tests on every supported Python, the tests against PostgreSQL, the tests with every task started eagerly, black and isort, and the strict docs build. A release merges dev into main with a merge commit, never a squash, and publishing the GitHub release sends it to PyPI.](../assets/contribute/branches.svg)

--8<-- "CONTRIBUTING.md:rest"
