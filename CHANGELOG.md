# Changelog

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

Public source matches the deployed 0.8.0 driver. Site-specific voice automation,
private dashboards, credentials and backups are not part of this package.
