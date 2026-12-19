"""Run report (Markdown) and the patch of accepted tests."""

from __future__ import annotations

import difflib


def _pct(a: int, b: int) -> str:
    return f"{a / b:.0%}" if b else "-"


def render_report(run: dict, metrics: dict | None, targets: list[dict], tests: list[dict], bugs: list[dict],
                  warnings: list[str]) -> str:
    m = metrics or {}
    accepted = [t for t in tests if t["status"] == "accepted"]
    rejected = [t for t in tests if t["status"] == "rejected"]
    lines = [
        f"# Test engineering run `{run['id']}`",
        "",
        f"- **Repo:** {run.get('repo', {}).get('name', '?')} (`{run.get('repo', {}).get('location', '')}`)"
        + (f" @ `{run['commit_sha'][:10]}`" if run.get("commit_sha") else ""),
        f"- **Status:** {run['status']} · **Tests:** {(run.get('scope') or {}).get('kind', 'unit')} · "
        f"**LLM:** {run.get('llm', {}).get('describe', '')}",
        "",
        "## Results",
        "",
        "| Metric | Before | After |",
        "|---|---|---|",
        f"| Repo coverage (lines + branches) | {m.get('coverage_before', 0):.1f}% | {m.get('coverage_after', 0):.1f}% |",
        f"| Mutation score on targeted functions | {m.get('mutation_before', 0):.0%} | {m.get('mutation_after', 0):.0%} |",
        "",
        f"**{len(accepted)} tests accepted**, {len(rejected)} rejected, {len(bugs)} suspected bug(s). "
        f"LLM calls: {run.get('llm', {}).get('cloud_calls', 0)} cloud, {run.get('llm', {}).get('local_calls', 0)} "
        f"local, {run.get('llm', {}).get('cached_calls', 0)} from cache.",
        "",
        "## Targets",
        "",
        "| # | Function | Risk | Lines covered | Branches covered | Mutants killed | Accepted |",
        "|---|---|---|---|---|---|---|",
    ]
    for t in targets:
        x = t.get("metrics") or {}
        n_acc = sum(1 for a in accepted if a["target_key"] == t["key"])
        lines.append(
            f"| {t['position'] + 1} | `{t['symbol']}` ({t['file']}) | {t['risk']:.2f} | "
            f"{_pct(x.get('lines_before', 0), x.get('lines_total', 0))} -> "
            f"{_pct(x.get('lines_after', 0), x.get('lines_total', 0))} | "
            f"{_pct(x.get('branches_before', 0), x.get('branches_total', 0))} -> "
            f"{_pct(x.get('branches_after', 0), x.get('branches_total', 0))} | "
            f"{x.get('mutants_killed_before', 0)} -> {x.get('mutants_killed_after', 0)} of "
            f"{x.get('mutants_total', 0)} | {n_acc} |")
    if bugs:
        lines += ["", "## Suspected bugs", "",
                  "Leads for a person to check, not verdicts. Each comes with a test that reproduces it."]
        for b in bugs:
            lines += ["", f"### `{b['target_key']}` ({b['unit']}), confidence {b['confidence']:.0%}", "",
                      b["explanation"], "",
                      f"- **Spec says:** \"{b['spec_quote']}\"",
                      # small local models often leave these empty; the failure line below still shows both values
                      *[f"- **{label}:** {b[key]}" for label, key in (("Expected", "expected"), ("Actual", "actual"))
                        if str(b.get(key) or "").strip()],
                      f"- **Failure:** `{b['failure'][:200]}`", "", "```python", b["repro_code"].rstrip(), "```"]
    if accepted:
        lines += ["", "## Accepted tests", "", "| Test | File | Adds |", "|---|---|---|"]
        for a in accepted:
            gates = {g["gate"]: g["detail"] for g in a["gate_results"]}
            lines.append(f"| `{a['name']}` | {a['path']} | {gates.get('adds value', '')} |")
    if rejected:
        lines += ["", "## Rejected tests", "", "| Test | Target | Reason |", "|---|---|---|"]
        for r in rejected:
            lines.append(f"| `{r['name']}` | `{r['target_key'].split('::')[-1]}` | "
                         f"{r['reason'].replace('|', '/').replace(chr(10), ' ')[:180]} |")
    survivors = [(t["symbol"], s) for t in targets for s in (t.get("metrics") or {}).get("survivors", [])]
    if survivors:
        lines += ["", "## Mutants still alive", "",
                  "Small injected bugs no test catches yet (some may be equivalent: no observable difference).", ""]
        lines += [f"- `{sym}` {desc}" for sym, desc in survivors[:40]]
    if warnings:
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in warnings]
    return "\n".join(lines) + "\n"


def make_patch(files: dict[str, str]) -> str:
    """Unified diff that adds each accepted test file (apply with `git apply`)."""
    out = []
    for path, code in sorted(files.items()):
        body = code.splitlines(keepends=True)
        out.append(f"diff --git a/{path} b/{path}\nnew file mode 100644\n")
        out.extend(difflib.unified_diff([], body, fromfile="/dev/null", tofile=f"b/{path}"))
    return "".join(out)
