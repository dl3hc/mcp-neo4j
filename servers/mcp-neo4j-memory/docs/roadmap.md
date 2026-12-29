# Roadmap mcp-neo4j-memory (Fork dl3hc)

Stand: 2026-12-28, geprüft gegen Commit `0a58cf3`. Schritt 7 ergänzt am 2026-12-29.

| Schritt | Stand |
|---|---|
| 1 Echte Nutzung messen | ✅ |
| 2 Zeit und Herkunft | ✅ |
| 3 Aufteilen und verdichten | Erweiterungen von `apply_changes` ✅. Automatisches Aufteilen hat Chris verworfen |
| 4 Hybride Suche | ✅, Alias offen |
| 5 Verknüpfungen und Widersprüche | ✅, Alias offen |
| 6 Skalierung | erst bei Bedarf |
| 7 Ideen aus agent-memory | gesammelt, noch nichts entschieden |

**Ziel:** Das Memory bleibt über Jahre verlässlich. Agenten finden, was sie brauchen, und erkennen, was aktuell ist. Die Dream Engine baut auf diesen Grundlagen auf; ihre Roadmap und der Forschungsstand (`research-2026.md`) liegen in `dream_engine/docs/`.

## Ausgangslage

- **Nodes:** `:Memory` mit `name`, `type`, `observations` (Liste von Texten), `_version` und Sperrfeldern. Datum und Herkunft liegen in Begleit-Nodes (Schritt 2).
- **Suche:** Volltextindex über Name, Typ und Observations, dazu Embeddings für ähnliche Bedeutungen (Schritt 4).
- **Schreiben:** Einzelwerkzeuge und `apply_changes` (mehrere Änderungen ganz oder gar nicht).

## Grundsätze

1. **Verträglich:** Bestehende Aufrufe und Antworten bleiben gültig. Neues kommt als zusätzliches Feld, Parameter oder Werkzeug.
2. **Rückbaubar:** `observations` am Node bleibt die maßgebliche Liste. Zusatzdaten liegen daneben und lassen sich entfernen, ohne dass aktuelle Texte verloren gehen.
3. **Ausfallsicher:** Protokoll und Embeddings dürfen Lesen und Schreiben nie verhindern.
4. **Lokal:** Texte und Suchanfragen verlassen das eigene Netz nicht.
5. Neue Funktionen sind einzeln abschaltbar und werden zuerst an einer Kopie geprüft.

## Schritt 1: Echte Nutzung messen

**Umgesetzt (2026-12-28).** Beschreibung in der README unter „Measuring whether agents find what they need“.

- ✅ **Protokoll:** `NEO4J_MEMORY_USAGE_LOG=<Datei>`, leer bedeutet aus. Eine JSON-Zeile je Aufruf mit Zeit, Client, Werkzeug, Eingaben, Namen und Punktzahl der Treffer, Dauer und Fehler. Keine Observation-Texte, deshalb von Fehlern nur Typ und Code. Einträge werden nach 90 Tagen gelöscht.
- ✅ **Schreibzugriffe und Schritte:** Das Protokoll enthält alle Aufrufe, von Schreibzugriffen nur Namen und Anzahl, dazu die Dauer der Schritte (z. B. Wortsuche, Embedding, Vergleich, Laden). In die Trefferquote gehen Schreibzugriffe nicht ein. `NEO4J_MEMORY_LOG_LEVEL=info` zeigt dasselbe als kurze Zeile im Server-Log.
- ✅ **Auswertung:** `python -m mcp_neo4j_memory.usage_report <Datei>` zählt je Client, was aus den Suchen wurde.
- ✅ **Sonderzeichen:** Scheitert eine Anfrage an der Suchsyntax, wird sie als einfacher Text wiederholt.
- **Geklärt, Sitzung:** Es gibt keine stabile Kennung. Mit `stateless_http=True` vergibt der Server keine `mcp-session-id` und vergisst nach dem `initialize`, wer sich vorgestellt hat. Die Auswertung gruppiert je Client nach zeitlichem Abstand (10 Minuten, einstellbar). Im Protokoll steht keine Gruppe, damit sich der Abstand nachträglich ändern lässt.
- **Abweichung vom Plan, `find_similar` ist dabei:** Auch damit finden Agenten Nodes. Außerdem ist seine Dauer einer der beiden Auslöser für Schritt 6. In die Trefferquote geht es nicht ein.
- ✅ **Aufrufe der Dream Engine:** Der Server protokolliert den `User-Agent`. Die Engine meldet sich seit dl3hc/dream_engine PR #15 als `dream-engine/1.0`, ältere Einträge stehen unter `python-httpx`. Von den protokollierten Werkzeugen nutzt sie nur `find_similar`, die Trefferquote verfälscht sie also nicht.
- **Grenze:** Aufrufe mit falschem Eingabetyp lehnt die MCP-Bibliothek ab, bevor der Server sie sieht. Sie fehlen im Protokoll.

