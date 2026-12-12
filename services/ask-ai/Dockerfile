FROM node:22-alpine
WORKDIR /app
COPY server.mjs index.html style.css chat.js ./
RUN node --check server.mjs && node --check chat.js
USER node
EXPOSE 8092
CMD ["node", "server.mjs"]
