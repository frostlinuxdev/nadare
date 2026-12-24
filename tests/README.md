# Where the tests live

To find the tests of a module, ask for its name:

```sh
grep -ln "relocate" tests/test_*.py      # everything that uses nadare.core.relocate
ls tests/test_*move*                     # by subject
```

A number at the end of a file name is the issue it comes from. The `test_sweep_*`,
`test_triage_*` and `test_audit_*` files are regressions from review rounds and are named after
the round, not a module.

**Put a new regression test in the file of its subject.** If there is none yet, add
`tests/test_<subject>_<issue>.py`.

Some source tests worth knowing:

- `test_hbr_source.py`: Heaven Burns Red identity, experimental catalog row, shared Yostar
  generation, API/index key separation, legacy filenames, missing manifest/salt refusal,
  trusted CDN, CRC-64 plan and malformed manifest checks (synthetic offline fixture).
- `test_azupro_source.py`: Azur Promilia (JP) identity, default launch args, experimental
  catalog row, the JP API host, shared Yostar generation, API/index key separation, legacy
  filenames, missing manifest/salt refusal, trusted CDN and malformed manifest checks
  (synthetic offline fixture).
