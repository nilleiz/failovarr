# 0.8.6 Dispatcharr 0.35 support gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P806-01 | Channel Group order (`sort_order`, Dispatcharr 0.35) and the radio classification (`is_radio`, Dispatcharr 0.32) of Streams, Channels and Channel Overrides must reach the Follower. | Add these columns to their domains only when the local Dispatcharr model defines them. | Domain unit tests; synthetic-cluster graph scenario on an image that defines the columns. | implemented; CI pending |
| P806-02 | Main and Follower may run different Dispatcharr versions. | A Follower keeps its local value (or the model default for a new row) when the bundle lacks an optional column, and ignores an optional column its own model lacks. All other schema differences remain errors. | Domain unit tests for both directions and for unknown columns. | implemented; CI pending |
| P806-03 | A slow host must not prevent replication from starting after a container start. | Keep a Setup Assistant helper that is still booting across autostart attempts instead of terminating it after each eight-second health wait; replace it only after a 120-second grace period. | Service unit tests; operator observation of a Cold Standby start. | implemented; CI pending |
| P806-04 | A failed autostart must name its cause without exposing settings. | Log the last exception type and state that replication is not running. | Autostart unit test. | implemented; CI pending |
| P806-05 | New `proxy_settings` and `stream_settings` members of Dispatcharr 0.35 replicate unchanged. | No code change: Settings values are opaque JSON, and Dispatcharr fills missing members when it reads them. | Source review of Dispatcharr v0.34.1 and v0.35.1. | verified by review |

# Dispatcharr release compatibility watch

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| COMPAT-001 | A new stable Dispatcharr release is checked against Failovarr automatically without changing the pinned CI baseline. | Scheduled/manual `dispatcharr-compat.yml` resolves the latest stable release, skips already-checked releases (one issue per release), substitutes the candidate image digest in the runner checkout only, runs the synthetic cluster and storage suites, and records the verdict as a closed (compatible) or open (incompatible) issue. | First scheduled or manual run; workflow review. | implemented; CI pending |
| COMPAT-002 | The synthetic cluster fixtures must run on Dispatcharr v0.34.0, whose `OutputProfile.save()` rejects a new row with an explicit primary key (found by the first compatibility run). | Create fixed-ID OutputProfile fixtures with the existing `upsert_without_signals` helper (`bulk_create`, the same path the plugin import uses). Plugin code is unaffected. | Cluster suite on the pinned image in this PR; then a forced `dispatcharr-compat` run for v0.34.0. | implemented; CI pending |

# Follower relation identity repair

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| REL-01 | Channel-group/account relations with equal endpoints reconcile despite different node-local row IDs. | Reuse surrogate-ID reconciliation for this unreferenced leaf relation. | Authorized acceptance: 14 conflicts before, zero after; transactional import and persisted sequence verified. Public CI pending. | implemented; acceptance verified |
| REL-02 | Cold-standby startup must report a blocked import accurately. | Log success only for applied results and log blocked result status and reason. | Static review; public CI pending. | implemented; CI pending |

# 0.8.5 Dispatcharr user import gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P805-01 | A verified bundle can carry Dispatcharr users without exposing password hashes, API keys or custom properties in previews, logs or plaintext bundle fields. | Add a version-3 signed bundle with an AES-GCM encrypted user snapshot keyed from the cluster secret; validate before use and retain format-1/2 compatibility. | Encryption round-trip, wrong-key, ciphertext-tampering and invalid-object tests; preview/log redaction checks. | implemented; CI pending |
| P805-02 | A Follower can persistently select Main users and set each selected user's active state to follow Main, active or inactive. | Store follower-local per-username selection and active-state overrides; default new Main users to selected and active state to follow Main. | Settings/API/UI coverage for all-users default, individual exclusions, status overrides and newly added Main users. | implemented; CI pending |
| P805-03 | Selected users reconcile by username while preserving local primary keys and relationships; excluded and follower-only users remain unchanged and never block an import. | Validate the complete user graph and dependencies before mutation, then upsert selected accounts in the import transaction; never delete accounts. | Create/update, credentials, profile/group/permission relations, local-ID preservation, exclusion, local-only-admin regression and rollback tests. | implemented; CI pending |
| P805-04 | Legacy client-identity rules migrate to user import selection without preserving the identity comparison that rejects follower-only accounts. | Convert legacy `*` to all users selected and a legacy username list to exactly those selections; remove the global mismatch gate. | Migration tests for wildcard/list/empty values and regression for a follower-only `admin`. | implemented; CI pending |
| P805-05 | User changes are skipped for bundle formats 1 and 2, while malformed or incompatible format-3 user graphs fail before any data or user changes. | Accept formats 1 and 2 unchanged without users; require an encrypted user section in format 3 and reject invalid user payloads transactionally with an actionable error. | Format compatibility, legacy no-user-data, schema/dependency failure and no-partial-import tests. | implemented; CI pending |

