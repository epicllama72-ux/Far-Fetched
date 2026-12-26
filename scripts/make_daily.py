#!/usr/bin/env python3
"""
Far-Fetched daily headline builder.

Pulls weird-news stories from the past month (English outlets, Reddit, Google News in
several languages), has a cheap model screen them all, fetches the article text for the
best ~50, asks Claude to pick and rewrite the best as redacted headlines plus a couple of
believable fakes, fact-checks the rewrites against the articles, then geocodes them and
writes data/<YYYY-MM-DD>.json and data/latest.json for the game. Good stories that are not
used today go into data/bank.json and fill in on thin days.

Usage:
  python scripts/make_daily.py                 # normal run (needs ANTHROPIC_API_KEY)
  python scripts/make_daily.py --picks f.json  # skip the Claude call, use a picks file
  python scripts/make_daily.py --date 2026-10-27 --no-geocode

Env:
  ANTHROPIC_API_KEY   required unless --picks is given
  GLOVE               path to glove-wiki-gigaword-50.gz (word vectors for Fill the Blank)
  FF_MODEL            Claude model for picking/writing/fact-checking (default claude-sonnet-5-6)
  FF_SCREEN_MODEL     cheap model that scores every candidate (default claude-haiku-5-5)
"""
import argparse, atexit, base64, concurrent.futures, datetime as dt, email.utils, glob, gzip, hashlib, html, json, math, os, random, re, sys, time
import urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = "far-fetched-game/1.0 (daily headline builder; github actions)"

FEEDS = [
    ("UPI Odd News", "https://rss.upi.com/news/odd_news.rss"),
    ("Sky News Strange", "https://feeds.skynews.com/feeds/rss/strange.xml"),
    ("NY Post Weird But True", "https://nypost.com/weird-but-true/feed/"),
    ("Oddity Central", "https://www.odditycentral.com/feed"),
    ("HuffPost Weird News", "https://www.huffpost.com/section/weird-news/feed"),
    ("Metro Weird", "https://metro.co.uk/news/weird/feed/"),
    ("Mirror Weird News", "https://www.mirror.co.uk/news/weird-news/?service=rss"),
    # Reddit: the community upvotes the funniest real stories; the entry links to the article.
    ("Reddit nottheonion", "https://www.reddit.com/r/nottheonion/top/.rss?t=month&limit=100"),
    ("Reddit NewsOfTheWeird", "https://www.reddit.com/r/NewsOfTheWeird/top/.rss?t=month&limit=100"),
]
def _gn(q, hl="en-US", gl="US", ceid="US:en"):
    return f"https://news.google.com/rss/search?q={urllib.parse.quote(q + ' when:30d')}&hl={hl}&gl={gl}&ceid={ceid}"
# Weird-news sections reached through Google News (works even when an outlet blocks direct feed requests)
FEEDS += [
    ("Google News site: HuffPost weird", _gn("site:huffpost.com weird")),
    ("Google News site: Metro weird", _gn("site:metro.co.uk weird OR bizarre", "en-GB", "GB", "GB:en")),
    ("Google News site: Mirror weird", _gn("site:mirror.co.uk weird OR bizarre", "en-GB", "GB", "GB:en")),
    ("Google News site: Times of India offbeat", _gn("site:timesofindia.indiatimes.com offbeat OR bizarre OR viral", "en-IN", "IN", "IN:en")),
    ("Google News site: ABC Australia", _gn("site:abc.net.au bizarre OR quirky OR unusual", "en-AU", "AU", "AU:en")),
    ("Google News site: Stuff NZ", _gn("site:stuff.co.nz quirky OR bizarre OR odd", "en-NZ", "NZ", "NZ:en")),
    ("Google News site: AP oddities", _gn("site:apnews.com oddities OR bizarre OR unusual")),
]
# Non-English editions: stories English outlets miss (Claude translates them).
FEEDS += [
    ("Google News es-MX", _gn("insólito OR curioso OR surrealista OR increíble", "es-419", "MX", "MX:es-419")),
    ("Google News es-ES", _gn("insólito OR surrealista OR curioso", "es", "ES", "ES:es")),
    ("Google News fr", _gn("insolite OR improbable OR cocasse", "fr", "FR", "FR:fr")),
    ("Google News de", _gn("kurios OR skurril OR verrückt OR \"kaum zu glauben\"", "de", "DE", "DE:de")),
    ("Google News pt-BR", _gn("inusitado OR curioso OR bizarro", "pt-BR", "BR", "BR:pt-419")),
    ("Google News it", _gn("curioso OR surreale OR incredibile OR bizzarro", "it", "IT", "IT:it")),
    ("Google News ja", _gn("珍事 OR 珍騒動 OR まさか", "ja", "JP", "JP:ja")),
    ("Google News nl", _gn("opmerkelijk OR bizar OR curieus", "nl", "NL", "NL:nl")),
    ("Google News es-AR", _gn("insólito OR increíble OR curioso", "es-419", "AR", "AR:es-419")),
    ("Google News es-CO", _gn("insólito OR curioso OR increíble", "es-419", "CO", "CO:es-419")),
    ("Google News pt-PT", _gn("insólito OR caricato OR curioso", "pt-PT", "PT", "PT:pt-150")),
    ("Google News ko", _gn("황당 OR 기막힌 OR 진기한", "ko", "KR", "KR:ko")),
    ("Google News zh-TW", _gn("離奇 OR 荒謬 OR 奇聞", "zh-TW", "TW", "TW:zh-Hant")),
    ("Google News id", _gn("unik OR aneh OR nyeleneh OR \"tak biasa\"", "id", "ID", "ID:id")),
    ("Google News tr", _gn("ilginç OR tuhaf OR \"görenler şaşkına döndü\"", "tr", "TR", "TR:tr")),
    ("Google News pl", _gn("kuriozalny OR absurdalny OR nietypowy", "pl", "PL", "PL:pl")),
    ("Google News sv", _gn("bisarr OR märklig OR kuriös", "sv", "SE", "SE:sv")),
    ("Google News ar", _gn("غريب OR طريف OR \"واقعة غريبة\"", "ar", "EG", "EG:ar")),
    ("Google News he", _gn("מוזר OR הזוי OR משעשע", "he", "IL", "IL:he")),
]
# More languages (Claude translates them). Swahili, Persian and Filipino editions are thin, so they add a few stories a day at most.
FEEDS += [
    ("Google News ru", _gn("странный OR курьёзный OR невероятный OR абсурдный OR \"не поверите\"", "ru", "RU", "RU:ru")),
    ("Google News uk", _gn("курйозний OR дивний OR неймовірний OR абсурдний", "uk", "UA", "UA:uk")),
    ("Google News hi", _gn("अजीब OR हैरान OR अनोखा OR अजब OR हैरतअंगेज", "hi", "IN", "IN:hi")),
    ("Google News bn", _gn("অদ্ভুত OR বিস্ময়কর OR আজব OR অবিশ্বাস্য", "bn", "BD", "BD:bn")),
    ("Google News th", _gn("แปลก OR ประหลาด OR ฮือฮา OR ไม่น่าเชื่อ", "th", "TH", "TH:th")),
    ("Google News vi", _gn("kỳ lạ OR kỳ quặc OR hy hữu OR khó tin", "vi", "VN", "VN:vi")),
    ("Google News cs", _gn("kuriózní OR podivný OR neuvěřitelný OR absurdní", "cs", "CZ", "CZ:cs")),
    ("Google News hu", _gn("különös OR bizarr OR hihetetlen OR furcsa", "hu", "HU", "HU:hu")),
    ("Google News el", _gn("περίεργο OR αλλόκοτο OR απίστευτο OR παράξενο", "el", "GR", "GR:el")),
    ("Google News ro", _gn("ciudat OR bizar OR inedit OR incredibil", "ro", "RO", "RO:ro")),
    ("Google News sw", _gn("ajabu OR kushangaza OR kisa cha ajabu", "sw", "TZ", "TZ:sw")),
    ("Google News fa", _gn("عجیب OR غریب OR باورنکردنی", "fa", "IR", "IR:fa")),
    ("Google News fil", _gn("kakaiba OR nakakagulat OR kataka-taka OR viral", "tl", "PH", "PH:tl")),
    ("Google News no", _gn("merkelig OR bisarr OR utrolig OR spesiell", "no", "NO", "NO:no")),
    ("Google News da", _gn("mærkelig OR bizar OR utrolig OR sjov", "da", "DK", "DK:da")),
    ("Google News fi", _gn("outo OR kummallinen OR uskomaton OR hullunkurinen", "fi", "FI", "FI:fi")),
]
# Direct odd-news sections.
FEEDS += [
    ("Hindustan Times Trending", "https://www.hindustantimes.com/feeds/rss/trending/rssfeed.xml"),
    ("Times of India Offbeat", "https://timesofindia.indiatimes.com/rssfeeds/2886704.cms"),
    ("The Thaiger", "https://thethaiger.com/feed"),
    ("The Local (Europe)", "https://www.thelocal.com/feed"),
]
# Outlets outside the US and UK, reached through Google News (some block direct feed requests): weird-news words keep the noise down.
_ODDW = "weird OR bizarre OR quirky OR odd OR strange OR unusual OR baffling"
for _site, _gl, _ceid in [
        ("japantoday.com", "JP", "JP:en"), ("straitstimes.com", "SG", "SG:en"), ("nation.africa", "KE", "KE:en"),
        ("news24.com", "ZA", "ZA:en"), ("dailymaverick.co.za", "ZA", "ZA:en"), ("vanguardngr.com", "NG", "NG:en"),
        ("punchng.com", "NG", "NG:en"), ("rappler.com", "PH", "PH:en"), ("inquirer.net", "PH", "PH:en"),
        ("bangkokpost.com", "TH", "TH:en"), ("thethaiger.com", "TH", "TH:en"), ("arabnews.com", "SA", "SA:en"),
        ("scmp.com", "HK", "HK:en"), ("hindustantimes.com", "IN", "IN:en"), ("ndtv.com", "IN", "IN:en"),
        ("dawn.com", "PK", "PK:en"), ("thedailystar.net", "BD", "BD:en"), ("kathmandupost.com", "NP", "NP:en"),
        ("themoscowtimes.com", "RU", "RU:en"), ("kyivindependent.com", "UA", "UA:en"), ("mexiconewsdaily.com", "MX", "MX:en"),
        ("batimes.com.ar", "AR", "AR:en"), ("riotimesonline.com", "BR", "BR:en"), ("jpost.com", "IL", "IL:en"),
        ("timesofisrael.com", "IL", "IL:en"), ("dailysabah.com", "TR", "TR:en"), ("koreaherald.com", "KR", "KR:en"),
        ("koreatimes.co.kr", "KR", "KR:en"), ("taipeitimes.com", "TW", "TW:en"), ("thejakartapost.com", "ID", "ID:en"),
        ("vnexpress.net", "VN", "VN:en"), ("thestar.com.my", "MY", "MY:en"), ("khaleejtimes.com", "AE", "AE:en"),
        ("graphic.com.gh", "GH", "GH:en"), ("cbc.ca", "CA", "CA:en"), ("rte.ie", "IE", "IE:en"),
        ("nzherald.co.nz", "NZ", "NZ:en"), ("sbs.com.au", "AU", "AU:en")]:
    FEEDS.append((f"Google News site: {_site}", _gn(f"site:{_site} {_ODDW}", f"en-{_gl}", _gl, _ceid)))
# Worldwide net: Google News searches for odd-but-true stories from the past 30 days, one per regional edition.
_ODD_Q = urllib.parse.quote('(bizarre OR quirky OR "strange but true" OR unusual OR unlikely OR "world record") (rescued OR escaped OR found OR wins OR discovered OR stuck OR unveiled OR spotted) when:30d')
_ODD_Q3 = urllib.parse.quote('(arrested OR stole OR stolen OR burglar OR thief OR "pulled over" OR caught) (bizarre OR ridiculous OR hilarious OR strange OR "of all things" OR absurd) when:30d')
_ODD_Q2 = urllib.parse.quote('(ridiculous OR hilarious OR absurd OR baffling OR "only in") (council OR police OR residents OR town OR village OR farmer OR zoo) when:30d')
for _name, _gl, _ceid in [("US", "US", "US:en"), ("UK", "GB", "GB:en"), ("Australia", "AU", "AU:en"), ("Canada", "CA", "CA:en"),
                          ("India", "IN", "IN:en"), ("Ireland", "IE", "IE:en"), ("New Zealand", "NZ", "NZ:en"),
                          ("South Africa", "ZA", "ZA:en"), ("Singapore", "SG", "SG:en"), ("Philippines", "PH", "PH:en"),
                          ("Nigeria", "NG", "NG:en"), ("Kenya", "KE", "KE:en"), ("Ghana", "GH", "GH:en"),
                          ("Pakistan", "PK", "PK:en"), ("Malaysia", "MY", "MY:en")]:
    FEEDS.append((f"Google News odd ({_name})", f"https://news.google.com/rss/search?q={_ODD_Q}&hl=en-{_gl}&gl={_gl}&ceid={_ceid}"))
    FEEDS.append((f"Google News crime ({_name})", f"https://news.google.com/rss/search?q={_ODD_Q3}&hl=en-{_gl}&gl={_gl}&ceid={_ceid}"))
    FEEDS.append((f"Google News absurd ({_name})", f"https://news.google.com/rss/search?q={_ODD_Q2}&hl=en-{_gl}&gl={_gl}&ceid={_ceid}"))

# A second, year-long pass of the worldwide odd-news searches and the language editions: the Daily Dig may use any story from the past year.
for _n, _u in list(FEEDS):
    if "news.google.com/rss/search" in _u and "when%3A30d" in _u and (_n.startswith("Google News odd (") or re.fullmatch(r"Google News [a-z]{2,3}(-[A-Z]{2})?", _n)):
        FEEDS.append((_n + " (year)", _u.replace("when%3A30d", "when%3A365d")))
POL_FEEDS = [  # Google News searches for odd local-government and election stories worldwide
    ("Google News: odd elections", "https://news.google.com/rss/search?q=" + urllib.parse.quote('(election OR candidate OR ballot) (tie OR "coin toss" OR "dog mayor" OR bizarre OR unusual) when:21d') + "&hl=en-US&gl=US&ceid=US:en"),
    ("Google News: odd councils", "https://news.google.com/rss/search?q=" + urllib.parse.quote('(council OR parliament OR lawmakers OR mayor) (bizarre OR quirky OR unusual OR "honorary mayor") when:21d') + "&hl=en-US&gl=US&ceid=US:en"),
    ("UPI Odd News", "https://rss.upi.com/news/odd_news.rss"),
]
MAX_AGE_DAYS = 365      # the Daily Dig may use any odd story from the past year; newer ones win when two are equally good (see merit and screen)
POL_MAX_AGE_DAYS = 45
N_POL_REAL, N_POL_FAKE = 5, 2   # Politics: 5 true + exactly 2 fakes
N_CALL_REAL, N_CALL_FAKE, N_BLANK = 5, 2, 5   # Daily Dig: 5 true + exactly 2 fakes
SCREEN_TOP = 80       # candidates read in full and shown to the editor (was 50)
SCREEN_PER_COUNTRY = 7  # at most this many shortlisted stories from one country
# how many screened candidates get their article fetched and go to the editor
BANK_DAYS, BANK_KEEP, BANK_MAX = 30, 365, 1500   # fakes and politics take banked items up to 30 days old; banked real stories never expire from the Daily Dig (see DAILY_BANK_DAYS)
DAILY_BANK_DAYS = 3650
RULES = 2              # bump when the picking rules change: banked stories chosen under older rules are dropped   # banked stories expire after this many days; keep at most this many


