# Coursework Notes (Academic Compartment Example)

## Compiler Basics & Lexical Scanning
- Tokenizers split raw source text into lexemes using finite-state rules before building an abstract syntax tree (AST).
- Deterministic checks (syntax rules, brace matching, type suffixes) belong in scripts and hooks rather than relying solely on LLM instructions.

## Sorting & Retrieval Complexity
- Quicksort averages O(n log n) while merge sort guarantees O(n log n) worst-case time with O(n) auxiliary space.
- For small in-memory embedding tables (< 5,000 chunks), exact cosine scan in Python finishes in milliseconds without needing an external vector daemon.
