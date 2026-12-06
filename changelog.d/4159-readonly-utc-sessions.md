- Discovery note/screen/nightly/attribution and the backup verification copy now open read-only connections pinned to UTC (#4159).
### Fixed
- Read-only discovery and backup connections no longer read TIMESTAMPTZ values in the shell's time zone; a guard test fails on any new unconfigured read-only store connect.
