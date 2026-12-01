import { NextResponse } from 'next/server'
import { createClient } from '@/lib/supabase/server'
import { SELF_HOST_MODE } from '@/lib/deployment'
import { resolvePublicOrigin, safeRelativePath } from '@/lib/safe-url'

export async function GET(request: Request) {
  const url = new URL(request.url)
  const origin = resolvePublicOrigin(request.headers, url.origin)
  const requestedNext = url.searchParams.get('next')
  const target = safeRelativePath(requestedNext, '/dashboard')

  if (SELF_HOST_MODE) {
    return NextResponse.redirect(`${origin}/login?next=${encodeURIComponent(target)}`)
  }
  const code = url.searchParams.get('code')

  if (!code) {
    return NextResponse.redirect(`${origin}/auth/auth-code-error?reason=missing_code`)
  }

  // Supabase's PKCE exchange requires the verifier cookie created on the
  // login origin. Log only cookie names (never values) so a production
  // failure can be diagnosed without leaking credentials.
  const cookieNames = (request.headers.get('cookie') ?? '')
    .split(';')
    .map((part) => part.trim().split('=')[0])
    .filter(Boolean)
  const hasCodeVerifier = cookieNames.some((name) =>
    name.includes('code-verifier') || name.includes('code_verifier'),
  )

  const supabase = await createClient()
  const { data, error } = await supabase.auth.exchangeCodeForSession(code)
  if (error) {
    console.error('Auth callback exchange failed', {
      code: error.code ?? null,
      status: error.status ?? null,
      message: error.message,
      origin,
      hasCodeVerifier,
      cookieNames,
    })
    const reason = hasCodeVerifier ? 'exchange_failed' : 'missing_pkce_verifier'
    return NextResponse.redirect(`${origin}/auth/auth-code-error?reason=${reason}`)
  }

  const user = data?.user
  const hasOnboarded = Boolean(
    user?.user_metadata?.onboarding_completed ||
    user?.user_metadata?.registration_onboarded
  )

  // In self-host mode, never show commercial onboarding.
  // In hosted mode, if the newly registered user hasn't completed registration onboarding, route to /onboarding
  // unless they are in the middle of authorizing an OAuth2 MCP client.
  if (!SELF_HOST_MODE && !hasOnboarded) {
    if (target.startsWith('/oauth/consent')) {
      return NextResponse.redirect(`${origin}${target}`)
    }
    return NextResponse.redirect(`${origin}/onboarding?next=${encodeURIComponent(target)}`)
  }

  return NextResponse.redirect(`${origin}${target}`)
}
