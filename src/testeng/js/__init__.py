"""JS/TS track (Phase 9b): Jest unit tests for JavaScript and TypeScript repos, with StrykerJS as the mutation judge.

Same discipline as the Python pipeline (ADR 0010): a test is kept only if it runs, passes (or reproduces a code bug
proven by a verified quote of the doc comment), passes in shuffled order every time, covers new statements/branches
or kills surviving mutants, passes the static policy, and is not redundant (greedy set cover).
"""
