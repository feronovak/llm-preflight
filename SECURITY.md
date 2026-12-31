# Security policy

## Supported versions

Use the latest published release for fixes. Development builds may include
unreleased changes. A version pin in a workflow identifies the version it
runs and does not guarantee backports. If you use an older version, include
the exact version in a private report even if you cannot test an upgrade.

The CLI supports Python 3.10 or later on Linux and macOS. On Windows, use WSL.

## Reporting a vulnerability

Do not open a public issue for a suspected vulnerability or leaked credential.
Use this repository's
[private vulnerability reporting form](https://github.com/feronovak/llm-preflight/security/advisories/new).
Private reporting is enabled. You must sign in to GitHub to submit a report.

Include the affected version, reproduction steps, impact, and any suggested
mitigation. Do not include active API keys.

## Credential and data handling

- API keys belong in environment variables or an uncommitted
  `.env.production` file.
- The CLI does not execute `.env.production` as shell code.
- Catalog output removes custom request headers.
- Result artifacts redact every custom request-header value in the saved
  configuration. In the error saved for a failed request, header values, the
  API key, and the path segments and query values of a non-public `base_url`
  are masked only when they are eight characters or longer, as written or
  escaped with backslashes, `\uXXXX` or `%XX`. Shorter values and other
  encodings, such as base64 or HTML entities, are not masked.
- Provider error text, saved results, reports and MCP output mask the exact value
  of each `api_key_env` variable read for a request or catalog discovery (eight
  characters or more), and a bare `Bearer` token of 16 or more characters, so a
  key without a known prefix is not echoed back.
- Result files can contain prompts, provider errors, model metadata, and
  optionally full responses. Treat `results/` as potentially sensitive.
- Treat benchmark JSON as trusted input. It controls outbound HTTP(S)
  destinations, custom headers, prompts, and provider-specific request fields.
  Do not run configurations from untrusted sources without reviewing them.
- A replayed result chooses where your provider keys go: `--replay` runs the
  routes and `api_key_env` names the file records. It exits 2, before any env
  file is read or request is sent, when a `base_url` in the replayed models,
  `environments` or `aliases` is neither a public provider route nor a
  `base_url` in the config at an absolute `source_config_path` (a trailing `/`
  is ignored). A relative path, one that leads elsewhere when followed (such as
  a symbolic link) or a Windows network path is not read without the flag. A
  masked route is never sent to. It also exits 2 when a replayed model or
  discovery source would send a key variable to a route that neither the
  provider's defaults nor that config name together for the provider. An env
  file can redirect traffic
  (a proxy or certificate variable), so without the flag `--replay` loads one
  only from beside the config at a `source_config_path` that passes the same
  rule, or from `--env-file`, never from the result's own directory; that
  config's `env_file` names it, not the result's. A
  `source_config_path` that points at a file the sender also gave you vouches
  for its routes, key variables and env file. `--trust-result-routes` turns these checks off
  and makes the result file trusted input, like a config. Review a result from
  someone else before replaying it.
- An MCP live run reads its env file only to look up keys and puts none of its
  values in the process environment. A file that sets a proxy or certificate
  variable the server's process does not set is refused before anything is sent.
- Custom provider URLs must use HTTP or HTTPS, include a host, and may not
  embed credentials. The host must resolve to public addresses only, and the
  connection goes to an address that was checked; TLS still verifies the host
  name. With a proxy, the proxy resolves the name, so this check cannot bind
  what it connects to.
- One request attempt ends after 30 minutes, or `timeout_seconds` if longer, so
  an endpoint that sends its reply very slowly cannot hold a run open. Name
  resolution is not covered by this limit.
- `--audit-source` and `--change-plan` treat the inspected repository's Git
  configuration as untrusted. Git runs with its hooks, file-system monitor,
  filter drivers and object fetching disabled, also in submodules, and with
  variables that redirect it to another repository removed. Your global and
  system Git configuration still apply.
- Revoke and rotate a credential immediately if it is committed or included in
  logs. Removing it from Git history is not sufficient by itself.
