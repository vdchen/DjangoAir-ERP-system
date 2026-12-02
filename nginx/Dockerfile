FROM node:22-alpine AS frontend-builder

WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
ENV ENABLE_DEMO_CREDS=false
RUN npm run build

FROM nginx:1.31-alpine

RUN apk upgrade --no-cache && rm -f /etc/nginx/conf.d/default.conf
COPY nginx/nginx.conf /etc/nginx/conf.d/djangoair.conf
COPY --from=frontend-builder /frontend/dist/customer /usr/share/nginx/html/customer
COPY --from=frontend-builder /frontend/dist/staff /usr/share/nginx/html/staff

EXPOSE 80
