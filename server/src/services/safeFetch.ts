import http from 'http';
import https from 'https';
import dns from 'dns';
import net from 'net';

/**
 * Fetching a URL an admin pasted, from inside our network, without letting it reach our own services (SSRF):
 *  - http and https only, ports 80 and 443 only, no credentials in the URL;
 *  - every address the host resolves to must be public: no loopback, private, link-local (cloud metadata),
 *    CGNAT, multicast or reserved ranges, IPv4 or IPv6. The check runs in the socket's own DNS lookup, so the
 *    address that is checked is the address that is connected to (no DNS-rebinding window);
 *  - redirects are followed by hand (at most 3), and each hop is checked again;
 *  - a timeout for the whole exchange and a cap on the body size.
 */

export class FetchError extends Error {
    constructor(
        message: string,
        /** 'blocked' = we refused the URL; 'upstream' = the remote side failed or misbehaved. */
        readonly kind: 'blocked' | 'upstream',
        readonly status?: number,
    ) {
        super(message);
        this.name = 'FetchError';
    }
}

export interface FetchedText {
    url: string;
    status: number;
    contentType: string;
    body: string;
}

export type TextFetcher = (url: string) => Promise<FetchedText>;

export interface SafeFetchOptions {
    timeoutMs?: number;
    maxBytes?: number;
    maxRedirects?: number;
}

const DEFAULTS: Required<SafeFetchOptions> = { timeoutMs: 8000, maxBytes: 2 * 1024 * 1024, maxRedirects: 3 };

const ipv4ToInt = (ip: string): number =>
    ip.split('.').reduce((acc, part) => (acc << 8) + Number(part), 0) >>> 0;

const IPV4_BLOCKS: [string, number][] = [
    ['0.0.0.0', 8], // "this" network
    ['10.0.0.0', 8], // private
    ['100.64.0.0', 10], // CGNAT
    ['127.0.0.0', 8], // loopback
    ['169.254.0.0', 16], // link-local, cloud metadata
    ['172.16.0.0', 12], // private
    ['192.0.0.0', 24], // IETF protocol assignments
    ['192.0.2.0', 24], // TEST-NET-1
    ['192.88.99.0', 24], // 6to4 relay
    ['192.168.0.0', 16], // private
    ['198.18.0.0', 15], // benchmarking
    ['198.51.100.0', 24], // TEST-NET-2
    ['203.0.113.0', 24], // TEST-NET-3
    ['224.0.0.0', 4], // multicast
    ['240.0.0.0', 4], // reserved, broadcast
];

const isBlockedIPv4 = (ip: string): boolean => {
    const value = ipv4ToInt(ip);
    return IPV4_BLOCKS.some(([base, bits]) => {
        const mask = bits === 0 ? 0 : (~0 << (32 - bits)) >>> 0;
        return (value & mask) === (ipv4ToInt(base) & mask);
    });
};

/** Expand an IPv6 address to its eight 16-bit groups (handles "::" and a trailing dotted IPv4). */
const ipv6Groups = (ip: string): number[] => {
    let address = ip.split('%')[0].toLowerCase();
    const dotted = address.match(/(\d+\.\d+\.\d+\.\d+)$/);
    if (dotted) {
        const v4 = ipv4ToInt(dotted[1]);
        address = address.slice(0, -dotted[1].length) + `${(v4 >>> 16).toString(16)}:${(v4 & 0xffff).toString(16)}`;
    }
    const [head, tail] = address.split('::');
    const headParts = head ? head.split(':') : [];
    const tailParts = tail !== undefined && tail !== '' ? tail.split(':') : [];
    const fill = address.includes('::') ? 8 - headParts.length - tailParts.length : 0;
    return [...headParts, ...Array(fill).fill('0'), ...tailParts].map((part) => parseInt(part, 16));
};

const isBlockedIPv6 = (ip: string): boolean => {
    const g = ipv6Groups(ip);
    if (g.length !== 8 || g.some((part) => Number.isNaN(part))) return true;
    const allZeroUpTo = (n: number) => g.slice(0, n).every((part) => part === 0);
    if (allZeroUpTo(7) && (g[7] === 0 || g[7] === 1)) return true; // :: and ::1
    // IPv4-mapped (::ffff:a.b.c.d) and IPv4-compatible (::a.b.c.d): judge the embedded IPv4 address
    if (allZeroUpTo(5) && (g[5] === 0xffff || g[5] === 0)) {
        return isBlockedIPv4(`${g[6] >> 8}.${g[6] & 0xff}.${g[7] >> 8}.${g[7] & 0xff}`);
    }
    if (g[0] === 0x64 && g[1] === 0xff9b) return true; // NAT64
    if ((g[0] & 0xfe00) === 0xfc00) return true; // unique local fc00::/7
    if ((g[0] & 0xffc0) === 0xfe80) return true; // link-local fe80::/10
    if ((g[0] & 0xff00) === 0xff00) return true; // multicast
    if (g[0] === 0x2001 && g[1] === 0x0db8) return true; // documentation
    if (g[0] === 0x2002) return true; // 6to4 can embed a private IPv4 address
    return false;
};

