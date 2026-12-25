FROM node:22-alpine AS build

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .

# Vite writes these into the built files, so changing them needs a new build.
ARG VITE_API_BASE_URL=http://localhost:8000
ARG VITE_APP_API_KEY=
RUN VITE_API_BASE_URL="$VITE_API_BASE_URL" VITE_APP_API_KEY="$VITE_APP_API_KEY" npm run build

FROM nginx:1.28-alpine

# Many hosts set PORT themselves.
ENV PORT=5173
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 5173
