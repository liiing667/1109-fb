# Batch stream HTTP verification

Run the real loopback HTTP consumer from the repository root:

```bash
python3 scripts/feedback_validation.py --mode all
```

The program uses only the Python standard library plus this repository's
`rest_framework.batch_stream` core.  It starts a threaded WSGI server on an
ephemeral `127.0.0.1` port and connects with `http.client`; no Django
installation or external service is required for the protocol/resource
checks.

The final line is machine-readable:

```text
FEEDBACK_CHECK_RESULT {...}
```

The checks cover:

* first NDJSON item arrival before the terminal summary;
* all complete item frames in original order;
* one genuine `certificate_no` field error and `partial_success`;
* explicit `valid_range` / `valid_ranges`;
* client cancellation and immediate account-lease release;
* the next same-account ordinary request;
* the buffered legacy `application/json` document (`?format=json`);
* 200-item chunked streaming with bounded traced Python memory;
* a stalled slow reader being released by the server write timeout.

For the socket-free protocol/cleanup tests used inside restricted sandboxes:

```bash
python3 scripts/feedback_validation.py --logic
python3 -m pytest scripts/test_batch_stream_core.py -q -o addopts=''
```

The Django/DRF integration tests are in
`tests/test_batch_stream.py` and run with the project's normal Django test
environment.

In an agent sandbox where `AF_INET` socket creation/binding is blocked, the
TCP program fails early with `PermissionError`; use the socket-free checks
above for local protocol verification.  The platform's WSL verification
runner executes `scripts/feedback_validation.py` in the task workspace's
normal network namespace, where the loopback server can bind.
