# Project Mnemosine

[Read in English](./README.md)

**Harness evolutivo de memoria en 5 capas para agentes de código IA (`v0.5.0`): Python 3.10+ stdlib puro, arranque con `mnemosine init` / `mnemosine doctor`, bases SQLite FTS5 aisladas físicamente (`user_version=3`, `BEGIN IMMEDIATE`) con namespaces estables `chunk_uid`, dirty-check fail-soft (`5.0 s` configurable), recuperación active-first single-JOIN con corte score-gap, `search_index` TSV compacto, dedup de overlap sin pérdida, caché `seen_chunks` cross-tool, curva de olvido, indexación incremental en appends, divulgación progresiva en 2 pasos, bucle L5 seguro con reglas de estilo por registro, validador anti-slop y estilometría bilingüe EN/ES (`--detect`, `--register`, `--style-profile`, `--custom-rules`, `--compare`), destilación atómica con `supersedes` estricto por UID y `--batch-queue`, telemetría MCP rotada fuera del workspace, servidor MCP de 8 herramientas fail-closed (`mnemosine-mcp`, `972` tokens est. de esquema) y perfiles opcionales de validación (`none`, `minimal`, `academic`).**

Nombrado en honor a *57 Mnemosyne* (asteroide y titánide de la memoria), **Project Mnemosine** funciona como una estrella central dentro de una **Constelación** modular de herramientas para agentes. En lugar de inflar prompts en cada sesión o dejar que los modelos mezclen datos sensibles, Mnemosine conserva la memoria íntegra sin pérdida, recupera solo los fragmentos exactos que ocupa el turno actual y evita regresiones entre generaciones.

---

## Por qué este sistema

Los agentes sin estado suelen fallar en tres frentes:
1. **Resúmenes con pérdida:** Comprimir notas técnicas o muestras de escritura destruye los matices de un estilo propio.
2. **Reglas ignoradas:** Depender de instrucciones en texto plano ("recuerda hacer X") falla cuando el modelo se distrae o intenta saltarse restricciones.
3. **Fugas de privacidad:** Guardar apuntes personales y técnicos en una sola base o en un mismo inbox compartido expone contexto privado aunque la lectura tenga filtros.

Mnemosine resuelve esto combinando **recuperación atómica sin pérdida**, **aislamiento físico en dos bases SQLite**, **validadores deterministas**, **redacción automática de secretos** y un **ciclo evolutivo cloud-first**.

---

## Arquitectura de 5 Capas

```mermaid
flowchart TD
    L1["L1: Router Ligero (Índice compacto + triggers por compartimento)"] --> L2
    L2["L2: Motor Sin Pérdida (SQLite WAL + FTS5 + BD Personal Física)"] --> L3
    L3["L3: Style Compliance Validator y Hooks (Muestras + OOXML/Java + Reflejos)"] --> L4
    L4["L4: Consolidador Cloud-First (Solo role=user + delimitadores no confiables)"] --> L5
    L5["L5: Ciclo Evolutivo (Anticuerpos + dataset DPO + Benchmark)"] --> L2
```

