## Writing

- Write for the intended reader. Make clear who does what. Prefer active voice and one idea per sentence.
- Use established project terminology consistently within each context.
- Describe verified behavior and confirmed policy. Preserve important conditions, limitations, and uncertainty.
- Remove repetition, filler, and unsupported claims.
- Review all changed text in context, including AI-generated drafts.

### Engineering

- **Documentation** — Start with the reader's goal. For procedures, explain prerequisites, steps, and expected results.
  - Update the authoritative page before creating another. Preserve paths and navigation unless a reorganization is agreed.
  - Explain what readers need to know. Avoid code inventories and work logs.
  - Check changed claims against the implementation, configuration, and relevant tests. Report conflicts between policy and observed behavior.
  - State required permissions, constraints, and risks before the affected action.
  - Check commands, links, examples, and expected results.
- **Code comments** — Prefer self-explanatory code. Comment only on non-obvious constraints and design decisions. Never restate the code or record change history.
  - Preserve the exact text and placement of comment markers that tools or tests parse.
- **Python docstrings, Go doc comments, and Swift documentation comments** — Document caller-visible contracts, side effects, and failure conditions that types and signatures alone cannot express. Do not require them for every public declaration.
- **Commits** — Keep each commit focused on one logical change. Explain why it is needed and how behavior changes.
- **Pull requests** — If a pull request template exists, follow it, including when writing the body with the GitHub CLI.
  - Write the title and body in English. Use `<type>(<scope>): <description>` for the title. Omit the scope when the change spans multiple areas.
  - Explain why the change is needed and what changes for users or contributors. Avoid repeating the title or listing files.
  - Summarize verification results and disclose known limitations. Do not paste raw CI output.
  - Add sections for review focus, before-and-after comparisons, benchmarks, or rollout notes only when they help reviewers decide whether to merge.
- **Developer logs** — Identify the operation, outcome, and relevant diagnostic context. Exclude secrets and sensitive personal data.

### CLI messages, errors, and confirmation prompts

- Make the next action and its outcome predictable. Explain required permissions, visibility, and irreversible consequences before confirmation.
- Explain errors using confirmed facts and provide a safe recovery step when available. Never speculate about causes or expose sensitive details.
- Use natural, polite English for guidance. Keep status messages concise. State the action clearly in confirmation prompts.

### Optional references

Project-specific rules and verified behavior take precedence over external style guides.

**Engineering**

- [Technical Writing One](https://developers.google.com/tech-writing/one)
- [Google developer documentation style guide](https://developers.google.com/style)
- [Python comments and docstrings](https://google.github.io/styleguide/pyguide.html#38-comments-and-docstrings)
- [Go doc comments](https://google.github.io/styleguide/go/decisions#doc-comments)
- [Swift documentation comments](https://google.github.io/swift/#documentation-comments)

## Verification and review

- Run only relevant, authorized checks. Distinguish what you inferred from source, what others reported, and what you ran yourself.
- A review request alone does not authorize edits.
- For each material finding, give the location, observed behavior, impact, evidence, and smallest correction. Include a counterexample when useful.
- State verification limits. Separate confirmed defects from missing evidence and optional improvements.

When a verdict is useful, apply the first matching rule. Optional suggestions do not affect the verdict.

1. `REVISE` — A confirmed material defect requires correction.
2. `NEEDS_CONTEXT` — Missing evidence prevents a reliable judgment.
3. `ACCEPT` — Evidence is sufficient and no material defect remains.

### Testing

Apply these checks when writing, modifying, or reviewing tests, including AI-generated tests. Neither a passing run nor writing tests first proves test quality.

- Identify the behavior under test and its basis in a requirement, a delegated design decision, or an approved baseline.
- Trace inputs through the actual subject under test to each assertion. Flag helpers that perform the subject's work instead.
- Fixtures, mocks of collaborators, and independent calculations of expected results are valid when the test still exercises the intended behavior.
- Justify exact values, ranges, representations, and structural checks against the contract, not just the current implementation. Distinguish defaults from invariants.
- Within the test's scope, consider one permitted alternative that should pass and one contract violation that should fail.
