import dns from 'dns';
import http from 'http';
import { AddressInfo } from 'net';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { FetchError, checkUrl, guardedLookup, isBlockedAddress, safeFetchText } from '../safeFetch';

describe('isBlockedAddress', () => {
    it.each([
        '127.0.0.1',
        '10.1.2.3',
        '172.16.0.1',
        '172.31.255.255',
        '192.168.1.1',
        '169.254.169.254',
        '100.64.0.1',
        '0.0.0.0',
        '224.0.0.1',
        '255.255.255.255',
        '::',
        '::1',
        '::ffff:127.0.0.1',
        '::ffff:7f00:1',
        '::ffff:10.0.0.1',
        'fc00::1',
        'fd12:3456::1',
        'fe80::1',
        'ff02::1',
        '64:ff9b::a00:1',
        '2002:a00:1::',
        'not-an-ip',
    ])('blocks %s', (ip) => {
        expect(isBlockedAddress(ip)).toBe(true);
    });

    it.each(['8.8.8.8', '142.250.72.206', '172.32.0.1', '2607:f8b0:4004:c07::64', '::ffff:8.8.8.8'])('allows %s', (ip) => {
        expect(isBlockedAddress(ip)).toBe(false);
    });
});

describe('checkUrl', () => {
    it.each([
        'file:///etc/passwd',
        'gopher://example.com/',
        'http://user:pass@example.com/',
        'http://example.com:8080/',
        'http://127.0.0.1/',
        'http://[::1]/',
        'http://169.254.169.254/latest/meta-data/',
        'http://localhost/',
        'http://metadata.google.internal/',
        'not a url',
    ])('refuses %s', (url) => {
        expect(() => checkUrl(url)).toThrow(FetchError);
    });

    it('accepts a public https URL', () => {
        expect(checkUrl('https://example.com/feed.xml').hostname).toBe('example.com');
    });
});

describe('guardedLookup', () => {
    afterEach(() => vi.restoreAllMocks());

    const lookupWith = (addresses: dns.LookupAddress[]) =>
        vi.spyOn(dns, 'lookup').mockImplementation(((_host: string, _opts: unknown, cb: (e: null, a: dns.LookupAddress[]) => void) =>
            cb(null, addresses)) as unknown as typeof dns.lookup);

    it('refuses a host that resolves to a private address, even next to a public one', async () => {
        lookupWith([
            { address: '93.184.216.34', family: 4 },
            { address: '10.0.0.5', family: 4 },
        ]);

        const err = await new Promise<NodeJS.ErrnoException | null>((resolve) => guardedLookup('evil.example', {}, (e) => resolve(e)));
        expect(err?.code).toBe('EBLOCKED');
    });

    it('passes a public address through', async () => {
        lookupWith([{ address: '93.184.216.34', family: 4 }]);

        const address = await new Promise((resolve) => guardedLookup('example.com', {}, (_e, a) => resolve(a)));
        expect(address).toBe('93.184.216.34');
    });
});

describe('safeFetchText', () => {
    it('will not connect to a server on loopback, even by name', async () => {
        const server = http.createServer((_req, res) => res.end('secret'));
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
        const { port } = server.address() as AddressInfo;
        try {
            // a non-default port is refused before DNS; on port 80 the lookup guard refuses 127.0.0.1
            await expect(safeFetchText(`http://localhost.example:${port}/`)).rejects.toMatchObject({ kind: 'blocked' });
            vi.spyOn(dns, 'lookup').mockImplementation(((_h: string, _o: unknown, cb: (e: null, a: dns.LookupAddress[]) => void) =>
                cb(null, [{ address: '127.0.0.1', family: 4 }])) as unknown as typeof dns.lookup);
            await expect(safeFetchText('http://rebind.example/')).rejects.toMatchObject({ kind: 'blocked' });
        } finally {
            vi.restoreAllMocks();
            server.close();
        }
    });
});