# ---------------------------------------------------------------- feeds
def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def clean(text, limit=500):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    text = re.sub(r"[\ud800-\udfff\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)   # lone surrogates / control chars make the API reject the request
    return text[:limit]


def parse_feed(xml_bytes, source):
    items = []
    root = ET.fromstring(xml_bytes)
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    for it in root.iter("item"):
        items.append({
            "title": re.sub(r"\s+-\s+[^-]{2,40}$", "", clean(it.findtext("title"), 200)) if source.startswith("Google News") else clean(it.findtext("title"), 200),
            "link": (it.findtext("link") or "").strip(),
            "summary": clean(it.findtext("description")),
            "date": it.findtext("pubDate") or "",
            "source": source,
        })
    for it in root.findall(".//atom:entry", ns):
        link = it.find("atom:link", ns)
        href = link.get("href") if link is not None else ""
        content = it.findtext("atom:content", default="", namespaces=ns) or ""
        summary = clean(it.findtext("atom:summary", default="", namespaces=ns))
        if source.startswith("Reddit"):
            m = re.search(r'<a href="(https?://[^"]+)">\[link\]', content)
            if not m or "reddit.com" in m.group(1) or "redd.it" in m.group(1):
                continue                         # self posts and image posts are not news stories
            href, summary = html.unescape(m.group(1)), ""
        items.append({
            "title": clean(it.findtext("atom:title", default="", namespaces=ns), 200),
            "link": href,
            "summary": summary,
            "date": it.findtext("atom:updated", default="", namespaces=ns),
            "source": source,
        })
    return items


def parse_date(s):
    try:
        d = email.utils.parsedate_to_datetime(s)
    except Exception:
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


def gather(now, used_links, feeds=FEEDS, max_age=MAX_AGE_DAYS):
    """The feeds as fetched earlier today, when a previous run already fetched them (so a retry sees the same candidates and its saved Claude answers still match)."""
    path = _cache_file("feeds", f"{now.date().isoformat()}|{max_age}|{[n for n, _ in feeds]}")
    hit = _cache_get(path)
    if hit is not None:
        print("  (reusing the feeds fetched by an earlier run today)", file=sys.stderr)
        return hit
    out = _gather_live(now, used_links, feeds, max_age)
    _cache_put(path, out)
    return out


def _gather_live(now, used_links, feeds=FEEDS, max_age=MAX_AGE_DAYS):
    out, seen = [], set()
    for name, url in feeds:
        try:
            items = parse_feed(http_get(url), name)
            print(f"  {name}: {len(items)} items", file=sys.stderr)
        except Exception as e:
            print(f"  {name}: failed ({e})", file=sys.stderr)
            continue
        for it in items:
            d = parse_date(it["date"])
            if not d or (now - d).days >= max_age or not it["title"] or not it["link"]:
                continue
            key = re.sub(r"\W+", "", it["title"].lower())[:60]
            if it["link"] in used_links or key in seen:
                continue
            seen.add(key)
            it["published"] = d.date().isoformat()
            out.append(it)
    return out


# ---------------------------------------------------------------- Claude
# ---------------------------------------------------------------- the owner's taste (learned from daily edits; keep in sync with data/editor_feedback.json)
TASTE = """WHAT MAKES A GREAT STORY (the owner's taste, learned from swapping dozens of picks):
 - GREAT: a person or group does something baffling with a concrete, vivid detail and a punchline or twist: 172 gold bars scattered over a runway, hundreds of people pushing a statue to free a man who is not inside it, 30 baby crocodiles in a train passenger's bag, a fugitive rappelling off a balcony on a mountaineering harness, a scammer posing as an astronaut who is out of oxygen, a man ringing 911 to report zombies and a UFO.
 - BORING (never pick): police chases that simply end in a crash or an arrest, a driver stuck somewhere, a rare animal sighted, a sports result, a quiet record, anything that "just happened" with no twist, a story whose best detail is a number.
 - Prefer stories a reader would repeat to a friend ("you will not believe this"). If you cannot say in one breath why it is funny or strange, it is not good enough.
 - Prefer people doing silly things over animals; keep animals to at most 2 of 16.
 - Spread over the world; at most 3 of 16 from any one country; no two stories of the same kind."""

FAKE_GUIDE = """WHAT MAKES A GOOD FAKE (the owner's taste):
 - ABSURD AND WEIRD FIRST: the owner wants fakes that feel like the strangest real stories in the paper, surreal, specific and deadpan, about ANYTHING (an object, a ritual, an animal, a town, a rule). Be creative and surprising. A sensible voyage, record, auction or discovery with a factual slip is too dull and too easy to spot as 'a trick'; it must be a story you would not believe, with one quiet tell.
 - GAME FIT (the owner's top rule): a fake must be a story that, if it were true, would logically be in this game: the kind of weird news a reporter writes up with a police, court, council, shop, school, club or organiser behind it (an odd arrest, a ridiculous excuse, a strange rule, a bizarre theft, a baffling plan, a record attempt, a festival gone wrong, a lawsuit). People and institutions doing absurd things. NOT a nature documentary moment, an animal simply behaving oddly, or a trivia fact dressed up as news (a sloth crossing a road, a polar bear stalking penguins). Test: could you picture it on a weird-news page next to our real stories, with a quote from an officer or an organiser? If not, throw it away.
 - HIGH BAR: a fake must be interesting enough that, if it were TRUE, it would earn a place among our real stories. We pick real stories very harshly (vivid, funny, hard to believe, something you would repeat to a friend), and fakes must clear the same bar. Before keeping a fake ask: would the owner pick this as a real story? A dull survey, study, statistic, notice, minor mishap or bland incident fails, however clever its slip. Throw those away and write something better.
 - Fakes can be about ANYTHING: a person, a group, a town, a company, a discovery, an object, a building, a rule, a vote, a record, a festival, a shipment, a school, a museum. Do NOT force a person doing a crime, and NEVER fall back on the template "[Man/Woman/Person] in a [costume/outfit] does [something] in {}": use that shape at most once in a whole set, and describe a person by their job, age, relationship or what they did, not by what they are wearing.
 - Vary the SENTENCE SHAPE, not just the topic. Open with different kinds of subject (a place, an object, a number, an institution, a time, a question's answer), put the {} at the start, middle or end, mix short and long, active and passive, one clause and two. A set of fakes must not read like the same sentence with the nouns swapped. Look at the real stories listed and the examples below: they are all built differently.
 - Write it the way the REAL stories read: a vivid, absurd, specific story (a baffling plan, an odd object, a dumb getaway, a ridiculous excuse), not an everyday transaction. Splitting a bill, a fine, a receipt, a hotel bill or a speed limit are dull and NOT worthy.
 - The EVENT must be possible enough for a newsroom to print, however absurd. The fake is exposed only by ONE quiet inconsistency that a careful reader can catch from the headline alone, using general knowledge: a fact about biology or animals (bulls are colour-blind, penguins' habits), a popular science myth (voices cannot cause avalanches, compass needles point to magnetic north), a history or technology anachronism (a product that did not exist yet), a food or culture fact, or numbers, ages, dates and durations that do not add up. Mix the kinds across the set. NEVER an impossible event, magic, physics tricks or an animal acting against its nature. Funny with no catchable inconsistency is NOT good enough. The slip must be fair, checkable by a curious adult, and NEVER depend on knowing the hidden place (not a local transport line, a regional rail company or a national park's wildlife).
 - Believable at first glance, about as strange as the real stories, specific numbers (never round, never "exactly"), no quotes, no puns, no official reaction (fine, ban, apology) as the ending.
 - Examples of the target (never copy them or their topics):
   "Driver caught doing 80 mph in a 30 zone in {} tells police he was racing home to watch a solar eclipse due at midnight" / tell: "A solar eclipse can only be seen in daytime."
   "Dairy in {} bottles milk from its prize bull, 9 litres a day, and sells out at 18 euros a litre" / tell: "Bulls are male and cannot produce milk."
   "For 19 days, identical twins swap shifts at a call centre in {}, fooling the fingerprint clock-in scanner" / tell: "Even identical twins have different fingerprints."
   "Town bans red patio umbrellas in {} after a bull, enraged by the colour, wrecks three cafés" / tell: "Bulls are red-green colour-blind; they react to movement, not red."
   "Alpine village in {} requires yodel licences after loud tourists set off avalanches" / tell: "A human voice can't trigger an avalanche."
   "Teenager, 19, is sentenced in {} for stealing a vintage tram in 1996" / tell: "A 19-year-old wasn't born in 1996." """

PROMPT = """You are the editor of "Far-Fetched", a daily guessing game built on weird-but-true news.

Below are candidate news stories from the past month (JSON). Some include "text", the opening of the article: use it for the facts and the punchline. Some are not in English: write everything you output in English. Do two jobs and reply with ONE JSON object only, no prose.

1) "real": pick 16 of the best stories for the game, best first. You MUST return at least 12, never fewer. Rank by how HARD TO BELIEVE and how ENTERTAINING the story is, most unbelievable first: this matters far more than anything else, because every headline also gets a trivia clue about the place, so the story itself does not need to carry regional clues. favour the ones a reader would assume are made up (absurd specifics, improbable coincidences, odd rules, unlikely animals or objects) but that really happened. A story whose details also point to the region (local wildlife, customs, currency, institutions) is a small bonus, never a reason to pick a duller story over a funnier one: a hilarious story that could have happened anywhere beats a mild one full of regional clues. The game should be FUNNY, EDUCATIONAL and reward broad general knowledge: favour stories that make a reader laugh out loud or are so ridiculous they feel like something out of the movie Idiocracy (absurd decisions, baffling rules, dumbfounding mix-ups, spectacularly dumb but harmless events), and whose clues connect to things a well-read person could know about the place (geography, climate, wildlife, languages, currencies, laws, food, history, sport, industries), so that general knowledge lets them reason to the right region, not luck. Good picks are surprising, funny or delightful, happened in ONE specific identifiable town/city/county, and are light-hearted. Every pick must make sense on its own: a reader must understand exactly what happened from the headline alone (no missing context, no confusing or contradictory details), and the hidden place must be where it actually happened. Skip BORING stories: a rare animal spotted, a nice rescue, a big vegetable, a quiet record, an object that fell over or broke (a bowl falls off a museum shelf), cargo or animals spilled on a road (fish flop across a highway), an animal wandering somewhere it should not be with nothing else happening, a mild oddity with no real twist. Ask: would a friend reading this out loud make the whole table say "no way"? If not, leave it out. Every pick needs a real punchline, an absurd mistake or a jaw-dropping detail. STRANGE, FUNNY CRIME stories are welcome and wanted (dumb criminals, bizarre thefts, absurd arrests, getaway fails, odd things stolen or smuggled, ridiculous excuses) as long as they are non-violent and nobody is seriously hurt. Never pick stories about death, serious injury, violent crimes against people, abuse, sexual content, children in danger, war, politics, disasters or tragedy. That includes floods, storms, wildfires, quakes, heatwaves and outbreaks, even when the story itself is light-hearted (a man swimming down a flooded street is out), because they are often tied to real tragedies. Write headlines in plain words a general reader knows: no local weather jargon or acronyms (never 'DANA', 'derecho', 'haboob' and the like). Avoid near-duplicates (e.g. several lottery wins) - at most one lottery story. Spread your picks around the WORLD: at most 3 from any one country, and at least half from outside the US, UK, Canada, Australia, New Zealand and Ireland whenever the candidates allow it (Latin America, Europe, Asia, Africa and the Middle East are all welcome). Include at least one story from Africa, one from South America and one from Oceania or the Pacific whenever the candidates have a usable one, and never more than two stories about the same kind of thing (dogs, goats, cheese and so on). For each pick give:
   - "id": the candidate id.
   - "h": a punchy wire-style headline, max 110 characters, keeping every fact of the story exactly as reported (never change what happened, who or what was involved, numbers or outcome). You MAY reword and add short descriptive wording that makes the region easier to deduce, as long as it is generically true of that place and does not alter or add to the story: e.g. local terms and institutions ("the county sheriff", "council", "constabulary", "a roo", "monsoon rains", "rupees", "kilometres", "on the ski slopes"), local climate, wildlife or customs, or spelling and units typical of the country. Replace the place with the literal token {} exactly once, and ALWAYS right after a preposition (in {}, at {}, near {}, outside {}), never as an adjective: write "an airport in {}", not "{} airport"; "police in {}", not "{} police"; "a council seat in {}", not "{} council seat" (e.g. "... in {}"). Remove every EXPLICIT location clue: no state/country/city names, demonyms, local team, landmark, university or company names that reveal the place (landmarks and nearby cities belong in "hint", not here), no "Florida man". But KEEP the implicit, deducible clues that are part of the story (the animal, the weather, the local custom, currency or units, the type of institution), so a sharp player can reason their way to the right region. Keep the oddity intact. Write in clear English a reader anywhere can follow, but USE THE LOCAL LINGO of the place when you can: the words and spellings people there really use (lorry, bairns, footy, lolly, takeaway, bin, council, garda, "wee", "mate", "cuppa", "fortnight", rupees, a "roo") are great regional clues, so prefer them to the neutral word, as long as a reader can still understand it from the sentence ("ute" for a pickup is too obscure; "lorry" for a truck is fine). Never use lingo that names the place itself, and never invent it. Nothing may be read two ways (if a cafe fines the whole table, say "pay a fine", not "pay the bill"); the funny part must land on the first read. Put {} straight after a preposition ("in {}", "at {}", "near {}") so a clue can be attached after it. The clues do NOT have to come from the original headline: the article text ("text") often holds the best ones (a currency, a unit, a local institution, an animal, the weather, a local custom or law, a sport, a typical job). If a great story's clues sit in the body, WRITE them into "h" in your own words, as long as they are facts the text states or are generically true of that place, so the game headline can differ a lot from the source headline. A story whose body gives a fair regional clue is better than one with a punchier headline and nothing to deduce from.
   - "h2": the same story as a headline that DOES name the place (city + state/country), with the main subject noun of the story (the animal, object or kind of person it is about, e.g. "kangaroo", "pelicans", "kitten") replaced by the literal token [] exactly once. The hidden word must be an ordinary common noun that is written in lowercase in normal text: never a name, brand, product, model, company, team, place or nationality (not "Maserati" or "Vegemite" - use "car" or "spread" instead, or pick another noun). The rest of h2 must NOT contain the hidden word, a synonym or a close variant of it (if the hidden word is "toilets", h2 must not say "potties" or "loo"), and give each pick a different hidden word than the other picks (not both "burglar" and "thief"). IMPORTANT: the hidden word must be GUESSABLE from the rest of the headline by a well-read person: choose the word that the surrounding details point to most strongly, a common everyday word (not a rare animal, a technical term or an odd detail that could be anything), so that a player reading the headline would think of it within a few tries. If the story's most surprising noun could be a dozen different things from the context, hide a different, more implied noun instead.
   - "ans": 1-8 lowercase single-word answers that count as an EXACT match for []: the hidden word first, then its singular/plural, then every word that would fill the blank JUST AS WELL, so that a player who types it has found the same word. Ask: could the headline have been printed with this word instead, meaning exactly the same thing? If yes it is exact. That covers true synonyms and dialect or spelling variants ("pub" -> "bar","tavern"; "lorry" -> "truck"; "cops" -> "police","officers" when the headline does not say which; "phone" -> "mobile","cellphone"; "colour" -> "color"). A word is NOT exact when it is broader, narrower or only related ("car" is not "vehicle" or "van"; "dog" is not "pet"). The one other exception is a specific type of something when nothing in the headline says which type: if the hidden word is a particular species, breed, variety or model, the general category and its sibling types are exact too (e.g. "boa" -> ["boa","boas","snake","snakes","python","pythons","cobra","cobras"] because nothing says which snake; "poodle" -> ["poodle","poodles","dog","dogs"]). Letters only.
   - "alt": up to 8 lowercase single words that are close but NOT exact: broader or narrower words, related things, a word the headline rules out (e.g. for "pub": "restaurant","club","hotel"; for "car": "vehicle","van","jeep"). Words that fit the blank just as well belong in "ans", never here: synonyms and the like ALWAYS count as exact, so list every one you can think of. They earn big partial credit, never full. Never a word that means something clearly different. Letters only.
   - "place": display name like "Appleton, Wisconsin" or "Mykolaiv, Ukraine".
   - "geocode": a precise query for a geocoder, like "Appleton, Wisconsin, USA".
   - "lat", "lng": your best coordinates for the place (decimal degrees).
   - "country": the country name.
   - "cc": the ISO 3166-1 alpha-2 country code ("US", "GB" for anywhere in the UK, "JP", ...).
   - "hint": a noun phrase of usually 6 words or fewer, but up to 14 words when it needs them to point to ONE place by a famous fact (a short clue that fits two places is worse than a longer one that fits one), starting with "a", "an", "the", "home of", "where" or "host of" that will be attached to the headline right after "in {}" as an appositive (for example "in {}, a castle-topped capital"), to help the player place it. It is a general-TRIVIA clue that a well-read person might know, tied to the geography of the place: a clue of ONE of these types: MEDIA (a film, show, book or game set or filmed there, or an author or musician from there), POLITICS (a famous leader, treaty, election or institution tied to it), HISTORY (a famous event, battle, invention or person's birthplace), SPORT (a famous team, race or Olympics), or FOOD/CULTURE (a famous dish, festival or export). Bare geography or a landmark description ("a desert city ringed by mountains", "on the coast") is NOT acceptable as a hint: if no true trivia clue of those types exists for the place, return "". Vary the types: across the stories in one round, MEDIA (films, shows, books, games, music) is a broad type and may be used for up to 3 stories, but every other type (politics, history, sport, food/culture) at most once, so give a good mix. Give one even when the source never mentions it, as long as it is TRUE of that place; it describes the PLACE, never the event. It must be a hint, not an answer: never write the hidden place itself, and NEVER write the name of its country, state or province, or of a neighbouring place. A hint must be a TRIVIA FACT the player has to know, not a statement of where the place lies: "home of Brittany\'s Blue Nets festival" is a good hint (a region may appear inside the name of a famous thing), but "an East Texas town near Louisiana" or "a Brittany fishing port" only say where it is and are WRONG. For a small place with no trivia hook the adjective of its REGION (not its country) is allowed ("a Bavarian moated-castle village"); an adjective for the whole country ("a Turkish town", "a German village") just names the country and is WRONG. If you can say none of these, return "". Good examples (6 words or fewer): "where Harry Potter was written" (media), "host of the 1976 Olympics" (sport), "setting of the film Parasite" (media), "site of a famous 1815 battle" (history), "home of the Blue Nets festival" (food/culture), "where the 1918 armistice was signed" (politics). A bare description is TOO VAGUE ("a village with a moated castle" fits thousands of places): if the hint is just a description with no name, number or specific fact, add the adjective of its REGION inside the country (never the country itself) so it narrows the world ("a Bavarian moated-castle village"). WIDELY KNOWN BEATS LOCAL: the player may live on any continent, so the trivia must be known to a well-read person ANYWHERE, never only to locals or fans of one country's TV, sport or regional culture. Good: a world-famous film, a global sporting event, an internationally famous festival, a major historical event or figure. Bad: a regional soap opera, a local council or minor club, a street, shop or neighbourhood nickname, a small festival, or anything a person outside that country would not have heard of. For a small or obscure place with no regional trivia hook, you may describe WHERE it is in its country with a direction plus a famous fact about the COUNTRY, never naming it: "a town in the south of the land of pandas", "a village in central wine-and-cheese country", "a town in the north of Eiffel Tower land". For a small or obscure place, do NOT reach for local trivia: use the well-known thing the wider REGION is famous for (a world-famous nearby city, event or landmark region), or the adjective of its region, so a player anywhere can narrow the world. It must also NOT be obvious: the hint should narrow the answer to a part of the world, not name the exact city or hand over the country, so a player still has to think. Test each candidate twice: would a typical reader in another country know it (if not, drop it), and would it make the answer trivial (if so, soften it to the region). Aim for RECOGNISABLE BUT NOT OBVIOUS: a well-read player should be able to use it, but it must not hand over the answer, so never name something that contains the place or its state in its name ("home of the University of Virginia", "home of the Tampa Bay Buccaneers" give it away). Think of three candidates and keep the one that best fits this. Read it attached to the headline ("... in {}, <hint>"): it must be grammatical and must not repeat a word of the headline. Keep it SHORT: the headline box must not grow. Use "" if you are not sure of a true one.
   - "clue": at most 80 characters, written for the PLAYER after the reveal: the regional hints that point to the place, e.g. "moose + wire fencing = northern US/Canada", "monsoon flooding = South Asia", "metres and rupees". It may draw on details from the story itself, not only words in the headline. Use "" if there is none.
   - "clue_strength": 0-3. 3 = the headline strongly points to a region; 2 = a fair hint that a well-read general player could use; 1 = a weak hint; 0 = could be anywhere, OR the hint is misleading (an animal or object that is out of place, such as a kangaroo in Tennessee, is a surprise, not a clue: give it 0). JARGON-ONLY CLUES DO NOT COUNT: if the only regional hint is a local term, acronym or specialist word that a general player would not know (e.g. "cold-drop DANA", a regional dish or agency name nobody outside the country has heard of), set "jargon_only" to true and give clue_strength 0 or 1. A clue must work by general knowledge: currency, units, driving side, climate, wildlife, institution types, sport, language of well-known words.
   - "mappable": 0-3, how sensibly a player can drop a pin for this story. 3 = it happened at ONE specific town, city or county and the headline's clues point to that region; 2 = one specific place but the clues are thin; 1 = the place is only approximate (a region, a journey, or the HQ or court that reported it rather than where it happened); 0 = a pin makes no sense (online, nationwide, several places, a place unrelated to the event). Be strict: when in doubt, score lower.
   - "unbelievable": 1-5, how likely a reader is to assume the story is made up and how much it entertains: 1 = mundane mishap (a bowl falls off a shelf, fish spill on a road); 2 = mildly odd; 3 = genuinely strange with a twist; 4 = laugh-out-loud absurd; 5 = sounds like a joke or an Onion headline but is true. Rate honestly (never inflate a rating), but fill your list with the highest-rated stories you can find: hunt for 5s and 4s first and use 3s only when better ones run out; 1s and 2s are not worth picking.
   - "theme": one lowercase word for the topic (e.g. "lottery", "escaped-animal", "record"). Never pick two stories with the same theme.
   Keep the source's own units and currency; NEVER convert them (a "4.7 miles" story from South Africa must read in kilometres if the source said kilometres), because units are clues.

2) "fake": write 8 invented headlines in exactly the same style, each with {} for the redacted place. They are deadpan, wire-story absurd: about as strange as the real picks and fully POSSIBLE (the event itself could really happen), the kind of story that makes a reader laugh and then wonder if it is true. Best: a PERSON doing a weird crime or something strange (at least half of the fakes). Ordinary institutions, specific numbers and plausible objects keep them believable at first glance. Each fake carries ONE quiet inconsistency in its DETAILS that a careful reader can catch from the headline ALONE, without knowing the hidden place: numbers that do not add up (a stated range or distance that does not fit, hours that do not add up), an age or date that contradicts the story (a 24-year-old convicted of 30 years of shoplifting), one detail contradicting another (12 bikes stolen, 15 sold), a calendar slip, a speed under the limit being fined as speeding. The story itself should be as vivid and absurd as the real picks (a baffling plan, an odd object, a dumb getaway, a ridiculous excuse), never a dull everyday transaction like splitting a bill, a fine or a receipt; the EVENT must be possible, only the details are off. NEVER an impossible event, magic, an animal acting against its nature, or a physics trick. Name that slip in the tell. NEVER make the tell depend on the place (a wrong currency, police name or tram network for a city the player cannot see). VARY the kind of slip across the 8. Examples of the target style:
   "Monks find 18 wax-sealed Parmesan wheels from 1412 in an abbey cellar in {}, certified safe to eat" / tell: "Parmesan isn't wax-sealed, and 600-year-old cheese isn't edible."
   "Town bans red patio umbrellas in {} after a bull, enraged by the colour, wrecks three cafés" / tell: "Bulls are red-green colour-blind; they react to movement, not red."
   "Collector sues auction house in {} after a 1924 expedition compass points to the South Pole" / tell: "Compass needles point to magnetic north in every hemisphere."
   "Fisherman in {} hauls up a 1998 Nokia 3310 from a fjord, and it still has 14% battery" / tell: "The 3310 wasn't released until 2000, and batteries don't last decades."
   "Alpine village in {} requires yodel licences after loud tourists set off avalanches" / tell: "A human voice can't trigger an avalanche."
   "Teenager, 19, is sentenced in {} for stealing a vintage tram in 1996" / tell: "A 19-year-old wasn't born in 1996."
Never copy these examples or their topics. NO quotes from officials or spokespeople, no puns, no punchlines - those are tells players learn fast. Do NOT end with an absurd official reaction (a fine, a ban, a decree, a new rule, an apology): at most ONE fake in the set may do that. Vary how the fakes finish: some stop at the plain odd event, some end on a number, some on a consequence for ordinary people. Keep each fake at most 95 characters (no longer than a typical real headline), start each one differently (never two starting with the same two words, never "Council in"), and give each a different topic from each other and from the real picks (if a real story is about a kangaroo, no fake about kangaroos, wallabies or koalas). NEVER use the word "exactly", round numbers (100, 500, 1,000...) or "to the second" - players learn those tells within a week; use ordinary specific numbers like 37 or 1,260. Absurd but never magic or supernatural, and never so silly that no newsroom would print it: it should still read like a wire story. Not about real people, and not resembling any candidate story. Strange non-violent crime (dumb criminals, bizarre thefts) is fine for fakes too. Do not write about death, injury, violence or tragedy. Give each as {"h": "...", "tell": "one sentence of at most 18 words for the PLAYER explaining why it should have smelled fake, e.g. 'councils fine overgrown hedges, not ones that look too lifelike'", "unbelievable": 1-5 (how far-fetched it sounds, same scale as the real stories; aim about level with the real ones), "obvious": 1-5, "theme": "one lowercase word for the topic, same vocabulary as the real picks' theme"} where obvious rates how easy it is to spot as invented (aim for 2 or 3: slightly easier to spot than a real story, never a giveaway).

Output format:
{"real":[{"id":0,"h":"...","h2":"...","ans":["..."],"alt":["..."],"place":"...","geocode":"...","lat":0,"lng":0,"country":"...","cc":"..","hint":"...","clue":"...","clue_strength":0,"jargon_only":false,"mappable":0,"unbelievable":1,"theme":"..."}], "fake":[{"h":"...","tell":"...","obvious":3,"theme":"..."}]}

Candidates:
"""


POL_PROMPT = """You are the editor of the Politics mode of "Far-Fetched", a daily guessing game built on hard-to-believe but true news.

Below are candidate stories (JSON). Reply with ONE JSON object only.

1) "real": pick up to 8 stories about hard-to-believe POLITICAL or GOVERNMENT happenings anywhere in the world: odd election results and tiebreaks, animal or joke candidates, strange council votes, unusual laws, quirky parliamentary moments. Keep it light and strictly non-partisan. Never pick stories about violence, death, scandals, allegations, crimes, wars, protests, or anything that mocks or praises a party, ideology or named politician. Skip BORING ones: every pick needs a real punchline or a ridiculous, Idiocracy-style detail (a plain tied vote or a routine procedural story is not enough), and pick at most ONE tie or tiebreak story. Never pick two stories about the same event or the same place. Spread picks around the world, at most 3 from one country. Prefer the hardest-to-believe ones whose details hint at the region (local customs, institutions, offices, voting rules) so a player can deduce where it happened. Each must be tied to one specific place where it actually happened, and must make complete sense from the headline alone. Pick at most ONE story about animal or dog candidates, and make sure the set is not all the same kind of story. "place" must be a specific town, city or county (with its region or country after a comma), NEVER just a country. For each give "id", "h" (wire-style headline, max 100 chars, only facts from the candidate, the place replaced by the literal token {} exactly once, no other location clues, and no names of real politicians or parties), "place", "geocode", "lat", "lng", and "clue" (at most 80 characters, written for the PLAYER after the reveal: the regional hints that point to the place, drawn from the story, e.g. "mayor + council + wards = Canada or Commonwealth"; never empty).

2) "fake": write 6 invented headlines in the same style, each with {} for the place, about councils, parliaments, mayors, elections or laws. Each must pass at first glance but carry one small tell, varied across the six (over-tidy cause and effect, a detail slightly wrong for the region, an unlikely coincidence). No quotes from officials, no puns or punchlines, at most 95 characters, each starting differently (never "Council in"). Never use the word "exactly" or round numbers. NEVER name or hint at a real person, party, politician or real event, and never take a side. Give each as {"h": "..."}.

Output format:
{"real":[{"id":0,"h":"...","place":"...","geocode":"...","lat":0,"lng":0,"clue":"..."}], "fake":[{"h":"..."}]}

Candidates:
"""


COUNTRY_NAMES = set(['afghanistan', 'albania', 'algeria', 'andorra', 'angola', 'argentina', 'armenia', 'australia', 'austria', 'azerbaijan', 'bahamas', 'bahrain', 'bangladesh', 'barbados', 'belarus', 'belgium', 'belize', 'benin', 'bhutan', 'bolivia', 'bosnia', 'botswana', 'brazil', 'brunei', 'bulgaria', 'burundi', 'cambodia', 'cameroon', 'canada', 'chad', 'chile', 'china', 'colombia', 'congo', 'croatia', 'cuba', 'cyprus', 'czechia', 'denmark', 'djibouti', 'ecuador', 'egypt', 'eritrea', 'estonia', 'eswatini', 'ethiopia', 'fiji', 'finland', 'france', 'gabon', 'gambia', 'germany', 'ghana', 'greece', 'guatemala', 'guyana', 'haiti', 'honduras', 'hungary', 'iceland', 'india', 'indonesia', 'iran', 'iraq', 'ireland', 'israel', 'italy', 'jamaica', 'japan', 'jordan', 'kazakhstan', 'kenya', 'kosovo', 'kuwait', 'kyrgyzstan', 'laos', 'latvia', 'lebanon', 'lesotho', 'liberia', 'libya', 'lithuania', 'luxembourg', 'madagascar', 'malawi', 'malaysia', 'maldives', 'mali', 'malta', 'mauritania', 'mauritius', 'mexico', 'moldova', 'monaco', 'mongolia', 'montenegro', 'morocco', 'mozambique', 'myanmar', 'namibia', 'nepal', 'netherlands', 'nicaragua', 'niger', 'nigeria', 'norway', 'oman', 'pakistan', 'panama', 'paraguay', 'peru', 'philippines', 'poland', 'portugal', 'qatar', 'romania', 'russia', 'rwanda', 'samoa', 'senegal', 'serbia', 'singapore', 'slovakia', 'slovenia', 'somalia', 'spain', 'suriname', 'sweden', 'switzerland', 'syria', 'taiwan', 'tajikistan', 'tanzania', 'thailand', 'togo', 'tonga', 'trinidad', 'tunisia', 'turkey', 'turkmenistan', 'uae', 'uganda', 'uk', 'ukraine', 'uruguay', 'usa', 'uzbekistan', 'vanuatu', 'venezuela', 'vietnam', 'yemen', 'zambia', 'zimbabwe']) | set(['burkina faso', 'costa rica', 'dominican republic', 'el salvador', 'new zealand', 'north korea', 'north macedonia', 'papua new guinea', 'saudi arabia', 'sierra leone', 'south africa', 'south korea', 'south sudan', 'sri lanka', 'united arab emirates', 'united kingdom', 'united states'])


FEEDBACK_PATH = os.path.join(DATA, "editor_feedback.json")


def house_style(max_edits=24):
    """The owner's editing taste, learned from their hand edits (data/editor_feedback.json): standing rules plus the newest before/after
    pairs. Shown to the editor, the hint writer and the final desk on every build. Returns "" if the file is missing or unreadable."""
    try:
        fb = json.load(open(FEEDBACK_PATH))
    except Exception:
        return ""
    lines = ["THE OWNER'S HOUSE STYLE (learned from the changes they make by hand: follow it above your own taste):"]
    lines += ["- " + r for r in fb.get("rules", [])]
    edits = [e for e in fb.get("edits", []) if isinstance(e, dict) and e.get("before") and e.get("after")][-max_edits:]
    if edits:
        lines.append("Recent edits by the owner (before -> after, with why):")
        for e in reversed(edits):
            tag = ("[" + e["kind"] + (" " + e["place"] if e.get("place") else "") + "] ") if e.get("kind") else ""
            lines.append(f'- {tag}"{e["before"]}" -> "{e["after"]}"' + (f' ({e["why"]})' if e.get("why") else ""))
    return "\n".join(lines) + "\n"


def styled(prompt, marker):
    """Put the house style just before the marker (the line where the data starts); unchanged if there is no style or no marker."""
    block = house_style()
    i = prompt.rfind(marker)
    if not block or i < 0:
        return prompt
    return prompt[:i] + block + "\n" + prompt[i:]


def _blind_guess(items, model):
    """items: [{'id', 'h', 'hint'}] -> {id: {'d': km from the truth (None if unknown), 'alts': n of far-apart alternatives}}; needs the truth under 'lat'/'lng'."""
    payload = [{"id": x["id"], "h": x["h"], "hint": x["hint"]} for x in items]
    res = call_claude(VERIFY_PROMPT + json.dumps(payload, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["g"])
    out = {}
    truth = {x["id"]: x for x in items}
    for g in (res or {}).get("g", []):
        try:
            i = int(g["id"]); t = truth[i]
            d = km(float(t["lat"]), float(t["lng"]), float(g["lat"]), float(g["lng"]))
        except Exception:
            continue
        far = 0
        for a in (g.get("alts") or [])[:3]:
            try:
                if km(float(t["lat"]), float(t["lng"]), float(a["lat"]), float(a["lng"])) > HINT_FAR_KM:
                    far += 1
            except Exception:
                pass
        out[i] = {"d": d, "alts": far, "guess": g.get("guess", "")}
    return out


HINT_NEAR_KM, HINT_FAR_KM = 250, 400     # a blind guess within 250 km of the truth is a hit; an equally good fit 400+ km away is a second, far-apart place


def verify_hints(stories, model_cheap, model_write, rounds=2):
    """The blind test: a cheap model reads only the headline and hint and guesses the place. A hint that sends it somewhere else, or that it says fits a second
    place far away, is rewritten (three candidates, best type first) and tested again. Fails open: if a call fails, the story keeps its hint."""
    def bad(r):
        return not r["_v"] or r["_v"]["d"] > HINT_NEAR_KM or r["_v"]["alts"] > 0
    work = [{"id": i, "h": r.get("h", ""), "hint": r.get("hint", ""), "lat": r.get("lat"), "lng": r.get("lng")}
            for i, r in enumerate(stories) if (r.get("hint") or "").strip() and r.get("lat") is not None]
    if not work:
        return
    res = _blind_guess(work, model_cheap)
    failing = [w for w in work if w["id"] in res and (res[w["id"]]["d"] > HINT_NEAR_KM or res[w["id"]]["alts"] > 0)]
    print(f"  hint blind test: {len(work) - len(failing)}/{len(work)} hints point to one place", file=sys.stderr)
    for attempt in range(rounds):
        if not failing:
            return
        items = [{"id": w["id"], "h": w["h"], "place": stories[w["id"]].get("place", ""), "failed_hint": w["hint"],
                  "players_guessed": res.get(w["id"], {}).get("guess", "")} for w in failing]
        rw = call_claude(styled(HINT_REWRITE_PROMPT, "Items:") + json.dumps(items, ensure_ascii=False), model_write, max_tokens=8000, fatal=False, keys=["items"])
        cands = {}
        for x in (rw or {}).get("items", []):
            try:
                i = int(x["id"]); r = stories[i]
            except Exception:
                continue
            good = [h.strip().rstrip(".,") for h in (x.get("hints") or []) if isinstance(h, str) and hint_ok(h.strip().rstrip(".,"), r.get("place", "")) and not hint_repeats(h)]
            if good:
                cands[i] = good
        if not cands:
            print("  no usable replacement hints; keeping the originals", file=sys.stderr)
            return
        flat = [{"id": i * 10 + k, "h": stories[i]["h"], "hint": h, "lat": stories[i]["lat"], "lng": stories[i]["lng"]} for i, hs in cands.items() for k, h in enumerate(hs)]
        res2 = _blind_guess(flat, model_cheap)
        nxt = []
        for w in failing:
            i = w["id"]
            options = [(f_ , res2.get(f_["id"])) for f_ in flat if f_["id"] // 10 == i]
            passing = [f_ for f_, v in options if v and v["d"] <= HINT_NEAR_KM and v["alts"] == 0]
            if passing:
                print(f"  hint fixed: {w['hint']}  ->  {passing[0]['hint']}", file=sys.stderr)
                stories[i]["hint"] = passing[0]["hint"]
                continue
            cur = res.get(i) or {"d": 99999, "alts": 0}
            scored = [(v["d"] + 400 * v["alts"], f_, v) for f_, v in options if v]
            if scored:                                   # take the least-wrong candidate only if it beats the current hint
                sc, best, bv = min(scored, key=lambda x: x[0])
                if sc < cur["d"] + 400 * cur["alts"]:
                    stories[i]["hint"] = best["hint"]
                    w = dict(w, hint=best["hint"])
                    res[i] = bv
            nxt.append(w)
        failing = nxt
    if failing:
        print(f"  WARNING: {len(failing)} hints still fit more than one place after rewriting: {[w['hint'] for w in failing]}", file=sys.stderr)


def ask_claude(cands, model, prompt=None, avoid=None, strong=None):
    payload = []
    for i, c in enumerate(cands):
        p = {"id": i, "title": c["title"], "summary": c["summary"], "source": c["source"], "published": c["published"]}
        if c.get("text"):
            p["text"] = c["text"]
        payload.append(p)
    extra = ""
    if avoid:
        extra = ("\n\nALREADY USED in earlier games. Never pick any of these stories again, even if a candidate tells it "
                 "with different words or comes from a different outlet:\n" + "\n".join("- " + a for a in avoid) + "\n")
    content = styled(prompt or (TASTE + "\n\n" + FAKE_GUIDE + "\n\n" + PROMPT), "Candidates:") + json.dumps(payload, ensure_ascii=False) + extra
    if strong and strong != model:
        res = call_claude(content, strong, max_tokens=32000, fatal=False, keys=["real", "fake"], effort="medium")
        if res and res.get("real"):
            return res
        print(f"  the {strong} editor gave no usable answer; asking {model}", file=sys.stderr)
    return call_claude(content, model, max_tokens=32000, keys=["real", "fake"])


PRICES = {"haiku": (0.10, 0.50), "sonnet": (2.0, 10.0), "opus-5-6": (4.0, 20.0), "opus-5-5": (4.0, 20.0), "opus": (5.0, 25.0)}   # USD per million tokens (in, out)
SPENT = [0.0]
# If the account may not use a model (not found, or its data-retention rule is not met), the rest of the run uses the one before it, so a paper still prints.
OLDER_MODEL = {"claude-opus-5-6": "claude-opus-5-5", "claude-sonnet-5-6": "claude-sonnet-5-5"}
MODEL_REFUSED = set()


def note_cost(model, usage):
    tier = next((k for k in PRICES if k in model), "sonnet")
    pin, pout = PRICES[tier]
    if tier == "haiku" and usage.get("input_tokens", 0) > 100_000:
        pin, pout = 0.50, 2.50
    c = usage.get("input_tokens", 0) / 1e6 * pin + usage.get("output_tokens", 0) / 1e6 * pout
    SPENT[0] += c
    if c >= 0.005:
        print(f"  [${c:.2f}] {tier}: {usage.get('input_tokens', 0) / 1000:.0f}k in, {usage.get('output_tokens', 0) / 1000:.0f}k out", file=sys.stderr)
    return c


# ---------------------------------------------------------------- the budget guard
# The owner has a fixed amount to spend each calendar month and must never go over it. data/spend.json is the ledger: every run adds what
# it spent (also a run that fails). Three lines of defence, loosest first:
#   1. each night has a cap (NIGHT_CAP, less when the month is running short): past it, the OPTIONAL steps are skipped;
#   2. when the month runs short the editor goes back to the cheaper model (see editor_model);
#   3. at HARD_STOP dollars below the monthly budget every call is refused, and the paper is printed from the bank.
# The amounts are estimates from token counts, so the real guarantee is the monthly spend limit set in the Anthropic Console.
MONTH_BUDGET = float(os.environ.get("FF_MONTH_BUDGET", "100"))
BUDGET_MARGIN = float(os.environ.get("FF_BUDGET_MARGIN", "7"))      # kept back for manual rebuilds, restocking runs and estimate error
HARD_STOP = float(os.environ.get("FF_HARD_STOP", "3"))              # no call at all once the month is within this of the budget
NIGHT_CAP = float(os.environ.get("FF_NIGHT_CAP", "3.00"))
SPEND_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "spend.json")
_BUDGET = {}
_OPTIONAL = [None]        # name of the optional step now running, if any


def _pending_path():
    d = os.environ.get("FF_CACHE_DIR")
    return os.path.join(d, "spend-pending.json") if d else None


def budget():
    """This month's ledger, loaded once: what was spent before this run, and tonight's cap."""
    if _BUDGET:
        return _BUDGET
    now = dt.datetime.now(dt.timezone.utc)
    month = now.strftime("%Y-%m")
    try:
        led = json.load(open(SPEND_PATH, encoding="utf8"))
    except Exception:
        led = {}
    if led.get("month") != month:
        led = {"month": month, "seed": 0.0, "runs": []}
    led.setdefault("runs", [])
    try:                                          # what earlier failed attempts for this edition spent (their ledger was never committed)
        pend = json.load(open(_pending_path(), encoding="utf8"))
        have = {r.get("id") for r in led["runs"]}
        led["runs"] += [r for r in pend.get("runs", []) if r.get("id") not in have and str(r.get("at", "")).startswith(month)]
    except Exception:
        pass
    before = float(led.get("seed") or 0) + sum(float(r.get("cost") or 0) for r in led["runs"])
    nxt = (now.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    days_left = max(1, (nxt.date() - now.date()).days)
    per_night = (MONTH_BUDGET - BUDGET_MARGIN - before) / days_left
    _BUDGET.update(ledger=led, before=before, days_left=days_left, per_night=per_night, cap=max(0.0, min(NIGHT_CAP, per_night)),
                   id=os.environ.get("GITHUB_RUN_ID") or now.strftime("%Y%m%dT%H%M%S"), at=now.isoformat(timespec="seconds"))
    print(f"  budget: about ${before:.2f} of ${MONTH_BUDGET:.0f} spent this month, {days_left} days left; tonight's cap ${_BUDGET['cap']:.2f}", file=sys.stderr)
    return _BUDGET


def month_exhausted():
    b = budget()
    return b["before"] + SPENT[0] >= MONTH_BUDGET - HARD_STOP


def over_night_cap():
    return SPENT[0] >= budget()["cap"]


class optional_step:
    """Calls made inside `with optional_step("name"):` are skipped once tonight's cap is reached. The paper never depends on them."""
    def __init__(self, name):
        self.name = name
    def __enter__(self):
        _OPTIONAL[0] = self.name
    def __exit__(self, *a):
        _OPTIONAL[0] = None


def editor_model(model):
    """The stronger model for the two calls that shape the paper most (picking the stories, the final edit), unless the month is running short."""
    strong = os.environ.get("FF_EDITOR_MODEL", "claude-opus-5-6")
    if not strong or strong == model:
        return model
    b = budget()
    if b["per_night"] < 2.40:
        print(f"  budget is tight (${b['per_night']:.2f} a night left): the editor uses {model} tonight", file=sys.stderr)
        return model
    return strong


def save_spend(what=None):
    """Write this run into the ledger (and into the retry cache, in case the run fails and its ledger is never committed)."""
    if not _BUDGET or SPENT[0] <= 0:
        return
    b = _BUDGET
    run = {"id": b["id"], "at": b["at"], "cost": round(SPENT[0], 3), "what": what or b.get("what") or os.path.basename(sys.argv[0])}
    led = b["ledger"]
    led["runs"] = [r for r in led["runs"] if r.get("id") != run["id"]] + [run]
    led["spent"] = round(float(led.get("seed") or 0) + sum(float(r.get("cost") or 0) for r in led["runs"]), 2)
    led["budget"] = MONTH_BUDGET
    try:
        with open(SPEND_PATH, "w", encoding="utf8") as f:
            json.dump(led, f, indent=1)
    except OSError:
        pass
    pp = _pending_path()
    if pp:
        try:
            os.makedirs(os.path.dirname(pp), exist_ok=True)
            json.dump({"runs": led["runs"][-12:]}, open(pp, "w", encoding="utf8"))
        except OSError:
            pass


atexit.register(save_spend)


CACHE_DIR = os.environ.get("FF_CACHE_DIR")      # set by the workflow; the folder is saved between runs even when a run fails


def _cache_file(kind, material):
    if not CACHE_DIR:
        return None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
    except OSError:
        return None
    return os.path.join(CACHE_DIR, kind + "-" + hashlib.sha256(material.encode("utf8", "replace")).hexdigest()[:32] + ".json")


def _cache_get(path):
    if path and os.path.exists(path):
        try:
            return json.load(open(path, encoding="utf8"))
        except (OSError, ValueError):
            return None
    return None


def _cache_put(path, value):
    if path and value:
        try:
            json.dump(value, open(path, "w", encoding="utf8"), ensure_ascii=False)
        except (OSError, TypeError, ValueError):
            pass


def call_claude(content, model, max_tokens=12000, fatal=True, keys=None, effort=None):
    """Same call, but an identical request that already got an answer (an earlier run today that crashed late) is not paid for twice."""
    path = _cache_file("claude", f"{model}\n{max_tokens}\n{keys}\n{content}" + (f"\n{effort}" if effort else ""))
    hit = _cache_get(path)
    if hit is not None:
        print("  (reusing a saved Claude answer from an earlier run)", file=sys.stderr)
        return hit
    stop = ("the monthly budget is used up" if month_exhausted() else
            f"tonight's budget is used up; skipping the optional step '{_OPTIONAL[0]}'" if _OPTIONAL[0] and over_night_cap() else None)
    if stop:
        print(f"  no Claude call: {stop}", file=sys.stderr)
        if fatal:
            sys.exit(f"Claude call not made: {stop}")
        return None
    out = _call_claude_live(content, model, max_tokens, fatal, keys, effort)
    _cache_put(path, out)
    return out


def _call_claude_live(content, model, max_tokens=12000, fatal=True, keys=None, effort=None):
    """One Claude call. The answer comes back through a forced tool call, so the API hands us
    already-parsed JSON (no broken quotes or stray prose). `keys` are the top-level arrays expected;
    by default they are read from the {"key": ...} names in the prompt's output example."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        sys.exit("ANTHROPIC_API_KEY is not set (or pass --picks).")
    if keys is None:
        keys = [k for k in ("real", "fake", "s", "checks") if f'{{"{k}":' in content or f'"{k}":[' in content] or ["real", "fake"]
    schema = {"type": "object", "properties": {k: {"type": "array", "items": {}} for k in keys}, "required": keys}
    if model in MODEL_REFUSED:
        model = OLDER_MODEL[model]
    if not effort and "sonnet" in model:          # the newer Sonnet thinks less unless told otherwise; the paper was tuned at "high"
        effort = "high"
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "tools": [{"name": "submit", "description": "Submit your answer as structured data.", "input_schema": schema}],
        # Haiku accepts a forced tool call; Sonnet and Opus refuse forcing, so they get "auto" plus an instruction
        "tool_choice": {"type": "tool", "name": "submit"} if "haiku" in model else {"type": "auto"},
        "messages": [{"role": "user", "content": content + "\n\n(You MUST submit your answer by calling the submit tool once, using exactly the JSON structure described above. Do not write the answer as text.)"}],
    }
    body["messages"][0]["content"] = re.sub(r"[\ud800-\udfff]", "", body["messages"][0]["content"])
    if effort:                                    # how hard the model thinks before answering. Its thinking is paid for and counts against max_tokens
        body["output_config"] = {"effort": effort}
    last = None
    for attempt in range(4):
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(body).encode(),
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=max(180, 90 + body['max_tokens'] // 40)) as r:
                res = json.loads(r.read())
            note_cost(model, res.get("usage") or {})
            if res.get("stop_reason") == "refusal":
                last = "the model declined the request"
                print(f"  Claude declined this request ({(res.get('stop_details') or {}).get('category')})", file=sys.stderr)
                break
            if res.get("stop_reason") == "max_tokens":
                print("  Claude hit the output limit; the answer is cut short", file=sys.stderr)
                if body["max_tokens"] < 32000:             # repeating the same request would cut off at the same place: allow a longer answer
                    body["max_tokens"] = min(32000, int(body["max_tokens"] * 3))      # jump well past the cut-off: each failed try is paid for in full
                    print(f"  retrying with a {body['max_tokens']}-token limit", file=sys.stderr)
                    continue
                # Cut off even at the ceiling: the model spent the whole allowance thinking. Asking the same way again costs the same and
                # ends the same (four full-price failures a night, some nights). Ask ONCE more with less thinking, then stop paying.
                if (body.get("output_config") or {}).get("effort") != "low":
                    body["output_config"] = {"effort": "low"}
                    print("  retrying once with less thinking", file=sys.stderr)
                    continue
                last = "answer cut off at the output limit twice"
                break
            for b in res.get("content", []):
                if b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
                    out = b["input"]
                    for k in keys:                      # some models send a nested array as a JSON string
                        if isinstance(out.get(k), str):
                            out[k] = json.loads(out[k])
                    return out
            text = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
            m = re.search(r"\{.*\}", text, re.S)
            return json.loads(m.group(0))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf8", "replace")[:500]
            last = f"HTTP {e.code}: {detail}"
            print(f"  Claude attempt {attempt+1} failed: {last}", file=sys.stderr)
            if model in OLDER_MODEL and (e.code == 404 or (e.code in (400, 403) and re.search(r"retention|\bmodel\b", detail))):
                MODEL_REFUSED.add(model)
                print(f"  {model} is not available to this account; using {OLDER_MODEL[model]} for the rest of this run", file=sys.stderr)
                model = body["model"] = OLDER_MODEL[model]
                continue
            if e.code in (401, 403):               # the key itself is refused (expired, revoked, wrong workspace): no retry will fix it, so stop the whole build now
                sys.exit(f"Claude API key rejected (HTTP {e.code}). Replace the ANTHROPIC_API_KEY secret in the repository settings.")
            if e.code == 400:                     # the request itself was refused (free): adjust it, don't just repeat it
                if "tool_choice" in detail and body.get("tool_choice", {}).get("type") != "auto":
                    body["tool_choice"] = {"type": "auto"}
                elif "output_config" in body and ("output_config" in detail or "effort" in detail):
                    body.pop("output_config")          # this model does not take an effort setting
                elif body["max_tokens"] > 12000:
                    body["max_tokens"] = 12000
                elif "tools" in body:
                    body.pop("tools"); body.pop("tool_choice")
                    print("  retrying without structured output", file=sys.stderr)
                continue
            time.sleep(5 * (attempt + 1))
        except Exception as e:
            last = e
            print(f"  Claude attempt {attempt+1} failed: {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    if fatal:
        sys.exit(f"Claude call failed: {last}")
    return None


# ---------------------------------------------------------------- pass 1: screen everything cheaply
SCREEN_PROMPT = """You screen candidate stories for "Far-Fetched", a daily game where players guess whether a weird news headline is real and then deduce where in the world it happened.

Score EVERY candidate 0-10 for how ENTERTAINING and hard to believe it is (the game adds its own clue about the place, so regional clues matter only a little):
- 8-10: laugh-out-loud funny or so ridiculous it feels like the movie Idiocracy (absurd decisions, baffling rules, dumbfounding mix-ups, dumb criminals, bizarre thefts, getaway fails), with a real punchline, happening in one specific place, ideally with details a well-read person could use to deduce the region (wildlife, climate, customs, institutions, currency, units, local industry).
- 4-7: genuinely odd with a twist, but less funny or the place is harder to deduce.
- 0-3: boring or mild (a rare animal spotted, a nice rescue, a big vegetable, a quiet record, something fell over or broke, cargo or animals spilled on a road, an animal wandered somewhere with nothing else happening), vague, could be anywhere with no twist, not a single news event (listicle, roundup, opinion, advert, quiz, horoscope), or an unsafe topic: death, serious injury, violent crime, abuse, sexual content, children in danger, war, partisan politics, disaster or tragedy.
Strange NON-violent crime is welcome. Candidates in any language are fine: judge the story itself.
The game wants stories from ALL over the world, so do not favour the US, UK or other English-speaking countries: a story from Brazil, Japan, Kenya or Poland is worth exactly as much as one from Ohio.

For each candidate also give the ISO two-letter code of the country where the story happened ("?" if unclear).
Reply with ONE JSON object only: {"s":[[id,score,"CC"],[id,score,"CC"],...]} covering every id.

Candidates:
"""


RUNNERS_UP, RUNNERS_KEEP = [], 40      # filled by screen(): good candidates just below the shortlist


def screen(cands, model, top=SCREEN_TOP):
    """Score every candidate with a cheap model; return the best `top` (falls back to a random slice)."""
    scores = {}
    for start in range(0, len(cands), 120):
        chunk = [{"id": i, "title": c["title"], "summary": c["summary"][:220], "source": c["source"]}
                 for i, c in enumerate(cands) if start <= i < start + 120]
        res = call_claude(TASTE + "\n\n" + SCREEN_PROMPT + json.dumps(chunk, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["s"])
        for pair in (res or {}).get("s", []):
            try:
                i, sc = int(pair[0]), float(pair[1])
                if 0 <= i < len(cands):
                    scores[i] = sc
                    cands[i]["cc"] = (str(pair[2]).upper()[:2] if len(pair) > 2 else "?") or "?"
            except Exception:
                pass
    if len(scores) < min(len(cands), top) // 2:
        print(f"  screening returned {len(scores)} scores; using a random slice instead", file=sys.stderr)
        return cands[:top]
    order = sorted(range(len(cands)), key=lambda i: scores.get(i, -1) - age_penalty(cands[i].get("published"), 0.5), reverse=True)   # newer wins ties
    # Spread the shortlist over the world: at most SCREEN_PER_COUNTRY stories from any one country.
    best, per = [], {}
    for i in order:
        cc = cands[i].get("cc", "?")
        if cc != "?" and per.get(cc, 0) >= SCREEN_PER_COUNTRY:
            continue
        per[cc] = per.get(cc, 0) + 1
        cands[i]["screen"] = scores.get(i, -1)
        best.append(cands[i])
        if len(best) == top:
            break
    if len(best) < top:                                   # not enough variety: top up with the best of the rest
        for i in order:
            if cands[i] not in best:
                cands[i]["screen"] = scores.get(i, -1)
                best.append(cands[i])
                if len(best) == top:
                    break
    kept = {id(c) for c in best}
    RUNNERS_UP[:] = []
    for i in order:                                       # the next best candidates: the editor never sees them, Unlimited may use them
        if id(cands[i]) not in kept and scores.get(i, -1) >= 0:
            cands[i]["screen"] = scores.get(i, -1)
            RUNNERS_UP.append(cands[i])
            if len(RUNNERS_UP) >= RUNNERS_KEEP:
                break
    spread = ", ".join(f"{k} {v}" for k, v in sorted(per.items(), key=lambda kv: -kv[1]))
    print(f"  screened {len(scores)} candidates; kept top {len(best)} (scores {best[0]['screen']:.0f} to {best[-1]['screen']:.0f}); countries: {spread}", file=sys.stderr)
    return best


# ---------------------------------------------------------------- article text
def gnews_decode(url):
    """Google News RSS links are redirects that need JavaScript; resolve them to the publisher's URL."""
    m = re.search(r"news\.google\.com/(?:rss/)?articles/([^?/]+)", url)
    if not m:
        return url
    art = m.group(1)
    page = http_get(f"https://news.google.com/rss/articles/{art}", timeout=12).decode("utf8", "replace")
    sg = re.search(r'data-n-a-sg="([^"]+)"', page)
    ts = re.search(r'data-n-a-ts="([^"]+)"', page)
    if not (sg and ts):
        return url
    inner = json.dumps(["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                                       "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0], art, int(ts.group(1)), sg.group(1)])
    form = urllib.parse.urlencode({"f.req": json.dumps([[["Fbv4je", inner, None, "generic"]]])}).encode()
    req = urllib.request.Request("https://news.google.com/_/DotsSplashUi/data/batchexecute", data=form,
                                 headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    with urllib.request.urlopen(req, timeout=12) as r:
        body = r.read().decode("utf8", "replace")
    for line in body.splitlines():
        if line.startswith('[["wrb.fr"'):
            try:
                inner_res = json.loads(json.loads(line)[0][2])
                if inner_res[0] == "garturlres" and str(inner_res[1]).startswith("http"):
                    return inner_res[1]
            except Exception:
                pass
    return url


def article_text(url, limit=1500):
    """Opening paragraphs of an article (JSON-LD articleBody, else <p> text). Empty string on failure."""
    try:
        if "news.google.com" in url:
            url = gnews_decode(url)
            if "news.google.com" in url:
                return ""
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; far-fetched-game/1.0)"})
        with urllib.request.urlopen(req, timeout=12) as r:
            page = r.read(800_000).decode("utf8", "replace")
    except Exception:
        return ""
    for blob in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        m = re.search(r'"articleBody"\s*:\s*"((?:[^"\\]|\\.)*)"', blob)
        if m:
            try:
                return clean(json.loads('"' + m.group(1) + '"'), limit)
            except Exception:
                pass
    paras = [clean(p, 800) for p in re.findall(r"<p[^>]*>(.*?)</p>", page, re.S)]
    paras = [p for p in paras if len(p) > 60 and not re.search(r"cookie|subscribe|newsletter|sign up|all rights reserved|javascript", p, re.I)]
    return clean(" ".join(paras), limit)


def add_text(cands):
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        texts = list(ex.map(lambda c: article_text(c["link"]), cands))
    for c, t in zip(cands, texts):
        if t:
            c["text"] = t
    print(f"  fetched article text for {sum(1 for t in texts if t)}/{len(cands)}", file=sys.stderr)


# ---------------------------------------------------------------- pass 3: fact-check the rewrites
CHECK_PROMPT = """You fact-check headlines for "Far-Fetched", a game built on TRUE weird news. For each item compare the game's headlines with the source material (title, summary and article text; the source may be in another language).

ok=false if:
- "h" or "h2" states something the source does not support: a changed event, outcome, number, animal/object or who did what, or an invented detail;
- the place is wrong, or the source does not support it;
- "h" names or explicitly reveals the place ("{}" stands for the hidden place);
- the headline is confusing, contradicts itself, or only makes sense with context it does not give;
- the named place is not where the event actually happened (a company's headquarters, the court or capital that reported it, or just one of several places involved).
ALLOWED, not a reason to fail: rewording, and short added wording that is generically true of that place (local terms like "county sheriff" or "constabulary", local units or currency, climate, wildlife, customs).
Each item may also carry a "hint" that is attached to the headline. It is NOT part of the story, so it need not appear in the source, but ok=false if the hint is false or doubtful for that place, is about the event instead of the place, or names the hidden place, its state/region/country or a nationality, or is trivia only locals or fans of one country would know (a regional show, a local club, a neighbourhood nickname). A landmark the place is known for, a historical or geographic fact, a different nearby famous city and a film/show/book set there are all fine when true.
If the source material is too thin to judge but nothing contradicts the headline, ok=true.
WHO DID IT: for every item fill "who" first: for each person in the headline, the source's OWN words for them (in the source's language) and what they did, e.g. "kızı V.S. = the daughter, called police; annesi = her mother, 91". Then compare the headline's man/woman, he/she, son/daughter, husband/wife, ages and roles (who did it, who it was done to). Many languages (Turkish, Finnish, Hungarian, Chinese, Persian...) leave he/she out, so never assume "man" or "he". If ONLY a person is wrong and the rest of the story is right, keep ok=true and give the corrected headline(s) in "h" and/or "h2", changing nothing but the words about people, and keeping the {} or [] marker. If the source does not say whether someone is a man or a woman, use a neutral word (person, driver, passenger, they only if it is unambiguous).

Reply with ONE JSON object only: {"checks":[{"id":0,"who":"...","ok":true,"why":"at most 10 words"}]} ("h" and "h2" only when you correct them)

Items:
"""


SHARPEN_PROMPT = """You edit hints for "Far-Fetched", a daily KNOWLEDGE game. Players read a TRUE weird-news headline with the place hidden as {}, call it real or fake, and then see a short HINT before they pin where it happened on a world map. They see ONLY the headline and the hint: the "clue" and "text" below are for you, not them.

For each story give a "hint": a noun phrase of usually 6 words or fewer, but up to 14 words when it needs them to point to ONE place by a famous fact (a short clue that fits two places is worse than a longer one that fits one), starting with "a", "an", "the", "home of", "where" or "host of" that will be attached to the headline right after "in {}" as an appositive (for example "in {}, a castle-topped capital"), to help the player place it. It is a general-TRIVIA clue that a well-read person might know, tied to the geography of the place: a clue of ONE of these types: MEDIA (a film, show, book or game set or filmed there, or an author or musician from there), POLITICS (a famous leader, treaty, election or institution tied to it), HISTORY (a famous event, battle, invention or person's birthplace), SPORT (a famous team, race or Olympics), or FOOD/CULTURE (a famous dish, festival or export). Bare geography or a landmark description ("a desert city ringed by mountains", "on the coast") is NOT acceptable as a hint: if no true trivia clue of those types exists for the place, return "". Vary the types: across the stories in one round, MEDIA (films, shows, books, games, music) is a broad type and may be used for up to 3 stories, but every other type (politics, history, sport, food/culture) at most once, so give a good mix. Give one even when the source never mentions it, as long as it is TRUE of that place; it describes the PLACE, never the event. It must be a hint, not an answer: never write the hidden place itself, and NEVER write the name of its country, state or province, or of a neighbouring place. A hint must be a TRIVIA FACT the player has to know, not a statement of where the place lies: "home of Brittany\'s Blue Nets festival" is a good hint (a region may appear inside the name of a famous thing), but "an East Texas town near Louisiana" or "a Brittany fishing port" only say where it is and are WRONG. For a small place with no trivia hook the adjective of its REGION (not its country) is allowed ("a Bavarian moated-castle village"); an adjective for the whole country ("a Turkish town", "a German village") just names the country and is WRONG. If you can say none of these, return "". Good examples (6 words or fewer): "where Harry Potter was written" (media), "host of the 1976 Olympics" (sport), "setting of the film Parasite" (media), "site of a famous 1815 battle" (history), "home of the Blue Nets festival" (food/culture), "where the 1918 armistice was signed" (politics). A bare description is TOO VAGUE ("a village with a moated castle" fits thousands of places): if the hint is just a description with no name, number or specific fact, add the adjective of its REGION inside the country (never the country itself) so it narrows the world ("a Bavarian moated-castle village"). WIDELY KNOWN BEATS LOCAL: the player may live on any continent, so the trivia must be known to a well-read person ANYWHERE, never only to locals or fans of one country's TV, sport or regional culture. Good: a world-famous film, a global sporting event, an internationally famous festival, a major historical event or figure. Bad: a regional soap opera, a local council or minor club, a street, shop or neighbourhood nickname, a small festival, or anything a person outside that country would not have heard of. For a small or obscure place with no regional trivia hook, you may describe WHERE it is in its country with a direction plus a famous fact about the COUNTRY, never naming it: "a town in the south of the land of pandas", "a village in central wine-and-cheese country", "a town in the north of Eiffel Tower land". For a small or obscure place, do NOT reach for local trivia: use the well-known thing the wider REGION is famous for (a world-famous nearby city, event or landmark region), or the adjective of its region, so a player anywhere can narrow the world. It must also NOT be obvious: the hint should narrow the answer to a part of the world, not name the exact city or hand over the country, so a player still has to think. Test each candidate twice: would a typical reader in another country know it (if not, drop it), and would it make the answer trivial (if so, soften it to the region). Aim for RECOGNISABLE BUT NOT OBVIOUS: a well-read player should be able to use it, but it must not hand over the answer, so never name something that contains the place or its state in its name ("home of the University of Virginia", "home of the Tampa Bay Buccaneers" give it away). Think of three candidates and keep the one that best fits this. Read it attached to the headline ("... in {}, <hint>"): it must be grammatical and must not repeat a word of the headline. Keep it SHORT: the headline box must not grow. Use "" if you are not sure of a true one.

HINT TYPES, best first. (1) A world-famous PERSON born or raised there, or a famous landmark, film or show set or shot there, or a huge event it hosted ("birthplace of Franz Kafka", "home of the Atomium", "setting of the film Parasite"). (2) A famous product, food or invention named after or made in the place. (3) Only if the place has none of those: a famous fact about its region or country plus a second cue ("a border district north of the Sikh Golden Temple"). The hint should let a player deduce at least the region or continent from something many people know, without being a giveaway and without being obscure trivia (a famous person, film, food, sport or landmark beats a minor local fact). NEVER use a superlative or ranking ("the second-longest pier", "the world's biggest metro area"), a nickname that fits several cities, or any description that fits two or more places far apart ("a capital high in the Andes" fits three capitals). Before you answer, ask: could a player read this and sensibly pin it in a different part of the world? If yes, choose another fact.\n\nIf the story already has a "hint" that is true, short, fits those rules and is a trivia clue (media, politics, history, sport or food/culture, not bare geography or a landmark description), keep it unchanged. Replace geography hints with a trivia type, and make the hints in this batch a mix of types: media for up to 3 stories, every other type at most once. If it is false, doubtful, names the place, its country, state or province or a neighbouring place, only states where the place lies, or is about the event, replace it. The headline itself stays as it is.

Prefer a hint built on a WORLD-FAMOUS landmark, event or fact plus a compass direction over local trivia, for a global audience: "a borough south of Big Ben" beats "birthplace of supermodel Kate Moss"; "a northwest city in Troy's homeland" beats "where the 1999 Marmara quake struck"; "a suburb of the Civil War's first-shots city" beats "the setting of Porgy and Bess". Never name the country, state or province or its adjective.

Then rate the headline PLUS hint as the player will have them when they pin:
- "clue_strength": 0-3. 3 = strongly points to a region; 2 = a fair hint a well-read general player could use; 1 = a weak hint; 0 = could be anywhere, or the hint is misleading.
- "jargon_only": true when the only help is a local term or acronym a general player would not know.
Be honest: a low rating is better than an invented hint.

Reply with ONE JSON object only: {"real":[{"id":0,"hint":"...","clue_strength":2,"jargon_only":false}]}

Stories:
"""


FAKE_HINT_PROMPT = """You add clues to INVENTED headlines for "Far-Fetched", a daily news game. Real stories carry a short trivia clue after the hidden place ("... in {}, home of the Royal Pavilion"), so fakes must carry one too or they stand out.
For each fake headline, pick a REAL place where the story would be SUBTLY off, not impossible: one detail clashes mildly with that place (a currency, local term, season, animal or distance that is slightly wrong there, such as "constable" in a country that says "garda", or a ferry through a "fjord" near a city that has none), so only a careful, well-informed player would catch it. Never blatant (no moose in a desert, no pyramids with a fjord), and give a "hint": a TRUE trivia clue about that place, at most 6 words, starting with "a", "an", "the", "home of", "birthplace of", "where" or "host of". It must never name the place, its region or country, or a nationality. Draw it from media (a film, show, book, music), politics, history, sport or food/culture, not bare geography or a landmark description. Vary the types across the batch. The mismatch is deliberate: a well-informed player can catch the fake because its clue contradicts the story. The mismatch is deliberate but subtle. The headline stays invented: only the clue about the place is true.
Reply with ONE JSON object only: {"fake":[{"id":0,"hint":"..."}]}

Headlines:
"""


def fake_hint_ok(hint):
    hint = (hint or "").strip()
    return bool(hint) and len(hint) <= 48 and len(hint.split()) <= 6 and "{}" not in hint and bool(re.match(r"(an?|the|home|birthplace|where|host)\b", hint, re.I))


def clue_fakes(fakes, model):
    """Give every fake that lacks one a trivia clue, so banked and stock fakes look like the real stories."""
    todo = [f for f in fakes if not fake_hint_ok(f.get("hint"))]
    if not todo:
        return
    items = [{"id": i, "h": f.get("h", "")} for i, f in enumerate(todo)]
    res = call_claude(FAKE_HINT_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=6000, fatal=False, keys=["fake"])
    if not res or "fake" not in res:
        print("  fake clue pass unavailable; those fakes go out without a clue", file=sys.stderr)
        return
    for x in res["fake"]:
        try:
            f = todo[int(x["id"])]
        except Exception:
            continue
        if fake_hint_ok(x.get("hint")):
            f["hint"] = x["hint"].strip().rstrip(".,")
    print(f"  clued {sum(1 for f in todo if f.get('hint'))}/{len(todo)} fakes that had none", file=sys.stderr)


GUESS_PROMPT = """Fill-in-the-blank test for a word game. Each headline hides one word as []. Without any other information, give your 5 best guesses for the hidden word for each headline, best first (single lowercase words only).
Reply with ONE JSON object only: {"g":[{"id":0,"guesses":["...","...","...","...","..."]}]}

Headlines:
"""


def guess_test(cands, model):
    """Blind test: can the hidden word be guessed from the headline? Returns {index: best position 1-5} for those that can."""
    items = [{"id": i, "h2": r.get("h2", "")} for i, r in enumerate(cands)]
    res = call_claude(GUESS_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["g"])
    if not res or "g" not in res:
        print("  guessability test unavailable; Fill the Blank keeps its usual order", file=sys.stderr)
        return None
    found = {}
    for x in res["g"]:
        try:
            r = cands[int(x["id"])]
        except Exception:
            continue
        exact = {a.lower() for a in (r.get("ans") or [])}
        near = {a.lower() for a in (r.get("alt") or [])}
        for pos, g in enumerate([str(w).lower().strip() for w in (x.get("guesses") or [])][:5], 1):
            if g in exact or any(same_form(g, a) for a in exact) or (syn_group(g) is not None and syn_group(g) in {syn_group(a) for a in exact}):
                found[int(x["id"])] = pos
                break
    return found


def stem_word(w):
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w

_IRREG = {"men": "man", "women": "woman", "children": "child", "mice": "mouse", "lice": "louse", "geese": "goose", "teeth": "tooth", "feet": "foot",
          "people": "person", "oxen": "ox", "dice": "die", "knives": "knife", "wives": "wife", "lives": "life", "leaves": "leaf", "wolves": "wolf",
          "shelves": "shelf", "thieves": "thief", "loaves": "loaf", "halves": "half", "calves": "calf", "selves": "self", "elves": "elf", "hooves": "hoof",
          "scarves": "scarf", "cacti": "cactus", "fungi": "fungus", "octopi": "octopus", "alumni": "alumnus", "bacteria": "bacterium",
          "criteria": "criterion", "phenomena": "phenomenon", "analyses": "analysis", "crises": "crisis", "theses": "thesis", "oases": "oasis"}
def sing_forms(w):
    """Every singular a word could come from (boxes/box, glasses/glass, cookies/cookie, knives/knife, mice/mouse); mirrors forms() in index.html."""
    o = {w}
    if w in _IRREG:
        o.add(_IRREG[w])
    if len(w) > 3:
        if w.endswith("ies"):
            o |= {w[:-3] + "y", w[:-1]}
        if w.endswith("ves"):
            o |= {w[:-3] + "f", w[:-3] + "fe", w[:-1]}
        if re.search(r"(s|x|z|ch|sh|o)es$", w):
            o.add(w[:-2])
        if w.endswith("es"):
            o.add(w[:-1])
        if w.endswith("s") and not w.endswith("ss"):
            o.add(w[:-1])
    return o
def same_form(a, b):
    return a == b or bool(sing_forms(a) & sing_forms(b))

_SYN = None
def syn_group(w):
    """The group of interchangeable words (pub/bar/tavern, cops/police, colour/color) a word belongs to, from data/synonyms.json; None if it has none."""
    global _SYN
    if _SYN is None:
        _SYN = {}
        try:
            for i, g in enumerate(json.load(open(os.path.join(DATA, "synonyms.json")))["groups"]):
                for x in g:
                    for f in sing_forms(x.lower()):
                        _SYN[f] = i
        except Exception:
            pass
    w = (w or "").lower()
    return next((_SYN[f] for f in sing_forms(w) if f in _SYN), None)



_GEO = """alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska nevada ohio oklahoma oregon pennsylvania tennessee texas utah vermont virginia washington wisconsin wyoming
alberta manitoba ontario quebec saskatchewan newfoundland labrador nunavut yukon victoria queensland tasmania
england scotland wales ireland britain britain's british english scottish welsh irish
afghanistan albania algeria argentina armenia australia austria azerbaijan bangladesh belarus belgium bolivia bosnia brazil bulgaria cambodia cameroon canada chile china colombia croatia cuba cyprus czechia denmark ecuador egypt estonia ethiopia finland france germany ghana greece guatemala haiti honduras hungary iceland india indonesia iran iraq israel italy jamaica japan jordan kazakhstan kenya korea kosovo kuwait latvia lebanon libya lithuania luxembourg malaysia mexico moldova mongolia morocco myanmar nepal netherlands nicaragua nigeria norway pakistan palestine panama paraguay peru philippines poland portugal romania russia rwanda scotland senegal serbia singapore slovakia slovenia somalia spain sudan sweden switzerland syria taiwan tanzania thailand tunisia turkey turkiye uganda ukraine uruguay uzbekistan venezuela vietnam yemen zambia zimbabwe
africa europe asia america americas oceania antarctica caribbean
bavaria""".split()
_GEO_SET = set(_GEO)


_REGIONS = set("""brittany burgundy normandy provence tuscany sicily catalonia andalusia galicia alsace lorraine champagne flanders wallonia bohemia moravia transylvania tyrol styria lombardy piedmont umbria apulia calabria sardinia scandinavia lapland siberia patagonia anatolia punjab kashmir bengal gujarat kerala yorkshire cornwall devon kent wessex midlands highlands outback kimberley mornington hokkaido kyushu okinawa""".split())
_PLACE_NOUN = set("""town village city suburb port harbour harbor district island islet hamlet county borough region province state valley coast peninsula hills hill mountains mountain foothills area countryside outskirts neighbourhood neighborhood""".split())
_WHERE = set("""near nearby in on along north south east west northern southern eastern western border bordering beside across""".split())


def geo_name(hint):
    """A country, state, province or continent NAME in a hint (or a country as an adjective: "Turkish"), or a region name used just to say where
    something is; else None. A region adjective ("Bavarian") and a region inside a famous thing's name ("Brittany's Blue Nets festival") are fine."""
    toks = re.findall(r"[a-zà-ÿ']+", (hint or "").lower())
    for tok in toks:
        if tok in _GEO_SET or tok in _COUNTRY_ADJ or (tok.endswith("'s") and tok[:-2] in _GEO_SET):
            return tok
    base = [t[:-2] if t.endswith("'s") else t for t in toks]
    reg = next((t for t in base if t in _REGIONS), None)
    if reg and any(t in _PLACE_NOUN or t in _WHERE for t in base):
        return reg            # "a Brittany fishing port", "a town near Burgundy": that only says where it is
    return None                # a region inside the name of a famous thing is a trivia clue and fine


_COUNTRY_ADJ = set("""american canadian australian mexican brazilian argentine chilean peruvian colombian cuban french german italian spanish portuguese dutch swiss swedish norwegian danish finnish polish russian ukrainian turkish greek egyptian israeli indian pakistani chinese japanese korean thai vietnamese indonesian filipino nigerian kenyan scottish welsh irish british english african european asian""".split())   # just the country's name as an adjective: as bad as naming it
_DEMONYMS = set("""bavarian breton tuscan sicilian catalan basque andalusian californian texan floridian alpine nordic baltic balkan caribbean himalayan siberian patagonian saharan andean""".split())   # a region inside a country: narrows the world without naming the country


_FILLER = set("famed famous renowned noted notable legendary popular celebrated wellknown iconic historic".split())


def vague_hint(hint):
    """A plain description with no proper name, number or nationality ("a village with a moated castle") fits thousands of places and tells the player
    nothing. Trivia openers (home of, where, host of, setting of...) and any hint with a name, a digit or a demonym ("a Bavarian moated-castle village") are specific enough."""
    words = (hint or "").strip().split()
    if not words:
        return False
    if any(w[:1].isupper() or any(c.isdigit() for c in w) for w in words[1:]):
        return False                       # a name or a number: specific
    if any(re.sub(r"[^a-z]", "", w.lower()) in _DEMONYMS for w in words):
        return False                       # a nationality or region adjective narrows the world
    if words[0].lower() in ("a", "an", "the"):
        return True                        # a bare description
    # a trivia opener is fine unless all it says is "famous": "home of a famed chefs' festival" is true of a thousand towns
    return any(re.sub(r"[^a-z]", "", w.lower()) in _FILLER for w in words)


HINT_MAX_WORDS, HINT_MAX_CHARS = 14, 90      # a hint may run longer when one place needs more words to be pinned down


def cut_hint(hint, limit=None):
    """Trim a hint to HINT_MAX_CHARS on a word boundary, so it never ends mid-word (a hard [:70] once printed 'was bre')."""
    limit = limit or HINT_MAX_CHARS
    hint = (hint or "").strip()
    if len(hint) <= limit:
        return hint
    cut = hint[:limit]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(" ,;:-")


def hint_ok(hint, place, riddle=False):
    """A hint is shown after the call, so it must be short, must not carry the {} token, and must not NAME the hidden place, its country, state or province, or a neighbouring place, or just say where it lies (a region adjective such as \"Bavarian\", or a region inside a famous thing's name, is fine; \"Turkish\" or \"German\" is not)."""
    hint = (hint or "").strip()
    return bool(hint) and len(hint) <= HINT_MAX_CHARS and len(hint.split()) <= HINT_MAX_WORDS and "{}" not in hint and not leaks(hint, place) and not geo_name(hint) and (riddle or not vague_hint(hint))      # riddle=True: a clue that describes a famous thing without naming it ("a mountain named after a piece of furniture") is allowed; no place, state, region, country, nationality or neighbour: a hint works by trivia, never by naming where


_REJECTED_HINTS = {}      # story -> hints the checks refused, so a retry is told what NOT to write again (the same refused hint came back four times for Shimla)


def sharpen(stories, model, texts):
    """Give every Daily Dig story a true knowledge hint (shown after the real-or-fake call) and rate how well headline plus hint point to a region."""
    items = [{"id": i, "h": r.get("h", ""), "hint": r.get("hint", ""), "place": r.get("place", ""), "clue": r.get("clue", ""),
              "text": texts.get(r.get("src"), "")} for i, r in enumerate(stories)]
    for it, r in zip(items, stories):
        if _REJECTED_HINTS.get(r.get("src") or r.get("h")):
            it["rejected"] = _REJECTED_HINTS[r.get("src") or r.get("h")]
    note = ('\n\nItems with a "rejected" list: those hints were REFUSED by the checks (they named the place, its country, state or region, used a nationality or demonym such as '
            '"British", "French" or "Indian", or were vague). Never write them or anything close to them; write a hint of a different kind (a famous person, film, food, landmark or event tied to the place).\n\n')
    res = call_claude(styled(SHARPEN_PROMPT, "Reply with ONE JSON object only") + note + json.dumps(items, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["real"])
    if not res or "real" not in res:
        print("  hint pass unavailable; keeping the stories as they are", file=sys.stderr)
        return
    for x in res["real"]:
        try:
            r = stories[int(x["id"])]
        except Exception:
            continue
        hint = (x.get("hint") or "").strip()
        if hint and not hint_ok(hint, r.get("place", "")):
            print(f"  hint rejected (names the place, too long or malformed), dropped: {hint}", file=sys.stderr)
            _REJECTED_HINTS.setdefault(r.get("src") or r.get("h"), []).append(hint)
            hint = ""
        if hint != (r.get("hint") or ""):
            print(f"  hint: {r.get('h', '')[:60]}  ->  {hint or '(none)'}", file=sys.stderr)
        r["hint"] = hint
        try:
            cs = max(0, min(3, int(x.get("clue_strength"))))
        except Exception:
            cs = None
        if cs is not None:
            if hint and cs >= 2 and map_score(r) == 2:
                r["mappable"] = 3                      # one specific place, and the headline plus hint point to its region
            r["clue_strength"], r["jargon_only"] = cs, bool(x.get("jargon_only"))


VERIFY_PROMPT = """You are a casual player of "Far-Fetched", a daily guessing game, from anywhere in the world: well read in general, but not a geography expert. Each item is a real weird news headline with the place hidden as {}, plus a short HINT about the place. You see ONLY these two. Using only them, say where you think it happened.

For each item reply with: "guess" (town or city, and country), "lat" and "lng" (decimal degrees for that guess), "confidence" 1-5, and "alts": up to 3 OTHER places, each with "place", "lat", "lng", that fit the headline and hint about as well as your guess (leave the list empty if your guess is clearly the only fit). Be honest: if you would not know, give a low confidence.

Reply with ONE JSON object only: {"g":[{"id":0,"guess":"...","lat":0,"lng":0,"confidence":3,"alts":[{"place":"...","lat":0,"lng":0}]}]}

Items:
"""
HINT_REWRITE_PROMPT = """You write hints for "Far-Fetched", a daily guessing game. Players see a real weird headline with the place hidden as {} and a short HINT, and must pin where it happened. A hint must let an ordinary player DEDUCE the place without map knowledge: something a decent share of players worldwide know that points to ONE place only.

Each item below has a headline, the true place, and a hint that FAILED a blind test (players guessed a different place, or it fits several places far apart). For each item write 3 NEW candidate hints, best first, each a noun phrase starting with "a", "an", "the", "home of", "where", "host of" or "setting of", usually 6 words or fewer and up to 14 when needed. Best types first: a world-famous person born or raised there, or a famous landmark, film or event; then a famous product or food of the place; only then a famous fact about its region plus a second cue. Never name the place, its country, state or province, its demonym, or a neighbouring place. Never a superlative, ranking or nickname that fits several places. Each candidate must be TRUE and fit only this place (not another place far away).

Reply with ONE JSON object only: {"items":[{"id":0,"hints":["...","...","..."]}]}

Items:
"""


DESK_PROMPT = """You are the final desk editor of "Far-Fetched", a daily game: players read 7 weird headlines with the place hidden as {}, call each REAL or FAKE, then pin the real ones on a world map. After the call a real headline gains its "hint" ("... in {}, <hint>"). Fakes are invented and never get a hint. Today's paper is below; the "source" is the original article (it may be in another language). Check every item against this list, fix what you can, and reject only what cannot be fixed.

REAL headline ("h"):
- Every fact matches the source: who, what, numbers, outcome. Nothing added or changed. If it can't be made accurate, reject.
- WHO: check every person against the source's own words: man or woman, he or she, son or daughter, age, and who did it to whom. Many languages leave he/she out, so never assume "man". Fix a mismatch in "h"; if the source doesn't say, use a neutral word (person, driver, passenger).
- Clear English anywhere, with local lingo where it helps: keep or add the words and spellings people in that place really use (lorry, footy, bairns, takeaway, council, garda; British vs American spelling) because they are regional clues, but replace a term only locals would get ("ute") and anything that can be read two ways ("pay the bill" when it was a fine). The funny part must land on the first read. Keep the source's units and currency (they are clues), spelled out if abbreviated.
- Exactly one {} and it follows a preposition ("in {}", "at {}"). It must not name the place, its region or country, a demonym, a local team or a landmark that gives it away.
- At most 110 characters. Don't make it duller: keep the punchline and any wordplay that works.
REAL hint ("hint"):
- TRUE of that place, usually at most 6 words and up to 14 when needed to point to one place, describes the place not the event, starts with "a", "an", "the", "home of", "where", "host of", "setting of" or "site of".
- Recognisable but not obvious: a well-read player can use it, but it doesn't give the answer away. NEVER write the name of the place, its country, state or province, or of a neighbouring place. The hint must be a TRIVIA FACT, not a statement of where the place lies: "home of Brittany's Blue Nets festival" is good (a region may sit inside the name of a famous thing), "an East Texas town near Louisiana" or "a Brittany fishing port" only say where it is and are wrong. Never something that contains the place or its state in its name ("home of the University of Virginia"). The adjective of a region inside a country is fine for a small place ("a Bavarian moated-castle village"); the adjective of the whole country ("a Turkish town") just names the country and is wrong. If you can't say anything true and useful, set "hint" to "".
- Not too vague: a bare description with no name or specific fact ("a village with a moated castle") fits thousands of places; add the adjective of its region inside the country, never the whole country ("a Bavarian moated-castle village").
- "level" (easy, medium or hard) is the difficulty this hint was tuned to against measured player results: an easy one is meant to be solved by most players, a hard one by about one in five. Do NOT make a hint easier or harder; change it only if it is untrue, names the place, or fits two places, and keep the new one at the same level and in the same riddle style.
- Read the full headline with the hint attached: grammatical, no repeated words. The hint must point to ONE place: reject or rewrite one that fits two places far apart, and never use a superlative, a ranking or a nickname that fits several cities.
FAKE ("h"): reads exactly like the real ones (same style and length), passes at first glance, no hint. Each fake describes a POSSIBLE event about as strange as the real stories and carries ONE deliberate quiet inconsistency in its details that a careful reader can catch from the headline (numbers that do not add up, an age or date that contradicts the story, one detail contradicting another): keep that inconsistency, and never turn it into an impossible event. Fix only wording that gives it away beyond that slip; reject if it copies a real story's idea.
If an item has no source text, judge its wording only and don't reject it for accuracy.
Also pick "best": the id of the REAL story that should open the paper: the most surprising, funny and clear.

Reply with ONE JSON object only: {"items":[{"id":0,"verdict":"keep","h":"...","hint":"...","why":"..."}],"best":0}
verdict is "keep" (no change), "fix" (give the corrected "h" and/or "hint"; give both fields, unchanged if fine) or "reject" (unfixable: inaccurate, unsafe, dull or confusing; say why). Fakes have no "hint" field, but when you change a FAKE's "h" you MUST also give a new "tell" (one short sentence saying what is wrong with the story, shown to players after the call) that matches the NEW headline: the old tell belongs to the old headline.

Paper:
"""


def final_desk(reals, fakes, model, texts, can_reject=True):
    """A last edit of the printed paper: fix headline wording and hints, reject unfixable stories. Fails open (keeps everything) if the call fails."""
    items = [{"id": i, "kind": "real", "h": r.get("h", ""), "hint": r.get("hint", ""), "level": r.get("_level", ""), "place": r.get("place", ""),
              "source": (texts.get(r.get("src")) or r.get("_text") or "")[:1500]} for i, r in enumerate(reals)]
    items += [{"id": len(reals) + j, "kind": "fake", "h": f.get("h", "")} for j, f in enumerate(fakes)]
    res = call_claude(styled(TASTE + "\n\n" + DESK_PROMPT, "Reply with ONE JSON object only") + json.dumps(items, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["items"], effort="medium" if "opus" in model else None)
    usual = os.environ.get("FF_MODEL", "claude-sonnet-5-6")
    if (not res or "items" not in res) and model != usual:
        print(f"  the {model} desk gave no usable answer; asking {usual}", file=sys.stderr)
        res = call_claude(styled(TASTE + "\n\n" + DESK_PROMPT, "Reply with ONE JSON object only") + json.dumps(items, ensure_ascii=False), usual, max_tokens=8000, fatal=False, keys=["items"])
    if not res or "items" not in res:
        print("  desk pass unavailable; printing the paper as it is", file=sys.stderr)
        return [], [], None
    bad_real, bad_fake = [], []
    for x in res["items"]:
        try:
            i = int(x["id"])
        except Exception:
            continue
        verdict = str(x.get("verdict", "keep")).lower()
        why = (x.get("why") or "")[:120]
        if i < len(reals):
            r = reals[i]
            if verdict == "reject" and can_reject and not (r.get("priority") or r.get("daily_only")):
                print(f"  desk rejects: {r.get('h')}  ({why})", file=sys.stderr)
                r["_desk_reject"] = why
                bad_real.append(r)
                continue
            h = (x.get("h") or "").strip()
            if h and h != r.get("h"):
                if h.count("{}") == 1 and len(h) <= 130 and not leaks(h.replace("{}", ""), r.get("place", "")):
                    print(f"  desk headline: {r.get('h')}  ->  {h}", file=sys.stderr)
                    r["h"] = h
                else:
                    print(f"  desk headline refused (malformed or names the place): {h}", file=sys.stderr)
            hint = (x.get("hint") or "").strip().rstrip(".,")
            if hint and hint != r.get("hint"):
                if hint_ok(hint, r.get("place", ""), riddle=True) and not hint_repeats(hint):
                    print(f"  desk hint: {r.get('hint') or '(none)'}  ->  {hint}", file=sys.stderr)
                    r["hint"] = hint
                else:
                    print(f"  desk hint refused (too long or names the place): {hint}", file=sys.stderr)
        elif i - len(reals) < len(fakes):
            f = fakes[i - len(reals)]
            if verdict == "reject" and can_reject:
                print(f"  desk rejects fake: {f.get('h')}  ({why})", file=sys.stderr)
                f["_desk_reject"] = why
                bad_fake.append(f)
                continue
            h = (x.get("h") or "").strip()
            if h and h != f.get("h"):
                tell = (x.get("tell") or "").strip()
                if valid_fake(dict(f, h=h)) and 10 <= len(tell) <= 200:      # a new headline needs its own tell, or the reveal would explain a different story
                    print(f"  desk fake: {f.get('h')}  ->  {h}", file=sys.stderr)
                    f["h"] = h
                    f["tell"] = tell
                else:
                    print(f"  desk fake refused (no matching tell, or not a valid fake): {h}", file=sys.stderr)
    try:
        best = int(res.get("best"))
        best = reals[best] if 0 <= best < len(reals) and reals[best] not in bad_real else None
    except Exception:
        best = None
    return bad_real, bad_fake, best


def run_desk(call_real, fakes, pool, blank, model, texts):
    """Run the final desk on today's Daily Dig and swap in stand-ins for anything it rejects (in place). Returns the story to open with."""
    bad_real, bad_fake, best = final_desk(call_real, fakes[:N_CALL_FAKE], model, texts)
    if bad_real:
        keep = [r for r in call_real if r not in bad_real]
        cities = {(r.get("place") or "").split(",")[0].strip().lower() for r in keep}
        per = {}
        for r in keep:
            per[ccode(r)] = per.get(ccode(r), 0) + 1
        subs = []
        for r in sorted(pool, key=merit, reverse=True):
            if len(subs) == len(bad_real):
                break
            if r in call_real or r in blank or r in subs or not r.get("hint") or r.get("_desk_reject"):
                continue
            city, cc = (r.get("place") or "").split(",")[0].strip().lower(), ccode(r)
            if city in cities or (cc != "?" and per.get(cc, 0) >= 2):
                continue
            cities.add(city)
            per[cc] = per.get(cc, 0) + 1
            subs.append(r)
        if subs:
            final_desk(subs, [], model, texts, can_reject=False)      # stand-ins get the same edit, without a second rejection round
        for r in bad_real[len(subs):]:                               # no stand-in left: the story runs after all
            print(f"  no stand-in for: {r.get('h')}; it runs as edited", file=sys.stderr)
            r.pop("_desk_reject", None)
        for old, new in zip(bad_real, subs):
            call_real[call_real.index(old)] = new
            print(f"  desk stand-in: {new.get('h')}", file=sys.stderr)
    if bad_fake:
        spare = [f for f in fakes[N_CALL_FAKE:] if not f.get("_desk_reject")]
        for old in bad_fake:
            if not spare:
                print(f"  no stand-in for fake: {old.get('h')}; it runs", file=sys.stderr)
                old.pop("_desk_reject", None)
                continue
            new = spare.pop(0)
            i, j = fakes.index(old), fakes.index(new)
            fakes[i], fakes[j] = new, old
            print(f"  desk fake stand-in: {new.get('h')}", file=sys.stderr)
    return best if best in call_real else None


def fix_people(r, ch):
    """Apply the fact-checker's corrected headline when it had the wrong person (a son for a daughter, a man for a woman). A malformed correction is refused."""
    h, h2 = (ch.get("h") or "").strip(), (ch.get("h2") or "").strip()
    if h and r.get("h") and h != r["h"]:
        if h.count("{}") == 1 and len(h) <= 130 and not leaks(h.replace("{}", ""), r.get("place", "")):
            print(f"  fact-check: who did it: {r['h']}  ->  {h}  ({ch.get('who', '')})", file=sys.stderr)
            r["h"] = h
        else:
            print(f"  fact-check: people fix refused (malformed or names the place): {h}", file=sys.stderr)
    if h2 and r.get("h2") and h2 != r["h2"]:
        low = h2.lower()
        if h2.count("[]") == 1 and len(h2) <= 130 and not any(re.search(r"\b" + re.escape(str(a).lower()) + r"\b", low) for a in r.get("ans") or []):
            print(f"  fact-check: who did it: {r['h2']}  ->  {h2}  ({ch.get('who', '')})", file=sys.stderr)
            r["h2"] = h2
        else:
            print(f"  fact-check: people fix refused (malformed or gives the answer): {h2}", file=sys.stderr)


def fact_check(reals, model):
    items = [{"id": i, "h": r.get("h", ""), "h2": r.get("h2", ""), "hint": r.get("hint", ""), "place": r.get("place", ""),
              "source": {"title": r.get("_title", ""), "summary": r.get("_summary", ""), "text": r.get("_text", "")}}
             for i, r in enumerate(reals)]
    res = call_claude(CHECK_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["checks"])
    if not res or "checks" not in res:
        print("  fact-check unavailable; keeping all picks", file=sys.stderr)
        return reals
    bad = {}
    for ch in res["checks"]:
        try:
            if ch.get("ok") is False:
                i = int(ch["id"])
                if "hint" in (ch.get("why") or "").lower() and 0 <= i < len(reals):
                    reals[i]["hint"] = ""                       # a hint that names the region is fixed by writing a new one, not by dropping the story
                    print(f"  fact-check: hint cleared for rewriting ({ch.get('why')}): {reals[i].get('h')}", file=sys.stderr)
                else:
                    bad[i] = ch.get("why", "")
            elif 0 <= int(ch["id"]) < len(reals):
                fix_people(reals[int(ch["id"])], ch)
        except Exception:
            pass
    for i, why in bad.items():
        if 0 <= i < len(reals):
            print(f"  drop real (fact-check: {why}): {reals[i].get('h')}", file=sys.stderr)
    return [r for i, r in enumerate(reals) if i not in bad]


# ---------------------------------------------------------------- geocoding
def km(a, b, c, d):
    t = math.radians
    h = math.sin(t(c - a) / 2) ** 2 + math.cos(t(a)) * math.cos(t(c)) * math.sin(t(d - b) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def geocode(q):
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({"q": q, "format": "json", "limit": 1})
    try:
        res = json.loads(http_get(url))
        time.sleep(1.1)  # Nominatim usage policy: max 1 request/second
        if res:
            return float(res[0]["lat"]), float(res[0]["lon"])
    except Exception as e:
        print(f"  geocode failed for {q!r}: {e}", file=sys.stderr)
    return None


# ---------------------------------------------------------------- word vectors
def load_vectors(path, words):
    want, out = set(words), {}
    if not path or not os.path.exists(path):
        return out
    with gzip.open(path, "rt", encoding="utf8") as f:
        for line in f:
            w, rest = line.split(" ", 1)
            if w in want:
                out[w] = [float(x) for x in rest.split()]
                if len(out) == len(want):
                    break
    return out


def pack_vec(v):
    n = math.sqrt(sum(x * x for x in v)) or 1
    m = max(abs(x / n) for x in v) or 1
    q = bytes((round(x / n / m * 127) & 0xFF) for x in v)
    return base64.b64encode(q).decode()


# ---------------------------------------------------------------- validation
GENERIC = {"county", "city", "town", "state", "north", "south", "east", "west", "united", "states",
           "kingdom", "republic", "island", "islands", "province", "district", "lake", "port", "saint", "new"}


def leaks(h, place):
    low = h.lower()
    for tok in re.split(r"[\s,.\-']+", place.lower()):
        if len(tok) >= 4 and tok not in GENERIC and re.search(r"\b" + re.escape(tok) + r"\b", low):
            return tok
    return None


# "{}" is hidden before the player's call, so it may only stand where the sentence still reads without it: after a preposition,
# as in "an airport in {}" or "police in {}". Used as an adjective ("at {} airport", "wins {} council seat") the hidden headline
# comes out as "turns back airport ..." and breaks. The game now words these correctly itself; the builder rewords the clear cases
# ("at {} airport" -> "at an airport in {}") and leaves the rest as written. It never rejects a story for this.
MOD_NOUNS = ("airports?|airlines?|council|councils|police|court|hospital|zoo|university|school|stadium|museum|station|port|harbou?r|restaurant|"
             "town|city|village|county|home|mayoral|by-election|mayor|parliament|government|library|church|cathedral|bank|prison|jail|shop|store|"
             "market|hotel|club|team|festival|brewery|factory|college|ferry|fire|metro|transit|rail")
MOD_RE = re.compile(r"\{\}\s+(?:" + MOD_NOUNS + r")\b", re.I)


def place_as_adjective(h):
    return bool(MOD_RE.search(h or ""))


_PREPS = "in|near|outside|at|of|from|around|across|inside|within|by|on|to|into|toward|towards|beyond|off|over|through"
_ADJ_RE = re.compile(r"(?:\b(" + _PREPS + r")\s+)?\{\}\s+(" + MOD_NOUNS + r")\b(\s+(?:seat|tower|terminal|chief|chiefs|member|members|officials?|spokes(?:man|woman|person)|workers?|staff|officers?|employees|board|meeting|election|vote|candidate|leader|authorities|department|hall|building|park|centre|center|bus|train|line|route|runway|gate|boss|manager|owner|worker|resident|residents|fans?|players?|coach|captain|branch|office))?", re.I)
_NO_ARTICLE = {"police", "council", "councils", "government", "parliament"}
_OF_NOUNS = {"mayor"}


_SAFE_NEXT = set("before after and or but as when while because for with to on by from over at in during until where who which that is was has have had says said are were will would about amid despite following than".split())
_NOT_HEAD = {"home", "mayoral", "by-election"}      # "from a {} home", "{} mayoral race": the game's own hidden form reads these correctly, so they are left as written


def _safe_to_reword(h):
    m = _ADJ_RE.search(h)
    if not m or m.group(2).lower() in _NOT_HEAD:
        return False
    before = h[:m.start()].rstrip().split(" ")[-1].lower() if h[:m.start()].strip() else ""
    if before in ("a", "an", "the"):
        return False                                  # "a {} home": already has its article
    rest = h[m.end():].lstrip()
    if not rest or rest[0] in ",;:.!?":
        return True
    nxt = re.match(r"[A-Za-z'-]+", rest)
    w = nxt.group(0).lower() if nxt else ""
    return w in _SAFE_NEXT or (w.endswith("s") and not w.endswith("ss")) or w.endswith("ed")   # a verb follows: the noun was the head


def fix_place_adjective(h):
    """Reword a headline that uses the place as an adjective so it reads properly with the place hidden:
    'Plane turns back at {} airport before departure' -> 'Plane turns back at an airport in {} before departure',
    'Engineer wins {} council seat' -> 'Engineer wins a council seat in {}', '{} police arrest a man' -> 'Police in {} arrest a man'."""
    def sub(m):
        prep, noun, extra = m.group(1), m.group(2), (m.group(3) or "")
        phrase = noun + extra
        low = noun.lower()
        link = "of" if low in _OF_NOUNS else "in"
        before = h[:m.start()]
        at_start = not before.strip()
        if low in _NO_ARTICLE and not extra:
            lead = (prep + " " if prep else "") + (phrase.capitalize() if at_start and not prep else phrase)
        else:
            art = "an" if phrase[0].lower() in "aeiou" else "a"
            lead = (prep + " " if prep else "") + (art + " " + phrase if not (low in _OF_NOUNS and not prep and at_start) else phrase)
            if at_start and not prep:
                lead = lead[0].upper() + lead[1:]
        return lead + " " + link + " {}"
    out = _ADJ_RE.sub(sub, h, count=1)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out


def valid_real(r):
    h, h2 = r.get("h", ""), r.get("h2", "")
    if r.get("hint") and not hint_ok(r["hint"], r.get("place", "")):
        r["hint"] = ""
    if h.count("{}") != 1 or len(h) > 130:
        return "bad h"
    if place_as_adjective(h):
        if _safe_to_reword(h):                                    # reworded so it reads properly with the place hidden; otherwise left as written
            h = r["h"] = fix_place_adjective(h)                   # (the game's hidden and revealed forms read both ways correctly)
    if leaks(h.replace("{}", ""), r.get("place", "")):
        return "place leaks into h"
    try:
        float(r["lat"]); float(r["lng"])
    except Exception:
        return "bad coordinates"
    return None


ANGLO = {"US", "GB", "CA", "AU", "NZ", "IE"}
_CC_NAMES = {"united states": "US", "usa": "US", "united kingdom": "GB", "uk": "GB", "england": "GB", "wales": "GB",
             "scotland": "GB", "northern ireland": "GB", "canada": "CA", "australia": "AU", "new zealand": "NZ",
             "ireland": "IE", "india": "IN", "japan": "JP", "germany": "DE", "france": "FR", "brazil": "BR",
             "south africa": "ZA", "philippines": "PH", "singapore": "SG", "nigeria": "NG", "kenya": "KE"}


def ccode(r):
    """ISO code for a story's country; England, Wales, Scotland and Northern Ireland all count as GB."""
    cc = str(r.get("cc") or "").upper().strip()
    if cc == "UK":
        cc = "GB"
    if len(cc) != 2 or not cc.isalpha():
        cc = _CC_NAMES.get(str(r.get("country") or "").lower().strip(), "?")
    return cc


def cos(a, b):
    na = math.sqrt(sum(x * x for x in a)) or 1
    nb = math.sqrt(sum(x * x for x in b)) or 1
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def valid_fake(f):
    """Fakes must not lean on the tells players learn fastest: "exactly", round numbers, "to the second"."""
    h = f.get("h", "")
    if h.count("{}") != 1 or len(h) > 130:
        return False
    if place_as_adjective(h):
        if _safe_to_reword(h):
            h = f["h"] = fix_place_adjective(h)
    if re.search(r"\bexactly\b|to the second|on the dot", h, re.I):
        return False
    for n in re.findall(r"(?<![$£€¥₹\d,])\b\d[\d,]*\b(?!\s*(?:dollars|pounds|euros|yen|rupees|pesos|rand))", h):   # prices are naturally round
        try:
            v = int(n.replace(",", ""))
        except ValueError:
            continue
        if v >= 100 and v % 100 == 0 and not 1900 <= v <= 2100:
            return False
    return True


_STOP = {"with", "from", "after", "into", "their", "that", "this", "have", "were", "been", "over", "when", "about",
         "than", "they", "them", "what", "while", "says", "said", "just", "only", "more", "most", "some"}


def words(text):
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in _STOP}


def recent_headlines(day, days=45, limit=600):
    """Plain list of the headlines shown recently (newest first), so the editor can avoid retelling them."""
    out, lo = [], (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat()
    for fn in sorted(os.listdir(DATA), reverse=True):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or m.group(1) < lo:
            continue
        try:
            d = json.load(open(os.path.join(DATA, fn)))
        except Exception:
            continue
        for x in (d.get("call") or []) + (d.get("blank") or []) + (d.get("politics") or []):
            if x.get("real"):
                t = (x.get("h") or (x.get("h2") or "").replace("[]", (x.get("ans") or ["…"])[0])).replace("{}", x.get("place") or "?")
                out.append(t[:140] + (" (" + x["place"] + ")" if x.get("place") and x.get("h2") and not x.get("h") else ""))
    return out[:limit]


def place_keys(r):
    """Town-level names for a story's place: 'Saavedra, Buenos Aires, Argentina' gives {saavedra, buenos aires}; 'Buenos Aires, Argentina' gives {buenos aires}."""
    parts = [x.strip().lower() for x in (r.get("place") or "").split(",") if x.strip()]
    return set(parts[:-1]) if len(parts) >= 3 else set(parts[:1])


def country_key(r):
    """The country a story is from: its cc or country field when it has one, else the last part of its place ('Hof, Bavaria, Germany' gives germany)."""
    k = r.get("cc") or r.get("country") or (r.get("place") or "").split(",")[-1]
    return k.strip().lower()


def spread_countries(rows, n):
    """First n stories in order, at most one per country; if that leaves fewer than n, the skipped ones fill the gaps in their original order."""
    seen, picked, skipped = set(), [], []
    for r in rows:
        k = country_key(r)
        if k and k in seen:
            skipped.append(r)
        else:
            seen.add(k)
            picked.append(r)
    return (picked + skipped)[:n] if len(picked) < n else picked[:n]


def recent_cities(day, days=3):
    """Towns used in the Daily Dig or Fill the Blank of the last few papers, so one city doesn't run in several papers in a row."""
    out = set()
    for back in range(1, days + 1):
        fn = os.path.join(DATA, (dt.date.fromisoformat(day) - dt.timedelta(days=back)).isoformat() + ".json")
        try:
            d = json.load(open(fn))
        except Exception:
            continue
        for x in (d.get("call") or []) + (d.get("blank") or []):
            if x.get("real"):
                out |= place_keys(x)
    return out


def prior_stories(day, days=120):
    """(city, words) for every real story shown on earlier days, read from the saved day files,
    so the same story can't come back through a different outlet's link."""
    out = []
    lo = (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat()
    for fn in os.listdir(DATA):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or m.group(1) < lo:          # today's own earlier set counts too: players may have played it
            continue
        try:
            d = json.load(open(os.path.join(DATA, fn)))
        except Exception:
            continue
        for x in (d.get("call") or []) + (d.get("blank") or []) + (d.get("politics") or []):
            if x.get("real"):
                out.append(((x.get("place") or "").split(",")[0].strip().lower(),
                            words((x.get("h") or "") + " " + (x.get("h2") or "").replace("[]", " ".join(x.get("ans") or [])))))
    try:                                           # stories kept for Practice count too, so a daily never retells one
        for x in json.load(open(os.path.join(DATA, "practice.json"))).get("real", []):
            out.append(((x.get("place") or "").split(",")[0].strip().lower(),
                        words((x.get("h") or "") + " " + (x.get("h2") or "").replace("[]", " ".join(x.get("ans") or [])))))
    except Exception:
        pass
    return out


def seen_before(r, prior):
    city = (r.get("place") or "").split(",")[0].strip().lower()
    w = words((r.get("h") or "") + " " + (r.get("h2") or "").replace("[]", " ".join(r.get("ans") or [])))
    if not w:
        return False
    place_w = words(((r.get("place") or "") + " " + (r.get("country") or "")).replace(",", " "))
    for pc, pw in prior:
        if not pw:
            continue
        j = len(w & pw) / len(w | pw)
        # the same town with two or more story words in common (not counting the place or country names) is the same story told by another outlet
        shared = (w & pw) - place_w - words(pc)
        if j >= 0.45 or (city and city == pc and (j >= 0.15 or len(shared) >= 2)):
            return True
    return False


def dedupe_bank(items):
    """Keep the first of any banked stories that are the same story (same town, much the same words, e.g. one prison break from two outlets)."""
    kept, prior = [], []
    for r in items:
        if not r.get("allow_repeat") and seen_before(r, prior):
            print(f"  bank: drop duplicate story: {r.get('h') or r.get('h2')}", file=sys.stderr)
            continue
        kept.append(r)
        prior.append(((r.get("place") or "").split(",")[0].strip().lower(),
                      words((r.get("h") or "") + " " + (r.get("h2") or "").replace("[]", " ".join(r.get("ans") or [])))))
    return kept


def proper_noun(word, text):
    """True if `word` only ever appears capitalised mid-sentence in `text` (a name or brand, e.g. Maserati)."""
    hits = [m for m in re.finditer(r"\b" + re.escape(word) + r"\b", text or "", re.I)]
    if not hits:
        return False
    mid = [m for m in hits if m.start() > 0 and not re.search(r"[.!?:]\s*$", text[:m.start()])]
    return bool(mid) and all(m.group(0)[0].isupper() for m in mid)


def opener(h):
    w = [x for x in re.findall(r"[a-z']+", (h or "").lower())][:2]
    return " ".join(w)


QUOTE_TELL = re.compile(r"(spokes|official|mayor|council|police|sheriff|says|said|told)[^.]{0,40}[:,;]\s*['\"‘“]", re.I)


def recent_fake_openers(day, days=14):
    out, lo = set(), (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat()
    for fn in os.listdir(DATA):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or m.group(1) < lo or m.group(1) == day:
            continue
        try:
            d = json.load(open(os.path.join(DATA, fn)))
        except Exception:
            continue
        for x in (d.get("call") or []) + (d.get("politics") or []):
            if not x.get("real"):
                out.add(opener(x.get("h")))
    return out


def pick_fakes(fakes, reals, day, n, rank):
    """Choose n fakes without the tells regulars learn: longer than the real headlines, a quoted official,
    an opening players have seen recently, or a topic that clashes with another story today."""
    max_len = max([len(r.get("h", "")) for r in reals] + [60])
    real_open = {opener(r.get("h")) for r in reals}
    real_theme = {(r.get("theme") or "").lower() for r in reals} - {""}
    recent = recent_fake_openers(day)
    ordered = sorted(fakes, key=rank)
    for strict in (3, 2, 1, 0):          # loosen the softer rules only if there aren't enough fakes
        chosen, opens, themes = [], set(), set()
        for f in ordered:
            h, op, th = f.get("h", ""), opener(f.get("h")), (f.get("theme") or "").lower()
            if len(h) > max(max_len, 70) or QUOTE_TELL.search(h) or op == "council in":
                continue
            if op in opens or (strict >= 1 and op in real_open) or (strict >= 3 and op in recent):
                continue
            if th and (th in themes or (strict >= 2 and th in real_theme)):
                continue
            chosen.append(f); opens.add(op); themes.add(th)
            if len(chosen) == n:
                return chosen
    return chosen


# A clue only counts when general knowledge can use it: jargon-only hints (like "cold-drop DANA") are downgraded.
JARGON = re.compile(r"\b(dana|gota fr[ií]a)\b", re.I)


def eff_strength(r):
    try:
        cs = int(r.get("clue_strength", 0) or 0)
    except Exception:
        cs = 0
    if r.get("jargon_only") or JARGON.search(r.get("h") or "") or JARGON.search(r.get("clue") or ""):
        cs = min(cs, 1)
    return cs


def map_score(r):
    """The editor's 0-3 rating of how sensibly the story can be pinned (2 when an older banked story has none)."""
    try:
        return int(r.get("mappable", 2))
    except Exception:
        return 2


def age_penalty(published, most):
    """A small tie-break that favours newer stories: 0 for today's news, `most` for anything a year old or older."""
    try:
        days = (dt.date.today() - dt.date.fromisoformat(str(published)[:10])).days
        return most * min(max(days, 0), 365) / 365
    except Exception:
        return 0


def merit(r):
    try:
        u = int(r.get("unbelievable", 2) or 2)
        curated = 3 if (r.get("daily_only") or r.get("priority")) else 0      # hand-picked by the owner
        taste = 3 * (float(r["taste"]) - 5) if r.get("taste") else 0          # the harsh second editor: +-15 swings a pick
        return 5 * u + eff_strength(r) + 0.5 * map_score(r) + curated + 0.5 * r.get("_fresh", 0) + taste - age_penalty(r.get("published"), 1.5)
    except Exception:
        return 1



# ---------------------------------------------------------------- taste judge and dedicated fake writer
FAKE_TARGET = (30.0, 35.0)       # the share of players a fake should fool; set by the owner
_SB = {}
def _supabase():
    """The game's public URL and key (the same ones index.html ships), read from the page so there is one copy."""
    if not _SB:
        try:
            t = open(os.path.join(os.path.dirname(DATA), "index.html"), encoding="utf-8").read()
            _SB["url"] = re.search(r"SUPABASE_URL\s*=\s*'([^']+)'", t).group(1)
            _SB["key"] = re.search(r"SUPABASE_KEY\s*=\s*'([^']+)'", t).group(1)
        except Exception:
            pass
    return _SB


def load_fake_stats():
    try:
        return json.load(open(os.path.join(DATA, "fake_stats.json")))
    except Exception:
        return {"target": list(FAKE_TARGET), "fakes": []}


def refresh_fake_stats(day, days=4):
    """Measure how many players each recent fake fooled (best effort: any failure just keeps the file as it is). Uses the public story_fooled
    function the game already calls; a fake counts once at least 100 players have played its day."""
    sb = _supabase()
    if not sb:
        return 0
    stats = load_fake_stats(); have = {(x["day"], x["i"]): x for x in stats["fakes"]}
    lo = (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat(); changed = 0
    for fn in sorted(os.listdir(DATA)):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or not (lo <= m.group(1) < day):
            continue
        try:
            paper = json.load(open(os.path.join(DATA, fn)))
        except Exception:
            continue
        for i, c in enumerate(paper.get("call") or []):
            if c.get("real", True):
                continue
            try:
                req = urllib.request.Request(sb["url"] + "/rest/v1/rpc/story_fooled", method="POST", headers={"apikey": sb["key"], "Authorization": "Bearer " + sb["key"], "Content-Type": "application/json"},
                                             data=json.dumps({"p_day": m.group(1), "p_kind": "call", "p_i": i, "p_player": None}).encode())
                r = json.loads(urllib.request.urlopen(req, timeout=20).read())
                n, f = int(r.get("n", 0)), int(r.get("f", 0))
            except Exception:
                continue
            if n >= 100:
                have[(m.group(1), i)] = {"day": m.group(1), "i": i, "h": c.get("h", ""), "tell": c.get("tell", ""), "n": n, "pct": round(100.0 * f / n, 1)}
                changed += 1
    if changed:
        stats["fakes"] = sorted(have.values(), key=lambda x: (x["day"], x["i"]))
        json.dump(stats, open(os.path.join(DATA, "fake_stats.json"), "w"), ensure_ascii=False, indent=1)
    return changed


def fake_calibration():
    """Plain-text results for the writer and the judge: what fooled too few, the right share, or too many players."""
    fs = [x for x in load_fake_stats().get("fakes", []) if x.get("n", 0) >= 100][-40:]
    lo, hi = FAKE_TARGET
    if not fs:
        return f"TARGET: each fake should fool about {lo:.0f}-{hi:.0f}% of players (they call it real)."
    pick = lambda xs, k: "\n".join(f'   {x["pct"]:.0f}%  {x["h"]}' for x in xs[-k:])
    on = [x for x in fs if lo - 3 <= x["pct"] <= hi + 3]
    easy = [x for x in fs if x["pct"] < lo - 8]
    hard = [x for x in fs if x["pct"] > hi + 8]
    return (f"TARGET: each fake should fool about {lo:.0f}-{hi:.0f}% of players (they call it real). Measured results of earlier fakes:\n"
            f"ON TARGET:\n{pick(on, 6)}\nTOO EASY, nearly everyone spotted them (the slip was too obvious):\n{pick(easy, 4)}\n"
            f"TOO HARD, too many players were fooled (the slip was too hidden or the premise too believable):\n{pick(hard, 4)}")


JUDGE_PROMPT = """You are a sharp, slightly cynical newspaper editor choosing what to print in "Far-Fetched", a daily game of weird true news and invented fakes.

Score every item 1-10 for "would a reader repeat this to a friend?" Be harsh: most items deserve 3-6. 9-10 is rare (a story or fake that makes you laugh out loud on first read). Items that are merely odd, a chase or crash, a rare animal, a quiet record, a bland mishap, or a fake with no catchable slip score 1-4. Hold FAKES to the same bar as true stories: ask whether the headline would deserve a place in the game if it were real. A fake that would be too dull to run as a true story (a bland study, survey, statistic or minor incident) scores 1-4 even if its slip is perfect.
"r" items are TRUE stories (judge the story and its funniest detail). "f" items are INVENTED headlines (judge funniness AND whether a careful reader could catch one slip from the headline alone; a fake whose slip is missing, hidden or unfair scores 1-4).

""" + "{taste}\n\n" + """""" + "{calib}\n\n" + """For every "f" item also predict the percentage of players (0-100) who would call it real and be fooled, using the measured results above as your guide. Reply with ONE JSON object only: {"r":[[id,score],...],"f":[[id,score,predicted_fooled_percent],...]} covering every id.

Items:
"""


def taste_judge(reals, fakes, model):
    """Ask one extra, harsh editor to score stories and fakes for entertainment; stored as item["taste"] (1-10).
    Silent no-op when the call fails, so a bad day never blocks the paper."""
    items = {"r": [{"id": i, "h": r.get("h", ""), "place": r.get("place", ""), "text": (r.get("_judge_text") or "")[:300]} for i, r in enumerate(reals)],
             "f": [{"id": i, "h": f.get("h", ""), "tell": f.get("tell", "")} for i, f in enumerate(fakes)]}
    if not items["r"] and not items["f"]:
        return 0
    res = call_claude(JUDGE_PROMPT.replace("{taste}", TASTE + "\n\n" + FAKE_GUIDE).replace("{calib}", fake_calibration()) + json.dumps(items, ensure_ascii=False), model, max_tokens=8000, fatal=False, keys=["r", "f"])
    n = 0
    for key, lst in (("r", reals), ("f", fakes)):
        for pair in (res or {}).get(key, []):
            try:
                i, sc = int(pair[0]), float(pair[1])
            except Exception:
                continue
            if 0 <= i < len(lst) and 1 <= sc <= 10:
                lst[i]["taste"] = sc
                n += 1
                if key == "f" and len(pair) > 2:
                    try:
                        lst[i]["pred"] = max(0.0, min(100.0, float(pair[2])))
                    except Exception:
                        pass
    return n


FAKE_WRITER_PROMPT = """You write the invented headlines for "Far-Fetched", a daily game where players decide whether a deadpan wire-style headline (place hidden as {}) is real or fake.

The MODEL STORIES below are TRUE stories that were printed in the game. They are your guide: they show exactly what KIND of story belongs here, how it is worded and how much detail it carries. A fake is a story of the same kind that never happened, with one inconsistency built in.

HOW TO WRITE EACH FAKE (do this for every one):
1. Take ONE model story. Name to yourself what KIND of story it is (a dumb getaway, a ridiculous excuse given to police, an absurd council or school rule, a wedding or festival gone wrong, a bizarre theft, a court case over something petty, a contest mishap, a baffling plan, a mix-up at a shop, hotel or airport) and who stands behind it (police, a court, a council, a business, a club, an organiser).
2. Invent a NEW story of that same kind: different people, a different object, a different setting and a different twist. It must read as if it came off the same weird-news page as the models. Never retell, tweak or continue a model story or one of today's true stories, and share no distinctive noun with them.
3. Build in ONE quiet inconsistency: a detail that general knowledge proves cannot be true (a fact of biology, astronomy, geography, history, technology, food, sport or the calendar, or numbers, ages and dates that do not add up). The story must DEPEND on that detail: fix the detail and the headline falls apart. Nothing else in the headline may be wrong.
4. Test it: with the inconsistency set aside, would this be printed next to the model stories? If it is a nature moment, an animal just behaving oddly, a find, a record or a piece of trivia with no person or institution doing something absurd, throw it away and start again from another model.

Write exactly {n} fakes (never fewer: if an idea fails the test, replace it), each from a DIFFERENT model story, and give that story's number as "like". Each headline has {} exactly once (where the model stories have it: the place the story happened), is between 70 and 120 characters like the models, and carries a "tell": one plain sentence stating the fact that proves it fake. "obvious" is 1-5: how quickly a careful adult would catch it (aim for 2-4). "theme" is one lowercase word.

""" + "{guide}\n\n{calib}\n\n" + """Variety across the set: different kinds of story, different kinds of inconsistency, different countries' currencies and units, different sentence shapes and opening words. At most one fake may have an animal in it at all. No quotes, puns, round numbers, "exactly" or official reactions (fine, ban, apology) as the ending.

Reply with ONE JSON object only: {"fake":[{"h":"...","tell":"...","obvious":3,"theme":"word","like":7}]}

"""

FAKE_BATCHES, FAKE_PER_BATCH, FAKE_MODELS = 2, 8, 12      # two short answers instead of one long one: a long answer was cut off and paid for twice, every night


def printed_reals(n_days=30, skip_day=None):
    """True headlines that actually ran in the game (from the dated papers), newest first: the models the fake writer imitates."""
    out = []
    for path in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(FEEDBACK_PATH)), "20??-??-??.json")), reverse=True)[:n_days + 1]:
        if skip_day and os.path.basename(path) == f"{skip_day}.json":
            continue
        try:
            out += [x["h"] for x in json.load(open(path, encoding="utf-8")).get("call", []) if x.get("real") and x.get("h")]
        except Exception:
            pass
    return out


def _too_close(h, others, n=3):
    """A fake that shares three distinctive words with a true headline is that story retold, not a new one."""
    w = lambda t: {x for x in re.findall(r"[a-z]{5,}", t.lower()) if x not in _FAKE_STOP}
    mine = w(h)
    return any(len(mine & w(o)) >= n for o in others)


def write_fakes(reals, model, day="", fallback=None):
    """The dedicated fake writer. Each fake is modelled on a true story that ran in the game (same kind of story, new events) with one
    inconsistency built in. Written in two short batches, each with its own models; the second is told what the first wrote."""
    fallback = fallback or model
    recent = recent_fake_headlines()
    today = [r.get("h", "") for r in reals if r.get("h")]
    pool = printed_reals(skip_day=day) or today
    random.Random("fakes-" + day).shuffle(pool)             # the same models on a same-day retry, so a saved answer is reused, not paid for again
    recent_note = ("RECENT FAKES (the last two weeks): do NOT reuse the object, the theme or the kind of inconsistency of any of these:\n"
                   + "\n".join("- " + h for h in recent) + "\n\n") if recent else ""
    head = FAKE_WRITER_PROMPT.replace("{n}", str(FAKE_PER_BATCH)).replace("{guide}", FAKE_GUIDE).replace("{calib}", fake_calibration())
    out = []
    for b in range(FAKE_BATCHES):
        models = pool[b * FAKE_MODELS:(b + 1) * FAKE_MODELS] or pool[:FAKE_MODELS]
        if not models:
            break
        done = ("ALREADY WRITTEN TODAY (write nothing with the same subject, inconsistency or sentence shape):\n" + "\n".join("- " + f["h"] for f in out) + "\n\n") if out else ""
        content = (head + recent_note + done + "TODAY'S TRUE STORIES (never write a fake on the same subject as one of these):\n" + json.dumps(today, ensure_ascii=False)
                   + "\n\nMODEL STORIES (true, printed in the game):\n" + "\n".join(f"{i + 1}. {h}" for i, h in enumerate(models)))
        res = call_claude(content, model, max_tokens=24000, fatal=False, keys=["fake"], effort="medium")
        if not (res or {}).get("fake") and model != fallback:
            print(f"  fake writer: {model} gave nothing for batch {b + 1}; asking {fallback}", file=sys.stderr)
            res = call_claude(content, fallback, max_tokens=24000, fatal=False, keys=["fake"], effort="medium")
        got = 0
        for f in (res or {}).get("fake", []):
            if not (isinstance(f, dict) and f.get("h") and f.get("tell") and valid_fake(f)):
                print(f"  drop fake (no tell, no single {{}}, over 130 characters, a round number or 'exactly'): {f.get('h') if isinstance(f, dict) else f}", file=sys.stderr)
                continue
            f["theme"] = str(f.get("theme") or "").strip().lower()[:40]
            try:
                f["obvious"] = max(1, min(5, int(f.get("obvious", 3))))
            except Exception:
                f["obvious"] = 3
            like = f.pop("like", None)
            if f["obvious"] >= 5:
                print(f"  drop fake (the writer itself rated it a giveaway): {f['h']}", file=sys.stderr)
                continue
            if repeats_recent_fake(f["h"], recent + [x["h"] for x in out]):
                print(f"  drop fake (repeats a recent fake's theme): {f['h']}", file=sys.stderr)
                continue
            if _too_close(f["h"], models + today):
                print(f"  drop fake (retells a true story): {f['h']}", file=sys.stderr)
                continue
            if isinstance(like, int) and 1 <= like <= len(models):
                f["like"] = models[like - 1]              # kept in the bank for the record; papers only print h and tell
            out.append(f)
            got += 1
        print(f"  fake writer batch {b + 1}: {got} kept of {len((res or {}).get('fake', []))} written", file=sys.stderr)
    return out


FAKE_CHECK_PROMPT = """You are the fact-checker for the invented headlines in "Far-Fetched", a daily game of weird true news and invented fakes. Each fake below is meant to be a story that never happened, exposed by ONE inconsistency ("tell") that general knowledge can catch. The place is hidden as {}.

Judge each fake on four points, strictly:
- fit: 1 if, were it true, it would belong on a weird-news page next to stories like the SAMPLE TRUE STORIES below: people or an institution (police, a court, a council, a business, a school, a club, an organiser) doing or facing something absurd. 0 for a nature moment, an animal simply behaving oddly, a find, a record, a statistic or a piece of trivia dressed up as news.
- true: 1 only if the fact stated in the tell is correct and settled general knowledge. 0 if it is wrong, disputed, outdated or only usually true.
- fatal: 1 only if that fact makes the headline impossible AS WRITTEN. 0 if the story could still have happened (an exception exists, the wording leaves room, or the detail is merely unlikely).
- fair: 1 if a curious adult could catch it from the headline alone, without knowing the hidden place and without specialist knowledge. 0 if it needs the place or expert knowledge, or if the headline simply contradicts itself so that no knowledge is needed at all.

Reply with ONE JSON object only: {"checks":[[index,fit,true,fatal,fair,"a few words on any 0"]]} covering every index.

"""


def check_fakes(fakes, model):
    """A second pair of eyes on every new fake: does it belong in the game, and is its tell both correct and fatal? Failures are dropped.
    If the check itself fails, every fake is kept (the taste judge and the desk still read them)."""
    if not fakes:
        return fakes
    sample = printed_reals()[:10]
    items = [{"i": i, "h": f.get("h", ""), "tell": f.get("tell", "")} for i, f in enumerate(fakes)]
    res = call_claude(FAKE_CHECK_PROMPT + "SAMPLE TRUE STORIES:\n" + "\n".join("- " + h for h in sample) + "\n\nFAKES:\n" + json.dumps(items, ensure_ascii=False),
                      model, max_tokens=16000, fatal=False, keys=["checks"], effort="medium")
    bad = {}
    for c in (res or {}).get("checks", []):
        try:
            i, marks = int(c[0]), [int(x) for x in c[1:5]]
        except Exception:
            continue
        if 0 <= i < len(fakes) and len(marks) == 4 and not all(marks):
            why = [n for n, m in zip(("does not fit the game", "tell is not a settled fact", "tell does not rule the story out", "tell is not fair"), marks) if not m]
            bad[i] = "; ".join(why) + (f" ({c[5]})" if len(c) > 5 and c[5] else "")
    if len(bad) == len(fakes):                   # a checker that rejects everything has misread the job
        print("  fake check rejected every fake; ignoring it", file=sys.stderr)
        return fakes
    for i, why in sorted(bad.items()):
        print(f"  drop fake ({why}): {fakes[i].get('h')}", file=sys.stderr)
    return [f for i, f in enumerate(fakes) if i not in bad]


_FAKE_STOP = {"about", "after", "their", "which", "while", "there", "where", "other", "found", "first", "years", "metres", "hours", "week", "weeks", "again", "being", "could", "since", "three", "under", "village", "villagers", "woman", "women", "police", "arrested", "arrests", "report", "reports", "claims", "claim", "finds", "find"}


def recent_fake_headlines(n_days=14, skip_day=None):
    """Headlines of the fakes printed in the last two weeks (from the dated papers), newest first.
    skip_day leaves out that day's own paper, so a rebuild is not compared with its own earlier fakes."""
    out = []
    for path in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(FEEDBACK_PATH)), "20??-??-??.json")), reverse=True)[:n_days]:
        if skip_day and os.path.basename(path) == f"{skip_day}.json":
            continue
        try:
            for x in json.load(open(path, encoding="utf-8")).get("call", []):
                if not x.get("real") and x.get("h"):
                    out.append(x["h"])
        except Exception:
            pass
    # fakes the owner swapped out by hand no longer sit in the dated papers, so data/editor_feedback.json keeps them in "retired_fakes":
    # the same joke must not come back from the bank or the writer a few days later
    try:
        out += [h for h in json.load(open(FEEDBACK_PATH, encoding="utf-8")).get("retired_fakes", []) if isinstance(h, str)]
    except Exception:
        pass
    return out


