# Providers

The worker pins every definition to the provider versions in the configuration file. It downloads each provider once into a provider cache, and Terraform writes each definition's lock file from that cache, so every definition in a deployment runs the same provider builds. No definition needs its own `.terraform.lock.hcl` in source control, and `terraform init` never asks a registry which version to use.

## The flow

```mermaid
flowchart TD
    config["providers: in the config file<br/>source + exact version"]

    subgraph once["Once per run (prep_providers)"]
        check{"package and version json<br/>in the provider cache?"}
        mirror["terraform providers mirror<br/>downloads the missing providers into the cache"]
        pins["pinned-providers/ in the working directory<br/>a link to each pinned package"]
    end

    subgraph each["For each definition (in parallel)"]
        copy["copy files, render templates"]
        workertf["write worker_generated_terraform.tf<br/>provider blocks + required_providers"]
        get["terraform get<br/>fetches modules"]
        lock["terraform providers lock -fs-mirror=pinned-providers/<br/>writes .terraform.lock.hcl"]
        init["terraform init -plugin-dir=provider cache<br/>-lockfile=readonly with --strict-locking"]
    end

    config --> check
    check -- no --> mirror --> pins
    check -- yes --> pins
    pins --> copy --> workertf --> get --> lock --> init
```

Preparation (copy through lock) runs up to `parallel_options.max_preparation_workers` definitions at once, and init up to `parallel_options.max_init_workers`.

## Configuring providers

Providers are configured under `providers` in the config file (see [Configuration](configuration.md#providers)). The `version` must be one exact version with all three parts, such as `5.31.0`, not a constraint. It is the version every definition gets, so a constraint like `>= 5.0`, or a partial version like `5.31`, stops the run before anything is downloaded.

A definition's own modules can still carry constraints such as `version = ">= 5.0"` in `required_providers`. Terraform checks the pinned version against them when it writes the lock file.

## The provider cache

The provider cache is `--provider-cache` (`WORKER_PROVIDER_CACHE`), or `terraform-plugins` in the working directory when that is not set. It uses Terraform's packed mirror layout:

```
<provider cache>/registry.terraform.io/hashicorp/aws/
    5.31.0.json
    index.json
    terraform-provider-aws_5.31.0_linux_amd64.zip
```

A provider counts as cached when both its package for this platform and its `<version>.json` exist. At the start of a run the worker writes a configuration requiring only the providers that are not cached, and runs `terraform providers mirror` on it. Cached providers are never downloaded again, so a cache kept between runs (for example on a shared volume) makes this step a no-op. The worker does not coordinate two workers mirroring into the same cache at the same moment.

## The pinned mirror

A provider cache that is kept between runs collects old versions. To make sure Terraform can only pick the configured versions, the worker builds `pinned-providers/` in the working directory: a link to each configured provider's package at its pinned version, in the same layout. A pinned package that is missing from the cache stops the run before any definition is prepared.

## Generated provider configuration

`worker_generated_terraform.tf` gets two things from `providers`:

- **`provider` blocks.** If the definition's own `.tf` files declare `required_providers`, the worker writes a `provider` block (plus one per alias) for each configured provider whose name matches one of them. If they declare none, it writes blocks for every configured provider.
- **`required_providers`.** Written only when the definition declares none of its own, and then for every configured provider, with the pinned version.

These are decided before `terraform get`, from the definition's own files only.

## Lock files

When `providers` is configured, after `terraform get` the worker deletes any lock file the definition brought with it, then runs `terraform providers lock -fs-mirror=<pinned-providers> -platform=<os>_<arch>` in the definition. Terraform reads the configuration the way `terraform init` will: the root module and every module it loads, provider local names, and providers it infers from resource types. It locks each provider it needs at the version found in the pinned mirror. In a definition that declares its own `required_providers`, configured providers it does not use stay out of its lock file. A definition that declares none gets `required_providers` for every configured provider (see above), so all of them are locked.

To hash a provider, `terraform providers lock` unpacks its package into a temporary directory, which it removes afterwards.

The lock file records the `h1:` checksums of the cached packages for the current platform.

When Terraform cannot lock a provider, preparation fails for that definition with Terraform's error. The usual causes:

| Terraform says | Cause |
| --- | --- |
| `no available releases match the given constraints` for a provider | The definition uses a provider that is not configured under `providers`, or a module's version constraint excludes the pinned version. |
| `Module not installed` | `terraform get` did not fetch a module; check the module source. |

## Init

`terraform init` runs with `-plugin-dir=<provider cache>`, so it installs only from the cache and never contacts a registry. With `--strict-locking` (the default) it also passes `-lockfile=readonly`: init fails instead of changing the lock file, so a definition can only run the locked versions. The worker sets `TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE=1` for `terraform get`, `providers lock`, `init`, `plan` and `apply`.
