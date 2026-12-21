# NUZU NEWS - changelog

## 2.7.0 - 20 December 2026
- "Go to story" lands on the story. Measured on 20 December on the live site: every one of the ten "Go to story"
  cards left the story's headline UNDER the top bar (48 px on a computer, 73 px on a phone), and on a phone two of
  ten landed 180-260 px too low, because the page moved after the jump (pictures and sections drawing late). Now
  the story stops just under the bar, and is held there until the page has stayed still for a moment - unless you
  scroll or tap first. The same for the section tabs, the bottom tabs, search and the return after a refresh.
  Checked on a full build of the site: 10 of 10 at a computer width and on a phone, all seven tabs.
- Every section tab on a phone: the tab row used to run off the right edge after World, with no way to see
  Science, Business, Sports or Culture without swiping blind. The row now wraps onto a second line (Science, Tech &
  Health reads "Sci & Tech" there), and the page starts below the bar whatever its height.
- Includes 2.6.1, which was never uploaded: only a touch phone starts with video off, and that start is never
  saved, so a computer always opens with the 10-video row and the Waiting Room.
- More good sources: 23 publishers' own news feeds, each checked live on 20 December (it answers, has stories,
  the newest under a day old). Middle East: Middle East Eye, Asharq Al-Awsat, The National, NPR's Middle East.
  Sports: The Washington Post, NPR, FOX Sports. United States: Los Angeles Times, Axios, The Atlantic, Fox News.
  World: UN News, RFI, The Irish Times, Times of India. Business: Fast Company, The Economist. Science & Tech:
  ZDNET, Tom's Hardware, The Register. Culture: NME, Vanity Fair, Polygon. They pass the same section match and
  the same limit of 5 stories per feed as every other direct feed. Measured on a full build: feeds 460 -> 484,
  publisher feeds 140 -> 164, stories that open straight at the publisher 26.8% -> 29.4%, and stories told by
  more than one outlet up in six of seven sections (Middle East 9 -> 12, Sports 11 -> 14, Culture 7 -> 10).
- health.json says 2.7.0.
- Files: `bot.py`, `version.json`, `CHANGELOG.md`.

## 2.6.1 - 8 December 2026
- A computer always opens with the 10-video row and the Waiting Room. 2.6's phone start (video OFF) looked
  only at the window's width, and SAVED "off": a computer window opened narrow once (easy at 200% display
  scaling, where a full-width window is only 960 page pixels) kept video off from then on. Now only a touch
  phone gets that start, and it is never saved - only a switch the reader flips is remembered.
- health.json says 2.6.1 (2.6.0 still wrote 2.5.2).
- Files: `bot.py`, `version.json`, `CHANGELOG.md`.

## 2.6.0 - 7 December 2026
- United States video: CNN's 24/7 stream (youtube.com/watch?v=yD2DZt0lq24, live since 14 Oct 2026), with
  CNN's and ABC News's current live streams as backups. ABC News starts a new stream every day, so its fixed
  backup id had been dead for a month.
- Phones: the five videos down the page are gone (they took forever to load). The ONE phone video is France 24,
  at the top just under the top 10 stories, as the desktop's video row sits under them.
- Phones open with video OFF (nothing loads until it is turned on) and in black mode (the phone's light setting
  is followed only on desktop). A choice you make with the toggles is remembered as before.

## 2.5.2 - 29 November 2026 (made with Argus 1.0.3)

- **More news about the deals back.** An older shopping rule still hid stories ABOUT Black
  Friday deals: The New York Times' "Black Friday Deals and Holiday Sales Are Big Money for
  Influencers" and CBS News' "Black Friday deals enticing Americans after Thanksgiving" show again, and so
  do Reuters' "Bargain hunters beat the sunrise to Black Friday deals", "Watchdog says Amazon
  Black Friday sales aren't real deals" and "Best Buy reports comparable sales growth of 6.1%".
  Influencers, Americans, bargain hunters, watchdogs and a retailer's sales growth now mark a
  news story - never when the headline is also a deal list or a deal post.
- A news story with a big count of gifts (RNZ's "Auckland teen collects 10,000 gifts for foster
  children") is no longer taken for a gift guide; "50 gifts for teens" still is.
- Deal lists and shopping guides still go ("The best Black Friday TV deals").
- **Paged listings out.** A section, topic or author page's "page N" ("Science - Page 5",
  "All Obituaries - Page 10", "Just In News | Page 1") is not an article and no longer shows.
