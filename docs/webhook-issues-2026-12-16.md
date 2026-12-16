# Webhook-Analyse: offene Issues → Taskliste

Stand: 2026-12-16 · Quelle: `~/.hermes/state.db`, Rolle `user`, Betreff `Webhook delivery: mesh-events`
Rohdump: `~/.hermes/cache/scratch/webhooks.jsonl` (1 588 Nachrichten, 4,6 Mio. Zeichen)

## Zahlen

| Kennzahl | Wert |
|---|---|
| Webhook-Nachrichten | 1 588 (11.–16.12.2026) |
| davon „substantivisch“ (ohne Working-Status) | 1 356 |
| verschiedene Task-IDs | 181 |
| Zustellungen pro Task (Maximum) | 116 (`1a27f991305cce5144a98fa`) |
| Reports über bereits CANCELLED Tasks | 468 |
| Urteile „ignorieren“ / „retry“ / „fix“ | 484 / 98 / 4 |
| Verteilung | 11.12. 113 · 12.12. 879 · 13.12. 362 · 14.12. 41 · 16.12. 193 |

Kernbefund: Das Volumen ist **kein Task-Volumen**, sondern ein Zustellproblem. 1 588 Nachrichten
für 181 Tasks heißt 8,8 Zustellungen pro Task; ein einzelner Task hat 116 mal denselben Zustand
gemeldet. 468 Nachrichten (29 %) untersuchten Tasks, die ein Mensch bewusst abgebrochen hatte —
Ergebnis in 484 Fällen „ignorieren“. Der Agent hat also rund ein Drittel seiner Webhook-Arbeit
in die Bestätigung investiert, dass ein manueller Cancel kein Incident ist.

## Fehlerbilder (aus den Nachrichten extrahiert)

| Signatur | Treffer |
|---|---|
| `coder timed out after <n>s` | 41 |
| `backend returned an empty answer (finish_reason=…)` | 38 |
| `All connection attempts failed` | 19 + 7 (agent error) |
| `planner timed out after <n>s` | 15 |
| `ECONNREFUSED` / `ConnectionRefusedError` | 19 / 14 |
| `fanout: a subtask failed or was cancelled` | 4 |
| `nats: permissions violation for publish to …` | 6 |
| `nats: no servers available for connection` | 3 |
| `no VRAM is left for the expert cache` | 10 |
| `finish_reason=length` (Reasoning-Budget erschöpft) | 33 |
| `wait_input` | 130 |
| `backlog_exhausted` | 52 |

## Taskliste

### W-1 — Webhook dedupliziert und filtert Ereignisse (P0)
**Befund:** 1 588 Zustellungen / 181 Tasks, max. 116 pro Task; 468 Reports über CANCELLED.
**Fix:** Subscription sendet nur noch bei `state ∈ {FAILED, STUCK}` oder `WAIT_INPUT` älter als
30 min. Dedupe-Key `task_id:state:error_class`, eine Zustellung pro Key und 6 h. `CANCELLED`
(By human/operator) wird nur geloggt, nie als Nachricht erzeugt.
**Akzeptanz:** Replay der 1 588 Nachrichten durch den Filter → ≤ 60 Zustellungen, 0 für CANCELLED;
Unit-Test für Dedupe (zwei gleiche Events in 10 s → eine Zustellung).

### W-2 — Claim prüft Backend-Health, nicht nur den Roster (P0)
**Befund:** 45 Nachrichten mit Connection-Fehlern, 38 mit „Backend DOWN“, obwohl der Task
geclaimt und gestartet wurde. Der Roster meldet Lanes, deren Backend nicht antwortet.
**Fix:** Vor dem Claim ein `GET /v1/models` mit 1 s Timeout gegen die Lane; schlägt er fehl, ist
die Lane `blocked:lane` statt „claimed“. Der Roster bewirbt nur tatsächlich servierte Modelle,
keine Disk-Modelle.
**Akzeptanz:** Test mit totem Backend → Task bleibt `blocked:lane`, `attempt` unverändert
(deckt sich mit T3.19); `roster` zeigt die Lane als `unready` mit Grund.

### W-3 — Ein VRAM-Slot, ein MoE: Arbiter statt Gleichzeitigkeit (P0)
**Befund:** `strata-qwen4` belegt 13,3 GB + 14,3 GB, `qwen36` passt nicht mehr daneben; der
Startversuch 18:24 starb mit `no VRAM is left for the expert cache` (10 Treffer). Zwei 35B-MoE
auf 2×16 GB sind strukturell unmöglich.
**Fix:** Ein Modell-Manager-Lock pro GPU-Paar; Start eines zweiten Backends wartet (Queue) oder
evakuiert das erste geordnet. Planner- und Coder-Route dürfen nicht gleichzeitig zwei große
MoE verlangen — Route wird serialisiert, nicht „rotated“.
**Akzeptanz:** Zwei Startanfragen in Folge → zweite wartet mit Grund `vram-slot-busy`, kein OOM;
Journal zeigt Eviction → Start → Serve in dieser Reihenfolge.