## Schritt 2: Zeit und Herkunft

**Datenmodell:** Je Observation ein Begleit-Node `:MemoryObservation` ohne Kanten, gefunden über Node-Name und Hash des Textes. Ohne Kanten und ohne das Label `:Memory` bleibt er für Suche, Traversierung und Karte unsichtbar.

| Feld | Bedeutung |
|---|---|
| `owner`, `textHash` | zugehöriger Node und Text |
| `createdAt` | Zeitpunkt des Schreibens, leer bei Altbestand |
| `agent`, `source` | wer hat es geschrieben, worauf beruht es (z. B. Repo, Commit, Sitzung) |
| `supersededAt`, `supersededBy`, `reason` | nur bei Überholtem |
| `text` | nur bei Überholtem, weil der Text dann nicht mehr in `observations` steht |

**Schreiben:**
- `create_entities` und `add_observations` legen die Begleitdaten in derselben Transaktion an, mit optionalem `source`.
- Neues Werkzeug `supersede_observations`: ersetzt alte Texte durch neue. Der alte Text verlässt `observations` und bleibt im Begleit-Node.
- `apply_changes` kann ersetzen, Observations samt Datum und Quelle verschieben und abgelaufene endgültig löschen. Ein Node mit überholten Texten wird nur gelöscht, wenn der Aufruf sie verschiebt oder ausdrücklich nennt, wie heute bei Kanten.
- `delete_observations` und `delete_entities` räumen die Begleitdaten mit ab.

**Lesen:**
- `observations` enthält weiterhin nur aktuelle Texte. Suche und Abruf liefern Überholtes also von selbst nicht mehr.
- `find_memories_by_name` liefert zusätzlich Datum und Quelle je Observation.
- Mit `include_superseded` liefern `find_memories_by_name` und `read_graph` auch Überholtes.

**Schnittstelle zur Dream Engine** (Entwurf, gilt für beide Projekte; Änderungen hier zuerst eintragen):

- `supersede_observations(supersessions, agent_id)`, je Eintrag `entityName`, `oldObservations`, `newObservations` (mindestens eine, darf schon vorhanden sein), optional `reason`, `source`, `expectedVersion`.
- `apply_changes` bekommt vier zusätzliche Listen und eine Zuordnung:
  - `supersede_observations`: gleiche Form wie oben, ohne `expectedVersion`.
  - `purge_superseded`: `entityName` und `observations`, löscht überholte Texte endgültig. Bei einem Node, der im selben Aufruf gelöscht wird, nennt es die Texte, die mit ihm verschwinden dürfen.
  - `restore_superseded`: `entityName` und `superseded`, eine Liste vollständiger Einträge genau so, wie das Lesen sie liefert. Nur um ein Löschen zurückzunehmen.
  - `move_superseded`: `{gelöschter Node: Node, der seine überholten Texte übernimmt}`. Was `purge_superseded` nennt, wandert nicht mit. Ein Eintrag für einen Node ohne überholte Texte ist erlaubt.
  - `restore_info`: `entityName` und `observations`, eine Liste aus `text`, `createdAt`, `agent`, `source`. Setzt die Begleitdaten von Texten, die im selben Aufruf am Node hinzukommen, und hat Vorrang vor allem anderen. Sind alle drei Angaben `null`, bleibt das Alter unbekannt. Nur um ein Löschen zurückzunehmen.
