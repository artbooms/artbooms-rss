# Registro operativo ARTBOOMS

## 13 dicembre 2026

La baseline pubblica è la revisione `63ebbaf2`. RSS integrale, cache Render e cache GitHub contengono 1.147 articoli. La fusione di prova conserva tutti i record con zero scarti e zero conflitti. La News Sitemap proviene dalla cache locale e contiene zero elementi News perché l'ultima pubblicazione è del 30 novembre. Entrambi gli XML sono serviti con gzip quando richiesto e rivalidano il contenuto tramite ETag. [PR #20](https://github.com/artbooms/artbooms-rss/pull/20)

Nei log Render, Googlebot verificato ha scaricato la News Sitemap il 6, 8, 11 e 12 dicembre. Il download più recente risale al 12 dicembre alle 11:29 UTC. FeedFetcher verificato ha scaricato l'RSS integrale l'8 dicembre alle 00:50 UTC. Googlebot ha scaricato anche l'RSS il 12 dicembre alle 20:00 UTC. Questi sono download HTTP osservati. Lo stato di elaborazione e l'ultima lettura registrata da Search Console richiedono l'accesso alla proprietà Dominio `artbooms.com`.

Per l'articolo su Hoor Al Qasimi il topic RSS è stato accettato dall'hub WebSub il 30 novembre alle 08:41:48 UTC, un minuto e 49 secondi dopo la pubblicazione. Il riscontro documenta l'accettazione dell'avviso. [Ricevuta WebSub](https://github.com/artbooms/artbooms-rss/blob/websub-state/websub-state.json)

Il test con una notizia verificata in cache e la lettura del blog interrotta riproduceva un `503`. La correzione pubblica l'XML locale con le notizie ancora nelle 48 ore, stato di acquisizione `stale`, `no-store` e senza ETag. Quando manca una notizia locale nella finestra, risponde con `503` e `Retry-After`. Il log Gunicorn associa alle richieste che si dichiarano Google l'ETag servito, la presenza di richieste condizionali e lo stato della fonte. L'identità si verifica separatamente con gli intervalli IP di Google e la verifica DNS.

Il sorgente Avenue conferma la presenza, nei tag dei Leoni dei visitatori e della Biennale di Venezia, di script `NewsArticle` appartenenti agli articoli. I due script verificati provengono da blocchi di codice dentro il corpo degli articoli. I permalink campione emettono già autore e date nell'HTML. Il lavoro sui blocchi di codice, sulle iniezioni e sull'identità editoriale richiede l'accesso a Squarespace.

Il riquadro Design coincide con i primi 30 articoli della categoria `design`, nello stesso ordine. I 57 Summary Block di Arte e i 13 di Fotografia hanno tutti intestazioni mensili. Il CMS serve per verificare se esiste una sezione riutilizzabile per gli aggiornamenti di categoria, preservando quei riquadri e le loro intestazioni.

L'associazione della sitemap esterna con la proprietà Dominio è stata confermata. Su una nuova pubblicazione confrontare ora originale, primo XML che contiene il permalink, eventuale avviso e primo download Google verificato.

## 14 dicembre 2026

Nella finestra dei log applicativi disponibile dal 7 al 14 dicembre, Feedly ha ottenuto 14 risposte `200` dall'RSS e ha seguito sette redirect. Googlebot verificato ha effettuato cinque richieste all'RSS e tre alla News Sitemap. Le tre risposte della sitemap sono tutte `200`. Fra l'8 dicembre alle 17:37 UTC e l'11 dicembre alle 17:58 UTC sono trascorse oltre 72 ore. Se un intervallo simile cade su una pubblicazione, può coprire tutta la finestra News di 48 ore.

L'unica richiesta con user agent FeedFetcher, l'8 dicembre alle 00:50 UTC, proviene dall'infrastruttura Google e coincide con l'ultimo recupero riuscito indicato dalla diagnostica del suo hub WebSub. Lo stesso pannello indica l'ultimo avviso RSS il 30 novembre. Questi dati non indicano quando Google News ha acquisito il feed o se ne è sottoscrittore. Google documenta il recupero periodico dei feed richiesti dagli utenti dei servizi che usano FeedFetcher. Documenta inoltre che la News Sitemap segue la frequenza di scansione del sito. [Diagnostica dell'hub](https://pubsubhubbub.appspot.com/topic-details?hub.url=https%3A%2F%2Frss.artbooms.com%2Frss) · [FeedFetcher](https://developers.google.com/search/docs/crawling-indexing/google-user-triggered-fetchers#feedfetcher) · [News Sitemap](https://developers.google.com/search/docs/crawling-indexing/sitemaps/news-sitemap)

Le richieste Google verificate arrivate all'applicazione hanno ricevuto risposte valide. Le metriche aggregate del servizio disponibili non mostrano `403`, `429` o `5xx` nella finestra. I log delle singole richieste prima dell'app non sono disponibili nel workspace Render. Le Statistiche di scansione per host in Search Console possono dare evidenza aggiuntiva sull'host della sitemap e su `www`. [Log Render](https://render.com/docs/logging#http-request-logs) · [Statistiche di scansione](https://support.google.com/webmasters/answer/9679690)

I tre articoli più recenti del feed sono collegati nell'HTML originale della homepage canonica. Questo rende i permalink rilevabili durante una visita a `www`; la frequenza effettiva di quelle visite va verificata per l'host `www`. [Requisiti tecnici Google News](https://support.google.com/news/publisher-center/answer/9606708)

L'RSS pubblica la scoperta WebSub anche via HTTP. La News Sitemap sul sottodominio Render storico reindirizza all'URL già registrato in Search Console. Le due modifiche chiariscono quale URL recuperare e rendono disponibile la scoperta dell'hub senza leggere il corpo del feed. La frequenza futura dei recuperi Google si misura nei log. [Scoperta WebSub](https://www.w3.org/TR/websub/#discovery)
