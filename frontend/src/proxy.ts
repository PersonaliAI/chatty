import { NextResponse, type NextRequest } from 'next/server'
import { updateSession } from '@/lib/supabase/middleware'
import { buildFrameAncestors, resolvePublicOrigin } from '@/lib/safe-url'

const BASE_CSP_DIRECTIVES = [
  "default-src 'self'",
  "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://www.googletagmanager.com https://www.google-analytics.com https://apis.google.com",
  "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
  "img-src 'self' data: blob: https: http:",
  "font-src 'self' data: https://fonts.gstatic.com",
  "connect-src 'self' https: wss: http://localhost:* http://127.0.0.1:* ws://localhost:* ws://127.0.0.1:*",
  "media-src 'self' blob: https: http:",
  "worker-src 'self' blob:",
  "frame-src 'self' https: blob:",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self' https:",
].join('; ')

export async function proxy(request: NextRequest) {
  // FAIL-SAFE: if Supabase ever redirects an auth code to the root path,
  // forward it to /auth/callback on the public origin (not the container's
  // internal 0.0.0.0:8080 host).
  const code = request.nextUrl.searchParams.get('code')
  if (code && request.nextUrl.pathname === '/') {
    const origin = resolvePublicOrigin(request.headers, request.url)
    return NextResponse.redirect(`${origin}/auth/callback?code=${encodeURIComponent(code)}`)
  }

  const response = await updateSession(request)

  // Embed domain lock: restrict which sites may iframe the widget (browser-enforced).
  const embedMatch = request.nextUrl.pathname.match(/^\/embed\/([^/]+)/)
  if (embedMatch) {
    const frameAncestors = await embedFrameAncestors(embedMatch[1])
    response.headers.set(
      'Content-Security-Policy',
      `${BASE_CSP_DIRECTIVES}; frame-ancestors ${frameAncestors}`,
    )
  } else {
    // Non-embed routes (dashboard, settings, auth) must never be iframed
    response.headers.set('X-Frame-Options', 'DENY')
    response.headers.set(
      'Content-Security-Policy',
      `${BASE_CSP_DIRECTIVES}; frame-ancestors 'none'`,
    )
  }

  return response
}

// Bounded TTL in-memory cache of frame-ancestors per bot so repeated embed
// requests don't query Supabase on every hit and memory cannot grow unbounded.
const FRAME_ANCESTORS_TTL_MS = 60_000
const FRAME_ANCESTORS_MAX_ENTRIES = 500
const frameAncestorsCache = new Map<string, { value: string; expiresAt: number }>()

function setFrameAncestorsCache(botId: string, value: string): void {
  if (frameAncestorsCache.has(botId)) {
    frameAncestorsCache.delete(botId)
  } else if (frameAncestorsCache.size >= FRAME_ANCESTORS_MAX_ENTRIES) {
    const oldestKey = frameAncestorsCache.keys().next().value
    if (oldestKey !== undefined) frameAncestorsCache.delete(oldestKey)
  }
  frameAncestorsCache.set(botId, {
    value,
    expiresAt: Date.now() + FRAME_ANCESTORS_TTL_MS,
  })
}

async function embedFrameAncestors(botId: string): Promise<string> {
  const now = Date.now()
  const cached = frameAncestorsCache.get(botId)
  if (cached && cached.expiresAt > now) {
    // Refresh recency for LRU-style eviction
    frameAncestorsCache.delete(botId)
    frameAncestorsCache.set(botId, cached)
    return cached.value
  }

  const url = process.env.NEXT_PUBLIC_SUPABASE_URL
  const key = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY
  if (!url || !key) return cached?.value ?? '*'

  try {
    const res = await fetch(
      `${url}/rest/v1/chatty_bots?id=eq.${encodeURIComponent(botId)}&select=allowed_domains`,
      { headers: { apikey: key, Authorization: `Bearer ${key}` } },
    )
    if (!res.ok) return cached?.value ?? '*'
    const rows = (await res.json()) as { allowed_domains?: string[] }[]
    const domains = rows?.[0]?.allowed_domains
    const frameAncestors = buildFrameAncestors(domains)
    setFrameAncestorsCache(botId, frameAncestors)
    return frameAncestors
  } catch {
    // Fail-open on transient errors, preferring last known-good cached value.
    return cached?.value ?? '*'
  }
}

export const config = {
  matcher: [
    '/((?!_next/static|_next/image|favicon.ico|.*\\.(?:svg|png|jpg|jpeg|gif|webp)$).*)',
  ],
}