- **Neu angelegte Nodes** dürfen im selben Aufruf auch Ziel von `move_superseded`, `restore_superseded` und `restore_info` sein.
- **Trifft Überholtes auf denselben Text:** Ist er am Ziel aktuell, bleibt er aktuell und die Markierung entfällt. Ist er dort auch überholt, gilt der Eintrag mit dem jüngeren `supersededAt`. `restore_superseded` lehnt beides ab, außer `purge_superseded` löscht den überholten Text im selben Aufruf am selben Node: Dann ersetzt der wiederhergestellte Eintrag den vorhandenen.
- **Datum und Quelle wandern von selbst mit:** Verliert ein Node im selben Aufruf einen Text, den ein anderer wortgleich bekommt, behält er seine Begleitdaten. Die Engine muss dafür nichts angeben. Ist das Alter unbekannt, bleibt es das auch am neuen Node. Verlieren mehrere Nodes denselben Text, gilt das älteste bekannte Datum. Hat der Zielnode den Text schon, gelten dessen eigene Daten.
- **Ersetzen zurücknehmen:** neuen Text löschen, alten wieder hinzufügen. Der Server hebt die Markierung auf, das ursprüngliche Datum bleibt. Das gilt für jedes Hinzufügen eines am selben Node überholten Textes, auch mit `add_observations`.
- Alle diese Änderungen erhöhen `_version` und brauchen in `apply_changes` die erwartete Version.
- **Antworten:** `observationInfo` als Liste mit `index`, `createdAt`, `agent`, `source`, nur für bekannte Daten; ohne bekannte Daten fehlt das Feld. `index` zählt ab 0 in `observations`. `superseded` als Liste mit `text`, `createdAt`, `agent`, `source`, `supersededAt`, `supersededBy`, `reason`. Suche und `read_graph` ohne Parameter antworten unverändert.
  - `find_memories_by_name` liefert `observationInfo` immer, `read_graph` nur mit `include_superseded`. `superseded` gibt es nur mit `include_superseded`, dann auch als leere Liste.
  - `createdAt` und `supersededAt` sind Text nach ISO 8601 in UTC mit Millisekunden (`2026-12-28T10:15:00.123Z`), Unbekanntes ist `null`. `supersededBy` ist die Liste der neuen Texte im Wortlaut.
- **`supersede_observations` als Werkzeug** schreibt alles oder nichts. Fehlt ein Node oder ein alter Text, wird nichts geändert. Sperren und `expectedVersion` gelten wie bei den anderen Einzelwerkzeugen nur mit `NEO4J_MEMORY_ENFORCE_LOCKS=true`.
- **Quelle angeben:** `source` ist ein optionaler Text je Eintrag in `create_entities`, `add_observations` und `supersede_observations`, auch innerhalb von `apply_changes`. `agent` ist die `agent_id` des Aufrufs.
- **Erkennen, was der Server kann:** Die Engine liest über `tools/list`, ob `apply_changes` die neuen Felder hat.
- **Abschalten:** Mit `NEO4J_MEMORY_OBSERVATION_HISTORY=false` (Standard: an) verhält sich der Server wie vorher. `supersede_observations`, die neuen Felder von `apply_changes` und `include_superseded` fehlen dann in `tools/list`. Vorhandene Begleitdaten bleiben liegen und werden solange nicht gepflegt.

**Fristablauf:** Der Server löscht nichts von selbst. Die Dream Engine löscht nach 30 Tagen über `apply_changes`.

**Altbestand:** Keine Umstellung nötig. Fehlende Begleitdaten bedeuten „Alter unbekannt“.

**Fertig, wenn** ein älterer Client unverändert arbeitet, gleichzeitige Schreibzugriffe keine Begleitdaten verlieren und ein Ersetzen sich vollständig zurücknehmen lässt.

## Schritt 3: Aufteilen und verdichten unterstützen

Die Arbeit macht die Dream Engine. Der Server braucht dafür nur die Erweiterungen von `apply_changes` aus Schritt 2. Zu prüfen ist ein ganzer Ablauf in **einem** Aufruf: Teil-Nodes anlegen, Texte wortgleich verschieben, `HAS_PART` setzen.

## Schritt 4: Hybride Suche

**Umgesetzt (2026-12-28), außer Alias.** Beschreibung in der README unter „Search by meaning“, Messung in `dream_engine/docs/roadmap.md`.