- **L1 (Router Ligero):** Mantiene el arranque debajo de 85 tokens (`<= 340` caracteres) mientras dirige al agente hacia los compartimentos, perfil cognitivo operativo (`cognitive-profile.md`), skills adecuadas y un aviso de 1 línea para `--batch-queue` cuando la cola alcanza su umbral (`8`).
- **L2 (Motor Híbrido):** Indexa Markdown (con partición atómica fila por fila en `antibodies.md`) y JSONL por encabezados con dirty-check fail-soft por `mtime_ns` + `size` (`user_version=3`, `dirty_check_cooldown_sec: 5.0` configurable), índice parcial `idx_chunks_supersedes` (resolución SQL indexada y por lotes en `supersedes`), `write_tx` (`BEGIN IMMEDIATE`), SHA-256 incremental, rangos exactos de línea y 4 alcances (`one_off`, `recurring`, `global_rule`, `contextual_exception`). Usa `SQLite FTS5` en un solo `JOIN` reusando `text_norm` (omitiendo `embedding` sin vectores, prefijo `*` para `len >= 4`, fallback LIKE sobre `text_norm`), filtrado active-first (conservando `pending` con `supersedes`), corte dinámico score-gap (`0.42` / piso `0.28`), `_record_usage` rápido y seguro (`NORMAL` solo en `wal`, `FULL` en rollback), `search_index` TSV de 8 columnas con proyección `preview_only` y recorte seguro del título repetido, dedup de overlap exacto por `(path, validity, compartment)`, stubs `seen_chunks` alimentados también por `get_details` (nunca `personal` ni bloques truncados, invalidados ante cambios de `validity`/`scope`/`heading`/`text`), curva de olvido para notas `one_off`, refuerzo por uso, deduplicación `max_per_file=2` y divulgación progresiva `search_index` -> `get_details`, separando físicamente `personal` en `mnemosine_personal.db` con redacción de secretos al escribir.
- **L3 (Style Compliance Validator y Hooks):** Valida entregables sin dependencias externas (`.docx` cuerpo + encabezados/pies + detección de índice simulado en tabla y abuso de recuadros laterales, `.pptx` con cuerpo `>= 16 pt`, herencia layout/master y verificación de idioma `en-*` en español, `.xlsx` hojas vacías + errores `#REF!`/`#DIV/0!`, Markdown/LaTeX fences/math/entornos sin cerrar + `\ref` huérfanos + enlaces locales rotos, `.java` Allman estricto ignorando comentarios multilínea `/* ... */`, límites anti zip-bomb y XML seguro con estado `UNVERIFIABLE`), motor anti-slop y estilometría bilingüe EN/ES (`style_detect.py`: `--explain`, burstiness, monotonía de párrafos, MATTR O(N), tríadas forzadas, hedging, registros, perfiles de voz, reglas custom anti-ReDoS y `--compare`), junto con hooks de ciclo de vida (`SessionStart`, `PreToolUse`, `PostToolUse` con `validator_detect_in_hooks` opcional y `Stop`).
- **L4 (Consolidador Cloud-First y Decay):** Filtra únicamente turnos del usuario (`user`/`human`, nunca asistente o tools), envuelve los datos en `<UNTRUSTED_TRANSCRIPT_DATA>` y `<ACTIVE_SUPERSEDES_CANDIDATES>` (limpiando caracteres zero-width), exige hechos atómicos telegráficos preservando literales técnicos, valida esquema JSON estricto y lista blanca de `supersedes` por UID público `pub:...` (tope de radio de impacto `3`), drena `consolidation_queue.jsonl` en lotes streaming acotados con multiset (`--batch-queue`), y ejecuta `--decay` / `--days 60` para archivar entradas vencidas y promover patrones entre sesiones distintas (`distinct_sessions >= 2`) solo con opt-in (`--promote-l5`).
- **L5 (Evolución Generacional y Telemetría):** Convierte fallos reales en **anticuerpos** atómicos por fila, acumula pares `[rechazado -> aprobado]` en `dpo_dataset.jsonl` (deduplicados, iniciando promovidos en utilidad `0.85`), inyecta guías activas con `get_task_guidance` envueltas en `<untrusted_memory_recall>`, aplica feedback por ítem (`+0.05` / `-0.05`) desde `PostToolUse`/`Stop`, registra **Episodic Cards** de 5 campos, detecta rutas rotas con `drift_scan`, registra telemetría MCP rotada sin consultas crudas (`mcp_telemetry.jsonl`) consultable con `mnemosine stats` y valida cada cambio con `benchmark.py` (`Gen 3`).

---

## Aislamiento Físico y MCP Fail-Closed

| Compartimento | Contenido | Almacenamiento y Acceso MCP por Defecto |
|---|---|---|
| `style` | Muestras reales de voz, lista negra estilística, diffs | `mnemosine.db` (Lectura/Escritura activa) |
| `technical` | Notas de arquitectura, anticuerpos, pares DPO, inbox | `mnemosine.db` (Lectura/Escritura activa) |
| `academic` | Apuntes escolares, reglas de formato y entregas | `mnemosine.db` (Lectura/Escritura activa) |
| `personal` | Perfiles privados, preferencias cognitivas, datos sensibles | `mnemosine_personal.db` (**Bloqueado: Read=0, Write=0**) |

