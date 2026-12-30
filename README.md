# Artbooms RSS

Servizio Flask per il feed RSS e la news sitemap di Artbooms. Questo progetto aggiorna il repository esistente artbooms/artbooms-rss.

## Avvio e aggiornamenti

Render avvia `gunicorn app:app`, che legge `gunicorn.conf.py`. Un solo popolatore per istanza esegue in parallelo la scoperta recente, la manutenzione dell'archivio e le notifiche. Le richieste ai feed leggono solo da disco o memoria. Le scritture JSON/XML sono atomiche e protette da lock.

Ogni 120 secondi (configurabile con `POPULATE_INTERVAL`) il servizio verifica i titoli nativi in `/blog` con una chiave di cache che cambia ogni minuto. Salva ogni nuova pubblicazione appena ne ha verificato l'URL canonico e i metadati. L'archivio ruota in un ciclo separato ogni 900 secondi (`ARCHIVE_INTERVAL`). Un valore vuoto di `RECENT_URL` usa il solo archivio alla frequenza di `POPULATE_INTERVAL`.

Se la scoperta recente si interrompe per più di dieci minuti (`RECENT_MAX_AGE`), la News Sitemap continua a servire le notizie locali già acquisite che rientrano nelle 48 ore. La risposta indica `X-Artbooms-Discovery: stale` e usa `no-store` senza ETag. Se mancano notizie locali nella finestra, risponde con `503` e `Retry-After`. `/healthz` espone anche `partial` se la raccolta è accessibile e alcuni articoli hanno metadati incompleti. Se la ricostruzione dell'RSS storico fallisce, l'ultima copia valida è identificata da `X-Artbooms-Feed-State: stale` e servita con `no-store` senza ETag.

La sitemap legge prima la cache locale aggiornata e usa GitHub come recupero: un nuovo articolo acquisito compare alla richiesta successiva, senza attendere la persistenza remota. Include al massimo 1000 elementi News, pubblicati nelle ultime 48 ore, con data originale. Se non ci sono articoli recenti conserva un URL ordinario senza metadati News.

Ogni articolo RSS ha una sola categoria generale, `arte`. Il campo `news:keywords`, non documentato tra i campi News attuali, non viene emesso. RSS conserva `dcterms:modified` quando la cache contiene una data di modifica valida; pubblicazione, GUID e ordinamento restano distinti dalla modifica.

## WebSub

Il feed dichiara l'[hub Google](https://pubsubhubbub.appspot.com/) con `atom:link rel="hub"`, mantenendo il self canonico. Dopo una scrittura XML valida e atomica, il servizio registra solo i GUID nuovi in uno stato separato. App e publisher usano lo stesso resolver: `WEBSUB_STATE_PATH` se impostato e non vuoto, altrimenti `CACHE_PATH + ".websub.json"`. La variabile sceglie un percorso, senza creare o configurare storage durabile. Il popolatore leader controlla con un GET che il feed pubblico risponda 200, dichiari hub/self e contenga tutti i GUID dell'evento; soltanto allora invia un POST form con `hub.mode=publish` e `hub.url=https://rss.artbooms.com/rss`. Le richieste RSS non contattano l'hub.

Timeout di connessione/lettura: 3/10 secondi. Ogni evento ha una scadenza fissa di 72 ore e due budget persistiti: fino a 40 GET totali del feed (anche quelli riusciti) e fino a 8 POST all'hub. I GET falliti non consumano POST. I controlli del feed attendono almeno 2, 5, 15, 30, 60, 120 minuti, poi 120 minuti; i retry dell'hub attendono almeno 15 minuti, 1, 2, 4, 8, 12 e 24 ore. Con feed disponibile gli otto POST coprono circa 51 ore e 15 minuti. Il ciclo esistente del popolatore puo allungare queste attese. `Retry-After` puo prolungarle, senza anticipare i retry o oltrepassare la scadenza dell'evento.

