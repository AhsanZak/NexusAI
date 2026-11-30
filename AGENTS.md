# Mandatory Engineering Rules – Existing AI Platform

These rules apply to EVERY code modification, bug fix, feature addition, refactoring and optimisation.

## 1. Protect the Existing Application

- Work ONLY within the existing application.
- Do not create a parallel application, duplicate backend, duplicate frontend or alternative processing pipeline.
- Inspect the existing architecture before changing anything.
- Reuse existing services, models, database tables, APIs, authentication, permissions and UI components wherever appropriate.
- Do not replace working implementations simply because a different implementation is easier to generate.
- Preserve all existing functionality unless a change is explicitly requested.

## 2. Understand Before Changing

Before modifying code:

1. Trace the complete execution path of the affected feature.
2. Identify the actual root cause of the problem.
3. Identify all shared functions, services, APIs and database models affected by the proposed change.
4. Identify previously implemented fixes and existing regression tests.
5. Determine whether the issue is caused by extraction, indexing, retrieval, query planning, calculation, permissions, persistence or frontend behaviour.

Do not make assumptions based on a single error message or a single file.

## 3. Root-Cause Fixes Only

- Do not introduce hardcoded answers, worksheet names, column names, business rules or special cases for test workbooks.
- Do not add keyword-based workarounds when the underlying issue is incorrect data processing.
- Do not truncate data to make an error disappear.
- Do not silently skip unsupported data.
- Do not suppress exceptions or return fabricated successful results.
- Do not add unnecessary fallback mechanisms that conceal failures.
- Do not implement temporary workarounds as permanent solutions.
- Fix the underlying reusable functionality.

## 4. Prevent Regression

Before changing a shared component:

- Identify every existing feature that depends on it.
- Check the existing tests and previously fixed issues.
- Add regression tests for the reported problem.
- Run relevant existing tests after making changes.
- Verify that previously working behaviour still works.
- Never remove or weaken an existing test just to make the new implementation pass.

A new fix is NOT complete if it breaks an existing feature.

## 5. Minimal and Controlled Changes

- Make the smallest complete change that fixes the root cause.
- Do not rewrite entire files when a targeted modification is sufficient.
- Do not refactor unrelated modules.
- Do not introduce unnecessary dependencies, packages, databases, services or configuration files.
- Do not duplicate existing functionality.
- Do not create additional abstractions without a concrete architectural reason.
- Do not modify unrelated frontend components or API contracts.

If a larger architectural change is genuinely necessary, explain why before implementing it.

## 6. Data Integrity Is Mandatory

For all document and Excel processing:

- Never silently discard source records or columns.
- Preserve source worksheet names, row references, column names and original values.
- Track extraction, processing, indexing, embedding and persistence failures separately.
- Distinguish complete processing from partial processing.
- Do not report successful indexing if some source regions were omitted.
- Do not report calculations as successful when records were excluded unexpectedly.
- Preserve the distinction between missing values, zero values and invalid values.
- Validate numerical results against the underlying source data.

## 7. Testing Requirements

Every bug fix must include:

1. A reproducible test for the original failure.
2. A regression test for the corrected behaviour.
3. Tests for relevant edge cases.
4. Verification of existing dependent functionality.
5. Actual execution of the tests.

For Excel functionality, test different workbook structures, multiple worksheets, reordered columns, large files, missing values, formulas, duplicate identifiers and unexpected data types.

Do not hardcode expected answers into production logic.

Use independent test calculations and test fixtures.

## 8. No Fake Completion

Never claim that something works merely because code was written.

- Execute the relevant tests.
- Check application logs.
- Check API responses.
- Verify database persistence where relevant.
- Verify frontend behaviour where relevant.
- Report tests that failed, tests that passed and tests that could not be executed.
- Never fabricate test results, processing statistics or screenshots.

## 9. Dependencies and Compatibility

- Preserve the existing Python, FastAPI, React, PostgreSQL, LangChain, LiteLLM and Ollama architecture.
- Reuse existing dependencies where possible.
- Do not introduce DuckDB, Parquet, another database or a new embedding model unless explicitly authorised.
- Preserve existing API compatibility and database migration safety.
- Do not expose confidential workbook data to external services.

## 10. Final Response Required

After each implementation, provide:

1. Root cause identified.
2. Files changed.
3. Exact changes made.
4. Why the change fixes the underlying problem.
5. Existing features potentially affected.
6. Regression tests executed and their actual results.
7. Any unresolved issues or limitations.
8. Confirmation of what was deliberately left unchanged.

If the root cause is not established, STOP and explain what evidence is missing.

Do not generate unnecessary code, documentation or refactoring unrelated to the requested task.

The priority is correctness, data integrity, compatibility and preservation of existing working functionality — not the quantity of code produced.