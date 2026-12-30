"""Single configuration for the public feed and its offline snapshot."""
WEBSUB_HUB_URL = "https://pubsubhubbub.appspot.com/"
FEED_SELF_URL = "https://rss.artbooms.com/rss"
FEED_META = {
    "title": "ARTBOOMS", "link": "https://www.artbooms.com",
    "description": "ARTBOOMS è una rivista di arte contemporanea che pubblica notizie, mostre, analisi, recensioni e approfondimenti su arte, design, fotografia e cultura visiva.",
    "language": "it-IT", "self": FEED_SELF_URL,
}
