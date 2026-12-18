import fs from 'fs';
import path from 'path';
import { describe, expect, it, vi } from 'vitest';
import {
    ResolveError,
    channelIdFromPage,
    estimateVolume,
    feedLinkFromPage,
    guessLanguage,
    parseDuration,
    parseYouTubeInput,
    resolveFeedSource,
} from '../feedResolver';
import { FetchError, TextFetcher } from '../safeFetch';

const fixture = (name: string) => fs.readFileSync(path.join(__dirname, 'fixtures', name), 'utf8');
const CHANNEL = 'UCvozLibreTV0000000000aa';
const FEED = `https://www.youtube.com/feeds/videos.xml?channel_id=${CHANNEL}`;

/** A fetcher that serves fixtures by URL and records what was asked; nothing reaches the network. */
const fetcherFor = (pages: Record<string, string>) =>
    vi.fn<TextFetcher>(async (url: string) => {
        if (!(url in pages)) throw new FetchError(`unexpected fetch ${url}`, 'upstream', 404);
        return { url, status: 200, contentType: 'text/xml', body: fixture(pages[url]) };
    });

describe('parseYouTubeInput', () => {
    it.each([
        ['https://www.youtube.com/channel/UCvozLibreTV0000000000aa', { kind: 'channel_id', channelId: CHANNEL }],
        ['youtube.com/channel/UCvozLibreTV0000000000aa/videos', { kind: 'channel_id', channelId: CHANNEL }],
        ['UCvozLibreTV0000000000aa', { kind: 'channel_id', channelId: CHANNEL }],
        ['@vozlibretv', { kind: 'page', url: 'https://www.youtube.com/@vozlibretv' }],
        ['https://www.youtube.com/@vozlibretv/videos', { kind: 'page', url: 'https://www.youtube.com/@vozlibretv' }],
        ['https://m.youtube.com/c/VozLibre', { kind: 'page', url: 'https://www.youtube.com/c/VozLibre' }],
        ['https://www.youtube.com/user/vozlibre', { kind: 'page', url: 'https://www.youtube.com/user/vozlibre' }],
        ['https://www.youtube.com/watch?v=aB3dE5gH7jK&t=30s', { kind: 'page', url: 'https://www.youtube.com/watch?v=aB3dE5gH7jK' }],
        ['https://youtu.be/aB3dE5gH7jK?si=x', { kind: 'page', url: 'https://www.youtube.com/watch?v=aB3dE5gH7jK' }],
        ['https://www.youtube.com/live/aB3dE5gH7jK', { kind: 'page', url: 'https://www.youtube.com/watch?v=aB3dE5gH7jK' }],
        ['https://www.youtube.com/shorts/aB3dE5gH7jK', { kind: 'page', url: 'https://www.youtube.com/watch?v=aB3dE5gH7jK' }],
    ])('reads %s', (input, expected) => {
        expect(parseYouTubeInput(input)).toEqual(expected);
    });

    it.each(['https://example.com/feed.xml', 'https://www.youtube.com/', 'not a url at all', 'https://notyoutube.com/@x'])(
        'is not a YouTube input: %s',
        (input) => {
            expect(parseYouTubeInput(input)).toBeNull();
        }
    );
});

describe('channelIdFromPage', () => {
    it('prefers the channel page own id over channel ids of listed videos', () => {
        expect(channelIdFromPage(fixture('youtube_channel.html'))).toBe(CHANNEL);
    });

    it('reads the owner of a video page', () => {
        expect(channelIdFromPage(fixture('youtube_watch.html'))).toBe(CHANNEL);
    });

    it('returns null when there is none', () => {
        expect(channelIdFromPage('<html><head></head></html>')).toBeNull();
    });
});