def repeats_recent_fake(h, recent):
    """A new fake that shares two distinctive words with a recent fake (fortune + cookie) is the same joke again."""
    words = lambda t: {w for w in re.findall(r"[a-z]{5,}", t.lower()) if w not in _FAKE_STOP}
    mine = words(h)
    return any(len(mine & words(r)) >= 2 for r in recent)


GENERIC_THEMES = {"", "odd news", "odd", "weird", "weird news", "news", "strange", "misc", "other", "general", "oddity"}
ANIMAL_RE = re.compile(r"\b(?:fish|carp|eels?|sharks?|whales?|dolphins?|seals?|otters?|sheep|lambs?|goats?|cows?|cattle|bulls?|calves|horses?|ponies|pony|donkeys?|pigs?|dogs?|cats?|kittens?|puppy|puppies|birds?|ducks?|geese|goose|pigeons?|owls?|eagles?|swans?|chickens?|roosters?|hens?|turkeys?|snakes?|pythons?|crocodiles?|alligators?|lizards?|frogs?|toads?|bears?|wolf|wolves|foxes|fox|deer|moose|elk|reindeer|kangaroos?|emus?|koalas?|wallab(?:y|ies)|raccoons?|squirrels?|rabbits?|hares?|mouse|mice|rats?|monkeys?|apes?|elephants?|lions?|tigers?|camels?|llamas?|alpacas?|penguins?|seagulls?|gulls?|bats?|bees?|spiders?|insects?|beetles?|moths?|animals?|wildlife|livestock|pets?|tortoises?|turtles?|crabs?|lobsters?|octopus|squid|hippos?|rhinos?|giraffes?|zebras?)\b", re.I)


