import feedparser
import time
import calendar
import os
import re
import hashlib
import urllib.request
from datetime import datetime, timedelta
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import socket
socket.setdefaulttimeout(20)

# ── NUZU sanitizer: prevents XSS via compromised RSS feeds ──
try:
    from bot_sanitizer import sanitize_title, sanitize_attr, sanitize_url, sanitize_source_name, sanitize_summary, validate_feed_entry
except ImportError:
    # Fallback no-ops if bot_sanitizer.py is not present
    import html as _html
    def sanitize_title(s, max_len=300): return _html.escape(str(s or ""), quote=True)[:max_len]
    def sanitize_attr(s, max_len=300):  return _html.escape(str(s or ""), quote=True).replace("'","&#39;")[:max_len]
    def sanitize_url(s):                return s if str(s).startswith(("http://","https://","/")) else "#"
    def sanitize_source_name(s):        return _html.escape(str(s or ""), quote=True)[:80]
    def sanitize_summary(s, max_len=400): return _html.escape(str(s or ""), quote=True)[:max_len]
    def validate_feed_entry(e, src):    return True, ""

# ── NUZU ORIGINALS: in-house byline system (articles/ folder -> site) ──
# Fail-safe by design: if nuzu_originals.py is missing or raises, every hook
# below becomes a no-op and the site builds exactly as it did before. An
# authoring mistake in an article can never take the news wire down.
try:
    import nuzu_originals as _NZO
    NZO_ENABLED = True
except Exception as _e_nzo:
    print(f"NOTE: nuzu_originals not loaded ({_e_nzo}) - originals disabled this run")
    NZO_ENABLED = False

    class _NZOStub:
        @staticmethod
        def load_articles(*a, **k): return []
        @staticmethod
        def originals_css(*a, **k): return ""
        @staticmethod
        def render_featured_strip(*a, **k): return ""
        @staticmethod
        def render_section_originals(*a, **k): return ""
        @staticmethod
        def write_originals_pages(*a, **k): return []
        @staticmethod
        def nav_link_html(*a, **k): return ""
        @staticmethod
        def footer_links_html(*a, **k): return ""
    _NZO = _NZOStub()


print("Starting NUZU bot...")
# ══════════════════ SURROGATE GUARD (build-safety net) ══════════════════
# The entire page is assembled as a Python f-string. That means a JS escape like
# '\uD83D\uDD07' written WITHOUT doubling the backslash is consumed by *Python*,
# producing a LONE SURROGATE code point. Lone surrogates cannot be encoded as
# UTF-8, so f.write(html) dies with:
#     UnicodeEncodeError: 'utf-8' codec can't encode characters ... surrogates not allowed
# That aborts the GitHub Action, which means index.html is never committed and the
# live site silently stops updating — the failure looks like "nothing changed".
#
# RULES FOR ANYONE EDITING THIS FILE:
#   * Emoji in generated JS/HTML -> use an HTML entity ('&#128266;') or a literal
#     emoji character. Do NOT use \uXXXX escapes for anything above U+FFFF.
#   * If you truly need a JS-side escape, DOUBLE the backslash: '\\uD83D\\uDD0A'.
# nz_safe_text() below is the last line of defence: it strips any lone surrogate
# that slips through so a bad edit degrades one glyph instead of killing the build.
def nz_safe_text(text, _label="output"):
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        cleaned = "".join(ch for ch in text if not (0xD800 <= ord(ch) <= 0xDFFF))
        removed = len(text) - len(cleaned)
        print("  [surrogate-guard] stripped %d invalid surrogate char(s) from %s "
              "- check for un-doubled \\uXXXX escapes in the page template" % (removed, _label))
        return cleaned

CURRENT_DIR = os.getcwd()
print(f"Saving files to current directory: {CURRENT_DIR}")
INDEX_HTML   = os.path.join(CURRENT_DIR, "index.html")
HEADERS_FILE = os.path.join(CURRENT_DIR, '_headers')
FEED_JSON    = os.path.join(CURRENT_DIR, "feed.json")

# ====================== SITE IDENTITY (single source of truth) ======================
# The canonical public URL of the NUZU News site. All og:url, canonical, RSS,
# feed.json, sitemap, and 404 references derive from this one constant.
SITE_BASE_URL    = "https://nuzunews.github.io/"
SITE_NAME        = "NUZU News"
SITE_TAGLINE     = "Real News in Real Time"
SITE_DESCRIPTION = "NUZU News: Real News in Real Time. Breaking headlines from 200+ trusted sources across US, World, Middle East, Tech, Business, Sports and Culture."

# Build stamp used to cache-bust icons and other static assets when the logo
# set changes. Regenerated every run, so URLs like /icons/sources/bbc.png?v=...
# are fresh when the underlying PNG is rewritten but stable within a build.
BUILD_STAMP = datetime.utcnow().strftime("%Y%m%d%H")

# ====================== PERSISTED STATE PATHS ======================
# State files the bot reads at start and writes at end of each run. Added to
# the git commit list in refresh.yml so they survive between hourly runs.
ICONS_SOURCES_DIR = os.path.join(CURRENT_DIR, "icons", "sources")
os.makedirs(ICONS_SOURCES_DIR, exist_ok=True)
YESTERDAY_FILE    = os.path.join(CURRENT_DIR, "yesterday_top.json")
FEED_HEALTH_FILE  = os.path.join(CURRENT_DIR, "feed_health.json")


UTM_PARAMS = "utm_source=nuzu_news&utm_medium=referral&utm_campaign=nuzu_app"

def add_utm(url):
    if not url or url == '#':
        return url
    sep = '&' if '?' in url else '?'
    return f"{url}{sep}{UTM_PARAMS}"

TRUSTED_SOURCES = {
    "reuters","associated press","ap news","ap ","bbc","bbc news",
    "new york times","nyt","washington post","wapo","wall street journal",
    "wsj","financial times","ft","the economist","bloomberg","npr",
    "pbs newshour","abc news","nbc news","cbs news","usa today",
    "the guardian","foreign affairs","foreign policy","politico","axios",
    "propublica","the atlantic","the new yorker","agence france-presse","afp",
    "al jazeera","france 24","deutsche welle","dw",
}

def is_trusted_source(raw_name):
    nl = raw_name.lower()
    return any(t in nl for t in TRUSTED_SOURCES)

SOURCE_MAP = {
    "Reuters":"Reuters","Associated Press":"AP","AP News":"AP",
    "Agence France-Presse":"AFP","AFP":"AFP",
    "The New York Times":"NYT","New York Times":"NYT",
    "The Wall Street Journal":"WSJ","Wall Street Journal":"WSJ",
    "The Washington Post":"WaPo","Washington Post":"WaPo",
    "The Atlantic":"Atlantic","The New Yorker":"New Yorker",
    "The Hill":"The Hill","The Dispatch":"Dispatch","The Bulwark":"Bulwark",
    "The Texas Tribune":"TX Tribune","The Philadelphia Inquirer":"Philly Inquirer",
    "The Boston Globe":"Boston Globe","The Seattle Times":"Seattle Times",
    "The Denver Post":"Denver Post","The Arizona Republic":"AZ Republic",
    "The Star Tribune Minneapolis":"Star Tribune","The Oregonian":"Oregonian",
    "The Sacramento Bee":"Sac Bee","The San Francisco Chronicle":"SF Chronicle",
    "The Dallas Morning News":"Dallas News",
    "The Atlanta Journal-Constitution":"AJC","The Miami Herald":"Miami Herald",
    "The Cook Political Report":"Cook Political","The Art Newspaper":"Art Newspaper",
    "The Business of Fashion":"BoF","The Cut":"The Cut",
    "The Markup":"The Markup","The Guardian US":"Guardian US",
    "The Guardian Arts":"Guardian Arts","The Guardian Sport":"Guardian Sport",
    "The Guardian Technology":"Guardian Tech","The Guardian":"Guardian",
    "The Economist":"Economist","The Athletic":"Athletic",
    "The Cipher Brief":"Cipher Brief","The Independent":"Independent",
    "The Telegraph":"Telegraph","The Times":"The Times",
    "The Ringer":"The Ringer","The Media Line":"Media Line",
    "The Daily Star Lebanon":"Daily Star LB","The Intercept":"Intercept",
    "The National UAE":"National UAE","The Big Lead":"Big Lead",
    "The GIST":"The GIST","The Sporting News":"Sporting News",
    "The Players Tribune":"Players Tribune","The Information":"The Information",
    "The Wrap":"The Wrap","The Playlist":"Playlist",
    "Politico":"Politico","Politico Magazine":"Politico Mag",
    "Axios":"Axios","NPR":"NPR","PBS NewsHour":"PBS","PBS":"PBS",
    "BBC News":"BBC","BBC Sport":"BBC Sport","BBC Culture":"BBC Culture",
    "BBC Technology":"BBC Tech","BBC":"BBC","C-SPAN":"C-SPAN",
    "Al Jazeera":"Al Jazeera","Al Arabiya":"Al Arabiya","Al Bawaba":"Al Bawaba",
    "AL-Monitor":"Al-Monitor","Al-Monitor":"Al-Monitor",
    "Times of Israel":"Times of Israel","Haaretz":"Haaretz",
    "Jerusalem Post":"Jerusalem Post","Israel Hayom":"Israel Hayom",
    "i24NEWS":"i24 NEWS","Financial Times":"FT","USA Today":"USA Today",
    "Sports Illustrated":"SI","CBS Sports":"CBS Sports","CBS News":"CBS News",
    "ABC News":"ABC News","NBC News":"NBC News","NBC Sports":"NBC Sports",
    "FOX Sports":"FOX Sports","FOX News":"FOX News","NCAA.com":"NCAA",
    "Bloomberg Government":"Bloomberg Gov","Bloomberg Sports":"Bloomberg Sports",
    "Bloomberg Technology":"Bloomberg Tech","Bloomberg":"Bloomberg",
    "Foreign Affairs":"Foreign Affairs","Foreign Policy":"Foreign Policy",
    "FiveThirtyEight":"538","Christian Science Monitor":"CS Monitor",
    "CNBC":"CNBC","Forbes":"Forbes",
    "Los Angeles Times Entertainment":"LAT Ent","Los Angeles Times":"LAT",
    "Chicago Tribune":"Chi Tribune","ProPublica":"ProPublica",
    "Pew Research Center":"Pew Research","Brookings Institution":"Brookings",
    "RAND Corporation":"RAND","Council on Foreign Relations":"CFR",
    "Atlantic Council":"Atlantic Council","Roll Call":"Roll Call",
    "National Journal":"Natl Journal","Ballotpedia":"Ballotpedia",
    "RealClearPolitics":"RCP","FactCheck.org":"FactCheck",
    "PolitiFact":"PolitiFact","Snopes":"Snopes","Notus":"Notus",
    "Punchbowl News":"Punchbowl","Semafor":"Semafor",
    "McClatchy DC Bureau":"McClatchy","Stat News":"STAT News",
    "Defense News":"Defense News","Just Security":"Just Security",
    "Lawfare Blog":"Lawfare","SCOTUSblog":"SCOTUSblog",
    "OpenSecrets.org":"OpenSecrets","Governing Magazine":"Governing",
    "Government Executive":"Gov Executive","Federal News Network":"Fed News Net",
    "Defense One":"Defense One","War on the Rocks":"War on Rocks",
    "National Defense Magazine":"Natl Defense","NewsNation":"NewsNation",
    "Straight Arrow News":"Straight Arrow","Iran International":"Iran Intl",
    "Middle East Eye":"ME Eye","Middle East Monitor":"ME Monitor",
    "Middle East Institute":"MEI","TRT World":"TRT World",
    "Press TV":"Press TV","Tehran Times":"Tehran Times",
    "Ahram Online":"Ahram Online","Hurriyet Daily News":"Hurriyet",
    "Arab News":"Arab News","Asharq Al-Awsat":"Asharq",
    "Jadaliyya":"Jadaliyya","L'Orient Today":"L'Orient",
    "Mondoweiss":"Mondoweiss","Electronic Intifada":"E. Intifada",
    "Gulf News":"Gulf News","Ynet News":"Ynet","Crisis Group":"Crisis Group",
    "ESPN":"ESPN","Sky Sports":"Sky Sports","Yahoo Sports":"Yahoo Sports",
    "Bleacher Report":"B/R","Front Office Sports":"Front Office",
    "Sportico":"Sportico","Sports Business Journal":"SBJ",
    "Defector":"Defector","Yardbarker":"Yardbarker","SB Nation":"SB Nation",
    "Sportskeeda":"Sportskeeda","Goal.com":"Goal","Marca":"Marca",
    "L'Equipe":"L'Equipe","Cricbuzz":"Cricbuzz","ESPNcricinfo":"Cricinfo",
    "theScore":"theScore","MMA Fighting":"MMA Fighting",
    "BoxingScene":"BoxingScene","Golf Digest":"Golf Digest",
    "Motorsport.com":"Motorsport","Autosport":"Autosport",
    "Wired":"Wired","MIT Technology Review":"MIT Tech Review",
    "The Verge":"Verge","TechCrunch":"TechCrunch","Engadget":"Engadget",
    "CNET":"CNET","ZDNet":"ZDNet","IEEE Spectrum":"IEEE Spectrum",
    "Nature":"Nature","Ars Technica":"Ars Technica","Mashable":"Mashable",
    "Gizmodo":"Gizmodo","TechRadar":"TechRadar","VentureBeat":"VentureBeat",
    "Popular Science":"Pop Sci","Scientific American":"Sci American",
    "TMZ":"TMZ","E! News":"E! News","People Magazine":"People",
    "Vanity Fair":"Vanity Fair","Vogue":"Vogue",
    "Harper's Bazaar":"Harper's Bazaar","Elle":"Elle",
    "Cosmopolitan":"Cosmopolitan","Glamour":"Glamour","GQ":"GQ",
    "Esquire":"Esquire","W Magazine":"W Magazine","Refinery29":"Refinery29",
    "Just Jared":"Just Jared","Hollywood Reporter":"THR",
    "Hollywood Life":"Hollywood Life","Variety":"Variety",
    "Deadline":"Deadline","Entertainment Weekly":"EW",
    "Billboard":"Billboard","Rolling Stone":"Rolling Stone",
    "Pitchfork":"Pitchfork","Complex":"Complex","IndieWire":"IndieWire",
    "PopSugar":"PopSugar","US Weekly":"US Weekly","Teen Vogue":"Teen Vogue",
    "Nylon Magazine":"Nylon","Hyperallergic":"Hyperallergic",
    "PetaPixel":"PetaPixel","Women's Wear Daily":"WWD",
    "Fashionista":"Fashionista","Dazed":"Dazed","Artforum":"Artforum",
    "Frieze":"Frieze","New York Times Arts":"NYT Arts","Vulture":"Vulture",
    "A.V. Club":"AV Club","NME":"NME","Consequence of Sound":"CoS",
    "Stereogum":"Stereogum","Screen Rant":"Screen Rant","Collider":"Collider",
    "Literary Hub":"Lit Hub","Publishers Weekly":"PW","Book Riot":"Book Riot",
    "Nikkei Asia":"Nikkei Asia","Japan Times":"Japan Times",
    "Asahi Shimbun":"Asahi Shimbun","NHK World":"NHK World",
    "Kyodo News":"Kyodo News","Bangkok Post":"Bangkok Post",
    "Straits Times":"Straits Times","South China Morning Post":"SCMP",
    "Korea Herald":"Korea Herald","The Korea Times":"Korea Times",
    "Hindustan Times":"Hindustan Times","The Hindu":"The Hindu",
    "Euronews":"Euronews","France 24":"France 24","Deutsche Welle":"DW",
    "Politico Europe":"Politico EU","The Local":"The Local",
    "Irish Times":"Irish Times","The Australian":"The Australian",
    "Sydney Morning Herald":"SMH","The Diplomat":"The Diplomat",
    "Asia Times":"Asia Times",
}

JUNK_LEAD_SOURCES = {
    "yahoo","msn","modern ghana","patch.com","flipboard",
    "google news","smartnews",
}

def get_friendly_source(raw_name):
    rl = raw_name.lower()
    for junk in JUNK_LEAD_SOURCES:
        if junk in rl:
            return raw_name.split(" - ")[-1].strip() if " - " in raw_name else raw_name
    # Exact match first (handles most cases cleanly and is fastest)
    if raw_name in SOURCE_MAP:
        return SOURCE_MAP[raw_name]
    # Word-boundary match to prevent false positives like "Elle" matching
    # inside "Deutsche Welle" (the 'elle' in 'welle') or "AP" inside "Apex"
    for key in SOURCE_MAP:
        if re.search(r'\b' + re.escape(key.lower()) + r'\b', rl):
            return SOURCE_MAP[key]
    return raw_name.split(" - ")[-1].strip() if " - " in raw_name else raw_name

# ====================== SOURCE DOMAIN / FAVICON MAP ======================
# Maps publisher names to their real web domains so we can render a small
# favicon thumbnail next to each cluster via Google's public s2 service:
#   https://www.google.com/s2/favicons?domain={domain}&sz=128
# This requires no scraping, no server-side fetching, and is free for users.
# When no mapping is found, we fall back to a letter-avatar so every cluster
# still has a visual marker.
SOURCE_DOMAIN_MAP = {
    # Wires & flagship
    "Reuters":"reuters.com","AP":"apnews.com","AP News":"apnews.com",
    "Associated Press":"apnews.com","AFP":"afp.com",
    "BBC":"bbc.com","BBC News":"bbc.com","BBC Sport":"bbc.com",
    "BBC Culture":"bbc.com","BBC Tech":"bbc.com","BBC Technology":"bbc.com",
    "NYT":"nytimes.com","New York Times":"nytimes.com","NYT Arts":"nytimes.com",
    "NYT Technology":"nytimes.com","NYT Sport":"nytimes.com",
    "WaPo":"washingtonpost.com","Washington Post":"washingtonpost.com",
    "WSJ":"wsj.com","Wall Street Journal":"wsj.com",
    "FT":"ft.com","Financial Times":"ft.com",
    "Bloomberg":"bloomberg.com","Bloomberg Gov":"bloomberg.com",
    "Bloomberg Tech":"bloomberg.com","Bloomberg Sports":"bloomberg.com",
    "Economist":"economist.com","The Economist":"economist.com",
    "NPR":"npr.org","PBS":"pbs.org","PBS NewsHour":"pbs.org",
    "Al Jazeera":"aljazeera.com","Al Arabiya":"alarabiya.net",
    "Al-Monitor":"al-monitor.com","Al Monitor":"al-monitor.com","Al Bawaba":"albawaba.com",
    "Guardian":"theguardian.com","The Guardian":"theguardian.com",
    "Guardian US":"theguardian.com","Guardian Arts":"theguardian.com",
    "Guardian Sport":"theguardian.com","Guardian Tech":"theguardian.com",
    # US broadcasters
    "CBS News":"cbsnews.com","CBS Sports":"cbssports.com",
    "ABC News":"abcnews.go.com","NBC News":"nbcnews.com","NBC Sports":"nbcsports.com",
    "FOX Sports":"foxsports.com","FOX News":"foxnews.com",
    "CNN":"cnn.com","USA Today":"usatoday.com","NewsNation":"newsnationnow.com",
    "Straight Arrow":"san.com","C-SPAN":"c-span.org",
    # Politics / analysis
    "Axios":"axios.com","Politico":"politico.com","Politico Mag":"politico.com",
    "Politico EU":"politico.eu","The Hill":"thehill.com",
    "Atlantic":"theatlantic.com","The Atlantic":"theatlantic.com",
    "New Yorker":"newyorker.com","Bulwark":"thebulwark.com","Dispatch":"thedispatch.com",
    "Semafor":"semafor.com","Punchbowl":"punchbowl.news",
    "Foreign Affairs":"foreignaffairs.com","Foreign Policy":"foreignpolicy.com",
    "538":"fivethirtyeight.com","FiveThirtyEight":"fivethirtyeight.com",
    "ProPublica":"propublica.org","Just Security":"justsecurity.org",
    "Lawfare":"lawfaremedia.org","SCOTUSblog":"scotusblog.com",
    "STAT News":"statnews.com","Stat News":"statnews.com",
    "Cipher Brief":"thecipherbrief.com","Cook Political":"cookpolitical.com",
    "RCP":"realclearpolitics.com","RealClearPolitics":"realclearpolitics.com",
    "Notus":"notus.org","McClatchy":"mcclatchydc.com","Time":"time.com",
    "Newsweek":"newsweek.com","CS Monitor":"csmonitor.com",
    "Roll Call":"rollcall.com","Natl Journal":"nationaljournal.com",
    # Business
    "CNBC":"cnbc.com","Forbes":"forbes.com",
    "Fortune":"fortune.com","Barron's":"barrons.com",
    "MarketWatch":"marketwatch.com","Business Insider":"businessinsider.com",
    "The Information":"theinformation.com","Kiplinger":"kiplinger.com",
    "Yahoo Finance":"finance.yahoo.com","Investopedia":"investopedia.com",
    # Middle East
    "Times of Israel":"timesofisrael.com","Haaretz":"haaretz.com",
    "Jerusalem Post":"jpost.com","Israel Hayom":"israelhayom.com",
    "i24 NEWS":"i24news.tv","Ynet":"ynetnews.com",
    "Iran Intl":"iranintl.com","Iran International":"iranintl.com",
    "Press TV":"presstv.ir","Tehran Times":"tehrantimes.com",
    "Arab News":"arabnews.com","Asharq":"english.aawsat.com",
    "Ahram Online":"english.ahram.org.eg","Hurriyet":"hurriyetdailynews.com",
    "Gulf News":"gulfnews.com","National UAE":"thenationalnews.com",
    "Media Line":"themedialine.org","ME Eye":"middleeasteye.net",
    "ME Monitor":"middleeastmonitor.com","MEI":"mei.edu",
    "TRT World":"trtworld.com","Daily Star LB":"dailystar.com.lb",
    "L'Orient":"today.lorientlejour.com","Mondoweiss":"mondoweiss.net",
    "E. Intifada":"electronicintifada.net","Jadaliyya":"jadaliyya.com",
    "Crisis Group":"crisisgroup.org",
    # World / regional
    "France 24":"france24.com","DW":"dw.com","Deutsche Welle":"dw.com",
    "Euronews":"euronews.com","The Local":"thelocal.com",
    "Irish Times":"irishtimes.com","Independent":"independent.co.uk",
    "Telegraph":"telegraph.co.uk","The Times":"thetimes.com",
    "The Australian":"theaustralian.com.au","SMH":"smh.com.au",
    "The Diplomat":"thediplomat.com","Asia Times":"asiatimes.com",
    "Nikkei Asia":"asia.nikkei.com","Japan Times":"japantimes.co.jp",
    "Asahi Shimbun":"asahi.com","NHK World":"www3.nhk.or.jp",
    "Kyodo News":"english.kyodonews.net","Bangkok Post":"bangkokpost.com",
    "Straits Times":"straitstimes.com","SCMP":"scmp.com",
    "South China Morning Post":"scmp.com","Korea Herald":"koreaherald.com",
    "Korea Times":"koreatimes.co.kr","Hindustan Times":"hindustantimes.com",
    "The Hindu":"thehindu.com","Reuters UK":"reuters.com",
    # US local / regional
    "LAT":"latimes.com","LAT Ent":"latimes.com",
    "Los Angeles Times":"latimes.com","Chi Tribune":"chicagotribune.com",
    "Chicago Tribune":"chicagotribune.com","TX Tribune":"texastribune.org",
    "Philly Inquirer":"inquirer.com","Boston Globe":"bostonglobe.com",
    "Seattle Times":"seattletimes.com","Denver Post":"denverpost.com",
    "AZ Republic":"azcentral.com","Star Tribune":"startribune.com",
    "Oregonian":"oregonlive.com","Sac Bee":"sacbee.com",
    "SF Chronicle":"sfchronicle.com","Dallas News":"dallasnews.com",
    "AJC":"ajc.com","Miami Herald":"miamiherald.com",
    # Sports
    "ESPN":"espn.com","Sky Sports":"skysports.com",
    "Yahoo Sports":"sports.yahoo.com","B/R":"bleacherreport.com",
    "Bleacher Report":"bleacherreport.com","Front Office":"frontofficesports.com",
    "Sportico":"sportico.com","SBJ":"sportsbusinessjournal.com",
    "Defector":"defector.com","Yardbarker":"yardbarker.com",
    "SB Nation":"sbnation.com","Sportskeeda":"sportskeeda.com",
    "Goal":"goal.com","Goal.com":"goal.com","Marca":"marca.com",
    "L'Equipe":"lequipe.fr","Cricbuzz":"cricbuzz.com",
    "Cricinfo":"espncricinfo.com","ESPNcricinfo":"espncricinfo.com",
    "theScore":"thescore.com","MMA Fighting":"mmafighting.com",
    "BoxingScene":"boxingscene.com","Golf Digest":"golfdigest.com",
    "Motorsport":"motorsport.com","Motorsport.com":"motorsport.com",
    "Autosport":"autosport.com","SI":"si.com",
    "Sports Illustrated":"si.com","Athletic":"nytimes.com",
    "The Athletic":"nytimes.com","NCAA":"ncaa.com",
    "Sporting News":"sportingnews.com","Players Tribune":"theplayerstribune.com",
    "The Ringer":"theringer.com","The GIST":"thegistsports.com",
    "Big Lead":"thebiglead.com","Eurosport":"eurosport.com",
    # Tech
    "Wired":"wired.com","MIT Tech Review":"technologyreview.com",
    "Verge":"theverge.com","TechCrunch":"techcrunch.com",
    "Engadget":"engadget.com","CNET":"cnet.com","ZDNet":"zdnet.com",
    "IEEE Spectrum":"spectrum.ieee.org","Nature":"nature.com",
    "Ars Technica":"arstechnica.com","Mashable":"mashable.com",
    "Gizmodo":"gizmodo.com","TechRadar":"techradar.com",
    "VentureBeat":"venturebeat.com","Pop Sci":"popsci.com",
    "Sci American":"scientificamerican.com","The Markup":"themarkup.org",
    "Markup":"themarkup.org",
    # Culture / Entertainment
    "TMZ":"tmz.com","E! News":"eonline.com","People":"people.com",
    "People Magazine":"people.com","Vanity Fair":"vanityfair.com",
    "Vogue":"vogue.com","Harper's Bazaar":"harpersbazaar.com",
    "Elle":"elle.com","Cosmopolitan":"cosmopolitan.com",
    "Glamour":"glamour.com","GQ":"gq.com","Esquire":"esquire.com",
    "W Magazine":"wmagazine.com","Refinery29":"refinery29.com",
    "Just Jared":"justjared.com","THR":"hollywoodreporter.com",
    "Hollywood Life":"hollywoodlife.com","Variety":"variety.com",
    "Deadline":"deadline.com","EW":"ew.com",
    "Billboard":"billboard.com","Rolling Stone":"rollingstone.com",
    "Pitchfork":"pitchfork.com","Complex":"complex.com",
    "IndieWire":"indiewire.com","PopSugar":"popsugar.com",
    "US Weekly":"usmagazine.com","Teen Vogue":"teenvogue.com",
    "Nylon":"nylon.com","Hyperallergic":"hyperallergic.com",
    "PetaPixel":"petapixel.com","WWD":"wwd.com",
    "Fashionista":"fashionista.com","Dazed":"dazeddigital.com",
    "Artforum":"artforum.com","Frieze":"frieze.com",
    "Vulture":"vulture.com","AV Club":"avclub.com","NME":"nme.com",
    "CoS":"consequence.net","Stereogum":"stereogum.com",
    "Screen Rant":"screenrant.com","Collider":"collider.com",
    "Lit Hub":"lithub.com","PW":"publishersweekly.com",
    "Book Riot":"bookriot.com","The Cut":"thecut.com","Cut":"thecut.com",
    "The Wrap":"thewrap.com","Wrap":"thewrap.com",
    "Playlist":"theplaylist.net","Art Newspaper":"theartnewspaper.com",
    "BoF":"businessoffashion.com",
    # Partisan / opinion
    "Newsmax":"newsmax.com","Breitbart":"breitbart.com",
    "Daily Wire":"dailywire.com","HuffPost":"huffpost.com","Vox":"vox.com",
    "BuzzFeed":"buzzfeednews.com","Vice":"vice.com",
    "Daily Beast":"thedailybeast.com","Salon":"salon.com",
    "Slate":"slate.com","Intercept":"theintercept.com",
    # Think tanks / fact check
    "Pew Research":"pewresearch.org","Brookings":"brookings.edu",
    "RAND":"rand.org","CFR":"cfr.org","Atlantic Council":"atlanticcouncil.org",
    "Ballotpedia":"ballotpedia.org","FactCheck":"factcheck.org",
    "PolitiFact":"politifact.com","Snopes":"snopes.com",
    "OpenSecrets":"opensecrets.org","Defense News":"defensenews.com",
    "Defense One":"defenseone.com","War on Rocks":"warontherocks.com",
    "Gov Executive":"govexec.com","Governing":"governing.com",
    "Fed News Net":"federalnewsnetwork.com","Natl Defense":"nationaldefensemagazine.org",
    # ── High-frequency unmapped sources seen in live feed ─────────────────
    # Aggregators / platforms
    "MSN":"msn.com","Yahoo":"yahoo.com","Yahoo News":"yahoo.com",
    "Google News":"news.google.com",
    "Facebook":"facebook.com","facebook.com":"facebook.com",
    "IMDb":"imdb.com","IMDb News":"imdb.com",
    "Reddit":"reddit.com","Flipboard":"flipboard.com",
    # Finance / markets
    "Fox Business":"foxbusiness.com","Fox Business News":"foxbusiness.com",
    "Seeking Alpha":"seekingalpha.com","TradingView":"tradingview.com",
    "Moomoo":"moomoo.com","Motley Fool":"fool.com","The Motley Fool":"fool.com",
    "Inc.com":"inc.com","Inc":"inc.com","Fast Company":"fastcompany.com",
    "CommBank":"commbank.com.au","CBA":"commbank.com.au",
    "Barrons.com":"barrons.com","Kiplinger":"kiplinger.com",
    # Entertainment extras
    "ScreenRant":"screenrant.com","Screen Rant":"screenrant.com",
    "IGN":"ign.com","GameSpot":"gamespot.com","Kotaku":"kotaku.com",
    "Polygon":"polygon.com","PC Gamer":"pcgamer.com",
    "Fandom":"fandom.com","CBR":"cbr.com",
    "Giant Freakin Robot":"giantfreakinrobot.com",
    "We Got This Covered":"wegotthiscovered.com",
    "The Direct":"thedirect.com","Movieweb":"movieweb.com",
    "artthreat.net":"artthreat.net","Art Threat":"artthreat.net",
    # News aggregators / wire extras
    "Travel Weekly":"travelweekly.com",
    "Anadolu Agency":"aa.com.tr","Anadolu Ajansı":"aa.com.tr",
    "NHK":"www3.nhk.or.jp","NHK News":"www3.nhk.or.jp","nhk.or.jp":"www3.nhk.or.jp",
    "Brussels Morning Newspaper":"brusselsmorning.com",
    "Brussels Morning":"brusselsmorning.com",
    "Daily FT":"ft.lk","Daily FT Sri Lanka":"ft.lk",
    "Amwaj Media":"amwaj.media","Amwaj.media":"amwaj.media",
    "AD HOC NEWS":"adhocnews.co.uk","AdHoc News":"adhocnews.co.uk",
    "People.com":"people.com",
    "EW":"ew.com","Entertainment Weekly":"ew.com",
    "WWD":"wwd.com",
}

def get_source_domain(source_name):
    """Return the publisher domain for a given source name, or '' if unknown."""
    if not source_name:
        return ''
    friendly = get_friendly_source(source_name)
    # Exact matches first (fastest + most reliable)
    if friendly in SOURCE_DOMAIN_MAP:
        return SOURCE_DOMAIN_MAP[friendly]
    if source_name in SOURCE_DOMAIN_MAP:
        return SOURCE_DOMAIN_MAP[source_name]
    # Check auto-learned domain cache (populated from entry.source.href)
    if friendly in _AUTO_DOMAIN_CACHE:
        return _AUTO_DOMAIN_CACHE[friendly]
    if source_name in _AUTO_DOMAIN_CACHE:
        return _AUTO_DOMAIN_CACHE[source_name]
    # Fallback: case-insensitive contains-match against keys
    fl = friendly.lower().strip()
    sl = source_name.lower().strip()
    for key, dom in SOURCE_DOMAIN_MAP.items():
        kl = key.lower()
        if kl == fl or kl == sl:
            return dom
    for key, dom in SOURCE_DOMAIN_MAP.items():
        kl = key.lower()
        if len(kl) >= 4:
            pat = r'\b' + re.escape(kl) + r'\b'
            if re.search(pat, fl) or re.search(pat, sl):
                return dom
    # Auto-learned fuzzy match
    for key, dom in _AUTO_DOMAIN_CACHE.items():
        kl = key.lower()
        if kl == fl or kl == sl:
            return dom
    return ''

# ── Auto-domain learning ─────────────────────────────────────────────────────
# Populated at runtime from Google News RSS entry.source.href values and from
# article link domains. Persisted to source_domain_cache.json between runs so
# newly discovered publishers accumulate without manual SOURCE_DOMAIN_MAP edits.
import json as _json_adc
_AUTO_DOMAIN_CACHE_FILE = os.path.join(CURRENT_DIR, "source_domain_cache.json")

def _load_auto_domain_cache():
    try:
        with open(_AUTO_DOMAIN_CACHE_FILE, 'r', encoding='utf-8') as f:
            d = _json_adc.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}

_AUTO_DOMAIN_CACHE = _load_auto_domain_cache()
_AUTO_DOMAIN_DIRTY = False   # Only write file when cache has new entries

def _extract_domain_from_url(url):
    """
    Extract the registrable domain from any URL.
    https://www.ynetnews.com/article → ynetnews.com
    https://news.google.com/rss/... → '' (skip aggregators)
    """
    if not url or not isinstance(url, str):
        return ''
    try:
        # Strip scheme
        u = url.strip()
        for scheme in ('https://', 'http://', '//'):
            if u.startswith(scheme):
                u = u[len(scheme):]
                break
        host = u.split('/')[0].split('?')[0].split('#')[0].lower()
        # Skip common aggregators / CDNs that are not publisher domains
        _skip = {'news.google.com', 'google.com', 'goo.gl', 't.co', 'bit.ly',
                 'ow.ly', 'dlvr.it', 'feedburner.com', 'ift.tt'}
        if host in _skip or not host or '.' not in host:
            return ''
        return _normalize_domain(host)
    except Exception:
        return ''

def _auto_register_domain(source_name, url):
    """
    If source_name is not in SOURCE_DOMAIN_MAP or _AUTO_DOMAIN_CACHE,
    extract the domain from url and cache it. The icon pipeline will
    prewarm an icon for this domain on the same run.
    """
    global _AUTO_DOMAIN_DIRTY
    if not source_name or not url:
        return
    if source_name in SOURCE_DOMAIN_MAP:
        return   # Already manually mapped — don't override
    dom = _extract_domain_from_url(url)
    if not dom:
        return
    existing = _AUTO_DOMAIN_CACHE.get(source_name)
    if existing == dom:
        return   # No change
    _AUTO_DOMAIN_CACHE[source_name] = dom
    _AUTO_DOMAIN_DIRTY = True

def _save_auto_domain_cache():
    if not _AUTO_DOMAIN_DIRTY:
        return
    try:
        with open(_AUTO_DOMAIN_CACHE_FILE, 'w', encoding='utf-8') as f:
            _json_adc.dump(_AUTO_DOMAIN_CACHE, f, indent=2, sort_keys=True)
    except Exception:
        pass

# Some publishers have favicons that don't read well at small sizes. BBC's
# official favicon is the iconic three-box logo, but at 32-40px the "B B C"
# letters inside the boxes become illegible — it just looks like three black
# rectangles. For these we point at a higher-resolution logo on Wikimedia
# Commons (stable, free, no-auth CDN). Keys must match friendly names from
# SOURCE_MAP. onerror still falls back to the letter avatar if the override
# URL fails.
SOURCE_ICON_OVERRIDES = {
    "BBC":         "https://upload.wikimedia.org/wikipedia/commons/thumb/6/62/BBC_Logo_2021.svg/256px-BBC_Logo_2021.svg.png",
    "BBC Sport":   "https://upload.wikimedia.org/wikipedia/commons/thumb/6/62/BBC_Logo_2021.svg/256px-BBC_Logo_2021.svg.png",
    "BBC Culture": "https://upload.wikimedia.org/wikipedia/commons/thumb/6/62/BBC_Logo_2021.svg/256px-BBC_Logo_2021.svg.png",
    "BBC Tech":    "https://upload.wikimedia.org/wikipedia/commons/thumb/6/62/BBC_Logo_2021.svg/256px-BBC_Logo_2021.svg.png",
}

def _local_icon_path(dom):
    """Return the local filesystem path for a cached favicon PNG."""
    safe_dom = re.sub(r'[^a-z0-9.-]', '_', dom.lower())
    return os.path.join(ICONS_SOURCES_DIR, safe_dom + ".png")

def _local_icon_url(dom):
    """Return the relative web URL for a cached favicon, with cache-buster."""
    safe_dom = re.sub(r'[^a-z0-9.-]', '_', dom.lower())
    return f"icons/sources/{safe_dom}.png?v={BUILD_STAMP}"

def _normalize_domain(dom):
    """
    Strip common mobile/AMP/regional prefixes so m.cnn.com → cnn.com,
    amp.theguardian.com → theguardian.com, www.bbc.co.uk → bbc.co.uk.
    """
    if not dom:
        return dom
    dom = dom.lower().strip()
    for prefix in ('www.', 'm.', 'amp.', 'mobile.', 'en.', 'us.'):
        if dom.startswith(prefix) and dom.count('.') > 1:
            dom = dom[len(prefix):]
    return dom

# Minimum byte size for a real favicon PNG. Google S2 returns a 214-byte
# "no icon" placeholder for unknown domains — anything smaller than this
# threshold was almost certainly that fallback and should be retried.
_ICON_MIN_BYTES = 800

def _get_png_dimensions(path):
    """
    Read width and height from a PNG file's IHDR chunk without PIL/Pillow.
    Returns (width, height) for PNG files, or None if the file is not PNG.
    PNG IHDR: bytes 0-7 = signature, bytes 8-15 = chunk length+type,
    bytes 16-19 = width, bytes 20-23 = height (big-endian uint32).
    """
    try:
        with open(path, 'rb') as f:
            header = f.read(24)
        if len(header) < 24:
            return None
        if header[:8] != b'\x89PNG\r\n\x1a\n':
            return None  # Not a PNG — could be JPEG/GIF/ICO saved as .png
        w = int.from_bytes(header[16:20], 'big')
        h = int.from_bytes(header[20:24], 'big')
        return (w, h)
    except Exception:
        return None

def _is_icon_valid(path):
    """
    Return True only if the cached file is a real icon, not Google S2's
    'no favicon found' placeholder (which is a 1×1 grey PNG).

    Checks:
      1. File exists and has >= 100 bytes
      2. Starts with a known image magic (PNG, GIF, JPEG, WEBP/RIFF, ICO)
      3. For actual PNG files: width and height must both be > 1
         (rejects Google S2's 1×1 grey placeholder)
      4. JPEG/GIF/ICO files saved with .png extension are accepted as-is
    """
    try:
        if not os.path.exists(path):
            return False
        size = os.path.getsize(path)
        if size < 100:
            return False
        with open(path, 'rb') as f:
            header = f.read(8)
        known_sigs = (b'\x89PNG', b'GIF8', b'\xff\xd8\xff', b'RIFF', b'\x00\x00\x01\x00')
        if not any(header[:len(s)] == s for s in known_sigs):
            return False
        # Only apply dimension check to actual PNG files
        if header[:4] == b'\x89PNG':
            dims = _get_png_dimensions(path)
            if dims is not None and dims[0] <= 1 and dims[1] <= 1:
                return False  # Google S2 1×1 grey placeholder
        return True
    except Exception:
        return False

def _fetch_url_bytes(url, timeout=8, accept='image/png,image/x-icon,image/*,image/svg+xml'):
    """Fetch a URL, returning bytes or None. Respects content-type."""
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/124.0 Safari/537.36',
            'Accept': accept,
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ct = resp.headers.get('Content-Type', '')
            data = resp.read()
        return data, ct
    except Exception:
        return None, ''

def _resolve_url(base, href):
    """Resolve href relative to base domain. Returns absolute URL or ''."""
    if not href:
        return ''
    href = href.strip()
    if href.startswith('http://') or href.startswith('https://'):
        return href
    if href.startswith('//'):
        return 'https:' + href
    if href.startswith('/'):
        # Extract scheme+host from base
        try:
            parts = base.split('/', 3)
            return parts[0] + '//' + parts[2] + href
        except Exception:
            return ''
    return ''

def _score_icon_candidate(url, size_hint=''):
    """
    Score a candidate icon URL. Higher = better.
    SVG > large manifest PNG > apple-touch > standard favicon > fallback.
    """
    u = url.lower()
    score = 0
    if u.endswith('.svg'):              score += 100
    if 'apple-touch' in u:             score += 60
    if 'manifest' in u:                score += 50
    if '512' in size_hint:             score += 40
    if '192' in size_hint:             score += 35
    if '180' in size_hint or '180' in u: score += 30
    if '128' in size_hint:             score += 20
    if 'favicon' in u:                 score += 10
    return score

def _discover_icons_from_html(dom):
    """
    Download the publisher homepage, parse <head> for all icon candidates,
    fetch the best one, and save it. Returns True on success.

    Parses:
      <link rel="icon|shortcut icon|apple-touch-icon|mask-icon|fluid-icon">
      <meta property="og:image"> (only as last resort)
      <link rel="manifest"> → parse icons array

    Uses a scoring system to prefer SVG > high-res PNG > apple-touch > favicon.
    """
    base_url = f"https://{dom}"
    data, ct = _fetch_url_bytes(base_url, timeout=10, accept='text/html,*/*')
    if not data or 'html' not in ct.lower():
        # Also try www. prefix
        data, ct = _fetch_url_bytes(f"https://www.{dom}", timeout=10, accept='text/html,*/*')
    if not data:
        return False

    try:
        html = data.decode('utf-8', errors='ignore')
    except Exception:
        return False

    candidates = []   # list of (score, url)

    # Parse <link> tags
    for m in re.finditer(
        r'<link[^>]+rel=["\']([^"\']*)["\'][^>]*>',
        html, re.IGNORECASE
    ):
        tag = m.group(0)
        rel = m.group(1).lower()
        if not any(r in rel for r in ('icon', 'apple-touch', 'mask-icon', 'fluid-icon')):
            continue
        # Extract href
        href_m = re.search(r'href=["\']([^"\']+)["\']', tag, re.IGNORECASE)
        if not href_m:
            continue
        href = _resolve_url(base_url, href_m.group(1))
        if not href:
            continue
        # Extract sizes hint
        size_m = re.search(r'sizes=["\']([^"\']+)["\']', tag, re.IGNORECASE)
        sizes = size_m.group(1) if size_m else ''
        score = _score_icon_candidate(href, sizes)
        candidates.append((score, href))

    # Parse <link rel="manifest"> → icons array
    manifest_m = re.search(
        r'<link[^>]+rel=["\']manifest["\'][^>]+href=["\']([^"\']+)["\']',
        html, re.IGNORECASE
    )
    if not manifest_m:
        manifest_m = re.search(
            r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']manifest["\']',
            html, re.IGNORECASE
        )
    if manifest_m:
        manifest_url = _resolve_url(base_url, manifest_m.group(1))
        if manifest_url:
            mdata, _ = _fetch_url_bytes(manifest_url, timeout=6, accept='application/json,*/*')
            if mdata:
                try:
                    import json as _jm
                    manifest = _jm.loads(mdata.decode('utf-8', errors='ignore'))
                    for icon in manifest.get('icons', []):
                        src = _resolve_url(base_url, icon.get('src', ''))
                        if src:
                            sizes = icon.get('sizes', '')
                            score = _score_icon_candidate(src, sizes) + 50  # manifest bonus
                            candidates.append((score, src))
                except Exception:
                    pass

    if not candidates:
        return False

    # Sort by score descending, try each until one succeeds
    candidates.sort(key=lambda x: x[0], reverse=True)
    path = _local_icon_path(dom)

    for score, url in candidates[:6]:   # Try top 6 candidates
        img_data, img_ct = _fetch_url_bytes(url, timeout=8)
        if not img_data or len(img_data) < 100:
            continue
        # Accept SVG as text/svg or image/svg
        is_svg = 'svg' in img_ct.lower() or url.lower().endswith('.svg')
        if is_svg:
            # Save SVG with .svg extension but use .png path for compatibility
            # (the html renderer accepts both via onerror chain)
            svg_path = path.replace('.png', '.svg')
            with open(svg_path, 'wb') as f:
                f.write(img_data)
            # Also copy as .png path so existing lookup code finds it
            with open(path, 'wb') as f:
                f.write(img_data)
            return True   # SVG is always valid if non-empty
        # For raster images, validate
        with open(path, 'wb') as f:
            f.write(img_data)
        if _is_icon_valid(path):
            return True
        try: os.remove(path)
        except: pass

    return False

def _download_favicon(dom, override_url=None):
    """
    Multi-tier publisher brand discovery pipeline.

    Tier 0: Hand-curated override URL (Wikimedia high-quality logos)
    Tier 1: Google S2 favicon service (128px) — fastest, highest success rate
    Tier 2: DuckDuckGo favicon proxy
    Tier 3: Direct /favicon.ico on the domain
    Tier 4: /apple-touch-icon.png (often 180px, high quality)
    Tier 5: Full HTML discovery — fetch homepage, parse <link> and manifest

    Validates every downloaded file (rejects 1×1 Google S2 placeholders).
    HTML discovery (Tier 5) is only attempted when all URL-guessing tiers fail,
    and only for domains not permanently in the failed registry (max 5 retries).
    """
    norm = _normalize_domain(dom)
    path = _local_icon_path(dom)

    if os.path.exists(path) and _is_icon_valid(path):
        return True

    if os.path.exists(path):
        try: os.remove(path)
        except: pass

    urls_to_try = []
    if override_url:
        urls_to_try.append(override_url)
    urls_to_try.append(f"https://www.google.com/s2/favicons?domain={norm}&sz=128")
    urls_to_try.append(f"https://icons.duckduckgo.com/ip3/{norm}.ico")
    urls_to_try.append(f"https://{norm}/favicon.ico")
    urls_to_try.append(f"https://{norm}/apple-touch-icon.png")

    for url in urls_to_try:
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (compatible; NUZUBot/1.0)',
                'Accept': 'image/png,image/x-icon,image/svg+xml,image/*',
            })
            with urllib.request.urlopen(req, timeout=8) as resp:
                ct = resp.headers.get('Content-Type', '')
                if ct and 'text/html' in ct:
                    continue
                data = resp.read()
            if data and len(data) >= 100:
                with open(path, 'wb') as f:
                    f.write(data)
                if _is_icon_valid(path):
                    return True
                try: os.remove(path)
                except: pass
        except Exception:
            continue

    # Tier 5: Full HTML + manifest discovery (slowest but most complete)
    retries = _missing_logo_registry.get(dom, {}).get('retries', 0)
    if retries < 5:   # Don't hammer permanently-dead domains
        if _discover_icons_from_html(norm):
            return True

    return False

# ── Missing-logo registry ────────────────────────────────────────────────────
# Tracks domains that persistently fail icon resolution. Written to
# missing_logos.json at end of each run so the workflow can commit it and
# the next run can see the history.
import json as _json_logos

_MISSING_LOGOS_FILE = os.path.join(CURRENT_DIR, "missing_logos.json")

def _load_missing_logos():
    try:
        with open(_MISSING_LOGOS_FILE, 'r', encoding='utf-8') as f:
            return _json_logos.load(f)
    except Exception:
        return {}

def _save_missing_logos(registry):
    try:
        with open(_MISSING_LOGOS_FILE, 'w', encoding='utf-8') as f:
            _json_logos.dump(registry, f, indent=2, sort_keys=True)
    except Exception:
        pass

_missing_logo_registry = _load_missing_logos()

_NZ_ICON_BUDGET_S = 90   # seconds per build for new logo downloads (NUZU 2.3)

def prewarm_source_icons():
    """
    Self-healing favicon pipeline. Runs every bot.py execution:

    1. Walk every known publisher domain
    2. Delete and retry any previously cached files that are placeholder-sized
    3. Try multi-tier download for any uncached or invalid icons
    4. Track unresolved domains in missing_logos.json across runs
    5. Print a health summary for monitoring

    The icon database improves automatically over time as more publishers
    add favicons and as new download tiers succeed on retry.
    """
    global _missing_logo_registry

    downloaded = 0
    skipped    = 0
    failed     = 0
    recovered  = 0
    html_discovered = 0
    seen_domains = set()
    newly_failed = []
    _nz_icon_stats = {'t0': time.time(), 'backoff': 0, 'deferred': 0}

    def _process(dom, override_url=None):
        nonlocal downloaded, skipped, failed, recovered, html_discovered
        if not dom or dom in seen_domains:
            return
        seen_domains.add(dom)
        path = _local_icon_path(dom)
        already_valid = os.path.exists(path) and _is_icon_valid(path)
        if already_valid:
            skipped += 1
            if dom in _missing_logo_registry:
                del _missing_logo_registry[dom]
                recovered += 1
            return
        # NUZU 2.3: a logo that failed before is retried after a day, then two,
        # up to a week - not on every build. And the whole logo step stops
        # starting new downloads after _NZ_ICON_BUDGET_S seconds. Before this, every
        # build re-tried hundreds of failed logos one at a time (most of each
        # 9-10 minute refresh run). A missing logo already falls back to a letter tile.
        _reg = _missing_logo_registry.get(dom)
        if _reg and _reg.get('retries', 0) >= 1:
            try:
                _age = (datetime.utcnow() - datetime.strptime(_reg.get('last_attempt', ''), '%Y-%m-%dT%H:%M')).total_seconds()
            except Exception:
                _age = 1e12
            if _age < 86400 * min(7, _reg.get('retries', 1)):
                _nz_icon_stats['backoff'] += 1
                return
        if time.time() - _nz_icon_stats['t0'] > _NZ_ICON_BUDGET_S:
            _nz_icon_stats['deferred'] += 1
            return
        # Track whether Tier 5 (HTML discovery) was what succeeded
        before_html = not os.path.exists(path)
        if _download_favicon(dom, override_url=override_url):
            downloaded += 1
            if dom in _missing_logo_registry:
                del _missing_logo_registry[dom]
                recovered += 1
            # If nothing existed before and HTML tier ran, count it
            if before_html:
                retries = _missing_logo_registry.get(dom, {}).get('retries', 0)
                # HTML discovery kicks in after URL tiers fail — heuristic
                html_discovered += 0   # only countable post-hoc; kept for future
        else:
            failed += 1
            newly_failed.append(dom)
            now_str = datetime.utcnow().strftime('%Y-%m-%dT%H:%M')
            if dom not in _missing_logo_registry:
                _missing_logo_registry[dom] = {
                    'retries': 1,
                    'first_seen': now_str,
                    'last_attempt': now_str,
                }
            else:
                _missing_logo_registry[dom]['retries'] = (
                    _missing_logo_registry[dom].get('retries', 0) + 1
                )
                _missing_logo_registry[dom]['last_attempt'] = now_str

    # Explicit high-quality overrides first
    for friendly, url in SOURCE_ICON_OVERRIDES.items():
        dom = SOURCE_DOMAIN_MAP.get(friendly, '') or ''
        _process(dom, override_url=url)

    # Every domain in the static map
    for dom in set(SOURCE_DOMAIN_MAP.values()):
        _process(dom)

    # Every domain auto-learned from RSS entry.source.href
    for dom in set(_AUTO_DOMAIN_CACHE.values()):
        _process(dom)

    _save_missing_logos(_missing_logo_registry)
    _save_auto_domain_cache()

    persistent_failures = [
        (d, v) for d, v in _missing_logo_registry.items()
        if v.get('retries', 0) >= 3
    ]
    total_domains = len(seen_domains)
    resolved = skipped + downloaded
    print(
        f"Brand pipeline: {total_domains} sources | "
        f"{resolved} resolved ({skipped} cached, {downloaded} downloaded) | "
        f"{recovered} recovered | {failed} failed | "
        f"auto-learned: {len(_AUTO_DOMAIN_CACHE)} domains | "
        f"persistent failures: {len(persistent_failures)} | "
        f"retry queue: {len(_missing_logo_registry)} | "
        f"waiting to retry: {_nz_icon_stats['backoff']} | "
        f"left for next build: {_nz_icon_stats['deferred']} | "
        f"{time.time() - _nz_icon_stats['t0']:.0f}s"
    )

def get_source_icon_html(source_name, size_class=''):
    """
    Return HTML for a small favicon image for this source, or a letter
    avatar if no domain is mapped. Prefers locally-cached PNGs (fast,
    no third-party dependency) with fallback to Google s2 and then to
    a letter avatar. Always returns a fixed-size element so layout is
    stable and no shift occurs as images load/fail.
    """
    if not source_name:
        source_name = ''
    friendly = get_friendly_source(source_name) if source_name else ''
    safe_name = (friendly or source_name or '?').replace('"', "'").replace('<','').replace('>','')
    cls = ('nuzu-thumb ' + size_class).strip()
    letter = (friendly[:1] or '?').upper().replace('"', "'")
    dom = get_source_domain(source_name)
    override_url = SOURCE_ICON_OVERRIDES.get(friendly)
    if dom:
        # Prefer local cache if the file exists
        local_path = _local_icon_path(dom)
        if _is_icon_valid(local_path):
            local_url = _local_icon_url(dom)
            # Remote fallback chain if local 404s somehow (rare — but robust)
            fallback = override_url or f"https://www.google.com/s2/favicons?domain={dom}&sz=128"
            onerror = (
                f"if(!this.dataset.tried){{this.dataset.tried='1';this.src='{fallback}';}}"
                f"else{{this.style.display='none';this.parentNode.classList.add('nuzu-thumb-letter');"
                f"this.parentNode.textContent='{letter}';}}"
            )
            return (
                f'<span class="{cls}" data-src-name="{safe_name}" aria-hidden="true">'
                f'<img src="{local_url}" alt="" loading="lazy" decoding="async" '
                f'referrerpolicy="no-referrer" onerror="{onerror}">'
                f'</span>'
            )
    # No local cache hit — use override URL if we have one
    if override_url:
        return (
            f'<span class="{cls}" data-src-name="{safe_name}" aria-hidden="true">'
            f'<img src="{override_url}" alt="" loading="lazy" decoding="async" '
            f'referrerpolicy="no-referrer" '
            f"onerror=\"this.style.display='none';this.parentNode.classList.add('nuzu-thumb-letter');this.parentNode.textContent='{letter}';\">"
            f'</span>'
        )
    if dom:
        url = f'https://www.google.com/s2/favicons?domain={dom}&sz=128'
        return (
            f'<span class="{cls}" data-src-name="{safe_name}" aria-hidden="true">'
            f'<img src="{url}" alt="" loading="lazy" decoding="async" '
            f'referrerpolicy="no-referrer" '
            f"onerror=\"this.style.display='none';this.parentNode.classList.add('nuzu-thumb-letter');this.parentNode.textContent='{letter}';\">"
            f'</span>'
        )
    return f'<span class="{cls} nuzu-thumb-letter" title="{safe_name}" aria-hidden="true">{letter}</span>'

def strip_source_from_title(title):
    """Remove trailing ' - Source Name' appended by RSS aggregators."""
    if " - " not in title:
        return title
    parts = title.rsplit(" - ", 1)
    suffix = parts[1].strip()
    # Only strip if suffix looks like a short source name (<=5 words)
    if len(suffix.split()) <= 5:
        return parts[0].strip()
    return title

SOURCE_TIERS = {
    # Tier 1: Major wire services + flagship public-interest outlets only
    1: {"reuters","ap news","associated press","agence france-presse","afp",
        "bbc news","bbc","new york times","nyt","washington post","wapo",
        "wall street journal","wsj","financial times","ft","the economist",
        "bloomberg","npr","pbs newshour","pbs","al jazeera","france 24",
        "deutsche welle","dw","the guardian","guardian","abc news",
        "cbs news","nbc news","usa today","propublica"},
    # Tier 2: Solid reporting with known editorial stance
    2: {"axios","politico","cnbc","foreign affairs","foreign policy",
        "the atlantic","the new yorker","forbes","time","newsweek",
        "the hill","semafor","stat news","defense news","lawfare",
        "apnews","ap","wired","mit technology review"},
    # Tier 3: Opinionated, tabloid, or partisan outlets
    3: {"fox news","breitbart","newsmax","daily wire","huffpost","vox",
        "buzzfeed","vice","daily beast","salon","slate","the intercept",
        "tmz","e! news","people magazine","just jared","hollywood life",
        "the sun","daily mail","new york post","ny post","the blaze",
        "oann","one america","epoch times","zero hedge","the federalist",
        "mother jones","jacobin","national review","weekly standard",
        "war on rocks","atlantic council","rand","brookings","cfr"},
    # Tier 4: Aggregators, social media, junk sources
    4: {"facebook","facebook.com","msn","yahoo","flipboard",
        "google news","smartnews","patch.com","modern ghana"},
}

# NUZU 2.3 (7 Nov 2026): more outlets rated. Matching is now by whole words - the
# old substring test rated "Microsoft" Tier 1 (it contains "ft") and TheWrap,
# Japan Times and Yahoo News Singapore Tier 2 (they contain "ap").
SOURCE_TIERS[1].update([
    "los angeles times", "la times", "boston globe", "cbc", "cbc news", "abc news (australia)", "sbs news",
    "rnz", "nhk", "nhk world", "kyodo", "kyodo news", "yonhap", "the irish times", "the globe and mail",
    "globe and mail", "le monde", "der spiegel", "el pais", "el país", "the hindu", "straits times",
    "the straits times", "kff health news", "the marshall project", "calmatters",
])
SOURCE_TIERS[2].update([
    "cnn", "time magazine", "the telegraph", "the independent", "sky news", "itv news", "euronews",
    "nikkei asia", "nikkei", "the japan times", "japan times", "south china morning post", "scmp",
    "times of israel", "the times of israel", "haaretz", "jerusalem post", "the jerusalem post", "al-monitor",
    "the national", "kyiv independent", "the kyiv independent", "meduza", "dawn", "hindustan times",
    "the diplomat", "rest of world", "christian science monitor", "cs monitor", "texas tribune",
    "the texas tribune", "stateline", "punchbowl news", "roll call", "the dispatch", "notus", "newsnation",
    "voice of america", "the conversation", "barron's", "marketwatch", "fortune", "business insider",
    "quartz", "financial post", "cna", "channel newsasia", "africanews", "daily maverick", "premium times",
    "mercopress", "buenos aires times", "mexico news daily", "american banker", "automotive news",
    "scotusblog", "lawfare", "defense one", "military times", "the fiscal times",
])
_NZ_TIER_RES = {
    _t: re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(_n) for _n in sorted(set(SOURCE_TIERS[_t]), key=len, reverse=True)) + r")(?![a-z0-9])")
    for _t in (1, 2, 3, 4)
}


def source_tier_explicit(raw_name):
    """The tier a source is rated at, or None if NUZU has not rated it."""
    nl = (raw_name or "").lower()
    for t in (1, 2, 3, 4):
        if _NZ_TIER_RES[t].search(nl):
            return t
    return None


def get_source_tier(raw_name):
    """Return reliability tier 1-4 (1=best). Unrated outlets count as 3 for the
    trusted-share bar, exactly as before; only rated Tier 1-2 count as trusted."""
    t = source_tier_explicit(raw_name)
    return 3 if t is None else t

def source_trust_color(raw_name):
    """Green / amber / red for rated tiers; neutral grey for an outlet not yet rated
    (it used to show red, as if unknown meant untrustworthy)."""
    t = source_tier_explicit(raw_name)
    if t == 1: return "var(--trust-hi)"
    if t == 2: return "var(--trust-mid)"
    if t is None: return "var(--ink-4)"
    return "var(--trust-lo)"

def cluster_trust_pct(cluster):
    """Return % of items from tier-1 or tier-2 sources."""
    if not cluster:
        return 0
    trusted = sum(1 for _, _, src, _ in cluster if get_source_tier(src) <= 2)
    return round(trusted / len(cluster) * 100)


def make_keyword_pattern(keywords):
    sorted_kws = sorted(keywords, key=len, reverse=True)
    escaped = [re.escape(kw) for kw in sorted_kws]
    return re.compile(
        r'(?<![a-zA-Z0-9])(' + '|'.join(escaped) + r')(?![a-zA-Z0-9])',
        re.IGNORECASE
    )

def title_matches_keywords(title_lower, pattern):
    return bool(pattern.search(title_lower))

# ====================== KEYWORDS ======================
RAW_ME_KEYWORDS = [
    "middle east","arab world","gulf states","gulf cooperation council","gcc countries",
    "levant region","maghreb region","mena region","persian gulf","arabian peninsula",
    "west asia","red sea region","iran","iranian","tehran","qom","mashhad","isfahan",
    "tabriz","khuzestan","israel","israeli","jerusalem","tel aviv","west bank",
    "gaza strip","golan heights","saudi arabia","saudi","riyadh","jeddah","neom",
    "vision 2030","united arab emirates","uae","emirates","abu dhabi","dubai","sharjah",
    "qatar","doha","kuwait","kuwait city","oman","muscat","bahrain","manama",
    "iraq","iraqi","baghdad","basra","mosul","kurdistan iraq","erbil","syria",
    "syrian","damascus","aleppo","idlib","lebanon","lebanese","beirut","jordan",
    "amman","turkey","turkish","ankara","istanbul","egypt","egyptian","cairo",
    "alexandria","yemen","yemeni","sanaa","aden","palestine","palestinian","ramallah",
    "khamenei","ayatollah","supreme leader iran","pezeshkian","benjamin netanyahu",
    "netanyahu government","israeli war cabinet","mohammed bin salman","mbs saudi",
    "saudi crown prince","mohammed bin zayed","mbz","recep tayyip erdogan",
    "abdel fattah el sisi","tamim bin hamad al thani","king abdullah jordan",
    "bashar al assad","middle east war","military escalation middle east",
    "proxy war middle east","militia middle east","airstrike middle east",
    "drone strike middle east","missile attack middle east","ballistic missile middle east",
    "red sea shipping attack","military buildup middle east","hezbollah","hamas",
    "palestinian islamic jihad","irgc","islamic revolutionary guard corps","houthis",
    "ansar allah","popular mobilization forces","aqap","isis","isis-k","islamic state",
    "gaza war","israel gaza war","gaza ceasefire","israel hezbollah conflict",
    "yemen civil war","red sea crisis","syria civil war","iran nuclear program",
    "uranium enrichment","iran centrifuges","natanz nuclear facility",
    "fordow nuclear facility","iaea iran","jcpoa","iran nuclear deal","snapback sanctions",
    "brent crude","wti crude","oil supply disruption","opec","opec+",
    "oil tanker attack","hormuz blockade","strait of hormuz","red sea shipping",
    "suez canal shipping","iran oil exports","us middle east policy","us centcom",
    "centcom strikes","american troops iraq","us troops syria","russia middle east policy",
    "china iran deal","abraham accords","israel normalization","saudi israel normalization",
    "arab league","iran saudi relations","hezbollah rocket barrage","axis of resistance",
    "iran proxy war","iran leadership crisis","iran power struggle","iran succession crisis",
    "iran regime stability","iran missile stockpile","iran retaliation israel",
    "israel strike iran","israel iran escalation","persian gulf naval standoff",
    "houthi missile attacks shipping","bab el mandeb strait crisis",
    "global shipping disruption red sea","saudi nuclear program","uae nuclear program",
    "bunker buster strike iran","iran nuclear facilities","natanz","fordow",
    "iran escalation","october 7 attack","hamas october 7","gaza ground offensive",
    "rafah offensive","rafah crossing","gaza hostage crisis","israeli hostages",
    "hostage negotiations gaza","ceasefire negotiations gaza","gaza aid convoy",
    "gaza famine warning","west bank raids","settler violence west bank",
    "iran proxy network","iran hardliners vs reformists","iran internet blackout",
    "iran economic collapse","iran shadow fleet","iran drone exports","iran russia drone deal",
    "israel iran direct conflict","middle east geopolitical risk",
    "eastern mediterranean gas fields","levant gas dispute","middle east arms race",
    "drone proliferation middle east","aircraft carrier persian gulf","osint iran military",
    "oil price spike middle east conflict","emergency diplomacy middle east",
    "iron dome","arrow missile defense","shahed drone","cyber warfare israel iran",
    "iran war","iran strikes","iran nuclear strikes","operation midnight hammer",
    "iran regime change","irgc strikes","hormuz strait","us israel iran",
    "maximum pressure iran","qatar energy","missile sites","missile threat",
    "war rages","drone","drones","dubai property","oil","energy price","oil fields",
    "military operations","crude","crude oil","crude exports","tanker","scarcity",
    "rifle","jews","jewish","israelis","rare earth","vaccine","ground troops",
    "muslim","lebenon","energy shock","gas-dependent","satellite images","flooding",
    "nuclear","nuclear energy","kurds","northern iraq","nowruz","top leaders",
    "energy fallout","humanitarian","humanitarian aid","nuclear submarine",
    "2026 iran war","us israel iran","b-2 stealth bomber iran",
    "khamenei death","supreme leader killed","irgc leadership","iran regime collapse",
    "iran protest 2026","iranian revolution 2026","tehran uprising",
    "strait of hormuz closed","hormuz blockade 2026","oil tanker seized",
    "natanz destroyed","fordow strike","iranian nuclear facilities bombed",
    "iran retaliation","iran missile barrage","iran drone swarm",
    "us bases attacked qatar","us bases uae attacked","bahrain base strike",
    "hezbollah escalation 2026","southern lebanon strike","beirut 2026",
    "hamas hostage deal","gaza ceasefire 2026","rafah 2026","west bank escalation",
    "saudi iran normalization","arab league 2026","mbs 2026",
    "global oil shock 2026","energy crisis europe","lng shortage",
    "world war three","ww3 fears","nuclear escalation risk","regional war",
    "gulf diaspora","dubai evacuation","qatar evacuation",
    "karaj deadly strike","enriched uranium seize","mina al ahmadi refinery",
    "desalination plant attack","iran children hospital","tehran children hospital",
    "irgc commander killed","lebanese icc","baharestan esfahan","isfahan strikes",
    "uss george hw bush","destroyer strike group",
    "pakistan lng shortage iran","china teapot refineries",
    "india ocean iran war","us sinks iranian","indian ocean war iran",
    "pope leo iran","macron lee hormuz","macron criticises trump iran","hormuz reopen",
    "gulf investments geopolitical","qatar tanker attack",
    "kuwait fire desalination","oman muscat statement","bahrain manama airport",
    "iran opposition forces","iran internet blackout","iran economic collapse",
    "iran drone exports","iran russia drone deal","iran proxy network",
    "bunker buster iran","israel death by hanging","btselem dehumanization",
    "war crimes palestinians","dehumanization report",
]
ME_KEYWORDS = set(kw.lower() for kw in RAW_ME_KEYWORDS)

RAW_US_KEYWORDS = [
    "us politics","american politics","federal government","state government",
    "local government","congress news","senate news","house of representatives",
    "supreme court rulings","scotus decisions","federal court cases",
    "district court rulings","appellate court rulings","executive orders",
    "white house briefing","presidential address","press secretary briefing",
    "election news","election updates","election coverage","presidential election",
    "midterm elections","senate races","house races","governor races","mayoral races",
    "ballot initiatives","referendums","voter turnout","voter suppression",
    "election integrity","mail in voting","absentee ballots","early voting",
    "voter id laws","electoral college","swing states","battleground states",
    "red states","blue states","purple states","political polling","approval ratings",
    "favorability ratings","policy proposals","legislative agenda","bipartisan bill",
    "partisan divide","filibuster","budget reconciliation","government shutdown",
    "federal budget","national debt","deficit spending","tax reform","irs policy",
    "corporate tax","income tax","capital gains tax","inflation rate","cpi inflation",
    "ppi inflation","interest rates","federal reserve policy","fed rate hike",
    "fed rate cuts","unemployment rate","job growth","labor market","wage growth",
    "housing market","mortgage rates","rent prices","real estate trends",
    "housing affordability","homelessness policy","healthcare policy","medicare",
    "medicaid","affordable care act","obamacare","drug pricing","prescription costs",
    "public health policy","pandemic response","vaccine policy","immigration policy",
    "border security","asylum policy","deportation policy","daca","visa policy",
    "refugee policy","foreign policy","us china relations","us russia relations",
    "us iran policy","nato policy","defense spending","military budget","pentagon news",
    "national security","intelligence community","fbi","nsa","homeland security",
    "cybersecurity policy","cyber attacks","infrastructure security","critical infrastructure",
    "energy policy","oil production","gas prices","renewable energy","solar power",
    "wind energy","nuclear energy policy","climate change policy","carbon emissions",
    "environmental protection","epa regulations","water policy","agriculture policy",
    "farm bill","food supply chain","trade policy","tariffs","global trade",
    "supply chain disruptions","manufacturing policy","industrial policy","antitrust law",
    "big tech regulation","ai regulation","data privacy law","section 230",
    "social media policy","digital rights","free speech law","first amendment cases",
    "second amendment cases","gun control policy","gun rights","crime rates",
    "policing policy","criminal justice reform","prison reform","sentencing laws",
    "drug policy","opioid crisis","fentanyl crisis","education policy","student loans",
    "tuition costs","k-12 education","curriculum debates","school funding","charter schools",
    "culture war issues","gender policy","civil rights","voting rights act",
    "discrimination law","supreme court nominations","judicial appointments",
    "political scandals","ethics investigations","lobbying","lobbying disclosure",
    "campaign finance","super pacs","dark money","election interference","misinformation",
    "disinformation","media bias","journalism ethics","breaking news us","policy analysis",
    "political analysis","expert commentary","think tank reports","government data releases",
    "economic indicators","consumer confidence","retail sales","manufacturing index",
    "housing starts","building permits","transportation policy","infrastructure bill",
    "highways funding","public transit","aviation policy","airline industry","faa regulation",
    "ev policy","electric vehicles","automotive regulation","tech innovation policy",
    "space policy","nasa missions","spacex policy","telecommunications policy","5g rollout",
    "broadband access","rural internet","urban development","zoning laws","land use policy",
    "disaster response","emergency management","fema response","wildfire policy",
    "hurricane response","climate disasters","insurance markets","banking regulation",
    "financial markets","stock market news","dow jones","nasdaq","earnings reports",
    "corporate governance","mergers and acquisitions","startup funding","venture capital",
    "labor unions","strikes","labor disputes","minimum wage","gig economy",
    "workplace regulation","osha policy","diversity equity inclusion policy",
    "government oversight","inspector general reports","whistleblower cases","transparency",
    "freedom of information act","foia requests","investigative journalism",
    "watchdog reporting","accountability journalism","fact checking","verification",
    "press releases","data journalism","open data","public records","expert analysis",
    "peer reviewed studies","policy outcomes","trend analysis","risk assessment",
    "geopolitical risk","economic outlook","future forecasts","us economy","economic growth",
    "recession risk","fiscal policy","monetary policy","consumer spending",
    "productivity growth","manufacturing output","services sector","small business trends",
    "corporate layoffs","hiring trends","job openings","labor participation rate",
    "unionization trends","antitrust cases","monopoly regulation","tech monopolies",
    "platform regulation","social media companies","content moderation","digital censorship",
    "online speech","misinformation campaigns","election security","voting machines",
    "cybersecurity threats","hacking incidents","ransomware attacks","data breaches",
    "identity theft","privacy concerns","surveillance policy","facial recognition law",
    "biometric data","border surveillance","immigration raids","sanctuary cities",
    "deportation flights","refugee intake","asylum backlog","immigration courts",
    "border wall policy","foreign aid","military alliances","defense contracts",
    "arms sales","weapons systems","drone warfare","cyber warfare","space force",
    "nuclear policy","arms control treaties","sanctions policy","trade agreements",
    "export controls","tariffs china","tariffs europe","trade war","global markets",
    "currency exchange","dollar strength","inflation expectations","bond market",
    "treasury yields","housing affordability crisis","urban housing crisis",
    "infrastructure investment","public works projects","transportation funding",
    "rail systems","high speed rail","airline safety","aviation incidents",
    "supply chain logistics","port congestion","trucking industry","fuel prices",
    "energy independence","oil reserves","strategic petroleum reserve",
    "clean energy transition","green energy policy","climate legislation",
    "emissions targets","carbon pricing","environmental justice","water shortages",
    "drought conditions","wildfire seasons","hurricane tracking","disaster recovery funding",
    "insurance premiums","banking stability","financial regulation","fintech innovation",
    "cryptocurrency regulation","digital assets","blockchain policy",
    "central bank digital currency","cbdc policy","ai innovation","ai startups",
    "ai governance","automation jobs","future of work","remote work policy",
    "hybrid work trends","workplace productivity","labor shortages","skills gap",
    "education reform","public school funding","higher education policy",
    "student debt relief","loan forgiveness","campus protests","academic freedom",
    "free speech campuses","civil liberties","human rights us","police reform",
    "qualified immunity","incarceration rates","prison conditions","parole policy",
    "rehabilitation programs","drug legalization","marijuana policy",
    "border fentanyl trafficking","healthcare costs","insurance coverage",
    "hospital systems","medical workforce","telehealth expansion","pharmaceutical industry",
    "drug approvals","fda policy","pandemic preparedness","vaccine rollout",
    "disease outbreaks","public health emergencies","science funding","research grants",
    "innovation policy","space exploration","satellite systems","gps systems",
    "telecommunications law","internet access","digital divide","rural broadband expansion",
    "urban infrastructure","smart cities","technology adoption","consumer tech policy",
    "product safety","recalls","supply shortages","retail trends","consumer confidence index",
    "economic forecasts","policy debates","public hearings","committee investigations",
    "special counsel investigations","ethics violations","campaign violations",
    "political donations","fundraising totals","election ads","media coverage",
    "press conferences","interviews politicians","debate performances","primary elections",
    "caucuses","delegate counts","convention news","party platforms",
    "republican party news","democratic party news","independent candidates",
    "third party politics","libertarian party","green party","political ideology",
    "conservatism","liberalism","populism","nationalism","globalization","isolationism",
    "political polarization","bipartisan cooperation","legislative gridlock",
    "judicial review","constitutional amendments","civil cases","criminal cases",
    "legal precedent","supreme court majority","dissenting opinions","oral arguments",
    "legal briefs","case filings","appeals process","justice department investigations",
    "attorney general actions","federal prosecutions","white collar crime",
    "corporate fraud","insider trading","financial crime","public corruption",
    "ethics reforms","transparency initiatives","whistleblower protections",
    "government accountability","civic participation","voter registration",
    "turnout efforts","campaign volunteering","grassroots activism","political organizing",
    "community engagement","public forums","town meetings","citizen initiatives",
    "public referenda","open government","watchdog groups","nonprofit reporting",
    "independent journalism","media ecosystem","news consumption trends",
    "america first","trump doctrine","trump 2.0","peace through strength",
    "maximum pressure","trump foreign policy","trump national security",
    "deter china","china deterrence","indo pacific","taiwan defense",
    "ukraine ceasefire","ukraine peace deal","nato burden sharing",
    "western hemisphere","monroe doctrine","narco terrorism","cartel national security",
    "panama canal","greenland threat","border national security","homeland defense",
    "trump tariffs","elon musk","jd vance","maga movement","deep state",
    "fake news","cancel culture","woke agenda","dei backlash",
    "transgender rights debate","abortion ban","gun rights","second amendment",
    "border crisis","illegal immigration","election fraud claims","big tech censorship",
    "section 230 reform","twitter files","fox news bias","inflation spike",
    "recession warning","stock market crash","bitcoin crypto","ev mandate",
    "climate change hoax","green new deal","ozempic weight loss",
    "big pharma corruption","vaccine injury claims","covid lab leak",
    "ukraine aid package","israel gaza war","china trade war","tariffs on china",
    "ai deepfake","chatgpt regulation","tesla stock","elon musk trump",
    "vance vp","maga rally","trump assassination attempt","secret service failure",
    "fbi investigation","doj corruption","impeachment talk","government shutdown threat",
    "national debt ceiling","tax cuts for rich","student loan forgiveness",
    "campus protest","free speech on campus","civil rights movement",
    "black lives matter","defund the police","criminal justice","death penalty",
    "border fentanyl","cartel violence","asylum seeker","deportation flight",
    "sanctuary city","immigration court backlog","daca dreamers","visa overstays",
    "chain migration","h1b visa abuse","ai job loss","automation unemployment",
    "hawaii","marines","amphibious","assault ship","nato allies",
    "wall street","inflation","energy price","stocks","american","americans",
    "americans expect","americans worry","oil fields","military operations",
    "crude","crude oil","crude exports","us households","cuba","tanker",
    "scarcity","rifle","harvard","jeffrey epstein","epstein","ghislaine maxwell",
    "epstein files","clinton","bill clinton","hillary clinton","kamala harris",
    "gavin newsom","sam altman","openai","rare earth","amazon","vaccine",
    "kc-135","ground troops","new jersey","mexico","costa rica","costa rican",
    "judge","deportation","deport","deported","immigration law","pump","wallet",
    "financial crisis","financial","energy shock","gas-dependent","world cup",
    "satellite images","us deploys","us deployment","pete hegseth","new york times",
    "homeland security","executive order","flooding","summer heat","southwest",
    "climate change","governor","swalwell","california","dea","prosecutors",
    "probe","drug traffickers","overweight","obese","obesity","fbi agents","cia agents",
    "nuclear","nuclear energy","top leaders","campaigns","campaign for governor",
    "mail ballots","mail-in ballots","election day","pentagon","energy fallout",
    "humanitarian","humanitarian aid","protestor","protestors","corpus christi",
    "michigan","immigration operation","florida","boston","fuel tax",
    "police","police officer","police officers","nuclear submarine","reporters",
    "mar-a-lago","palm beach",
    "2026 midterms","midterm elections 2026","house elections 2026",
    "senate elections 2026","primary elections 2026","texas primaries 2026",
    "north carolina primaries 2026","arkansas primaries 2026",
    "trump administration","trump iran war","trump fires pam bondi",
    "pam bondi ousted","trump ousts army chief","randy george fired",
    "pete hegseth defense secretary","hegseth ousts generals",
    "supreme court birthright citizenship","trump birthright ban",
    "ed martin prosecutor","ed martin interim us attorney",
    "partial government shutdown","homeland security funding",
    "trump national address iran","trump threatens nato exit",
    "artemis ii launch","artemis ii astronauts","historic moon mission",
    "tiger woods bodycam","tiger woods dui arrest","tiger woods florida crash",
    "severe weather tornadoes","midwest tornadoes","south tornadoes",
    "trump mixed messages iran","another vietnam iran",
    "us forces iran ground troops","trump iran operations end soon",
    "chuck schumer dhs shutdown","pope leo off ramp","pope leo iran war",
    "lawless ice cbp","ice violations camp","milwaukee leaders ice",
    "ice inspectors violations","detention standards camp east montana",
    "trump belated case war iran","trump administration sues states",
    "regulate prediction markets","attorney general pam bondi departure",
    "todd blanche acting ag","acting attorney general","blanche acting role",
    "pam bondi out doj","trump fires loyal friend",
    "army chief general randy george","donald trump ceasefire claims",
    "nato exit threat","pete hegseth decision oust",
    "donald trump live announcement","trump unveils global tariffs",
    "restore fairness tariffs","democrats string elections",
    "wisconsin election","israel takes new territory gaza",
    "squeezing hamas netanyahu","seized corridor land",
    "trump allied prosecutor","undermine biden pardons",
    "joseph r biden jr family","former white house clemency",
    "todd blanche searches","no kings protest","anti trump protest 2026",
    "protest march 2026","civil unrest us","doge spending cuts",
    "elon musk government efficiency","department of government efficiency",
    "federal layoffs 2026","government workforce reduction","bureaucracy cuts",
    "social security cuts","medicaid cuts 2026","entitlement reform 2026",
    "doge savings claims","government spending cuts impact",
    "kash patel","pete hegseth news","kristi noem","cabinet shake 2026",
    "trump cabinet 2026","ed martin unorthodox",
    "trump tariffs supreme court","tariffs ruled unconstitutional","tariff pause",
    "trump approval rating 2026","trump second term","jd vance 2026","maga midterms",
    "2026 midterm elections","house flip 2026","senate 2026","democrat wave",
    "republican hold senate","generic ballot","midterm polling","swing district",
    "ice enforcement 2026","abolish ice","deportation flights 2026",
    "sanctuary city crackdown","measles outbreak 2026","vaccine hesitancy 2026",
    "public health emergency us","one big beautiful bill",
    "make america healthy again","maha policy","trumprx","trump accounts savings",
    "credit card interest cap","special senate elections","state budget tightening",
    "house seat special","democrat outperform","blue wave",
    "us journalist kidnapped","us central command",
    "child care costs us","gas prices rise iran us",
    "birth right citizenship","us navy south china sea",
    "war","oil","immigration","campaign","US Navy","aircraft carrier","Persian Gulf",
    "Donald Trump","polling data","debate night","primary election",
    "Democratic Party","Republican Party","White House","Capitol Hill",
    "Senate race","Epstein list","court documents","unsealed files",
    "Ghislaine trial","flight logs","southern border","illegal crossing",
    "migrant caravan","asylum seekers","ICE agents","border patrol",
    "mass deportation","immigration reform","cartel smuggling",
    "diet epidemic","childhood obesity","BMI index","fitness crisis",
    "public health alert","CDC report","drug bust","cartel operation",
    "SWAT raid","arrest warrant","law enforcement","corruption probe",
    "extreme weather","hurricane warning","wildfire season","heat advisory",
    "global warming","sea level rise","storm surge","Texas coast",
    "tech billionaire","supply chain crisis","China minerals","COVID booster",
    "FIFA World Cup","soccer tournament","spy satellite","reconnaissance images",
    "American families","public opinion","relief effort","protest march",
    "demonstration rally","riot control","carrier strike group","defense budget",
    "air force base","Middle East conflict","energy crisis","commodity trading",
    "vice presidential","cabinet nominee","ballot box","voter fraud claims",
    "Epstein island","document dump","border wall","public health",
    "fentanyl seizure","police raid","wildfire alert","rare earth minerals",
    "world cup final","satellite surveillance","humanitarian crisis",
    "protest violence","shipping lanes","oil tanker attack","economic sanctions",
    "missile defense","allied summit","naval exercise","amphibious landing",
    "Marine expeditionary unit","MEU","special operations","SEAL team",
    "Delta Force","Federal Reserve","real estate bubble","foreclosure wave",
    "debt ceiling","budget deficit","Social Security","entitlement reform",
    "Supreme Court","Roe v Wade","abortion rights","gun control","assault rifle ban",
    "background checks","mass shooting","school shooting","active shooter",
    "lockdown drill","prescription drugs","gain-of-function research",
    "lockdown protest","freedom convoy","January 6","voter ID","ballot harvesting",
    "drop boxes","Dominion voting","election fraud","audit results","recount battle",
    "swing state recount","Georgia runoff","Arizona audit","Pennsylvania primary",
    "Michigan primary","super PAC","political ad","attack ad","debate stage",
    "town hall","rally crowd","endorsement list","VP pick","running mate",
    "transition team","inauguration day","cabinet confirmation","Senate hearing",
    "filibuster rule","Supreme Court nominee","judicial activism","originalism",
    "constitutional crisis","executive privilege","subpoena fight",
    "impeachment inquiry","special counsel","Mueller report","Durham investigation",
    "classified documents","Mar-a-Lago raid","Jack Smith","laptop scandal",
    "influence peddling","foreign lobbying","FARA violation","espionage act",
    "whistleblower","intelligence leak","Snowden","Assange","WikiLeaks",
    "shadow government","military industrial complex","defense contractor",
    "Lockheed Martin","Raytheon","Boeing stock","war profiteering","endless war",
    "Afghanistan withdrawal","Kabul evacuation","Taliban takeover",
    "ISIS-K","drone strike","civilian casualty","rules of engagement","ROE",
    "counterterrorism","special forces raid","bin Laden raid","ceasefire talks",
    "hostage release","border fence","war crimes probe","ICC warrant",
    "energy embargo","US LNG terminal","Arctic oil","North Sea drilling",
    "Keystone XL cancellation","pipeline protest","environmental activism",
    "Extinction Rebellion","Just Stop Oil","climate protest","IRA subsidies",
    "fossil fuel phaseout","coal plant closure","free speech","national security risk",
    "FISA warrant","warrantless wiretap","child exploitation","DNI report",
    "annual threat assessment","urban warfare","tunnel network",
    "asymmetric warfare","guerrilla tactics","insurgency","counterinsurgency",
    "nation building","regime change","foreign meddling","disinformation campaign",
    "hybrid warfare","psyops","propaganda","mainstream narrative","fact check",
    "culture war","DEI initiative","diversity equity inclusion",
    "athletic scholarship","medical malpractice","big pharma profit",
    "opioid settlement","Purdue Pharma","Sackler family","Purdue bankruptcy",
    "addiction crisis","overdose death","Narcan distribution","fentanyl test strip",
    "harm reduction","safe injection site","drug decriminalization","Oregon Measure 110",
    "Portland crime wave","shoplifting epidemic","smash and grab","retail theft",
    "organized retail crime","police defund","chokehold ban","body cam footage",
    "use of force policy","deadly force","no knock warrant","Breonna Taylor",
    "George Floyd","BLM protest","racial justice","back the blue","law and order",
    "tough on crime","bail reform","catch and release","recidivism rate",
    "mass incarceration","private prison","sentencing reform","mandatory minimum",
    "three strikes law","juvenile justice","school to prison pipeline",
    "truancy","dropout rate","education crisis","teacher shortage","voucher program",
    "charter school","homeschooling boom","Epstein client list","Lolita Express",
    "Epstein black book","elite pedophile ring","MeToo movement",
    "whistleblower protection","retaliation claim","discrimination lawsuit",
    "class action","supply chain disruption","port backlog",
    "shipping container shortage","maritime security","insurance premium",
    "freight cost","inflation driver","consumer price index","CPI report",
    "PCE inflation","core inflation","great resignation","quiet quitting",
    "return to office","hybrid work","banking crisis","Signature Bank",
    "First Republic","regional bank stress","deposit flight","too big to fail",
    "New York","Los Angeles","Chicago","Houston","Phoenix","Philadelphia",
    "San Antonio","San Diego","Dallas","Jacksonville","Fort Worth","San Jose",
    "Austin","Charlotte","Columbus","Indianapolis","San Francisco","Seattle",
    "Denver","Oklahoma City","Nashville","Washington DC","El Paso","Las Vegas",
    "Boston","Detroit","Louisville","Portland","Memphis","Baltimore","Milwaukee",
    "Albuquerque","Tucson","Fresno","Sacramento","Atlanta","Mesa","Kansas City",
    "Raleigh","Colorado Springs","Omaha","Miami","Virginia Beach","Long Beach",
    "Oakland","Minneapolis","Bakersfield","Tulsa","Tampa","Arlington",
    "Aurora","Wichita","Cleveland","New Orleans","Henderson","Honolulu",
    "Anaheim","Orlando","Lexington","Stockton","Riverside","Irvine","Newark",
    "Santa Ana","Cincinnati","Pittsburgh","Saint Paul","Greensboro",
    "Jersey City","Durham","Lincoln","North Las Vegas","Plano","Anchorage",
    "Gilbert","Madison","Reno","Chandler","St. Louis","Chula Vista","Buffalo",
    "Fort Wayne","Lubbock","St. Petersburg","Toledo","Laredo","Port St. Lucie",
    "Glendale","Irving","Winston-Salem","Chesapeake","Garland","Scottsdale",
    "Boise","Hialeah","Frisco","Richmond","Cape Coral","Norfolk","Spokane",
    "Huntsville","Santa Clarita","Tacoma","Fremont","McKinney","San Bernardino",
    "Baton Rouge","Modesto","Fontana","Salt Lake City","Moreno Valley",
    "Des Moines","Worcester","Yonkers","Fayetteville","Sioux Falls","Grand Prairie",
    "Rochester","Tallahassee","Little Rock","Amarillo","Overland Park",
    "Augusta","Mobile","Oxnard","Grand Rapids","Peoria","Vancouver","Knoxville",
    "Birmingham","Montgomery","Providence","Huntington Beach","Brownsville",
    "Chattanooga","Fort Lauderdale","Tempe","Akron","Clarksville","Ontario",
    "Newport News","Elk Grove","Cary","Salem","Pembroke Pines","Eugene",
    "Santa Rosa","Rancho Cucamonga","Shreveport","Garden Grove","Oceanside",
    "Fort Collins","Springfield","Murfreesboro","Surprise","Lancaster","Denton",
    "Roseville","Palmdale","Corona","Salinas","Killeen","Paterson","Alexandria",
    "Hollywood","Hayward","Charleston","Macon","Lakewood","Sunnyvale","Naperville",
    "Joliet","Bridgeport","Mesquite","Pasadena","Olathe","Escondido","Savannah",
    "McAllen","Gainesville","Pomona","Rockford","Thornton","Waco","Visalia",
    "Syracuse","Columbia","Midland","Miramar","Palm Bay","Jackson","Coral Springs",
    "Victorville","Elizabeth","Fullerton","Meridian","Torrance","Stamford",
    "West Valley City","Orange","Cedar Rapids","Warren","Hampton","New Haven",
    "Kent","Dayton","Fargo","Lewisville","Carrollton","Round Rock","Sterling Heights",
    "Santa Clara","Norman","Abilene","Pearland","Athens","College Station",
    "Clovis","West Palm Beach","Allentown","North Charleston","Simi Valley",
    "Topeka","Wilmington","Lakeland","Thousand Oaks","Concord","Vallejo",
    "Ann Arbor","Broken Arrow","Fairfield","Lafayette","Hartford","Arvada",
    "Berkeley","Independence","Billings","Cambridge","Lowell","Odessa",
    "High Point","League City","Antioch","Richardson","Goodyear","Pompano Beach",
    "Nampa","Menifee","Las Cruces","Clearwater","West Jordan","New Braunfels",
    "Manchester","Miami Gardens","Waterbury","Provo","Evansville","Westminster",
    "Elgin","Conroe","Greeley","Lansing","Buckeye","Tuscaloosa","Allen",
    "Carlsbad","Everett","Beaumont","Murrieta","Rio Rancho","Temecula","Tyler",
    "Davie","South Fulton","Sparks","Gresham","Santa Maria","Pueblo",
    "Hillsboro","Sugar Land","Ventura","Downey","Costa Mesa","Centennial",
    "Edinburg","Spokane Valley","Jurupa Valley","Bend","West Covina","Boulder",
    "Palm Coast","Lee's Summit","Dearborn","Green Bay","St. George","Woodbridge",
    "Brockton","Renton","Sandy Springs","Rialto","El Monte","Vacaville",
    "Fishers","South Bend",
    "Alabama","Alaska","Arizona","Arkansas","California","Colorado","Connecticut",
    "Delaware","Florida","Georgia","Hawaii","Idaho","Illinois","Indiana","Iowa",
    "Kansas","Kentucky","Louisiana","Maine","Maryland","Massachusetts","Michigan",
    "Minnesota","Mississippi","Missouri","Montana","Nebraska","Nevada",
    "New Hampshire","New Jersey","New Mexico","North Carolina","North Dakota",
    "Ohio","Oklahoma","Oregon","Pennsylvania","Rhode Island","South Carolina",
    "South Dakota","Tennessee","Utah","Vermont","Virginia","West Virginia",
    "Wisconsin","Wyoming",
    "Juneau","Hartford","Dover","Frankfort","Annapolis","Lansing","Saint Paul",
    "Jefferson City","Helena","Carson City","Concord","Trenton","Santa Fe",
    "Albany","Bismarck","Harrisburg","Pierre","Montpelier","Olympia",
    "Charleston","Cheyenne",
]
US_KEYWORDS = set(kw.lower() for kw in RAW_US_KEYWORDS)

RAW_SPORTS_KEYWORDS = [
    "march madness","college basketball","arizona wildcats","purdue boilermakers",
    "miami hurricanes","villanova wildcats","utah state aggies","ncaa tournament",
    "ncaa bracket","march madness bracket","sports news","latest sports news",
    "breaking sports news","football news","nfl news","nba news","mlb news","nhl news",
    "soccer news","premier league news","champions league news","world cup news",
    "fifa world cup","copa america","euro cup","la liga news","serie a news",
    "bundesliga news","mls news","college football news","college basketball news",
    "nba finals","super bowl","world series","stanley cup","olympics news",
    "olympics schedule","olympics results","summer olympics","winter olympics",
    "tennis news","grand slam tennis","wimbledon news","us open tennis",
    "australian open tennis","french open tennis","atp rankings","wta rankings",
    "formula 1 news","f1 standings","f1 race results","f1 qualifying","f1 drivers",
    "lewis hamilton news","max verstappen news","ferrari f1","mercedes f1",
    "red bull racing","golf news","pga tour news","masters tournament","us open golf",
    "british open golf","ryder cup","tiger woods news","surfing news","world surf league",
    "surfing competitions","big wave surfing","surf forecast","nba trade rumors",
    "nfl trade rumors","mlb trades","transfer rumors soccer","transfer window",
    "player injuries","injury report nfl","nba injury report","fantasy football",
    "fantasy basketball","fantasy sports news","sports betting news","esports news",
    "college recruiting news","draft prospects nfl","nba draft news","mlb draft",
    "nhl draft","sports analytics","advanced stats sports","player statistics",
    "team standings","league standings","power rankings","sports highlights","game recap",
    "post match analysis","sports commentary","athlete interviews","locker room news",
    "coaching changes","head coach firing","sports scandals","doping scandals",
    "anti doping agency","olympic doping cases","sports law","contract negotiations",
    "player contracts","salary cap nfl","salary cap nba","free agency news",
    "transfer fees soccer","youth academy soccer","women sports news","wnba news",
    "women soccer news","women tennis news","women golf news","title ix sports",
    "college athletics news","ncaa rules","nil deals college athletes",
    "sponsorship deals athletes","sports marketing","sports media rights",
    "broadcasting deals sports","streaming sports","live sports streaming",
    "sports tv ratings","fan attendance sports","stadium news","arena construction",
    "sports business news","franchise valuations","team ownership news","league expansion",
    "expansion teams","relocation teams","sports history","greatest athletes",
    "hall of fame sports","olympic history","world records sports","track and field news",
    "marathon running news","cycling tour de france","cycling news","boxing news",
    "mma news","ufc fights","fight night results","boxing title fights","heavyweight boxing",
    "sports injuries recovery","athlete training","sports science","nutrition athletes",
    "fitness training sports","sports psychology","mental health athletes",
    "fan reactions sports","social media sports trends","viral sports moments",
    "sports controversies","referee decisions","var decisions soccer",
    "instant replay sports","officiating controversies","sports governance",
    "fifa governance","ioc decisions","ncaa decisions","sports politics","olympic boycotts",
    "national team news","international friendlies","qualifiers world cup",
    "regional tournaments","asian cup soccer","african cup nations","concacaf gold cup",
    "sports rivalries","el clasico","manchester derby","nba rivalries","nfl rivalries",
    "buzzer beater shots","overtime games","penalty shootouts","comeback victories",
    "underdog wins","championship celebrations","trophy presentations","medal ceremonies",
    "sports technology","var technology","goal line technology","wearable tech athletes",
    "performance tracking sports","analytics software sports","scouting reports",
    "talent evaluation","combine results nfl","pro day results","training camp updates",
    "preseason games","regular season schedule","playoff bracket","postseason results",
    "finals mvp","league mvp","rookie of the year","defensive player of the year",
    "golden boot soccer","heisman trophy","sports awards","athlete retirements",
    "comeback stories athletes","transfer confirmations","contract extensions",
    "loan deals soccer","sports agencies","agent negotiations","youth tournaments",
    "high school sports news","amateur sports news","grassroots sports","outdoor sports news",
    "surfing conditions","beach conditions surfing","swell forecast",
    "surf competitions schedule","extreme sports news","x games","skateboarding news",
    "snowboarding news","skiing competitions","climbing competitions","triathlon events",
    "ironman competitions","motorsports news","nascar news","indycar news",
    "rally racing news","endurance racing","le mans 24 hours","formula e news",
    "sports innovation","fan engagement sports","ticket sales sports",
    "merchandise sales sports","sports branding","media interviews athletes",
    "press conferences sports","training drills","game day preparation",
    "tactical analysis sports","formations soccer","playbooks nfl","offensive schemes nba",
    "defensive strategies sports","coaching tactics","sports journalism",
    "sports documentaries","behind the scenes sports","iconic moments sports",
    "front office sports","sportico","sports business journal","defector sports",
    "bleacher report","yardbarker","sb nation","sportskeeda","goal.com","marca english",
    "l equipe","cricbuzz","espncricinfo","mma fighting","boxing scene","golf digest",
    "motorsport.com","autosport","cyclingnews","world rugby","rugbypass",
    "cricket australia","the ringer sports","players tribune",
    "march madness 2026","ncaa mens basketball 2026","march madness scores 2026",
    "super bowl 2026","winter olympics 2026","nfl draft 2026","nba playoffs 2026",
    "mlb opening day 2026","nhl stanley cup 2026","kentucky derby 2026",
    "wimbledon 2026","us open 2026","masters 2026","world cup","boxing",
    "world boxing","wembley","golf","olympics","olympic","overtime","brackets",
    "huge lead","all-time","champ","champion","boxer","fighter","competition",
    "chess","surfing","surfing event","surfing events","surf",
    "f1","race","races","racing","f1 race","f1 races","f1 racing",
    "world cup 2026","fifa world cup 2026","world cup usa canada mexico",
    "world cup host city","world cup schedule 2026","world cup bracket 2026",
    "nba mvp 2026","nba trade deadline","nfl offseason 2026","super bowl lxi",
    "super bowl 2027","mlb trade deadline 2026","nhl trade deadline",
    "milan cortina 2026","olympic games italy","caitlin clark","angel reese",
    "paige bueckers wnba","wnba season 2026","victor wembanyama","luka doncic trade",
    "lebron james retirement","patrick mahomes","travis kelce","jalen hurts super bowl",
    "masters 2026","pga championship 2026","us open golf 2026","ryder cup 2026",
    "wimbledon 2026","us open tennis 2026","french open 2026","australian open 2026",
    "novak djokovic","carlos alcaraz","jannik sinner","coco gauff",
    "aryna sabalenka 2026","iga swiatek 2026","formula 1 2026","f1 season 2026",
    "max verstappen","lewis hamilton ferrari","ufc 2026","conor mcgregor return",
    "jake paul boxing","mike tyson","tiger woods car crash","tiger woods legal",
    "tiger woods 2026","horse racing 2026","kentucky derby 2026","triple crown",
    "transfer window 2026","premier league 2026","champions league final 2026",
    "erling haaland","kylian mbappe","lamine yamal","jude bellingham",
    "copa america 2026","concacaf 2026","usmnt world cup","uswnt",
    "commonwealth games 2026","glasgow 2026","asian games 2026",
    "sports gambling 2026","sports betting expansion","nil deals 2026",
    "lakers vs thunder","lakers oklahoma city","uconn south carolina",
    "uconn huskies women","pirates konnor griffin","pirates extension griffin",
    "fa cup predictions sutton","fa cup quarter finals",
    "f1 racing qualifying","f1 thorny issues","chelsea fernandez dropped",
    "tottenham de zerbi","county championship radio","carabao cup final",
    "ncaa final four","ncaa tournament expansion","mens college basketball",
    "womens college basketball","mlb jackie robinson day","uci womens worldtour",
    "dwars door vlaanderen","world mens curling championship","candidates tournament chess",
    "ncaa march madness","ncaa womens basketball","sec women basketball tournament",
    "nfl draft class","lakers thunder game","uconn final four",
    "flauhjae johnson","sabrina ionescu","aja wilson","breanna stewart",
    "napheesa collier","aliyah boston","cameron brink","juju watkins",
    "kirk cousins contract","atlanta falcons","nfl free agency",
    "jose mourinho","pep guardiola","jurgen klopp","mikel arteta",
    "caitlin clark","angel reese","paige bueckers","victor wembanyama",
]
SPORTS_KEYWORDS = set(kw.lower() for kw in RAW_SPORTS_KEYWORDS)

US_SPORTS_CITY_TEAMS = {
    "buffalo": ["bills"],"miami": ["dolphins"],"new england": ["patriots"],
    "new york": ["giants","jets","yankees","mets","knicks","rangers","islanders","red bulls","city fc"],
    "baltimore": ["ravens","orioles"],"cleveland": ["browns","guardians","cavaliers"],
    "pittsburgh": ["steelers","pirates","penguins"],
    "cincinnati": ["bengals","reds"],"houston": ["texans","astros","rockets","dynamo"],
    "jacksonville": ["jaguars"],"tennessee": ["titans"],"indianapolis": ["colts","pacers"],
    "kansas city": ["chiefs","royals","sporting"],"denver": ["broncos","nuggets","avalanche","rockies","rapids"],
    "las vegas": ["raiders","aces","golden knights"],
    "los angeles": ["rams","chargers","lakers","clippers","dodgers","angels","galaxy","kings"],
    "seattle": ["seahawks","mariners","sounders","storm","kraken"],
    "san francisco": ["49ers","giants","warriors","sharks"],
    "arizona": ["cardinals","coyotes","diamondbacks","suns"],
    "dallas": ["cowboys","stars","mavericks","rangers","fc dallas"],
    "philadelphia": ["eagles","phillies","76ers","flyers","union"],
    "washington": ["commanders","nationals","capitals","wizards","spirit","dc united"],
    "chicago": ["bears","cubs","white sox","bulls","blackhawks","fire"],
    "green bay": ["packers"],"minnesota": ["vikings","twins","timberwolves","wild","united"],
    "detroit": ["lions","tigers","pistons","red wings","city fc"],
    "carolina": ["panthers","hurricanes"],"atlanta": ["falcons","braves","hawks","united"],
    "new orleans": ["saints","pelicans"],"tampa": ["buccaneers","rays","lightning","rowdies"],
    "charlotte": ["panthers","hornets"],"orlando": ["magic","city sc"],
    "portland": ["trail blazers","timbers","thorns"],"oklahoma city": ["thunder"],
    "memphis": ["grizzlies"],"san antonio": ["spurs"],"new jersey": ["devils"],
    "columbus": ["blue jackets","crew"],"nashville": ["predators","sc"],
    "salt lake": ["jazz","real salt lake"],"utah": ["jazz","royals"],
    "sacramento": ["kings","republic"],"san jose": ["sharks","earthquakes"],
    "montreal": ["canadiens"],"toronto": ["raptors","blue jays","maple leafs","fc"],
    "vancouver": ["canucks","whitecaps"],"ottawa": ["senators"],
    "edmonton": ["oilers"],"calgary": ["flames"],"winnipeg": ["jets"],
}

def _is_sports_city_team(title_lower):
    for city, teams in US_SPORTS_CITY_TEAMS.items():
        if city in title_lower:
            for team in teams:
                if team in title_lower:
                    return True
    return False

RAW_TECH_KEYWORDS = [
    "technology news","latest tech news","emerging technology","cutting edge technology",
    "future technology","tech trends 2026","artificial intelligence","ai news",
    "ai breakthroughs","generative ai","machine learning","deep learning","neural networks",
    "ai regulation","ai ethics","robotics","humanoid robots","automation technology",
    "quantum computing","quantum supremacy","cloud computing","edge computing",
    "cybersecurity","data breaches","hacking news","ransomware attacks","zero day exploit",
    "encryption technology","blockchain technology","cryptocurrency trends","web3",
    "metaverse technology","augmented reality","virtual reality","mixed reality",
    "spatial computing","apple vision pro","vr gaming","ar glasses","wearable technology",
    "smart devices","internet of things","iot devices","smart home tech","home automation",
    "voice assistants","natural language processing","big data analytics","data science",
    "software development","programming languages","python programming","javascript trends",
    "open source software","linux news","windows updates","macos updates","mobile technology",
    "smartphone releases","android updates","iphone news","semiconductor industry",
    "chip shortage","gpu technology","cpu benchmarks","nvidia news","amd processors",
    "intel chips","silicon valley startups","venture capital tech","startup funding",
    "tech ipo","unicorn startups","big tech companies","google news","apple news",
    "microsoft news","amazon technology","meta platforms","social media technology",
    "algorithm changes","content moderation","digital privacy","online security",
    "surveillance technology","biometric systems","facial recognition","autonomous vehicles",
    "self driving cars","electric vehicles","ev battery technology","tesla updates",
    "charging infrastructure","hydrogen fuel cells","automotive technology",
    "transportation technology","high speed rail","hyperloop","aviation technology",
    "aircraft design","aerospace engineering","spacex launches","nasa missions",
    "mars exploration","moon missions","satellite technology","starlink internet",
    "space telescopes","astrophysics discoveries","astronomy news","black holes",
    "exoplanets","cosmology research","physics breakthroughs","particle physics",
    "cern research","biology research","genetics","dna sequencing","crispr technology",
    "gene editing","biotechnology","medical technology","healthcare innovation",
    "vaccines research","pharmaceuticals development","neuroscience",
    "brain computer interfaces","bci technology","environmental science",
    "climate change research","renewable energy","solar power technology","wind energy",
    "battery storage","sustainability tech","green technology","carbon capture",
    "water purification","ocean exploration","marine biology","wildlife conservation",
    "ecology research","outdoor gear technology","camping gear innovation",
    "hiking equipment","survival gear","gps navigation","satellite navigation",
    "drones technology","drone photography","drone regulations","gaming industry news",
    "video game releases","game development","game engines","unreal engine","unity engine",
    "esports news","competitive gaming","streaming platforms","twitch streaming",
    "youtube gaming","gaming hardware","gaming pcs","gaming laptops","graphics cards",
    "ray tracing","dlss technology","vr gaming trends","indie game development",
    "digital distribution","steam platform","epic games store","game monetization",
    "microtransactions","gaming controversies","entertainment technology",
    "streaming services","netflix technology","disney plus tech","content delivery networks",
    "5g networks","6g research","telecommunications technology","fiber internet",
    "broadband expansion","digital infrastructure","smart cities technology",
    "urban tech innovation","fintech innovation","digital banking","payment systems",
    "blockchain finance","cybersecurity threats","ethical hacking","penetration testing",
    "devops practices","agile development","software engineering trends",
    "hardware engineering","embedded systems","nanotechnology","materials science",
    "3d printing","additive manufacturing","industrial automation","manufacturing technology",
    "supply chain technology","logistics innovation","retail technology","e commerce trends",
    "digital marketing tech","seo trends","search algorithms","google algorithm updates",
    "data privacy laws","gdpr compliance","digital rights","internet governance",
    "future of work technology","remote work tools","collaboration software",
    "productivity tools","human computer interaction","user experience design",
    "ui ux trends","digital transformation","enterprise technology","saas platforms",
    "cloud infrastructure","server technology","data centers","green computing",
    "energy efficient computing","ethical ai development","responsible innovation",
    "tech policy","government regulation tech","antitrust tech","innovation ecosystems",
    "research and development trends","crypto","rockets","rocket technology",
    "spacecraft","orbit","satellite","earth","history","archeology","dinosaur","dinosaurs",
    "grok","openai","nvidia","meta","telescope","observatory","machu picchu","artifacts",
    "southeast asia","reuters technology news","associated press technology news",
    "ai goes physical 2026","agentic reality check 2026","ai infrastructure reckoning 2026",
    "physical ai 2026","preemptive cybersecurity 2026","digital provenance 2026",
    "geopatriation 2026","cloud 3.0 hybrid multi cloud 2026","intelligent ops 2026",
    "tech sovereignty 2026","resilient supply chain sourcing 2026",
    "multi agent orchestration 2026","practical ai adoption 2026",
    "post quantum cryptography 2026","neuromorphic computing 2026",
    "quantum communication 2026","edge ai everywhere 2026",
    "hyperscale ai data centers 2026","new nuclear reactors 2026",
    "sodium ion batteries 2026","autonomous mobility 2026","ai coding tools 2026",
    "prompt engineering 2026","vector database 2026","workflow automation 2026",
    "ai translator headphones 2026","iphone 18 rumors 2026","samsung galaxy s26 2026",
    "pixel 11 release date 2026","best android phone 2026","ces 2026 ai robots",
    "paper thin tvs 2026","bendable screens 2026","ai powered exoskeletons 2026",
    "nvidia dlss 5 2026","openai astral acquisition 2026","nvidia amazon chip deal 2026",
    "baidu ai lobsters 2026","openai desktop superapp 2026","ai for coding 2026",
    "ai for writing 2026","ai for image generation 2026","best ai for math 2026",
    "ai agents 2026","physical ai robotics 2026","multiagent ai systems 2026",
    "domain specific ai models 2026","confidential computing encryption 2026",
    "ai supercomputing 2026","preemptive cyber ai 2026","digital provenance ai 2026",
    "neuromorphic chips 2026","edge ai inference 2026",
    "ces 2026 gadgets ai","nvidia gtc 2026","openai gpt updates 2026",
    "anthropic claude agents 2026","tesla robotaxi 2026","spacex starship 2026",
    "nasa artemis 2026","quantum supremacy milestones 2026",
    "crispr gene editing advances 2026","brain computer interfaces neuralink 2026",
    "ev battery sodium ion 2026","6g research trials 2026","smart cities ai 2026",
    "sustainable green computing 2026","carbon capture tech 2026",
    "drone regulations updates 2026","vr ar spatial computing 2026",
    "apple vision pro 2 2026","meta quest 4 2026","gaming ray tracing dlss 2026",
    "esports ai coaching 2026","fintech blockchain 2026","digital privacy gdpr 2026",
    "remote work ai tools 2026","saas ai platforms 2026",
    "agentic ai","most capable ai model","ai career","ai creativity","daily habits ai",
    "breakout searches 2026","labubu collectible","kpop demon hunters",
    "viral media hits","ai tools trend","chatgpt searches 2026","ai overviews google",
    "gemini ai","tiktok 2026","streaming consolidation 2026",
    "drone","drones","messaging apps","smartphone","smartphones","kc-135","iphone",
    "spyware","satellite","satellites","netflix","amazon video","hulu video",
    "paramount+","streaming","streamers","streamer","stream","meteor","meteorite",
    "asteroid","nuclear","nuclear energy","tech","tech tips","ai regulation",
    "ai","ai laws","nasa","moon","moon rocket","moon rockets","launch","new study",
    "data","data center","data centers","data harvesting","technology",
    "ChatGPT","fracking boom","cyber attack","ransomware","critical infrastructure",
    "grid blackout","power outage","solar panel","wind farm","green transition",
    "carbon emissions","net zero","Paris Agreement","COP summit","electric vehicle",
    "EV charging","battery shortage","lithium mining","cobalt supply","Tesla stock",
    "tech stocks","Nasdaq rally","vaccine hesitancy","booster shot","mRNA technology",
    "gain of function","lab leak","Wuhan lab","bioweapon",
    "small modular reactor","SMR","fusion energy","breakthrough fusion",
    "clean energy transition","grid modernization","blackout risk","cyber vulnerability",
    "EMP threat","solar flare","geomagnetic storm","space weather",
    "Starlink","satellite internet","SpaceX","Elon Musk","Twitter files","censorship",
    "shadow ban","Section 230","big tech monopoly","antitrust lawsuit",
    "Google breakup","Amazon antitrust","app store fees","Epic vs Apple","TikTok ban",
    "data privacy","surveillance state","NSA spying","FISA warrant","Patriot Act renewal",
    "domestic surveillance","warrantless wiretap","encryption backdoor","online safety bill",
    "China spy balloon","hypersonic glide vehicle","carrier killer missile","DF-21",
    "anti-access area denial","community notes","misinformation label","deepfake",
    "AI generated","voice cloning","election deepfake","synthetic media",
    "platform liability","algorithm bias","crypto crash","Bitcoin halving","altcoin rally",
    "meme coin","dogecoin","NFT boom","NFT bust","metaverse hype","virtual land",
    "Roblox stock","tech layoff","Silicon Valley","venture capital","IPO market",
    "SPAC merger","meme stock","GameStop squeeze","WallStreetBets","retail investor",
    "Robinhood trading","zero commission","trading app","crypto exchange",
    "Coinbase stock","Binance fine","regulatory crackdown","SEC lawsuit",
    "Ripple case","XRP ruling","stablecoin regulation","CBDC pilot","digital dollar",
    "FedNow","instant payment","Silicon Valley Bank","SVB collapse","flash crash",
    "circuit breaker","trading halt","volatility spike","VIX index","gold price",
    "silver rally","bitcoin safe haven","digital gold","treasury yield curve",
    "inverted yield curve","recession indicator","stagflation risk",
    "FDA emergency use","VAERS report","adverse event","myocarditis risk","blood clot",
    "gpt-5","gpt 5","openai gpt5","claude 4","gemini ultra","llm benchmark 2026",
    "ai agents 2026","agentic ai","autonomous ai","ai coding assistant",
    "cursor ai","github copilot","devin ai","software engineer replaced",
    "ai search","perplexity ai","deepseek ai","china ai model","us china ai race",
    "export controls chips","nvidia blackwell","nvidia gb200","jensen huang",
    "nvidia earnings 2026","tsmc arizona","intel foundry","samsung chip",
    "chip shortage 2026","humanoid robot","figure robot","boston dynamics",
    "tesla optimus","1x robot","self driving car 2026","waymo expansion",
    "tesla fsd","autonomous vehicle crash","apple intelligence","apple ai",
    "wwdc 2026","iphone 18","apple vision pro 2","meta ai glasses",
    "ray ban meta","spatial computing 2026","spacex starship 2026",
    "starship test","moon landing 2026","nasa artemis 2026",
    "quantum computing breakthrough","google willow chip","ibm quantum",
    "nuclear fusion 2026","helion energy","commonwealth fusion","iter progress",
    "crispr 2026","gene therapy","longevity research","aging reversal","ozempic research",
    "electric vehicle 2026","ev sales decline","ev tariff","ford ev losses",
    "solid state battery","sodium battery","battery range breakthrough",
    "deepfake detection","ai generated video","sora openai","video generation ai",
    "social media regulation 2026","tiktok ban 2026","tiktok us","bytedance",
    "x twitter 2026","elon musk x","bluesky growth","threads instagram",
    "cybersecurity attack 2026","ransomware 2026","data breach 2026","salt typhoon",
    "post quantum encryption","quantum cryptography","nist standards",
    "5g expansion","6g research","starlink v2","satellite internet coverage",
    "climate tech 2026","carbon capture scale","direct air capture","geothermal energy",
]
TECH_KEYWORDS = set(kw.lower() for kw in RAW_TECH_KEYWORDS)

RAW_CULTURE_KEYWORDS = [
    "celebrity news","wireless festival","celebrity gossip","hollywood news",
    "red carpet fashion","awards show coverage","oscars red carpet",
    "golden globes fashion","emmys fashion","met gala looks","fashion week paris",
    "fashion week milan","fashion week new york","fashion week london","haute couture",
    "ready to wear fashion","runway shows","supermodels","model agency",
    "modeling portfolios","model casting calls","swimsuit models","bikini models",
    "lingerie modeling","high fashion editorial","fashion photographers",
    "celebrity photographers","paparazzi photos","celebrity shoots",
    "photoshoots behind the scenes","fashion magazines","fashion editorials",
    "vogue covers","style trends","fashion trends","street style","beauty trends",
    "makeup trends","hair trends","skincare trends","celebrity style",
    "influencer fashion","instagram models","tiktok influencers",
    "social media celebrities","online personalities","streamer personalities",
    "content creators","pop culture news","film industry news","box office updates",
    "movie premieres","movie reviews","celebrity interviews",
    "behind the scenes film","actor lifestyle","actress lifestyle",
    "hollywood rumors","film gossip","celebrity breakups","celebrity relationships",
    "celebrity dating","celeb couples","celebrity scandals","red carpet moments",
    "hollywood fashion","fashion critique","runway highlights","model lifestyle",
    "fitness models","fitness influencer trends","influencer fitness",
    "swimsuit influencers","beach photoshoots","travel photography influencers",
    "travel fashion shoots","luxury lifestyle influencers","luxury fashion trends",
    "celebrity lifestyle trends","fashion influencer tips","viral celebrity moments",
    "trending celebrities","upcoming stars hollywood","rising models",
    "rising fashion influencers","instagram stars","social media rising stars",
    "streaming services","netflix celebrity features","hbo celebrity shows",
    "awards shows fashion highlights","celebrity makeup looks","celebrity hair trends",
    "fashion brand collaborations","influencer brand collaborations",
    "digital fashion campaigns","instagram fashion tips","tiktok fashion challenges",
    "viral fashion content","viral entertainment content",
    "editorial photography","high end fashion shoots","luxury brand collaborations",
    "designer campaigns","fashion advertising","celebrity endorsements",
    "product collaborations","influencer marketing fashion","influencer partnerships",
    "beauty collaborations","makeup influencer trends","skincare influencer trends",
    "sports illustrated swimsuit","si swimsuit","miss universe","miss america",
    "miss world","pageant news","kpop demon hunters",
    "teyana taylor red carpet 2026","2016 fashion revival 2026",
    "librarian chic fashion 2026","faux fur trend 2026","bomber jacket comeback 2026",
    "skinny jeans 2026","knee high boots revival 2026",
    "kylie jenner lip kits revival","laufey style 2026","iris law outfits 2026",
    "pinkpantheress fashion 2026","alex consani modeling 2026",
    "lily rose depp looks 2026","gen z celeb outfits 2026",
    "synthetic celebrities ai idols 2026","immersive entertainment trends 2026",
    "k pop comebacks 2026","blackpink tour fashion","bts solo style",
    "newjeans runway looks","instagram modeling reels 2026","youtube fashion vlogs",
    "paris fashion week haute couture 2026","milan fashion week runway 2026",
    "new york fashion week street style","london fashion week editorials",
    "coachella festival outfits 2026","burning man costumes trends",
    "glastonbury festival fashion","disney world new attractions 2026",
    "universal studios new rides","theme park fashion","bali influencer beach shoots",
    "maldives luxury yacht parties","ibiza nightlife bikini scenes",
    "miami beach swimwear parties","celebrity chef michelin dining 2026",
    "viral tiktok food trends","korean beauty glass skin","labubus toy fashion",
    "red carpet minimalism 2026","theatrical red carpet looks",
    "golden globes fashion highlights 2026","grammys red carpet 2026",
    "baftas style moments","oscars 2026","cannes film festival red carpet",
    "venice film festival glamour","art basel miami 2026",
    "whitney biennial fashion","met museum exhibitions style",
    "louvre paris culture trends","tate modern art fashion","guggenheim museum shows",
    "broadway theater playbill","opera news costumes","dance magazine performances",
    "poetry foundation events","interview magazine celebrity shoots",
    "paper magazine parties","another magazine editorials",
    "system magazine high fashion","wwd international coverage",
    "fashionista trend reports","dazed digital street style",
    "i d magazine youth culture","artforum gallery openings",
    "frieze art fair 2026","art in america reviews","bookforum literary gossip",
    "new york review of books culture","paris review fiction fashion",
    "literary hub author style","publishers weekly bestsellers",
    "smithsonian magazine arts","national geographic travel culture",
    "atlantic culture essays","new yorker fashion profiles",
    "financial times arts section","wall street journal culture news",
    "bloomberg arts coverage","vulture pop culture","slate culture reviews",
    "salon culture commentary","the wrap hollywood news","a v club entertainment",
    "consequence of sound music","stereogum album reviews","nme music gossip",
    "spin magazine features","artnet news auctions","vogue business fashion finance",
    "fashion week daily runway","british vogue international",
    "vogue france haute couture","elle international editions",
    "gq international menswear","playbill broadway","broadway world theater",
    "theatermania shows","opera news performances","dance magazine tours",
    "american theatre stage","poetry foundation news","granta magazine",
    "the millions literary","electric literature reads","book riot recommendations",
    "kirkus reviews","library journal","vulture entertainment",
    "cannes film festival official 2026","sundance film festival fashion",
    "toronto international film festival red carpet","venice biennale art fashion",
    "art basel news","met gala","coachella outfits","grammy awards fashion",
    "academy awards coverage","emmy awards red carpet","tony awards style",
    "nobel prize literature","pulitzer prize news","international booker prize",
    "british fashion council news","paris fashion week official 2026",
    "milan fashion week official","new york fashion week official",
    "london fashion week official","museum of modern art news",
    "metropolitan museum of art news","louvre museum news",
    "venice film festival official","berlin international film festival",
    "tribeca film festival official","sxsw film official",
    "frankfurt book fair official","art basel miami beach official",
    "frieze art fair official","armory show official","film quarterly",
    "sight and sound magazine","screen international",
    "variety international","the hollywood reporter international",
    "deadline international","indiewire international",
    "iheartradio music awards 2026","academy of country music awards 2026",
    "grammys 2026","tony awards 2026","emmy awards 2026",
    "pop culture calendar 2026","in out list 2026",
    "washington post in out list","vanity fair cultural calendar",
    "spring pop culture events 2026","summer movies 2026","bad bunny super bowl",
    "kendrick lamar","d4vd music","sage blair story","epstein files",
    "nostalgia loop","emotional reassurance brands","premiumization",
    "information overload","books handbag","substack trend","nerding out",
    "performative intellect","hot take out","wisdom flex",
    "cultural deja vu","frankenstein remake","hamnet waves",
    "wuthering heights remake","odyssey remake","pride prejudice remake",
    "taylor swift","tame impala","mythology core","folklore modern",
    "blue hair revival","charli xcx","awesome con 2026",
    "dc pop culture convention","comics bonanza","breakout searches 2026",
    "kpop demon hunters viral 2026","wisdom flexing culture 2026",
    "remixing classics hollywood 2026","great depression chic fashion 2026",
    "repair aesthetic longevity 2026","grandma hobbies 2026",
    "wellness rooms local 2026","mahjong mania searches 2026","year in search 2026",
    "project hail mary","chuck norris","millennial","collectible","collectibles",
    "banksy","artist banksy","coffee","cacao","coffee prices","coffee beans","rural",
    "world cup","world boxing","photography","pictures","this week in pictures",
    "style","vanity fair","oscars","afterparty","netflix","amazon video","hulu video",
    "paramount+","streaming","streamers","streamer","stream","archeology","social media",
    "social-media","archeological","world tourism","world business","world travel",
    "european travel","world travel","top travel","travel destinations","around the world",
    "meteor","meteorite","asteroid","sake","recycling","recycle","cafe","restaurant",
    "overweight","obese","obesity","microshifting","exercise","tech","tech tips",
    "cancer","shampoo","brain","healthy","health","wealth","wisdom","k pop","k-pop",
    "bts","new study","animals","nature","wildlife","reality star","globe","global",
    "global concert","global concerts",
    "student loans","media bias","trust in media","legacy media","alternative media",
    "citizen journalism","independent reporter","podcast boom","Joe Rogan",
    "Tucker Carlson","newsmax","OAN","Breitbart","daily wire","echo chamber",
    "polarization","culture war","woke agenda","cancel culture","gender ideology",
    "transgender rights","bathroom bill","sports fairness","biological male",
    "puberty blocker","gender affirming care","detransition","book ban",
    "parental rights","CRT in classroom","gender curriculum","sex education",
    "library controversy","child protection","trafficking victim","child sex trafficking",
    "Epstein client list","Lolita Express","Epstein black book","elite pedophile ring",
    "Hollywood scandal","Weinstein conviction","sexual harassment","workplace misconduct",
    "NDA settlement","non disclosure agreement","settlement payout","corporate scandal",
    "Enron collapse","WorldCom fraud","Theranos fraud","Elizabeth Holmes",
    "Sam Bankman-Fried","FTX collapse","NFT boom","NFT bust","gaming industry",
    "esports tournament","streaming platform","Twitch ban","YouTube demonetization",
    "content creator","influencer marketing","brand deal","sponsored post",
    "affiliate link","dropshipping","e-commerce boom","Amazon Prime Day",
    "Black Friday sales","speech code","campus free speech","safe space",
    "trigger warning","microaggression","hate speech definition","content warning",
    "deplatforming","no platform policy","viewpoint discrimination",
    "conservative speaker","event protest","shout down","free speech zone",
    "campus activism","divestment campaign","BDS movement","anti Israel protest",
    "encampment protest","Gaza solidarity","Palestine flag","keffiyeh",
    "intifada chant","from the river to the sea","antisemitism accusation",
    "hate crime report","campus safety","Jewish student","safety walk",
    "bias incident","DEI training","unconscious bias","allyship",
    "privilege checklist","intersectionality","systemic racism","white fragility",
    "antiracism","equity over equality","restorative justice","transformative justice",
    "abolition movement","social media post","Truth Social","X platform",
    "viral moment","trending topic","meme warfare","internet culture",
    "online activism","slacktivism","virtue signaling","performative activism",
    "keyboard warrior","cancel mob","outrage cycle","QAnon","conspiracy forum",
    "alternative theory","fringe narrative","Snopes rating","media matters",
    "partisan outlet","echo chamber reinforcement","confirmation bias",
    "motivated reasoning","cognitive dissonance","belief perseverance",
    "Pulitzer prize","investigative series","bombshell story","breaking scoop",
    "exclusive report",
    "Bad Bunny","Cristiano Ronaldo","Drake","Taylor Swift","Lionel Messi",
    "Harry Styles","Lady Gaga","Billie Eilish","Bruno Mars","Justin Bieber",
    "Cardi B","Shakira","Neymar","Nicki Minaj","Ariana Grande","Rihanna","Eminem",
    "Kim Kardashian","Lewis Hamilton","Kanye West","Brad Pitt","Beyonce",
    "Ed Sheeran","Adele","LeBron James","MrBeast","Jake Paul","Leonardo DiCaprio",
    "Adam Sandler","Will Smith","Kendrick Lamar","Snoop Dogg","Travis Scott",
    "The Weeknd","Selena Gomez","Kendall Jenner","Jay Z","Kylie Jenner","Zendaya",
    "Millie Bobby Brown","Dua Lipa","Dolly Parton","Miley Cyrus","Jennifer Lopez",
    "John Cena","Salman Khan","Keanu Reeves","Tom Holland","Post Malone",
    "David Beckham","Scarlett Johansson","Gordon Ramsay","Joe Rogan","Usher",
    "Olivia Rodrigo","Giannis Antetokounmpo","Kevin Durant","Chris Hemsworth",
    "Lil Wayne","Logan Paul","Mark Zuckerberg","Anthony Edwards","Ja Morant",
    "Shaquille O'Neal","Paul McCartney","Nicole Kidman","Emma Watson","Doja Cat",
    "Max Verstappen","Ryan Reynolds","Zac Efron","Zach Bryan","Stephen Curry",
    "Nicolas Cage","Kevin Hart","Jeff Bezos","Jennifer Aniston","George Clooney",
    "Michael B Jordan","Taylor Sheridan","Bronny James","Robert Pattinson",
    "Jennifer Coolidge","Robert De Niro","Mikey Madison","Lewis Pullman",
    "Isabela Merced","Pedro Pascal","Walton Goggins","Timothee Chalamet",
    "Sydney Sweeney","Sabrina Carpenter","Chappell Roan","Tyla","Jacob Elordi",
    "Elle Fanning","Alan Ritchson","Pamela Anderson","Charlie Sheen","Eric Dane",
    "Aubrey Plaza","Florence Pugh","Austin Butler","Margot Robbie","Gal Gadot",
    "Tom Cruise","Emma Stone","Hugh Jackman","Zoe Saldana","Vin Diesel",
    "Jason Statham","Denzel Washington","Samuel L Jackson","Al Pacino",
    "Morgan Freeman","Reese Witherspoon","Sandra Bullock","Julia Roberts",
    "Meryl Streep","Cate Blanchett","Natalie Portman","Anne Hathaway",
    "Jessica Chastain","Viola Davis","Kerry Washington","Halle Berry",
    "Jennifer Lawrence","Emily Blunt","Kate Winslet","Keira Knightley",
    "Charlize Theron","Penelope Cruz","Salma Hayek","Eva Longoria","Sofia Vergara",
    "Shah Rukh Khan","Aamir Khan","Hrithik Roshan","Tiger Woods","Rafael Nadal",
    "Usain Bolt","Michael Phelps","Simone Biles","Naomi Osaka","Virat Kohli",
    "Priyanka Chopra","Deepika Padukone","Roger Federer","Oprah Winfrey",
    "Dwayne Johnson","Johnny Depp","Kylian Mbappe","Serena Williams",
    "Hailee Steinfeld","Josh Allen","Jason Momoa","Doechii","Benson Boone",
    "Charli xcx","Travis Kelce","Caitlin Clark","Angel Reese","Paige Bueckers",
    "Victor Wembanyama","Luka Doncic","Nikola Jokic","Joel Embiid",
    "Karim Benzema","Erling Haaland","Jude Bellingham","Phil Foden","Bukayo Saka",
    "Mohamed Salah","Kevin De Bruyne","Harry Kane","Son Heung-min",
    "Vinicius Junior","Kobe Bryant","Conor McGregor","Floyd Mayweather",
    "Song Ji Woo","Malachi Barton","Milly Alcock","Anna Sawai","Lamine Yamal",
    "Jalen Hurts","Demi Lovado","Kim Taehyung","Jungkook","Jimin","BTS",
    "Blackpink","Jennie","Lisa","NewJeans","Stray Kids","Aespa","ITZY","Twice",
    "Red Velvet","kpop","k-pop comeback",
    "Jimmy Donaldson","MrBeast","Felix Kjellberg","PewDiePie","Ryan Kaji",
    "Mark Rober","KSI","IShowSpeed","Kai Cenat","Adin Ross","Darren Watkins",
    "Pokimane","Valkyrae","xQc","Ninja","Tyler Blevins","shroud","Tfue","Dream",
    "GeorgeNotFound","TommyInnit","Thomas Simons","Tubbo","Wilbur Soot",
    "Ranboo","Quackity","Ludwig","MoistCr1TiKaL","Charlie White","penguinz0",
    "CoryxKenshin","David Dobrik","James Charles","Charli D'Amelio","Addison Rae",
    "Dixie D'Amelio","Ajey Nagar","CarryMinati","Ujjwal Chaurasia",
    "Techno Gamerz","Bhuvan Bam","Anastasia Radzinskaya","Like Nastya",
    "Vlad and Niki","Jacksepticeye","Sean McLoughlin","VanossGaming","Evan Fong",
    "SSSniperWolf","DanTDM","Daniel Middleton","PrestonPlayz","Preston Arsement",
    "Jelly","LazarBeam","Muselk","Ali-A","Typical Gamer","FaZe Rug",
    "Brian Awadis","Unspeakable","SSundee","FaZe Clan","100 Thieves",
    "Dude Perfect","Ibai Llanos","AuronPlay","Rubius","Airrack","Nick DiGiovanni",
    "BruceDropEmOff","YourRAGE","Fanum","Duke Dennis","Kai Cenat","Nelk Boys",
    "Yes Theory","PaymoneyWubby","JiDion","FlightReacts","Berleezy",
    "ImDavisss","DDG","streamer",
    "Bangkok","Hong Kong","Istanbul","Dubai","Mecca","Antalya","Kuala Lumpur",
    "Singapore","Seoul","Phuket","Cancun","Bali","Denpasar","Jakarta","Manila",
    "Pattaya","Vienna","Prague","Budapest","Munich","Frankfurt","Zurich","Geneva",
    "Stockholm","Copenhagen","Oslo","Helsinki","Athens","Lisbon","Porto","Venice",
    "Florence","Naples","Nice","Marseille","Lyon","Bordeaux","Toulouse","Brussels",
    "Luxembourg","Dublin","Edinburgh","Manchester","Liverpool","Glasgow","Toronto",
    "Vancouver","Montreal","Mexico City","Riviera Maya","Buenos Aires",
    "Rio de Janeiro","Sao Paulo","Santiago","Lima","Bogota","Cartagena","Medellin",
    "Abu Dhabi","Doha","Riyadh","Jeddah","Tel Aviv","Cairo","Marrakesh",
    "Cape Town","Johannesburg","Sydney","Melbourne","Brisbane","Auckland",
    "Wellington","Christchurch","Queenstown","Hiroshima","Nara","Kyoto","Osaka",
    "FIFA World Cup 2026","World Cup 2026","Commonwealth Games 2026",
    "Asian Games 2026","Coachella 2026","Tomorrowland 2026","Oktoberfest 2026",
    "America 250","Route 66 centennial","Total Solar Eclipse 2026",
    "Tour de France 2026","Kentucky Derby 2026","Cannes 2026",
    "Burning Man 2026","Glastonbury 2026","Lollapalooza 2026","Rio Carnival",
    "Venice Carnival","Songkran 2026","Hajj 2026","Ramadan","Eid al-Fitr",
    "Nowruz","Loy Krathong","Yi Peng lantern","Cherry Blossom Japan",
    "Tulip Festival Netherlands","Semana Santa","Ganesh Chaturthi","Navratri",
    "Notting Hill Carnival","Calgary Stampede","Edinburgh Military Tattoo",
    "Inti Raymi","Pushkar","Jaisalmer Desert Festival","Hornbill Festival",
    "Las Fallas","SXSW 2026","BottleRock","Governors Ball","Welcome to Rockville",
    "Holi festival","Chinese New Year","Mardi Gras","St Patricks Day","Vesak",
    "Ashura","Sundance Film Festival","Stagecoach Festival",
    "Albuquerque Balloon Fiesta","Sturgis Motorcycle Rally","Ultra Music Festival",
    "The Odyssey film","Avengers Doomsday","Dune Part Three",
    "Mandalorian and Grogu","Supergirl film","Toy Story 5","The Bride film",
    "Project Hail Mary film","28 Years Later Bone Temple","Wuthering Heights film",
    "Scream 7","Super Mario Galaxy Movie","Michael Jackson biopic",
    "Devil Wears Prada 2","Mortal Kombat II","Masters of the Universe film",
    "Ready or Not 2","Hunger Games Sunrise on the Reaping","Greenland Migration",
    "Scary Movie 2026","People We Meet on Vacation film","Lee Cronin Mummy",
    "Apex film",
    "Mia Khalifa","Charlie Kirk","Novak Djokovic","Michael Jordan","Bill Gates",
    "Sean Combs","Victoria Beckham","ASAP Rocky","Stefon Diggs","Sophie Rain",
    "James Harden","YoungBoy","Ozzy Osbourne","Paul George","David Corenswet",
    "Justin Baldoni","Emma Myers","Justin Jefferson","Barack Obama","Joe Biden",
    "Vladimir Putin","Narendra Modi","Angelina Jolie","Tom Hanks",
    "Robert Downey Jr","Chris Evans","Mark Ruffalo","Jackie Chan",
    "Jeffree Star","Nikita Dragun","Travis Barker","Kourtney Kardashian",
    "Khloe Kardashian","Kris Jenner","Caitlyn Jenner","Odessa A'Zion",
    "Alex Warren","Gracie Abrams","Tate McRae","Conan Gray","J-Hope","V BTS",
    "Mike Tyson","Rodrygo","Robert Lewandowski","Eden Hazard","Paul Pogba",
    "Antoine Griezmann","Joshua Kimmich","Toni Kroos","Manuel Neuer",
    "Pedri","Gavi","Florian Wirtz","Jamal Musiala","Cole Palmer","Declan Rice",
    "Trent Alexander-Arnold","Marcus Rashford","Bruno Fernandes",
    "Lachlan Ross Power","Flauhjae Johnson",
    "Sabrina Ionescu","A'ja Wilson","Brittney Griner","Sue Bird","Diana Taurasi",
    "Candace Parker","Maya Moore","Sheryl Swoopes","Lisa Leslie",
    "Chamique Holdsclaw","Tamika Catchings","Elena Delle Donne","Breanna Stewart",
    "Napheesa Collier","Aliyah Boston","Cameron Brink","JuJu Watkins",
    "Flauhjae Johnson",
    "Miniminter","Simon Minter","Vikkstar123","Vikram Barn","Zerkaa","Josh Bradley",
    "TBJZL","Tobi Brown","Behzinga","Callux","Harry Lewis","Sidemen",
    "Mikecrack","ElMariana","Rubius","AuronPlay","Vegetta777","Willyrex",
    "Ibai Llanos","TheGrefg","Jordi Wild",
    "Aimee Lou Wood","Matthew Goode","Hero Fiennes Tiffin","Jessie Buckley",
    "Emily Rudd","Owen Cooper","Theodor Pellerin","Hailey Gates","Havana Rose Liu",
    "Marissa Bode",
    "Karol G","Anitta","Maluma","J Balvin","Daddy Yankee","Ozuna","Becky G",
    "Peso Pluma","Ariana Grande Eternal Sunshine Tour","Lewis Capaldi Tour 2026",
    "DeBi Tirar Mas Fotos Tour","Bad Bunny World Tour 2026",
    "avengers doomsday 2026","avengers secret wars","marvel 2026","mcu phase 6",
    "mission impossible final reckoning","tom cruise final film",
    "minecraft movie 2026","minecraft film","wicked part 2","wicked for good",
    "the odyssey film christopher nolan","nolan 2026","interstellar sequel",
    "thunderbolts marvel","fantastic four 2026","x-men reboot",
    "oscar nominations 2026","academy awards 2026","golden globes 2026",
    "cannes 2026","sundance 2026","tribeca 2026","sxsw 2026",
    "grammy 2026","billboard music awards 2026","vma 2026","amas 2026",
    "taylor swift tour 2026","taylor swift album 2026","ttpd era tour",
    "beyonce cowboy carter tour","beyonce 2026","renaissance film",
    "sabrina carpenter","chappell roan","charli xcx brat summer",
    "kendrick lamar super bowl","kendrick lamar 2026","drake lawsuit",
    "bad bunny 2026","bad bunny world tour","peso pluma 2026",
    "met gala 2026","met gala theme","met gala red carpet 2026",
    "paris fashion week 2026","milan fashion week 2026","nyfw 2026",
    "kate middleton 2026","prince william 2026","royal family 2026","king charles 2026",
    "pope election 2026","conclave 2026","new pope","vatican 2026",
    "sean combs trial","diddy trial","diddy verdict",
    "celebrity death 2026","ozzy osbourne","celebrity legal 2026",
    "labubu collectible","pop mart","blind box toy","collectible craze",
    "netflix hit 2026","squid game season 3","stranger things final",
    "wednesday season 2","hbo max 2026","the last of us season 2",
    "house of dragon season 3","prime video 2026","fallout season 2",
    "the boys final season","streaming wars 2026","streaming bundle",
    "cord cutting 2026","tiktok trend 2026","viral challenge","social media star",
    "ai art controversy","ai music","suno ai music","udio music generation",
    "bookstore renaissance","booktok 2026","romantasy genre","colleen hoover",
    "coachella 2026","coachella lineup","glastonbury 2026","lollapalooza 2026",
    "world cup culture","host city celebration","fan zone 2026",
    "america 250","us 250th birthday","semiquincentennial","july 4 2026",
]
CULTURE_KEYWORDS = set(kw.lower() for kw in RAW_CULTURE_KEYWORDS)

RAW_WORLD_KEYWORDS = [
    "europe","european union","eu","eurozone","european parliament",
    "european commission","european council","nato","schengen","brexit",
    "uk politics","united kingdom","england","scotland","wales","northern ireland",
    "ireland","france","germany","italy","spain","portugal","netherlands","belgium",
    "austria","switzerland","sweden","norway","denmark","finland","poland",
    "czech republic","hungary","romania","bulgaria","greece","croatia","serbia",
    "ukraine","russia","macron","scholz","meloni","sanchez","sunak","starmer",
    "tusk","orban","eu summit","eu elections","eu budget","eu sanctions",
    "eu migration","eu climate","eu energy","eu trade","eu economy","eu enlargement",
    "european central bank","ecb","euro currency","eurozone inflation",
    "eu russia sanctions","ukraine war","ukraine russia","kyiv","zelenskyy",
    "putin russia","moscow","kremlin","nato expansion","nato summit",
    "european heatwave","europe flooding","europe wildfires","europe drought",
    "asia","southeast asia","east asia","south asia","central asia","pacific asia",
    "asean","apec","asia pacific","indo pacific","quad alliance",
    "china","chinese","beijing","shanghai","hong kong","taiwan","taipei",
    "taiwan strait","south china sea","xi jinping","cpc","communist party china",
    "japan","japanese","tokyo","osaka","kyoto","hiroshima","nagasaki",
    "fumio kishida","shigeru ishiba","bank of japan","yen","nikkei",
    "south korea","korean","seoul","busan","yoon suk yeol","korea peninsula",
    "north korea","pyongyang","kim jong un","dprk","korea nuclear",
    "india","indian","new delhi","mumbai","modi","bjp","congress party india",
    "pakistan","islamabad","pakistan army","imran khan",
    "bangladesh","dhaka","myanmar","yangon","junta myanmar",
    "thailand","bangkok","phuket","chiang mai","thai government","thai politics",
    "vietnam","hanoi","ho chi minh","vietnam economy","vietnam manufacturing",
    "indonesia","jakarta","bali","jokowi","prabowo","indonesia election",
    "malaysia","kuala lumpur","anwar ibrahim","malaysia economy",
    "singapore","singapore economy","singapore tech","lee hsien loong",
    "philippines","manila","marcos","philippine sea","south china sea dispute",
    "cambodia","phnom penh","laos","vientiane","brunei",
    "sri lanka","colombo","nepal","kathmandu","bhutan",
    "australia","sydney","canberra","albanese","australia china",
    "new zealand","wellington","auckland","ardern","luxon",
    "global economy","world economy","imf","world bank","g7","g20",
    "wto","trade war","global trade","supply chain","semiconductor",
    "global inflation","global recession","global markets","foreign exchange",
    "united nations","un security council","un general assembly","un resolution",
    "international court","icc","international law","global diplomacy",
    "climate change global","cop30","paris agreement","global warming",
    "global health","who","pandemic","disease outbreak",
    "international relations","geopolitics","foreign policy global",
    "global migration","refugee crisis","human rights global",
    "global technology","ai global","semiconductor global","tech rivalry",
    "global energy","lng","natural gas","oil global","opec global",
    "space exploration","nasa","spacex global","esa","jaxa",
    "reuters europe news","associated press asia","agence france-presse europe",
    "bbc europe news","financial times europe","le monde international",
    "der spiegel","el pais europe","the guardian asia","nikkei asia review",
    "japan times news","asahi shimbun english","nhk world japan","kyodo news english",
    "bangkok post thailand","straits times singapore","south china morning post",
    "korea herald news","hindustan times asia","euronews europe","france 24 asia",
    "deutsche welle asia","politico europe","the local europe","irish times",
    "nikkei japan economy 2026","japan times tokyo 2026","bangkok post tourism 2026",
    "straits times singapore tech 2026","europe eu election 2026",
    "asia china india relations 2026","japan yen currency 2026",
    "thailand tourism boom 2026","europe heatwave summer 2026",
    "japan cherry blossom forecast 2026","thailand songkran festival 2026",
    "europe ukraine update 2026","asia semiconductor supply 2026",
    "japan osaka expo 2026","europe germany election 2026",
    "asia kpop global tour 2026","japan mount fuji climbing 2026",
    "europe paris olympics legacy 2026","asia taiwan strait tensions 2026",
    "europe italy venice flooding 2026","asia indonesia bali volcano 2026",
    "japan hokkaido ski 2026","europe uk starmer government 2026",
    "asia philippines south china sea 2026","europe spain election 2026",
    "asia malaysia economy 2026","europe netherlands climate 2026",
    "europe portugal wildfires 2026","asia myanmar border 2026",
    "europe poland ukraine border 2026","europe denmark green energy 2026",
    "europe finland arctic 2026",
    "amphibious","assault ship","nato allies","strait of hormuz","missile sites",
    "missile threat","war rages","drone","drones","oil","inflation","energy price",
    "stocks","oil fields","military operations","crude","crude oil","crude exports",
    "tanker","scarcity","rifle","rare earth","spain","spanish","vaccine",
    "ground troops","king charles","caribbean","norway","crown princess","crown",
    "epstein","jeffrey epstein","energy shock","gas-dependent","security concerns",
    "world cup","taiwan","bts","world tourism","world business",
    "world travel","france","french","macron","europe","european travel","flooding",
    "around the world","sake","overweight","obese","obesity","fukushima",
    "fukushima reactor","nuclear","nuclear energy","rhinos","uganda","ukraine",
    "russia","top leaders","energy fallout","humanitarian","humanitarian aid",
    "russian tanker","czech","vatican","mining industries","mining","faslane",
    "nuclear submarine",
    "G7 meeting","Indo-Pacific strategy","AUKUS pact","freedom of navigation",
    "pandemic treaty","WHO authority","Russia Ukraine","Putin invasion","Nord Stream",
    "European gas crisis","island chain","first island chain","second island chain",
    "Taiwan invasion scenario","amphibious assault","beachhead","color revolution",
    "Arab Spring","Maidan revolution","hybrid warfare","information operations",
    "gray zone","salami slicing","fait accompli","escalation ladder",
    "deterrence failure","miscalculation risk","Taiwan flashpoint","Korea flashpoint",
    "Malacca Strait","energy chokepoint","global trade route",
    "maritime domain awareness","freedom of navigation operation","FONOP",
    "carrier transit","destroyer passage","littoral combat ship","stealth technology",
    "railgun test","laser weapon","directed energy","hypersonic program",
    "conventional prompt strike","scramjet engine","boost glide",
    "boost phase intercept","space based sensor","kill chain","sensor to shooter",
    "JADC2","multi domain operation","MDO","great power competition",
    "near peer adversary","pacing threat","China pacing threat","Russia acute threat",
    "North Korea rogue state","proliferation risk","nuclear breakout","ICBM range",
    "submarine launched ballistic missile","SLBM","Ohio class","Columbia class",
    "Virginia class","attack submarine","fast attack","under ice capability",
    "Arctic strategy","polar security","icebreaker fleet","heavy icebreaker",
    "polar security cutter","coast guard expansion","Arctic presence",
    "rare earth dominance","mineral security","critical mineral stockpile",
    "supply chain vulnerability","IPEF framework","Indo Pacific economic framework",
    "geopolitical competition","soft power","hard power","smart power",
    "diplomatic corps","foreign service","ambassador post","embassy security",
    "state department cable","diplomatic pouch","back channel","track two diplomacy",
    "shuttle diplomacy","Camp David accord","Oslo accord","Abraham Accords",
    "normalization deal","two state framework","frozen conflict","occupied territory",
    "annexation claim","self determination","separatist movement","Donbas conflict",
    "Luhansk","Donetsk","Crimea annexation","Black Sea fleet","Sevastopol",
    "food security","global hunger","atrocity prevention","responsibility to protect",
    "UN peacekeeping","blue helmet","peacekeeping mission","peace enforcement",
    "peace building","stabilization operation","counterinsurgency doctrine",
    "population centric","hearts and minds","influence campaign","narrative dominance",
    "strategic communication","public diplomacy","cultural diplomacy","Fulbright",
    "Peace Corps","USAID project","development assistance","foreign aid budget",
    "transparency international","corruption perception index","kleptocracy",
    "oligarch sanction","asset freeze","yacht seizure","London laundromat",
    "golden visa","citizenship by investment","passport sale","tax haven",
    "offshore account","Panama Papers","Paradise Papers","Pandora Papers",
    "ICIJ","international consortium","cross border reporting",
    "Iran war impact europe","iran oil shock europe","energy crisis 2026 europe",
    "nato iran response","article 5 nato","nato emergency summit",
    "russia ukraine 2026","ukraine ceasefire","zelenskyy peace deal",
    "trump putin deal","ukraine territory concessions","nato ukraine membership",
    "russia sanctions 2026","russian economy","ruble collapse","russia isolation",
    "china economy 2026","china slowdown","china property crisis","evergrande",
    "xi jinping 2026","china national congress","pla military buildup",
    "taiwan strait 2026","taiwan tensions","china taiwan blockade","taiwan election",
    "south china sea 2026","philippine china clash","us navy south china sea",
    "north korea missile 2026","kim jong un","dprk nuclear test","north korea icbm",
    "india pakistan 2026","kashmir tension","india china border","modi 2026",
    "uk general election 2026","keir starmer","uk economy","uk labour policy",
    "germany election 2026","afd germany","german coalition","merz chancellor",
    "france politics 2026","macron 2026","le pen 2026","france snap election",
    "eu economic slowdown","eurozone recession","ecb rate cut 2026",
    "migration crisis europe","boat crossings","asylum seekers europe",
    "schengen crisis","japan yen 2026","bank of japan","yen intervention",
    "nikkei 2026","india economy 2026","india gdp growth","make in india",
    "india manufacturing","indonesia election 2026","prabowo subianto",
    "asean 2026","asean summit","africa coup 2026","sahel conflict","sudan war",
    "ethiopia conflict","global south 2026","brics expansion","brics currency",
    "dollar alternative","un security council 2026","veto power","un reform",
    "security council deadlock","climate summit 2026","cop31",
    "paris agreement compliance","net zero 2026","world bank imf 2026",
    "global debt crisis","sovereign debt","emerging market crisis",
    "pope francis health","new pope 2026","conclave","catholic church",
    "mexico sheinbaum 2026","mexico us relations","cartel state department",
    "canada election 2026","mark carney","canada us tariffs","canadian dollar",
    "Bangkok","Phuket","Pattaya","Chiang Mai","Bali","Denpasar","Jakarta",
    "Manila","Ho Chi Minh City","Hanoi","Kuala Lumpur","Singapore","Seoul",
    "Taipei","Osaka","Kyoto","Hong Kong","Macao","Istanbul","Vienna","Prague",
    "Budapest","Berlin","Munich","Frankfurt","Zurich","Geneva","Stockholm",
    "Copenhagen","Oslo","Helsinki","Athens","Lisbon","Porto","Venice","Florence",
    "Naples","Nice","Marseille","Lyon","Bordeaux","Toulouse","Brussels",
    "Luxembourg","Dublin","Edinburgh","Manchester","Liverpool","Glasgow",
    "Toronto","Vancouver","Montreal","Buenos Aires","Rio de Janeiro","Sao Paulo",
    "Santiago","Lima","Bogota","Cartagena","Medellin","Cape Town","Johannesburg",
    "Sydney","Melbourne","Brisbane","Auckland","Wellington","Christchurch",
    "Queenstown","Hiroshima","Nara","Antalya",
    "FIFA World Cup 2026","Commonwealth Games 2026","Asian Games 2026",
    "Tour de France 2026","Wimbledon 2026","Cannes Film Festival 2026",
    "Oktoberfest 2026","Songkran 2026","Hajj 2026","Cherry Blossom Japan",
    "Yi Peng lantern festival","Loy Krathong","Nowruz","Vesak","Ashura",
    "Rio Carnival","Venice Carnival","Glastonbury 2026",
    "Edinburgh Military Tattoo",
]
WORLD_KEYWORDS = set(kw.lower() for kw in RAW_WORLD_KEYWORDS)

RAW_BUSINESS_KEYWORDS = [
    "stock market","stock markets","wall street","dow jones","s&p 500","nasdaq","nyse",
    "stock price","share price","market cap","market capitalization","bull market","bear market",
    "market rally","market selloff","market crash","earnings report","quarterly earnings",
    "revenue growth","profit margin","operating income","net income","eps","earnings per share",
    "forward guidance","analyst forecast","wall street analyst","price target","buy rating",
    "sell rating","hold rating","upgrade downgrade","ipo","initial public offering","spac",
    "merger","acquisition","m&a","hostile takeover","buyout","leveraged buyout","lbo",
    "private equity","venture capital","startup funding","series a","series b","series c",
    "unicorn startup","decacorn","pre ipo","going public","delisting","stock buyback",
    "share repurchase","dividend","dividend yield","dividend cut","special dividend",
    "stock split","reverse stock split","index fund","etf","mutual fund","hedge fund",
    "activist investor","short seller","short selling","short squeeze","options trading",
    "call option","put option","derivatives","futures contract","commodities market",
    "gold price","silver price","copper price","oil price","natural gas price",
    "commodity prices","inflation data","cpi report","ppi report","fed minutes",
    "federal reserve rate","interest rate decision","rate hike","rate cut","monetary policy",
    "quantitative easing","quantitative tightening","treasury yield","bond market",
    "credit market","junk bond","investment grade","credit rating","moody s","s&p rating",
    "fitch rating","yield curve","inverted yield","debt market","sovereign debt",
    "corporate earnings","ceo","chief executive","cfo","chief financial officer",
    "board of directors","shareholder meeting","annual report","sec filing",
    "10-k","10-q","8-k","proxy statement","corporate governance","executive compensation",
    "layoffs","job cuts","workforce reduction","restructuring","cost cutting",
    "expense reduction","profit warning","earnings miss","earnings beat",
    "revenue miss","revenue beat","guidance raised","guidance cut",
    "corporate strategy","business strategy","market share","competitive advantage",
    "supply chain","logistics","manufacturing output","factory orders","industrial production",
    "retail sales","consumer spending","e-commerce","online retail",
    "amazon","walmart","target","home depot","costco","apple earnings",
    "microsoft earnings","google earnings","alphabet","meta earnings",
    "tesla earnings","nvidia earnings","amazon earnings","netflix earnings",
    "banking earnings","jpmorgan","goldman sachs","morgan stanley",
    "bank of america","citigroup","wells fargo","blackrock","vanguard","fidelity",
    "berkshire hathaway","warren buffett","charlie munger","cathie wood","ark invest",
    "bill ackman","carl icahn",
    "gdp growth","gdp report","economic growth","recession","economic recession",
    "soft landing","hard landing","stagflation","economic contraction","economic expansion",
    "consumer confidence","business confidence","pmi","purchasing managers index",
    "manufacturing pmi","services pmi","job openings","jolts report","nonfarm payrolls",
    "unemployment claims","jobless claims","labor market report","wage growth",
    "average earnings","productivity report","trade deficit","trade surplus",
    "current account","trade balance","import prices","export prices","tariff impact",
    "trade war impact","dollar index","currency markets","forex",
    "euro dollar","dollar yen","dollar yuan","pound dollar",
    "emerging market","developing economy","imf forecast","world bank forecast",
    "oecd forecast","global growth","global recession","global economy outlook",
    "banking sector","bank failure","bank collapse","fdic","bank regulation",
    "financial regulation","dodd frank","basel iii","capital requirements","stress test",
    "credit card","consumer debt","household debt","corporate debt","national debt",
    "deficit spending","fiscal policy","government spending","budget deficit",
    "mortgage rate","refinancing","housing market","home prices","real estate market",
    "commercial real estate","office vacancy","retail vacancy","reit",
    "fintech","digital banking","neobank","payment processing","credit card fees",
    "buy now pay later","bnpl","payday loan","auto loan","student loan refinancing",
    "personal finance","financial planning","retirement savings","401k","ira",
    "wealth management","financial advisor","robo advisor","asset management",
    "portfolio management","risk management","insurance market","reinsurance",
    "insurtech","healthtech finance","payroll","accounts payable","accounts receivable",
    "small business loan","sba loan","microloan","crowdfunding","kickstarter","indiegogo",
    "angel investor","seed funding","seed round","startup ecosystem",
    "bitcoin price","bitcoin etf","crypto market","cryptocurrency","ethereum","altcoin",
    "defi","nft market","stablecoin","cbdc","digital dollar","crypto regulation",
    "sec crypto","cftc crypto","coinbase","binance","crypto exchange","blockchain business",
    "crypto crash","crypto rally","bitcoin halving","crypto adoption","institutional crypto",
    "crypto fund","grayscale","blackrock bitcoin","bitcoin spot etf","crypto winter",
    "web3 business","tokenization","rwa tokenization","digital asset management",
    "housing affordability","home sales","existing home sales","new home sales",
    "housing starts","building permits","zillow","redfin","opendoor","real estate broker",
    "commercial property","office market","industrial real estate","multifamily",
    "apartment rents","rental market","landlord","tenant market","foreclosure rate",
    "mortgage delinquency","housing inventory","home builder","dr horton","lennar",
    "small business","entrepreneurship","startup news","business launch","business failure",
    "franchise","franchising","business model","pivot","product market fit",
    "growth hacking","revenue model","subscription model","saas business","b2b","b2c",
    "direct to consumer","dtc","e-commerce growth","shopify","woocommerce","dropshipping",
    "amazon fba","marketplace business","gig economy business","side hustle",
    "freelance economy",
    "bloomberg business","reuters finance","wsj markets","ft markets","economist business",
    "cnbc markets","forbes business","business insider","fortune 500","marketwatch",
    "yahoo finance","investopedia","morningstar","barrons","harvard business review",
    "hbr","entrepreneur magazine","inc magazine","fast company","kiplinger","nerdwallet",
    "bankrate","coindesk","theblock","decrypt crypto","housingwire","seeking alpha",
    "tradingview","zacks investment","money magazine","us news money","thestreet",
    "investing.com","consumer reports","investment news","financial planning magazine",
    "bisnow","inman real estate","globest","finviz","bplans","startups.com",
    "score business","bitcoin magazine","beincrypto","cointelegraph","ledger insights",
    "blockworks","bankless","cryptoslate","real vision","kiva loans",
    "prosper marketplace",
    "tariff","tariffs","trump tariffs","trade war","economy","economic",
    "economic policy","fiscal stimulus","stimulus package","infrastructure spending",
    "trade policy","import duties","export","exports","imports",
    "supply chain disruption","global supply chain","logistics cost","freight rates",
    "container shipping","port congestion","warehousing","inventory management",
    "just in time","lean manufacturing","reshoring","nearshoring","offshoring",
    "manufacturing cost","labor cost","automation","robotics business","ai business",
    "digital transformation business","saas revenue","cloud revenue",
    "subscription revenue","arr","mrr","churn rate",
    "customer acquisition cost","cac","lifetime value","ltv",
    "gross margin","ebitda","free cash flow","fcf","working capital",
    "accounts receivable","days sales outstanding","dso",
    "inventory turnover","days inventory outstanding","dio",
    "days payable outstanding","dpo","cash conversion cycle","ccc",
    "return on equity","roe","return on assets","roa",
    "return on invested capital","roic","price to earnings","price to book",
    "price to sales","enterprise value","ev ebitda","dcf","discounted cash flow",
    "net present value","npv","internal rate of return","irr","payback period",
    "break even","gross profit","operating profit","net profit",
    "top line growth","bottom line growth","operating leverage","financial leverage",
    "debt to equity","debt to ebitda","interest coverage","current ratio",
    "quick ratio","liquidity ratio","solvency ratio","working capital ratio",
    "asset turnover","inventory management","procurement","vendor management",
    "contract negotiation","intellectual property","patent","trademark",
    "copyright business","licensing revenue","royalties","franchise fee",
    "strategic partnership","joint venture","spin off","carve out","divestiture",
    "asset sale","business sale","due diligence","valuation","deal structure",
    "earn out","escrow business","representations warranties","indemnification",
    "non compete","non disclosure","letter of intent","term sheet",
    "accounting","gaap","ifrs","audit","auditor","financial statement",
    "balance sheet","income statement","cash flow statement",
    "statement of changes in equity","notes to financial statements",
    "related party transactions","off balance sheet","revenue recognition",
    "expense recognition","depreciation schedule","amortization schedule",
    "impairment","write down","write off","provision","reserve","contingent liability",
    "deferred revenue","deferred tax","tax accounting","transfer pricing",
    "tax planning","tax avoidance","tax evasion","irs audit","tax compliance",
    "sales tax","vat","excise tax","payroll tax","corporate tax rate",
    "effective tax rate","tax credit","r&d tax credit","investment tax credit",
    "tax loss carryforward","nol","tax shield",
    "tariff impact earnings","tariff recession","trade war earnings",
    "supply chain tariff","trump tariffs stock market","tariff inflation",
    "consumer price tariff","s&p 500 2026","nasdaq 2026","dow jones 2026",
    "stock market outlook 2026","federal reserve 2026","fed rate cut 2026",
    "powell 2026","fomc decision","recession probability 2026",
    "soft landing 2026","stagflation 2026","oil price 2026",
    "brent crude 2026","wti crude shock","energy market 2026",
    "nvidia earnings 2026","apple earnings 2026","microsoft earnings 2026",
    "google earnings 2026","meta earnings 2026","amazon earnings 2026",
    "tesla earnings 2026","tesla stock 2026","elon musk tesla","robotaxi launch",
    "magnificent seven stocks","big tech correction","tech selloff 2026",
    "ipo 2026","ipo market recovery","spac 2026","unicorn ipo",
    "private equity 2026","buyout market","credit market 2026","junk bonds",
    "bitcoin 2026","bitcoin price 2026","crypto market 2026","bitcoin etf flows",
    "ethereum 2026","solana 2026","crypto regulation sec","coinbase 2026",
    "commercial real estate 2026","office market 2026","office vacancy",
    "cre distress","housing market 2026","home prices 2026",
    "mortgage rates 2026","housing affordability","bank earnings 2026",
    "jpmorgan earnings","goldman sachs 2026","bank stress test",
    "us dollar 2026","dollar index","dollar weakening","de-dollarization",
    "gold price 2026","gold record high","safe haven assets","gold etf",
    "job market 2026","unemployment 2026","layoffs 2026","tech layoffs",
    "ai economy impact","automation jobs 2026","white collar ai replacement",
    "small business tariff impact","small business confidence","main street economy",
    "consumer spending 2026","retail sales 2026","consumer debt",
    "credit card delinquency","doge savings claims",
    "government spending cuts impact","deficit 2026",
    "us china trade decoupling","friend shoring","nearshoring mexico",
    "semiconductor supply chain","chips act results","us chip production",
    "warren buffett portfolio 2026","berkshire hathaway 2026","buffett successor",
    "sovereign wealth fund us","us sovereign wealth fund","trump investment fund",
]
BUSINESS_KEYWORDS = set(kw.lower() for kw in RAW_BUSINESS_KEYWORDS)

# ══════════════════════ KEYWORD EXPANSION (NUZU 2.3, 7 Nov 2026) ══════════════════════
# Measured on 7 Nov 2026's real feeds: each section's own feeds carried relevant
# headlines its keyword list rejected - Middle East matched 57%, US 40%, Sports 21%,
# Culture 17% - because the lists were mostly long phrases ("israel gaza war") that
# real headlines rarely contain. These are the short, high-signal words headlines
# actually use. Sports words are also used to KEEP sports out of US / World /
# Business / Culture, so ambiguous ones (ufc, golf, bills, jets, cardinals, giants,
# chiefs, trade, draft, coach) are deliberately left out.
NZ_EXTRA_KEYWORDS = {
    "mideast": [
        "gaza", "gazans", "palestinian", "palestinians", "palestine", "west bank", "israel", "israeli", "israelis",
        "idf", "netanyahu", "eisenkot", "herzog", "knesset", "hamas", "hezbollah", "houthi", "houthis", "yemen",
        "yemeni", "sanaa", "red sea", "iran", "iranian", "iranians", "tehran", "khamenei", "irgc", "lebanon",
        "lebanese", "beirut", "syria", "syrian", "damascus", "al-sharaa", "iraq", "iraqi", "baghdad", "kurdish",
        "kurds", "erbil", "saudi", "saudi arabia", "riyadh", "mbs", "uae", "emirati", "abu dhabi", "dubai",
        "qatar", "qatari", "doha", "kuwait", "bahrain", "oman", "muscat", "jordan's", "jordanian", "amman",
        "egypt", "egyptian", "cairo", "sisi", "turkish", "turkiye", "türkiye", "erdogan", "ankara", "istanbul",
        "opec", "strait of hormuz", "hormuz", "persian gulf", "jerusalem", "tel aviv", "rafah", "khan younis",
        "unrwa", "hostages", "ceasefire", "two-state", "abraham accords", "nuclear talks", "uranium enrichment",
    ],
    "us": [
        "democrats", "democrat", "democratic", "republicans", "republican", "gop", "congress", "congressional",
        "senate", "senator", "senators", "house speaker", "speaker johnson", "white house", "trump", "trump's",
        "vance", "rubio", "hegseth", "stephen miller", "susie wiles", "midterm", "midterms", "election results",
        "governor", "gubernatorial", "supreme court", "scotus", "justice department", "doj", "fbi",
        "attorney general", "ice agents", "immigration", "deportation", "deportations", "tariff", "tariffs",
        "federal judge", "impeachment", "filibuster", "government shutdown", "shutdown", "medicaid", "medicare",
        "social security", "obamacare", "affordable care act", "irs", "fema", "schumer", "jeffries", "thune",
        "pelosi", "newsom", "desantis", "ocasio-cortez", "mamdani", "state legislature", "ballot measure",
        "redistricting", "gerrymander", "voters", "polling", "super pac", "cabinet", "executive order",
        "national guard", "pardon", "pardons", "subpoena", "indictment", "indicted", "special counsel",
    ],
    "sports": [
        "nfl", "nba", "mlb", "nhl", "mls", "wnba", "ncaa", "ncaaf", "ncaab", "premier league", "champions league",
        "europa league", "la liga", "serie a", "bundesliga", "ligue 1", "uefa", "fifa", "world cup qualifier",
        "quarterback", "touchdown", "touchdowns", "running back", "wide receiver", "linebacker", "point guard",
        "home run", "pitcher", "goalkeeper", "striker", "midfielder", "hat-trick", "hat trick", "atp", "wta",
        "grand slam", "motogp", "formula one", "formula 1", "grand prix", "nascar", "indycar", "rugby",
        "six nations", "all blacks", "springboks", "wallabies", "cricket", "test match", "t20", "ipl", "ashes",
        "tour de france", "cycling", "marathon", "heisman", "transfer portal", "college football",
        "college basketball", "men's basketball", "women's basketball", "basketball", "volleyball", "softball",
        "super bowl", "world series", "stanley cup", "davis cup", "ryder cup", "pga tour", "lpga", "liv golf",
        "golfer", "boxing", "mma", "ufc fight night", "wwe", "olympic", "olympics", "paralympic", "figure skating",
        "49ers", "steelers", "packers", "seahawks", "broncos", "raiders", "chargers", "bengals", "ravens",
        "browns", "colts", "jaguars", "titans", "vikings", "buccaneers", "falcons", "cowboys",
        "lakers", "celtics", "warriors", "knicks", "bucks", "nuggets", "mavericks", "clippers", "suns", "spurs",
        "grizzlies", "pelicans", "timberwolves", "trail blazers", "pistons", "cavaliers", "76ers", "raptors",
        "yankees", "dodgers", "red sox", "cubs", "mets", "astros", "braves", "phillies", "padres", "mariners",
        "orioles", "blue jays", "maple leafs", "canadiens", "bruins", "oilers", "blackhawks", "red wings",
        "manchester united", "man utd", "man united", "manchester city", "man city", "tottenham", "real madrid",
        "bayern munich", "juventus", "psg", "inter miami", "everton", "newcastle united", "aston villa",
        "crystal palace", "nottingham forest", "west ham", "leeds united",
        "receptions", "rushing yards", "passing yards", "yards", "bowl-eligible", "bowl eligible", "field goal",
        "interceptions", "high school football", "prep football", "soccer", "goalie", "semifinal", "semifinals",
        "quarterfinal", "quarterfinals", "playoff", "playoffs", "postseason", "season opener", "home opener",
        "ncaa tournament", "conference title", "regular season",
    ],
    "tech": [
        # technology
        "ai", "a.i.", "openai", "chatgpt", "anthropic", "nvidia", "chip", "chips", "chipmaker", "semiconductor",
        "semiconductors", "data center", "data centers", "datacentre", "datacenter", "cybersecurity",
        "cyberattack", "cyber attack", "hackers", "hacked", "hack", "ransomware", "data breach", "smartphone",
        "iphone", "android", "apple", "google", "microsoft", "meta", "amazon", "tesla", "spacex", "starlink",
        "robot", "robots", "robotics", "humanoid", "autonomous", "self-driving", "robotaxi", "drone", "drones",
        "quantum", "software", "app", "apps", "social media", "tiktok", "youtube", "elon musk", "zuckerberg",
        "altman", "video game", "video games", "gaming", "playstation", "xbox", "nintendo", "switch 2", "steam",
        "gpu", "laptop", "5g", "broadband", "internet outage", "algorithm", "deepfake", "chatbot", "llm",
        # science
        "science", "scientists", "scientist", "researchers", "new study", "study finds", "study shows",
        "nasa", "space station", "spacecraft", "astronaut", "astronauts", "rocket", "moon", "lunar", "mars",
        "asteroid", "comet", "telescope", "webb telescope", "astronomers", "galaxy", "black hole", "physics",
        "physicists", "chemistry", "biology", "fossil", "fossils", "dinosaur", "dinosaurs", "archaeologists",
        "archaeology", "ancient", "climate change", "global warming", "emissions", "carbon dioxide", "species",
        "wildlife", "ocean", "coral", "genome", "dna", "gene", "genes", "genetic", "crispr", "evolution",
        "neuroscience", "brain cells", "human brain", "nobel prize", "volcano", "earthquake research",
        # health
        "public health", "health officials", "healthcare", "health care", "mental health", "medical",
        "medicine", "doctors", "patients", "disease", "diseases", "virus", "outbreak", "pandemic", "covid",
        "flu", "measles", "bird flu", "h5n1", "vaccine", "vaccines", "vaccination", "cancer", "alzheimer's",
        "dementia", "diabetes", "obesity", "ozempic", "wegovy", "glp-1", "heart disease", "fda", "cdc", "nih",
        "who says", "drugmaker", "clinical trial", "surgery", "cardiologists", "therapy", "nutrition",
        "antibiotic", "superbug", "life expectancy", "rfk jr", "kennedy's hhs", "hhs",
    ],
    "culture": [
        "celebrity", "celebrities", "red carpet", "hollywood", "actor", "actress", "box office", "film festival",
        "movie", "movies", "film", "films", "filmmaker", "netflix", "hbo", "hulu", "disney+", "streaming series",
        "tv series", "season finale", "sitcom", "documentary", "album", "songwriter", "singer", "rapper",
        "pop star", "concert", "grammy", "grammys", "oscar", "oscars", "emmy", "emmys", "golden globes",
        "tony awards", "cma awards", "bafta", "met gala", "fashion week", "runway", "fashion", "broadway",
        "musical", "comedian", "late-night", "snl", "taylor swift", "beyonce", "beyoncé", "kardashian", "k-pop",
        "anime", "novel", "novelist", "bestseller", "booker prize", "museum", "exhibition", "art auction",
        "painting", "sotheby's", "christie's", "theater", "theatre", "ballet", "opera", "royal family",
        "prince harry", "meghan markle", "king charles", "princess", "reality tv", "trailer", "sequel",
    ],
    "world": [
        "krakow", "poland", "polish", "warsaw", "paraguay", "paraguayan", "uruguay", "argentina", "milei",
        "brazil", "brazilian", "lula", "chile", "colombia", "colombian", "petro", "venezuela", "venezuelan",
        "maduro", "peru", "ecuador", "bolivia", "mexico", "mexican", "sheinbaum", "cuba", "haiti", "canada",
        "canadian", "carney", "ottawa", "britain", "british", "starmer", "london", "france", "french", "macron",
        "germany", "german", "merz", "berlin", "italy", "italian", "meloni", "spain", "spanish", "madrid",
        "portugal", "netherlands", "dutch", "belgium", "brussels", "european union", "european commission",
        "nato", "ukraine", "ukrainian", "kyiv", "zelensky", "zelenskyy", "russia", "russian", "moscow", "putin",
        "kremlin", "belarus", "armenia", "azerbaijan", "china", "chinese", "beijing", "xi jinping", "taiwan",
        "hong kong", "japan", "japanese", "tokyo", "south korea", "seoul", "north korea", "pyongyang",
        "kim jong un", "india", "indian", "modi", "delhi", "pakistan", "islamabad", "afghanistan", "taliban",
        "bangladesh", "sri lanka", "nepal", "myanmar", "thailand", "vietnam", "philippines", "manila",
        "indonesia", "jakarta", "prabowo", "malaysia", "singapore", "australia", "australian", "albanese",
        "new zealand", "pope leo", "vatican", "pope", "nigeria", "kenya", "ethiopia", "sudan", "somalia",
        "mogadishu", "south africa", "congo", "rwanda", "uganda", "ghana", "sahel", "mali", "africa",
        "african union", "united nations", "security council", "g20", "g7", "climate summit", "refugees",
        "migrants", "asylum seekers",
    ],
    "business": [
        "stocks", "stock market", "wall street", "nasdaq", "dow jones", "s&p 500", "earnings",
        "quarterly results", "revenue", "profit", "shares", "ipo", "merger", "acquisition", "takeover",
        "layoffs", "job cuts", "jobs report", "payrolls", "unemployment", "labor market", "inflation", "cpi",
        "interest rates", "rate cut", "federal reserve", "powell", "treasury yields", "bond market",
        "oil prices", "crude", "brent", "opec", "gold prices", "bitcoin", "crypto", "cryptocurrency", "imf",
        "world bank", "ceo", "chief executive", "cfo", "startup", "venture capital", "retail sales",
        "consumer spending", "gdp", "recession", "economy", "economic", "trade deal", "supply chain",
        "antitrust", "ftc", "bankruptcy", "chapter 11", "mortgage rates", "housing market", "home sales",
        "real estate", "automaker", "nvidia", "berkshire", "jpmorgan", "goldman sachs", "boeing", "airline",
        "airlines", "refinery", "ecb", "bank of england", "bank of japan", "yen", "dollar", "currency",
        "port workers", "contract talks", "dividend", "buyback", "buybacks", "investors",
    ],
}

for _nz_sec, _nz_set in (("mideast", ME_KEYWORDS), ("us", US_KEYWORDS), ("sports", SPORTS_KEYWORDS),
                         ("tech", TECH_KEYWORDS), ("culture", CULTURE_KEYWORDS), ("world", WORLD_KEYWORDS),
                         ("business", BUSINESS_KEYWORDS)):
    _nz_set.update(k.lower() for k in NZ_EXTRA_KEYWORDS[_nz_sec])

# ====================== BLOCKLISTS ======================
ME_BLOCKLIST    = {"trump"}
US_BLOCKLIST    = {"iran"}
SPORTS_BLOCKLIST = set()
TECH_BLOCKLIST   = set()
CULTURE_BLOCKLIST= set()
WORLD_BLOCKLIST  = {"trump"}
BUSINESS_BLOCKLIST = {
    "iran","ukraine","gaza","hamas","hezbollah","israel","middle east",
    "russia","taliban","afghanistan","military","airstrike","war","missile",
    "nato","pentagon","troops","soldier","combat","election","vote","ballot",
    "congress","senate","white house","supreme court","abortion","gun control",
    "immigration","border","deportation","drag","transgender","culture war",
}

JOB_FILTER_PHRASES = [
    "hiring"," job ","jobs ","career","associate -",
    "full time","part time","per hour","salary","apply now",
    "job opening","now hiring","we're hiring","open position",
    "sales associate","retail associate","warehouse associate",
    "customer service rep","customer service associate",
    "store manager","assistant manager","team member",
]

ME_PATTERN      = make_keyword_pattern(ME_KEYWORDS)
US_PATTERN      = make_keyword_pattern(US_KEYWORDS)
SPORTS_PATTERN  = make_keyword_pattern(SPORTS_KEYWORDS)
TECH_PATTERN    = make_keyword_pattern(TECH_KEYWORDS)
CULTURE_PATTERN = make_keyword_pattern(CULTURE_KEYWORDS)
WORLD_PATTERN   = make_keyword_pattern(WORLD_KEYWORDS)
BUSINESS_PATTERN = make_keyword_pattern(BUSINESS_KEYWORDS)

def _make_blocklist_pattern(blocklist):
    if not blocklist:
        return None
    escaped = [re.escape(w) for w in sorted(blocklist, key=len, reverse=True)]
    return re.compile('|'.join(escaped), re.IGNORECASE)

ME_BLOCK_PAT      = _make_blocklist_pattern(ME_BLOCKLIST)
US_BLOCK_PAT      = _make_blocklist_pattern(US_BLOCKLIST)
SPORTS_BLOCK_PAT  = _make_blocklist_pattern(SPORTS_BLOCKLIST)
TECH_BLOCK_PAT    = _make_blocklist_pattern(TECH_BLOCKLIST)
CULTURE_BLOCK_PAT = _make_blocklist_pattern(CULTURE_BLOCKLIST)
WORLD_BLOCK_PAT   = _make_blocklist_pattern(WORLD_BLOCKLIST)
BUSINESS_BLOCK_PAT= _make_blocklist_pattern(BUSINESS_BLOCKLIST)

_JOB_PATTERN = re.compile(
    '|'.join(re.escape(p) for p in JOB_FILTER_PHRASES), re.IGNORECASE
)

JUNK_SOURCE_SUFFIXES = [
    " - the atlantic"," - the guardian"," - the economist"," - the hill",
    " - the independent"," - the telegraph"," - the times"," - the new yorker",
    " - foreign affairs"," - foreign policy"," - politico"," - axios",
    " - bloomberg"," - reuters"," - associated press"," - bbc news",
    " - financial times"," - wall street journal"," - new york times",
    " - washington post"," - npr"," - pbs newshour"," - cnbc"," - forbes",
    " - usa today"," - the wrap"," - variety"," - deadline"," - vulture",
    " - rolling stone"," - pitchfork"," - espn"," - si.com"," - the ringer",
    " - the atlantic"," - the guardian"," - the economist"," - the hill",
    " - bloomberg"," - reuters"," - politico"," - axios"," - cnbc",
    " - foreign affairs"," - foreign policy"," - the new yorker",
    " - abc news"," - cbs news"," - nbc news"," - fox news"," - newsweek",
    " - abc news"," - cbs news"," - nbc news"," - fox news"," - newsweek",
    " - time magazine"," - time"," - time magazine"," - time",
    " - al jazeera"," - al jazeera"," - bbc sport"," - bbc sport",
]

# Phrases that mark an item as a daily/section aggregation rather than a
# real story (regardless of separator used, so catches " | ", " - ", " — " etc.)
JUNK_TITLE_PHRASES = [
    "print edition",      # "Print Edition | Wall Street Journal"
    "today's paper",      # "Today's Paper - The New York Times"
    "todays paper",
    "front page |",       # "Front Page | ..."
    "daily digest |",
    "daily briefing |",
]

def _is_junk_title(raw_title):
    tl = raw_title.lower().strip()
    word_count = len(raw_title.split())
    for suffix in JUNK_SOURCE_SUFFIXES:
        if tl.endswith(suffix) and word_count <= 8:
            return True
    for phrase in JUNK_TITLE_PHRASES:
        if phrase in tl:
            return True
    return False

# ══════════════════════ PROMO / JUNK FILTER (NUZU 2.3, 7 Nov 2026) ══════════════════════
# Keeps advertising and non-news "service" items out of every section: sportsbook
# promo codes, betting picks, shopping deals, puzzle answers, horoscopes, lottery
# results, sponsored posts, press-release wires, "how to watch" guides and
# stock-tip clickbait. Each rule names a reason, which the build log prints, so a
# wrong removal is easy to spot and the rule easy to loosen.
# Calibrated on 7 Nov 2026's real feeds before it went in.
import re
_NZ_PROMO_RULES = [
    ("promo code", r"\b(promo|bonus|coupon|discount|referral|offer|signup|sign-up)\s+codes?\b"),
    ("promo code", r"\bbonus bets?\b|\bfree spins?\b|\bno[- ]deposit\b|\bsign[- ]?up (bonus|offer|promo)\b|\bfirst bet (offer|safety|insurance)\b"),
    ("promo code", r"\b(bet|wager) \$\d[\d,]*,? (get|win)\b|\bget \$\d[\d,]* in (bonus|bets|site credit)\b"),
    ("sportsbook promo", r"\b(betmgm|draftkings|fanduel|caesars sportsbook|bet365|fanatics sportsbook|espn ?bet|hard rock bet|betrivers|prizepicks|underdog fantasy|sleeper fantasy)\b.{0,60}\b(code|bonus|promo|offer|boost)\b"),
    ("betting picks", r"\b(best bets?|betting (picks|odds|preview|tips|lines|guide|trends)|player props?|prop bets?|parlays?|same[- ]game parlay|against the spread|(odds|spread|line)s? and picks|picks? (and|&) predictions?)\b"),
    ("betting picks", r"\b(predictions?|picks?)\b.{0,40}\b(odds|point spread|over/under|best bets?)\b|\bodds\b.{0,25}\b(predictions?|picks?)\b"),
    ("shopping", r"\b(best (deals?|buys?)|deals? of the (day|week)|(early )?black friday (deals?|sales?)|cyber monday (deals?|sales?)|prime (big )?(deal )?day (deals?|sales?)|gift (guide|ideas)|shop (now|the sale)|lowest price (ever|yet)|price drop|on sale (now|for)|\d+% off\b|save (up to )?\$\d[\d,]* on)\b"),
    ("shopping", r"\b(\d+|the) best .{1,40} (to buy|you can buy|for (the )?money)\b|\bbest .{1,30} (of|for) 20\d\d,? (tested|reviewed|ranked)\b|\bon amazon\b.{0,30}\b(deal|sale|discount)\b|\bdeals? (starting at|from|under|for) \$\d|\boffers \d+ .{0,40}\bdeals\b"),
    ("puzzle answers", r"\b(wordle|quordle|connections|strands|spelling bee|crossword|mini crossword|sudoku|nyt (mini|connections|strands))\b.{0,50}\b(answers?|hints?|solutions?|clues?)\b|\bhints? and answers?\b"),
    ("horoscope", r"\b(horoscopes?|tarot|zodiac sign|astrology forecast)\b"),
    ("lottery results", r"\b(winning numbers|lottery results|(powerball|mega millions|lotto|pick 3|pick 4|cash4life|lucky for life)\b.{0,30}\b(numbers|results|drawing for))\b"),
    ("sponsored", r"\b(sponsored( content| post| by)?|paid (content|post|partnership)|advertorial|partner content)\b"),
    ("how to watch", r"\b(how|where) to (watch|stream)\b|\b(tv channel|start time|kickoff time),? (live stream|how to watch|streaming)\b|\blive stream(ing)? (free|online|for free)\b"),
    ("fantasy advice", r"\b(start ['’]em|sit ['’]em|start/sit|waiver wire|fantasy (football|basketball|baseball|hockey) (rankings|advice|sleepers|picks|lineups?|projections|busts))\b"),
    ("stock tips", r"\b(stocks?|etfs?|shares|dividend stocks?) to (buy|own|hold)\b|\b(\d+|top|best)\b.{0,40}\b(stocks?|etfs?) to watch\b|\b(millionaire[- ]maker|no[- ]brainer (stock|buy)|screaming buy|could make you rich|turn \$[\d,]+ into)\b|\bbuy (it )?(now|before|right now)\??$|\bshould you buy\b"),
]
_NZ_PROMO_RES = [(why, re.compile(p, re.I)) for why, p in _NZ_PROMO_RULES]
# Publishers whose items are press releases or stock-promotion copy, not reporting.
_NZ_PROMO_SOURCES = re.compile(
    r"\b(pr ?newswire|globe ?newswire|business ?wire|access ?newswire|accesswire|ein ?presswire|"
    r"newswire\.com|24-7 ?press ?release|openpr|issuewire|pr\.com|prweb|newsfile|"
    r"motley fool|the motley fool|fool\.com|zacks|investorplace|marketbeat|simply wall st|"
    r"insider monkey|tipranks|gurufocus|sportsbook ?review|covers\.com|action network|"
    r"oddschecker|odds shark|pickswise|dimers|bettingpros)\b", re.I)


_NZ_LIVE_BLOG = re.compile(r"\blive!|\blive updates?\b|\bscore updates\b|\bas it happened\b|\blive blog\b", re.I)


def why_promo(raw_title, source=""):
    """The reason an item is advertising / non-news, or None if it is news."""
    t = raw_title or ""
    for why, rx in _NZ_PROMO_RES:
        if rx.search(t):
            if why == "how to watch" and _NZ_LIVE_BLOG.search(t):
                continue        # a live match blog is coverage, not a viewing guide
            if why == "shopping" and _nz_shopping_news(_nz_headline(t, source)):
                continue        # NUZU 2.5 (G1): news ABOUT the deals stays ("... research finds")
            return why
    if _nz_deals(_nz_headline(t, source)):     # NUZU 2.5 (G1): deal lists and deal posts
        return "shopping"
    if source and _NZ_PROMO_SOURCES.search(source):
        return "promo publisher"
    # Google News puts the publisher at the end of the title: "... - Business Wire"
    tail = t.rsplit(" - ", 1)[-1] if " - " in t else ""
    if tail and _NZ_PROMO_SOURCES.search(tail):
        return "promo publisher"
    return None


# ══════════════════════ NUZU 2.5 (ORDER-701 G1): JUNK OUT ══════════════════════
# Items that are not news stories never reach a section, the ticker, Most Reported or
# "Biggest stories - yesterday" (the user's notes of 26 Nov 2026):
#   shopping       - deal lists and deal posts: "I found 39 Black Friday tech deals actually worth
#                    shopping", "... drops to $60 for Black Friday", "The 36 best gifts for dads",
#                    buying guides ("Best Power Banks (2026): My Picks After Testing Over 100"),
#                    price-led "cheaper than" posts and "dupes" guides (2.5.1).
#                    A news story ABOUT the shopping days (spending, shoppers, retailers, scams,
#                    workers, "a familiar Black Friday ritual returns") stays.
#   not an article - membership, subscribe, donate, newsletter, login, shop and account pages;
#                    archive, topic and stock-quote pages; 404 pages.
#   no headline    - nothing left once the " - Publisher" tail is dropped ("- The New York Times"),
#                    or only one or two words (a page name, not a headline). In the 650 such items
#                    in the recorded feeds of 21 and 26 Nov the feed's other field (the description)
#                    never held the headline either, so there is nothing certain to recover.
# Calibrated on the real feeds of 26 Nov 2026 (NUZU test tools\nz25_junk.py), every removal read.
import urllib.parse as _nz25_url

_NZ_EVENT = re.compile(r"\b(black friday|cyber monday|prime (big )?(deal )?days?|boxing day|singles['’]? day|travel tuesday)\b", re.I)
_NZ_DEAL_WORD = re.compile(r"\b(deals?|savings|doorbusters?|bargains?|steals|offers?|discounts?|price cuts?|price drops?)\b", re.I)
_NZ_DEAL_STRONG = re.compile(
    r"[$£€]\s?\d[\d,.]*\s?k?\s+(off|discount)\b"
    r"|\b\d+(\.\d+)?\s?(%|percent)\s+(off|discount|cheaper)\b"
    r"|\bsave (up to |over |more than )?(\d+\s?%|[$£€]\s?\d[\d,.]*\s+(off|on|at|when|with|and)\b)"
    r"|\b(deals?|offers?|prices?)\b[^.?!|]{0,12}\b(start(ing)? (at|from)|as low as)\b"
    r"|\b(from|starting at|for) (just|only) [a-z]{0,2}[$£€]\s?\d"
    r"|\bworth (shopping|buying)\b"
    r"|\b(deals|sales|bargains|savings) to (grab|shop|snag|score)\b"
    r"|\bdeals (&|and) steals\b|\bmornings deals\b|\bgift deals\b"
    r"|\bcoupons?( codes?)?:"
    r"|\b(lowest|best)[- ](seen |ever )?prices? (of the year|ever|yet)\b|\bnew price lows?\b|\blowest[- ]seen prices?\b"
    # (2.5.2: a count of one to three digits - "50 gifts for teens", not "collects 10,000 gifts for foster children")
    r"|\b(best|top|favou?rite|perfect|editor[- ]approved|last[- ]minute|(?<![\d,.])\d{1,3}(?!\d|[,.]\d)\+?)\b[^.?!|]{0,40}\bgifts (for|to buy|under)\b|^gifts for\b"
    r"|\b(\d+|ten|five|six|seven|eight|nine|twelve|fifteen|twenty) best [^.?!|]{1,40} (to buy|you can buy|to own)\b"
    r"|\bbest [^.?!|]{1,50} (of|for) (january|february|march|april|may|june|july|august|september|october|november|december) 20\d\d\b"
    r"|\bbest to (shop|buy)\b|\bgifts? under [$£€]\d|\b(give|gave) as gifts?\b|\bwhere to buy [^.?!|]{0,30}\bgifts?\b"
    r"|\b(our|my|the|\d+) (favou?rite|best|top)\b[^.?!|]{0,40}\bgifts?\b"
    r"|\b(drops?|dropped|falls?|fell|down) to [$£€]\d[\d,.]*\b[^.?!|]{0,20}\b(at|on) (amazon|walmart|best buy|target|newegg|costco|b&h)\b"
    r"|\b(amazon|walmart|best buy)['’]?s? (new )?all[- ]time low\b|\bshop the (best|edit|look|trend|sale)\b"
    r"|^(the )?(\d+ )?(very )?best\b[^|]{0,90}\((19|20)\d\d\)|^which\b[^|]{0,40}\bto buy\b[^|]{0,60}\((19|20)\d\d\)"
    # NUZU 2.5.1: a price-led "cheaper than" post ("The $749 ABS Cyclone RTX 5060 Gaming PC Is More Powerful
    # AND Less Expensive Than the Steam Machine" - not "$5 billion ...") and "dupes" guides ("Thuma Dupes: ... (2026)")
    r"|^(the |this |a |an )?[$£€]\s?\d+([,.]\d+)*(?![\d,.])(?!\s?(k|m|bn|million|billion|trillion)\b)[^.?!|]{0,80}"
    r"\b(less expensive|cheaper|more affordable) than\b"
    r"|\bdupes?\b[^|]{0,90}\((19|20)\d\d\)|\b(best|cheap|cheaper|affordable)\b[^.?!|]{0,40}\bdupes\b",
    re.I)
# A story ABOUT the shopping days is news: these words keep it.
_NZ_NEWS_WORDS = re.compile(
    r"\b(shoppers?|consumers?|retailers?|retail sales|spending|spent|economy|economic|economists?|analysts?|survey|study|"
    r"workers?|strikes?|protests?|unions?|scams?|scammers?|fraud|warns?|warning|police|officials?|lawmakers?|ftc|"
    r"regulators?|lawsuit|sues|sued|investigation|parents|spot|safety|crowds?|stampede|tariffs?|inflation|futures|"
    r"wall street|earnings|layoffs?|commentary|opinion|analysis|behind|researchers?|interest rates?|frenzy|playbook|"
    r"rituals?|traditions?|despite)\b"     # 2.5.1: "a familiar Black Friday ritual returns despite weeks of online deals"
    r"|\bhits? (a |an )?(new |20\d\d |record |all[- ]time )?highs?\b|\brecord (levels?|highs?|spending|numbers|turnout)\b"
    r"|\b(new )?(report|research|data|poll)\b[^.?!|]{0,20}\b(finds?|found|shows?|showed|says|reveals?)\b"
    r"|\b(finds?|found|shows?|says),? (a |new )?(report|research|data|poll)\b", re.I)
_NZ_EVENT_SHOP = re.compile(
    r"\b(just|now|only|from|under|below|as low as|starting at)\s+[a-z]{0,2}[$£€]\s?\d"
    r"|\b(drops?|dropped|falls?|fell|slashed|cut|plunges?)\s+(by|to)\s+[a-z]{0,2}[$£€]\s?\d"
    r"|\bdropped in price\b|\bprice (tag|cut|drop|lows?)\b|\bcheaper\b|\bcheapest\b|\bon offer\b|\bhalf[- ]price\b"
    r"|\bpractically (free|giving)\b|\bat no cost\b|\blow [a-z]{0,2}[$£€]\s?\d|\b(black friday|cyber monday) prices\b"
    r"|\btoday only\b|\bsave (big )?on\b|\bto buy (this|on|for)\b|\bworth (it|your time)\b"
    r"|\b(got|gets|getting|receiving|receives|has|sees|with) an? (big |rare |huge |massive |major |steep |deep |surprise )?discount\b"
    r"|^(?!20\d\d\b)\d+\+?\s"
    r"|^(buying|shopping) [^?]{0,40}\?"
    r"|\b(top|best|favou?rite)\b[^.?!|]{0,30}\b(finds|picks|buys)\b"
    r"|\bbest (early )?(black friday|cyber monday)\b"
    r"|\b\d+ (things|tips|ways)\b[^.?!|]{0,40}\b(shop|shopping|buy|buying)\b",
    re.I)
_NZ_FIRST_PERSON = re.compile(
    r"^(i|i['’]m|i['’]ve|i['’]d|i was|if i|we|we['’]ve|we['’]re)\b.*\b(buy|buying|get|recommend|pick|picked|choose|deals?|shop|shopping)\b", re.I)
_NZ_DEAL_LIST = re.compile(
    r"\b(best|top|favou?rite|hottest|unmissable|can['’]t[- ]miss|early)\b[^.?!|:]{0,50}\bdeals?\b"
    r"|\bthese\b[^.?!|]{0,50}\bdeals\b"
    r"|\b(i|we)['’]?(ve| have)? (found|tested|hand[- ]picked|picked|rounded up)\b[^.?!|]{0,80}\b(deals?|gifts|buys)\b"
    r"|\b(grab|snag|score|shop)\b[^.?!|]{0,40}\b(deals|savings)\b",
    re.I)
# "deals" that are news: trade deals, peace deals, contracts ...
_NZ_NOT_DEALS = re.compile(
    r"\b(trade|peace|nuclear|ceasefire|hostage|arms|budget|tariffs?|coalition|merger|acquisitions?|business|defen[cs]e|"
    r"oil|gas|energy|mining|minerals?|transfer|contracts?|plea|settlement|tax|debt|loans?|bonds?|sponsorship|shirt|"
    r"broadcast|media rights|signings?|free[- ]agents?|labou?r|government|china|russia|ukraine|iran|israel|eu|nato|"
    r"trump|biden|president|minister|congress|senate|white house|parliament|leaders?|talks)\b", re.I)
# NUZU 2.5.2: who the deals touch, or what they earn - "Black Friday Deals and Holiday Sales Are Big Money
# for Influencers", "Black Friday deals enticing Americans after Thanksgiving". Unlike the news words above,
# these never save a headline that a deal-list or deal-post test also catches ("influencer-approved" no).
_NZ_DEALS_NEWS = re.compile(
    r"\b(influencers?|americans|bargain hunters|watchdogs?)\b(?![-’']\w)"
    r"|\b(comparable|same[- ]store) sales\b|\bsales growth\b", re.I)


def _nz_about_deals(t):
    """NUZU 2.5.2: True for a news story about the deals named by the words just above."""
    return bool(_NZ_DEALS_NEWS.search(t)) and not (
        _NZ_DEAL_STRONG.search(t) or _NZ_FIRST_PERSON.search(t) or _NZ_DEAL_LIST.search(t)
        or _NZ_EVENT_SHOP.search(t))


def _nz_deals(head):
    """True for a deal list or a deal post (head = the headline without its publisher)."""
    t = head or ""
    if _NZ_DEAL_STRONG.search(t):
        return True
    if _NZ_NEWS_WORDS.search(t):
        return False
    if _nz_about_deals(t):                   # NUZU 2.5.2
        return False
    if _NZ_EVENT.search(t) and (_NZ_DEAL_WORD.search(t) or _NZ_EVENT_SHOP.search(t) or _NZ_FIRST_PERSON.search(t)):
        return True
    if _NZ_DEAL_LIST.search(t) and not _NZ_NOT_DEALS.search(t):
        return True
    return False


def _nz_shopping_news(head):
    """True for a news story about the deals that the older (2.3) shopping rule would drop:
    "Four in five Black Friday deals are duds, research finds" - but not when a deal test
    above also fires ("I've spent two weeks with ... one of the best early Black Friday deals")."""
    t = head or ""
    return (bool(_NZ_NEWS_WORDS.search(t)) and not (
        _NZ_DEAL_STRONG.search(t) or _NZ_FIRST_PERSON.search(t) or _NZ_DEAL_LIST.search(t))
    ) or _nz_about_deals(t)                  # NUZU 2.5.2: "... Are Big Money for Influencers"


_NZ_PAGE_NAMES = re.compile(
    r"^(membership|members?( area| only| login)?|become an? (member|subscriber|patron|supporter)|join( us| now| today)?"
    r"|subscribe( now| today| here)?|subscriptions?|subscription (options|plans|offers)|subscriber[- ]only"
    r"|donate( now| today| here)?|donations?|make a donation|support (us|our (work|journalism|newsroom))"
    r"|support independent journalism|give a gift|gift subscriptions?|newsletters?|our newsletters|email newsletters?"
    r"|sign ?up|sign ?in|log ?in|log ?out|register|registration|my account|account|your account|account settings"
    r"|manage (your )?(account|subscription)|create (an |your )?account|shop|store|the store|online store|gift shop"
    r"|merch(andise)?|cart|checkout|e-?edition|e-?paper|digital (edition|replica)|about( us)?|contact( us)?"
    r"|advertise( with us)?|careers|jobs|privacy( policy)?|terms( of (use|service))?|cookie (policy|settings)"
    r"|page not found|not found|404|error|untitled|no title|home ?page|home|access denied|just a moment)[.!…]*$",
    re.I)
_NZ_PAGE_MARKS = re.compile(
    r"\b(error 404|404 (error|page|not found)|page not found|access denied)\b|^404\b"
    r"|^(sign in|log ?in|login|subscribe to|sign up for|register for|create an account)\b"
    r"|^(category|tag|author|monthly|daily|yearly) archives?\b|(?<!national )(?<!state )(?<!the )\barchives?$"
    r"|\blatest news(,| and| &) (top stories|photos?|investigations|analysis|coverage|updates|headlines)\b"
    r"|\ball news (&|and) analysis about\b|:\s*latest news$|^(video\.? )?latest news bulletin\b"
    r"|\bstock (price|quote)\b[^|]{0,20}\||\|[^|]{0,60}\bstock quote\b|\bstock price, (news|quote)\b"
    r"|\bstock quote (price|and)\b|\bstock quotes$|^news archives? for\b|\bnews archive for\b"
    r"|\bdeliver(ed)? to your inbox\b|\bshop top picks\b|^join our\b"
    r"|\s[-–—|:]\s*page \d{1,4}$",      # 2.5.2: a paged section listing ("Science - Page 5")
    re.I)
_NZ_STORE_SOURCE = re.compile(r"\b(store|shop|bookstore)$", re.I)     # "F1 Store", "NBA Store", "... - Shop"
_NZ_PAGE_TAIL = re.compile(r"\b(log ?in|login|sign in|sign up|subscribe|newsletters?)$", re.I)   # short titles only
_NZ_PAGE_HOST = re.compile(
    r"^(my)?accounts?\.|^(login|signin|auth|sso|profile|subscribe|subscriptions?|join|members?|membership|shop|store|"
    r"checkout|donate|newsletters?)\.", re.I)
_NZ_PAGE_PATH = {"membership", "members", "member", "join", "subscribe", "subscription", "subscriptions",
                 "subscriber", "donate", "donation", "donations", "support", "support-us", "give", "newsletter",
                 "newsletters", "login", "log-in", "signin", "sign-in", "signup", "sign-up", "register",
                 "registration", "account", "my-account", "myaccount", "profile", "shop", "store", "cart",
                 "checkout", "e-edition", "eedition", "epaper"}


def _nz_headline(raw_title, source=""):
    """The headline alone: the title without its ' - Publisher' tail (Google News adds one,
    sometimes twice: 'Sign in - The Washington Post - The Washington Post')."""
    h = " ".join((raw_title or "").split())
    s = " ".join((source or "").split()).lower()
    if s:
        for _ in range(3):
            low = h.lower()
            if low == s or low in ("- " + s, "– " + s, "— " + s):
                return ""
            if low.endswith(" - " + s):
                h = h[:len(h) - len(s) - 3].rstrip()
            else:
                break
    elif " - " in h:
        head, tail = h.rsplit(" - ", 1)
        if len(tail.split()) <= 5:
            h = head.strip()
    return h.strip(" -–—|:·")


def _nz_page_link(url):
    """True when a link is a site page (membership, subscribe, login, shop ...), not an article."""
    try:
        u = _nz25_url.urlsplit(url or "")
        host = (u.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host and _NZ_PAGE_HOST.search(host):
            return True
        segs = [p for p in (u.path or "").lower().split("/") if p]
        if 1 <= len(segs) <= 2:
            for seg in (segs[0], segs[-1]):
                seg = re.sub(r"\.(html?|php|aspx?)$", "", seg)
                seg = re.sub(r"-\d+$", "", seg)
                if seg in _NZ_PAGE_PATH:
                    return True
    except Exception:
        pass
    return False


def why_not_article(raw_title, source="", link="", src_href=""):
    """NUZU 2.5 (G1): 'not an article' or 'no headline' for an item that is not a news story, else None."""
    head = _nz_headline(raw_title, source)
    if not re.sub(r"[\W_]+", "", head):
        return "no headline"
    if _NZ_PAGE_NAMES.match(head) or _NZ_PAGE_MARKS.search(head) or _NZ_STORE_SOURCE.search((source or "").strip()):
        return "not an article"
    words = head.split()
    if len(words) <= 6 and _NZ_PAGE_TAIL.search(head):
        return "not an article"
    if (link and "news.google.com" not in link and _nz_page_link(link)) or (src_href and _nz_page_link(src_href)):
        return "not an article"
    if len(words) <= 2:
        return "no headline"
    return None


def _nz_top_is_junk(item):
    """A story saved in yesterday_top.json by an older build that the 2.5 rules leave out."""
    try:
        t, s = item.get("title") or "", item.get("source") or ""
        return bool(why_promo(t, s) or why_not_article(t, s, item.get("link") or ""))
    except Exception:
        return False


def _nz_clean_top(by_section):
    try:
        return {k: [it for it in (v or []) if not _nz_top_is_junk(it)] for k, v in (by_section or {}).items()}
    except Exception:
        return by_section or {}


_NZ_JUNK_NOTES = []     # (reason, title) of every deal / non-article / no-headline item left out


def _nz_junk_note(why, title):
    if why in ("shopping", "not an article", "no headline") and len(_NZ_JUNK_NOTES) < 600:
        _NZ_JUNK_NOTES.append((why, " ".join((title or "").split())))


_NZ_PROMO_LOG = {}

# ====================== RSS SOURCES ======================
MIDDLE_EAST_SOURCES = [
    ("Broad Middle East","https://news.google.com/rss/search?q=middle+east+OR+iran+OR+israel+OR+gulf+OR+hezbollah+OR+hamas+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters","https://news.google.com/rss/search?q=reuters+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Associated Press","https://news.google.com/rss/search?q=associated+press+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Agence France-Presse","https://news.google.com/rss/search?q=afp+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("BBC News","https://news.google.com/rss/search?q=bbc+news+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Economist","https://news.google.com/rss/search?q=the+economist+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Financial Times","https://news.google.com/rss/search?q=financial+times+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Wall Street Journal","https://news.google.com/rss/search?q=site:wsj.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("New York Times","https://news.google.com/rss/search?q=site:nytimes.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Washington Post","https://news.google.com/rss/search?q=site:washingtonpost.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Bloomberg","https://news.google.com/rss/search?q=bloomberg+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Guardian","https://news.google.com/rss/search?q=the+guardian+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Al Jazeera","https://news.google.com/rss/search?q=al+jazeera+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Times of Israel","https://news.google.com/rss/search?q=times+of+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Haaretz","https://news.google.com/rss/search?q=haaretz+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Jerusalem Post","https://news.google.com/rss/search?q=jerusalem+post+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("France 24","https://news.google.com/rss/search?q=france24+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Deutsche Welle","https://news.google.com/rss/search?q=dw+news+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Arab News","https://news.google.com/rss/search?q=arab+news+middle+east+OR+saudi+OR+gulf+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Al Arabiya","https://news.google.com/rss/search?q=al+arabiya+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Iran International","https://news.google.com/rss/search?q=iran+international+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Middle East Eye","https://news.google.com/rss/search?q=middle+east+eye+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Axios","https://news.google.com/rss/search?q=site:axios.com+middle+east+OR+iran+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NPR","https://news.google.com/rss/search?q=site:npr.org+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Atlantic","https://news.google.com/rss/search?q=site:theatlantic.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Foreign Policy","https://news.google.com/rss/search?q=site:foreignpolicy.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Foreign Affairs","https://news.google.com/rss/search?q=site:foreignaffairs.com+middle+east+OR+iran+when:3d&hl=en-US&gl=US&ceid=US:en"),
    ("NBC News","https://news.google.com/rss/search?q=site:nbcnews.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("ABC News","https://news.google.com/rss/search?q=site:abcnews.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("CBS News","https://news.google.com/rss/search?q=site:cbsnews.com+middle+east+OR+iran+OR+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Gulf News","https://news.google.com/rss/search?q=gulf+news+uae+OR+middle+east+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The National UAE","https://news.google.com/rss/search?q=the+national+uae+middle+east+OR+gulf+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Asharq Al-Awsat","https://news.google.com/rss/search?q=asharq+al+awsat+middle+east+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Voice of America","https://news.google.com/rss/search?q=voice+of+america+middle+east+OR+iran+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Anadolu Agency","https://news.google.com/rss/search?q=anadolu+agency+middle+east+OR+iran+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("i24NEWS","https://news.google.com/rss/search?q=i24+news+israel+middle+east+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("TRT World","https://news.google.com/rss/search?q=trt+world+middle+east+OR+turkey+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Middle East Monitor","https://news.google.com/rss/search?q=middle+east+monitor+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Ynet News","https://news.google.com/rss/search?q=ynet+news+israel+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Atlantic Council ME","https://news.google.com/rss/search?q=atlantic+council+middle+east+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Council on Foreign Relations ME","https://news.google.com/rss/search?q=site:cfr.org+middle+east+OR+iran+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Brookings ME","https://news.google.com/rss/search?q=site:brookings.edu+middle+east+OR+iran+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Crisis Group ME","https://news.google.com/rss/search?q=crisis+group+middle+east+OR+iran+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Middle East Institute","https://news.google.com/rss/search?q=middle+east+institute+analysis+when:1d&hl=en-US&gl=US&ceid=US:en"),
]

US_POLITICS_SOURCES = [
    ("Broad US Politics","https://news.google.com/rss/search?q=us+politics+OR+congress+OR+senate+OR+white+house+OR+supreme+court+OR+foreign+policy+OR+defense+OR+national+security+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("AP News","https://news.google.com/rss/search?q=when:1d+site:apnews.com&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters","https://news.google.com/rss/search?q=when:1d+site:reuters.com&hl=en-US&gl=US&ceid=US:en"),
    ("NYT","https://news.google.com/rss/search?q=when:1d+site:nytimes.com&hl=en-US&gl=US&ceid=US:en"),
    ("WSJ","https://news.google.com/rss/search?q=when:1d+site:wsj.com&hl=en-US&gl=US&ceid=US:en"),
    ("Washington Post","https://news.google.com/rss/search?q=when:1d+site:washingtonpost.com&hl=en-US&gl=US&ceid=US:en"),
    ("Politico","https://news.google.com/rss/search?q=when:1d+site:politico.com&hl=en-US&gl=US&ceid=US:en"),
    ("Axios","https://news.google.com/rss/search?q=when:1d+site:axios.com&hl=en-US&gl=US&ceid=US:en"),
    ("Bloomberg","https://news.google.com/rss/search?q=when:1d+site:bloomberg.com&hl=en-US&gl=US&ceid=US:en"),
    ("The Atlantic","https://news.google.com/rss/search?q=when:1d+site:theatlantic.com&hl=en-US&gl=US&ceid=US:en"),
    ("The New Yorker","https://news.google.com/rss/search?q=when:1d+site:newyorker.com&hl=en-US&gl=US&ceid=US:en"),
    ("Foreign Affairs","https://news.google.com/rss/search?q=when:3d+site:foreignaffairs.com&hl=en-US&gl=US&ceid=US:en"),
    ("Foreign Policy","https://news.google.com/rss/search?q=when:1d+site:foreignpolicy.com&hl=en-US&gl=US&ceid=US:en"),
    ("NPR","https://news.google.com/rss/search?q=when:1d+site:npr.org&hl=en-US&gl=US&ceid=US:en"),
    ("PBS NewsHour","https://news.google.com/rss/search?q=when:1d+site:pbs.org/newshour&hl=en-US&gl=US&ceid=US:en"),
    ("CBS News","https://news.google.com/rss/search?q=when:1d+site:cbsnews.com&hl=en-US&gl=US&ceid=US:en"),
    ("ABC News","https://news.google.com/rss/search?q=when:1d+site:abcnews.com+politics&hl=en-US&gl=US&ceid=US:en"),
    ("NBC News","https://news.google.com/rss/search?q=when:1d+site:nbcnews.com&hl=en-US&gl=US&ceid=US:en"),
    ("USA Today","https://news.google.com/rss/search?q=when:1d+site:usatoday.com&hl=en-US&gl=US&ceid=US:en"),
    ("The Hill","https://news.google.com/rss/search?q=when:1d+site:thehill.com&hl=en-US&gl=US&ceid=US:en"),
    ("CNBC","https://news.google.com/rss/search?q=when:1d+site:cnbc.com&hl=en-US&gl=US&ceid=US:en"),
    ("Forbes","https://news.google.com/rss/search?q=when:1d+site:forbes.com&hl=en-US&gl=US&ceid=US:en"),
    ("Financial Times","https://news.google.com/rss/search?q=when:1d+site:ft.com&hl=en-US&gl=US&ceid=US:en"),
    ("BBC News","https://news.google.com/rss/search?q=when:1d+site:bbc.com/news&hl=en-US&gl=US&ceid=US:en"),
    ("The Guardian US","https://news.google.com/rss/search?q=when:1d+site:theguardian.com/us-news&hl=en-US&gl=US&ceid=US:en"),
    ("Los Angeles Times","https://news.google.com/rss/search?q=when:1d+site:latimes.com&hl=en-US&gl=US&ceid=US:en"),
    ("Chicago Tribune","https://news.google.com/rss/search?q=when:1d+site:chicagotribune.com&hl=en-US&gl=US&ceid=US:en"),
    ("ProPublica","https://news.google.com/rss/search?q=when:1d+site:propublica.org&hl=en-US&gl=US&ceid=US:en"),
    ("Pew Research Center","https://news.google.com/rss/search?q=when:1d+site:pewresearch.org&hl=en-US&gl=US&ceid=US:en"),
    ("Brookings Institution","https://news.google.com/rss/search?q=when:1d+site:brookings.edu&hl=en-US&gl=US&ceid=US:en"),
    ("The Texas Tribune","https://news.google.com/rss/search?q=when:1d+site:texastribune.org&hl=en-US&gl=US&ceid=US:en"),
    ("Politico Magazine","https://news.google.com/rss/search?q=when:2d+site:politico.com+magazine&hl=en-US&gl=US&ceid=US:en"),
    ("PolitiFact","https://news.google.com/rss/search?q=when:2d+site:politifact.com&hl=en-US&gl=US&ceid=US:en"),
    ("FactCheck.org","https://news.google.com/rss/search?q=when:1d+site:factcheck.org&hl=en-US&gl=US&ceid=US:en"),
    ("The Dispatch","https://news.google.com/rss/search?q=when:1d+site:thedispatch.com&hl=en-US&gl=US&ceid=US:en"),
    ("Semafor","https://news.google.com/rss/search?q=when:1d+site:semafor.com&hl=en-US&gl=US&ceid=US:en"),
    ("Defense News","https://news.google.com/rss/search?q=when:2d+site:defensenews.com&hl=en-US&gl=US&ceid=US:en"),
    ("SCOTUSblog","https://news.google.com/rss/search?q=when:1d+site:scotusblog.com&hl=en-US&gl=US&ceid=US:en"),
    ("Lawfare Blog","https://news.google.com/rss/search?q=when:2d+site:lawfaremedia.org&hl=en-US&gl=US&ceid=US:en"),
    ("Defense One","https://news.google.com/rss/search?q=when:1d+site:defenseone.com&hl=en-US&gl=US&ceid=US:en"),
    ("War on the Rocks","https://news.google.com/rss/search?q=when:3d+site:warontherocks.com&hl=en-US&gl=US&ceid=US:en"),
    ("NewsNation","https://news.google.com/rss/search?q=when:1d+site:newsnationnow.com&hl=en-US&gl=US&ceid=US:en"),
    ("Stat News","https://news.google.com/rss/search?q=when:1d+site:statnews.com&hl=en-US&gl=US&ceid=US:en"),
    ("The Bulwark","https://news.google.com/rss/search?q=when:1d+site:thebulwark.com&hl=en-US&gl=US&ceid=US:en"),
    ("Notus","https://news.google.com/rss/search?q=when:1d+site:notus.org&hl=en-US&gl=US&ceid=US:en"),
    ("Roll Call","https://news.google.com/rss/search?q=when:1d+site:rollcall.com&hl=en-US&gl=US&ceid=US:en"),
    ("OpenSecrets.org","https://news.google.com/rss/search?q=when:1d+site:opensecrets.org&hl=en-US&gl=US&ceid=US:en"),
    ("CalMatters","https://news.google.com/rss/search?q=when:2d+site:calmatters.org&hl=en-US&gl=US&ceid=US:en"),
    ("RAND Corporation","https://news.google.com/rss/search?q=when:1d+site:rand.org&hl=en-US&gl=US&ceid=US:en"),
    ("Council on Foreign Relations","https://news.google.com/rss/search?q=when:1d+site:cfr.org&hl=en-US&gl=US&ceid=US:en"),
    ("Federal News Network","https://news.google.com/rss/search?q=when:1d+site:federalnewsnetwork.com&hl=en-US&gl=US&ceid=US:en"),
    ("Government Executive","https://news.google.com/rss/search?q=when:1d+site:govexec.com&hl=en-US&gl=US&ceid=US:en"),
]

SPORTS_SOURCES = [
    ("Broad Sports","https://news.google.com/rss/search?q=march+madness+OR+college+basketball+OR+ncaa+tournament+OR+nfl+OR+nba+OR+mlb+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters Sports","https://news.google.com/rss/search?q=reuters+sports+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("AP Sports","https://news.google.com/rss/search?q=associated+press+sports+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("AFP Sports","https://news.google.com/rss/search?q=afp+sports+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("BBC Sport","https://news.google.com/rss/search?q=bbc+sport+news+OR+football+OR+cricket+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("ESPN","https://news.google.com/rss/search?q=espn+news+sports+OR+nfl+OR+nba+OR+mlb+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Sky Sports","https://news.google.com/rss/search?q=sky+sports+news+OR+premier+league+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Athletic","https://news.google.com/rss/search?q=the+athletic+news+sports+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Sports Illustrated","https://news.google.com/rss/search?q=when:1d+site:si.com+sports+OR+nfl+OR+nba+OR+mlb&hl=en-US&gl=US&ceid=US:en"),
    ("CBS Sports","https://news.google.com/rss/search?q=when:1d+site:cbssports.com&hl=en-US&gl=US&ceid=US:en"),
    ("FOX Sports","https://news.google.com/rss/search?q=fox+sports+news+OR+nfl+OR+nba+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NBC Sports","https://news.google.com/rss/search?q=nbc+sports+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Yahoo Sports","https://news.google.com/rss/search?q=yahoo+sports+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Bleacher Report","https://news.google.com/rss/search?q=bleacher+report+sports+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Ringer","https://news.google.com/rss/search?q=the+ringer+sports+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("USA Today Sports","https://news.google.com/rss/search?q=when:1d+site:usatoday.com+sports&hl=en-US&gl=US&ceid=US:en"),
    ("The Guardian Sport","https://news.google.com/rss/search?q=the+guardian+sport+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NYT Sport","https://news.google.com/rss/search?q=site:nytimes.com+sports+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Front Office Sports","https://news.google.com/rss/search?q=front+office+sports+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Goal.com","https://news.google.com/rss/search?q=goal.com+soccer+football+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Marca English","https://news.google.com/rss/search?q=marca+english+soccer+sport+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Cricbuzz","https://news.google.com/rss/search?q=cricbuzz+cricket+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("ESPNcricinfo","https://news.google.com/rss/search?q=espncricinfo+cricket+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("MMA Fighting","https://news.google.com/rss/search?q=mma+fighting+ufc+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Golf Digest","https://news.google.com/rss/search?q=golf+digest+pga+golf+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Motorsport.com","https://news.google.com/rss/search?q=motorsport+f1+racing+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Autosport","https://news.google.com/rss/search?q=autosport+f1+motorsport+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Eurosport","https://news.google.com/rss/search?q=eurosport+sports+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Players Tribune","https://news.google.com/rss/search?q=players+tribune+athlete+when:1d&hl=en-US&gl=US&ceid=US:en"),
]

TECH_SOURCES = [
    ("Broad Tech and Life","https://news.google.com/rss/search?q=technology+news+OR+ai+OR+tech+OR+gaming+OR+wearable+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters Technology","https://news.google.com/rss/search?q=reuters+technology+ai+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("AP Technology","https://news.google.com/rss/search?q=associated+press+technology+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("BBC Technology","https://news.google.com/rss/search?q=bbc+technology+ai+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Wired","https://news.google.com/rss/search?q=wired+news+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("MIT Technology Review","https://news.google.com/rss/search?q=mit+technology+review+news+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Verge","https://news.google.com/rss/search?q=the+verge+news+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("TechCrunch","https://news.google.com/rss/search?q=techcrunch+news+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Engadget","https://news.google.com/rss/search?q=engadget+news+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("CNET","https://news.google.com/rss/search?q=cnet+news+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Ars Technica","https://news.google.com/rss/search?q=ars+technica+tech+OR+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("VentureBeat","https://news.google.com/rss/search?q=venturebeat+ai+tech+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Axios Technology","https://news.google.com/rss/search?q=site:axios.com+technology+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Bloomberg Technology","https://news.google.com/rss/search?q=bloomberg+technology+ai+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NYT Technology","https://news.google.com/rss/search?q=site:nytimes.com+technology+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("WSJ Technology","https://news.google.com/rss/search?q=site:wsj.com+technology+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Guardian Technology","https://news.google.com/rss/search?q=guardian+technology+ai+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Popular Science","https://news.google.com/rss/search?q=popular+science+tech+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Scientific American","https://news.google.com/rss/search?q=scientific+american+tech+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Nature","https://news.google.com/rss/search?q=nature+news+science+OR+tech+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Gizmodo","https://news.google.com/rss/search?q=gizmodo+tech+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("TechRadar","https://news.google.com/rss/search?q=techradar+tech+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("IGN","https://news.google.com/rss/search?q=ign+gaming+tech+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Polygon","https://news.google.com/rss/search?q=polygon+gaming+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
]

CULTURE_SOURCES = [
    ("Broad Culture","https://news.google.com/rss/search?q=celebrity+news+OR+hollywood+OR+fashion+week+OR+met+gala+OR+red+carpet+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters Culture","https://news.google.com/rss/search?q=reuters+entertainment+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("AP Entertainment","https://news.google.com/rss/search?q=associated+press+entertainment+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("BBC Culture","https://news.google.com/rss/search?q=bbc+culture+entertainment+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NYT Arts","https://news.google.com/rss/search?q=new+york+times+arts+entertainment+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("LA Times Entertainment","https://news.google.com/rss/search?q=los+angeles+times+entertainment+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Guardian Arts","https://news.google.com/rss/search?q=the+guardian+arts+culture+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Vanity Fair","https://news.google.com/rss/search?q=vanity+fair+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Vogue","https://news.google.com/rss/search?q=vogue+news+fashion+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("TMZ","https://news.google.com/rss/search?q=tmz+news+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("E! News","https://news.google.com/rss/search?q=e!+news+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("People Magazine","https://news.google.com/rss/search?q=people+magazine+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Hollywood Reporter","https://news.google.com/rss/search?q=hollywood+reporter+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Variety","https://news.google.com/rss/search?q=variety+news+hollywood+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Deadline","https://news.google.com/rss/search?q=deadline+hollywood+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Entertainment Weekly","https://news.google.com/rss/search?q=entertainment+weekly+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Billboard","https://news.google.com/rss/search?q=billboard+news+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Rolling Stone","https://news.google.com/rss/search?q=rolling+stone+news+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Pitchfork","https://news.google.com/rss/search?q=pitchfork+news+music+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Vulture","https://news.google.com/rss/search?q=vulture+entertainment+culture+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Wrap","https://news.google.com/rss/search?q=the+wrap+hollywood+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("IndieWire","https://news.google.com/rss/search?q=indiewire+news+entertainment+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Screen Rant","https://news.google.com/rss/search?q=screen+rant+news+entertainment+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Collider","https://news.google.com/rss/search?q=collider+news+entertainment+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NME","https://news.google.com/rss/search?q=site:nme.com+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Complex","https://news.google.com/rss/search?q=complex+news+celebrity+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Women's Wear Daily","https://news.google.com/rss/search?q=womens+wear+daily+fashion+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Fashionista","https://news.google.com/rss/search?q=fashionista+fashion+trends+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Art Newspaper","https://news.google.com/rss/search?q=the+art+newspaper+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Literary Hub","https://news.google.com/rss/search?q=literary+hub+books+culture+when:1d&hl=en-US&gl=US&ceid=US:en"),
]

BUSINESS_SOURCES = [
    ("Broad Business","https://news.google.com/rss/search?q=stock+market+OR+earnings+OR+economy+OR+wall+street+OR+federal+reserve+OR+inflation+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters Finance","https://news.google.com/rss/search?q=site:reuters.com+business+OR+markets+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("AP Business","https://news.google.com/rss/search?q=associated+press+business+OR+markets+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Bloomberg","https://news.google.com/rss/search?q=site:bloomberg.com+markets+OR+business+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Wall Street Journal","https://news.google.com/rss/search?q=site:wsj.com+markets+OR+business+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Financial Times","https://news.google.com/rss/search?q=site:ft.com+markets+OR+business+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Economist","https://news.google.com/rss/search?q=site:economist.com+business+OR+finance+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("CNBC","https://news.google.com/rss/search?q=site:cnbc.com+markets+OR+business+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Forbes","https://news.google.com/rss/search?q=site:forbes.com+business+OR+finance+OR+investing+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Business Insider","https://news.google.com/rss/search?q=business+insider+markets+OR+business+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Fortune","https://news.google.com/rss/search?q=site:fortune.com+business+OR+finance+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("MarketWatch","https://news.google.com/rss/search?q=site:marketwatch.com+markets+OR+stocks+OR+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Barron's","https://news.google.com/rss/search?q=barrons+investing+OR+markets+OR+stocks+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Harvard Business Review","https://news.google.com/rss/search?q=site:hbr.org+business+OR+management+OR+strategy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Entrepreneur","https://news.google.com/rss/search?q=site:entrepreneur.com+business+OR+startup+OR+small+business+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Inc Magazine","https://news.google.com/rss/search?q=site:inc.com+business+OR+startup+OR+small+business+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Fast Company","https://news.google.com/rss/search?q=site:fastcompany.com+business+OR+innovation+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("CoinDesk","https://news.google.com/rss/search?q=coindesk+crypto+OR+bitcoin+OR+blockchain+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("CoinTelegraph","https://news.google.com/rss/search?q=cointelegraph+crypto+OR+bitcoin+OR+blockchain+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("HousingWire","https://news.google.com/rss/search?q=housingwire+real+estate+OR+mortgage+OR+housing+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NYT Business","https://news.google.com/rss/search?q=site:nytimes.com+business+OR+economy+OR+markets+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Washington Post Business","https://news.google.com/rss/search?q=site:washingtonpost.com+business+OR+economy+OR+markets+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Guardian Business","https://news.google.com/rss/search?q=the+guardian+business+OR+economy+OR+markets+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Seeking Alpha","https://news.google.com/rss/search?q=seeking+alpha+stocks+OR+investing+OR+earnings+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Morningstar","https://news.google.com/rss/search?q=morningstar+investing+OR+funds+OR+stocks+when:1d&hl=en-US&gl=US&ceid=US:en"),
]

WORLD_SOURCES = [
    ("Broad World","https://news.google.com/rss/search?q=europe+OR+asia+OR+japan+OR+china+OR+india+OR+uk+OR+france+OR+germany+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Broad Asia","https://news.google.com/rss/search?q=asia+pacific+OR+southeast+asia+OR+east+asia+OR+south+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Broad Europe","https://news.google.com/rss/search?q=european+union+OR+nato+OR+ukraine+OR+eu+summit+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Reuters World","https://news.google.com/rss/search?q=reuters+europe+OR+reuters+asia+OR+reuters+world+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Associated Press World","https://news.google.com/rss/search?q=associated+press+europe+OR+associated+press+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Agence France-Presse","https://news.google.com/rss/search?q=afp+europe+OR+afp+asia+OR+agence+france+presse+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("BBC World","https://news.google.com/rss/search?q=bbc+news+europe+OR+bbc+news+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Economist","https://news.google.com/rss/search?q=the+economist+europe+OR+the+economist+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Financial Times","https://news.google.com/rss/search?q=financial+times+europe+OR+financial+times+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Bloomberg World","https://news.google.com/rss/search?q=bloomberg+europe+OR+bloomberg+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Al Jazeera World","https://news.google.com/rss/search?q=al+jazeera+europe+OR+al+jazeera+asia+OR+al+jazeera+world+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Euronews","https://news.google.com/rss/search?q=euronews+europe+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("France 24","https://news.google.com/rss/search?q=france24+europe+OR+france24+world+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Deutsche Welle","https://news.google.com/rss/search?q=dw+news+europe+OR+dw+news+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Guardian Europe","https://news.google.com/rss/search?q=the+guardian+europe+OR+the+guardian+world+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Politico Europe","https://news.google.com/rss/search?q=politico+europe+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Nikkei Asia","https://news.google.com/rss/search?q=nikkei+asia+japan+economy+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Japan Times","https://news.google.com/rss/search?q=japan+times+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("NHK World","https://news.google.com/rss/search?q=nhk+world+japan+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Bangkok Post","https://news.google.com/rss/search?q=bangkok+post+thailand+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Straits Times","https://news.google.com/rss/search?q=straits+times+singapore+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("South China Morning Post","https://news.google.com/rss/search?q=south+china+morning+post+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Jakarta Post","https://news.google.com/rss/search?q=jakarta+post+indonesia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Korea Herald","https://news.google.com/rss/search?q=korea+herald+south+korea+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Hindustan Times","https://news.google.com/rss/search?q=hindustan+times+india+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Hindu","https://news.google.com/rss/search?q=the+hindu+india+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Australian","https://news.google.com/rss/search?q=the+australian+asia+OR+the+australian+world+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("The Diplomat","https://news.google.com/rss/search?q=the+diplomat+asia+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("East Asia Forum","https://news.google.com/rss/search?q=east+asia+forum+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Eurasia Review","https://news.google.com/rss/search?q=eurasia+review+news+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Foreign Affairs World","https://news.google.com/rss/search?q=foreign+affairs+europe+OR+foreign+affairs+asia+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Council on Foreign Relations","https://news.google.com/rss/search?q=cfr+europe+OR+cfr+asia+OR+council+foreign+relations+world+when:1d&hl=en-US&gl=US&ceid=US:en"),
]

# ====================== FETCH LOGIC ======================
# ══════════════════════ SOURCE EXPANSION (NUZU 2.3, 7 Nov 2026) ══════════════════════
# About 75 more feeds, same Google News form as the lists above. Science and health
# outlets join TECH_SOURCES, which now feeds the Science, Tech & Health section.
_NZ_GN = "https://news.google.com/rss/search?q={q}+when:{d}&hl=en-US&gl=US&ceid=US:en"


def _nz_gn(name, q, days=1):
    return (name, _NZ_GN.format(q=q, d=f"{days}d"))


NZ_EXTRA_SOURCES = {
    "mideast": [
        _nz_gn("Al-Monitor", "site:al-monitor.com"), _nz_gn("L'Orient Today", "site:lorientlejour.com+OR+site:today.lorientlejour.com"),
        _nz_gn("Ahram Online", "site:english.ahram.org.eg"), _nz_gn("Rudaw", "site:rudaw.net"),
        _nz_gn("Hurriyet Daily News", "site:hurriyetdailynews.com"), _nz_gn("Jordan Times", "site:jordantimes.com", 2),
    ],
    "us": [
        _nz_gn("CNN Politics", "site:cnn.com+politics"), _nz_gn("Fox News Politics", "site:foxnews.com+politics"),
        _nz_gn("Punchbowl News", "site:punchbowl.news", 2), _nz_gn("Stateline", "site:stateline.org", 2),
        _nz_gn("Christian Science Monitor USA", "site:csmonitor.com+usa", 2),
    ],
    "sports": [
        _nz_gn("NFL.com", "site:nfl.com"), _nz_gn("NBA.com", "site:nba.com"), _nz_gn("MLB.com", "site:mlb.com"),
        _nz_gn("NHL.com", "site:nhl.com"), _nz_gn("Sporting News", "site:sportingnews.com"),
        _nz_gn("Tennis (ATP/WTA)", "site:atptour.com+OR+site:wtatennis.com+OR+site:tennis.com"),
        _nz_gn("Golf Channel", "site:golfchannel.com+OR+site:pgatour.com"), _nz_gn("Formula 1", "site:formula1.com"),
        _nz_gn("RugbyPass", "site:rugbypass.com"), _nz_gn("Olympics", "site:olympics.com", 2),
    ],
    "tech": [
        _nz_gn("Science News", "site:sciencenews.org", 2), _nz_gn("New Scientist", "site:newscientist.com"),
        _nz_gn("Science (AAAS)", "site:science.org+news", 2), _nz_gn("Nature News", "site:nature.com+news", 2),
        _nz_gn("NASA and Space", "nasa+OR+spacex+OR+%22space+station%22+OR+astronauts"),
        _nz_gn("Space.com", "site:space.com"), _nz_gn("Live Science", "site:livescience.com"),
        _nz_gn("Phys.org", "site:phys.org"), _nz_gn("Quanta Magazine", "site:quantamagazine.org", 3),
        _nz_gn("STAT News", "site:statnews.com"), _nz_gn("KFF Health News", "site:kffhealthnews.org", 2),
        _nz_gn("NPR Health and Science", "site:npr.org+health+OR+science"),
        _nz_gn("AP Health and Science", "associated+press+health+OR+science+OR+medical"),
        _nz_gn("Reuters Health", "reuters+health+OR+medical+OR+fda"),
        _nz_gn("NYT Science and Health", "site:nytimes.com+science+OR+health"),
        _nz_gn("Guardian Science", "site:theguardian.com+science"),
        _nz_gn("BBC Science and Health", "bbc+science+OR+health+OR+environment"),
        _nz_gn("MedPage Today", "site:medpagetoday.com"), _nz_gn("CNN Health", "site:cnn.com+health"),
        _nz_gn("Climate Science", "climate+change+study+OR+scientists"),
        _nz_gn("IEEE Spectrum", "site:spectrum.ieee.org", 2), _nz_gn("404 Media", "site:404media.co", 2),
        _nz_gn("Rest of World", "site:restofworld.org", 2),
    ],
    "culture": [
        _nz_gn("NPR Arts and Music", "site:npr.org+music+OR+arts+OR+movies"), _nz_gn("AV Club", "site:avclub.com"),
        _nz_gn("Consequence", "site:consequence.net"), _nz_gn("Stereogum", "site:stereogum.com"),
        _nz_gn("Playbill", "site:playbill.com", 2), _nz_gn("Artnet News", "site:news.artnet.com", 2),
        _nz_gn("ARTnews", "site:artnews.com", 2), _nz_gn("Publishers Weekly", "site:publishersweekly.com", 2),
        _nz_gn("Smithsonian Magazine", "site:smithsonianmag.com", 2),
    ],
    "business": [
        _nz_gn("CNN Business", "site:cnn.com+business"), _nz_gn("Fox Business", "site:foxbusiness.com"),
        _nz_gn("Axios Markets", "site:axios.com+markets+OR+economy"), _nz_gn("Quartz", "site:qz.com"),
        _nz_gn("Yahoo Finance", "site:finance.yahoo.com+news"), _nz_gn("Financial Post", "site:financialpost.com"),
        _nz_gn("Automotive News", "site:autonews.com"), _nz_gn("Retail Dive", "site:retaildive.com", 2),
        _nz_gn("American Banker", "site:americanbanker.com", 2),
    ],
    "world": [
        _nz_gn("CBC News World", "site:cbc.ca+news"), _nz_gn("Globe and Mail", "site:theglobeandmail.com"),
        _nz_gn("ABC News Australia", "site:abc.net.au+news"), _nz_gn("RNZ", "site:rnz.co.nz"),
        _nz_gn("CNA", "site:channelnewsasia.com"), _nz_gn("Yonhap", "site:en.yna.co.kr"),
        _nz_gn("Dawn", "site:dawn.com"), _nz_gn("Kyiv Independent", "site:kyivindependent.com"),
        _nz_gn("Meduza", "site:meduza.io/en", 2), _nz_gn("Africanews", "site:africanews.com"),
        _nz_gn("Daily Maverick", "site:dailymaverick.co.za"), _nz_gn("Premium Times Nigeria", "site:premiumtimesng.com"),
        _nz_gn("El Pais English", "site:english.elpais.com", 2), _nz_gn("Mexico News Daily", "site:mexiconewsdaily.com", 2),
        _nz_gn("MercoPress", "site:en.mercopress.com", 2),
    ],
}
for _nz_sec, _nz_list in (("mideast", MIDDLE_EAST_SOURCES), ("us", US_POLITICS_SOURCES),
                          ("sports", SPORTS_SOURCES), ("tech", TECH_SOURCES), ("culture", CULTURE_SOURCES),
                          ("business", BUSINESS_SOURCES), ("world", WORLD_SOURCES)):
    _nz_have = {u for _n, u in _nz_list}
    _nz_list.extend(x for x in NZ_EXTRA_SOURCES[_nz_sec] if x[1] not in _nz_have)

# ══════════════════════ NUZU 2.4 (ORDER-701 B4): DIRECT LINKS ══════════════════════
# The outlets' own RSS feeds, so their headlines open the article itself; Google News stays
# as the fallback. Every feed below passed a live probe on 21 Nov 2026 (at least 5 entries,
# direct article links, newest under 48 h) - NUZU test tools\nz24_feedprobe.py.
import threading as _nz_threading
import urllib.parse as _nz_urlparse
import time as _nz_time
_NZ_T0 = _nz_time.time()
NZ_DIRECT_FEEDS = {
    'business': [
        ('BBC News', 'https://feeds.bbci.co.uk/news/business/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1006/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/business/rss'),
        ('DW', 'https://rss.dw.com/rdf/rss-en-bus'),
        ('France 24', 'https://www.france24.com/en/business/rss'),
        ('France 24', 'https://www.france24.com/en/business-tech/rss'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-business'),
        ('ABC News (Australia)', 'https://www.abc.net.au/news/feed/51892/rss.xml'),
        ('Sky News', 'https://feeds.skynews.com/feeds/rss/business.xml'),
        ('PBS NewsHour', 'https://www.pbs.org/newshour/feeds/rss/economy'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/moneywatch'),
        ('ABC News', 'https://abcnews.go.com/abcnews/moneyheadlines'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/Business.xml'),
        ('Washington Post', 'https://feeds.washingtonpost.com/rss/business'),
        ('CNBC', 'https://www.cnbc.com/id/10001147/device/rss/rss.html'),
        ('CNBC', 'https://www.cnbc.com/id/100003114/device/rss/rss.html'),
        ('MarketWatch', 'https://feeds.content.dowjones.io/public/rss/mw_topstories'),
        ('Fortune', 'https://fortune.com/feed/'),
        ('Business Insider', 'https://feeds.businessinsider.com/custom/all'),
        ('Fast Company', 'https://www.fastcompany.com/latest/rss'),
        ('The Economist', 'https://www.economist.com/finance-and-economics/rss.xml'),
    ],
    'culture': [
        ('BBC News', 'https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1008/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1039/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/culture/rss'),
        ('The Guardian', 'https://www.theguardian.com/music/rss'),
        ('The Guardian', 'https://www.theguardian.com/film/rss'),
        ('DW', 'https://rss.dw.com/rdf/rss-en-cul'),
        ('France 24', 'https://www.france24.com/en/culture/rss'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-arts'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/entertainment'),
        ('ABC News', 'https://abcnews.go.com/abcnews/entertainmentheadlines'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/Arts.xml'),
        ('Variety', 'https://variety.com/feed/'),
        ('The Hollywood Reporter', 'https://www.hollywoodreporter.com/feed/'),
        ('Rolling Stone', 'https://www.rollingstone.com/feed/'),
        ('Billboard', 'https://www.billboard.com/feed/'),
        ('Pitchfork', 'https://pitchfork.com/rss/news/'),
        ('Deadline', 'https://deadline.com/feed/'),
        ('Stereogum', 'https://www.stereogum.com/feed/'),
        ('Consequence', 'https://consequence.net/feed/'),
        ('IndieWire', 'https://www.indiewire.com/feed/'),
        ('NME', 'https://www.nme.com/feed'),
        ('Vanity Fair', 'https://www.vanityfair.com/feed/rss'),
        ('Polygon', 'https://www.polygon.com/rss/index.xml'),
    ],
    'mideast': [
        ('BBC News', 'https://feeds.bbci.co.uk/news/world/middle_east/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/world/middleeast/rss'),
        ('Al Jazeera', 'https://www.aljazeera.com/xml/rss/all.xml'),
        ('DW', 'https://rss.dw.com/rdf/rss-en-all'),
        ('France 24', 'https://www.france24.com/en/middle-east/rss'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/MiddleEast.xml'),
        ('Times of Israel', 'https://www.timesofisrael.com/feed/'),
        ('Arab News', 'https://www.arabnews.com/rss.xml'),
        ('Al-Monitor', 'https://www.al-monitor.com/rss'),
        ('Middle East Eye', 'https://www.middleeasteye.net/rss'),
        ('Asharq Al-Awsat', 'https://english.aawsat.com/feed'),
        ('The National', 'https://www.thenationalnews.com/arc/outboundfeeds/rss/?outputType=xml'),
        ('NPR', 'https://feeds.npr.org/1009/rss.xml'),
    ],
    'sports': [
        ('BBC Sport', 'https://feeds.bbci.co.uk/sport/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/sport/rss'),
        ('France 24', 'https://www.france24.com/en/sport/rss'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-sports'),
        ('ABC News', 'https://abcnews.go.com/abcnews/sportsheadlines'),
        ('ESPN', 'https://www.espn.com/espn/rss/news'),
        ('CBS Sports', 'https://www.cbssports.com/rss/headlines/'),
        ('Yahoo Sports', 'https://sports.yahoo.com/rss/'),
        ('Sky Sports', 'https://www.skysports.com/rss/12040'),
        ('Washington Post', 'https://feeds.washingtonpost.com/rss/sports'),
        ('NPR', 'https://feeds.npr.org/1055/rss.xml'),
        ('Fox Sports', 'https://api.foxsports.com/v2/content/optimized-rss?partnerKey=MB0Wehpmuj2lUhuRhQaafhBjAJqaPU244mlTDK1i&size=30'),
    ],
    'tech': [
        ('BBC News', 'https://feeds.bbci.co.uk/news/technology/rss.xml'),
        ('BBC News', 'https://feeds.bbci.co.uk/news/science_and_environment/rss.xml'),
        ('BBC News', 'https://feeds.bbci.co.uk/news/health/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1007/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1128/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1019/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/technology/rss'),
        ('The Guardian', 'https://www.theguardian.com/science/rss'),
        ('The Guardian', 'https://www.theguardian.com/society/health/rss'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-technology'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-health'),
        ('ABC News (Australia)', 'https://www.abc.net.au/news/feed/2942460/rss.xml'),
        ('Sky News', 'https://feeds.skynews.com/feeds/rss/technology.xml'),
        ('PBS NewsHour', 'https://www.pbs.org/newshour/feeds/rss/health'),
        ('PBS NewsHour', 'https://www.pbs.org/newshour/feeds/rss/science'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/technology'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/health'),
        ('ABC News', 'https://abcnews.go.com/abcnews/technologyheadlines'),
        ('ABC News', 'https://abcnews.go.com/abcnews/healthheadlines'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/Science.xml'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/Health.xml'),
        ('CNBC', 'https://www.cnbc.com/id/19854910/device/rss/rss.html'),
        ('The Verge', 'https://www.theverge.com/rss/index.xml'),
        ('Ars Technica', 'https://feeds.arstechnica.com/arstechnica/index'),
        ('Wired', 'https://www.wired.com/feed/rss'),
        ('Engadget', 'https://www.engadget.com/rss.xml'),
        ('Science News', 'https://www.sciencenews.org/feed'),
        ('New Scientist', 'https://www.newscientist.com/feed/home/'),
        ('Space.com', 'https://www.space.com/feeds/all'),
        ('STAT News', 'https://www.statnews.com/feed/'),
        ('Live Science', 'https://www.livescience.com/feeds/all'),
        ('Phys.org', 'https://phys.org/rss-feed/'),
        ('NASA', 'https://www.nasa.gov/news-release/feed/'),
        ('ZDNET', 'https://www.zdnet.com/news/rss.xml'),
        ("Tom's Hardware", 'https://www.tomshardware.com/feeds/all'),
        ('The Register', 'https://www.theregister.com/headlines.atom'),
    ],
    'us': [
        ('BBC News', 'https://feeds.bbci.co.uk/news/world/us_and_canada/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1014/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1003/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/us-news/rss'),
        ('France 24', 'https://www.france24.com/en/americas/rss'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-topstories'),
        ('Sky News', 'https://feeds.skynews.com/feeds/rss/us.xml'),
        ('PBS NewsHour', 'https://www.pbs.org/newshour/feeds/rss/headlines'),
        ('PBS NewsHour', 'https://www.pbs.org/newshour/feeds/rss/politics'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/main'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/politics'),
        ('NBC News', 'https://feeds.nbcnews.com/nbcnews/public/news'),
        ('NBC News', 'https://feeds.nbcnews.com/nbcnews/public/politics'),
        ('ABC News', 'https://abcnews.go.com/abcnews/topstories'),
        ('ABC News', 'https://abcnews.go.com/abcnews/politicsheadlines'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/US.xml'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml'),
        ('Washington Post', 'https://feeds.washingtonpost.com/rss/politics'),
        ('Politico', 'https://rss.politico.com/politics-news.xml'),
        ('The Hill', 'https://thehill.com/news/feed/'),
        ('Los Angeles Times', 'https://www.latimes.com/nation/rss2.0.xml'),
        ('Axios', 'https://api.axios.com/feed/'),
        ('The Atlantic', 'https://www.theatlantic.com/feed/channel/politics/'),
        ('Fox News', 'https://moxie.foxnews.com/google-publisher/us.xml'),
    ],
    'world': [
        ('BBC News', 'https://feeds.bbci.co.uk/news/world/rss.xml'),
        ('BBC News', 'https://feeds.bbci.co.uk/news/world/europe/rss.xml'),
        ('BBC News', 'https://feeds.bbci.co.uk/news/world/asia/rss.xml'),
        ('NPR', 'https://feeds.npr.org/1004/rss.xml'),
        ('The Guardian', 'https://www.theguardian.com/world/rss'),
        ('Al Jazeera', 'https://www.aljazeera.com/xml/rss/all.xml'),
        ('DW', 'https://rss.dw.com/rdf/rss-en-world'),
        ('France 24', 'https://www.france24.com/en/rss'),
        ('France 24', 'https://www.france24.com/en/europe/rss'),
        ('France 24', 'https://www.france24.com/en/asia-pacific/rss'),
        ('France 24', 'https://www.france24.com/en/africa/rss'),
        ('CBC News', 'https://www.cbc.ca/webfeed/rss/rss-world'),
        ('ABC News (Australia)', 'https://www.abc.net.au/news/feed/51120/rss.xml'),
        ('Sky News', 'https://feeds.skynews.com/feeds/rss/world.xml'),
        ('PBS NewsHour', 'https://www.pbs.org/newshour/feeds/rss/world'),
        ('CBS News', 'https://www.cbsnews.com/latest/rss/world'),
        ('NBC News', 'https://feeds.nbcnews.com/nbcnews/public/world'),
        ('ABC News', 'https://abcnews.go.com/abcnews/internationalheadlines'),
        ('New York Times', 'https://rss.nytimes.com/services/xml/rss/nyt/World.xml'),
        ('Washington Post', 'https://feeds.washingtonpost.com/rss/world'),
        ('CNBC', 'https://www.cnbc.com/id/100727362/device/rss/rss.html'),
        ('Euronews', 'https://www.euronews.com/rss'),
        ('The Japan Times', 'https://www.japantimes.co.jp/feed/'),
        ('South China Morning Post', 'https://www.scmp.com/rss/91/feed'),
        ('CNA', 'https://www.channelnewsasia.com/rssfeeds/8395986'),
        ('The Hindu', 'https://www.thehindu.com/news/international/feeder/default.rss'),
        ('The Kyiv Independent', 'https://kyivindependent.com/news-archive/rss/'),
        ('Africanews', 'https://www.africanews.com/feed/rss'),
        ('The Globe and Mail', 'https://www.theglobeandmail.com/arc/outboundfeeds/rss/category/world/'),
        ('UN News', 'https://news.un.org/feed/subscribe/en/news/all/rss.xml'),
        ('RFI', 'https://www.rfi.fr/en/rss'),
        ('The Irish Times', 'https://www.irishtimes.com/arc/outboundfeeds/feed-world/?outputType=xml'),
        ('Times of India', 'https://timesofindia.indiatimes.com/rssfeeds/296589292.cms'),
    ],
}
NZ_DIRECT_CAP = 5            # at most 5 matched items from one direct feed (a Google feed: 8)
_NZ_DIRECT_URLS = set()
for _nz_sec, _nz_list in (("mideast", MIDDLE_EAST_SOURCES), ("us", US_POLITICS_SOURCES),
                          ("sports", SPORTS_SOURCES), ("tech", TECH_SOURCES), ("culture", CULTURE_SOURCES),
                          ("business", BUSINESS_SOURCES), ("world", WORLD_SOURCES)):
    _nz_have = {u for _n, u in _nz_list}
    for _nz_name, _nz_url in NZ_DIRECT_FEEDS.get(_nz_sec, []):
        _NZ_DIRECT_URLS.add(_nz_url)
        if _nz_url not in _nz_have:
            _nz_list.append((_nz_name, _nz_url))
            _nz_have.add(_nz_url)
_NZ_DIRECT_LOCK = _nz_threading.Lock()
_NZ_DIRECT_INDEX = {}    # site label -> [(lowercased title, token set, article link, summary)]
_NZ_GN_PUBLISHER = {}    # Google News link -> the publisher's home page (entry.source.href)
_NZ_FEED_LOG = {}        # feed url -> (status, feed name); status: ok / empty / failed / skipped
_NZ_SUFFIX2 = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "org.nz",
               "co.jp", "co.za", "com.br", "co.in", "com.sg", "com.hk", "co.kr", "com.mx", "com.tr",
               "com.ar", "com.cn", "com.pk", "com.ng", "co.il", "com.my", "com.ph", "com.eg", "com.sa",
               "co.ke", "com.tw", "com.vn", "co.th", "com.co", "com.pe", "com.ua"}
_NZ_TOK_STOP = {"the", "and", "for", "with", "from", "that", "this", "after", "over", "into", "about",
                "says", "said", "will", "has", "have", "are", "was", "were", "its", "not", "but", "new"}


def _nz_site_label(url):
    """'https://www.bbc.co.uk/news/x' -> 'bbc', 'abc.net.au' -> 'abc'; '' when unknown."""
    try:
        u = url if "://" in url else "https://" + url
        host = (_nz_urlparse.urlsplit(u).hostname or "").lower()
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in _NZ_SUFFIX2:
        return parts[-3]
    if len(parts) >= 2:
        return parts[-2]
    return host


def _nz_tok(s):
    return set(w for w in re.findall(r"[a-z0-9]{3,}", (s or "").lower()) if w not in _NZ_TOK_STOP)


def _nz_plain(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"&[a-zA-Z]+;|&#\d+;", " ", s)
    s = " ".join(s.split())
    return (s[:200].rstrip() + "…") if len(s) > 200 else s


def _nz_index_direct(entries):
    """Every entry of a direct feed, matched or not, so a Google item can find its own link."""
    rows = []
    for e in entries:
        try:
            t = (e.get("title") or "").strip()
            l = e.get("link") or ""
            if not t or not l.startswith("http"):
                continue
            n = t.lower()
            rows.append((_nz_site_label(l), n, _nz_tok(n), l,
                         _nz_plain(e.get("summary", "") or e.get("description", "") or "")))
        except Exception:
            continue
    with _NZ_DIRECT_LOCK:
        for lab, n, tk, l, s in rows:
            if lab:
                _NZ_DIRECT_INDEX.setdefault(lab, []).append((n, tk, l, s))


def _nz_upgrade_links():
    """A Google News item whose publisher has a direct feed gets the direct link when the same
    headline is in that feed (same words, or 75% of the words with 5 or more); then the same
    link twice in one section is shown once."""
    upgraded = 0
    for _sec in list(_section_results.keys()):
        out, seen = [], set()
        for it in _section_results[_sec]:
            ts, title, source, link = it
            if "news.google.com" in link:
                href = _NZ_GN_PUBLISHER.get(link, "")
                label = _nz_site_label(href) if href else ""
                if not label:
                    try:
                        dom = get_source_domain(source)
                    except Exception:
                        dom = ""
                    label = _nz_site_label(dom) if dom else ""
                cands = _NZ_DIRECT_INDEX.get(label) if label else None
                if cands:
                    nt = normalize_title(title)
                    tt = _nz_tok(nt)
                    hit = None
                    for dn, dt, dl, ds in cands:
                        if dn == nt or (len(tt) >= 5 and len(dt) >= 5 and len(tt & dt) >= 0.75 * len(tt | dt)):
                            hit = (dl, ds)
                            break
                    if hit:
                        new_link = add_utm(hit[0])
                        if new_link not in _ARTICLE_SUMMARIES:
                            summ = _ARTICLE_SUMMARIES.get(link, "") or hit[1]
                            if summ:
                                _ARTICLE_SUMMARIES[new_link] = summ
                        it = (ts, title, source, new_link)
                        upgraded += 1
            if it[3] in seen:
                continue
            seen.add(it[3])
            out.append(it)
        _section_results[_sec] = out
    total = sum(len(v) for v in _section_results.values())
    direct = sum(1 for v in _section_results.values() for it in v if "news.google.com" not in it[3])
    print("  direct links: " + str(upgraded) + " Google items upgraded; " + str(direct) + " of "
          + str(total) + " items open the outlet directly")

def normalize_title(title):
    """Strip source suffix and lowercase — used for exact-match dedup."""
    if " - " in title:
        title = title.rsplit(" - ", 1)[0]
    return title.strip().lower()

# Common stop-words to ignore when fingerprinting headlines
_STOP_WORDS = {
    "a","an","the","and","or","but","in","on","at","to","for","of","with","by",
    "from","as","is","was","are","were","be","been","have","has","had","do","does",
    "did","will","would","could","should","may","might","its","it","this","that",
    "says","said","after","over","into","about","up","out","than","then","new",
    "just","more","also","amid","not","his","her","their","our","us","we","he",
    "she","they","them","him","who","what","when","where","why","how","report",
    "reports","sources","according",
}

def _title_fingerprint(title):
    """
    Return a frozenset of meaningful words (4+ chars, not stop-words) from a
    normalized title.  Two headlines with 5+ shared fingerprint tokens are
    treated as near-duplicates and the older one is dropped.
    """
    base = normalize_title(title)
    words = re.findall(r'[a-z]{4,}', base)
    return frozenset(w for w in words if w not in _STOP_WORDS)

def _resolve_entry_source(entry, fallback_name):
    """
    Determine the TRUE publisher of a Google News RSS entry.
    Google News aggregates from many publishers, and its RSS entries include
    a <source> element naming the actual outlet. feedparser exposes this as
    entry.source.title (and sometimes entry.source.href).
    If that's missing, fall back to parsing the " - Publisher" suffix that
    Google News appends to every headline. Final fallback is the feed name
    we queried with (fallback_name).

    Returns (source_name, source_href) where source_href may be '' if unknown.
    The href is the publisher's canonical homepage URL — useful for auto-learning
    the domain without guessing.
    """
    source_href = ''
    try:
        src_obj = entry.get('source')
        if src_obj:
            title = None
            href  = None
            if hasattr(src_obj, 'get'):
                title = src_obj.get('title') or src_obj.get('value')
                href  = src_obj.get('href')  or src_obj.get('url') or ''
            elif hasattr(src_obj, 'title'):
                title = src_obj.title
                href  = getattr(src_obj, 'href', '') or ''
            if href and isinstance(href, str):
                source_href = href.strip()
            if title and isinstance(title, str) and len(title.strip()) >= 2:
                return title.strip(), source_href
    except Exception:
        pass
    # Fallback: parse " - Publisher" suffix from title (max 5 words)
    raw_title = entry.get('title', '') or ''
    if ' - ' in raw_title:
        suffix = raw_title.rsplit(' - ', 1)[1].strip()
        if 0 < len(suffix.split()) <= 5:
            return suffix, source_href
    return fallback_name, source_href

# Global cache: maps article URL → plain-text summary snippet (1-2 sentences)
# populated by _fetch_one_source, consumed by render_clusters.
# Zero API cost — raw data from the RSS <description>/<summary> field.
_ARTICLE_SUMMARIES = {}

# Circuit-breaker state loaded at module level. Tracks consecutive failures
# per feed URL so repeatedly-broken feeds get skipped rather than wasting
# time on every run.
_feed_health = {}
try:
    import json as _jsonfh
    if os.path.exists(FEED_HEALTH_FILE):
        with open(FEED_HEALTH_FILE, 'r', encoding='utf-8') as _fhf:
            _feed_health = _jsonfh.load(_fhf)
            if not isinstance(_feed_health, dict):
                _feed_health = {}
except Exception:
    _feed_health = {}

# Load yesterday's top clusters per section (if file exists). Used by
# section_block to render "Biggest Stories — Yesterday" in empty sidebar
# space when Recent Headlines is shorter than Breaking.
_YESTERDAY_TOP = {}
try:
    import json as _jsonytl
    if os.path.exists(YESTERDAY_FILE):
        with open(YESTERDAY_FILE, 'r', encoding='utf-8') as _ytlf:
            _state = _jsonytl.load(_ytlf)
            if isinstance(_state, dict):
                _YESTERDAY_TOP = _state.get("yesterday_top_by_section", {}) or {}
                _YESTERDAY_TOP = _nz_clean_top(_YESTERDAY_TOP)   # NUZU 2.5 (G1): saved by an older build
                print(f"Loaded yesterday's top stories for {len(_YESTERDAY_TOP)} sections")
except Exception as _e_ytl:
    print(f"Note: could not load yesterday_top.json ({_e_ytl})")
    _YESTERDAY_TOP = {}

_CIRCUIT_BREAKER_THRESHOLD = 5   # skip a feed after 5 consecutive failures
_CIRCUIT_BREAKER_COOLDOWN  = 3600  # retry a skipped feed after 1 hour

def _should_skip_feed(url):
    """Circuit breaker: skip a feed if it's failed too many times recently."""
    state = _feed_health.get(url)
    if not state:
        return False
    fails = state.get('fails', 0)
    last_fail = state.get('last_fail', 0)
    if fails >= _CIRCUIT_BREAKER_THRESHOLD:
        # Stay skipped for 1 hour after the Nth failure, then retry once
        if (time.time() - last_fail) < _CIRCUIT_BREAKER_COOLDOWN:
            return True
    return False

def _record_feed_success(url):
    if url in _feed_health:
        _feed_health[url] = {'fails': 0, 'last_fail': 0}

def _record_feed_failure(url):
    state = _feed_health.get(url) or {'fails': 0, 'last_fail': 0}
    state['fails'] = state.get('fails', 0) + 1
    state['last_fail'] = int(time.time())
    _feed_health[url] = state

def _fetch_one_source(source_name, url, pattern, block_pat, is_sports_excluded):
    results = []
    seen_local = set()
    count = 0
    _nz_direct = url in _NZ_DIRECT_URLS          # NUZU 2.4 (B4): an outlet's own feed
    _nz_cap = NZ_DIRECT_CAP if _nz_direct else 8
    if _should_skip_feed(url):
        print(f"  {source_name} - SKIPPED (circuit-breaker tripped)")
        _NZ_FEED_LOG[url] = ("skipped", source_name)
        return results
    last_err = None
    # Exponential backoff: 1s, 3s, 9s
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=15) as response:
                feed = feedparser.parse(response.read().decode('utf-8', errors='ignore'))
            if feed.bozo:
                last_err = f"bozo={feed.get('bozo_exception', 'parse error')}"
                break
            print(f"  {source_name} - {len(feed.entries)} entries")
            _NZ_FEED_LOG[url] = ("ok" if feed.entries else "empty", source_name)
            if _nz_direct:
                _nz_index_direct(feed.entries)
            if len(feed.entries) == 0:
                # Zero-entry warning — Google News may have rate-limited or
                # changed format. Don't mark as failure (valid RSS, just empty).
                print(f"  WARNING: {source_name} returned zero entries")
            for entry in feed.entries:
                if count >= _nz_cap:  # raised from 5 — captures more stories on busy news days (direct feeds: 5)
                    break
                raw_title = entry.title.strip()
                norm_title = normalize_title(raw_title)
                raw_link = entry.get('link', '#')
                link = add_utm(raw_link)
                if norm_title in seen_local:
                    continue
                title_lower = raw_title.lower()
                if len(raw_title.split()) <= 3:
                    continue
                if block_pat and block_pat.search(title_lower):
                    continue
                if _JOB_PATTERN.search(title_lower):
                    continue
                if _is_junk_title(raw_title):
                    continue
                if is_sports_excluded and title_matches_keywords(title_lower, SPORTS_PATTERN):
                    continue
                if is_sports_excluded and _is_sports_city_team(title_lower):
                    if title_matches_keywords(title_lower, SPORTS_PATTERN):
                        continue
                if title_matches_keywords(title_lower, pattern):
                    ts_struct = entry.get('published_parsed') or entry.get('updated_parsed')
                    ts = calendar.timegm(ts_struct) if ts_struct else time.time()
                    # Use TRUE publisher from entry.source rather than the
                    # feed label — prevents every Google News result being
                    # attributed to the query term (e.g. "Deutsche Welle"
                    # when the article is actually from Reuters via DW feed).
                    if _nz_direct:                   # NUZU 2.4: the configured outlet, never a " - " tail
                        true_source, _src_href = source_name, ''
                    else:
                        true_source, _src_href = _resolve_entry_source(entry, source_name)
                        if _src_href:
                            _NZ_GN_PUBLISHER[link] = _src_href
                    _nz_why = why_promo(raw_title, true_source)
                    if not _nz_why:                  # NUZU 2.5 (G1): not an article, or no headline
                        _nz_why = why_not_article(raw_title, true_source, raw_link, _src_href)
                    if _nz_why:                      # advertising / non-news: never shown
                        _NZ_PROMO_LOG[_nz_why] = _NZ_PROMO_LOG.get(_nz_why, 0) + 1
                        _nz_junk_note(_nz_why, raw_title)
                        continue
                    # ── Auto-domain learning ──────────────────────────────────
                    # Google News entries carry entry.source.href — the publisher's
                    # canonical homepage URL. When SOURCE_DOMAIN_MAP has no mapping
                    # for this source name, extract the domain from the href and
                    # register it so the icon pipeline can fetch a real logo.
                    if _src_href and not get_source_domain(true_source):
                        _auto_register_domain(true_source, _src_href)
                    elif not get_source_domain(true_source) and raw_link and raw_link.startswith('http'):
                        # Secondary fallback: extract domain from the article URL
                        _auto_register_domain(true_source, raw_link)
                    # Extract plain-text summary (lede/blurb) from RSS field.
                    # Trim to ~2 sentences / 200 chars; stored globally for render.
                    _raw_sum = entry.get('summary', '') or entry.get('description', '') or ''
                    _raw_sum = re.sub(r'<[^>]+>', ' ', _raw_sum).strip()
                    _raw_sum = re.sub(r'&[a-zA-Z]+;|&#\d+;', ' ', _raw_sum)
                    _raw_sum = ' '.join(_raw_sum.split())
                    # Remove any trailing source attribution that mirrors the title
                    if ' - ' in _raw_sum:
                        _parts = _raw_sum.rsplit(' - ', 1)
                        if len(_parts[1].split()) <= 4:
                            _raw_sum = _parts[0].strip()
                    # Word-overlap check: discard if summary is essentially the title.
                    # Immune to quote style, entity encoding, and minor punctuation diffs.
                    def _word_overlap(a, b):
                        wa = set(re.sub(r'[^a-z0-9 ]', '', a.lower()).split())
                        wb = set(re.sub(r'[^a-z0-9 ]', '', b.lower()).split())
                        if not wa or not wb:
                            return 0.0
                        return len(wa & wb) / max(len(wa), len(wb))
                    if _word_overlap(_raw_sum, raw_title) >= 0.75:
                        _raw_sum = ''
                    # Fallback: try entry.content (Atom / full-body feeds).
                    if not _raw_sum:
                        _content_blocks = entry.get('content', [])
                        if _content_blocks:
                            _cb_val = _content_blocks[0].get('value', '') or ''
                            _cb_text = re.sub(r'<[^>]+>', ' ', _cb_val).strip()
                            _cb_text = re.sub(r'&[a-zA-Z]+;|&#\d+;', ' ', _cb_text)
                            _cb_text = ' '.join(_cb_text.split())
                            if _cb_text and _word_overlap(_cb_text, raw_title) < 0.75:
                                _raw_sum = _cb_text
                    if len(_raw_sum) > 200:
                        _cut = _raw_sum[:220].rfind('. ')
                        _raw_sum = (_raw_sum[:_cut+1].strip() if _cut > 80
                                    else _raw_sum[:200].strip() + '\u2026')
                    if _raw_sum:
                        _ARTICLE_SUMMARIES[link] = _raw_sum
                    # NUZU 2.4: a direct title carries its outlet as the tail, so
                    # strip_source_from_title only ever strips the outlet's name.
                    results.append((ts, (raw_title + " - " + source_name) if _nz_direct else raw_title, true_source, link))
                    seen_local.add(norm_title)
                    count += 1
            _record_feed_success(url)
            return results
        except Exception as e:
            last_err = str(e)
            if attempt < 2:
                time.sleep([1, 3, 9][attempt])
    _record_feed_failure(url)
    _NZ_FEED_LOG[url] = ("failed", source_name)
    if last_err:
        print(f"  {source_name} - fetch FAILED: {last_err[:120]}")
    return results

def fetch_section(sources, keywords, pattern, blocklist, section_name="",
                  block_pat=None, max_workers=30):
    _sports_excluded_sections = {"us", "world", "culture", "business"}
    is_sports_excluded = section_name.lower() in _sports_excluded_sections
    seen_urls = set()
    unique_sources = []
    for name, url in sources:
        if url not in seen_urls:
            seen_urls.add(url)
            unique_sources.append((name, url))
    all_results = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_fetch_one_source, name, url, pattern, block_pat, is_sports_excluded): name
            for name, url in unique_sources
        }
        for future in as_completed(futures):
            try:
                all_results.extend(future.result())
            except Exception:
                pass
    seen_title = set()
    seen_fingerprints = []   # list of frozensets for near-duplicate detection
    matches = []
    all_results.sort(reverse=True, key=lambda x: x[0])
    for item in all_results:
        norm = normalize_title(item[1])
        if norm in seen_title:
            continue
        # Near-duplicate check: skip if 5+ meaningful tokens overlap with any kept headline
        fp = _title_fingerprint(item[1])
        if len(fp) >= 4:  # only compare headlines with enough tokens to be meaningful
            if any(len(fp & kept) >= 5 for kept in seen_fingerprints):
                continue
        seen_title.add(norm)
        seen_fingerprints.append(fp)
        matches.append(item)
    matches.sort(reverse=True, key=lambda x: x[0])
    return matches

# ====================== FETCH ALL ======================
print("Fetching all sections in parallel...")

# ══════════════════════ TRENDING PHRASE ENGINE (NUZU 2.0) ══════════════════════
# Self-cleaning, FAIL-SAFE relevance booster. Harvests what the trusted US press
# is leading with RIGHT NOW (Google News curated topic feeds + AP/Reuters wire),
# extracts cross-validated entity phrases, decays stale ones over days, and folds
# the live set back into each section's search queries + keyword matcher. Nobody
# ever has to hand-edit keyword lists to keep pace with the news cycle again.
#
# HARD RULE: every entry point is wrapped so ANY failure (network, parse, disk)
# leaves the static source/keyword config byte-for-byte unchanged. Pure upside —
# it can never break a build. See MASTER_DIRECTIVE.md for the tuning knobs.
import json as _json
import urllib.parse as _urlparse
from collections import Counter as _Counter

TRENDING_TERMS_FILE   = os.path.join(CURRENT_DIR, "trending_terms.json")
TREND_REFRESH_SECONDS = 15 * 60          # re-harvest at most this often (throttle)
TREND_MIN_FREQ        = 2                # phrase must appear in >=2 headlines
TREND_MAX_AGE_SECONDS = 3 * 24 * 3600    # forget a phrase unseen for 3 days
TREND_SCORE_CAP       = 12               # popularity score ceiling
TREND_PER_SECTION     = 8                # top-N phrases kept per section
TREND_QUERY_TERMS     = 6                # phrases folded into each trending feed

# Google News curated feeds map cleanly onto NUZU's sections. "*" = AP/Reuters
# wire, attributed to whichever section's keyword pattern the phrase matches.
TRENDING_SEED_FEEDS = [
    ("us",       "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-US&gl=US&ceid=US:en"),
    ("world",    "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en"),
    ("business", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-US&gl=US&ceid=US:en"),
    ("tech",     "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en"),
    ("culture",  "https://news.google.com/rss/headlines/section/topic/ENTERTAINMENT?hl=en-US&gl=US&ceid=US:en"),
    ("sports",   "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-US&gl=US&ceid=US:en"),
    ("mideast",  "https://news.google.com/rss/search?q=middle+east+OR+iran+OR+israel+OR+gaza+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("*",        "https://news.google.com/rss/search?q=when:1d%20(site:apnews.com%20OR%20site:reuters.com)&hl=en-US&gl=US&ceid=US:en"),
]

_TREND_STOP = {
    "the","a","an","and","or","of","for","in","on","to","at","by","with","from","as","is","are","be","was","were",
    "new","says","say","said","report","reports","update","updates","live","video","watch","photos","photo","reveals",
    "breaking","news","latest","first","how","why","what","when","where","who","top","best","amid","will","can",
    "after","before","over","under","into","out","up","down","off","week","day","today","year","years","time",
    "us","u.s.","usa","america","american","world","biz","opinion","analysis","exclusive","review","special","full",
    "monday","tuesday","wednesday","thursday","friday","saturday","sunday","this","that","these","those","his","her",
    "january","february","march","april","may","june","july","august","september","october","november","december",
    "mr","ms","mrs","dr","st","inc","llc","ltd","co","corp","reuters","ap","bloomberg","cnn","bbc","cnbc","npr","fox",
    "getty","associated","press","times","post","journal","herald","guardian","axios","politico","forbes","cbs","abc",
    "here","there","more","most","other","another","could","would","should","may","might","two","three","one","five",
    "nbc","wsj","nyt","list","poll","quiz","recap","explainer","factbox","live","watch","full","opinion","editorial",
}
_TREND_CONNECTORS = {"of","the","and","for","in","on","de","von","al","el","da","du","le","la","&","vs","v","to","with"}
_TREND_CAP_RUN  = re.compile(r"\b([A-Z][A-Za-z0-9.&'\u2019\-]*(?:\s+(?:of|the|and|for|in|on|de|von|al|el|da|du|le|la|&)?\s*[A-Z][A-Za-z0-9.&'\u2019\-]*){1,3})\b")
_TREND_DISTINCT = re.compile(r"\b([A-Z]{2,6}|[A-Z][a-z]+[A-Z][A-Za-z]+|[A-Za-z]*\d[A-Za-z0-9\-]*|[A-Z][a-z]{3,}\d+)\b")

def _trend_norm(p):
    return re.sub(r"\s+", " ", p).strip().lower()

def _trend_clean_words(raw):
    words = raw.split()
    while words and words[-1].lower() in _TREND_CONNECTORS: words.pop()
    while words and words[0].lower() in _TREND_CONNECTORS: words.pop(0)
    return words

def _extract_trending(titles):
    c = _Counter()
    for t in titles:
        try:
            import html as _th_html
            t = _th_html.unescape(t or "")
            t = re.sub(r"\s+[-\u2013\u2014]\s+[^-\u2013\u2014]{2,40}$", "", t).strip()
            seen_here = set()
            def _emit(phrase):
                phrase = _trend_norm(phrase)
                toks = phrase.split()
                if not toks: return
                if all(w in _TREND_STOP for w in toks): return
                if len(phrase) < 4 or len(phrase) > 48: return
                if phrase in seen_here: return
                seen_here.add(phrase); c[phrase] += 1
            for m in _TREND_CAP_RUN.finditer(t):
                words = _trend_clean_words(m.group(1))
                if len(words) >= 2:
                    _emit(" ".join(words))
                    _emit(" ".join(words[:2]))
                    if len(words) >= 3: _emit(" ".join(words[-2:]))
                    chunk = []
                    for w in words:
                        if w.lower() in _TREND_CONNECTORS:
                            if len(chunk) >= 2: _emit(" ".join(chunk))
                            chunk = []
                        else: chunk.append(w)
                    if len(chunk) >= 2: _emit(" ".join(chunk))
            for m in _TREND_DISTINCT.finditer(t):
                tok = m.group(1)
                if tok.lower() in _TREND_STOP: continue
                if len(tok) < 3 and not tok.isupper(): continue
                _emit(tok)
        except Exception:
            continue
    return c

def _trend_fetch_titles(url):
    try:
        d = feedparser.parse(url)
        return [(e.get("title") or "") for e in getattr(d, "entries", [])[:40]]
    except Exception:
        return []

def _load_trending_state():
    try:
        with open(TRENDING_TERMS_FILE, "r", encoding="utf-8") as f:
            s = _json.load(f)
        if isinstance(s, dict) and "sections" in s: return s
    except Exception:
        pass
    return {"_harvested_at": 0, "sections": {}}

def _save_trending_state(state):
    try:
        with open(TRENDING_TERMS_FILE, "w", encoding="utf-8") as f:
            _json.dump(state, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except Exception:
        pass

def _top_from_state(state):
    out = {}
    for sec, phrases in state.get("sections", {}).items():
        try:
            ranked = sorted(phrases.items(), key=lambda kv: (-kv[1][0], kv[0]))
            out[sec] = [p for p, _v in ranked[:TREND_PER_SECTION]]
        except Exception:
            out[sec] = []
    return out

def harvest_trending_phrases(section_patterns=None, _now=None, _fetcher=None):
    """Return {section: [phrase, ...]} of currently-trending entity phrases.
    NEVER raises; on any failure returns {} and the caller keeps static config."""
    try:
        now = _now if _now is not None else time.time()
        fetch = _fetcher if _fetcher is not None else _trend_fetch_titles
        state = _load_trending_state()
        if now - state.get("_harvested_at", 0) < TREND_REFRESH_SECONDS and state.get("sections"):
            return _top_from_state(state)   # throttle: reuse recent harvest
        results = {}
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(fetch, url): sec for sec, url in TRENDING_SEED_FEEDS}
            for fut in as_completed(futs):
                sec = futs[fut]
                try: results[sec] = fut.result()
                except Exception: results[sec] = []
        sec_counters = {}
        for sec, _url in TRENDING_SEED_FEEDS:
            counts = _extract_trending(results.get(sec, []))
            keep = {p: n for p, n in counts.items() if n >= TREND_MIN_FREQ}
            if sec == "*":
                if section_patterns:
                    for p, n in keep.items():
                        for s2, pat in section_patterns.items():
                            try:
                                if pat.search(p): sec_counters.setdefault(s2, _Counter())[p] += n
                            except Exception: pass
            else:
                sec_counters.setdefault(sec, _Counter()).update(keep)
        secs = state.setdefault("sections", {})
        for sec in (set(sec_counters.keys()) | set(secs.keys())):
            cur = secs.setdefault(sec, {})
            fresh = sec_counters.get(sec, _Counter())
            for p, n in fresh.items():
                if p in cur:
                    cur[p][0] = min(TREND_SCORE_CAP, cur[p][0] + n); cur[p][1] = now
                else:
                    cur[p] = [min(TREND_SCORE_CAP, n), now]
            for p in list(cur.keys()):
                if p not in fresh:
                    cur[p][0] -= 1
                    if cur[p][0] <= 0 or (now - cur[p][1]) > TREND_MAX_AGE_SECONDS:
                        del cur[p]
        state["_harvested_at"] = now
        _save_trending_state(state)
        print("  Trending engine: harvested " + str(sum(len(v) for v in secs.values())) + " live phrases across " + str(len(secs)) + " sections")
        return _top_from_state(state)
    except Exception as _te:
        print("  Trending engine skipped (non-fatal): " + str(_te))
        return {}

def _build_trending_feed(phrases):
    try:
        terms = [p for p in phrases if p][:TREND_QUERY_TERMS]
        if not terms: return None
        q = " OR ".join('"' + p + '"' for p in terms) + " when:1d"
        return ("Trending", "https://news.google.com/rss/search?q=" + _urlparse.quote(q) + "&hl=en-US&gl=US&ceid=US:en")
    except Exception:
        return None
# ════════════════════ END TRENDING PHRASE ENGINE (NUZU 2.0) ════════════════════


_SECTION_CONFIGS_STATIC = [
    ("mideast",  MIDDLE_EAST_SOURCES, ME_KEYWORDS,       ME_PATTERN,       ME_BLOCKLIST,       ME_BLOCK_PAT),
    ("us",       US_POLITICS_SOURCES, US_KEYWORDS,       US_PATTERN,       US_BLOCKLIST,       US_BLOCK_PAT),
    ("sports",   SPORTS_SOURCES,      SPORTS_KEYWORDS,   SPORTS_PATTERN,   SPORTS_BLOCKLIST,   SPORTS_BLOCK_PAT),
    ("tech",     TECH_SOURCES,        TECH_KEYWORDS,     TECH_PATTERN,     TECH_BLOCKLIST,     TECH_BLOCK_PAT),
    ("culture",  CULTURE_SOURCES,     CULTURE_KEYWORDS,  CULTURE_PATTERN,  CULTURE_BLOCKLIST,  CULTURE_BLOCK_PAT),
    ("world",    WORLD_SOURCES,       WORLD_KEYWORDS,    WORLD_PATTERN,    WORLD_BLOCKLIST,    WORLD_BLOCK_PAT),
    ("business", BUSINESS_SOURCES,    BUSINESS_KEYWORDS, BUSINESS_PATTERN, BUSINESS_BLOCKLIST, BUSINESS_BLOCK_PAT),
]

# --- Fold LIVE trending phrases into every section (fail-safe: static on any error) ---
# Adds one "Trending" Google News feed per section built from that section's current
# top entity phrases, and teaches the section's keyword matcher those multi-word
# phrases so trending stories cluster into the right place. If the trending engine
# returned nothing, each section falls through to its exact original static config.
_STATIC_PATTERNS = { _n: _p for _n, _s, _k, _p, _b, _bp in _SECTION_CONFIGS_STATIC }
try:
    _TRENDING = harvest_trending_phrases(section_patterns=_STATIC_PATTERNS)
except Exception:
    _TRENDING = {}

_SECTION_CONFIGS = []
for _n, _src, _kw, _pat, _bl, _bpat in _SECTION_CONFIGS_STATIC:
    try:
        _phr = _TRENDING.get(_n, []) or []
        _src2 = list(_src)
        _tf = _build_trending_feed(_phr)
        if _tf:
            _src2.append(_tf)
        _multi = set(p for p in _phr if (" " in p) and (2 <= len(p) <= 40))
        if _multi:
            _kw2 = set(_kw) | _multi
            _pat2 = make_keyword_pattern(_kw2)
        else:
            _kw2, _pat2 = _kw, _pat
        _SECTION_CONFIGS.append((_n, _src2, _kw2, _pat2, _bl, _bpat))
    except Exception:
        _SECTION_CONFIGS.append((_n, _src, _kw, _pat, _bl, _bpat))

_section_results = {}
with ThreadPoolExecutor(max_workers=7) as _sec_executor:
    _sec_futures = {
        _sec_executor.submit(
            fetch_section, sources, kws, pat, bl, name, block_pat=bpat
        ): name
        for name, sources, kws, pat, bl, bpat in _SECTION_CONFIGS
    }
    for _fut in as_completed(_sec_futures):
        _sec_name = _sec_futures[_fut]
        try:
            _section_results[_sec_name] = _fut.result()
            print(f"  Section '{_sec_name}' done - {len(_section_results[_sec_name])} matches")
        except Exception as _e:
            print(f"  Section '{_sec_name}' failed: {_e}")
            _section_results[_sec_name] = []

try:
    _nz_upgrade_links()                       # NUZU 2.4 (B4)
except Exception as _e_nzup:
    print("WARNING: direct-link upgrade skipped: " + str(_e_nzup))

middle_matches   = _section_results.get("mideast",  [])
us_matches       = _section_results.get("us",       [])
sports_matches   = _section_results.get("sports",   [])
tech_matches     = _section_results.get("tech",     [])
culture_matches  = _section_results.get("culture",  [])
world_matches    = _section_results.get("world",    [])
business_matches = _section_results.get("business", [])

# ====================== TIME SPLIT ======================
THREE_HOURS      = 12 * 3600   # Breaking window: last 12 hours
TWENTY_ONE_HOURS = 24 * 3600   # Daily extends 12h -> 36h total
MAX_ITEMS        = 50

def split_breaking_daily(all_matches, max_items=MAX_ITEMS):
    now = time.time()
    breaking_raw = [m for m in all_matches if (now - m[0]) <= THREE_HOURS]
    daily_raw    = [m for m in all_matches if THREE_HOURS < (now - m[0]) <= THREE_HOURS + TWENTY_ONE_HOURS]
    breaking_filled = list(breaking_raw[:max_items])
    if len(breaking_filled) < max_items:
        needed = max_items - len(breaking_filled)
        spillover = [m for m in daily_raw if m not in breaking_filled]
        breaking_filled.extend(spillover[:needed])
    daily_filled = [m for m in daily_raw if m not in breaking_filled][:max_items]
    if len(daily_filled) < max_items:
        needed = max_items - len(daily_filled)
        spillover = [m for m in breaking_raw if m not in daily_filled and m not in breaking_filled[:max_items]]
        daily_filled.extend(spillover[:needed])
    return breaking_filled[:max_items], daily_filled[:max_items]

us_breaking,      us_recent      = split_breaking_daily(us_matches)
middle_breaking,  middle_recent  = split_breaking_daily(middle_matches)
sports_breaking,  sports_recent  = split_breaking_daily(sports_matches)
tech_breaking,    tech_recent    = split_breaking_daily(tech_matches)

def split_culture(all_matches, max_items=MAX_ITEMS):
    CULTURE_BREAKING = 48 * 3600   # Culture breaking = last 48 hours
    CULTURE_DAILY    = 72 * 3600   # Culture daily    = up to 72 hours
    now = time.time()
    breaking_raw = [m for m in all_matches if (now - m[0]) <= CULTURE_BREAKING]
    daily_raw    = [m for m in all_matches if CULTURE_BREAKING < (now - m[0]) <= CULTURE_DAILY]
    breaking_filled = list(breaking_raw[:max_items])
    if len(breaking_filled) < max_items:
        needed = max_items - len(breaking_filled)
        spillover = [m for m in daily_raw if m not in breaking_filled]
        breaking_filled.extend(spillover[:needed])
    daily_filled = [m for m in daily_raw if m not in breaking_filled][:max_items]
    if len(daily_filled) < max_items:
        needed = max_items - len(daily_filled)
        spillover = [m for m in breaking_raw if m not in daily_filled and m not in breaking_filled[:max_items]]
        daily_filled.extend(spillover[:needed])
    return breaking_filled[:max_items], daily_filled[:max_items]

culture_breaking, culture_recent = split_culture(culture_matches)
world_breaking,   world_recent   = split_breaking_daily(world_matches)
business_breaking, business_recent = split_breaking_daily(business_matches)

PDT_OFFSET = timedelta(hours=-7)

def ts_to_pdt(ts):
    dt_utc = datetime.utcfromtimestamp(ts)
    dt_pdt = dt_utc + PDT_OFFSET
    return dt_pdt.strftime("%-I:%M %p PDT")

# ====================== CLUSTERING ======================
STOPWORDS = {
    "a","an","the","and","or","but","in","on","at","to","for","of","with",
    "by","from","as","is","was","are","were","be","been","being","have",
    "has","had","do","does","did","will","would","could","should","may",
    "might","shall","its","it","this","that","these","those","says","say",
    "said","after","over","into","about","up","out","than","then","new",
    "just","more","also","amid","report","reports","under","not","his",
    "her","their","our","your","him","them","us","we","he","she","they",
}

def headline_tokens(title):
    # NUZU 2.3: drop Google's " - Publisher" tail first, so "Washington Post" /
    # "News" / "Times" in the publisher name never count as shared story words.
    title = strip_source_from_title(title)
    words = re.findall(r'[a-zA-Z]{3,}', title.lower().replace("’", "'").replace("'s ", " "))
    return set(_nz_stem(w) for w in words if w not in STOPWORDS and w not in _NZ_CLUSTER_STOP)


# Words too common in headlines to show two items are the same story.
_NZ_CLUSTER_STOP = {
    "how", "why", "what", "who", "when", "where", "which", "while", "here", "there", "now", "today",
    "week", "weeks", "year", "years", "day", "days", "first", "last", "next", "one", "two", "three",
    "get", "gets", "make", "makes", "take", "takes", "big", "top", "star", "stars", "live", "video",
    "watch", "latest", "update", "updates", "news", "post", "pre", "man", "woman", "people", "time",
    "back", "set", "may", "can", "will", "says", "amid", "ahead", "before", "against", "during",
}


def _nz_stem(w):
    """A light stem so "tasks"/"tasked", "forming"/"forms", "spies"/"spy" match."""
    if len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ied"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif len(w) > 4 and w.endswith("es") and w[-3] in "sxz":
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w

CLUSTER_EXCLUDED_SOURCES = {
    "just jared","justjared","just jared jr","hollywood life","hollywoodlife",
}

def _is_cluster_excluded(source_name):
    return any(excl in source_name.lower() for excl in CLUSTER_EXCLUDED_SOURCES)

def cluster_items(items, min_shared=4):
    """
    Group items into clusters of the same story. Requires:
      - At least min_shared (default 4) shared meaningful tokens between titles
      - Lead timestamps within 24 hours of each other
    Raising min_shared from 3→4 splits "related-but-distinct" stories into
    their own clusters (e.g. "Israel strikes Iran" and "Iran retaliates on
    Israel" share words but are separate events).
    """
    CLUSTER_TIME_WINDOW = 24 * 3600  # 24h — prevents Monday & Wednesday
                                     # stories about the same topic merging
    used = [False] * len(items)
    clusters = []
    token_cache = [headline_tokens(it[1]) for it in items]
    for i in range(len(items)):
        if used[i]:
            continue
        seed_ts, seed_title, seed_source, seed_link = items[i]
        if _is_cluster_excluded(seed_source):
            used[i] = True
            clusters.append([items[i]])
            continue
        cluster = [items[i]]
        used[i] = True
        sources_in_cluster = {seed_source.lower()}
        for j in range(i + 1, len(items)):
            if used[j]:
                continue
            ts_j, title_j, source_j, link_j = items[j]
            if _is_cluster_excluded(source_j):
                continue
            if source_j.lower() in sources_in_cluster:
                continue
            # Time proximity: candidate's lead timestamp must be within
            # CLUSTER_TIME_WINDOW of seed's timestamp
            if abs(seed_ts - ts_j) > CLUSTER_TIME_WINDOW:
                continue
            shared = len(token_cache[i] & token_cache[j])
            # NUZU 2.3: the shared words must also be a real part of the shorter
            # headline (a third of it), not three common words in two long ones.
            _nz_small = max(1, min(len(token_cache[i]), len(token_cache[j])))
            if shared >= min_shared and shared / _nz_small >= 0.34:
                cluster.append(items[j])
                used[j] = True
                sources_in_cluster.add(source_j.lower())
        clusters.append(cluster)
    return clusters

# ====================== RENDER ======================
THIRTY_MIN = 1800

# --- NUZU FIX 1: globally-unique DOM id allocator -------------------------
# The same story legitimately appears in several sections, so an id minted
# from the article URL alone (cl-<md5>, hl-<md5>) was emitted multiple times.
# getElementById only ever returns the FIRST match -> "Go to story" landed on
# the wrong copy. alloc_dom_id() guarantees uniqueness while staying perfectly
# idempotent per (section, base, source-url), so the MRO "Go to story" card and
# the feed element it points at always resolve to the SAME id.
_USED_DOM_IDS = set()
_DOM_ID_BY_KEY = {}   # (ctx, base, src) -> final_id

def alloc_dom_id(base, ctx="", src=None):
    key = (ctx, base, src)
    hit = _DOM_ID_BY_KEY.get(key)
    if hit is not None:
        return hit
    candidate = (base + "-" + ctx) if ctx else base
    final = candidate
    n = 2
    while final in _USED_DOM_IDS:
        final = candidate + "-" + str(n)
        n += 1
    _USED_DOM_IDS.add(final)
    _DOM_ID_BY_KEY[key] = final
    return final
# --------------------------------------------------------------------------

def render_clusters(clusters, show_trust=True, ctx=""):
    now = time.time()
    out = ""
    for cluster in clusters:
        if len(cluster) == 1:
            ts, title, source, link = cluster[0]
            friendly = get_friendly_source(source)
            time_str = ts_to_pdt(ts)
            clean_title = strip_source_from_title(title)
            display_title = clean_title[0].upper() + clean_title[1:] if clean_title else clean_title
            display_title = sanitize_title(display_title)  # NUZU: XSS guard
            is_hot = (now - ts) <= THIRTY_MIN
            hot_dot = '<span class="new-dot" title="Published in the last 30 minutes">&#9679;</span> ' if is_hot else ''
            ts_cls = ' ts-hot' if is_hot else ''
            tier_color = source_trust_color(source)
            trust_pip = (('<span class="src-tier-pip" style="background:' + tier_color
                          + '" title="Source reliability"></span>') if show_trust else '')
            anchor_id = alloc_dom_id("hl-" + hashlib.md5(link.encode()).hexdigest()[:8], ctx, src=link)
            safe_title_attr = sanitize_attr(display_title)  # NUZU: XSS guard (replaces .replace)
            _hl_sum_raw = _ARTICLE_SUMMARIES.get(link, '')
            _hl_sum = sanitize_summary(_hl_sum_raw)  # NUZU: sanitize summary
            _hl_sum_html = (f'<span class="hl-summary">{_hl_sum}</span>' if _hl_sum else '')
            out += (
                f'<div id="{anchor_id}" class="headline" data-link="{link}" data-ts="{int(ts)}">'
                f'{hot_dot}'
                f'<span class="title">{display_title}</span>'
                f'{_hl_sum_html}'
                f' <span class="ts-label{ts_cls}">{time_str}</span>'
                f' {trust_pip}<span class="src-label">\u2014 {friendly}</span>'
                f'{_nz_also_html(cluster)}'
                f' <button class="bookmark-btn" data-link="{link}" data-title="{safe_title_attr}" aria-label="Save article" title="Save for later">&#9733;</button>'
                f' <button class="share-btn" data-link="{link}" data-title="{safe_title_attr}" aria-label="Share article" title="Share">&#8679;</button>'
                f' <a class="link" href="{link}" target="_blank" rel="noopener noreferrer">Read ↗</a>'
                f'</div>\n'
            )
        else:
            cluster.sort(key=lambda x: x[0], reverse=True)
            lead_ts, lead_title, lead_source, lead_link = cluster[0]
            clean_lead = strip_source_from_title(lead_title)
            display_title = clean_lead[0].upper() + clean_lead[1:] if clean_lead else clean_lead
            display_title = sanitize_title(display_title)  # NUZU: XSS guard
            time_str = ts_to_pdt(lead_ts)
            is_hot = (now - lead_ts) <= THIRTY_MIN
            hot_dot = '<span class="new-dot" title="Published in the last 30 minutes">&#9679;</span> ' if is_hot else ''
            ts_cls = ' ts-hot' if is_hot else ''
            sources_list = [get_friendly_source(it[2]) for it in cluster]
            n_sources = len(sources_list)
            sources_str = ", ".join(sources_list)
            lead_friendly = get_friendly_source(lead_source)
            cluster_id = alloc_dom_id("cl-" + hashlib.md5(lead_link.encode()).hexdigest()[:8], ctx, src=lead_link)
            safe_title_attr = sanitize_attr(display_title)  # NUZU: XSS guard
            trust_pct = cluster_trust_pct(cluster)
            trust_bar_color = "var(--trust-hi)" if trust_pct >= 80 else "var(--trust-mid)" if trust_pct >= 50 else "var(--trust-lo)"
            trust_bar_html = (
                f'<div class="cluster-trust-line">'
                f'<div class="cluster-trust-bar-bg">'
                f'<div class="cluster-trust-bar-fill" style="width:{trust_pct}%;background:{trust_bar_color}"></div>'
                f'</div>'
                f'<span class="cluster-trust-pct" style="color:{trust_bar_color}">{trust_pct}%</span>'
                f'<span class="cluster-trust-label"> from trusted outlets</span>'
                f'</div>\n'
            )
            top3_srcs = sources_list[:3]
            src_pills = ''.join(
                '<span class="cluster-src-pill">' + sanitize_source_name(s) + '</span>' for s in top3_srcs  # NUZU
            )
            _trust_display = trust_bar_html if show_trust else ''
            _thumb_html = get_source_icon_html(lead_source, 'nuzu-thumb-md')
            # "Updated" badge: a newer source has joined this story since the
            # lead was published. Signals a developing/active cluster.
            ONE_HOUR = 3600
            cluster_newest_ts = max(it[0] for it in cluster)
            updated_badge = ''
            if (cluster_newest_ts != lead_ts
                and (now - cluster_newest_ts) <= ONE_HOUR
                and (now - lead_ts) > ONE_HOUR):
                updated_badge = (
                    '<span class="cluster-updated-badge" '
                    'title="A new source joined this story in the last hour">'
                    'UPDATED</span> '
                )
            out += (
                f'<div id="{cluster_id}-anchor" class="cluster cluster-with-thumb" data-ts="{int(lead_ts)}">'
                f'{_thumb_html}'
                f'<div class="cluster-body">'
                f'<div class="cluster-header">'
                f'{hot_dot}{updated_badge}'
                f'<span class="cluster-badge">{n_sources} sources</span>'
                f'<span class="cluster-src-pills">{src_pills}</span>'
                f'<button class="cluster-toggle-btn" data-target="{cluster_id}" aria-label="Expand story coverage" title="Show/hide all coverage">&#9654; Show all coverage</button>'
                f'</div>\n'
                f'{_trust_display}'
            )
            _cl_sum_raw = _ARTICLE_SUMMARIES.get(lead_link, '')
            _cl_sum = sanitize_summary(_cl_sum_raw)  # NUZU: XSS guard
            _cl_sum_html = f'<span class="hl-summary">{_cl_sum}</span>' if _cl_sum else ''
            out += (
                f'<div class="cluster-lead">'
                f'<span class="title">{display_title}</span>'
                f'{_cl_sum_html}'
                f' <span class="ts-label{ts_cls}">{time_str}</span>'
                f' <span class="src-label">\u2014 {lead_friendly}</span>'
                f'{_nz_also_html(cluster)}'
                f' <button class="bookmark-btn" data-link="{lead_link}" data-title="{safe_title_attr}" aria-label="Save article" title="Save for later">&#9733;</button>'
                f' <button class="share-btn" data-link="{lead_link}" data-title="{safe_title_attr}" aria-label="Share article" title="Share">&#8679;</button>'
                f' <a class="link" href="{lead_link}" target="_blank" rel="noopener noreferrer">Read ↗</a>'
                f'</div>\n'
                f'<div id="{cluster_id}" class="cluster-items-wrap collapsed">\n'
                f'<div class="cluster-sources-line">{sources_str}</div>\n'
            )
            for ts, title, source, link in cluster[1:]:  # skip lead — already rendered in cluster-lead above
                friendly = get_friendly_source(source)
                tier_color = source_trust_color(source)
                ts_str = ts_to_pdt(ts)
                clean_t = strip_source_from_title(title)
                dtitle = clean_t[0].upper() + clean_t[1:] if clean_t else clean_t
                safe_dt = dtitle.replace('"', "'")
                trust_pip = (('<span class="src-tier-pip" style="background:' + tier_color
                              + '" title="Source reliability"></span>') if show_trust else '')
                out += (
                    f'<div class="cluster-item" data-link="{link}">'
                    f'{trust_pip}<span class="title">{dtitle}</span>'
                    f' <span class="ts-label">{ts_str}</span>'
                    f' <span class="src-label">\u2014 {friendly}</span>'
                    f' <button class="share-btn" data-link="{link}" data-title="{safe_dt}" aria-label="Share article" title="Share">&#8679;</button>'
                    f' <a class="link" href="{link}" target="_blank" rel="noopener noreferrer">Read ↗</a>'
                    f'</div>\n'
                )
            # Close: cluster-items-wrap, cluster-body, cluster
            out += '</div>\n</div>\n</div>\n'
    return out
def render_column(items):
    return render_clusters(cluster_items(items))

def source_summary(items):
    sources = set(get_friendly_source(it[2]) for it in items)
    return f'<p class="src-summary">{len(items)} headlines \u00b7 {len(sources)} sources</p>\n'

def source_summary_from_clusters(clusters):
    all_items = [item for cl in clusters for item in cl]
    sources = set(get_friendly_source(it[2]) for it in all_items)
    return f'<p class="src-summary">{len(all_items)} headlines \u00b7 {len(sources)} sources</p>\n'

# - Horoscope section renderer ------------------─
def render_horoscope_section():
    """Read horoscopes.json and return full HTML for the daily horoscope section."""
    import json, os
    if not os.path.exists('horoscopes.json'):
        return ''
    try:
        with open('horoscopes.json', encoding='utf-8') as _f:
            _data = json.load(_f)
    except Exception:
        return ''
 
    horoscopes = _data.get('horoscopes', [])
    updated    = _data.get('updated', '')
    if not horoscopes:
        return ''
 
    cards_html = ''
    for h in horoscopes:
        symbol  = h.get('symbol', '')
        name    = h.get('name', h.get('sign', '').title())
        dates   = h.get('dates', '')
        element = h.get('element', '')
        desc    = h.get('description', '')
        mood    = h.get('mood', '')
        lucky_n = h.get('lucky_number', '')
        lucky_c = h.get('lucky_color', '')
        compat  = h.get('compatibility', '')
 
        meta_parts = ''
        if mood:
            meta_parts += f'<span class="horo-meta-item"><span class="horo-meta-label">Mood</span>{mood}</span>'
        if lucky_n:
            meta_parts += f'<span class="horo-meta-item"><span class="horo-meta-label">Lucky&nbsp;#</span>{lucky_n}</span>'
        if lucky_c:
            meta_parts += f'<span class="horo-meta-item"><span class="horo-meta-label">Color</span>{lucky_c}</span>'
        if compat:
            meta_parts += f'<span class="horo-meta-item"><span class="horo-meta-label">✦</span>{compat}</span>'
        meta_html = f'<div class="horo-meta">{meta_parts}</div>' if meta_parts else ''
 
        elem_badge = f'<span class="horo-element horo-elem-{element.lower()}">{element}</span>' if element else ''
 
        cards_html += (
            f'<div class="horo-card">'
            f'<div class="horo-card-header">'
            f'<span class="horo-symbol" aria-label="{name}">{symbol}</span>'
            f'<div class="horo-sign-info">'
            f'<span class="horo-sign-name">{name}</span>'
            f'<span class="horo-dates">{dates}</span>'
            f'</div>'
            f'{elem_badge}'
            f'</div>'
            f'<p class="horo-desc">{desc}</p>'
            f'{meta_html}'
            f'</div>'
        )
 
    updated_label = f' <span class="horo-updated">- {updated}</span>' if updated else ''
 
    return (
        f'<div id="section-horoscopes" class="section-wrap">'
        f'<div class="section-banner horoscope-color-banner">'
        f'<div class="section-banner-inner">'
        f'<h2 class="section-title horoscope-color">'
        f'<span class="sec-dot" style="background:#7B5EA7"></span>'
        f'DAILY HOROSCOPES{updated_label}'
        f'</h2>'
        f'<button class="section-collapse-btn" data-target="section-horoscopes-cols" '
        f'aria-label="Collapse section" title="Collapse / expand">&#9660;</button>'
        f'</div></div>'
        f'<div id="section-horoscopes-cols" class="section-columns">'
        f'<div class="horo-grid">'
        f'{cards_html}'
        f'</div>'
        f'</div>'
        f'</div>'
    )
    
# - Comic section renderer ---------------------
def render_comic_section():
    """Read comics.rss and return full HTML for the daily classic comic section."""
    import feedparser, os
    if not os.path.exists('comics.rss'):
        return ''
    try:
        feed = feedparser.parse('comics.rss')
        if not feed.entries:
            return ''
        entry = feed.entries[0]
    except Exception:
        return ''
 
    raw_title = entry.get('title', 'Classic Comic of the Day')
    link      = entry.get('link', 'https://comicbookplus.com/?cid=6')
    raw_desc  = entry.get('summary', '')
 
    # Strip HTML from description for display
    import re as _re
    clean_desc = _re.sub(r'<[^>]+>', '', raw_desc).strip()
 
    # Parse title parts: "Classic PD Comic - Series - Strip"
    parts = [p.strip() for p in raw_title.split('-')]
    if len(parts) >= 3:
        series_name   = parts[1]
        display_title = parts[2]
    elif len(parts) == 2:
        series_name   = ''
        display_title = parts[1]
    else:
        series_name   = ''
        display_title = raw_title
 
    series_html = (
        f'<div class="comic-series-name">{series_name}</div>'
        if series_name else ''
    )
    desc_snippet = (clean_desc[:320] + '…') if len(clean_desc) > 320 else clean_desc
 
    return (
        f'<div id="section-comics" class="section-wrap">'
        f'<div class="section-banner comics-color-banner">'
        f'<div class="section-banner-inner">'
        f'<h2 class="section-title comics-color">'
        f'<span class="sec-dot" style="background:#7C4A1E"></span>'
        f'CLASSIC COMIC OF THE DAY'
        f'</h2>'
        f'<button class="section-collapse-btn" data-target="section-comics-cols" '
        f'aria-label="Collapse section" title="Collapse / expand">&#9660;</button>'
        f'</div></div>'
        f'<div id="section-comics-cols" class="section-columns">'
        f'<div class="container" style="display:block;max-width:1400px;margin:0 auto;padding:16px 20px;">'
        f'<div class="comic-card">'
        f'<div class="comic-card-inner">'
        f'<span class="comic-pd-badge">&#127381; Public Domain Archive</span>'
        f'{series_html}'
        f'<h3 class="comic-title">{display_title}</h3>'
        f'<p class="comic-desc">{desc_snippet}</p>'
        f'<div class="comic-footer">'
        f'<a href="{link}" target="_blank" rel="noopener noreferrer" class="comic-read-btn">'
        f'&#128214;&nbsp;Read This Strip&nbsp;&#8599;</a>'
        f'<a href="https://comicbookplus.com/?cid=6" target="_blank" rel="noopener noreferrer" '
        f'class="comic-archive-link">Browse Full Archive &#8599;</a>'
        f'</div>'
        f'</div>'
        f'<div class="comic-attribution">'
        f'All comics from <a href="https://comicbookplus.com" target="_blank" rel="noopener noreferrer">'
        f'ComicBookPlus.com</a> - a free archive of public-domain print history. '
        f'A different classic every day, cycling through 100+ series.'
        f'</div>'
        f'</div>'
        f'</div>'
        f'</div>'
        f'</div>'
    )

# ====================== CANONICAL CLUSTERS ======================
print("Building canonical cluster sets...")

def _build_section_clusters(breaking_items, recent_items):
    combined = breaking_items + recent_items
    return cluster_items(combined, min_shared=3)

SECTION_CLUSTERS = {}
_CLUSTER_INPUTS = [
    ("us",       us_breaking,      us_recent),
    ("mideast",  middle_breaking,  middle_recent),
    ("world",    world_breaking,   world_recent),
    ("tech",     tech_breaking,    tech_recent),
    ("business", business_breaking,business_recent),
    ("sports",   sports_breaking,  sports_recent),
    ("culture",  culture_breaking, culture_recent),
]
for _sid, _bi, _ri in _CLUSTER_INPUTS:
    _cc = _build_section_clusters(_bi, _ri)
    SECTION_CLUSTERS[_sid] = {"combined": _cc}
    _multi_c = sum(1 for cl in _cc if len(cl) > 1)
    _total_items = sum(len(cl) for cl in _cc)
    print(f"  [{_sid}] {len(_cc)} clusters ({_multi_c} multi-source, {_total_items} total items)")

print("Canonical clusters done.")

# ══════════════════════ NUZU 2.4 (ORDER-701 B3): EACH STORY ONCE ══════════════════════
# A story found in two sections shows once - where it has most outlets - with an "also in
# World" tag. Two clusters are one story when they share a link, a headline of 4 or more
# words, or 4 story words that are at least half of the shorter headline.
_NZ_ALSO_IN = {}     # article link (utm stripped) -> ["World", ...]
_NZ_FOLD_LOG = []
_NZ_SEC_LABEL = {"us": "US", "mideast": "Middle East", "world": "World", "business": "Business",
                 "tech": "Science, Tech & Health", "sports": "Sports", "culture": "Culture"}


def _nz_bare(link):
    try:
        p = _nz_urlparse.urlsplit(link)
        q = "&".join(kv for kv in p.query.split("&") if kv and not kv.lower().startswith("utm_"))
        return _nz_urlparse.urlunsplit((p.scheme, p.netloc.lower(), p.path, q, ""))
    except Exception:
        return link


def _nz_fold_cross_section():
    order = ["us", "mideast", "world", "business", "tech", "sports", "culture"]
    info = {}
    for sid in order:
        for cl in SECTION_CLUSTERS[sid]["combined"]:
            norms = set()
            for it in cl:
                nt = normalize_title(it[1])
                if len(nt.split()) >= 4:
                    norms.add(nt)
            info[id(cl)] = ({_nz_bare(it[3]) for it in cl}, norms, [headline_tokens(it[1]) for it in cl])

    def same(a, b):
        la, na, ta = info[id(a)]
        lb, nb, tb = info[id(b)]
        if (la & lb) or (na & nb):
            return True
        for x in ta:
            for y in tb:
                sh = len(x & y)
                if sh >= 4 and sh >= 0.5 * max(1, min(len(x), len(y))):
                    return True
        return False

    def outlets(cl):
        return len({it[2].lower() for it in cl})

    gone = set()
    for i, sa in enumerate(order):
        for cla in SECTION_CLUSTERS[sa]["combined"]:
            for sb in order[i + 1:]:
                if id(cla) in gone:
                    break
                for clb in SECTION_CLUSTERS[sb]["combined"]:
                    if id(clb) in gone or id(cla) in gone or not same(cla, clb):
                        continue
                    if outlets(cla) >= outlets(clb):
                        keep, drop, ks, ds = cla, clb, sa, sb
                    else:
                        keep, drop, ks, ds = clb, cla, sb, sa
                    have_src = {it[2].lower() for it in keep}
                    have_lnk = {_nz_bare(it[3]) for it in keep}
                    for it in drop:
                        if it[2].lower() in have_src or _nz_bare(it[3]) in have_lnk:
                            continue
                        keep.append(it)
                        have_src.add(it[2].lower())
                        have_lnk.add(_nz_bare(it[3]))
                    lk, nk, tk = info[id(keep)]
                    ld, nd, td = info[id(drop)]
                    info[id(keep)] = (lk | ld, nk | nd, tk + td)
                    home = _NZ_SEC_LABEL[ks]
                    labels = [_NZ_SEC_LABEL[ds]]
                    for it in drop:
                        for lab in _NZ_ALSO_IN.get(_nz_bare(it[3]), []):
                            if lab not in labels:
                                labels.append(lab)
                    for it in keep:
                        cur = _NZ_ALSO_IN.setdefault(_nz_bare(it[3]), [])
                        for lab in labels:
                            if lab not in cur and lab != home:
                                cur.append(lab)
                    gone.add(id(drop))
                    _NZ_FOLD_LOG.append((ks, ds, outlets(keep), strip_source_from_title(keep[0][1])[:90]))
    for sid in order:
        SECTION_CLUSTERS[sid]["combined"] = [cl for cl in SECTION_CLUSTERS[sid]["combined"] if id(cl) not in gone]
    print("  each story once: " + str(len(_NZ_FOLD_LOG)) + " stories folded across sections")
    for ks, ds, n, ttl in _NZ_FOLD_LOG:
        print("    [" + ks + " <- " + ds + "] " + str(n) + " outlets: " + ttl)


def _nz_also_html(cluster):
    for it in cluster:
        labs = _NZ_ALSO_IN.get(_nz_bare(it[3]))
        if labs:
            return ' <span class="nz-also">also in ' + ", ".join(labs).replace("&", "&amp;") + '</span>'
    return ''


try:
    _nz_fold_cross_section()
except Exception as _e_nzf:
    print("WARNING: cross-section fold skipped: " + str(_e_nzf))
print("  promo/junk filtered: " + (", ".join(f"{k} {v}" for k, v in sorted(_NZ_PROMO_LOG.items(), key=lambda kv: -kv[1])) or "none"))
if _NZ_JUNK_NOTES:                          # NUZU 2.5 (G1): read these when a removal looks wrong
    print("  left out as not news (each headline once):")
    for _nz_w, _nz_t in sorted(set(_NZ_JUNK_NOTES)):
        print("    [" + _nz_w + "] " + _nz_t[:150])

def build_top_stories(max_stories=10):
    section_map = {
        "US":"us","Middle East":"mideast","World":"world",
        "Tech":"tech","Business":"business","Sports":"sports","Culture":"culture",
    }
    top = []
    for section_label, sid in section_map.items():
        combined_clusters = SECTION_CLUSTERS[sid]["combined"]
        multi = [cl for cl in combined_clusters if len(cl) >= 2]
        for cl in multi:
            cl.sort(key=lambda x: x[0], reverse=True)
            top.append((len(cl), cl[0][0], section_label, cl))
    top.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return top[:max_stories]

top_stories = build_top_stories()

def build_trending_topics(max_topics=10):
    all_items = (
        us_breaking + us_recent + middle_breaking + middle_recent +
        world_breaking + world_recent + tech_breaking + tech_recent +
        business_breaking + business_recent + sports_breaking + sports_recent +
        culture_breaking + culture_recent
    )
    word_counts = defaultdict(int)
    skip = {
        "a","an","the","and","or","but","in","on","at","to","for","of","with",
        "by","from","as","is","was","are","were","be","been","have","has","had",
        "do","does","did","will","would","could","should","may","might","its",
        "it","this","that","these","those","says","said","after","over","into",
        "about","up","out","than","then","new","just","more","also","amid",
        "report","reports","under","how","why","what","who","when","where",
        "not","his","her","their","our","your","him","them","us","we","he","she","they",
    }
    for ts, title, source, link in all_items:
        words = re.findall(r'[a-zA-Z]{4,}', title.lower())
        for w in words:
            if w not in skip:
                word_counts[w] += 1
    trending = [(count, word) for word, count in word_counts.items() if count >= 3]
    trending.sort(reverse=True)
    return trending[:max_topics]

trending_topics = build_trending_topics()

# - Section color palette -
# What readers see; the internal key stays "Tech" (anchors, saved interests, the Argus tab).
NZ_SECTION_DISPLAY = {"Tech": "Science, Tech & Health"}

SECTION_COLORS = {
    "us":       "#C0392B",
    "mideast":  "#D35400",
    "world":    "#1A6FA8",
    "tech":     "#1E4FD8",
    "business": "#8B6914",
    "sports":   "#1A7A4A",
    "culture":  "#7B2D8B",
}

# - Breaking banner setup -
_now = time.time()
hot_items = sorted(
    [it for it in (us_breaking + middle_breaking + world_breaking +
                   tech_breaking + business_breaking + sports_breaking + culture_breaking)
     if (_now - it[0]) <= 1800],
    key=lambda x: x[0], reverse=True
)
# Fallback: if no items published in the last 30 minutes, fill the banner
# with the freshest breaking items we have. This guarantees the scrolling
# banner ALWAYS appears as long as there is any content at all.
if not hot_items:
    _all_breaking = (us_breaking + middle_breaking + world_breaking +
                     tech_breaking + business_breaking + sports_breaking +
                     culture_breaking)
    if not _all_breaking:
        _all_breaking = (us_recent + middle_recent + world_recent +
                         tech_recent + business_recent + sports_recent +
                         culture_recent)
    hot_items = sorted(_all_breaking, key=lambda x: x[0], reverse=True)[:20]
show_breaking_banner = len(hot_items) > 0

# ══════════════════════ NUZU 2.4 (ORDER-701 B2): THE BREAKING TICKER ══════════════════════
# Only US / World / Middle East / Business, and only stories several outlets carry or a Tier
# 1-2 outlet reports (on 7 Nov it led with a football result). The newest window that holds 8
# such stories wins: 3 h, then 6 h, then 12 h. The last resort is the newest news stories of
# those four sections - never Sports, Culture or Science/Tech. Ranked by outlets weighted by
# tier (Tier 1 counts 3, Tier 2 counts 2, others 1), then newest; one line per story.
def _nz_ticker_pick(want=20):
    now = time.time()
    cands = []
    for sid, label in (("us", "US"), ("world", "World"), ("mideast", "Middle East"), ("business", "Business")):
        for cl in SECTION_CLUSTERS[sid]["combined"]:
            items = sorted(cl, key=lambda x: x[0], reverse=True)
            by_outlet = {}
            for it in items:
                by_outlet.setdefault(it[2].lower(), it)
            best = min(items, key=lambda it: (get_source_tier(it[2]), -it[0]))
            score = sum({1: 3, 2: 2}.get(get_source_tier(it[2]), 1) for it in by_outlet.values())
            cands.append({"sid": sid, "label": label, "n": len(by_outlet), "tier": get_source_tier(best[2]),
                          "ts": items[0][0], "score": score, "item": best, "toks": headline_tokens(best[1])})
    pool = []
    for window in (3 * 3600, 6 * 3600, 12 * 3600):
        pool = [c for c in cands if (c["n"] >= 2 or c["tier"] <= 2) and now - c["ts"] <= window]
        if len(pool) >= 8:
            break
    if not pool:
        pool = sorted(cands, key=lambda c: c["ts"], reverse=True)[:want]
    pool.sort(key=lambda c: (c["score"], c["ts"]), reverse=True)
    picked = []
    for c in pool:
        dup = False
        for p in picked:
            sh = len(c["toks"] & p["toks"])
            if sh >= 3 and sh >= 0.3 * max(1, min(len(c["toks"]), len(p["toks"]))):
                dup = True
                break
        if not dup:
            picked.append(c)
        if len(picked) >= want:
            break
    return picked


try:
    NZ_TICKER = _nz_ticker_pick()
except Exception as _e_nzt:
    print("WARNING: ticker pick failed, keeping the old ticker: " + str(_e_nzt))
    NZ_TICKER = None
if NZ_TICKER is not None:
    hot_items = [c["item"] for c in NZ_TICKER]
    show_breaking_banner = len(NZ_TICKER) > 0
    print("  ticker: " + str(len(NZ_TICKER)) + " stories - " + ", ".join(
        c["label"] + " " + str(c["n"]) + "x T" + str(c["tier"]) for c in NZ_TICKER[:10]))

# Warm the source-icon cache. Downloads any missing publisher favicons into
# icons/sources/ so the generated HTML points at local PNGs (fast, no
# third-party dependency at render time). Already-cached icons are skipped.
print("Warming favicon cache...")
try:
    prewarm_source_icons()
except Exception as _e_fav:
    print(f"WARNING: favicon prewarm failed: {_e_fav}")

# ── NUZU ORIGINALS: load hand-written articles from articles/ ──
# Loaded once, here, so every downstream hook (CSS, featured strip, per-section
# cards, nav, footer, page writer) reads the same list.
try:
    NZO_ARTICLES = _NZO.load_articles(CURRENT_DIR)
except Exception as _e_nzo_load:
    print(f"WARNING: originals load failed ({_e_nzo_load}) - continuing without them")
    NZO_ARTICLES = []

NZO_CSS       = _NZO.originals_css() if NZO_ARTICLES else ""
NZO_NAV_LINK  = _NZO.nav_link_html() if NZO_ARTICLES else ""
NZO_FOOT_LINK = _NZO.footer_links_html() if NZO_ARTICLES else ""

html_parts = []
html_parts.append(f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>NUZU News &mdash; Real News in Real Time</title>
    <link rel="canonical" href="{SITE_BASE_URL}">
    <link rel="manifest" href="manifest.json">
    <link rel="alternate" type="application/rss+xml" title="NUZU News RSS Feed" href="feed.xml">
    <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='10' fill='%230D1B4B'/><text x='32' y='46' font-family='Arial,sans-serif' font-size='24' font-weight='900' fill='%23FFFFFF' text-anchor='middle'>NZ</text></svg>">
    <meta name="description" content="{SITE_DESCRIPTION}">
    <meta name="theme-color" content="#000000">

    <!-- Open Graph (Facebook, LinkedIn, Slack, iMessage preview) -->
    <meta property="og:type" content="website">
    <meta property="og:site_name" content="{SITE_NAME}">
    <meta property="og:title" content="{SITE_NAME} — {SITE_TAGLINE}">
    <meta property="og:description" content="{SITE_DESCRIPTION}">
    <meta property="og:url" content="{SITE_BASE_URL}">
    <meta property="og:image" content="{SITE_BASE_URL}icons/icon-512.png">
    <meta property="og:image:width" content="512">
    <meta property="og:image:height" content="512">

    <!-- Twitter Card -->
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:title" content="{SITE_NAME} — {SITE_TAGLINE}">
    <meta name="twitter:description" content="{SITE_DESCRIPTION}">
    <meta name="twitter:image" content="{SITE_BASE_URL}icons/icon-512.png">

    <script>if("serviceWorker"in navigator){{navigator.serviceWorker.register("/sw.js").catch(function(){{}});}}</script>
    <!-- Prevent browser scroll restoration from fighting our JS nav — must be synchronous in <head> -->
    <script>if('scrollRestoration'in history){{history.scrollRestoration='manual';}}</script>
    <!-- Restore font-size preference synchronously before paint to prevent flash -->
    <script>(function(){{try{{var s=localStorage.getItem('nuzu_font_size');if(s!==null){{var sizes=[13,15,17,19,22];var idx=parseInt(s,10);if(idx>=0&&idx<sizes.length){{document.documentElement.style.fontSize=sizes[idx]+'px';document.documentElement.dataset.fontIdx=idx;}}}}}}catch(e){{}}}})();</script>
    <link rel="apple-touch-icon" href="/icons/icon-192.png">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="apple-mobile-web-app-title" content="NUZU News">
    <meta name="mobile-web-app-capable" content="yes">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link rel="preload" as="font" type="font/woff2" crossorigin
          href="https://fonts.gstatic.com/s/inter/v13/UcCO3FwrK3iLTeHuS_fvQtMwCp50KnMw2boKoduKmMEVuLyfAZ9hiA.woff2">
    <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@700;900&family=Source+Serif+4:opsz,wght@8..60,600;8..60,700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
    /* - Design tokens - NUZU 2.3 "Onyx" (7 Nov 2026) -
       Dark is Argus Media Player's default Onyx: true black paper, neutral greys,
       colour only where it carries meaning (a section, live/breaking, trust).
       Every text colour here is at least 4.5:1 on every surface it sits on
       (WCAG AA); most are 7:1 or better. Light mode redefines the same names
       on body.light-mode, so a rule written once works in both themes. */
    :root {{
        --paper:   #000000;   /* page */
        --paper-2: #0B0B0B;   /* panels, column cards */
        --paper-3: #161616;   /* raised: clusters, inputs, chips */
        --paper-4: #202020;   /* hover on raised */
        --paper-rgb: 0,0,0;
        --rule:    #262626;   /* hairlines */
        --rule-2:  #3A3A3A;   /* stronger dividers, control borders */
        --ink-1:   #EDEDED;   /* headlines, primary text   17.9:1 */
        --ink-2:   #C8C8C8;   /* body text                 12.6:1 */
        --ink-3:   #A3A3A3;   /* meta: times, sources       8.4:1 */
        --ink-4:   #8C8C8C;   /* least important text       6.3:1 */
        --tint:    255,255,255;
        --accent:    var(--ink-1);   /* filled buttons: ink block, paper text */
        --accent-hi: #FFFFFF;
        --on-accent: #000000;
        --live:     #C62828;  /* BREAKING label fill (white text 5.6:1) */
        --on-live:  #FFFFFF;
        --live-ink: #FF8A80;  /* "just in" text on dark */
        --gold:     #E8C14E;  /* saved star */
        --sec-us:       #FF6F61;
        --sec-mideast:  #FF9F43;
        --sec-world:    #2EC4B6;
        --sec-tech:     #7C9CFF;
        --sec-business: #E8C14E;
        --sec-sports:   #5BD68A;
        --sec-culture:  #D58CF5;
        --trust-hi:  #4ADE80;
        --trust-mid: #FBBF24;
        --trust-lo:  #F87171;
        --font-head: 'Source Serif 4', 'Source Serif Pro', Georgia, 'Times New Roman', serif;
        --font-mast: 'Playfair Display', Georgia, serif;
        --font-ui:   'Inter', Arial, sans-serif;
    }}
    /* The older names every existing rule reads - re-pointed at the tokens above.
       Declared on body (not :root) so they follow body.light-mode. */
    body {{
        --nuzu-navy:   var(--paper);
        --nuzu-dark:   var(--paper);
        --nuzu-card:   var(--paper-2);
        --nuzu-border: var(--rule);
        --nuzu-muted:  var(--ink-3);
        --nuzu-dim:    var(--ink-3);
        --nuzu-text:   var(--ink-2);
        --nuzu-white:  var(--ink-1);
        --nuzu-light:  var(--ink-1);
        --nuzu-blue:   var(--accent);
        --nuzu-blue-l: var(--accent-hi);
        --nuzu-glow:   rgba(var(--tint),0.04);
    }}

    /* - Reset & Base - */
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    @media (prefers-reduced-motion: no-preference) {{
        html {{ scroll-behavior: smooth; }}
    }}
    body {{
        background: var(--nuzu-dark);
        color: var(--nuzu-text);
        font-family: 'Inter', Arial, sans-serif;
        line-height: 1.6;
        padding-top: 48px;
        font-size: clamp(15px, 1.05vw, 18px);
    }}
    body.large-text {{ font-size: 19px; }}

    /* - Sticky Nav - */
    .sticky-nav {{
        position: fixed; top: 0; left: 0; right: 0; z-index: 1000;
        background: var(--nuzu-navy);
        border-bottom: 3px solid var(--nuzu-blue);
        display: flex; align-items: stretch; gap: 0; height: 48px;
        padding: 0; overflow: hidden;
    }}
    .sticky-nav-tabs {{
        display: flex; align-items: center; gap: 0;
        flex: 1; min-width: 0; height: 100%;
        overflow-x: auto; white-space: nowrap;
        padding: 0 0 0 16px;
        scrollbar-width: none;
    }}
    .sticky-nav-tabs::-webkit-scrollbar {{ display: none; }}
    .sticky-nav-controls {{
        display: flex; align-items: center; gap: 0;
        flex-shrink: 0; height: 100%;
        border-left: 1px solid var(--nuzu-border);
    }}
    .sticky-nav .site-name {{
        font-size: 1.1em; font-weight: 900; color: var(--nuzu-white);
        margin-right: 16px; flex-shrink: 0; letter-spacing: 0.1em;
        text-decoration: none;
        background: linear-gradient(135deg, #fff 60%, var(--nuzu-light));
        -webkit-background-clip: text; -webkit-text-fill-color: transparent;
    }}
    .sticky-nav a.nav-link {{
        display: inline-block; padding: 0 12px; height: 48px; line-height: 48px;
        color: var(--nuzu-muted); text-decoration: none; font-size: 0.78em;
        font-weight: bold; letter-spacing: 0.05em; text-transform: uppercase;
        border-left: 3px solid transparent;
        transition: color 0.15s, border-color 0.15s; flex-shrink: 0;
    }}
    .sticky-nav a.nav-link:hover {{ color: var(--nuzu-white); }}
    .sticky-nav a.nav-link.nav-active {{ color: var(--nuzu-white); background: rgba(30,79,216,0.12); }}
    .sticky-nav a.nav-us       {{ border-left-color: {SECTION_COLORS["us"]}; }}
    .sticky-nav a.nav-mideast  {{ border-left-color: {SECTION_COLORS["mideast"]}; }}
    .sticky-nav a.nav-world    {{ border-left-color: {SECTION_COLORS["world"]}; }}
    .sticky-nav a.nav-tech     {{ border-left-color: {SECTION_COLORS["tech"]}; }}
    .sticky-nav a.nav-business {{ border-left-color: {SECTION_COLORS["business"]}; }}
    .sticky-nav a.nav-sports   {{ border-left-color: {SECTION_COLORS["sports"]}; }}
    .sticky-nav a.nav-culture  {{ border-left-color: {SECTION_COLORS["culture"]}; }}
    /* WR nav wrap (always visible, not a video-toggle-wrap) */
    .wr-nav-wrap {{
        display: flex; align-items: center; gap: 7px;
        margin-left: 4px; flex-shrink: 0; padding-left: 10px; padding-right: 10px;
        border-left: 1px solid var(--nuzu-border);
        height: 100%;
    }}
    .wr-fullscreen-btn {{
        background: none; border: 1px solid var(--nuzu-border);
        border-radius: 4px; color: var(--nuzu-muted);
        font-size: 0.72em; font-weight: bold; padding: 4px 10px;
        cursor: pointer; transition: color 0.15s, border-color 0.15s, background 0.15s;
        white-space: nowrap; letter-spacing: 0.04em; font-family: 'Inter', Arial, sans-serif;
    }}
    .wr-fullscreen-btn:hover {{ color: var(--nuzu-white); border-color: var(--nuzu-muted); background: rgba(30,79,216,0.10); }}

    /* - Saved Articles Nav Button - */
    .saved-nav-btn {{
        background: none; border: 1px solid var(--nuzu-border);
        border-radius: 20px; color: var(--nuzu-light);
        font-size: 0.72em; font-weight: bold; padding: 4px 12px;
        cursor: pointer; white-space: nowrap; margin-left: 8px;
        letter-spacing: 0.04em; transition: border-color 0.15s, color 0.15s;
        position: relative; flex-shrink: 0;
    }}
    .saved-nav-btn:hover {{ border-color: var(--nuzu-light); color: var(--nuzu-white); }}
    .saved-count-badge {{
        display: inline-block; background: var(--nuzu-blue);
        color: #fff; font-size: 0.85em; padding: 0 5px;
        border-radius: 8px; margin-left: 4px; min-width: 16px; text-align: center;
    }}

    /* - Light/Dark Toggle - */

    /* - Font Size Buttons - */
    .font-size-btn {{
        background: none; border: 1px solid var(--nuzu-border);
        border-radius: 4px; color: var(--nuzu-muted);
        font-size: 0.66em; font-weight: bold; padding: 2px 6px;
        cursor: pointer; transition: color 0.15s, border-color 0.15s;
        flex-shrink: 0; font-family: Arial, sans-serif; letter-spacing: 0.03em;
    }}
    .font-size-btn:hover {{ color: var(--nuzu-white); border-color: var(--nuzu-muted); }}
    .light-toggle-wrap {{
        display: flex; align-items: center; gap: 7px;
        margin-left: auto; flex-shrink: 0; padding-left: 16px;
    }}
    .light-toggle-label {{
        font-size: 0.72em; color: var(--nuzu-muted); letter-spacing: 0.04em;
        text-transform: uppercase; user-select: none; white-space: nowrap;
    }}
    .toggle-switch {{ position: relative; display: inline-block; width: 36px; height: 20px; flex-shrink: 0; }}
    .toggle-switch input {{ opacity: 0; width: 0; height: 0; }}
    .toggle-slider {{
        position: absolute; cursor: pointer; inset: 0;
        background: var(--nuzu-border); border-radius: 20px; transition: background 0.2s;
    }}
    .toggle-slider:before {{
        content: ""; position: absolute;
        width: 14px; height: 14px; border-radius: 50%;
        left: 3px; top: 3px;
        background: var(--nuzu-muted); transition: transform 0.2s, background 0.2s;
    }}
    .toggle-switch input:checked + .toggle-slider {{ background: #dddddd; }}
    .toggle-switch input:checked + .toggle-slider:before {{
        transform: translateX(16px); background: #000000;
    }}

    /* - Video Toggle - */
    .video-toggle-wrap {{
        display: flex; align-items: center; gap: 7px;
        margin-left: 8px; flex-shrink: 0; padding-left: 10px;
        border-left: 1px solid var(--nuzu-border);
    }}
    .video-toggle-label {{
        font-size: 0.72em; color: var(--nuzu-muted); letter-spacing: 0.04em;
        text-transform: uppercase; user-select: none; white-space: nowrap;
    }}
    /* - Video toggle wrap: hide on mobile; WR wrap is separate class and stays visible - */
    @media (max-width: 900px) {{ .video-toggle-wrap {{ display: none !important; }} }}

    /* ─── Mobile: Two-row sticky nav ─── */
    @media (max-width: 900px) {{
        body {{ padding-top: var(--nz-navh, 72px); }}
        .sticky-nav {{
            height: auto;
            flex-direction: column;
            overflow: visible;
            border-bottom-width: 2px;
        }}
        .sticky-nav-tabs {{
            width: 100%;
            height: 36px;
            padding: 0 0 0 10px;
            flex: none;
            order: 1;
        }}
        .sticky-nav-controls {{
            width: 100%;
            height: 36px;
            order: 2;
            border-left: none;
            border-top: 1px solid var(--nuzu-border);
            padding: 0 8px;
            gap: 6px;
            overflow-x: auto;
            white-space: nowrap;
            scrollbar-width: none;
            justify-content: flex-start;
        }}
        .sticky-nav-controls::-webkit-scrollbar {{ display: none; }}
        .sticky-nav .site-name {{
            height: 36px; line-height: 36px; font-size: 0.95em; margin-right: 8px;
        }}
        .sticky-nav a.nav-link {{
            height: 36px; line-height: 36px; padding: 0 9px; font-size: 0.7em;
        }}
        .saved-nav-btn {{
            margin-left: 0; padding: 3px 9px; font-size: 0.68em; flex-shrink: 0;
        }}
        .light-toggle-wrap {{
            margin-left: 0 !important; padding-left: 0 !important;
            gap: 5px; flex-shrink: 0;
            height: 36px;
        }}
        .light-toggle-label {{ display: none !important; }}
        .nav-updated-ago {{ font-size: 0.58em; margin-right: 2px; }}
        .font-size-btn {{ font-size: 0.63em; padding: 2px 5px; flex-shrink: 0; }}
        .wr-nav-wrap {{ display: none !important; }}
        .wr-fullscreen-btn {{ display: none !important; }}
        /* Hide video banner on mobile — iframes never load there */
        .banner {{ display: none !important; }}
        /* Tighter hero on mobile */
        .nuzu-hero {{ padding: 8px 16px 6px !important; }}
        .nuzu-hero-wordmark {{ font-size: 2.6em; }}
        .nuzu-hero-tagline {{ margin-top: 5px; padding-top: 7px; font-size: 0.68em; }}
        /* Eliminate wasted gap between search bar and first section */
        .search-bar-wrap {{ margin-bottom: 0; }}
    }}

    /* - Breaking Banner - */
    .breaking-banner {{
        background: #000;
        border-bottom: 1px solid #0F1E35;
        color: var(--nuzu-white);
        padding: 0; font-size: 0.84em; font-weight: 600;
        display: flex; align-items: stretch; flex-wrap: nowrap;
        overflow: hidden; height: 38px;
        font-family: 'Inter', Arial, sans-serif;
    }}
    .breaking-banner .bb-label {{
        background: #B71C1C; color: #fff;
        padding: 0 16px; font-size: 0.7em;
        letter-spacing: 0.14em; flex-shrink: 0;
        display: flex; align-items: center; gap: 7px;
        font-weight: 800; text-transform: uppercase;
        border-right: 1px solid rgba(255,255,255,0.08);
    }}
    .bb-pulse-dot {{
        width: 7px; height: 7px; border-radius: 50%;
        background: #fff; flex-shrink: 0;
        animation: bb-pulse 1.5s ease-in-out infinite;
    }}
    @keyframes bb-pulse {{
        0%,100% {{ opacity: 1; transform: scale(1); }}
        50% {{ opacity: 0.25; transform: scale(0.5); }}
    }}
    .breaking-banner .bb-text {{
        flex: 1; min-width: 0; align-self: stretch;
        position: relative; overflow: hidden;
        color: #dde8f8; cursor: pointer; transition: color 0.15s;
    }}
    .breaking-banner .bb-text:hover, .breaking-banner .bb-text:hover .bb-scroll {{ color: #fff; }}
    .breaking-banner .bb-scroll {{
        position: absolute; top: 0; left: 0; height: 100%;
        display: flex; align-items: center;
        white-space: nowrap; padding-left: 100%;
        will-change: transform;
    }}
    .breaking-banner .bb-counter {{ display: none !important; }}
    .bb-section-pill {{
        font-size: 0.66em; font-weight: 700; letter-spacing: 0.08em;
        text-transform: uppercase; padding: 2px 8px; border-radius: 2px;
        flex-shrink: 0; margin-right: 8px; margin-left: 4px;
        display: inline-flex; align-items: center; justify-content: center;
        line-height: 1; vertical-align: middle;
    }}
    @keyframes bb-slidein {{
        from {{ opacity: 0; transform: translateX(14px); }}
        to   {{ opacity: 1; transform: translateX(0); }}
    }}

    /* - Hero Masthead - */
    .nuzu-hero {{
        text-align: center; padding: 6px 20px 4px;
        background: linear-gradient(180deg, #000000 0%, #07101E 100%);
        border-bottom: 1px solid var(--nuzu-border);
        position: relative; overflow: hidden;
    }}
    .nuzu-hero::before {{
        content: '';
        position: absolute; inset: 0;
        background: radial-gradient(ellipse 70% 90% at 50% 0%, rgba(30,79,216,0.15) 0%, transparent 70%);
        pointer-events: none;
    }}
    .nuzu-hero-wordmark {{
        font-size: 5em; font-weight: 900; letter-spacing: 0.15em;
        font-family: 'Playfair Display', Georgia, serif;
        background: linear-gradient(135deg, #ffffff 0%, #b8d4ff 55%, #7EB3FF 100%);
        -webkit-background-clip: text; -webkit-text-fill-color: transparent;
        line-height: 1; position: relative;
    }}
    .nuzu-hero-date {{
        color: var(--nuzu-dim); font-size: 0.7em; letter-spacing: 0.08em;
        text-transform: uppercase; margin-top: 6px;
        font-family: 'Inter', Arial, sans-serif;
    }}
    .nuzu-hero-tagline {{
        color: var(--nuzu-muted); font-size: 0.72em; letter-spacing: 0.2em;
        text-transform: uppercase; margin-top: 8px;
        font-family: 'Inter', Arial, sans-serif;
        border-top: 1px solid var(--nuzu-border); padding-top: 10px;
        display: inline-block; padding-left: 24px; padding-right: 24px;
    }}
    /* ── Newspaper-style masthead sub-bar (Vol. / Issue / Date) ── */
    .nuzu-masthead-bar {{
        display: flex; justify-content: space-between; align-items: center;
        max-width: 920px; margin: 14px auto 4px auto;
        padding: 9px 22px;
        border-top: 1px solid var(--nuzu-border);
        border-bottom: 1px solid var(--nuzu-border);
        font-family: 'Playfair Display', Georgia, serif;
        font-size: 0.82em; letter-spacing: 0.04em;
        color: var(--nuzu-muted); gap: 12px;
    }}
    .nuzu-masthead-bar .mb-left,
    .nuzu-masthead-bar .mb-right {{
        flex: 0 0 auto; font-style: italic; white-space: nowrap;
    }}
    .nuzu-masthead-bar .mb-center {{
        flex: 1 1 auto; text-align: center;
        text-transform: uppercase; font-style: normal;
        font-weight: 700; letter-spacing: 0.12em;
        color: var(--nuzu-text); font-size: 0.94em;
    }}
    @media (max-width: 700px) {{
        .nuzu-masthead-bar {{
            font-size: 0.68em; padding: 6px 12px; gap: 8px;
            letter-spacing: 0.02em;
        }}
        .nuzu-masthead-bar .mb-center {{ letter-spacing: 0.06em; font-size: 0.9em; }}
    }}
    @media (max-width: 460px) {{
        /* Keep VOL / DATE / (C) on a single horizontal row on mobile
           so the masthead doesn't eat up 3 rows of vertical space. */
        .nuzu-masthead-bar {{
            flex-direction: row; flex-wrap: nowrap;
            gap: 6px; font-size: 0.6em;
            padding: 5px 10px; margin: 8px auto 2px auto;
            letter-spacing: 0.01em;
        }}
        .nuzu-masthead-bar .mb-left,
        .nuzu-masthead-bar .mb-right {{
            flex: 0 0 auto; font-size: 1em; white-space: nowrap;
        }}
        .nuzu-masthead-bar .mb-center {{
            flex: 1 1 auto; order: 0;
            text-align: center; font-size: 1em;
            letter-spacing: 0.05em; white-space: nowrap;
        }}
    }}
    @media (max-width: 900px) {{
        .nuzu-hero {{ padding: 16px 16px 12px; }}
        .nuzu-hero-wordmark {{ font-size: 3em; letter-spacing: 0.12em; }}
        .nuzu-hero-date {{ display: none; }}
    }}

    /* - Inline Video Banner (desktop only) - */
    .banner {{
        background: #000; width: 100%; overflow: hidden;
    }}
    .video-grid {{
        display: grid;
        grid-template-columns: repeat(5, 1fr);
        grid-template-rows: repeat(2, auto);
        gap: 4px; padding: 6px;
    }}
    @media (max-width: 1200px) {{
        .video-grid {{
            grid-template-columns: repeat(4, 1fr);
        }}
    }}
    @media (max-width: 768px) {{
        .video-grid {{ display: none; }}
    }}
    .youtube-inset {{
        border-radius: 3px; overflow: hidden;
        aspect-ratio: 16/9; width: 100%;
        background: #000;
    }}
    .youtube-inset iframe {{ width: 100%; height: 100%; border: none; display: block; }}
    .youtube-inset.audio-active {{
        outline: 3px solid var(--nuzu-blue); outline-offset: 2px; border-radius: 3px;
    }}

    /* - Top Stories / MRO Strip - */
    .top-stories-strip {{
        max-width: 1400px; margin: 0 auto 4px auto; padding: 0 20px;
    }}
    .top-stories-title {{
        font-size: 0.72em; font-weight: bold; letter-spacing: 0.1em;
        text-transform: uppercase; color: var(--nuzu-muted); margin-bottom: 10px;
        padding-bottom: 4px; border-bottom: 1px solid var(--nuzu-border);
    }}
    .top-story-card {{
        background: var(--nuzu-card); border-left: 3px solid var(--nuzu-blue);
        padding: 10px 14px; margin-bottom: 8px; border-radius: 2px;
    }}
    .top-story-card .ts-section-tag {{
        font-size: 0.68em; font-weight: bold; letter-spacing: 0.08em;
        text-transform: uppercase; margin-right: 8px;
        padding: 1px 6px; border-radius: 8px; display: inline-block;
    }}
    .ts-section-us      {{ background: #3a0000; color: #ffaaaa; }}
    .ts-section-mideast {{ background: #3a1800; color: #ffcc99; }}
    .ts-section-world   {{ background: #0a2030; color: #99ccee; }}
    .ts-section-tech    {{ background: #0a1535; color: #99bbdd; }}
    .ts-section-business{{ background: #2d1f00; color: #ddcc88; }}
    .ts-section-sports  {{ background: #001f0d; color: #88ddaa; }}
    .ts-section-culture {{ background: #200020; color: #ddaadd; }}
    .top-story-card .ts-badge {{
        background: var(--nuzu-border); color: var(--nuzu-text);
        font-size: 0.68em; padding: 1px 6px; border-radius: 8px; margin-right: 8px;
    }}
    .top-story-card .ts-headline {{ color: var(--nuzu-white); font-size: 0.95em; }}
    .top-story-card .ts-link {{
        color: var(--nuzu-dim); text-decoration: underline;
        font-size: 0.8em; margin-left: 6px; cursor: pointer;
    }}
    .top-story-card .ts-link:hover {{ color: var(--nuzu-white); }}
    .top-stories-2col {{
        display: flex; gap: 0; align-items: stretch; width: 100%;
    }}
    .ts-col {{ flex: 1; min-width: 0; padding: 0 24px 0 0; }}
    .ts-divider-left {{
        border-left: 1px solid var(--nuzu-border); padding-left: 24px; padding-right: 0;
    }}
    .mro-jump {{ color: var(--nuzu-dim); font-size: 0.78em; margin-left: 6px; cursor: pointer; }}

    /* - Search Bar - */
    .search-bar-wrap {{
        max-width: 1400px; margin: 0 auto 4px auto; padding: 12px 20px;
        background: var(--nuzu-card); border-top: 1px solid var(--nuzu-border);
        border-bottom: 1px solid var(--nuzu-border);
        display: flex; align-items: center; gap: 10px;
    }}
    .search-bar-wrap input {{
        flex: 1; padding: 8px 14px; border-radius: 4px;
        border: 1px solid var(--nuzu-border); background: var(--nuzu-dark);
        color: var(--nuzu-white); font-size: 0.95em; outline: none;
        transition: border-color 0.15s;
    }}
    .search-bar-wrap input:focus {{ border-color: var(--nuzu-blue); }}
    .search-bar-wrap input::placeholder {{ color: var(--nuzu-dim); }}
    .search-bar-wrap button {{
        padding: 8px 18px; border-radius: 4px; border: none;
        background: var(--nuzu-blue); color: var(--nuzu-white);
        font-size: 0.9em; font-weight: bold; cursor: pointer;
        letter-spacing: 0.04em; transition: background 0.15s; white-space: nowrap;
    }}
    .search-bar-wrap button:hover {{ background: var(--nuzu-blue-l); }}

            /* - Section Layout - */
    .container {{
        display: flex; flex-wrap: wrap; gap: 30px;
        max-width: 1400px; margin: 0 auto; padding: 0 20px;
        align-items: flex-start;
    }}
    .column {{ flex: 1; min-width: 300px; }}
    .section-wrap {{ padding: 0 0 10px 0; content-visibility: auto; contain-intrinsic-size: auto 600px;
        scroll-margin-top: 54px; }}
    @media (max-width: 900px) {{ .section-wrap {{ scroll-margin-top: 74px; }} }}
    .top-divider {{
        border: 0; height: 2px;
        background: var(--nuzu-border); margin: 8px 0;
    }}
    .src-summary {{ color: var(--nuzu-dim); font-size: 0.78em; margin-bottom: 12px; }}
    /* - Section Banners - */
    .section-banner {{
        width: 100%; border-bottom: 1px solid var(--nuzu-border);
    }}
    .section-banner-inner {{
        max-width: 1400px; margin: 0 auto; padding: 12px 20px;
        display: flex; align-items: center; justify-content: space-between;
    }}


    /* - Section Titles - */
    .section-title {{
        font-size: 1.0em; margin: 0 0 0 0; font-weight: 700;
        font-family: 'Inter', Arial, sans-serif;
        letter-spacing: 0.14em; text-transform: uppercase;
        display: flex; align-items: center; gap: 10px;
    }}
    .sec-dot {{
        display: inline-block; width: 12px; height: 12px;
        border-radius: 50%; flex-shrink: 0; margin-right: 2px;
    }}
    .section-title.us-color       {{ color: {SECTION_COLORS["us"]};       text-decoration-color: {SECTION_COLORS["us"]}; }}
    .section-title.mideast-color   {{ color: {SECTION_COLORS["mideast"]};  text-decoration-color: {SECTION_COLORS["mideast"]}; }}
    .section-title.world-color     {{ color: {SECTION_COLORS["world"]};    text-decoration-color: {SECTION_COLORS["world"]}; }}
    .section-title.tech-color      {{ color: {SECTION_COLORS["tech"]};     text-decoration-color: {SECTION_COLORS["tech"]}; }}
    .section-title.business-color  {{ color: {SECTION_COLORS["business"]}; text-decoration-color: {SECTION_COLORS["business"]}; }}
    .section-title.sports-color    {{ color: {SECTION_COLORS["sports"]};   text-decoration-color: {SECTION_COLORS["sports"]}; }}
    .section-title.culture-color   {{ color: {SECTION_COLORS["culture"]};  text-decoration-color: {SECTION_COLORS["culture"]}; }}
    .section-title-row {{ display: flex; align-items: center; margin-bottom: 6px; }}
    .section-title-row .section-title {{ margin-bottom: 0; }}
    .section-columns {{ transition: none; }}

    /* - Local News Section removed - */

    /* - Progressive Loading - */
    .section-columns.lazy-pending {{
        opacity: 0; transform: translateY(14px);
        transition: opacity 0.45s ease, transform 0.45s ease;
    }}
    .section-columns.lazy-loaded {{ opacity: 1; transform: translateY(0); }}

    .section-columns.collapsed {{ display: none; }}
    .section-collapse-btn {{
        background: none; border: none; cursor: pointer;
        color: inherit; font-size: 1em; padding: 0 0 0 8px;
        line-height: 1; opacity: 0.6; transition: opacity 0.15s;
        vertical-align: middle; flex-shrink: 0;
    }}
    .section-collapse-btn:hover {{ opacity: 1; }}

    /* - Per-Section Cluster Tints - */

    /* - Headlines - */
    .headline {{
        margin-bottom: 10px; padding: 8px 10px 10px 10px;
        border-bottom: 1px solid var(--nuzu-border); line-height: 1.5;
        border-radius: 4px; transition: background 0.15s;
    }}
    .headline:hover {{ background: var(--nuzu-glow, rgba(30,79,216,0.10)); }}
    .headline.seen-item {{ opacity: 0.55; }}
    .title {{ color: var(--nuzu-white); font-size: 1em; font-family: 'Playfair Display', Georgia, serif; font-weight: 700; line-height: 1.45; }}
    .ts-label {{ color: var(--nuzu-dim); font-size: 0.78em; margin-left: 4px; }}
    .src-label {{ color: var(--nuzu-muted); font-size: 0.85em; }}

    /* Article lede/blurb shown under each headline — zero extra API cost */
    .hl-summary {{
        display: block;
        color: var(--nuzu-dim);
        font-size: 0.80em;
        font-family: 'Inter', Arial, sans-serif;
        font-weight: 400;
        line-height: 1.5;
        margin: 2px 0 4px 0;
        font-style: italic;
    }}

    /* Breaking banner marquee (desktop + mobile, single source of truth).
       The headline lives in an absolutely-positioned .bb-scroll that starts one
       full viewport-width to the right (padding-left:100%) and translates left by
       its own width, so it scrolls right-to-left through the clipping .bb-text
       viewport and is clipped at the BREAKING label edge. */
    @keyframes bb-marquee {{
        from {{ transform: translateX(0); }}
        to   {{ transform: translateX(-100%); }}
    }}
    @media (max-width: 900px) {{
        .breaking-banner .bb-text {{
            overflow: hidden;
            text-overflow: initial;
            white-space: nowrap;
        }}
    }}

    .new-dot {{ color: #EF4444; font-size: 0.65em; vertical-align: middle; margin-right: 3px; animation: hot-pulse 1.3s ease-in-out infinite; }}
    @keyframes hot-pulse {{ 0%,100% {{ opacity:1; transform:scale(1); }} 50% {{ opacity:0.2; transform:scale(0.55); }} }}
    .trust-badge {{ color: #4CAF50; font-size: 0.65em; vertical-align: middle; margin-right: 2px; }}

    /* - Clusters - */
    .cluster {{
        margin-bottom: 16px; padding: 10px 12px 4px 14px;
        border-left: 4px solid var(--nuzu-border);
        border-top: 1px solid rgba(217,119,6,0.40);
        border-bottom: 1px solid var(--nuzu-border);
        background: var(--nuzu-card); cursor: pointer;
        box-shadow: inset 4px 0 0 rgba(217,119,6,0.22);
    }}
    .cluster-header {{ margin-bottom: 6px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .cluster-badge {{
        background: linear-gradient(135deg, #78350F 0%, #D97706 100%);
        color: #FFF7ED;
        font-size: 0.72em; padding: 2px 9px; border-radius: 10px;
        font-weight: bold; letter-spacing: 0.05em; flex-shrink: 0;
        border: 1px solid rgba(217,119,6,0.55);
        box-shadow: 0 1px 5px rgba(217,119,6,0.30);
        text-shadow: 0 1px 2px rgba(0,0,0,0.4);
    }}
    /* "UPDATED" badge — appears when a fresh source has joined an older cluster */
    .cluster-updated-badge {{
        background: linear-gradient(135deg, #14532D 0%, #22C55E 100%);
        color: #F0FDF4;
        font-size: 0.68em; padding: 2px 8px; border-radius: 10px;
        font-weight: 800; letter-spacing: 0.08em; flex-shrink: 0;
        border: 1px solid rgba(34,197,94,0.55);
        box-shadow: 0 1px 5px rgba(34,197,94,0.30);
        text-shadow: 0 1px 2px rgba(0,0,0,0.3);
        animation: nuzu-updated-pulse 2.5s ease-in-out infinite;
    }}
    @keyframes nuzu-updated-pulse {{
        0%, 100% {{ box-shadow: 0 1px 5px rgba(34,197,94,0.30); }}
        50%      {{ box-shadow: 0 1px 10px rgba(34,197,94,0.65); }}
    }}
    /* "Biggest Stories — Yesterday" block inside Recent columns */
    .yesterday-top-wrap {{
        margin-top: 14px; padding-top: 10px;
        border-top: 1px dashed var(--nuzu-border);
    }}
    .yesterday-top-label {{
        font-size: 0.72em; font-weight: 700;
        letter-spacing: 0.08em; text-transform: uppercase;
        color: var(--nuzu-muted); margin-bottom: 8px;
        display: flex; align-items: center; gap: 6px;
    }}
    .yesterday-top-label .yt-dot {{
        display: inline-block; width: 7px; height: 7px; border-radius: 50%;
    }}
    .yesterday-top-item {{
        display: flex; align-items: flex-start; gap: 10px;
        padding: 6px 0;
        border-bottom: 1px solid rgba(40,55,80,0.25);
    }}
    .yesterday-top-item:last-child {{ border-bottom: none; }}
    .yesterday-top-item .yt-body {{
        flex: 1; min-width: 0; font-size: 0.88em; line-height: 1.45;
    }}
    .yesterday-top-item .yt-badge {{
        display: inline-block;
        background: rgba(30,79,216,0.18);
        color: var(--nuzu-light); font-size: 0.72em;
        padding: 1px 7px; border-radius: 8px; margin-right: 6px;
        border: 1px solid rgba(30,79,216,0.35);
        font-weight: 600; letter-spacing: 0.04em;
    }}
    .yesterday-top-item .yt-title {{ color: var(--nuzu-text); }}
    .yesterday-top-item .yt-source {{
        color: var(--nuzu-muted); font-size: 0.85em; margin-left: 4px;
    }}
    .cluster-lead {{ margin-bottom: 6px; }}
    .cluster-items-wrap {{ transition: none; }}
    .cluster-items-wrap.collapsed {{ display: none; }}
    .cluster-toggle-btn {{
        background: none; border: 1px solid var(--nuzu-border); border-radius: 10px;
        color: var(--nuzu-dim); font-size: 0.7em; padding: 2px 8px; cursor: pointer;
        letter-spacing: 0.03em; transition: color 0.15s, border-color 0.15s;
        margin-left: 4px; flex-shrink: 0;
    }}
    .cluster-toggle-btn:hover {{ color: var(--nuzu-white); border-color: var(--nuzu-muted); }}
    .cluster-toggle-btn.open {{ color: var(--nuzu-text); border-color: var(--nuzu-muted); }}
    .cluster-sources-line {{
        color: var(--nuzu-dim); font-size: 0.73em; margin-bottom: 6px;
        padding-bottom: 4px; border-bottom: 1px solid var(--nuzu-border);
    }}
    .cluster-item {{
        margin-bottom: 8px; padding-bottom: 8px;
        border-bottom: 1px solid var(--nuzu-border); line-height: 1.5;
    }}
    .cluster-item:last-child {{ border-bottom: none; margin-bottom: 0; }}
        /* bias bar removed */

    .cluster-item.seen-item {{ opacity: 0.55; }}

    /* - Article Links & Bookmark - */
    .link {{
        color: #4A7FD8; text-decoration: none;
        font-size: 0.76em; margin-left: 6px; cursor: pointer;
        transition: color 0.15s, background 0.15s, border-color 0.15s;
        padding: 2px 7px; border-radius: 3px;
        border: 1px solid rgba(30,79,216,0.25);
        background: rgba(30,79,216,0.07);
        font-family: 'Inter', Arial, sans-serif; font-weight: 500;
        letter-spacing: 0.02em;
    }}
    .link:hover {{ color: #fff; background: rgba(30,79,216,0.22); border-color: #1E4FD8; }}
    .bookmark-btn {{
        background: none; border: none; cursor: pointer;
        color: var(--nuzu-dim); font-size: 0.85em;
        padding: 6px 8px; min-width: 32px; min-height: 32px;
        transition: color 0.15s; vertical-align: middle;
        display: inline-flex; align-items: center; justify-content: center;
    }}
    .bookmark-btn:hover, .bookmark-btn.saved {{ color: #f0c040; }}
    @media (max-width: 900px) {{
        .bookmark-btn {{
            padding: 10px 12px; min-width: 44px; min-height: 44px;
            font-size: 1.05em;
        }}
    }}

    /* - Saved Articles Panel - */
    .saved-articles-panel {{
        position: fixed; top: 0; right: -420px; width: 400px; height: 100vh;
        background: var(--nuzu-navy); border-left: 2px solid var(--nuzu-blue);
        z-index: 2000; transition: right 0.3s ease; overflow-y: auto;
        box-shadow: -4px 0 20px rgba(0,0,0,0.5);
    }}
    .saved-articles-panel.open {{ right: 0; }}
    .saved-panel-header {{
        display: flex; align-items: center; justify-content: space-between;
        padding: 16px 20px; border-bottom: 1px solid var(--nuzu-border);
        position: sticky; top: 0; background: var(--nuzu-navy);
    }}
    .saved-panel-header h3 {{ font-size: 1em; color: var(--nuzu-white); font-weight: bold; }}
    .saved-panel-close {{
        background: none; border: none; cursor: pointer;
        color: var(--nuzu-muted); font-size: 1.2em; padding: 4px 8px;
    }}
    .saved-panel-close:hover {{ color: var(--nuzu-white); }}
    .saved-panel-list {{ padding: 16px 20px; }}
    .saved-panel-empty {{ color: var(--nuzu-dim); font-size: 0.88em; line-height: 1.8; }}
    .saved-item {{
        display: flex; align-items: flex-start; gap: 10px;
        padding: 10px 0; border-bottom: 1px solid var(--nuzu-border);
    }}
    .saved-item-title {{
        flex: 1; color: var(--nuzu-text); font-size: 0.88em;
        cursor: pointer; line-height: 1.5; text-decoration: none;
    }}
    .saved-item-title:hover {{ color: var(--nuzu-white); }}
    .saved-item-remove {{
        background: none; border: none; cursor: pointer;
        color: var(--nuzu-dim); font-size: 0.9em; flex-shrink: 0;
        padding: 2px 6px;
    }}
    .saved-item-remove:hover {{ color: #E74C3C; }}

    /* - In-App Reader removed: articles open in new tab - */

    /* - Pull-to-Refresh - */
    .ptr-indicator {{
        position: fixed; top: 48px; left: 50%; transform: translateX(-50%);
        background: var(--nuzu-blue); color: #fff;
        padding: 8px 20px; border-radius: 20px; font-size: 0.82em;
        font-weight: bold; z-index: 999; opacity: 0;
        transition: opacity 0.2s; pointer-events: none;
    }}
    .ptr-indicator.visible {{ opacity: 1; }}

    /* - Trending Topics - */
    .trend-tags-wrap {{ display: flex; flex-wrap: wrap; gap: 8px; padding-top: 4px; }}
    .trend-tag {{
        display: inline-flex; align-items: center; gap: 6px;
        border: 1px solid var(--nuzu-border); border-radius: 20px;
        padding: 4px 12px; text-decoration: none;
        transition: background 0.15s; background: var(--nuzu-card);
    }}
    .trend-tag:hover {{ background: var(--nuzu-border); }}
    .trend-word {{ color: var(--nuzu-text); font-size: 0.82em; font-weight: bold; }}
    .trend-count {{
        background: var(--nuzu-border); color: var(--nuzu-muted);
        font-size: 0.68em; padding: 1px 6px; border-radius: 8px; font-weight: bold;
    }}

    /* - Updated Ago - */
    .nav-updated-ago {{
        font-size: 0.65em; color: var(--nuzu-dim); margin-right: 8px;
        white-space: nowrap; flex-shrink: 0;
    }}

    /* - Search Hidden/Match - */
    .headline.search-hidden, .cluster.search-hidden {{ display: none !important; }}
    .headline.search-match {{ outline: 1px solid var(--nuzu-blue); }}

    /* - Light Mode - NUZU 2.3 "Ivory" (matches Argus Ivory): the same token names,
       light values. Every rule that reads a token follows automatically, so the
       old page of body.light-mode colour patches is gone. */
    body.light-mode {{
        background: #FFFFFF; color: #2B2B2B;
        --paper:   #FFFFFF;
        --paper-2: #F5F5F3;
        --paper-3: #EDEDEA;
        --paper-4: #E4E4E0;
        --paper-rgb: 255,255,255;
        --rule:    #DEDEDA;
        --rule-2:  #C4C4BF;
        --ink-1:   #111111;   /* 18.9:1 */
        --ink-2:   #2B2B2B;   /* 14.4:1 */
        --ink-3:   #565656;   /*  7.4:1 */
        --ink-4:   #666666;   /*  5.7:1 */
        --tint:    0,0,0;
        --accent:    #111111;
        --accent-hi: #000000;
        --on-accent: #FFFFFF;
        --live:     #C62828;
        --on-live:  #FFFFFF;
        --live-ink: #B3261E;
        --gold:     #8A6400;
        --sec-us:       #C4231A;
        --sec-mideast:  #B4530A;
        --sec-world:    #0B7A70;
        --sec-tech:     #3555D6;
        --sec-business: #8A6400;
        --sec-sports:   #13803F;
        --sec-culture:  #8E3AB8;
        --trust-hi:  #166534;
        --trust-mid: #92400E;
        --trust-lo:  #B91C1C;
    }}
    /* Light-mode NUZU wordmark: invert gradient to dark colors so it's readable */

    /* - Float Mode Button - */
    .float-mode-btn {{
        display: none;
        position: fixed; bottom: 20px; right: 16px; z-index: 2000;
        background: var(--nuzu-card); color: var(--nuzu-white);
        border: 1px solid var(--nuzu-border);
        border-radius: 50px; padding: 8px 14px;
        font-size: 0.78em; font-weight: bold;
        cursor: pointer; box-shadow: 0 2px 10px rgba(0,0,0,0.5);
        transition: background 0.2s, color 0.2s; user-select: none;
    }}
    @media (max-width: 900px) {{ .float-mode-btn {{ display: block; }} }}

    /* - Professional Footer Styles - */
    .site-footer {{
        margin-top: 50px;
        background: var(--nuzu-navy);
        border-top: 3px solid var(--nuzu-blue);
        color: var(--nuzu-muted);
        font-size: 0.85em;
        padding: 0;
    }}
    .back-to-top-btn {{
        display: block; margin: 0 auto;
        background: none; border: 0;
        color: var(--nuzu-muted); font-size: 0.9em;
        padding: 18px 24px; cursor: pointer;
        letter-spacing: 0.06em; text-transform: uppercase;
        transition: color 0.18s; width: 100%;
        border-bottom: 1px solid var(--nuzu-border);
    }}
    .back-to-top-btn:hover {{ color: var(--nuzu-white); background: var(--nuzu-card); }}
    .footer-masthead {{
        max-width: 1400px; margin: 0 auto;
        padding: 36px 32px 28px 32px;
        display: flex; flex-direction: column; gap: 18px;
    }}
    .footer-logo-block {{ display: flex; align-items: center; gap: 14px; }}
    .footer-logo-nz {{
        display: inline-flex; align-items: center; justify-content: center;
        width: 52px; height: 52px; background: var(--nuzu-blue);
        color: #fff; font-size: 1.3em; font-weight: 900;
        border-radius: 6px; flex-shrink: 0; letter-spacing: 0.08em;
    }}
    .footer-logo-text strong {{ display: block; font-size: 1.1em; color: var(--nuzu-white); letter-spacing: 0.03em; }}
    .footer-logo-text span {{ font-size: 0.82em; color: var(--nuzu-muted); font-style: italic; }}
    .footer-mission {{ max-width: 760px; line-height: 1.7; color: var(--nuzu-muted); font-size: 0.88em; }}
    .footer-donate-wrap {{ display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }}
    .footer-donate-label {{ color: var(--nuzu-dim); font-size: 0.82em; }}
    .footer-donate-btn {{
        display: inline-block; padding: 10px 24px;
        background: var(--nuzu-blue); color: var(--on-accent) !important;
        font-weight: bold; text-decoration: none;
        border-radius: 4px; font-size: 0.88em;
        letter-spacing: 0.04em; transition: background 0.18s;
    }}
    .footer-donate-btn:hover {{ background: var(--nuzu-blue-l); }}
    .footer-divider {{ border: 0; height: 1px; background: var(--nuzu-border); margin: 0; }}
    .footer-grid {{
        max-width: 1400px; margin: 0 auto; padding: 32px;
        display: grid; grid-template-columns: repeat(4, 1fr); gap: 32px;
    }}
    @media (max-width: 900px) {{ .footer-grid {{ grid-template-columns: repeat(2, 1fr); gap: 24px; padding: 24px 18px; }} }}
    @media (max-width: 520px) {{ .footer-grid {{ grid-template-columns: 1fr; }} }}
    .footer-col h3 {{
        font-size: 0.78em; font-weight: bold; letter-spacing: 0.1em;
        text-transform: uppercase; color: var(--nuzu-text);
        margin-bottom: 14px; padding-bottom: 6px;
        border-bottom: 1px solid var(--nuzu-border);
    }}
    .footer-col ul {{ list-style: none; margin: 0; padding: 0; }}
    .footer-col ul li {{ margin-bottom: 8px; }}
    .footer-col ul li a {{ color: var(--nuzu-muted); text-decoration: none; font-size: 0.84em; transition: color 0.15s; }}
    .footer-col ul li a:hover {{ color: var(--nuzu-white); }}
    .footer-social {{
        max-width: 1400px; margin: 0 auto; padding: 22px 32px;
        display: flex; align-items: center; gap: 20px; flex-wrap: wrap;
    }}
    .footer-social-label {{ font-size: 0.78em; font-weight: bold; letter-spacing: 0.08em; text-transform: uppercase; color: var(--nuzu-text); }}
    .footer-social-icons {{ display: flex; gap: 10px; }}
    .social-icon {{
        display: inline-flex; align-items: center; justify-content: center;
        width: 36px; height: 36px; border: 1px solid var(--nuzu-border);
        border-radius: 50%; color: var(--nuzu-muted); text-decoration: none;
        font-size: 0.85em; font-weight: bold;
        transition: border-color 0.15s, color 0.15s, background 0.15s;
    }}
    .social-icon:hover {{ border-color: var(--nuzu-white); color: var(--nuzu-white); background: var(--nuzu-card); }}
    .footer-stay-informed {{
        max-width: 1400px; margin: 0 auto; padding: 0 32px 24px 32px;
        display: flex; align-items: center; gap: 16px; flex-wrap: wrap;
    }}
    .footer-si-label {{ font-size: 0.78em; font-weight: bold; letter-spacing: 0.08em; text-transform: uppercase; color: var(--nuzu-text); }}
    .footer-si-links {{ display: flex; gap: 10px; flex-wrap: wrap; }}
    .footer-app-btn {{
        display: inline-block; padding: 7px 14px;
        border: 1px solid var(--nuzu-border); border-radius: 20px;
        color: var(--nuzu-muted); text-decoration: none; font-size: 0.78em;
        transition: border-color 0.15s, color 0.15s;
    }}
    .footer-app-btn:hover {{ border-color: var(--nuzu-muted); color: var(--nuzu-white); }}
    .footer-bottom {{ max-width: 1400px; margin: 0 auto; padding: 22px 32px 40px 32px; text-align: center; }}
    .footer-copyright {{ font-size: 0.82em; color: var(--nuzu-dim); margin-bottom: 6px; }}
    .footer-update {{ font-size: 0.76em; color: var(--nuzu-dim); margin-bottom: 14px; }}
    .footer-bottom-links {{ display: flex; flex-wrap: wrap; justify-content: center; gap: 6px 18px; margin-bottom: 16px; }}
    .footer-bottom-links a {{ color: var(--nuzu-dim); text-decoration: none; font-size: 0.78em; transition: color 0.15s; }}
    .footer-bottom-links a:hover {{ color: var(--nuzu-white); }}
    .footer-disclaimer {{ font-size: 0.73em; color: var(--nuzu-dim); line-height: 1.6; max-width: 800px; margin: 0 auto; }}
    .newsletter-form {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 6px; }}
    .newsletter-form input[type="email"] {{
        flex: 1; min-width: 200px; padding: 8px 14px;
        border-radius: 4px; border: 1px solid var(--nuzu-border);
        background: var(--nuzu-dark); color: var(--nuzu-white);
        font-size: 0.88em; outline: none;
    }}
    .newsletter-form input[type="email"]:focus {{ border-color: var(--nuzu-blue); }}
    .newsletter-form input[type="email"]::placeholder {{ color: var(--nuzu-dim); }}
    .newsletter-form button {{
        padding: 8px 18px; border-radius: 4px; border: none;
        background: var(--nuzu-blue); color: #fff;
        font-size: 0.88em; font-weight: bold; cursor: pointer; transition: background 0.15s;
    }}
    .newsletter-form button:hover {{ background: var(--nuzu-blue-l); }}
    .newsletter-msg {{ font-size: 0.8em; margin-top: 4px; }}
    .homepage-wrap {{ margin-top: 22px; text-align: center; }}
    .set-homepage-btn {{
        background: none; border: 1px solid var(--nuzu-border); border-radius: 20px;
        color: var(--nuzu-muted); font-size: 0.78em; padding: 6px 16px; cursor: pointer;
        transition: border-color 0.15s, color 0.15s; letter-spacing: 0.03em;
    }}
    .set-homepage-btn:hover {{ border-color: var(--nuzu-muted); color: var(--nuzu-white); }}
    .homepage-instructions {{
        margin-top: 14px; padding: 14px 18px;
        background: var(--nuzu-card); border: 1px solid var(--nuzu-border);
        border-radius: 6px; font-size: 0.8em; color: var(--nuzu-muted);
        line-height: 1.9; text-align: left; display: inline-block; max-width: 560px;
    }}
    .homepage-instructions code {{ color: var(--nuzu-light); font-size: 0.9em; }}
    .hp-browser {{ display: block; }}

    /* - Waiting Room Overlay (hidden by default) - */
    #wr-overlay {{
        display: none;
        position: fixed;
        inset: 0;
        z-index: 3000;
        background: #000;
        flex-direction: column;
    }}
    #wr-overlay.wr-open {{ display: flex; }}

    #wr-header {{
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 0 16px;
        background: var(--nuzu-navy);
        border-bottom: 2px solid var(--nuzu-blue);
        flex-shrink: 0;
        height: 44px;
        gap: 12px;
    }}
    #wr-header-left {{ display: flex; align-items: center; gap: 14px; flex: 1; min-width: 0; }}
    #wr-title {{
        font-size: 0.88em; font-weight: 900; letter-spacing: 0.06em;
        color: var(--nuzu-white); flex-shrink: 0;
    }}
    #wr-subtitle {{
        font-size: 0.72em; color: var(--nuzu-muted);
        overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }}
    #wr-close-btn {{
        background: var(--nuzu-blue); border: none; border-radius: 4px;
        color: #fff; font-size: 0.78em; font-weight: bold;
        padding: 6px 16px; cursor: pointer; flex-shrink: 0;
        letter-spacing: 0.04em; transition: background 0.15s;
    }}
    #wr-close-btn:hover {{ background: var(--nuzu-blue-l); }}
    #wr-close-btn kbd {{
        background: rgba(255,255,255,0.15); border-radius: 3px;
        padding: 1px 5px; font-size: 0.85em; font-family: monospace;
    }}

    /* - Waiting Room Grid: JS-packed viewport fill, overflow-cropped tiles - */
    #wr-grid {{
        flex: 1;
        display: grid;
        gap: 3px;
        background: #0a0a0a;
        padding: 3px;
        overflow: hidden;
    }}
    .wr-cell {{
        position: relative;
        background: #0a0a0a;
        overflow: hidden;
        border-radius: 2px;
        cursor: pointer;
        transition: outline 0.15s;
    }}
    .wr-cell:hover {{ outline: 2px solid var(--nuzu-blue); outline-offset: -2px; }}
    .wr-cell.wr-audio-active {{ outline: 3px solid var(--nuzu-blue); outline-offset: -3px; }}
    .wr-cell iframe {{
        /* JS applies transform:scale() to zoom out black bars — defaults safe */
        position: relative;
        width: 100%; height: 100%;
        border: none; display: block;
        transform-origin: 50% 50%;
        pointer-events: all;
    }}
    .wr-cell-num {{
        position: absolute; top: 6px; left: 8px;
        background: rgba(0,0,0,0.65); color: rgba(255,255,255,0.7);
        font-size: 0.62em; padding: 2px 7px; border-radius: 10px;
        font-weight: bold; letter-spacing: 0.06em;
        pointer-events: none; user-select: none; z-index: 1;
    }}

    /* - Mobile: Most Reported On full-width makeover - */
    @media (max-width: 900px) {{
        .top-stories-2col {{
            flex-direction: column;
            gap: 0;
        }}
        .ts-col {{
            width: 100%;
            padding: 0 !important;
        }}
        .ts-divider-left {{
            border-left: none !important;
            border-top: 1px solid var(--nuzu-border);
            padding-top: 12px !important;
            margin-top: 12px;
        }}
        .top-story-card {{
            padding: 12px 14px;
            margin-bottom: 10px;
        }}
        .top-story-card .ts-headline {{
            font-size: 1em;
            line-height: 1.55;
            display: block;
            margin-top: 4px;
        }}
        .ts-section-tag {{
            font-size: 0.68em !important;
        }}
        .ts-badge {{
            font-size: 0.68em !important;
        }}
        .ts-link.mro-jump {{
            display: block;
            margin-top: 4px;
            margin-left: 0;
            font-size: 0.78em;
        }}
        .top-stories-strip {{
            padding: 0 12px;
        }}
        .top-stories-title {{
            font-size: 0.68em;
        }}
        /* Better tap targets for mobile headlines */
        .headline {{
            margin-bottom: 16px;
            padding-bottom: 12px;
        }}
        .link {{
            font-size: 0.9em;
            padding: 2px 6px;
        }}
        .bookmark-btn {{
            font-size: 1em;
            padding: 2px 8px;
        }}
        /* Mobile cluster improvements */
        .cluster {{
            padding: 12px 12px 6px 12px;
        }}
        /* Mobile search bar */
        .search-bar-wrap {{
            padding: 10px 12px;
            gap: 8px;
        }}
        .search-bar-wrap input {{
            font-size: 16px !important; /* prevent iOS zoom */
        }}
        /* Tighten nav on mobile */
        .sticky-nav a.nav-link {{
            padding: 0 8px;
            font-size: 0.72em;
        }}
        /* 2.7 (the user, 19 Dec: on a phone the tabs stopped after Middle East, with no fast way to the rest):
           the tab row wraps, so US, Mid East, World, Science, Business, Sports and Culture all show at once */
        .sticky-nav-tabs {{
            height: auto; min-height: 34px; flex-wrap: wrap; white-space: normal;
            overflow: visible; row-gap: 0; padding: 2px 6px 2px 10px;
        }}
        .sticky-nav a.nav-link {{ height: 32px; line-height: 32px; }}
        .sticky-nav .site-name {{ height: 32px; line-height: 32px; }}
        .sticky-nav a.nav-link.nav-tech .nl-long {{ display: none; }}
        .sticky-nav a.nav-link.nav-tech .nl-short {{ display: inline; }}
    }}
    .sticky-nav a.nav-tech .nl-short {{ display: none; }}

    /* - PWA / Play Store: prevent text size adjust - */
    html {{
        -webkit-text-size-adjust: 100%;
        text-size-adjust: 100%;
    }}

    /* - Waiting Room: mobile shows 2×5 grid (portrait) - */
    @media (max-width: 900px) {{
        #wr-grid {{
            grid-template-columns: repeat(2, 1fr);
            grid-template-rows: repeat(5, 1fr);
        }}
        #wr-subtitle {{ display: none; }}
    }}

    /* - Share Button - */
    .share-btn {{
        background: none; border: none; cursor: pointer;
        color: var(--nuzu-dim); font-size: 0.85em;
        padding: 6px 8px; min-width: 32px; min-height: 32px;
        transition: color 0.15s; vertical-align: middle;
        display: none;
        align-items: center; justify-content: center;
    }}
    .share-btn:hover {{ color: var(--nuzu-light); }}
    @supports (display: grid) {{
        .share-btn {{ display: inline-flex; }}
    }}
    /* Only show natively if Web Share API is available -
       JS will add class 'share-api-available' to body */
    body:not(.share-api-available) .share-btn {{ display: none !important; }}
    @media (max-width: 900px) {{
        .share-btn {{
            padding: 10px 12px; min-width: 44px; min-height: 44px;
            font-size: 1.05em;
        }}
    }}

    /* - Mobile Bottom Navigation Bar - */
    .nuzu-bottom-nav {{
        display: none;
        position: fixed; bottom: 0; left: 0; right: 0; z-index: 1001;
        background: var(--nuzu-navy);
        border-top: 2px solid var(--nuzu-blue);
        height: 58px;
        padding: 0;
        justify-content: space-around;
        align-items: stretch;
        box-shadow: 0 -2px 12px rgba(0,0,0,0.4);
        overflow-x: auto;
        scrollbar-width: none;
    }}
    .nuzu-bottom-nav::-webkit-scrollbar {{ display: none; }}
    @media (max-width: 900px) {{
        .nuzu-bottom-nav {{ display: flex; }}
        body {{ padding-bottom: 58px; }}
    }}
    .nuzu-bottom-nav-item {{
        display: flex; flex-direction: column; align-items: center;
        justify-content: center; gap: 2px; flex: 0 0 auto; min-width: 52px;
        color: var(--nuzu-muted); text-decoration: none;
        font-size: 0.52em; font-weight: bold; letter-spacing: 0.04em;
        text-transform: uppercase; cursor: pointer; border: none;
        background: none; padding: 0 6px; transition: color 0.15s;
        -webkit-tap-highlight-color: transparent;
        white-space: nowrap;
    }}
    .nuzu-bottom-nav-item:hover,
    .nuzu-bottom-nav-item.active {{ color: var(--nuzu-white); }}
    .nuzu-bottom-nav-item.active .bnav-icon {{ color: var(--nuzu-blue); }}
    .bnav-icon {{
        font-size: 1.5em; line-height: 1;
        transition: color 0.15s, transform 0.15s;
    }}
    .nuzu-bottom-nav-item:active .bnav-icon {{ transform: scale(0.88); }}
    .bnav-saved-badge {{
        display: none; position: absolute;
        top: 6px; right: calc(50% - 22px);
        background: var(--nuzu-blue); color: #fff;
        font-size: 0.55em; padding: 1px 5px;
        border-radius: 8px; min-width: 16px; text-align: center;
        font-weight: bold;
    }}
    .bnav-saved-wrap {{ position: relative; display: flex; flex-direction: column; align-items: center; gap: 3px; width: 100%; height: 100%; justify-content: center; }}

    /* - Float button: push up above bottom nav on mobile - */
    @media (max-width: 900px) {{
        .float-mode-btn {{ bottom: 68px !important; }}
    }}

    /* - Swipe hint animation (first visit only) - */
    @keyframes swipeHint {{
        0%   {{ transform: translateX(0); opacity: 1; }}
        40%  {{ transform: translateX(48px); opacity: 0.4; }}
        60%  {{ transform: translateX(48px); opacity: 0.4; }}
        100% {{ transform: translateX(0); opacity: 1; }}
    }}
    .swipe-hint {{ animation: swipeHint 1.4s ease 2s 2 both; }}


    /* -─ FIX 6: Equal-height card columns -─ */
    .section-col-card {{
        border: 1px solid var(--nuzu-border);
        border-radius: 6px;
        padding: 14px 16px;
        min-height: 160px;
        display: flex;
        flex-direction: column;
    }}
    .section-col-label {{
        font-size: 0.63em; font-weight: 800; letter-spacing: 0.11em;
        text-transform: uppercase; margin-bottom: 8px; padding-bottom: 6px;
        border-bottom: 1px solid var(--nuzu-border);
        display: flex; align-items: center; gap: 6px;
    }}
    .scl-dot {{ width: 6px; height: 6px; border-radius: 50%; flex-shrink: 0; }}
    .scl-breaking {{ color: #E06060; }}
    .scl-daily    {{ color: var(--nuzu-muted); }}
    .section-col-inner {{ flex: 1; overflow: hidden; }}
    .container.equal-cols {{ align-items: stretch; }}
    .container.equal-cols .column {{ display: flex; flex-direction: column; }}
    .container.equal-cols .column .section-col-card {{ flex: 1; }}

    /* -─ FIX 7: Per-section card tints + hover colors -─ */
        
    /* Horoscope and comic styles removed with those sections (NUZU 2.3). */
    /* ═══════════════════════════════════════════════════════════════
       VIDEO FEED COUNTRY LABELS
    ═══════════════════════════════════════════════════════════════ */
    .youtube-inset {{ position: relative; }}
 
    /* Main-page desktop labels */
    .feed-country-label {{
        position: absolute;
        bottom: 7px;
        left: 7px;
        background: rgba(0, 0, 0, 0.58);
        color: rgba(255,255,255,0.88);
        font-family: 'Inter', Arial, sans-serif;
        font-size: 0.58em;
        font-weight: 700;
        letter-spacing: 0.10em;
        text-transform: uppercase;
        padding: 3px 8px;
        border-radius: 3px;
        pointer-events: none;
        user-select: none;
        backdrop-filter: blur(3px);
        -webkit-backdrop-filter: blur(3px);
        transition: opacity 0.2s;
        z-index: 2;
    }}
    .youtube-inset:hover .feed-country-label {{ opacity: 0.35; }}
    @media (max-width: 900px) {{ .feed-country-label {{ display: none !important; }} }}

    /* Click-to-solo audio button (Party Portal-style, one stream unmuted at a time) */
    .youtube-inset .nz-audio-btn {{
        position: absolute; top: 7px; right: 7px; z-index: 3;
        min-width: 30px; height: 24px; padding: 0 7px;
        display: flex; align-items: center; justify-content: center;
        background: rgba(0,0,0,0.60); color: #fff;
        border: 1px solid rgba(255,255,255,0.18); border-radius: 20px;
        font-size: 12px; line-height: 1; cursor: pointer; opacity: 0.55;
        backdrop-filter: blur(3px); -webkit-backdrop-filter: blur(3px);
        transition: background 0.15s, border-color 0.15s, opacity 0.15s;
    }}
    .youtube-inset:hover .nz-audio-btn {{ opacity: 1; }}
    .youtube-inset .nz-audio-btn:hover {{ background: rgba(30,79,216,0.85); border-color: var(--nuzu-blue); }}
    .youtube-inset .nz-audio-btn.nz-on {{ background: var(--nuzu-blue); border-color: var(--nuzu-blue); opacity: 1; box-shadow: 0 0 10px rgba(30,79,216,0.55); }}
    @media (max-width: 900px) {{ .youtube-inset .nz-audio-btn {{ opacity: 1; }} }}
 
    /* Waiting-room cell number now repurposed as country name - styled wider */
    #wr-grid .wr-cell-num {{
        font-size: 0.66em;
        letter-spacing: 0.06em;
        padding: 3px 9px;
        min-width: 60px;
        text-align: center;
    }}

    /* ── Source reliability pip ── */
    .src-tier-pip {{
        display: inline-block; width: 7px; height: 7px; border-radius: 50%;
        vertical-align: middle; margin: 0 3px 1px 0; flex-shrink: 0; opacity: 0.9;
    }}

    /* ── Hot timestamp turns red ── */
    .ts-hot {{ color: #ef4444 !important; font-weight: 700; }}

    /* ── Cluster trust bar ── */
    .cluster-trust-line {{
        display: flex; align-items: center; gap: 6px;
        margin: 3px 0 7px 0; font-size: 0.70em;
    }}
    .cluster-trust-bar-bg {{
        width: 80px; height: 4px; background: var(--nuzu-border);
        border-radius: 2px; overflow: hidden; flex-shrink: 0;
    }}
    .cluster-trust-bar-fill {{ height: 100%; border-radius: 2px; }}
    .cluster-trust-pct {{ font-weight: 800; }}
    .cluster-trust-label {{ color: var(--nuzu-dim); }}

    /* ── Cluster source pills ── */
    .cluster-src-pills {{ display: inline-flex; gap: 4px; flex-wrap: wrap; align-items: center; }}
    .cluster-src-pill {{
        font-size: 0.60em; font-weight: 600; padding: 1px 6px; border-radius: 8px;
        background: rgba(30,79,216,0.13); border: 1px solid rgba(30,79,216,0.28);
        color: var(--nuzu-light); white-space: nowrap;
    }}

    /* ── Enhanced cluster-badge glow ── */
    .cluster-badge {{
        background: linear-gradient(135deg,#78350F 0%,#D97706 100%);
        color: #FFF7ED; font-size: 0.76em; padding: 3px 12px;
        border-radius: 10px; font-weight: 800; letter-spacing: 0.06em; flex-shrink: 0;
        border: 1px solid rgba(217,119,6,0.70);
        box-shadow: 0 0 14px rgba(217,119,6,0.55), 0 2px 6px rgba(0,0,0,0.3);
        text-shadow: 0 1px 2px rgba(0,0,0,0.4);
    }}

    /* ═══════════════════════════════════════════════════════════════
       CLUSTER / MRO SOURCE THUMBNAILS (Google s2 favicons)
       ═══════════════════════════════════════════════════════════════ */
    .nuzu-thumb {{
        display: inline-flex;
        align-items: center;
        justify-content: center;
        flex-shrink: 0;
        background: var(--nuzu-dark);
        border: 1px solid var(--nuzu-border);
        border-radius: 8px;
        overflow: hidden;
        box-shadow: 0 1px 3px rgba(0,0,0,0.35);
        user-select: none;
    }}
    .nuzu-thumb img {{
        width: 100%;
        height: 100%;
        object-fit: contain;
        padding: 14%;
        display: block;
    }}
    .nuzu-thumb-letter {{
        font-family: 'Inter', Arial, sans-serif;
        font-weight: 800;
        color: var(--nuzu-white);
        background: linear-gradient(135deg, rgba(30,79,216,0.30) 0%, rgba(30,79,216,0.12) 100%);
        border-color: rgba(30,79,216,0.35);
        text-transform: uppercase;
    }}
    /* Medium thumb = cluster leads */
    .nuzu-thumb-md {{ width: 44px; height: 44px; font-size: 1.05em; }}
    /* Small thumb = MRO cards */
    .nuzu-thumb-sm {{ width: 36px; height: 36px; font-size: 0.92em; }}

    /* Cluster layout with thumb: image on left, body fills remaining */
    .cluster.cluster-with-thumb {{
        display: flex;
        align-items: flex-start;
        gap: 12px;
    }}
    .cluster .cluster-body {{
        flex: 1;
        min-width: 0;
    }}
    /* MRO cards: thumb left, content right */
    .top-story-card.mro-card {{
        display: flex;
        align-items: center;
        gap: 10px;
    }}
    .mro-card .mro-body {{
        flex: 1;
        min-width: 0;
    }}
    @media (max-width: 900px) {{
        .nuzu-thumb-md {{ width: 40px; height: 40px; }}
        .nuzu-thumb-sm {{ width: 34px; height: 34px; }}
        .cluster.cluster-with-thumb {{ gap: 10px; }}
    }}

    /* ═══════════════════════════════════════════════════════════════
       CLUSTERS STAND OUT MORE (polish)
       ═══════════════════════════════════════════════════════════════ */
    .cluster {{
        border-left-width: 5px !important;
        border-radius: 6px;
        box-shadow:
            inset 5px 0 0 rgba(217,119,6,0.22),
            0 2px 6px rgba(0,0,0,0.22),
            0 0 0 1px rgba(217,119,6,0.10);
        transition: transform 0.14s ease, box-shadow 0.14s ease;
    }}
    .cluster:hover {{
        transform: translateY(-1px);
        box-shadow:
            inset 5px 0 0 rgba(217,119,6,0.38),
            0 4px 10px rgba(0,0,0,0.30),
            0 0 0 1px rgba(217,119,6,0.18);
    }}

    /* ═══════════════════════════════════════════════════════════════
       TRUST INDICATORS — MORE VISIBLE
       ═══════════════════════════════════════════════════════════════ */
    .cluster-trust-line {{
        font-size: 0.80em !important;
        margin: 6px 0 10px 0 !important;
        gap: 8px !important;
    }}
    .cluster-trust-bar-bg {{
        width: 130px !important;
        height: 8px !important;
        border-radius: 4px !important;
        box-shadow: inset 0 1px 2px rgba(0,0,0,0.35);
    }}
    .cluster-trust-bar-fill {{
        border-radius: 4px !important;
        box-shadow: 0 0 6px rgba(34,197,94,0.45);
    }}
    .cluster-trust-pct {{
        font-size: 1.02em !important;
        font-weight: 900 !important;
        letter-spacing: 0.02em;
    }}
    .cluster-trust-label {{
        font-size: 0.92em !important;
    }}
    .src-tier-pip {{
        width: 9px !important;
        height: 9px !important;
        box-shadow: 0 0 4px currentColor;
        opacity: 1 !important;
    }}

    /* ═══════════════════════════════════════════════════════════════
       PROGRESSIVE LOADING — section-level content-visibility only.
       content-visibility:auto was previously applied to .cluster /
       .headline / .cluster-item with fixed intrinsic-size hints
       (180px / 64px / 44px). Those hints assumed no article summaries.
       Adding variable-length summaries made actual element heights
       diverge from the hints, causing layout estimation errors of
       thousands of pixels — so scroll-to-anchor and MRO jump links
       landed in wrong sections. Removed from individual items.
       Section-level content-visibility on .section-wrap (with
       "auto" intrinsic size) is preserved for paint-deferral.
       ═══════════════════════════════════════════════════════════════ */

    /* ═══════════════════════════════════════════════════════════════
       APP-LIKE POLISH
       ═══════════════════════════════════════════════════════════════ */
    html {{ scroll-behavior: smooth; }}
    @media (prefers-reduced-motion: reduce) {{ html {{ scroll-behavior: auto; }} }}
    body {{
        -webkit-tap-highlight-color: transparent;
        overscroll-behavior-y: contain;
    }}
    button, .link, .cluster, .headline, .mro-card,
    .set-homepage-btn, .trend-tag, .footer-app-btn, .social-icon {{
        -webkit-tap-highlight-color: transparent;
    }}
    button:active, .link:active, .cluster:active,
    .mro-card:active, .footer-app-btn:active {{
        transform: scale(0.98);
    }}
    /* Pointer: subtle focus ring for keyboard users only */
    :focus:not(:focus-visible) {{ outline: none; }}
    :focus-visible {{
        outline: 2px solid var(--nuzu-blue);
        outline-offset: 2px;
        border-radius: 3px;
    }}

    /* Safe-area padding so PWA on iOS doesn't hide content under notch/home bar.
       IMPORTANT: must ADD the notch inset on top of the existing nav-clearance
       (48px desktop / 72px mobile two-row nav) — not replace it, or the sticky
       nav will crop the hero wordmark. */
    @supports (padding: env(safe-area-inset-top)) {{
        body {{
            padding-top: calc(48px + env(safe-area-inset-top));
            padding-bottom: env(safe-area-inset-bottom);
        }}
        @media (max-width: 900px) {{
            body {{
                padding-top: calc(var(--nz-navh, 72px) + env(safe-area-inset-top));   /* 2.7 */
            }}
        }}
    }}

    /* ═══════════════════════════════════════════════════════════════
       PWA INSTALL BUTTON (shown only when beforeinstallprompt fires)
       ═══════════════════════════════════════════════════════════════ */
    .pwa-install-btn {{
        display: none;
        position: fixed;
        right: 16px;
        bottom: 84px;
        z-index: 1800;
        background: linear-gradient(135deg, #1E4FD8 0%, #4A7FD8 100%);
        color: #fff;
        border: 1px solid rgba(255,255,255,0.18);
        border-radius: 999px;
        padding: 11px 18px 11px 16px;
        font-weight: 800;
        font-size: 0.82em;
        letter-spacing: 0.03em;
        cursor: pointer;
        box-shadow: 0 6px 22px rgba(30,79,216,0.55), 0 2px 5px rgba(0,0,0,0.3);
        transition: transform 0.15s, box-shadow 0.15s;
        display: none;
        align-items: center;
        gap: 8px;
    }}
    .pwa-install-btn.pwa-install-visible {{ display: inline-flex; }}
    .pwa-install-btn:hover {{ transform: translateY(-1px); box-shadow: 0 10px 28px rgba(30,79,216,0.65); }}
    .pwa-install-btn .pwa-icon {{ font-size: 1.1em; }}
    @media (max-width: 900px) {{
        .pwa-install-btn {{ right: 12px; bottom: 92px; padding: 10px 16px; font-size: 0.78em; }}
    }}

    /* ── Updated-ago prominent ── */
    .nav-updated-ago {{
        font-size: 0.70em; color: var(--nuzu-light); font-weight: 700;
        letter-spacing: 0.03em; white-space: nowrap; padding: 2px 9px;
        background: rgba(30,79,216,0.13); border-radius: 10px;
        border: 1px solid rgba(30,79,216,0.22); margin-right: 4px;
    }}

    /* ── Mobile video nav toggle (mobile only) ── */
    .mobile-vid-toggle-wrap {{
        display: none; align-items: center; gap: 5px;
        padding: 0 6px; border-radius: 6px;
        background: rgba(30,79,216,0.12); border: 1px solid rgba(30,79,216,0.25);
        height: 26px; flex-shrink: 0;
    }}
    .mobile-vid-label {{
        font-size: 0.66em; font-weight: 700; text-transform: uppercase;
        letter-spacing: 0.06em; color: var(--nuzu-light); white-space: nowrap;
    }}
    /* Mobile-only "Theme" label — sits inline next to the light/dark toggle.
       Desktop shows "Light" (light-toggle-label), mobile shows "Theme". */
    .mobile-light-label {{
        display: none;
        font-size: 0.66em; font-weight: 700; text-transform: uppercase;
        letter-spacing: 0.06em; color: var(--nuzu-light); white-space: nowrap;
        flex-shrink: 0;
    }}
    @media (max-width: 900px) {{
        .mobile-vid-toggle-wrap {{ display: flex; }}
        .mobile-light-label {{ display: inline-block; }}
    }}

    /* ── Mobile section video wraps ── */
    .mobile-section-video-wrap {{
        display: none; position: relative;
        width: 100%; aspect-ratio: 16/9; overflow: hidden;
        background: #000; border-bottom: 2px solid var(--nuzu-border);
    }}
    .mobile-section-video-wrap iframe {{ width: 100%; height: 100%; border: none; display: block; }}
    .msv-label {{
        position: absolute; bottom: 6px; left: 8px;
        font-size: 0.60em; font-weight: 700; letter-spacing: 0.08em;
        text-transform: uppercase; color: rgba(255,255,255,0.85);
        background: rgba(0,0,0,0.55); padding: 2px 7px; border-radius: 3px;
        pointer-events: none; z-index: 2;
    }}
    @media (max-width: 900px) {{
        .mobile-section-video-wrap {{ display: block; }}
        .mobile-section-video-wrap.msv-killed {{ display: none !important; }}
    }}

    /* ── Source key legend popover ── */
    .src-key-bar {{
        max-width: 1400px; margin: 0 auto 6px; padding: 0 20px;
        display: flex; align-items: center; gap: 6px; justify-content: flex-end;
    }}
    .src-key-btn {{
        background: none; border: 1px solid var(--nuzu-border); border-radius: 10px;
        color: var(--nuzu-muted); font-size: 0.68em; padding: 2px 9px;
        cursor: pointer; letter-spacing: 0.04em; font-family: 'Inter',Arial,sans-serif;
        transition: color 0.15s, border-color 0.15s;
    }}
    .src-key-btn:hover {{ color: var(--nuzu-text); border-color: var(--nuzu-muted); }}
    .src-key-popover {{
        display: none; position: absolute; right: 20px; top: 28px;
        background: #0A1535; border: 1px solid var(--nuzu-border);
        border-radius: 8px; padding: 14px 16px; z-index: 500;
        box-shadow: 0 4px 20px rgba(0,0,0,0.5); min-width: 260px;
        font-size: 0.80em; line-height: 1.7;
    }}
    .src-key-popover.open {{ display: block; }}
    .src-key-wrap {{ position: relative; }}
    .src-key-row {{ display: flex; align-items: center; gap: 8px; margin-bottom: 4px; }}
    .src-key-pip {{
        width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0;
    }}
    .src-key-title {{
        font-size: 0.75em; font-weight: 700; letter-spacing: 0.09em;
        text-transform: uppercase; color: var(--nuzu-dim); margin-bottom: 8px;
    }}
    .src-key-note {{
        font-size: 0.75em; color: var(--nuzu-dim); margin-top: 8px;
        border-top: 1px solid var(--nuzu-border); padding-top: 7px; line-height: 1.5;
    }}

    /* ── Bottom livestream block ── */
    .bottom-livestream-wrap {{
        max-width: 960px; margin: 20px auto 0; padding: 0 20px 30px;
    }}
    .bottom-livestream-label {{
        font-size: 0.72em; font-weight: 700; letter-spacing: 0.12em;
        text-transform: uppercase; color: var(--nuzu-muted);
        margin-bottom: 10px; display: flex; align-items: center; gap: 7px;
    }}
    .bls-dot {{
        width: 8px; height: 8px; border-radius: 50%; background: #ef4444;
        flex-shrink: 0; animation: hot-pulse 1.3s ease-in-out infinite;
    }}
    .bottom-livestream-frame {{
        width: 100%; aspect-ratio: 16/9; overflow: hidden;
        border-radius: 6px; background: #000;
        border: 1px solid var(--nuzu-border);
    }}
    .bottom-livestream-frame iframe {{
        width: 100%; height: 100%; border: none; display: block;
    }}

    /* ── First-launch onboarding overlay ── */
    #nuzu-onboard {{
        position: fixed; inset: 0; z-index: 9999;
        background: rgba(2,9,18,0.97);
        display: flex; flex-direction: column; align-items: center;
        justify-content: center; padding: 24px;
    }}
    .onboard-wordmark {{
        font-family: 'Playfair Display',Georgia,serif;
        font-size: 2.8em; font-weight: 900;
        background: linear-gradient(135deg,#fff 55%,#7EB3FF);
        -webkit-background-clip: text; -webkit-text-fill-color: transparent;
        margin-bottom: 6px;
    }}
    .onboard-sub {{
        font-size: 0.88em; color: #7EB3FF; margin-bottom: 26px;
        text-align: center; line-height: 1.55; max-width: 320px;
    }}
    .onboard-grid {{
        display: grid; grid-template-columns: 1fr 1fr; gap: 10px;
        max-width: 340px; width: 100%; margin-bottom: 24px;
    }}
    .onboard-btn {{
        background: rgba(30,79,216,0.10); border: 2px solid rgba(30,79,216,0.28);
        border-radius: 10px; padding: 14px 8px; cursor: pointer;
        color: #C8D8EE; font-size: 0.86em; font-weight: 600;
        text-align: center; line-height: 1.4; transition: all 0.15s;
        display: flex; flex-direction: column; align-items: center; gap: 5px;
        font-family: 'Inter',Arial,sans-serif;
    }}
    .onboard-btn .ob-icon {{ font-size: 1.55em; line-height: 1; }}
    .onboard-btn.selected {{
        background: rgba(30,79,216,0.30); border-color: #1E4FD8;
        color: #fff; box-shadow: 0 0 14px rgba(30,79,216,0.4);
    }}
    .onboard-go {{
        background: #1E4FD8; color: #fff; border: none; border-radius: 8px;
        padding: 13px 44px; font-size: 0.96em; font-weight: 700;
        cursor: pointer; letter-spacing: 0.04em;
        font-family: 'Inter',Arial,sans-serif; transition: background 0.15s;
    }}
    .onboard-go:hover {{ background: #2563EB; }}
    .onboard-skip {{
        margin-top: 12px; background: none; border: none;
        color: #4A6A99; font-size: 0.78em; cursor: pointer;
        text-decoration: underline; font-family: 'Inter',Arial,sans-serif;
    }}

    /* ══════════════════════ NUZU 2.3 — ONYX EDITION (7 Nov 2026) ══════════════════════
       Replaces the 2.0 refresh layer. Matches Argus Media Player's default Onyx look
       (true black, neutral greys) and Argus Ivory in light mode, keeps the newspaper
       feel (serif headlines, double rules, section flags), and fixes contrast: every
       text colour comes from the tokens at the top of this stylesheet, all of which
       pass WCAG AA on every surface they are used on.
       Section colour now marks things (a rule, a flag, a label) - it is never a
       background tint behind text. Per-section colour comes from --sec, set once on
       each section below. */

    /* — Per-section colour, set once — */
    #section-us, .mro-card[data-section="section-us"], .ts-section-us             {{ --sec: var(--sec-us); }}
    #section-mideast, .mro-card[data-section="section-mideast"], .ts-section-mideast {{ --sec: var(--sec-mideast); }}
    #section-world, .mro-card[data-section="section-world"], .ts-section-world    {{ --sec: var(--sec-world); }}
    #section-tech, .mro-card[data-section="section-tech"], .ts-section-tech       {{ --sec: var(--sec-tech); }}
    #section-business, .mro-card[data-section="section-business"], .ts-section-business {{ --sec: var(--sec-business); }}
    #section-sports, .mro-card[data-section="section-sports"], .ts-section-sports {{ --sec: var(--sec-sports); }}
    #section-culture, .mro-card[data-section="section-culture"], .ts-section-culture {{ --sec: var(--sec-culture); }}

    /* — Page — */
    body {{ background: var(--paper); color: var(--ink-2);
        -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
        text-rendering: optimizeLegibility; }}
    ::selection {{ background: rgba(var(--tint),0.22); }}

    /* — Top bar — */
    .sticky-nav {{ background: var(--paper); border-bottom: 1px solid var(--rule-2); }}
    .sticky-nav .site-name {{ background: none; -webkit-text-fill-color: currentColor;
        color: var(--ink-1); font-family: var(--font-mast); letter-spacing: 0.08em; }}
    .sticky-nav a.nav-link {{ color: var(--ink-3); border-left: 0; font-size: 0.8em;
        box-shadow: inset 0 -3px 0 transparent; transition: color 0.15s, box-shadow 0.15s; }}
    .sticky-nav a.nav-link:hover {{ color: var(--ink-1); box-shadow: inset 0 -3px 0 var(--rule-2); }}
    .sticky-nav a.nav-link.nav-active,
    .sticky-nav a.nav-link[aria-current] {{ color: var(--ink-1); background: rgba(var(--tint),0.06); }}
    .sticky-nav a.nav-us.nav-active, .sticky-nav a.nav-us[aria-current]             {{ box-shadow: inset 0 -3px 0 var(--sec-us); }}
    .sticky-nav a.nav-mideast.nav-active, .sticky-nav a.nav-mideast[aria-current]   {{ box-shadow: inset 0 -3px 0 var(--sec-mideast); }}
    .sticky-nav a.nav-world.nav-active, .sticky-nav a.nav-world[aria-current]       {{ box-shadow: inset 0 -3px 0 var(--sec-world); }}
    .sticky-nav a.nav-tech.nav-active, .sticky-nav a.nav-tech[aria-current]         {{ box-shadow: inset 0 -3px 0 var(--sec-tech); }}
    .sticky-nav a.nav-business.nav-active, .sticky-nav a.nav-business[aria-current] {{ box-shadow: inset 0 -3px 0 var(--sec-business); }}
    .sticky-nav a.nav-sports.nav-active, .sticky-nav a.nav-sports[aria-current]     {{ box-shadow: inset 0 -3px 0 var(--sec-sports); }}
    .sticky-nav a.nav-culture.nav-active, .sticky-nav a.nav-culture[aria-current]   {{ box-shadow: inset 0 -3px 0 var(--sec-culture); }}
    .sticky-nav-controls, .wr-nav-wrap, .video-toggle-wrap {{ border-left-color: var(--rule); }}
    .light-toggle-label, .video-toggle-label {{ color: var(--ink-3); font-size: 0.76em; }}
    .font-size-btn, .wr-fullscreen-btn {{ color: var(--ink-2); border-color: var(--rule-2); background: none; }}
    .font-size-btn {{ font-size: 0.8em; padding: 3px 7px; }}
    .font-size-btn:hover, .wr-fullscreen-btn:hover {{ color: var(--ink-1); border-color: var(--ink-3); background: rgba(var(--tint),0.06); }}
    .saved-nav-btn {{ color: var(--ink-1); border-color: var(--rule-2); }}
    .saved-nav-btn:hover {{ color: var(--ink-1); border-color: var(--ink-3); }}
    .saved-count-badge, .bnav-saved-badge {{ background: var(--accent); color: var(--on-accent); }}
    .nav-updated-ago {{ color: var(--ink-2); background: var(--paper-3); border: 1px solid var(--rule-2);
        font-size: 0.76em; font-weight: 600; }}
    .toggle-slider {{ background: var(--rule-2); }}
    .toggle-slider:before {{ background: var(--ink-3); }}
    .toggle-switch input:checked + .toggle-slider {{ background: var(--ink-1); }}
    .toggle-switch input:checked + .toggle-slider:before {{ background: var(--paper); }}
    .mobile-vid-toggle-wrap {{ background: rgba(var(--tint),0.06); border-color: var(--rule-2); }}
    .mobile-vid-label, .mobile-light-label {{ color: var(--ink-2); font-size: 0.74em; }}

    /* — Breaking ticker — */
    .breaking-banner {{ background: var(--paper); border-bottom: 1px solid var(--rule); color: var(--ink-1); }}
    .breaking-banner .bb-label {{ background: var(--live); color: var(--on-live); border-right: 0; font-size: 0.74em; }}
    .bb-pulse-dot {{ background: var(--on-live); }}
    .breaking-banner .bb-text, .breaking-banner .bb-scroll {{ color: var(--ink-1); }}
    .breaking-banner .bb-text:hover, .breaking-banner .bb-text:hover .bb-scroll {{ color: var(--ink-1); text-decoration: underline; }}
    .bb-section-pill {{ font-size: 0.72em; background: transparent; }}

    /* — Masthead: plain ink wordmark between newspaper rules — */
    .nuzu-hero {{ background: var(--paper); border-bottom: 1px solid var(--rule); }}
    .nuzu-hero::before {{ display: none; }}
    .nuzu-hero-wordmark {{ background: none; -webkit-text-fill-color: currentColor; color: var(--ink-1);
        font-family: var(--font-mast); filter: none; }}
    .nuzu-masthead-bar {{ color: var(--ink-3); border-top: 3px double var(--rule-2); border-bottom: 1px solid var(--rule-2); }}
    .nuzu-masthead-bar .mb-center {{ color: var(--ink-1); }}
    .nuzu-hero-date {{ color: var(--ink-3); }}
    .nuzu-hero-tagline {{ color: var(--ink-3); border-top-color: var(--rule); font-size: 0.76em; }}

    /* — Most Reported On — */
    .top-stories-title {{ color: var(--ink-1); font-size: 0.78em; letter-spacing: 0.14em;
        border-top: 3px double var(--rule-2); border-bottom: 1px solid var(--rule); padding: 8px 0 6px; }}
    .ts-divider-left {{ border-left-color: var(--rule); }}
    .top-story-card {{ background: var(--paper-2); border-left: 3px solid var(--sec, var(--rule-2)); border-radius: 4px; }}
    .top-story-card .ts-section-tag {{ background: transparent; color: var(--sec, var(--ink-2));
        border: 1px solid currentColor; border-radius: 3px; font-size: 0.78em; }}
    .top-story-card .ts-badge, .ts-badge {{ background: var(--paper-3); color: var(--ink-2); font-size: 0.78em; }}
    .top-story-card .ts-headline {{ color: var(--ink-1); font-family: var(--font-head); font-weight: 600; font-size: 1em; line-height: 1.38; }}
    .top-story-card .ts-src {{ color: var(--ink-3); font-size: 0.84em; }}
    .top-story-card .ts-link, .mro-jump {{ color: var(--ink-3); font-size: 0.8em; text-decoration: underline; text-underline-offset: 2px; }}
    .top-story-card .ts-link:hover, .mro-jump:hover {{ color: var(--ink-1); }}
    .top-story-card:hover {{ background: var(--paper-3); }}
    .src-key-btn {{ color: var(--ink-2); border-color: var(--rule-2); font-size: 0.74em; }}
    .src-key-btn:hover {{ color: var(--ink-1); border-color: var(--ink-3); }}
    .src-key-popover {{ background: var(--paper-2); border-color: var(--rule-2); color: var(--ink-2); }}
    .src-key-title, .src-key-note {{ color: var(--ink-3); }}

    /* — Search — */
    .search-bar-wrap {{ background: var(--paper-2); border-color: var(--rule); }}
    .search-bar-wrap input {{ background: var(--paper); border-color: var(--rule-2); color: var(--ink-1); }}
    .search-bar-wrap input::placeholder {{ color: var(--ink-4); }}
    .search-bar-wrap input:focus {{ border-color: var(--ink-3); }}
    .search-bar-wrap button, #news-search-btn {{ background: var(--accent); color: var(--on-accent); }}
    .search-bar-wrap button:hover, #news-search-btn:hover {{ background: var(--accent-hi); }}
    #search-clear-btn {{ background: none !important; color: var(--ink-3) !important; }}
    #search-result-count {{ color: var(--ink-3) !important; }}

    /* — Section flags: a heavy rule in the section colour, like a newspaper section front — */
    .section-banner {{ background: var(--paper); border-top: 3px solid var(--sec, var(--rule-2)); border-bottom: 1px solid var(--rule); }}
    .us-color-banner, .mideast-color-banner, .world-color-banner, .tech-color-banner,
    .business-color-banner, .sports-color-banner, .culture-color-banner {{ border-left: 0; background: var(--paper); }}
    .section-title, .section-title.us-color, .section-title.mideast-color, .section-title.world-color,
    .section-title.tech-color, .section-title.business-color, .section-title.sports-color,
    .section-title.culture-color {{ color: var(--sec, var(--ink-1)); font-size: 0.98em; letter-spacing: 0.12em; }}
    .sec-dot {{ background: var(--sec, var(--ink-3)) !important; width: 10px; height: 10px; }}
    .section-collapse-btn {{ color: var(--ink-2); opacity: 1; }}
    .section-collapse-btn:hover {{ color: var(--ink-1); }}
    .src-summary {{ color: var(--ink-3); font-size: 0.8em; }}

    /* — Columns — */
    .section-col-card {{ background: var(--paper-2); border: 1px solid var(--rule); border-left: 1px solid var(--rule); }}
    .section-col-label {{ border-bottom-color: var(--rule); font-size: 0.78em; }}
    .scl-breaking {{ color: var(--live-ink); }}
    .scl-daily {{ color: var(--ink-2); }}
    .scl-dot {{ background: currentColor !important; }}

    /* — Story clusters: raised card, section-coloured rule on the left — */
    .cluster, #section-us .cluster, #section-mideast .cluster, #section-world .cluster,
    #section-tech .cluster, #section-business .cluster, #section-sports .cluster, #section-culture .cluster {{
        background: var(--paper-3); border: 1px solid var(--rule); border-left: 4px solid var(--sec, var(--rule-2));
        border-radius: 6px; box-shadow: none; }}
    .cluster:hover, #section-us .cluster:hover, #section-mideast .cluster:hover, #section-world .cluster:hover,
    #section-tech .cluster:hover, #section-business .cluster:hover, #section-sports .cluster:hover,
    #section-culture .cluster:hover {{ background: var(--paper-4); box-shadow: none; transform: none; }}
    .cluster-badge {{ background: var(--accent); color: var(--on-accent); border: 0; box-shadow: none;
        text-shadow: none; font-size: 0.84em; font-weight: 700; }}
    .cluster-updated-badge {{ background: transparent; color: var(--trust-hi); border: 1px solid currentColor;
        box-shadow: none; text-shadow: none; animation: none; font-size: 0.72em; }}
    .cluster-toggle-btn {{ color: var(--ink-2); border-color: var(--rule-2); font-size: 0.84em; }}
    .cluster-toggle-btn:hover, .cluster-toggle-btn.open {{ color: var(--ink-1); border-color: var(--ink-3); }}
    .cluster-sources-line {{ color: var(--ink-3); border-bottom-color: var(--rule); font-size: 0.78em; }}
    .cluster-item {{ border-bottom-color: var(--rule); }}
    .cluster-src-pill {{ background: transparent; border: 1px solid var(--rule-2); color: var(--ink-2); font-size: 0.8em; }}
    .cluster-trust-line {{ font-size: 0.84em !important; }}
    .cluster-trust-label {{ font-size: 1em !important; }}
    .cluster-trust-bar-bg {{ background: var(--rule-2); box-shadow: none; }}
    .cluster-trust-bar-fill {{ box-shadow: none; }}
    .cluster-trust-label {{ color: var(--ink-3); }}
    .src-tier-pip {{ box-shadow: none; }}

    /* — Headlines: serif headline on its own line, a quiet dateline under it — */
    .headline {{ border-bottom: 1px solid var(--rule); border-radius: 0; padding: 10px 6px 11px; margin-bottom: 0; }}
    .headline:hover, #section-us .headline:hover, #section-mideast .headline:hover, #section-world .headline:hover,
    #section-tech .headline:hover, #section-business .headline:hover, #section-sports .headline:hover,
    #section-culture .headline:hover {{ background: rgba(var(--tint),0.04) !important; box-shadow: none; }}
    .title {{ display: block; color: var(--ink-1); font-family: var(--font-head); font-weight: 600;
        font-size: 1.06em; line-height: 1.34; letter-spacing: -0.003em; margin-bottom: 3px; }}
    .headline .title, .cluster-lead .title, .cluster-item .title {{ cursor: pointer; }}
    .ts-label {{ color: var(--ink-3); font-size: 0.8em; margin-left: 0; }}
    .ts-hot {{ color: var(--live-ink) !important; }}
    .src-label {{ color: var(--ink-2); font-size: 0.8em; }}
    .hl-summary {{ color: var(--ink-3); font-style: normal; font-size: 0.84em; }}
    .link {{ color: var(--ink-2); background: none; border: 0; text-decoration: underline;
        text-underline-offset: 2px; font-size: 0.84em; padding: 2px 4px; }}
    .cluster .link, .cluster-item .link {{ font-size: 0.96em; }}
    .bookmark-btn, .share-btn {{ font-family: 'Segoe UI Symbol', 'Noto Sans Symbols 2', 'Noto Sans Symbols', 'Apple Symbols', var(--font-ui); font-variant-emoji: text; }}
    .link:hover {{ color: var(--ink-1); background: none; }}
    .bookmark-btn, .share-btn {{ color: var(--ink-3); }}
    .bookmark-btn:hover, .bookmark-btn.saved {{ color: var(--gold); }}
    .share-btn:hover {{ color: var(--ink-1); }}
    .new-dot {{ color: var(--live-ink); }}
    .trust-badge {{ color: var(--trust-hi); }}
    .headline.search-match {{ outline: 2px solid var(--ink-3); }}

    /* — Yesterday's biggest — */
    .yesterday-top-wrap {{ border-top-color: var(--rule-2); }}
    .yesterday-top-label {{ color: var(--ink-2); font-size: 0.8em; }}
    .yesterday-top-item {{ border-bottom-color: var(--rule); }}
    .yesterday-top-item .yt-badge {{ background: transparent; color: var(--ink-2); border-color: var(--rule-2); font-size: 0.92em; }}
    .yesterday-top-item .yt-title {{ color: var(--ink-1); font-family: var(--font-head); }}
    .yesterday-top-item .yt-source {{ color: var(--ink-3); font-size: 0.94em; }}

    /* — Thumbnails — */
    .nuzu-thumb {{ background: #FFFFFF; border-color: var(--rule); box-shadow: none; }}
    .nuzu-thumb-letter {{ background: var(--paper-3); color: var(--ink-1); border-color: var(--rule-2); }}

    /* — Saved panel, popovers, small floating things — */
    .saved-articles-panel, .saved-panel-header {{ background: var(--paper-2); }}
    .saved-articles-panel {{ border-left: 1px solid var(--rule-2); }}
    .saved-panel-empty {{ color: var(--ink-3); }}
    .saved-item-title {{ color: var(--ink-2); }}
    .saved-item-remove {{ color: var(--ink-3); }}
    .saved-item-remove:hover {{ color: var(--live-ink); }}
    .ptr-indicator {{ background: var(--accent); color: var(--on-accent); }}
    .float-mode-btn {{ background: var(--paper-3); color: var(--ink-1); border-color: var(--rule-2); }}
    .trend-tag {{ background: var(--paper-2); border-color: var(--rule-2); }}
    .trend-word {{ color: var(--ink-1); }}
    .trend-count {{ background: var(--paper-3); color: var(--ink-2); }}
    .pwa-install-btn {{ background: var(--accent); color: var(--on-accent); border: 0; box-shadow: 0 4px 16px rgba(0,0,0,0.35); }}
    .pwa-install-btn:hover {{ box-shadow: 0 6px 20px rgba(0,0,0,0.4); }}

    /* — Live video — */
    .youtube-inset.audio-active {{ outline-color: var(--ink-1); }}
    .youtube-inset .nz-audio-btn:hover {{ background: rgba(0,0,0,0.85); border-color: #FFFFFF; }}
    .youtube-inset .nz-audio-btn.nz-on {{ background: #FFFFFF; color: #000000; border-color: #FFFFFF; box-shadow: none; }}
    .feed-country-label {{ background: rgba(0,0,0,0.72); color: #FFFFFF; font-size: 0.66em; }}
    .msv-label {{ background: rgba(0,0,0,0.72); color: #FFFFFF; font-size: 0.7em; }}
    #wr-header {{ background: var(--paper); border-bottom: 1px solid var(--rule-2); }}
    #wr-subtitle {{ color: var(--ink-3); }}
    #wr-close-btn {{ background: var(--accent); color: var(--on-accent); }}
    #wr-close-btn:hover {{ background: var(--accent-hi); }}
    #wr-close-btn kbd {{ background: rgba(var(--paper-rgb),0.15); }}
    .wr-cell:hover {{ outline-color: var(--ink-3); }}
    .wr-cell.wr-audio-active {{ outline-color: #FFFFFF; }}
    .wr-cell-num, #wr-grid .wr-cell-num {{ background: rgba(0,0,0,0.72); color: #FFFFFF; }}

    /* — Phone bottom bar — */
    .nuzu-bottom-nav {{ background: var(--paper); border-top: 1px solid var(--rule-2); box-shadow: none; }}
    .nuzu-bottom-nav-item {{ color: var(--ink-3); font-size: 11px; }}
    .nuzu-bottom-nav-item:hover, .nuzu-bottom-nav-item.active {{ color: var(--ink-1); }}
    .nuzu-bottom-nav-item.active .bnav-icon {{ color: var(--ink-1); }}

    /* — Footer — */
    .site-footer {{ background: var(--paper); border-top: 3px double var(--rule-2); color: var(--ink-3); }}
    .back-to-top-btn {{ color: var(--ink-2); border-bottom-color: var(--rule); }}
    .back-to-top-btn:hover {{ color: var(--ink-1); background: var(--paper-2); }}
    .footer-logo-nz {{ background: var(--accent); color: var(--on-accent); font-family: var(--font-mast); }}
    .footer-logo-text strong {{ color: var(--ink-1); }}
    .footer-logo-text span, .footer-mission, .footer-donate-label {{ color: var(--ink-3); }}
    .footer-donate-btn {{ background: var(--accent); }}
    .footer-donate-btn:hover {{ background: var(--accent-hi); }}
    .footer-divider {{ background: var(--rule); }}
    .footer-col h3, .footer-social-label, .footer-si-label {{ color: var(--ink-1); border-bottom-color: var(--rule); font-size: 0.9em; }}
    .footer-col ul li a, .footer-bottom-links a {{ color: var(--ink-2); font-size: 0.96em; }}
    .footer-col ul li a:hover, .footer-bottom-links a:hover {{ color: var(--ink-1); text-decoration: underline; }}
    .social-icon, .footer-app-btn, .set-homepage-btn {{ color: var(--ink-2); border-color: var(--rule-2); }}
    .social-icon:hover, .footer-app-btn:hover, .set-homepage-btn:hover {{ color: var(--ink-1); border-color: var(--ink-3); background: var(--paper-2); }}
    .footer-copyright, .footer-update, .footer-disclaimer {{ color: var(--ink-3); }}
    .footer-update, .footer-disclaimer {{ font-size: 0.9em; }}
    .homepage-instructions {{ background: var(--paper-2); border-color: var(--rule-2); color: var(--ink-2); }}
    .homepage-instructions code {{ color: var(--ink-1); }}
    .newsletter-form input[type="email"] {{ background: var(--paper); border-color: var(--rule-2); color: var(--ink-1); }}
    .newsletter-form input[type="email"]::placeholder {{ color: var(--ink-4); }}
    .newsletter-form input[type="email"]:focus {{ border-color: var(--ink-3); }}
    .newsletter-form button {{ background: var(--accent); color: var(--on-accent); }}
    .newsletter-form button:hover {{ background: var(--accent-hi); }}

    /* — First visit picker (the bundle styles the rest of it) — */
    #nuzu-onboard {{ background: rgba(var(--paper-rgb),0.97); }}
    .onboard-wordmark {{ background: none; -webkit-text-fill-color: currentColor; color: var(--ink-1); }}
    .onboard-sub {{ color: var(--ink-2); }}

    /* — Keyboard focus: always visible, never colour-only — */
    :focus-visible, a:focus-visible, button:focus-visible, [tabindex]:focus-visible {{
        outline: 2px solid var(--ink-1); outline-offset: 2px; border-radius: 3px; }}

    /* — Scrollbars (desktop) — */
    @media (min-width: 901px) {{
        * {{ scrollbar-width: thin; scrollbar-color: var(--rule-2) transparent; }}
        *::-webkit-scrollbar {{ width: 10px; height: 10px; }}
        *::-webkit-scrollbar-thumb {{ background: var(--rule-2); border-radius: 6px; }}
        *::-webkit-scrollbar-thumb:hover {{ background: var(--ink-4); }}
    }}

    /* — Phones (and the Play Store app) — */
    @media (max-width: 900px) {{
        .title {{ font-size: 1.08em; line-height: 1.32; }}
        .ts-section-tag, .ts-badge, .cluster-src-pill {{ letter-spacing: 0.04em; }}
        .headline {{ padding: 10px 4px 11px; }}
        .sticky-nav a.nav-link {{ font-size: 0.76em; }}
        .link {{ font-size: 0.86em; }}
        .ts-section-tag, .ts-badge {{ font-size: 0.78em !important; }}
        .ts-link.mro-jump {{ font-size: 0.82em; }}
        .top-stories-title {{ font-size: 0.76em; }}
        .nav-updated-ago {{ font-size: 0.72em; }}
    }}
    @media (max-width: 460px) {{
        .nuzu-masthead-bar {{ font-size: 0.7em; }}
    }}
    /* ════════════════════ END NUZU 2.3 — ONYX EDITION ════════════════════ */
{NZO_CSS}
    </style>
</head>
<body>
""")

html_parts.append("""
<div id="wr-overlay" role="dialog" aria-modal="true" aria-label="NUZU Waiting Room">
  <div id="wr-header">
    <div id="wr-header-left">
      <span id="wr-title">&#9654; NUZU Waiting Room</span>
      <span id="wr-subtitle">Click any feed to unmute &bull; Press ESC to exit</span>
    </div>
    <button id="wr-close-btn">&#x2715;&nbsp;Exit&nbsp;<kbd>ESC</kbd></button>
  </div>
  <div id="wr-grid"></div>
</div>
""")


html_parts.append("""
<div id="saved-panel" class="saved-articles-panel" role="complementary" aria-label="Saved articles">
  <div class="saved-panel-header">
    <h3>&#9733; Saved Articles</h3>
    <button class="saved-panel-close" id="saved-panel-close" aria-label="Close">&#10005;</button>
  </div>
  <div class="saved-panel-list" id="saved-panel-list">
    <p class="saved-panel-empty">No saved articles yet.<br>Tap &#9733; next to any headline to save it.</p>
  </div>
</div>

<div class="ptr-indicator" id="ptr-indicator">&#8635; Release to refresh</div>

<!-- Mobile Bottom Navigation Bar -->
<nav class="nuzu-bottom-nav" role="navigation" aria-label="NUZU bottom navigation">
  <a href="#section-us" class="nuzu-bottom-nav-item" data-section="section-us" aria-label="US News">
    <span class="bnav-icon">&#127482;&#127480;</span>
    <span>US</span>
  </a>
  <a href="#section-world" class="nuzu-bottom-nav-item" data-section="section-world" aria-label="World News">
    <span class="bnav-icon">&#127758;</span>
    <span>World</span>
  </a>
  <a href="#section-mideast" class="nuzu-bottom-nav-item" data-section="section-mideast" aria-label="Middle East">
    <span class="bnav-icon">&#9888;&#65039;</span>
    <span>Mid East</span>
  </a>
  <a href="#section-tech" class="nuzu-bottom-nav-item" data-section="section-tech" aria-label="Science, Tech and Health News">
    <span class="bnav-icon">&#128300;</span>
    <span>Sci-Tech</span>
  </a>
  <a href="#section-business" class="nuzu-bottom-nav-item" data-section="section-business" aria-label="Business">
    <span class="bnav-icon">&#128200;</span>
    <span>Business</span>
  </a>
  <a href="#section-sports" class="nuzu-bottom-nav-item" data-section="section-sports" aria-label="Sports">
    <span class="bnav-icon">&#127942;</span>
    <span>Sports</span>
  </a>
  <a href="#section-culture" class="nuzu-bottom-nav-item" data-section="section-culture" aria-label="Culture">
    <span class="bnav-icon">&#127916;</span>
    <span>Culture</span>
  </a>
  <button class="nuzu-bottom-nav-item" id="bnav-saved-btn" aria-label="Saved articles">
    <div class="bnav-saved-wrap">
      <span class="bnav-icon">&#9733;</span>
      <span>Saved</span>
      <span class="bnav-saved-badge" id="bnav-saved-badge"></span>
    </div>
  </button>
</nav>
""")

# - Sticky nav -
html_parts.append(f"""
<nav class="sticky-nav" role="navigation" aria-label="NUZU main navigation">
  <div class="sticky-nav-tabs">
    <a href="/" class="site-name" aria-label="NUZU News home" onclick="window.scrollTo({{top:0,behavior:'smooth'}});return false;">NUZU</a>
    <a href="#section-us"       class="nav-link nav-us"       role="menuitem">US</a>
    <a href="#section-mideast"  class="nav-link nav-mideast"  role="menuitem">Mid East</a>
    <a href="#section-world"    class="nav-link nav-world"    role="menuitem">World</a>
    <a href="#section-tech"     class="nav-link nav-tech"     role="menuitem" aria-label="Science, Tech &amp; Health"><span class="nl-long">Science, Tech &amp; Health</span><span class="nl-short">Sci &amp; Tech</span></a>
    <a href="#section-business" class="nav-link nav-business" role="menuitem">Business</a>
    <a href="#section-sports"   class="nav-link nav-sports"   role="menuitem">Sports</a>
    <a href="#section-culture"  class="nav-link nav-culture"  role="menuitem">Culture</a>
    {NZO_NAV_LINK}
  </div>
  <div class="sticky-nav-controls">
    <button class="saved-nav-btn" id="saved-nav-btn" aria-label="Saved articles">
      &#9733; Saved<span class="saved-count-badge" id="saved-count-badge"></span>
    </button>
    <div class="light-toggle-wrap">
      <span class="nav-updated-ago" id="nav-updated-ago"></span>
      <button class="font-size-btn" id="font-decrease-btn" title="Decrease font size" aria-label="Decrease font size">A-</button>
      <button class="font-size-btn" id="font-increase-btn" title="Increase font size" aria-label="Increase font size">A+</button>
      <div class="mobile-vid-toggle-wrap" id="mobile-vid-toggle-wrap">
        <span class="mobile-vid-label">📺 Live</span>
        <label class="toggle-switch" title="Toggle live video feeds on/off">
          <input type="checkbox" id="mobile-video-toggle" aria-label="Toggle live video feeds">
          <span class="toggle-slider"></span>
        </label>
      </div>
      <span class="light-toggle-label">Light</span>
      <span class="mobile-light-label">🌙 Appearance</span>
      <label class="toggle-switch" title="Toggle light/dark mode">
        <input type="checkbox" id="light-mode-toggle" aria-label="Toggle light mode">
        <span class="toggle-slider"></span>
      </label>
    </div>
    <div class="video-toggle-wrap">
      <span class="video-toggle-label">Live Video</span>
      <label class="toggle-switch" title="Toggle live video">
        <input type="checkbox" id="video-feed-toggle" aria-label="Toggle live video feeds">
        <span class="toggle-slider"></span>
      </label>
    </div>
    <div class="wr-nav-wrap" id="waiting-room-wrap">
      <button class="wr-fullscreen-btn" id="wr-fullscreen-btn" title="Waiting Room fullscreen video wall">
        &#9654; Waiting Room
      </button>
    </div>
  </div>
</nav>
<button class="float-mode-btn" id="float-mode-btn" aria-label="Toggle light/dark mode">&#9790;</button>
""")

# - Breaking banner -
if show_breaking_banner:
    import json as _json_banner
    _link_to_section = {}
    for _sec_label, _sec_items in [
        ("US",           us_breaking + us_recent),
        ("Middle East",  middle_breaking + middle_recent),
        ("World",        world_breaking + world_recent),
        ("Business",     business_breaking + business_recent),
        ("Sports",       sports_breaking + sports_recent),
        ("Tech",         tech_breaking + tech_recent),
        ("Culture",      culture_breaking + culture_recent),
    ]:
        for _ts, _ttl, _src, _lnk in _sec_items:
            if _lnk not in _link_to_section:
                _link_to_section[_lnk] = _sec_label
    _section_colors_bb = {
        "US": SECTION_COLORS["us"], "Middle East": SECTION_COLORS["mideast"],
        "World": SECTION_COLORS["world"], "Tech": SECTION_COLORS["tech"],
        "Business": SECTION_COLORS["business"], "Sports": SECTION_COLORS["sports"],
        "Culture": SECTION_COLORS["culture"],
    }
    _NZ_BB_SEC_VAR = {"US": "var(--sec-us)", "Middle East": "var(--sec-mideast)", "World": "var(--sec-world)",
                      "Tech": "var(--sec-tech)", "Business": "var(--sec-business)", "Sports": "var(--sec-sports)",
                      "Culture": "var(--sec-culture)"}
    banner_data = [
        {
            "title": it[1][:140].replace('"', '&quot;'),
            "link":  it[3],
            "time":  ts_to_pdt(it[0]),
            "section": NZ_SECTION_DISPLAY.get(_link_to_section.get(it[3], ""), _link_to_section.get(it[3], "")),
            "scolor":  _NZ_BB_SEC_VAR.get(_link_to_section.get(it[3], ""), "var(--ink-2)"),
        }
        for it in hot_items[:20]
    ]
    if NZ_TICKER is not None:    # NUZU 2.4 (B2): section and outlets from the ticker's own pick
        banner_data = []
        for _tk in NZ_TICKER[:20]:
            _it = _tk["item"]
            _ttl = strip_source_from_title(_it[1]).strip()
            _ttl = _ttl[:1].upper() + _ttl[1:]
            if len(_ttl) > 140:
                _ttl = _ttl[:139].rstrip() + "…"
            _ttl = _ttl + " — " + get_friendly_source(_it[2])
            if _tk["n"] >= 2:
                _ttl = _ttl + " · " + str(_tk["n"]) + " outlets"
            banner_data.append({
                "title": _ttl, "link": _it[3], "time": ts_to_pdt(_it[0]),
                "section": NZ_SECTION_DISPLAY.get(_tk["label"], _tk["label"]),
                "scolor": _NZ_BB_SEC_VAR.get(_tk["label"], "var(--ink-2)"),
                "n": _tk["n"], "tier": _tk["tier"],
            })
    banner_json = _json_banner.dumps(banner_data).replace("</", "<\\/")
    html_parts.append(
        f'<div class="breaking-banner" id="breaking-banner" role="alert" aria-live="polite">'
        f'<span class="bb-label"><span class="bb-pulse-dot"></span>BREAKING</span>'
        f'<span class="bb-section-pill" id="bb-section-pill" style="display:none"></span>'
        f'<span class="bb-text" id="bb-text"><span class="bb-scroll" id="bb-scroll"></span></span>'
        f'</div>'
        f'<script>window._bbItems={banner_json};window._bbUpdateTs={int(time.time())};</script>\n'
    )

# - Hero masthead -
html_parts.append("""
<div class="nuzu-hero" role="banner">
  <div class="nuzu-hero-wordmark">NUZU</div>
  <div class="nuzu-masthead-bar" aria-label="Masthead">
    <span class="mb-left" id="mb-vol-issue">VOL. I &middot; NO. I</span>
    <span class="mb-center" id="mb-date">&nbsp;</span>
    <span class="mb-right">&copy; 2026 NUZU News</span>
  </div>
  <div class="nuzu-hero-tagline">Real News in Real Time</div>
</div>
""")

# - Top ad slot moved below search bar -

# ====================== MRO STRIP ======================
TAB_ORDER = ["US","Middle East","World","Tech","Business","Sports","Culture"]
# NUZU 2.3: in the four news sections (the ones that show trust bars) a story's
# weight is the sum of its outlets' tiers - Tier 1 counts 3, Tier 2 counts 2, others
# 1, aggregators 0.5 - so three wire services outrank three unrated sites. Sports,
# Culture and Science/Tech/Health keep a plain count of outlets, as before.
NZ_NEWS_SECTIONS = {"US", "Middle East", "World", "Business"}
_NZ_TIER_WEIGHT = {1: 3.0, 2: 2.0, 3: 1.0, 4: 0.5}


def _nz_cluster_score(cl, sec_label):
    if sec_label not in NZ_NEWS_SECTIONS:
        return float(len(cl))
    return sum(_NZ_TIER_WEIGHT.get(get_source_tier(it[2]), 1.0) for it in cl)


def _nz_same_story(a, b):
    ta, tb = headline_tokens(a), headline_tokens(b)
    shared = len(ta & tb)
    return shared >= 3 and shared / max(1, min(len(ta), len(tb))) >= 0.3


def _nz_display_item(cl, sec_label):
    """The item whose headline the Most Reported card shows: in news sections the
    best-rated outlet's (newest among equals), elsewhere the newest. The card's
    jump target is unchanged (it still points at the cluster as the column draws it)."""
    if not cl:
        return None
    if sec_label not in NZ_NEWS_SECTIONS:
        return cl[0]
    best = min(get_source_tier(it[2]) for it in cl)
    return next(it for it in cl if get_source_tier(it[2]) == best)
_SID_MAP = {
    "US":"us","Middle East":"mideast","World":"world",
    "Tech":"tech","Business":"business","Sports":"sports","Culture":"culture",
}

_best_per_section = {}
for _sec_label in TAB_ORDER:
    _sid = _SID_MAP[_sec_label]
    _combined_clusters = SECTION_CLUSTERS[_sid]["combined"]
    if not _combined_clusters:
        for _s2, _bi2, _ri2 in _CLUSTER_INPUTS:
            if _s2 == _sid:
                _all_items2 = _bi2 + _ri2
                if _all_items2:
                    _best = sorted(_all_items2, key=lambda x: x[0], reverse=True)[0]
                    _ts0, _ttl0, _src0, _lnk0 = _best
                    _best_per_section[_sec_label] = (_sec_label, [_best], 1, _ts0, _ttl0, _lnk0)
                break
        continue
    _scored = []
    for _cl in _combined_clusters:
        _cl.sort(key=lambda x: x[0], reverse=True)
        _scored.append((_nz_cluster_score(_cl, _sec_label), _cl[0][0], _cl))
    _scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    _n, _lead_ts0, _cl0 = _scored[0]
    _n = len(_cl0)
    _lt0, _lttl0, _ls0, _ll0 = _cl0[0]
    _best_per_section[_sec_label] = (_sec_label, _cl0, _n, _lt0, _lttl0, _ll0)

_ordered_by_popularity = sorted(
    [_best_per_section[s] for s in TAB_ORDER if s in _best_per_section],
    key=lambda c: (_nz_cluster_score(c[1], c[0]), c[3]), reverse=True
)
first_seven = _ordered_by_popularity
_first_seven_norms = {normalize_title(c[4]) for c in first_seven}
_section_count = {}
for c in first_seven:
    _section_count[c[0]] = _section_count.get(c[0], 0) + 1

_remaining_pool = []
for _sec_label2 in TAB_ORDER:
    _sid2 = _SID_MAP[_sec_label2]
    for _cl2 in SECTION_CLUSTERS[_sid2]["combined"]:
        _cl2.sort(key=lambda x: x[0], reverse=True)
        _lead_norm2 = normalize_title(_cl2[0][1])
        if _lead_norm2 in _first_seven_norms:
            continue
        _remaining_pool.append((_sec_label2, _cl2, len(_cl2), _cl2[0][0], _cl2[0][1], _cl2[0][3]))
_remaining_pool.sort(key=lambda c: (_nz_cluster_score(c[1], c[0]), c[3]), reverse=True)

last_three = []
_seen_last3_norms = set()
for _card in _remaining_pool:
    if len(last_three) >= 3:
        break
    _sl2, _cl2, _ns2, _lts2, _lt2, _ll2 = _card
    _norm2 = normalize_title(_lt2)
    if _norm2 in _seen_last3_norms:
        continue
    if _section_count.get(_sl2, 0) >= 2:
        continue
    # NUZU 2.3: no second card for a story already on the strip (e.g. two angles
    # on the same shooting from two different groups of outlets).
    if any(_nz_same_story(_lt2, _c[4]) for _c in first_seven + last_three):
        continue
    last_three.append(_card)
    _seen_last3_norms.add(_norm2)
    _section_count[_sl2] = _section_count.get(_sl2, 0) + 1

combined_cards = first_seven + last_three

# Build page anchor index
_page_anchor_index = {}
for _sec_id_key in ["us","mideast","world","tech","business","sports","culture"]:
    for _page_cl in SECTION_CLUSTERS[_sec_id_key]["combined"]:
        if not _page_cl:
            continue
        _page_cl.sort(key=lambda x: x[0], reverse=True)
        _page_lead_link = _page_cl[0][3]
        _page_hash = hashlib.md5(_page_lead_link.encode()).hexdigest()[:8]
        _ptype = "cl" if len(_page_cl) > 1 else "hl"
        _page_anchor_index[_page_hash] = _ptype
        for _item in _page_cl[1:]:
            _item_hash = hashlib.md5(_item[3].encode()).hexdigest()[:8]
            if _item_hash not in _page_anchor_index:
                _page_anchor_index[_item_hash] = _ptype

col1_cards = combined_cards[:5]
col2_cards = combined_cards[5:10]

section_css_map = {
    "US":"ts-section-us","Middle East":"ts-section-mideast","World":"ts-section-world",
    "Tech":"ts-section-tech","Business":"ts-section-business",
    "Sports":"ts-section-sports","Culture":"ts-section-culture",
}

def render_mro_cards(cards):
    # Maps section label → the section's DOM id (e.g. "section-culture").
    # Defined here (not as a module-level) so it is available when this
    # function is called, which happens before _MRO_SECTION_ID_MAP is built.
    _SECTION_DOM_ID = {
        "US":"section-us","Middle East":"section-mideast","World":"section-world",
        "Tech":"section-tech","Business":"section-business",
        "Sports":"section-sports","Culture":"section-culture",
    }
    h = ''
    for section_label, cluster, n_src, lead_ts2, lead_title, lead_link in cards:
        _disp = _nz_display_item(cluster, section_label) if cluster else None
        _disp_title = strip_source_from_title(_disp[1] if _disp else lead_title)
        _disp_src = get_friendly_source(_disp[2]) if _disp else ''
        safe_title = _disp_title.replace('<','&lt;').replace('>','&gt;')
        safe_title = safe_title[0].upper() + safe_title[1:] if safe_title else safe_title
        tag_css = section_css_map.get(section_label, "")
        section_dom_id = _SECTION_DOM_ID.get(section_label, "")
        # NUZU FIX 1: the card's cluster is pre-sorted exactly like the column
        # (newest article = lead), so md5(lead_link) is precisely the hash the
        # column will render. Allocate the unique per-section id from the SAME
        # (ctx, base, src) the feed uses, so the card and its target element
        # always share one id. This is what kills the duplicate-id
        # mis-navigation; the old md5-only ids repeated across sections and
        # getElementById returned whichever copy appeared first.
        _card_sid = section_dom_id.replace("section-", "")
        link_hash = hashlib.md5(lead_link.encode()).hexdigest()[:8]
        anchor_cluster = alloc_dom_id("cl-" + link_hash, _card_sid, src=lead_link) + "-anchor"
        anchor_single  = alloc_dom_id("hl-" + link_hash, _card_sid, src=lead_link)
        # Lead source favicon for the MRO card
        _lead_src = (_disp[2] if _disp else (cluster[0][2] if cluster else ''))
        _thumb_html = get_source_icon_html(_lead_src, 'nuzu-thumb-sm')
        h += (
            f'<div class="top-story-card mro-card" '
            f'data-anchor-cluster="{anchor_cluster}" data-anchor-single="{anchor_single}" '
            f'data-section="{section_dom_id}" '
            f'style="cursor:pointer" title="Jump to story on this page">'
            f'{_thumb_html}'
            f'<div class="mro-body">'
            f'<span class="ts-section-tag {tag_css}">{NZ_SECTION_DISPLAY.get(section_label, section_label)}</span>'
            f'<span class="ts-badge">{n_src} sources</span>'
            f'<span class="ts-headline">{safe_title}</span>'
            + (f'<span class="ts-src"> &middot; {sanitize_title(_disp_src)}</span>' if _disp_src else '') +
            f'<span class="ts-link mro-jump">[&#8595; Go to story]</span>'
            f'</div>'
            f'</div>\n'
        )
    return h

col1_html = render_mro_cards(col1_cards)
col2_html = render_mro_cards(col2_cards)

# Trending tags
trend_tags = ''
SECTION_TOPIC_COLORS = {
    "iran":"var(--sec-mideast)","israel":"var(--sec-mideast)",
    "trump":"var(--sec-us)","tariff":"var(--sec-us)",
    "tariffs":"var(--sec-us)","gaza":"var(--sec-mideast)",
}
for count, word in trending_topics:
    color = SECTION_TOPIC_COLORS.get(word, "var(--rule-2)")
    safe_word = word.replace("'", "\\'")
    trend_tags += (
        f'<button class="trend-tag" style="border-color:{color};cursor:pointer;" '
        f'onclick="(function(){{'
        f'var inp=document.getElementById(\'news-search-input\');'
        f'if(!inp)return;'
        f'inp.value=\'{safe_word}\';'
        f'inp.dispatchEvent(new Event(\'input\'));'
        f'inp.scrollIntoView({{behavior:\'smooth\',block:\'center\'}});'
        f'}})()" '
        f'title="Filter NUZU for: {word.title()}">'
        f'<span class="trend-word">{word.title()}</span>'
        f'<span class="trend-count">{count}</span>'
        f'</button>\n'
    )

ts_html = f'''<div class="top-stories-strip">
  <p class="top-stories-title">&#9650; Most Reported On</p>
  <div class="top-stories-2col">
    <div class="ts-col">{col1_html}</div>
    <div class="ts-col ts-divider-left">{col2_html}</div>
  </div>
</div>\n'''
ts_html += '''
<div class="src-key-bar">
  <div class="src-key-wrap">
    <button class="src-key-btn" id="src-key-btn" aria-label="Source reliability key">
      &#9432; Source Key
    </button>
    <div class="src-key-popover" id="src-key-popover" role="tooltip">
      <div class="src-key-title">Source Reliability Indicators</div>
      <div class="src-key-row">
        <span class="src-key-pip" style="background:var(--trust-hi)"></span>
        <span><strong style="color:var(--trust-hi)">Tier 1</strong> &mdash; Wire services &amp; flagship outlets<br>
        <small>Reuters, AP, BBC, NYT, FT, Bloomberg, NPR, Al Jazeera</small></span>
      </div>
      <div class="src-key-row">
        <span class="src-key-pip" style="background:var(--trust-mid)"></span>
        <span><strong style="color:var(--trust-mid)">Tier 2</strong> &mdash; Solid editorial reporting<br>
        <small>Axios, Politico, CNBC, The Atlantic, Foreign Affairs</small></span>
      </div>
      <div class="src-key-row">
        <span class="src-key-pip" style="background:var(--trust-lo)"></span>
        <span><strong style="color:var(--trust-lo)">Tier 3</strong> &mdash; Partisan, tabloid, or aggregator<br>
        <small>Opinion-led outlets, tabloids, aggregators</small></span>
      </div>
      <div class="src-key-row">
        <span class="src-key-pip" style="background:var(--ink-4)"></span>
        <span><strong>Unrated</strong> &mdash; Not yet reviewed by NUZU<br>
        <small>Local and specialist outlets we have not rated</small></span>
      </div>
      <div class="src-key-note">The % bar on clustered stories shows what share of sources covering that story are Tier 1 or 2. Applies to news sections only.</div>
    </div>
  </div>
</div>\n'''

ts_html += '''<div class="search-bar-wrap">
  <div style="position:relative;flex:1;display:flex;align-items:center;">
    <input type="text" id="news-search-input" placeholder="Search NUZU..." aria-label="Search NUZU headlines" style="width:100%;padding-right:34px;">
    <button id="search-clear-btn" aria-label="Clear search" title="Clear search"
      style="display:none;position:absolute;right:8px;top:50%;transform:translateY(-50%);
             background:none;border:none;color:var(--nuzu-muted);font-size:1.05em;
             cursor:pointer;padding:3px 6px;line-height:1;border-radius:3px;
             transition:color 0.15s;">&#10005;</button>
  </div>
  <button id="news-search-btn">Search</button>
  <span id="search-result-count" style="font-size:0.8em;color:var(--nuzu-muted);white-space:nowrap;"></span>
</div>\n'''

# ═══════════════ LIVE VIDEO TILES - one list, checked at every build ═══════════════
# NUZU 2.3 (7 Nov 2026). Before this, the same YouTube links were copied into four
# lists (main grid, restore list, Waiting Room, phone sections) and drifted apart;
# dead links stayed up for weeks and a broken tile "recovered" onto a dead backup.
#
# Each tile lists its candidates, best first:
#   "vid:<id>"      one specific YouTube live video
#   "live:@handle"  whatever that channel is streaming live RIGHT NOW, looked up at
#                   build time (for channels like ABC News that start a new stream
#                   every day - YouTube's own channel embed does not work for them)
# Every build asks YouTube about each candidate. The first one that is confirmed
# live is used. One that YouTube reports as ended, private or removed is never
# used. If YouTube cannot be reached at all, nothing is judged dead and the first
# fixed id is kept, so a network hiccup never empties the wall. A tile with no
# usable candidate is left out - NUZU never shows a dead box.
# Tiles still never rotate on their own (NZ_AUTO_SWAP below stays false).
import json as _nzjson

NZ_VIDEO_TILES = {
    "us1":       ("United States",      ["vid:yD2DZt0lq24", "live:@CNN", "live:@ABCNews"]),  # 2.6: CNN 24/7 (ABC starts a new stream daily; its fixed id went dead for a month)
    "france":    ("France",             ["vid:HvZt-nh9sGg", "live:@France24_en"]),
    "bloomberg": ("Bloomberg Business", ["vid:QB5BNdBFujE"]),
    "europe":    ("Europe",             ["vid:pykpO5kQJ98", "live:@euronews"]),
    "australia": ("Australia",          ["vid:vOTiJkg1voo", "live:@abcnewsaustralia"]),
    "india":     ("India",              ["vid:vfszY1JYbMc", "live:@WION"]),
    "china":     ("China",              ["vid:0i7n3r01L2U", "live:@cgtn"]),
    "us2":       ("United States",      ["vid:C96oohpWBGw", "live:@livenowfox"]),
    "germany":   ("Germany",            ["vid:LuKwFajn37U", "live:@dwnews"]),
    "mideast":   ("Middle East",        ["vid:gCNeDWCI0vo", "live:@aljazeeraenglish"]),
    "earth":     ("Earth",              ["vid:fO9e9jnhYK8", "live:@Sen"]),
    "finance":   ("Finance",            ["vid:KQp-e_XQnDE", "live:@YahooFinance"]),
    "culture":   ("Culture",            ["vid:HfgIFGbdGJ0"]),
    "uk":        ("United Kingdom",     ["vid:umLWFz4izTM", "live:@SkyNews"]),
    "japan":     ("Japan",              ["vid:IimtbuqYIE8", "live:@NHKWORLDJAPAN"]),
    "asia":      ("Asia",               ["vid:-PWMxjBgr0k", "live:@channelnewsasia"]),
    "canada":    ("Canada",             ["vid:5vfaDsMhCF4", "live:@CBCNews"]),
}
# Main row on the home page (desktop), in order.
NZ_MAIN_GRID = ["us1", "france", "bloomberg", "europe", "australia",
                "india", "china", "us2", "germany", "mideast"]
# Waiting Room wall, in order.
NZ_WAITING_ROOM = ["us1", "france", "us2", "europe", "australia", "india",
                   "china", "earth", "germany", "mideast", "bloomberg", "finance"]
# What a tile switches to if YouTube reports an error while it is playing - channels
# that are not already on the wall, so a backup never shows the same stream twice.
NZ_BACKUPS = ["uk", "japan", "asia", "canada"]
# The single video at the top of a section on phones (sports removed 7 Nov 2026:
# no reliable 24/7 sports stream - and NUZU shows no dead links).
# 2.6 (the user, 7 Dec 2026): phones show NO video down the page - they took forever to load.
NZ_PHONE_SECTIONS = {}
# 2.6: the ONE phone video - France 24 - at the top, just under the top 10 stories, as the desktop's
# video row sits under them. Phones open with video OFF and in black (dark) mode.
NZ_PHONE_TOP = ("france", "France 24 Live")

_NZ_YT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "CONSENT=YES+1; SOCS=CAI",
}
_NZ_YT_DEAD = re.compile(r"unavailable|not available|private|removed|terminated|"
                         r"no longer|has ended|does not exist|offline", re.I)
_NZ_YT_UNSURE = re.compile(r"not a bot|confirm you|unusual traffic|sign in to confirm", re.I)


def _nz_yt_player_response(page):
    m = re.search(r"var ytInitialPlayerResponse\s*=\s*(\{.+?\});\s*(?:var |</script>)", page, re.S)
    if not m:
        return None
    try:
        return _nzjson.loads(m.group(1))
    except Exception:
        return None


def _nz_yt_probe(cand):
    """(video id or None, 'live' | 'dead' | 'unknown') for one candidate."""
    kind, _, val = cand.partition(":")
    fixed = val if kind == "vid" else None
    url = ("https://www.youtube.com/watch?v=" + val) if kind == "vid" else \
          ("https://www.youtube.com/" + val + "/live")
    try:
        req = urllib.request.Request(url, headers=_NZ_YT_HEADERS)
        with urllib.request.urlopen(req, timeout=8) as resp:
            page = resp.read().decode("utf-8", "ignore")
    except Exception:
        return (fixed, "unknown")
    if _NZ_YT_UNSURE.search(page[:60000]):
        return (fixed, "unknown")
    pr = _nz_yt_player_response(page)
    if pr is None:
        # A channel page that loaded properly but has no player = not live now.
        if kind == "live" and '"externalId":"UC' in page:
            return (None, "dead")
        return (fixed, "unknown")
    ps = pr.get("playabilityStatus") or {}
    vd = pr.get("videoDetails") or {}
    vid = vd.get("videoId") or fixed
    status = str(ps.get("status", ""))
    reason = str(ps.get("reason", ""))
    if status == "OK":
        if ps.get("playableInEmbed") is False:
            return (vid, "dead")
        return (vid, "live" if vd.get("isLive") else "dead")
    if status == "LOGIN_REQUIRED":
        return (vid, "dead" if "private" in reason.lower() else "unknown")
    if status in ("ERROR", "UNPLAYABLE", "LIVE_STREAM_OFFLINE"):
        return (vid, "dead" if (_NZ_YT_DEAD.search(reason) or not reason) else "unknown")
    return (fixed, "unknown")


def _nz_resolve_video_tiles():
    cands = sorted({c for _lbl, cs in NZ_VIDEO_TILES.values() for c in cs})
    probes = {}
    try:
        with ThreadPoolExecutor(max_workers=8) as _ex:
            for c, res in zip(cands, _ex.map(_nz_yt_probe, cands)):
                probes[c] = res
    except Exception as _e_yt:
        print(f"WARNING: video check failed ({_e_yt}) - keeping fixed ids")
    chosen = {}
    for key, (label, cs) in NZ_VIDEO_TILES.items():
        results = [probes.get(c, (c.split(":", 1)[1] if c.startswith("vid:") else None, "unknown")) for c in cs]
        pick = next((v for v, st in results if st == "live" and v), None)
        if pick is None:
            pick = next((v for v, st in results if st == "unknown" and v), None)
        chosen[key] = pick
        print(f"  video {key:10s} {label:20s} -> {pick or 'LEFT OUT (nothing live)'}   "
              + ", ".join(f"{c}={st}" for c, (v, st) in zip(cs, results)))
    return chosen


print("Checking live video tiles...")
NZ_VIDEO_IDS = _nz_resolve_video_tiles()
_NZ_EMBED_Q = "autoplay=1&mute=1&controls=1&modestbranding=1&rel=0&iv_load_policy=3&playsinline=1&enablejsapi=1"
_NZ_EMBED_Q_WR = "autoplay=1&mute=1&controls=1&modestbranding=1&rel=0&playsinline=1&enablejsapi=1"


def nz_embed_src(key, wr=False):
    vid = NZ_VIDEO_IDS.get(key)
    if not vid:
        return ""
    return "https://www.youtube.com/embed/" + vid + "?" + (_NZ_EMBED_Q_WR if wr else _NZ_EMBED_Q)


NZ_MAIN_LIVE = [k for k in NZ_MAIN_GRID if NZ_VIDEO_IDS.get(k)]
NZ_WR_LIVE = [k for k in NZ_WAITING_ROOM if NZ_VIDEO_IDS.get(k)]
NZ_BACKUP_SRCS = [{'src': nz_embed_src(k), 'label': NZ_VIDEO_TILES[k][0]} for k in NZ_BACKUPS if NZ_VIDEO_IDS.get(k)]

ts_html += '<!-- VIDEO BANNER desktop only -->\n<div class="banner">\n  <div class="video-grid">\n'
for _vk in NZ_MAIN_LIVE:
    ts_html += ('    <div class="youtube-inset">\n'
                '      <iframe data-src="' + nz_embed_src(_vk) + '" allow="autoplay;encrypted-media" allowfullscreen></iframe>\n'
                '      <span class="feed-country-label">' + NZ_VIDEO_TILES[_vk][0] + '</span>\n'
                '    </div>\n')
ts_html += '  </div>\n</div>\n'
if NZ_VIDEO_IDS.get(NZ_PHONE_TOP[0]):
    ts_html += (
        '<!-- 2.6: the one phone video, under the top 10 (hidden on desktop) -->\n'
        '<div class="mobile-section-video-wrap" data-msv-section="top">'
        '<iframe data-msv-src="https://www.youtube.com/embed/' + NZ_VIDEO_IDS[NZ_PHONE_TOP[0]]
        + '?autoplay=1&mute=1&controls=1&modestbranding=1&rel=0&playsinline=1&enablejsapi=1"'
        ' allow="autoplay;encrypted-media" allowfullscreen></iframe>'
        '<span class="msv-label">' + NZ_PHONE_TOP[1] + '</span></div>\n'
    )

html_parts.append(ts_html)

# ── NUZU ORIGINALS: featured strip ──
# Sits directly under the top-stories strip so in-house work is the first
# thing a reader sees after the day's headlines, above the section wire.
try:
    _nzo_strip = _NZO.render_featured_strip(NZO_ARTICLES)
    if _nzo_strip:
        html_parts.append(_nzo_strip)
except Exception as _e_nzo_strip:
    print(f"  [originals] featured strip skipped: {_e_nzo_strip}")

# ====================== SECTION BLOCKS ======================
def render_yesterday_top(sid, section_color_hex):
    """
    Render a compact 'Biggest Stories — Yesterday' block for a section.
    Placed below Recent headlines in the Recent column. When the JS
    height-equalizer gives the Recent column extra space (because it has
    fewer items than Breaking), this block fills that gap. When Recent
    already overflows, this gets clipped along with the overflow.
    """
    sec_items = _YESTERDAY_TOP.get(sid, []) or []
    if not sec_items:
        return ''
    # Only show stories with at least 2 sources (i.e. actual clusters)
    filtered = [it for it in sec_items if (it.get("n_sources", 0) or 0) >= 2][:5]
    if not filtered:
        return ''
    html = (
        '<div class="yesterday-top-wrap" aria-label="Biggest stories from yesterday">\n'
        '<div class="yesterday-top-label">'
        f'<span class="yt-dot" style="background:{section_color_hex};opacity:0.6"></span>'
        'BIGGEST STORIES &mdash; YESTERDAY'
        '</div>\n'
    )
    for item in filtered:
        title = (item.get("title") or "").replace('<','&lt;').replace('>','&gt;')
        if title:
            title = title[0].upper() + title[1:]
        title = strip_source_from_title(title)
        link   = item.get("link") or "#"
        source = item.get("source") or ""
        n_src  = item.get("n_sources", 0) or 0
        thumb = get_source_icon_html(source, 'nuzu-thumb-sm')
        html += (
            f'<div class="yesterday-top-item">'
            f'{thumb}'
            f'<div class="yt-body">'
            f'<span class="yt-badge">{n_src} sources</span>'
            f'<span class="yt-title">{title}</span>'
            f'<span class="yt-source">&mdash; {source}</span>'
            f' <a class="link" href="{link}" target="_blank" rel="noopener noreferrer" '
            f'aria-label="Read article">Read ↗</a>'
            f'</div>'
            f'</div>\n'
        )
    html += '</div>\n'
    return html

def section_block(section_id, color_class, breaking_items, recent_items,
                  breaking_title, recent_title, breaking_threshold=12*3600):
    _sid = section_id.replace("section-", "")
    _combined_clusters = SECTION_CLUSTERS[_sid]["combined"]
    now = time.time()
    _b_clusters = []
    _r_clusters = []
    for _cl in _combined_clusters:
        _cl.sort(key=lambda x: x[0], reverse=True)
        _lead_age = now - _cl[0][0]
        if _lead_age <= breaking_threshold:
            _b_clusters.append(_cl)
        else:
            _r_clusters.append(_cl)

    # - Balanced column equalizer ----------------------
    # Sort each bucket newest-first so overflow is always the oldest items
    _b_clusters.sort(key=lambda cl: cl[0][0], reverse=True)
    _r_clusters.sort(key=lambda cl: cl[0][0], reverse=True)
    total_cls = len(_b_clusters) + len(_r_clusters)
    # Each column targets ~half the available clusters (floor: 5, cap: 35)
    col_cap = min(35, max(5, (total_cls + 1) // 2))
    if len(_b_clusters) > col_cap:
        # Oldest "breaking" clusters overflow into daily so both columns fill evenly
        _r_clusters = _b_clusters[col_cap:] + _r_clusters
        _b_clusters = _b_clusters[:col_cap]
        _r_clusters.sort(key=lambda cl: cl[0][0], reverse=True)
    elif len(_b_clusters) < max(3, col_cap // 4) and len(_r_clusters) > col_cap // 2:
        # Breaking is very thin - borrow newest daily clusters to pad it
        borrow = min(col_cap // 4, len(_r_clusters))
        _b_clusters.extend(_r_clusters[:borrow])
        _r_clusters = _r_clusters[borrow:]
    # - End balanced split -------------------------─

    _b_items = [item for cl in _b_clusters for item in cl]
    _r_items = [item for cl in _r_clusters for item in cl]
    b_summary = source_summary(_b_items) if _b_items else ''
    r_summary = source_summary(_r_items) if _r_items else ''
    _show_trust = _sid not in {'sports', 'culture', 'tech'}
    b_content = render_clusters(_b_clusters, show_trust=_show_trust, ctx=_sid) if _b_clusters else '<p style="color:var(--nuzu-dim)">No breaking news in the last 3 hours.</p>\n'
    # ── NUZU ORIGINALS ──
    # Any in-house article filed to this section rides at the top of the
    # breaking column, so it reads as part of the section rather than bolted on.
    # Wrapped: a bad article must never break a news section.
    try:
        _nzo_sec = _NZO.render_section_originals(NZO_ARTICLES, section_id)
        if _nzo_sec:
            b_content = _nzo_sec + b_content
    except Exception as _e_nzo_sec:
        print(f"  [originals] section render skipped for {section_id}: {_e_nzo_sec}")
    r_content = render_clusters(_r_clusters, show_trust=_show_trust, ctx=_sid) if _r_clusters else '<p style="color:var(--nuzu-dim)">No additional headlines right now.</p>\n'
    _dot_map = {
        'us-color':       '#C0392B',
        'mideast-color':  '#D35400',
        'world-color':    '#1A6FA8',
        'tech-color':     '#1E4FD8',
        'business-color': '#8B6914',
        'sports-color':   '#1A7A4A',
        'culture-color':  '#7B2D8B',
    }
    _hex = _dot_map.get(color_class, '#555555')
    if color_class == 'culture-color':
        _b_label = 'BREAKING &#8212; Last 48 Hours'
        _r_label = 'RECENT &#8212; Up to 72 Hours'
    else:
        _b_label = 'BREAKING &#8212; Last 12 Hours'
        _r_label = 'RECENT &#8212; Up to 36 Hours'
    # Mobile section video wrap (hidden on desktop via CSS). Comes from
    # NZ_PHONE_SECTIONS / NZ_VIDEO_TILES, checked live at build time; a section
    # whose stream is not live gets no video at all.
    _ve = NZ_PHONE_SECTIONS.get(section_id)
    _msv = ''
    if _ve and NZ_VIDEO_IDS.get(_ve[0]):
        _eid, _lbl = NZ_VIDEO_IDS[_ve[0]], _ve[1]
        _msv = (
            '<div class="mobile-section-video-wrap" data-msv-section="' + section_id + '">'
            '<iframe data-msv-src="https://www.youtube.com/embed/' + _eid
            + '?autoplay=1&mute=1&controls=1&modestbranding=1&rel=0&playsinline=1&enablejsapi=1"'
            ' allow="autoplay;encrypted-media" allowfullscreen></iframe>'
            '<span class="msv-label">' + _lbl + '</span></div>\n'
        )
    return (
        f'<div id="{section_id}" class="section-wrap">\n'
        + _msv +
        f'<div class="section-banner {color_class}-banner">'
        f'<div class="section-banner-inner">'
        f'<h2 class="section-title {color_class}">{breaking_title}</h2>'
        f'<button class="section-collapse-btn" data-target="{section_id}-cols" '
        f'aria-label="Collapse section" title="Collapse / expand">&#9660;</button>'
        f'</div></div>\n'
        f'<div id="{section_id}-cols" class="section-columns">\n'
        f'<div class="container equal-cols">\n'
        f'<div class="column">\n'
        f'<div class="section-col-card">\n'
        f'<div class="section-col-label scl-breaking">'
        f'<span class="scl-dot" style="background:{_hex}"></span>'
        f'{_b_label}</div>\n'
        f'<div class="section-col-inner">{b_summary}{b_content}</div>\n'
        f'</div>\n'
        f'</div>\n'
        f'<div class="column">\n'
        f'<div class="section-col-card">\n'
        f'<div class="section-col-label scl-daily">'
        f'<span class="scl-dot" style="background:{_hex};opacity:0.5"></span>'
        f'{_r_label}</div>\n'
        f'<div class="section-col-inner">{r_summary}{r_content}{render_yesterday_top(_sid, _hex)}</div>\n'
        f'</div>\n'
        f'</div>\n'
        f'</div>\n'
        f'</div>\n'
        f'</div>\n'
    )

# - Sponsored section (between Business and Sports) -
SPONSORED_BLOCK = ""

# - Mid-page ad slot -
MID_AD_BLOCK = ""

# - Derive section order from MRO popularity -
_MRO_SECTION_ID_MAP = {
    "US":"section-us","Middle East":"section-mideast","World":"section-world",
    "Tech":"section-tech","Business":"section-business",
    "Sports":"section-sports","Culture":"section-culture",
}
_DEFAULT_SECTION_ORDER = [
    "section-us","section-mideast","section-world","section-tech",
    "section-business","section-sports","section-culture",
]
_derived_order = ['section-us']  # US always first
for c in first_seven:
    sid = _MRO_SECTION_ID_MAP.get(c[0])
    if sid and sid not in _derived_order:
        _derived_order.append(sid)
for c in last_three:
    sid = _MRO_SECTION_ID_MAP.get(c[0])
    if sid and sid not in _derived_order:
        _derived_order.append(sid)
for sid in _DEFAULT_SECTION_ORDER:
    if sid not in _derived_order:
        _derived_order.append(sid)

_ALL_SECTION_DATA = {
    "section-us": (
        "us-color", us_breaking, us_recent,
        '<span class="sec-dot" style="background:#C0392B"></span>US &mdash; Breaking News',
        '<span class="sec-dot" style="background:#C0392B"></span>US &mdash; Daily Headlines',
        12*3600
    ),
    "section-mideast": (
        "mideast-color", middle_breaking, middle_recent,
        '<span class="sec-dot" style="background:#D35400"></span>MIDDLE EAST &mdash; Breaking News',
        '<span class="sec-dot" style="background:#D35400"></span>MIDDLE EAST &mdash; Daily Headlines',
        12*3600
    ),
    "section-world": (
        "world-color", world_breaking, world_recent,
        '<span class="sec-dot" style="background:#1A6FA8"></span>WORLD &mdash; Breaking News',
        '<span class="sec-dot" style="background:#1A6FA8"></span>WORLD &mdash; Daily Headlines',
        12*3600
    ),
    "section-tech": (
        "tech-color", tech_breaking, tech_recent,
        '<span class="sec-dot" style="background:#1E4FD8"></span>SCIENCE, TECH &amp; HEALTH &mdash; Breaking News',
        '<span class="sec-dot" style="background:#1E4FD8"></span>SCIENCE, TECH &amp; HEALTH &mdash; Daily Headlines',
        12*3600
    ),
    "section-business": (
        "business-color", business_breaking, business_recent,
        '<span class="sec-dot" style="background:#8B6914"></span>BUSINESS &mdash; Breaking News',
        '<span class="sec-dot" style="background:#8B6914"></span>BUSINESS &mdash; Daily Headlines',
        12*3600
    ),
    "section-sports": (
        "sports-color", sports_breaking, sports_recent,
        '<span class="sec-dot" style="background:#1A7A4A"></span>SPORTS &mdash; Breaking News',
        '<span class="sec-dot" style="background:#1A7A4A"></span>SPORTS &mdash; Daily Headlines',
        12*3600
    ),
    "section-culture": (
        "culture-color", culture_breaking, culture_recent,
        '<span class="sec-dot" style="background:#7B2D8B"></span>CULTURE &mdash; Breaking News',
        '<span class="sec-dot" style="background:#7B2D8B"></span>CULTURE &mdash; Daily Headlines',
        48*3600
    ),
}

SECTION_DATA = [
    (sid,) + _ALL_SECTION_DATA[sid]
    for sid in _derived_order
    if sid in _ALL_SECTION_DATA
]

print(f"  Section page order (MRO-driven): {[s[0] for s in SECTION_DATA]}")

html_parts.append('<div id="sections-wrapper">\n')

for i, (sid, sc, bi, ri, bt, rt, *_bthresh) in enumerate(SECTION_DATA):
    _bt = _bthresh[0] if _bthresh else 12*3600
    html_parts.append(section_block(sid, sc, bi, ri, bt, rt, breaking_threshold=_bt))
    if i < len(SECTION_DATA) - 1:
        html_parts.append('<hr class="top-divider">\n')
    # Insert sponsored block between business and sports
    if sid == "section-business":
        html_parts.append(SPONSORED_BLOCK)
    # Insert mid ad after world section
    if sid == "section-world":
        html_parts.append(MID_AD_BLOCK)

html_parts.append('</div>\n')

# - Horoscopes and comics: retired (NUZU 2.3, 7 Nov 2026) - not rendered. -

# - Bottom live stream video: REMOVED for launch (was Mickey Mouse cartoons,
#   replaced by the per-section live video feeds and top corner videos).

# ====================== FOOTER ======================
_now_utc = datetime.utcnow()
_now_pdt = _now_utc + PDT_OFFSET
update_time = _now_pdt.strftime("%-I:%M %p PDT, %B %-d, %Y")

html_parts.append(f"""
<script>
// - NUZU feed URLs - generated from NZ_VIDEO_TILES in bot.py, checked live at every build -
var MAIN_FEED_SRCS = {_nzjson.dumps([nz_embed_src(k) for k in NZ_MAIN_LIVE])};
var WR_FEEDS = {_nzjson.dumps([{'src': nz_embed_src(k, wr=True), 'label': NZ_VIDEO_TILES[k][0]} for k in NZ_WR_LIVE])};

var IS_MOBILE = window.innerWidth <= 900;
var players = [];

// - Load YT API desktop only -
if (!IS_MOBILE) {{
  document.querySelectorAll('.youtube-inset iframe[data-src]').forEach(function(iframe) {{
    iframe.src = iframe.getAttribute('data-src');
    iframe.removeAttribute('data-src');
  }});
  var ytScript = document.createElement('script');
  ytScript.src = 'https://www.youtube.com/iframe_api';
  document.head.appendChild(ytScript);
}}

var _stallTimers = {{}};
var _backupIdx = 0;
var BACKUP_FEEDS = {_nzjson.dumps(NZ_BACKUP_SRCS)};

function _setAudioActive(activePlayer) {{
  document.querySelectorAll('.youtube-inset').forEach(function(inset) {{
    inset.classList.remove('audio-active'); inset.style.outline = '';
  }});
  if (activePlayer) {{
    try {{
      var iframe = activePlayer.getIframe ? activePlayer.getIframe() : null;
      if (iframe && iframe.parentElement) {{
        iframe.parentElement.classList.add('audio-active');
        iframe.parentElement.style.outline = '3px solid var(--ink-1)';
        iframe.parentElement.style.outlineOffset = '2px';
      }}
    }} catch(e) {{}}
  }}
}}

/* ═══════════════════ AUDIO: Party Portal-style click-to-solo ═══════════════════
   Exactly one (or zero) stream is unmuted at a time. Clicking a tile's speaker
   button mutes EVERY player, then unmutes just that one. It is driven by the click
   (not by trying to *detect* an unmute via play-state polling) — which is why this
   works where NUZU's old detect-and-mute approach never did. Requires enablejsapi=1
   on every embed (now set). Stall-detection / backup-swap below is unchanged. */
var _activePlayer = null;
function _syncAudioButtons() {{
  document.querySelectorAll('.youtube-inset').forEach(function(inset) {{
    var b = inset.querySelector('.nz-audio-btn'); if (!b) return;
    var on = inset.classList.contains('audio-active');
    b.classList.toggle('nz-on', on);
    b.innerHTML = on ? '&#128266;' : '&#128263;';   /* speaker-on / speaker-muted (HTML entities: safe inside the Python f-string) */
    b.setAttribute('title', on ? 'Mute' : 'Unmute');
  }});
}}
function _soloPlayer(player) {{
  players.forEach(function(p) {{ try {{ p.mute(); }} catch(e) {{}} }});
  if (!player || player === _activePlayer) {{ _activePlayer = null; _setAudioActive(null); _syncAudioButtons(); return; }}
  try {{ player.unMute(); player.setVolume(100); }} catch(e) {{}}
  _activePlayer = player; _setAudioActive(player); _syncAudioButtons();
}}
function _attachAudioButton(inset, player) {{
  if (!inset || inset.querySelector('.nz-audio-btn')) return;
  var b = document.createElement('button');
  b.className = 'nz-audio-btn'; b.type = 'button';
  b.innerHTML = '&#128263;'; b.setAttribute('title', 'Unmute'); b.setAttribute('aria-label', 'Unmute this stream');
  b.addEventListener('click', function(ev) {{ ev.stopPropagation(); ev.preventDefault(); _soloPlayer(player); }});
  inset.appendChild(b);
}}
function _muteAllExcept(activePlayer) {{
  players.forEach(function(p) {{ if (p !== activePlayer) {{ try {{ p.mute(); }} catch(e) {{}} }} }});
}}
/* A tile that YouTube reports dead moves to the next backup it has not tried yet.
   When every backup has been tried, the tile is hidden - NUZU never shows a dead box. */
var _tileTries = {{}};
function _clearStallTimer(idx) {{ if (_stallTimers[idx]) {{ clearTimeout(_stallTimers[idx]); delete _stallTimers[idx]; }} }}
function _swapToBackup(player, idx) {{
  _clearStallTimer(idx);
  try {{
    var iframe = player.getIframe ? player.getIframe() : null;
    if (!iframe) return;
    var tried = _tileTries[idx] || (_tileTries[idx] = []);
    var cur = (iframe.src || '').split('?')[0];
    if (cur && tried.indexOf(cur) < 0) tried.push(cur);
    var onScreen = [];
    document.querySelectorAll('.youtube-inset iframe').forEach(function(f) {{ if (f !== iframe) onScreen.push((f.src || '').split('?')[0]); }});
    var next = null;
    for (var k = 0; k < BACKUP_FEEDS.length; k++) {{
      var cand = BACKUP_FEEDS[(_backupIdx + k) % BACKUP_FEEDS.length];
      var base = cand.src.split('?')[0];
      if (tried.indexOf(base) < 0 && onScreen.indexOf(base) < 0) {{ next = cand; _backupIdx = (_backupIdx + k + 1) % BACKUP_FEEDS.length; break; }}
    }}
    var inset = iframe.closest('.youtube-inset');
    if (next) {{
      tried.push(next.src.split('?')[0]); iframe.src = next.src;
      var lab = inset && inset.querySelector('.feed-country-label');
      if (lab) lab.textContent = next.label;     /* the label says what is really playing */
    }}
    else {{ if (inset) inset.style.display = 'none'; iframe.src = 'about:blank'; }}
  }} catch(e) {{}}
}}
/* ═══════════════ NUZU: NO AUTO-ROTATION (deliberate) ═══════════════
   NUZU's tiles are 24/7 live news channels. They must SIT THERE. They do not
   rotate, shuffle or cycle — that is Party Portal's behaviour, not NUZU's.

   History worth knowing: the timer-driven swap below is old NUZU code that lay
   DORMANT for a long time because the main-grid iframes had no enablejsapi=1,
   so YT.Player could never talk to them and the timers never armed. Adding
   enablejsapi=1 (required to fix the audio) woke it up, and tiles began
   swapping to backup feeds roughly once a minute. It is now switched OFF.

   NZ_AUTO_SWAP=false  -> a tile only ever changes on a genuine hard error
                          (video removed / private / embedding disabled), which
                          is the one case where leaving it alone shows a dead box.
   Pausing a stream, buffering, or a slow start NEVER swaps anything. */
var NZ_AUTO_SWAP = false;
function _startStallTimer(player, idx) {{
  _clearStallTimer(idx);
  if (!NZ_AUTO_SWAP) return;              /* <- no timer-driven rotation on NUZU */
  _stallTimers[idx] = setTimeout(function() {{ _swapToBackup(player, idx); }}, 30000);
}}

function onYouTubeIframeAPIReady() {{
  if (IS_MOBILE) return;
  setTimeout(function() {{
    document.querySelectorAll('.youtube-inset iframe').forEach(function(iframe, idx) {{
      var p = new YT.Player(iframe, {{
        events: {{
          onReady: function(e) {{
            e.target.mute(); _startStallTimer(e.target, idx);
            try {{ var ifr = e.target.getIframe(); if (ifr && ifr.parentElement) _attachAudioButton(ifr.parentElement, e.target); }} catch(err) {{}}
          }},
          onStateChange: function(e) {{
            var state = e.data;
            if (state === YT.PlayerState.PLAYING) {{ _clearStallTimer(idx); }}
            /* PAUSED / UNSTARTED are NOT faults - do nothing. ENDED is only
               meaningful for a non-live video, and even then we leave the tile
               alone unless NZ_AUTO_SWAP has been deliberately turned on. */
            else if (state === YT.PlayerState.ENDED) {{ _startStallTimer(e.target, idx); }}
          }},
          onError: function(e) {{
            _clearStallTimer(idx);
            var code = e && e.data;
            /* 2 bad id | 5 html5 | 100 removed/private | 101,150 embed disabled */
            if (code === 2 || code === 5 || code === 100 || code === 101 || code === 150) {{
              _swapToBackup(e.target, idx);   /* genuinely dead -> replace, don't show a dead box */
            }}
          }}
        }}
      }});
      players.push(p);
    }});
  }}, 1500);
}}

/* Safety enforcer: if the viewer used YouTube's native unmute on more than one tile,
   keep only the active one audible. Reliable now that enablejsapi=1 is set. */
setInterval(function() {{
  if (IS_MOBILE || !players.length) return;
  try {{
    var unmuted = players.filter(function(p) {{ try {{ return p.isMuted && !p.isMuted(); }} catch(e) {{ return false; }} }});
    if (unmuted.length > 1) {{
      var keep = (_activePlayer && unmuted.indexOf(_activePlayer) >= 0) ? _activePlayer : unmuted[0];
      players.forEach(function(p) {{ if (p !== keep) {{ try {{ p.mute(); }} catch(e) {{}} }} }});
      _activePlayer = keep; _setAudioActive(keep); _syncAudioButtons();
    }}
  }} catch(e) {{}}
}}, 2000);

// - Soft refresh: inject new content at top without a full page wipe -
// Fetches the new index.html, swaps sections-wrapper and MRO strip via
// DOMParser, then re-wires MRO click handlers. Falls back to a
// scroll-preserving location.reload() if the fetch fails.
function _nuzu_soft_refresh() {{
  var toast = document.getElementById('refresh-toast');
  if (toast) {{
    var msgEl = toast.querySelector('span');
    if (msgEl) msgEl.textContent = 'Loading new headlines\u2026';
  }}
  var savedScroll = window.pageYOffset;
  // NUZU FIX 2: remember the topmost on-screen story so we can re-anchor to it
  // after the live feed swap reorders content. Restoring the raw pixel offset
  // (below) silently landed users on a DIFFERENT story once the order changed.
  var _keepId = null, _keepOffset = 0;
  (function() {{
    var _els = document.querySelectorAll('#sections-wrapper .cluster, #sections-wrapper .headline');
    for (var _i = 0; _i < _els.length; _i++) {{
      var _r = _els[_i].getBoundingClientRect();
      if (_r.bottom > 0 && _els[_i].id) {{ _keepId = _els[_i].id; _keepOffset = _r.top; break; }}
    }}
  }})();
  fetch(window.location.pathname + '?_nc=' + Date.now())
    .then(function(r) {{ return r.text(); }})
    .then(function(html) {{
      var parser = new DOMParser();
      var newDoc = parser.parseFromString(html, 'text/html');

      // Swap the main sections wrapper (all news columns)
      var sw = document.getElementById('sections-wrapper');
      var newSw = newDoc.getElementById('sections-wrapper');
      if (sw && newSw) sw.innerHTML = newSw.innerHTML;

      // Swap the MRO "Most Reported On" strip
      var mro = document.querySelector('.top-stories-strip');
      var newMro = newDoc.querySelector('.top-stories-strip');
      if (mro && newMro) mro.innerHTML = newMro.innerHTML;

      // Re-wire MRO card click handlers (querySelectorAll-based, not delegated)
      document.querySelectorAll('.mro-card').forEach(function(card) {{
        card.addEventListener('click', function() {{
          var ac = card.getAttribute('data-anchor-cluster');
          var as = card.getAttribute('data-anchor-single');
          var sid = card.getAttribute('data-section');
          // Scope lookup to the card's section to avoid duplicate-ID collisions
          var target = null;
          if (sid) {{
            var secEl = document.getElementById(sid);
            if (secEl) {{
              target = secEl.querySelector('[id="' + ac + '"]') ||
                       secEl.querySelector('[id="' + as + '"]');
            }}
          }}
          if (!target) {{
            var _fb2 = document.getElementById(ac) || document.getElementById(as);
            if (_fb2) {{
              var _fbWrap2 = _fb2.closest('.section-wrap');
              if (_fbWrap2 && _fbWrap2.id === sid) target = _fb2;
            }}
          }}
          if (!target) return;
          var sec = target.closest('.section-columns');
          if (sec && sec.classList.contains('collapsed')) {{
            sec.classList.remove('collapsed');
            var colBtn = document.querySelector('[data-target="' + sec.id + '"]');
            if (colBtn) colBtn.innerHTML = '&#9660;';
          }}
          var wrap = target.querySelector('.cluster-items-wrap');
          if (wrap && wrap.classList.contains('collapsed')) {{
            wrap.classList.remove('collapsed');
            var tb = target.querySelector('.cluster-toggle-btn');
            if (tb) {{ tb.innerHTML = '&#9660; Hide coverage'; tb.classList.add('open'); }}
          }}
          window._nz_scroll(target, 'smooth');
          target.style.transition = 'outline 0s';
          target.style.outline = '2px solid var(--ink-1)';
          setTimeout(function() {{ target.style.transition = 'outline 0.8s'; target.style.outline = 'none'; }}, 1400);
        }});
      }});

      // NUZU FIX 2: re-anchor to the SAME story element rather than the raw
      // pixel offset, which no longer points at that story after the reorder.
      var _keepEl = _keepId ? document.getElementById(_keepId) : null;
      if (_keepEl) {{
        var _newTop = _keepEl.getBoundingClientRect().top + window.pageYOffset;
        window.scrollTo(0, Math.max(0, _newTop - _keepOffset));
      }} else if (savedScroll < 200) {{
        window.scrollTo(0, savedScroll);
      }} else {{
        window.scrollTo(0, 0);
      }}

      // Hide toast
      if (toast) toast.style.display = 'none';

      // Re-run column equaliser on new content
      if (typeof nuzu_equalColHeights === 'function') setTimeout(nuzu_equalColHeights, 200);
    }})
    .catch(function() {{
      // Fallback: reload but scroll back to the same position
      try {{
        if (_keepId) sessionStorage.setItem('nuzu_soft_anchor', _keepId);
        sessionStorage.setItem('nuzu_soft_scroll', savedScroll);
      }} catch(e) {{}}
      location.reload();
    }});
}}

// - Refresh toast -
function showRefreshToast() {{
  var toast = document.getElementById('refresh-toast');
  if (!toast) {{
    toast = document.createElement('div');
    toast.id = 'refresh-toast';
    toast.style.cssText = 'position:fixed;bottom:70px;left:50%;transform:translateX(-50%);background:var(--accent);color:var(--on-accent);padding:10px 22px;border-radius:6px;font-size:0.85em;font-weight:bold;z-index:9999;box-shadow:0 4px 16px rgba(0,0,0,0.5);letter-spacing:0.04em;display:flex;align-items:center;gap:12px;cursor:pointer;';
    var msg = document.createElement('span');
    msg.textContent = 'New headlines available \u2014 tap to update';
    msg.addEventListener('click', _nuzu_soft_refresh);
    var closeX = document.createElement('button');
    closeX.textContent = '\u2715';
    closeX.style.cssText = 'background:none;border:none;color:#fff;font-size:1em;cursor:pointer;padding:0;opacity:0.7;flex-shrink:0;';
    closeX.addEventListener('click', function(e) {{ e.stopPropagation(); toast.style.display = 'none'; }});
    toast.appendChild(msg); toast.appendChild(closeX);
    document.body.appendChild(toast);
  }}
  toast.style.display = 'flex';
}}

document.addEventListener('DOMContentLoaded', function() {{

// ─────────────────────────────────────────────────────────────────────────────
// _nz_scroll(el, behavior) — THE single source of truth for all section scrolling.
//
// Why needed: bot.py had 7 different hardcoded pixel offsets (56,60,64,72,80).
// Each handler measured the sticky-nav height differently or forgot to account
// for it at all. The result: every nav click could land at a slightly wrong Y.
//
// How it works:
//   1. Measures the LIVE sticky-nav height at call-time (safe after orientation
//      changes, font-size changes, etc.)
//   2. Uses double-rAF so any pending lazy-load / content-visibility layout
//      paint settles before we sample getBoundingClientRect().
//   3. Expands the section if it was collapsed before measuring height.
//
// All other nav handlers call this function instead of inline scrollTo().
// ─────────────────────────────────────────────────────────────────────────────
// 2.7: the page starts below the bar whatever its height (on a phone the tab row may wrap to two lines)
(function() {{
  var seen = null;
  var put = function() {{
    var nav = document.querySelector('.sticky-nav');
    if (!nav) return;
    document.documentElement.style.setProperty('--nz-navh', Math.ceil(nav.getBoundingClientRect().height) + 'px');
    if (nav !== seen && window.ResizeObserver) {{ seen = nav; try {{ new ResizeObserver(put).observe(nav); }} catch (e) {{}} }}
  }};
  put();
  document.addEventListener('DOMContentLoaded', put);
  window.addEventListener('load', put);
  window.addEventListener('resize', put, {{ passive: true }});
}})();
window._nz_nh = function() {{
  var nav = document.querySelector('.sticky-nav');
  return nav ? (nav.getBoundingClientRect().height + 6) : (window.innerWidth <= 900 ? 74 : 54);
}};

// ─────────────────────────────────────────────────────────────────────────────
// _nz_scroll(el, behavior) — deterministic single source of truth for nav.
//
// ROOT CAUSE of 3-click bug: .section-wrap has content-visibility:auto.
// This makes getBoundingClientRect() return WRONG positions for off-screen
// sections because the browser skips their layout. Manual scrollTo with
// getBoundingClientRect() therefore maps to the wrong pixel every time.
//
// FIX: Use el.scrollIntoView() which forces the browser to do a full layout
// pass on the target element before scrolling — content-visibility:auto is
// handled correctly. scroll-margin-top (set in CSS) accounts for the sticky
// nav height so no JS offset arithmetic is needed.
// ─────────────────────────────────────────────────────────────────────────────
window._nz_scroll = function(el, behavior) {{
  if (!el) return;
  behavior = behavior || 'smooth';
  // 2.7: the story lands just under the top bar. Measured on 20 Dec: scroll-margin was set on the sections only, so
  // a story jumped to sat UNDER the bar (48 px on a computer, 73 px on a phone); and a page that moved after the
  // jump (pictures, sections drawn late) left it 180-260 px off on a phone. Now the story's own margin is the bar's
  // height at that moment, and the jump is held until the page has stayed still for 1.5 s - unless the reader
  // scrolls, taps or presses a key first.
  var seq = (window._nz_scroll_seq = (window._nz_scroll_seq || 0) + 1);
  var moved = false;
  var stop = function() {{ moved = true; }};
  ['wheel', 'touchstart', 'keydown', 'mousedown'].forEach(function(t) {{
    window.addEventListener(t, stop, {{ once: true, passive: true }});
  }});
  var want = function() {{ return window._nz_nh() + 4; }};
  var go = function(b) {{
    el.style.scrollMarginTop = want() + 'px';
    el.scrollIntoView({{ behavior: b, block: 'start' }});
  }};
  requestAnimationFrame(function() {{ go(behavior); }});
  var tries = 0, still = 0;
  var settle = function() {{
    if (moved || seq !== window._nz_scroll_seq) return;
    var off = el.getBoundingClientRect().top - want();
    if (Math.abs(off) > 3) {{ go('auto'); still = 0; }} else {{ still++; }}
    // held until it has stayed put for 1.5 s (a late picture can still move it), at most about 8 s
    if (still < 5 && ++tries < 26) setTimeout(settle, 300);
  }};
  setTimeout(settle, behavior === 'smooth' ? 650 : 120);
}};

// - Restore scroll position if coming from soft-refresh fallback -
(function() {{
  try {{
    var sa = sessionStorage.getItem('nuzu_soft_anchor');
    var ss = sessionStorage.getItem('nuzu_soft_scroll');
    sessionStorage.removeItem('nuzu_soft_anchor');
    sessionStorage.removeItem('nuzu_soft_scroll');
    var saEl = sa ? document.getElementById(sa) : null;
    if (saEl) {{
      window._nz_scroll(saEl, 'auto');   // 2.7: under the bar, not behind it
    }} else if (ss) {{
      window.scrollTo(0, parseInt(ss, 10));
    }}
  }} catch(e) {{}}
}})();

// - Detect Web Share API and enable share buttons -
(function() {{
  if (navigator.share) {{
    document.body.classList.add('share-api-available');
  }}
}})();

// - Bottom nav: sync saved badge + scroll spy -
(function() {{
  var bnavSavedBadge = document.getElementById('bnav-saved-badge');
  var bnavSavedBtn   = document.getElementById('bnav-saved-btn');

  function syncBnavBadge() {{
    try {{
      var raw = localStorage.getItem('nuzu_saved_articles');
      var count = raw ? Object.keys(JSON.parse(raw)).length : 0;
      if (bnavSavedBadge) {{
        bnavSavedBadge.textContent = count > 0 ? count : '';
        bnavSavedBadge.style.display = count > 0 ? 'block' : 'none';
      }}
    }} catch(e) {{}}
  }}
  syncBnavBadge();
  setInterval(syncBnavBadge, 3000);

  if (bnavSavedBtn) {{
    bnavSavedBtn.addEventListener('click', function() {{
      var mainSavedBtn = document.getElementById('saved-nav-btn');
      if (mainSavedBtn) mainSavedBtn.click();
    }});
  }}

  // Bottom nav scroll spy — live getBoundingClientRect() on every scroll.
  // Same reason as the main sticky-nav spy: any cache of offsetTop goes stale
  // as iframes/images load and as users change font size or collapse clusters,
  // which causes the wrong tab to light up by one or two positions once MRO
  // has reordered the section DOM. getBoundingClientRect() is always live.
  var bnavItems = document.querySelectorAll('.nuzu-bottom-nav-item[data-section]');
  var bnavItemArr = Array.from(bnavItems);

  var bnavTicking = false;
  function bnavScrollSpy() {{
    if (bnavTicking) return;
    bnavTicking = true;
    requestAnimationFrame(function() {{
      bnavTicking = false;
      // Bottom nav only shows on mobile, where the top sticky nav is 72px.
      var activationLine = 72 + 50;
      var positioned = [];
      bnavItemArr.forEach(function(item) {{
        var el = document.getElementById(item.getAttribute('data-section'));
        if (!el) return;
        var rect = el.getBoundingClientRect();
        positioned.push({{item: item, top: rect.top, bottom: rect.bottom}});
      }});
      positioned.sort(function(a, b) {{ return a.top - b.top; }});
      var active = null;
      for (var i = positioned.length - 1; i >= 0; i--) {{
        if (positioned[i].top <= activationLine) {{ active = positioned[i].item; break; }}
      }}
      if (!active && positioned.length) active = positioned[0].item;
      bnavItems.forEach(function(item) {{ item.classList.remove('active'); }});
      if (active) active.classList.add('active');
    }});
  }}
  window.addEventListener('scroll', bnavScrollSpy, {{ passive: true }});
  window.addEventListener('resize', bnavScrollSpy, {{ passive: true }});
  bnavScrollSpy();

  // Bottom nav tap: smooth scroll + collapse check
  bnavItems.forEach(function(item) {{
    item.addEventListener('click', function(e) {{
      var sectionId = item.getAttribute('data-section');
      if (!sectionId) return;
      e.preventDefault();
      var el = document.getElementById(sectionId);
      if (!el) return;
      _nz_scroll(el, 'smooth');
    }});
  }});
}})();

// - Top sticky-nav tab click: JS scroll instead of native hash anchor -
// Native href="#section-x" links let the browser cache the scroll position
// per URL hash. When MRO reorders sections between builds the cached position
// is stale, sending the user to the wrong place (or nowhere on a re-click of
// the same hash). We intercept every top-nav tab click, prevent the native
// navigation, and compute a fresh getBoundingClientRect() position — exactly
// the same approach the bottom nav tabs already use correctly.
(function() {{
  document.querySelectorAll('.sticky-nav a.nav-link[href^="#"]').forEach(function(link) {{
    link.addEventListener('click', function(e) {{
      var sectionId = link.getAttribute('href').replace(/^#/, '');
      if (!sectionId) return;
      var el = document.getElementById(sectionId);
      if (!el) return;
      e.preventDefault();
      _nz_scroll(el, 'smooth');
    }});
  }});
}})();

// - Article links open in new tab -

// - Bookmark / Save Feature -
(function() {{
  var BKEY = 'nuzu_saved_articles';
  var saved = {{}};
  try {{ var raw = localStorage.getItem(BKEY); if (raw) saved = JSON.parse(raw); }} catch(e) {{}}
  var countBadge = document.getElementById('saved-count-badge');
  var panelList  = document.getElementById('saved-panel-list');
  var panel      = document.getElementById('saved-panel');
  var panelClose = document.getElementById('saved-panel-close');
  var navBtn     = document.getElementById('saved-nav-btn');

  function saveToStorage() {{
    try {{ localStorage.setItem(BKEY, JSON.stringify(saved)); }} catch(e) {{}}
  }}
  function updateBadge() {{
    var count = Object.keys(saved).length;
    if (countBadge) countBadge.textContent = count > 0 ? count : '';
  }}
  function renderPanel() {{
    if (!panelList) return;
    var keys = Object.keys(saved);
    if (keys.length === 0) {{
      panelList.innerHTML = '<p class="saved-panel-empty">No saved articles yet.<br>Tap \u2605 next to any headline to save it.</p>';
      return;
    }}
    panelList.innerHTML = '';
    keys.forEach(function(url) {{
      var item = document.createElement('div');
      item.className = 'saved-item';
      var titleA = document.createElement('a');
      titleA.className = 'saved-item-title';
      titleA.textContent = saved[url];
      titleA.setAttribute('data-url', url);
      titleA.addEventListener('click', function(e) {{
        e.preventDefault();
        // Open in reader
        var fakeLink = document.createElement('a');
        fakeLink.target = '_blank'; fakeLink.rel = 'noopener noreferrer';
        fakeLink.setAttribute('href', url);
        fakeLink.setAttribute('data-title', saved[url]);
        fakeLink.click();
      }});
      var removeBtn = document.createElement('button');
      removeBtn.className = 'saved-item-remove';
      removeBtn.textContent = '\u2715';
      removeBtn.title = 'Remove';
      removeBtn.addEventListener('click', function() {{
        delete saved[url];
        saveToStorage(); updateBadge(); renderPanel();
        document.querySelectorAll('.bookmark-btn[data-link="' + url + '"]').forEach(function(b) {{
          b.classList.remove('saved'); b.title = 'Save for later';
        }});
      }});
      item.appendChild(titleA); item.appendChild(removeBtn);
      panelList.appendChild(item);
    }});
  }}

  // Mark already-saved bookmarks on load
  Object.keys(saved).forEach(function(url) {{
    document.querySelectorAll('.bookmark-btn[data-link="' + url + '"]').forEach(function(b) {{
      b.classList.add('saved'); b.title = 'Saved';
    }});
  }});
  updateBadge();

  document.addEventListener('click', function(e) {{
    var btn = e.target.closest('.bookmark-btn');
    if (!btn) return;
    e.stopPropagation();
    var url   = btn.getAttribute('data-link');
    var title = btn.getAttribute('data-title') || 'Saved Article';
    if (saved[url]) {{
      delete saved[url];
      btn.classList.remove('saved'); btn.title = 'Save for later';
      document.querySelectorAll('.bookmark-btn[data-link="' + url + '"]').forEach(function(b) {{
        b.classList.remove('saved'); b.title = 'Save for later';
      }});
    }} else {{
      saved[url] = title;
      btn.classList.add('saved'); btn.title = 'Saved';
      document.querySelectorAll('.bookmark-btn[data-link="' + url + '"]').forEach(function(b) {{
        b.classList.add('saved'); b.title = 'Saved';
      }});
    }}
    saveToStorage(); updateBadge(); renderPanel();
  }});

  if (navBtn) navBtn.addEventListener('click', function() {{
    renderPanel();
    if (panel) panel.classList.toggle('open');
  }});
  if (panelClose) panelClose.addEventListener('click', function() {{
    if (panel) panel.classList.remove('open');
  }});
}})();

// - MRO Smooth Scroll -
// When the same article URL appears in two sections (e.g. a streaming story
// caught by both Tech and Culture keyword filters), FIX 1 now gives each copy a
// globally-unique id (cl-HASH-SID-anchor), so getElementById no longer collides
// across sections. The section-scoped lookup below still runs first as
// belt-and-suspenders, with a full-page fallback so a click never silently fails.
(function() {{
  var NAV_HEIGHT = 60;
  document.querySelectorAll('.mro-card').forEach(function(card) {{
    card.addEventListener('click', function() {{
      var anchorCluster = card.getAttribute('data-anchor-cluster');
      var anchorSingle  = card.getAttribute('data-anchor-single');
      var sectionId     = card.getAttribute('data-section');
      // Prefer scoped search so duplicate IDs across sections don't mislead
      var target = null;
      if (sectionId) {{
        var secEl = document.getElementById(sectionId);
        if (secEl) {{
          target = secEl.querySelector('[id="' + anchorCluster + '"]') ||
                   secEl.querySelector('[id="' + anchorSingle + '"]');
        }}
      }}
      if (!target) {{
        var _fb = document.getElementById(anchorCluster) || document.getElementById(anchorSingle);
        if (_fb) {{
          var _fbWrap = _fb.closest('.section-wrap');
          if (_fbWrap && _fbWrap.id === sectionId) target = _fb;
        }}
      }}
      if (!target) return;
      var section = target.closest('.section-columns');
      if (section && section.classList.contains('collapsed')) {{
        section.classList.remove('collapsed');
        var btn = document.querySelector('[data-target="' + section.id + '"]');
        if (btn) btn.innerHTML = '&#9660;';
      }}
      var clusterItems = target.querySelector('.cluster-items-wrap');
      if (clusterItems && clusterItems.classList.contains('collapsed')) {{
        clusterItems.classList.remove('collapsed');
        var toggleBtn = target.querySelector('.cluster-toggle-btn');
        if (toggleBtn) {{ toggleBtn.textContent = '\u25bc Hide coverage'; toggleBtn.classList.add('open'); }}
      }}
      // Route through _nz_scroll so content-visibility + lazy-image settle is handled
      window._nz_scroll(target, 'smooth');
      target.style.transition = 'outline 0s';
      target.style.outline = '2px solid var(--ink-1)';
      setTimeout(function() {{ target.style.transition = 'outline 0.8s'; target.style.outline = 'none'; }}, 1400);
    }});
  }});
}})();

// - Light/Dark mode (default: DARK) -
(function() {{
  var LKEY = 'nuzu_light_mode';
  var toggle   = document.getElementById('light-mode-toggle');
  var floatBtn = document.getElementById('float-mode-btn');
  if (!toggle) return;
  function setMode(isLight) {{
    if (isLight) {{
      document.body.classList.add('light-mode');
      toggle.checked = true;   // checked = right = light
    }} else {{
      document.body.classList.remove('light-mode');
      toggle.checked = false;  // unchecked = left = dark (default)
    }}
    if (floatBtn) floatBtn.textContent = isLight ? '\u2600' : '\u263E';
    try {{ localStorage.setItem(LKEY, isLight ? '1' : '0'); }} catch(e) {{}}
  }}
  // Respect system preference first, then stored pref, default = dark
  var stored = null;
  try {{ stored = localStorage.getItem(LKEY); }} catch(e) {{}}
  if (stored === '1') {{
    setMode(true);
  }} else if (stored === null && window.innerWidth > 900 && window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {{
    setMode(true);
  }} else {{
    setMode(false); // default dark
  }}
  toggle.addEventListener('change', function() {{ setMode(toggle.checked); }});
  if (floatBtn) floatBtn.addEventListener('click', function() {{
    setMode(!document.body.classList.contains('light-mode'));
  }});
  // Respect system preference changes
  if (window.matchMedia) {{
    window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', function(e) {{
      var storedPref = null;
      try {{ storedPref = localStorage.getItem(LKEY); }} catch(ex) {{}}
      if (storedPref === null && window.innerWidth > 900) setMode(e.matches);
    }});
  }}
}})();

// - Video feed toggle (desktop + mobile section videos) -
(function() {{
  var VKEY    = 'nuzu_video_on';
  var vtoggle = document.getElementById('video-feed-toggle');
  var banner  = document.querySelector('.banner');
  function _loadMSV() {{
    if (window.innerWidth > 900) return;
    document.querySelectorAll('.mobile-section-video-wrap iframe[data-msv-src]').forEach(function(ifr) {{
      ifr.src = ifr.getAttribute('data-msv-src'); ifr.removeAttribute('data-msv-src');
    }});
  }}
  // 2.6: a phone opens with video OFF (the user, 7 Dec 2026) - nothing loads until it is turned on.
  var savedV = null;
  try {{ savedV = localStorage.getItem(VKEY); }} catch(e) {{}}
  // 2.6.1: only a touch phone gets the phone default - a computer's narrow window (200% scaling) never does.
  var phoneOff = savedV === null && window.innerWidth <= 900 &&
      !(window.matchMedia && window.matchMedia('(hover: hover) and (pointer: fine)').matches);
  if (savedV !== '0' && !phoneOff) _loadMSV();
  function _killMSV() {{
    document.querySelectorAll('.mobile-section-video-wrap').forEach(function(el) {{
      el.classList.add('msv-killed');
      var ifr = el.querySelector('iframe'); if (ifr) ifr.src = 'about:blank';
    }});
  }}
  function _restoreMSV() {{
    document.querySelectorAll('.mobile-section-video-wrap').forEach(function(el) {{
      el.classList.remove('msv-killed');
    }});
    _loadMSV();
  }}
  if (!vtoggle) return;
  function setVideoMode(on, passing) {{
    if (banner) {{
      if (on) {{
        var insets = banner.querySelectorAll('.youtube-inset');
        insets.forEach(function(inset, i) {{
          var existing = inset.querySelector('iframe');
          if (existing && existing.src && existing.src !== 'about:blank') return;
          var iframe = existing || document.createElement('iframe');
          iframe.src = MAIN_FEED_SRCS[i] || MAIN_FEED_SRCS[0];
          iframe.setAttribute('allow', 'autoplay;encrypted-media');
          iframe.setAttribute('allowfullscreen', '');
          iframe.style.cssText = 'width:100%;height:100%;border:none;display:block;';
          if (!existing) inset.appendChild(iframe);
        }});
        banner.style.display = '';
      }} else {{
        banner.querySelectorAll('.youtube-inset iframe').forEach(function(iframe) {{
          iframe.src = 'about:blank';
        }});
        banner.style.display = 'none';
      }}
    }}
    if (on) {{ _restoreMSV(); }} else {{ _killMSV(); }}
    vtoggle.checked = !on;
    // 2.6.1: the phone default is never saved - only a switch the reader flips is remembered.
    if (!passing) {{ try {{ localStorage.setItem(VKEY, on ? '1' : '0'); }} catch(e) {{}} }}
  }}
  if (savedV === '0') setVideoMode(false); else if (phoneOff) setVideoMode(false, true);
  vtoggle.addEventListener('change', function() {{ setVideoMode(!vtoggle.checked); }});
  // Wire mobile video toggle to same setVideoMode
  var mobileVToggle = document.getElementById('mobile-video-toggle');
  if (mobileVToggle) {{
    // Sync initial state
    if (savedV === '0' || phoneOff) mobileVToggle.checked = true;
    mobileVToggle.addEventListener('change', function() {{
      setVideoMode(!mobileVToggle.checked);
      if (vtoggle) vtoggle.checked = mobileVToggle.checked;
    }});
  }}
}})();

// - Search bar -
(function() {{
  var input   = document.getElementById('news-search-input');
  var btn     = document.getElementById('news-search-btn');
  var countEl = document.getElementById('search-result-count');
  if (!input || !btn) return;
  var allHeadlines = Array.from(document.querySelectorAll('.headline, .cluster'));
  function clearFilter() {{
    allHeadlines.forEach(function(el) {{ el.classList.remove('search-hidden','search-match'); }});
    if (countEl) countEl.textContent = '';
  }}
  function liveFilter(q) {{
    if (!q) {{ clearFilter(); return; }}
    var lower = q.toLowerCase();
    var matches = 0; var firstMatch = null;
    allHeadlines.forEach(function(el) {{
      var text = (el.textContent || '').toLowerCase();
      if (text.indexOf(lower) !== -1) {{
        el.classList.remove('search-hidden'); el.classList.add('search-match');
        if (!firstMatch) firstMatch = el; matches++;
      }} else {{
        el.classList.add('search-hidden'); el.classList.remove('search-match');
      }}
    }});
    document.querySelectorAll('.search-match').forEach(function(el) {{
      var section = el.closest('.section-columns');
      if (section && section.classList.contains('collapsed')) {{
        section.classList.remove('collapsed');
        var colBtn = document.querySelector('[data-target="' + section.id + '"]');
        if (colBtn) colBtn.innerHTML = '&#9660;';
      }}
    }});
    if (firstMatch) {{
      requestAnimationFrame(function() {{
        window._nz_scroll(firstMatch, 'smooth');   // 2.7
      }});
    }}
    if (countEl) {{
      if (matches > 0) {{
        countEl.textContent = matches + ' match' + (matches !== 1 ? 'es' : '') + ' on this page';
        countEl.style.color = 'var(--nuzu-muted)'; countEl.style.cursor = 'default'; countEl.onclick = null;
      }} else {{
        countEl.textContent = 'No matches \u2014 search Google News \u2192';
        countEl.style.color = 'var(--ink-1)'; countEl.style.cursor = 'pointer';
        countEl.onclick = function() {{ window.open('https://news.google.com/search?q=' + encodeURIComponent(input.value.trim()) + '&hl=en-US&gl=US&ceid=US:en', '_blank'); }};
      }}
    }}
  }}
  function googleFallback() {{
    var q = input.value.trim();
    if (!q) return;
    window.open('https://news.google.com/search?q=' + encodeURIComponent(q) + '&hl=en-US&gl=US&ceid=US:en', '_blank');
  }}
  var debounceTimer = null;
  function toggleClearBtn() {{
    var clearBtn = document.getElementById('search-clear-btn');
    if (clearBtn) clearBtn.style.display = input.value.length ? 'block' : 'none';
  }}
  var clearBtn = document.getElementById('search-clear-btn');
  if (clearBtn) {{
    clearBtn.addEventListener('click', function() {{ input.value = ''; clearFilter(); toggleClearBtn(); input.focus(); }});
    clearBtn.addEventListener('mouseenter', function() {{ clearBtn.style.color = 'var(--nuzu-white)'; }});
    clearBtn.addEventListener('mouseleave', function() {{ clearBtn.style.color = 'var(--nuzu-muted)'; }});
  }}
  input.addEventListener('input', function() {{
    clearTimeout(debounceTimer);
    toggleClearBtn();
    debounceTimer = setTimeout(function() {{ liveFilter(input.value.trim()); }}, 180);
  }});
  input.addEventListener('keydown', function(e) {{
    if (e.key === 'Enter') {{
      var q = input.value.trim();
      var matches = document.querySelectorAll('.search-match').length;
      if (matches === 0 && q) googleFallback();
    }}
    if (e.key === 'Escape') {{ input.value = ''; clearFilter(); toggleClearBtn(); }}
  }});
  btn.addEventListener('click', function() {{
    var q = input.value.trim(); if (!q) return;
    var matches = document.querySelectorAll('.search-match').length;
    if (matches === 0) {{
      googleFallback();
    }} else {{
      // Scroll to first on-page match instead of leaving the site
      var first = document.querySelector('.search-match');
      if (first) first.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    }}
  }});
}})();

// - Keyboard shortcuts & J/K navigation -
(function() {{
  var sections = ['section-us','section-mideast','section-world','section-tech','section-business','section-sports','section-culture'];
  var allHl = [], kbIdx = -1;
  function refreshHl() {{ allHl = Array.from(document.querySelectorAll('.headline:not(.search-hidden), .cluster:not(.search-hidden)')); }}
  function setKbFocus(idx) {{
    allHl.forEach(function(el) {{ el.style.outline = ''; }});
    if (idx < 0 || idx >= allHl.length) return;
    var el = allHl[idx];
    el.style.outline = '2px solid var(--ink-1)'; el.style.outlineOffset = '2px'; el.style.borderRadius = '4px';
    window.scrollTo({{ top: el.getBoundingClientRect().top + window.pageYOffset - window._nz_nh(), behavior: 'smooth' }});
  }}
  document.addEventListener('keydown', function(e) {{
    var tag = (document.activeElement.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea') return;
    if (e.key === '/') {{ e.preventDefault(); var inp = document.getElementById('news-search-input'); if (inp) inp.focus(); return; }}
    var num = parseInt(e.key, 10);
    if (num >= 1 && num <= 8) {{
      var sid = sections[num - 1];
      var el = document.getElementById(sid);
      if (el) _nz_scroll(el, 'smooth');
      return;
    }}
    if (e.key === 'j' || e.key === 'J') {{ e.preventDefault(); refreshHl(); kbIdx = Math.min(kbIdx+1, allHl.length-1); setKbFocus(kbIdx); return; }}
    if (e.key === 'k' || e.key === 'K') {{ e.preventDefault(); refreshHl(); kbIdx = Math.max(kbIdx-1, 0); setKbFocus(kbIdx); return; }}
    if (e.key === 'Enter' && kbIdx >= 0 && allHl[kbIdx]) {{ var lnk = allHl[kbIdx].querySelector('a.link'); if (lnk) window.open(lnk.href,'_blank','noopener'); return; }}
    if ((e.key === 's' || e.key === 'S') && kbIdx >= 0 && allHl[kbIdx]) {{
      e.preventDefault();
      var btn = allHl[kbIdx].querySelector('.bookmark-btn');
      if (btn) btn.click();
      return;
    }}
    if (e.key === '?' && !e.shiftKey === false) {{
      e.preventDefault();
      alert('NUZU keyboard shortcuts:\\n\\n  J / K   — next / previous headline\\n  Enter   — open focused article\\n  S       — save/bookmark focused article\\n  /       — focus search\\n  1-8     — jump to section\\n  Esc     — clear focus');
      return;
    }}
    if (e.key === 'Escape') {{ allHl.forEach(function(el) {{ el.style.outline=''; }}); kbIdx=-1; }}
  }});
}})();

// - Rotating Breaking Banner -
(function() {{
  var items = window._bbItems || [];
  var banner = document.getElementById('breaking-banner');
  if (!items.length || !banner) return;
  var scrollEl    = document.getElementById('bb-scroll');
  var sectionPill = document.getElementById('bb-section-pill');
  var idx = 0;
  var multi = items.length > 1;
  function show(i) {{
    var item = items[i % items.length];
    if (!item) return;
    if (scrollEl) {{
      // One marquee for desktop AND mobile: the headline scrolls inside the
      // clipping .bb-text viewport, so it never runs under the BREAKING label.
      // Constant ~90px/s speed regardless of headline length.
      scrollEl.style.animation = 'none';
      scrollEl.textContent = item.title;
      void scrollEl.offsetWidth;                       // reflow so the animation restarts cleanly
      var dist = scrollEl.scrollWidth || 1200;         // viewport + text width, px
      var dur  = Math.max(8, Math.min(24, dist / 90));
      scrollEl.style.animation = 'bb-marquee ' + dur.toFixed(1) + 's linear ' + (multi ? 'forwards' : 'infinite');
    }}
    if (sectionPill && item.section) {{
      sectionPill.textContent = item.section;
      sectionPill.style.display = 'inline-flex';
      sectionPill.style.background = 'transparent';
      sectionPill.style.color = item.scolor || 'var(--ink-2)';
      sectionPill.style.border = '1px solid ' + (item.scolor || 'var(--rule-2)');
    }} else if (sectionPill) {{
      sectionPill.style.display = 'none';
    }}
  }}
  show(0);
  // Advance only when the current headline finishes scrolling, so the text
  // never swaps mid-scroll.
  if (multi && scrollEl) {{
    scrollEl.addEventListener('animationend', function(e) {{
      if (e.animationName === 'bb-marquee') {{ idx = (idx + 1) % items.length; show(idx); }}
    }});
  }}
}})();

// - Read-article dimming -
(function() {{
  var READ_KEY = 'nuzu_read_links';
  var readLinks = new Set();
  try {{ var raw = localStorage.getItem(READ_KEY); if (raw) readLinks = new Set(JSON.parse(raw)); }} catch(e) {{}}
  function saveRead() {{ try {{ localStorage.setItem(READ_KEY, JSON.stringify([...readLinks].slice(-2000))); }} catch(e) {{}} }}
  document.querySelectorAll('[data-link]').forEach(function(el) {{
    var lnk = el.getAttribute('data-link');
    if (lnk && readLinks.has(lnk)) el.classList.add('seen-item');
  }});
  document.addEventListener('click', function(e) {{
    var link = e.target.closest('a.link, .ts-link');
    if (!link) return;
    var article = link.closest('[data-link]') || link.closest('.top-story-card');
    if (!article) return;
    var lnk = article.getAttribute('data-link') || link.getAttribute('href');
    if (lnk && lnk !== '#') {{ readLinks.add(lnk); article.classList.add('seen-item'); saveRead(); }}
  }});
}})();

// - Section collapse -
(function() {{
  var CKEY = 'nuzu_collapsed';
  var SKEY = 'nuzu_scroll';
  var collapsed = new Set();
  try {{ var raw = localStorage.getItem(CKEY); if (raw) collapsed = new Set(JSON.parse(raw)); }} catch(e) {{}}
  function saveCollapsed() {{ try {{ localStorage.setItem(CKEY, JSON.stringify([...collapsed])); }} catch(e) {{}} }}
  collapsed.forEach(function(id) {{
    var el = document.getElementById(id);
    var btn = document.querySelector('[data-target="' + id + '"]');
    if (el) el.classList.add('collapsed');
    if (btn) btn.innerHTML = '&#9654;';
  }});
  document.addEventListener('click', function(e) {{
    var btn = e.target.closest('.section-collapse-btn');
    if (!btn) return;
    var targetId = btn.getAttribute('data-target');
    var target = document.getElementById(targetId);
    if (!target) return;
    if (target.classList.contains('collapsed')) {{
      target.classList.remove('collapsed'); btn.innerHTML = '&#9660;'; collapsed.delete(targetId);
    }} else {{
      target.classList.add('collapsed'); btn.innerHTML = '&#9654;'; collapsed.add(targetId);
    }}
    saveCollapsed();
    setTimeout(nuzu_equalColHeights, 50);
  }});
  // REMOVED: localStorage scroll restore was here. Sections reorder every hour,
  // so a saved pixel offset maps to a DIFFERENT section on the next load —
  // exactly the "first click lands wrong" root cause. We now let the page load
  // at the top (or hash-anchor if present) and let the user navigate fresh.
  window.addEventListener('beforeunload', function() {{
    try {{ localStorage.setItem(SKEY, Math.round(window.pageYOffset)); }} catch(e) {{}}
  }});
}})();

// - Cluster expand/collapse -
(function() {{
  function toggleCluster(targetId) {{
    var wrap = document.getElementById(targetId);
    if (!wrap) return;
    var btn = document.querySelector('.cluster-toggle-btn[data-target="' + targetId + '"]');
    if (wrap.classList.contains('collapsed')) {{
      wrap.classList.remove('collapsed');
      if (btn) {{ btn.innerHTML = '&#9660; Hide coverage'; btn.classList.add('open'); }}
    }} else {{
      wrap.classList.add('collapsed');
      if (btn) {{ btn.innerHTML = '&#9654; Show all coverage'; btn.classList.remove('open'); }}
    }}
    nuzu_equalColHeights();
  }}
  document.addEventListener('click', function(e) {{
    var btn = e.target.closest('.cluster-toggle-btn');
    if (btn) {{ e.stopPropagation(); toggleCluster(btn.getAttribute('data-target')); return; }}
    if (e.target.closest('.link, .bookmark-btn')) return;
    var cluster = e.target.closest('.cluster');
    if (!cluster) return;
    var innerBtn = cluster.querySelector('.cluster-toggle-btn');
    if (innerBtn) toggleCluster(innerBtn.getAttribute('data-target'));
  }});
}})();

// - Equal-height Breaking / Recent columns -
// Breaking column DICTATES the height. Recent column is force-clipped to
// match Breaking's natural height exactly (overflow hidden). If Breaking
// is short, Recent is short too — no dead empty space on either side.
function nuzu_equalColHeights() {{
  if (window.innerWidth <= 900) return;
  document.querySelectorAll('.container.equal-cols').forEach(function(container) {{
    var cols = container.querySelectorAll(':scope > .column');
    if (cols.length < 2) return;
    var bCard = cols[0].querySelector('.section-col-card');
    var rCard = cols[1].querySelector('.section-col-card');
    if (!bCard || !rCard) return;
    // Skip sections that are collapsed or not rendered
    var wrap = container.closest('.section-columns');
    if (wrap && wrap.classList.contains('collapsed')) return;

    // Reset BOTH cards so we can measure Breaking's natural height cleanly.
    bCard.style.height = '';
    bCard.style.maxHeight = '';
    bCard.style.minHeight = '';
    bCard.style.overflow = '';
    rCard.style.height = '';
    rCard.style.maxHeight = '';
    rCard.style.minHeight = '';
    rCard.style.overflow = '';

    // align-items: stretch (default) would force Breaking to match Recent.
    // Temporarily switch to flex-start so Breaking sits at its NATURAL height.
    var prevAlign = container.style.alignItems;
    container.style.alignItems = 'flex-start';
    void container.offsetHeight; // force reflow

    // Measure Breaking's natural height in the fully-collapsed resting state.
    var bH = Math.round(bCard.getBoundingClientRect().height);

    // Restore align-items so layout doesn't flash
    container.style.alignItems = prevAlign;

    if (bH < 50) return; // not painted yet, try again later

    // Force Recent to exactly Breaking's height, clip anything longer.
    // Breaking stays at its natural size (no stretch, no padding).
    rCard.style.height = bH + 'px';
    rCard.style.maxHeight = bH + 'px';
    rCard.style.overflow = 'hidden';
  }});
}}
// Run on load (small delay for fonts/content to settle)
setTimeout(nuzu_equalColHeights, 400);
setTimeout(nuzu_equalColHeights, 900);
setTimeout(nuzu_equalColHeights, 1800);
setTimeout(nuzu_equalColHeights, 3500);
window.addEventListener('resize', nuzu_equalColHeights, {{ passive: true }});
// Re-run when favicon images finish loading (they can affect Breaking height)
window.addEventListener('load', function(){{ setTimeout(nuzu_equalColHeights, 150); }});
document.addEventListener('load', function(e){{
  if (e.target && e.target.tagName === 'IMG') setTimeout(nuzu_equalColHeights, 60);
}}, true);

// - Scroll spy -
(function() {{
  var sections = [
    {{id:'section-us',cls:'nav-us'}},{{id:'section-mideast',cls:'nav-mideast'}},
    {{id:'section-world',cls:'nav-world'}},{{id:'section-tech',cls:'nav-tech'}},
    {{id:'section-business',cls:'nav-business'}},{{id:'section-sports',cls:'nav-sports'}},
    {{id:'section-culture',cls:'nav-culture'}},
  ];
  var navLinks = {{}};
  sections.forEach(function(s) {{ navLinks[s.cls] = document.querySelector('.sticky-nav a.' + s.cls); }});
  // Compute positions LIVE on every scroll using getBoundingClientRect().
  // Previous implementations cached el.offsetTop at load (and on resize), but:
  //   1. offsetTop is relative to offsetParent — not the viewport — which can
  //      produce ordering bugs when sections live inside different wrappers.
  //   2. Section heights shift AFTER the snapshot whenever YouTube iframes
  //      load, lazy images fill in, users tap A+/A- font size, or clusters
  //      collapse/expand — none of which fire a resize event. A cache that
  //      goes stale causes exactly the "one-tab-off / two-tabs-off" drift
  //      seen when MRO sorts sections by popularity.
  // getBoundingClientRect() is always live and viewport-relative, so the
  // correct tab highlights no matter how sections are ordered in the DOM.
  var ticking = false;
  function onScroll() {{
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(function() {{
      ticking = false;
      var navHeight = (window.innerWidth <= 900 ? 72 : 48);
      var activationLine = navHeight + 40;
      var positioned = [];
      sections.forEach(function(s) {{
        var el = document.getElementById(s.id);
        if (!el) return;
        var rect = el.getBoundingClientRect();
        positioned.push({{cls: s.cls, top: rect.top, bottom: rect.bottom}});
      }});
      positioned.sort(function(a, b) {{ return a.top - b.top; }});
      // Active = the last section whose top has scrolled past the activation
      // line. If we're above every section, highlight the topmost one.
      var active = null;
      for (var i = positioned.length - 1; i >= 0; i--) {{
        if (positioned[i].top <= activationLine) {{ active = positioned[i].cls; break; }}
      }}
      if (!active && positioned.length) active = positioned[0].cls;
      sections.forEach(function(s) {{
        var link = navLinks[s.cls]; if (!link) return;
        if (s.cls === active) link.classList.add('nav-active');
        else link.classList.remove('nav-active');
      }});
    }});
  }}
  window.addEventListener('scroll', onScroll, {{passive:true}});
  window.addEventListener('resize', onScroll, {{passive:true}});
  onScroll();
}})();

// - Updated ago -
(function() {{
  var el = document.getElementById('nav-updated-ago');
  if (!el || !window._bbUpdateTs) return;
  function tick() {{
    var diff = Math.floor((Date.now() / 1000) - window._bbUpdateTs);
    var str = '';
    if (diff < 60) str = 'Updated just now';
    else if (diff < 3600) str = 'Updated ' + Math.floor(diff / 60) + 'm ago';
    else str = 'Updated ' + Math.floor(diff / 3600) + 'h ago';
    el.textContent = str;
  }}
  tick(); setInterval(tick, 30000);
}})();

// - Auto-refresh via feed.json polling -
(function() {{
  var FEED_URL = 'feed.json';
  var POLL_MS  = 5 * 60 * 1000;
  var lastUpdated = null;
  function checkForUpdates() {{
    fetch(FEED_URL + '?_=' + Date.now())
      .then(function(r) {{ return r.json(); }})
      .then(function(data) {{
        var newUpdated = data.updated || null;
        if (lastUpdated === null) {{ lastUpdated = newUpdated; return; }}
        if (newUpdated && newUpdated !== lastUpdated) {{ lastUpdated = newUpdated; showRefreshToast(); }}
      }})
      .catch(function() {{}});
  }}
  setInterval(checkForUpdates, POLL_MS);
  setTimeout(checkForUpdates, 10000);
}})();

// - Pull-to-refresh -
(function() {{
  var indicator = document.getElementById('ptr-indicator');
  if (!indicator) return;
  var startY = 0; var pulling = false;
  document.addEventListener('touchstart', function(e) {{
    if (window.scrollY === 0) {{ startY = e.touches[0].clientY; pulling = true; }}
  }}, {{passive:true}});
  document.addEventListener('touchmove', function(e) {{
    if (!pulling) return;
    var dist = e.touches[0].clientY - startY;
    if (dist > 60) {{ indicator.classList.add('visible'); }}
  }}, {{passive:true}});
  document.addEventListener('touchend', function() {{
    if (indicator.classList.contains('visible')) {{ location.reload(); }}
    indicator.classList.remove('visible');
    pulling = false;
  }});
}})();

// - Main-page audio single-source enforcement via postMessage -
(function() {{
  window.addEventListener('message', function(e) {{
    if (!e.data || typeof e.data !== 'string') return;
    var data; try {{ data = JSON.parse(e.data); }} catch(x) {{ return; }}
    if (data.event !== 'infoDelivery' || !data.info) return;
    var info = data.info;
    var isPlaying = (info.playerState === 1);
    var isUnmuted = (typeof info.muted !== 'undefined' && !info.muted && info.volume > 0);
    if (!isPlaying || !isUnmuted) return;
    var mainIframes = document.querySelectorAll('.banner .youtube-inset iframe');
    var activeInset = null;
    mainIframes.forEach(function(iframe) {{ if (iframe.contentWindow === e.source) activeInset = iframe.closest('.youtube-inset'); }});
    if (!activeInset) return;
    document.querySelectorAll('.banner .youtube-inset').forEach(function(inset) {{
      inset.classList.remove('audio-active'); inset.style.outline = '';
      var f = inset.querySelector('iframe');
      if (f && inset !== activeInset) {{
        try {{ f.contentWindow.postMessage(JSON.stringify({{event:'command',func:'mute',args:[]}}), '*'); }} catch(ex) {{}}
      }}
    }});
    activeInset.classList.add('audio-active');
    activeInset.style.outline = '3px solid #FFFFFF';
    activeInset.style.outlineOffset = '2px';
  }});
}})();

// - Waiting Room -
(function() {{
  var openBtn  = document.getElementById('wr-fullscreen-btn');
  var overlay  = document.getElementById('wr-overlay');
  var closeBtn = document.getElementById('wr-close-btn');
  var grid     = document.getElementById('wr-grid');
  if (!openBtn || !overlay || !closeBtn || !grid) return;
  var _mainBannerVisible = false;
  var _wrIsOpen = false;
  var _overlayIsFullscreen = false; // true only when the overlay element itself is fullscreen

  function _suspendMainVideos() {{
    var banner = document.querySelector('.banner');
    if (!banner) return;
    _mainBannerVisible = (banner.style.display !== 'none');
    if (window.players && window.players.length) {{
      window.players.forEach(function(p) {{ try {{ p.destroy(); }} catch(e) {{}} }});
      window.players = [];
    }}
    banner.querySelectorAll('.youtube-inset iframe').forEach(function(iframe) {{ iframe.src = 'about:blank'; }});
  }}
  function _restoreMainVideos() {{
    var banner = document.querySelector('.banner');
    if (!banner || !_mainBannerVisible) return;
    banner.style.display = '';
    var insets = banner.querySelectorAll('.youtube-inset');
    insets.forEach(function(inset, i) {{
      var old = inset.querySelector('iframe');
      if (old) inset.removeChild(old);
      var iframe = document.createElement('iframe');
      iframe.src = MAIN_FEED_SRCS[i] || MAIN_FEED_SRCS[0];
      iframe.setAttribute('allow', 'autoplay;encrypted-media');
      iframe.setAttribute('allowfullscreen', '');
      // No inline style — CSS handles overscan positioning
      inset.appendChild(iframe);
    }});
  }}
  // ── packWRGrid(): compute optimal layout AND apply exact iframe overscan ─────
  //
  // WHY STATIC CSS OVERSCAN FAILED:
  // A 5×2 grid on 1440×856px gives cells of 286×426px (AR=0.67).
  // YouTube renders 16:9 video inside the iframe, padding with black bars.
  // The video fills the cell width (286px), so rendered height = 286/1.778 = 161px.
  // That leaves (426-161)/2 = 132px of black bar above AND below.
  // To push those bars off screen we need iframe height = cell_h + 2×132 = 690px.
  // As a percentage: 690/426 = 162%. Our 112% only covered 12px — useless.
  //
  // The required overscan factor is: max(cellAR/videoAR, videoAR/cellAR)
  // which varies from ~141% (4×3) to ~265% (5×2) to ~319% (6×2).
  // It must be calculated FROM REAL CELL DIMENSIONS after the grid is laid out.
  //
  // HOW IT NOW WORKS:
  // 1. Set grid-template-columns/rows to chosen layout
  // 2. Force a reflow (offsetWidth read)
  // 3. Measure each cell's real clientWidth × clientHeight
  // 4. Calculate exact overscan percentage needed to push black bars off-screen
  // 5. Apply as position:absolute inline style on every iframe
  //
  var VIDEO_AR = 16 / 9;   // YouTube's native content aspect ratio

  function _applyOverscanToCell(cell) {{
    var iframe = cell.querySelector('iframe');
    if (!iframe) return;
    var cw = cell.clientWidth;
    var ch = cell.clientHeight;
    if (cw < 1 || ch < 1) return;
    var cellAR = cw / ch;

    // TRANSFORM:SCALE APPROACH
    // ─────────────────────────────────────────────────────────────────────
    // Instead of repositioning the iframe (which always clips some edge),
    // we keep the iframe at width:100% height:100% and scale the WHOLE
    // player up from its center using CSS transform.
    //
    // YouTube renders its 16:9 video + black bars to fill the iframe.
    // After scale(S), the iframe visually fills S×cw × S×ch, centered on
    // the cell center. The black bars are now S×(bar_px) thick — if S is
    // large enough, they extend beyond the cell's overflow:hidden boundary.
    // The video content and ALL controls scale proportionally and remain
    // centered — volume knob, progress bar, fullscreen button all accessible.
    //
    // Required scale:
    //   Taller cell (cellAR < 16/9): scale = ch / (cw/1.778)
    //                                      = ch * 1.778 / cw
    //   Wider cell  (cellAR > 16/9): scale = cw / (ch*1.778)
    //
    // We cap at 1.5× — beyond this the controls shrink visually too much.
    // Any remaining thin black lines at extreme layouts are acceptable.

    var scale;
    if (cellAR < VIDEO_AR) {{
      scale = (ch * VIDEO_AR) / cw;   // taller cell: scale to fill height
    }} else {{
      scale = cw / (ch * VIDEO_AR);   // wider cell: scale to fill width
    }}
    scale = Math.min(scale, 1.05);    // near-zero crop: controls fully accessible

    // Reset any previous position-based overscan styles
    iframe.style.position   = 'relative';
    iframe.style.top        = '';
    iframe.style.bottom     = '';
    iframe.style.left       = '';
    iframe.style.width      = '100%';
    iframe.style.height     = '100%';
    iframe.style.border     = 'none';
    iframe.style.display    = 'block';
    iframe.style.transformOrigin = '50% 50%';
    iframe.style.transform  = 'scale(' + scale.toFixed(4) + ')';
  }}

  function packWRGrid() {{
    var n = WR_FEEDS.length;
    var W = overlay.clientWidth  || window.innerWidth;
    var H = (overlay.clientHeight || window.innerHeight) - 44; // minus header
    if (W < 1 || H < 1) return;
    var GAP = 3;
    var bestCols = 5, bestRows = 2, bestScore = -1;

    for (var cols = 2; cols <= 8; cols++) {{
      var rows = Math.ceil(n / cols);
      var cellW = (W - GAP * (cols - 1) - 6) / cols;
      var cellH = (H - GAP * (rows - 1) - 6) / rows;
      if (cellW < 1 || cellH < 1) continue;
      var cellAR = cellW / cellH;
      // Required overscan (lower = better — less crop needed)
      var overscan = cellAR < VIDEO_AR
        ? (cellH * VIDEO_AR / cellW)
        : (cellW / (cellH * VIDEO_AR));
      var fillRatio  = n / (cols * rows);          // How many cells are used
      var score = fillRatio * 10 - (overscan - 1) * 3;   // Maximise fill, minimise crop
      if (score > bestScore) {{ bestScore = score; bestCols = cols; bestRows = rows; }}
    }}

    grid.style.gridTemplateColumns = 'repeat(' + bestCols + ', 1fr)';
    grid.style.gridTemplateRows    = 'repeat(' + bestRows + ', 1fr)';

    // Force reflow so clientWidth/clientHeight on cells are real measured values
    void grid.offsetWidth;

    // Apply exact overscan to every iframe
    grid.querySelectorAll('.wr-cell').forEach(function(cell) {{
      _applyOverscanToCell(cell);
    }});

    if (window._nuzu_wr_debug) {{
      var sample = grid.querySelector('.wr-cell');
      if (sample) {{
        var cw = sample.clientWidth, ch = sample.clientHeight;
        var pct = ch > 0 ? Math.ceil((ch * VIDEO_AR / cw) * 100) : 0;
        console.log('[WR] layout=' + bestCols + 'x' + bestRows +
          ' cell=' + cw + 'x' + ch + 'px' +
          ' AR=' + (cw/ch).toFixed(3) +
          ' overscan=' + pct + '%' +
          ' fill=' + n + '/' + (bestCols*bestRows));
      }}
    }}
  }}

  function _buildWRGrid() {{
    grid.innerHTML = '';
    WR_FEEDS.forEach(function(feed) {{
      var cell = document.createElement('div'); cell.className = 'wr-cell';
      var iframe = document.createElement('iframe');
      iframe.src = feed.src;
      iframe.setAttribute('allow', 'autoplay;encrypted-media;fullscreen');
      iframe.setAttribute('allowfullscreen', '');
      iframe.setAttribute('frameborder', '0');
      var lbl = document.createElement('div'); lbl.className = 'wr-cell-num'; lbl.textContent = feed.label;
      cell.appendChild(iframe); cell.appendChild(lbl);
      // Party Portal-style click-to-solo: mute every cell, then unmute this one.
      cell.addEventListener('click', function() {{
        var already = cell.classList.contains('wr-audio-active');
        grid.querySelectorAll('iframe').forEach(function(f) {{ try {{ f.contentWindow.postMessage(JSON.stringify({{event:'command',func:'mute',args:[]}}), '*'); }} catch(e) {{}} }});
        grid.querySelectorAll('.wr-cell').forEach(function(c) {{ c.classList.remove('wr-audio-active'); c.style.outline = ''; }});
        if (already) return;
        try {{
          iframe.contentWindow.postMessage(JSON.stringify({{event:'command',func:'unMute',args:[]}}), '*');
          iframe.contentWindow.postMessage(JSON.stringify({{event:'command',func:'setVolume',args:[100]}}), '*');
        }} catch(e) {{}}
        cell.classList.add('wr-audio-active');
      }});
      grid.appendChild(cell);
    }});
    // Two-pass: rAF → rAF ensures grid layout is flushed before we measure cells
    requestAnimationFrame(function() {{
      requestAnimationFrame(function() {{
        packWRGrid();
      }});
    }});
  }}
  function _destroyWRGrid() {{
    grid.querySelectorAll('iframe').forEach(function(iframe) {{ iframe.src = 'about:blank'; }});
    grid.innerHTML = '';
  }}
  function openWR() {{
    if (_wrIsOpen) return; _wrIsOpen = true;
    _suspendMainVideos(); _buildWRGrid();
    overlay.classList.add('wr-open');
    document.body.style.overflow = 'hidden';
    _overlayIsFullscreen = false;
    if (!openWR._resizeHandler) {{
      openWR._resizeHandler = function() {{
        if (_wrIsOpen) {{
          requestAnimationFrame(function() {{ packWRGrid(); }});
        }}
      }};
      window.addEventListener('resize', openWR._resizeHandler);
    }}
    try {{
      var fsReq = overlay.requestFullscreen
        ? overlay.requestFullscreen()
        : (overlay.webkitRequestFullscreen ? (overlay.webkitRequestFullscreen(), Promise.resolve()) : Promise.reject());
      if (fsReq && typeof fsReq.then === 'function') {{
        fsReq.then(function() {{
          _overlayIsFullscreen = true;
          // Fullscreen changes viewport — repack with new dimensions
          requestAnimationFrame(function() {{
            requestAnimationFrame(function() {{ packWRGrid(); }});
          }});
        }}).catch(function() {{}});
      }}
    }} catch(e) {{}}
  }}
  function closeWR() {{
    if (!_wrIsOpen) return; _wrIsOpen = false;
    _overlayIsFullscreen = false;
    overlay.classList.remove('wr-open');
    document.body.style.overflow = '';
    _destroyWRGrid();
    try {{
      if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen();
      else if (document.webkitFullscreenElement && document.webkitExitFullscreen) document.webkitExitFullscreen();
    }} catch(e) {{}}
    setTimeout(function() {{ _restoreMainVideos(); }}, 300);
  }}

  openBtn.addEventListener('click', openWR);
  closeBtn.addEventListener('click', closeWR);

  // ESC key: only close WR when no fullscreen element is active
  // (if a YT video inside WR is fullscreen, ESC exits that video first; a second ESC closes WR)
  document.addEventListener('keydown', function(e) {{
    if (e.key !== 'Escape' || !_wrIsOpen) return;
    var fsEl = document.fullscreenElement || document.webkitFullscreenElement || null;
    if (!fsEl) {{
      // Nothing is fullscreen — either overlay wasn't fullscreen or it already exited
      closeWR();
    }}
    // If fsEl === overlay: the browser is exiting overlay fullscreen via ESC;
    //   fullscreenchange will fire and we handle it there.
    // If fsEl is something else (e.g. a video iframe): the browser exits that video fullscreen;
    //   we do nothing here — the user is back in WR, they press ESC again to close.
  }});

  // fullscreenchange: only close WR when the OVERLAY's fullscreen exits (not a child video)
  function _onFsChange() {{
    if (!_wrIsOpen) return;
    var fsEl = document.fullscreenElement || document.webkitFullscreenElement || null;
    if (fsEl === overlay) {{
      // Overlay just entered fullscreen
      _overlayIsFullscreen = true;
    }} else if (!fsEl && _overlayIsFullscreen) {{
      // Overlay's fullscreen was exited (user pressed ESC or browser forced it)
      _overlayIsFullscreen = false;
      closeWR();
    }}
    // fsEl is non-null but not overlay → a video cell entered/exited fullscreen; don't close WR
  }}
  document.addEventListener('fullscreenchange', _onFsChange);
  document.addEventListener('webkitfullscreenchange', _onFsChange);

  // WR single-audio enforcement
  window.addEventListener('message', function(e) {{
    if (!_wrIsOpen || !e.data || typeof e.data !== 'string') return;
    var data; try {{ data = JSON.parse(e.data); }} catch(x) {{ return; }}
    if (data.event !== 'infoDelivery' || !data.info) return;
    var info = data.info;
    if (!(info.playerState === 1 && typeof info.muted !== 'undefined' && !info.muted && info.volume > 0)) return;
    var wrIframes = grid.querySelectorAll('iframe');
    var activeCell = null;
    wrIframes.forEach(function(iframe) {{ if (iframe.contentWindow === e.source) activeCell = iframe.closest('.wr-cell'); }});
    if (!activeCell) return;
    grid.querySelectorAll('.wr-cell').forEach(function(cell) {{
      cell.style.outline = '';
      if (cell !== activeCell) {{
        var f = cell.querySelector('iframe');
        if (f) {{ try {{ f.contentWindow.postMessage(JSON.stringify({{event:'command',func:'mute',args:[]}}), '*'); }} catch(ex) {{}} }}
      }}
    }});
    activeCell.style.outline = '3px solid #FFFFFF';
    activeCell.style.outlineOffset = '-3px';
  }});
}})();

// - Web Share API -
(function() {{
  if (!navigator.share) return;
  document.addEventListener('click', function(e) {{
    var btn = e.target.closest('.share-btn');
    if (!btn) return;
    e.preventDefault(); e.stopPropagation();
    var title = btn.getAttribute('data-title') || 'NUZU News';
    var url   = btn.getAttribute('data-link')  || window.location.href;
    navigator.share({{ title: 'NUZU News: ' + title, url: url }}).catch(function() {{}});
  }});
}})();

// - Haptic feedback (Android TWA) -
function nuzu_vibrate(ms) {{
  try {{ if (navigator.vibrate) navigator.vibrate(ms || 30); }} catch(e) {{}}
}}
document.addEventListener('click', function(e) {{
  if (e.target.closest('.bookmark-btn')) nuzu_vibrate(40);
  if (e.target.closest('.cluster-toggle-btn')) nuzu_vibrate(20);
}});

// - Light/dark mode: smooth transition -
(function() {{
  var style = document.createElement('style');
  style.textContent = 'body {{ transition: background 0.22s ease, color 0.22s ease; }} .cluster, .headline, .top-story-card {{ transition: background 0.22s ease, border-color 0.22s ease; }}';
  document.head.appendChild(style);
}})();

// - Swipe-to-save gesture (mobile) -
(function() {{
  if (window.innerWidth > 900) return;
  var startX = 0; var startY = 0; var target = null;
  document.addEventListener('touchstart', function(e) {{
    startX = e.touches[0].clientX; startY = e.touches[0].clientY;
    target = e.target.closest('.headline, .cluster-lead');
  }}, {{ passive: true }});
  document.addEventListener('touchend', function(e) {{
    if (!target) return;
    var dx = e.changedTouches[0].clientX - startX;
    var dy = Math.abs(e.changedTouches[0].clientY - startY);
    if (Math.abs(dx) < 60 || dy > 40) return;
    var btn = target.querySelector('.bookmark-btn');
    if (!btn) return;
    if (dx > 60) {{ btn.click(); nuzu_vibrate(50); }}
    target = null;
  }}, {{ passive: true }});
}})();

// - In-app rating prompt (after third session) -
(function() {{
  try {{
    var RKEY = 'nuzu_sessions';
    var sessions = parseInt(localStorage.getItem(RKEY) || '0', 10) + 1;
    localStorage.setItem(RKEY, sessions);
    if (sessions !== 3) return;
    setTimeout(function() {{
      if (window.matchMedia('(display-mode: standalone)').matches ||
          window.matchMedia('(display-mode: minimal-ui)').matches) {{
        // TWA / installed PWA - show native prompt if available
        if (typeof digitalGoods !== 'undefined' || window.Android) return; // handled natively
      }}
      var toast = document.createElement('div');
      toast.id = 'nuzu-rating-toast';
      toast.setAttribute('role', 'dialog');
      toast.setAttribute('aria-label', 'Rate NUZU News');
      toast.style.cssText = [
        'position:fixed','bottom:80px','left:50%','transform:translateX(-50%)',
        'background:var(--paper-2)','border:1px solid var(--rule-2)','border-radius:10px',
        'padding:18px 22px','z-index:9999','box-shadow:0 4px 24px rgba(0,0,0,0.6)',
        'text-align:center','max-width:300px','width:90%','animation:slideUp 0.3s ease'
      ].join(';');
      toast.innerHTML = [
        '<style>@keyframes slideUp{{from{{opacity:0;transform:translateX(-50%) translateY(20px)}}to{{opacity:1;transform:translateX(-50%) translateY(0)}}}}/style',
        '<p style="color:var(--ink-1);font-weight:bold;margin-bottom:6px;font-size:1em">Enjoying NUZU? &#11088;</p>',
        '<p style="color:var(--ink-2);font-size:0.86em;margin-bottom:14px;line-height:1.5">A quick rating helps us reach more readers. Takes 5 seconds.</p>',
        '<div style="display:flex;gap:10px;justify-content:center">',
        '<button id="nuzu-rate-yes" style="background:var(--accent);color:var(--on-accent);border:none;border-radius:6px;padding:9px 18px;font-size:0.88em;font-weight:bold;cursor:pointer">Rate Now</button>',
        '<button id="nuzu-rate-no" style="background:none;color:var(--ink-2);border:1px solid var(--rule-2);border-radius:6px;padding:9px 14px;font-size:0.82em;cursor:pointer">Maybe Later</button>',
        '</div>'
      ].join('');
      document.body.appendChild(toast);
      document.getElementById('nuzu-rate-yes').onclick = function() {{
        nuzu_vibrate(30);
        window.open('https://play.google.com/store/apps/details?id=com.nuzu.news', '_blank', 'noopener');
        toast.remove(); try {{ localStorage.setItem('nuzu_rated','1'); }} catch(ex) {{}}
      }};
      document.getElementById('nuzu-rate-no').onclick = function() {{ toast.remove(); }};
    }}, 45000);
  }} catch(ex) {{}}
}})();

// - SW update notification + periodic sync registration -
(function() {{
  if (!('serviceWorker' in navigator)) return;
  navigator.serviceWorker.ready.then(function(reg) {{
    // Register periodic sync if supported
    if ('periodicSync' in reg) {{
      reg.periodicSync.register('nuzu-headlines-refresh', {{ minInterval: 60 * 60 * 1000 }}).catch(function() {{}});
    }}
    // Listen for SW telling us new content is available
    navigator.serviceWorker.addEventListener('message', function(e) {{
      if (e.data && e.data.type === 'NUZU_UPDATE') showRefreshToast();
    }});
    // Check for new SW waiting
    reg.addEventListener('updatefound', function() {{
      var newWorker = reg.installing;
      newWorker.addEventListener('statechange', function() {{
        if (newWorker.state === 'installed' && navigator.serviceWorker.controller) {{
          showRefreshToast();
        }}
      }});
    }});
  }}).catch(function() {{}});
}})();

// - Open saved panel if URL param present (from manifest shortcut) -
(function() {{
  var params = new URLSearchParams(window.location.search);
  if (params.get('panel') === 'saved') {{
    setTimeout(function() {{
      var btn = document.getElementById('saved-nav-btn');
      if (btn) btn.click();
    }}, 800);
  }}
  var section = params.get('section');
  if (section) {{
    setTimeout(function() {{
      var el = document.getElementById('section-' + section);
      if (el) _nz_scroll(el, 'smooth');
    }}, 600);
  }}
}})();

// - Font size controls -
(function() {{
  var FSKEY='nuzu_font_size', sizes=[13,15,17,19,22], curIdx=1;
  var incBtn=document.getElementById('font-increase-btn'), decBtn=document.getElementById('font-decrease-btn');
  function loadSize() {{
    try {{
      // Check the data-attribute written by the early head-script first
      var preIdx = parseInt(document.documentElement.dataset.fontIdx, 10);
      if (!isNaN(preIdx) && preIdx >= 0 && preIdx < sizes.length) {{ curIdx = preIdx; return; }}
      var s=localStorage.getItem(FSKEY); if(s!==null) curIdx=Math.max(0,Math.min(sizes.length-1,parseInt(s,10)));
    }} catch(e){{}}
  }}
  function applySize() {{
    document.body.style.setProperty('font-size', sizes[curIdx]+'px', 'important');
    document.documentElement.style.fontSize = sizes[curIdx]+'px';
    document.documentElement.dataset.fontIdx = curIdx;
    try {{ localStorage.setItem(FSKEY,curIdx); }} catch(e){{}}
    if(decBtn) {{
      decBtn.disabled = (curIdx <= 0);
      decBtn.style.opacity = (curIdx <= 0) ? '0.35' : '1';
    }}
    if(incBtn) {{
      incBtn.disabled = (curIdx >= sizes.length-1);
      incBtn.style.opacity = (curIdx >= sizes.length-1) ? '0.35' : '1';
    }}
  }}
  loadSize(); applySize();
  if(incBtn) incBtn.addEventListener('click',function(){{ if(curIdx<sizes.length-1){{ curIdx++; applySize(); }} }});
  if(decBtn) decBtn.addEventListener('click',function(){{ if(curIdx>0){{ curIdx--; applySize(); }} }});
}})();

// - Progressive section loading -
(function() {{
  if(!window.IntersectionObserver) return;
  var cols=document.querySelectorAll('.section-columns:not(.collapsed)');
  cols.forEach(function(el){{ el.classList.add('lazy-pending'); }});
  var io=new IntersectionObserver(function(entries) {{
    entries.forEach(function(entry) {{
      if(entry.isIntersecting) {{ requestAnimationFrame(function(){{ entry.target.classList.remove('lazy-pending'); entry.target.classList.add('lazy-loaded'); setTimeout(nuzu_equalColHeights, 80); }}); io.unobserve(entry.target); }}
    }});
  }},{{rootMargin:'120px 0px',threshold:0.01}});
  cols.forEach(function(el){{ io.observe(el); }});
}})();

// - PWA install prompt (Android / Chrome / Edge) -
// Captures beforeinstallprompt when fired, shows a floating button, and
// hides it once the user has installed or dismissed.
(function() {{
  var deferred = null;
  var btn = null;
  function ensureBtn() {{
    if (btn) return btn;
    btn = document.createElement('button');
    btn.className = 'pwa-install-btn';
    btn.setAttribute('aria-label', 'Install NUZU as an app');
    btn.setAttribute('type', 'button');
    btn.innerHTML = '<span class="pwa-icon">&#8595;</span><span>Install App</span>';
    document.body.appendChild(btn);
    btn.addEventListener('click', function() {{
      if (!deferred) return;
      try {{ deferred.prompt(); }} catch (e) {{ return; }}
      deferred.userChoice.then(function(choice) {{
        try {{ localStorage.setItem('nuzu_pwa_install_choice', choice.outcome || 'unknown'); }} catch(e){{}}
        deferred = null;
        btn.classList.remove('pwa-install-visible');
      }}).catch(function(){{}});
    }});
    return btn;
  }}
  // Hide the button if already running as installed PWA
  function isStandalone() {{
    return (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
           window.navigator.standalone === true;
  }}
  if (isStandalone()) return;
  window.addEventListener('beforeinstallprompt', function(e) {{
    e.preventDefault();
    deferred = e;
    var b = ensureBtn();
    // Respect the user if they've already dismissed twice
    try {{
      var skipped = parseInt(localStorage.getItem('nuzu_pwa_skipped') || '0', 10);
      if (skipped >= 2) return;
    }} catch(e2) {{}}
    b.classList.add('pwa-install-visible');
  }});
  window.addEventListener('appinstalled', function() {{
    if (btn) btn.classList.remove('pwa-install-visible');
    deferred = null;
    try {{ localStorage.setItem('nuzu_pwa_installed', '1'); }} catch(e){{}}
  }});
}})();

// - Hero masthead: live date, volume + issue (Roman numerals) -
(function() {{
  function toRoman(num) {{
    if (!isFinite(num) || num < 1) return 'I';
    num = Math.floor(num);
    var map = [
      [1000,'M'],[900,'CM'],[500,'D'],[400,'CD'],
      [100,'C'],[90,'XC'],[50,'L'],[40,'XL'],
      [10,'X'],[9,'IX'],[5,'V'],[4,'IV'],[1,'I']
    ];
    var out = '';
    for (var i=0; i<map.length; i++) {{
      while (num >= map[i][0]) {{ out += map[i][1]; num -= map[i][0]; }}
    }}
    return out;
  }}
  var days = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
  var months = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  var today = new Date();
  var dateStr = days[today.getDay()] + ', ' + months[today.getMonth()] + ' ' + today.getDate() + ', ' + today.getFullYear();

  // Issue 1 = April 20, 2026; Volume increments every 365 issues
  var launch = new Date(2026, 3, 20); // Month is 0-indexed: 3 = April
  var today0 = new Date(today.getFullYear(), today.getMonth(), today.getDate());
  var dayMs = 24*60*60*1000;
  var issueNum = Math.floor((today0 - launch) / dayMs) + 1;
  if (issueNum < 1) issueNum = 1;
  var volumeNum = Math.floor((issueNum - 1) / 365) + 1;
  var issueInVol = issueNum - (volumeNum - 1) * 365;

  var volIssueEl = document.getElementById('mb-vol-issue');
  var dateEl = document.getElementById('mb-date');
  if (volIssueEl) volIssueEl.innerHTML = 'VOL. ' + toRoman(volumeNum) + ' \u00b7 NO. ' + toRoman(issueInVol);
  if (dateEl) dateEl.textContent = dateStr;
}})();


// ── First-launch onboarding interest picker ──
(function() {{
  try {{ if (localStorage.getItem('nuzu_onboarded_v1')) return; }} catch(e) {{ return; }}
  var defs = [
    {{id:'us',       icon:'🇺🇸', label:'US Politics'}},
    {{id:'mideast',  icon:'🌍',            label:'Middle East'}},
    {{id:'tech',     icon:'🔬',            label:'Science, Tech & Health'}},
    {{id:'sports',   icon:'🏆',            label:'Sports'}},
    {{id:'business', icon:'💰',            label:'Business'}},
    {{id:'culture',  icon:'🎬',            label:'Culture'}},
  ];
  var ov = document.createElement('div'); ov.id = 'nuzu-onboard';
  var h = '<div class="onboard-wordmark">NUZU</div>';
  h += '<div class="onboard-sub">Pick your interests to personalize your feed.</div>';
  h += '<div class="onboard-grid" id="ob-grid">';
  defs.forEach(function(d) {{
    h += '<button class="onboard-btn" data-id="'+d.id+'"><span class="ob-icon">'+d.icon+'</span>'+d.label+'</button>';
  }});
  h += '</div><button class="onboard-go" id="ob-go">Get My Feed &#8594;</button>';
  h += '<button class="onboard-skip" id="ob-skip">Skip &amp; see everything</button>';
  ov.innerHTML = h;
  document.body.insertBefore(ov, document.body.firstChild);
  var sel = {{}};
  document.querySelectorAll('#ob-grid .onboard-btn').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      var id = btn.getAttribute('data-id');
      if (sel[id]) {{ delete sel[id]; btn.classList.remove('selected'); }}
      else         {{ sel[id] = 1;    btn.classList.add('selected'); }}
    }});
  }});
  function dismiss(order) {{
    try {{
      localStorage.setItem('nuzu_interest_order', JSON.stringify(order));
      localStorage.setItem('nuzu_onboarded_v1','1');
    }} catch(e) {{}}
    ov.style.transition='opacity 0.35s'; ov.style.opacity='0';
    setTimeout(function(){{ if(ov.parentNode) ov.parentNode.removeChild(ov); }},380);
  }}
  document.getElementById('ob-go').addEventListener('click',function() {{
    var order=Object.keys(sel);
    if(!order.length) order=defs.map(function(d){{return d.id;}});
    dismiss(order);
  }});
  document.getElementById('ob-skip').addEventListener('click',function() {{
    dismiss(defs.map(function(d){{return d.id;}}));
  }});
}})();

// - Source key legend popover -
(function() {{
  var btn = document.getElementById('src-key-btn');
  var pop = document.getElementById('src-key-popover');
  if (!btn || !pop) return;
  btn.addEventListener('click', function(e) {{
    e.stopPropagation();
    pop.classList.toggle('open');
  }});
  document.addEventListener('click', function() {{ pop.classList.remove('open'); }});
  pop.addEventListener('click', function(e) {{ e.stopPropagation(); }});
}})();

}}); // end DOMContentLoaded
</script>
""")

# ORDER-700 (Argus 1.0.2, 14 Nov 2026): the tile being heard is HELD when the window or Argus's
# side tab is resized - narrow, it stays on screen as the phone-size player; wide, it goes first -
# by CSS alone, so its player is never moved or reloaded. TAB and ARGUS full screen inside Argus
# (the one full-screen button anywhere else), never hidden by a resize while full screen, and
# Argus's accent colour in dark mode. A PLAIN string (not an f-string): no doubled braces here,
# and nothing Python 3.11 could object to.
NZ_ARGUS_1_0_2 = """
<style>
/* ORDER-700 (Argus 1.0.2): full screen at every width, and the heard tile held across a resize */
.nz-fs-bar{position:absolute;top:6px;left:6px;display:flex;gap:5px;z-index:6;opacity:0;transition:opacity .15s;pointer-events:none}
.youtube-inset:hover .nz-fs-bar,.mobile-section-video-wrap:hover .nz-fs-bar,.youtube-inset.nz-held-tile .nz-fs-bar{opacity:1;pointer-events:auto}
.mobile-section-video-wrap{position:relative}
.nz-fs-btn{height:24px;min-width:24px;padding:0 8px;border-radius:12px;border:1px solid rgba(255,255,255,.35);background:rgba(0,0,0,.78);color:#fff;font:700 10px/1 Inter,Arial,sans-serif;letter-spacing:.08em;cursor:pointer}
.nz-fs-btn:hover{border-color:#fff}
.youtube-inset.nz-held-tile{order:-1}
@media (max-width:900px){
  .nz-fs-bar{opacity:1;pointer-events:auto}
  body.nz-held .banner{display:block!important}
  body.nz-held .video-grid{display:grid!important;grid-template-columns:1fr!important}
  body.nz-held .banner .youtube-inset:not(.nz-held-tile){display:none!important}
}
body.nz-fs .banner{display:block!important}
</style>
<script>
/* ORDER-700 (Argus 1.0.2) - see bot.py NZ_ARGUS_1_0_2 */
(function(){
  var IN_ARGUS = !!(window.chrome && window.chrome.webview);
  function goFs(el){ try{ if(el.requestFullscreen) el.requestFullscreen(); else if(el.webkitRequestFullscreen) el.webkitRequestFullscreen(); }catch(e){} }
  function button(cls, label, title, fn){
    var b=document.createElement('button'); b.type='button'; b.className='nz-fs-btn '+cls; b.innerHTML=label;
    b.title=title; b.setAttribute('aria-label', title);
    b.addEventListener('click', function(ev){ ev.stopPropagation(); ev.preventDefault(); fn(); });
    return b;
  }
  function bar(holder){
    if(!holder || holder.querySelector('.nz-fs-bar')) return;
    var target=function(){ return holder.querySelector('iframe') || holder; };
    var b=document.createElement('div'); b.className='nz-fs-bar';
    if(IN_ARGUS){
      b.appendChild(button('nz-fs-tab','TAB','Full screen in this tab',function(){ goFs(target()); }));
      b.appendChild(button('nz-fs-argus','ARGUS','Full screen across the whole Argus window',function(){
        try{ window.chrome.webview.postMessage('argus:fill'); }catch(e){} goFs(target()); }));
    } else {
      b.appendChild(button('nz-fs-one','&#9974;','Full screen',function(){ goFs(target()); }));
    }
    holder.appendChild(b);
  }
  function decorate(){ document.querySelectorAll('.youtube-inset, .mobile-section-video-wrap').forEach(bar); }
  var accentNow=null;
  function accent(){
    var r=document.body.style;
    if(!accentNow || document.body.classList.contains('light-mode')){ r.removeProperty('--nuzu-blue'); return; }
    r.setProperty('--nuzu-blue', accentNow);
  }
  function sync(){
    var held=document.querySelector('.youtube-inset.audio-active');
    document.body.classList.toggle('nz-held', !!held);
    document.querySelectorAll('.youtube-inset.nz-held-tile').forEach(function(el){ if(el!==held) el.classList.remove('nz-held-tile'); });
    if(held && !held.classList.contains('nz-held-tile')) held.classList.add('nz-held-tile');
    accent();
  }
  function fs(){ document.body.classList.toggle('nz-fs', !!(document.fullscreenElement||document.webkitFullscreenElement)); }
  /* Argus hands in its theme colour (null on its own Onyx: NUZU's dark already is Argus Onyx) */
  window.__argusSetAccent=function(c){ accentNow=(c && /^#[0-9a-fA-F]{6}$/.test(c)) ? c : null; if(document.body) accent(); };
  function start(){
    decorate(); sync();
    new MutationObserver(function(list){
      var again=false;
      for(var i=0;i<list.length;i++){ if(list[i].type==='childList'){ again=true; break; } }
      if(again) decorate();
      sync();
    }).observe(document.body, {subtree:true, childList:true, attributes:true, attributeFilter:['class']});
    document.addEventListener('fullscreenchange', fs); document.addEventListener('webkitfullscreenchange', fs);
  }
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
</script>
"""
NZ_NUZU_2_4 = """
<style>
/* NUZU 2.4 (ORDER-701) - see bot.py NZ_NUZU_2_4 */
.nz-also{display:inline-block;margin-left:6px;padding:0 6px;border:1px solid var(--rule-2,rgba(128,128,128,.5));border-radius:8px;font:700 10px/16px Inter,Arial,sans-serif;letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2,#c9cfdb);white-space:nowrap;vertical-align:1px}
/* B5: the top bar shared with Party Portal - SAVED, UPDATED, LIGHT, LIVE VIDEO, the main button, then A- A+ */
@media (min-width:901px){
  .sticky-nav-controls{gap:10px;padding:0 12px}
  .sticky-nav-controls .light-toggle-wrap{display:contents}
  .sticky-nav-controls>.saved-nav-btn{order:1;margin:0}
  .sticky-nav-controls .nav-updated-ago{order:2}
  .sticky-nav-controls .light-toggle-label{order:3}
  .sticky-nav-controls .light-toggle-wrap>.toggle-switch{order:4}
  .sticky-nav-controls>.video-toggle-wrap{order:5}
  .sticky-nav-controls>.wr-nav-wrap{order:6}
  .sticky-nav-controls .font-size-btn{order:7}
  .sticky-nav-controls>.video-toggle-wrap,.sticky-nav-controls>.wr-nav-wrap{margin:0;padding:0;border-left:0;gap:10px;height:auto}
  .sticky-nav-controls .saved-nav-btn,.sticky-nav-controls .wr-fullscreen-btn,.sticky-nav-controls .font-size-btn{height:30px;padding:0 12px;border-radius:8px;font:700 11px/28px Inter,Arial,sans-serif;letter-spacing:.1em;text-transform:uppercase;white-space:nowrap}
  .sticky-nav-controls .wr-fullscreen-btn{background:var(--accent,#1E4FD8);color:var(--on-accent,#fff);border:0;line-height:30px}
  .sticky-nav-controls .light-toggle-label,.sticky-nav-controls .video-toggle-label{font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase}
  .sticky-nav-controls .nav-updated-ago{font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase;background:none;border:0;padding:0;margin:0}
  .sticky-nav-controls .toggle-switch{width:36px;height:20px}
  .sticky-nav-controls .toggle-slider:before{width:16px;height:16px;left:2px;top:2px}
  .sticky-nav-controls .toggle-switch input:checked+.toggle-slider:before{transform:translateX(16px)}
}
</style>
<script>
/* NUZU 2.4 (ORDER-701 B6): the silent tiles pause while the page is hidden (Argus marks a hidden
   tab hidden); the tile being heard keeps playing; a tile known to be live rejoins the live edge. */
(function(){
  var paused=[];
  var SEL='.youtube-inset iframe, .wr-cell iframe, .mobile-section-video-wrap iframe';
  function cmd(ifr,f,args){ try{ ifr.contentWindow.postMessage(JSON.stringify({event:'command',func:f,args:args||[]}),'*'); }catch(e){} }
  function heard(ifr){
    var t=ifr.closest('.youtube-inset, .wr-cell, .mobile-section-video-wrap');
    if(!t) return true;
    if(t.classList.contains('audio-active')||t.classList.contains('wr-audio-active')) return true;
    if(t.classList.contains('mobile-section-video-wrap')) return ifr.getAttribute('data-nz-muted')!=='1';
    return false;
  }
  window.addEventListener('message',function(e){
    var d=e.data;
    if(typeof d==='string'){ if(d.indexOf('infoDelivery')<0) return; try{ d=JSON.parse(d); }catch(x){ return; } }
    if(!d||d.event!=='infoDelivery'||!d.info) return;
    var list=document.querySelectorAll(SEL);
    for(var i=0;i<list.length;i++){
      if(list[i].contentWindow!==e.source) continue;
      if(typeof d.info.muted==='boolean') list[i].setAttribute('data-nz-muted',d.info.muted?'1':'0');
      if(d.info.videoData&&typeof d.info.videoData.isLive==='boolean') list[i].setAttribute('data-nz-live',d.info.videoData.isLive?'1':'0');
      break;
    }
  });
  document.addEventListener('visibilitychange',function(){
    if(document.hidden){
      paused=[];
      document.querySelectorAll(SEL).forEach(function(ifr){
        if(!ifr.getAttribute('src')||heard(ifr)) return;
        cmd(ifr,'pauseVideo'); paused.push(ifr);
      });
      window.__nzPaused=paused.length;
    } else {
      paused.forEach(function(ifr){
        if(!document.contains(ifr)) return;
        if(ifr.getAttribute('data-nz-live')==='1') cmd(ifr,'seekTo',[1e9,true]);
        cmd(ifr,'playVideo');
      });
      paused=[]; window.__nzPaused=0;
    }
  });
})();
</script>
"""
html_parts.append(NZ_ARGUS_1_0_2)
html_parts.append(NZ_NUZU_2_4)

html_parts.append(f"""
<footer class="site-footer">
  <button class="back-to-top-btn" onclick="window.scrollTo({{top:0,behavior:'smooth'}})">&#8679; Back to Top</button>

  <div class="footer-masthead">
    <div class="footer-logo-block">
      <span class="footer-logo-nz">NZ</span>
      <div class="footer-logo-text">
        <strong>NUZU News</strong>
        <span>Real News in Real Time</span>
      </div>
    </div>
    <p class="footer-mission">
      NUZU News is an independent news aggregator dedicated to factual, multi-source reporting.
      We pull from the world&#39;s most trusted outlets to bring you comprehensive coverage across
      politics, global affairs, technology, business, sports, and culture &mdash; updated every hour.
      All linked articles remain the intellectual property of their respective publishers.
      NUZU does not host or reproduce article content.
    </p>
    <div class="footer-donate-wrap">
      <p class="footer-donate-label">Support independent news aggregation</p>
      <a class="footer-donate-btn" href="donate.html" rel="noopener">&#9829; Support NUZU</a>
    </div>
    <!-- Newsletter signup via Formspree -->
    <div>
      <p style="color:var(--ink-2);font-size:0.88em;margin-bottom:6px;font-weight:bold;">&#9993; Stay Informed &mdash; Join the NUZU Newsletter</p>
      <form class="newsletter-form" action="https://formspree.io/f/xjgjrrge" method="POST"
            onsubmit="var btn=this.querySelector('button');btn.textContent='Sending...';btn.disabled=true;
            fetch(this.action,{{method:'POST',body:new FormData(this),headers:{{'Accept':'application/json'}}}})
            .then(function(r){{return r.json()}})
            .then(function(){{
              document.querySelector('.newsletter-msg').textContent='Thanks! You are subscribed.';
              document.querySelector('.newsletter-msg').style.color='var(--trust-hi)';
            }})
            .catch(function(){{
              document.querySelector('.newsletter-msg').textContent='Error. Please email us directly.';
              document.querySelector('.newsletter-msg').style.color='var(--live-ink)';
            }});
            return false;">
        <input type="email" name="email" placeholder="Your email address" required aria-label="Email address">
        <input type="hidden" name="_subject" value="NUZU Newsletter Signup">
        <input type="hidden" name="_replyto" value="NUZU-NEWS@protonmail.com">
        <button type="submit">Subscribe</button>
      </form>
      <p class="newsletter-msg" style="color:var(--nuzu-muted);"></p>
    </div>
  </div>

  <hr class="footer-divider">

  <div class="footer-grid">
    <div class="footer-col">
      <h3>About</h3>
      <ul>
        <li><a href="about.html">About NUZU News</a></li>
        <li><a href="about.html#mission">Our Mission</a></li>
        <li><a href="about.html#curation">How We Curate News</a></li>
        <li><a href="about.html#sources">Source Standards</a></li>
        <li><a href="about.html#values">News Values &amp; Principles</a></li>
        <li><a href="about.html#ai-disclosure">AI Use Disclosure</a></li>
        <li><a href="about.html#corrections">Corrections Policy</a></li>
        <li><a href="privacy.html">Privacy Policy</a></li>
        <li><a href="terms.html">Terms of Service</a></li>
      </ul>
    </div>
    <div class="footer-col">
      <h3>Legal</h3>
      <ul>
        <li><a href="privacy.html">Privacy Policy</a></li>
        <li><a href="terms.html">Terms of Use</a></li>
        <li><a href="privacy.html#cookies">Cookie Policy</a></li>
        <li><a href="accessibility.html">Accessibility Statement</a></li>
        <li><a href="privacy.html#do-not-sell">Do Not Sell My Personal Information</a></li>
        <li><a href="privacy.html#ca-notice">CA Notice of Collection</a></li>
        <li><a href="privacy.html#eu-notice">EU/EEA Regulatory Notice</a></li>
        <li><a href="dmca.html">DMCA / Copyright Complaints</a></li>
      </ul>
    </div>
    <div class="footer-col">
      <h3>Connect</h3>
      <ul>
        <li><a href="mailto:NUZU-NEWS@protonmail.com">Contact Us</a></li>
        <li><a href="mailto:NUZU-NEWS@protonmail.com?subject=NUZU%20Advertising%20Inquiry">Advertise With Us</a></li>
        <li><a href="mailto:NUZU-NEWS@protonmail.com?subject=News%20Tip">Submit a Tip</a></li>
        <li><a href="feed.xml">RSS Feed</a></li>
        <li><a href="mailto:NUZU-NEWS@protonmail.com?subject=Careers%20-%20Resume%20Submission">Careers</a></li>
        <li><a href="mailto:NUZU-NEWS@protonmail.com?subject=Site%20Feedback">Site Feedback</a></li>
        <li><a href="donate.html">Support NUZU</a></li>
      </ul>
    </div>
    <div class="footer-col">
      <h3>Sections</h3>
      <ul>
        <li><a href="#section-us">US News</a></li>
        <li><a href="#section-mideast">Middle East</a></li>
        <li><a href="#section-world">World</a></li>
        <li><a href="#section-tech">Science, Tech &amp; Health</a></li>
        <li><a href="#section-business">Business</a></li>
        <li><a href="#section-sports">Sports</a></li>
        <li><a href="#section-culture">Culture</a></li>
        {NZO_FOOT_LINK}
      </ul>
    </div>
  </div>

  <hr class="footer-divider">

  <div class="footer-social">
    <span class="footer-social-label">Follow NUZU</span>
    <div class="footer-social-icons">
      <a href="https://x.com/NUZUNEWS" target="_blank" rel="noopener" aria-label="X / Twitter" title="X / Twitter" class="social-icon">&#120143;</a>
      <a href="https://www.facebook.com/NUZUNEWS/" target="_blank" rel="noopener" aria-label="Facebook" title="Facebook" class="social-icon">f</a>
    </div>
  </div>

  <div class="footer-stay-informed">
    <span class="footer-si-label">Stay Informed</span>
    <div class="footer-si-links">
      <a href="feed.xml" class="footer-app-btn">&#9636; RSS Feed</a>
      <a href="donate.html" class="footer-app-btn">&#9829; Support NUZU</a>
    </div>
  </div>

  <hr class="footer-divider">

  <div class="footer-bottom">
    <p class="footer-copyright">&copy; 2026 NUZU News. All rights reserved.</p>
    <p class="footer-update">Last updated: {update_time}</p>
    <div class="footer-bottom-links">
      <a href="about.html">About</a>
      <a href="mailto:NUZU-NEWS@protonmail.com?subject=NUZU%20Advertising%20Inquiry">Advertise</a>
      <a href="advertising.html">Advertising Guidelines</a>
      <a href="privacy.html#cookies">Cookies</a>
      <a href="terms.html">Terms &amp; Conditions</a>
      <a href="privacy.html">Privacy</a>
      <a href="terms.html#copyright">Copyright</a>
      <a href="accessibility.html">Digital Accessibility</a>
      <a href="about.html#sources">Data Disclosure and Sources</a>
    </div>
    <p class="footer-disclaimer">
      NUZU News is a news aggregation service. All article headlines link directly to original
      publisher sources. NUZU does not host or reproduce full article content. All quotes
      delayed a minimum of 15 minutes. All linked articles remain the property of their
      respective publishers. NUZU does not endorse any linked content.
    </p>
    <div class="homepage-wrap">
      <button class="set-homepage-btn" onclick="document.getElementById('homepage-instructions').style.display=document.getElementById('homepage-instructions').style.display==='block'?'none':'block'">&#127968; Set NUZU as My Homepage</button>
      <div id="homepage-instructions" class="homepage-instructions" style="display:none">
        <strong>How to set NUZU as your homepage:</strong><br>
        <span class="hp-browser"><b>Chrome:</b> Settings &rarr; On startup &rarr; Open a specific page &rarr; Add <code>https://nuzunews.github.io/</code></span><br>
        <span class="hp-browser"><b>Firefox:</b> Settings &rarr; Home &rarr; Homepage &rarr; Custom URLs &rarr; paste the URL above</span><br>
        <span class="hp-browser"><b>Safari:</b> Preferences &rarr; General &rarr; Homepage &rarr; paste the URL above</span><br>
        <span class="hp-browser"><b>Edge:</b> Settings &rarr; Start, home, and new tabs &rarr; Open these pages &rarr; Add the URL above</span>
      </div>
    </div>
  </div>
</footer>
    <script src="/nuzu-bundle.js?v={BUILD_STAMP}"></script>
</body>
</html>
""")

# ====================== WRITE OUTPUT FILES ======================
html = "".join(html_parts)
with open(INDEX_HTML, "w", encoding="utf-8", errors="replace") as f:
    f.write(nz_safe_text(html, "index.html"))
print(f"✅ index.html written ({len(html):,} characters)")

print("✅ NUZU bot finished successfully.")

# ── NUZU ORIGINALS: write originals.html + originals/<slug>.html ──
# Deliberately placed BEFORE the empty-site guard below. These pages are built
# purely from the articles/ folder and do not depend on the news wire at all,
# so a feed outage that aborts the news build must not also stop a freshly
# posted article from going live.
try:
    _nzo_written = _NZO.write_originals_pages(NZO_ARTICLES, CURRENT_DIR)
except Exception as _e_nzo_write:
    print(f"WARNING: originals pages not written ({_e_nzo_write}) - site build continues")

# ====================== WRITE OUTPUT FILES ======================
all_items_flat = sorted(
    us_breaking + us_recent + middle_breaking + middle_recent +
    world_breaking + world_recent + tech_breaking + tech_recent +
    business_breaking + business_recent + sports_breaking + sports_recent +
    culture_breaking + culture_recent,
    key=lambda x: x[0], reverse=True
)
html = "".join(html_parts)
# Strip any surrogate characters that would break UTF-8 encoding
html = html.encode("utf-8", errors="replace").decode("utf-8")
print(f"HTML generated: {len(html):,} characters")

# ------ EMPTY-SITE GUARD ------
# If the build produced suspiciously few stories, DO NOT overwrite the
# existing live index.html. This prevents a single bad run (feed outage,
# Google News throttling, network flake) from replacing the live site with
# a blank page. The existing page keeps serving until the next good run.
MINIMUM_STORIES_FLOOR = 20
_total_stories = len(all_items_flat)
if _total_stories < MINIMUM_STORIES_FLOOR:
    print(f"ABORT: only {_total_stories} stories (floor={MINIMUM_STORIES_FLOOR}). "
          "Keeping existing index.html. No files will be overwritten.")
    # Still save feed health so circuit breakers get tracked across runs
    try:
        import json as _jsonfh2
        with open(FEED_HEALTH_FILE, 'w', encoding='utf-8') as _fhf2:
            _jsonfh2.dump(_feed_health, _fhf2, indent=2)
    except Exception:
        pass
    import sys as _sysexit
    _sysexit.exit(0)
# ------ END GUARD ------

try:
    with open(INDEX_HTML, "w", encoding="utf-8", errors="replace") as f:
        f.write(nz_safe_text(html, "index.html"))
    print(f"SUCCESS: index.html saved to {INDEX_HTML}")
except Exception as e:
    print(f"ERROR saving index.html: {str(e)}")
    raise

# - Write RSS feed -
RSS_FILE = os.path.join(CURRENT_DIR, "feed.xml")
try:
    import xml.etree.ElementTree as ET
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "NUZU News"
    ET.SubElement(channel, "link").text = SITE_BASE_URL
    ET.SubElement(channel, "description").text = "NUZU: Real News in Real Time. Breaking headlines from 200+ trusted sources."
    ET.SubElement(channel, "language").text = "en-us"
    ET.SubElement(channel, "lastBuildDate").text = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss_items = sorted(all_items_flat, key=lambda x: x[0], reverse=True)[:50]
    for ts, title, source, link in rss_items:
        item_el = ET.SubElement(channel, "item")
        ET.SubElement(item_el, "title").text = title
        ET.SubElement(item_el, "link").text = link
        ET.SubElement(item_el, "guid").text = link
        pub_dt = datetime.utcfromtimestamp(ts).strftime("%a, %d %b %Y %H:%M:%S +0000")
        ET.SubElement(item_el, "pubDate").text = pub_dt
        ET.SubElement(item_el, "source").text = get_friendly_source(source)
    tree = ET.ElementTree(rss)
    ET.indent(tree, space="  ")
    with open(RSS_FILE, "wb") as rf:
        tree.write(rf, xml_declaration=True, encoding="utf-8")
    print(f"SUCCESS: feed.xml saved ({len(rss_items)} items)")
except Exception as e:
    print(f"WARNING: feed.xml not saved: {str(e)}")

# - Write feed.json -
import json as _json
try:
    feed_items = []
    sections = [
        ("US News",      us_breaking + us_recent),
        ("Middle East",  middle_breaking + middle_recent),
        ("World",        world_breaking + world_recent),
        ("Tech & Life",  tech_breaking + tech_recent),
        ("Business",     business_breaking + business_recent),
        ("Sports",       sports_breaking + sports_recent),
        ("Culture",      culture_breaking + culture_recent),
    ]
    for section_name, items in sections:
        for ts, title, source, link in items:
            feed_items.append({
                "section":   section_name,
                "title":     title,
                "source":    get_friendly_source(source),
                "link":      link,
                "published": datetime.utcfromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
    feed_items.sort(key=lambda x: x["published"], reverse=True)
    feed_doc = {
        "version":       "1.1",
        "title":         "NUZU News",
        "home_page_url": SITE_BASE_URL,
        "description":   "NUZU: Real News in Real Time",
        "updated":       datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items":         feed_items,
    }
    with open(FEED_JSON, "w", encoding="utf-8") as fj:
        _json.dump(feed_doc, fj, ensure_ascii=True, indent=2)
    print(f"SUCCESS: feed.json saved ({len(feed_items)} items)")
except Exception as e:
    print(f"WARNING: feed.json not saved: {str(e)}")

# - Write _headers -
try:
    headers_content = """/*
  Cache-Control: public, max-age=720, stale-while-revalidate=60
  X-Content-Type-Options: nosniff
  X-Frame-Options: SAMEORIGIN
  Referrer-Policy: strict-origin-when-cross-origin
  Permissions-Policy: camera=(), microphone=(), geolocation=()

/feed.json
  Cache-Control: public, max-age=720
  Access-Control-Allow-Origin: *

/sw.js
  Cache-Control: no-cache, no-store, must-revalidate

/manifest.json
  Cache-Control: public, max-age=86400
  Content-Type: application/manifest+json

/privacy.html
  Cache-Control: public, max-age=86400

/terms.html
  Cache-Control: public, max-age=86400

/about.html
  Cache-Control: public, max-age=86400
"""
    with open(HEADERS_FILE, "w") as hf:
        hf.write(nz_safe_text(headers_content, "_headers"))
    print("SUCCESS: _headers written")
except Exception as e:
    print(f"WARNING: _headers not written: {{str(e)}}")


# ====================== PWA / PLAY STORE FILES ======================
# Generate manifest.json for PWA / Android TWA (Google Play Store)
MANIFEST_FILE = os.path.join(CURRENT_DIR, "manifest.json")
try:
    manifest = {
        "name": "NUZU News",
        "short_name": "NUZU",
        "description": "Real News in Real Time - breaking headlines from 200+ trusted sources.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "theme_color": "#0D1B4B",
        "background_color": "#070F2B",
        "lang": "en",
        "categories": ["news"],
        "dir": "ltr",
        "icons": [
            {"src": "icons/icon-48.png",  "sizes": "48x48",   "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-72.png",  "sizes": "72x72",   "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-96.png",  "sizes": "96x96",   "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-128.png", "sizes": "128x128", "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-144.png", "sizes": "144x144", "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-152.png", "sizes": "152x152", "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-384.png", "sizes": "384x384", "type": "image/png", "purpose": "any maskable"},
            {"src": "icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
        "shortcuts": [
            {"name": "US News",      "short_name": "US",      "url": "/?section=us&source=shortcut",       "description": "Latest US political and national news",   "icons": [{"src": "icons/icon-96.png", "sizes": "96x96"}]},
            {"name": "World News",   "short_name": "World",   "url": "/?section=world&source=shortcut",    "description": "Global news and international events",    "icons": [{"src": "icons/icon-96.png", "sizes": "96x96"}]},
            {"name": "Saved Articles","short_name": "Saved",  "url": "/?panel=saved&source=shortcut",      "description": "Your bookmarked articles",                 "icons": [{"src": "icons/icon-96.png", "sizes": "96x96"}]},
            {"name": "Breaking News", "short_name": "Breaking","url": "/?section=mideast&source=shortcut", "description": "Middle East and breaking coverage",        "icons": [{"src": "icons/icon-96.png", "sizes": "96x96"}]},
        ],
        "screenshots": [
            {"src": "screenshots/phone-1.png",  "sizes": "1080x1920", "type": "image/png", "form_factor": "narrow", "label": "NUZU News - Breaking headlines"},
            {"src": "screenshots/phone-2.png",  "sizes": "1080x1920", "type": "image/png", "form_factor": "narrow", "label": "NUZU News - Middle East coverage"},
            {"src": "screenshots/tablet-1.png", "sizes": "1600x2560", "type": "image/png", "form_factor": "wide",   "label": "NUZU News - Full desktop view"},
        ],
        "id": "/",
        "display_override": ["standalone", "minimal-ui", "browser"],
        "share_target": {
            "action": "/share-target/",
            "method": "GET",
            "params": {"title": "title", "text": "text", "url": "url"}
        },
        "prefer_related_applications": False,
        "related_applications": [],
    }
    with open(MANIFEST_FILE, "w", encoding="utf-8") as mf:
        _json.dump(manifest, mf, indent=2)
    print(f"SUCCESS: manifest.json saved (Play Store ready)")
except Exception as e:
    print(f"WARNING: manifest.json not saved: {str(e)}")

# Generate service worker (sw.js) v2.0 - offline, push, background sync
SW_FILE = os.path.join(CURRENT_DIR, "sw.js")
try:
    sw_content = """// NUZU News Service Worker v2.0
const CACHE_NAME = 'nuzu-v7';
const STATIC_CACHE = 'nuzu-static-v7';
const OFFLINE_URL = '/offline.html';

const PRECACHE_URLS = [
  '/',
  '/index.html',
  '/offline.html',
  '/manifest.json',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
];

self.addEventListener('install', event => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(STATIC_CACHE).then(cache =>
      cache.addAll(PRECACHE_URLS).catch(() => {})
    )
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(
        keys.filter(k => k !== CACHE_NAME && k !== STATIC_CACHE).map(k => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;
  const url = new URL(event.request.url);
  if (url.origin !== location.origin &&
      !url.hostname.includes('youtube.com') &&
      !url.hostname.includes('ytimg.com')) return;

  if (event.request.headers.get('accept')?.includes('text/html')) {
    event.respondWith(
      fetch(event.request, { cache: 'no-cache' })
        .then(response => {
          if (response.ok) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
          }
          return response;
        })
        .catch(() =>
          caches.match(event.request).then(cached => cached || caches.match(OFFLINE_URL))
        )
    );
    return;
  }

  if (url.pathname.endsWith('feed.json')) {
    event.respondWith(
      Promise.race([
        fetch(event.request, { cache: 'no-cache' }),
        new Promise((_, reject) => setTimeout(() => reject(new Error('timeout')), 5000))
      ])
        .then(response => {
          const clone = response.clone();
          caches.open(CACHE_NAME).then(c => c.put(event.request, clone));
          return response;
        })
        .catch(() => caches.match(event.request))
    );
    return;
  }

  event.respondWith(
    caches.match(event.request).then(cached => {
      if (cached) return cached;
      return fetch(event.request).then(response => {
        if (response.ok) {
          const clone = response.clone();
          caches.open(STATIC_CACHE).then(c => c.put(event.request, clone));
        }
        return response;
      }).catch(() => new Response('', { status: 404 }));
    })
  );
});

self.addEventListener('push', event => {
  let data = { title: 'NUZU Breaking News', body: 'New headlines available', url: '/' };
  try { if (event.data) data = { ...data, ...event.data.json() }; } catch(e) {}
  event.waitUntil(
    self.registration.showNotification(data.title, {
      body: data.body,
      icon: '/icons/icon-192.png',
      badge: '/icons/icon-96.png',
      tag: 'nuzu-breaking',
      renotify: true,
      data: { url: data.url },
      actions: [
        { action: 'open', title: 'Read Now' },
        { action: 'dismiss', title: 'Dismiss' }
      ]
    })
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  if (event.action === 'dismiss') return;
  const url = event.notification.data?.url || '/';
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clientList => {
      for (const client of clientList) {
        if (client.url.includes('/') && 'focus' in client) return client.focus();
      }
      if (clients.openWindow) return clients.openWindow(url);
    })
  );
});

self.addEventListener('periodicsync', event => {
  if (event.tag === 'nuzu-headlines-refresh') {
    event.waitUntil(
      fetch('/feed.json?sw=1&_=' + Date.now())
        .then(r => r.json())
        .then(data => self.clients.matchAll({ type: 'window' }).then(clients => {
          clients.forEach(client => client.postMessage({ type: 'NUZU_UPDATE', updated: data.updated }));
        }))
        .catch(() => {})
    );
  }
});

self.addEventListener('message', event => {
  if (event.data?.type === 'SKIP_WAITING') self.skipWaiting();
});
    """;

    # Final HTML write (safe fallback)
    html = "".join(html_parts)
    with open(INDEX_HTML, "w", encoding="utf-8", errors="replace") as f:
        f.write(nz_safe_text(html, "index.html"))

    print("✅ index.html generated successfully")
    print(f"   Size: {len(html):,} characters")

except Exception as e:
    print(f"❌ Error building HTML: {e}")
    raise

print("\nNUZU bot finished successfully.")
print("Files saved to current directory.")
html = "".join(html_parts)
with open("index.html", "w", encoding="utf-8") as f:
    f.write(nz_safe_text(html, "index.html"))
print("✅ index.html generated")

# ====================== PERSIST RUN STATE ======================
# Save circuit-breaker / feed-health state so next hourly run can skip
# repeatedly-failing feeds.
try:
    import json as _jsonfh3
    with open(FEED_HEALTH_FILE, 'w', encoding='utf-8') as _fhf3:
        _jsonfh3.dump(_feed_health, _fhf3, indent=2)
    print(f"✅ feed_health.json saved ({len(_feed_health)} feed records)")
except Exception as _e_fh:
    print(f"WARNING: feed_health.json not saved: {_e_fh}")

# Rotate yesterday_top.json: if today's saved date != current UTC date,
# the previous today becomes yesterday. Then refresh today's tracked top
# clusters per section (keeping the max across hourly runs within a day).
try:
    import json as _jsonyt
    _today_utc = datetime.utcnow().strftime("%Y-%m-%d")
    _yt_state = {
        "today_date": _today_utc,
        "today_top_by_section": {},
        "yesterday_top_by_section": {},
    }
    if os.path.exists(YESTERDAY_FILE):
        try:
            with open(YESTERDAY_FILE, 'r', encoding='utf-8') as _ytf:
                _prev = _jsonyt.load(_ytf)
            if isinstance(_prev, dict):
                prev_date = _prev.get("today_date", "")
                if prev_date == _today_utc:
                    # Same day — keep accumulating today's tops
                    _yt_state["today_top_by_section"] = _prev.get("today_top_by_section", {}) or {}
                    _yt_state["yesterday_top_by_section"] = _prev.get("yesterday_top_by_section", {}) or {}
                else:
                    # New day — promote yesterday
                    _yt_state["yesterday_top_by_section"] = _prev.get("today_top_by_section", {}) or {}
                    _yt_state["today_top_by_section"] = {}
        except Exception:
            pass

    # For each section, derive the current run's top clusters and merge them
    # into today_top_by_section, keeping the 5 most-sourced per section.
    for _yt_sid in ["us", "mideast", "world", "tech", "business", "sports", "culture"]:
        _sec_cls = SECTION_CLUSTERS.get(_yt_sid, {}).get("combined", [])
        if not _sec_cls:
            continue
        _scored_yt = []
        for _cl in _sec_cls:
            if len(_cl) < 2:
                continue
            _cl_sorted = sorted(_cl, key=lambda x: x[0], reverse=True)
            _lead = _cl_sorted[0]
            _scored_yt.append({
                "title": _lead[1],
                "link": _lead[3],
                "source": get_friendly_source(_lead[2]),
                "n_sources": len(_cl_sorted),
                "lead_ts": int(_lead[0]),
            })
        if not _scored_yt:
            continue
        existing = _yt_state["today_top_by_section"].get(_yt_sid, []) or []
        existing = [it for it in existing if not _nz_top_is_junk(it)]   # NUZU 2.5 (G1)
        # Merge by link (unique), keeping the version with more sources.
        merged = {item["link"]: item for item in existing}
        for item in _scored_yt:
            prev_item = merged.get(item["link"])
            if (prev_item is None) or (item["n_sources"] > prev_item.get("n_sources", 0)):
                merged[item["link"]] = item
        # Keep top 5 per section by source count
        top5 = sorted(merged.values(), key=lambda x: (x["n_sources"], x["lead_ts"]), reverse=True)[:5]
        _yt_state["today_top_by_section"][_yt_sid] = top5

    with open(YESTERDAY_FILE, 'w', encoding='utf-8') as _ytout:
        _jsonyt.dump(_yt_state, _ytout, indent=2)
    print(f"✅ yesterday_top.json saved for date {_today_utc}")
except Exception as _e_yt:
    print(f"WARNING: yesterday_top.json not saved: {_e_yt}")


# ══════════════════════ NUZU 2.4 (ORDER-701 B8): health.json ══════════════════════
# One small report each build: feeds, sections, video tiles, the ticker. Never breaks a build.
try:
    import json as _nz_hjson
    _nz_fl = list(_NZ_FEED_LOG.items())
    _nz_by = {}
    for _nz_u, (_nz_st, _nz_nm) in _nz_fl:
        _nz_by[_nz_st] = _nz_by.get(_nz_st, 0) + 1
    _nz_dir = [(_nz_u, _nz_st) for _nz_u, (_nz_st, _nz_nm) in _nz_fl if _nz_u in _NZ_DIRECT_URLS]
    _nz_items = [it for _nz_s in SECTION_CLUSTERS for cl in SECTION_CLUSTERS[_nz_s]["combined"] for it in cl]
    _nz_health = {
        "version": "2.7.0",
        "built_utc": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "build_seconds": round(_nz_time.time() - _NZ_T0, 1),
        "feeds": {"total": len(_nz_fl), "ok": _nz_by.get("ok", 0), "empty": _nz_by.get("empty", 0),
                  "failed": _nz_by.get("failed", 0), "skipped": _nz_by.get("skipped", 0),
                  "direct_total": len(_nz_dir), "direct_ok": sum(1 for _d in _nz_dir if _d[1] == "ok"),
                  "failed_names": sorted({_nz_nm for _nz_u, (_nz_st, _nz_nm) in _nz_fl if _nz_st == "failed"})[:40]},
        "sections": {_nz_s: {"items": sum(len(cl) for cl in SECTION_CLUSTERS[_nz_s]["combined"]),
                             "clusters": len(SECTION_CLUSTERS[_nz_s]["combined"]),
                             "multi_outlet": sum(1 for cl in SECTION_CLUSTERS[_nz_s]["combined"] if len(cl) > 1)}
                     for _nz_s in SECTION_CLUSTERS},
        "video_tiles": {"checked": len(NZ_VIDEO_IDS), "live": sum(1 for _v in NZ_VIDEO_IDS.values() if _v),
                        "left_out": sorted(_k for _k, _v in NZ_VIDEO_IDS.items() if not _v)},
        "ticker": {"count": len(NZ_TICKER or []), "by_section": {}},
        "stories_folded": len(_NZ_FOLD_LOG),
        "links_direct_pct": round(100.0 * sum(1 for it in _nz_items if "news.google.com" not in it[3])
                                  / max(1, len(_nz_items)), 1),
        "promo_filtered": dict(_NZ_PROMO_LOG),
    }
    for _nz_c in (NZ_TICKER or []):
        _nz_bs = _nz_health["ticker"]["by_section"]
        _nz_bs[_nz_c["label"]] = _nz_bs.get(_nz_c["label"], 0) + 1
    with open(os.path.join(CURRENT_DIR, "health.json"), "w", encoding="utf-8") as _nz_hf:
        _nz_hjson.dump(_nz_health, _nz_hf, indent=1)
    print("health.json saved")
except Exception as _e_nzh:
    print("WARNING: health.json not saved: " + str(_e_nzh))
