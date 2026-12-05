# Raw Token Capsules vs. Tiered Transcripts Investigation

## Verdict Up Front

**Do not store raw token IDs in Context Capsules.** Token IDs are completely incompatible across Claude, GPT/Codex, and Gemini vocabularies, are rejected as input by every hosted chat/agent API and CLI (`claude`, `codex`, `gemini`, `agy`), save **zero** context-window tokens (`1 token ID == 1 text token`), and are actually **1.8x–2.4x larger on disk** than `zstd`-compressed UTF-8 text. Model KV caches and hidden states are likewise inaccessible from hosted subscription CLIs and non-portable across model weights.

Capsules currently feel lossy not because they use UTF-8 text, but because `agent_comms/fleet/autosave.py` truncates an entire multi-hour chat down to `first[:1500]`, `reply[:2000]`, and `last[:800]` (median **3.8 KB Markdown / ~960 tokens** across 280 local capsules, discarding **>99%** of a 200k-token session). **The winning architecture is a 3-tier text + Zstandard sidecar design:** enrich the inline JSON/Markdown briefing (~2k–4k tokens of structured turns, files, and decisions) and attach a sidecar `.transcript.jsonl.zst` (~150–415 KB, **7.0x–7.4x** smaller than raw text JSONL) for both **lossless same-provider CLI resume** (`claude --resume`, `codex resume/fork`) and **on-demand cross-provider search**.

---

## 1. Are Raw Token IDs Portable, Accepted, or Denser?

1. **Zero cross-provider portability:** Every provider uses an incompatible tokenizer and integer ID mapping:
   - **OpenAI / Codex:** Byte-level BPE (`o200k_base` ~200k vocab; `cl100k_base` ~100k vocab).
   - **Anthropic / Claude:** Proprietary BPE (~65k–100k+ vocab; weights unreleased for Claude 3/4).
   - **Google / Gemini & Antigravity:** SentencePiece (~256k vocab).
   - Integer `15496` decodes to completely unrelated subwords in each vocabulary; feeding Claude's token IDs to Codex or Gemini yields garbage unless decoded back to UTF-8 text first.
2. **Rejected by hosted APIs and CLIs:**
   - Anthropic `/v1/messages`, Google `generateContent`, and OpenAI `/v1/chat/completions` + `/v1/responses` accept **UTF-8 JSON strings only** (only legacy OpenAI `/v1/completions`, `/v1/embeddings`, and self-hosted vLLM/SGLang accept token integer arrays).
   - Verified via `--help` on `triskelion`: `claude`, `codex`, `gemini`, and `agy` accept only `text` or `stream-json` UTF-8 messages.
3. **Less dense than compressed UTF-8 text (and 0% context-window savings):**
   - **Context window:** 1 token consumes 1 slot whether sent as text or integer ID (**1.00x** context density).
   - **Wire/disk bytes:** Vocabularies >65,536 (`o200k_base` 200k, Gemini 256k) require **3–4 bytes/token** raw (`uint24`/`uint32`) or ~2.3 B/tok varint. For the 216,230-token Claude session measured below, raw `uint24` token IDs take **~649 KB** (`uint32`: **~865 KB**), whereas `zstd -3` compresses the full raw UTF-8 `.jsonl` to **363 KB** and turns-only JSONL to **215 KB** (~**0.99 B/token**) because LZ77+FSE exploits cross-turn substring repetition across JSON keys, file paths, and code diffs.

---

## 2. Internal State (KV Cache) vs. Same-Provider Native Session Resume

- **KV caches / hidden states / embeddings:** Inaccessible from subscription CLIs and hosted APIs. Even on self-hosted GPUs, a 100k-token KV cache is **~20–50 GB** of layer/head/RoPE-specific BF16/FP8 tensors bound to exact model checkpoint weights.
- **Provider-side prompt caching:** Ephemeral server-side prefix caches (Anthropic 5m/1h `cache_control`; OpenAI automatic prefix cache; Gemini context cache). Keyed by prefix hash + org account on provider servers; cannot be exported into a capsule.
- **Hidden gem in local transcripts — signed/encrypted reasoning blocks:** Inspecting real transcripts on `triskelion` revealed that **hosted CLIs already persist opaque provider-side latent reasoning tokens inside their `.jsonl` logs**:
  - `~/.claude/projects/-Users-shaya/3ac4be9d-....jsonl` contains **109 `thinking` blocks with cryptographic `signature` fields**.
  - `~/.codex/sessions/.../rollout-...-01a223ce-....jsonl` contains **44 `reasoning` items with AES-encrypted `encrypted_content`** (`249 KB`; `701 KB` in `01a2138d`).
