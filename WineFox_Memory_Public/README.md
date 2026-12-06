# WineFox Memory

**An episodic memory and agentic recall engine for long-term conversational AI.**

[简体中文文档](README.zh-CN.md) · [Privacy and release checklist](PRIVACY.md) · [License status](LICENSE_STATUS.md)

WineFox Memory preserves conversations rather than replacing them with summaries. It organizes raw dialogue into scenes, event anchors, retrieval cues and source spans. A separate recall pipeline chooses potentially useful past experiences; the conversational agent can then explore the archive with tools.

This public preview (0.1) is extracted from the supplied WineFox Local Next v0.5 code snapshot. It is a research prototype, not a claim of state-of-the-art performance. No personal conversations, diary pages, persona, Core entries, API credentials or prebuilt private databases are included. All examples are synthetic. Runtime prompts and the browser interface are primarily Chinese. The default identity convention is a single local owner and their agent; it is not a multi-user service.

## Architecture

```mermaid
flowchart TD
    A[Raw conversation JSONL] --> B[Background archive staging]
    B --> C[Scene segmentation: Flash-high]
    C --> D[Anchor, Cue and source spans: Flash-high]
    D --> E[Validated SQLite publication]
    A --> F[Read snapshot + new Raw overlay]
    E --> F
    Q[Current turn + recent context] --> P[PLAN: multi-scale cues]
    P --> R[BM25 + reciprocal rank fusion]
    F --> R
    R --> S[S2: parallel candidate screening]
    S --> T[F2: raw-message utility selection]
    T --> M[Main model: Flash-high]
    M --> U[Optional active recall tools]
    U --> F
    M --> A
```

- **Memory formation:** two-stage Scene/Anchor generation; full raw messages remain available, and exact evidence spans are validated before publication.
- **Automatic recall:** query planning, multi-field lexical search, up to four parallel screening branches, and final utility-based selection. Returning no memory is allowed.
- **Active recall:** the agent can search, read full scenes and neighbors, classify its working navigation cards, or delegate another advanced recall.
- **Local control:** browser workbench, offline request preview, editable recent-context limits, incremental archive status and diary management.
- **Core and diary:** local Core directory with batch reads; optional local diary recommendations. These are independent of the historical retrieval pipeline.

## Quick start

Python 3.10+ with SQLite FTS5 support is required. The core uses only the Python standard library. No account, API key, or remote request is required for the following commands:

```sh
python winefox_local_next.py init
python winefox_local_next.py check
python winefox_local_next.py ui
```

`init` creates a clean `data/` directory and empty archive. It never installs someone else's history. It refuses to silently create a replacement archive for an existing nonempty history. Open `http://127.0.0.1:8770/` if your browser does not open automatically. The workbench listens on loopback only; do not expose it to the internet.

On Windows use `py` instead of `python`, or double-click `INIT_WINDOWS.bat`, `CHECK_v04.bat`, and `start_ui_memory_next.bat` in that order. The old check filename is retained for convenience.

To inspect the actual first-turn request without an API call:

```sh
python winefox_local_next.py preview --question "你好，今天聊聊园艺吧。"
```

Offline preview skips the remote automatic recall; it can still run local diary search. With a completely empty history, the five historical recall tools are not yet offered to the model; the four Core, diary and clock tools are available. After the first successful exchange the history tools become available even before the background archive has processed that exchange. `check` reports all nine implemented tools, not necessarily the current-turn subset.

### Offline demo and tests

```sh
python examples/offline_demo.py
python -m unittest discover -s tests_next -v
```

The demo builds a temporary archive from invented conversations, uses deterministic mock model outputs for archive formation, and runs real lexical search, source read-back and offline preview. It does not measure language model quality or call a remote service. All demo files are discarded on exit.

### Enable real chat (optional)

1. Copy `.env.example` to `.env`, add your own DeepSeek API key, and keep that file local.
2. Edit the generic `data/persona.md` and optionally `data/memory.md` (UTF-8) to suit your own agent. No original WineFox persona or experiences are supplied.
3. Run `python winefox_local_next.py review` to inspect the actual model-visible prompt templates and tool schemas. It prints a SHA-256 fingerprint for the current release.
4. If you consent to sending your dialogue and selected local context to DeepSeek, copy the printed `sha256` value into the following command (replace `YOUR_REVIEW_SHA256`):

```sh
python winefox_local_next.py approve --sha256 YOUR_REVIEW_SHA256 --allow-remote
python winefox_local_next.py chat
```

