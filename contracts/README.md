# Public hosted-service contracts

See the [client and SDK guide](hosted-client-guide.md) for installation, credential boundaries, organization selection and runnable examples.

`hosted-integration-v2.openapi.json` is a generated, reviewed snapshot of the
public organization, delegated identity, access snapshot and connection API.
The adjacent SHA-256 file identifies the exact snapshot. It contains interface
schemas and security declarations, never the private hosted implementation,
configuration, database migrations or deployment values.

Principal contact metadata is optional; issuer and subject remain the identity.
No contact address needs to be fabricated for a non-human subject. Provisioning
metadata does not grant membership or native execution authority.

Do not edit this artifact as a second API authority. Service maintainers export
it from their mounted router/schema assembly and review the diff. Public client
builds consume this checked-in artifact without importing or checking out the
private service. Service addresses and integration registration are supplied by
the deployment and caller, rather than built into these schemas.

The Host connection distribution keeps its narrower connection-only contract;
this integration snapshot does not add organization-administration behavior to
the local Host launcher or bundle service implementations with it.

This snapshot is under development with the service-boundary migration. It does
not assert that every execution operation or a production endpoint has migrated.

For source-bound native tasks, see the [execution SDK guide](hosted-execution-guide.md).
