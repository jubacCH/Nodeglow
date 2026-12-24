# ── Build stage ──────────────────────────────────────────────────────────────
FROM node:22-alpine AS builder

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .

ENV NEXT_TELEMETRY_DISABLED=1
RUN npm run build

# ── Runtime stage (standalone output → minimal image) ────────────────────────
FROM node:22-alpine

WORKDIR /app

ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
ENV HOSTNAME=0.0.0.0
ENV PORT=3000

# Security: pick up Alpine fixes newer than the base image (e.g. busybox) and
# drop npm, npx, corepack and yarn. The runtime only runs `node` (server.js with
# the client-address.cjs preload), and the bundled npm carries its own
# vulnerable dependencies.
RUN apk upgrade --no-cache \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
              /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack \
              /opt/yarn-* /usr/local/bin/yarn /usr/local/bin/yarnpkg

# standalone output includes everything needed to run
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static
COPY --from=builder /app/public ./public
# Replaces X-Forwarded-For with the client address resolved against
# TRUSTED_PROXIES (see the file).
COPY --from=builder --chmod=0644 /app/server/client-address.cjs ./client-address.cjs

RUN addgroup --system --gid 1001 nodejs && adduser --system --uid 1001 nextjs
USER nextjs

EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD wget -qO- http://0.0.0.0:3000/ || exit 1

CMD ["node", "--require", "./client-address.cjs", "server.js"]