- **Can native session files be carried across machines for lossless same-provider resume?** **Yes, with provider-specific mechanics:**
  - **Claude Code (`claude --resume <uuid> [--fork-session]`):** Stores flat `~/.claude/projects/<cwd-slug>/<uuid>.jsonl`, where `<cwd-slug>` replaces every non-alphanumeric char with `-` (e.g. `/Users/shaya/agent-comms` -> `-Users-shaya-agent-comms`). Copying `<uuid>.jsonl` into the target machine's `<cwd-slug>` dir lets `claude --resume <uuid> --fork-session` resume with 100% tool history and valid `thinking.signature` blocks (first turn warms a fresh prompt cache if `cwd`/OS path changed).
  - **Codex CLI (`codex resume <uuid>` / `codex fork <uuid> -C <dir>`):** Stores `~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl` (and natively archives older sessions as `.jsonl.zst`!) indexed in `~/.codex/state_5.sqlite` (`threads.rollout_path`, `cwd`) and `session_index.jsonl`. Copying the rollout + rewriting `session_meta.payload.cwd` (and registering/backfilling `threads`) preserves full state—including `encrypted_content` CoT **if resumed under the same OpenAI account/org** (strip `encrypted_content` if crossing accounts).
  - **Antigravity (`agy --resume <uuid>`) & Gemini CLI (`gemini --resume`):** `agy` stores SQLite DBs in `~/.gemini/antigravity-cli/conversations/<uuid>.db` (`+ .db-wal`, `conversation_summaries.db`) alongside readable logs in `brain/<uuid>/.system_generated/logs/transcript.jsonl`. Cross-OS SQLite WAL copy is fragile; treat `transcript.jsonl` as the portable source.

---

## 3. Empirical Measurements on `triskelion` (`python3` + `zstandard 0.18.0`)

Across **280** local `auto-*.json` capsules in `~/.agent-comms/capsules/`, median size is **4,613 B JSON** / **3,842 B MD** (~960 tokens). Below are real transcripts paired with their actual capsules and provider-reported live context token counts (`usage` inside each JSONL):

