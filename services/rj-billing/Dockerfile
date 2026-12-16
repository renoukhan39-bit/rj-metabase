FROM node:22-alpine

WORKDIR /app/services/rj-billing
COPY services/rj-billing/checkout.js services/rj-billing/plans.js services/rj-billing/pricing.js ./
COPY services/rj-billing/server.js services/rj-billing/store.js services/rj-billing/webhooks.js ./

ENV RJ_BILLING_PORT=8090
ENV RJ_BILLING_DATA_FILE=/app/data/billing-state.json

RUN mkdir -p /app/data && chown node:node /app/data
USER node
EXPOSE 8090

CMD ["node", "server.js"]
