# syntax=docker/dockerfile:1

# Build dependencies and Next.js standalone bundle on the native build host
# ($BUILDPLATFORM) so multi-arch builds avoid slow QEMU arm64 webpack emulation;
# the final runner stage targets each $TARGETPLATFORM natively.
FROM --platform=$BUILDPLATFORM node:25-alpine AS deps
WORKDIR /app
COPY package*.json .npmrc ./
# Copy patch-package patches BEFORE `npm ci` so postinstall applies
# livekit-client+2.22.3.patch cleanly during dependency installation.
COPY patches ./patches
RUN npm ci

FROM --platform=$BUILDPLATFORM node:25-alpine AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ARG NEXT_PUBLIC_SUPABASE_URL
ARG NEXT_PUBLIC_SUPABASE_ANON_KEY
ARG NEXT_PUBLIC_BACKEND_URL=http://localhost:8000
ARG NEXT_PUBLIC_DEPLOYMENT_PROFILE=managed_supabase
ARG NEXT_PUBLIC_POLAR_PORTAL_URL=
ENV NEXT_PUBLIC_SUPABASE_URL=$NEXT_PUBLIC_SUPABASE_URL
ENV NEXT_PUBLIC_SUPABASE_ANON_KEY=$NEXT_PUBLIC_SUPABASE_ANON_KEY
ENV NEXT_PUBLIC_BACKEND_URL=$NEXT_PUBLIC_BACKEND_URL
ENV NEXT_PUBLIC_DEPLOYMENT_PROFILE=$NEXT_PUBLIC_DEPLOYMENT_PROFILE
ENV NEXT_PUBLIC_POLAR_PORTAL_URL=$NEXT_PUBLIC_POLAR_PORTAL_URL
ENV NEXT_TELEMETRY_DISABLED=1
RUN npm run build

FROM node:25-alpine AS runner
LABEL org.opencontainers.image.title="chatty-frontend" \
      org.opencontainers.image.description="Chatty Next.js dashboard and embeddable chat widget" \
      org.opencontainers.image.source="https://github.com/PersonaliAI/chatty" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
ENV HOSTNAME=0.0.0.0
ENV PORT=3000

RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 --ingroup nodejs --shell /sbin/nologin nextjs

COPY --from=builder --chown=nextjs:nodejs /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs
EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:' + (process.env.PORT || 3000) + '/').then(r => process.exit(r.status < 500 ? 0 : 1)).catch(() => process.exit(1))"

CMD ["node", "server.js"]