Le prenotazioni GET e POST vengono salvate separatamente prima delle rispettive richieste. Contatori e scadenza non si azzerano dopo un riavvio. Timeout, HTTP 408/425/429 e 5xx dell'hub sono ritentabili; gli altri errori 4xx e i redirect sono terminali e loggati. Eventi scaduti o esauriti vengono rimossi dai pending mantenendo i GUID osservati: nessun nuovo ciclo automatico per gli stessi articoli. Solo eventi mai controllati/inviati e creati da meno di cinque minuti possono essere accorpati, senza estendere la scadenza. Lock separati impediscono invii concorrenti. Le risposte 2xx sono accettazioni dell'hub, senza garanzia di consegna ai lettori. Guasti dell'hub o dello stato vengono registrati e non modificano cache, XML o risposte HTTP dell'RSS.

Al primo avvio senza stato, l'archivio costituisce la baseline senza notifiche. Uno stato conservato mantiene eventi in attesa, tentativi e GUID gia osservati attraverso i riavvii sullo stesso filesystem. Lo schema v1 migra atomicamente a v2 una sola volta, mantenendo GUID, ID e contatore precedente: poiche v1 mescolava GET e POST, quel contatore viene trattato conservativamente come POST gia consumati. Un pending v1 con tre tentativi non confermati resta entro il nuovo limite complessivo di otto, senza azzeramenti. I pending gia rimossi da v1 non possono essere ricostruiti dai soli GUID osservati.

Un deploy che perda i file locali ricrea la baseline senza ritrasmettere l'archivio; gli eventi non confermati del vecchio stato non sono recuperabili. Anche un restart Render puo sostituire l'istanza e perdere il filesystem temporaneo. Cambiare `WEBSUB_STATE_PATH` non trasferisce automaticamente il JSON precedente: un eventuale trasferimento richiede una procedura coordinata per evitare di ripristinare ACK arretrati. Uno stato corrotto viene conservato e disabilita gli invii finche non viene ripristinato. La persistenza storica della cache resta invariata.

WebSub non fornisce una chiave di idempotenza publisher: un timeout dopo l'accettazione o un crash prima del salvataggio della conferma puo produrre un POST duplicato nel retry limitato. I normali controlli, ricostruzioni e riavvii non generano nuovi eventi. Il backend locale conserva il comportamento storico dei soli GUID nuovi.

### Memoria delle versioni nel backend GitHub

Con `WEBSUB_BACKEND=github` lo stato durevole registra anche l'impronta semantica dei singoli elementi RSS pubblicati nelle ultime 48 ore. La prima osservazione registra una baseline per i GUID gia noti senza reinviare l'archivio. Una modifica effettiva dei metadati RSS di un articolo recente (incluso il suo vero `dcterms:modified`) viene notificata con lo stesso GUID; `lastBuildDate` del canale, riavvii e aggiornamenti del cursore non causano invii. Gli elementi fuori dalla finestra conservano il comportamento storico dei nuovi GUID. Se un invio e gia in attesa, il controllo usa la versione piu recente nota senza azzerare il budget o la scadenza.

Prima del POST si richiede il topic canonico senza parametri e si controllano HTTP 200, assenza del flag stale, hub/self, GUID e corrispondenza delle versioni degli articoli in attesa. Una risposta vecchia con lo stesso GUID non consuma il budget POST. Una scheda con data di modifica precedente alla versione gia osservata non puo farla regredire. Il controllo registra l'ETag SHA-256 dei byte pubblici, memorizzato come `public_etag` nella ricevuta durevole accettata. Ogni nuova costruzione registra anche le coppie GUID/impronta degli articoli recenti con l'ETag del feed; confrontare `xml_etag` nei log delle richieste Google verificate per ricostruire quale versione e stata scaricata, anche se l'archivio cambia nel frattempo. La ricevuta del hub non attesta ne l'acquisizione in Search/News ne la visualizzazione in Discover. Non si reinviano automaticamente contenuti invariati per tentare di forzare Google.

