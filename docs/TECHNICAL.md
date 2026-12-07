# WineFox Memory — Technical documentation

[Project overview](../README.md) · [简体中文](TECHNICAL.zh-CN.md)

This document describes the runnable **Public v0.1** release, extracted from Local Next v0.5. It complements the project homepage with configuration, implementation details and operational constraints. All defaults below are from the released source and configuration files, not the settings of the old Cand/Episode architecture.

## 1. Model and API configuration

Copy `.env.example` to `.env` in the project root:

```ini
API_KEY=YOUR_DEEPSEEK_API_KEY
BASE_URL=https://api.deepseek.com
TIMEOUT=120
```

The public build explicitly accepts the official DeepSeek Chat Completions endpoint (`https://api.deepseek.com/chat/completions`). It does not currently provide a generic provider adapter. The API key is required only for real model calls; initialization, browsing, preview, demo and mocked tests can run offline.

| Stage | Actual model identifier | Thinking mode | Maximum output tokens per request |
| --- | --- | --- | ---: |
| Conversational agent | `deepseek-flash` | enabled / high | 90000 |
| PLAN (query planning) | `deepseek-v4-pro` | disabled | 1536 |
| S2 (candidate screening) | `deepseek-v4-pro` | disabled | 1536 |
| F2 (final selection) | `deepseek-v4-pro` | disabled | 1536 |
| Scene formation | `deepseek-flash` | enabled / high | 30000 |
| Anchor formation | `deepseek-flash` | enabled / high | 30000 |

These are **per-request output ceilings**, not expected output lengths or context-window sizes. Actual availability and accepted limits depend on the model provider. The public build preserves these source defaults and does not automatically switch to a different model. The `.env` timeout controls the main chat timeout (at least 120 seconds in the current entry point); the recall and archive workers have their own timeouts. The stage model names and output ceilings are source-code settings, not UI options or `.env` overrides.

Relevant implementation locations:

- `winefox_local_next.py`: endpoint validation, chat and recall client creation.
- `winefox_next/session.py`: main model profile, prompt assembly and tool loop.
- `winefox_next/vendor/active/advanced_recall.py`: PLAN/S2/F2 requests, model-output validation and recall allocation.
- `winefox_next/storage.py`: archive worker model profile and execution settings.
- `winefox_next/vendor/archive/winefox_experience_lab/`: archive prompts, structure validation and recovery.

The archive uses the P2 prompt structure with a **new, synthetic few-shot example** in the public release. The private example was removed; results measured with the original private prompt should not be attributed to this release without a new evaluation.

## 2. Memory representation and persistence

Raw messages are stored in `data/chat_history.jsonl`. The archive imports messages and organizes them in contiguous Scene intervals, with finer-grained Anchors referencing original message IDs. An Anchor can have several retrieval Cues and several supporting source spans. A source span may record an exact matching quotation and character offsets; if no precise quotation is available, the archive can conservatively retain a message-level reference. Anchors may overlap in their evidence, so they are not a lossless subdivision of every Scene. The raw archive, rather than the generated index text, is the authority for the recorded dialogue.

The default archive database is `data/memory_next_archive/memory_archive.sqlite3`. It contains raw messages, Scenes, Anchors, Cues, source spans, coverage and archive metadata. The archive worker organizes new messages on a staging copy and validates the result. Starting in public 0.1.1, it commits validated incremental INSERT/UPDATE operations to the published database in a SQLite transaction rather than replacing the live database file. Readers load an in-memory snapshot with a current raw-history overlay; the latest dialogue need not wait until its Scene and Anchors have been generated. Raw dialogue and the derived SQLite archive have different responsibilities; keep both in backups.

Automatic archiving is enabled after approval by default. The worker ordinarily leaves the most recent messages unstructured and triggers when enough eligible messages accumulate. Manual archiving can bypass the ordinary threshold, while still respecting the retained tail and open-scene policy. Retry and recovery are bounded. Avoid running multiple chat writers against the same history file.

### Archive publication and concurrent reads (public 0.1.1)

- The background worker remains the only archive writer. Model requests use a fixed source-history snapshot and the staging database, without holding a transaction on the published database during inference.
- A foreground read acquires a real SQLite shared transaction, loads the archive rows, releases the transaction, and builds a fixed per-turn retrieval view with the latest raw messages. Search and follow-up tools within a turn share that view.
- SQLite BUSY/LOCKED retry interval: **0.5 s**. Foreground lock-wait budget: **3 s**; publication lock-wait budget: **30 s**. These are lock-wait budgets, not maximum model or total operation runtimes. The published archive uses DELETE journal mode.
- A warm foreground cache can supply the last successful archive structure plus new raw messages when the read lock times out. A cold start without a cache may still report a lock error; no permanent read replica is created.
- If validated results cannot be published, `archive_staging/ready.json` retains the completed staging result. The next archive invocation attempts to publish it before running additional models. The commit marker and a single SQL transaction protect against duplicated publication after a crash. A legacy staging directory without a ready marker is retained and checked; ordinary work on genuinely uncovered messages may still incur model requests.
- To upgrade, stop all chat/workbench/archive processes and back up the entire local data directory, including staging. Do not delete SQLite journals or manually remove staging to bypass errors. A hot rollback journal after a crash may need normal SQLite writable recovery. `CHECK_v04.bat` now runs the detailed offline diagnostic (`python winefox_local_next.py diagnose`), including the lock policy, database checks and preview. The empty-state preview correctly exposes four tools until dialogue exists.

