## [4.6.0] - 2026-12-28

### Changed
- `scripts/weave_connector.py`: a person's card now starts with who they are to you, their family and how to reach them. Links come last, and links that a lookup tool only guessed are marked as such.
- The lookup tools' notes about their own work are no longer on the cards. Facts that only sound like them, such as `project_status`, now are.
- Search looks only at what a card shows, so it no longer finds people by facts that are out of date. It now finds them by their relations and addresses too.

### Added
- Cards have emails, phones, addresses, jobs, dates and pets from the address book tables, where a database has them.
- There are three new options: `skip`, `skip_tags` and `leave_out_facts`. The connector now refuses an option it doesn't know.
- Birthdays have the month in words, so "whose birthday is in June" finds them.
- `health` says how many cards have no details and how many people the options leave out. `describe` suggests to Chronicle that these records are cards.
- `references/people-connector.md` has the order of a card and all options.

Record ids stay the same.

## [4.5.1] - 2026-12-27

### Changed
- Examples in the notes, comments and tests are made up.
- Scripts find the Hermes folder from `HERMES_HOME`, or `~/.hermes/profiles/indigo` when it isn't set. No path is fixed to one machine.
- `clean_job_junk.py` and `clean_org_junk.py` read the values to leave alone from `WEAVE_KEEP_JOB_VALUES` and `WEAVE_HOLD_BACK_ORGS` instead of a list in the code.

### Removed
- Old notes about retired tools, an old run log and the built copy of the retired visualizer.

## [4.5.0] - 2026-12-27

### Added
- `scripts/weave_connector.py`: read Weave's people from any agent, with or without Hermes. It looks up, searches and lists people with their details, current facts, preferences and relationships, as JSON from a shell command or through Chronicle's connector interface (version 1). It opens the database read-only and uses only the standard library. Point it at a database with `--options '{"db": "..."}'` or `WEAVE_DB`.
- `tests/test_weave_connector.py`, on made-up people. CI also runs Chronicle's shared connector test against it. Weave itself still doesn't need Chronicle.

### Removed
- Seven one-time repair scripts. They had done their work and nothing calls them.

## [4.4.0] - 2026-09-16

### Added
- `--format=concise|detailed` support for `weave.query` — concise mode (default) returns name, org, relationship category for ~70% token savings during sift/scout identity disambiguation queries

## [3.3.1] - 2026-04-26

### Removed
- Ad-hoc migration scratch scripts: `scripts/weave_enrich.py` (hardcoded UUIDs with literal `enrichments={}`), `scripts/weave_upsert.py` (mock with `try: import ladybugdb`), `scripts/weave_upsert_batch.py` (hardcoded single-contact record). Git history is the archive.
- References to nonexistent `scripts/weave_sync_inbound.py` and `scripts/weave_sync_outbound.py` from SKILL.md. The actual implementation is `scripts/google_sync.py`, which runs inbound + outbound passes in a single invocation; SKILL.md cron table and Google Contacts sync section updated accordingly.

## [2.6.0] - 2026-04-12

### Added
- Google Contacts sync: inbound sync procedure, OAuth scope requirements, known pitfalls (false duplicate prevention, scope expansion, phone hygiene, bulk import)
- Write-back rule: requires config flag AND explicit per-sync user approval
- Clay/Mesh MCP integration note: old Clay REST API deprecated, current path is Mesh MCP via Smithery

### Changed
- Optional skill cooperation updated with Clay MCP entry

## [2026-04-04] Spec Compliance Update

### Changes
- Added missing SKILL.md sections per ocas-skill-authoring-rules.md
- Updated skill.json with required metadata fields
- Ensured all storage layouts and journal paths are properly declared
- Aligned ontology and background task declarations with spec-ocas-ontology.md

### Validation
- ✓ All required SKILL.md sections present
- ✓ All skill.json fields complete
- ✓ Storage layout properly declared
- ✓ Journal output paths configured
- ✓ Version: 2.4.0 → 2.4.1

# Changelog

## [2.5.1] - 2026-04-08

### Storage Architecture Update

- Replaced $OCAS_DATA_ROOT variable with platform-native {agent_root}/commons/ convention
- Replaced intake directory pattern with journal payload convention
- Added errors/ as universal storage root alongside journals/
- Inter-skill communication now flows through typed journal payload fields
- No invented environment variables — skills ask the agent for its root directory


## [2.5.0] - 2026-04-08

### Multi-Platform Compatibility Migration

- Adopted agentskills.io open standard for skill packaging
- Replaced skill.json with YAML frontmatter in SKILL.md
- Replaced hardcoded ~/openclaw/ paths with {agent_root}/commons/ for platform portability
- Abstracted cron/heartbeat registration to declarative metadata pattern
- Added metadata.hermes and metadata.openclaw extension points
- Compatible with both OpenClaw and Hermes Agent


## [2.4.0] - 2026-04-02

### Added
- Structured entity observations in journal payloads (`entities_observed`, `relationships_observed`, `preferences_observed`)
- `user_relevance` tagging on journal observations and optional signal emission (default `user` for social graph entities)
- Chronicle journal cooperation in skill cooperation section

## 2.3.2

- Add skill_type field to skill.json for spec compliance
- Complete required SKILL.md sections per ocas-skill-authoring-rules.md