def theme_key(r):
    """What the one-story-per-theme spread compares: animal stories all count as 'animal'; vague labels like 'odd news' don't count as a theme at all."""
    th = (r.get("theme") or "").strip().lower()
    if ANIMAL_RE.search(th) or ANIMAL_RE.search(r.get("h") or ""):
        return "animal"
    return "" if th in GENERIC_THEMES else th


def fit_to_map(r):
    """Good enough to be a Real or Fake / Practice story: it can be pinned and carries at least a thin regional clue."""
    return map_score(r) >= 2 and (eff_strength(r) >= 1 or bool(r.get("hint")))


STOCK_KEEP = 120   # days a story sourced by make_stock.py stays eligible


def load_stock(day, used, prior):
    """Extra Politics and Fill the Blank stories sourced ahead of time by scripts/make_stock.py (data/stock.json).
    They feed those two modes, and top up the Daily Dig only on a day too thin to fill it otherwise. Returns (the whole file, the usable stories)."""
    try:
        st = json.load(open(os.path.join(DATA, "stock.json")))
    except Exception:
        return {}, {"pol": [], "polfake": [], "blank": []}
    keep_from = (dt.date.fromisoformat(day) - dt.timedelta(days=STOCK_KEEP)).isoformat()
    ok = lambda r: r.get("banked", "") >= keep_from and r.get("src") not in used and not valid_real(r) and not seen_before(r, prior)
    return st, {"pol": [r for r in st.get("pol", []) if ok(r)],
                "polfake": [f for f in st.get("polfake", []) if f.get("banked", "") >= keep_from and valid_fake(f)],
                "blank": [r for r in st.get("blank", []) if ok(r) and r.get("h2")]}


