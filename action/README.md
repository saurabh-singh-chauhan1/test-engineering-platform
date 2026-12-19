# GitHub Action

```yaml
# .github/workflows/testeng.yml
on: pull_request
permissions: {contents: read, pull-requests: write}
jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: {fetch-depth: 0}
      - uses: <owner>/test-engineering-platform/action@v1
        with:
          gemini-api-key: ${{ secrets.GEMINI_API_KEY }}
          mode: changed-files
```
The action runs `testeng run --changed origin/<base>` in Docker sandboxes, uploads the report, the accepted tests and
the bug reproductions as the `testeng-run` artifact, and comments the coverage and mutation-score change on the PR.
It never pushes: a person copies the accepted tests in (or uses the platform's Approve button, which opens a PR).