- health.json says 2.5.2.
- Files: `bot.py`, `version.json`, `CHANGELOG.md` (README.md and refresh.yml are 2.5's).

## 2.5.1 - 28 November 2026 (made with Argus 1.0.3)

- **Real news back.** AP's "Before sunrise at Macy's, a familiar Black Friday ritual returns
  despite weeks of online deals" shows again (2.4 showed it; 2.5 took it for a deal post).
  A ritual, a tradition or a "despite" now marks a news story about the shopping days.
- **Two more kinds of deal post out.** A price-led "cheaper than" post ("The $749 ABS Cyclone
  RTX 5060 Gaming PC Is More Powerful AND Less Expensive Than the Steam Machine") and "dupes"
  buying guides ("Thuma Dupes: Japanese Joinery Bed Frames That Stack Up (2026)").
- health.json says 2.5.1.
- Files: `bot.py`, `version.json`, `CHANGELOG.md` (README.md and refresh.yml are 2.5's).

## 2.5.0 - 26 November 2026 (made with Argus 1.0.3)

- **Junk out.** Deal lists, deal posts and buying guides ("I found 39 Black Friday tech deals
  actually worth shopping", "... drops to $60 for Black Friday", "The 36 best gifts for dads",
  "Best Power Banks (2026): My Picks After Testing Over 100") no longer show.
  News about Black Friday - spending, shoppers, retailers, scams, strikes - still does.
- **Only articles.** Membership, subscribe, donate, newsletter, login, shop and account pages,
  archive, topic and stock-quote pages and "page not found" pages are left out ("Membership"
  that opened warontherocks.com/membership-2/).
- **Every headline has words.** An item that is only the publisher's name ("- The New York Times")
  or one or two words is left out; the feeds carry no headline for it to recover.
- Stories saved by an older build in "Biggest stories - yesterday" go through the same rules.
- The build log lists every item left out, so a wrong removal is easy to spot; health.json counts
  them under promo_filtered.
- **A calmer pace.** `.github/workflows/refresh.yml` builds every 15 minutes (2.4: every 10).
- Files: `bot.py`, `version.json`, `CHANGELOG.md`, `README.md`, `.github/workflows/refresh.yml`.

## 2.4.0 - 21 November 2026 (made with Argus 1.0.3)

- **Nearly real time.** `.github/workflows/refresh.yml`: GitHub starts a scheduled run only every
  few hours, so each run now keeps building, about every 10 minutes for up to 5.5 hours. A new run
  (or Run workflow after an upload) replaces the one in progress; two never overlap.
- **A breaking ticker that is news.** Only US, World, Middle East and Business stories, and only
  ones that several outlets carry or a Tier 1-2 outlet reports; the newest three hours first, then
  six, then twelve. It used to lead with sports results and gadget news. Each line names its outlet
  and how many outlets carry the story, and quotation marks no longer show as `&quot;`.
- **Each story once.** A story that was in two sections (business and US, say) now shows once,
  where most outlets carry it, with an "also in US" tag.
- **Straight to the article.** 141 outlets' own feeds (BBC, NPR, The Guardian, Al Jazeera, DW,
  France 24, CBC and more; each checked live on 21 November) so their headlines open the outlet's
  page itself. A Google News headline from one of those outlets is given the direct link too when
  the same headline is in the outlet's feed. Google News stays as the fallback.
- **The same top bar as Party Portal.** Saved, Updated, Light, Live Video, Waiting Room, then A- A+,
  in the same look as Party Portal 3.2. Phones keep their own controls.
- **Quieter in the background.** While the page is hidden (another browser tab, or another Argus
  tab), the silent video tiles pause; the tile being heard keeps playing. They resume when the page
  is shown again.
- **health.json** each build: feeds read and failed, items per section, video tiles live, the
  ticker, stories folded, the share of direct links.
- README: the "Argus contract" (what Argus relies on, and the Argus tests to run after a change).
- Files: `bot.py`, `version.json`, `CHANGELOG.md`, `README.md`, `.github/workflows/refresh.yml`.

## 2.3.1 - 14 November 2026 (made with Argus 1.0.2)

- **The heard tile is held.** At 900 px and narrower the whole video banner used to disappear while
  the tile being heard went on sounding, unseen. Now, once a tile's sound is on, it stays on screen
  as the phone-size player; made wide again it is the first tile. It is the same player throughout,
  never moved or reloaded (by CSS alone). Without sound, nothing changes.
- **Full screen everywhere.** Every tile and every phone section video has a full-screen button.
  Inside Argus there are two: TAB fills Argus's side tab, ARGUS fills the whole Argus window.
- **Full screen survives a resize.** A tile in full screen is never hidden when the window narrows.
- **Argus's colours.** Inside Argus, dark mode takes the accent colour of the Argus theme in use.
- Files: `bot.py` (one plain-string block, `NZ_ARGUS_1_0_2`), `version.json`. Checked in a hidden
  Edge: the page as built before fails 11 of the checks, the new block passes all of them.

## 2.3.0 - 7 November 2026 ("Onyx")

- Argus-matching Onyx look, every text colour passing WCAG AA, live-checked video tiles,
  promo/junk filter, Science, Tech & Health, about 75 more sources. (See version.json history.)