describe('helpers', () => {
    it.each([
        ['3600', 3600],
        ['45:00', 2700],
        ['01:02:03', 3723],
        ['12.5', 13],
        ['', null],
        ['abc', null],
        ['1:2:3:4', null],
    ])('parseDuration(%s)', (value, expected) => {
        expect(parseDuration(value)).toBe(expected);
    });

    it('estimates volume from dates and durations', () => {
        const items = [
            { title: null, published_at: '2026-12-10T00:00:00Z', duration_seconds: 3600 },
            { title: null, published_at: '2026-12-08T00:00:00Z', duration_seconds: 1800 },
            { title: null, published_at: '2026-12-06T00:00:00Z', duration_seconds: null },
        ];
        // 2 intervals over 4 days = 0.5 per day, average 45 min -> 0.375 h/day
        expect(estimateVolume(items)).toEqual({ items_per_day: 0.5, expected_hours_per_day: 0.4 });
    });

    it('does not estimate from one item, and gives no hours without durations', () => {
        expect(estimateVolume([{ title: null, published_at: '2026-12-10T00:00:00Z', duration_seconds: 60 }])).toEqual({
            items_per_day: null,
            expected_hours_per_day: null,
        });
        expect(
            estimateVolume([
                { title: null, published_at: '2026-12-10T00:00:00Z', duration_seconds: null },
                { title: null, published_at: '2026-12-10T06:00:00Z', duration_seconds: null },
            ])
        ).toEqual({ items_per_day: 1, expected_hours_per_day: null });
    });

    it('guesses the language of titles', () => {
        expect(guessLanguage(['Noticias de hoy: lo que no te cuentan sobre la frontera'])).toBe('es');
        expect(guessLanguage(['The news of the day and what to make of it'])).toBe('en');
        expect(guessLanguage(['الحلقة الثالثة من البرنامج'])).toBe('ar');
        expect(guessLanguage(['XYZ 2026'])).toBeNull();
    });

    it('finds the RSS link of a page', () => {
        expect(feedLinkFromPage(fixture('podcast_page.html'), 'https://example.com/sinfiltro')).toBe(
            'https://example.com/feeds/sinfiltro.xml'
        );
        expect(feedLinkFromPage('<link rel="stylesheet" href="/a.css">', 'https://example.com/')).toBeNull();
    });
});

describe('resolveFeedSource: YouTube', () => {
    it('resolves a channel URL without fetching the page', async () => {
        const fetchText = fetcherFor({ [FEED]: 'youtube_feed.xml' });

        const result = await resolveFeedSource(`https://www.youtube.com/channel/${CHANNEL}`, fetchText);

        expect(fetchText).toHaveBeenCalledTimes(1);
        expect(result).toEqual({
            type: 'youtube',
            platform_id: CHANNEL,
            display_name: 'Voz Libre TV',
            homepage_url: `https://www.youtube.com/channel/${CHANNEL}`,
            language: 'es',
            expected_hours_per_day: null,
            items_per_day: 0.7,
            recent_items: [
                {
                    title: 'Noticias de hoy: lo que no te cuentan sobre la frontera',
                    published_at: '2026-12-10T22:00:00.000Z',
                    duration_seconds: null,
                },
                {
                    title: 'Entrevista: el fraude en las elecciones & los medios',
                    published_at: '2026-12-09T22:00:00.000Z',
                    duration_seconds: null,
                },
                {
                    title: 'En vivo: análisis de la semana con nuestros invitados',
                    published_at: '2026-12-07T22:00:00.000Z',
                    duration_seconds: null,
                },
            ],
        });
    });

    it('resolves an @handle through the channel page', async () => {
        const fetchText = fetcherFor({
            'https://www.youtube.com/@vozlibretv': 'youtube_channel.html',
            [FEED]: 'youtube_feed.xml',
        });

        const result = await resolveFeedSource('@vozlibretv', fetchText);

        expect(result.platform_id).toBe(CHANNEL);
        expect(fetchText.mock.calls.map(([url]) => url)).toEqual(['https://www.youtube.com/@vozlibretv', FEED]);
    });

    it('resolves a video URL to its channel', async () => {
        const fetchText = fetcherFor({
            'https://www.youtube.com/watch?v=aB3dE5gH7jK': 'youtube_watch.html',
            [FEED]: 'youtube_feed.xml',
        });

        await expect(resolveFeedSource('https://youtu.be/aB3dE5gH7jK', fetchText)).resolves.toMatchObject({
            type: 'youtube',
            platform_id: CHANNEL,
        });
    });

    it('fails with not_found when the page names no channel', async () => {
        const fetchText = vi.fn<TextFetcher>(async (url) => ({ url, status: 200, contentType: 'text/html', body: '<html></html>' }));

        await expect(resolveFeedSource('https://www.youtube.com/@nobody', fetchText)).rejects.toMatchObject({
            code: 'not_found',
        });
    });
});