El aislamiento se cumple tanto al leer como al escribir:
- `search_memory` nunca abre `mnemosine_personal.db` y descarta `personal` aunque se solicite.
- `save_fact` enruta cada compartimento a su propio inbox (`inbox_by_compartment`), bloquea anticuerpos en `personal`, redacta llaves/tokens (`sk-`, `ghp_`, `AIza`, `Bearer`, bloques PEM, credenciales en URLs) y valida que `classify_compartment()` coincida antes de escribir.
- `query_personal_profile` y la escritura `personal` en `save_fact` están **bloqueadas por defecto (`fail-closed`)** salvo que se habiliten de forma explícita con `MNEMOSINE_ALLOW_PERSONAL_READ=1` / `--allow-personal-read` y `MNEMOSINE_ALLOW_PERSONAL_WRITE=1` / `--allow-personal-write`.
- Los identificadores de chunk van con namespace (`pub:<hex>` / `priv:<hex>`). Los enteros sin prefijo siempre resuelven contra la base pública, así que un handle público nunca devuelve contenido personal; solo caen en la base personal cuando ningún chunk público tiene ese id y la lectura personal está habilitada (con aviso). Prefiere los UIDs al llamar a `get_details`.

---

## Inicio Rápido (Menos de 2 Minutos)

Requiere **Python 3.10+** (cero dependencias de `pip`; biblioteca estándar pura).

### 1. Instalar
```bash
pip install .
# O directo desde GitHub:
# pip install git+https://github.com/angelivanvaldiviaf9-jpg/project-mnemosine.git
```
> Todavía no hay release en PyPI: `pip install mnemosine` instala un paquete **distinto** de terceros.
> Instala desde este repositorio hasta que exista un release.

### 2. Inicializar y Verificar
```bash
mnemosine init --dir .mnemosine
mnemosine doctor --config .mnemosine/mnemosine.config.json
```
`mnemosine init` crea `.mnemosine/memory/{style,technical,academic,personal}`, genera un `.mnemosine/mnemosine.config.json` mínimo con `validator_profile: "minimal"` y `personal/` bloqueado por defecto, sugiere las líneas de `.gitignore` (o las añade con `--update-gitignore`) e imprime el bloque MCP listo para pegar.

### 3. Conectar tu Cliente MCP (Antigravity / OpenCode / Claude Code)
Pega el bloque impreso en `mcp_config.json` o `opencode.jsonc`:
```json
{
  "mcpServers": {
    "mnemosine": {
      "command": "mnemosine-mcp",
      "env": {
        "MNEMOSINE_CONFIG": "/ruta/absoluta/a/.mnemosine/mnemosine.config.json",
        "MNEMOSINE_ALLOW_PERSONAL_READ": "0",
        "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0"
      }
    }
  }
}
```
Herramientas expuestas (`8`): `search_memory`, `search_index`, `get_details`, `get_task_guidance`, `query_personal_profile`, `save_fact`, `log_dpo_pair` y `save_episode`.

### Comandos Diarios de CLI
```bash
mnemosine index --config .mnemosine/mnemosine.config.json
mnemosine search "SQLite WAL FTS5" --config .mnemosine/mnemosine.config.json
mnemosine search-index "decisiones arquitectura" --top-k 5 --config .mnemosine/mnemosine.config.json
mnemosine details pub:<16hex> --max-tokens 1200 --config .mnemosine/mnemosine.config.json
mnemosine guidance "seguridad migración sqlite" --register technical --config .mnemosine/mnemosine.config.json
mnemosine validate borrador.md --detect --explain --register academic --min-score 80
mnemosine validate --build-style-profile .mnemosine/memory/style --out voz.json
mnemosine validate --compare antes.md despues.md --register academic --style-profile voz.json
mnemosine gc --dry-run --prune-runtime-state --config .mnemosine/mnemosine.config.json
mnemosine watch --interval 2.0 --config .mnemosine/mnemosine.config.json
mnemosine drift --config .mnemosine/mnemosine.config.json
mnemosine stats --config .mnemosine/mnemosine.config.json
mnemosine consolidate --batch-queue --extract-only --config .mnemosine/mnemosine.config.json
```
Todos los comandos también funcionan como `python -m mnemosine <comando>`.