# Words that put a story in a recognisable setting. Three stories in one paper from the same setting (three jail breaks) or a fake that
# repeats a setting two real stories already use makes the set feel samey: paper_warnings() reports it so the owner can swap a story.
SETTING_WORDS = {
    "jail or prison": r"jail|prison|inmate|cellmate|lifer|convict|escap",
    "airport or flight": r"airport|airline|flight|plane|pilot|passenger",
    "police": r"police|cops?|officers?|arrest",
    "wedding": r"wedding|bride|groom|marri",
    "bank or money": r"\bbank|vault|banknote|lottery|jackpot",
    "restaurant or food": r"restaurant|cafe|caterer|chef|pizzeria|bakery|takeaway|vending",
    "school or university": r"school|university|student|teacher|pupil",
    "hospital or doctor": r"hospital|doctor|nurse|clinic",
    "museum or archaeology": r"museum|archaeolog|excavat|unearth|ancient",
    "car or road": r"\bcars?\b|driver|motorway|highway|lamborghini|supercar|bus\b",
}
MOTION_VERB_NO_PREP = re.compile(r"\b(drives|drove|walks|walked|runs|ran|roams|roamed|tours|toured|crosses|crossed|patrols|patrolled)\s+(?:[A-Z][\w'’.-]+)")