| Session Artifact on `triskelion` | Raw `.jsonl` (`chars/4` est.) | Live API Context (`usage` tokens) | `gzip -6` / `zlib -9` | `zstd -3` (ratio) | `zstd -19` (ratio) | Turns-Only `zstd -3` | Current Capsule (`.json` / `.md`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Claude** `818795cb` (medium text) | 1,084,676 B (~271k) | **101,810 tok** | 254.0 KB / 253.0 KB | **154.6 KB** (7.02x) | 140.1 KB (7.74x) | **69.9 KB** (15.5x) | 3,211 B / 1,835 B (~458 tok) |
| **Claude** `3ac4be9d` (long coding) | 2,682,292 B (~671k) | **216,230 tok** | 542.7 KB / 539.5 KB | **362.7 KB** (7.40x) | 327.9 KB (8.18x) | **214.6 KB** (12.5x) | 3,475 B / 2,419 B (~604 tok) |
| **Claude** `54b1c1e6` (6.88 MB b64 imgs) | 10,141,424 B (~2.54M) | **329,808 tok** | 5.43 MB / 5.43 MB | **2.25 MB** (4.51x) | 2.19 MB (4.63x) | **337.1 KB**\* (no-img) | 8,196 B / 6,661 B (~1,665 tok) |
| **Codex** `01a2138d` (701 KB enc CoT) | 3,629,762 B (~907k) | ~160k+ tok | 1,110.7 KB / — | **967.6 KB** (3.75x) | 872.1 KB (4.16x) | **415.4 KB**\* (7.04x) | — |
| **Codex** `01a223ce` (1.88 MB imgs + CoT) | 3,983,073 B (~996k) | **169,874 tok** | 1.54 MB / 1.53 MB | **1.20 MB** (3.32x) | 1.15 MB (3.46x) | **902.4 KB** (w/ imgs) | — |

*\*Stripping inline base64 screenshots (`54b1c1e6`) or incompressible AES `encrypted_content` (`01a2138d`) restores **5.7x–7.04x** `zstd -3` compression (`zstd -3` captures >90% of `zstd -19` savings in milliseconds).*

### Evaluating Candidate Density Techniques
- **Sidecar `zstd -3` full transcript (`HIGH ROI`):** Lossless fallback + native CLI resume in ~150–415 KB per text session. **Never base64-embed inside `.json`**: `search.py` (`_local_capsules`) and `server.py` (`reload_index`) `json.loads()` every `.json` file on disk, and `autosave.py` POSTs the `.json` on every Stop hook.
- **Structured turn/artifact extraction (`HIGH ROI`):** Deterministic extraction from the transcript (recent user/assistant turns, files read/edited, shell commands + exit codes, error traces) raises useful handoff density 5x–10x at zero LLM cost (~2k–4k briefing tokens).
- **LLMLingua / token-pruning prompt compression (`LOW/NEGATIVE ROI`):** Perplexity-based token dropping corrupts exact file paths, flags, git SHAs, and code identifiers—the exact tokens coding agents cannot hallucinate.
- **Embeddings for `search_capsules` (`MEDIUM ROI`):** Good for semantic recall across `summary` + chunked transcripts in a local SQLite index (`search.py` currently uses weighted keyword overlap), but embeddings cannot reconstruct text for handoff.

---

## 4. Recommended Tiered Capsule Design & Effort

Keep `ContextCapsule` (`.json` + `.md`) fast (~10–20 KB) while attaching a content-addressed/sidecar `.transcript.jsonl.zst`:

```python
class TranscriptRef(BaseModel):
    provider: str                      # "claude" | "codex" | "gemini" | "agy"
    format: str = "jsonl+zstd"         # raw provider JSONL compressed with zstd -3 (strips >256KB base64 images by default)
    sidecar_file: str                  # "{task_id}_{capsule_id}.transcript.jsonl.zst" (GET/PUT /capsules/{id}/transcript)
    sha256: str                        # skip re-upload on Stop hook when unchanged; or upload only on limit/manual/N turns
    raw_bytes: int
    compressed_bytes: int
    live_context_tokens: Optional[int] # parsed from last turn's usage (input + cache_read + cache_creation)
    source_cwd: Optional[str]          # needed to rewrite/map project slug for `claude --resume` / `codex resume`
    has_native_reasoning: bool = False # True if Claude thinking.signature or Codex encrypted_content preserved

class TurnDigest(BaseModel):
    turn: int
    user: str                          # up to ~600 chars
    assistant_outcome: str             # up to ~800 chars
    tools_and_files: List[str]         # e.g. ["Edit:agent_comms/fleet/autosave.py", "Bash:pytest (exit 0)"]
```

**Concrete fields to add to `ContextCapsule` (`agent_comms/models/capsule.py`):**
- `recent_turns: List[TurnDigest] = []` (last 5–8 turns + first turn, replacing middle-dropped blind spots in `autosave.py`).
- `files_touched: List[str] = []` and `commands_summary: List[str] = []` (deterministically parsed from `tool_use`/`function_call` items).
- `transcript: Optional[TranscriptRef] = None` (points to sidecar `.transcript.jsonl.zst`).

**New resume & retrieval flows:**
1. **Cross-provider (`Claude <-> Codex <-> Gemini`):** Successor receives the enriched ~2.5k-token `.md` briefing (`recent_turns`, `files_touched`, `epistemic_learnings`, `git_diff`) + two lightweight MCP tools (`search_capsule_transcript(capsule_id, query)` and `read_capsule_turns(capsule_id, start, end)`) that stream-decompress `.transcript.jsonl.zst` on demand without flooding context.
2. **Same-provider (`agent-comms resume --native`):** If `capsule.generator.agent_name == current_agent` and `transcript` exists, decompress `.transcript.jsonl.zst` into `~/.claude/projects/<target-cwd-slug>/<session_id>.jsonl` or `~/.codex/sessions/...` and `exec` `claude --resume <id> --fork-session` or `codex fork <id> -C <cwd>`.

### Estimated Effort (~2.5–4 Engineering Days total)
- **Phase 1 — Rich deterministic extraction in `autosave.py` + `ContextCapsule` fields (0.5–1 day, ~180 LoC):** Parse `recent_turns`, `files_touched`, `commands_summary`, and `live_context_tokens` from Claude/Codex/Gemini transcripts; populate `steps`/`epistemic_learnings` on titler runs.
- **Phase 2 — Sidecar `.transcript.jsonl.zst` + `/capsules/{id}/transcript` + MCP drill-down tools (1–1.5 days, ~250 LoC):** Add `zstandard` dependency (with `gzip` stdlib fallback), strip oversized inline base64 images, sync sidecar lazily/hash-checked, and expose `search_capsule_transcript` / `read_capsule_turns`.
- **Phase 3 — Native same-provider CLI resume (`agent-comms resume --native`) (1–1.5 days, ~200 LoC):** Materialize Claude project-slug `.jsonl` and Codex rollout + `cwd` mapping for true zero-loss continuation.