Referencia: [`docs/architecture.md`](./docs/architecture.md) describe la arquitectura de 5 capas y el esquema SQLite, [`docs/mcp-and-cli-reference.md`](./docs/mcp-and-cli-reference.md) documenta cada herramienta MCP y comando CLI, [`docs/security-and-isolation.md`](./docs/security-and-isolation.md) detalla los límites de confianza y blindaje, [`docs/configuration.md`](./docs/configuration.md) documenta cada clave de configuración y variable de entorno, y [`CHANGELOG.md`](./CHANGELOG.md) registra los cambios de comportamiento.

---

## Presets Opcionales y Skills

Project Mnemosine funciona primero como motor universal de memoria. Las reglas académicas o de estilo son opcionales mediante `validator_profile` (`MNEMOSINE_VALIDATOR_PROFILE` o `--profile`):

| Perfil | Comportamiento |
|---|---|
| `none` | Omite validación (`status: "SKIPPED"`, nunca altera utilidad L5). |
| `minimal` | Default en `mnemosine init`. Revisa únicamente integridad y seguridad estructural (límites OOXML/ZIP bomb, XXE, archivos corruptos o cifrados -> `UNVERIFIABLE`). |
| `academic` | Preset completo opt-in: lista negra anti-IA (guiones largos, comillas angulares, disclaimers defensivos), `.docx` cuerpo + encabezados/pies, `.pptx` cuerpo `>= 16 pt` con herencia de layout/master y llaves Java Allman. |

- **Hooks de ciclo de vida (`templates/hooks/`):** Copia los `*.py` junto a la configuración de tu harness y fusiona los comandos `SessionStart`/`PreToolUse`/`PostToolUse`/`Stop` de `hooks.example.json` (payloads de Antigravity y Claude Code, respetando `validator_profile`). Los hooks importan primero el paquete instalado `mnemosine` y verifican que sea este proyecto. `guard_destructive.py` es una denylist **orientativa** que pide confirmación ante comandos destructivos comunes, no un sandbox.
- **Skills progresivas (`templates/skills/`):** Skills opcionales (redacción académica, TOC en Word, legibilidad PPTX, Java Allman) desacopladas del servidor base.
- **Endpoint opcional de consolidación/embeddings:** Configura `MNEMOSINE_CONSOLIDATOR_API_URL` y `MNEMOSINE_CONSOLIDATOR_MODEL` para API HTTPS compatible con OpenAI, o usa `--legacy-ollama` en loopback (`http://127.0.0.1:11434`).

---

## Resultados Verificados de Benchmark y Pruebas (`v0.5.0` / `Gen 3`)

Ejecuta `python -W default -m unittest discover -s tests` para las **191** pruebas unitarias, de seguridad, concurrencia, recuperación, hooks, evolución, telemetría, adopción, eficiencia, calibración, mantenimiento, rendimiento y pruebas hostiles (en CI sobre Ubuntu y Windows con Python `3.10`-`3.13`, además de build de wheel y smoke tests de `pip install` + MCP fuera del repo). Benchmark ejecutado en directorios temporales aislados sobre `examples/` con SQLite FTS5 puro (`9` archivos, `36` chunks entre `academic`, `style`, `technical` y `personal` aislado) en Windows NTFS:

