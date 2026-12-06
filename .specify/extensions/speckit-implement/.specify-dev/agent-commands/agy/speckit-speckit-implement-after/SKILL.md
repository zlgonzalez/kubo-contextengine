---
name: speckit-speckit-implement-after
description: Run kubo-quality-gate and agy-parallel-review after /speckit.implement to verify tests, mutation resilience, and multi-persona code review
compatibility: Requires spec-kit project structure with .specify/ directory
metadata:
  author: github-spec-kit
  source: speckit-implement:commands/speckit.speckit-implement.after.md
  version: 0.3.0
---

# Post-Implement: Kubo Quality Gate & Parallel Code Review

Invoke **`kubo-quality-gate`** followed by **`agy-parallel-review`** after `/speckit.implement` completes to verify the implementation with spec-driven/mutation tests and a parallel four-persona code review.

## User Input

```text
$ARGUMENTS
```

You **MUST** consider any user input or constraints provided above before proceeding (if not empty).

## Execution Steps

### Phase 1: Kubo Quality Gate (`kubo-quality-gate`)

1. **Locate and read the `kubo-quality-gate` skill:**
   Find `kubo-quality-gate/SKILL.md` in the active assistant's skills directory (for example `.agent/skills/kubo-quality-gate/SKILL.md`, `.agents/skills/kubo-quality-gate/SKILL.md`, `.claude/skills/kubo-quality-gate/SKILL.md`, or `skills/kubo-quality-gate/SKILL.md`) and read it in full (along with `references/mutation-catalog.md` when needed).
   - If the skill is not installed in the repository, stop and instruct the user to run `kubo-init-speckit` (or install `skills/kubo-quality-gate` from `kubo-foundry`).

2. **Execute the full `kubo-quality-gate` workflow** (passing through `$ARGUMENTS` if provided):
   - **Stage 0 (Pre-Flight):** Resolve the active Spec Kit feature artifacts (`spec.md`, `contracts/`, `data-model.md`, etc.) and build the repository's **Test Framework Profile** so every test uses the test framework already in place.
   - **Stage 1 (Spec-Only Integration Tests):** Create or complete black-box integration tests derived **strictly from the spec definition** without peeking at production implementation internals to shape assertions. Never weaken failing spec-only tests to fit buggy code.
   - **Stage 2 (Unit Tests):** Inspect the implemented feature code and create thorough unit tests covering core logic, branches, boundaries, and error paths using the existing test framework.
   - **Stage 3 (Adversarial Mutation Tests):** Run native mutation tooling (if already configured) and/or a targeted framework-native adversarial mutation audit, author persistent mutant-killing and adversarial tests using the existing test framework, and immediately revert every temporary mutant.
   - **Stage 4 (Verification & Gate Verdict):** Confirm zero leftover mutations in production files via `git diff`, run all affected tests, and emit the structured **Kubo Quality Gate Report** with a clear `PASS` or `FAIL` verdict.

### Phase 2: Parallel Multi-Persona Code Review (`agy-parallel-review`)

3. **Locate and read the `agy-parallel-review` skill:**
   Find `agy-parallel-review/SKILL.md` in the active assistant's skills directory (for example `.agent/skills/agy-parallel-review/SKILL.md`, `.agents/skills/agy-parallel-review/SKILL.md`, `.claude/skills/agy-parallel-review/SKILL.md`, or `skills/agy-parallel-review/SKILL.md`) and read it in full.
   - If the skill is not installed in the repository, stop and instruct the user to run `kubo-init-speckit` (or install `skills/agy-parallel-review` from `kubo-foundry`).

4. **Execute `agy-parallel-review`:**
   - Run the parallel four-persona review and synthesis pass via `.specify/extensions/speckit-implement/scripts/run_review.sh` (or by following the step-by-step commands in `agy-parallel-review/SKILL.md`).
   - By default, review the branch diff against the target base branch (`main`, or the base branch indicated in `$ARGUMENTS`). If `$ARGUMENTS` requests a full-codebase or path-scoped audit, pass `--full` (and `--scope <path>` if specified).
   - Ensure `.review-reports/` is ignored in `.gitignore` and wait for `.review-reports/FINAL_REVIEW.md` to be generated.

5. **Consolidate Final Post-Implement Verdict:**
   - Read `.review-reports/FINAL_REVIEW.md` and present a concise summary combining:
     - **Kubo Quality Gate** verdict (`PASS` / `FAIL`)
     - **Parallel Code Review** verdict (`GO` / `NO-GO`) and any Critical Blockers from `.review-reports/FINAL_REVIEW.md`
   - Treat the overall post-implement gate as **FAIL** if either `kubo-quality-gate` returns `FAIL` or `agy-parallel-review` returns `NO-GO`, listing the exact blockers to resolve before merge.