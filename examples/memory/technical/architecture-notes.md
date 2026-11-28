# Architecture Notes (Layer 2 & 4)

## SQLite WAL + FTS5 Hybrid Retrieval
- Store immutable source chunks in `chunks` and index normalized ASCII text in `chunks_fts` (`fts5`).
- Keep `nomic-embed-text:latest` embeddings (768-d float32 packed with `array('f')`) in the same SQLite database so local semantic search never evicts the main chat model from VRAM.
- Combine cosine similarity and normalized BM25 scores (`0.55 * semantic + 0.35 * bm25 + header_boost`), falling back cleanly to BM25 if Ollama is offline.

## KV-Cache & Local Context Windows
- Small local models (8B-9B) degrade in speed and attention accuracy when system prompts bloat past 8k tokens.
- Keep the Layer 1 router compact (< 1k tokens) and retrieve only the top-k raw chunks needed for the current turn.
