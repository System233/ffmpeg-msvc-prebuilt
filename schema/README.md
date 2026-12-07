# Metadata contracts

| Contract | Version | Purpose |
|---|---|---|
| Release catalog JSON | 1 | Root discovery index and one authoritative shard per stable version or Master year. |
| Native package format | 1 | Native release package format: Static CLI, Shared Binary plus differential Debug. |

The historical archives are immutable and have no native package format or ABI. No intermediate native package formats were released. A native variant requires a full recipe identity (or historical ABI) and format 1; it must contain Binary plus Debug for Shared, Binary only for Static. Legacy Develop is recognized by its asset key, not an invented format number.

The catalog schema changes only for incompatible storage changes. Compatible additions do not require another version. Package format identifies the archive layout and qualification gate; bump only when a deployed format must no longer be reused. The license policy has its own independently tracked revision in internal audit evidence.

## Release catalog

`index.schema.json` validates root `index.json`; `shard.schema.json` validates `releases/<version>.json` and `master/<year>.json`. Root contains only shard discovery keys. A release and its asset records exist in one shard only. Stable shards contain explicit boolean `lts` (project release-family classification, not a statement of official upstream support duration or current support); snapshot shards use false. The project classifies 4.4, 5.1, 7.1 and 9.1 as LTS families; 4.4 and 9.1 are catalog policy choices, not assertions of a formal upstream designation. The release script applies this classification when creating a new shard; changing the classification policy does not alter ZIPs, digests, tags or ABIs.

New variants have a full SHA256 recipe_hash independent of the native vcpkg ABI.
Reuse requires the matching recipe and exact source pin. CI, test code and
orchestration files are not build recipes and do not enter this identity.
The optional abi field records the actual installed package ABI for older readers.
Historical abi and Master recipe_abi fields remain readable but cannot satisfy
recipe-based deduplication. Master recipe identity is compared before source
resolution; the actual upstream commit remains separately pinned.

Optional variant `note: "legacy-lgpl-licensing"` identifies the historical LGPL licensing notice. It applies only to historical LGPL variants, never on native ABI-qualified or GPL variants. The website resolves the note to localized text and the corresponding update-history section; it does not affect archive identity, digest or ABI reuse.

Every asset contains a required absolute HTTPS `url` for direct download. Publication and recovery obtain it from GitHub's public Release asset API (`browser_download_url`) after the final release tag is resolved. URL is delivery metadata, not part of the immutable batch hash or ABI. Consumers use it directly without composing a repository URL or tag.
