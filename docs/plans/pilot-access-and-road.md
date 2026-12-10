# Pilot access and Turkey–Europe road freight

## Pilot approval and deployment inputs

The local demo is an isolated synthetic workflow. A pilot deployment needs a named identity provider or an explicit decision to operate password accounts, a database owner for migrations and a separate restricted runtime role. The pilot controller supplies its legal details, processing and transfer grounds, retention schedule, incident contacts and backup destination. Record these values in the pilot's private configuration.

1. Bind authenticated users to a company and roles on the server. Use the verified company for all business reads and writes. Quote users can review customer-facing prices. Operators can inspect carrier economics and prepare drafts. Rate administrators can maintain tenant rates. Require a user session for parsing that can send data to a provider, even when the user has no rate-administration role.
2. Apply PostgreSQL row-level policies to tenant data and isolate each transaction with a verified tenant. Test with the restricted application role on an actual PostgreSQL instance. Include missing context, reused connections, cross-tenant reads and writes, tenant aliases and common reference data.
3. Supply secrets through the backend environment or the pilot's secret store. Log the route template, duration, status and generated request identifier. Exercise backup and restore against isolated databases and record the result before real pilot use.
4. Complete the [data inventory](../pilot-data-map.md) and [Turkish notice draft](../pilot-aydinlatma-taslagi.md) with the controller. Run a mock request for access and erasure against synthetic data.

## Road workflow

1. Capture Turkey–Europe origin and destination, direction, readiness date, goods description, vehicle and load measurements. Keep FTL and LTL distinct from the ocean container form. Validate before producing a carrier inquiry.
2. Generate a carrier RFQ draft for manual review. Show quantities and units explicitly. Use separate road examples for a complete vehicle and a partial load.
3. Apply the owner-selected tariff basis to actual carrier-provided terms. A vehicle rate, a pallet or weight tier, and a loading-metre tariff require different inputs. Any minimum, bracket boundary or conversion factor must come from the selected tariff. Until that basis is confirmed the operator can request priced carrier offers.
4. Check one hand-calculated FTL and LTL quotation against the selected tariffs and test missing units, unsupported lanes and tier boundaries. The ocean pricing entry point and its existing rates have separate regression coverage.