## 3. Retrieval pipeline

The online retrieval configuration uses **BM25 and reciprocal rank fusion (RRF)** over three fields: original-message text, Anchor labels and Anchor Cues. Hits from these fields are mapped to their parent Scenes. Scene titles and navigation metadata help model-based screening; the current primary history index is not an embedding-vector database.

1. PLAN returns at most three complementary expressions (`event`, `topic`, `keyword`); the original query is retained and duplicate expressions removed.
2. Each query is searched across the indexed fields. The top 20 ranked hits per query/field contribute to Scene-level rank fusion using a reciprocal-rank term with constant 60. The focused and wide modes cap the candidate pool at 40 and 80 Scenes respectively.
3. Candidate cards contain the Scene title, Anchor labels, retrieval Cues, and short original-text windows. S2 partitions the cards among up to four parallel calls. Each branch may open up to three candidates in focused mode or four in wide mode; it may open none.
4. F2 reads the original messages of shortlisted Scenes, with the current goal and known context. It returns a selection of original-message references, validated and allocated by the program under the final delivery budget. It can select at most three groups within 4500 characters. The returned evidence is not necessarily the entire Scene; `read_scene` is available for full context.

Automatic recall is a separate pipeline. It does not receive the main agent's persona or full Core by default. The main model receives the selected evidence and can make further tool calls, including an advanced recall request informed by previously read evidence. This is not a claim that the auxiliary pipeline itself performs unrestricted iterative graph exploration.

## 4. Runtime defaults

`config/memory_defaults.json` supplies initial values. Initialization copies the runtime settings to `data/memory_next_settings.json`. The workbench edits the latter; changing the initial file does not necessarily update an already initialized installation.

| Setting | Default | Meaning |
| --- | ---: | --- |
| `auto_archive` | true | Enable automatic archive worker after chat. |
| `archive_threshold` | 30 | Ordinary trigger for eligible messages; counts messages, not paired exchanges. |
| `retain_recent` | 20 | Leave a recent tail outside structured archiving. |
| `max_jobs` | 100 | Maximum archive jobs per cycle. |
| `max_api_requests` | 120 | API-request budget per archive cycle. |
| `recent_chat_messages` | 30 | Maximum number of recent messages. |
| `recent_chat_budget_tokens` | 8000 | Estimated recent-context token budget. |
| `max_input_tokens` | 50000 | Estimated first-turn assembly budget. |
| `core_pin_max_items` | 24 | Maximum fixed Core directory items. |
| `core_pin_budget_tokens` | 3000 | Estimated fixed Core directory budget. |
| `ai_core_max_items` | -1 | Unlimited AI Core directory items. |
| `ai_core_budget_tokens` | -1 | Unlimited AI Core directory budget. |
| `auto_diary` | true | Enable potentially related diary recommendations. |

Local token estimates are approximate; the first-turn assembly budget is not a provider-side hard cap on the full tool-loop request. Complete Core bodies are read on demand rather than automatically placed in the context. Public Core starts empty and can be populated using the local Core files; the current release does not include an automatic Core consolidation or editing agent.

### Recall and tool budgets

| Setting | Default |
| --- | ---: |
| Focused / wide candidate ceiling | 40 / 80 Scenes |
| S2 branches | up to 4 |
| F2 final selection | up to 3 groups / 4500 characters |
| Advanced recall | 2 per turn, including automatic recall |
| Ordinary memory-data calls / classification calls | 8 / 4 per turn |
| All tool calls | 20 per turn |
| Working navigation / raw-result budget | 8000 / 20000 characters |

The recall budgets are implemented in the active recall and session code; not all are workbench settings. Navigation cards are temporary, per-turn working state. Classifying a card does not rewrite the long-term archive.

## 5. Diary and Core

Core is a directory of long-term entries (titles and previews) with batch read-back of full Core bodies. `data/memory.md` holds the optional manually maintained Core in a fresh installation; `data/core_entries.json` stores fixed and AI Core entries. Directory budgets apply to the previews, not to a permanent truncation of their underlying text.

The diary is separately stored and maintained by the agent. Its search defaults live in `config/diary_config.json`:

