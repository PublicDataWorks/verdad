import fs from 'fs';
import path from 'path';
import { NextFunction, Request, Response } from 'express';
import { requireAdmin } from '../services/adminAuth';
import { ResolveError, resolveFeedSource } from '../services/feedResolver';
import { FetchError, TextFetcher, safeFetchText } from '../services/safeFetch';

/**
 * Fixture mode for local stacks without internet access (never set in production): FEED_RESOLVE_FIXTURES names a
 * JSON file {"<url>": {"file": "<path relative to the JSON>", "contentType": "..."}}. Every fetch is answered
 * from it, and a URL that is not listed fails as the real host would with a 404.
 */
export const fixtureFetcher = (manifestPath: string): TextFetcher => {
    const dir = path.dirname(manifestPath);
    return async (url: string) => {
        const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8')) as Record<string, { file: string; contentType?: string }>;
        const entry = manifest[url];
        if (!entry) {
            throw new FetchError(`No fixture for ${url}`, 'upstream', 404);
        }
        return {
            url,
            status: 200,
            contentType: entry.contentType ?? 'text/html',
            body: fs.readFileSync(path.resolve(dir, entry.file), 'utf8'),
        };
    };
};

const defaultFetcher = (): TextFetcher =>
    process.env.FEED_RESOLVE_FIXTURES ? fixtureFetcher(process.env.FEED_RESOLVE_FIXTURES) : (url) => safeFetchText(url);

/**
 * POST /api/feed-sources/resolve {url} -> what the feed admin page shows before an admin confirms
 * admin_add_feed_source. Admins only. Errors: 400 invalid_url / blocked_url, 401, 403, 422 not_found,
 * 502 upstream_error.
 */
export const makeResolveFeedSource =
    (fetchText: () => TextFetcher = defaultFetcher) =>
    async (req: Request, res: Response, next: NextFunction): Promise<void> => {
        try {
            const auth = await requireAdmin(req.headers.authorization);
            if (!auth.ok) {
                res.status(auth.status).json({ error: auth.error });
                return;
            }
            const { url } = (req.body ?? {}) as { url?: unknown };
            const resolved = await resolveFeedSource(url, fetchText());
            res.status(200).json(resolved);
        } catch (error) {
            if (error instanceof ResolveError) {
                res.status(error.code === 'invalid_url' ? 400 : 422).json({ error: error.code, message: error.message });
                return;
            }
            if (error instanceof FetchError) {
                if (error.kind === 'blocked') {
                    res.status(400).json({ error: 'blocked_url', message: error.message });
                } else {
                    res.status(502).json({ error: 'upstream_error', message: error.message, upstream_status: error.status ?? null });
                }
                return;
            }
            next(error);
        }
    };

export const resolveFeedSourceHandler = makeResolveFeedSource();
