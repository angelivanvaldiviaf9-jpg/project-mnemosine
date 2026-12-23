# Project Mnemosine

[Read in English](./README.md)

**Harness evolutivo de memoria en 5 capas para agentes de código IA (`v0.3.1`): Python stdlib puro, bases SQLite FTS5 aisladas físicamente (`user_version=2`) con namespaces estables `chunk_uid`, curva de olvido, indexación incremental en appends, divulgación progresiva en 2 pasos, guía L5 atómica, cartas episódicas, detector de drift, servidor MCP de 8 herramientas fail-closed y Style Compliance Validator.**

Nombrado en honor a *57 Mnemosyne* (asteroide y titanide de la memoria), **Project Mnemosine** funciona como una estrella central dentro de una **Constelacion** modular de herramientas para agentes. En lugar de inflar prompts en cada sesion o dejar que los modelos mezclen datos sensibles, Mnemosine conserva la memoria integra sin perdida, recupera solo los fragmentos exactos que ocupa el turno actual y evita regresiones entre generaciones.

---

## Por que este sistema

Los agentes sin estado suelen fallar en tres frentes:
1. **Resumenes con perdida:** Comprimir notas tecnicas o muestras de escritura destruye los matices de un estilo propio.
2. **Reglas ignoradas:** Depender de instrucciones en texto plano ("recuerda hacer X") falla cuando el modelo se distrae o intenta saltarse restricciones.
3. **Fugas de privacidad:** Guardar apuntes personales y tecnicos en una sola base o en un mismo inbox compartido expone contexto privado aunque la lectura tenga filtros.

Mnemosine resuelve esto combinando **recuperacion atomica sin perdida**, **aislamiento fisico en dos bases SQLite**, **validadores deterministas**, **redaccion automatica de secretos** y un **ciclo evolutivo cloud-first**.

---

## Arquitectura de 5 Capas

```mermaid
flowchart TD
    L1["L1: Router Ligero (Indice compacto + triggers por compartimento)"] --> L2
    L2["L2: Motor Sin Perdida (SQLite WAL + FTS5 + BD Personal Fisica)"] --> L3
    L3["L3: Style Compliance Validator y Hooks (Muestras + OOXML/Java + Reflejos)"] --> L4
    L4["L4: Consolidador Cloud-First (Solo role=user + delimitadores no confiables)"] --> L5
    L5["L5: Ciclo Evolutivo (Anticuerpos + dataset DPO + Benchmark)"] --> L2
```

- **L1 (Router Ligero):** Mantiene el arranque liviano mientras dirige al agente hacia los compartimentos, perfil cognitivo operativo (`cognitive-profile.md`) y skills adecuadas.
- **L2 (Motor Hibrido):** Indexa Markdown (con particion atomica fila por fila en `antibodies.md`) y JSONL por encabezados con SHA-256 incremental, rangos exactos de linea y 4 alcances (`one_off`, `recurring`, `global_rule`, `contextual_exception`). Usa `SQLite FTS5` con prefijo `*` (`len >= 4`), curva de olvido para notas `one_off`, refuerzo por uso, deduplicacion `max_per_file=2` y divulgacion progresiva `search_index` -> `get_details`, separando fisicamente `personal` en `mnemosine_personal.db` con redaccion de secretos al escribir.
- **L3 (Style Compliance Validator y Hooks):** Valida entregables sin dependencias externas (`.docx` cuerpo + encabezados/pies, `.pptx` con cuerpo `>= 16 pt` y resolución de herencia en layout/master, `.java` Allman estricto ignorando comentarios multilínea `/* ... */`, límites anti zip-bomb y XML seguro con estado `UNVERIFIABLE`) junto con hooks de ciclo de vida (`SessionStart`, `PreToolUse`, `PostToolUse` con retroalimentación visible).
- **L4 (Consolidador Cloud-First y Decay):** Filtra unicamente turnos del usuario (`user`/`human`, nunca asistente o tools), envuelve los datos en `<UNTRUSTED_TRANSCRIPT_DATA>`, valida esquema JSON estricto, enruta hacia el inbox de cada compartimento mediante `--extract-only` / `--apply-json` y ejecuta `--decay` / `--days 60` para marcar entradas vencidas como `[historical]` y detectar patrones repetidos.
- **L5 (Evolucion Generacional y Cartas Episodicas):** Convierte fallos reales en **anticuerpos** atomicos por fila, acumula pares `[rechazado -> aprobado]` en `dpo_dataset.jsonl`, inyecta guias activas con `get_task_guidance` ponderadas por utilidad (`[0.3, 2.0]`), registra **Episodic Cards** de 5 campos, detecta rutas rotas con `drift_scan` y valida cada cambio con `benchmark.py` (`Gen 3`).

