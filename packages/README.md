# Standalone execution distributions

For hosted organization enrollment and SDK use, see the [public client guide](../contracts/hosted-client-guide.md).

All sources live in this public repository. These distributions do not require a
hosted service repository to build or install:

| Distribution | Owns | Depends on |
| --- | --- | --- |
| `omnigent-protocol` | Shared wire values and HTTP client utilities | Public Python dependencies |
| `omnigent-client` | HTTP/SSE SDK | `omnigent-protocol` |
| `omnigent-runtime` | Local Host, Runner and harness mechanisms | Protocol and client SDK |
| `omnigent-host-client` | Machine claim, saved connection and foreground reconnect CLI | Runtime |
| `omnigent` | Complete single-tenant product, including server and persistence | Protocol, runtime and SDKs |

`modules.json` assigns each Python source file to one component. The complete
product excludes files owned by the standalone components. `assets.json` lists
local execution assets. Building a wheel from an old build directory cannot retain
removed modules. These manifests do not prove execution coverage; installed
artifact checks and a native launch are required before a client release.

Build with the existing standalone-package entrypoint; it includes the canonical
license files and stages self-contained sources for source distributions:

```sh
python scripts/build_subpackages.py omnigent-protocol omnigent-runtime omnigent-client omnigent-host-client --out-dir dist
```

Install reviewed wheels from a release directory or package index. End users need
neither a source checkout nor server installation. The service URL is explicit:

```sh
omnigent-host connect --server https://service.example.test
```

Enter the one-time code at the hidden prompt. Before any request, the client saves
a private claim attempt. If the reply or local credential write fails, reuse the
printed attempt ID:

```sh
omnigent-host connect --server https://service.example.test --claim-attempt <attempt-uuid>
omnigent-host connect --server https://service.example.test --connection <connection-uuid>
```

After credential publication, the attempt retains only its service and connection
reference; consumed claim and recovery secrets are removed. Reusing that completed
attempt resumes locally without another claim request. Existing state directories
must be private (0700).

The default state directory is `~/.omnigent/host-connections`; repository placement
is separately controlled with `--workspace-root`. Connection credentials cannot
serve as user or tenant administration credentials. `omnigent-host capabilities`
reports the installed launcher contract without contacting a server.

The HTTP SDK's optional `LocalServer` helper needs the complete `omnigent` product;
ordinary remote SDK use and machine connection do not install that server.

## Upstream layering and upgrade checks

See the [upstream delta and ownership record](upstream-layering.md) for the two
baselines, exact touched source seams, and the later-upgrade review procedure.

Independent distribution ownership preserves upstream module paths. For example,
`omnigent.server.schemas` is a wire-data module owned by the protocol distribution;
that does not include the cloud application, routes, authentication, or database
implementation. Abstract store interfaces and pure request-context helpers needed
by local execution are similarly distinct from concrete storage implementations.
The exact shared exceptions are reviewed in `client_contract_modules.json`.
Product Gadget services, account cleanup, policy composition and CLI server creation
remain product-owned; remote SDK recovery and Host exit reporting use generated
pure constants/helpers rather than loading those implementations.

Keep additions in `packages/host-client`, distribution manifests, and contract
export tooling. Do not relocate upstream runtime, schema, or harness trees merely
to rename their namespaces. The small source seams have these responsibilities:

| Seam | Reason | Upgrade verification |
| --- | --- | --- |
| Lazy package exports and type-only imports | Reading shared types must not initialize cloud services | SDK-only and installed Host/Runner import checks; original exports remain available in the full product |
| Shared workspace context and local host paths | One context identity and local path implementation without SQL/server initialization | Context identity and existing lifecycle tests |
| Runtime gateway observation callback | Runtime observes capabilities without importing cloud route composition | Existing routing tests and full-product registration |
| Generated small protocol helpers | Client validators retain original semantics without loading database/auth implementations | `python scripts/export_client_protocol.py --check` and boundary tests |

The helper exporter reads the existing definitions; generated files must not be
edited as another authority. Upstream changes must either regenerate compatible
exports or fail the check when they acquire service dependencies. This does not
replace installed-artifact execution checks. Preserve the pinned upstream baseline
and its license/notice files; upgrading upstream is a separate operation.
