import { createServerClient } from '@supabase/ssr'
import { NextResponse, type NextRequest } from 'next/server'
import { resolvePublicOrigin } from '@/lib/safe-url'

// NOTE: '/reset-password' is intentionally NOT in AUTH_PAGES because Supabase
// establishes a recovery session before the user submits their new password.
const AUTH_PAGES = ['/login', '/signup', '/forgot-password']

const PROTECTED_ROUTE_PREFIXES = [
  '/dashboard',
  '/flow',
  '/onboarding',
  '/affiliate',
  '/checkout',
  '/claim/generate',
  '/oauth/consent',
]

export function isProtectedAppRoute(pathname: string): boolean {
  return PROTECTED_ROUTE_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
  )
}

export async function updateSession(request: NextRequest) {
  let supabaseResponse = NextResponse.next({ request })

  const url = process.env.NEXT_PUBLIC_SUPABASE_URL ?? ''
  const key = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY ?? ''

  const supabase = createServerClient(url, key, {
    cookies: {
      getAll() {
        return request.cookies.getAll()
      },
      setAll(cookiesToSet) {
        cookiesToSet.forEach(({ name, value }) => request.cookies.set(name, value))
        supabaseResponse = NextResponse.next({ request })
        cookiesToSet.forEach(({ name, value, options }) =>
          supabaseResponse.cookies.set(name, value, options),
        )
      },
    },
  })

  const {
    data: { user },
  } = await supabase.auth.getUser()

  const origin = resolvePublicOrigin(request.headers, request.url)
  const path = request.nextUrl.pathname

  // Protect authenticated app routes without blocking public /claim/[token],
  // /embed/*, /kb/*, or marketing /affiliates pages.
  if (!user && isProtectedAppRoute(path)) {
    const nextTarget = `${path}${request.nextUrl.search}`
    return NextResponse.redirect(`${origin}/login?next=${encodeURIComponent(nextTarget)}`)
  }

  // Don't show signed-in users the login/signup/forgot-password pages.
  // Recovery sessions on /reset-password are allowed to render the reset form.
  if (user && AUTH_PAGES.includes(path)) {
    return NextResponse.redirect(`${origin}/dashboard`)
  }

  return supabaseResponse
}