describe('resolveFeedSource: podcasts', () => {
    it('reads an RSS feed', async () => {
        const fetchText = fetcherFor({ 'https://feeds.example.com/sinfiltro.xml': 'podcast_feed.xml' });

        const result = await resolveFeedSource('https://feeds.example.com/sinfiltro.xml', fetchText);

        expect(result).toEqual({
            type: 'podcast',
            platform_id: 'https://feeds.example.com/sinfiltro.xml',
            display_name: 'Noticias Sin Filtro (podcast)',
            homepage_url: 'https://example.com/sinfiltro',
            language: 'es',
            // 2 episodes over 4 days, average 50 min
            items_per_day: 0.5,
            expected_hours_per_day: 0.4,
            recent_items: [
                { title: 'Episodio 120: La verdad sobre las vacunas', published_at: '2026-12-10T10:00:00.000Z', duration_seconds: 3600 },
                { title: 'Episodio 119: Elecciones y medios', published_at: '2026-12-08T10:00:00.000Z', duration_seconds: 2700 },
                { title: 'Episodio 118: Economía en crisis', published_at: '2026-12-06T10:00:00.000Z', duration_seconds: 2700 },
            ],
        });
    });

    it('follows the RSS link of a podcast web page', async () => {
        const fetchText = fetcherFor({
            'https://example.com/sinfiltro': 'podcast_page.html',
            'https://example.com/feeds/sinfiltro.xml': 'podcast_feed.xml',
        });

        const result = await resolveFeedSource('https://example.com/sinfiltro', fetchText);

        expect(result.platform_id).toBe('https://example.com/feeds/sinfiltro.xml');
        expect(result.display_name).toBe('Noticias Sin Filtro (podcast)');
    });

    it('reads an Atom feed and its xml:lang', async () => {
        const fetchText = fetcherFor({ 'https://example.org/sawt.atom': 'podcast_atom.xml' });

        const result = await resolveFeedSource('https://example.org/sawt.atom', fetchText);

        expect(result).toMatchObject({
            type: 'podcast',
            display_name: 'صوت الجالية',
            homepage_url: 'https://example.org/sawt',
            language: 'ar',
            items_per_day: 1,
            expected_hours_per_day: null,
        });
    });

    it('fails with not_found for a page without a feed', async () => {
        const fetchText = vi.fn<TextFetcher>(async (url) => ({ url, status: 200, contentType: 'text/html', body: '<html></html>' }));

        await expect(resolveFeedSource('https://example.com/blog', fetchText)).rejects.toBeInstanceOf(ResolveError);
    });

    it.each([undefined, '', 42, 'ftp://example.com/feed.xml', 'http://127.0.0.1/feed', 'http://[::1]/feed', 'https://www.youtube.com/'])(
        'rejects %s as invalid_url without fetching',
        async (input) => {
            const fetchText = vi.fn<TextFetcher>();

            await expect(resolveFeedSource(input, fetchText)).rejects.toMatchObject({ code: 'invalid_url' });
            expect(fetchText).not.toHaveBeenCalled();
        }
    );
});