---

## Aislamiento Fisico y MCP Fail-Closed

| Compartimento | Contenido | Almacenamiento y Acceso MCP por Defecto |
|---|---|---|
| `style` | Muestras reales de voz, lista negra estilistica, diffs | `mnemosine.db` (Lectura/Escritura activa) |
| `technical` | Notas de arquitectura, anticuerpos, pares DPO, inbox | `mnemosine.db` (Lectura/Escritura activa) |
| `academic` | Apuntes escolares, reglas de formato y entregas | `mnemosine.db` (Lectura/Escritura activa) |
| `personal` | Perfiles privados, preferencias cognitivas, datos sensibles | `mnemosine_personal.db` (**Bloqueado: Read=0, Write=0**) |

El aislamiento se cumple tanto al leer como al escribir:
- `search_memory` nunca abre `mnemosine_personal.db` y descarta `personal` aunque se solicite.
- `save_fact` enruta cada compartimento a su propio inbox (`inbox_by_compartment`), bloquea anticuerpos en `personal`, redacta llaves/tokens (`sk-`, `ghp_`, `AIza`, `Bearer`, bloques PEM, credenciales en URLs) y valida que `classify_compartment()` coincida antes de escribir.
- `query_personal_profile` y la escritura `personal` en `save_fact` estan **bloqueadas por defecto (`fail-closed`)** salvo que se habiliten de forma explicita con `MNEMOSINE_ALLOW_PERSONAL_READ=1` / `--allow-personal-read` y `MNEMOSINE_ALLOW_PERSONAL_WRITE=1` / `--allow-personal-write`.

---

## Inicio Rapido

### Requisitos
- **Python 3.10+** (cero dependencias de `pip`, solo biblioteca estandar)
- **Opcional:** Endpoint HTTPS en nube OpenAI-compatible (`MNEMOSINE_CONSOLIDATOR_API_URL` / `MNEMOSINE_CONSOLIDATOR_MODEL`) u Ollama local en loopback (`http://127.0.0.1:11434`) para embeddings/consolidación opcional cuando se habilita explícitamente

### 1. Clonar y correr el benchmark
```bash
git clone https://github.com/angelivanvaldiviaf9-jpg/project-mnemosine.git
cd project-mnemosine
python src/mnemosine/benchmark.py
```

### 2. Uso por CLI
Copia `mnemosine.config.example.json` a `mnemosine.config.json` y apunta `memory_dir` a tus notas:
```bash
# Indexar carpeta de memoria en BD publica y personal separadas
python src/mnemosine/engine.py index

# Buscar en compartimentos publicos (FTS5 por prefijo, cero GPU)
python src/mnemosine/engine.py search "SQLite WAL FTS5"

# Divulgacion progresiva en 2 pasos (indice ligero primero, detalles por ID)
python src/mnemosine/engine.py search-index "writing style typography" --top-k 5
python src/mnemosine/engine.py details 1 2 --max-tokens 1200

# Guia activa L5 por tarea y auditoria de rutas rotas (drift)
python src/mnemosine/engine.py guidance "pptx slide typography 16 pt"
python src/mnemosine/engine.py drift

# Validar entregables (.docx cuerpo + headers, .pptx >= 16 pt, .java Allman)
python src/mnemosine/validator.py ruta/al/archivo.pptx

# Extraer paquete delimitado, aplicar JSON validado o revisar caducidad en inboxes
python src/mnemosine/consolidator.py --text "quedo bien, pero quitale los guiones largos" --extract-only
python src/mnemosine/consolidator.py --apply-json '{"new_facts":[{"compartment":"style","project":"docs","fact":"evitar guiones largos","scope":"global_rule"}],"dpo_pairs":[],"antibodies":[]}' --dry-run
python src/mnemosine/consolidator.py --decay --days 60 --dry-run
```