def paper_warnings(result):
    """Soft checks on a finished paper. Returns a list of messages (never blocks the build)."""
    out = []
    call = result.get("call") or []
    for name, pat in SETTING_WORDS.items():
        hits = [c for c in call if re.search(pat, c.get("h", ""), re.I)]
        reals = [c for c in hits if c.get("real")]
        fakes = [c for c in hits if not c.get("real")]
        if len(hits) >= 3:
            out.append(f"{len(hits)} of {len(call)} Daily Dig stories are about the same setting ({name}): swap one for variety.")
        elif fakes and len(reals) >= 2:
            out.append(f"a fake and {len(reals)} real stories share a setting ({name}): move the fake to a different setting.")
    for b in result.get("blank") or []:
        h2 = b.get("h2", "")
        m = MOTION_VERB_NO_PREP.search(h2)
        if m:
            out.append(f"Fill the Blank headline may be missing a word after '{m.group(0)}' (through/around/into?): {h2}")
        if "  " in h2 or re.search(r"(?<![-\w])(\w+) \1\b", h2, re.I):
            out.append(f"Fill the Blank headline has a doubled space or repeated word: {h2}")
    return out


def valid_blank(r):
    if r.get("daily_only") or r.get("refill"):                 # stories banked by hand are for the Daily Dig alone (never Fill the Blank or Politics)
        return False
    h2, ans = r.get("h2", ""), r.get("ans") or []
    if h2.count("[]") != 1 or not ans or not all(re.fullmatch(r"[a-z]+", a) for a in ans):
        return False
    if proper_noun(ans[0], r.get("h", "")) or proper_noun(ans[0], r.get("_title", "")):
        print(f"  drop blank (answer '{ans[0]}' is a name or brand): {h2}", file=sys.stderr)
        return False
    low = h2.lower()
    if re.search(r"\b" + ans[0] + r"s?\b", low):        # the hidden word itself can't appear elsewhere in the headline
        return False
    # synonyms that happen to appear elsewhere in the headline are simply dropped from the accepted list
    r["ans"] = [ans[0]] + [a for a in dict.fromkeys(ans[1:]) if a != ans[0] and not re.search(r"\b" + a + r"\b", low)][:15]
    r["alt"] = [a for a in dict.fromkeys(r.get("alt") or []) if isinstance(a, str) and re.fullmatch(r"[a-z]+", a) and a not in r["ans"]
                and not re.search(r"\b" + a + r"\b", low)][:10]
    # a word that fills the blank just as well (pub/bar, cops/police) is exact, not a near miss: the editor's alt words that belong to the same
    # group of interchangeable words as an answer move across (the game applies the same groups to guesses)
    groups = {syn_group(a) for a in r["ans"]} - {None}
    if groups:
        moved = [a for a in r["alt"] if syn_group(a) in groups]
        r["ans"] = (r["ans"] + moved)[:16]
        r["alt"] = [a for a in r["alt"] if a not in moved]
    return True



WIDEN_PROMPT = """You check the accepted answers for "Fill the Blank", a word game. Each item is a true news headline with one word hidden as [], plus the answers already accepted as EXACT.

Add every other single word a player could type into the blank so that the headline reads and means EXACTLY the same, nothing lost or added: true synonyms and dialect or spelling variants ("thief" -> "robber","burglar"; "toilet" -> "loo","lavatory"; "lorry" -> "truck"; "cops" -> "police"). Strictly NOT broader category words ("doll" is not "toy", "turtle" is not "animal", "coffee" is not "food", "judge" is not "official"), not narrower or merely related words, never a word already in the headline, and never a plural or an -ing/-ed form (the game handles those). When unsure, leave it out. Lowercase letters only, one word each, at most 5 per item, and an empty list if nothing else truly fits.

Reply with ONE JSON object only: {"items":[{"id":0,"more":["..."]}]}

Items:
"""


def widen_answers(blank, model):
    """Synonyms and the like must always count as exact. The editor lists some; one cheap pass over the day's blanks adds the ones it missed.
    Fails open: any error leaves the answers as they were."""
    items = [{"id": i, "h2": r.get("h2", ""), "accepted": r.get("ans", [])} for i, r in enumerate(blank) if r.get("ans")]
    if not items:
        return
    res = call_claude(WIDEN_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=6000, fatal=False, keys=["items"])
    for x in (res or {}).get("items", []):
        try:
            r = blank[int(x["id"])]
        except Exception:
            continue
        low = (r.get("h2") or "").lower()
        stop = {"the", "and", "his", "her", "its", "with", "from", "that", "this", "for", "gets", "got", "was", "has", "had", "are"}
        plural_of = lambda a: any(a in (x + "s", x + "es", x + "ing", x + "ed") or (x.endswith("y") and a == x[:-1] + "ies") for x in r["ans"])    # the game handles inflections
        add = [a for a in dict.fromkeys(x.get("more") or []) if isinstance(a, str) and re.fullmatch(r"[a-z]{3,}", a) and a not in stop and a not in r["ans"]
               and not plural_of(a) and not re.search(r"\b" + a + r"s?\b", low)][:8]
        if add:
            print(f"  blank answers widened: {r['ans'][0]} + {add}", file=sys.stderr)
            r["ans"] = (r["ans"] + add)[:16]
            r["alt"] = [a for a in (r.get("alt") or []) if a not in add]


def top_up_blank(blank_pool, blank_src, call_pick, prior, used, vecs, need, day):
    """Fill the Blank always prints `need` headlines. The Daily Dig has already taken its picks (they are never touched); this loosens the
    fussier rules step by step until the Blank has enough: (1) the same candidates without the one-similar-answer and leak checks,
    (2) as a last resort, a story from the practice archive that last ran at least two weeks ago (a repeat, but the round is never short). Returns how many were added."""
    free = lambda: [r for r in blank_pool if not any(r is q for q in call_pick)]
    added = 0
    def add(r, vec=True):
        nonlocal added
        blank_pool.append(r); added += 1
    for r in blank_src:
        if len(free()) >= need:
            return added
        if any(r is q for q in call_pick) or any(r is q for q in blank_pool) or not valid_blank(r):
            continue
        a = next((a for a in r["ans"] if a in vecs), None)
        if a is None and vecs:
            continue
        if a:
            r["vec"] = pack_vec(vecs[a])
        add(r)
    if len(free()) >= need:
        return added
    try:
        arch = json.load(open(os.path.join(DATA, "practice.json"))).get("real", [])
    except Exception:
        arch = []
    have = {r.get("h2") for r in blank_pool} | {r.get("h2") for r in call_pick}
    tonight = {r.get("src") for r in list(blank_pool) + list(call_pick) if r.get("src")}      # `used` holds every story ever printed, so the archive must not be checked against it
    cutoff = (dt.date.fromisoformat(day) - dt.timedelta(days=14)).isoformat()
    for r in sorted([x for x in arch if x.get("h2") and x.get("ans") and x.get("vec") and x.get("day", "9") <= cutoff], key=lambda x: x.get("day", "")):   # the longest-unseen first
        if len(free()) >= need:
            break
        if r["h2"] in have or r.get("src") in tonight or not valid_blank(r):
            continue
        r = dict(r); r["_archive"] = 1
        have.add(r["h2"]); add(r)
    return added

TASTE_FLOOR = 4          # stories the taste judge scores below this stay out of the Daily Dig; 4s and 5s are left for the editor's lineup to weigh
LINEUP_POOL = 14
LINEUP_PROMPT = """You are the editor of "Far-Fetched", a daily game: players read weird headlines with the place hidden as {}, call each REAL or FAKE, then pin the real ones on a world map. Five TRUE stories run each day. The candidates below all passed the checks. Put them in the order you would print them, best first: the code takes them from the top, skipping a story only when its country or city is already in the paper.

Rank by how hard to believe and how entertaining each story is: the ones a reader would swear are invented and would repeat to a friend come first. Then make the top five work as a SET: five different kinds of story (not two thefts, two records or two police mix-ups), spread over different continents, different tones. A story that only "just happened", a quiet record, or one whose best detail is a number goes to the bottom. "u" is the first editor's 1-5 rating for unbelievable, "taste" a harsh second reader's 1-10; "picked" marks stories chosen by the owner, which deserve the benefit of the doubt. Use them, but trust your own reading of the headline and source.

Reply with ONE JSON object only: {"order":[ids, best first, every id once],"why":"one sentence on the top five"}

Candidates:
"""


def editor_lineup(reals, model, texts):
    """The strong editor orders the stories that survived the checks, so the final five are chosen as a paper rather than by a formula.
    The country and city rules still apply afterwards. Fails open: the order is unchanged if the call fails."""
    head = [r for r in reals if not r.get("priority")][:LINEUP_POOL]
    if len(head) <= N_CALL_REAL:
        return reals
    items = [{"id": i, "h": r.get("h", ""), "place": r.get("place", ""), "u": r.get("unbelievable"), "taste": r.get("taste"),
              "picked": bool(r.get("daily_only")), "source": (texts.get(r.get("src")) or "")[:600]} for i, r in enumerate(head)]
    res = call_claude(styled(TASTE + "\n\n" + LINEUP_PROMPT, "Candidates:") + json.dumps(items, ensure_ascii=False), model, max_tokens=8000, fatal=False,
                      keys=["order"], effort="medium" if "opus" in model else None)
    order = []
    for i in (res or {}).get("order", []):
        if isinstance(i, int) and 0 <= i < len(head) and head[i] not in order:
            order.append(head[i])
    if len(order) < N_CALL_REAL:
        print("  lineup unavailable; keeping the scored order", file=sys.stderr)
        return reals
    print(f"  editor's lineup: {(res.get('why') or '')[:200]}", file=sys.stderr)
    for r in order[:N_CALL_REAL + 2]:
        print(f"    {r.get('h', '')[:90]}", file=sys.stderr)
    return order + [r for r in reals if r not in order]


# ---------------------------------------------------------------- clue difficulty, measured on real players
CLUE_NEAR_KM = 500
CLUE_LEVELS = {"easy": (65, 80), "medium": (30, 45), "hard": (15, 30)}     # share of players who should pin within CLUE_NEAR_KM; set by the owner
CLUE_MIX = ["easy", "medium", "medium", "medium", "hard"]                   # one paper
_HINT_STOP = set("""home where host city town village capital famous site setting land country region state province north south east west northern southern
eastern western near nearby with that this from into over once called named known world first only largest biggest oldest great birthplace place island district suburb port""".split())


def load_clue_stats():
    try:
        return json.load(open(os.path.join(DATA, "clue_stats.json")))
    except Exception:
        return {"near_km": CLUE_NEAR_KM, "clues": []}


