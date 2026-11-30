# K8s-Hub frontend image (Next.js standalone server). Built by Jenkins with
# kaniko, deployed by Argo CD from the Helm chart in hoango277/K8s-Hub-Gitops.
#
#   docker build -t k8s-hub-frontend frontend/
#
# One image for every environment: the backend address is BACKEND_URL, read at
# request time by the server-side proxy route (src/app/api/backend/[...path]),
# not baked in at build time like NEXT_PUBLIC_* variables would be.

FROM node:22-alpine AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

FROM node:22-alpine AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run build

FROM node:22-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0
# output: "standalone" (next.config.ts) traces only the files the server needs,
# so node_modules is not copied whole. static/ and public/ are not part of the
# trace and must be copied next to server.js.
COPY --from=builder --chown=node:node /app/.next/standalone ./
COPY --from=builder --chown=node:node /app/.next/static ./.next/static
COPY --from=builder --chown=node:node /app/public ./public
# The node image's built-in non-root user (uid 1000).
USER 1000
EXPOSE 3000
CMD ["node", "server.js"]
