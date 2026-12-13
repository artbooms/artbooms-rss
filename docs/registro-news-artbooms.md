# Registro operativo ARTBOOMS

## 13 dicembre 2026

La baseline pubblica è la revisione `63ebbaf2`. RSS integrale, cache Render e cache GitHub contengono 1.147 articoli. La fusione di prova conserva tutti i record con zero scarti e zero conflitti. La News Sitemap proviene dalla cache locale e contiene zero elementi News perché l'ultima pubblicazione è del 30 novembre. Entrambi gli XML sono serviti con gzip quando richiesto e rivalidano il contenuto tramite ETag. [PR #20](https://github.com/artbooms/artbooms-rss/pull/20)

Nei log Render, Googlebot verificato ha scaricato la News Sitemap il 6, 8, 11 e 12 dicembre. Il download più recente risale al 12 dicembre alle 11:29 UTC. FeedFetcher verificato ha scaricato l'RSS integrale l'8 dicembre alle 00:50 UTC. Googlebot ha scaricato anche l'RSS il 12 dicembre alle 20:00 UTC. Questi sono download HTTP osservati. Lo stato di elaborazione e l'ultima lettura registrata da Search Console richiedono l'accesso alla proprietà Dominio `artbooms.com`.

Per l'articolo su Hoor Al Qasimi il topic RSS è stato accettato dall'hub WebSub il 30 novembre alle 08:41:48 UTC, un minuto e 49 secondi dopo la pubblicazione. Il riscontro documenta l'accettazione dell'avviso. [Ricevuta WebSub](https://github.com/artbooms/artbooms-rss/blob/websub-state/websub-state.json)

Il test con una notizia verificata in cache e la lettura del blog interrotta riproduceva un `503`. La correzione pubblica l'XML locale con le notizie ancora nelle 48 ore, stato di acquisizione `stale`, `no-store` e senza ETag. Quando manca una notizia locale nella finestra, risponde con `503` e `Retry-After`. Il log Gunicorn associa alle richieste che si dichiarano Google l'ETag servito, la presenza di richieste condizionali e lo stato della fonte. L'identità si verifica separatamente con gli intervalli IP di Google e la verifica DNS.

Il sorgente Avenue conferma la presenza, nei tag dei Leoni dei visitatori e della Biennale di Venezia, di script `NewsArticle` appartenenti agli articoli. I due script verificati provengono da blocchi di codice dentro il corpo degli articoli. I permalink campione emettono già autore e date nell'HTML. Il lavoro sui blocchi di codice, sulle iniezioni e sull'identità editoriale richiede l'accesso a Squarespace.

Il riquadro Design coincide con i primi 30 articoli della categoria `design`, nello stesso ordine. I 57 Summary Block di Arte e i 13 di Fotografia hanno tutti intestazioni mensili. Il CMS serve per verificare se esiste una sezione riutilizzabile per gli aggiornamenti di categoria, preservando quei riquadri e le loro intestazioni.

Riprendere da Search Console per verificare associazione della sitemap esterna, stato di elaborazione e ultima lettura. Su una nuova pubblicazione confrontare ora originale, primo XML che contiene il permalink, eventuale avviso e primo download Google verificato.
