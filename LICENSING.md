# Licensing

Nodeglow is free and open source software. The whole repository — backend,
frontend, Rust agent, update sidecar, Python agents, ClickHouse
configuration, scripts and documentation — is licensed under the
**GNU Affero General Public License v3.0 only** (`AGPL-3.0-only`).

| Part of the repository | License | File |
|---|---|---|
| Everything in this repository, unless a file says otherwise | `AGPL-3.0-only` | [`LICENSE`](LICENSE) |
| Third-party components | Their respective licenses | [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) |

There is one edition and nothing to buy. High availability, the AI
features, single sign-on and multi-tenancy are licensed exactly like the rest
of Nodeglow.

## The license check in the code

Up to and including 2.0.0 these features needed a license key, and the code
on `main` still contains that check: without a key, high availability, the
AI features, single sign-on and a second tenant stay inactive, as they did in
2.0.0. The check is a leftover of the earlier model, not a license term,
and it is being removed (issue #151). This file will say so once that change
is merged.

## What the AGPL means for you

You may use, study, modify and redistribute Nodeglow under the terms of the
AGPL-3.0, for any purpose, including commercial use.

AGPL §13 applies: if you run a **modified** version of Nodeglow and let users
interact with it over a network, you must offer those users the Corresponding
Source of your modified version. Running an unmodified release, for yourself
or as a service for customers, needs nothing beyond keeping the license
notices intact. Handing copies to others (for example a prepared image or
appliance) is conveying under AGPL §6: you must offer the Corresponding Source
with them.

## Published images

Releases publish one backend image, `nodeglow-backend`, plus the frontend
and updater images (see [docs/INSTALL.md](docs/INSTALL.md#images)). The
2.0.0 name `nodeglow-backend-community` is an alias of the same backend image
through 2.x. Each image states its license, `AGPL-3.0-only`, in the
`org.opencontainers.image.licenses` label.

## Contributions

Contributions are accepted under the same license as the project
(AGPL-3.0-only, "inbound = outbound"). There is no contributor license
agreement. Instead, every commit carries a `Signed-off-by:` line, which
certifies the [Developer Certificate of Origin](https://developercertificate.org/):
that you wrote the change or otherwise have the right to submit it under the
project's license. CI checks the sign-off on every pull request. See
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## Earlier versions

- Versions of Nodeglow published **before** the first license file did not
  ship one. Except as noted below, those versions were not licensed to the
  public and remain "all rights reserved".
- The Rust agent crate (`agent/`) declared `license = "MIT"` in its
  `Cargo.toml` before the first license file. Agent versions published under
  MIT remain available under MIT; later versions are AGPL-3.0-only.
- Up to and including 2.0.0, Nodeglow was Open Core: the `ee/` directory
  (high availability, AI features, multi-tenancy, single sign-on) was under a
  draft, source-available "Nodeglow Enterprise License" and its features
  needed a license key. That code was written by the copyright holder, who
  relicensed it under AGPL-3.0-only for the releases after 2.0.0. The
  Enterprise License no longer applies to any part of the repository.

## Trademarks

The license covers copyright only. It does not grant any right to use the
name "Nodeglow" or its logos beyond what is needed to describe the origin of
the software.
