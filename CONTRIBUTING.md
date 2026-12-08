# Contributing

See [Development](README.md#development) for setting up the environment, running lint and tests, and regenerating the reference docs.

## Naming

Names say what the code does, so a reader can follow a call without opening it. These rules are the console's (`console/`) and apply to new and changed code; older names are brought in line as they are touched.

- Functions start with a verb that says what they do: `load_` reads from the database or a store, `build_` assembles a value from inputs, `check_` raises when something isn't allowed, `split_` partitions, `render_` produces output text.
- `get_` is kept for FastAPI dependencies (`get_session`, `get_scope`, `get_now`, `get_actions`), so it isn't used for other functions.
- Route handlers are named after the page or resource they serve (`run_page`, `trigger_page`). The decorator already gives the HTTP verb.
- A function returning the reason something is refused is named `<thing>_blocked_reason` and returns `Optional[str]`.
- Exceptions end in `Error`, or say what they signal (`_OmitValue`). Undefined and sentinel classes say what they do (`_UndefinedOmits`).
- Local variables name what they hold (`expired_reason`, `newer_plan_id`), not a generic `why` or `verdict`.
- In our own names, "state" means Terraform state. Use another word for anything else, for example `_trigger_buttons`, not `_trigger_states`.
- Test names state the behavior and its condition, for example `test_a_second_apply_within_15_minutes_is_refused`.
- Browser scripts are ES modules made of top-level named functions; the setup function only wires up handlers.
