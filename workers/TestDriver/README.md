# Worker test driver

Runs the worker's real `CommandHandler` and `FileOperations` under Mono on Linux,
so the backend tests can check PUSH, PULL and folder replace against the C# code
without Windows. Not part of the solution and never deployed.

```bash
cd <repo>
mkdir -p /tmp/rfm-driver/sandbox/{A,B,C}
docker run --rm -v "$PWD":/repo:ro -v /tmp/rfm-driver:/out mono:6.12 bash /repo/workers/TestDriver/build.sh
docker run -d --name rfm-driver --network <network> --user "$(id -u)" \
    -v /tmp/rfm-driver:/out mono:6.12 \
    mono /out/driver.exe /out/sandbox/A /out/sandbox/B /out/sandbox/C 7777
```

Then run the tests in a container of the API image on the same network, with the
sandbox mounted at the same place:

```bash
TEST_WORKER_ADDR=rfm-driver:7777 TEST_SANDBOX=/out/sandbox \
TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/rfm_test \
    pytest tests/test_push_and_replace.py tests/test_image_rules.py
```

The tests empty the sandbox folders `A`, `B` and `C`: never point them at a share.
Without `TEST_WORKER_ADDR` the same tests use a Python stand-in.
`build.sh` first compiles the whole worker, which also catches compile errors.
Windows-only behaviour (impersonation, SMB, open files) is not covered.
