FROM node:22-alpine AS build
WORKDIR /src
COPY package.json server.mjs config.mjs portals.example.json ./
COPY public ./public
RUN npm run build && mkdir /dist && tar -xzf *.tgz --strip-components=1 -C /dist

FROM node:22-alpine
WORKDIR /app
COPY --from=build /dist ./
ENV NODE_ENV=production HOST=0.0.0.0 PORT=8090 RJ_PORTAL_CONFIG=/config/portals.json
USER node
EXPOSE 8090
CMD ["node", "server.mjs"]
