import { FetchError, TextFetcher, checkUrl } from './safeFetch';

/**
 * Turns a link an admin pasted on the feed admin page into what admin_add_feed_source needs (VER-529):
 *  - YouTube: a channel URL (/channel/UC...), an @handle (bare or as a URL), a /c/ or /user/ URL, or a video URL
 *    (watch, youtu.be, shorts, live). The channel id comes from the page; the channel's RSS feed gives its name
 *    and recent uploads.
 *  - Podcast: an RSS or Atom feed URL, or a web page that links one with <link rel="alternate">.
 * Parsing is plain string work on the fetched text: no scripts run and nothing is rendered.
 */

export type SourceType = 'youtube' | 'podcast';

export interface RecentItem {
    title: string | null;
    published_at: string | null;
    duration_seconds: number | null;
}

export interface ResolvedSource {
    type: SourceType;
    /** YouTube channel id (UC...) or the podcast feed URL: admin_add_feed_source's p_platform_id. */
    platform_id: string;
    display_name: string | null;
    homepage_url: string | null;
    /** ISO 639-1 code: the feed's own language for podcasts, else a guess from the titles; null when unsure. */
    language: string | null;
    /** Average new audio per day over the recent items; null without durations (YouTube feeds carry none). */
    expected_hours_per_day: number | null;
    /** New items per day over the recent items; null with fewer than two dated items. */
    items_per_day: number | null;
    recent_items: RecentItem[];
}

export class ResolveError extends Error {
    constructor(
        message: string,
        readonly code: 'invalid_url' | 'not_found',
    ) {
        super(message);
        this.name = 'ResolveError';
    }
}

const RECENT_ITEMS = 10;
const CHANNEL_ID = /^UC[A-Za-z0-9_-]{22}$/;
const YOUTUBE_HOSTS = new Set(['youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be']);

// ---------------------------------------------------------------------------------------------------------------
// Small XML/HTML helpers (feeds are simple; we only need a few elements)
// ---------------------------------------------------------------------------------------------------------------

const ENTITIES: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };

export const decodeEntities = (text: string): string =>
    text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (match, entity: string) => {
        if (entity[0] === '#') {
            const code = entity[1].toLowerCase() === 'x' ? parseInt(entity.slice(2), 16) : parseInt(entity.slice(1), 10);
            return Number.isFinite(code) && code > 0 && code < 0x110000 ? String.fromCodePoint(code) : match;
        }
        return ENTITIES[entity.toLowerCase()] ?? match;
    });

const textOf = (raw: string | undefined): string | null => {
    if (raw === undefined) return null;
    const cdata = raw.match(/^\s*<!\[CDATA\[([\s\S]*?)\]\]>\s*$/);
    const text = (cdata ? cdata[1] : decodeEntities(raw.replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, '$1'))).trim();
    return text === '' ? null : text;
};

const escapeTag = (tag: string) => tag.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Inner text of the first <tag>...</tag> in xml (tag may carry a namespace prefix, e.g. itunes:duration). */
const firstElement = (xml: string, tag: string): string | null => {
    const match = xml.match(new RegExp(`<${escapeTag(tag)}(?:\\s[^>]*)?>([\\s\\S]*?)</${escapeTag(tag)}>`, 'i'));
    return textOf(match?.[1]);
};

const allBlocks = (xml: string, tag: string): string[] =>
    Array.from(xml.matchAll(new RegExp(`<${tag}(?:\\s[^>]*)?>([\\s\\S]*?)</${tag}>`, 'gi')), (m) => m[1]);

const attr = (tag: string, name: string): string | null => {
    const match = tag.match(new RegExp(`\\s${name}\\s*=\\s*("([^"]*)"|'([^']*)')`, 'i'));
    return match ? decodeEntities(match[2] ?? match[3] ?? '') : null;
};

const toIso = (value: string | null): string | null => {
    if (!value) return null;
    const time = Date.parse(value);
    return Number.isNaN(time) ? null : new Date(time).toISOString();
};

