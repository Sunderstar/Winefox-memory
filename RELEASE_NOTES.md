# Public preview 0.1.1 — Incremental archive and lock recovery

Port of the Local Next v0.6.3–v0.6.4 archive/lock changes to the public v0.1 baseline. This is not a cumulative port of all private v0.6.x features.

- Publish validated archive deltas in a SQLite transaction instead of replacing the live database file. Retain ready staging results on lock contention and recover idempotently after a completed commit.
- Read archive rows under a short shared transaction; use an independent, stable per-turn in-memory view and the latest JSONL overlay. Warm-cache fallback is available on lock timeout.
- Retry BUSY/LOCKED every 0.5 s, with default foreground/publish lock-wait budgets of 3/30 s. Show total, imported and structured raw counts, Scene titles and pending publication status in the workbench.
- Add offline `diagnose`; keep `CHECK_v04.bat` as the launcher. Preserve empty-state initialization, synthetic few-shot, the public default model and numeric settings, prompt/schema fingerprint and all existing public tools.
- Tested with 40 offline engineering tests and a synthetic demo on Linux/Python 3.13.5, including real SQLite lock contention, cached-result publication, legacy staging, empty initialization and per-turn tool consistency. No live model API, Windows execution, or benchmark results in this release check.
- Upgrade only when all local writers are stopped; back up data and preserve staging. See the bilingual technical documents. MIT license is unchanged.

---

# Public preview 0.1

Based on the submitted Local Next v0.5 snapshot.

- Keep the existing runtime retrieval and archive implementation and actual numeric/model defaults.
- Replace the private archive P2 demonstration with a fictional, independently written example; clear all private Core metadata.
- Add explicit empty-state initialization, offline synthetic demo, bilingual instructions, privacy checklist and an offline GitHub Actions workflow.
- Exclude private runtime state, credentials, integrations/workspaces, old backups and compiled caches.
- No live API calls or public benchmark measurements in this release check. Existing experimental findings are not presented as public-build performance.
- License selection and review of the existing GitHub history remain maintainer tasks.
