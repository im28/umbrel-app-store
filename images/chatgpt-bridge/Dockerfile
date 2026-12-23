FROM node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f
WORKDIR /app
COPY bridge.mjs login.mjs ./
USER 1000:1000
EXPOSE 8080
CMD ["node", "--max-old-space-size=128", "bridge.mjs"]