/** True for any address a pasted URL must not reach. */
export const isBlockedAddress = (ip: string): boolean => {
    const family = net.isIP(ip);
    if (family === 4) return isBlockedIPv4(ip);
    if (family === 6) return isBlockedIPv6(ip);
    return true;
};

/** Checks what can be checked without DNS; throws FetchError('blocked') otherwise returns the parsed URL. */
export const checkUrl = (raw: string): URL => {
    let url: URL;
    try {
        url = new URL(raw);
    } catch {
        throw new FetchError('Not a valid URL', 'blocked');
    }
    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
        throw new FetchError('Only http and https URLs are allowed', 'blocked');
    }
    if (url.username || url.password) {
        throw new FetchError('URLs with credentials are not allowed', 'blocked');
    }
    if (url.port && url.port !== '80' && url.port !== '443') {
        throw new FetchError('Only the default ports are allowed', 'blocked');
    }
    const host = url.hostname.replace(/^\[|\]$/g, '');
    if (net.isIP(host) && isBlockedAddress(host)) {
        throw new FetchError('This address is not allowed', 'blocked');
    }
    if (host === 'localhost' || host.endsWith('.localhost') || host.endsWith('.internal') || host.endsWith('.local')) {
        throw new FetchError('This host is not allowed', 'blocked');
    }
    return url;
};

type LookupCallback = (err: NodeJS.ErrnoException | null, address: string | dns.LookupAddress[], family?: number) => void;

/** dns.lookup that refuses blocked addresses; used as the socket's lookup so the checked address is the one used. */
export const guardedLookup = (hostname: string, options: dns.LookupOptions, callback: LookupCallback): void => {
    dns.lookup(hostname, { ...options, all: true }, (err, addresses) => {
        if (err) {
            callback(err, '');
            return;
        }
        const list = addresses as dns.LookupAddress[];
        if (list.length === 0 || list.some((entry) => isBlockedAddress(entry.address))) {
            const blocked = new Error(`${hostname} resolves to an address that is not allowed`) as NodeJS.ErrnoException;
            blocked.code = 'EBLOCKED';
            callback(blocked, '');
            return;
        }
        if (options.all) {
            callback(null, list);
        } else {
            callback(null, list[0].address, list[0].family);
        }
    });
};

const requestOnce = (url: URL, opts: Required<SafeFetchOptions>, deadline: number): Promise<FetchedText & { location?: string }> =>
    new Promise((resolve, reject) => {
        const remaining = deadline - Date.now();
        if (remaining <= 0) {
            reject(new FetchError('Timed out', 'upstream'));
            return;
        }
        const client = url.protocol === 'https:' ? https : http;
        const req = client.request(
            url,
            {
                method: 'GET',
                lookup: guardedLookup as unknown as typeof dns.lookup,
                headers: {
                    'user-agent': 'Mozilla/5.0 (compatible; VERDAD-feed-resolver/1.0)',
                    accept: 'text/html,application/rss+xml,application/atom+xml,application/xml;q=0.9,*/*;q=0.5',
                    'accept-language': 'es,en;q=0.8',
                },
                timeout: remaining,
            },
            (res) => {
                const status = res.statusCode ?? 0;
                const location = res.headers.location;
                if (status >= 300 && status < 400 && location) {
                    res.resume();
                    resolve({ url: url.toString(), status, contentType: '', body: '', location });
                    return;
                }
                const chunks: Buffer[] = [];
                let size = 0;
                res.on('data', (chunk: Buffer) => {
                    size += chunk.length;
                    if (size > opts.maxBytes) {
                        req.destroy(new FetchError('Response is too large', 'upstream'));
                        return;
                    }
                    chunks.push(chunk);
                });
                res.on('end', () =>
                    resolve({
                        url: url.toString(),
                        status,
                        contentType: String(res.headers['content-type'] ?? ''),
                        body: Buffer.concat(chunks).toString('utf8'),
                    })
                );
                res.on('error', reject);
            }
        );
        req.setTimeout(remaining, () => req.destroy(new FetchError('Timed out', 'upstream')));
        req.on('error', (err: NodeJS.ErrnoException) => {
            if (err instanceof FetchError) reject(err);
            else if (err.code === 'EBLOCKED') reject(new FetchError(err.message, 'blocked'));
            else reject(new FetchError(`Could not fetch ${url.hostname}: ${err.message}`, 'upstream'));
        });
        req.end();
    });

/** GET a public http(s) URL as text, with the SSRF guards above. Non-2xx answers are FetchError('upstream'). */
export const safeFetchText = async (raw: string, options: SafeFetchOptions = {}): Promise<FetchedText> => {
    const opts = { ...DEFAULTS, ...options };
    const deadline = Date.now() + opts.timeoutMs;
    let url = checkUrl(raw);
    for (let hop = 0; hop <= opts.maxRedirects; hop += 1) {
        const result = await requestOnce(url, opts, deadline);
        if (result.location !== undefined) {
            url = checkUrl(new URL(result.location, url).toString());
            continue;
        }
        if (result.status < 200 || result.status >= 300) {
            throw new FetchError(`${url.hostname} answered ${result.status}`, 'upstream', result.status);
        }
        return { url: result.url, status: result.status, contentType: result.contentType, body: result.body };
    }
    throw new FetchError('Too many redirects', 'upstream');
};
