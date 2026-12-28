## Summary
-

## Verification
- [ ] `pytest -q -m 'not e2e'` passes
- [ ] `pytest -q -m e2e` passes (if sandbox/Docker behavior changed)
- [ ] `ruff check src tests benchmarks` passes
- [ ] `tools/list` remains strictly `bash` and `job_manage`
- [ ] Docs updated where relevant