- **Modell:** Granite 311M multilingual, Apache 2.0. BGE-M3 und Qwen3 0.6B fanden nicht mehr, sind aber größer.
- **Abweichung vom Plan, im Server statt über eine Schnittstelle:** Kein weiterer Dienst, der ausfallen kann, und `git pull` mit Neustart genügt. CPU oder GPU über `NEO4J_MEMORY_EMBEDDING_DEVICE`.
- **Abweichung vom Plan, eigene Nodes `:MemoryEmbedding` und kein Vektorindex:** Begleit-Nodes gibt es nicht für jeden Text. Alle Vektoren zu vergleichen ist genau und dauert bei 1.600 Texten rund 0,1 s. Ab einigen zehntausend Texten neu prüfen.
- **Exakte Angaben:** Ein Name steht immer zuerst, ein einzelnes Wort wird nur nachgeschlagen, Suchsyntax gilt wörtlich.
- **Offen, Alias:** Alte Namen zusammengeführter Nodes bleiben am Node. `find_memories_by_name` und die Suche finden ihn darüber.

## Schritt 5: Grundlagen für Verknüpfungen und Widersprüche

- ✅ **Ähnliches finden:** `find_similar` liefert ähnliche Nodes oder Observations aus den gespeicherten Embeddings, mit Ähnlichkeit und ob schon eine Kante besteht. Ohne Embeddings fehlt das Werkzeug in `tools/list`, daran erkennt es die Dream Engine. Den Wortvergleich rechnet die Engine selbst dazu, die Mischung findet mehr (Messung in `dream_engine/docs/roadmap.md`).
- ✅ **Kanten mit Herkunft** (Voraussetzung für Umbau 5c der Dream Engine): `createdBy`, `runId` und `evidence` (wörtliches Zitat), damit sich Kanten der Dream Engine erkennen und gesammelt zurücknehmen lassen.
  - Alle drei sind optional. Kein Zeitraum und keine Sicherheit, dafür gibt es keinen Fall.
  - Nur beim Anlegen: Besteht die Kante schon, bleibt sie unverändert und bekommt keine Herkunft.
  - `find_memories_by_name` und `read_graph` geben die Angaben zurück, wo sie vorhanden sind, `get_neighbors` das Zitat nur mit `include_observations`. Die Suche lässt sie weg, damit Treffer klein bleiben.
  - Beim Zusammenführen wandern sie mit, wenn `apply_changes` einen Node löscht und seine Kante an einem anderen neu anlegt. Eine von Hand korrigierte Kante erbt sie nicht.
  - Wer beim Löschen eine `runId` angibt, löscht nur die Kante dieses Laufs.
  - **Fertig, wenn** sich an einer Kopie alle Kanten eines Laufs über ihre `runId` entfernen lassen und jede andere Kante unverändert bleibt.
- ✅ **Typ eines Nodes ändern:** über `change_types` in `apply_changes`, mit Prüfung von Sperre und Version. Das alte Label wird dabei durch das neue ersetzt, `:Memory` bleibt. Auch `create_entities` ließ das alte Label stehen, das ist behoben. Gebraucht wird es für die einmalige Bereinigung der alten Typen, über die Chris je Eintrag entscheidet.
- ✅ **Hinweis bei unüblichem Node-Typ:** Wie beim Kantenvokabular nur eine Warnung in der Antwort, nie eine Ablehnung, denn das Schema ist bewusst offen. Die üblichen Typen stehen in `neo4j-schema.md`. Auch eine andere Schreibweise (`EVENT` statt `event`) löst den Hinweis aus.
- ✅ **Vokabular** in `guards.py` an `neo4j-schema.md` angeglichen: `HAS_FACT`, `HAS_PREFERENCE`, `HAS_MESSAGE` und `MENTIONS` lösen jetzt eine Warnung aus.
- **Alias** (offen aus Schritt 4) kommt erst, wenn die Dream Engine Nodes nach Bedeutung zusammenführt.

## Schritt 6: Skalierung, erst bei Bedarf

**Anlass:** 20.000 Observations oder 2 s je Aufruf von `search_memories` oder `find_similar`. Dann wird gemessen, vorher nichts gebaut. Die Dream Engine nennt beide Werte in ihrem Bericht (dort Phase 6). Heute sind es 1.608 Observations.

