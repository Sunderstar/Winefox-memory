# Privacy and publication checklist

This archive was assembled from an explicit source-file allowlist, not by deleting selected files from the private project. The original upload was left unchanged.

Excluded: all runtime `data/`, personal history/diary/Core/persona, Core directory metadata and source hashes, original archive few-shot and private source map, API and bridge credentials, private integrations and workspaces, logs, backups, old model-input exports, and compiled caches. The bundled Core metadata dictionary is empty; the archive few-shot and offline demonstration were written as fictional examples. The existing numeric runtime configuration was copied separately without user content.

The runtime will create local state after initialization. The repository's `.gitignore` excludes `data/`, `.env`, databases, logs, JSONL, caches and exported private previews. Ignore rules are not a security boundary and cannot protect files already tracked by Git. Never commit actual histories or credentials, including to issue reports. Before each public commit, inspect the staged file list and contents.

Source files and prompts were checked against the provided private source for literal secrets, Core hashes and long verbatim text overlap. Such checks reduce accidental disclosure risk but are not a proof of absence of every possible personal reference. The maintainer should perform a final manual review before public release, especially of prompt examples and third-party notices.

This software stores local state in ordinary files/SQLite; it does not encrypt it. Real chat, recall and archive send dialogue/context to the official configured DeepSeek service after local approval. No API call is required for initialization, local inspection, the offline demo or mocked tests. The workbench is intended for trusted local single-user use only.

If a previous public commit contains a credential, rotate it. Removing a file in a new commit does not remove it from earlier commits, forks or caches. Review the old repository history independently; it was not audited in this packaging run.