# 0.8.4 SFTP pointer recovery gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P804-01 | A missing SFTP `latest.json` pointer with no completed bundles is an expected empty-storage state, not a replication failure. | Return a sanitized successful missing result from the SFTP helper and translate it to `FileNotFoundError` in the store adapter. | Package and synthetic-storage empty-path regressions. | implemented; CI pending |
| P804-02 | A Follower must safely recover a completed Main bundle when SFTP pointer publication was interrupted after immutable bundle publication. | On a missing pointer or missing pointer target, select the lexicographically newest completed immutable bundle; normal signature, cluster and replay checks remain unchanged. | Package fallback tests and synthetic-storage orphan-pointer scenario. | implemented; CI pending |
| P804-03 | Main must never report an SFTP export as successful unless the published pointer resolves to the exact envelope it wrote. | Read back `latest.json` and its referenced bundle after pointer publication and compare the complete envelope before returning success. | Package write read-back and mismatch regressions plus synthetic storage round trip. | implemented; CI pending |

# 0.8.3 M3U Hash Key parity gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P803-01 | A Follower must use Main's effective M3U Hash Key globally, regardless of its selected import scope. | Extract the exact signed `stream_settings.value.m3u_hash_key` string from every verified Main bundle and compare it byte-for-byte with the Follower setting before every preview, import, initialization, automatic apply and handoff path. | Engine parity and all-import-path regression tests. | implemented; CI pending |
| P803-02 | A mismatch must never silently alter Follower data or settings. | Return an actionable `m3u_hash_key_mismatch` conflict containing the signed Main and local Follower values plus the bundle payload hash; automatic paths remain blocked. | Setup/API and background-path tests. | implemented; CI pending |
| P803-03 | An operator can deliberately adopt only the trusted Main value and continue the exact requested import. | Bind confirmation to the verified payload hash; server-side code rereads the bundle, preserves every other `stream_settings` member, invalidates and verifies the CoreSettings cache, then imports only the same bundle. | Adoption, stale-confirmation and persistence tests. | implemented; CI pending |
| P803-04 | Failovarr must not hardcode a currently selected Dispatcharr hash-key combination or trigger a destructive rehash race. | Treat the signed Main string as opaque, including empty and future values; an unset member of an existing Main Settings group uses Dispatcharr's effective empty default. Do not queue Dispatcharr's stream-rehash task, because a replicated stream scope already imports Main's stream hashes. | Future-token, empty/default-value, no-rehash and stream-identity regressions. | implemented; CI pending |

# 0.8.2 Follower import provenance gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P802-01 | A Follower status must distinguish when it imported data locally from when Main exported the imported bundle. | Persist the signed bundle `created_at` only after a successful normal, forced or initializing import alongside the local `last_import_at`; expose both values through status actions. | Engine import-state and status API tests. | implemented; CI pending |
| P802-02 | Operators must see the two timestamps unambiguously in the Setup Assistant. | Render separate “Imported at” and “Bundle exported at” status metrics, retaining an explicit unavailable state for imports predating this feature. | Setup Assistant rendering contract and synthetic-cluster status assertion. | implemented; CI pending |
| P802-03 | Bundle provenance timestamps remain trustworthy and do not alter replication semantics. | Validate signed ISO-8601 `created_at` values during envelope verification; preserve existing sequences, scope, planner and data graph behavior. | Bundle validation and full qualification tests. | implemented; CI pending |