**Stand 2026-12-29:** `find_similar` dauert auf typhon im Median 128 ms, vorher rund 560 ms. Den Unterschied macht `neo4j-rust-ext`, das die Vektoren schneller lädt. Reicht das nicht mehr, wäre der nächste kleine Schritt, Vektoren als Bytes zu speichern: lokal 60 statt 133 ms für 1.600 Vektoren.

Zu prüfen sind dann:

- **Vektorindex** in Neo4j. Heute wird jeder Vektor verglichen. `search_memories` bricht nach 3 s ab und sucht nur noch nach Wörtern, `find_similar` hat keine Zeitgrenze.
- **Abgleich nur der Änderungen:** Nach Schreibvorgängen liest der Abgleich der Embeddings heute den ganzen Bestand.
- **Prüfung auf ähnliche Namen** beim Anlegen: vergleicht heute mit allen Nodes.

## Schritt 7: Ideen aus agent-memory

[neo4j-labs/agent-memory](https://github.com/neo4j-labs/agent-memory) ist ein eigenes Memory-Projekt von Neo4j Labs und wird aktiv entwickelt. Es löst einiges, was hier fehlt. Vor jeder Umsetzung dort nachsehen: Es kann Anregungen geben für diesen Server oder für ein neues, daraus gelöstes Projekt. Ein Ersatz ist es derzeit nicht, siehe „Bewusst nicht geplant“.

Verglichen wurde Version 0.9.0, nur im Code gelesen, nicht ausgeführt. Pfade gelten ab `src/neo4j_agent_memory/`.

| Idee | Nutzen hier | Dort ansehen | Vorher zu klären |
|---|---|---|---|
| **Aliasnamen** | Ein Node wird auch unter altem oder anderem Namen gefunden | `aliases` in `graph/queries.py`, `resolution/` | Schon offen aus Schritt 4 und 5, kein zweites Vorhaben |
| **Gültigkeitszeiträume für Fakten** | Unterscheidet, wann etwas galt, von dem Tag, an dem es notiert wurde (Schritt 2) | `valid_from`, `valid_until` und `as_of` in `memory/long_term.py` | Gibt es Fragen, die Datum und Überholtes aus Schritt 2 nicht beantworten? Kanten haben bewusst keinen Zeitraum (Schritt 5) |
| **Lesezugriff per Cypher** | Fragen, für die kein Werkzeug passt, etwa Zählungen | `graph_query` in `mcp/_tools.py` | Schreiben sicher verhindern, auch über Prozeduren. Interne Nodes ausblenden, Ergebnis und Laufzeit begrenzen |
| **Automatische Extraktion aus Gesprächen** | Dauerhaftes geht nicht verloren, wenn ein Agent das Schreiben vergisst | `extraction/` (spaCy, GLiNER, LLM) | Eher Aufgabe der Dream Engine als des Servers. Nur Vorschläge oder direkt schreiben? Ganze Gespräche werden weiterhin nicht gespeichert, Texte bleiben im eigenen Netz |
| **Framework-Anbindungen** | Nutzung ohne MCP, z. B. in LangChain oder Pydantic AI | `integrations/` | Bisher kein eigener Bedarf, alle Clients sprechen MCP. Passt am ehesten zu einem eigenständigen Projekt |

**Lizenz:** agent-memory steht unter Apache 2.0, dieses Repo unter MIT. Ideen sind frei, bei übernommenem Code müssen Lizenz und Hinweise mit.

**Neu vergleichen**, wenn agent-memory per MCP Einträge korrigieren und löschen kann, den Inhalt statt nur des Namens von Entities durchsucht und echte Kantentypen, Pfadsuche und Schutz vor gleichzeitigem Schreiben bietet.

## Bewusst nicht geplant

- **Wechsel zu Graphiti oder neo4j-agent-memory:** Sperren, `apply_changes` und Schema müssten neu gebaut werden. Einzelne Ideen aus agent-memory stehen in Schritt 7.
- **Observations als eigene Nodes mit Kanten:** sauberer im Modell, würde aber jede Abfrage und alle Clients ändern.
- **Protokollierung ganzer Gespräche.**

## Offene Fragen

Derzeit keine.