### W-4 — Kein Auto-Restart durch Event-Agenten (P0)
**Befund:** `strata-qwen4` wurde um 17:10, 18:04 und 18:24 vom Mesh-Events-Agenten gestartet,
nachdem er FAILED-Tasks sah; der dritte Start starb 48 s später an VRAM. Der Agent erzeugte
damit selbst die nächste Fehlerwelle.
**Fix:** Event-Agent hat kein Startrecht. Backend-Starts nur über LLauncher mit
VRAM-Vorbedingung; ein fehlgeschlagener Start wird als `blocked:backend` gemeldet, nicht wiederholt.
**Akzeptanz:** FAILED-Event auf totem Backend → 0 Startversuche im Journal, eine Meldung.

### W-5 — Timeout ist ein Stillstand, kein Fehlschlag (P1)
**Befund:** 41 Coder- und 15 Planner-Timeouts (u. a. `coder timed out after 2430s`); jeder
verbraucht einen Versuch, obwohl der Prozess weiterlief.
**Fix:** Fortschritts-Heartbeat pro Tool-Step; fehlt er N Minuten → `stalled` (kein Versuch
verbraucht, Claim bleibt, Watch läuft weiter). Nur ein bestätigter Prozess-Tod ist `FAILED`.
Deckt T3.20 mit ab und erweitert es auf Coder/Planner-Läufe.
**Akzeptanz:** Simulierter Lauf ohne Output → `stalled`, `attempt` konstant; nach Wiederaufnahme
läuft derselbe Claim weiter.

### W-6 — Leere Antwort ist ein Routing-Fehler (P1)
**Befund:** 38 × `backend returned an empty answer`, davon 33 × `finish_reason=length` — das
Budget (8 192 Completion-Tokens) ging vollständig ins Reasoning (Fact #356). Die Route
`node-c-coder:qwen36-a3b-32k` ist für lange Tasks unbrauchbar.
**Fix:** Reasoning-Budget pro Step begrenzen (oder Streaming mit Step-Abbruch), und eine leere
Antwort als `invalid_output` **an eine andere Lane** geben statt den Task zu verbrauchen.
**Akzeptanz:** Test mit Backend, das nur `finish_reason=length` liefert → Route wechselt,
`attempt` bleibt für den ersten Fehlschlag unangetastet; kein Task endet mit „empty answer“.

### W-7 — Fanout isoliert Sub-Task-Fehler (P1)
**Befund:** Beide Coder-Subtasks starben identisch an `worktree sandbox failed`, der Parent
meldete nur `fanout: a subtask failed`.
**Fix:** Worktree-Preflight vor dem Fanout (Branch existiert, Repo sauber, Pfad schreibbar);
ein fehlgeschlagener Subtree darf die anderen nicht abbrechen, Parent bekommt die Fehlerklasse
des Subtasks.
**Akzeptanz:** Fanout mit einem absichtlich kaputten Worktree → andere Subtasks laufen DONE,
Parent-Error nennt `worktree`, nicht `fanout`.

### W-8 — NATS-Publish-Rechte und Reconnect (P1)
**Befund:** `nats: permissions violation for publish to …` (6), `no servers available` (3) —
Events gehen verloren, bevor der Webhook sie sieht.
**Fix:** Subject-Rechte für den Publisher prüfen (Allow-List statt Deny), Reconnect mit Backoff
und Outbox, damit ein Publish während eines NATS-Aussetzers nachgeliefert wird.
**Akzeptanz:** Test mit gestopptem NATS → Event landet nach Neustart genau einmal im Webhook;
Publish auf fremdes Subject wird mit klarem Fehler abgelehnt.

### W-9 — `backlog_exhausted` nach Infrastrukturfehlern zurücksetzen (P2)
**Befund:** 52 Nennungen; Einträge sind nach Backend-Ausfällen dauerhaft erschöpft, obwohl der
Fehler nicht im Task lag.
**Fix:** Ein Eintrag, dessen Fehlerklasse `server`/`rate_limit` ist, zählt nicht gegen das
Retry-Budget; nach Lane-Health `ready` wird er automatisch wieder `planned` (nicht manuell).
**Akzeptanz:** Test: 5 × `server`-Fehler → Eintrag bleibt `planned`; 5 × `invalid_output` →
`exhausted`.

### W-10 — Werkzeug-Ausgaben bleiben parsebar (P0, in Arbeit)
**Befund:** 90 Nachrichten mit Truncation-Bezug, 130 `wait_input`; `list_dir("")` liefert
5 543 Zeichen bei 6 000er-Kappe.
**Status:** T2.8 im Arbeitsbaum (Paging, `count`, `truncated`, `_fit_matches`), Tests offen.

## Reihenfolge

1. **W-1** (sofort, rein lokal, beendet die Nachrichtenflut)
2. **W-10** (Datei-Tools, macht Planner-Ausgaben interpretierbar)
3. **W-2 + W-4** (Claim-Gate und Startverbot, verhindert die nächste Ausfallwelle)
4. **W-3** (VRAM-Arbiter, strukturelle Ursache)
5. **W-5 + W-6** (Timeouts und leere Antworten)
6. **W-7, W-8, W-9** (Isolation, Event-Verlust, Retry-Buchhaltung)

## Nicht aufgenommen (bewusst)

- `--by hermes` ACL-Deny: gewollt (deny-by-default), der Agent soll eine eigene Identität
  bekommen — Designentscheidung, kein Bugfix.
- `task not found` (11): Folge gelöschter/abgebrochener Tasks, verschwindet mit W-1.
- Working-Status-Nachrichten (223): reine Fortschrittsanzeige, kein Issue.
