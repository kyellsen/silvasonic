# Frozen station reports

Each `report_<version>_full.json` and `report_<version>_least.json` is a report as a station of that version sends it: the full one, and the least one that leaves out every field with a default that day. `tests/integration/test_station_versions.py` posts every one of them to the server, because the server takes the report of every station version before its own (ADR-0047 §4).

- **Never change a file here, and never remove one.** A report that no longer passes means the server would refuse every station of that version.
- A station version that changes the report adds its own pair, and adds both names to `KNOWN` in the test: the list only grows, so a removed pair turns the test red.