### Alternative di persistenza da approvare separatamente

La correzione del percorso e i retry non modificano Render, GitHub Actions o `persist_cache.yml`. Quest'ultimo salva soltanto la cache degli articoli. Un percorso nel [filesystem temporaneo Render](https://render.com/docs/deploys#ephemeral-filesystem) non garantisce la conservazione dello stato ai deploy.

| Alternativa | Beneficio | Limite/rischio |
| --- | --- | --- |
| Disco persistente dedicato al solo JSON WebSub | Minima estensione del codice, cache degli articoli separata | [Render limita a una istanza e interrompe brevemente ogni deploy](https://render.com/docs/disks). Aggiungere il disco avvia un deploy; snapshot arretrati possono ripetere POST. |
| Datastore esterno dedicato al solo stato WebSub | GUID, pending e contatori durabili senza un disco nel servizio RSS | Nuova infrastruttura/costi, credenziali e codice per transazioni e claim atomici tra istanze sovrapposte; guasti dello store devono restare isolati dall'RSS. |
| Snapshot GitHub periodici separati | Riutilizza una piattaforma esistente | Finestra di perdita fra snapshot, ACK arretrati e duplicati possibili, regole di merge complesse. Richiede modifiche ai workflow; commit su main possono avviare auto-deploy. |

Per mantenere deploy senza interruzioni, un datastore dedicato con transazioni/claim e l'alternativa preferibile da valutare in un intervento separato. Un [Key Value con persistenza](https://render.com/docs/key-value#data-persistence) ha comunque una finestra di possibile perdita delle ultime scritture. Nessuna alternativa elimina l'ambiguita di un POST gia accettato senza ACK salvato, in assenza di idempotenza dell'hub.

## Scoperta della news sitemap

Il sottodominio esterno e consentito con la [cross-submission ufficiale Google](https://developers.google.com/search/docs/crawling-indexing/sitemaps/build-sitemap#cross-submit): proprieta Search Console verificate che coprano entrambi gli host e invio della sitemap, oppure un riferimento nel robots.txt del sito che ospita gli articoli. La sola accessibilita dell'XML su rss.artbooms.com non dimostra questa associazione.

La proprietà Dominio Search Console copre entrambi gli host e contiene RSS e News Sitemap. Il canale ufficiale per segnalare una sitemap XML è Search Console o la sua [API sitemaps.submit](https://developers.google.com/webmaster-tools/v1/sitemaps/submit). Google decide quando tornare a leggerla. Il servizio mantiene anche un avviso WebSub sperimentale per il topic XML, distinto da quello RSS. L'accettazione dell'avviso e il recupero da parte dell'hub sono eventi distinti dalla lettura di Googlebot e dall'acquisizione in Google News. [Registro operativo](docs/registro-news-artbooms.md)

`persist_cache.yml` è attivato dal trigger esterno. Scarica e fonde la cache con l'ultima main, ripete la fusione se main avanza durante il push, protegge schede valide e correzioni manuali e salva soltanto il JSON. Se cambia la cache avvia PWA Memory, che nel proprio repository avvia OneSignal. `keepalive.yml` mantiene attivo il repository. I due workflow RSS usano Ubuntu 24.04.

## Indirizzi

- Unico RSS ufficiale, integrale, senza limiti di articoli, e topic WebSub: https://rss.artbooms.com/rss
- Alias con lo stesso feed: /rss.xml e /feed.xml
- News sitemap: https://rss.artbooms.com/news-sitemap.xml
- Cache per persistenza: /cache/download
- Stato del processo: /healthz

L'RSS espone topic canonico e hub nei link Atom, come prima del Goal di dicembre. Il sottodominio Render storico reindirizza con `301` sia l'RSS e i suoi alias sia la News Sitemap verso i rispettivi indirizzi canonici. [Scoperta WebSub](https://www.w3.org/TR/websub/#discovery)

URL/GUID degli articoli e identita del feed rimangono gli stessi. La firma editoriale puntuale e gestita in `editorial_authors.py`; le categorie esplicite in `editorial_taxonomy.py`.

## Aggiornare il servizio esistente

Caricare i file modificati insieme su un branch e verificare il diff prima di unirli a main. Non sovrascrivere o cancellare `cache/articles_cache.json`: e una risorsa viva. Il pacchetto distribuibile esclude quel file proprio per evitare di arretrare gli aggiornamenti. Il bootstrap puo recuperare la cache corrente da GitHub.

La configurazione Render reale distribuisce automaticamente solo main; anteprime PR disabilitate. Il workflow `verify-rss.yml` esegue soltanto test isolati sui branch codex/verifica-rss-2026-10-06 e codex/websub-arte-2026-10-15: non chiama il servizio reale, non pubblica feed e non avvia notifiche. La cronologia completa rende disponibile la baseline fissata dai test di migrazione.

## Collaudo su Linux

Python 3.12, dipendenze in requirements.txt e requirements-test.txt:

```sh
python -m pip install -r requirements.txt -r requirements-test.txt
python -m unittest discover -s tests -p 'test_*.py' -v
```

Le prove Gunicorn e di leadership richiedono Linux; le prove Git usano repository locali temporanei. I risultati originali e quelli della nuova revisione sono separati nel resoconto della consegna.

## Verifiche dopo il rilascio

Verificare deploy Live, RSS e alias, sitemap, una nuova pubblicazione e la persistenza successiva. Verificare la ricezione reale in Feedly e l'invio della sitemap in Search Console, con proprieta che copra rss.artbooms.com e www.artbooms.com. Il vecchio URL onrender.com richiede l'abilitazione del sottodominio nelle impostazioni Render: il codice non supera un blocco di routing.

Un RSS leggibile e una sitemap valida aiutano la scoperta e la conservazione dei contenuti; non garantiscono l'indicizzazione, l'inclusione in Google News o impressioni Discover.


### Memoria XML completa e recupero dei titoli (30 dicembre 2026)

- `title` resta il titolo editoriale visibile in pagina (News Sitemap conforme alle istruzioni Google); `seo_title` conserva separatamente il titolo SEO Squarespace per RSS, con fallback ai record storici. La migrazione è progressiva e non altera GUID, pubblicazione, autore o archivio; gli hash storici restano validi. Nessun recupero massivo.
- Il workflow ordina la memoria JSON per pubblicazione (mantiene anche record non utilizzabili), unendo sempre sul main più recente. Salva nello stesso commit `cache/rss_snapshot.xml` e `cache/rss_snapshot.json`. La seconda contiene impronte dei dati editoriali e dell'XML, numero di articoli e versione del generatore. Riutilizza i byte pubblici se corrispondono alla cache fusa; altrimenti genera una copia coerente. Non invia nuove notifiche per manutenzione del solo XML/cursore. Non è una seconda fonte editoriale.
- Avvio: riusa XML valido soltanto se corrisponde alla cache (copia locale o GitHub), evitando una nuova data di costruzione/ETag. Copia mancante o diversa: ricostruzione prudente dalla cache. Il flusso automatico e l'archivio completo restano invariati. In caso di modifica incompatibile al formato, incrementare `feed_snapshot.VERSION`.
- Robots del sottodominio dichiara News Sitemap e RSS. Nessun invio ripetuto a Google sullo stesso contenuto. Google non garantisce il download immediato per una sitemap inviata; gli ACK WebSub non dimostrano l'inclusione su Discover. Verificare sulla prossima pubblicazione: pubblicazione → cache → RSS/News XML → ACK → GET Google/ETag → disponibilità effettiva nella superficie News/Discover.
