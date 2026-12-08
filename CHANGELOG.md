# Changelog

## 0.8.1 — 2026-12-09

- Optional Russian read-only modules: paired-user counts/own role, receiver, controller and Pro capability inspection.
- Manual bounded allowlisted PAIRINGS/T4 GET/INFO over the existing session; no new socket or parameter writes.
- Gate commands, moving state and stale/offline sessions take priority over diagnostic reads.
- Scoped persistent unsupported-T4 cache, no repeated rejected probes; module toggles cause no reconnect/read.
- Four diagnostic reports, bounded event journal and allowlisted HA diagnostic download.
- Existing commands, entity identities, connection/account/action options and consumers preserved.
- 67 offline tests; live PAIRINGS success and T4 rejection without losing ordinary gate connectivity.
- OAuth/NHK authorization unchanged; cold-start cloud dependency documented, no offline-start guarantee.

## 0.8.0 — 2026-12-08

- Persistent NHK connection with one reader, correlated replies and unsolicited event delivery.
- Existing cover/actions/switch/tracker identities and configured consumers retained.
- 60-second idle control poll; 5-second moving fallback when state events are stale.
- Eighteen read-only diagnostics; missing controller values remain unknown.
- Diagnostic context cannot masquerade as fresh position; stopped is not closed.
- No automatic replay of a CHANGE after an ambiguous acknowledgement failure.
- XML boolean obstruction remains compatible with the legacy 0/1 contract.
- MIT attribution for transport/framing components from Jordi-14/homeassistant_nice v0.9.0.
- 35 offline regression tests. No Pro-parameter writes or guessed position percentages.

Public source matches the deployed 0.8.1 driver. Site-specific voice automation,
private dashboards, credentials and backups are not part of this package.