# 0.8.1 Follower force-reapply gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P801-01 | A passive Follower can repair local drift by deliberately reapplying its current verified Main bundle. | Accept force-reapply only for the exact applied sequence, payload hash and Follower scope; preserve transactional planning, user-import and local-protection rules. | Package tests and synthetic-cluster drift-repair scenario. | implemented; CI pending |
| P801-02 | Force-reapply must not weaken replay or active/passive safety. | Reject older, changed, incompatible or untrusted bundles and authoritative nodes; do not process Handoff, promotion, VIP or cold-standby effects during a reapply. | Engine safety and Handoff regression tests. | implemented; CI pending |
| P801-03 | Operators can invoke force-reapply intentionally without making normal replay an error-prone workflow. | Show a confirmed Setup Assistant control only for a current Follower bundle and provide an explicitly confirmed native plugin action. | Setup Assistant and plugin-action coverage. | implemented; CI pending |

# 0.8.0 Stream lifecycle replication gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P800-01 | A Follower must receive the authoritative availability lifecycle for every replicated stream and channel-group/account relation. | Version-2 bundles include signed `is_stale` and `last_seen` fields for `streams` and `channel_group_m3u_accounts`; planner updates those fields transactionally without changing their identities. | Package tests and synthetic cluster lifecycle convergence scenario. | implemented; CI pending |
| P800-02 | An upgraded Follower must never silently treat a legacy bundle as a complete lifecycle snapshot. | Accept bundle formats 1 and 2 at envelope verification; reject format 1 with a selected lifecycle domain with an actionable Main re-export message. | Bundle-format and engine compatibility tests. | implemented; CI pending |
| P800-03 | Lifecycle values in a signed bundle must be type-safe and tamper-evident. | Validate `is_stale` as Boolean and `last_seen` as ISO-8601 timestamps before planning; retain normal payload-hash and HMAC verification. | Domain schema and bundle tampering tests. | implemented; CI pending |
| P800-04 | Lifecycle replication must not introduce local runtime state into the active/passive data contract. | Continue excluding viewer counts, stream statistics, local files, caches and automatic timestamps. | Export-schema regression tests and public documentation review. | implemented; CI pending |

# 0.7.1 ChannelStream reconciliation gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P701-01 | A recreated ChannelStream join row must be matched by its channel-and-stream identity rather than by its local surrogate ID. | Reconcile only `channel_streams` to local IDs before normal planning; leave all other domain identities strict. | Planner and synthetic-cluster recreation scenario. | implemented; CI pending |
| P701-02 | A Follower can explicitly mirror Main stream assignments without enabling deletion for every replicated domain. | Add follower-local `mirror_channel_stream_assignments`; it authorizes deletes only for absent ChannelStream relations. | Configuration/UI coverage and synthetic-cluster mirror scenario. | implemented; CI pending |
| P701-03 | Existing 0.7.0 bundles and configuration profiles remain compatible. | Keep bundle/profile schemas unchanged; retain initializer ID replacement semantics. | Package and synthetic-cluster qualification on a 0.7.1 candidate. | implemented; CI pending |
| P701-04 | Every approved public change has an auditable Draft-PR and operator-gated CI lifecycle. | Record the mandatory branch, push, Draft-PR, CI-review, fix-plan and full-qualification sequence in public agent guidance. | Public instruction review and the 0.7.1 Draft-PR lifecycle. | implemented; CI pending |
| P701-05 | A verified tagged pre-release can become stable without changing its assets or tag. | The release workflow verifies the existing pre-release and promotes it in place only after the explicit stable request. | Release-workflow contract coverage and operator-approved promotion after lab acceptance. | implemented; CI pending |
| P701-06 | Canonical Wiki pages can be published without a repository secret or a failing Actions workflow. | Replace the unusable GitHub-token workflow with an idempotent maintainer-run publisher that uses the existing local GitHub CLI login and preserves unmanaged Wiki pages. | Static publisher contract and operator-confirmed public Wiki synchronization. | implemented; CI pending |
| P701-07 | A clean Git checkout is accepted by the local Wiki publisher. | Handle Git's empty `status --porcelain` output before checking for local modifications. | Publisher contract regression and operator-confirmed Wiki synchronization. | implemented; CI pending |
| P701-08 | Published Wiki navigation opens rendered Wiki pages rather than raw Markdown files. | Use extension-free Wiki slugs for internal links and a GitHub blob URL for the repository feature catalogue; reject relative Markdown-file links in the contract test. | Wiki-link contract and operator-confirmed rendered navigation. | implemented; CI pending |