This approval is local, never included in the repository, and invalidates when the reviewed manifest changes. Auto-archive is enabled by default after approval. Use `chat --no-archive` to disable background archive for that process, or turn off auto-archive in the workbench. Manual archive still requires explicit confirmation. Do not run multiple history-writing chat processes against the same data directory. The terminal, workbench and background archive are designed to cooperate through snapshots and a single archive writer.

## Effective defaults

The defaults preserve the numeric runtime settings from the supplied installation, not the older factory values. The model names are the actual configured identifiers; availability and output limits depend on the provider. The public build does not silently switch models.

| Stage | Model | Thinking | `max_tokens` per request |
|---|---|---|---:|
| Main conversational agent | `deepseek-flash` | enabled / high | 90000 |
| PLAN / S2 / F2 | `deepseek-v4-pro` | disabled | 1536 |
| Archive Scene / Anchor | `deepseek-flash` | high | 30000 |

All three stages use the official DeepSeek endpoint, `https://api.deepseek.com/chat/completions`. `.env` provides the key, endpoint and main timeout, not a replacement for the actual stage profiles. Models and output budgets above are code defaults in `winefox_next/session.py`, `winefox_local_next.py`, `winefox_next/storage.py` and `winefox_next/vendor/active/advanced_recall.py`. They are not generic UI-editable settings in this preview. The archive P2 prompt uses a **new synthetic few-shot example**; its model and structural contract are preserved, but the original private prompt hash and performance claims do not transfer.

| Runtime option | Default |
|---|---:|
| Automatic archive threshold / retained tail | 30 / 20 eligible messages |
| Maximum jobs / API-request budget per archive cycle | 100 / 120 |
| Recent dialogue limit | 30 messages |
| Recent dialogue estimated token budget | 8000 |
| First-turn assembly estimated budget | 50000 |
| Fixed Core directory item / estimated token budget | 24 / 3000 |
| AI Core directory limit / estimated token budget | unlimited / unlimited |
| Focused / wide recall candidate ceiling | 40 / 80 scenes |
| S2 branches | up to 4 |
| Final memory delivery | up to 3 groups, 4500 characters |
| Advanced recall per turn | 2 calls total, including automatic recall |
| Ordinary memory data / classification calls per turn | 8 / 4 |
| Total tool calls per turn | 20 |
| Working navigation / raw result budget | 8000 / 20000 characters |
| Auto diary recommendations | enabled, up to 5 candidates and 3 pages, 5000 estimated tokens |

Runtime settings live in `config/memory_defaults.json` and become locally editable in `data/memory_next_settings.json`; diary defaults are in `config/diary_config.json`. Token estimates are approximate and not a provider-side hard input limit. Optional diary semantic search uses an already-cached `BAAI/bge-small-zh-v1.5` and `sentence-transformers`; if unavailable, it falls back to lexical search. History retrieval itself is BM25/RRF, not a BGE vector index. No automatic embedding model download is enabled. The current clock tool uses Asia/Shanghai and includes UTC.

## Tools

`search_memory`, `read_scene`, `read_neighbors`, `classify_memory`, `recall_memory`, `read_core_memory`, `winefox_diary_read`, `winefox_diary_manage`, `winefox_get_current_time`.

The code is a runnable local reference implementation, not yet a versioned SDK, MCP server or drop-in integration for arbitrary agent frameworks. Developers can study `winefox_next/storage.py` (archive and snapshot), `winefox_next/vendor/active/active_memory.py` (active recall state and tools), `advanced_recall.py` (selector pipeline), and `winefox_next/session.py` (request construction and tool loop). Example usage of the actual interfaces is in `examples/offline_demo.py`.

## Scope and limitations

- Based on the uploaded v0.5 snapshot, not an unverified v0.6/0.6.1 installation. Later changes are not silently merged.
- DSH/QQ adapters, their private logs/workspaces, legacy Cand/Episode extractors and old test platforms are not part of this independent public memory engine.
- Existing local tests exercise implementation and mocked responses, not a fresh public benchmark or comparative SOTA claims. No original private evaluation dataset is distributed.
- The release was tested offline on Linux; live DeepSeek inference, Windows browser interaction and real local BGE embeddings remain to be tested for the public build.
- Local-only storage is not encryption. Remote chat/recall/archive sends selected dialogue and context to the configured provider when enabled. Keep backups, review provider terms, and avoid entering secrets into chats.

## License

The old repository's license could not be verified during packaging. This archive is a publication candidate, not a new license grant. Preserve the repository's existing license if appropriate, or have the owner select one before publication. See [LICENSE_STATUS.md](LICENSE_STATUS.md) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