/** itunes:duration is seconds ("1830"), MM:SS or HH:MM:SS. */
export const parseDuration = (value: string | null): number | null => {
    if (!value) return null;
    const parts = value.trim().split(':');
    if (parts.length > 3 || parts.some((part) => !/^\d+(\.\d+)?$/.test(part))) return null;
    const seconds = parts.reduce((total, part) => total * 60 + Number(part), 0);
    return Number.isFinite(seconds) ? Math.round(seconds) : null;
};

// ---------------------------------------------------------------------------------------------------------------
// Estimates
// ---------------------------------------------------------------------------------------------------------------

const round1 = (value: number) => Math.round(value * 10) / 10;

/**
 * Items per day and hours per day over the recent items: (n - 1) items arrived between the oldest and the newest,
 * so the rate is (n - 1) / span; hours per day is that rate times the average duration. The span is at least one
 * day so a burst of uploads does not read as a huge daily volume.
 */
export const estimateVolume = (items: RecentItem[]): { items_per_day: number | null; expected_hours_per_day: number | null } => {
    const times = items
        .map((item) => (item.published_at ? Date.parse(item.published_at) : NaN))
        .filter((time) => !Number.isNaN(time));
    if (times.length < 2) return { items_per_day: null, expected_hours_per_day: null };
    const spanDays = Math.max((Math.max(...times) - Math.min(...times)) / 86_400_000, 1);
    const perDay = (times.length - 1) / spanDays;
    const durations = items.map((item) => item.duration_seconds).filter((d): d is number => d !== null && d > 0);
    const hours = durations.length === 0 ? null : (perDay * durations.reduce((a, b) => a + b, 0)) / durations.length / 3600;
    return { items_per_day: round1(perDay), expected_hours_per_day: hours === null ? null : round1(hours) };
};

const SPANISH = /\b(el|la|los|las|de|del|que|y|en|por|para|con|una?|es|noticias|hoy|sobre)\b|[ñáéíóú¿¡]/gi;
const ENGLISH = /\b(the|and|of|to|in|for|with|is|on|news|today|about|what|how)\b/gi;

/** A rough guess from titles: Arabic script, else Spanish vs English stop words; null when it is not clear. */
export const guessLanguage = (texts: (string | null)[]): string | null => {
    const text = texts.filter(Boolean).join(' ');
    if (!text) return null;
    const arabic = (text.match(/[؀-ۿ]/g) ?? []).length;
    const letters = (text.match(/\p{L}/gu) ?? []).length;
    if (letters > 0 && arabic / letters > 0.3) return 'ar';
    const es = (text.match(SPANISH) ?? []).length;
    const en = (text.match(ENGLISH) ?? []).length;
    if (es >= 3 && es >= 2 * en) return 'es';
    if (en >= 3 && en >= 2 * es) return 'en';
    return null;
};

const normaliseLanguage = (value: string | null): string | null => {
    const match = value?.trim().toLowerCase().match(/^([a-z]{2,3})(?:[-_][a-z0-9]+)*$/);
    return match ? match[1] : null;
};

// ---------------------------------------------------------------------------------------------------------------
// YouTube
// ---------------------------------------------------------------------------------------------------------------

export type YouTubeInput = { kind: 'channel_id'; channelId: string } | { kind: 'page'; url: string };

