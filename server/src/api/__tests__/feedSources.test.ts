import fs from 'fs';
import os from 'os';
import path from 'path';
import { NextFunction, Request, Response } from 'express';
import { Mock, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ getUser: vi.fn(), from: vi.fn() }));

vi.mock('@supabase/supabase-js', () => ({
    createClient: () => ({ auth: { getUser: mocks.getUser }, from: mocks.from }),
}));

import { fixtureFetcher, makeResolveFeedSource } from '../feedSources';
import { FetchError, TextFetcher } from '../../services/safeFetch';

const FIXTURES = path.join(__dirname, '..', '..', 'services', '__tests__', 'fixtures');
const CHANNEL = 'UCvozLibreTV0000000000aa';

let roleRow: { data: unknown; error: { message: string } | null };
let roleFilters: [string, unknown][];

const rolesQuery = () => {
    const chain: Record<string, unknown> = {};
    chain.select = () => chain;
    chain.limit = () => chain;
    chain.eq = (column: string, value: unknown) => {
        roleFilters.push([column, value]);
        return chain;
    };
    chain.maybeSingle = () => Promise.resolve(roleRow);
    return chain;
};

type MockRes = Response & { status: Mock; json: Mock };
const makeRes = (): MockRes => {
    const res: Record<string, Mock> = {};
    res.status = vi.fn(() => res);
    res.json = vi.fn(() => res);
    return res as unknown as MockRes;
};

const call = async (body: unknown, fetchText: TextFetcher, authorization: string | null = 'Bearer jwt') => {
    const req = { headers: authorization === null ? {} : { authorization }, body } as unknown as Request;
    const res = makeRes();
    const next = vi.fn();
    await makeResolveFeedSource(() => fetchText)(req, res, next as unknown as NextFunction);
    return { res, next };
};

const youtubeFetcher: TextFetcher = async (url) => ({
    url,
    status: 200,
    contentType: 'application/atom+xml',
    body: fs.readFileSync(path.join(FIXTURES, 'youtube_feed.xml'), 'utf8'),
});

beforeEach(() => {
    vi.clearAllMocks();
    roleFilters = [];
    roleRow = { data: { roles: { name: 'admin' } }, error: null };
    mocks.getUser.mockResolvedValue({ data: { user: { id: 'admin-uuid' } }, error: null });
    mocks.from.mockImplementation(() => rolesQuery());
});

describe('POST /api/feed-sources/resolve', () => {
    it('resolves for an admin', async () => {
        const { res } = await call({ url: `https://www.youtube.com/channel/${CHANNEL}` }, youtubeFetcher);

        expect(mocks.getUser).toHaveBeenCalledWith('jwt');
        expect(roleFilters).toEqual([
            ['user', 'admin-uuid'],
            ['roles.name', 'admin'],
        ]);
        expect(res.status).toHaveBeenCalledWith(200);
        expect(res.json.mock.calls[0][0]).toMatchObject({ type: 'youtube', platform_id: CHANNEL, display_name: 'Voz Libre TV' });
    });

    it('returns 401 without a bearer token', async () => {
        const fetchText = vi.fn<TextFetcher>();
        const { res } = await call({ url: 'x' }, fetchText, null);

        expect(res.status).toHaveBeenCalledWith(401);
        expect(mocks.getUser).not.toHaveBeenCalled();
        expect(fetchText).not.toHaveBeenCalled();
    });

    it('returns 401 for a token Supabase rejects', async () => {
        mocks.getUser.mockResolvedValue({ data: { user: null }, error: { message: 'bad jwt' } });
        const { res } = await call({ url: 'x' }, vi.fn<TextFetcher>());

        expect(res.status).toHaveBeenCalledWith(401);
        expect(res.json).toHaveBeenCalledWith({ error: 'Invalid token' });
    });

    it('returns 403 for a logged-in user who is not an admin, before fetching anything', async () => {
        roleRow = { data: null, error: null };
        const fetchText = vi.fn<TextFetcher>();
        const { res } = await call({ url: `https://www.youtube.com/channel/${CHANNEL}` }, fetchText);

        expect(res.status).toHaveBeenCalledWith(403);
        expect(fetchText).not.toHaveBeenCalled();
    });

    it('passes a role lookup failure to the error handler', async () => {
        roleRow = { data: null, error: { message: 'connection refused' } };
        const { res, next } = await call({ url: 'x' }, vi.fn<TextFetcher>());

        expect(res.status).not.toHaveBeenCalled();
        expect(next).toHaveBeenCalledTimes(1);
    });

    it.each([
        [{}, 400, 'invalid_url'],
        [{ url: 'http://10.0.0.1/feed.xml' }, 400, 'invalid_url'],
    ])('rejects body %j with %i %s', async (body, status, error) => {
        const { res } = await call(body, vi.fn<TextFetcher>());

        expect(res.status).toHaveBeenCalledWith(status);
        expect(res.json.mock.calls[0][0]).toMatchObject({ error });
    });

    it('maps a blocked redirect or DNS answer to 400 blocked_url', async () => {
        const fetchText: TextFetcher = async () => {
            throw new FetchError('feeds.example resolves to an address that is not allowed', 'blocked');
        };
        const { res } = await call({ url: 'https://feeds.example/x.xml' }, fetchText);

        expect(res.status).toHaveBeenCalledWith(400);
        expect(res.json.mock.calls[0][0]).toMatchObject({ error: 'blocked_url' });
    });

    it('maps an upstream failure to 502', async () => {
        const fetchText: TextFetcher = async () => {
            throw new FetchError('feeds.example answered 500', 'upstream', 500);
        };
        const { res } = await call({ url: 'https://feeds.example/x.xml' }, fetchText);

        expect(res.status).toHaveBeenCalledWith(502);
        expect(res.json.mock.calls[0][0]).toEqual({ error: 'upstream_error', message: 'feeds.example answered 500', upstream_status: 500 });
    });

    it('maps a page without a channel or feed to 422 not_found', async () => {
        const fetchText: TextFetcher = async (url) => ({ url, status: 200, contentType: 'text/html', body: '<html></html>' });
        const { res } = await call({ url: 'https://example.com/blog' }, fetchText);

        expect(res.status).toHaveBeenCalledWith(422);
        expect(res.json.mock.calls[0][0]).toMatchObject({ error: 'not_found' });
    });
});

describe('fixtureFetcher', () => {
    it('serves listed URLs from files and 404s the rest', async () => {
        const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fixtures-'));
        fs.writeFileSync(path.join(dir, 'feed.xml'), '<rss></rss>');
        fs.writeFileSync(path.join(dir, 'fixtures.json'), JSON.stringify({ 'https://a.example/feed': { file: 'feed.xml' } }));
        const fetchText = fixtureFetcher(path.join(dir, 'fixtures.json'));

        await expect(fetchText('https://a.example/feed')).resolves.toMatchObject({ status: 200, body: '<rss></rss>' });
        await expect(fetchText('https://b.example/feed')).rejects.toMatchObject({ kind: 'upstream', status: 404 });
    });
});
