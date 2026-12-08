# Sign-in and roles

There are three roles. Viewers read everything they can see, operators also act on plans, and admins also manage locks, the projection, accounts and tokens. A role is granted on every group or only on named [groups](groups.md), so a person can be an operator in Sandbox and a viewer everywhere else; they see only the groups some grant names. `GET /api/v1/me` shows the caller and their grants.

`TFWORKER_CONSOLE_AUTH` picks how people sign in:

| Mode | Who signs in |
| --- | --- |
| `local` (default) | accounts in the console's database, with a password and an optional one-time code |
| `oidc` | single sign-on through an OpenID Connect provider such as Okta, Entra ID, Keycloak or Dex; local accounts still work unless SSO is enforced |
| `none` | nobody: everyone is an admin. Development only |

Every mode but `none` needs a database for the accounts and `TFWORKER_CONSOLE_SECRET_KEY`, a long random string that signs the session cookie (or `TFWORKER_CONSOLE_SECRET_KEY_SECRET`, see [Secrets from AWS Secrets Manager](install.md#secrets-from-aws-secrets-manager)). Sessions last `TFWORKER_CONSOLE_SESSION_MAX_AGE` seconds (8 hours). The cookie is only sent over HTTPS unless `TFWORKER_CONSOLE_SECURE_COOKIES=false`, which plain-HTTP testing needs.

Every request checks the account behind its session, so disabling an account ends its sessions at once. Signing out, `users set-password` and `users sign-out` end every session of that account, in every browser. Forms and API calls that change something are refused when a browser sends them from another site; requests with a bearer token are not affected.

## Development mode

With `TFWORKER_CONSOLE_AUTH=none` the console refuses to start unless it listens on loopback (`127.0.0.1`, `::1` or `localhost`). In a container that must listen on `0.0.0.0`, set `TFWORKER_CONSOLE_AUTH_ALLOW_REMOTE_NONE=true` and publish the port on loopback only, such as `-p 127.0.0.1:8000:8000`.

## Local accounts

Create the first admin from the command line, then sign in at `/login`:

    tfworker-console users create alice --role admin           # prompts for a password
    tfworker-console users create bob --role operator --group Sandbox --totp
    tfworker-console users grant bob --role viewer             # add a grant
    tfworker-console users grant bob --role admin --replace    # replace every grant
    tfworker-console users set-password bob                    # also lifts a lockout
    tfworker-console users sign-out bob
    tfworker-console users disable bob
    tfworker-console users list

Passwords are hashed with argon2id. `--totp` prints a secret and an `otpauth://` URI for an authenticator app, and sign-in then needs the code; each code is accepted once. A wrong password and a wrong code give the same message, and five failures in a row lock the account for 15 minutes. `--group` takes names from the groups file, in any case. Role changes take effect on the account's next request.

## Single sign-on

Register the console with the provider as a web application using the authorization code flow, with the redirect URI `<public URL>/auth/callback` (`TFWORKER_CONSOLE_PUBLIC_URL` is required), and have the provider put the user's groups in the ID token. Then:

    TFWORKER_CONSOLE_AUTH=oidc
    TFWORKER_CONSOLE_PUBLIC_URL=https://console.example.com
    TFWORKER_CONSOLE_OIDC_ISSUER=https://example.okta.com/oauth2/default
    TFWORKER_CONSOLE_OIDC_CLIENT_ID=...
    TFWORKER_CONSOLE_OIDC_CLIENT_SECRET=...     # leave out for a public client
    TFWORKER_CONSOLE_ROLES_FILE=/etc/tfworker-console/roles.yaml

With a client secret, the console authenticates to the token endpoint with HTTP Basic (`client_secret_basic`), so register the client for that method. The console uses PKCE and checks the ID token's signature against the provider's published keys, along with its issuer, audience, expiry and nonce. The claims and scopes it uses can be changed; see the [reference](../reference/console.md#settings).

The roles file maps values of the groups claim to roles:

``` yaml
role_mappings:
  - claim: tf-admins
    role: admin
  - claim: tf-sandbox
    role: operator
    groups: [Sandbox]   # only these deployment groups; leave out for every group
  - claim: engineering
    role: viewer
```

Someone whose groups map to no role can't sign in. Roles are read from the groups claim at each sign-in, so after changing someone's groups at the provider, run `users sign-out` to apply it now. An account belongs to the provider's subject (`iss` and `sub`) and keeps the name it was first recorded under, even if the username claim changes later; an SSO sign-in can't take a name another account already has. Group names in the roles file must be groups from the groups file.

With `TFWORKER_CONSOLE_SSO_ENFORCED=true`, local passwords only work for accounts created with `--break-glass`, for when the provider is down. Give those accounts a one-time code too.

## API tokens

Integrations send `Authorization: Bearer <token>` to `/api/v1`:

    tfworker-console tokens create backstage --role viewer --expires-in 90d
    tfworker-console tokens create ci --role operator --group Sandbox
    tfworker-console tokens create datadog --role metrics
    tfworker-console tokens list
    tfworker-console tokens revoke backstage

A token is printed once; the console keeps only its SHA-256 hash. A `metrics` token can only scrape `/metrics` (see [Metrics](metrics.md)) and signs in to nothing else. Rebuilding the projection keeps accounts and tokens.
