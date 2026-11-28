# Project Mnemosine

[Leer en Español](./README.es.md)

**A 5-layer evolving memory harness for AI coding agents — built on pure Python stdlib, SQLite FTS5, local Ollama embeddings, deterministic output validators, and lifecycle hooks.**

Named after *57 Mnemosyne* (asteroid and Titaness of memory), **Project Mnemosine** is designed as a core star inside a modular **Constellation** of local-first AI developer tools. Instead of cramming bloated prompts into every chat or letting models overwrite sensitive context, Mnemosine keeps raw knowledge lossless, retrieves only what the current turn needs, and prevents regressions across generations.

---

## Why Another Agent Memory System?

Stateless coding agents suffer from three recurring failures:
1. **Lossy summarization:** Compressing rich project notes or writing samples into tiny summaries destroys nuance and style.
2. **Instruction drift:** Writing "always remember X" inside Markdown files fails silently whenever the model ignores the rule.
3. **Privacy leakage:** Keeping personal notes, work context, and technical specs in one flat vector store mixes unrelated data into normal queries.

Mnemosine solves these with **lossless chunk retrieval**, **hard compartment isolation**, **deterministic code gates**, and an **offline evolutionary loop**.

---

## 5-Layer Architecture

```mermaid
flowchart TD
    L1["L1: Lightweight Router<br/>Compact index + compartment triggers"] --> L2
    L2["L2: Lossless Hybrid Engine<br/>SQLite WAL + FTS5 + nomic-embed-text"] --> L3
    L3["L3: Style & Output Gates<br/>Golden samples + OOXML/Java validators + hooks"] --> L4
    L4["L4: Offline Consolidator<br/>Local LLM mines user corrections to staging inbox"] --> L5
    L5["L5: Evolutionary Loop<br/>Antibodies registry + DPO dataset + Benchmark"] --> L2
```

### Layer Breakdown
- **L1 (Lightweight Router):** Keeps startup context small while routing agents to exact compartments and progressive skills.
- **L2 (Lossless Hybrid Engine):** Indexes Markdown and JSONL files by section headers with SHA-256 incremental updates. Combines `SQLite FTS5` BM25 with L2-normalized local `nomic-embed-text` vectors (automatically falling back to pure FTS5 if Ollama is offline).
- **L3 (Style & Deterministic Gates):** Enforces style rules and output quality via zero-dependency validators (`.docx`, `.pptx` font size `>= 16 pt`, `.java` Allman braces, AI-footprint regexes) and runtime lifecycle hooks (`SessionStart`, `PreToolUse`, `PostToolUse`).
- **L4 (Offline Consolidator):** Uses a local Ollama model (`qwen3.8:9b`, `think=False`) to extract candidate facts, preference diffs, and failure modes from session logs into a staging inbox without mutating baseline profiles.
- **L5 (Evolutionary Loop):** Converts real mistakes into regression-proof **antibodies**, stores `[rejected -> approved]` pairs in `dataset.jsonl` for few-shot or LoRA distillation, and gates every change with `benchmark.py`.

---

## Compartmentalized Memory & Hard Isolation

| Compartment | Purpose | Default Search (`search_memory`) |
|---|---|---|
| `style` | Voice samples, writing blacklists, slide typography diffs | Included |
| `technical` | Architecture notes, antibodies registry, DPO pairs, staging inbox | Included |
| `academic` | Coursework notes, formatting rules, subject constraints | Included |
| `personal` | Private profiles, cognitive preferences, sensitive records | **Blocked (`include_personal=False`)** |

The `personal` compartment is enforced at both the API and SQL query level: ordinary searches return zero results from `personal` even if the caller passes `compartments=["personal"]`. Only an explicit `query_personal_profile` call (`include_personal=True`) can access it.

---

## Quick Start

### Requirements
- **Python 3.10+** (zero `pip` dependencies; standard library only)
- **Optional:** [Ollama](https://ollama.com) running locally with `nomic-embed-text:latest` (for semantic embeddings) and `qwen3.8:9b` (for offline L4 consolidation)

### 1. Clone and Run the Benchmark
```bash
git clone https://github.com/angelivanvaldiviaf9-jpg/project-mnemosine.git
cd project-mnemosine
python src/mnemosine/benchmark.py
```

### 2. CLI Usage
Copy `mnemosine.config.example.json` to `mnemosine.config.json` and point `memory_dir` to your workspace notes:
```bash
# Index memory directory
python src/mnemosine/engine.py index

# Hybrid search (public compartments only)
python src/mnemosine/engine.py search "SQLite WAL embeddings"

# Validate deliverables (text, .docx, .pptx >= 16 pt, .java Allman)
python src/mnemosine/validator.py path/to/slides.pptx

# Consolidate session logs offline into staging inbox
python src/mnemosine/consolidator.py --text "User: good draft, but remove em-dashes" --dry-run
```

### 3. Connect as an MCP Server (Antigravity / OpenCode / Claude Code)
Add `mnemosine` to your MCP config (`mcp_config.json` or `opencode.jsonc`):
```json
{
  "mcpServers": {
    "mnemosine": {
      "command": "python",
      "args": ["/absolute/path/to/project-mnemosine/src/mnemosine/mcp_server.py"]
    }
  }
}
```
Exposed tools: `search_memory`, `query_personal_profile`, `save_fact`, and `log_dpo_pair`.

### 4. Lifecycle Hooks & Skills
Copy `templates/hooks/hooks.example.json` and `templates/hooks/*.py` into `.agents/` (plus `templates/skills/*` into `.agents/skills/`) to enable automatic startup task injection, destructive command gating, and post-write validation.

---

## Verified Benchmark Results (`Gen 1`)

Measured on `examples/` with Python 3.14 + SQLite FTS5 + `nomic-embed-text:latest` (`7` files, `23` chunks, `23/23` embeddings):

| Suite | Scope | Result |
|---|---|---|
| **Suite A** | Top-3 hybrid retrieval precision across `style`, `technical`, `academic` | `4/4` (`100%`) |
| **Suite B** | Hard isolation of `personal` compartment (`3` trap queries + `1` explicit) | `0` leaks (`PASS`) |
| **Suite C** | Deterministic validators (clean prose, AI footprints, Java K&R vs Allman) | `3/3` (`PASS`) |
| **Suite D** | MCP `stdio` JSON-RPC (`initialize`, `tools/list`, `tools/call`) | `3/3` (`PASS`) |
| **Suite E** | Lifecycle hook templates (`SessionStart`, `PreToolUse`, `PostToolUse`) | `3/3` (`PASS`) |

---

## Inspiration & Credits

- **[rsc-harness](https://github.com/ericrisco/rsc-harness)** by Eric Risco de la Torre — inspired the use of deterministic runtime **reflexes (lifecycle hooks)**, single-source config synchronization, and **progressive skill loading** rather than relying solely on passive prompt instructions.

---

## License

[MIT](./LICENSE)
