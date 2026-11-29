# tfworker-console

A web console for the runs, saved plans and state locks that terraform-worker records beside each deployment's state. It shows the fleet's health, lets operators retire saved plans and force-unlock dead locks, and serves the same data as a JSON API and Prometheus metrics. It reads and curates that data; it never runs terraform.

It lives in the terraform-worker repository as its own package, so installing `terraform-worker` never pulls in web dependencies, and it ships on its own `console-v*` tags, but depends on the worker from the same commit.

## Quickstart

Try it with sample data in Docker, from the repository root:

    docker build -f console/Dockerfile -t tfworker-console .
    docker run --rm -p 127.0.0.1:8000:8000 \
      -e TFWORKER_CONSOLE_AUTH=none \
      -e TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true \
      -e TFWORKER_CONSOLE_DEMO=true \
      tfworker-console

Then open http://127.0.0.1:8000. `TFWORKER_CONSOLE_AUTH=none` is development mode: no sign-in, and everyone is an admin.

To develop, from the repository root:

    uv sync --all-packages
    TFWORKER_CONSOLE_AUTH=none uv run --package tfworker-console tfworker-console serve --reload

## Documentation

- [Console guide](https://github.com/ephur/terraform-worker/blob/master/docs/console/README.md): installing (Docker and Helm), stores, events, groups, sign-in, screens and API, actions, metrics, logging and releasing.
- [Console reference](https://github.com/ephur/terraform-worker/blob/master/docs/reference/console.md): every setting, command and configuration file.
