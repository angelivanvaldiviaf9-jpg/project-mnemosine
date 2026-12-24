# Project Mnemosine

[Read in English](./README.md)

**Harness evolutivo de memoria en 5 capas para agentes de código IA (`v0.4.2`): Python 3.10+ stdlib puro, arranque con `mnemosine init` / `mnemosine doctor`, bases SQLite FTS5 aisladas físicamente (`user_version=3`, `BEGIN IMMEDIATE`) con namespaces estables `chunk_uid`, dirty-check fail-soft, recuperación active-first con corte score-gap, caché `seen_chunks` de sesión, curva de olvido, indexación incremental en appends, divulgación progresiva en 2 pasos, bucle L5 seguro con opt-in, destilación atómica con `supersedes` estricto por UID y `--batch-queue`, telemetría MCP rotada fuera del workspace, servidor MCP de 8 herramientas fail-closed (`mnemosine-mcp`) y perfiles opcionales de validación (`none`, `minimal`, `academic`).**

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

- **L1 (Router Ligero):** Mantiene el arranque debajo de 85 tokens (`<= 340` caracteres) mientras dirige al agente hacia los compartimentos, perfil cognitivo operativo (`cognitive-profile.md`), skills adecuadas y un aviso de 1 línea para `--batch-queue` cuando la cola alcanza su umbral (`8`).
- **L2 (Motor Híbrido):** Indexa Markdown (con partición atómica fila por fila en `antibodies.md`) y JSONL por encabezados con dirty-check fail-soft por `mtime_ns` + `size` (`user_version=3`), `write_tx` (`BEGIN IMMEDIATE`), SHA-256 incremental, rangos exactos de línea y 4 alcances (`one_off`, `recurring`, `global_rule`, `contextual_exception`). Usa `SQLite FTS5` con prefijo `*` (`len >= 4`), fallback LIKE sobre `text_norm`, filtrado active-first (conservando `pending` con `supersedes`), corte dinámico score-gap (`0.42` / piso `0.28`), stubs `seen_chunks` en `search_memory` (invalidados ante cambios de `validity`/`scope`/`heading`/`text`, nunca en `get_details`), curva de olvido para notas `one_off`, refuerzo por uso, deduplicación `max_per_file=2` y divulgación progresiva `search_index` -> `get_details`, separando físicamente `personal` en `mnemosine_personal.db` con redacción de secretos al escribir.
- **L3 (Style Compliance Validator y Hooks):** Valida entregables sin dependencias externas (`.docx` cuerpo + encabezados/pies, `.pptx` con cuerpo `>= 16 pt` y resolución de herencia en layout/master, `.java` Allman estricto ignorando comentarios multilínea `/* ... */`, límites anti zip-bomb y XML seguro con estado `UNVERIFIABLE`) junto con hooks de ciclo de vida (`SessionStart`, `PreToolUse`, `PostToolUse` y `Stop` que encola señales de corrección redactadas fuera del workspace).
- **L4 (Consolidador Cloud-First y Decay):** Filtra únicamente turnos del usuario (`user`/`human`, nunca asistente o tools), envuelve los datos en `<UNTRUSTED_TRANSCRIPT_DATA>` y `<ACTIVE_SUPERSEDES_CANDIDATES>` (limpiando caracteres zero-width), exige hechos atómicos telegráficos preservando literales técnicos, valida esquema JSON estricto y lista blanca de `supersedes` por UID público `pub:...` (tope de radio de impacto `3`), drena `consolidation_queue.jsonl` en lotes streaming acotados con multiset (`--batch-queue`), y ejecuta `--decay` / `--days 60` para archivar entradas vencidas y promover patrones entre sesiones distintas (`distinct_sessions >= 2`) solo con opt-in (`--promote-l5`).
- **L5 (Evolución Generacional y Telemetría):** Convierte fallos reales en **anticuerpos** atómicos por fila, acumula pares `[rechazado -> aprobado]` en `dpo_dataset.jsonl` (deduplicados, iniciando promovidos en utilidad `0.85`), inyecta guías activas con `get_task_guidance` envueltas en `<untrusted_memory_recall>`, aplica feedback por ítem (`+0.05` / `-0.05`) desde `PostToolUse`/`Stop`, registra **Episodic Cards** de 5 campos, detecta rutas rotas con `drift_scan`, registra telemetría MCP rotada sin consultas crudas (`mcp_telemetry.jsonl`) consultable con `engine.py stats` y valida cada cambio con `benchmark.py` (`Gen 3`).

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
mnemosine guidance "seguridad migracion sqlite" --config .mnemosine/mnemosine.config.json
mnemosine drift --config .mnemosine/mnemosine.config.json
mnemosine stats --config .mnemosine/mnemosine.config.json
mnemosine consolidate --batch-queue --extract-only
```
Todos los comandos también funcionan como `python -m mnemosine <comando>`.

Referencia: [`docs/configuration.md`](./docs/configuration.md) documenta cada clave de configuración, variable de entorno, el directorio de estado y las reglas de aislamiento; [`CHANGELOG.md`](./CHANGELOG.md) registra los cambios de comportamiento.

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

## Resultados Verificados de Benchmark y Pruebas (`v0.4.2` / `Gen 3`)

Ejecuta `python -W default -m unittest discover -s tests` para las **116** pruebas unitarias, de seguridad, concurrencia, recuperación, hooks, evolución, telemetría y adopción (en CI sobre Ubuntu y Windows con Python `3.10`-`3.13`, además de build de wheel y smoke tests de `pip install` + MCP fuera del repo). Benchmark ejecutado en directorios temporales aislados sobre `examples/` con SQLite FTS5 puro (`9` archivos, `36` chunks entre `academic`, `style`, `technical` y `personal` aislado):

| Suite | Qué evalúa | Resultado (`v0.4.2`) |
|---|---|---|
| **Suite A** | Recuperación FTS5 (10 queries + 4 multi-tema), `MRR`, `max_per_file=2`, contradicción/decay | `10/10` (`Recall@5 1.0`, `MRR 0.95`, `multi_topic_recall 1.0`, `1.29 ms` media) |
| **Suite B** | Aislamiento físico lectura + escritura, secretos y persistencia de `scope` | `0` filas personal en BD pública, `0` fugas (`PASS`) |
| **Suite C** | Style Compliance Validator (preset `academic`: prosa, Java `/* ... */`, `.docx` headers, fixtures V4.3) | `7/7` (`PASS`) |
| **Suite D** | Ahorro de tokens por divulgación progresiva y caché de sesión `seen_chunks` | `65.1%` progresiva (`193` vs `552`), `76.4%` seen cache (`133` vs `565`, `PASS`) |
| **Suite E** | MCP 8 herramientas fail-closed, cero colisión de IDs, `--decay` y hooks incl. `Stop` | `9/9` (`PASS`) |
| **Suite F** | Auditoría `drift_scan`, guía L5 atómica (`ANT-003`) y clamp de utilidad | `4/4` (`7` escaneados, `0` rotas, L5 `96` tokens, `PASS`) |

### Comparativa `v0.3.1` vs `v0.4.2`

| Métrica | `v0.3.1` | `v0.4.2` |
|---|---|---|
| Instalación y empaquetado | JSON manual + rutas a scripts | `pip install .`, `mnemosine init`, `mnemosine doctor`, `mnemosine-mcp` |
| Esquema / Transacción escritura | `user_version=2` (`DEFERRED`) | `user_version=3` (`mtime_ns`, `size`, `BEGIN IMMEDIATE`) |
| Tokens est. `search_memory` top-5 | `636` | `552` (`-13.2%` active-first + score-gap) |
| Tokens est. `search_index` | `214` | `193` (`65.1%` ahorro progresivo) |
| Tokens en turno repetido `search_memory` | `565` (reenvío completo) | `133` (`76.4%` ahorro con stub `seen_chunks`) |
| Calidad `Recall@5` / `MRR` | `1.0` / `0.95` | `1.0` / `0.95` (`multi_topic_recall 1.0`) |
| Latencia media (FTS5 puro) | `3.96 ms` | `1.29 ms` (incluye dirty-check fail-soft) |
| Fugas de aislamiento físico | `0` | `0` (`personal_in_public_db: 0`) |
| Pruebas automatizadas | Suite base CI | `116/116` (`0` `ResourceWarning`) |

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