### 3. Conectar por MCP (Antigravity / OpenCode / Claude Code)
```json
{
  "mcpServers": {
    "mnemosine": {
      "command": "python",
      "args": ["/ruta/absoluta/a/project-mnemosine/src/mnemosine/mcp_server.py"],
      "env": {
        "MNEMOSINE_ALLOW_PERSONAL_READ": "0",
        "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0"
      }
    }
  }
}
```
Herramientas expuestas (`8`): `search_memory`, `search_index`, `get_details`, `get_task_guidance`, `query_personal_profile`, `save_fact`, `log_dpo_pair` y `save_episode`.

---

## Resultados Verificados de Benchmark y Pruebas (`v0.3.1` / `Gen 3`)

Ejecuta `python -m unittest discover -s tests -v` para las pruebas unitarias, de seguridad, concurrencia, recuperación y hooks (también en CI en Ubuntu y Windows mediante `.github/workflows/ci.yml`). Benchmark ejecutado en directorios temporales aislados sobre `examples/` con SQLite FTS5 puro (`9` archivos, `36` chunks entre `academic`, `style`, `technical` y `personal` aislado):

| Suite | Que evalua | Resultado |
|---|---|---|
| **Suite A** | Recuperacion FTS5 (10 queries), `MRR`, `max_per_file=2`, contradiccion/decay | `10/10` (`Recall@5 1.0`, `MRR 0.95`, `3.96 ms` media) |
| **Suite B** | Aislamiento fisico lectura + escritura, secretos y persistencia de `scope` | `0` filas personal en BD publica, `0` fugas (`PASS`) |
| **Suite C** | Style Compliance Validator (prosa, Java `/* ... */`, `.docx` headers, fixtures V4.3) | `7/7` (`PASS`) |
| **Suite D** | Ahorro de tokens por divulgacion progresiva (`search_index` vs `search_memory` top-5) | `66.3%` de ahorro (`214` vs `636` tokens est., `PASS`) |
| **Suite E** | MCP 8 herramientas fail-closed, cero colision de IDs, `--decay` y hooks | `8/8` (`PASS`) |
| **Suite F** | Auditoria `drift_scan`, guia L5 atomica (`ANT-003`) y clamp de utilidad | `4/4` (`7` escaneados, `0` rotas, L5 `96` tokens, `PASS`) |

---

## Inspiracion y Creditos

- **[rsc-harness](https://github.com/ericrisco/rsc-harness)** de Eric Risco de la Torre: inspiro el uso de **reflejos deterministas (hooks de ciclo de vida)**, sincronizacion desde una sola fuente de verdad y **carga progresiva de skills** en lugar de depender solo de instrucciones pasivas en texto.
- **[rohitg00/agentmemory](https://github.com/rohitg00/agentmemory)**: inspiro la **limpieza automatica de secretos en escritura** antes de guardar recuerdos en disco.
- **[thedotmack/claude-mem](https://github.com/thedotmack/claude-mem)**: inspiro la **divulgacion progresiva en 2 pasos** (`search_index` -> `get_details`) para ahorrar tokens antes de traer fragmentos completos.
- **[ipiton/agent-memory-mcp](https://github.com/ipiton/agent-memory-mcp)**: inspiro los **alcances explicitos**, la **separacion de chunks** y la ponderacion por utilidad.
- **[Emmimal/memory-decay-engine](https://github.com/Emmimal/memory-decay-engine)**: inspiro la **curva de olvido por vida media** para observaciones temporales `one_off` y el refuerzo por reutilizacion.

---

## Licencia

[MIT](./LICENSE)