| Setting | Default |
| --- | --- |
| Search mode | Hybrid (lexical + optional semantic) |
| Optional embedding model | `BAAI/bge-small-zh-v1.5` |
| Automatic model download | Disabled |
| Recommendation candidates / maximum pages | 5 / 3 |
| Recommendation budget | 5000 estimated tokens |
| Permanent deletion | Disabled |

Diary semantic search requires an available `sentence-transformers` installation and locally cached embedding model. Otherwise lexical search remains available. This optional diary embedding is **not** the main historical retrieval index. Search/recommendation is distinct from intentional page opening, and the diary service records supported page-reading and editing operations. The public version is based on Local Next v0.5; later private additions such as optional trash reasons are not included in this release.

## 6. Tools and request construction

| Tool | Responsibility |
| --- | --- |
| `search_memory` | Search historical fields and return navigation information. |
| `read_scene` | Retrieve a complete Scene subject to tool pagination and budgets. |
| `read_neighbors` | Explore adjacent historical Scenes. |
| `classify_memory` | Manage temporary recall navigation. |
| `recall_memory` | Delegate an advanced recall. |
| `read_core_memory` | Read multiple Core entries by directory ID. |
| `winefox_diary_read` | Read, index and search diary pages and supported history records. |
| `winefox_diary_manage` | Write, edit, organize and restore diary pages. |
| `winefox_get_current_time` | Read the clock (Asia/Shanghai and UTC). |

The native API request keeps the system instructions separate from the actual chronological user/assistant messages. Tool schemas occupy the API's top-level `tools` field. The local preview uses the actual request builder while skipping remote automatic recall. A fresh empty history exposes only the four Core/diary/clock tools; the five historical tools become available after the first successful exchange. `check` lists all implemented tools, not necessarily the current-turn subset.

```sh
python winefox_local_next.py review
python winefox_local_next.py preview --question "Hello, let's talk about gardening."
```

Review prints the current prompt/schema fingerprint. To enable remote calls, explicitly approve that fingerprint. Renew approval after changes to the reviewed manifest. Preview output can contain private text; do not commit it.

## 7. Commands and code map

| Command (run from the root) | Purpose |
| --- | --- |
| `python winefox_local_next.py init` | Initialize a fresh local directory, without network access. |
| `python winefox_local_next.py check` | Check the archive and implemented tools. |
| `python winefox_local_next.py diagnose` | Detailed offline diagnostics (also `CHECK_v04.bat`). |
| `python winefox_local_next.py ui` | Start the local workbench. |
| `python winefox_local_next.py ui --port 8771` | Use a different local port. |
| `python winefox_local_next.py chat` | Real chat after approval and API setup. |
| `python winefox_local_next.py chat --no-archive` | Chat without launching the automatic archive worker. |
| `python examples/offline_demo.py` | Run an offline, synthetic example. |
| `python -m unittest discover -s tests_next -v` | Run local engineering tests. |

On Windows, `py` can replace `python`. See the [homepage](../README.md#-quick-start) for launchers and approval commands. If the browser opens an old workbench, stop its Python process and restart the correct project, or use a different port. If an existing nonempty history has lost its archive, initialization refuses to create a replacement silently; restore the matching backup rather than deleting history.

```text
winefox_local_next.py                CLI and client profiles
winefox_next/
  session.py                        Main model request and tool loop
  core_catalog.py                   Core directory and batch reading
  diary_seed.py                     Local diary recommendations
  settings.py                       Runtime configuration
  storage.py                        Snapshot, background archive, publication
  workbench.py / workbench.html     Local browser UI
  vendor/active/                    Recall pipeline and active tools
  vendor/archive/                   Structured memory archive implementation
maidcore/                           Local dialogue, API and diary services
config/                             Initial runtime and diary settings
examples/offline_demo.py            Synthetic offline walkthrough
tests_next/                         Local engineering tests
```

## 8. Scope, privacy and release notes

- This is a local, single-owner reference implementation, not yet a versioned SDK, multi-user service or MCP server. DSH, QQ and Minecraft adapters are not included in this public version.
- The supplied public release excludes personal chat, persona, Core, diaries, private database snapshots, credentials and old private prompt examples. The public prompt/UI is primarily Chinese. See [PRIVACY.md](../PRIVACY.md).
- Local data is not automatically encrypted. Authorized remote inference sends the required conversation and retrieved material to the provider and may incur charges. Keep the workbench on loopback; do not expose it to the public internet.
- Offline tests and the demo use synthetic data and mock model responses. The public release was checked on Linux; live DeepSeek inference, Windows browser interaction, real BGE evaluation and comparative public-benchmark performance have not been verified. The code is a research preview, not a state-of-the-art claim.
- See [RELEASE_NOTES.md](../RELEASE_NOTES.md). The project is released under the [MIT License](../LICENSE).
