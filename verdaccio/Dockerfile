FROM node:24-alpine AS plugins
ARG S3_STORAGE_VERSION=12.1.3
RUN mkdir -p /plugins && cd /plugins \
    && npm install --install-strategy=shallow --no-bin-links --omit=optional --omit=dev \
         "verdaccio-aws-s3-storage@${S3_STORAGE_VERSION}"

FROM verdaccio/verdaccio:7.1.2
COPY --chown=10001:65533 --from=plugins /plugins/node_modules/verdaccio-aws-s3-storage /verdaccio/plugins/verdaccio-aws-s3-storage
