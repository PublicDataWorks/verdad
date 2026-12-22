import { SupabaseClient, createClient } from '@supabase/supabase-js';

export type AdminCheck =
    | { ok: true; userId: string }
    | { ok: false; status: 401 | 403; error: string };

let client: SupabaseClient | null = null;

// Built on first use so importing this module needs no env (tests, and the server when this route is unused).
const supabase = (): SupabaseClient => {
    client ??= createClient(process.env.SUPABASE_URL as string, process.env.SUPABASE_SERVICE_ROLE_KEY as string, {
        auth: { persistSession: false, autoRefreshToken: false },
    });
    return client;
};

/**
 * The caller must be a logged-in admin. The bearer token is verified by Supabase Auth (`auth.getUser`, as in
 * liveblocksAuth), and the admin role is read from the tables `public.get_roles()` reads (`user_roles` ->
 * `roles.name = 'admin'`), the same check the admin RPCs make with `'admin' = ANY(get_roles())`.
 * Throws on a database error, so an outage is a 500 and never a silent 403.
 */
export const requireAdmin = async (authorization: string | undefined): Promise<AdminCheck> => {
    const match = authorization?.match(/^Bearer\s+(\S+)$/i);
    if (!match) {
        return { ok: false, status: 401, error: 'No authorization header' };
    }
    const { data, error } = await supabase().auth.getUser(match[1]);
    if (error || !data?.user) {
        return { ok: false, status: 401, error: 'Invalid token' };
    }
    const roles = await supabase()
        .from('user_roles')
        .select('roles!inner(name)')
        .eq('user', data.user.id)
        .eq('roles.name', 'admin')
        .limit(1)
        .maybeSingle();
    if (roles.error) {
        throw new Error(`Failed to read user roles: ${roles.error.message}`);
    }
    if (roles.data === null) {
        return { ok: false, status: 403, error: 'Only admin users can add sources' };
    }
    return { ok: true, userId: data.user.id };
};