| Suite | Qué evalúa | Resultado (`v0.5.0`) |
|---|---|---|
| **Suite A** | Recuperación FTS5 (10 queries + 4 multi-tema), `MRR`, `max_per_file=2`, contradicción/decay | `10/10` (`Recall@5 1.0`, `MRR 0.95`, `multi_topic_recall 1.0`, `5.40 ms` media, `15.83 ms` con `record_usage=True`) |
| **Suite B** | Aislamiento físico lectura + escritura, secretos y persistencia de `scope` | `0` filas personal en BD pública, `0` fugas (`PASS`) |
| **Suite C** | Style Compliance y Anti-Slop V5.0 (prosa, Java `/* ... */`, estructura `.docx`/`.xlsx`/Markdown, separación EN/ES, fences técnicos, perfil de voz) | `13/13` (brecha `55.0` pts, técnico `98.0`, match voz `100.0`, `PASS`) |
| **Suite D** | `MCP_TOOLS` compacto, divulgación progresiva TSV y caché de sesión `seen_chunks` | `MCP_TOOLS 972` tok, `66.5%` progresiva (`169` vs `506`), `80.2%` seen cache (`103` vs `519`, `PASS`) |
| **Suite E** | MCP 8 herramientas fail-closed, cero colisión de IDs, `--decay` y hooks incl. `Stop` | `9/9` (`PASS`) |
| **Suite F** | Auditoría `drift_scan`, guía L5 atómica, clamp de utilidad, `gc` dry-run y ciclo `watch` | `6/6` (`7` escaneados, `0` rotas, L5 `96` tokens, `PASS`) |

### Comparativa `v0.3.1` vs `v0.4.3` vs `v0.5.0`

| Métrica | `v0.3.1` | `v0.4.3` | `v0.5.0` |
|---|---|---|---|
| Instalación y empaquetado | JSON manual + rutas a scripts | `pip install .`, `mnemosine init`/`doctor` | `pip install .`, `mnemosine init`/`doctor` |
| Esquema / Transacción escritura | `user_version=2` (`DEFERRED`) | `user_version=3` + `idx_chunks_supersedes` | `user_version=3` + `idx_chunks_supersedes` |
| Tokens est. `MCP_TOOLS` | `~1,452` | `952` (`-34.4%`) | `972` (`<= 1,000`, +`register`) |
| Tokens est. `search_memory` top-5 | `636` | `506` (`-20.4%` vs `v0.3.1`) | `506` (`66.5%` prog TSV) |
| Capa anti-slop y voz | Solo lista negra regex | Solo lista negra regex | `--detect` EN/ES, registros, perfiles, `--compare` |
| Tokens en turno repetido `search_memory` | `565` (reenvío completo) | `103` (`80.2%` ahorro) | `103` (`80.2%` ahorro) |
| Latencia con `record_usage=True` (Win NTFS) | n/a | `15.43 ms` | `15.83 ms` |
| Latencia media sin uso (FTS5 puro) | `3.96 ms` | `5.89 ms` Win NTFS | `5.40 ms` Win NTFS |
| Fugas de aislamiento físico | `0` | `0` (`personal_in_public_db: 0`) | `0` (`personal_in_public_db: 0`) |
| Pruebas automatizadas | Suite base CI | `125/125` (`0` `ResourceWarning`) | `191/191` (`0` `ResourceWarning`) |

---

## Inspiración y Créditos

- **[rsc-harness](https://github.com/ericrisco/rsc-harness)** de Eric Risco de la Torre: inspiró el uso de **reflejos deterministas (hooks de ciclo de vida)**, sincronización desde una sola fuente de verdad y **carga progresiva de skills** en lugar de depender solo de instrucciones pasivas en texto.
- **[rohitg00/agentmemory](https://github.com/rohitg00/agentmemory)**: inspiró la **limpieza automática de secretos en escritura** antes de guardar recuerdos en disco.
- **[thedotmack/claude-mem](https://github.com/thedotmack/claude-mem)**: inspiró la **divulgación progresiva en 2 pasos** (`search_index` -> `get_details`) para ahorrar tokens antes de traer fragmentos completos.
- **[ipiton/agent-memory-mcp](https://github.com/ipiton/agent-memory-mcp)**: inspiró los **alcances explícitos**, la **separación de chunks** y la ponderación por utilidad.
- **[Emmimal/memory-decay-engine](https://github.com/Emmimal/memory-decay-engine)**: inspiró la **curva de olvido por vida media** para observaciones temporales `one_off` y el refuerzo por reutilización.

---

## Licencia

[MIT](./LICENSE)