# 0.7.0 public product extraction gate

| ID | Requirement | Implementation | Acceptance evidence | Status |
| --- | --- | --- | --- | --- |
| P700-01 | Public product repository contains no private history, production data or host details. | Clean repository root with a public allowlist; private lab remains separate. | Boundary scan and PR review. The initial contract run exposed only a validator self-match, not an actual leak. | implemented; CI correction in progress |
| P700-02 | Product is named Failovarr and is visibly WIP/vibe-coded. | Rename package, manifest, logs, assets, docs and release naming; add public notices. | Manifest and documentation contract. | implemented; pending CI |
| P700-03 | Existing 0.6.17 installations can migrate safely. | Accept legacy profile format, preserve the legacy configuration file and its owner/group during an atomic node-local migration, retain old state path, block concurrent plugin identities. | Unit and synthetic root-installer/dispatch-worker migration tests plus operator migration acceptance. | implemented; CI and operator migration pending |
| P700-04 | Public repo supports future Dispatcharr registry submission. | MIT, manifest URLs, logo, community files and registry-readiness checklist. | Static contract and public review. | implemented; CI pending |
| P700-05 | Public docs include feature status, Wiki sources, Getting Started and security/contribution guidance. | Add feature catalogue, public Wiki sources and community files. | Repository contract. | implemented; CI pending |
| P700-06 | CI selects only affected suites and release candidates fully qualify once per unchanged tree. | Unit-tested change classifier, stable aggregate check, one explicit final-PR full run, and tree-verified release evidence reuse after squash merge. | Classifier and release-evidence unit tests; one full CI run for this CI-contract change. | implemented; CI pending |
| P700-08 | An unreleased public Draft-PR retains its planned candidate version across CI-only corrections. | State the rule in public agent guidance and retain `0.7.0` for this correction. | Documentation review and CI evidence preceding the `v0.7.0` pre-release. | implemented and verified |
| P700-09 | A root-triggered plugin discovery must not make migrated node-local configuration unreadable by Dispatcharr. | Carry ownership from the legacy file (or existing Failovarr file) into the atomic replacement; cover the actual root-installer then dispatch-worker path. | Package ownership regression and synthetic cluster migration probe; operator re-runs non-destructive lab upgrade. | implemented; CI and operator migration pending |
| P700-10 | A green release workflow must publish a tagged pre-release with verified assets, or fail without claiming success. | Address the draft release by release ID, recognize GitHub's uniquely titled `untagged-*` state, serialize publication, upload through GitHub's supplied upload URL, verify a staged asset before replacing its final name, assign the tag only while publishing, and verify draft/prerelease/tag/asset/digest/download state. | Green `v0.7.0` release workflow and verified public ZIP/SHA-256 assets. | implemented and verified |
| P700-07 | The existing workspace becomes a private human/AI laboratory with the public product as submodule. | Rename private remote; replace duplicate product tree with `product/failovarr`; retarget lab scripts/docs. | Operator-approved migration review after public PR. | deferred until public qualification and operator migration acceptance |