def refresh_clue_stats(day, days=4):
    """Measure how many players pinned each recent true story within 500 km (best effort; any failure keeps the file as it is).
    Uses the public clue_solved function, which returns counts only. A clue counts once 100 players have pinned it."""
    sb = _supabase()
    if not sb:
        return 0
    stats = load_clue_stats(); have = {(x["day"], x["i"]): x for x in stats["clues"]}
    lo = (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat(); changed = 0
    for fn in sorted(os.listdir(DATA)):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or not (lo <= m.group(1) < day):
            continue
        try:
            paper = json.load(open(os.path.join(DATA, fn)))
            req = urllib.request.Request(sb["url"] + "/rest/v1/rpc/clue_solved", method="POST", headers={"apikey": sb["key"], "Authorization": "Bearer " + sb["key"], "Content-Type": "application/json"},
                                         data=json.dumps({"p_day": m.group(1)}).encode())
            rows = json.loads(urllib.request.urlopen(req, timeout=20).read())
        except Exception:
            continue
        call = paper.get("call") or []
        for row in rows or []:
            try:
                i, n, near = int(row["i"]), int(row["n"]), int(row["near"])
            except Exception:
                continue
            if n >= 100 and 0 <= i < len(call) and call[i].get("real") and call[i].get("hint"):
                have[(m.group(1), i)] = {"day": m.group(1), "i": i, "hint": call[i]["hint"], "place": call[i].get("place", ""), "n": n, "pct": round(100.0 * near / n, 1)}
                changed += 1
    if changed:
        stats["clues"] = sorted(have.values(), key=lambda x: (x["day"], x["i"]))
        json.dump(stats, open(os.path.join(DATA, "clue_stats.json"), "w"), ensure_ascii=False, indent=1)
    return changed


def clue_calibration():
    """Plain-text measured results for the clue writers: which clues players solved, and which nobody did."""
    cs = [x for x in load_clue_stats().get("clues", []) if x.get("n", 0) >= 100][-120:]
    if not cs:
        return ""
    show = lambda xs, k: "\n".join(f'   {x["pct"]:.0f}%  {x["hint"]}  ({x["place"]})' for x in xs[-k:])
    band = lambda lo, hi: [x for x in cs if lo <= x["pct"] < hi]
    return ("MEASURED RESULTS: the share of real players who pinned the story within 500 km, given this clue. Players know much less than you do. Trust these numbers over your own sense of what is famous.\n"
            f"SOLVED BY MOST (60%+):\n{show(band(60, 101), 12)}\nMEDIUM (30-45%):\n{show(band(30, 45), 8)}\nHARD BUT WORKING (15-30%):\n{show(band(15, 30), 8)}\n"
            f"DEAD, almost nobody got it (under 10%): the fact was local or specialist, however famous it seems to you:\n{show(band(0, 10), 12)}")


def _hint_words(h):
    return {w for w in re.findall(r"[a-z]{4,}", (h or "").lower()) if w not in _HINT_STOP}


def recent_hints(day, days=60):
    """Clues printed in the last two months (today's own paper aside), so the same fact is not used twice."""
    out, lo = [], (dt.date.fromisoformat(day) - dt.timedelta(days=days)).isoformat()
    for fn in sorted(os.listdir(DATA), reverse=True):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or not (lo <= m.group(1) < day):
            continue
        try:
            out += [x["hint"] for x in json.load(open(os.path.join(DATA, fn))).get("call", []) if x.get("real") and x.get("hint")]
        except Exception:
            pass
    return out


_RECENT_HINTS = []        # filled once a night by main()


def hint_repeats(hint, others=None):
    """True when a clue leans on the same fact as an earlier one: two distinctive words in common, or half its words."""
    w = _hint_words(hint)
    if not w:
        return False
    for o in (_RECENT_HINTS if others is None else others):
        ow = _hint_words(o)
        if ow and (len(w & ow) >= 2 or len(w & ow) / len(w | ow) >= 0.5):
            return True
    return False


TUNE_PROMPT = """You set the difficulty of the place clues in "Far-Fetched", a daily game. Players read a true weird-news headline with the place hidden as {}, and a clue follows it ("... in {}, <clue>"). They then drop a pin on a world map. A clue is "solved" when the pin lands within 500 km.

{calib}

TODAY'S PAPER needs exactly this mix across its {n} stories: {mix}.
 - EASY: about 65-80% of players solve it.
 - MEDIUM: about 30-45% solve it.
 - HARD: about 15-30% solve it. Hard never means an obscure fact: under 15% the clue is dead and players are guessing a continent. Hard means a famous fact that takes a step or two to turn into a place.
Give the easy level to the story whose place has the most famous hook, and the hard level to one that can carry a two-step clue.

For each story: predict the share of players who would solve its CURRENT clue, judged against the measured results above. If that fits the level you gave it, keep the clue. If not, write a new one aimed at the level.

HOW TO WRITE A CLUE: make it a small riddle, like a quiz-show clue. Build it ONLY from things the measured results show players know: world-famous films, shows, books and characters, musicians, global sports events, famous foods, drinks and brands, famous people and legends. Describe the famous thing so the player takes one step themselves ("the city beneath a mountain named after a piece of furniture", "where a preacher wrote The Pilgrim's Progress from a jail cell"), or cross two well-known facts that together fit one place. To make a clue easier, name the famous thing outright; to make it harder, describe it instead of naming it. For a small place nobody knows, clue the famous thing its REGION is known for ("a Transylvanian village in the land of Count Dracula").
Never use: a volcano, mountain, lake, ski resort, street, local festival, regional dish, film location or anything else of the kind listed as DEAD.

RULES: true of the PLACE, never of the event. Usually at most 8 words, up to 14 when the riddle needs them. Start with "a", "an", "the", "home of", "where", "host of", "setting of" or "site of". Never name the place, its country, state or province, or a neighbouring place, or anything that has the place's name in it. Do not repeat a word of the headline. It must point to ONE place.
NO REPEATS: never reuse the fact or the wording of a clue in RECENTLY USED, and no two of today's clues may lean on the same kind of fact.

RECENTLY USED:
{recent}

Reply with ONE JSON object only: {"s":[{"id":0,"level":"easy|medium|hard","current_pct":40,"hint":"the clue to print (the current one if it fits)","alt":"a second, different clue for the same level","pct":40}]}

Stories:
"""


def tune_clues(call_pick, model, day):
    """Set each true story's clue to a measured difficulty: one easy, three medium, one hard. Returns False if the call gave nothing usable."""
    reals = [r for r in call_pick if (r.get("hint") or "").strip()]
    calib = clue_calibration()
    if len(reals) < 3 or not calib:
        return False
    mix = CLUE_MIX[:len(reals)] if len(reals) <= len(CLUE_MIX) else CLUE_MIX + ["medium"] * (len(reals) - len(CLUE_MIX))
    mix_txt = ", ".join(f"{mix.count(k)} {k}" for k in ("easy", "medium", "hard") if mix.count(k))
    items = [{"id": i, "h": r.get("h", ""), "place": r.get("place", ""), "current": r.get("hint", "")} for i, r in enumerate(reals)]
    content = (TUNE_PROMPT.replace("{calib}", calib).replace("{n}", str(len(reals))).replace("{mix}", mix_txt)
               .replace("{recent}", "\n".join("- " + h for h in _RECENT_HINTS[:150]) or "(none)") + json.dumps(items, ensure_ascii=False))
    res = call_claude(content, model, max_tokens=8000, fatal=False, keys=["s"], effort="medium" if "opus" in model else None)
    if not res or not res.get("s"):
        print("  clue tuning unavailable", file=sys.stderr)
        return False
    used = []
    for x in res["s"]:
        try:
            r = reals[int(x["id"])]
        except Exception:
            continue
        level = str(x.get("level") or "medium").lower()
        r["_level"] = level if level in CLUE_LEVELS else "medium"
        cur = (r.get("hint") or "").strip()
        chosen = None
        for cand in (x.get("hint"), x.get("alt")):
            cand = (cand or "").strip().rstrip(".,")
            if not cand:
                continue
            fresh_ok = not hint_repeats(cand) and not hint_repeats(cand, used)
            if fresh_ok and (cand == cur or hint_ok(cand, r.get("place", ""), riddle=True)):
                chosen = cand
                break
            if cand != cur:
                print(f"  tuned clue refused (names the place, malformed, or repeats a recent clue): {cand}", file=sys.stderr)
        if chosen and chosen != cur:
            print(f"  clue [{r['_level']}, about {x.get('pct', '?')}%]: {cur}  ->  {chosen}  ({r.get('place')})", file=sys.stderr)
            r["hint"] = chosen
        else:
            print(f"  clue [{r['_level']}, about {x.get('current_pct', x.get('pct', '?'))}%] kept: {cur}  ({r.get('place')})", file=sys.stderr)
            if hint_repeats(cur) or hint_repeats(cur, used):
                print(f"  WARNING: this clue is close to a recent one and no replacement passed: {cur}", file=sys.stderr)
        used.append(r.get("hint", ""))
    return True


EASY_CLUES = 2      # the owner's rule: in each Daily Dig, this many real stories get a slightly better-known clue than usual
EASY_PROMPT = """You tune the clues in "Far-Fetched", a daily game where players deduce where a weird news story happened. Each story below has a clue (an appositive attached right after "in {}"). For THESE stories, write a SLIGHTLY MORE WIDELY KNOWN clue than the current one: something a typical well-read person on any continent has heard of (a world-famous film, sports event, festival, landmark, historical event, product or person tied to the place), still true of the PLACE (never the event), still not giving the answer away.
Rules: usually at most 6 words, up to 14 when needed to point to one place; for an obscure place a direction plus a famous fact about the country is fine ("a town in the south of panda country"); start with "a", "an", "the", "home of", "where" or "host of"; never name the place itself, its country, state or province, or a neighbouring place, and never name something that contains the place's name; do not repeat a word of the headline; keep it a trivia fact, not a bare description. Only slightly easier: a player should still have to think. If you cannot find a better-known TRUE clue, return the current one unchanged.
Reply with ONE JSON object only: {"s":[{"id":0,"hint":"..."}]}

Stories:
"""


_CLUE_TAIL = re.compile(r"[\s,;:+=&\-\u2013]+$")
_CLUE_DANGLE = {"a", "an", "the", "and", "or", "of", "to", "by", "in", "on", "at", "for", "with", "that", "about", "between", "from", "as", "is", "was", "were", "are", "near", "than"}
def clean_clue(c, n=80):
    """The clue is shown to the player after the reveal, so it must never end mid-word or mid-phrase: a long one is cut at its last
    ';', ',' (not the one inside 3,000), ' = ' or ' + ', else at a word, then any dangling 'and/of/the...' is dropped."""
    c = " ".join((c or "").split())
    if len(c) <= n:
        return c
    cut = c[:n]
    def brk(x):
        i = cut.rfind(x)
        while x == "," and i > 0 and i + 1 < len(cut) and cut[i - 1].isdigit() and cut[i + 1].isdigit():
            i = cut.rfind(x, 0, i)
        return i
    best = max(brk(x) for x in (";", ",", " = ", " + "))
    cut = cut[:best] if best >= 20 else cut[:cut.rfind(" ")]
    cut = _CLUE_TAIL.sub("", cut)
    while True:
        w = cut.rsplit(" ", 1)
        if len(w) == 2 and w[1].lower().strip(".,;:'\"") in _CLUE_DANGLE:
            cut = _CLUE_TAIL.sub("", w[0])
        else:
            break
    return cut

def ease_clues(call_pick, model, n=EASY_CLUES):
    """Make `n` of the real picks easier: the ones whose clues are weakest get a better-known clue (the player base is worldwide)."""
    reals = [r for r in call_pick if r.get("real", True) and (r.get("hint") or "").strip()]
    if len(reals) < n:
        return
    chosen = sorted(reals, key=lambda r: (eff_strength(r), map_score(r)))[:n]
    items = [{"id": i, "h": r.get("h", ""), "place": r.get("place", ""), "current": r.get("hint", "")} for i, r in enumerate(chosen)]
    res = call_claude(EASY_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=3000, fatal=False, keys=["s"])
    if not res or "s" not in res:
        print("  easier-clue pass unavailable; clues stay as they are", file=sys.stderr)
        return
    for x in res["s"]:
        try:
            r = chosen[int(x["id"])]
        except Exception:
            continue
        new = (x.get("hint") or "").strip().rstrip(".,")
        place = (r.get("place") or "").split(",")[0].strip().lower()
        if new and new != r.get("hint") and fake_hint_ok(new) and place not in new.lower():
            print(f"  easier clue: {r.get('hint')!r} -> {new!r}  ({r.get('place')})", file=sys.stderr)
            r["hint"] = new


def one_per_country(call_pick, wider):
    """The owner's rule: one story per country in a paper. Swap each repeat (weakest first, never an owner-banked 'priority' story) for the best story
    from a country the paper doesn't have yet, searching `wider` (the whole pool, older banked stories included). Edits call_pick in place."""
    wider = sorted({id(q): q for q in wider}.values(), key=merit, reverse=True)
    for _ in range(len(call_pick)):
        dup = None
        for q in sorted(call_pick, key=merit):
            c_ = ccode(q)
            if c_ != "?" and c_ in {ccode(x) for x in call_pick if x is not q} and not q.get("priority"):
                dup = q
                break
        if dup is None:
            return
        have = {ccode(x) for x in call_pick}
        repl = next((q for q in wider if q not in call_pick and ccode(q) not in have and ccode(q) != "?" and (q.get("hint") or eff_strength(q) >= 2)), None)
        if repl is None:
            print(f"  WARNING: no story from a new country to replace {dup.get('h','')[:50]} ({ccode(dup)}); keeping the repeat", file=sys.stderr)
            return
        print(f"  one story per country: {dup.get('h','')[:50]} ({ccode(dup)}) -> {repl.get('h','')[:50]} ({ccode(repl)})", file=sys.stderr)
        call_pick[call_pick.index(dup)] = repl


# ---------------------------------------------------------------- main
def place_fakes(call, rng):
    """Where the fakes sit decides how many Real-or-Fake calls stay open. Once both fakes are found, every story after them
    is obviously true and the question is pointless, so the second fake always sits late (slot 6 or 7), the first in the
    middle (slot 2 to 4), never first and never next to each other. The best true story keeps slot 1."""
    fakes = [x for x in call if not x.get("real")]
    reals = [x for x in call if x.get("real")]
    n = len(call)
    if len(fakes) != 2 or n != 7 or len(reals) != 5:
        return call                                   # other shapes keep the old shuffle (+ best story first)
    first, second = rng.choice([1, 2, 3]), rng.choice([5, 6])        # zero-based: slots 2-4 and slots 6-7
    out, ri = [], 0
    for i in range(n):
        if i == first:
            out.append(fakes[0])
        elif i == second:
            out.append(fakes[1])
        else:
            out.append(reals[ri]); ri += 1
    return out


UNLIMITED_EXTRAS_MAX = 6        # stories added to Unlimited per night from the screening runners-up
UNLIMITED_EXTRAS_POOL = 14      # runners-up shown to the cheap model
UNLIMITED_PROMPT_CUT = re.compile(r'^   - "(h2|ans|alt)":.*\n', re.M)


def unlimited_extras(day, used, prior, model):
    """Stories for Unlimited only. The shortlist screening scored just below the Daily Dig candidates never reach the editor, so they are
    lost every night. One cheap-model call (a fraction of a cent) turns the best of them into playable stories. Anything the cheap
    model rates 4-5 is skipped here: those may still be good enough for a Daily Dig and come round again in later feeds."""
    pool = [c for c in RUNNERS_UP if c.get("link") and c["link"] not in used][:UNLIMITED_EXTRAS_POOL]
    if len(pool) < 4:
        return []
    head = PROMPT.split('\n2) "fake"')[0]
    head = UNLIMITED_PROMPT_CUT.sub("", head)
    head = re.sub(r"pick 16 of the best stories for the game, best first\. You MUST return at least 12, never fewer\.",
                  "pick the 8 best stories that work as playable stories, best first, and return as many as you can: be generous, a story only needs a clear place and accurate facts.", head, count=1)
    if "pick the 8 best stories" not in head:
        return []                                              # the editor prompt changed shape: do nothing rather than guess
    tail = '\n\nOutput format:\n{"real":[{"id":0,"h":"...","place":"...","geocode":"...","lat":0,"lng":0,"country":"...","cc":"..","hint":"...","clue":"...","mappable":0,"unbelievable":1}]}\n\nCandidates:\n'
    payload = [{"id": i, "title": c["title"], "summary": (c.get("summary") or "")[:400], "source": c.get("source", ""), "published": c.get("published", "")}
               for i, c in enumerate(pool)]
    res = call_claude(styled(head + tail, "Candidates:") + json.dumps(payload, ensure_ascii=False), model, max_tokens=16000, fatal=False, keys=["real"])
    out = []
    why = {"returned": len((res or {}).get("real", [])), "strong": 0, "unmappable": 0, "invalid": 0, "hint_rewritten": 0, "seen": 0, "no_geocode": 0, "far": 0}     # why a runner-up was not kept, for the log
    for r in (res or {}).get("real", []):
        try:
            c = pool[int(r["id"])]
        except Exception:
            continue
        r["src"], r["published"] = c["link"], c.get("published", "")
        if not r.get("cc") and c.get("cc") and c["cc"] != "?":
            r["cc"] = c["cc"]
        try:
            # strong stories are kept too: the bank refill already took the ones the Daily Dig can use, and a good story left over is better in Unlimited than lost
            if int(r.get("mappable", 2)) < 2:
                why["unmappable"] += 1
                continue                                       # unmappable ones are no use
        except Exception:
            continue
        if valid_real(r):
            why["invalid"] += 1
            continue
        if not hint_ok(r.get("hint"), r.get("place", "")):
            why["hint_rewritten"] += 1
            r["hint"] = ""                                     # the hint writer writes a new one below instead of losing the story
        if seen_before(r, prior):
            why["seen"] += 1
            continue
        g = geocode(r.get("geocode") or r.get("place", ""))
        if not g:
            why["no_geocode"] += 1
            continue
        try:
            if km(g[0], g[1], float(r["lat"]), float(r["lng"])) >= 400:
                why["far"] += 1
                continue                                       # the model and the geocoder disagree: a same-name town elsewhere
        except Exception:
            pass
        r["lat"], r["lng"] = g
        out.append(r)
        if len(out) >= UNLIMITED_EXTRAS_MAX:
            break
    for r in out:
        r.setdefault("_text", "")
    out = ensure_hints(out, os.environ.get("FF_MODEL", "claude-sonnet-5-6"))
    match_clues(out, os.environ.get("FF_MODEL", "claude-sonnet-5-6"))
    print(f"  Unlimited extras: {len(out)} stories from {len(pool)} runners-up (not kept: {', '.join(f'{k} {v}' for k, v in why.items() if v)})", file=sys.stderr)
    return out


MATCH_PROMPT = """You write the one-line explanation shown to players of "Far-Fetched", a daily map game, AFTER they have pinned a true weird-news story. Each item has a headline (the place hidden as {}), the true place, and the "hint" the player was given. Say how THAT hint leads to the place, so a player who missed it thinks "of course".

Rules:
- Explain this hint and nothing else. Never mention a film, food, person, landmark or fact that the hint does not refer to. You may add at most one detail from the headline that also points to the place.
- If the hint is a riddle, name what it describes: "home city of the band behind Dancing Queen" -> "ABBA = Stockholm, Sweden".
- If the hint already names the famous thing, repeat it: "a southwestern city in the land of Cappadocia's hot-air balloons" -> "Cappadocia's balloons = Turkey".
- Say only what you are certain is true. End on the place, or on the country or region the hint points to. Usually the form is "clue = place".
- At most 80 characters, plain words, no {} and no full stop.

Reply with ONE JSON object only: {"c":[{"id":0,"clue":"..."}]}

Items:
"""


def match_clues(stories, model):
    """The last word on "clue", the explanation shown after the answer. The first editor writes it next to the hint, but the hint writer, the blind test,
    the tuning and the final desk can all replace the hint later, which left explanations about a hint nobody saw. So it is written again here, from the
    finished hint. A story the writer gives nothing usable for shows the hint itself, which is always true. Never stops the build."""
    work = [r for r in stories if (r.get("hint") or "").strip()]
    if not work:
        return
    got = {}
    try:
        with optional_step("matching explanations"):
            items = [{"id": i, "h": r.get("h", ""), "place": r.get("place", ""), "hint": cut_hint(r["hint"])} for i, r in enumerate(work)]
            res = call_claude(MATCH_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=4000, fatal=False, keys=["c"])
            for x in (res or {}).get("c", []):
                try:
                    i, c = int(x["id"]), " ".join(str(x.get("clue") or "").split()).rstrip(".")
                except Exception:
                    continue
                if 0 <= i < len(work) and 0 < len(c) <= 80 and "{}" not in c:
                    got[i] = c
    except (Exception, SystemExit) as e:
        print(f"  explanations: writer failed ({e})", file=sys.stderr)
    for i, r in enumerate(work):
        hint = cut_hint(r["hint"])
        r["clue"] = got.get(i) or hint[:1].upper() + hint[1:]
    print(f"  explanations matched to their clues: {len(got)}/{len(work)} written" + ("" if len(got) == len(work) else "; the rest repeat the clue"), file=sys.stderr)


def give_hints(stories, model, tries=2):
    """Write a clue, in place, for every story that has none. Nothing is dropped: one that still has none is tried again on the next build,
    and the game does not deal it until then. Never stops the build."""
    miss = [r for r in stories if not (r.get("hint") or "").strip()]
    if not miss:
        return
    work = [dict(r) for r in miss]                       # the hint writer adds its own scores to a story: keep those out of the saved files
    try:
        for _ in range(tries):
            todo = [w for w in work if not (w.get("hint") or "").strip()]
            if not todo:
                break
            with optional_step("missing clues"):
                sharpen(todo, model, {})
    except (Exception, SystemExit) as e:
        print(f"  missing clues: hint writer failed ({e})", file=sys.stderr)
    done = [w for w in work if (w.get("hint") or "").strip()]
    match_clues(done, model)
    for r, w in zip(miss, work):
        if (w.get("hint") or "").strip():
            r["hint"], r["clue"] = cut_hint(w["hint"]), clean_clue(w.get("clue") or "")
    left = [r.get("h", "")[:60] for r in miss if not (r.get("hint") or "").strip()]
    print(f"  missing clues: {len(miss) - len(left)}/{len(miss)} written" + (f"; still none for {left}" if left else ""), file=sys.stderr)


def ensure_hints(stories, model, tries=3):
    """A story is never thrown away for a poor hint: the hint writer simply writes a new one. Stories still without a usable hint after a few tries are dropped."""
    for _ in range(tries):
        miss = [r_ for r_ in stories if not (r_.get("hint") or "").strip()]
        if not miss:
            break
        try:
            sharpen(miss, model, {r_.get("src"): r_.get("_text", "") for r_ in miss})
        except Exception as e:
            print(f"  hint writer failed ({e})", file=sys.stderr)
            break
    keep = [r_ for r_ in stories if (r_.get("hint") or "").strip()]
    if len(keep) < len(stories):
        print(f"  {len(stories) - len(keep)} stories dropped: no usable hint after {tries} tries", file=sys.stderr)
    return keep


BANK_FLOOR = 20          # the nightly refill never lets the bank end a night below this, or below its size when the night began
REFILL_MAX = 8           # most stories one night's refill may add
REFILL_POOL = 40         # best unused candidates shown to the editor for the refill


def refill_bank(need, pool, used, prior, model):
    """Top the bank back up with the best stories the night found but did not print. Screening reads ~8,000 stories and the editor sees the best 50, but only a handful
    survive the checks, so the leftovers (the shortlist stories the editor did not pick, then the next-best runners-up) are the supply. One editor-quality call turns
    them into bankable stories; each then goes through the same checks as a printed story. Returns the new bank entries (never more than `need`)."""
    pool = [c for c in pool if c.get("link") and c["link"] not in used][:REFILL_POOL]
    if need <= 0 or len(pool) < 4:
        return []
    head = PROMPT.split('\n2) "fake"')[0]
    head = UNLIMITED_PROMPT_CUT.sub("", head)
    head = re.sub(r"pick 16 of the best stories for the game, best first\. You MUST return at least 12, never fewer\.",
                  f"pick the {need + 4} best stories for the game, best first, and return as many as you can that work: be generous, a story only needs a clear place, accurate facts and a punchline. Skip only those whose place or facts are unclear, and any story that only breaks a mild category record.", head, count=1)
    if "return as many as you can" not in head:
        return []                                              # the editor prompt changed shape: do nothing rather than guess
    tail = '\n\nOutput format:\n{"real":[{"id":0,"h":"...","place":"...","geocode":"...","lat":0,"lng":0,"country":"...","cc":"..","hint":"...","clue":"...","mappable":0,"unbelievable":1}]}\n\nCandidates:\n'
    payload = []
    for i, c in enumerate(pool):
        p_ = {"id": i, "title": c["title"], "summary": (c.get("summary") or "")[:500], "source": c.get("source", ""), "published": c.get("published", "")}
        if c.get("text"):
            p_["text"] = c["text"][:1500]
        payload.append(p_)
    res = call_claude(styled(TASTE + "\n\n" + head + tail, "Candidates:") + json.dumps(payload, ensure_ascii=False), model, max_tokens=16000, fatal=False, keys=["real"])
    out = []
    why = {"returned": len((res or {}).get("real", [])), "dull": 0, "unmappable": 0, "invalid": 0, "hint_rewritten": 0, "seen": 0, "no_geocode": 0, "far": 0}
    for r_ in (res or {}).get("real", []):
        try:
            c = pool[int(r_["id"])]
        except Exception:
            continue
        r_["src"], r_["published"] = c["link"], c.get("published", "")
        r_["_title"], r_["_summary"], r_["_text"] = c.get("title", ""), c.get("summary", ""), c.get("text", "")
        if not r_.get("cc") and c.get("cc") and c["cc"] != "?":
            r_["cc"] = c["cc"]
        try:
            if int(r_.get("unbelievable", 3) or 3) < 3:
                why["dull"] += 1
                continue                                       # not good enough for a future Daily Dig
            if int(r_.get("mappable", 2)) < 2:
                why["unmappable"] += 1
                continue
        except Exception:
            continue
        if valid_real(r_):
            why["invalid"] += 1
            continue
        if not hint_ok(r_.get("hint"), r_.get("place", "")):
            why["hint_rewritten"] += 1
            r_["hint"] = ""                                    # a poor hint is no reason to lose a good story: the hint writer writes a new one below
        if seen_before(r_, prior):
            why["seen"] += 1
            continue
        g = geocode(r_.get("geocode") or r_.get("place", ""))
        if not g:
            why["no_geocode"] += 1
            continue
        try:
            if km(g[0], g[1], float(r_["lat"]), float(r_["lng"])) >= 400:
                why["far"] += 1
                continue
        except Exception:
            pass
        r_["lat"], r_["lng"] = g
        out.append(r_)
    out = fact_check(out, model)
    out = ensure_hints(out, model)
    try:
        verify_hints(out, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"), model)      # the same blind test the printed stories get
    except Exception as e:
        print(f"  refill hint test skipped ({e})", file=sys.stderr)
    out = out[:need]
    match_clues(out, model)
    print(f"  bank refill: {len(out)} stories added from {len(pool)} leftover candidates, needed {need} (not kept: {', '.join(f'{k} {v}' for k, v in why.items() if v)})", file=sys.stderr)
    return out


UNLIMITED_REAL_RESERVE = 60      # real stories kept in the bank for future Daily Digs; strong ones beyond that go to Unlimited instead
UNLIMITED_MIN_FAKE_TASTE = 5     # the taste judge's 1-10 score a spilled fake needs to join Unlimited


def spill_for_unlimited(keep_real, keep_fake, old_bank_fakes, oldest, day):
    """Stories and fakes the bank has no room for (or that aged out of it) are not thrown away if they were rated well:
    they join the Unlimited archive. This only re-uses ratings the run already paid for: no extra Claude calls.
    Returns (spill_real, spill_fake); the caller removes spill_real from the bank so a story never sits in both places."""
    try:
        yesterday2 = (dt.date.fromisoformat(day) - dt.timedelta(days=2)).isoformat()   # dated so Unlimited can use it right away
    except Exception:
        return [], []
    def stamp(x):
        return min(str(x.get("banked") or yesterday2), yesterday2)
    ranked = sorted([r for r in keep_real if not r.get("hold") and not r.get("blank_only") and not r.get("_desk_reject")], key=merit, reverse=True)
    spill_real = []
    for r in ranked[UNLIMITED_REAL_RESERVE:]:
        try:
            strong = int(r.get("unbelievable", 0) or 0) >= 4
        except Exception:
            strong = False
        if strong and (r.get("hint") or "").strip() and not valid_real(r) and r.get("src"):
            spill_real.append(dict(r, _day=stamp(r)))
    spill_fake, seen = [], set()
    for f in list(keep_fake[45:]) + [f for f in old_bank_fakes if f.get("banked", "") < oldest]:
        if f.get("hand") or f.get("_desk_reject") or not valid_fake(f) or f["h"] in seen:
            continue
        try:
            taste = float(f.get("taste") or 0)
        except Exception:
            taste = 0
        if taste >= UNLIMITED_MIN_FAKE_TASTE:
            seen.add(f["h"])
            spill_fake.append({"real": False, "h": f["h"], "tell": f.get("tell", ""), "day": stamp(f)})
    return spill_real, spill_fake


TEST_PROMPT = """You are a sharp, well-read player of "Far-Fetched", a daily game. Each headline below is either a true weird-news story or an invented one; the place it happened is hidden as {}. An invented one always contains ONE detail that general knowledge proves cannot be true.

For each headline decide: "R" (really happened) or "F" (invented), and how sure you are from 1 (a coin toss) to 5 (certain). Judge each on its own; do not assume any fixed number of fakes.

Reply with ONE JSON object only: {"g":[[index,"R" or "F",confidence],...]} covering every index.

Headlines:
"""
TEST_ALTERNATES = 3


def test_player(day, call_real, fakes, model):
    """A cheap model plays the finished Daily Dig before it prints. A printed fake that it confidently calls REAL is too well hidden to be
    fair, so the best spare fake that it did catch takes its place (fakes is reordered in place). The result is logged and kept in
    data/paper_tests.json, to compare later with how real players scored. A machine is only a rough stand-in for players."""
    spare = fakes[N_CALL_FAKE:N_CALL_FAKE + TEST_ALTERNATES]
    items = [("real", r) for r in call_real] + [("fake", f) for f in fakes[:N_CALL_FAKE]] + [("spare", f) for f in spare]
    if not call_real or len(fakes) < N_CALL_FAKE:
        return None
    order = list(range(len(items)))
    random.Random("test-" + day).shuffle(order)
    res = call_claude(TEST_PROMPT + json.dumps([{"i": k, "h": items[j][1].get("h", "")} for k, j in enumerate(order)], ensure_ascii=False),
                      model, max_tokens=6000, fatal=False, keys=["g"])
    got = {}
    for g in (res or {}).get("g", []):
        try:
            got[order[int(g[0])]] = (str(g[1]).strip().upper()[:1], max(1, min(5, int(g[2]))))
        except Exception:
            continue
    if len(got) < len(items):
        print("  test player unavailable; the paper prints untested", file=sys.stderr)
        return None
    nr = len(call_real)
    right_real = sum(1 for j in range(nr) if got[j][0] == "R")
    fake_idx = list(range(nr, nr + N_CALL_FAKE))
    caught = [j for j in fake_idx if got[j][0] == "F"]
    hidden = [j for j in fake_idx if got[j][0] == "R" and got[j][1] >= 4]
    swaps = []
    good_spares = sorted((j for j in range(nr + N_CALL_FAKE, len(items)) if got[j][0] == "F" and got[j][1] <= 4), key=lambda j: -got[j][1])
    for j in hidden:
        if not good_spares:
            break
        k = good_spares.pop(0)
        a, b = j - nr, k - nr                      # positions in fakes
        print(f"  test player: fake too well hidden, swapped out: {fakes[a].get('h')}  ->  {fakes[b].get('h')}", file=sys.stderr)
        swaps.append(fakes[a].get("h", ""))
        fakes[a], fakes[b] = fakes[b], fakes[a]
        fakes[b]["obvious"] = 1                  # back to the bank marked as very hard to spot, so it ranks low next time
        caught.append(j)
    score = right_real + len(set(caught))
    total = nr + N_CALL_FAKE
    sure = sum(got[j][1] for j in range(total)) / total
    verdict = "too easy" if score == total and sure >= 4.5 else "too hard" if score <= total - 3 else "about right"
    print(f"  test player: {score}/{total} right ({right_real}/{nr} true stories trusted, {len(set(caught))}/{N_CALL_FAKE} fakes caught), average confidence {sure:.1f}: {verdict}", file=sys.stderr)
    for j in range(nr):
        if got[j] == ("F", 5):
            print(f"    a true story it was certain was fake: {call_real[j].get('h')}", file=sys.stderr)
    try:
        path = os.path.join(DATA, "paper_tests.json")
        log = json.load(open(path)) if os.path.exists(path) else {}
        log[day] = {"score": score, "of": total, "confidence": round(sure, 1), "verdict": verdict, "swapped": swaps}
        log = {k: log[k] for k in sorted(log)[-120:]}
        json.dump(log, open(path, "w"), indent=1)
    except Exception:
        pass
    return verdict


SOCIAL_PROMPT = """You write the daily social post for "Far-Fetched" (farfetchedgame.com), a free daily game: 7 weird news headlines, 5 real and 2 fake; players catch the fakes and pin the real ones on a map.

Below is a paper that has already finished, so nothing here is a spoiler. Pick the ONE true story and the ONE fake that would make strangers stop scrolling, and write the post. Plain words, no hype, no emojis except where asked, never invent facts.

Reply with ONE JSON object only: {"s":[{"real_h":"the true headline, with its place filled in","fake_h":"the fake headline, with the place replaced by a plausible vague phrase such as 'a seaside town'","fake_why":"why it is fake, at most 12 words","hook":"on-screen opening line for a short video, at most 7 words","caption":"caption for Reels/TikTok/Shorts, 2 short sentences ending with: Play free at farfetchedgame.com (link in bio)","hashtags":"8 hashtags separated by spaces","reddit_title":"a neutral title for a Reddit post that poses the true headline as real-or-fake, no site name"}]}

The finished paper:
"""


def social_kit(day, model):
    """Post text for the owner to use on the day BEFORE `day` (the day this build runs, US Eastern). It is made from the paper of the day
    before that, which has finished, so it gives nothing away. Written to data/social/<post-day>.txt and data/social/latest.txt."""
    d = dt.date.fromisoformat(day)
    post_day, src_day = (d - dt.timedelta(days=1)).isoformat(), (d - dt.timedelta(days=2)).isoformat()
    out_dir = os.path.join(DATA, "social")
    out = os.path.join(out_dir, post_day + ".txt")
    src = os.path.join(DATA, src_day + ".json")
    if os.path.exists(out) or not os.path.exists(src):
        return
    call = json.load(open(src, encoding="utf8")).get("call", [])
    items = [{"real": bool(x.get("real")), "h": x.get("h", ""), "place": x.get("place", ""), "tell": x.get("tell", "")} for x in call]
    res = call_claude(SOCIAL_PROMPT + json.dumps(items, ensure_ascii=False), model, max_tokens=4000, fatal=False, keys=["s"])
    k = ((res or {}).get("s") or [None])[0]
    if not isinstance(k, dict) or not k.get("real_h") or not k.get("fake_h"):
        print("  social kit: no usable answer", file=sys.stderr)
        return
    g = lambda key: " ".join(str(k.get(key) or "").split())
    text = (f"FAR-FETCHED SOCIAL KIT - post on {post_day}\n(headlines from the {src_day} paper, which has finished: no spoilers)\n\n"
            f"VIDEO\n  Opening line:  {g('hook')}\n  Headline 1:    {g('real_h')}\n  Reveal:        REAL\n"
            f"  Headline 2:    {g('fake_h')}\n  Reveal:        FAKE - {g('fake_why')}\n  End card:      7 weird headlines a day. 5 real, 2 fake. farfetchedgame.com\n\n"
            f"CAPTION (Reels, TikTok, Shorts)\n  {g('caption')}\n  {g('hashtags')}\n\n"
            f"REDDIT TITLE (check each subreddit's rules on self-promotion first)\n  {g('reddit_title')}\n")
    os.makedirs(out_dir, exist_ok=True)
    for name in (post_day + ".txt", "latest.txt"):
        with open(os.path.join(out_dir, name), "w", encoding="utf8") as f:
            f.write(text)
    print(f"  social kit written for {post_day}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="UTC date to build (default today)")
    ap.add_argument("--picks", help="use this JSON (Claude-format output plus candidate fields) instead of calling Claude")
    ap.add_argument("--no-geocode", action="store_true")
    args = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc)
    # Editions are US Eastern days and come out at midnight Eastern. The evening run (about 9 pm Eastern)
    # prints tomorrow's paper ahead of time; a run earlier in the day rebuilds today's.
    try:
        from zoneinfo import ZoneInfo
        et_now = now.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        et_now = now - dt.timedelta(hours=5)
    day = args.date or (et_now + dt.timedelta(hours=4)).date().isoformat()
    os.makedirs(DATA, exist_ok=True)
    hist_path = os.path.join(DATA, "history.json")
    history = json.load(open(hist_path)) if os.path.exists(hist_path) else {}
    # links from earlier days are "used"; today's own entry doesn't count, so a re-run rebuilds today's set
    used = {link for d, links in history.items() if d != day for link in links}

    model = os.environ.get("FF_MODEL", "claude-sonnet-5-6")
    _RECENT_HINTS[:] = recent_hints(day)
    picks, cands = {}, []
    if args.picks:
        picks = json.load(open(args.picks))
        cands = picks.get("candidates", [])
    else:
        print("Fetching feeds…", file=sys.stderr)
        cands = gather(now, used)
        if len(cands) < 40:                      # thin stretch: widen the window before giving up
            print(f"  only {len(cands)} candidates; widening to 60 days", file=sys.stderr)
            cands = gather(now, used, max_age=60)
        print(f"{len(cands)} fresh candidates", file=sys.stderr)
        if len(cands) >= 8:
            random.Random(day).shuffle(cands)    # tie-break order only; screening decides what goes on
            cands = screen(cands, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"))
            add_text(cands)
            try:
                picks = ask_claude(cands, model, avoid=recent_headlines(day), strong=editor_model(model)) or {}
            except SystemExit as e:
                if os.environ.get("FF_ALLOW_BANK_ONLY") != "1" and not month_exhausted():
                    # fail loudly: the run goes red (GitHub emails the owner) and the next scheduled attempt tries again.
                    # Only the last attempts of the night may print a paper from the bank alone.
                    print(f"ERROR: the editor call failed ({e}); not printing a bank-only paper yet. A later attempt will retry.", file=sys.stderr)
                    sys.exit(1)
                print(f"  editor call failed ({e}); relying on the bank (last attempt of the night)", file=sys.stderr)
                picks = {}
        else:
            print("  too few fresh stories to ask the editor; relying on the bank", file=sys.stderr)

    fresh, src_text = [], {}
    for r in picks.get("real", []):
        c = cands[r["id"]] if isinstance(r.get("id"), int) and r["id"] < len(cands) else r
        r["src"] = r.get("src") or c.get("link", "")
        r["published"] = r.get("published") or c.get("published", "")
        r["_title"], r["_summary"], r["_text"] = c.get("title", ""), c.get("summary", ""), c.get("text", "")
        if not r.get("cc") and c.get("cc") and c.get("cc") != "?":
            r["cc"] = c["cc"]
        why = valid_real(r)
        if why:
            print(f"  drop real ({why}): {r.get('h')}", file=sys.stderr)
            continue
        fresh.append(r)
    if fresh and not args.picks:
        fresh = fact_check(fresh, model)
    for r in fresh:
        if not args.no_geocode and r.get("geocode"):
            g = geocode(r["geocode"])
            if g and km(g[0], g[1], float(r["lat"]), float(r["lng"])) < 400:
                r["lat"], r["lng"] = g
            elif g:
                print(f"  geocoder disagrees for {r['place']} (likely a same-name town elsewhere); keeping the editor's coordinates", file=sys.stderr)
        r["banked"], r["rules"] = day, RULES
        src_text[r["src"]] = (r.get("_text") or r.get("_summary") or "")[:1500]   # kept for the headline sharpening pass
        for k in ("_title", "_summary", "_text"):
            r.pop(k, None)
    fresh_fakes = []
    recent_pf = recent_fake_headlines(30, skip_day=day)
    for f in picks.get("fake", []):
        if not valid_fake(f):
            print(f"  drop fake (tell too obvious): {f.get('h')}", file=sys.stderr)
        elif repeats_recent_fake(f.get("h", ""), recent_pf):
            print(f"  drop fake (repeats a recent fake's premise): {f.get('h')}", file=sys.stderr)
        else:
            fresh_fakes.append(f)
    if not args.picks:
        try:
            print(f"  clue stats: {refresh_clue_stats(day)} recent clues measured", file=sys.stderr)
        except Exception as e:
            print(f"  clue stats not refreshed ({e})", file=sys.stderr)
        try:
            print(f"  fake stats: {refresh_fake_stats(day)} recent fakes measured", file=sys.stderr)
        except Exception as e:
            print(f"  fake stats not refreshed ({e})", file=sys.stderr)
        extra_fakes = write_fakes(fresh, editor_model(model), day, fallback=model)
        print(f"  dedicated fake writer: {len(extra_fakes)} more fakes", file=sys.stderr)
        fresh_fakes += extra_fakes
        n_before = len(fresh_fakes)
        with optional_step("fake check"):
            fresh_fakes = check_fakes(fresh_fakes, model)
        print(f"  fake check: {len(fresh_fakes)} of {n_before} new fakes passed", file=sys.stderr)
        for r_ in fresh:
            r_["_judge_text"] = (src_text.get(r_["src"]) or "")
        scored = taste_judge(fresh, fresh_fakes, model)
        print(f"  taste judge scored {scored} items", file=sys.stderr)
        for r_ in fresh:
            r_.pop("_judge_text", None)
    for f in fresh_fakes:
        f["banked"], f["rules"] = day, RULES

    # The bank: good stories (and fakes) from earlier runs that were never used.
    bank_path = os.path.join(DATA, "bank.json")
    bank = json.load(open(bank_path)) if os.path.exists(bank_path) else {}
    oldest = (dt.date.fromisoformat(day) - dt.timedelta(days=BANK_DAYS)).isoformat()
    real_oldest = (dt.date.fromisoformat(day) - dt.timedelta(days=DAILY_BANK_DAYS)).isoformat()   # banked real stories do not expire from the Daily Dig
    fresh_src = {r["src"] for r in fresh}
    held = [r for r in bank.get("real", []) if r.get("hold")]     # banked on request but not for automatic use (injury / violence): kept, never picked
    bank_real = [r for r in bank.get("real", []) if not r.get("hold") and not r.get("blank_only") and r.get("rules", 1) >= RULES and r.get("banked", "") >= real_oldest and r.get("banked") != day
                 and r.get("src") not in used and r.get("src") not in fresh_src and not valid_real(r)]
    keep_from = (dt.date.fromisoformat(day) - dt.timedelta(days=BANK_KEEP)).isoformat()
    bank_blank = [r for r in bank.get("real", []) if r.get("blank_only") and r.get("h2") and r.get("rules", 1) >= RULES and r.get("banked", "") >= keep_from
                  and r.get("src") not in used]
    bank_old = [r for r in bank.get("real", []) if not r.get("hold") and not r.get("blank_only") and r.get("rules", 1) >= RULES and keep_from <= r.get("banked", "") < real_oldest
                and r.get("src") not in used and r.get("src") not in fresh_src and r.get("h2")]
    bank_fake = [f for f in bank.get("fake", []) if f.get("rules", 1) >= RULES and (f.get("banked", "") >= oldest or f.get("hand")) and f.get("banked") != day and valid_fake(f)]   # hand-written fakes never expire
    recent_f = recent_fake_headlines(30, skip_day=day)
    for f in list(bank_fake):
        if repeats_recent_fake(f["h"], recent_f):
            print(f"  drop banked fake (repeats a fake from the last month): {f['h']}", file=sys.stderr)
            bank_fake.remove(f)
    prior = prior_stories(day)
    for lst, name in ((fresh, "fresh"), (bank_real, "banked"), (bank_old, "older banked")):
        dup = [r for r in lst if not r.get("allow_repeat") and seen_before(r, prior)]   # owner-banked stories flagged allow_repeat may run again (e.g. a Fill the Blank story now wanted for the Daily Dig)
        for r in dup:
            print(f"  drop real (already shown on an earlier day): {r.get('h')}", file=sys.stderr)
            lst.remove(r)
    stock_all, stock = load_stock(day, used, prior)
    print(f"  stock: {len(stock['pol'])} politics, {len(stock['polfake'])} politics fakes, {len(stock['blank'])} Fill the Blank", file=sys.stderr)
    for r in fresh:
        r["_fresh"] = 1
    reals = fresh + bank_real
    fakes = fresh_fakes + bank_fake
    if not args.picks:
        unjudged = [r for r in bank_real if not r.get("taste") and not r.get("priority")]
        if unjudged:                       # every story competes on the same scale: a banked story with no score used to outrank a judged fresh one
            n_j = taste_judge(unjudged, [], model)
            print(f"  taste judge scored {n_j} banked stories that had no score", file=sys.stderr)
    print(f"  {len(fresh)} fresh real stories + {len(bank_real)} from the bank; {len(fresh_fakes)} fresh fakes + {len(bank_fake)} banked", file=sys.stderr)
    # A thin day must still print a full Daily Dig: top up with older banked stories, then recent stock stories, mappable ones only
    if len([r for r in reals if fit_to_map(r)]) < N_CALL_REAL + 3:
        extra = sorted([r for r in bank_old + stock["blank"] if r not in reals and fit_to_map(r) and not valid_real(r)], key=merit, reverse=True)
        if extra:
            print(f"  thin day: {len(extra)} mappable stories available from the older bank and the stock to top up", file=sys.stderr)
        reals = reals + extra
    if len(fakes) < N_CALL_FAKE:
        fakes = fakes + [f for f in bank.get("fake", []) if f.get("rules", 1) >= RULES and f.get("banked") != day and valid_fake(f) and f not in fakes]
    if len(reals) < N_CALL_REAL or len(fakes) < N_CALL_FAKE:
        # fail loudly: the run goes red (GitHub emails the owner) and the next scheduled attempt tries again
        print(f"ERROR: only {len(reals)} usable real / {len(fakes)} fake headlines even with the bank and stock; no new paper printed.", file=sys.stderr)
        sys.exit(1)

    # Real or Fake wants stories whose place can be DEDUCED, and a spread of countries and themes.
    # Daily Dig only takes stories a player can sensibly pin: when the pool is deep enough, anything the editor rates as hard to map
    # (or with no usable regional clue at all) stays out; a thin day relaxes this rather than printing a short round.
    # Before choosing: give great stories with a weak headline clue a chance, by rewriting them with a clue from the article
    if not args.picks:
        weak = [r for r in reals if eff_strength(r) < 2 and map_score(r) >= 2]
        weak = sorted(weak, key=lambda r: (merit(r) - 2 * eff_strength(r), r.get("_fresh", 0)), reverse=True)[:15]   # the most surprising first, clue aside
        if weak:
            before = sum(1 for r in reals if eff_strength(r) >= 2 and map_score(r) >= 2)
            sharpen(weak, model, src_text)
            after = sum(1 for r in reals if eff_strength(r) >= 2 and map_score(r) >= 2)
            print(f"  sharpening pass: {len(weak)} weak-clue stories reviewed; strong, pinnable stories {before} -> {after}", file=sys.stderr)
    # Every story needs its trivia clue (hint): write one for any that lacks it, best stories first
    if not args.picks:
        need = sorted([r for r in reals if not r.get("hint")], key=merit, reverse=True)[:24]
        if need:
            sharpen(need, model, src_text)
            print(f"  clue pass: {sum(1 for r in need if r.get('hint'))}/{len(need)} stories without a clue now have one", file=sys.stderr)
    fit = [r for r in reals if fit_to_map(r)]
    dropped_unfit = [r for r in reals if r not in fit]   # not good enough for today's map, but still worth keeping in the bank
    if len(fit) >= N_CALL_REAL + 3:
        print(f"  {len(reals) - len(fit)} stories left out of Real or Fake: hard to pin or no regional clue", file=sys.stderr)
        reals = fit
    else:
        print(f"  only {len(fit)} easily mapped stories; Real or Fake keeps the weaker ones as fillers", file=sys.stderr)
    # The Daily Dig runs only stories that entertain: anything the editor rated mundane (1-2 on "unbelievable") is left
    # to Fill the Blank and the bank, unless the owner banked it by hand or the pool would run too thin without it.
    # Aim as high as the pool allows: only 4-5s when there are enough of them, else 3 and up.
    for need_clue in (True, False):               # clued stories only, unless there aren't enough of them
        for floor in (4, 3):
            lively = [r for r in reals if (int(r.get("unbelievable", 2) or 2) >= floor or r.get("daily_only") or r.get("priority"))
                      and (r.get("hint") or not need_clue)]
            if len(lively) >= N_CALL_REAL + 2:
                break
        if len(lively) >= N_CALL_REAL + 2:
            break
    # Quality gate: the harsh second editor's verdict. Stories it scored under 5 stay out when the pool is deep enough
    # (the owner no longer has to veto dull picks by hand); hand-banked stories are exempt.
    keen = [r for r in reals if r.get("daily_only") or r.get("priority") or float(r.get("taste", 6) or 6) >= TASTE_FLOOR]
    if len(keen) >= N_CALL_REAL + 2:
        print(f"  quality gate: {len(reals) - len(keen)} stories the taste judge scored under {TASTE_FLOOR} left out", file=sys.stderr)
        reals = keen
    pool_all = list(reals)       # everything that fits the map: Fill the Blank and the bank draw on this, not just on the theme-spread list below
    if len(lively) >= N_CALL_REAL + 2:
        print(f"  Daily Dig takes stories rated {floor}+ for unbelievable; {len(reals) - len(lively)} milder ones kept out", file=sys.stderr)
        reals = lively
    else:
        print(f"  only {len(lively)} lively stories; the Daily Dig takes milder ones to fill", file=sys.stderr)
    seen_theme, uniq = set(), []
    for r in sorted(reals, key=lambda r: (not r.get("priority"), -merit(r))):
        th = theme_key(r)
        if th and th in seen_theme and not r.get("priority"):      # hand-picked stories keep their place whatever their theme
            continue
        seen_theme.add(th)
        uniq.append(r)
    if len(uniq) >= N_CALL_REAL:
        reals = uniq
    else:
        reals = uniq + [r for r in reals if r not in uniq]
    # Spread over the world: at most 2 per country and at most half from the English-speaking six.
    # The pool already includes the bank, so banked stories fill gaps before any limit is loosened.
    def pick_call(cap, anglo_cap):
        out, per, ang, cities = [], {}, 0, set()
        for r in reals:
            cc = ccode(r)
            city = (r.get("place") or "").split(",")[0].strip().lower()
            if city and city in cities:      # one story per city, always
                continue
            if cc != "?" and per.get(cc, 0) >= cap:
                continue
            if cc in ANGLO and ang >= anglo_cap:
                continue
            per[cc] = per.get(cc, 0) + 1
            ang += cc in ANGLO
            cities.add(city)
            out.append(r)
            if len(out) == N_CALL_REAL:
                break
        return out, per
    recent = recent_cities(day)
    fresh_city = [r for r in reals if r.get("priority") or not (place_keys(r) & recent)]
    if len(fresh_city) >= N_CALL_REAL + 3:       # a town seen in the last 3 papers waits its turn, unless the pool would run too thin
        print(f"  {len(reals) - len(fresh_city)} stories left out: their town ran in the last 3 papers", file=sys.stderr)
        reals = fresh_city
    if not args.picks:
        with optional_step("lineup"):
            reals = editor_lineup(reals, editor_model(model), src_text)
    reals = sorted(reals, key=lambda r: not r.get("priority"))   # stories hand-picked into the bank ("priority") go first; the country spread still applies
    for cap, anglo_cap in ((1, N_CALL_REAL // 2), (1, N_CALL_REAL), (2, N_CALL_REAL // 2), (2, N_CALL_REAL), (3, N_CALL_REAL), (N_CALL_REAL, N_CALL_REAL)):
        call_pick, per_country = pick_call(cap, anglo_cap)
        if len(call_pick) == N_CALL_REAL:
            break
        print(f"  only {len(call_pick)} stories fit the country spread (max {cap}/country, {anglo_cap} English-speaking); loosening", file=sys.stderr)
    # at least 4 of the 5 true stories need a fair regional clue and a sensible pin: swap weak picks for stronger ones from the pool
    MIN_STRONG = N_CALL_REAL - 1
    clued = lambda r: eff_strength(r) >= 2 or bool(r.get("hint"))          # the trivia hint counts as a clue
    strong_n = lambda lst: sum(1 for r in lst if clued(r) and map_score(r) >= 2)
    if len(call_pick) == N_CALL_REAL and strong_n(call_pick) < MIN_STRONG:
        weak = sorted([r for r in call_pick if not clued(r) or map_score(r) < 2], key=merit)
        for cand in [r for r in reals if r not in call_pick and clued(r) and map_score(r) >= 2]:
            if strong_n(call_pick) >= MIN_STRONG or not weak:
                break
            cc = ccode(cand)
            if cc != "?" and any(ccode(r) == cc for r in call_pick):          # one story per country: the weak pick leaves, but not for a country already in the paper
                continue
            call_pick[call_pick.index(weak.pop(0))] = cand
        per_country = {}
        for r in call_pick:
            per_country[ccode(r)] = per_country.get(ccode(r), 0) + 1
        if strong_n(call_pick) < MIN_STRONG:
            print(f"  WARNING: only {strong_n(call_pick)} of {len(call_pick)} true stories have a fair regional clue and a sensible pin (wanted {MIN_STRONG})", file=sys.stderr)
    # ONE STORY PER COUNTRY (owner's rule). The pick above only loosens this when the pool is short; here every repeat is swapped for the best story
    # from a country the paper doesn't have yet, searching the wider pool (older banked stories included) before settling for a repeat.
    wider = [q for q in (pool_all + reals + bank_old + bank_real + fresh) if fit_to_map(q) and not valid_real(q)]
    one_per_country(call_pick, wider)
    per_country = {}
    for q in call_pick:
        per_country[ccode(q)] = per_country.get(ccode(q), 0) + 1
    if not args.picks:
        sharpen(call_pick, model, src_text)
        for attempt in range(2):                      # every true story needs a hint: ask again for any that came back without one
            missing = [r for r in call_pick if not (r.get("hint") or "").strip()]
            if not missing:
                break
            print(f"  {len(missing)} true stories have no hint; asking again (try {attempt + 1})", file=sys.stderr)
            sharpen(missing, model, src_text)
        still = [r.get("h", "")[:60] for r in call_pick if not (r.get("hint") or "").strip()]
        if still:
            print(f"  WARNING: still no hint for: {still}", file=sys.stderr)
        try:
            verify_hints(call_pick, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"), model)   # a cheap blind test: does each hint point to ONE place? Runs before the tuning, which has the last word on difficulty
        except Exception as e:
            print(f"  hint blind test skipped ({e})", file=sys.stderr)
        tuned = False
        with optional_step("clue tuning"):
            tuned = tune_clues(call_pick, editor_model(model), day)       # one easy, three medium, one hard, judged against measured player results
        if not tuned:
            ease_clues(call_pick, model)          # the older rule: two of the five get a slightly better-known clue
    strong = strong_n(call_pick)
    print(f"  Real or Fake: {strong}/{len(call_pick)} stories with a usable regional clue; countries {per_country}", file=sys.stderr)

    # Fill the Blank: real stories whose answer has a word vector
    # Fill the Blank isn't tied to the news cycle: older banked stories (up to a year) are fair game too.
    blank_src = sorted(pool_all + stock["blank"], key=merit, reverse=True) + sorted(bank_old + bank_blank + [q for q in dropped_unfit if q not in pool_all], key=merit, reverse=True)   # the Blank needs no map pin, so stories that were too hard to pin still count
    blank_src = [r for i, r in enumerate(blank_src) if not any(r is q for q in blank_src[:i])]   # a topped-up story can sit in two lists
    h2words = {w for r in blank_src for w in re.findall(r"[a-z]+", (r.get("h2") or "").lower())}
    vecs = load_vectors(os.environ.get("GLOVE"), [a for r in blank_src for a in (r.get("ans") or [])] + sorted(h2words))
    blank_pool, used_ans = [], []
    for r in blank_src:
        if r in call_pick or not valid_blank(r):
            continue
        a = next((a for a in r["ans"] if a in vecs), None)
        if a is None and vecs:
            continue
        if a:
            words = set(re.findall(r"[a-z]+", r["h2"].lower())) - {"the", "a", "an", "of", "in", "on", "for", "to", "and"}
            leak = next((w for w in words if w in vecs and w != a and cos(vecs[w], vecs[a]) > 0.72), None)
            if leak:                                   # "six of eight [] fail: 'only two potties'" gives the answer away
                print(f"  drop blank (h2 says '{leak}', too close to '{a}'): {r['h2']}", file=sys.stderr)
                continue
            if any(a == u or (u in vecs and cos(vecs[a], vecs[u]) > 0.7) for u in used_ans):
                continue                               # one burglar per day, not burglar, burglar and thief
            used_ans.append(a)
        # keep the hidden word first (it's what the reveal shows); the vector just needs some accepted word
        if a:
            r["vec"] = pack_vec(vecs[a])
        blank_pool.append(r)

    # Blind guessability test: a word that can't be guessed from its headline isn't fun. Easier ones go first.
    if not args.picks and len(blank_pool) > 1:
        cands = [r for r in blank_pool if r not in call_pick][:24]
        found = guess_test(cands, model)
        if found is not None:
            ok = sorted([c for i, c in enumerate(cands) if i in found], key=lambda c: found[cands.index(c)])
            rest = [c for i, c in enumerate(cands) if i not in found]
            print(f"  guessability: {len(ok)} of {len(cands)} hidden words can be guessed from their headline; {len(rest)} are too hard", file=sys.stderr)
            blank_pool = ok + [r for r in blank_pool if r not in cands] + rest      # the too-hard ones only fill if nothing else will

    rng = random.Random("far-fetched-" + day)
    # Fill the Blank only takes what Real or Fake doesn't use, so a story never appears in two modes
    # (on a thin day the round is a little shorter instead).
    call_real = call_pick
    if len([r for r in blank_pool if r not in call_real]) < N_BLANK:
        n_add = top_up_blank(blank_pool, blank_src, call_real, prior, used, vecs, N_BLANK, day)
        print(f"  Fill the Blank was short: loosened the checks and the practice archive, {n_add} more stories", file=sys.stderr)
    new_town = [r for r in blank_pool if r not in call_real and not (place_keys(r) & recent_cities(day)) and not any(place_keys(r) & place_keys(q) for q in call_real)]
    blank = spread_countries(new_town if len(new_town) >= N_BLANK else [r for r in blank_pool if r not in call_real], N_BLANK)      # no town from the Dig or the last 3 papers, unless that leaves too few
    try:
        widen_answers(blank, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"))
    except Exception as e:
        print(f"  answer widening skipped ({e})", file=sys.stderr)
    if len(blank) < N_BLANK:
        print(f"  WARNING: Fill the Blank has only {len(blank)} stories today even after topping up (no sharing with Real or Fake)", file=sys.stderr)

    def with_hint(h, hint):
        """The knowledge clue rides in the headline itself: 'in {}, a capital on an extinct volcano'. Skipped if it would make the headline too long."""
        hint = (hint or "").strip().rstrip(".,")
        if not hint or h.count("{}") != 1 or len(h) + len(hint) + 2 > 150:
            return h
        rest = h[h.index("{}") + 2:]
        return h.replace("{}", "{}, " + hint + ("," if rest.startswith(" ") else ""), 1)       # mid-sentence: the clue sits between commas

    def real_call(r):
        return {"real": True, "h": r["h"], "hint": cut_hint(r.get("hint") or ""), "lat": round(float(r["lat"]), 4), "lng": round(float(r["lng"]), 4),
                "place": r["place"], "src": r["src"], "published": r.get("published") or "", "clue": clean_clue(r.get("clue") or "")}

    def real_blank(r):
        out = {"real": True, "h2": r["h2"], "ans": r["ans"], "alt": r.get("alt") or [], "place": r["place"], "src": r["src"],
               "published": r.get("published") or ""}
        if "vec" in r:
            out["vec"] = r["vec"]
        return out

    real_u = [int(r.get("unbelievable", 3) or 3) for r in call_real] or [3]
    fake_target = min(5.0, sum(real_u) / len(real_u) + 0.5)        # fakes sound a notch more far-fetched than today's true stories
    def fake_rank(f):
        try:
            return abs(float(f.get("obvious", 2.5)) - 2.5) + 0.6 * abs(float(f.get("unbelievable", fake_target)) - fake_target) - 1.0 * (float(f.get("taste", 5)) - 5) + 0.06 * (abs(float(f["pred"]) - sum(FAKE_TARGET) / 2) if f.get("pred") is not None else 0)
        except Exception:
            return 1.0
    recent_all = recent_fake_headlines(30, skip_day=day)       # last check: a fake that repeats a recent premise is not printed if enough others remain
    unrepeated = [f for f in fakes if not repeats_recent_fake(f.get("h", ""), recent_all)]
    for f in fakes:
        if f not in unrepeated:
            print(f"  skip fake (repeats a fake from the last month): {f.get('h')}", file=sys.stderr)
    chosen_fakes = pick_fakes(unrepeated if len(unrepeated) >= N_CALL_FAKE else fakes, call_real, day, N_CALL_FAKE, lambda f: fake_rank(f) + (0 if f.get("banked") == day or f.get("hand") else 0.3))   # the owner's hand-written fakes compete with fresh ones
    if len(chosen_fakes) < N_CALL_FAKE:
        print(f"  only {len(chosen_fakes)} fakes pass the tell checks; keeping yesterday's set.", file=sys.stderr)
        sys.exit(0)
    rest_fakes = [f for f in fakes if f not in chosen_fakes]
    try:                                         # the best spares come next: the test player may swap one in for a fake that is too well hidden
        alt_fakes = pick_fakes(rest_fakes, call_real, day, TEST_ALTERNATES, fake_rank)
    except Exception:
        alt_fakes = []
    fakes = chosen_fakes + alt_fakes + [f for f in rest_fakes if f not in alt_fakes]       # the rest go back to the bank
    fake_hint = lambda f: f.get("hint") if (f.get("hint") and "{}" not in f["hint"] and len(f["hint"]) <= 48 and len(f["hint"].split()) <= 6) else ""
    # Final desk: one more editor reads the whole paper with the sources, fixes wording and hints, and rejects what can't be fixed.
    best_story = None
    if not args.picks:
        best_story = run_desk(call_real, fakes, reals + [q for q in pool_all if q not in reals], blank, editor_model(model), src_text)
        match_clues(call_real, model)              # the final desk was the last step that can change a hint
    if not args.picks:
        with optional_step("test player"):
            test_player(day, call_real, fakes, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"))
    call = [real_call(r) for r in call_real] + [{"real": False, "h": f["h"], "tell": (f.get("tell") or "")[:160]} for f in fakes[:N_CALL_FAKE]]
    rng.shuffle(call)
    # the best true story opens the paper, so a fake is never #1 (the rest stay shuffled)
    if call_real:
        best_h = (best_story if best_story in call_real else max(call_real, key=merit))["h"]
        for i, x in enumerate(call):
            if x.get("h") == best_h:
                call.insert(0, call.pop(i))
                break
    call = place_fakes(call, rng)
    rng.shuffle(blank)
    result = {"date": day, "generated": now.isoformat(timespec="seconds"),
              "call": call, "blank": [real_blank(r) for r in blank]}

    # Politics mode (Real or Fake with political headlines). Skipped on a thin news week.
    pol = picks.get("politics") if args.picks else None
    if pol is None and not args.picks:
        try:
            pc = gather(now, used, POL_FEEDS, POL_MAX_AGE_DAYS)
            print(f"{len(pc)} politics candidates", file=sys.stderr)
            if len(pc) < 6:
                print("  politics: too few candidates; using the politics bank", file=sys.stderr)
            else:
                pc = pc[:60]
                with optional_step("politics"):
                    pol = ask_claude(pc, os.environ.get("FF_MODEL", "claude-sonnet-5-6"), POL_PROMPT, avoid=recent_headlines(day))
                pol["candidates"] = pc
        except SystemExit as e:
            print(f"  politics skipped: {e}", file=sys.stderr)
    pol = pol or {}
    bank_pol = [r for r in bank.get("pol", []) if r.get("banked", "") >= oldest and r.get("banked") != day
                and r.get("src") not in used and not valid_real(r) and not seen_before(r, prior)]
    bank_polfake = [f for f in bank.get("polfake", []) if f.get("banked", "") >= oldest and f.get("banked") != day and valid_fake(f)]
    keep_pol, keep_polfake = bank_pol, bank_polfake
    if True:
        pcands = pol.get("candidates", [])
        preal = []
        for r in pol.get("real", []):
            c = pcands[r["id"]] if isinstance(r.get("id"), int) and r["id"] < len(pcands) else r
            r["src"] = r.get("src") or c.get("link", "")
            r["published"] = r.get("published") or c.get("published", "")
            why = valid_real(r)
            if not why and (r.get("place") or "").split(",")[0].strip().lower() in COUNTRY_NAMES:
                why = "country-level place"
            if why:
                print(f"  drop politics ({why}): {r.get('h')}", file=sys.stderr)
                continue
            if not args.no_geocode and r.get("geocode"):
                gg = geocode(r["geocode"])
                if gg:
                    try:
                        near = km(gg[0], gg[1], float(r["lat"]), float(r["lng"])) < 400
                    except Exception:
                        near = True
                    if near:
                        r["lat"], r["lng"] = gg
            preal.append(r)
        pfake = [dict(f, banked=day) for f in pol.get("fake", []) if valid_fake(f)] + stock["polfake"] + bank_polfake
        pchosen = pick_fakes(pfake, [r for r in pol.get("real", []) if r.get("h")], day, N_POL_FAKE, lambda f: 0 if f.get("banked") == day else 1)
        pfake = pchosen + [f for f in pfake if f not in pchosen]
        for r in preal:
            r["banked"] = day
        seen_place, uniq_pol = set(), []
        for r in preal + stock["pol"] + bank_pol:                     # fresh first, then banked politics stories                                # one story per place: no two takes on the same dog-mayor race
            key = (r.get("place") or "").split(",")[0].strip().lower()
            if key and key in seen_place:
                continue
            seen_place.add(key)
            uniq_pol.append(r)
        pool_pol = [r for r in uniq_pol if not seen_before(r, prior)]
        preal = pool_pol[:N_POL_REAL]
        keep_pol, keep_polfake = pool_pol[N_POL_REAL:], pfake[N_POL_FAKE:]
        print(f"  politics: {len(preal)} real (from {len(pol.get('real', []))} picked + {len(bank_pol)} banked), {len(pfake)} fakes", file=sys.stderr)
        if len(preal) < 4 or len(pfake) < N_POL_FAKE:
            print("  politics: not enough for a round today; Politics mode falls back", file=sys.stderr)
            keep_pol, keep_polfake = pool_pol, pfake
        else:
            if not args.picks:
                give_hints(preal, model)                 # politics stories end up in Unlimited's archive and the themed packs, so they need a clue too
            items = [dict(real_call(r), cat="pol") for r in preal] + \
                    [{"real": False, "h": f["h"], "cat": "pol"} for f in pfake[:N_POL_FAKE]]
            rng.shuffle(items)
            result["politics"] = items
            call_real = call_real + preal
    pol_src = {r["src"] for r in preal} if result.get("politics") else set()
    stock_pol_src, stock_pf = {r.get("src") for r in stock["pol"]}, {f.get("h") for f in stock["polfake"]}
    keep_pol = [r for r in keep_pol if r.get("src") not in stock_pol_src]        # stock stories stay in data/stock.json, not the bank
    keep_polfake = [f for f in keep_polfake if f.get("h") not in stock_pf]

    for w in paper_warnings(result):
        print(f"::warning::paper check: {w}")
        print(f"  paper check: {w}", file=sys.stderr)
    for name in (f"{day}.json", "latest.json"):
        with open(os.path.join(DATA, name), "w") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)

    used_today = {r["src"] for r in call_real + blank}
    if stock_all:       # stories from data/stock.json that ran today leave it; very old ones expire
        keep_from = (dt.date.fromisoformat(day) - dt.timedelta(days=STOCK_KEEP)).isoformat()
        used_pol = {f["h"] for f in pfake[:N_POL_FAKE]} if result.get("politics") else set()
        stock_all["pol"] = [r for r in stock_all.get("pol", []) if r.get("src") not in used_today and r.get("banked", "") >= keep_from]
        stock_all["blank"] = [r for r in stock_all.get("blank", []) if r.get("src") not in used_today and r.get("banked", "") >= keep_from]
        stock_all["polfake"] = [f for f in stock_all.get("polfake", []) if f.get("h") not in used_pol and f.get("banked", "") >= keep_from]
        with open(os.path.join(DATA, "stock.json"), "w") as f:
            json.dump(stock_all, f, ensure_ascii=False, indent=1)
    history[day] = sorted(used_today)
    keep_real, seen_src = [], set()
    def bankable(r):          # rated 3-5 (or hand-picked): good enough for a future Daily Dig
        try:
            return int(r.get("unbelievable", 3) or 3) >= 3 or bool(r.get("daily_only") or r.get("priority"))
        except Exception:
            return True
    for r in sorted(pool_all + [r for r in reals if r not in pool_all] + dropped_unfit + bank_old + bank_blank + held, key=lambda r: r.get("banked", ""), reverse=True):
        if r["src"] in used_today or r["src"] in seen_src or r.get("_desk_reject"):
            continue
        item = {k: v for k, v in r.items() if k not in ("_fresh", "vec", "_level")}
        if r.get("hold"):
            seen_src.add(r["src"]); keep_real.append(item); continue
        if not bankable(r):
            if not (r.get("h2") and r.get("ans")):
                continue                                   # mild and no blank version: not worth keeping
            item["blank_only"] = True                      # mild stories wait only as Fill the Blank candidates, never in the Daily Dig
        else:
            item.pop("blank_only", None)
        seen_src.add(r["src"])
        keep_real.append(item)
    used_fake = {f["h"] for f in fakes[:N_CALL_FAKE]}
    keep_fake = [f for f in fakes if f["h"] not in used_fake and not f.get("_desk_reject")]
    keep_fake.sort(key=lambda f: 0 if f.get("hand") else 1)      # hand-written fakes stay in the bank; fresh ones fill the rest
    spill_real, spill_fake = spill_for_unlimited(keep_real, keep_fake, bank.get("fake", []), oldest, day)
    if spill_real:
        gone = {r["src"] for r in spill_real}
        keep_real = [r for r in keep_real if r.get("src") not in gone]
    print(f"  to Unlimited instead of being dropped: {len(spill_real)} real stories, {len(spill_fake)} fakes", file=sys.stderr)
    # the bank must not shrink night after night: refill it to its size at the start of the night (never below BANK_FLOOR) from the best leftovers
    if not args.picks:
        try:
            need = min(REFILL_MAX, max(len(bank.get("real", [])), BANK_FLOOR) - len(keep_real))
            if need > 0:
                taken = {r_.get("id") for r_ in picks.get("real", []) if isinstance(r_.get("id"), int)}
                left = [c for i, c in enumerate(locals().get("cands") or []) if i not in taken]
                left.sort(key=lambda c: c.get("screen", 0), reverse=True)
                pool_r = left + [c for c in RUNNERS_UP if c not in left]
                with optional_step("bank refill"):
                    added = refill_bank(need, pool_r, set(used) | {r_.get("src") for r_ in keep_real}, prior, model)
                for r_ in added:
                    r_["banked"], r_["rules"] = day, RULES
                    item = {k: v for k, v in r_.items() if k not in ("_fresh", "vec", "_title", "_summary", "_text")}
                    item["refill"] = True      # a leftover the editor did not pick: it competes on its scores like any story, with no hand-picked bonus
                    keep_real.append(item)
                try:
                    used.update(r_["src"] for r_ in added)         # Unlimited's extras must not take the same stories
                except Exception:
                    pass
        except Exception as e:
            print(f"  bank refill skipped ({e})", file=sys.stderr)
    with open(bank_path, "w") as f:
        json.dump({"real": dedupe_bank(keep_real)[:BANK_MAX], "fake": keep_fake[:45],
                   "pol": [r for r in keep_pol if r.get("src") not in pol_src][:60], "polfake": keep_polfake[:20]},
                  f, ensure_ascii=False, indent=1)
    print(f"  bank now holds {min(len(keep_real), BANK_MAX)} stories and {min(len(keep_fake), 30)} fakes", file=sys.stderr)

    unlimited_extra = []
    if RUNNERS_UP and not args.picks:
        try:
            with optional_step("unlimited extras"):
                unlimited_extra = unlimited_extras(day, used, prior, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"))
        except Exception as e:
            print(f"  Unlimited extras skipped ({e})", file=sys.stderr)

    # Practice archive: every story the daily modes have shown, from any day, so Practice has a deep pool.
    arch_path = os.path.join(DATA, "practice.json")
    arch = json.load(open(arch_path)) if os.path.exists(arch_path) else {"real": [], "fake": []}
    have = {x.get("src") or x.get("h") or x.get("h2") for x in arch["real"]} | {x.get("h") for x in arch["fake"]}
    have |= set(arch.get("drop", []))          # stories and fakes removed from Unlimited by hand (a source link or a fake's headline): the back-fill below must not bring them back
    pol_src = {r.get("src") for r in result.get("politics", []) if r.get("real")}

    ent = {(x.get("src") or x.get("h") or x.get("h2")): x for x in arch["real"]}
    ent_fake = {x.get("h"): x for x in arch["fake"]}

    def tag_paper(x, tag):
        """Remember which daily paper and mode showed a story ("2026-11-20:call"): the game puts Unlimited stories a player has not seen in ANY mode first."""
        if tag:
            x["pk"] = sorted(set(x.get("pk", [])) | {tag})

    def add_real(r, d, is_pol=False, tag=None):
        key = r.get("src") or r.get("h")
        if not key:
            return
        if key in have:
            if key in ent:
                tag_paper(ent[key], tag)
            return
        have.add(key)
        x = {"real": True, "day": d}
        tag_paper(x, tag)
        for k in ("h", "h2", "ans", "alt", "vec", "place", "src", "published", "clue", "hint"):
            if r.get(k):
                x[k] = r[k]
        try:
            x["lat"], x["lng"] = round(float(r["lat"]), 4), round(float(r["lng"]), 4)
        except Exception:
            x.pop("h", None)                           # no coordinates: Fill the Blank only
        if is_pol or r.get("src") in pol_src or r.get("cat") == "pol":
            x["cat"] = "pol"
        if x.get("h") or (x.get("h2") and x.get("ans")):
            arch["real"].append(x)
            ent[key] = x

    def add_fake(f, d, tag=None):
        if f.get("h") and f["h"] in have:
            if f["h"] in ent_fake:
                tag_paper(ent_fake[f["h"]], tag)
        elif f.get("h"):
            have.add(f["h"])
            x = dict(f, day=d)
            tag_paper(x, tag)
            arch["fake"].append(x)
            ent_fake[f["h"]] = x

    # Back-fill from every earlier edition on file, stamped with that edition's own day (never today's).
    ed_day = {}
    from zoneinfo import ZoneInfo
    et_today = dt.datetime.now(dt.timezone.utc).astimezone(ZoneInfo("America/New_York")).date().isoformat()
    for fn in sorted(os.listdir(DATA)):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m or m.group(1) >= min(day, et_today):      # an edition joins the Practice pool only once its day is over
            continue
        try:
            d = json.load(open(os.path.join(DATA, fn)))
        except Exception:
            continue
        for key, pol in (("call", False), ("blank", False), ("politics", True)):
            for r in d.get(key) or []:
                if r.get("src"):
                    ed_day.setdefault(r["src"], m.group(1))
                tag = f"{m.group(1)}:{'pol' if pol else key}"
                if r.get("real"):
                    add_real(r, m.group(1), pol, tag)
                elif key != "blank":
                    add_fake(r, m.group(1), tag)
    for r in spill_real:
        add_real(r, r.pop("_day"))
    for r in unlimited_extra:
        add_real(r, (dt.date.fromisoformat(day) - dt.timedelta(days=2)).isoformat())
    for f in spill_fake:
        if f["h"] not in have:
            have.add(f["h"])
            arch["fake"].append(f)
    # Every mapped story needs its clue. Politics stories used to reach the archive (and from there the themed packs) without one.
    if not args.picks:
        give_hints([x for x in arch["real"] if x.get("h") and x.get("lat") is not None], model)
    # Entries wrongly stamped with today's date (or later) that were not in today's edition can be practised: restamp them.
    todays = {r.get("src") for r in call_real + blank if r.get("src")} | {r.get("src") for r in result.get("politics", []) if r.get("src")}
    todays_fake = {c.get("h") for c in call + result.get("politics", []) if not c.get("real")}
    yesterday = (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat()
    for x in arch["real"]:
        if x.get("day", "") >= day and x.get("src") not in todays:
            x["day"] = ed_day.get(x.get("src"), yesterday)
    for x in arch["fake"]:
        if x.get("day", "") >= day and x.get("h") not in todays_fake:
            x["day"] = yesterday

    # The new edition's own stories are NOT added here: data/practice.json is public, and a Daily Dig story must not appear anywhere
    # else before its day. The next build back-fills them (above) once their day has passed.
    arch["real"], arch["fake"] = arch["real"][-3000:], arch["fake"][-800:]
    with open(arch_path, "w") as f:
        json.dump(arch, f, ensure_ascii=False, separators=(",", ":"))
    print(f"  practice archive: {len(arch['real'])} real, {len(arch['fake'])} fake", file=sys.stderr)

    # Back issues: an index of every edition on file, newest first
    issues = []
    for fn in sorted(os.listdir(DATA), reverse=True):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.json", fn)
        if not m:
            continue
        try:
            d = json.load(open(os.path.join(DATA, fn)))
        except Exception:
            continue
        issues.append({"date": m.group(1), "call": len(d.get("call") or []), "blank": len(d.get("blank") or []),
                       "politics": len(d.get("politics") or [])})
    with open(os.path.join(DATA, "issues.json"), "w") as f:
        json.dump(issues, f, separators=(",", ":"))
    cutoff = (dt.date.fromisoformat(day) - dt.timedelta(days=120)).isoformat()
    history = {k: v for k, v in history.items() if k >= cutoff}
    with open(hist_path, "w") as f:
        json.dump(history, f, indent=1)
    if not args.picks:
        try:
            with optional_step("social kit"):
                social_kit(day, os.environ.get("FF_SCREEN_MODEL", "claude-haiku-5-5"))
        except Exception as e:
            print(f"  social kit skipped ({e})", file=sys.stderr)
    if _BUDGET:
        _BUDGET["what"] = f"paper {day}"
    print(f"  estimated Claude cost this run: ${SPENT[0]:.2f}", file=sys.stderr)
    print(f"Wrote data/{day}.json: {len(call)} Real-or-Fake, {len(result['blank'])} Fill-the-Blank", file=sys.stderr)


if __name__ == "__main__":
    main()
