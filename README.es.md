# Project Mnemosine

[Read in English](./README.md)

**Harness evolutivo de memoria en 5 capas para agentes de codigo IA: Python stdlib puro, SQLite FTS5, embeddings locales en Ollama, validadores deterministas y hooks de ciclo de vida.**

Nombrado en honor a *57 Mnemosyne* (asteroide y titánide de la memoria), **Project Mnemosine** funciona como una estrella central dentro de una **Constelación** modular de herramientas locales para agentes. En lugar de inflar prompts en cada sesión o dejar que los modelos sobrescriban datos sensibles, Mnemosine conserva la memoria íntegra sin pérdida, recupera solo los fragmentos exactos que ocupa el turno actual y evita regresiones entre generaciones.

---

## Por qué este sistema

Los agentes sin estado suelen fallar en tres frentes:
1. **Resúmenes con pérdida:** Comprimir notas técnicas o muestras de escritura destruye los matices que hacen único un estilo.
2. **Reglas ignoradas:** Depender de instrucciones en texto plano ("recuerda hacer X") falla cuando el modelo se distrae.
3. **Fugas de privacidad:** Mezclar apuntes personales, tareas y notas técnicas en un mismo índice expone contexto privado en consultas ordinarias.

Mnemosine resuelve esto combinando **recuperación atómica sin pérdida**, **aislamiento estricto por compartimentos**, **validadores deterministas** y un **ciclo evolutivo offline**.

---

## Arquitectura de 5 Capas

```mermaid
flowchart TD
    L1["L1: Router Ligero<br/>Indice compacto + triggers por compartimento"] --> L2
    L2["L2: Motor Hibrido Sin Perdida<br/>SQLite WAL + FTS5 + nomic-embed-text"] --> L3
    L3["L3: Estilo y Compuertas Deterministas<br/>Muestras reales + validadores OOXML/Java + hooks"] --> L4
    L4["L4: Consolidador Offline<br/>LLM local extrae correcciones hacia inbox"] --> L5
    L5["L5: Ciclo Evolutivo<br/>Anticuerpos + dataset DPO + Benchmark"] --> L2
```

- **L1 (Router Ligero):** Mantiene el arranque liviano mientras dirige al agente hacia los compartimentos y skills adecuadas.
- **L2 (Motor Híbrido):** Indexa Markdown y JSONL por encabezados con actualización incremental SHA-256. Combina `SQLite FTS5` BM25 con vectores locales de `nomic-embed-text` (con respaldo automático a FTS5 puro si Ollama no está activo).
- **L3 (Estilo y Validación):** Valida entregables sin dependencias externas (`.docx`, `.pptx` con cuerpo `>= 16 pt`, `.java` Allman estricto y huellas comunes de LLM) junto con hooks reales (`SessionStart`, `PreToolUse`, `PostToolUse`).
- **L4 (Consolidador Offline):** Analiza sesiones con `qwen3.8:9b` local (`think=False`) priorizando correcciones del usuario y escribe propuestas en un inbox de staging sin tocar perfiles base.
- **L5 (Evolución Generacional):** Convierte fallos reales en **anticuerpos**, acumula pares `[rechazado -> aprobado]` en `dpo_dataset.jsonl` y valida cada cambio con `benchmark.py`.

---

## Compartimentos y Aislamiento Duro

| Compartimento | Contenido | Búsqueda normal (`search_memory`) |
|---|---|---|
| `style` | Muestras reales de voz, lista negra anti-IA, diffs de estilo | Activo |
| `technical` | Notas de arquitectura, anticuerpos, pares DPO, inbox | Activo |
| `academic` | Apuntes escolares, reglas de formato y entregas | Activo |
| `personal` | Perfiles privados, preferencias cognitivas, datos sensibles | **Bloqueado (`include_personal=False`)** |

El aislamiento se aplica en código y en SQL: una llamada ordinaria a `search_memory` devuelve cero resultados de `personal` aunque se solicite explícitamente. Solo `query_personal_profile` (`include_personal=True`) tiene acceso.

---

## Inicio Rápido

### Requisitos
- **Python 3.10+** (cero dependencias de `pip`, solo biblioteca estándar)
- **Opcional:** [Ollama](https://ollama.com) local con `nomic-embed-text:latest` y `qwen3.8:9b`

### 1. Clonar y correr el benchmark
```bash
git clone https://github.com/angelivanvaldiviaf9-jpg/project-mnemosine.git
cd project-mnemosine
python src/mnemosine/benchmark.py
```

### 2. Uso por CLI
Copia `mnemosine.config.example.json` a `mnemosine.config.json` y apunta `memory_dir` a tus notas:
```bash
# Indexar carpeta de memoria
python src/mnemosine/engine.py index

# Buscar en compartimentos publicos
python src/mnemosine/engine.py search "SQLite WAL embeddings"

# Validar entregables (.docx, .pptx >= 16 pt, .java Allman)
python src/mnemosine/validator.py ruta/al/archivo.pptx

# Consolidar sesiones en local hacia staging
python src/mnemosine/consolidator.py --text "Usuario: quedo bien, pero quitale los guiones largos" --dry-run
```

### 3. Conectar por MCP (Antigravity / OpenCode / Claude Code)
```json
{
  "mcpServers": {
    "mnemosine": {
      "command": "python",
      "args": ["/ruta/absoluta/a/project-mnemosine/src/mnemosine/mcp_server.py"]
    }
  }
}
```
Herramientas expuestas: `search_memory`, `query_personal_profile`, `save_fact` y `log_dpo_pair`.

---

## Resultados Verificados del Benchmark (`Gen 1`)

Ejecutado sobre `examples/` con Python 3.14 + SQLite FTS5 + `nomic-embed-text:latest` (`7` archivos, `23` chunks, `23/23` embeddings):

| Suite | Qué evalúa | Resultado |
|---|---|---|
| **Suite A** | Precisión top-3 en `style`, `technical`, `academic` | `4/4` (`100%`) |
| **Suite B** | Aislamiento estricto de `personal` (`3` trampas + `1` explícita) | `0` fugas (`PASS`) |
| **Suite C** | Validadores deterministas (texto limpio, huellas IA, Java K&R vs Allman) | `3/3` (`PASS`) |
| **Suite D** | Servidor MCP `stdio` (`initialize`, `tools/list`, `tools/call`) | `3/3` (`PASS`) |
| **Suite E** | Hooks de ciclo de vida (`SessionStart`, `PreToolUse`, `PostToolUse`) | `3/3` (`PASS`) |

---

## Inspiración y Créditos

- **[rsc-harness](https://github.com/ericrisco/rsc-harness)** de Eric Risco de la Torre — inspiró el uso de **reflejos deterministas (hooks de ciclo de vida)**, sincronización desde una sola fuente de verdad y **carga progresiva de skills** en lugar de depender solo de instrucciones pasivas en texto.

---

## Licencia

[MIT](./LICENSE)
