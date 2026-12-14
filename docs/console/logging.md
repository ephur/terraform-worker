# Logging

Every `tfworker-console` command, and the server, logs to stderr, one JSON record per line. A command's result, such as each store a reconcile read, is a record too. Only `--help`, `--version` and the account and token commands print to stdout, for the person running them. Records use the worker's JSON field names, so the two read the same in a log collector:

``` json
{"error_type": "OperationalError", "level": "ERROR", "logger": "tfworker_console.errors", "message": "database error on GET /: connection failed: ... password authentication failed for user \"console\"", "method": "GET", "path": "/", "timestamp": "2026-11-28T23:31:40.776306+00:00"}
```

| Field | Holds |
| --- | --- |
| `timestamp` | when, in UTC (ISO 8601) |
| `level` | `TRACE`, `DEBUG`, `INFO`, `WARN` or `ERROR` |
| `message` | what happened, with the reason |
| `logger` | the module that logged it; `uvicorn.error` and `uvicorn.access` are the server's |
| `error_type` | the error's class, on a failure |
| `traceback` | only on an error that is the console's own fault, never on a database or AWS failure |
| anything else | the record's context, such as `method`, `path` and `status` on access lines, `store` on a reconcile failure, a reconcile's counts, `error_count` and first `errors`, or `checks` on a readiness change |

`TFWORKER_CONSOLE_LOG_FORMAT=text` writes `<time> <level> <logger>: <message>` lines instead, and `TFWORKER_CONSOLE_LOG_LEVEL` sets the level (`INFO` by default). See the [reference](../reference/console.md#settings).

## Errors

No error reaches the output as a bare traceback:

- A database that can't be reached (a wrong password, a host it refuses, a timeout) answers a request with `503` and logs one record with the driver's message. A missing table says to run `tfworker-console db upgrade`. Any other error a request raises answers `500` and is logged once, with its traceback in `traceback`. The API answers JSON (`{"detail": ...}`), the screens plain text.
- A background worker that can't start, such as the metrics listener on a port already in use, is logged and the server exits non-zero.
- `/readyz` logs when the console turns unready or ready again, with the reason its answer leaves out (the answer only names the error type).
- Scheduled reconciles, event ingest and admin actions log a failure and carry on.
- A command's configuration or database error is one `ERROR` record and exit status 1. With JSON logs, a usage error (an unknown option or command, a missing argument) is one `ERROR` record and exit status 2; a group run without a command still shows its help.
- Python warnings, an error that escapes a thread, and the worker library's own log lines (from reading plans and events) go through the same log, in the same format and at the same level.