/** What to do with a YouTube link; null when the input is not a YouTube link or handle. */
export const parseYouTubeInput = (input: string): YouTubeInput | null => {
    const trimmed = input.trim();
    if (/^@[A-Za-z0-9._-]{3,100}$/.test(trimmed)) {
        return { kind: 'page', url: `https://www.youtube.com/${trimmed}` };
    }
    if (CHANNEL_ID.test(trimmed)) return { kind: 'channel_id', channelId: trimmed };
    let url: URL;
    try {
        url = new URL(/^https?:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`);
    } catch {
        return null;
    }
    const host = url.hostname.toLowerCase();
    if (!YOUTUBE_HOSTS.has(host)) return null;
    const segments = url.pathname.split('/').filter(Boolean);

    if (host === 'youtu.be') {
        return segments[0] ? { kind: 'page', url: `https://www.youtube.com/watch?v=${encodeURIComponent(segments[0])}` } : null;
    }
    if (segments[0] === 'channel' && segments[1] && CHANNEL_ID.test(segments[1])) {
        return { kind: 'channel_id', channelId: segments[1] };
    }
    if (segments[0] === 'watch' && url.searchParams.get('v')) {
        return { kind: 'page', url: `https://www.youtube.com/watch?v=${encodeURIComponent(url.searchParams.get('v') as string)}` };
    }
    if ((segments[0] === 'shorts' || segments[0] === 'live' || segments[0] === 'embed') && segments[1]) {
        return { kind: 'page', url: `https://www.youtube.com/watch?v=${encodeURIComponent(segments[1])}` };
    }
    if (segments[0]?.startsWith('@')) {
        return { kind: 'page', url: `https://www.youtube.com/${encodeURIComponent(segments[0]).replace('%40', '@')}` };
    }
    if ((segments[0] === 'c' || segments[0] === 'user') && segments[1]) {
        return { kind: 'page', url: `https://www.youtube.com/${segments[0]}/${encodeURIComponent(segments[1])}` };
    }
    return null;
};

/**
 * The channel id on a YouTube page. A channel page names itself in its canonical link and "externalId"; a video
 * page names its owner in <meta itemprop="channelId"> and "channelId" (checked after, because a channel page can
 * also list other channels' videos).
 */
export const channelIdFromPage = (html: string): string | null => {
    const patterns = [
        /<link[^>]+rel=["']canonical["'][^>]+href=["']https?:\/\/(?:www\.|m\.)?youtube\.com\/channel\/(UC[A-Za-z0-9_-]{22})["']/i,
        /<meta[^>]+itemprop=["'](?:channelId|identifier)["'][^>]+content=["'](UC[A-Za-z0-9_-]{22})["']/i,
        /"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"/,
        /<meta[^>]+property=["']og:url["'][^>]+content=["']https?:\/\/(?:www\.)?youtube\.com\/channel\/(UC[A-Za-z0-9_-]{22})["']/i,
        /"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"/,
    ];
    for (const pattern of patterns) {
        const match = html.match(pattern);
        if (match) return match[1];
    }
    return null;
};

export const youtubeFeedUrl = (channelId: string) => `https://www.youtube.com/feeds/videos.xml?channel_id=${channelId}`;

/** A YouTube channel RSS feed (Atom): channel title and link, recent uploads. Durations are not in the feed. */
export const parseYouTubeFeed = (xml: string, channelId: string): ResolvedSource => {
    const head = xml.split(/<entry[\s>]/i)[0];
    const alternate = head.match(/<link[^>]*rel=["']alternate["'][^>]*>/i)?.[0];
    const items: RecentItem[] = allBlocks(xml, 'entry')
        .slice(0, RECENT_ITEMS)
        .map((entry) => ({
            title: firstElement(entry, 'title') ?? firstElement(entry, 'media:title'),
            published_at: toIso(firstElement(entry, 'published')),
            duration_seconds: null,
        }));
    const displayName = firstElement(head, 'title') ?? firstElement(head, 'name');
    return {
        type: 'youtube',
        platform_id: channelId,
        display_name: displayName,
        homepage_url: (alternate && attr(alternate, 'href')) || `https://www.youtube.com/channel/${channelId}`,
        language: guessLanguage([displayName, ...items.map((item) => item.title)]),
        ...estimateVolume(items),
        recent_items: items,
    };
};

// ---------------------------------------------------------------------------------------------------------------
// Podcasts
// ---------------------------------------------------------------------------------------------------------------

export const looksLikeFeed = (body: string): boolean => /<(rss|feed|rdf:RDF)[\s>]/i.test(body.slice(0, 4000));

/** The first RSS/Atom feed a web page links with <link rel="alternate" type="application/rss+xml|atom+xml">. */
export const feedLinkFromPage = (html: string, pageUrl: string): string | null => {
    for (const tag of html.match(/<link\b[^>]*>/gi) ?? []) {
        const rel = attr(tag, 'rel')?.toLowerCase() ?? '';
        const type = attr(tag, 'type')?.toLowerCase() ?? '';
        const href = attr(tag, 'href');
        if (href && rel.split(/\s+/).includes('alternate') && /application\/(rss|atom)\+xml/.test(type)) {
            try {
                return new URL(href, pageUrl).toString();
            } catch {
                return null;
            }
        }
    }
    return null;
};

/** A podcast RSS 2.0 (with iTunes tags) or Atom feed. */
export const parsePodcastFeed = (xml: string, feedUrl: string): ResolvedSource => {
    const isAtom = !/<rss[\s>]/i.test(xml.slice(0, 4000)) && /<feed[\s>]/i.test(xml.slice(0, 4000));
    const itemTag = isAtom ? 'entry' : 'item';
    const head = xml.split(new RegExp(`<${itemTag}[\\s>]`, 'i'))[0];
    const items: RecentItem[] = allBlocks(xml, itemTag)
        .slice(0, RECENT_ITEMS)
        .map((item) => ({
            title: firstElement(item, 'title'),
            published_at: toIso(firstElement(item, 'pubDate') ?? firstElement(item, 'published') ?? firstElement(item, 'updated')),
            duration_seconds: parseDuration(firstElement(item, 'itunes:duration')),
        }));
    const displayName = firstElement(head, 'title');
    let homepage: string | null = null;
    if (isAtom) {
        const alternate = head.match(/<link[^>]*rel=["']alternate["'][^>]*>/i)?.[0];
        homepage = alternate ? attr(alternate, 'href') : null;
    } else {
        // <link> of the channel, not <atom:link rel="self"> which some feeds put first
        homepage = firstElement(head.replace(/<atom:link[^>]*>/gi, ''), 'link');
    }
    return {
        type: 'podcast',
        platform_id: feedUrl,
        display_name: displayName,
        homepage_url: homepage,
        language:
            normaliseLanguage(firstElement(head, 'language')) ??
            normaliseLanguage(xml.match(/<feed[^>]*xml:lang=["']([^"']+)["']/i)?.[1] ?? null) ??
            guessLanguage([displayName, ...items.map((item) => item.title)]),
        ...estimateVolume(items),
        recent_items: items,
    };
};

// ---------------------------------------------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------------------------------------------

export const resolveFeedSource = async (input: unknown, fetchText: TextFetcher): Promise<ResolvedSource> => {
    if (typeof input !== 'string' || input.trim() === '' || input.length > 2000) {
        throw new ResolveError('Send {"url": "<YouTube link, @handle or podcast feed URL>"}', 'invalid_url');
    }

    const youtube = parseYouTubeInput(input);
    if (youtube) {
        let channelId: string | null = youtube.kind === 'channel_id' ? youtube.channelId : null;
        if (!channelId && youtube.kind === 'page') {
            channelId = channelIdFromPage((await fetchText(youtube.url)).body);
        }
        if (!channelId) {
            throw new ResolveError('Could not find the YouTube channel on that page', 'not_found');
        }
        const feed = await fetchText(youtubeFeedUrl(channelId));
        return parseYouTubeFeed(feed.body, channelId);
    }

    const trimmed = input.trim();
    if (/^(youtube\.com|www\.youtube\.com|youtu\.be)\b/i.test(trimmed.replace(/^https?:\/\//i, ''))) {
        throw new ResolveError('Use a YouTube channel, @handle or video link', 'invalid_url');
    }
    let url: URL;
    try {
        url = checkUrl(trimmed);
    } catch (error) {
        if (error instanceof FetchError) throw new ResolveError(error.message, 'invalid_url');
        throw error;
    }

    const first = await fetchText(url.toString());
    if (looksLikeFeed(first.body)) {
        return parsePodcastFeed(first.body, first.url);
    }
    const feedUrl = feedLinkFromPage(first.body, first.url);
    if (!feedUrl) {
        throw new ResolveError('No podcast feed at that address (paste the RSS feed URL)', 'not_found');
    }
    const feed = await fetchText(feedUrl);
    if (!looksLikeFeed(feed.body)) {
        throw new ResolveError('The linked feed is not RSS or Atom', 'not_found');
    }
    return parsePodcastFeed(feed.body, feed.url);
};
